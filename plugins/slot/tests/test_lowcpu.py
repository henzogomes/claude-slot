"""The lowcpu lane (0.4.0): `slot run --weight lowcpu` for long jobs that mostly wait (real-time runs,
device sessions, soak tests that sleep), so they stop holding the heavy seat; and the processor guard
that holds the heavy lane back while such a job turns out to be busy.

Run (sandbox state dirs only, never the live queue):
  cd plugins/slot/tests && TMPDIR=<scratch dir> python3 -m unittest -v test_lowcpu

Reuses the harness of test_slot_v2_light2.py. Every test uses a fresh temp SLOT_STATE_DIR. Processes
are only signalled by the exact PID / PGID the test captured; the busy loops these jobs start end on
their own, or when their flag file appears.
"""
import contextlib
import io
import json
import os
import sys
import time
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))   # import the harness from THIS folder only
import test_slot_v2_light2 as base  # noqa: E402

SLOT = base.SLOT
HELPERS = ('status', 'wait_status', 'intervals', 'finish_all', 'run_job')

# A job that uses one core until its flag file appears (or for 60 s at most).
BUSY = ('import os, sys, time\n'
        't = time.time()\n'
        'while not os.path.exists(sys.argv[1]) and time.time() - t < 60:\n'
        '    for i in range(100000): pass\n')
# The same CPU use, made of many short-lived processes (like a build): each lives ~0.1 s.
CHURN = ('import os, subprocess, sys, time\n'
         't = time.time()\n'
         'while not os.path.exists(sys.argv[1]) and time.time() - t < 60:\n'
         '    subprocess.call([sys.executable, "-S", "-c",\n'
         '                     "import time\\nt = time.process_time()\\n'
         'while time.process_time() - t < 0.1: pass"])\n')
# Uses one core until the file `<flag>.calm` appears, then only waits for its flag file.
BUSY_THEN_CALM = ('import os, sys, time\n'
                  't = time.time()\n'
                  'while not os.path.exists(sys.argv[1] + ".calm") and time.time() - t < 60:\n'
                  '    for i in range(100000): pass\n'
                  'while not os.path.exists(sys.argv[1]): time.sleep(0.1)\n')


class LowCpu(base.SlotTestCase):
    def env(self, **extra):
        e = base.SlotTestCase.env(self)
        for k in ('SLOT_FAKE_LOAD', 'SLOT_FAKE_MEM_FREE_PCT', 'SLOT_LIGHT_MEM_FREE_PCT', 'SLOT_HEAVY_MAX',
                  'SLOT_LOWCPU_MAX', 'SLOT_LOWCPU_BUSY_PCT', 'SLOT_LOWCPU_WINDOW', 'SLOT_LOWCPU_SAMPLE',
                  'SLOT_LIGHT_GATE_POLL', 'CLAUDE_PID', 'CLAUDE_CODE_SESSION_ID'):
            e.pop(k, None)
        e.update(SLOT_HEAVY_MAX='1', SLOT_METER='0', SLOT_KEEP_AWAKE='0', SLOT_STATUS_VERBOSE='0',
                 SLOT_FAKE_LOAD='1',                         # not this machine's load
                 SLOT_FAKE_MEM_PRESSURE='1',                 # nor its memory pressure
                 SLOT_RULES=os.path.join(self.tmp, 'no-rules.json'),
                 # the guard on a test clock: a 1.5 s window, half a core counts as busy
                 SLOT_LOWCPU_SAMPLE='0.2', SLOT_LOWCPU_WINDOW='1.5', SLOT_LOWCPU_BUSY_PCT='40')
        e.update(extra)
        return e

    def low(self, ident, opts=(), env=None):
        return self.run_flag(ident, opts=['--weight', 'lowcpu'] + list(opts), env=env)

    def py_job(self, ident, code, env=None):
        args = ['run', '--weight', 'lowcpu', '--label', ident, '--', sys.executable, '-c', code, self.flag(ident)]
        return self.slotb(SLOT, *args, env=env, stderr_path=self.err_path(ident))

    def lc(self, data):
        return data['lanes']['lowcpu']

    def log(self):
        return dict((r['label'], r) for r in self.read_log())

    def write_state(self, name, text):
        os.makedirs(self.state, exist_ok=True)
        with open(os.path.join(self.state, name), 'w') as f:
            f.write(text)


for _n in HELPERS:
    setattr(LowCpu, _n, base.TestSlotV2.__dict__[_n])


class TestLane(LowCpu):
    def test_01_a_lowcpu_job_does_not_hold_the_heavy_seat(self):
        a = self.low('W')
        self.wait_event('S', 'W')
        h = self.run_flag('H')
        self.wait_event('S', 'H', timeout=15)              # the heavy seat is free
        data = self.status('--json')
        self.assertEqual([x['label'] for x in self.lc(data)['holders']], ['W'])
        self.assertEqual([x['label'] for x in data['lanes']['heavy']['holders']], ['H'])
        self.assertEqual(data['holder']['label'], 'H')     # the legacy keys stay the heavy lane
        self.release('W')
        self.release('H')
        self.finish_all(a, h)
        r = self.log()
        self.assertEqual((r['W']['lane'], r['W']['weight'], r['W']['lowcpu_seat']), ('lowcpu', 'lowcpu', 1))
        self.assertFalse(r['W']['cpu_busy'])
        self.assertEqual(r['H']['paired_with'], [])        # not a heavy partner

    def test_02_two_seats_and_the_third_waits(self):
        a = self.low('W1')
        self.wait_event('S', 'W1')
        b = self.low('W2')
        self.wait_event('S', 'W2', timeout=15)
        c = self.low('W3')
        self.waits('W3', r'\(waiting: 2 lowcpu jobs running \(max 2\)\)')
        lc = self.lc(self.status('--json'))
        self.assertEqual((lc['running'], lc['lowcpu_max'], lc['lowcpu_max_src']), (2, 2, 'default'))
        self.assertEqual([q['label'] for q in lc['queue']], ['W3'])
        out = self.status()
        for s in ('lowcpu 2/2 busy', 'LOWCPU QUEUE · 1 waiting', '2 lowcpu jobs running'):
            self.assertIn(s, out)
        verbose = self.status(env=self.env(SLOT_STATUS_VERBOSE='1'))
        for s in ("lowcpu holder: 'W1'", "lowcpu holder 2: 'W2'",
                  'lowcpu lane: 2 running, lowcpu max 2 (default)'):
            self.assertIn(s, verbose)
        self.release('W1')
        self.wait_event('S', 'W3', timeout=15)
        self.release('W2')
        self.release('W3')
        self.finish_all(a, b, c)

    def test_03_kill_switch_one_seat(self):
        self.write_state('lowcpu_max', '1\n')
        a = self.low('W1')
        self.wait_event('S', 'W1')
        b = self.low('W2')
        self.waits('W2', r'lowcpu_max=1, file ')
        self.release('W1')
        self.wait_event('S', 'W2', timeout=15)
        self.release('W2')
        self.finish_all(a, b)

    def test_04_kill_switch_zero_sends_the_job_to_the_heavy_lane(self):
        self.write_state('lowcpu_max', '0\n')
        a = self.low('W')
        self.wait_event('S', 'W')
        data = self.status('--json')
        self.assertEqual([x['label'] for x in data['lanes']['heavy']['holders']], ['W'])
        self.assertEqual(self.lc(data)['holders'], [])
        self.wait_text(self.err_path('W'), r'lowcpu lane is off .*heavy lane')
        self.release('W')
        self.finish_all(a)
        r = self.log()['W']
        self.assertEqual((r['lane'], r['weight']), ('heavy', 'heavy'))
        self.assertIn('lowcpu lane off', r['weight_src'])

    def test_08_a_lane_that_is_off_reads_off(self):
        self.write_state('lowcpu_max', '0\n')
        self.assertIn('lowcpu off', self.status().splitlines()[0])

    def test_08b_a_lane_that_is_off_but_still_drains_says_so(self):
        a = self.low('W')
        self.wait_event('S', 'W')
        self.write_state('lowcpu_max', '0\n')
        self.assertIn('lowcpu off, 1 finishing', self.status().splitlines()[0])
        self.release('W')
        self.finish_all(a)

    def test_09_lane_off_never_means_the_light_lane(self):
        self.write_state('lowcpu_max', '0\n')
        tool = os.path.join(self.tmp, 'yarn')                # `yarn install` is a built-in light kind
        with open(tool, 'w') as f:
            f.write('#!/bin/sh\nexit 0\n')
        os.chmod(tool, 0o755)
        env = self.env(SLOT_AUTO_LIGHT='1')
        for label, weight in (('declared', ['--weight', 'lowcpu']), ('plain', [])):
            p = self.slot('run', '--label', label, *(weight + ['--', tool, 'install']), env=env)
            self.assertEqual(self.finish(p)[0], 0)
        r = self.log()
        self.assertEqual(r['plain']['lane'], 'light')        # the automatic lane is on and knows it
        self.assertEqual(r['declared']['lane'], 'heavy')
        self.assertIn('lowcpu lane off', r['declared']['weight_src'])

    def test_16_no_idle_mark_on_a_job_that_waits(self):
        env = self.env(SLOT_METER='1', SLOT_METER_SECONDS='0.3', SLOT_IDLE_SECONDS='1')
        a = self.low('W', env=env)
        h = self.run_flag('H', env=env)
        self.wait_event('S', 'W')
        self.wait_event('S', 'H')
        def rows():
            return dict((line.split()[0], line) for line in self.status(env=env).splitlines()
                        if line.startswith(('  heavy ', '  lowcpu ')))
        end = time.time() + 20                               # the heavy job shows the mark is due
        seen = rows()
        while 'idle?' not in seen['heavy'] and time.time() < end:
            time.sleep(0.3)
            seen = rows()
        # Judged on that same reading: a later one can lose the heavy mark again (the meter counts
        # the container VM's CPU as the job's, so other work on the machine resets it).
        self.assertIn('idle?', seen['heavy'])
        self.assertNotIn('idle?', seen['lowcpu'])
        time.sleep(1)
        self.assertNotIn('idle?', rows()['lowcpu'])          # nor later
        self.release('W')
        self.release('H')
        self.finish_all(a, h)

    def lost_env_parent(self, weight, code='true', env=None):
        """A lowcpu job 'P' whose child runs `slot run` without SLOT_HELD (as after `env -i`)."""
        script = ('env -u SLOT_HELD "$0" run --weight %s --max-wait 20 --label N -- sh -c '
                  '"while [ ! -e $1 ]; do sleep 0.1; done"; rc=$?; %s; exit $rc' % (weight, code))
        return self.slot('run', '--weight', 'lowcpu', '--label', 'P', '--', 'sh', '-c', script, SLOT,
                         self.flag('N'), env=env)

    def test_17_a_nested_job_that_lost_slot_held_does_not_wait_for_its_parent(self):
        self.write_state('lowcpu_max', '1\n')
        p = self.lost_env_parent('lowcpu')
        data = self.wait_status(lambda d: [x['label'] for x in d['lanes']['lowcpu']['holders']] == ['N'])
        lc = self.lc(data)
        self.assertEqual([(x['label'], x['parked_by']) for x in lc['parked']], [('P', ['N'])])
        self.assertEqual(data['lanes']['light']['parked'], [])
        self.assertIn("'P' released its lowcpu seat", self.status())
        self.release('N')
        rc, _, err = self.finish(p, timeout=30)
        self.assertEqual(rc, 0, err)
        r = self.log()
        self.assertEqual((r['N']['lowcpu_parent'], r['N']['light_parent']), ('P', None))
        self.assertTrue(r['P']['seat_released'])

    def test_18_the_parent_takes_its_seat_back(self):
        self.write_state('lowcpu_max', '1\n')
        p = self.lost_env_parent('lowcpu', code='while [ ! -e "$1.end" ]; do sleep 0.1; done')
        self.wait_status(lambda d: d['lanes']['lowcpu']['parked'])
        self.release('N')
        data = self.wait_status(lambda d: [x['label'] for x in d['lanes']['lowcpu']['holders']] == ['P'])
        self.assertEqual(self.lc(data)['parked'], [])
        self.release('N.end')
        self.assertEqual(self.finish(p, timeout=30)[0], 0)

    def test_05_capacity_env_wins_and_bad_values_count_as_one(self):
        m = base.load_slot_module()

        class St(object):
            lowcpu_max_path = os.path.join(self.tmp, 'lowcpu_max')
        saved = os.environ.pop('SLOT_LOWCPU_MAX', None)
        try:
            self.assertEqual(m.lowcpu_capacity(St()), (2, 'default'))
            for text, want in ((b'0', 0), (b'1', 1), (b'9', 2), (b'-3', 0), (b'banana', 1), (b'inf', 1),
                               (b'nan', 1), (b'\xff\xfe2', 1)):
                with open(St.lowcpu_max_path, 'wb') as f:
                    f.write(text)
                self.assertEqual(m.lowcpu_capacity(St())[0], want, text)
            os.environ['SLOT_LOWCPU_MAX'] = '2'
            self.assertEqual(m.lowcpu_capacity(St()), (2, 'env SLOT_LOWCPU_MAX'))
        finally:
            os.environ.pop('SLOT_LOWCPU_MAX', None)
            if saved is not None:
                os.environ['SLOT_LOWCPU_MAX'] = saved

    def test_05b_every_lane_survives_a_bad_kill_switch_file(self):
        for text in (b'inf', b'\xff\xfe2'):
            os.makedirs(self.state, exist_ok=True)
            for lane in ('heavy', 'light', 'lowcpu'):
                with open(os.path.join(self.state, lane + '_max'), 'wb') as f:
                    f.write(text)
            env = self.env()
            env.pop('SLOT_HEAVY_MAX')
            lanes = self.status('--json', env=env)['lanes']
            for lane in ('heavy', 'light', 'lowcpu'):
                self.assertEqual(lanes[lane][lane + '_max'], 1, (lane, text))
                self.assertIn('(invalid)', lanes[lane][lane + '_max_src'])

    def test_06_waits_without_a_seat_while_memory_is_short(self):
        env = self.env(SLOT_FAKE_MEM_FREE_PCT='5', SLOT_LOAD_MAX_SECONDS='600', SLOT_LIGHT_GATE_POLL='0.2')
        a = self.low('W', env=env)
        self.wait_text(self.err_path('W'), r'lowcpu lane gated: memory free 5% < 15%')
        self.assertFalse(self.has_event('S', 'W'))
        self.assertEqual(self.lc(self.status('--json', env=env))['holders'], [])
        self.assertIn('lowcpu lane gated', self.lc(self.status('--json', env=env))['waiting'])
        a.terminate()
        a.wait(timeout=15)

    def test_07_a_nested_slot_run_is_reentrant(self):
        p = self.slot('run', '--weight', 'lowcpu', '--label', 'outer', '--', SLOT, 'run', '--label', 'inner',
                      '--', 'true')
        rc, _, err = self.finish(p)
        self.assertEqual(rc, 0, err)
        self.assertEqual([r['label'] for r in self.read_log()], ['outer'])


class TestGuard(LowCpu):
    def busy_case(self, code):
        a = self.py_job('B', code)
        self.wait_text(self.err_path('B'), r"lowcpu job 'B' is using the processor")
        data = self.wait_status(lambda d: d['lanes']['lowcpu']['holders'] and
                                d['lanes']['lowcpu']['holders'][0]['cpu_busy'])
        self.assertGreaterEqual(self.lc(data)['holders'][0]['cpu_pct'], 40)
        h = self.run_flag('H')
        self.waits('H', r"the lowcpu job 'B' is using the processor")
        self.assertIn('using the processor', self.status('--json')['lanes']['heavy']['waiting'])
        self.assertIn('busy: label it heavy', self.status())
        self.release('B')
        self.wait_event('S', 'H', timeout=20)              # the heavy lane opens again
        self.release('H')
        self.finish_all(a, h)
        r = self.log()['B']
        self.assertTrue(r['cpu_busy'])
        self.assertGreater(r['busy_s'], 0)

    @unittest.skipUnless(sys.platform.startswith('linux'), 'reaped-children CPU times are read from /proc')
    def test_11_short_lived_children_count(self):
        self.busy_case(CHURN)

    def test_20_no_lowcpu_job_joins_a_busy_one_so_the_heavy_job_gets_its_turn(self):
        a = self.py_job('B', BUSY)
        self.wait_text(self.err_path('B'), r"lowcpu job 'B' is using the processor")
        data = self.wait_status(lambda d: d['lanes']['lowcpu']['holders'] and
                                d['lanes']['lowcpu']['holders'][0]['cpu_busy'])
        self.assertGreaterEqual(self.lc(data)['holders'][0]['cpu_pct'], 40)
        h = self.run_flag('H', opts=['--urgent'])
        self.waits('H', r"the lowcpu job 'B' is using the processor")
        self.assertIn('using the processor', self.status('--json')['lanes']['heavy']['waiting'])
        self.assertIn('busy: label it heavy', self.status())
        w1 = self.low('W1', opts=['--urgent'])               # the second seat is free
        why = r"the lowcpu job 'B' is using the processor: no new lowcpu job starts"
        self.waits('W1', why)
        w2 = self.low('W2')
        self.waits('W2', why)                                # not only the head says why
        self.assertRegex(self.lc(self.status('--json'))['waiting'], why)
        self.assertRegex(self.status(), r'LOWCPU QUEUE · 2 waiting · ' + why)
        time.sleep(0.5)
        self.assertFalse(self.has_event('S', 'W1') or self.has_event('S', 'W2'))
        self.release('B')
        for ident in ('H', 'W1', 'W2'):
            self.wait_event('S', ident, timeout=20)
        for ident in ('H', 'W1', 'W2'):
            self.release(ident)
        self.finish_all(a, h, w1, w2)
        r = self.log()['B']                                  # the log records that it was busy
        self.assertTrue(r['cpu_busy'])
        self.assertGreater(r['busy_s'], 0)

    def test_21_the_waiting_heavy_job_starts_before_the_free_seat_is_filled(self):
        """The busy job ends while another lowcpu job runs that is not marked (yet). The heavy job looks
        at the queue far less often here than the lowcpu one, and must still go first."""
        a = self.low('A')
        self.wait_event('S', 'A')
        b = self.py_job('B', BUSY)
        self.wait_text(self.err_path('B'), r"lowcpu job 'B' is using the processor")
        h = self.run_flag('H', env=self.env(SLOT_QUEUE_POLL='3'))
        self.waits('H', r"the lowcpu job 'B' is using the processor")
        w = self.low('W')
        self.waits('W', r"the lowcpu job 'B' is using the processor")
        self.release('B')
        self.wait_event('S', 'W', timeout=30)
        self.assertEqual([e[1] for e in self.read_events() if e[0] == 'S'], ['A', 'H', 'W'])
        for ident in ('A', 'H', 'W'):
            self.release(ident)
        self.finish_all(a, b, h, w)

    def test_22_heavy_max_two_leaves_room_for_one_heavy_job_beside_a_busy_one(self):
        env = self.env(SLOT_HEAVY_MAX='2')
        a = self.py_job('B', BUSY, env=env)
        self.wait_text(self.err_path('B'), r"lowcpu job 'B' is using the processor")
        h1 = self.run_flag('H1', opts=['--uses', 'host'], env=env)
        self.wait_event('S', 'H1', timeout=15)
        self.assertTrue(self.lc(self.status('--json', env=env))['holders'][0]['cpu_busy'])
        h2 = self.run_flag('H2', opts=['--uses', 'host'], env=env)
        self.waits('H2', r"the lowcpu job 'B' is using the processor: it counts as a heavy job \(heavy_max=2")
        for ident in ('B', 'H1', 'H2'):
            self.release(ident)
        self.finish_all(a, h1, h2)

    def test_23_the_mark_clears_and_the_lane_opens_when_the_job_calms_down(self):
        a = self.py_job('B', BUSY_THEN_CALM)
        self.wait_text(self.err_path('B'), r"lowcpu job 'B' is using the processor")
        w = self.low('W')
        self.waits('W', r"no new lowcpu job starts")
        self.release('B.calm')
        self.wait_event('S', 'W', timeout=20)
        self.release('W')
        self.release('B')
        self.finish_all(a, w)

    def test_24_a_busy_parent_does_not_hold_back_its_own_nested_heavy_job(self):
        """P keeps the processor busy and its child queues a heavy job without SLOT_HELD."""
        code = ('import os, subprocess, sys, time\n'
                'slot, flag = sys.argv[1:]\n'
                't = time.time()\n'
                'while not os.path.exists(flag + ".busy") and time.time() - t < 60: pass\n'
                'env = dict(os.environ)\n'
                'env.pop("SLOT_HELD")\n'
                'p = subprocess.Popen([slot, "run", "--label", "N", "--max-wait", "15", "--", "true"], env=env)\n'
                'while p.poll() is None and time.time() - t < 60: pass\n'
                'sys.exit(p.returncode)\n')
        p = self.slotb(SLOT, 'run', '--weight', 'lowcpu', '--label', 'P', '--', sys.executable, '-c', code, SLOT,
                       self.flag('P'), stderr_path=self.err_path('P'))
        self.wait_text(self.err_path('P'), r"lowcpu job 'P' is using the processor")
        self.release('P.busy')
        self.assertEqual(p.wait(timeout=60), 0, self.err_text(self.err_path('P')))
        self.assertEqual(self.log()['N']['exit'], 0)

    def test_14_a_leftover_busy_record_without_its_lock_blocks_nothing(self):
        self.write_state('holder-lowcpu.json', json.dumps(
            {'pid': os.getpid(), 'token': 'x', 'label': 'leftover', 'cpu_busy': True}))
        h = self.run_flag('H')
        self.wait_event('S', 'H', timeout=15)
        self.release('H')
        self.finish_all(h)


class TestGuardMath(unittest.TestCase):
    def linux_guard(self, tables, limit=150.0):
        """A guard on a fake clock (one sample a second, a 2 s window) reading these process tables.
        limit=None keeps the busy limit the guard read from SLOT_LOWCPU_BUSY_PCT."""
        m = base.load_slot_module()
        clock = [100.0]

        class Time(object):
            monotonic = staticmethod(lambda: clock[0])
        m.time, m.IS_LINUX = Time, True
        m.cpu_stats = lambda: tables.pop(0)
        guard = m.CpuGuard(10)
        guard.window, guard.every = 2.0, 1.0
        if limit is not None:
            guard.limit = limit

        def step():
            guard.tick()
            clock[0] += 1.0
            return guard.pct, guard.busy
        return step

    def test_a_child_reaped_during_the_scan_is_not_cpu_use(self):
        """The parent (10) is read before it reaps its child (11, 500 s of CPU), the child after: one
        total lacks the 500 s, the next has them again. The job did nothing."""
        step = self.linux_guard([{10: (1, 0, 1.0), 11: (10, 0, 500.0)}, {10: (1, 0, 1.0)},
                                 {10: (1, 0, 501.0)}, {10: (1, 0, 501.0)}, {10: (1, 0, 501.0)}])
        self.assertEqual([step() for _ in range(5)],
                         [(None, False), (None, False), (0.0, False), (0.0, False), (0.0, False)])

    def test_a_process_that_leaves_the_job_does_not_blind_the_guard(self):
        """Process 11 detaches and takes its 500 s out of the total for good; 10 goes on using 2 cores."""
        step = self.linux_guard([{10: (1, 0, 0.0), 11: (10, 0, 500.0)}] +
                                [{10: (1, 0, 2.0 * i)} for i in range(1, 6)])
        self.assertEqual([step() for _ in range(6)][-1], (200.0, True))

    def test_busy_pct_zero_turns_the_guard_off(self):
        """SLOT_LOWCPU_BUSY_PCT=0: a job that uses two cores is never marked, and is not even sampled."""
        tables = [{10: (1, 0, 2.0 * i)} for i in range(6)]
        saved = os.environ.get('SLOT_LOWCPU_BUSY_PCT')
        os.environ['SLOT_LOWCPU_BUSY_PCT'] = '0'
        try:
            step = self.linux_guard(list(tables), limit=None)
        finally:
            if saved is None:
                os.environ.pop('SLOT_LOWCPU_BUSY_PCT')
            else:
                os.environ['SLOT_LOWCPU_BUSY_PCT'] = saved
        self.assertEqual([step() for _ in range(6)], [(None, False)] * 6)
        step = self.linux_guard(list(tables))                 # the same job, guard on: marked
        self.assertEqual([step() for _ in range(6)][-1], (200.0, True))

    def test_the_gate_limit_counts_only_time_the_gate_was_closed(self):
        m = base.load_slot_module()
        reason = ['memory free 2% < 15%']
        m.light_gate_reason = lambda *a: reason[0]
        m.say = lambda text: None
        gate = m.LightGate(0.0, 'lowcpu')                     # queued long ago
        gate.lmax, gate.poll = 100.0, 0.0
        m.time = type('Time', (), {'time': staticmethod(lambda: 0.0)})
        self.assertFalse(gate.open(1000.0))
        self.assertFalse(gate.open(1060.0))
        gate.pause(1060.0)                                   # another job took the seat
        self.assertFalse(gate.open(5000.0))
        self.assertAlmostEqual(gate.waited(5000.0), 60.0)
        self.assertFalse(gate.open(5030.0))
        self.assertTrue(gate.open(5040.0))
        light = m.LightGate(0.0)                             # light lane: still from the queue time
        light.lmax = 100.0
        self.assertTrue(light.open(1000.0))

    def test_without_reaped_children_times_only_growth_counts(self):
        """macOS `ps`: a pid's own CPU time only. A child that ends must not cancel what the others used,
        and a child first seen now counts in full."""
        m = base.load_slot_module()
        clock = [100.0]
        tables = [{10: (1, 0, 1.0), 11: (10, 0, 50.0)},
                  {10: (1, 0, 3.0), 12: (10, 0, 1.0)}]           # 11 ended, 12 is new

        class Time(object):
            monotonic = staticmethod(lambda: clock[0])
        m.time, m.IS_LINUX = Time, False
        m.cpu_stats = lambda: tables.pop(0)
        guard = m.CpuGuard(10)
        guard.limit, guard.window, guard.every = 150.0, 2.0, 2.0
        self.assertFalse(guard.tick())                           # first sample: nothing to compare
        clock[0] += 2.0
        self.assertTrue(guard.tick())                            # (2 + 1) s of CPU in 2 s
        self.assertEqual((guard.pct, guard.busy), (150.0, True))


class TestStats(unittest.TestCase):
    def test_lowcpu_jobs_are_counted_apart_from_heavy(self):
        m = base.load_slot_module()
        now = time.time()

        def job(label, lane, run=400, wait=30):
            return {'label': label, 'cwd': '/u/repo', 'wait_s': wait, 'run_s': run, 'lane': lane, 'weight': lane,
                    'exit': 0, 'uses': 'host', 'ended_at': now - 60}
        rows = [job('integration run', 'lowcpu') for _ in range(3)] + [job('unit tests', 'heavy', run=20)] + \
            [job('lint', 'light', run=2)]
        d = m.build_stats(rows, now - 3600)
        self.assertEqual((d['heavy']['jobs'], d['light']['jobs'], d['lowcpu']['jobs']), (1, 1, 3))
        self.assertEqual(sum(h['jobs'] for h in d['by_hour'].values()), 1)
        quick = [job('device session', 'lowcpu', run=10) for _ in range(4)]
        self.assertEqual(m.build_stats(quick, now - 3600)['light_candidates'], [])
        m.STATUS_COLOR = False
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            m.print_stats(d, 15)
        out = buf.getvalue()
        self.assertIn('5 jobs (1 heavy, 1 light, 3 lowcpu)', out)
        self.assertRegex(out, r'(?m)^\s+lowcpu\s+3\s')
        self.assertRegex(out, r'integration run\s+repo\s+3\s+lowcpu\s')



# ------------------------------------------------------------------------------ in-process twins
# The lowcpu seat and guard decisions above, checked in this process against the state files
# wrappers write (slot_inproc.py). Each test has the name of the end-to-end test it replaced.

import slot_inproc  # noqa: E402


class LowCpuUnit(slot_inproc.InProcess):
    ENV = dict(slot_inproc.InProcess.ENV, SLOT_HEAVY_MAX='1', SLOT_STATUS_VERBOSE='0', SLOT_FAKE_LOAD='1',
               SLOT_FAKE_MEM_PRESSURE='1', SLOT_LOWCPU_SAMPLE='0.2', SLOT_LOWCPU_WINDOW='1.5',
               SLOT_LOWCPU_BUSY_PCT='40')

    def low(self, label, n=1, **kw):
        return self.seat(label, lane='lowcpu', n=n, **kw)

    def lc(self):
        return self.status()['lanes']['lowcpu']

    def eligible(self):
        return [t['label'] for t in self.light('lowcpu')['eligible']]

    def wait_line(self, ticket_path):
        with self.quiet(), self.assertRaises(self.m.WaitTimeout):
            self.m.wait_turn_light(self.st, ticket_path, time.time() + 0.05, lambda s, d: None,
                                   None, lane=self.st.lowcpu)
        return self.said


class TestLaneUnit(LowCpuUnit):
    def test_02_two_seats_and_the_third_waits(self):
        """Replaces TestLane.test_02 (end to end): two lowcpu seats; the third job waits, says why,
        shows in `slot status`, and takes the first seat that frees."""
        self.low('W1', n=1, age=2.0)
        self.low('W2', n=2, age=1.0)
        w3 = self.ticket('W3', lane='lowcpu')
        self.assertRegex(self.wait_line(w3), r'\(waiting: 2 lowcpu jobs running \(max 2\)\)')
        lc = self.lc()
        self.assertEqual((lc['running'], lc['lowcpu_max'], lc['lowcpu_max_src']), (2, 2, 'default'))
        self.assertEqual([q['label'] for q in lc['queue']], ['W3'])
        out = self.status_text()
        for s in ('lowcpu 2/2 busy', 'LOWCPU QUEUE · 1 waiting', '2 lowcpu jobs running'):
            self.assertIn(s, out)
        verbose = self.status_text(verbose=True)
        for s in ("lowcpu holder: 'W1'", "lowcpu holder 2: 'W2'",
                  'lowcpu lane: 2 running, lowcpu max 2 (default)'):
            self.assertIn(s, verbose)
        self.end_seat('lowcpu', 1)
        self.assertEqual(self.eligible(), ['W3'])

    def test_03_kill_switch_one_seat(self):
        """Replaces TestLane.test_03 (end to end): lowcpu_max=1 in the file leaves one lowcpu seat."""
        self.write_state('lowcpu_max', '1\n')
        self.low('W1')
        w2 = self.ticket('W2', lane='lowcpu')
        self.assertEqual(self.eligible(), [])
        self.assertIn('lowcpu_max=1, file ', self.wait_line(w2))
        self.end_seat('lowcpu')
        self.assertEqual(self.eligible(), ['W2'])


class TestGuardUnit(LowCpuUnit):
    def test_22_heavy_max_two_leaves_room_for_one_heavy_job_beside_a_busy_one(self):
        """Replaces TestGuard.test_22 (end to end): with SLOT_HEAVY_MAX=2 a busy lowcpu job takes one
        of the two heavy places: one heavy job starts beside it, a second waits."""
        self.env(SLOT_HEAVY_MAX='2')
        self.low('B', cpu_busy=True, cpu_pct=95.0)
        self.ticket('H1', uses='host')
        self.assertEqual(self.heavy()['chosen']['label'], 'H1')
        os.close(self.fds.pop())                                 # H1 starts
        self.seat('H1', uses='host')
        self.assertTrue(self.lc()['holders'][0]['cpu_busy'])
        self.ticket('H2', uses='host')
        d = self.heavy()
        self.assertIsNone(d['chosen'])
        self.assertRegex(d['reason'], r"the lowcpu job 'B' is using the processor: it counts as a heavy job "
                                      r"\(heavy_max=2")

    def test_23_the_mark_clears_and_the_lane_opens_when_the_job_calms_down(self):
        """Replaces TestGuard.test_23 (end to end): the processor guard marks a job that uses the CPU
        and clears the mark once it calms down; while marked no lowcpu job joins it, after that the
        free seat opens."""
        clock = [100.0]
        tables = [{10: (1, 0, float(i))} for i in range(3)] + [{10: (1, 0, 2.0)}] * 3   # busy, then calm

        class Time(object):
            monotonic = staticmethod(lambda: clock[0])
        with mock.patch.object(self.m, 'time', Time), mock.patch.object(self.m, 'IS_LINUX', False), \
                mock.patch.object(self.m, 'cpu_stats', lambda: tables.pop(0)):
            guard = self.m.CpuGuard(10)
            guard.window, guard.every = 2.0, 1.0
            marks = []
            for _ in range(6):
                guard.tick()
                marks.append(guard.busy)
                clock[0] += 1.0
        self.assertEqual(marks, [False, False, True, True, False, False])
        h = self.low('B', cpu_busy=True, cpu_pct=100.0)
        w = self.ticket('W', lane='lowcpu')
        self.assertEqual(self.eligible(), [])
        self.assertIn('no new lowcpu job starts', self.wait_line(w))
        h.update(cpu_busy=False, cpu_pct=0.0)                    # the wrapper clears the mark
        self.m.atomic_write_json(self.st.lowcpu.seats[0].holderpath, h)
        self.assertEqual(self.eligible(), ['W'])


if __name__ == '__main__':
    unittest.main()

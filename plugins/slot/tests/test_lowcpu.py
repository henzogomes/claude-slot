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


class LowCpu(base.SlotTestCase):
    def env(self, **extra):
        e = base.SlotTestCase.env(self)
        for k in ('SLOT_FAKE_LOAD', 'SLOT_FAKE_MEM_FREE_PCT', 'SLOT_LIGHT_MEM_FREE_PCT', 'SLOT_HEAVY_MAX',
                  'SLOT_LOWCPU_MAX', 'SLOT_LOWCPU_BUSY_PCT', 'SLOT_LOWCPU_WINDOW', 'SLOT_LOWCPU_SAMPLE',
                  'SLOT_LIGHT_GATE_POLL', 'CLAUDE_PID', 'CLAUDE_CODE_SESSION_ID'):
            e.pop(k, None)
        e.update(SLOT_HEAVY_MAX='1', SLOT_METER='0', SLOT_KEEP_AWAKE='0', SLOT_STATUS_VERBOSE='0',
                 SLOT_FAKE_LOAD='1',                         # not this machine's load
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

    def test_05_capacity_env_wins_and_bad_values_count_as_one(self):
        m = base.load_slot_module()

        class St(object):
            lowcpu_max_path = os.path.join(self.tmp, 'lowcpu_max')
        saved = os.environ.pop('SLOT_LOWCPU_MAX', None)
        try:
            self.assertEqual(m.lowcpu_capacity(St()), (2, 'default'))
            for text, want in (('0', 0), ('1', 1), ('9', 2), ('-3', 0), ('banana', 1)):
                with open(St.lowcpu_max_path, 'w') as f:
                    f.write(text)
                self.assertEqual(m.lowcpu_capacity(St())[0], want, text)
            os.environ['SLOT_LOWCPU_MAX'] = '2'
            self.assertEqual(m.lowcpu_capacity(St()), (2, 'env SLOT_LOWCPU_MAX'))
        finally:
            os.environ.pop('SLOT_LOWCPU_MAX', None)
            if saved is not None:
                os.environ['SLOT_LOWCPU_MAX'] = saved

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

    def test_10_a_busy_lowcpu_job_holds_the_heavy_lane(self):
        self.busy_case(BUSY)

    @unittest.skipUnless(sys.platform.startswith('linux'), 'reaped-children CPU times are read from /proc')
    def test_11_short_lived_children_count(self):
        self.busy_case(CHURN)

    def test_12_a_waiting_job_is_never_marked(self):
        a = self.low('W')
        self.wait_event('S', 'W')
        time.sleep(3)                                      # two windows
        self.assertFalse(self.lc(self.status('--json'))['holders'][0]['cpu_busy'])
        h = self.run_flag('H')
        self.wait_event('S', 'H', timeout=15)
        self.release('W')
        self.release('H')
        self.finish_all(a, h)
        self.assertNotIn('using the processor', self.err_text(self.err_path('W')))

    def test_13_busy_pct_zero_turns_the_guard_off(self):
        env = self.env(SLOT_LOWCPU_BUSY_PCT='0')
        a = self.py_job('B', BUSY, env=env)
        time.sleep(3)
        h = self.run_flag('H', env=env)
        self.wait_event('S', 'H', timeout=15)
        self.release('B')
        self.release('H')
        self.finish_all(a, h)

    def test_14_a_leftover_busy_record_without_its_lock_blocks_nothing(self):
        self.write_state('holder-lowcpu.json', json.dumps(
            {'pid': os.getpid(), 'token': 'x', 'label': 'leftover', 'cpu_busy': True}))
        h = self.run_flag('H')
        self.wait_event('S', 'H', timeout=15)
        self.release('H')
        self.finish_all(h)


class TestGuardMath(unittest.TestCase):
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


if __name__ == '__main__':
    unittest.main()

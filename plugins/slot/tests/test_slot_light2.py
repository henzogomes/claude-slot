"""Tests for slot v4: "1 heavy + 2 light" and the light seat release (2026-11-19).

Run (sandbox state dirs only, never the live queue), through the machine-wide queue:
  cd plugins/slot/tests && TMPDIR=<scratch dir> python3 -m unittest -v test_slot_light2

Reuses the harness of test_slot_v2_light2.py (same folder). Every test uses a fresh temp
SLOT_STATE_DIR under $TMPDIR. Processes are only signalled by the exact PID / PGID the test
captured (harness cleanup); nothing kills by name or pattern.
"""
import json
import os
import signal
import sys
import time
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))   # import the harness from THIS folder only
import test_slot_v2_light2 as base  # noqa: E402

SLOT = base.SLOT
HERE = os.path.dirname(os.path.abspath(__file__))
SLOT_V3 = os.path.join(HERE, 'fixtures', 'slot_v3')    # frozen copy of the installed v3 script

HELPERS = ('status', 'wait_status', 'intervals', 'finish_all', 'run_job', 'light_queue_files',
           'wait_light_queue')

TS = 'ts() { perl -MTime::HiRes=time -e "printf q(%.3f), time"; }; '

# A light job P whose child queues on slot WITHOUT SLOT_HELD (not re-entrant), so it really
# waits. $0 slot, $1 job script, $2 events, $3 nested flag, $4 own flag ('' = none),
# $5 nested weight, $6 nested label.
PARENT_SCRIPT = (
    TS + 'echo "S P $(ts)" >> "$2"; '
    'env -u SLOT_HELD "$0" run --weight "$5" --label "$6" -- sh -c "$1" job "$6" "$2" "$3" ""; '
    'rc=$?; '
    'if [ -n "$4" ]; then while [ ! -e "$4" ]; do sleep 0.1; done; fi; '
    'echo "E P $(ts)" >> "$2"; exit $rc'
)


class Light2(base.SlotTestCase):
    def env(self, **extra):
        e = base.SlotTestCase.env(self)
        for k in ('SLOT_FAKE_LOAD', 'SLOT_FAKE_MEM_FREE_PCT', 'SLOT_LIGHT_LOAD_MAX',
                  'SLOT_LIGHT_MEM_FREE_PCT', 'SLOT_LIGHT_MAX_SECONDS', 'SLOT_LIGHT_GATE_POLL',
                  'SLOT_HEAVY_MAX', 'SLOT_PAIR_LOAD_MAX', 'SLOT_HEAD_PROTECT_SECONDS',
                  'SLOT_FAKE_MEM_PRESSURE', 'SLOT_LIGHT_MAX', 'SLOT_PARK_POLL'):
            e.pop(k, None)
        # deterministic probes; the heavy lane runs one job at a time, as on the live machine
        e.update(SLOT_FAKE_LOAD='1', SLOT_FAKE_MEM_PRESSURE='1', SLOT_PAIR_LOAD_MAX='11',
                 SLOT_HEAVY_MAX='1', SLOT_PARK_POLL='0.2')
        # the 2026-12-10 defaults (no load checks, shortest-job-first, automatic light lane) are
        # off here: these suites test the earlier queue semantics
        e.update(SLOT_HEAVY_LOAD_CHECK='1', SLOT_LIGHT_LOAD_CHECK='1', SLOT_SJF='0', SLOT_AUTO_LIGHT='0')
        e.update(extra)
        return e

    def light(self, ident, opts=(), env=None, binary=None, pidfile=None):
        return self.run_flag(ident, opts=['--weight', 'light'] + list(opts), env=env, binary=binary,
                             pidfile=pidfile)

    def parent(self, nested_flag, own_flag='', weight='heavy', label='N', env=None, plabel='P'):
        args = ['run', '--weight', 'light', '--label', plabel, '--', 'sh', '-c', PARENT_SCRIPT,
                SLOT, base.FLAG_JOB_SCRIPT, self.events, nested_flag, own_flag, weight, label]
        return self.slotb(SLOT, *args, env=env)

    def not_started(self, ident, secs=2.5):
        time.sleep(secs)
        self.assertFalse(self.has_event('S', ident), '%s started: %s' % (ident, self.read_events()))

    def overlapped(self, a, b):
        iv = self.intervals()
        return iv[a]['S'] < iv[b]['E'] and iv[b]['S'] < iv[a]['E']

    def lt(self, data):
        return data['lanes']['light']

    def atomic_write(self, path, text):
        tmp = path + '.tmp'
        with open(tmp, 'w') as f:
            f.write(text)
        os.rename(tmp, path)

    def max_overlap(self, prefix):
        iv = dict((k, v) for k, v in self.intervals().items() if k.startswith(prefix))
        best = 0
        for t in sorted(v['S'] for v in iv.values()):
            best = max(best, sum(1 for v in iv.values() if v['S'] <= t < v['E']))
        return best


for _n in HELPERS:
    setattr(Light2, _n, base.TestSlotV2.__dict__[_n])


class TestTwoLightSeats(Light2):
    def test_01_two_light_jobs_run_together(self):
        a = self.light('L1')
        self.wait_event('S', 'L1')
        b = self.light('L2')
        self.wait_event('S', 'L2', timeout=15)
        data = self.status('--json')
        lt = self.lt(data)
        self.assertEqual(sorted(h['label'] for h in lt['holders']), ['L1', 'L2'])
        self.assertEqual(sorted(h['seat'] for h in lt['holders']), [1, 2])
        self.assertEqual(lt['holder']['label'], 'L1')               # legacy key = oldest holder
        self.assertEqual((lt['running'], lt['light_max'], lt['light_max_src']), (2, 2, 'default'))
        self.assertEqual(set(data), {'holder', 'queue', 'overdue', 'state_dir', 'lanes', 'locks', 'version', 'stale_hooks'})
        out = self.status()
        for s in ("light holder: 'L1'", "light holder 2: 'L2'", 'seat 2',
                  'light lane: 2 running, light max 2 (default), 0 parked'):
            self.assertIn(s, out)
        self.release('L1')
        self.release('L2')
        self.finish_all(a, b)
        self.assertTrue(self.overlapped('L1', 'L2'))
        log = {r['label']: r for r in self.read_log()}
        self.assertEqual(sorted([log['L1']['light_seat'], log['L2']['light_seat']]), [1, 2])
        self.assertEqual((log['L1']['light_max'], log['L1']['seat_released']), (2, False))

    def test_02_a_third_light_job_waits(self):
        a = self.light('L1')
        self.wait_event('S', 'L1')
        b = self.light('L2')
        self.wait_event('S', 'L2', timeout=15)
        c, errp = self.slot_err('run', '--weight', 'light', '--label', 'L3', '--', 'sh', '-c',
                                base.FLAG_JOB_SCRIPT, 'job', 'L3', self.events, self.flag('L3'), '')
        self.wait_light_queue(1)
        self.wait_text(errp, r"queued #1 \(0 ahead\) \[light lane\] behind 'L1' running \d+s and "
                             r"'L2' running \d+s \(waiting: 2 light jobs running \(max 2\)\)")
        self.assertFalse(self.has_event('S', 'L3'))
        self.assertEqual(self.lt(self.status('--json'))['waiting'], '2 light jobs running (max 2)')
        self.release('L1')
        self.wait_event('S', 'L3', timeout=15)                       # takes the freed seat
        self.assertIsNone(b.poll())
        self.release('L2')
        self.release('L3')
        self.finish_all(a, b)
        self.assertEqual(c.wait(timeout=30), 0)
        self.assertTrue(self.overlapped('L2', 'L3'))
        self.assertFalse(self.overlapped('L1', 'L3'))
        self.assertEqual({r['label']: r['light_seat'] for r in self.read_log()}['L3'], 1)

    def test_03_one_heavy_plus_two_light_run_together(self):
        h = self.run_flag('H')
        self.wait_event('S', 'H')
        a = self.light('L1')
        b = self.light('L2')
        self.wait_event('S', 'L1', timeout=15)
        self.wait_event('S', 'L2', timeout=15)
        x = self.run_job('H2', 0.1)                                  # heavy lane still one at a time
        self.wait_queue(1)
        data = self.status('--json')
        self.assertEqual((data['lanes']['heavy']['running'], self.lt(data)['running']), (1, 2))
        self.not_started('H2', 1.0)
        for k in ('H', 'L1', 'L2'):
            self.release(k)
        self.finish_all(h, a, b, x)
        self.assertTrue(self.overlapped('H', 'L1') and self.overlapped('H', 'L2')
                        and self.overlapped('L1', 'L2'))
        self.assertFalse(self.overlapped('H', 'H2'))

    def test_04a_light_max_file_restores_single_light(self):
        km = os.path.join(self.state, 'light_max')
        a = self.light('L1')
        self.wait_event('S', 'L1')
        self.atomic_write(km, '1\n')
        b = self.light('L2')
        self.wait_light_queue(1)
        self.waits('L2', r'light_max=1, file ')
        lt = self.lt(self.status('--json'))
        self.assertEqual((lt['light_max'], lt['running']), (1, 1))
        self.assertIn('a light job is running (light_max=1, file ', lt['waiting'])
        self.assertIn('light max 1 (file ', self.status())
        os.unlink(km)                                                 # switch off: L2 starts now
        self.wait_event('S', 'L2', timeout=15)
        self.assertIsNone(a.poll())
        self.release('L1')
        self.release('L2')
        self.finish_all(a, b)
        log = {r['label']: r for r in self.read_log()}
        self.assertEqual((log['L1']['light_max'], log['L2']['light_max']), (2, 2))

    def test_04b_kill_switch_env_wins_and_invalid_file_counts_as_one(self):
        """The heavy and light seat counts (lowcpu: test_lowcpu test_05). The env var wins over the
        file, both ways; a value that is not a number fails safe to one seat; the top is two."""
        m = base.load_slot_module()
        for lane, default in (('heavy', 1), ('light', 2)):
            var = 'SLOT_%s_MAX' % lane.upper()
            path = os.path.join(self.tmp, lane + '_max')
            st = type('St', (), {lane + '_max_path': path})()
            capacity = getattr(m, lane + '_capacity')
            saved = os.environ.pop(var, None)
            try:
                self.assertEqual(capacity(st), (default, 'default'), lane)
                for text, want in (('1', 1), ('2', 2), ('9', 2), ('0', 1), ('garbage', 1), ('inf', 1)):
                    with open(path, 'w') as f:
                        f.write(text)
                    self.assertEqual(capacity(st)[0], want, (lane, text))
                self.assertEqual(capacity(st)[1], 'file %s (invalid)' % path)
                with open(path, 'w') as f:
                    f.write('1')
                os.environ[var] = '2'
                self.assertEqual(capacity(st), (2, 'env ' + var))
                with open(path, 'w') as f:
                    f.write('2')
                os.environ[var] = '1'
                self.assertEqual(capacity(st), (1, 'env ' + var))
            finally:
                os.environ.pop(var, None)
                if saved is not None:
                    os.environ[var] = saved

    @unittest.skipUnless(os.path.exists(SLOT_V3), 'v3 fixture missing')
    def test_05_old_format_light_ticket_blocks_the_second_seat(self):
        a = self.light('L1')                                          # v4 holder, seat 1
        self.wait_event('S', 'L1')
        o = self.light('O', binary=SLOT_V3)                           # real v3 waiter (v3 ticket)
        self.wait_light_queue(1)
        n = self.light('N')                                           # v4 waiter behind it
        self.wait_light_queue(2)
        self.waits('N')                                               # seat 2 is free but off
        self.not_started('O', 0.1)
        lt = self.lt(self.status('--json'))
        self.assertEqual([(q['label'], q['old_ticket']) for q in lt['queue']],
                         [('O', True), ('N', False)])
        self.assertIn('old-format (pre-v4) light ticket queued', lt['waiting'])
        self.assertIn('(pre-v4 ticket)', self.status())
        self.release('L1')
        self.wait_event('S', 'O', timeout=15)                         # v3 waiter takes seat 1
        self.wait_event('S', 'N', timeout=15)                         # its ticket gone: seat 2 opens
        lt = self.lt(self.status('--json'))
        self.assertEqual(sorted((h['label'], h['seat']) for h in lt['holders']),
                         [('N', 2), ('O', 1)])
        self.release('O')
        self.release('N')
        self.finish_all(a, o, n)
        self.assertFalse(self.overlapped('L1', 'O'))
        self.assertFalse(self.overlapped('L1', 'N'))
        self.assertTrue(self.overlapped('O', 'N'))
        log = {r['label']: r for r in self.read_log()}
        self.assertEqual((log['O']['v'], log['N']['v'], log['N']['light_seat']), (3, 4, 2))

    @unittest.skipUnless(os.path.exists(SLOT_V3), 'v3 fixture missing')
    def test_05b_v4_waiter_queued_behind_a_v3_holder(self):
        o = self.light('O', binary=SLOT_V3)                           # v3 holder in seat 1
        self.wait_event('S', 'O')
        n = self.light('N')
        self.wait_event('S', 'N', timeout=15)                         # v4 uses seat 2 next to it
        o2 = self.light('O2', binary=SLOT_V3)                         # a v3 waiter: seat 1 only
        self.wait_light_queue(1)
        self.not_started('O2', 1.0)
        self.release('O')
        self.wait_event('S', 'O2', timeout=15)
        for k in ('N', 'O2'):
            self.release(k)
        self.finish_all(o, n, o2)
        self.assertTrue(self.overlapped('O', 'N'))
        self.assertTrue(self.overlapped('N', 'O2'))


class TestSeatRelease(Light2):
    def test_06_child_heavy_ticket_releases_the_light_seat(self):
        env = self.env(SLOT_LIGHT_MAX='1')            # one light seat: release must be visible
        h = self.run_flag('H', env=env)                               # heavy lane busy
        self.wait_event('S', 'H')
        p = self.parent(self.flag('N'), env=env)
        self.wait_event('S', 'P')
        self.wait_queue(1)                                            # N queued on the heavy lane
        # wait for the settled state: the parked entry can appear one status read before the seat count drops
        data = self.wait_status(lambda d: self.lt(d)['parked'] and self.lt(d)['running'] == 0, env=env)
        lt = self.lt(data)
        self.assertEqual((lt['running'], lt['holder']), (0, None))
        self.assertEqual((lt['parked'][0]['label'], lt['parked'][0]['seat_was'],
                          lt['parked'][0]['parked_by']), ('P', 1, ['N']))
        out = self.status(env=env)
        self.assertIn("light parked: 'P'", out)
        self.assertIn("while 'N' waits on slot", out)
        l2 = self.run_job('L2', 0.2, opts=['--weight', 'light'], env=env)
        self.wait_event('E', 'L2', timeout=15)                        # ran while P is parked
        self.assertIsNone(h.poll())
        self.assertIsNone(p.poll())
        self.release('H')
        self.wait_event('S', 'N', timeout=15)
        self.release('N')
        rc, _, err = self.finish(p)
        self.assertEqual(rc, 0, err)
        self.assertIn('light seat 1 released while', err)
        self.finish_all(h, l2)
        log = {r['label']: r for r in self.read_log()}
        self.assertEqual((log['P']['seat_released'], log['P']['released_n']), (True, 1))
        self.assertGreater(log['P']['parked_s'], 0.5)
        self.assertEqual(log['N']['light_parent'], 'P')
        self.assertIsNone(log['L2']['light_parent'])
        self.assertFalse(log['P']['overrun'])
        rc, out, _ = self.finish(self.slot('log', env=env))
        self.assertIn('released=', out)
        self.assertIn('freed-light-seat-of=P', out)
        iv = self.intervals()
        self.assertLess(iv['L2']['E'], iv['H']['E'])
        self.assertTrue(self.overlapped('P', 'L2'))
        self.assertEqual(os.listdir(os.path.join(self.state, 'light-park')), [])

    def test_07_parked_job_takes_its_seat_back_at_the_head(self):
        env = self.env(SLOT_LIGHT_MAX='1')
        h = self.run_flag('H', env=env)
        self.wait_event('S', 'H')
        p = self.parent(self.flag('N'), own_flag=self.flag('P'), env=env)
        self.wait_queue(1)
        self.wait_status(lambda d: self.lt(d)['parked'], env=env)
        l2 = self.light('L2', env=env)                                # takes the released seat
        self.wait_event('S', 'L2', timeout=15)
        l3 = self.light('L3', env=env)                                # queued behind L2
        self.wait_light_queue(1)
        self.release('H')
        self.wait_event('S', 'N', timeout=15)
        self.release('N')
        self.wait_event('E', 'N', timeout=15)
        # P's child is done with slot but P still runs: it wants its seat back, ahead of L3
        data = self.wait_status(lambda d: any(q.get('resume') for q in self.lt(d)['queue']), env=env)
        self.assertEqual([q['label'] for q in self.lt(data)['queue']], ['P', 'L3'])
        self.assertIn('RESUME', self.status(env=env))
        self.release('L2')
        data = self.wait_status(lambda d: self.lt(d)['holder'] and
                                self.lt(d)['holder']['label'] == 'P', env=env)
        self.assertEqual(self.lt(data)['parked'], [])
        self.assertEqual([q['label'] for q in self.lt(data)['queue']], ['L3'])
        self.not_started('L3', 1.0)
        self.release('P')
        self.wait_event('S', 'L3', timeout=15)
        self.release('L3')
        rc, _, err = self.finish(p)
        self.assertEqual(rc, 0, err)
        self.assertIn('light seat 1 taken back', err)
        self.finish_all(h, l2, l3)
        iv = self.intervals()
        self.assertLessEqual(iv['P']['E'], iv['L3']['S'])
        log = {r['label']: r for r in self.read_log()}
        self.assertEqual(log['P']['released_n'], 1)

    def test_08a_reentrant_nested_calls_never_queue_or_park(self):
        env = self.env(SLOT_LIGHT_MAX='1')
        h = self.run_flag('H', env=env)                               # heavy lane busy
        self.wait_event('S', 'H')
        m1, m2 = os.path.join(self.tmp, 'n1'), os.path.join(self.tmp, 'n2')
        p = self.slot('run', '--weight', 'light', '--label', 'outer', '--', 'sh', '-c',
                      '"$0" run --label inner1 -- sh -c "echo x > $1"; '
                      '"$0" run --weight light --label inner2 -- sh -c "echo x > $2"; echo outer-done',
                      SLOT, m1, m2, env=env)
        rc, out, err = self.finish(p, timeout=30)    # would hang behind H if SLOT_HELD were ignored
        self.assertEqual(rc, 0, err)
        self.assertIn('outer-done', out)
        self.assertNotIn('released', err)
        self.assertTrue(os.path.exists(m1) and os.path.exists(m2))
        self.assertIsNone(h.poll())
        self.release('H')
        self.finish_all(h)
        self.assertEqual(sorted(r['label'] for r in self.read_log()), ['H', 'outer'])

    def test_08b_non_reentrant_nested_light_call_no_longer_deadlocks(self):
        # light_max 1, child queues on the LIGHT lane without SLOT_HELD: before v4 it waited
        # forever for the seat its own parent held. Now the parent parks, the child runs.
        env = self.env(SLOT_LIGHT_MAX='1')
        p = self.parent(self.flag('N'), weight='light', env=env)
        self.wait_event('S', 'N', timeout=20)
        lt = self.lt(self.status('--json', env=env))
        self.assertEqual([h['label'] for h in lt['holders']], ['N'])
        self.assertEqual([x['label'] for x in lt['parked']], ['P'])
        self.release('N')
        rc, _, err = self.finish(p, timeout=30)
        self.assertEqual(rc, 0, err)
        log = {r['label']: r for r in self.read_log()}
        self.assertEqual((log['N']['light_parent'], log['P']['released_n']), ('P', 1))

    def test_08c_parked_job_stays_reentrant(self):
        env = self.env(SLOT_LIGHT_MAX='1')
        h = self.run_flag('H', env=env)
        self.wait_event('S', 'H')
        m = os.path.join(self.tmp, 'm')
        # P: a non-re-entrant heavy child (parks P), then, still parked, a re-entrant call
        script = ('env -u SLOT_HELD "$0" run --label N -- sh -c "sleep 0.1" & '
                  'while [ ! -e "$2" ]; do sleep 0.1; done; '
                  '"$0" run --weight light --label R -- sh -c "echo x > $1"; wait')
        p = self.slot('run', '--weight', 'light', '--label', 'P', '--', 'sh', '-c', script,
                      SLOT, m, self.flag('go'), env=env)
        self.wait_status(lambda d: self.lt(d)['parked'], env=env)
        self.release('go')
        self.wait_for_file(m)                        # re-entrant call ran while P was parked
        self.release('H')
        rc, _, err = self.finish(p, timeout=30)
        self.assertEqual(rc, 0, err)
        self.finish_all(h)
        self.assertNotIn('R', [r['label'] for r in self.read_log()])

    def test_08d_dead_parked_record_and_dead_request_are_ignored(self):
        env = self.env(SLOT_LIGHT_MAX='1')
        h = self.run_flag('H', env=env)
        self.wait_event('S', 'H')
        p = self.parent(self.flag('N'), env=env)
        self.wait_status(lambda d: self.lt(d)['parked'], env=env)
        os.kill(p.pid, signal.SIGKILL)                                # exact PID: parked wrapper
        p.wait()
        lt = self.lt(self.status('--json', env=env))
        self.assertEqual(lt['parked'], [])                            # dead owner: ignored
        self.finish_all(self.run_job('L2', 0.1, opts=['--weight', 'light'], env=env))
        self.release('H')
        self.release('N')
        self.finish_all(h)
        self.wait_event('E', 'N')            # the orphaned child group finishes on its own
        self.wait_event('E', 'P')


class TestGateAndInvariants(Light2):
    def test_09_exit_codes_pass_through(self):
        a = self.slot('run', '--weight', 'light', '--', 'sh', '-c', 'sleep 0.1; exit 5')
        b = self.slot('run', '--weight', 'light', '--', 'sh', '-c', 'sleep 0.1; exit 7')
        self.assertEqual((self.finish(a)[0], self.finish(b)[0]), (5, 7))
        # a parked job returns its own command's code (here the nested child's code)
        env = self.env(SLOT_LIGHT_MAX='1')
        h = self.run_flag('H', env=env)
        self.wait_event('S', 'H')
        p = self.slot('run', '--weight', 'light', '--label', 'P', '--', 'sh', '-c',
                      'env -u SLOT_HELD "$0" run --label N -- sh -c "exit 9"', SLOT, env=env)
        self.wait_status(lambda d: self.lt(d)['parked'], env=env)
        self.release('H')
        self.assertEqual(self.finish(p)[0], 9)
        self.finish_all(h)
        # SIGTERM to a seat-2 holder: 143, child group terminated, seat freed
        l1 = self.light('L1')
        self.wait_event('S', 'L1')
        pidfile = os.path.join(self.tmp, 'l2.pid')
        l2 = self.light('L2', pidfile=pidfile)
        self.wait_for_file(pidfile)
        lt = self.lt(self.status('--json'))
        self.assertEqual(sorted(x['seat'] for x in lt['holders']), [1, 2])
        os.kill(l2.pid, signal.SIGTERM)                               # exact PID
        self.assertEqual(l2.wait(timeout=20), 143)
        self.release('L1')
        self.finish_all(l1)
        # --max-wait while both seats are busy: 124, CMD not run, ticket gone
        x = self.light('X1')
        y = self.light('X2')
        self.wait_event('S', 'X1')
        self.wait_event('S', 'X2', timeout=15)
        marker = os.path.join(self.tmp, 'must-not-exist')
        z = self.slot('run', '--weight', 'light', '--max-wait', '0.3', '--', 'sh', '-c',
                      'echo > "$0"', marker)
        self.assertEqual(self.finish(z)[0], 124)
        self.assertFalse(os.path.exists(marker))
        self.assertEqual(self.light_queue_files(), [])
        self.release('X1')
        self.release('X2')
        self.finish_all(x, y)
        # usage errors and missing commands are unchanged
        self.assertEqual(self.finish(self.slot('run', '--weight', 'light', '--',
                                               '/nonexistent/x'))[0], 127)

    def test_10a_a_gated_ticket_holds_no_seat(self):
        loadf = os.path.join(self.tmp, 'load')
        self.atomic_write(loadf, '99')
        env = self.env(SLOT_LOAD_MAX_SECONDS='600', SLOT_LIGHT_LOAD_MAX='5',
                       SLOT_LIGHT_GATE_POLL='0.2', SLOT_FAKE_LOAD=loadf,
                       SLOT_FAKE_MEM_FREE_PCT='80')
        p, errp = self.slot_err('run', '--weight', 'light', '--label', 'G', '--',
                                *self.job('G', 0.1), env=env)
        self.wait_text(errp, r'slot: light lane gated: load 99\.0 >= 5\.0')
        lt = self.lt(self.status('--json', env=env))
        self.assertEqual((lt['holder'], lt['running'], len(lt['queue'])), (None, 0, 1))
        self.assertIn('light lane gated: load 99.0 >= 5.0 (no seat held)', lt['waiting'])
        self.atomic_write(loadf, '0.2')
        self.assertEqual(p.wait(timeout=30), 0)
        rec = self.read_log()[-1]
        self.assertGreater(rec['gate_wait_s'], 0.1)
        rc, out, _ = self.finish(self.slot('log', env=env))
        self.assertIn('gated=', out)

    def test_10b_gate_timer_counts_from_queue_time_so_waits_do_not_stack(self):
        env = self.env(SLOT_LOAD_MAX_SECONDS='2', SLOT_LIGHT_LOAD_MAX='5',
                       SLOT_LIGHT_GATE_POLL='0.2', SLOT_FAKE_LOAD='99',
                       SLOT_FAKE_MEM_FREE_PCT='80', SLOT_LIGHT_MAX='1')
        t0 = time.time()
        ps = [self.run_job('G%d' % i, 0.2, opts=['--weight', 'light'], env=env) for i in range(3)]
        self.finish_all(*ps)
        took = time.time() - t0
        self.assertGreaterEqual(took, 2.0)
        self.assertLess(took, 5.5)            # v3 stacked them: ~3 x 2 s of gate wait + runs
        self.assertEqual(self.max_overlap('G'), 1)

    def test_11_crowd_never_more_than_two_light_and_one_heavy(self):
        ps = []
        for i in range(8):
            ps.append(self.run_job('L%d' % i, 0.4 + 0.1 * (i % 3), opts=['--weight', 'light']))
            if i % 4 == 0:
                ps.append(self.run_job('H%d' % i, 0.6))
        for p in ps:
            rc, _, err = self.finish(p, timeout=120)
            self.assertEqual(rc, 0, err)
        self.assertEqual(self.max_overlap('L'), 2)
        self.assertEqual(self.max_overlap('H'), 1)
        seats = [r['light_seat'] for r in self.read_log() if r['lane'] == 'light']
        self.assertEqual(sorted(set(seats)), [1, 2])

    def test_12_status_json_and_log_fields(self):
        a = self.light('L1', opts=['--est', '9'])
        self.wait_event('S', 'L1')
        b = self.light('L2')
        self.wait_event('S', 'L2', timeout=15)
        c = self.run_job('L3', 0.1, opts=['--weight', 'light', '--urgent'])
        self.wait_light_queue(1)
        data = self.status('--json')
        json.dumps(data)
        lt = self.lt(data)
        self.assertTrue(set(lt) >= {'holder', 'queue', 'overrun', 'holders', 'light_max',
                                    'light_max_src', 'running', 'unregistered_seats', 'parked',
                                    'waiting'})
        self.assertEqual((lt['queue'][0]['label'], lt['queue'][0]['urgent'],
                          lt['queue'][0]['resume'], lt['queue'][0]['old_ticket']),
                         ('L3', True, False, False))
        for k in ('label', 'pid', 'seat', 'weight', 'lane', 'parked_s', 'overrun', 'preflight'):
            self.assertIn(k, lt['holders'][1])
        self.release('L1')
        self.release('L2')
        self.finish_all(a, b, c)
        for r in self.read_log():
            for k in ('ts', 'label', 'class', 'cwd', 'pid', 'queued_at', 'started_at', 'ended_at',
                      'wait_s', 'run_s', 'exit', 'cmd', 'weight', 'urgent', 'lane', 'overrun',
                      'uses', 'v', 'seat', 'light_parent', 'light_seat', 'light_max',
                      'gate_wait_s', 'seat_released', 'released_n', 'parked_s'):
                self.assertIn(k, r)
            self.assertEqual(r['v'], 4)
        rc, out, _ = self.finish(self.slot('log'))
        self.assertIn('seat=L2', out)
        rc, out, _ = self.finish(self.slot('--help'))
        for word in ('LIGHT LANE v4', 'holder-light2.lock', 'admit-light.lock', 'light_max',
                     'SLOT_LIGHT_MAX ', 'SLOT_PARK_POLL', 'light-park/', 'resume ticket'):
            self.assertIn(word, out)



# ------------------------------------------------------------------------------ in-process twins
# The light seat decisions above, checked in this process against the state files wrappers write
# (slot_inproc.py). Each test has the name of the end-to-end test it replaced.

import slot_inproc  # noqa: E402


class Light2Unit(slot_inproc.InProcess):
    ENV = dict(slot_inproc.InProcess.ENV, SLOT_FAKE_LOAD='1', SLOT_FAKE_MEM_PRESSURE='1',
               SLOT_PAIR_LOAD_MAX='11', SLOT_HEAVY_MAX='1', SLOT_PARK_POLL='0.2')

    def eligible(self, lane='light'):
        return [t['label'] for t in self.light(lane)['eligible']]

    def lt(self):
        return self.status()['lanes']['light']

    def wait_line(self, ticket_path, lane='light'):
        """What a waiting wrapper says about this ticket after its first look at the queue."""
        with self.quiet(), self.assertRaises(self.m.WaitTimeout):
            self.m.wait_turn_light(self.st, ticket_path, time.time() + 0.05, lambda s, d: None,
                                   None, lane=self.st.lane(lane))
        return self.said


class TestTwoLightSeatsUnit(Light2Unit):
    def test_02_a_third_light_job_waits(self):
        """Replaces TestTwoLightSeats.test_02 (end to end): with both light seats taken a third light
        job waits and says why; it takes the first seat that frees."""
        self.seat('L1', lane='light', n=1, age=2.0)
        self.seat('L2', lane='light', n=2, age=1.0)
        l3 = self.ticket('L3', lane='light')
        d = self.light()
        self.assertEqual((d['eligible'], d['reason']), ([], '2 light jobs running (max 2)'))
        self.assertRegex(self.wait_line(l3), r"queued #1 \(0 ahead\) \[light lane\] behind 'L1' running \d+s and "
                                             r"'L2' running \d+s \(waiting: 2 light jobs running \(max 2\)\)")
        self.assertEqual(self.lt()['waiting'], '2 light jobs running (max 2)')
        self.end_seat('light', 1)
        d = self.light()
        self.assertEqual(([t['label'] for t in d['eligible']], [x.n for x in d['free']]), (['L3'], [1]))

    def test_03_one_heavy_plus_two_light_run_together(self):
        """Replaces TestTwoLightSeats.test_03 (end to end): a heavy job and two light jobs run at once;
        the heavy lane still takes one job at a time."""
        self.seat('H')
        self.ticket('L1', lane='light', age=0.2)
        self.ticket('L2', lane='light', age=0.1)
        self.assertEqual(self.eligible(), ['L1', 'L2'])
        os.close(self.fds.pop(-2))                               # L1 starts
        self.seat('L1', lane='light', n=1)
        self.assertEqual(self.eligible(), ['L2'])                # beside H and L1
        os.close(self.fds.pop(-2))                               # L2 starts
        self.seat('L2', lane='light', n=2)
        self.ticket('H2')
        self.assertIsNone(self.heavy()['chosen'])
        data = self.status()
        self.assertEqual((data['lanes']['heavy']['running'], data['lanes']['light']['running']), (1, 2))

    def test_04a_light_max_file_restores_single_light(self):
        """Replaces TestTwoLightSeats.test_04a (end to end): light_max=1 in the file closes the second
        light seat; without the file the second job starts."""
        self.seat('L1', lane='light')
        self.write_state('light_max', '1\n')
        self.ticket('L2', lane='light')
        d = self.light()
        self.assertEqual(d['eligible'], [])
        self.assertIn('light_max=1, file ', d['reason'])
        lt = self.lt()
        self.assertEqual((lt['light_max'], lt['running']), (1, 1))
        self.assertIn('a light job is running (light_max=1, file ', lt['waiting'])
        self.assertIn('light max 1 (file ', self.status_text(verbose=True))
        os.unlink(os.path.join(self.state, 'light_max'))
        self.assertEqual(self.eligible(), ['L2'])


class TestGateAndInvariantsUnit(Light2Unit):
    def test_10b_gate_timer_counts_from_queue_time_so_waits_do_not_stack(self):
        """Replaces TestGateAndInvariants.test_10b (end to end): only the head asks the light gate, and
        its give-up timer counts from its queue time, so a job that waited behind others gives up the
        gate at once instead of starting a new SLOT_LOAD_MAX_SECONDS wait."""
        self.env(SLOT_LOAD_MAX_SECONDS='2', SLOT_LIGHT_LOAD_MAX='5', SLOT_LIGHT_GATE_POLL='0.2',
                 SLOT_FAKE_LOAD='99', SLOT_FAKE_MEM_FREE_PCT='80', SLOT_LIGHT_MAX='1')
        now = time.time()
        self.ticket('G0', lane='light', age=0.3)
        g1 = self.ticket('G1', lane='light', age=0.2)
        self.ticket('G2', lane='light', age=0.1)
        self.assertEqual(self.eligible(), ['G0'])
        gate1 = self.m.LightGate(now - 0.2, 'light')
        with self.quiet(), self.assertRaises(self.m.WaitTimeout):
            self.m.wait_turn_light(self.st, g1, time.time() + 0.1, lambda s, d: None, gate1)
        self.assertIsNone(gate1.gated_since)                     # not the head: never asked the gate
        fresh = self.m.LightGate(now, 'light')
        with self.quiet():
            self.assertFalse(fresh.open(now))                     # a new ticket waits for the gate
            self.assertFalse(fresh.open(now + 1.9))
            waited = self.m.LightGate(now - 2.5, 'light')         # queued 2.5 s ago: gives up at once
            self.assertTrue(waited.open(now))
        self.assertIn('LOADED', self.said)


if __name__ == '__main__':
    unittest.main()

"""Tests for slot v3 heavy pairing (trial 2026-11-18).

Run (sandbox state dirs only, never the live queue):
  cd plugins/slot/tests && TMPDIR=<scratch dir> python3 -m unittest -v test_slot_trial

Reuses the harness of test_slot_v2_light2.py (same folder). Every test uses a fresh temp
SLOT_STATE_DIR under $TMPDIR. Processes are only signalled by the exact PID / PGID the test
captured (harness cleanup); nothing kills by name or pattern.
"""
import json
import os
import subprocess
import sys
import time
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))   # import the harness from THIS folder only
import test_slot_v2_light2 as base  # noqa: E402

SLOT = base.SLOT
HERE = os.path.dirname(os.path.abspath(__file__))
RULES = os.path.join(HERE, 'fixtures', 'rules-example.json')
SLOT_V2 = os.path.join(HERE, 'fixtures', 'slot_v2')    # frozen copy of the installed v2 script

HELPERS = ('status', 'wait_status', 'intervals', 'finish_all', 'run_job')


class Trial(base.SlotTestCase):
    def setUp(self):
        base.SlotTestCase.setUp(self)
        # Pairing tests need two heavy seats; since 2026-12-10 slot defaults to one when the
        # heavy_max file is missing, so these tests turn pairing on through the file.
        os.makedirs(self.state, exist_ok=True)
        with open(os.path.join(self.state, 'heavy_max'), 'w') as f:
            f.write('2\n')

    def env(self, **extra):
        e = base.SlotTestCase.env(self)
        for k in ('SLOT_FAKE_LOAD', 'SLOT_FAKE_MEM_FREE_PCT', 'SLOT_LIGHT_LOAD_MAX',
                  'SLOT_LIGHT_MEM_FREE_PCT', 'SLOT_LIGHT_MAX_SECONDS', 'SLOT_LIGHT_GATE_POLL',
                  'SLOT_HEAVY_MAX', 'SLOT_PAIR_LOAD_MAX', 'SLOT_HEAD_PROTECT_SECONDS',
                  'SLOT_FAKE_MEM_PRESSURE'):
            e.pop(k, None)
        # deterministic machine probes: healthy unless a test says otherwise
        e.update(SLOT_FAKE_LOAD='1', SLOT_FAKE_MEM_PRESSURE='1', SLOT_PAIR_LOAD_MAX='11')
        # the 2026-12-10 defaults (no load checks, shortest-job-first, automatic light lane) are
        # off here: these suites test the earlier queue semantics
        e.update(SLOT_HEAVY_LOAD_CHECK='1', SLOT_LIGHT_LOAD_CHECK='1', SLOT_SJF='0', SLOT_AUTO_LIGHT='0')
        e.update(extra)
        return e

    def host(self, ident, opts=(), env=None):
        return self.run_flag(ident, opts=['--uses', 'host'] + list(opts), env=env)

    def cont(self, ident, opts=(), env=None):
        return self.run_flag(ident, opts=['--uses', 'containers'] + list(opts), env=env)

    def not_started(self, ident, secs=3.5):
        time.sleep(secs)
        self.assertFalse(self.has_event('S', ident), '%s started: %s' % (ident, self.read_events()))

    def overlapped(self, a, b):
        iv = self.intervals()
        return iv[a]['S'] < iv[b]['E'] and iv[b]['S'] < iv[a]['E']

    def heavy(self, data):
        return data['lanes']['heavy']


for _n in HELPERS:
    setattr(Trial, _n, base.TestSlotV2.__dict__[_n])


class TestPairing(Trial):
    # -- two host jobs run together -----------------------------------------------------------
    def test_01_two_host_jobs_run_together(self):
        a = self.host('A')
        self.wait_event('S', 'A')
        b = self.host('B')
        self.wait_event('S', 'B', timeout=15)                     # starts while A still runs
        data = self.status('--json')
        hv = self.heavy(data)
        self.assertEqual(sorted(h['label'] for h in hv['holders']), ['A', 'B'])
        self.assertEqual(sorted(h['seat'] for h in hv['holders']), [1, 2])
        self.assertEqual([h['uses'] for h in hv['holders']], ['host', 'host'])
        self.assertEqual(data['holder']['label'], 'A')            # legacy key = oldest holder
        self.assertEqual(set(data), {'holder', 'queue', 'overdue', 'state_dir', 'lanes', 'locks', 'version', 'stale_hooks'})
        out = self.status()
        self.assertIn("holder: 'A'", out)
        self.assertIn("holder 2: 'B'", out)
        self.assertIn('uses=host', out)
        # End them one after the other: A's record must name B while B still runs (B's holder
        # record), B's record must name A from the log. Released together, both wrappers can end at
        # the same moment, and A may then miss B in both places (see heavy_partners in bin/slot).
        self.release('A')
        self.finish_all(a)
        self.release('B')
        self.finish_all(b)
        self.assertTrue(self.overlapped('A', 'B'))
        log = {r['label']: r for r in self.read_log()}
        self.assertEqual(log['A']['paired_with'], ['B'])
        self.assertEqual(log['B']['paired_with'], ['A'])
        self.assertTrue(log['A']['alongside'] and log['B']['alongside'])
        self.assertEqual((log['A']['uses'], log['A']['uses_src'], log['A']['heavy_max']),
                         ('host', 'flag', 2))
        self.assertEqual(sorted([log['A']['seat'], log['B']['seat']]), [1, 2])

    @unittest.skipUnless(os.path.exists(SLOT_V2), 'v2 fixture missing')
    def test_07c_real_v2_wrappers_interoperate_with_v3(self):
        # v2 holder (seat 1, no uses = containers) + v3 host pairs with it; v3 containers waits
        o = self.run_flag('O', binary=SLOT_V2)
        self.wait_event('S', 'O')
        h = self.host('H')
        self.wait_event('S', 'H', timeout=15)
        c = self.cont('C')
        self.wait_queue(1)
        self.waits('C')
        data = self.status('--json')
        self.assertEqual(sorted(x['label'] for x in self.heavy(data)['holders']), ['H', 'O'])
        self.release('O')
        self.wait_event('S', 'C', timeout=15)                     # C (containers) pairs with H (host)
        self.release('H')
        self.release('C')
        self.finish_all(o, h, c)
        # v2 waiter queued behind a v3 holder: no v3 job pairs while it waits; it runs next
        a = self.host('A')
        self.wait_event('S', 'A')
        w = self.run_flag('W', binary=SLOT_V2)                    # real v2 waiter (v2 ticket)
        self.wait_queue(1)
        b = self.host('B')
        self.wait_queue(2)
        self.waits('B')
        self.not_started('W', 0.1)
        self.release('A')
        self.wait_event('S', 'W', timeout=15)                     # v2 waiter takes seat 1
        # W counts as containers; B (host) may pair now that no v2 ticket is queued
        self.wait_event('S', 'B', timeout=15)
        self.release('W')
        self.release('B')
        self.finish_all(a, w, b)
        self.assertFalse(self.overlapped('A', 'W'))
        self.assertTrue(self.overlapped('W', 'B'))

    # -- exit codes, status, log ----------------------------------------------------------------
    def test_09c_reentrant_call_from_seat_two(self):
        a = self.host('A')
        self.wait_event('S', 'A')
        p = self.slot('run', '--uses', 'host', '--', 'sh', '-c',
                      '"$0" run --uses host -- sh -c "echo nested-ok"', SLOT)
        rc, out, err = self.finish(p, timeout=30)
        self.assertEqual((rc, out.strip()), (0, 'nested-ok'), err)
        self.release('A')
        self.finish_all(a)

    def test_09d_status_text_and_json_with_a_pair_and_a_queue(self):
        a = self.cont('A')
        self.wait_event('S', 'A')
        b = self.host('B')
        self.wait_event('S', 'B', timeout=15)
        c = self.cont('C')
        l = self.run_flag('L', opts=['--weight', 'light'])
        self.wait_event('S', 'L')
        self.wait_queue(1)
        data = self.status('--json')
        json.dumps(data)
        hv = self.heavy(data)
        for k in ('holder', 'queue', 'overdue', 'holders', 'heavy_max', 'running', 'waiting',
                  'head_protected', 'passing', 'probe'):
            self.assertIn(k, hv)
        self.assertEqual(hv['running'], 2)
        self.assertIn('2 heavy jobs running (max 2)', hv['waiting'])
        self.assertEqual((hv['queue'][0]['label'], hv['queue'][0]['uses']), ('C', 'containers'))
        self.assertEqual(data['lanes']['light']['holder']['label'], 'L')
        out = self.status()
        for s in ("holder: 'A'", "holder 2: 'B'", 'uses=containers', 'uses=host',
                  'waiting: 2 heavy jobs running (max 2)', "light holder: 'L'",
                  'heavy lane: 2 running, heavy max 2 (file '):
            self.assertIn(s, out)
        for x in ('A', 'B', 'C', 'L'):
            self.release(x)
        self.finish_all(a, b, c, l)
        rc, out, _ = self.finish(self.slot('log'))
        self.assertIn('alongside=', out)
        self.assertIn('uses=host', out)
        for r in self.read_log():
            for k in ('ts', 'label', 'class', 'cwd', 'pid', 'queued_at', 'started_at', 'ended_at',
                      'wait_s', 'run_s', 'exit', 'cmd', 'weight', 'urgent', 'lane', 'overrun',
                      'uses', 'v'):
                self.assertIn(k, r)
            if r['lane'] == 'heavy':
                for k in ('paired_with', 'alongside', 'seat', 'passed', 'heavy_max'):
                    self.assertIn(k, r)

    # -- cwd inference ------------------------------------------------------------------------
    def test_10_cwd_inference(self):
        # the cwd markers come from the rules file (fixtures/rules-example.json)
        mod = base.load_slot_module()
        f = mod.infer_uses
        saved = os.environ.get('SLOT_RULES')
        os.environ['SLOT_RULES'] = RULES
        try:
            self.assertEqual(f('/home/x/Code/shop-web', None), ('host', 'cwd'))
            self.assertEqual(f('/home/x/Code/worktrees/shop-web/1-x/src', None), ('host', 'cwd'))
            self.assertEqual(f('/home/x/Code/worktrees/shop-api/1-x', None), ('containers', 'cwd'))
            self.assertEqual(f('/home/x/Code/shop-data', None), ('containers', 'cwd'))
            self.assertEqual(f('/home/x/Code/scratch', None), ('containers', 'default'))
            self.assertEqual(f('/home/x/Code/worktrees/shop-api/1-x', 'host'), ('host', 'flag'))
            os.environ['SLOT_RULES'] = os.path.join(self.tmp, 'missing.json')     # no file: no markers
            self.assertEqual(f('/home/x/Code/shop-web', None), ('containers', 'default'))
        finally:
            if saved is None:
                os.environ.pop('SLOT_RULES', None)
            else:
                os.environ['SLOT_RULES'] = saved
        # end to end: two jobs started from a host-marked cwd pair without --uses
        fe = os.path.join(self.tmp, 'shop-web', 'wt')
        os.makedirs(fe)
        ps = []
        for x in ('A', 'B'):
            args = [SLOT, 'run', '--label', x, '--', 'sh', '-c', base.FLAG_JOB_SCRIPT, 'job', x,
                    self.events, self.flag(x), '']
            p = subprocess.Popen(args, env=self.env(SLOT_RULES=RULES), cwd=fe, stdin=subprocess.DEVNULL,
                                 stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                 universal_newlines=True)
            self.procs.append(p)
            ps.append(p)
            self.wait_event('S', x, timeout=15)
        self.release('A')
        self.release('B')
        self.finish_all(*ps)
        self.assertTrue(self.overlapped('A', 'B'))
        self.assertEqual({r['uses_src'] for r in self.read_log()}, {'cwd'})

    # -- many waiters: never more than 2 heavy, never 2 containers ---------------------------------
    def test_11_mixed_crowd_respects_the_invariants(self):
        ps = []
        kinds = {}
        for i in range(8):
            u = 'host' if i % 2 else 'containers'
            ident = 'J%d' % i
            kinds[ident] = u
            ps.append(self.run_job(ident, 0.8, opts=['--uses', u]))
        for p in ps:
            rc, _, err = self.finish(p, timeout=120)
            self.assertEqual(rc, 0, err)
        iv = self.intervals()
        names = sorted(iv)
        self.assertEqual(len(names), 8)
        pts = sorted({v['S'] for v in iv.values()})
        for t in pts:
            live = [n for n in names if iv[n]['S'] <= t < iv[n]['E']]
            self.assertLessEqual(len(live), 2, (t, live))
            self.assertLessEqual(sum(1 for n in live if kinds[n] == 'containers'), 1, (t, live))



# ------------------------------------------------------------------------------ in-process twins
# The pairing decisions above, checked in this process against the state files wrappers write
# (slot_inproc.py). Each test has the name of the end-to-end test it replaced.

import slot_inproc  # noqa: E402


class TestPairingUnit(slot_inproc.InProcess):
    ENV = dict(slot_inproc.InProcess.ENV, SLOT_FAKE_LOAD='1', SLOT_FAKE_MEM_PRESSURE='1',
               SLOT_PAIR_LOAD_MAX='11')

    def setUp(self):
        slot_inproc.InProcess.setUp(self)
        self.write_state('heavy_max', '2\n')                    # pairing on, as in Trial.setUp

    def host(self, label, n=1, **kw):
        return self.seat(label, n=n, uses='host', uses_src='flag', **kw)

    def cont(self, label, n=1, **kw):
        return self.seat(label, n=n, uses='containers', uses_src='flag', **kw)

    def hv(self):
        return self.status()['lanes']['heavy']

    def test_03_two_containers_jobs_run_one_at_a_time(self):
        """Replaces TestPairing.test_03 (end to end): a containers job never pairs with a containers job."""
        self.cont('A')
        self.ticket('B', uses='containers', uses_src='flag')
        d = self.heavy()
        self.assertIsNone(d['chosen'])
        self.assertIn("a containers job is running ('A')", d['reason'])
        self.assertIn('a containers job is running', self.hv()['waiting'])
        self.assertIn("waiting: a containers job is running ('A')", self.status_text(verbose=True))
        self.end_seat()
        self.assertEqual(self.heavy()['chosen']['label'], 'B')

    def test_04_batch_job_runs_alone_and_blocks_a_second(self):
        """Replaces TestPairing.test_04 (end to end): nothing pairs with a running batch job, and a
        batch job never starts as the second job."""
        self.host('A', **{'class': 'batch'})
        b = self.ticket('B', uses='host')
        self.assertIn('a batch job is running', self.heavy()['reason'])
        self.assertIn('a batch job is running', self.hv()['waiting'])
        self.end_seat()
        self.assertEqual(self.heavy()['chosen']['label'], 'B')
        self.start(b, 'B', uses='host', uses_src='flag')
        self.ticket('C', uses='host', **{'class': 'batch'})
        self.assertIsNone(self.heavy()['chosen'])
        self.assertIn('it is batch', self.heavy()['reason'])
        self.assertIn('it is batch', self.hv()['waiting'])
        self.end_seat()
        self.assertEqual(self.heavy()['chosen']['label'], 'C')

    def test_05a_high_load_blocks_the_second_job(self):
        """Replaces TestPairing.test_05a (end to end): the load probe holds the second job back (an
        empty lane is not probed)."""
        self.env(SLOT_FAKE_LOAD='99')
        a = self.ticket('A', uses='host')
        self.assertEqual(self.heavy()['chosen']['label'], 'A')   # an empty lane is not gated
        self.start(a, 'A', uses='host', uses_src='flag')
        self.ticket('B', uses='host')
        d = self.heavy()
        self.assertIsNone(d['chosen'])
        self.assertIn('load 99.0 >= 11', d['reason'])
        hv = self.hv()
        self.assertIn('load 99.0 >= 11', hv['waiting'])
        self.assertEqual(hv['probe']['load'], 99.0)
        self.env(SLOT_FAKE_LOAD='2.5')
        self.assertEqual(self.heavy()['chosen']['label'], 'B')

    def test_05b_memory_pressure_warn_or_unknown_blocks_the_second_job(self):
        """Replaces TestPairing.test_05b (end to end): memory pressure warn, critical or unknown
        holds the second job back; normal lets it start."""
        self.host('A')
        self.ticket('B', uses='host')
        for value, want in (('2', 'memory pressure warn (2)'), ('fail', 'memory pressure unknown'),
                            ('4', 'memory pressure critical (4)')):
            self.env(SLOT_FAKE_MEM_PRESSURE=value)
            d = self.heavy()
            self.assertIsNone(d['chosen'], value)
            self.assertIn(want, d['reason'])
            self.assertIn(want, self.hv()['waiting'])
        self.env(SLOT_FAKE_MEM_PRESSURE='1')
        self.assertEqual(self.heavy()['chosen']['label'], 'B')

    def test_06a_later_host_job_passes_earlier_containers_job(self):
        """Replaces TestPairing.test_06a (end to end): a later host job passes a containers head that
        cannot pair, and its log record says it passed one job; the head then pairs with it. C's
        start is a real `true`, run by `slot run` in this process."""
        self.cont('A')
        self.ticket('B', age=0.3, uses='containers')
        c = self.ticket('C', age=0.1, uses='host')
        d = self.heavy()
        self.assertEqual((d['head']['label'], d['chosen']['label']), ('B', 'C'))
        self.assertEqual((self.hv()['passing']['label'], self.hv()['passing']['position']), ('C', 2))
        self.drop_ticket(c)                                      # C's own `slot run` takes over:
        with self.quiet():                                       # it queues behind B, passes it
            self.assertEqual(self.m.main(['run', '--uses', 'host', '--label', 'C', '--', 'true']), 0)
        with open(self.st.logpath) as f:
            recs = [json.loads(x) for x in f]
        self.assertEqual([(r['label'], r['passed']) for r in recs], [('C', 1)])
        self.host('C', n=2)                                      # C in seat 2 again, held
        self.assertIsNone(self.heavy()['chosen'])
        self.end_seat()                                          # A ends: B pairs with C (host)
        self.assertEqual(self.heavy()['chosen']['label'], 'B')

    def test_06b_no_passing_once_head_waited_longer_than_the_window(self):
        """Replaces TestPairing.test_06b (end to end): once the head waited longer than
        SLOT_HEAD_PROTECT_SECONDS nothing passes it; it starts first, then the other pairs."""
        self.env(SLOT_HEAD_PROTECT_SECONDS='1')
        self.cont('A')
        b = self.ticket('B', age=1.5, uses='containers')
        self.ticket('C', age=0.1, uses='host')
        d = self.heavy()
        self.assertIsNone(d['chosen'])
        self.assertTrue(d['protected'])
        self.assertIn('head protected', d['reason'])
        hv = self.hv()
        self.assertTrue(hv['head_protected'])
        self.assertIn('head protected', hv['waiting'])
        self.assertIsNone(hv['passing'])
        self.end_seat()
        self.assertEqual(self.heavy()['chosen']['label'], 'B')
        self.start(b, 'B', uses='containers', uses_src='flag')
        self.assertEqual(self.heavy()['chosen']['label'], 'C')  # then C pairs with B

    def test_06c_protected_batch_head_gets_an_empty_lane(self):
        """Replaces TestPairing.test_06c (end to end): a protected batch head waits for an empty lane
        and nothing passes it meanwhile; nothing pairs with it once it runs."""
        self.env(SLOT_HEAD_PROTECT_SECONDS='1')
        self.host('A')
        b = self.ticket('B', age=1.5, uses='host', **{'class': 'batch'})
        c = self.ticket('C', age=0.1, uses='host')
        self.assertEqual(self.order(), ['C', 'B'])               # gate sorts ahead of batch
        self.assertEqual(self.heavy()['chosen']['label'], 'C')  # head C (not protected) pairs
        self.start(c, 'C', n=2, uses='host', uses_src='flag')
        self.end_seat()                                          # A ends; C still runs
        d = self.heavy()
        self.assertEqual(d['head']['label'], 'B')
        self.assertIsNone(d['chosen'])                           # B needs an empty lane
        self.assertIn('it is batch', d['reason'])
        self.assertIn('head protected', d['reason'])
        self.end_seat(n=2)
        self.assertEqual(self.heavy()['chosen']['label'], 'B')
        self.start(b, 'B', uses='host', uses_src='flag', **{'class': 'batch'})
        self.ticket('D', uses='host')                            # cannot pair with batch B
        self.assertIsNone(self.heavy()['chosen'])
        self.assertIn('a batch job is running', self.heavy()['reason'])

    def test_06d_urgent_obeys_pairing_and_head_protection(self):
        """Replaces TestPairing.test_06d (end to end): an urgent job still obeys the pairing rules,
        and does not pass a protected head."""
        self.env(SLOT_HEAD_PROTECT_SECONDS='1')
        self.cont('A')
        u = self.ticket('U', uses='containers', urgent=True)
        self.assertIsNone(self.heavy()['chosen'])
        self.assertIn('a containers job is running', self.heavy()['reason'])
        self.end_seat()
        self.start(u, 'U', urgent=True, uses='containers', uses_src='flag')
        self.ticket('B', age=1.5, uses='containers')
        self.ticket('V', age=0.1, uses='host', urgent=True)
        q = self.hv()['queue']
        self.assertEqual([x['label'] for x in q], ['B', 'V'])
        self.assertTrue(q[0]['jumped_urgent'])
        self.assertIsNone(self.heavy()['chosen'])               # V (host) may not pass B
        self.end_seat()
        self.assertEqual(self.heavy()['chosen']['label'], 'B')

    def test_07a_hand_written_v1_holder_counts_as_containers(self):
        """Replaces TestPairing.test_07a (end to end): a v1 holder record (no uses) counts as a
        containers job: a host job pairs with it, a containers job waits."""
        self.raw_seat(slot_inproc.v1_holder_fields(time.time() - 1))
        hv = self.hv()
        self.assertEqual((hv['holder']['uses'], hv['holder']['uses_src']), ('containers', 'v2'))
        self.ticket('C', age=0.3, uses='containers')
        h = self.ticket('H', age=0.1, uses='host')
        self.assertEqual(self.heavy()['chosen']['label'], 'H')
        self.start(h, 'H', n=2, uses='host', uses_src='flag')
        self.assertIsNone(self.heavy()['chosen'])
        self.end_seat()                                          # the old holder goes away
        self.assertEqual(self.heavy()['chosen']['label'], 'C')

    def test_07b_hand_written_v1_ticket_turns_pairing_off_until_it_drains(self):
        """Replaces TestPairing.test_07b (end to end): a queued v1 ticket (no uses) turns pairing off
        until it is gone."""
        self.host('A')
        old = self.raw_ticket(slot_inproc.v1_ticket_fields(time.time() - 0.5))
        hv = self.hv()
        self.assertEqual((hv['queue'][0]['uses'], hv['queue'][0]['v2_ticket']), ('containers', True))
        self.ticket('B', uses='host')
        self.assertIn('v1/v2-format ticket queued', self.heavy()['reason'])
        self.assertIn('v1/v2-format ticket queued', self.hv()['waiting'])
        self.drop_ticket(old)                                    # the old ticket's owner is gone
        self.assertEqual(self.heavy()['chosen']['label'], 'B')

    def test_08a_kill_switch_file_restores_one_heavy_job(self):
        """Replaces TestPairing.test_08a (end to end): heavy_max=1 in the file means one heavy job;
        back to 2, the second starts."""
        self.write_state('heavy_max', '1\n')
        self.host('A')
        self.ticket('B', uses='host')
        self.assertIn('heavy_max=1', self.heavy()['reason'])
        hv = self.hv()
        self.assertEqual(hv['heavy_max'], 1)
        self.assertIn('heavy_max=1', hv['waiting'])
        self.write_state('heavy_max', '2\n')
        self.assertEqual(self.heavy()['chosen']['label'], 'B')


if __name__ == '__main__':
    unittest.main()

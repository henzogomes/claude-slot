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

HELPERS = ('status', 'wait_status', 'intervals', 'finish_all', 'fake_v1', 'stop_fake', 'run_job')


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

    def atomic_write(self, path, text):
        tmp = path + '.tmp'
        with open(tmp, 'w') as f:
            f.write(text)
        os.rename(tmp, path)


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

    # -- host + containers run together, both orders -----------------------------------------
    def test_02_host_and_containers_run_together(self):
        a = self.cont('A')
        self.wait_event('S', 'A')
        b = self.host('B')
        self.wait_event('S', 'B', timeout=15)
        self.release('A')
        self.release('B')
        self.finish_all(a, b)
        c = self.host('C')
        self.wait_event('S', 'C')
        d = self.cont('D')
        self.wait_event('S', 'D', timeout=15)
        self.release('C')
        self.release('D')
        self.finish_all(c, d)
        self.assertTrue(self.overlapped('A', 'B'))
        self.assertTrue(self.overlapped('C', 'D'))

    # -- two containers jobs never overlap ------------------------------------------------------
    def test_03_two_containers_jobs_run_one_at_a_time(self):
        a = self.cont('A')
        self.wait_event('S', 'A')
        b = self.cont('B')
        self.wait_queue(1)
        self.waits('B', 'a containers job is running')
        hv = self.heavy(self.status('--json'))
        self.assertIn('a containers job is running', hv['waiting'])
        self.assertIn("waiting: a containers job is running ('A')", self.status())
        self.release('A')
        self.wait_event('S', 'B')
        self.release('B')
        self.finish_all(a, b)
        self.assertFalse(self.overlapped('A', 'B'))
        log = {r['label']: r for r in self.read_log()}
        self.assertEqual((log['A']['paired_with'], log['A']['alongside']), ([], False))

    def test_03b_default_inference_is_containers_and_never_pairs(self):
        # no --uses, cwd outside every rules-file marker -> containers
        a = self.run_flag('A')
        self.wait_event('S', 'A')
        b = self.run_flag('B')
        self.wait_queue(1)
        self.waits('B')
        q = self.heavy(self.status('--json'))['queue'][0]
        self.assertEqual((q['uses'], q['uses_src'], q['v2_ticket']), ('containers', 'default', False))
        self.release('A')
        self.release('B')
        self.finish_all(a, b)
        self.assertFalse(self.overlapped('A', 'B'))

    # -- batch runs alone ---------------------------------------------------------------------
    def test_04_batch_job_runs_alone_and_blocks_a_second(self):
        a = self.host('A', opts=['--class', 'batch'])
        self.wait_event('S', 'A')
        b = self.host('B')
        self.wait_queue(1)
        self.waits('B', 'a batch job is running')
        self.assertIn('a batch job is running', self.heavy(self.status('--json'))['waiting'])
        self.release('A')
        self.wait_event('S', 'B')
        # and a batch job never starts as the second job
        c = self.host('C', opts=['--class', 'batch'])
        self.wait_queue(1)
        self.waits('C', 'it is batch')
        self.assertIn('it is batch', self.heavy(self.status('--json'))['waiting'])
        self.release('B')
        self.wait_event('S', 'C')
        self.release('C')
        self.finish_all(a, b, c)
        self.assertFalse(self.overlapped('A', 'B'))
        self.assertFalse(self.overlapped('B', 'C'))

    # -- machine probes -------------------------------------------------------------------------
    def test_05a_high_load_blocks_the_second_job(self):
        loadf = os.path.join(self.tmp, 'load')
        self.atomic_write(loadf, '99')
        env = self.env(SLOT_FAKE_LOAD=loadf)
        a = self.host('A', env=env)
        self.wait_event('S', 'A')                                 # an empty lane is not gated
        b = self.host('B', env=env)
        self.wait_queue(1)
        self.waits('B', r'load 99\.0 >= 11')
        hv = self.heavy(self.status('--json', env=env))
        self.assertIn('load 99.0 >= 11', hv['waiting'])
        self.assertEqual(hv['probe']['load'], 99.0)
        self.atomic_write(loadf, '2.5')
        self.wait_event('S', 'B', timeout=15)
        self.release('A')
        self.release('B')
        self.finish_all(a, b)

    def test_05b_memory_pressure_warn_or_unknown_blocks_the_second_job(self):
        memf = os.path.join(self.tmp, 'mem')
        self.atomic_write(memf, '2')
        env = self.env(SLOT_FAKE_MEM_PRESSURE=memf)
        a = self.host('A', env=env)
        self.wait_event('S', 'A')
        b = self.host('B', env=env)
        self.wait_queue(1)
        self.waits('B', r'memory pressure warn \(2\)')
        self.assertIn('memory pressure warn (2)', self.heavy(self.status('--json', env=env))['waiting'])
        # the waiter honours the decision (above); the same decision now reads the other levels
        self.atomic_write(memf, 'fail')                           # failing probe = not normal
        self.wait_status(lambda d: 'memory pressure unknown' in self.heavy(d)['waiting'], env=env)
        self.assertFalse(self.has_event('S', 'B'))
        self.atomic_write(memf, '4')
        self.wait_status(lambda d: 'memory pressure critical (4)' in self.heavy(d)['waiting'], env=env)
        self.assertFalse(self.has_event('S', 'B'))
        self.atomic_write(memf, '1')
        self.wait_event('S', 'B', timeout=15)
        self.release('A')
        self.release('B')
        self.finish_all(a, b)

    def test_05c_real_memory_pressure_probe_reads_a_level(self):
        mod = base.load_slot_module()
        e = dict(os.environ)
        os.environ.pop('SLOT_FAKE_MEM_PRESSURE', None)
        try:
            self.assertIn(mod.probe_mem_pressure(), (1, 2, 4))
        finally:
            os.environ.clear()
            os.environ.update(e)

    # -- passing and head protection ------------------------------------------------------------
    def test_06a_later_host_job_passes_earlier_containers_job(self):
        a = self.cont('A')
        self.wait_event('S', 'A')
        b = self.cont('B')                                        # head, cannot pair with A
        self.wait_queue(1)
        c = self.host('C')                                        # later, eligible: passes B
        self.wait_event('S', 'C', timeout=15)
        self.assertFalse(self.has_event('S', 'B'))
        self.release('A')
        self.wait_event('S', 'B', timeout=15)                     # B pairs with C (host)
        self.release('B')
        self.release('C')
        self.finish_all(a, b, c)
        self.assertTrue(self.overlapped('A', 'C'))
        self.assertFalse(self.overlapped('A', 'B'))
        log = {r['label']: r for r in self.read_log()}
        self.assertEqual(log['C']['passed'], 1)
        self.assertEqual(log['B']['passed'], 0)

    def test_06b_no_passing_once_head_waited_longer_than_the_window(self):
        env = self.env(SLOT_HEAD_PROTECT_SECONDS='1')
        a = self.cont('A', env=env)
        self.wait_event('S', 'A')
        b = self.cont('B', env=env)
        self.wait_queue(1)
        time.sleep(1.5)                                           # B is now protected
        c = self.host('C', env=env)
        self.wait_queue(2)
        self.waits('C', 'head protected')
        hv = self.heavy(self.status('--json', env=env))
        self.assertTrue(hv['head_protected'])
        self.assertIn('head protected', hv['waiting'])
        self.assertIsNone(hv['passing'])
        self.release('A')
        self.wait_event('S', 'B', timeout=15)
        self.wait_event('S', 'C', timeout=15)                     # then C pairs with B
        self.release('B')
        self.release('C')
        self.finish_all(a, b, c)
        iv = self.intervals()
        self.assertLess(iv['B']['S'], iv['C']['S'])
        self.assertFalse(self.overlapped('A', 'C'))

    def test_06c_protected_batch_head_gets_an_empty_lane(self):
        env = self.env(SLOT_HEAD_PROTECT_SECONDS='1')
        a = self.host('A', env=env)
        self.wait_event('S', 'A')
        b = self.host('B', opts=['--class', 'batch'], env=env)
        self.wait_queue(1)
        time.sleep(1.5)
        c = self.host('C', env=env)                               # gate: sorts ahead of batch B
        self.wait_event('S', 'C', timeout=15)                     # head C (not protected) pairs
        self.release('A')
        self.release('C')
        self.wait_event('S', 'B', timeout=15)
        d = self.host('D', env=env)                               # cannot pair with batch B
        self.wait_queue(1)
        self.waits('D')
        self.release('B')
        self.wait_event('S', 'D', timeout=15)
        self.release('D')
        self.finish_all(a, b, c, d)
        for x in ('A', 'C', 'D'):
            self.assertFalse(self.overlapped('B', x), x)

    def test_06d_urgent_obeys_pairing_and_head_protection(self):
        env = self.env(SLOT_HEAD_PROTECT_SECONDS='1')
        a = self.cont('A', env=env)
        self.wait_event('S', 'A')
        u = self.cont('U', opts=['--urgent'], env=env)            # urgent, but containers + containers
        self.wait_queue(1)
        self.waits('U')
        self.release('A')
        self.wait_event('S', 'U')
        b = self.cont('B', env=env)
        self.wait_queue(1)
        time.sleep(1.5)                                           # B protected
        v = self.host('V', opts=['--urgent'], env=env)            # urgent host: may NOT pass B
        self.wait_queue(2)
        self.waits('V')
        q = self.heavy(self.status('--json', env=env))['queue']
        self.assertEqual([x['label'] for x in q], ['B', 'V'])
        self.assertTrue(q[0]['jumped_urgent'])
        self.release('U')
        self.wait_event('S', 'B', timeout=15)
        self.wait_event('S', 'V', timeout=15)
        self.release('B')
        self.release('V')
        self.finish_all(a, u, b, v)
        iv = self.intervals()
        self.assertLess(iv['B']['S'], iv['V']['S'])
        self.assertFalse(self.overlapped('A', 'U'))

    def test_06e_urgent_still_jumps_an_unprotected_queue(self):
        a = self.cont('A')
        self.wait_event('S', 'A')
        b = self.cont('B')
        self.wait_queue(1)
        u = self.cont('U', opts=['--urgent'])
        self.wait_queue(2)
        self.assertEqual([x['label'] for x in self.heavy(self.status('--json'))['queue']], ['U', 'B'])
        self.release('A')
        self.wait_event('S', 'U')
        self.release('U')
        self.wait_event('S', 'B')
        self.release('B')
        self.finish_all(a, b, u)

    # -- old-format records ---------------------------------------------------------------------
    def test_07a_hand_written_v1_holder_counts_as_containers(self):
        fake = self.fake_v1('holder')
        hv = self.heavy(self.status('--json'))
        self.assertEqual((hv['holder']['uses'], hv['holder']['uses_src']), ('containers', 'v2'))
        c = self.cont('C')
        self.wait_queue(1)
        h = self.host('H')                                        # host pairs with the old holder
        self.wait_event('S', 'H', timeout=15)
        self.waits('C')
        self.release('H')
        self.finish_all(h)
        self.stop_fake(fake)
        self.wait_event('S', 'C', timeout=15)
        self.release('C')
        self.finish_all(c)

    def test_07b_hand_written_v1_ticket_turns_pairing_off_until_it_drains(self):
        a = self.host('A')
        self.wait_event('S', 'A')
        fake = self.fake_v1('ticket')
        hv = self.heavy(self.status('--json'))
        self.assertEqual((hv['queue'][0]['uses'], hv['queue'][0]['v2_ticket']), ('containers', True))
        b = self.host('B')
        self.wait_queue(2)
        self.waits('B', 'v1/v2-format ticket queued')
        self.assertIn('v1/v2-format ticket queued', self.heavy(self.status('--json'))['waiting'])
        self.stop_fake(fake)                                       # old ticket owner gone: pruned
        self.wait_event('S', 'B', timeout=15)
        self.release('A')
        self.release('B')
        self.finish_all(a, b)
        self.assertTrue(self.overlapped('A', 'B'))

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

    # -- kill switch ----------------------------------------------------------------------------
    def test_08a_kill_switch_file_restores_one_heavy_job(self):
        os.makedirs(self.state, exist_ok=True)
        with open(os.path.join(self.state, 'heavy_max'), 'w') as f:
            f.write('1\n')
        a = self.host('A')
        self.wait_event('S', 'A')
        b = self.host('B')
        self.wait_queue(1)
        self.waits('B', r'heavy_max=1')
        hv = self.heavy(self.status('--json'))
        self.assertEqual(hv['heavy_max'], 1)
        self.assertIn('heavy_max=1', hv['waiting'])
        with open(os.path.join(self.state, 'heavy_max'), 'w') as f:  # switch back: pairs at once
            f.write('2\n')
        self.wait_event('S', 'B', timeout=15)
        self.release('A')
        self.release('B')
        self.finish_all(a, b)

    def test_08b_kill_switch_env_and_invalid_file(self):
        env = self.env(SLOT_HEAVY_MAX='1')
        a = self.host('A', env=env)
        self.wait_event('S', 'A')
        b = self.host('B', env=env)
        self.wait_queue(1)
        self.waits('B')
        self.release('A')
        self.release('B')
        self.finish_all(a, b)
        self.assertFalse(self.overlapped('A', 'B'))
        with open(os.path.join(self.state, 'heavy_max'), 'w') as f:
            f.write('garbage')
        c = self.host('C')
        self.wait_event('S', 'C')
        d = self.host('D')
        self.wait_queue(1)
        self.waits('D')
        self.assertIn('invalid', self.heavy(self.status('--json'))['heavy_max_src'])
        self.release('C')
        self.release('D')
        self.finish_all(c, d)

    # -- exit codes, status, log ----------------------------------------------------------------
    def test_09a_exit_codes_pass_through_for_a_pair(self):
        a = self.host('A')
        self.wait_event('S', 'A')
        p = self.slot('run', '--uses', 'host', '--', 'sh', '-c', 'exit 3')
        self.assertEqual(self.finish(p)[0], 3)                    # ran as the second job
        p = self.slot('run', '--uses', 'host', '--', 'sh', '-c', 'kill -TERM $$')
        self.assertEqual(self.finish(p)[0], 128 + 15)
        p = self.slot('run', '--uses', 'containers', '--max-wait', '2', '--', 'sh', '-c', 'exit 0')
        self.assertEqual(self.finish(p)[0], 0)                    # containers + host: pairs
        b = self.cont('B')
        self.wait_event('S', 'B', timeout=15)
        p = self.slot('run', '--uses', 'host', '--max-wait', '2', '--', 'sh', '-c', 'exit 0')
        self.assertEqual(self.finish(p)[0], 124)                  # lane full: max-wait expires
        self.release('A')
        self.release('B')
        self.finish_all(a, b)
        p = self.slot('run', '--uses', 'bogus', '--', 'true')
        self.assertEqual(self.finish(p)[0], 2)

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


if __name__ == '__main__':
    unittest.main()

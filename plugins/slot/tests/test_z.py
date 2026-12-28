"""(2026-12-10) Load check off with one heavy seat, pre-queue refusals, automatic light lane,
shortest-first heavy queue. Team-specific refusals and light kinds come from a rules file
(fixtures/rules-example.json)."""
import importlib.machinery, importlib.util, json, os, subprocess, sys, tempfile, time, unittest

SLOT = os.environ.get('SLOT_BIN') or os.path.join(os.path.dirname(os.path.abspath(__file__)), os.pardir, 'bin', 'slot')
loader = importlib.machinery.SourceFileLoader('slot_z', SLOT)
spec = importlib.util.spec_from_loader('slot_z', loader)
m = importlib.util.module_from_spec(spec)
loader.exec_module(m)
RULES = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'fixtures', 'rules-example.json')
BASE_ENV = dict(os.environ)
for k in list(BASE_ENV):
    if k.startswith('SLOT_') or k in ('CLAUDE_PID', 'CLAUDE_CODE_SESSION_ID'):
        BASE_ENV.pop(k)


class Env(object):
    def __init__(self, **kv):
        self.kv = kv
    def __enter__(self):
        self.saved = dict((k, os.environ.get(k)) for k in self.kv)
        for k, v in self.kv.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
    def __exit__(self, *a):
        for k, v in self.saved.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v


class Units(unittest.TestCase):
    def test_refuse_from_rules_file(self):
        with Env(SLOT_RULES=RULES):
            self.assertTrue(m.refuse_before_queue(['sh', 'scripts/release.sh', '--force', 'v1']))
            self.assertTrue(m.refuse_before_queue(['scripts/release.sh', '-q', '--force']))
            self.assertTrue(m.refuse_before_queue(['sh', '-c', 'cd a && ./release.sh --force']))
            self.assertIsNone(m.refuse_before_queue(['sh', 'scripts/release.sh', 'v1', 'v2']))
            self.assertIsNone(m.refuse_before_queue(['sh', '-c', './release.sh v1; echo --force']))
            self.assertIsNone(m.refuse_before_queue(['git', 'push', '--force']))
        with Env(SLOT_RULES=os.path.join(tempfile.mkdtemp(dir=os.environ.get('TMPDIR')), 'none.json')):
            self.assertIsNone(m.refuse_before_queue(['sh', 'scripts/release.sh', '--force']))

    def test_auto_light_kinds(self):
        fe = '/u/Code/worktrees/shop-web/1-x'
        data = '/u/Code/worktrees/shop-data/1-x'
        api = '/u/Code/worktrees/shop-api/1-x'
        light = [(['yarn', 'install'], fe), (['yarn'], fe), (['sh', '-c', 'cd a && yarn install --frozen-lockfile'], fe),
                 (['yarn', 'vitest', 'run', 'src/a/b.test.tsx'], fe), (['npx', 'vitest', 'run', 'x.spec.ts', '--reporter=dot'], fe),
                 (['git', 'push', 'origin', 'feat/x'], data), (['env', 'FOO=1', 'yarn', 'install'], fe)]
        light += [(['yarn', 'vitest', 'run', 'a.test.ts', 'b.test.tsx'], fe),
                  (['npx', 'vitest', 'run', 'a.test.ts', 'b.spec.ts', 'c.test.ts'], fe)]
        heavy = [(['yarn', 'vitest', 'run'], fe), (['yarn', 'vitest', 'run', 'a.test.ts', 'b.test.ts', 'c.test.ts', 'd.test.ts'], fe),
                 (['yarn', 'vitest', 'run', 'src/features/'], fe), (['yarn', 'vitest', 'run', 'a.test.ts', 'src/x'], fe),
                 (['yarn', 'test'], fe), (['git', 'push', 'origin', 'feat/x'], api),
                 (['sh', '-c', 'yarn install && yarn test'], fe), (['node', 'scripts/push.mjs', 'feat/x'], fe),
                 (['git', '-C', 'x', 'push'], data)]
        with Env(SLOT_RULES=RULES):
            for cmd, cwd in light:
                self.assertTrue(m.auto_light_reason(cmd, cwd), cmd)
            for cmd, cwd in heavy:
                self.assertIsNone(m.auto_light_reason(cmd, cwd), cmd)
            self.assertEqual(m.auto_light_reason(['git', 'push'], data), 'data push (hook runs lint only)')
        # without a rules file only the built-in kinds are light
        with Env(SLOT_RULES=os.path.join(tempfile.mkdtemp(dir=os.environ.get('TMPDIR')), 'none.json')):
            self.assertIsNone(m.auto_light_reason(['git', 'push', 'origin', 'feat/x'], data))
            self.assertEqual(m.auto_light_reason(['yarn', 'install'], fe), 'yarn install')

    def test_light_gate_uses_memory_and_swap_not_load(self):
        real = m.heavy_swap_growth
        try:
            m.heavy_swap_growth = lambda st: 10
            with Env(SLOT_FAKE_LOAD='99', SLOT_FAKE_MEM_FREE_PCT='50', SLOT_LIGHT_LOAD_CHECK=None,
                     SLOT_FAKE_MEM_PRESSURE='1'):
                self.assertIsNone(m.light_gate_reason(11, 15, set()))
            with Env(SLOT_FAKE_LOAD='99', SLOT_FAKE_MEM_FREE_PCT='50', SLOT_LIGHT_LOAD_CHECK='1'):
                self.assertIn('load', m.light_gate_reason(11, 15, set()))
            with Env(SLOT_FAKE_LOAD='1', SLOT_FAKE_MEM_FREE_PCT='5', SLOT_LIGHT_LOAD_CHECK=None):
                self.assertIn('memory', m.light_gate_reason(11, 15, set()))
            m.heavy_swap_growth = lambda st: 300
            with Env(SLOT_FAKE_LOAD='1', SLOT_FAKE_MEM_FREE_PCT='50', SLOT_LIGHT_LOAD_CHECK=None):
                self.assertIn('swap', m.light_gate_reason(11, 15, set()))
        finally:
            m.heavy_swap_growth = real

    def test_light_gate_holds_on_memory_pressure_on_linux(self):
        real = m.heavy_swap_growth, m.IS_LINUX
        room = dict(SLOT_FAKE_MEM_FREE_PCT='50', SLOT_LIGHT_LOAD_CHECK=None)
        try:
            m.heavy_swap_growth = lambda st: 0
            for linux, level, held in ((True, '1', False), (True, '2', True), (True, '4', True),
                                       (True, 'fail', False), (False, '4', False)):
                m.IS_LINUX = linux
                with Env(SLOT_FAKE_MEM_PRESSURE=level, **room):
                    reason = m.light_gate_reason(11, 15, set())
                self.assertEqual('memory pressure' in (reason or ''), held, (linux, level, reason))
        finally:
            m.heavy_swap_growth, m.IS_LINUX = real

    def test_light_gate_ignores_pressure_without_psi(self):
        # without PSI the level comes from MemAvailable < 10%, which would override a lowered floor
        real = m.heavy_swap_growth, m.IS_LINUX, m._read_text

        def read(path):
            if path == '/proc/pressure/memory':
                raise OSError('no PSI')
            return 'MemTotal: 1000 kB\nMemAvailable: 80 kB\n'
        try:
            m.heavy_swap_growth, m.IS_LINUX, m._read_text = (lambda st: 0), True, read
            with Env(SLOT_FAKE_MEM_FREE_PCT='8', SLOT_FAKE_MEM_PRESSURE=None,
                     SLOT_LIGHT_LOAD_CHECK=None):
                self.assertIsNone(m.light_gate_reason(11, 5, set()))
                self.assertEqual(m.probe_mem_pressure(), 2)   # heavy pairing keeps the fallback
        finally:
            m.heavy_swap_growth, m.IS_LINUX, m._read_text = real

    def test_foreign_remembered(self):
        class St: pass
        st = St(); st.dir = tempfile.mkdtemp(dir=os.environ.get('TMPDIR'))
        self.assertEqual(m.foreign_waited_past(st), {})
        m.remember_foreign_past(st, {'pid': 4242, 'cmd': 'node vitest --watch', 'waited_s': 300})
        self.assertEqual(m.foreign_waited_past(st), {'4242': 'node vitest --watch'})


class Cli(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp(dir=os.environ.get('TMPDIR'))
        self.state = os.path.join(self.dir, 'state')
        self.env = dict(BASE_ENV, SLOT_STATE_DIR=self.state, SLOT_SKIP_FOREIGN_CHECK='1', SLOT_METER='0',
                        SLOT_QUEUE_POLL='0.05', SLOT_RULES=RULES)

    def run_slot(self, *args, env=None, wait=True):
        p = subprocess.Popen([sys.executable, SLOT, 'run'] + list(args), env=env or self.env, cwd=self.dir,
                             stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        if wait:
            out, err = p.communicate(timeout=60)
            return p.returncode, out + err
        return p

    def log(self):
        path = os.path.join(self.state, 'log.jsonl')
        if not os.path.exists(path):
            return []
        with open(path) as f:
            return [json.loads(l) for l in f if l.strip()]

    def test_refused_and_prechecked_jobs_never_queue_or_run(self):
        mark = os.path.join(self.dir, 'RAN')
        rc, out = self.run_slot('--label', 'p', '--', 'sh', '-c', 'touch %s; echo release.sh --force' % mark)
        self.assertEqual(rc, 2); self.assertIn('NOT QUEUED', out); self.assertFalse(os.path.exists(mark))
        rc, out = self.run_slot('--label', 'q', '--precheck', 'exit 3', '--', 'touch', mark)
        self.assertEqual(rc, 3); self.assertIn('precheck', out); self.assertFalse(os.path.exists(mark))
        rc, out = self.run_slot('--label', 'r', '--precheck', 'true', '--', 'touch', mark)
        self.assertEqual(rc, 0, out); self.assertTrue(os.path.exists(mark))
        self.assertEqual([r['label'] for r in self.log()], ['r'])

    def test_auto_light_lane_and_opt_outs(self):
        bindir = os.path.join(self.dir, 'bin'); os.makedirs(bindir)
        with open(os.path.join(bindir, 'yarn'), 'w') as f:
            f.write('#!/bin/sh\nexit 0\n')
        os.chmod(os.path.join(bindir, 'yarn'), 0o755)
        env = dict(self.env, PATH=bindir + ':' + self.env.get('PATH', ''), SLOT_LOAD_MAX_SECONDS='0')
        rc, out = self.run_slot('--label', 'inst', '--', 'yarn', 'install', env=env)
        self.assertEqual(rc, 0, out)
        rc, out = self.run_slot('--label', 'inst-heavy', '--no-auto-lane', '--', 'yarn', 'install', env=env)
        self.assertEqual(rc, 0, out)
        rc, out = self.run_slot('--label', 'inst-off', '--', 'yarn', 'install', env=dict(env, SLOT_AUTO_LIGHT='0'))
        self.assertEqual(rc, 0, out)
        recs = dict((r['label'], r) for r in self.log())
        self.assertEqual(recs['inst']['lane'], 'light')
        self.assertTrue(recs['inst']['weight_src'].startswith('auto'))
        self.assertEqual(recs['inst-heavy']['lane'], 'heavy')
        self.assertEqual(recs['inst-off']['lane'], 'heavy')

    def test_heavy_load_check_off_with_one_seat(self):
        env = dict(self.env, SLOT_LOAD_MAX_SECONDS='600', SLOT_LOAD_LIMIT='0.0001')
        t0 = time.time()
        rc, out = self.run_slot('--label', 'h', '--', 'true', env=env)
        self.assertEqual(rc, 0, out)
        self.assertLess(time.time() - t0, 20)
        rec = self.log()[-1]
        self.assertLess(rec['load_wait_s'], 1.0)
        self.assertIsNotNone(rec['seat_at'])

    def wait_queued(self, n):
        q = os.path.join(self.state, 'queue')
        end = time.time() + 20
        while time.time() < end:
            if os.path.isdir(q) and len([x for x in os.listdir(q) if x.endswith('.json')]) == n:
                return
            time.sleep(0.05)
        self.fail('queue never reached %d tickets' % n)

    def _order(self, env, b_age=0.0):
        """A holds the seat while B (long) and then C (short) queue; A ends once B has waited b_age s."""
        rel = os.path.join(self.dir, 'REL')
        a = self.run_slot('--label', 'A', '--', 'sh', '-c', 'while [ ! -e %s ]; do sleep 0.1; done' % rel,
                          env=env, wait=False)
        holder = os.path.join(self.state, 'holder.json')
        end = time.time() + 20
        while time.time() < end and not os.path.exists(holder):
            time.sleep(0.1)
        b = self.run_slot('--label', 'B-long', '--est', '300', '--', 'true', env=env, wait=False)
        self.wait_queued(1)
        queued = time.time()
        time.sleep(0.2)
        c = self.run_slot('--label', 'C-short', '--est', '5', '--', 'true', env=env, wait=False)
        self.wait_queued(2)
        time.sleep(max(0.0, b_age - (time.time() - queued)))
        open(rel, 'w').close()
        for p in (a, b, c):
            p.communicate(timeout=60)
        recs = sorted(self.log(), key=lambda r: r['started_at'])
        return [r['label'] for r in recs]

    def test_shortest_first(self):
        env = dict(self.env, SLOT_LOAD_MAX_SECONDS='0', SLOT_AUTO_LIGHT='0')
        self.assertEqual(self._order(env), ['A', 'C-short', 'B-long'])

    def test_aging_restores_arrival_order(self):
        env = dict(self.env, SLOT_LOAD_MAX_SECONDS='0', SLOT_AUTO_LIGHT='0', SLOT_SJF_AGING='1')
        self.assertEqual(self._order(env, b_age=1.5), ['A', 'B-long', 'C-short'])



# ------------------------------------------------------------------------------ in-process twins
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))   # the shared harness, from THIS folder only
import slot_inproc  # noqa: E402


class CliUnit(slot_inproc.InProcess):
    ENV = dict(slot_inproc.InProcess.ENV, SLOT_SJF='1', SLOT_SJF_AGING='1')

    def test_aging_restores_arrival_order(self):
        """Replaces Cli.test_aging_restores_arrival_order (end to end): a ticket that has waited
        SLOT_SJF_AGING seconds goes ahead of a shorter, younger one. Only time awake counts (a ticket
        with queued_mono); a ticket without it (written before queued_mono existed) ages by the wall
        clock."""
        self.seat('A')
        self.ticket('B-long', est=300, age=1.5)
        self.ticket('C-short', est=5, age=0.5)
        self.assertEqual(self.order(), ['B-long', 'C-short'])
        self.end_seat()
        self.assertEqual(self.heavy()['chosen']['label'], 'B-long')
        self.env(SLOT_SJF_AGING='600')                           # not aged: shortest first
        self.assertEqual(self.order(), ['C-short', 'B-long'])

    def test_aging_counts_only_time_awake(self):
        """Sleep-aware aging (with queued_mono): 1.5 s in the queue, 1.0 s of it asleep, is 0.5 s of
        waiting, so the shorter job still goes first; without queued_mono the wall clock counts."""
        self.ticket('B-slept', est=300, age=1.5, asleep=1.0)
        self.ticket('C-short', est=5, age=0.4)
        self.assertEqual(self.order(), ['C-short', 'B-slept'])
        self.ticket('D-old', est=300, age=1.5, mono=False)
        self.assertEqual(self.order(), ['D-old', 'C-short', 'B-slept'])


if __name__ == '__main__':
    unittest.main()

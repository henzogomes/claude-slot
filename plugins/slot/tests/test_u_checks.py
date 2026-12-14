"""(2026-12-10): program-based foreign check, CPU-activity filter, job meter, stuck/idle marks."""
import contextlib, importlib.machinery, importlib.util, io, os, subprocess, sys, tempfile, time, unittest

SLOT = os.environ.get('SLOT_BIN') or os.path.join(os.path.dirname(os.path.abspath(__file__)), os.pardir, 'bin', 'slot')
loader = importlib.machinery.SourceFileLoader('slot_u', SLOT)
spec = importlib.util.spec_from_loader('slot_u', loader)
m = importlib.util.module_from_spec(spec)
loader.exec_module(m)

HEAVY = [
    'git push origin x', 'git -c core.x=y push', '/usr/bin/git -C /r commit -m y', 'zsh -c git commit -m y',
    'node /x/node_modules/.bin/vitest run', 'node /x/node_modules/vitest/vitest.mjs run',
    '/usr/bin/python3 -m mypy src', 'python -m pytest -q', 'pytest -q', 'dotnet test X.csproj',
    'npx vitest run', 'pnpm exec vitest', 'sh .husky/pre-push', 'npx lint-staged',
    'node /x/node_modules/@playwright/test/cli.js test', 'bash -c "cd /r && git push origin b"',
    'FOO=1 env BAR=2 pytest',
]
NOT_HEAVY = [
    '/Applications/Xcode.app/Contents/Developer/usr/bin/git -c protocol.ext.allow=never -c hook.pre-push.enabled=false '
    '-c hook.pre-commit.enabled=false fsmonitor--daemon run',
    '/bin/sh -c exec 3<&0; "$@" & watcher=$!; (read -r _ <&3; kill 0) & stopper=$!; wait $watcher; kill $stopper '
    'sh /usr/bin/git -c hook.pre-push.enabled=false fsmonitor--daemon run',
    'git -c hook.pre-push.enabled=false status', 'grep -r vitest src', 'vim pytest.ini', 'git log --grep push',
    'dotnet build', 'cat mypy.ini', 'python3 -m http.server', 'node server.js',
]


class Classify(unittest.TestCase):
    def test_heavy(self):
        for c in HEAVY:
            self.assertTrue(m.is_heavy_command(c), c)

    def test_not_heavy(self):
        for c in NOT_HEAVY:
            self.assertFalse(m.is_heavy_command(c), c)

    def test_find_foreign_drops_fsmonitor(self):
        rows = [(1, 0, '10:00', '/sbin/launchd'), (1000, 1, '00:01', 'python3 slot run -- x'),
                (2000, 1, '12:00', NOT_HEAVY[0]), (2001, 1, '01:00', 'git push origin b')]
        self.assertEqual([f[0] for f in m.find_foreign(rows, 1000)], [2001])

    def test_cputime(self):
        self.assertAlmostEqual(m.parse_cputime('0:01.50'), 1.5)
        self.assertAlmostEqual(m.parse_cputime('1:02:03.00'), 3723.0)
        self.assertAlmostEqual(m.parse_cputime('1-00:00:01'), 86401.0)
        self.assertEqual(m.parse_cputime('bad'), 0.0)


class Activity(unittest.TestCase):
    def test_idle_process_is_ignored_busy_one_kept(self):
        idle = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(30)'])
        busy = subprocess.Popen([sys.executable, '-c', 'import time\nt=time.time()\nwhile time.time()-t<30: pass'])
        try:
            time.sleep(0.5)
            found = [(idle.pid, '00:01', 'pytest'), (busy.pid, '00:01', 'pytest')]
            self.assertEqual([f[0] for f in m.active_foreign(found, gap=1.0)], [busy.pid])
        finally:
            for p in (idle, busy):
                p.kill(); p.wait()

    def test_child_cpu_counts_for_parent(self):
        parent = subprocess.Popen(['sh', '-c', '%s -c "import time\nt=time.time()\nwhile time.time()-t<30: pass"; :'
                                   % sys.executable])
        try:
            time.sleep(0.5)
            self.assertEqual(len(m.active_foreign([(parent.pid, '00:01', 'sh -c pytest')], gap=1.0)), 1)
        finally:
            stats = m.proc_stats()
            for p in reversed(m.tree_pids(stats, parent.pid)):
                try: os.kill(p, 9)
                except OSError: pass
            parent.wait()


class Meter(unittest.TestCase):
    def test_meter_records_peaks_and_cleans_up(self):
        class St: pass
        st = St(); st.dir = tempfile.mkdtemp(dir=os.environ.get('TMPDIR'))
        os.environ['SLOT_METER_SECONDS'] = '1'
        # 60 MB of random bytes, every page written again and again: memory of one repeated byte
        # that is never touched again is what macOS compresses first, and the RSS then drops.
        busy = subprocess.Popen([sys.executable, '-c',
                                 'import os, time\nx = bytearray(os.urandom(60 * 1024 * 1024))\n'
                                 't = time.time()\nwhile time.time() - t < 3.5:\n'
                                 '    for i in range(0, len(x), 4096): x[i] ^= 1'])
        try:
            meter = m.JobMeter(st, busy.pid, 999999).start()
            time.sleep(2.5)
            live = m.read_metrics(st, 999999)
            self.assertIsNotNone(live)
            busy.wait()
            meter.stop()
            s = meter.summary()
        finally:
            os.environ.pop('SLOT_METER_SECONDS', None)
        self.assertGreaterEqual(s['peak_rss_mb'], 50)
        self.assertGreater(s['peak_cpu_pct'], 30)
        self.assertGreater(s['samples'], 1)
        self.assertIsNone(m.read_metrics(st, 999999))
        for k in ('peak_vm_rss_mb', 'swap_growth_mb', 'min_free_mem_pct', 'peak_vm_cpu_pct'):
            self.assertIn(k, s)


class Marks(unittest.TestCase):
    def render(self, d):
        m.STATUS_COLOR = False
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            m.print_readable(d)
        return buf.getvalue()

    def test_not_started_mark_after_a_minute(self):
        import test_readable_status as tr
        d = tr.data()
        h = d['lanes']['heavy']['holders'][0]
        h.update({'preflight': True, 'age_s': 30})
        self.assertIn('checking before it starts', self.render(d))
        h.update({'age_s': 125, 'waiting_on': 'outside process 42 (git push origin b)'})
        self.assertIn('NOT STARTED after 2m05: waiting on outside process 42 (git push origin b)', self.render(d))

    def test_idle_mark(self):
        import test_readable_status as tr
        d = tr.data()
        h = d['lanes']['heavy']['holders'][0]
        h['metrics'] = {'idle_s': 100}
        self.assertNotIn('idle?', self.render(d))
        h['metrics'] = {'idle_s': 420}
        self.assertIn('idle? no CPU for 7m', self.render(d))


if __name__ == '__main__':
    unittest.main()

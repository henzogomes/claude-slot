"""`slot stats` (2026-12-10)."""
import contextlib, importlib.machinery, importlib.util, io, json, os, subprocess, sys, tempfile, time, unittest

SLOT = os.environ.get('SLOT_BIN') or os.path.join(os.path.dirname(os.path.abspath(__file__)), os.pardir, 'bin', 'slot')
loader = importlib.machinery.SourceFileLoader('slot_stats', SLOT)
spec = importlib.util.spec_from_loader('slot_stats', loader)
m = importlib.util.module_from_spec(spec)
loader.exec_module(m)
NOW = time.time()


def job(label, cwd='/u/Code/worktrees/ACME.WEB.APP.Shop-API/1-x', wait=60, run=30, lane='heavy', exit=0,
        uses='host', meter=None, session=None, ago=3600):
    return {'label': label, 'cwd': cwd, 'wait_s': wait, 'run_s': run, 'lane': lane, 'weight': lane, 'exit': exit,
            'uses': uses, 'meter': meter, 'session': session, 'ended_at': NOW - ago}


class Helpers(unittest.TestCase):
    def test_since(self):
        self.assertAlmostEqual(m.parse_since('2d', NOW), NOW - 172800)
        self.assertAlmostEqual(m.parse_since('90m', NOW), NOW - 5400)
        self.assertEqual(time.strftime('%Y-%m-%d', time.localtime(m.parse_since('2026-12-01'))), '2026-12-01')
        with self.assertRaises(ValueError):
            m.parse_since('soon')

    def test_kind_and_repo(self):
        self.assertEqual(m.job_kind('424204 API tests red/green'), 'api tests red/green')
        self.assertEqual(m.job_kind('push fix/424205-queue-filter-fe (FE, retry)'), 'push fix')
        self.assertEqual(m.job_kind('424206'), '(ids only)')
        self.assertEqual(m.job_repo('/u/Code/worktrees/ACME.WEB.APP.Shop-API/1-x'), 'Shop-API')
        self.assertEqual(m.job_repo('/u/Repos/notes'), 'notes')

    def test_pct(self):
        self.assertEqual(m.pct([1, 2, 3, 4, 5, 6, 7, 8, 9, 10], 50), 5)
        self.assertEqual(m.pct([1, 2, 3, 4, 5, 6, 7, 8, 9, 10], 90), 9)
        self.assertIsNone(m.pct([], 50))


class Build(unittest.TestCase):
    def rows(self):
        small = {'samples': 4, 'peak_rss_mb': 300, 'peak_cpu_pct': 80, 'peak_vm_cpu_pct': 0}
        big = {'samples': 4, 'peak_rss_mb': 2048, 'peak_cpu_pct': 400, 'peak_vm_cpu_pct': 0}
        return ([job('yarn install', run=10, wait=600) for _ in range(4)] +
                [job('push fix/1-a', run=20, wait=300, meter=small) for _ in range(3)] +
                [job('vitest run 7', run=30, wait=900, meter=big) for _ in range(3)] +
                [job('dotnet tests', run=400, wait=60) for _ in range(5)] +
                [job('commit 5', lane='light', run=5, wait=0, session='batch-b') for _ in range(6)] +
                [job('old', ago=30 * 86400)])

    def test_summary_and_candidates(self):
        rows = [r for r in self.rows() if r['ended_at'] >= NOW - 7 * 86400]
        d = m.build_stats(rows, NOW - 7 * 86400)
        self.assertEqual((d['all']['jobs'], d['heavy']['jobs'], d['light']['jobs']), (21, 15, 6))
        names = [(c['kind'], c['basis']) for c in d['light_candidates']]
        self.assertIn(('yarn install', 'run time only'), names)
        self.assertIn(('push fix', 'measured (3 jobs)'), names)
        self.assertNotIn('vitest run', [c['kind'] for c in d['light_candidates']])   # measured big
        self.assertNotIn('dotnet tests', [c['kind'] for c in d['light_candidates']])  # too long
        self.assertNotIn('commit', [c['kind'] for c in d['light_candidates']])        # already light
        self.assertEqual(d['by_kind'][0]['kind'], 'vitest run')                          # most waited
        self.assertIn('batch-b', d['by_session'])

    def test_container_kinds_need_measurements_that_show_no_containers(self):
        quiet = {'samples': 4, 'peak_rss_mb': 200, 'peak_cpu_pct': 40, 'peak_vm_cpu_pct': 2, 'swap_growth_mb': 0}
        busy_vm = dict(quiet, peak_vm_cpu_pct=180)
        swapping = dict(quiet, swap_growth_mb=900)
        rows = ([job('api push', uses='containers', run=20) for _ in range(3)] +
                [job('api lint', uses='containers', run=20, meter=quiet) for _ in range(3)] +
                [job('api tests', uses='containers', run=20, meter=busy_vm) for _ in range(3)] +
                [job('fe check', run=20, meter=swapping) for _ in range(3)])
        kinds = [c['kind'] for c in m.build_stats(rows, NOW - 86400)['light_candidates']]
        self.assertEqual(kinds, ['api lint'])

    def test_render_and_empty(self):
        m.STATUS_COLOR = False
        out = {}
        for name, rows in (('full', self.rows()), ('empty', [])):
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                m.print_stats(m.build_stats(rows, NOW - 86400 * 60), 15)
            out[name] = buf.getvalue()
        self.assertIn('22 jobs (16 heavy, 6 light)', out['full'])
        for text in ('WAITING', 'HEAVY WAIT BY HOUR', 'BY SESSION', '[batch-b]', 'BY KIND OF JOB', 'vitest run',
                     'Shop-API', 'LOOK LIGHT', 'yarn install', 'run time only', 'measured (3 jobs)'):
            self.assertIn(text, out['full'])
        self.assertNotIn('\033[', out['full'])
        self.assertIn('slot stats', out['empty'])
        self.assertIn('0 jobs', out['empty'])
        self.assertNotIn('WAITING', out['empty'])            # no tables for nothing

    def test_old_dict_and_list_sessions(self):
        """Logs from an older slot hold the session as a record (dict) or a list of them; stats must group
        them by name instead of crashing (TypeError: unhashable dict)."""
        rec = {'id': '82858644-cb41-4207-af39-2ab60c35b0aa', 'short': '82858644', 'name': 'linux-box'}
        rows = [job('push a', session=rec), job('push b', session=[rec]), job('push c', session={'short': 'f4105ae3'}),
                job('push d', session='plain')]
        st = tempfile.mkdtemp(dir=os.environ.get('TMPDIR'))
        with open(os.path.join(st, 'log.jsonl'), 'w') as f:
            for r in rows:
                f.write(json.dumps(r) + '\n')
        env = dict(os.environ, SLOT_STATE_DIR=st)
        p = subprocess.run([sys.executable, SLOT, 'stats', '--json', '--since', '7d'], capture_output=True,
                           text=True, env=env, timeout=30)
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertNotIn('Traceback', p.stderr)
        self.assertIn('linux-box', p.stdout)
        self.assertNotIn("'id'", p.stdout)
        m.STATUS_COLOR = False
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            m.print_stats(m.build_stats(rows, NOW - 86400 * 60), 15)
        self.assertIn('[linux-box]', buf.getvalue())

    def test_cli_on_a_state_dir(self):
        st = tempfile.mkdtemp(dir=os.environ.get('TMPDIR'))
        with open(os.path.join(st, 'log.jsonl'), 'w') as f:
            for r in self.rows():
                f.write(json.dumps(r) + '\n')
            f.write('garbage\n')
        env = dict(os.environ, SLOT_STATE_DIR=st)
        p = subprocess.run([sys.executable, SLOT, 'stats', '--json', '--since', '7d'], capture_output=True,
                           text=True, env=env, timeout=30)
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertEqual(json.loads(p.stdout)['all']['jobs'], 21)
        p = subprocess.run([sys.executable, SLOT, 'stats', '--since', 'x'], capture_output=True, text=True, env=env)
        self.assertEqual(p.returncode, 2)


class HeavyDefault(unittest.TestCase):
    def test_missing_file_means_one_heavy_seat(self):
        class St: pass
        st = St(); st.heavy_max_path = os.path.join(tempfile.mkdtemp(dir=os.environ.get('TMPDIR')), 'heavy_max')
        saved = os.environ.pop('SLOT_HEAVY_MAX', None)
        try:
            self.assertEqual(m.heavy_capacity(st), (1, 'default'))
            with open(st.heavy_max_path, 'w') as f:
                f.write('2\n')
            self.assertEqual(m.heavy_capacity(st)[0], 2)
            with open(st.heavy_max_path, 'w') as f:
                f.write('9\n')
            self.assertEqual(m.heavy_capacity(st)[0], 2)   # never above the limit
        finally:
            if saved is not None:
                os.environ['SLOT_HEAVY_MAX'] = saved


if __name__ == '__main__':
    unittest.main()

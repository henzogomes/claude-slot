"""RECENTLY FINISHED list in `slot status` (2026-12-10)."""
import contextlib, importlib.machinery, importlib.util, io, json, os, sys, tempfile, unittest

SLOT = os.environ.get('SLOT_BIN') or os.path.join(os.path.dirname(os.path.abspath(__file__)), os.pardir, 'bin', 'slot')
loader = importlib.machinery.SourceFileLoader('slot_recent', SLOT)
spec = importlib.util.spec_from_loader('slot_recent', loader)
m = importlib.util.module_from_spec(spec)
loader.exec_module(m)
import test_readable_status as tr


class St(object):
    def __init__(self, rows):
        self.dir = tempfile.mkdtemp(dir=os.environ.get('TMPDIR'))
        self.logpath = os.path.join(self.dir, 'log.jsonl')
        with open(self.logpath, 'w') as f:
            for r in rows:
                f.write((r if isinstance(r, str) else json.dumps(r)) + '\n')


def row(i, **kw):
    r = {'label': 'job %d' % i, 'exit': 0, 'ended_at': 1796940000 + i * 60, 'wait_s': 30, 'run_s': 90,
         'lane': 'heavy', 'uses': 'containers'}
    r.update(kw)
    return r


class Recent(unittest.TestCase):
    def test_newest_first_and_limit(self):
        st = St([row(i) for i in range(15)] + ['not json', '{"other": 1}'])
        got = m.recent_jobs(st, 10)
        self.assertEqual([r['label'] for r in got], ['job %d' % i for i in range(14, 4, -1)])
        self.assertEqual(m.recent_jobs(st, 0), [])

    def test_missing_log(self):
        st = St([])
        os.unlink(st.logpath)
        self.assertEqual(m.recent_jobs(st, 10), [])

    def test_table(self):
        d = tr.data()
        d['recent'] = [
            row(2, session='batch-b', exit=1, meter={'samples': 5, 'peak_rss_mb': 1536, 'peak_cpu_pct': 180.4,
                                                    'peak_vm_cpu_pct': 250.0}),
            row(1, exit=124, lane='light', uses=None),
            row(0, meter={'samples': 3, 'peak_rss_mb': 340, 'peak_cpu_pct': 12}),
        ]
        m.STATUS_COLOR = False
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            m.print_readable(d)
        out = buf.getvalue()
        self.assertIn('RECENTLY FINISHED · last 3', out)
        lines = out.splitlines()
        i = next(n for n, l in enumerate(lines) if l.startswith('RECENTLY'))
        self.assertIn('peak mem', lines[i + 1])
        self.assertRegex(lines[i + 2], r'\[batch-b\].*job 2.*heavy.*exit 1.*1\.5G\s+180%\s+250%')
        self.assertRegex(lines[i + 3], r'job 1.*light.*timed out.*-\s+-\s*$')
        self.assertRegex(lines[i + 4], r'job 0.*ok.*340M\s+12%\s+0%')

    def test_foreign_session_records_stay_short(self):
        """Another tool sharing the state folder may log the session as a record or a list of them; the
        table must show a short name and keep its columns, not print the raw record."""
        rec = {'id': '82858644-cb41-4207-af39-2ab60c35b0aa', 'short': '82858644', 'name': 'linux-box',
               'cwd': '/home/x/repo', 'ppid_chain': [[1, 'bash'], [2, 'claude']], 'source': 'env'}
        st = St([row(0, session=[rec]), row(1, session={'short': 'f4105ae3'}), row(2, session='a' * 40),
                 row(3, session='plain')])
        got = m.recent_jobs(st, 10)
        self.assertEqual([r['session'] for r in got], ['plain', 'a' * 19 + '\u2026', 'f4105ae3', 'linux-box'])
        d = tr.data()
        d['recent'] = [row(4, session=[rec, dict(rec, name='other-session')])] + got
        m.STATUS_COLOR = False
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            m.print_readable(d)
        out = buf.getvalue()
        self.assertNotIn("'id'", out)
        self.assertIn('[linux-box+other-ses\u2026]', out)
        lines = out.splitlines()
        i = next(n for n, l in enumerate(lines) if l.startswith('RECENTLY'))
        self.assertTrue(all(len(l) < 140 for l in lines[i:i + 7]), lines[i:i + 7])
        self.assertEqual(m.session_text(None), None)
        self.assertEqual(m.session_text([]), None)
        self.assertEqual(m.session_text({'id': 'abcdef1234'}), 'abcdef12')

    def test_no_section_without_history(self):
        d = tr.data()
        m.STATUS_COLOR = False
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            m.print_readable(d)
        self.assertNotIn('RECENTLY', buf.getvalue())

    def test_own_session_fallbacks(self):
        saved = dict(os.environ)
        try:
            os.environ.pop('CLAUDE_PID', None)
            os.environ['CLAUDE_CODE_SESSION_ID'] = 'abcdef1234567890'
            self.assertEqual(m.own_session(), 'abcdef12')
            os.environ.pop('CLAUDE_CODE_SESSION_ID')
            self.assertIsNone(m.own_session())
        finally:
            os.environ.clear(); os.environ.update(saved)


if __name__ == '__main__':
    unittest.main()

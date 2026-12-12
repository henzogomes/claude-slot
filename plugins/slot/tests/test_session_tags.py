"""Session tags in `slot status` (2026-12-09). Run: SLOT_BIN=$PWD/slot.new python3 -m unittest test_session_tags"""
import importlib.machinery, importlib.util, json, os, subprocess, sys, tempfile, unittest

SLOT = os.environ.get('SLOT_BIN') or os.path.join(os.path.dirname(os.path.abspath(__file__)), os.pardir, 'bin', 'slot')


def load():
    l = importlib.machinery.SourceFileLoader('slot_ut', SLOT)
    s = importlib.util.spec_from_loader('slot_ut', l)
    m = importlib.util.module_from_spec(s)
    l.exec_module(m)
    return m


class Tags(unittest.TestCase):
    def setUp(self):
        self.m = load()

    def test_plain_and_coloured(self):
        self.m.STATUS_COLOR = False
        self.assertEqual(self.m.tag('bugs'), '[bugs] ')
        self.assertEqual(self.m.tag(None), '')
        self.m.STATUS_COLOR = True
        a, b = self.m.tag('bugs'), self.m.tag('bugs')
        self.assertEqual(a, b)                         # stable colour per name
        self.assertTrue(a.startswith('\033[1;') and a.endswith('\033[0m '))

    def test_name_from_session_file(self):
        home = tempfile.mkdtemp(dir=os.environ.get('TMPDIR'))
        os.makedirs(os.path.join(home, '.claude', 'sessions'))
        with open(os.path.join(home, '.claude', 'sessions', '424242.json'), 'w') as f:
            json.dump({'name': 'batch-one'}, f)
        # The children print a line once running: reading a child's environment before it has
        # exec'd returns the parent's (a race that slower CI machines lose).
        ready = "import sys, time; print('up', flush=True); time.sleep(30)"
        p = subprocess.Popen([sys.executable, '-c', ready], stdout=subprocess.PIPE,
                             env=dict(os.environ, CLAUDE_PID='424242', CLAUDE_CODE_SESSION_ID='abcdef12-0000'))
        q = subprocess.Popen([sys.executable, '-c', ready], stdout=subprocess.PIPE,
                             env={k: v for k, v in os.environ.items() if not k.startswith('CLAUDE')})
        p.stdout.readline(); q.stdout.readline()
        try:
            old = os.environ.get('HOME')
            os.environ['HOME'] = home
            try:
                names = self.m.session_names_for([p.pid, q.pid, 'junk'])
            finally:
                os.environ['HOME'] = old
            self.assertEqual(names.get(p.pid), 'batch-one')
            self.assertNotIn(q.pid, names)              # no session env -> no tag
        finally:
            p.kill(); q.kill(); p.wait(); q.wait(); p.stdout.close(); q.stdout.close()

    def test_unnamed_session_shows_short_id(self):
        # Wait until the child runs: before its exec it still carries the parent's environment.
        p = subprocess.Popen([sys.executable, '-c', "import time; print('up', flush=True); time.sleep(30)"],
                             stdout=subprocess.PIPE,
                             env=dict(os.environ, CLAUDE_PID='999999999', CLAUDE_CODE_SESSION_ID='fedcba98-1111'))
        p.stdout.readline()
        try:
            self.assertEqual(self.m.session_names_for([p.pid]).get(p.pid), 'fedcba98')
        finally:
            p.kill(); p.wait(); p.stdout.close()

    def test_status_flags_parse(self):
        out = subprocess.run([sys.executable, SLOT, 'status', '--no-color'], capture_output=True, text=True,
                             env=dict(os.environ, SLOT_STATE_DIR=tempfile.mkdtemp(dir=os.environ.get('TMPDIR'))))
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertNotIn('\033[', out.stdout)


if __name__ == '__main__':
    unittest.main()

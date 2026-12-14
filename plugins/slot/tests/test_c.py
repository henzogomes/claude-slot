"""(2026-12-10): time asleep left out of waits/runs; keep the machine awake while a job runs."""
import importlib.machinery, importlib.util, json, os, subprocess, sys, tempfile, time, unittest

SLOT = os.environ.get('SLOT_BIN') or os.path.join(os.path.dirname(os.path.abspath(__file__)), os.pardir, 'bin', 'slot')
loader = importlib.machinery.SourceFileLoader('slot_c', SLOT)
spec = importlib.util.spec_from_loader('slot_c', loader)
m = importlib.util.module_from_spec(spec)
loader.exec_module(m)
BASE_ENV = dict((k, v) for k, v in os.environ.items()
                if not k.startswith('SLOT_') and k not in ('CLAUDE_PID', 'CLAUDE_CODE_SESSION_ID'))


class Units(unittest.TestCase):
    def test_awake_since(self):
        self.assertEqual(m.awake_since(1000.0, 50.0, 1100.0, 90.0), (40.0, 60.0))
        self.assertEqual(m.awake_since(1000.0, None, 1100.0, 90.0), (100.0, 0.0))
        self.assertEqual(m.awake_since(1000.0, 50.0, 1100.0, 200.0), (100.0, 0.0))   # never negative

    def test_awake_text(self):
        r = {'wait_s': 7200, 'wait_asleep_s': 6900, 'run_s': 30, 'run_asleep_s': 0}
        self.assertEqual(m.awake_val(r, 'wait'), 300)
        self.assertTrue(m.awake_txt(r, 'wait').endswith('*'))
        self.assertFalse(m.awake_txt(r, 'run').endswith('*'))
        self.assertEqual(m.awake_val({'wait_s': 50}, 'wait'), 50)   # old record

    def test_keep_awake_cmd_per_os(self):
        has = lambda name: '/usr/bin/' + name
        none = lambda name: None
        self.assertEqual(m.keep_awake_cmd('darwin', 42, has), ['caffeinate', '-i', '-w', '42'])
        lin = m.keep_awake_cmd('linux', 42, has, systemd_booted=True)
        self.assertEqual(lin[0], 'systemd-inhibit'); self.assertIn('--what=idle:sleep', lin); self.assertEqual(lin[-1], '42')
        self.assertIsNone(m.keep_awake_cmd('linux', 42, none, systemd_booted=True))
        self.assertIsNone(m.keep_awake_cmd('linux', 42, has, systemd_booted=False))   # container / no systemd
        self.assertIsNone(m.keep_awake_cmd('win32', 42, has))


class Cli(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp(dir=os.environ.get('TMPDIR'))
        self.state = os.path.join(self.dir, 'state')
        self.env = dict(BASE_ENV, SLOT_STATE_DIR=self.state, SLOT_SKIP_FOREIGN_CHECK='1', SLOT_METER='0',
                        SLOT_AUTO_LIGHT='0')

    def run_job(self, env):
        p = subprocess.run([sys.executable, SLOT, 'run', '--label', 'j', '--', 'sleep', '1'], env=env,
                           cwd=self.dir, capture_output=True, text=True, timeout=60)
        self.assertEqual(p.returncode, 0, p.stderr)
        with open(os.path.join(self.state, 'log.jsonl')) as f:
            return [json.loads(l) for l in f if l.strip()][-1]

    def test_job_record_and_no_leftover_awake_holder(self):
        rec = self.run_job(self.env)
        self.assertLess(rec['wait_asleep_s'], 5); self.assertLess(rec['run_asleep_s'], 5)
        if sys.platform == 'darwin':
            self.assertEqual(rec['kept_awake'], 'caffeinate')
            # A caffeinate whose watched pid is gone is a leftover. Other slot jobs on the machine
            # (other suites, other sessions) can be caught in the instant between their job's end
            # and their caffeinate's exit, so only one still there a moment later counts.
            def orphans():
                found = set()
                out = subprocess.run(['ps', '-axo', 'pid=,command='], capture_output=True, text=True).stdout
                for line in out.splitlines():
                    parts = line.split()
                    if len(parts) >= 5 and parts[1] == 'caffeinate' and parts[2:4] == ['-i', '-w']:
                        target = int(parts[4])
                        try:
                            os.kill(target, 0)
                        except ProcessLookupError:
                            found.add((int(parts[0]), target))
                        except PermissionError:
                            pass
                return found
            first = orphans()
            if first:
                time.sleep(1.0)
                left = first & orphans()
                self.assertFalse(left, 'caffeinate still running for finished pid(s) %s'
                                 % sorted(t for _, t in left))
        elif sys.platform.startswith('linux') and not os.path.isdir('/run/systemd/system'):
            self.assertIsNone(rec['kept_awake'])      # no systemd (e.g. a container): no inhibitor, none claimed

    def test_keep_awake_off(self):
        rec = self.run_job(dict(self.env, SLOT_KEEP_AWAKE='0'))
        self.assertIsNone(rec['kept_awake'])


if __name__ == '__main__':
    unittest.main()

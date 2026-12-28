"""Live `slot status` view (2026-12-10): refreshes in a terminal, one snapshot otherwise."""
import os, pty, re, select, signal, subprocess, sys, tempfile, time, unittest

# These tests check the readable layout: their children never get SLOT_STATUS_VERBOSE (the suite sets it
# for the older text checks). Never change os.environ here: other test modules share this process.
CHILD_ENV = dict((k, v) for k, v in os.environ.items() if k != 'SLOT_STATUS_VERBOSE')
# An empty state folder of their own: never read the machine's real queue.
CHILD_ENV['SLOT_STATE_DIR'] = tempfile.mkdtemp(prefix='slot-live-', dir=os.environ.get('TMPDIR'))
SLOT = os.environ.get('SLOT_BIN') or os.path.join(os.path.dirname(os.path.abspath(__file__)), os.pardir, 'bin', 'slot')


def read_until(fd, deadline):
    buf = b''
    while time.time() < deadline:
        r, _, _ = select.select([fd], [], [], 0.2)
        if not r:
            continue
        try:
            chunk = os.read(fd, 65536)
        except OSError:
            break
        if not chunk:
            break
        buf += chunk
    return buf


class Live(unittest.TestCase):
    def test_pipe_gets_one_snapshot(self):
        p = subprocess.run([sys.executable, SLOT, 'status', '--no-color'], capture_output=True, text=True,
                           timeout=20, env=CHILD_ENV)
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertEqual(len(re.findall(r'(?m)^slot( \S+)? · ', p.stdout)), 1)
        self.assertNotIn('refreshing every', p.stdout)

    def live(self, *keys):
        """`slot status --every 30` in a terminal, then `stty -a` of that terminal. Types each of
        `keys`; returns (seconds until the shell ended after the last one, everything printed)."""
        pid, fd = pty.fork()
        if pid == 0:
            os.execve('/bin/sh', ['sh', '-c', '"$1" "$2" status --every 30; echo "exit=$?"; stty -a',
                                  'sh', sys.executable, SLOT], CHILD_ENV)
        try:
            out = b''
            end = time.time() + 15
            while b'refreshing every' not in out and time.time() < end:
                out += read_until(fd, time.time() + 0.3)
            for key in keys[:-1]:
                os.write(fd, key)
                out += read_until(fd, time.time() + 0.6)
                self.assertEqual(os.waitpid(pid, os.WNOHANG), (0, 0), 'ended on %r' % key)
            typed = time.time()
            os.write(fd, keys[-1])
            out += read_until(fd, typed + 15)       # ends early when the terminal closes
            # The terminal can close a moment before the shell can be reaped (seen on Linux CI),
            # so wait briefly for it instead of checking once.
            reap_by = time.time() + 5
            done = os.waitpid(pid, os.WNOHANG)[0]
            while not done and time.time() < reap_by:
                time.sleep(0.05)
                done = os.waitpid(pid, os.WNOHANG)[0]
            if not done:
                os.kill(pid, signal.SIGKILL)
                os.waitpid(pid, 0)
                self.fail('live view did not exit on %r' % keys[-1])
        finally:
            os.close(fd)
        return time.time() - typed, out.decode('utf-8', 'replace')

    def assert_terminal_restored(self, text):
        settings = text.split('exit=0', 1)[1].split()
        for flag in ('icanon', 'echo'):
            self.assertIn(flag, settings)

    def test_q_quits_at_once_and_restores_the_terminal(self):
        for key in (b'q', b'Q'):
            took, text = self.live(key)
            self.assertLess(took, 20, text)         # well before the next refresh
            self.assertIn('q or Ctrl-C to stop', text)
            self.assertIn('\x1b[?25h', text)
            self.assert_terminal_restored(text)

    def test_other_keys_neither_quit_nor_refresh(self):
        _, text = self.live(b'x', b'\n', b'q')
        self.assertEqual(text.count('refreshing every 30s'), 1, text)
        self.assert_terminal_restored(text)

    def test_terminal_refreshes_and_ctrl_c_exits_clean(self):
        pid, fd = pty.fork()
        if pid == 0:
            os.execve(sys.executable, [sys.executable, SLOT, 'status', '--every', '1'], CHILD_ENV)
        try:
            out = read_until(fd, time.time() + 3.5)
            os.kill(pid, signal.SIGINT)
            out += read_until(fd, time.time() + 3)
            end = time.time() + 15   # generous: the suite runs beside other jobs
            st = None
            while time.time() < end:
                done, st = os.waitpid(pid, os.WNOHANG)
                if done:
                    break
                time.sleep(0.1)
            else:
                os.kill(pid, signal.SIGKILL)
                os.waitpid(pid, 0)
                self.fail('live view did not exit on Ctrl-C')
        finally:
            os.close(fd)
        t = out.decode('utf-8', 'replace')
        self.assertGreaterEqual(t.count('refreshing every 1s'), 3)
        self.assertTrue(os.WIFEXITED(st) and os.WEXITSTATUS(st) == 0, st)
        self.assertIn('\x1b[?25h', t[-20:])
        self.assertNotIn('Traceback', t)

    def test_once_in_terminal_prints_one(self):
        pid, fd = pty.fork()
        if pid == 0:
            os.execve(sys.executable, [sys.executable, SLOT, 'status', '--once'], CHILD_ENV)
        try:
            out = read_until(fd, time.time() + 10)
            _, st = os.waitpid(pid, 0)
        finally:
            os.close(fd)
        t = re.sub(r'\x1b\[[0-9;]*m', '', out.decode('utf-8', 'replace'))
        self.assertEqual(len(re.findall(r'(?m)^slot( \S+)? · ', t)), 1)
        self.assertNotIn('refreshing every', t)


if __name__ == '__main__':
    unittest.main()

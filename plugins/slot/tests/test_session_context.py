"""The plugin's SessionStart hook (scripts/session-context): output shape and content."""
import json, os, stat, subprocess, sys, tempfile, unittest

HERE = os.path.dirname(os.path.abspath(__file__))
PLUGIN = os.path.dirname(HERE)
SCRIPT = os.path.join(PLUGIN, 'scripts', 'session-context')
SLOT = os.path.join(PLUGIN, 'bin', 'slot')


def run(args, path):
    env = dict(os.environ, PATH=path)
    r = subprocess.run([sys.executable, SCRIPT] + args, input='{"hook_event_name": "SessionStart"}',
                       env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, universal_newlines=True,
                       timeout=30)
    return r


class SessionContext(unittest.TestCase):
    def setUp(self):
        self.empty = tempfile.mkdtemp(dir=os.environ.get('TMPDIR'))

    def test_rules_block_shape(self):
        r = run([SLOT], self.empty)
        self.assertEqual((r.returncode, r.stderr), (0, ''))
        out = json.loads(r.stdout)
        self.assertEqual(set(out), {'hookSpecificOutput'})
        hso = out['hookSpecificOutput']
        self.assertEqual(set(hso), {'hookEventName', 'additionalContext'})
        self.assertEqual(hso['hookEventName'], 'SessionStart')
        text = hso['additionalContext']
        self.assertLessEqual(len(text.splitlines()), 25)
        for must in ('slot run --label "<what>" --est <secs> -- <real command>', 'run_in_background',
                     '--weight light', '--class batch', '--urgent', '124', '70', 'slot status',
                     'slot stats', 'PID of its slot wrapper', 'sub-agent', 'never a wrapper script'):
            self.assertIn(must, text)

    def test_slot_found_on_path(self):
        d = tempfile.mkdtemp(dir=os.environ.get('TMPDIR'))
        fake = os.path.join(d, 'slot')
        with open(fake, 'w') as f:
            f.write('#!/bin/sh\n')
        os.chmod(fake, 0o755)
        r = run(['/nonexistent/slot'], d)
        self.assertIn('slot run --label', json.loads(r.stdout)['hookSpecificOutput']['additionalContext'])

    def test_slot_missing_says_so_in_one_line(self):
        r = run(['/nonexistent/slot'], self.empty)
        self.assertEqual(r.returncode, 0)
        text = json.loads(r.stdout)['hookSpecificOutput']['additionalContext']
        self.assertEqual(len(text.splitlines()), 1)
        self.assertIn('not found', text)

    def test_executable_bits(self):
        for p in (SCRIPT, os.path.join(PLUGIN, 'scripts', 'guard'), os.path.join(PLUGIN, 'scripts', 'probe-report'), SLOT):
            self.assertTrue(os.stat(p).st_mode & stat.S_IXUSR, p)

    def test_hooks_json_wires_both_hooks(self):
        with open(os.path.join(PLUGIN, 'hooks', 'hooks.json')) as f:
            hooks = json.load(f)['hooks']
        ss = hooks['SessionStart'][0]
        self.assertEqual(ss['matcher'], 'startup|resume|clear|compact')
        self.assertIn('${CLAUDE_PLUGIN_ROOT}/scripts/session-context', ss['hooks'][0]['command'])
        pre = hooks['PreToolUse'][0]
        self.assertEqual(pre['matcher'], 'Bash')
        self.assertIn('${CLAUDE_PLUGIN_ROOT}/scripts/guard', pre['hooks'][0]['command'])
        self.assertIn('${CLAUDE_PLUGIN_ROOT}/bin/slot', pre['hooks'][0]['command'])


if __name__ == '__main__':
    unittest.main()

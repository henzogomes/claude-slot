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
                     '--weight light', '--weight lowcpu', '--class batch', '--urgent', '124', '70', 'slot status',
                     'slot stats', 'PID of its slot wrapper', 'sub-agent', 'never a wrapper script',
                     'take the `browser` lock', 'close tool'):
            self.assertIn(must, text)

    def rules_env_run(self, rules):
        d = tempfile.mkdtemp(dir=os.environ.get('TMPDIR'))
        p = os.path.join(d, 'rules.json')
        with open(p, 'w') as f:
            json.dump(rules, f)
        env = dict(os.environ, PATH=self.empty, SLOT_RULES=p)
        r = subprocess.run([sys.executable, SCRIPT, SLOT], input='{}', env=env, stdout=subprocess.PIPE,
                           stderr=subprocess.PIPE, universal_newlines=True, timeout=30)
        self.assertEqual((r.returncode, r.stderr), (0, ''))
        return json.loads(r.stdout)['hookSpecificOutput']['additionalContext']

    def test_browser_line_follows_the_rules_file(self):
        self.assertNotIn('Browser tools', self.rules_env_run({'browser_lock': False}))
        self.assertIn('take the `pw` lock', self.rules_env_run({'browser_lock': {'lock': 'pw'}}))
        self.assertIn('take the `browser` lock', self.rules_env_run({'browser_lock': 'bad'}))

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
        for p in (SCRIPT, os.path.join(PLUGIN, 'scripts', 'guard'), os.path.join(PLUGIN, 'scripts', 'probe-report'),
                  os.path.join(PLUGIN, 'scripts', 'browser-lock'), SLOT):
            self.assertTrue(os.stat(p).st_mode & stat.S_IXUSR, p)

    def test_hooks_json_wires_the_hooks(self):
        with open(os.path.join(PLUGIN, 'hooks', 'hooks.json')) as f:
            hooks = json.load(f)['hooks']
        ss = hooks['SessionStart'][0]
        self.assertEqual(ss['matcher'], 'startup|resume|clear|compact')
        self.assertIn('${CLAUDE_PLUGIN_ROOT}/scripts/session-context', ss['hooks'][0]['command'])
        pre = hooks['PreToolUse'][0]
        self.assertEqual(pre['matcher'], 'Bash')
        self.assertIn('${CLAUDE_PLUGIN_ROOT}/scripts/guard', pre['hooks'][0]['command'])
        self.assertIn('${CLAUDE_PLUGIN_ROOT}/bin/slot', pre['hooks'][0]['command'])
        # the browser lock: every MCP tool, filtered inside the script; the timeout is above the wait
        for event in ('PreToolUse', 'PostToolUse'):
            entry = [e for e in hooks[event] if e['matcher'] == 'mcp__.*']
            self.assertEqual(len(entry), 1, event)
            h = entry[0]['hooks'][0]
            self.assertIn('${CLAUDE_PLUGIN_ROOT}/scripts/browser-lock', h['command'])
            self.assertIn('${CLAUDE_PLUGIN_ROOT}/bin/slot', h['command'])
        pre_timeout = [e for e in hooks['PreToolUse'] if e['matcher'] == 'mcp__.*'][0]['hooks'][0]['timeout']
        self.assertGreaterEqual(pre_timeout, 660)
        self.assertEqual(set(hooks), {'SessionStart', 'PreToolUse', 'PostToolUse'})


if __name__ == '__main__':
    unittest.main()

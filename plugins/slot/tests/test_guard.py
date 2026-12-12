"""The plugin's PreToolUse guard (scripts/guard) and slot's command_kind() that it relies on."""
import importlib.machinery, importlib.util, json, os, subprocess, sys, tempfile, time, unittest

HERE = os.path.dirname(os.path.abspath(__file__))
PLUGIN = os.path.dirname(HERE)
SLOT = os.environ.get('SLOT_BIN') or os.path.join(PLUGIN, 'bin', 'slot')
GUARD = os.path.join(PLUGIN, 'scripts', 'guard')


def load(name, path):
    loader = importlib.machinery.SourceFileLoader(name, path)
    spec = importlib.util.spec_from_loader(name, loader)
    mod = importlib.util.module_from_spec(spec)
    loader.exec_module(mod)
    return mod


m = load('slot_guard_test', SLOT)
g = load('guard_under_test', GUARD)

HEAVY = [
    ('yarn test', 'yarn test'), ('npm run build', 'npm build'), ('pnpm typecheck', 'pnpm typecheck'),
    ('yarn test:unit --silent', 'yarn test:unit'), ('npx tsc --noEmit', 'npx tsc'), ('tsc -p .', 'typecheck'),
    ('npx vitest run', 'vitest'), ('yarn vitest run src/a.test.ts', 'vitest'), ('pytest -q', 'pytest'),
    ('python3 -m pytest tests/', 'pytest'), ('mypy .', 'mypy'), ('npx playwright test', 'playwright test'),
    ('dotnet test', 'dotnet test'), ('dotnet build -c Release', 'dotnet build'), ('cargo test', 'cargo test'),
    ('go test ./...', 'go test'), ('make test', 'make test'), ('./gradlew build', 'gradlew build'),
    ('mvn -q verify', 'mvn verify'), ('jest --ci', 'jest run'), ('git push origin main', 'git push'),
    ('git -C repo push', 'git push'), ('git commit -m "fix push"', 'git commit'),
    ('timeout 600 pytest', 'pytest'), ('env -u CLAUDE_PID A=1 pytest', 'pytest'),
    ('sh -c "cd a && pytest"', 'pytest'), ('bash -lc "yarn build"', 'yarn build'),
]
NOT_HEAVY = [
    'git status', 'git log --oneline', 'git diff', 'grep vitest src', 'echo pytest', 'cat push.log',
    'ls tests', 'git push --no-verify origin x', 'git commit -n -m x', 'git commit --no-verify -m x',
    'yarn install', 'yarn lint', 'npm run lint', 'python3 script.py', 'python3 -m unittest', 'tsc --version',
    'go version', 'cargo fmt', 'make', 'rg "git push"', 'gh pr create --body "run yarn test"',
    'dotnet --info', 'node -e "console.log(1)"', 'docker ps',
]


def run_guard(command, env_extra=None, raw=None, slot_arg=SLOT):
    state = tempfile.mkdtemp(dir=os.environ.get('TMPDIR'))
    env = dict((k, v) for k, v in os.environ.items() if not k.startswith('SLOT_'))
    env['SLOT_STATE_DIR'] = state
    env.update(env_extra or {})
    payload = raw if raw is not None else json.dumps({
        'session_id': 'sess-1', 'cwd': '/w', 'hook_event_name': 'PreToolUse', 'tool_name': 'Bash',
        'tool_input': {'command': command}})
    args = [sys.executable, GUARD] + ([slot_arg] if slot_arg else [])
    r = subprocess.run(args, input=payload, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                       universal_newlines=True, timeout=30)
    log = os.path.join(state, 'guard.jsonl')
    recs = []
    if os.path.exists(log):
        with open(log) as f:
            recs = [json.loads(l) for l in f]
    return r, (json.loads(r.stdout) if r.stdout.strip() else None), recs


class CommandKind(unittest.TestCase):
    def test_heavy(self):
        for cmd, kind in HEAVY:
            self.assertEqual(m.command_kind(cmd), kind, cmd)

    def test_not_heavy(self):
        for cmd in NOT_HEAVY:
            toks_ok = all(m.command_kind(' '.join(t)) is None for t in g.simple_commands(cmd))
            self.assertTrue(toks_ok, cmd)


class Parsing(unittest.TestCase):
    def find(self, cmd):
        return [k for k, _ in g.find_heavy(cmd, m)]

    def test_compound_commands(self):
        self.assertEqual(self.find('cd web && yarn test'), ['yarn test'])
        self.assertEqual(self.find('git add a.py; git commit -m x || echo failed'), ['git commit'])
        self.assertEqual(self.find('pytest -q 2>&1 | tail -20'), ['pytest'])
        self.assertEqual(self.find('(cd a && pytest) && (cd b && yarn build)'), ['pytest', 'yarn build'])
        self.assertEqual(self.find('echo start\npytest -q\necho done'), ['pytest'])
        self.assertEqual(self.find('VAR=1 OTHER=2 pytest'), ['pytest'])

    def test_redirections_are_not_arguments(self):
        """A rewrite suggestion must never pass `2>` or a redirect target to the program
        (found on Linux: `git push ... 2>&1 | tail -1` suggested `-- git push ... '2>'`)."""
        def texts(cmd):
            return [t for _, t in g.find_heavy(cmd, m)]
        for cmd in ('git push --dry-run origin main 2>&1 | tail -1', 'git push --dry-run origin main >out 2>&1',
                    'git push --dry-run origin main 2>/dev/null', 'git push --dry-run origin main >&2',
                    'git push --dry-run origin main 2> err.txt', 'git push --dry-run origin main &>log',
                    'git push --dry-run origin main >> log 2>&1; echo done'):
            self.assertEqual(texts(cmd), ['git push --dry-run origin main'], cmd)
        self.assertEqual(texts('pytest -q < /dev/null'), ['pytest -q'])
        self.assertEqual(texts('git log --grep "a>b" && pytest -q'), ['pytest -q'])

    def test_wrapped_commands_are_left_alone(self):
        for cmd in ('slot run --label t --est 60 -- pytest -q',
                    '~/.claude/bin/slot run -- git push origin x',
                    '"${CLAUDE_PLUGIN_ROOT}/bin/slot" run --weight light -- yarn vitest run a.test.ts',
                    'python3 /opt/slot/bin/slot run -- yarn build',
                    'cd repo && slot run --class batch -- sh -c "yarn test && yarn build"',
                    'env FOO=1 slot run -- git push',
                    'timeout 900 slot run -- dotnet test'):
            self.assertEqual(self.find(cmd), [], cmd)

    def test_only_the_unwrapped_part_counts(self):
        self.assertEqual(self.find('slot run -- yarn test && yarn build'), ['yarn build'])

    def test_quoted_text_and_heredocs_are_data(self):
        self.assertEqual(self.find('git log --grep "git push"'), [])
        self.assertEqual(self.find("cat > notes.txt <<'EOF'\nrun pytest then git push\nEOF\nls"), [])
        self.assertEqual(self.find('git commit -m "$(cat <<\'EOF\'\nfix pytest\nEOF\n)"'), ['git commit'])
        self.assertEqual(self.find('echo "a; pytest"'), [])

    def test_unbalanced_quotes_raise(self):
        with self.assertRaises(ValueError):
            g.simple_commands('echo "oops')


class GitHooks(unittest.TestCase):
    """git commit / git push are only heavy because a hook may run checks: in a repository with no
    git hooks the guard stays quiet about them (Henzo, 2026-12-12). Test, build and typecheck
    commands are still flagged everywhere."""
    def setUp(self):
        self.saved = dict(os.environ)
        self.root = tempfile.mkdtemp(dir=os.environ.get('TMPDIR'))
        os.environ['GIT_CONFIG_GLOBAL'] = os.path.join(self.root, 'no-global-gitconfig')
        os.environ['GIT_CONFIG_NOSYSTEM'] = '1'
        os.environ['HOME'] = self.root

    def tearDown(self):
        os.environ.clear(); os.environ.update(self.saved)

    def repo(self, name, hook=None, hooks_path=None, executable=True):
        d = os.path.join(self.root, name)
        subprocess.run(['git', 'init', '-q', d], check=True)
        if hooks_path:
            subprocess.run(['git', '-C', d, 'config', 'core.hooksPath', hooks_path], check=True)
        if hook:
            hd = os.path.join(d, hooks_path) if hooks_path else os.path.join(d, '.git', 'hooks')
            os.makedirs(hd, exist_ok=True)
            f = os.path.join(hd, hook)
            with open(f, 'w') as fh:
                fh.write('#!/bin/sh\nexit 0\n')
            os.chmod(f, 0o755 if executable else 0o644)
        return d

    def kinds(self, cmd, cwd):
        return [k for k, _ in g.find_heavy(cmd, m, cwd)]

    def test_hookless_repo_commit_and_push_are_quiet(self):
        d = self.repo('plain')
        self.assertFalse(g.repo_has_hooks(d))
        self.assertEqual(self.kinds('git commit -m x', d), [])
        self.assertEqual(self.kinds('git add a && git commit -m x && git push', d), [])

    def test_tests_are_still_flagged_in_a_hookless_repo(self):
        d = self.repo('plain')
        self.assertEqual(self.kinds('pytest -q && git commit -m x', d), ['pytest'])

    def test_repo_with_a_hook_still_warns(self):
        d = self.repo('hooked', hook='pre-push')
        self.assertTrue(g.repo_has_hooks(d))
        self.assertEqual(self.kinds('git push origin main', d), ['git push'])

    def test_core_hooks_path_is_followed(self):
        d = self.repo('husky', hook='pre-commit', hooks_path='.husky/_')
        self.assertEqual(self.kinds('git commit -m x', d), ['git commit'])

    def test_non_executable_hook_does_not_count(self):
        d = self.repo('dead', hook='pre-commit', executable=False)
        self.assertEqual(self.kinds('git commit -m x', d), [])

    def test_cd_and_dash_c_pick_the_repository(self):
        plain = self.repo('plain'); hooked = self.repo('hooked', hook='pre-commit')
        self.assertEqual(self.kinds('cd hooked && git commit -m x', self.root), ['git commit'])
        self.assertEqual(self.kinds('cd plain && git commit -m x', self.root), [])
        self.assertEqual(self.kinds('git -C hooked commit -m x', plain), ['git commit'])
        self.assertEqual(self.kinds('git -C %s commit -m x' % plain, hooked), [])

    def test_not_a_repository_or_no_cwd_still_warns(self):
        self.assertEqual(self.kinds('git push', self.root), ['git push'])
        self.assertEqual(self.kinds('git push', None), ['git push'])

    def test_hook_payload_cwd_is_used(self):
        d = self.repo('plain')
        raw = json.dumps({'session_id': 's', 'cwd': d, 'tool_name': 'Bash',
                          'tool_input': {'command': 'git commit -m x && git push'}})
        r, out, recs = run_guard(None, raw=raw)
        self.assertIsNone(out)
        self.assertEqual(recs, [])


class Hook(unittest.TestCase):
    def test_warn_is_the_default_and_never_decides_permission(self):
        r, out, recs = run_guard('cd web && yarn test')
        self.assertEqual(r.returncode, 0)
        hso = out['hookSpecificOutput']
        self.assertEqual(set(hso), {'hookEventName', 'additionalContext'})
        self.assertEqual(hso['hookEventName'], 'PreToolUse')
        text = hso['additionalContext']
        self.assertIn('slot run --label "<what>" --est <secs> -- yarn test', text)
        self.assertIn('run_in_background', text)
        self.assertIn('one heavy job at a time', text)
        self.assertEqual(len(recs), 1)
        self.assertEqual((recs[0]['mode'], recs[0]['session_id'], recs[0]['cwd'], recs[0]['kind']),
                         ('warn', 'sess-1', '/w', 'yarn test'))
        self.assertEqual(recs[0]['command'], 'cd web && yarn test')

    def test_single_command_is_suggested_verbatim(self):
        r, out, _ = run_guard('pytest -q tests/test_a.py')
        self.assertIn('-- pytest -q tests/test_a.py', out['hookSpecificOutput']['additionalContext'])

    def test_suggestion_leaves_out_redirections(self):
        r, out, _ = run_guard('git push --dry-run origin main 2>&1 | tail -1')
        ctx = out['hookSpecificOutput']['additionalContext']
        self.assertIn('-- git push --dry-run origin main', ctx)
        self.assertNotIn("'2>'", ctx)

    def test_commit_suggests_the_light_lane(self):
        r, out, _ = run_guard('git commit -m x')
        self.assertIn('slot run --weight light', out['hookSpecificOutput']['additionalContext'])

    def test_deny_mode(self):
        r, out, recs = run_guard('git push origin main', {'SLOT_GUARD': 'deny'})
        hso = out['hookSpecificOutput']
        self.assertEqual(hso['permissionDecision'], 'deny')
        self.assertIn('slot run', hso['permissionDecisionReason'])
        self.assertNotIn('additionalContext', hso)
        self.assertEqual(recs[0]['mode'], 'deny')

    def test_off_mode_and_unknown_mode(self):
        r, out, recs = run_guard('pytest', {'SLOT_GUARD': 'off'})
        self.assertEqual((r.stdout, recs), ('', []))
        r, out, recs = run_guard('pytest', {'SLOT_GUARD': 'loud'})
        self.assertIn('additionalContext', out['hookSpecificOutput'])

    def test_silent_cases(self):
        for cmd in NOT_HEAVY + ['slot run -- pytest']:
            r, out, recs = run_guard(cmd)
            self.assertEqual((r.returncode, r.stdout, recs), (0, '', []), cmd)

    def test_long_command_is_truncated_in_the_log(self):
        cmd = 'pytest ' + 'x' * 1000
        r, out, recs = run_guard(cmd)
        self.assertEqual(len(recs[0]['command']), 300)

    def test_never_breaks_the_session(self):
        for raw in ('', 'not json', '[]', '{"tool_input": {"command": 5}}', '{"tool_name": "Read"}',
                    json.dumps({'tool_name': 'Bash', 'tool_input': {'command': 'echo "unbalanced'}})):
            r, out, recs = run_guard(None, raw=raw)
            self.assertEqual((r.returncode, r.stdout, r.stderr), (0, '', ''), raw)
        r, out, recs = run_guard('pytest', slot_arg='/nonexistent/slot')
        self.assertEqual((r.returncode, r.stdout, r.stderr), (0, '', ''))

    def test_default_slot_path_is_the_plugin_bin(self):
        r, out, recs = run_guard('pytest', slot_arg=None)
        self.assertIn('additionalContext', out['hookSpecificOutput'])

    def test_fast_enough(self):
        run_guard('pytest')                                    # warm the bytecode cache
        t = time.time()
        run_guard('cd a && yarn test')
        self.assertLess(time.time() - t, 2.0)                  # generous: CI machines are slow


if __name__ == '__main__':
    unittest.main()

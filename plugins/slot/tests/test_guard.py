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
    # never the machine's own rules file: its auto_light rules would change what the guard says
    env['SLOT_RULES'] = os.path.join(state, 'no-rules.json')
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


    def test_wrapper_options_with_values_are_skipped(self):
        for cmd, kind in (
                ('timeout -k 5 -s KILL 900 git push', 'git push'), ('timeout -s KILL 900 pytest -q', 'pytest'),
                ('timeout --signal KILL --kill-after 5 900 pytest', 'pytest'), ('timeout -fs KILL .5m pytest', 'pytest'),
                ('timeout -k5 -sKILL 900 yarn test', 'yarn test'), ('timeout --signal=KILL 900 pytest', 'pytest'),
                ('env -iu HOME timeout -s "$SIG" 900 pytest', 'pytest'), ('env -C web yarn build', 'yarn build'),
                ('env --chdir web -a x yarn build', 'yarn build'), ('nice -n 5 pytest', 'pytest'),
                ('caffeinate -u pytest', 'pytest'), ('env -S "pytest -q"', 'pytest'),
                ('timeout -s KILL 900 sh -c "cd a && timeout -k 5 60 pytest"', 'pytest')):
            self.assertEqual(m.command_kind(cmd), kind, cmd)
        self.assertIsNone(m.command_kind('timeout -s KILL 900 git push --no-verify'))
        self.assertIsNone(m.command_kind('timeout -s KILL 900 git status'))

    def test_prefix_stripper_agrees_with_the_light_lane_unwrapping(self):
        for cmd in ('env -i -- A=1 x y', 'env - -u=1 x y', 'env -iv -u NAME --unset=B --unset C x y',
                    'env -uNAME timeout -fpv -k 5 -s KILL 900 x y', 'timeout --kill-after 5 --signal 9 -- 1.h x y',
                    'timeout 900 env A=1 timeout -k5 .5m /usr/bin/env B= x y'):
            toks = cmd.split()
            self.assertEqual(m.unwrap_command(toks), ['x', 'y'], cmd)
            self.assertEqual(m.strip_command_prefix(toks), ['x', 'y'], cmd)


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

    def test_wrapper_options_do_not_hide_a_heavy_command(self):
        self.assertEqual(self.find('timeout -k 5 -s KILL 900 git push 2>&1 | tail -5'), ['git push'])
        self.assertEqual(self.find('cd a && timeout -s KILL 900 pytest -q'), ['pytest'])
        self.assertEqual(self.find('timeout -k 5 -s KILL 900 slot run --label t -- pytest -q'), [])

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


class RepoFixture(object):
    """Throw-away git repositories under a temp folder, with HOME and the git config isolated."""
    def setUp(self):
        self.saved = dict(os.environ)
        self.root = tempfile.mkdtemp(dir=os.environ.get('TMPDIR'))
        os.environ['GIT_CONFIG_GLOBAL'] = os.path.join(self.root, 'no-global-gitconfig')
        os.environ['GIT_CONFIG_NOSYSTEM'] = '1'
        os.environ['HOME'] = self.root
        os.environ['SLOT_RULES'] = os.path.join(self.root, 'no-rules.json')
        os.environ.pop('SLOT_AUTO_LIGHT', None)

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


class GitHooks(RepoFixture, unittest.TestCase):
    """git commit / git push are only heavy because a hook may run checks: in a repository with no
    git hooks the guard stays quiet about them (Henzo, 2026-12-12). Test, build and typecheck
    commands are still flagged everywhere."""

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

    def test_only_the_hooks_a_command_runs_count(self):
        d = self.repo('pushonly', hook='pre-push')
        self.assertTrue(g.repo_has_hooks(d))
        self.assertFalse(g.repo_has_hooks(d, 'git commit'))
        self.assertEqual(self.kinds('git commit -m x', d), [])          # pre-push never runs on commit
        self.assertEqual(self.kinds('git push origin main', d), ['git push'])
        c = self.repo('commitonly', hook='pre-commit')
        self.assertEqual(self.kinds('git push origin main', c), [])     # no pre-push hook
        self.assertEqual(self.kinds('git commit -m x', c), ['git commit'])

    def test_no_verify_runs_no_hooks(self):
        d = self.repo('hooked', hook='pre-commit')
        self.assertEqual(self.kinds('git commit --no-verify -m x', d), [])
        self.assertEqual(self.kinds('git commit -n -m x', d), [])
        p = self.repo('pushhook', hook='pre-push')
        self.assertEqual(self.kinds('git push --no-verify origin main', p), [])
        self.assertEqual(self.kinds('git push -n origin main', p), ['git push'])   # -n is --dry-run on push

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


class LightLane(RepoFixture, unittest.TestCase):
    """The guard stays quiet about a command slot itself would move to the light lane (the automatic
    light lane: built-in kinds and the rules file's auto_light), and keeps warning when slot would run
    it heavy. One classification: the guard calls the same function `slot run` uses."""
    def write_rules(self, rules):
        p = os.path.join(self.root, 'rules.json')
        with open(p, 'w') as f:
            json.dump(rules, f)
        os.environ['SLOT_RULES'] = p
        return p

    def rules(self):
        return self.write_rules({'auto_light': [
            {'argv': ['git', 'push'], 'cwd': 'lint-only', 'kind': 'push (hook runs lint only)'},
            {'argv': ['git', 'commit'], 'cwd': 'lint-only', 'kind': 'commit (hook runs lint only)'}]})

    def test_rule_matched_commit_and_push_are_quiet(self):
        self.rules()
        d = self.repo('lint-only', hook='pre-push')
        self.repo('lint-only-c', hook='pre-commit')
        self.assertEqual(m.auto_lane_reason(['git', 'push', 'origin', 'x'], d), 'push (hook runs lint only)')
        self.assertEqual(self.kinds('git push origin x', d), [])
        self.assertEqual(self.kinds('git add a && git commit -m x && git push', d), [])
        self.assertEqual(self.kinds('cd lint-only && git push', self.root), [])

    def test_heavy_hooks_still_warn(self):
        self.rules()
        d = self.repo('full-suite', hook='pre-push')
        self.assertIsNone(m.auto_lane_reason(['git', 'push'], d))
        self.assertEqual(self.kinds('git push origin x', d), ['git push'])
        self.assertEqual(self.kinds('cd full-suite && git push', self.root), ['git push'])

    def test_only_the_heavy_part_warns(self):
        self.rules()
        d = self.repo('lint-only', hook='pre-push')
        self.assertEqual(self.kinds('git push && pytest -q', d), ['pytest'])

    def test_built_in_light_kinds_are_quiet(self):
        self.assertEqual(self.kinds('yarn vitest run src/a.test.ts', self.root), [])
        self.assertEqual(self.kinds('yarn vitest run', self.root), ['vitest'])
        self.assertEqual(self.kinds('yarn vitest run src/', self.root), ['vitest'])

    def test_git_dir_is_read_behind_wrappers(self):
        self.repo('lint-only', hook='pre-push')
        self.repo('hookless')
        cwd = os.path.join(self.root, 'hookless')
        self.assertEqual(self.kinds('timeout -s KILL 900 git -C ../lint-only push', cwd), ['git push'])
        self.assertEqual(self.kinds('env A=1 timeout 60 git -C ../lint-only push', cwd), ['git push'])
        self.assertEqual(self.kinds('timeout 60 git push', cwd), [])

    def test_timeout_and_env_are_seen_through_as_slot_would(self):
        """`slot run -- timeout 60 git push` matches the rule, so the guard is quiet too."""
        self.rules()
        d = self.repo('lint-only', hook='pre-push')
        self.assertEqual(m.auto_lane_reason(['timeout', '60', 'git', 'push'], d), 'push (hook runs lint only)')
        self.assertEqual(self.kinds('timeout 60 git push', d), [])
        self.assertEqual(self.kinds('env A=1 timeout 60 git push origin x 2>&1', d), [])
        self.assertEqual(self.kinds("timeout 60 sh -c 'cd . && env A=1 git push'", d), [])
        self.assertEqual(self.kinds("timeout 60 sh -c 'git add a && git push'", d), ['git push'])

    def test_unreadable_wrapper_keeps_it_heavy_as_slot_would(self):
        self.rules()
        d = self.repo('lint-only', hook='pre-push')
        self.assertIsNone(m.auto_lane_reason(['nice', 'git', 'push'], d))
        self.assertIsNone(m.auto_lane_reason(['timeout', '--bogus', '60', 'git', 'push'], d))
        self.assertEqual(self.kinds('timeout --bogus 60 git push', d), ['git push'])
        self.assertEqual(self.kinds('nice git push', d), ['git push'])

    def test_auto_light_off_brings_the_warning_back(self):
        self.rules()
        d = self.repo('lint-only', hook='pre-push')
        os.environ['SLOT_AUTO_LIGHT'] = '0'
        self.assertIsNone(m.auto_lane_reason(['git', 'push'], d))
        self.assertEqual(self.kinds('git push', d), ['git push'])

    def test_hook_is_silent_and_logs_nothing_for_light_commands(self):
        p = self.rules()
        d = self.repo('lint-only', hook='pre-push')
        raw = json.dumps({'session_id': 's', 'cwd': d, 'tool_name': 'Bash',
                          'tool_input': {'command': 'git push origin x'}})
        for mode in ('warn', 'deny'):
            r, out, recs = run_guard(None, raw=raw, env_extra={'SLOT_RULES': p, 'SLOT_GUARD': mode})
            self.assertEqual((r.returncode, r.stdout, recs), (0, '', []), mode)

    def test_hook_still_denies_heavy_pushes(self):
        p = self.rules()
        d = self.repo('full-suite', hook='pre-push')
        raw = json.dumps({'session_id': 's', 'cwd': d, 'tool_name': 'Bash',
                          'tool_input': {'command': 'git push origin x'}})
        r, out, recs = run_guard(None, raw=raw, env_extra={'SLOT_RULES': p, 'SLOT_GUARD': 'deny'})
        self.assertEqual(out['hookSpecificOutput']['permissionDecision'], 'deny')
        self.assertIn('auto_light', out['hookSpecificOutput']['permissionDecisionReason'])
        self.assertEqual([x['kind'] for x in recs], ['git push'])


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



# ------------------------------------------------------------------------------ in-process twins
sys.path.insert(0, HERE)   # the shared harness, from THIS folder only
import io  # noqa: E402
from unittest import mock  # noqa: E402
import slot_inproc  # noqa: E402


class HookUnit(slot_inproc.InProcess):
    def test_silent_cases(self):
        """Replaces Hook.test_silent_cases (one hook process per command): the guard's own main(),
        run in this process on the same commands, says nothing and logs nothing for them."""
        for cmd in NOT_HEAVY + ['slot run -- pytest']:
            payload = json.dumps({'session_id': 'sess-1', 'cwd': '/w', 'hook_event_name': 'PreToolUse',
                                  'tool_name': 'Bash', 'tool_input': {'command': cmd}})
            out = io.StringIO()
            with mock.patch.object(g, 'load_slot', lambda path: m), \
                    mock.patch('sys.stdin', io.StringIO(payload)), mock.patch('sys.stdout', out):
                code = g.main([GUARD, SLOT])
            self.assertEqual((code or 0, out.getvalue()), (0, ''), cmd)
            self.assertFalse(os.path.exists(os.path.join(self.state, 'guard.jsonl')), cmd)


if __name__ == '__main__':
    unittest.main()

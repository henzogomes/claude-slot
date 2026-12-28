"""The plugin's browser-lock hook (scripts/browser-lock) and the rules file's `browser_lock` key.

Every test uses its own state folder, HOME, sessions folder and rules file. A Claude Code session
(CLAUDE_PID) is simulated with a `sleep` process started here and stopped by its exact PID.
Run: SLOT_BIN=/path/to/slot python3 -m unittest test_browser_lock"""
import contextlib, importlib.machinery, importlib.util, io, json, os, signal, subprocess, sys, tempfile, time
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
PLUGIN = os.path.dirname(HERE)
SLOT = os.environ.get('SLOT_BIN') or os.path.join(PLUGIN, 'bin', 'slot')
HOOK = os.path.join(PLUGIN, 'scripts', 'browser-lock')
loader = importlib.machinery.SourceFileLoader('slot_browser_lock', SLOT)
spec = importlib.util.spec_from_loader('slot_browser_lock', loader)
m = importlib.util.module_from_spec(spec)
loader.exec_module(m)

BASE_ENV = dict(os.environ)
for k in list(BASE_ENV):
    if k.startswith('SLOT_') or k in ('CLAUDE_PID', 'CLAUDE_CODE_SESSION_ID', 'CLAUDE_CONFIG_DIR'):
        BASE_ENV.pop(k)

NAV = 'mcp__playwright__browser_navigate'
CLICK = 'mcp__playwright__browser_click'
CLOSE = 'mcp__playwright__browser_close'
CHROME = 'mcp__claude-in-chrome__browser_batch'


class Hook(unittest.TestCase):
    def setUp(self):
        self.base = tempfile.mkdtemp(dir=os.environ.get('TMPDIR'))
        self.state = os.path.join(self.base, 'state')
        self.home = os.path.join(self.base, 'home')
        self.sessions = os.path.join(self.home, '.claude', 'sessions')
        os.makedirs(self.sessions)
        self.scan = os.path.join(self.base, 'daemons.txt')      # no claude daemons, whatever the machine runs
        open(self.scan, 'w').close()
        self.rules = os.path.join(self.base, 'rules.json')       # absent unless a test writes it
        self.owners = []
        self.procs = []

    def tearDown(self):
        for p in self.procs + self.owners:
            try:
                if p.poll() is None:
                    os.kill(p.pid, signal.SIGKILL)
                p.communicate(timeout=10)
            except Exception:
                pass

    def owner(self, name):
        """A fake session: a sleep process plus its session file."""
        p = subprocess.Popen(['sleep', '600'])
        self.owners.append(p)
        with open(os.path.join(self.sessions, '%d.json' % p.pid), 'w') as f:
            json.dump({'pid': p.pid, 'cwd': os.path.join(self.base, 'project-' + name), 'kind': 'interactive',
                       'name': name, 'sessionId': 'id-' + name}, f)
        return p

    def write_rules(self, obj):
        with open(self.rules, 'w') as f:
            f.write(obj if isinstance(obj, str) else json.dumps(obj))

    def env(self, owner=None, **kv):
        e = dict(BASE_ENV, SLOT_STATE_DIR=self.state, HOME=self.home, SLOT_OWNER_POLL='0.2',
                 SLOT_QUEUE_POLL='0.05', SLOT_RULES=self.rules, SLOT_OWNER_GRACE='0',
                 SLOT_CLAUDE_SESSIONS_DIR=self.sessions, SLOT_DAEMON_SCAN_FILE=self.scan)
        if owner is not None:
            e['CLAUDE_PID'] = str(owner.pid)
        for k, v in kv.items():
            if v is None:
                e.pop(k, None)
            else:
                e[k] = v
        return e

    def payload(self, event, tool, session='id-a'):
        return json.dumps({'session_id': session, 'cwd': self.base, 'hook_event_name': event,
                           'tool_name': tool, 'tool_input': {}})

    def hook(self, event, tool, env, session='id-a', slot_arg=SLOT, timeout=60):
        args = [sys.executable, HOOK] + ([slot_arg] if slot_arg else [])
        r = subprocess.run(args, input=self.payload(event, tool, session), env=env, stdout=subprocess.PIPE,
                           stderr=subprocess.PIPE, universal_newlines=True, timeout=timeout)
        self.assertEqual(r.returncode, 0, r.stderr)
        return r, (json.loads(r.stdout) if r.stdout.strip() else None)

    def spawn_hook(self, event, tool, env, session='id-a'):
        fd, path = tempfile.mkstemp(dir=self.base, suffix='.json')
        with os.fdopen(fd, 'w') as f:
            f.write(self.payload(event, tool, session))
        with open(path) as stdin:
            p = subprocess.Popen([sys.executable, HOOK, SLOT], env=env, stdin=stdin,
                                 stdout=subprocess.PIPE, stderr=subprocess.PIPE, universal_newlines=True)
        self.procs.append(p)
        return p

    def holder(self, name='browser'):
        r = subprocess.run([sys.executable, SLOT, 'lock', 'status', '--json'], env=self.env(),
                           stdout=subprocess.PIPE, stderr=subprocess.PIPE, universal_newlines=True, timeout=30)
        for x in json.loads(r.stdout)['locks']:
            if x['name'] == name:
                return x['holder']
        return None

    def events(self):
        try:
            with open(os.path.join(self.state, 'locks.jsonl')) as f:
                return [json.loads(l)['event'] for l in f]
        except OSError:
            return []

    # ------------------------------------------------------------------ what passes untouched

    def test_non_browser_tools_pass_silently(self):
        a = self.owner('a')
        for event in ('PreToolUse', 'PostToolUse'):
            for tool in ('mcp__github__create_issue', 'mcp__docs__read', 'Bash', 'Read', 'mcp__x__browserish'):
                r, out = self.hook(event, tool, self.env(a))
                self.assertEqual((out, r.stderr), (None, ''), (event, tool))
        self.assertFalse(os.path.exists(os.path.join(self.state, 'locks')))

    def test_claude_in_chrome_takes_no_lock(self):
        """The extension works in tabs of the Chrome the user has open: there is no profile to clash over,
        and it has no close tool that would release the lock."""
        a = self.owner('a')
        for event in ('PreToolUse', 'PostToolUse'):
            r, out = self.hook(event, CHROME, self.env(a))
            self.assertEqual((out, r.stderr), (None, ''), event)
        self.assertIsNone(self.holder())
        path, marker = self.fake_slot()                                # and bin/slot is not even loaded
        r, out = self.hook('PreToolUse', CHROME, self.env(a), slot_arg=path)
        self.assertEqual((out, r.stderr, os.path.exists(marker)), (None, '', False))
        missing = os.path.join(self.base, 'no-slot')
        self.write_rules({'browser_lock': True})                       # a failure to load it is no news either
        r, out = self.hook('PreToolUse', CHROME, self.env(a), slot_arg=missing)
        self.assertEqual((out, r.stderr), (None, ''))

    def test_claude_in_chrome_takes_the_lock_when_the_rules_name_it(self):
        a = self.owner('a')
        self.write_rules({'browser_lock': {'tools': ['^mcp__claude-in-chrome__']}})
        self.hook('PreToolUse', CHROME, self.env(a))
        self.assertEqual(self.holder()['owner_pid'], a.pid)

    def test_bad_input_passes_silently(self):
        for raw in ('', 'not json', '[]', '{"tool_name": 3}', '{"hook_event_name": "Stop"}'):
            r = subprocess.run([sys.executable, HOOK, SLOT], input=raw, env=self.env(), stdout=subprocess.PIPE,
                               stderr=subprocess.PIPE, universal_newlines=True, timeout=30)
            self.assertEqual((r.returncode, r.stdout), (0, ''), raw)

    def test_close_tool_before_use_and_other_tools_after_use_do_nothing(self):
        a = self.owner('a')
        r, out = self.hook('PreToolUse', CLOSE, self.env(a))
        self.assertIsNone(out)
        r, out = self.hook('PostToolUse', NAV, self.env(a))
        self.assertIsNone(out)
        r, out = self.hook('PostToolUse', CLOSE, self.env(a))         # close while not held: quiet
        self.assertIsNone(out)
        self.assertIsNone(self.holder())

    # ------------------------------------------------------------------ the lease

    def test_first_call_takes_the_lock_for_the_session_and_second_renews(self):
        a = self.owner('a')
        r, out = self.hook('PreToolUse', NAV, self.env(a))
        ctx = out['hookSpecificOutput']
        self.assertEqual(ctx['hookEventName'], 'PreToolUse')
        self.assertNotIn('permissionDecision', ctx)                     # never changes permission prompts
        self.assertIn("holds the 'browser' lock", ctx['additionalContext'])
        self.assertIn(CLOSE, ctx['additionalContext'])
        h = self.holder()
        self.assertEqual((h['kind'], h['owner_kind'], h['owner_pid']), ('lease', 'session', a.pid))
        r, out = self.hook('PreToolUse', CLICK, self.env(a))
        self.assertIsNone(out)                                         # renewed: nothing to say
        self.assertEqual(self.events(), ['acquired', 'renewed'])
        self.assertEqual(self.holder()['owner_pid'], a.pid)

    def test_owner_is_the_session_not_the_hook_process(self):
        """The hook exits after every call; the lease must outlive it (owned by CLAUDE_PID) and only
        go when the session itself is gone."""
        a = self.owner('a')
        self.hook('PreToolUse', NAV, self.env(a))
        time.sleep(0.6)                                               # > grace (0) + a few owner polls
        h = self.holder()
        self.assertIsNotNone(h)
        self.assertEqual(h['owner_pid'], a.pid)
        self.assertFalse(h['owner_missing'])
        # Sub-agents run in the session's process: their hook calls carry the same CLAUDE_PID. Two at
        # once must both go ahead at once, never wait for (or be denied by) the session's own lease.
        self.write_rules({'browser_lock': {'max_wait': 20}})
        started = time.time()
        ps = [self.spawn_hook('PreToolUse', CLICK, self.env(a)) for _ in range(2)]
        for p in ps:
            out, err = p.communicate(timeout=30)
            self.assertEqual(p.returncode, 0, err)
            self.assertNotIn('deny', out)
        self.assertLess(time.time() - started, 10)
        self.assertEqual(self.holder()['owner_pid'], a.pid)
        # the session ends: the lease is freed, and another session takes the lock at once
        os.kill(a.pid, signal.SIGKILL)
        a.wait()
        b = self.owner('b')
        r, out = self.hook('PreToolUse', NAV, self.env(b), session='id-b')
        self.assertIn('holds', out['hookSpecificOutput']['additionalContext'])
        self.assertEqual(self.holder()['owner_pid'], b.pid)

    def test_concurrent_first_calls_of_one_session(self):
        a = self.owner('a')
        ps = [self.spawn_hook('PreToolUse', NAV, self.env(a)) for _ in range(3)]
        outs = []
        for p in ps:
            out, err = p.communicate(timeout=60)
            self.assertEqual(p.returncode, 0, err)
            outs.append(out)
        self.assertFalse(any('deny' in o for o in outs), outs)
        self.assertEqual(sum('holds' in o for o in outs), 1, outs)      # one took it, the others renewed
        self.assertEqual(self.holder()['owner_pid'], a.pid)

    def test_owner_found_through_the_parent_chain_without_claude_pid(self):
        """Should a Claude Code version not set CLAUDE_PID for hooks, the nearest parent process with
        a session file is the owner (here: this test process)."""
        me = os.getpid()
        with open(os.path.join(self.sessions, '%d.json' % me), 'w') as f:
            json.dump({'pid': me, 'cwd': self.base, 'kind': 'interactive', 'sessionId': 'id-me'}, f)
        r, out = self.hook('PreToolUse', NAV, self.env(), session='id-me')
        self.assertIn('holds', out['hookSpecificOutput']['additionalContext'])
        self.assertEqual(self.holder()['owner_pid'], me)
        r, out = self.hook('PostToolUse', CLOSE, self.env(), session='id-me')
        self.assertIsNone(out)
        self.assertIsNone(self.holder())

    def test_no_session_found_fails_open(self):
        r, out = self.hook('PreToolUse', NAV, self.env(), session='id-nobody')
        self.assertNotIn('permissionDecision', out['hookSpecificOutput'])
        self.assertIn('goes ahead', out['systemMessage'])
        self.assertIn('CLAUDE_PID', out['systemMessage'])
        self.assertIsNone(self.holder())

    # ------------------------------------------------------------------ other sessions

    def test_other_session_waits_and_is_denied_after_max_wait(self):
        a, b = self.owner('a'), self.owner('b')
        self.hook('PreToolUse', NAV, self.env(a))
        self.write_rules({'browser_lock': {'max_wait': 1}})
        started = time.time()
        r, out = self.hook('PreToolUse', CLICK, self.env(b), session='id-b')
        self.assertGreaterEqual(time.time() - started, 1.0)
        ctx = out['hookSpecificOutput']
        self.assertEqual(ctx['permissionDecision'], 'deny')
        reason = ctx['permissionDecisionReason']
        for must in ("'browser' lock", '[a]', 'session pid %d' % a.pid, 'waited 1s', 'slot lock status'):
            self.assertIn(must, reason)
        self.assertEqual(self.holder()['owner_pid'], a.pid)
        # the denied session's close tool never releases the other session's lock
        r, out = self.hook('PostToolUse', CLOSE, self.env(b), session='id-b')
        self.assertIsNone(out)
        self.assertEqual(self.holder()['owner_pid'], a.pid)

    def test_close_releases_and_a_waiting_session_gets_the_lock(self):
        a, b = self.owner('a'), self.owner('b')
        self.hook('PreToolUse', NAV, self.env(a))
        self.write_rules({'browser_lock': {'max_wait': 30}})
        p = self.spawn_hook('PreToolUse', NAV, self.env(b), session='id-b')
        time.sleep(0.3)
        self.assertIsNone(p.poll())                                   # waits while a holds it
        r, out = self.hook('PostToolUse', CLOSE, self.env(a))
        self.assertIsNone(out)
        out, err = p.communicate(timeout=30)
        self.assertEqual(p.returncode, 0, err)
        ctx = json.loads(out)['hookSpecificOutput']
        self.assertNotIn('permissionDecision', ctx)
        self.assertIn('holds', ctx['additionalContext'])
        self.assertEqual(self.holder()['owner_pid'], b.pid)
        self.assertEqual(self.events(), ['acquired', 'released', 'acquired'])

    # ------------------------------------------------------------------ fail open

    def test_internal_error_fails_open(self):
        a = self.owner('a')
        not_a_dir = os.path.join(self.base, 'state-file')
        open(not_a_dir, 'w').close()
        r, out = self.hook('PreToolUse', NAV, self.env(a, SLOT_STATE_DIR=not_a_dir))
        self.assertNotIn('permissionDecision', out['hookSpecificOutput'])
        self.assertIn('goes ahead without it', out['systemMessage'])
        self.assertIn('goes ahead without it', out['hookSpecificOutput']['additionalContext'])

    def test_unloadable_slot_fails_open_for_browser_tools_only(self):
        a = self.owner('a')
        missing = os.path.join(self.base, 'no-slot')
        r, out = self.hook('PreToolUse', NAV, self.env(a), slot_arg=missing)
        self.assertIn('goes ahead without it', out['systemMessage'])
        self.assertNotIn('permissionDecision', out['hookSpecificOutput'])
        for event, tool in (('PreToolUse', 'mcp__github__create_issue'), ('PreToolUse', CLOSE),
                            ('PostToolUse', NAV)):
            r, out = self.hook(event, tool, self.env(a), slot_arg=missing)
            self.assertIsNone(out, (event, tool))
        r, out = self.hook('PostToolUse', CLOSE, self.env(a), slot_arg=missing)
        self.assertIn('could not release', out['systemMessage'])

    # ------------------------------------------------------------------ configuration

    def test_config_off(self):
        a = self.owner('a')
        self.write_rules({'browser_lock': False})
        for event, tool in (('PreToolUse', NAV), ('PostToolUse', CLOSE)):
            r, out = self.hook(event, tool, self.env(a))
            self.assertEqual((out, r.stderr), (None, ''))
        self.assertIsNone(self.holder())

    def test_custom_tools_lock_and_close(self):
        a = self.owner('a')
        self.write_rules({'browser_lock': {'tools': ['^mcp__chrome__'], 'close': ['__close_page$'],
                                           'lock': 'chrome-profile'}})
        r, out = self.hook('PreToolUse', NAV, self.env(a))               # not a browser tool any more
        self.assertIsNone(out)
        r, out = self.hook('PreToolUse', 'mcp__chrome__navigate_page', self.env(a))
        self.assertIn("'chrome-profile' lock", out['hookSpecificOutput']['additionalContext'])
        self.assertIn("the browser's close tool", out['hookSpecificOutput']['additionalContext'])
        self.assertEqual(self.holder('chrome-profile')['owner_pid'], a.pid)
        self.hook('PostToolUse', 'mcp__chrome__close_page', self.env(a))
        self.assertIsNone(self.holder('chrome-profile'))

    def test_bad_config_warns_and_uses_the_defaults(self):
        a = self.owner('a')
        self.write_rules({'browser_lock': {'max_wait': 'soon', 'max_hold': 10}})
        r, out = self.hook('PreToolUse', NAV, self.env(a))
        self.assertIn('rules file %s ignored' % self.rules, out['systemMessage'])
        self.assertIn('default browser-lock settings', out['systemMessage'])
        self.assertIn('holds', out['hookSpecificOutput']['additionalContext'])
        self.assertEqual(self.holder()['owner_pid'], a.pid)
        r, out = self.hook('PreToolUse', CLICK, self.env(a))           # renewals stay quiet
        self.assertIsNone(out)

    def test_max_hold_sets_the_lease_expiry(self):
        a = self.owner('a')
        self.write_rules({'browser_lock': {'max_hold': 300}})
        r, out = self.hook('PreToolUse', NAV, self.env(a))
        self.assertIn('5m after the last browser call', out['hookSpecificOutput']['additionalContext'])
        h = self.holder()
        self.assertEqual(h['max_hold'], 300.0)
        self.assertAlmostEqual(h['expires_at'] - h['acquired_at'], 300.0, delta=5)
        time.sleep(1.1)
        self.hook('PreToolUse', CLICK, self.env(a))                     # a renewal moves the expiry
        h2 = self.holder()
        self.assertAlmostEqual(h2['expires_at'] - time.time(), 300.0, delta=5)
        self.assertGreater(h2['expires_at'], h['expires_at'])

    def test_max_hold_defaults_to_the_lease_default(self):
        a = self.owner('a')
        self.hook('PreToolUse', NAV, self.env(a))
        self.assertEqual(self.holder()['max_hold'], 7200.0)
        self.hook('PostToolUse', CLOSE, self.env(a))
        self.hook('PreToolUse', NAV, self.env(a, SLOT_LOCK_MAX_HOLD='900'))
        self.assertEqual(self.holder()['max_hold'], 900.0)

    def fake_slot(self):
        """A stand-in for bin/slot that only leaves a marker when it is loaded."""
        marker = os.path.join(self.base, 'slot-loaded')
        path = os.path.join(self.base, 'fake-slot')
        with open(path, 'w') as f:
            f.write('open(%r, "w").close()\nraise RuntimeError("fake slot")\n' % marker)
        return path, marker

    def test_fast_path_skips_bin_slot_for_other_tools(self):
        a = self.owner('a')
        path, marker = self.fake_slot()
        for rules in (None, {'uses': {'host': ['x']}}):
            if rules is not None:
                self.write_rules(rules)
            for event in ('PreToolUse', 'PostToolUse'):
                r, out = self.hook(event, 'mcp__github__list_issues', self.env(a), slot_arg=path)
                self.assertEqual((out, r.stderr), (None, ''))
                self.assertFalse(os.path.exists(marker), (rules, event))
        r, out = self.hook('PreToolUse', 'mcp__github__list_issues', self.env(a),
                           slot_arg=os.path.join(self.base, 'no-slot'))
        self.assertEqual((out, r.stderr), (None, ''))

    def test_slot_is_loaded_when_the_rules_need_it(self):
        a = self.owner('a')
        path, marker = self.fake_slot()
        r, out = self.hook('PreToolUse', NAV, self.env(a), slot_arg=path)   # a `__browser_` name
        self.assertTrue(os.path.exists(marker))
        self.assertIn('goes ahead without it', out['systemMessage'])
        for rules in ({'browser_lock': {'tools': ['^mcp__chrome__']}}, '{not json', '[]'):
            os.unlink(marker)
            self.write_rules(rules)
            r, out = self.hook('PreToolUse', 'mcp__chrome__navigate_page', self.env(a), slot_arg=path)
            self.assertTrue(os.path.exists(marker), rules)
            self.assertIsNone(out)            # a non-`__browser_` name that fails to load stays silent


class Rules(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp(dir=os.environ.get('TMPDIR'))
        m._rules_warned.clear()
        m._rules_cache.clear()

    def load(self, obj):
        p = os.path.join(self.dir, 'r%d.json' % len(os.listdir(self.dir)))
        with open(p, 'w') as f:
            f.write(obj if isinstance(obj, str) else json.dumps(obj))
        old = os.environ.get('SLOT_RULES')
        os.environ['SLOT_RULES'] = p
        try:
            with contextlib.redirect_stderr(io.StringIO()) as err:
                return m.browser_lock_config(), m.rules_error(), err.getvalue()
        finally:
            if old is None:
                os.environ.pop('SLOT_RULES', None)
            else:
                os.environ['SLOT_RULES'] = old

    def test_defaults(self):
        d = m.BROWSER_LOCK_DEFAULT
        self.assertTrue(d['enabled'])
        self.assertEqual((d['lock'], d['max_wait'], d['close'], d['max_hold']),
                         ('browser', 600.0, (r'__browser_close$',), None))
        hooks = [NAV, CLICK, CLOSE, 'mcp__plugin_x_devtools__browser_take_screenshot',
                 'mcp__my-claude-in-chrome__browser_click', 'mcp__claude-in-chrome-2__browser_click']
        others = ['mcp__github__create_issue', 'browser_navigate', 'mcp__browser__navigate', 'Bash',
                  'mcp____browser_x', 'mcp__x__browser_', CHROME, 'mcp__claude-in-chrome__navigate']
        for t in hooks:
            self.assertTrue(any(__import__('re').search(p, t) for p in d['tools']), t)
        for t in others:
            self.assertFalse(any(__import__('re').search(p, t) for p in d['tools']), t)
        cfg, err, said = self.load({'uses': {'host': ['x']}})
        self.assertEqual((cfg, err, said), (d, None, ''))

    def test_valid_values(self):
        cfg, err, _ = self.load({'browser_lock': True})
        self.assertEqual((cfg, err), (m.BROWSER_LOCK_DEFAULT, None))
        cfg, err, _ = self.load({'browser_lock': False})
        self.assertFalse(cfg['enabled'])
        cfg, err, _ = self.load({'browser_lock': {'_note': 'x', 'lock': 'pw', 'max_wait': 0, 'tools': ['a', 'b'],
                                                  'close': ['c$'], 'max_hold': 60}})
        self.assertEqual(err, None)
        self.assertEqual((cfg['lock'], cfg['max_wait'], cfg['tools'], cfg['close'], cfg['enabled'], cfg['max_hold']),
                         ('pw', 0.0, ('a', 'b'), ('c$',), True, 60.0))
        cfg, err, _ = self.load({'browser_lock': {'max_hold': 86400}})
        self.assertEqual((cfg['max_hold'], err), (86400.0, None))

    def test_bad_values_ignore_the_file_with_one_warning(self):
        for bad in ({'browser_lock': 'off'}, {'browser_lock': {'max_wait': 601}}, {'browser_lock': {'max_wait': -1}},
                    {'browser_lock': {'max_wait': True}}, {'browser_lock': {'lock': 'Browser'}},
                    {'browser_lock': {'tools': 'mcp__'}}, {'browser_lock': {'tools': ['(']}},
                    {'browser_lock': {'close': []}}, {'browser_lock': {'colour': 1}}, {'browser_lok': False},
                    {'browser_lock': {'max_hold': 59}}, {'browser_lock': {'max_hold': 86401}},
                    {'browser_lock': {'max_hold': True}}, {'browser_lock': {'max_hold': '2h'}},
                    {'browser_lock': {'max_hold': None}}):
            m._rules_warned.clear()
            cfg, err, said = self.load(bad)
            self.assertEqual(cfg, m.BROWSER_LOCK_DEFAULT, bad)
            self.assertIn('ignored', err or '', bad)
            self.assertEqual(said.count('\n'), 1, bad)



# ------------------------------------------------------------------------------ in-process twins
sys.path.insert(0, HERE)   # the shared harness, from THIS folder only
import io  # noqa: E402
from unittest import mock  # noqa: E402
import slot_inproc  # noqa: E402


class HookUnit(slot_inproc.InProcess):
    """The browser-lock hook's own main(), run in this process with bin/slot loaded once."""

    def setUp(self):
        slot_inproc.InProcess.setUp(self)
        loader = importlib.machinery.SourceFileLoader('browser_lock_hook', HOOK)
        spec = importlib.util.spec_from_loader('browser_lock_hook', loader)
        self.bl = importlib.util.module_from_spec(spec)
        loader.exec_module(self.bl)
        self.sessions = os.path.join(self.tmp, 'home', '.claude', 'sessions')
        os.makedirs(self.sessions)
        scan = os.path.join(self.tmp, 'daemons.txt')
        open(scan, 'w').close()
        self.rules = os.path.join(self.tmp, 'rules.json')
        self.env(HOME=os.path.join(self.tmp, 'home'), SLOT_CLAUDE_SESSIONS_DIR=self.sessions,
                 SLOT_DAEMON_SCAN_FILE=scan, SLOT_OWNER_POLL='0.2', SLOT_OWNER_GRACE='0',
                 SLOT_RULES=self.rules)

    def owner(self, name):
        p = subprocess.Popen(['sleep', '600'])
        self.addCleanup(lambda: (p.poll() is None and os.kill(p.pid, signal.SIGKILL), p.wait()))
        with open(os.path.join(self.sessions, '%d.json' % p.pid), 'w') as f:
            json.dump({'pid': p.pid, 'cwd': os.path.join(self.tmp, 'project-' + name), 'kind': 'interactive',
                       'name': name, 'sessionId': 'id-' + name}, f)
        return p

    def hook(self, event, tool, owner, clock=None):
        payload = json.dumps({'session_id': 'id-a', 'cwd': self.tmp, 'hook_event_name': event,
                              'tool_name': tool, 'tool_input': {}})
        saved = dict(os.environ)
        os.environ['CLAUDE_PID'] = str(owner.pid)
        try:
            with mock.patch.object(self.bl, 'load_slot', lambda path: self.m), \
                    mock.patch('sys.stdin', io.StringIO(payload)), \
                    mock.patch.object(self.m, 'time', clock or time), self.quiet():
                return self.bl.main([HOOK, SLOT], {})
        finally:
            os.environ.clear()
            os.environ.update(saved)
            os.chdir(self._cwd)

    def holder(self):
        for x in self.m.locks_status(self.st, time.time()):
            if x['name'] == 'browser':
                return x['holder']
        return None

    def test_max_hold_sets_the_lease_expiry(self):
        """Replaces Hook.test_max_hold_sets_the_lease_expiry (end to end): the rules file's max_hold
        sets the lease, and a later browser call renews it from that moment."""
        a = self.owner('a')
        with open(self.rules, 'w') as f:
            json.dump({'browser_lock': {'max_hold': 300}}, f)
        out = self.hook('PreToolUse', NAV, a)
        self.assertIn('5m after the last browser call', out['hookSpecificOutput']['additionalContext'])
        h = self.holder()
        self.assertEqual(h['max_hold'], 300.0)
        self.assertAlmostEqual(h['expires_at'] - h['acquired_at'], 300.0, delta=5)

        class Later(object):                                     # 1.1 s later, without waiting
            def __getattr__(self, name):
                return getattr(time, name)

            def time(self):
                return time.time() + 1.1
        self.hook('PreToolUse', CLICK, a, clock=Later())         # a renewal moves the expiry
        h2 = self.holder()
        self.assertAlmostEqual(h2['expires_at'] - (time.time() + 1.1), 300.0, delta=5)
        self.assertGreater(h2['expires_at'], h['expires_at'] + 1.0)


if __name__ == '__main__':
    unittest.main()

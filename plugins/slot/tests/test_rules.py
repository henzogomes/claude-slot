"""User rules file (SLOT_RULES / ${XDG_CONFIG_HOME:-~/.config}/slot/rules.json): missing, malformed
and valid files, and the decisions they drive (uses inference, automatic light lane, refusals)."""
import contextlib, importlib.machinery, importlib.util, io, json, os, subprocess, sys, tempfile, unittest

HERE = os.path.dirname(os.path.abspath(__file__))
SLOT = os.environ.get('SLOT_BIN') or os.path.join(HERE, os.pardir, 'bin', 'slot')
RULES = os.path.join(HERE, 'fixtures', 'rules-example.json')
loader = importlib.machinery.SourceFileLoader('slot_rules', SLOT)
spec = importlib.util.spec_from_loader('slot_rules', loader)
m = importlib.util.module_from_spec(spec)
loader.exec_module(m)


class Env(object):
    def __init__(self, **kv):
        self.kv = kv

    def __enter__(self):
        self.saved = dict((k, os.environ.get(k)) for k in self.kv)
        for k, v in self.kv.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v

    def __exit__(self, *a):
        for k, v in self.saved.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v


class RulesFile(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp(dir=os.environ.get('TMPDIR'))
        m._rules_warned.clear()
        m._rules_cache.clear()

    def write(self, text, name='rules.json'):
        p = os.path.join(self.dir, name)
        with open(p, 'w') as f:
            f.write(text)
        return p

    def load(self, path):
        err = io.StringIO()
        with Env(SLOT_RULES=path), contextlib.redirect_stderr(err):
            rules = m.load_rules()
        return rules, err.getvalue()

    def test_path_default_and_override(self):
        with Env(SLOT_RULES=None, XDG_CONFIG_HOME='/cfg'):
            self.assertEqual(m.rules_path(), '/cfg/slot/rules.json')
        with Env(SLOT_RULES=None, XDG_CONFIG_HOME=None, HOME='/home/u'):
            self.assertEqual(m.rules_path(), '/home/u/.config/slot/rules.json')
        with Env(SLOT_RULES='/etc/x.json'):
            self.assertEqual(m.rules_path(), '/etc/x.json')

    def test_missing_file_means_no_rules_and_no_warning(self):
        rules, err = self.load(os.path.join(self.dir, 'nope.json'))
        self.assertEqual(rules, m.RULES_EMPTY)
        self.assertEqual(err, '')

    def test_valid_file(self):
        rules, err = self.load(RULES)
        self.assertEqual(err, '')
        self.assertEqual(rules['uses']['host'], ('shop-web',))
        self.assertEqual(rules['uses']['containers'], ('shop-api', 'shop-data'))
        self.assertEqual(rules['auto_light'][0]['argv'], ('git', 'push'))
        self.assertEqual(rules['refuse'][0]['argv'], ('release.sh', '--force'))

    def test_kind_defaults_to_argv(self):
        p = self.write(json.dumps({'auto_light': [{'argv': ['make', 'lint']}]}))
        rules, err = self.load(p)
        self.assertEqual(rules['auto_light'][0]['kind'], 'make lint')

    def test_malformed_files_warn_once_and_add_nothing(self):
        bad = ['{not json', '[]', '{"uses": {"host": "web"}}', '{"usess": {}}',
               '{"auto_light": [{"argv": []}]}', '{"auto_light": [{"cwd": "x"}]}',
               '{"refuse": [{"argv": ["x"]}]}', '{"refuse": [{"argv": ["x"], "message": ""}]}',
               '{"auto_light": {"argv": ["x"]}}', '{"auto_light": [{"argv": ["x"], "colour": 1}]}']
        for i, text in enumerate(bad):
            m._rules_warned.clear()
            p = self.write(text, 'bad%d.json' % i)
            rules, err = self.load(p)
            self.assertEqual(rules, m.RULES_EMPTY, text)
            self.assertIn('rules file %s ignored' % p, err, text)
            self.assertEqual(err.count('\n'), 1, text)
            rules, err = self.load(p)                       # second read: no second warning
            self.assertEqual(err, '', text)

    def test_comment_keys_are_ignored(self):
        p = self.write(json.dumps({'_comment': 'x', '$schema': 'y', 'uses': {'_note': 'z', 'host': ['w']}}))
        rules, err = self.load(p)
        self.assertEqual(err, '')
        self.assertEqual(rules['uses']['host'], ('w',))

    def test_reload_when_the_file_changes(self):
        p = self.write(json.dumps({'uses': {'host': ['aaa']}}))
        with Env(SLOT_RULES=p):
            self.assertEqual(m.infer_uses('/w/aaa', None), ('host', 'cwd'))
            with open(p, 'w') as f:
                f.write(json.dumps({'uses': {'host': ['bbbbbb']}}))
            os.utime(p, (1, 1))
            self.assertEqual(m.infer_uses('/w/aaa', None), ('containers', 'default'))
            self.assertEqual(m.infer_uses('/w/bbbbbb', None), ('host', 'cwd'))

    def test_containers_marker_wins(self):
        p = self.write(json.dumps({'uses': {'host': ['shop'], 'containers': ['shop-api']}}))
        with Env(SLOT_RULES=p):
            self.assertEqual(m.infer_uses('/w/shop-api', None), ('containers', 'cwd'))
            self.assertEqual(m.infer_uses('/w/shop-web', None), ('host', 'cwd'))

    def test_auto_light_rule_matching(self):
        with Env(SLOT_RULES=RULES):
            f = m.rule_auto_light_kind
            self.assertEqual(f(['git', 'push'], '/w/shop-data'), 'data push (hook runs lint only)')
            self.assertEqual(f(['/usr/bin/git', '-q', 'push', 'origin'], '/w/shop-data/x'),
                             'data push (hook runs lint only)')
            self.assertIsNone(f(['git', '-C', 'd', 'push'], '/w/shop-data'))
            self.assertIsNone(f(['git', 'push'], '/w/shop-api'))
            self.assertIsNone(f(['git', 'commit'], '/w/shop-data'))

    MW2 = {'auto_light': [{'argv': ['mw2_tests'], 'cwd': 'mw2-3dfx'},
                          {'argv': ['mw2_tests'], 'cwd': 'scratch/pentium'},
                          {'argv': ['ctest'], 'cwd': 'mw2-3dfx'}]}

    def reasons(self, commands, cwd='/w/mw2-3dfx'):
        """auto_light_reason for each command: a string is an `sh -c` body, a list is an argv."""
        p = self.write(json.dumps(self.MW2))
        with Env(SLOT_RULES=p):
            return [(c, m.auto_light_reason(['sh', '-c', c] if isinstance(c, str) else c, cwd)) for c in commands]

    def check_light(self, commands, kind='mw2_tests'):
        for cmd, got in self.reasons(commands):
            self.assertEqual(got, kind, cmd)

    def check_heavy(self, commands):
        for cmd, got in self.reasons(commands):
            self.assertIsNone(got, cmd)

    def test_auto_light_sees_through_env(self):
        t = 'build/tests/mw2_tests'
        self.check_light([['env', t], ['env', 'HOME=x', t], ['/usr/bin/env', 'A=1', 'B=', t],
                          ['env', '-i', t], ['env', '--ignore-environment', t], ['env', '-', 'A=1', t],
                          ['env', '-u', 'DISPLAY', t], ['env', '-uDISPLAY', t], ['env', '--unset=DISPLAY', t],
                          ['env', '--unset', 'DISPLAY', t], ['env', '-iu', 'DISPLAY', t], ['env', '-v', t],
                          ['env', '-i', '--', 'A=1', t], ['env', 'A.B=1', t], ['env', 'env', 'A=1', t]])

    def test_auto_light_sees_through_timeout(self):
        t = 'build/tests/mw2_tests'
        self.check_light([['timeout', '900', t], ['/usr/bin/timeout', '1.5h', t], ['timeout', '.5m', t, '-tc=foo'],
                          ['timeout', '-k', '5', '-s', 'KILL', '900', t], ['timeout', '-k5', '-sKILL', '900', t],
                          ['timeout', '--kill-after=5', '--signal=KILL', '900', t],
                          ['timeout', '--kill-after', '5s', '--signal', '9', '900', t],
                          ['timeout', '--foreground', '--preserve-status', '--verbose', '900', t],
                          ['timeout', '-fpv', '900', t], ['timeout', '--', '900', t]])

    def test_auto_light_sees_through_nesting_and_sh(self):
        t = 'build/tests/mw2_tests'
        self.check_light([
            ['env', 'HOME=x', 'timeout', '900', t, '-tc=foo'],
            ['timeout', '900', 'env', 'HOME=x', t],
            ['timeout', '900', 'env', '-i', 'timeout', '-k', '5', '800', t],
            ['timeout', '-k', '5', '-s', 'KILL', '900', 'sh', '-c', t],
            ['env', 'HOME=x', 'timeout', '900', 'bash', '-lc', 'cd build && timeout 60 ' + t],
            'env HOME=x timeout 900 %s -tc="a b"' % t,
            'cd build && HOME=x timeout -s KILL 60 tests/mw2_tests; echo done',
            '(timeout 60 env A=1 %s)' % t,
            'timeout 5 true && timeout 900 ' + t])
        with Env(SLOT_RULES=self.write(json.dumps(self.MW2))):
            self.assertEqual(m.auto_light_reason(['timeout', '600', 'ctest', '-R', 'x'], '/w/mw2-3dfx'), 'ctest')
            self.assertEqual(m.auto_light_reason(['timeout', '900', t], '/c/scratch/pentium/a'), 'mw2_tests')
            self.assertEqual(m.auto_light_reason(['timeout', '900', 'yarn', 'install'], '/w/x'), 'yarn install')
            self.assertEqual(m.auto_light_reason(['env', 'CI=1', 'timeout', '900', 'npx', 'vitest', 'run',
                                                  'a.test.ts'], '/w/x'), 'vitest on 1-3 test files')

    def test_auto_light_wrapped_heavy_commands_stay_heavy(self):
        t = 'build/tests/mw2_tests'
        self.check_heavy([['timeout', '900', 'make', '-j12'], ['env', 'A=1', 'cmake', '--build', 'build'],
                          ['env', 'timeout', '900', 'ninja'], ['timeout', '900', 'sh', 'run.sh'],
                          'timeout 900 %s && timeout 900 make' % t, 'timeout 900 sh -c "%s"' % t])
        with Env(SLOT_RULES=self.write(json.dumps(self.MW2))):
            self.assertIsNone(m.auto_light_reason(['timeout', '900', t], '/w/other'))

    def test_auto_light_unparsed_wrappers_stay_heavy(self):
        """Fail safe: a wrapper slot cannot read keeps the job heavy, even when a later word matches."""
        t = 'build/tests/mw2_tests'
        self.check_heavy([
            ['env', '-S', t], ['env', '-S' + t], ['env', '--split-string=' + t], ['env', '-C', '/tmp', t],
            ['env', '--chdir=/tmp', t], ['env', '-0', t], ['env', '--bogus', t], ['env', '-x', t],
            ['env', '-u'], ['env', '-i'], ['env'], ['env', 'A=1'], ['env', '=1', t], ['env', '--help', t],
            ['timeout', t], ['timeout', '900'], ['timeout'], ['timeout', '-k', '900', t], ['timeout', '-k'],
            ['timeout', '--bogus', '900', t], ['timeout', '-x', '900', t], ['timeout', '--help', '900', t],
            ['timeout', 'soon', t], ['timeout', '$T', t], ['timeout', '-s', '$S', '900', t],
            ['timeout', '900', 'A=1', t],
            'env; ' + t,                                       # env with no command
            'timeout 900; ' + t,
            'env -u $NAME %s make' % t,                        # an empty $NAME would shift the words
            'env X=$(cat %s f) make -j12' % t,                 # `$(...)` is split into words here
            'X=`cat %s f` make -j12' % t,
            'env X=$(a %s b) make' % t,
            'X=$(a %s b) make' % t,
            'timeout 900 env -S "%s"' % t])
        # a variable inside an assignment or behind the program name is still read
        self.check_light(['env HOME=$TMPDIR/h timeout 900 $PWD/' + t])

    def test_redirects_in_an_sh_body_are_not_separators(self):
        t = 'build/tests/mw2_tests'
        self.check_light([c % t for c in (
            '%s > log 2>&1', '%s >log 2>&1', 'timeout 900 %s >&2', '%s 1>&2 2>&-', '%s 2>&1 >/dev/null',
            '%s >| log', '%s <&0', '%s 2>&1;echo done', 'env A=1 timeout 900 %s > "$LOG" 2>&1 && echo ok')])
        self.check_light([['bash', '-c', t + ' &>log'], ['zsh', '-c', t + ' &>>log'],
                          ['timeout', '900', 'bash', '-c', t + ' &> "$LOG"; echo done']])
        with Env(SLOT_RULES=self.write(json.dumps(self.MW2))):
            self.assertEqual(m.auto_light_reason(['sh', '-c', 'yarn install 2>&1'], '/w/x'), 'yarn install')
            self.assertEqual(m.auto_light_reason(['sh', '-c', 'yarn vitest run a.test.ts 2>&1'], '/w/x'),
                             'vitest on 1-3 test files')

    def test_a_background_ampersand_stays_a_separator(self):
        self.assertEqual(m.shell_segments(['sh', '-c', 'a & b']), [['a'], ['b']])
        self.assertEqual(m.shell_segments(['sh', '-c', 'a 2>&1 & b']), [['a', '2>&1'], ['b']])
        self.assertEqual(m.shell_segments(['bash', '-c', 'a &>log& b']), [['a', '&>log'], ['b']])
        t = 'build/tests/mw2_tests'
        self.check_light(['%s 2>&1 & %s' % (t, t)])
        self.check_heavy([c % t for c in (
            '%s & make -j12', '%s 2>&1 & make', '%s 2>&1&make', '%s >&2&&make', '%s >| log | make',
            '%s \\>& make', '%s ">"& make', "%s '>'&make", '%s 2>&1 | tail -5', '%s &&>log make')])
        self.check_heavy([['bash', '-c', t + ' &>log& make'], ['bash', '-c', t + ' &&>log make']])

    def test_unclear_redirects_stay_heavy(self):
        t = 'build/tests/mw2_tests'
        # the target of a redirect must be a plain word
        self.check_heavy([c % t for c in ('%s >&(make)', '%s >& $(make)', '%s >&`make`', '%s >& "$(make)"')])
        # POSIX sh (dash) reads `a &>f b` as `a &` and then `b`, so only bash and zsh have `&>`
        self.check_heavy([['sh', '-c', t + ' &>log'], ['sh', '-c', t + ' &>log make']])

    def test_auto_light_rules_match_the_wrapped_command_only(self):
        p = self.write(json.dumps({'auto_light': [{'argv': ['timeout']}, {'argv': ['env']}]}))
        with Env(SLOT_RULES=p):
            self.assertIsNone(m.auto_light_reason(['timeout', '900', 'make'], '/w'))
            self.assertIsNone(m.auto_light_reason(['env', 'A=1', 'make'], '/w'))

    def test_cli_warns_on_malformed_file_and_still_runs(self):
        p = self.write('{oops')
        state = os.path.join(self.dir, 'state')
        env = dict((k, v) for k, v in os.environ.items() if not k.startswith('SLOT_'))
        env.update(SLOT_RULES=p, SLOT_STATE_DIR=state, SLOT_SKIP_FOREIGN_CHECK='1', SLOT_METER='0',
                   SLOT_KEEP_AWAKE='0')
        r = subprocess.run([sys.executable, SLOT, 'run', '--label', 'x', '--', 'sh', '-c', 'echo ran'],
                           env=env, cwd=self.dir, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                           universal_newlines=True, timeout=60)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn('ran', r.stdout)
        self.assertEqual(r.stderr.count('rules file'), 1, r.stderr)


if __name__ == '__main__':
    unittest.main()

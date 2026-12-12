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

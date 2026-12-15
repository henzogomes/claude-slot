"""Readable `slot status` layout (2026-12-10). In-process: formats a fabricated status dict."""
import contextlib, importlib.machinery, importlib.util, io, json, os, re, subprocess, sys, unittest

SLOT = os.environ.get('SLOT_BIN') or os.path.join(os.path.dirname(os.path.abspath(__file__)), os.pardir, 'bin', 'slot')
loader = importlib.machinery.SourceFileLoader('slot_mod', SLOT)
spec = importlib.util.spec_from_loader('slot_mod', loader)
m = importlib.util.module_from_spec(spec)
loader.exec_module(m)
ANSI = re.compile(r'\x1b\[[0-9;]*m')


def data(protected=True, light_label='seeded lint check 424203'):
    holder = {'label': 'green test 424201', 'class': 'gate', 'urgent': False, 'pid': 1, 'age_s': 2,
              'uses': 'containers', 'seat': 1, 'cwd': '/home/x/Code/worktrees/acme-api/424201-search-filter',
              'cmd': 'env PATH=/very/long/path python3 -m pytest', 'preflight': False, 'overdue': False,
              'session': 'review-batch'}
    q = [{'position': 1, 'class': 'gate', 'promoted': False, 'urgent': False, 'uses': 'containers',
          'v2_ticket': False, 'label': 'push fix/424202-login-timeout', 'waited_s': 720,
          'est': None, 'cwd': '/home/x/Code/worktrees/ACME.WEB.APP.Shop-API/424202-login-timeout',
          'session': 'cleanup', 'pid': 2},
         {'position': 2, 'class': 'gate', 'promoted': False, 'urgent': False, 'uses': 'host',
          'v2_ticket': False, 'label': light_label, 'waited_s': 120, 'est': 90,
          'cwd': '/home/x/Code/worktrees/ACME.WEB.APP.Shop-Web/424203-eslint-upgrade',
          'session': None, 'pid': 3}]
    hv = {'holder': holder, 'holders': [holder], 'queue': q, 'overdue': False, 'heavy_max': 1,
          'heavy_max_src': 'file /x/heavy_max', 'running': 1, 'unregistered_seats': [],
          'waiting': 'a heavy job is running (heavy_max=1, file /x/heavy_max)' +
                     ('; head protected: waited > 10m, nothing may pass it' if protected else ''),
          'head_protected': protected, 'passing': None, 'probe': None}
    lv = {'holder': None, 'holders': [], 'queue': [], 'overrun': False, 'light_max': 2,
          'light_max_src': 'default', 'running': 0, 'unregistered_seats': [], 'parked': [], 'waiting': None}
    return {'holder': holder, 'queue': q, 'overdue': False, 'state_dir': '/x',
            'lanes': {'heavy': hv, 'light': lv}}


def render(d, colour=False):
    m.STATUS_COLOR = colour
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        m.print_readable(d)
    return buf.getvalue()


class Readable(unittest.TestCase):
    def test_header_shows_plugin_version(self):
        d = data()
        d['version'] = '9.8.7'
        first = render(d).splitlines()[0]
        self.assertTrue(first.startswith('slot 9.8.7 · '), first)

    def test_old_hooks_line_lists_stale_sessions(self):
        d = data()
        d['version'] = '0.3.1'
        d['stale_hooks'] = {'newest': '0.3.1', 'sessions': [
            {'session': 'tech-debt', 'pid': 1, 'loaded': '0.3.0'}, {'session': 'merge', 'pid': 2, 'loaded': None}]}
        second = render(d).splitlines()[1]
        self.assertEqual(second, 'old hooks · tech-debt 0.3.0, merge (none) · restart them to load 0.3.1')

    def test_no_old_hooks_line_when_all_current(self):
        d = data()
        d['stale_hooks'] = {'newest': '0.3.1', 'sessions': []}
        self.assertNotIn('old hooks', render(d))

    def test_version_flag_reads_plugin_json(self):
        want = json.load(open(os.path.join(os.path.dirname(SLOT), os.pardir, '.claude-plugin', 'plugin.json')))['version']
        p = subprocess.run([sys.executable, SLOT, '--version'], capture_output=True, text=True, timeout=20)
        self.assertEqual(p.stdout.strip(), 'slot ' + want)

    def test_header_and_sections(self):
        out = render(data())
        first = out.splitlines()[0]
        self.assertTrue(first.startswith('slot · '))
        self.assertIn('heavy 1/1 busy', first)
        self.assertIn('light 0/2 free', first)
        for h in ('RUNNING', 'HEAVY QUEUE · 2 waiting', 'LIGHT QUEUE · empty'):
            self.assertIn(h, out)

    def test_hides_command_env_and_state_paths(self):
        out = render(data())
        for gone in ('PATH=', 'cmd ', 'state:', 'heavy_max', '/home/x'):
            self.assertNotIn(gone, out)

    def test_short_paths(self):
        out = render(data())
        self.assertIn('acme-api/424201-search-filter', out)
        self.assertIn('Shop-API/424202-login-timeout', out)
        self.assertNotIn('ACME.WEB.APP.', out)
        self.assertEqual(m.short_where('/a/b/'), 'a/b')
        self.assertEqual(m.short_where(None), '-')

    def test_plain_reason(self):
        out = render(data(protected=True))
        self.assertIn('a heavy job is running; #1 has waited over 10m, so nothing may jump ahead of it', out)
        self.assertNotIn('head protected', out)
        self.assertNotIn('#1 has waited', render(data(protected=False)))

    def test_light_looking_mark_only_on_light_labels(self):
        lines = [l for l in render(data()).splitlines() if l.strip().startswith(('1 ', '2 '))]
        self.assertNotIn('light?', lines[0])
        self.assertIn('light?', lines[1])
        self.assertNotIn('light?', render(data(light_label='format baseline origin/develop')))

    def test_columns_line_up(self):
        lines = render(data()).splitlines()
        i = next(n for n, l in enumerate(lines) if l.startswith('HEAVY QUEUE'))
        head, r1, r2 = lines[i + 1], lines[i + 2], lines[i + 3]
        col = head.index('where')
        self.assertEqual(r1[col:col + 2], 'Sh')
        self.assertEqual(r2[col:col + 2], 'Sh')

    def test_unknown_session_and_estimate(self):
        out = render(data())
        row1 = next(l for l in out.splitlines() if l.strip().startswith('1 '))
        row2 = next(l for l in out.splitlines() if l.strip().startswith('2 '))
        self.assertRegex(row1, r'12m\s+\?')
        self.assertIn(' - ', row2)

    def test_colour_only_when_on_and_text_identical(self):
        plain, coloured = render(data(), False), render(data(), True)
        self.assertNotIn('\x1b[', plain)
        self.assertIn('\x1b[', coloured)
        self.assertEqual(ANSI.sub('', coloured), plain)

    def test_long_label_truncated(self):
        d = data()
        d['lanes']['heavy']['queue'][0]['label'] = 'x' * 120
        self.assertIn('…', render(d))



class StaleHooks(unittest.TestCase):
    """A session runs the newest slot installed before it started (hooks load once, at start)."""

    def setUp(self):
        import tempfile, time as _t
        self.tmp = tempfile.mkdtemp(prefix='slot-stale-')
        self.cache = os.path.join(self.tmp, 'cache', 'slot')
        self.sess = os.path.join(self.tmp, 'sessions')
        os.makedirs(self.sess)
        for v in ('0.9.0', '0.10.0'):           # 0.10.0 sorts above 0.9.0 by number, not by text
            self.make(v, hooks='{"hooks": "%s"}' % v)
            _t.sleep(0.05)
        self.root = os.path.join(self.cache, '0.10.0')
        self.at = dict(m.installed_versions(self.root))

    def tearDown(self):
        import shutil
        shutil.rmtree(self.tmp, ignore_errors=True)

    def make(self, v, hooks='{}', rev=None):
        d = os.path.join(self.cache, v)
        for sub in ('.claude-plugin', 'hooks', 'bin'):
            os.makedirs(os.path.join(d, sub), exist_ok=True)
        with open(os.path.join(d, '.claude-plugin', 'plugin.json'), 'w') as f:
            json.dump({'name': 'slot', 'version': v}, f)
        with open(os.path.join(d, 'hooks', 'hooks.json'), 'w') as f:
            f.write(hooks)
        with open(os.path.join(d, 'bin', 'slot'), 'w') as f:
            f.write('#!/usr/bin/env python3\n' + ('HOOK_REV = %d\n' % rev if rev is not None else ''))

    def test_same_hooks_ask_for_no_restart(self):
        self.make('0.9.0', hooks='{"same": 1}')
        self.make('0.10.0', hooks='{"same": 1}', rev=0)      # no HOOK_REV counts as 0
        self.session(21, 'display-only-behind', (self.at['0.9.0'] + self.at['0.10.0']) / 2)
        r = m.stale_hook_sessions(self.root, self.sess, alive=lambda pid: True)
        self.assertEqual(r['sessions'], [])

    def test_hook_rev_bump_asks_for_restart(self):
        self.make('0.9.0', hooks='{"same": 1}')
        self.make('0.10.0', hooks='{"same": 1}', rev=1)
        self.session(22, 'behind', (self.at['0.9.0'] + self.at['0.10.0']) / 2)
        r = m.stale_hook_sessions(self.root, self.sess, alive=lambda pid: True)
        self.assertEqual([(x['session'], x['loaded']) for x in r['sessions']], [('behind', '0.9.0')])

    def session(self, pid, name, started):
        with open(os.path.join(self.sess, '%d.json' % pid), 'w') as f:
            json.dump({'pid': pid, 'name': name, 'startedAt': int(started * 1000)}, f)

    def test_sessions_classified_by_start_time(self):
        self.assertEqual(list(self.at), ['0.9.0', '0.10.0'])
        self.session(11, 'before-all', self.at['0.9.0'] - 60)
        self.session(12, 'on-old', (self.at['0.9.0'] + self.at['0.10.0']) / 2)
        self.session(13, 'current', self.at['0.10.0'] + 60)
        self.session(14, 'dead', self.at['0.9.0'] - 60)
        r = m.stale_hook_sessions(self.root, self.sess, alive=lambda pid: pid != 14)
        self.assertEqual(r['newest'], '0.10.0')
        self.assertEqual([(x['session'], x['loaded']) for x in r['sessions']],
                         [('before-all', None), ('on-old', '0.9.0')])

    def test_one_version_or_no_cache_means_unknown(self):
        import shutil
        shutil.rmtree(os.path.join(self.cache, '0.9.0'))
        self.assertIsNone(m.stale_hook_sessions(self.root, self.sess, alive=lambda pid: True))
        self.assertIsNone(m.stale_hook_sessions(os.path.join(self.tmp, 'nowhere', 'x'), self.sess))


if __name__ == '__main__':
    unittest.main()

"""Readable `slot status` layout (2026-12-10). In-process: formats a fabricated status dict."""
import contextlib, importlib.machinery, importlib.util, io, os, re, sys, unittest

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


if __name__ == '__main__':
    unittest.main()

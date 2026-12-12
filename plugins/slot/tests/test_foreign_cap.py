"""Foreign-process wait cap (2026-12-10): start past it after SLOT_FOREIGN_MAX_SECONDS, record it."""
import contextlib, importlib.machinery, importlib.util, io, os, time, unittest

SLOT = os.environ.get('SLOT_BIN') or os.path.join(os.path.dirname(os.path.abspath(__file__)), os.pardir, 'bin', 'slot')
loader = importlib.machinery.SourceFileLoader('slot_cap', SLOT)
spec = importlib.util.spec_from_loader('slot_cap', loader)
m = importlib.util.module_from_spec(spec)
loader.exec_module(m)


class Cap(unittest.TestCase):
    def setUp(self):
        self.saved = (m.find_foreign, m.ps_table, m.holder_pids, os.environ.get('SLOT_FOREIGN_MAX_SECONDS'))
        m.ps_table = lambda: []
        os.environ['SLOT_FOREIGN_CPU_CHECK'] = '0'   # fake pid 4242: the CPU check is covered in test_u_checks
        self.saved_wait = os.environ.get('SLOT_FOREIGN_WAIT')
        os.environ['SLOT_FOREIGN_WAIT'] = '1'   # these tests cover the capped wait (opt-in since 2026-12-10)
        m.holder_pids = lambda st: []
        self.found = [(4242, '12:00', 'git fsmonitor--daemon run')]
        m.find_foreign = lambda rows, me, extra_roots=(): list(self.found)

    def tearDown(self):
        m.find_foreign, m.ps_table, m.holder_pids, env = self.saved
        os.environ.pop('SLOT_FOREIGN_CPU_CHECK', None)
        if self.saved_wait is None:
            os.environ.pop('SLOT_FOREIGN_WAIT', None)
        else:
            os.environ['SLOT_FOREIGN_WAIT'] = self.saved_wait
        if env is None:
            os.environ.pop('SLOT_FOREIGN_MAX_SECONDS', None)
        else:
            os.environ['SLOT_FOREIGN_MAX_SECONDS'] = env

    def test_default_never_waits(self):
        os.environ.pop('SLOT_FOREIGN_WAIT', None)
        t0 = time.time()
        past = m.foreign_phase(None, None)
        self.assertLess(time.time() - t0, 1.0)
        self.assertEqual((past['pid'], past['waited_s'], past['beside']), (4242, 0.0, True))
        self.found = []
        self.assertIsNone(m.foreign_phase(None, None))
        os.environ['SLOT_FOREIGN_WAIT'] = '1'

    def run_phase(self, deadline=None):
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            t0 = time.time()
            r = m.foreign_phase(None, deadline)
        return r, time.time() - t0, err.getvalue()

    def test_default_is_five_minutes(self):
        os.environ.pop('SLOT_FOREIGN_MAX_SECONDS', None)
        self.assertEqual(m.foreign_max_seconds(), 300.0)

    def test_gives_up_and_reports(self):
        os.environ['SLOT_FOREIGN_MAX_SECONDS'] = '0.5'
        r, took, err = self.run_phase()
        self.assertEqual(r['pid'], 4242)
        self.assertIn('fsmonitor', r['cmd'])
        self.assertLess(took, 2.0)
        self.assertIn('FOREIGN: process 4242', err)
        self.assertIn('starting anyway', err)

    def test_no_foreign_returns_none_at_once(self):
        self.found = []
        r, took, _ = self.run_phase()
        self.assertIsNone(r)
        self.assertLess(took, 0.5)

    def test_zero_cap_keeps_old_wait_until_deadline(self):
        os.environ['SLOT_FOREIGN_MAX_SECONDS'] = '0'
        with self.assertRaises(m.WaitTimeout):
            self.run_phase(deadline=time.time() + 0.4)

    def test_status_shows_mark(self):
        import test_readable_status as tr
        d = tr.data()
        d['lanes']['heavy']['holders'][0]['started_past_foreign'] = {'pid': 4242, 'cmd': 'git fsmonitor--daemon run',
                                                                     'waited_s': 300}
        m.STATUS_COLOR = False
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            m.print_readable(d)
        self.assertIn('running beside outside process 4242 (git fsmonitor--daemon run)', buf.getvalue())


if __name__ == '__main__':
    unittest.main()

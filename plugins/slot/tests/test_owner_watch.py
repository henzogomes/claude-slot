"""Session watch: a job whose owning session (CLAUDE_PID) ends.

A queued job of a gone session leaves the queue without running (exit 69, one log record); a running
one is marked (holder record, `slot status`, log) and keeps running, unless SLOT_ORPHAN=stop. The
owner is simulated with a `sleep` process started here and killed by its exact PID.
Run: SLOT_BIN=/path/to/slot python3 -m unittest test_owner_watch"""
import importlib.machinery, importlib.util, json, os, signal, subprocess, sys, tempfile, time, unittest

SLOT = os.environ.get('SLOT_BIN') or os.path.join(os.path.dirname(os.path.abspath(__file__)), os.pardir, 'bin', 'slot')
loader = importlib.machinery.SourceFileLoader('slot_owner', SLOT)
spec = importlib.util.spec_from_loader('slot_owner', loader)
m = importlib.util.module_from_spec(spec)
loader.exec_module(m)

BASE_ENV = dict(os.environ)
for k in list(BASE_ENV):
    if k.startswith('SLOT_') or k in ('CLAUDE_PID', 'CLAUDE_CODE_SESSION_ID'):
        BASE_ENV.pop(k)

# The job waits for a `go` file (at most 30 s), so each test decides when it ends.
JOB = ('touch "$1/started"; i=0; while [ ! -f "$1/go" ] && [ $i -lt 300 ]; do sleep 0.1; i=$((i+1)); done; '
       'touch "$1/done"')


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


def wait_for(pred, timeout=15.0, step=0.1):
    end = time.time() + timeout
    while time.time() < end:
        v = pred()
        if v:
            return v
        time.sleep(step)
    return pred()


def start_owner():
    return subprocess.Popen(['sleep', '600'])


def end_owner(p):
    if p.poll() is None:
        os.kill(p.pid, signal.SIGKILL)
    p.wait()


class Units(unittest.TestCase):
    def test_parse_proc_state_start(self):
        text = '4242 (my (odd) prog) S 1 4242 4242 0 -1 4194560 100 0 0 0 7 3 0 0 20 0 1 0 987654 1000 50'
        self.assertEqual(m.parse_proc_state_start(text), ('S', '987654'))

    def test_identity_of_a_live_process(self):
        ident = m.process_identity(os.getpid())
        self.assertTrue(ident)
        state, start = ident
        self.assertTrue(state)
        self.assertTrue(start)
        self.assertEqual(m.process_identity(os.getpid()), ident)    # stable

    def test_owner_gone_comparisons(self):
        p = start_owner()
        try:
            ident = m.process_identity(p.pid)
            self.assertTrue(ident)
            self.assertFalse(m.owner_gone(p.pid, ident[1]))
            # same PID, another start time: the PID was reused by another process -> gone
            self.assertTrue(m.owner_gone(p.pid, ident[1] + '-other'))
            # zombie -> gone
            self.assertTrue(m.owner_gone(p.pid, ident[1], probe=lambda pid: ('Z', ident[1])))
            # a probe that fails or reads nothing -> fail safe: alive
            self.assertFalse(m.owner_gone(p.pid, ident[1], probe=lambda pid: None))

            def boom(pid):
                raise OSError('probe broke')
            self.assertFalse(m.owner_gone(p.pid, ident[1], probe=boom))
        finally:
            end_owner(p)
        self.assertTrue(m.owner_gone(p.pid, ident[1]))

    def test_owner_identity_from_env(self):
        p = start_owner()
        try:
            with Env(CLAUDE_PID=None, SLOT_OWNER_WATCH=None):
                self.assertIsNone(m.owner_identity())
            with Env(CLAUDE_PID='not-a-pid', SLOT_OWNER_WATCH=None):
                self.assertIsNone(m.owner_identity())
            with Env(CLAUDE_PID=str(p.pid), SLOT_OWNER_WATCH=None):
                self.assertEqual(m.owner_identity(), (p.pid, m.process_identity(p.pid)[1]))
            with Env(CLAUDE_PID=str(p.pid), SLOT_OWNER_WATCH='0'):
                self.assertIsNone(m.owner_identity())
        finally:
            end_owner(p)
        with Env(CLAUDE_PID=str(p.pid), SLOT_OWNER_WATCH=None):
            self.assertIsNone(m.owner_identity())               # already gone: no watching

    def test_watch_is_rate_limited_and_sticky(self):
        calls = []
        real = m.owner_gone
        try:
            m.owner_gone = lambda pid, start, probe=None: calls.append(pid) or len(calls) >= 2
            w = m.OwnerWatch(4242, 'x', 100.0)
            self.assertFalse(w.check())             # not due yet: no probe
            self.assertEqual(calls, [])
            self.assertFalse(w.check(force=True))   # probe 1: alive
            self.assertFalse(w.check())             # not due: no probe
            self.assertEqual(len(calls), 1)
            self.assertTrue(w.check(force=True))    # probe 2: gone
            self.assertTrue(w.check())              # sticky, no probe
            self.assertEqual(len(calls), 2)
            self.assertIsNotNone(w.gone_at)
        finally:
            m.owner_gone = real


class OtherUsersPid(unittest.TestCase):
    """The session's PID now belongs to another user's process (os.kill raises PermissionError):
    the start time decides, instead of counting it alive outright."""
    def setUp(self):
        self.real_kill = m.os.kill
        def denied(pid, sig):
            raise PermissionError(1, 'Operation not permitted')
        m.os.kill = denied

    def tearDown(self):
        m.os.kill = self.real_kill

    def test_other_start_time_means_gone(self):
        self.assertTrue(m.owner_gone(4242, 'Mon Dec 14 09:00:00 2026', probe=lambda p: ('S', 'Mon Dec 14 11:00:00 2026')))

    def test_same_start_time_means_alive(self):
        self.assertFalse(m.owner_gone(4242, 'Mon Dec 14 09:00:00 2026', probe=lambda p: ('S', 'Mon Dec 14 09:00:00 2026')))

    def test_unreadable_means_alive(self):
        self.assertFalse(m.owner_gone(4242, 'Mon Dec 14 09:00:00 2026', probe=lambda p: None))


class Wrapper(unittest.TestCase):
    def setUp(self):
        self.base = tempfile.mkdtemp(dir=os.environ.get('TMPDIR'))
        self.state = os.path.join(self.base, 'state')
        self.home = os.path.join(self.base, 'home')
        os.makedirs(self.home)
        self.procs = []

    def tearDown(self):
        for p in self.procs:
            if p.poll() is None:
                try:
                    os.kill(p.pid, signal.SIGTERM)     # the wrapper forwards it to its job
                    p.wait(timeout=10)
                except Exception:
                    os.kill(p.pid, signal.SIGKILL)
                    p.wait()
            for f in (p.stdout, p.stderr):
                if f:
                    f.close()

    def env(self, **kv):
        e = dict(BASE_ENV, SLOT_STATE_DIR=self.state, HOME=self.home, SLOT_OWNER_POLL='0.3',
                 SLOT_SKIP_FOREIGN_CHECK='1', SLOT_METER='0', SLOT_KEEP_AWAKE='0',
                 SLOT_RULES=os.path.join(self.base, 'no-rules.json'), SLOT_LOAD_MAX_SECONDS='0')
        for k, v in kv.items():
            if v is None:
                e.pop(k, None)
            else:
                e[k] = v
        return e

    def job_dir(self, name):
        d = os.path.join(self.base, name)
        os.makedirs(d)
        return d

    def slot_run(self, args, env, job_dir=None, cmd=None):
        cmd = cmd or ['sh', '-c', JOB, 'sh', job_dir]
        p = subprocess.Popen([sys.executable, SLOT, 'run'] + args + ['--'] + cmd, env=env,
                             stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
        self.procs.append(p)
        return p

    def status(self):
        out = subprocess.run([sys.executable, SLOT, 'status', '--json'], env=self.env(),
                             capture_output=True, text=True)
        self.assertEqual(out.returncode, 0, out.stderr)
        return json.loads(out.stdout)

    def status_text(self, verbose):
        out = subprocess.run([sys.executable, SLOT, 'status', '--no-color', '--once'],
                             env=self.env(SLOT_STATUS_VERBOSE='1' if verbose else None),
                             capture_output=True, text=True)
        self.assertEqual(out.returncode, 0, out.stderr)
        return out.stdout

    def holders(self, lane):
        return self.status()['lanes'][lane]['holders']

    def queued(self, lane, label):
        return any(q['label'] == label for q in self.status()['lanes'][lane]['queue'])

    def log(self, label):
        try:
            with open(os.path.join(self.state, 'log.jsonl')) as f:
                recs = [json.loads(x) for x in f if x.strip()]
        except OSError:
            return []
        return [r for r in recs if r.get('label') == label]

    def check_queued_owner_gone(self, lane):
        extra = ['--weight', 'light'] if lane == 'light' else []
        env = self.env(SLOT_LIGHT_MAX='1')
        bdir = self.job_dir('blocker')
        blocker = self.slot_run(extra + ['--label', 'blocker'], env, bdir)
        self.assertTrue(wait_for(lambda: os.path.exists(os.path.join(bdir, 'started'))))
        owner = start_owner()
        try:
            d = self.job_dir('orphan')
            w = self.slot_run(extra + ['--label', 'orphan-queued'], self.env(SLOT_LIGHT_MAX='1', CLAUDE_PID=str(owner.pid)),
                              cmd=['sh', '-c', 'touch "$1/ran"', 'sh', d])
            self.assertTrue(wait_for(lambda: self.queued(lane, 'orphan-queued')), 'never queued')
            end_owner(owner)
            rc = w.wait(timeout=20)
            err = w.stderr.read().decode()
            self.assertEqual(rc, 69, err)
            self.assertIn('session', err)
            self.assertFalse(self.queued(lane, 'orphan-queued'))
            recs = self.log('orphan-queued')
            self.assertEqual(len(recs), 1, recs)
            r = recs[0]
            self.assertEqual(r['exit'], 69)
            self.assertIs(r['owner_gone'], True)
            self.assertEqual(r['orphan'], 'left_queue')
            self.assertEqual(r['owner_pid'], owner.pid)
            self.assertIsNone(r['started_at'])
            self.assertEqual(r['lane'], lane)
            # the blocker finishes and the orphan never runs, then or later
            open(os.path.join(bdir, 'go'), 'w').close()
            self.assertEqual(blocker.wait(timeout=20), 0)
            time.sleep(0.5)
            self.assertFalse(os.path.exists(os.path.join(d, 'ran')))
            log_text = subprocess.run([sys.executable, SLOT, 'log'], env=self.env(), capture_output=True,
                                      text=True).stdout
            self.assertIn('session-gone', log_text)
        finally:
            end_owner(owner)

    def test_queued_heavy_job_leaves_when_owner_gone(self):
        self.check_queued_owner_gone('heavy')

    def test_queued_light_job_leaves_when_owner_gone(self):
        self.check_queued_owner_gone('light')

    def check_running_marked(self, lane):
        extra = ['--weight', 'light'] if lane == 'light' else []
        owner = start_owner()
        try:
            d = self.job_dir('job')
            w = self.slot_run(extra + ['--label', 'orphan-run'], self.env(CLAUDE_PID=str(owner.pid)), d)
            self.assertTrue(wait_for(lambda: os.path.exists(os.path.join(d, 'started'))))
            hs = self.holders(lane)
            self.assertEqual(len(hs), 1)
            self.assertIs(hs[0]['owner_gone'], False)
            self.assertEqual(hs[0]['owner_pid'], owner.pid)
            end_owner(owner)
            gone = wait_for(lambda: [h for h in self.holders(lane) if h.get('owner_gone')], timeout=10)
            self.assertTrue(gone, self.holders(lane))
            self.assertIsInstance(gone[0]['owner_gone_at'], (int, float))
            self.assertIsNone(w.poll())                                  # still running
            self.assertIn('session gone', self.status_text(verbose=False))
            self.assertIn('SESSION GONE', self.status_text(verbose=True))
            open(os.path.join(d, 'go'), 'w').close()
            rc = w.wait(timeout=20)
            self.assertEqual(rc, 0, w.stderr.read().decode())
            self.assertTrue(os.path.exists(os.path.join(d, 'done')))
            recs = self.log('orphan-run')
            self.assertEqual(len(recs), 1)
            r = recs[0]
            self.assertEqual(r['exit'], 0)
            self.assertIs(r['owner_gone'], True)
            self.assertEqual(r['orphan'], 'kept')
            self.assertIsInstance(r['owner_gone_at'], (int, float))
            self.assertEqual(self.holders(lane), [])
        finally:
            end_owner(owner)

    def test_running_heavy_job_marked_and_kept(self):
        self.check_running_marked('heavy')

    def test_running_light_job_marked_and_kept(self):
        self.check_running_marked('light')

    def test_running_job_stopped_with_slot_orphan_stop(self):
        owner = start_owner()
        try:
            d = self.job_dir('job')
            w = self.slot_run(['--label', 'orphan-stop'], self.env(CLAUDE_PID=str(owner.pid), SLOT_ORPHAN='stop'), d)
            self.assertTrue(wait_for(lambda: os.path.exists(os.path.join(d, 'started'))))
            end_owner(owner)
            rc = w.wait(timeout=20)
            self.assertEqual(rc, 128 + signal.SIGTERM, w.stderr.read().decode())
            self.assertFalse(os.path.exists(os.path.join(d, 'done')))
            self.assertEqual(self.holders('heavy'), [])                 # seat freed
            r = self.log('orphan-stop')[0]
            self.assertIs(r['owner_gone'], True)
            self.assertEqual(r['orphan'], 'stopped')
            self.assertEqual(r['exit'], 128 + signal.SIGTERM)
            # the next job gets the seat at once
            q = self.job_dir('next')
            n = self.slot_run(['--label', 'next', '--max-wait', '10'], self.env(), cmd=['sh', '-c', 'touch "$1/ran"', 'sh', q])
            self.assertEqual(n.wait(timeout=20), 0)
            self.assertTrue(os.path.exists(os.path.join(q, 'ran')))
        finally:
            end_owner(owner)

    def test_live_owner_unchanged(self):
        owner = start_owner()
        try:
            d = self.job_dir('job')
            open(os.path.join(d, 'go'), 'w').close()
            w = self.slot_run(['--label', 'owned'], self.env(CLAUDE_PID=str(owner.pid)), d)
            self.assertEqual(w.wait(timeout=20), 0)
            r = self.log('owned')[0]
            self.assertEqual(r['owner_pid'], owner.pid)
            self.assertIs(r['owner_gone'], False)
            self.assertIsNone(r['orphan'])
        finally:
            end_owner(owner)

    def test_no_claude_pid_unchanged(self):
        d = self.job_dir('job')
        open(os.path.join(d, 'go'), 'w').close()
        w = self.slot_run(['--label', 'plain'], self.env(CLAUDE_PID=None), d)
        self.assertEqual(w.wait(timeout=20), 0)
        r = self.log('plain')[0]
        self.assertIsNone(r['owner_pid'])
        self.assertIs(r['owner_gone'], False)
        self.assertIsNone(r['orphan'])

    def test_dead_claude_pid_at_start_is_not_watched(self):
        gone = start_owner()
        end_owner(gone)
        d = self.job_dir('job')
        open(os.path.join(d, 'go'), 'w').close()
        w = self.slot_run(['--label', 'stale-pid'], self.env(CLAUDE_PID=str(gone.pid)), d)
        self.assertEqual(w.wait(timeout=20), 0)
        self.assertTrue(os.path.exists(os.path.join(d, 'done')))
        r = self.log('stale-pid')[0]
        self.assertIsNone(r['owner_pid'])
        self.assertIs(r['owner_gone'], False)


if __name__ == '__main__':
    unittest.main()

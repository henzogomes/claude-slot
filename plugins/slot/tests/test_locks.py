"""Named locks: `slot run --lock NAME`, `slot lock acquire|release|status`, and how they show in
`slot status`. Every test uses its own state folder, HOME and sessions folder; a session (CLAUDE_PID)
is simulated with a `sleep` process started here and stopped by its exact PID.
Run: SLOT_BIN=/path/to/slot python3 -m unittest test_locks"""
import importlib.machinery, importlib.util, json, os, signal, subprocess, sys, tempfile, time, unittest

SLOT = os.environ.get('SLOT_BIN') or os.path.join(os.path.dirname(os.path.abspath(__file__)), os.pardir, 'bin', 'slot')
loader = importlib.machinery.SourceFileLoader('slot_locks', SLOT)
spec = importlib.util.spec_from_loader('slot_locks', loader)
m = importlib.util.module_from_spec(spec)
loader.exec_module(m)

BASE_ENV = dict(os.environ)
for k in list(BASE_ENV):
    if k.startswith('SLOT_') or k in ('CLAUDE_PID', 'CLAUDE_CODE_SESSION_ID', 'CLAUDE_CONFIG_DIR'):
        BASE_ENV.pop(k)

# The job waits for a `go` file (at most 30 s), so each test decides when it ends.
JOB = ('touch "$1/started"; i=0; while [ ! -f "$1/go" ] && [ $i -lt 300 ]; do sleep 0.1; i=$((i+1)); done; '
       'touch "$1/done"')


def wait_for(pred, timeout=15.0, step=0.1):
    end = time.time() + timeout
    while time.time() < end:
        v = pred()
        if v:
            return v
        time.sleep(step)
    return pred()


class Names(unittest.TestCase):
    def test_valid_and_invalid_names(self):
        for ok in ('browser', 'dev-server', 'test_db.main', 'a1', 'x' * 64):
            self.assertTrue(m.lock_name_ok(ok), ok)
        for bad in ('', '.', '..', '.hidden', '-x', '_x', 'a/b', 'a b', 'x' * 65, 'é', 'a:b', 'a,b', None,
                    'browser\n', 'Browser', 'A1'):
            self.assertFalse(m.lock_name_ok(bad), bad)


class Locks(unittest.TestCase):
    def setUp(self):
        self.base = tempfile.mkdtemp(dir=os.environ.get('TMPDIR'))
        self.state = os.path.join(self.base, 'state')
        self.home = os.path.join(self.base, 'home')
        self.sessions = os.path.join(self.home, '.claude', 'sessions')
        os.makedirs(self.sessions)
        self.scan = os.path.join(self.base, 'daemons.txt')      # no claude daemons, whatever the machine runs
        open(self.scan, 'w').close()
        self.procs = []
        self.owners = []

    def tearDown(self):
        for p in self.procs:
            if p.poll() is None:
                try:
                    os.kill(p.pid, signal.SIGTERM)
                    p.wait(timeout=10)
                except Exception:
                    os.kill(p.pid, signal.SIGKILL)
                    p.wait()
            for f in (p.stdout, p.stderr):
                if f:
                    f.close()
        for o in self.owners:
            self.end_owner(o)

    def owner(self, name):
        """A fake session: a sleep process plus its session file (its /rename name)."""
        p = subprocess.Popen(['sleep', '600'])
        self.owners.append(p)
        with open(os.path.join(self.sessions, '%d.json' % p.pid), 'w') as f:
            json.dump({'pid': p.pid, 'cwd': os.path.join(self.base, 'project-' + name), 'kind': 'interactive',
                       'name': name}, f)
        return p

    def end_owner(self, p):
        if p.poll() is None:
            os.kill(p.pid, signal.SIGKILL)
        p.wait()

    def env(self, owner=None, **kv):
        e = dict(BASE_ENV, SLOT_STATE_DIR=self.state, HOME=self.home, SLOT_OWNER_POLL='0.2',
                 SLOT_SKIP_FOREIGN_CHECK='1', SLOT_QUEUE_POLL='0.05', SLOT_METER='0', SLOT_KEEP_AWAKE='0',
                 SLOT_RULES=os.path.join(self.base, 'no-rules.json'), SLOT_LOAD_MAX_SECONDS='0',
                 SLOT_OWNER_GRACE='0', SLOT_CLAUDE_SESSIONS_DIR=self.sessions, SLOT_DAEMON_SCAN_FILE=self.scan)
        if owner is not None:
            e['CLAUDE_PID'] = str(owner.pid)
        for k, v in kv.items():
            if v is None:
                e.pop(k, None)
            else:
                e[k] = v
        return e

    def slot(self, args, env, timeout=30):
        return subprocess.run([sys.executable, SLOT] + args, env=env, stdout=subprocess.PIPE,
                              stderr=subprocess.PIPE, universal_newlines=True, timeout=timeout)

    def spawn(self, args, env):
        p = subprocess.Popen([sys.executable, SLOT] + args, env=env, stdout=subprocess.PIPE,
                             stderr=subprocess.PIPE, universal_newlines=True)
        self.procs.append(p)
        return p

    def job_dir(self, name):
        d = os.path.join(self.base, name)
        os.makedirs(d)
        return d

    def run_job(self, args, env, d):
        return self.spawn(['run'] + args + ['--', 'sh', '-c', JOB, 'sh', d], env)

    def go(self, d):
        open(os.path.join(d, 'go'), 'w').close()

    def started(self, d):
        return os.path.exists(os.path.join(d, 'started'))

    def locks(self, **kv):
        r = self.slot(['lock', 'status', '--json'], self.env(**kv))
        self.assertEqual(r.returncode, 0, r.stderr)
        return dict((x['name'], x) for x in json.loads(r.stdout)['locks'])

    def holder(self, name, **kv):
        return (self.locks(**kv).get(name) or {}).get('holder')

    def read(self, path):
        with open(path) as f:
            return json.load(f)

    def waiters(self, name):
        return (self.locks().get(name) or {}).get('waiters') or []

    def events(self):
        try:
            with open(os.path.join(self.state, 'locks.jsonl')) as f:
                return [json.loads(x) for x in f if x.strip()]
        except OSError:
            return []

    # ---------------------------------------------------------------- leases

    def test_acquire_release_and_idempotent_reacquire(self):
        a = self.owner('sess-a')
        r = self.slot(['lock', 'acquire', 'browser', '--label', 'smoke run'], self.env(a))
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("lock 'browser' acquired", r.stderr)
        self.assertEqual(r.stdout, '')
        h = self.holder('browser')
        self.assertEqual((h['kind'], h['label'], h['owner_pid'], h['session']), ('lease', 'smoke run', a.pid, 'sess-a'))
        self.assertEqual(h['max_hold'], 7200)
        self.assertGreater(h['expires_in_s'], 7000)
        first = h['acquired_at']
        r = self.slot(['lock', 'acquire', 'browser', '--max-wait', '0'], self.env(a))   # same owner: at once
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn('renewed', r.stderr)
        self.assertEqual(self.holder('browser')['acquired_at'], first)
        self.assertEqual(self.waiters('browser'), [])
        r = self.slot(['lock', 'release', 'browser'], self.env(a))
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIsNone(self.holder('browser'))
        r = self.slot(['lock', 'release', 'browser'], self.env(a))                      # idempotent
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn('not held', r.stderr)
        self.assertEqual([e['event'] for e in self.events()], ['acquired', 'renewed', 'released'])

    def test_other_owner_waits_times_out_and_cannot_release(self):
        a, b = self.owner('sess-a'), self.owner('sess-b')
        self.assertEqual(self.slot(['lock', 'acquire', 'db'], self.env(a)).returncode, 0)
        t = time.time()
        r = self.slot(['lock', 'acquire', 'db', '--max-wait', '0.5'], self.env(b))
        self.assertEqual(r.returncode, 124, r.stderr)
        self.assertLess(time.time() - t, 10)
        self.assertIn("waiting for lock 'db'", r.stderr)
        self.assertIn('[sess-a]', r.stderr)
        r = self.slot(['lock', 'release', 'db'], self.env(b))
        self.assertEqual(r.returncode, 1, r.stderr)
        self.assertIn('not released', r.stderr)
        self.assertEqual(self.holder('db')['owner_pid'], a.pid)
        self.assertEqual(self.waiters('db'), [])                     # the timed-out waiter left the line

    def test_waiters_are_served_in_arrival_order(self):
        a, b, c = self.owner('sess-a'), self.owner('sess-b'), self.owner('sess-c')
        self.assertEqual(self.slot(['lock', 'acquire', 'dev-server'], self.env(a)).returncode, 0)
        pb = self.spawn(['lock', 'acquire', 'dev-server', '--label', 'b'], self.env(b))
        self.assertTrue(wait_for(lambda: len(self.waiters('dev-server')) == 1))
        pc = self.spawn(['lock', 'acquire', 'dev-server', '--label', 'c'], self.env(c))
        ws = wait_for(lambda: len(self.waiters('dev-server')) == 2 and self.waiters('dev-server'))
        self.assertEqual([(w['position'], w['label'], w['kind'], w['session']) for w in ws],
                         [(1, 'b', 'lease', 'sess-b'), (2, 'c', 'lease', 'sess-c')])
        self.assertEqual(self.slot(['lock', 'release', 'dev-server'], self.env(a)).returncode, 0)
        self.assertEqual(pb.wait(timeout=15), 0)
        self.assertEqual(self.holder('dev-server')['label'], 'b')
        time.sleep(0.3)
        self.assertIsNone(pc.poll())                                  # c still waits
        self.assertEqual(self.slot(['lock', 'release', 'dev-server'], self.env(b)).returncode, 0)
        self.assertEqual(pc.wait(timeout=15), 0)
        self.assertEqual(self.holder('dev-server')['label'], 'c')

    def test_lease_frees_itself_when_its_session_is_gone(self):
        a, b = self.owner('sess-a'), self.owner('sess-b')
        self.assertEqual(self.slot(['lock', 'acquire', 'browser'], self.env(a)).returncode, 0)
        pb = self.spawn(['lock', 'acquire', 'browser'], self.env(b))
        self.assertTrue(wait_for(lambda: len(self.waiters('browser')) == 1))
        self.end_owner(a)
        self.assertEqual(pb.wait(timeout=15), 0, pb.stderr.read())
        self.assertEqual(self.holder('browser')['owner_pid'], b.pid)
        freed = [e for e in self.events() if e['event'] == 'freed']
        self.assertEqual(len(freed), 1)
        self.assertEqual((freed[0]['why'], freed[0]['owner_pid']), ('session gone', a.pid))

    def test_lease_follows_a_session_moved_to_the_background(self):
        """The session's process ends and a background session in the same project folder carries on
        (Move to background and exit): the lease is kept, and the moved session releases it at once,
        without waiting for the next owner check (SLOT_OWNER_POLL is long here)."""
        a = self.owner('sess-a')
        env = dict(SLOT_OWNER_POLL='60', SLOT_OWNER_GRACE='60')
        self.assertEqual(self.slot(['lock', 'acquire', 'browser'], self.env(a, **env)).returncode, 0)
        bg = subprocess.Popen(['sleep', '600'])
        self.owners.append(bg)
        with open(os.path.join(self.sessions, '%d.json' % bg.pid), 'w') as f:
            json.dump({'pid': bg.pid, 'cwd': os.path.join(self.base, 'project-sess-a'), 'kind': 'bg',
                       'name': 'sess-a'}, f)
        self.end_owner(a)
        r = self.slot(['lock', 'acquire', 'browser', '--max-wait', '0'], self.env(bg, **env))
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn('renewed', r.stderr)
        h = self.holder('browser', **env)
        self.assertEqual((h['owner_pid'], h['owner_moved_to']), (a.pid, bg.pid))
        r = self.slot(['lock', 'release', 'browser'], self.env(bg, **env))
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIsNone(self.holder('browser', **env))

    def test_owner_gone_waits_for_the_grace(self):
        a = self.owner('sess-a')
        env = self.env(a, SLOT_OWNER_GRACE='60')
        self.assertEqual(self.slot(['lock', 'acquire', 'browser'], env).returncode, 0)
        self.end_owner(a)
        time.sleep(0.5)
        self.assertTrue(wait_for(lambda: (self.holder('browser', SLOT_OWNER_GRACE='60') or {}).get('owner_missing'),
                                 timeout=5))
        self.assertIsNotNone(self.holder('browser', SLOT_OWNER_GRACE='60'))    # kept during the grace
        self.assertIsNone(self.holder('browser'))                    # a zero grace frees it

    def test_max_hold(self):
        a, b = self.owner('sess-a'), self.owner('sess-b')
        r = self.slot(['lock', 'acquire', 'browser', '--max-hold', '1'], self.env(a))
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertLessEqual(self.holder('browser')['expires_in_s'], 1)
        r = self.slot(['lock', 'acquire', 'browser', '--max-wait', '10'], self.env(b))
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(self.holder('browser')['owner_pid'], b.pid)
        self.assertEqual([e.get('why') for e in self.events() if e['event'] == 'freed'], ['max hold reached'])
        self.assertEqual(self.slot(['lock', 'acquire', 'x', '--max-hold', '0'], self.env(a)).returncode, 2)
        self.assertEqual(self.slot(['lock', 'acquire', 'x'], self.env(a, SLOT_LOCK_MAX_HOLD='30')).returncode, 0)
        self.assertEqual(self.holder('x')['max_hold'], 30)

    def test_bad_names_and_usage(self):
        self.assertEqual(self.slot(['lock', 'acquire', '-x'], self.env()).returncode, 2)   # an option to argparse
        for bad in ('a/b', '..', '_x', 'x' * 65):
            r = self.slot(['lock', 'acquire', bad], self.env())
            self.assertEqual(r.returncode, 2, bad)
            self.assertIn('invalid lock name', r.stderr)
            r = self.slot(['run', '--lock', bad, '--', 'true'], self.env())
            self.assertEqual(r.returncode, 2, bad)
        self.assertFalse(os.path.exists(os.path.join(self.state, 'locks', 'a')))
        self.assertEqual(self.slot(['lock'], self.env()).returncode, 2)

    def test_without_claude_pid_the_shell_owns_the_lease(self):
        """Outside Claude Code the lease belongs to the process that ran slot (a terminal's shell):
        the same shell re-acquires and releases it; it frees itself when that shell ends."""
        script = ('"$1" "$2" lock acquire shared && "$1" "$2" lock acquire shared --max-wait 0 && '
                  '"$1" "$2" lock status --json > "$3"; "$1" "$2" lock release shared')
        out = os.path.join(self.base, 'status.json')
        r = subprocess.run(['sh', '-c', script, 'sh', sys.executable, SLOT, out], env=self.env(),
                           stdout=subprocess.PIPE, stderr=subprocess.PIPE, universal_newlines=True, timeout=30)
        self.assertEqual(r.returncode, 0, r.stderr)
        h = self.read(out)['locks'][0]['holder']
        self.assertEqual(h['owner_kind'], 'process')
        self.assertIsNone(self.holder('shared'))
        # `; true` keeps sh as slot's parent (a lone command would be exec'd in its place)
        r = subprocess.run(['sh', '-c', '"$1" "$2" lock acquire shared; true', 'sh', sys.executable, SLOT],
                           env=self.env(), stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                           universal_newlines=True, timeout=30)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertTrue(wait_for(lambda: self.holder('shared') is None))     # its shell ended

    # ---------------------------------------------------------------- slot run --lock

    def test_job_holds_its_lock_while_it_runs(self):
        a, b = self.owner('sess-a'), self.owner('sess-b')
        d = self.job_dir('job')
        w = self.run_job(['--label', 'e2e', '--lock', 'browser'], self.env(a), d)
        self.assertTrue(wait_for(lambda: self.started(d)))
        h = self.holder('browser')
        self.assertEqual((h['kind'], h['label'], h['pid'], h['session'], h['lane']), ('job', 'e2e', w.pid, 'sess-a', 'heavy'))
        pb = self.spawn(['lock', 'acquire', 'browser'], self.env(b))
        self.assertTrue(wait_for(lambda: len(self.waiters('browser')) == 1))
        self.go(d)
        self.assertEqual(w.wait(timeout=15), 0, w.stderr.read())
        self.assertEqual(pb.wait(timeout=15), 0, pb.stderr.read())
        self.assertEqual(self.holder('browser')['owner_pid'], b.pid)
        with open(os.path.join(self.state, 'log.jsonl')) as f:
            rec = [json.loads(x) for x in f if x.strip()][-1]
        self.assertEqual(rec['locks'], ['browser'])
        self.assertIsInstance(rec['lock_wait_s'], (int, float))

    def test_waiting_for_a_lock_holds_no_lane_seat(self):
        """A job whose lock is held by another session's lease waits WITHOUT a ticket in its lane: other
        heavy jobs run meanwhile. It starts once the lease is released."""
        a, b = self.owner('sess-a'), self.owner('sess-b')
        self.assertEqual(self.slot(['lock', 'acquire', 'testdb'], self.env(a)).returncode, 0)
        d = self.job_dir('locked')
        w = self.run_job(['--label', 'db tests', '--lock', 'testdb'], self.env(b), d)
        self.assertTrue(wait_for(lambda: len(self.waiters('testdb')) == 1))
        st = json.loads(self.slot(['status', '--json'], self.env()).stdout)
        self.assertEqual(st['lanes']['heavy']['queue'], [])
        self.assertEqual(st['lanes']['heavy']['holders'], [])
        self.assertEqual(st['locks'][0]['waiters'][0]['kind'], 'job')
        other = self.job_dir('other')
        self.go(other)
        o = self.run_job(['--label', 'other', '--max-wait', '15'], self.env(), other)
        self.assertEqual(o.wait(timeout=20), 0, o.stderr.read())       # ran while the locked job waited
        self.assertFalse(self.started(d))
        self.assertEqual(self.slot(['lock', 'release', 'testdb'], self.env(a)).returncode, 0)
        self.assertTrue(wait_for(lambda: self.started(d)))
        self.go(d)
        self.assertEqual(w.wait(timeout=15), 0)
        err = w.stderr.read()
        self.assertIn("waiting for lock 'testdb'", err)
        self.assertIsNone(self.holder('testdb'))

    def test_job_borrows_its_own_sessions_lease(self):
        a = self.owner('sess-a')
        self.assertEqual(self.slot(['lock', 'acquire', 'browser'], self.env(a)).returncode, 0)
        d = self.job_dir('job')
        self.go(d)
        w = self.run_job(['--label', 'mine', '--lock', 'browser', '--max-wait', '10'], self.env(a), d)
        self.assertEqual(w.wait(timeout=20), 0, w.stderr.read())
        h = self.holder('browser')
        self.assertEqual((h['kind'], h['owner_pid']), ('lease', a.pid))   # the lease is untouched

    def test_max_wait_covers_the_lock_wait(self):
        a, b = self.owner('sess-a'), self.owner('sess-b')
        self.assertEqual(self.slot(['lock', 'acquire', 'browser'], self.env(a)).returncode, 0)
        r = self.slot(['run', '--lock', 'browser', '--max-wait', '0.5', '--', 'sh', '-c', 'exit 3'], self.env(b))
        self.assertEqual(r.returncode, 124, r.stderr)
        self.assertEqual(self.waiters('browser'), [])

    def test_several_locks_are_taken_together(self):
        a = self.owner('sess-a')
        d = self.job_dir('job')
        w = self.run_job(['--label', 'two', '--lock', 'zeta', '--lock', 'alpha', '--lock', 'zeta'], self.env(a), d)
        self.assertTrue(wait_for(lambda: self.started(d)))
        ls = self.locks()
        self.assertEqual(sorted(ls), ['alpha', 'zeta'])
        self.assertTrue(all(ls[n]['holder']['pid'] == w.pid for n in ls))
        self.go(d)
        self.assertEqual(w.wait(timeout=15), 0)
        self.assertEqual(self.locks(), {})

    def test_nested_run_takes_or_inherits_locks(self):
        """Inside a job (re-entrant `slot run`): a lock the outer job holds is inherited; another one is
        taken for the inner command only and released after it."""
        a = self.owner('sess-a')
        out = os.path.join(self.base, 'inner.json')
        inner = ('"$1" "$2" run --lock outer -- true && "$1" "$2" run --lock inner -- sh -c '
                 '\'"$1" "$2" lock status --json > "$3"\' sh "$1" "$2" "$3"')
        r = self.slot(['run', '--label', 'outer job', '--lock', 'outer', '--', 'sh', '-c', inner, 'sh',
                       sys.executable, SLOT, out], self.env(a))
        self.assertEqual(r.returncode, 0, r.stderr)
        ls = dict((x['name'], x) for x in self.read(out)['locks'])
        self.assertEqual(ls['outer']['holder']['label'], 'outer job')
        self.assertIs(ls['inner']['holder']['nested'], True)
        self.assertEqual(self.locks(), {})

    def test_light_job_holds_its_lock(self):
        a = self.owner('sess-a')
        d = self.job_dir('job')
        w = self.run_job(['--weight', 'light', '--label', 'lint', '--lock', 'browser'], self.env(a), d)
        self.assertTrue(wait_for(lambda: self.started(d)))
        self.assertEqual(self.holder('browser')['lane'], 'light')
        text = self.slot(['status', '--once', '--no-color'], self.env()).stdout
        self.assertIn('lock browser', text)
        self.go(d)
        self.assertEqual(w.wait(timeout=15), 0)

    def test_release_frees_the_flock_before_the_lock_looks_free(self):
        # Releasing must drop holder.lock while it still holds admit.lock. If the flock outlived the
        # admit block, a waiter could see no holder, fail to take holder.lock and exit 70.
        import contextlib, fcntl, types
        st = types.SimpleNamespace(lockdir=os.path.join(self.base, 'locks'))
        lk = m.NamedLock(st, 'race')
        lk.ensure()
        fd = os.open(lk.lockpath, os.O_RDWR | os.O_CREAT, 0o600)
        self.assertTrue(m.try_flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB))
        m.atomic_write_json(lk.holderpath, {'name': 'race', 'token': 't'})
        jl = m.JobLocks.__new__(m.JobLocks)
        jl.st, jl.taken, jl.tickets = st, {'race': (lk, 't', fd)}, {}
        free_inside_admit = []
        real_admit, real_event = m.lock_admit, m.lock_event

        @contextlib.contextmanager
        def spy(l):
            with real_admit(l):
                yield
                probe = os.open(l.lockpath, os.O_RDWR)      # still inside admit.lock
                try:
                    free_inside_admit.append(m.try_flock(probe, fcntl.LOCK_EX | fcntl.LOCK_NB))
                finally:
                    os.close(probe)
        m.lock_admit, m.lock_event = spy, (lambda *a, **k: None)
        try:
            jl.release()
        finally:
            m.lock_admit, m.lock_event = real_admit, real_event
        self.assertFalse(os.path.exists(lk.holderpath))
        self.assertEqual(free_inside_admit, [True])

    def test_seated_job_does_not_queue_behind_a_job_waiting_for_its_seat(self):
        """Job B (--lock db) is first in line for `db` and waits for the heavy seat that job O holds.
        O's own nested `slot run --lock db` must not wait behind B (B waits for O: a deadlock). It takes
        the free lock at once; B runs after O."""
        a = self.owner('sess-a')
        d = self.job_dir('outer')
        inner = os.path.join(self.base, 'inner-ran')
        script = ('touch "$1/started"; i=0; while [ ! -f "$1/go" ] && [ $i -lt 300 ]; do sleep 0.1; '
                  'i=$((i+1)); done; "$2" "$3" run --lock db --max-wait 20 -- touch "$4"')
        o = self.spawn(['run', '--label', 'outer', '--', 'sh', '-c', script, 'sh', d, sys.executable, SLOT, inner],
                       self.env(a))
        self.assertTrue(wait_for(lambda: self.started(d)))
        bd = self.job_dir('b')
        self.go(bd)
        b = self.run_job(['--label', 'b', '--lock', 'db', '--max-wait', '40'], self.env(a), bd)
        self.assertTrue(wait_for(lambda: json.loads(self.slot(['status', '--json'], self.env()).stdout)
                                 ['lanes']['heavy']['queue']))                  # B is in the lane queue
        self.assertEqual(self.waiters('db')[0]['label'], 'b')                   # and first in line for db
        self.go(d)
        self.assertEqual(o.wait(timeout=30), 0, o.stderr.read())
        self.assertTrue(os.path.exists(inner))
        self.assertEqual(b.wait(timeout=30), 0, b.stderr.read())

    def test_killed_job_frees_its_lock(self):
        a, b = self.owner('sess-a'), self.owner('sess-b')
        d = self.job_dir('job')
        w = self.run_job(['--lock', 'browser'], self.env(a), d)
        self.assertTrue(wait_for(lambda: self.started(d)))
        os.kill(w.pid, signal.SIGKILL)
        w.wait()
        r = self.slot(['lock', 'acquire', 'browser', '--max-wait', '10'], self.env(b))
        self.assertEqual(r.returncode, 0, r.stderr)
        self.go(d)                                                        # the orphaned child ends

    # ---------------------------------------------------------------- status

    def test_status_shows_locks(self):
        a, b = self.owner('sess-a'), self.owner('sess-b')
        self.assertEqual(self.slot(['lock', 'acquire', 'browser', '--label', 'smoke'], self.env(a)).returncode, 0)
        self.spawn(['lock', 'acquire', 'browser', '--label', 'next one'], self.env(b))
        self.assertTrue(wait_for(lambda: len(self.waiters('browser')) == 1))
        st = json.loads(self.slot(['status', '--json'], self.env()).stdout)
        self.assertEqual(set(st), {'holder', 'queue', 'overdue', 'state_dir', 'lanes', 'locks', 'version', 'stale_hooks'})
        lk = st['locks'][0]
        self.assertEqual((lk['name'], lk['holder']['session'], lk['waiters'][0]['session']),
                         ('browser', 'sess-a', 'sess-b'))
        text = self.slot(['status', '--once', '--no-color'], self.env()).stdout
        self.assertIn('LOCKS', text)
        self.assertIn('[sess-a]', text)
        self.assertIn("lease 'smoke'", text)
        self.assertIn("lease 'next one'", text)
        verbose = self.slot(['status', '--once', '--no-color'], self.env(SLOT_STATUS_VERBOSE='1')).stdout
        self.assertIn("lock 'browser': lease [sess-a] 'smoke'", verbose)
        self.assertIn('expires in', verbose)
        plain = self.slot(['lock', 'status'], self.env()).stdout
        self.assertIn('browser', plain)

    def test_status_without_locks_is_unchanged(self):
        text = self.slot(['status', '--once', '--no-color'], self.env()).stdout
        self.assertNotIn('LOCKS', text)
        st = json.loads(self.slot(['status', '--json'], self.env()).stdout)
        self.assertEqual(st['locks'], [])
        self.assertIn('none', self.slot(['lock', 'status'], self.env()).stdout)



# ------------------------------------------------------------------------------ in-process twins
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))   # the shared harness, from THIS folder only
import contextlib  # noqa: E402
import io  # noqa: E402
import slot_inproc  # noqa: E402


class LocksUnit(slot_inproc.InProcess):
    """slot lock in this process (bin/slot's own cmd_lock and lease checks)."""

    def setUp(self):
        slot_inproc.InProcess.setUp(self)
        self.m = slot_inproc.slot_module()
        self.sessions = os.path.join(self.tmp, 'home', '.claude', 'sessions')
        os.makedirs(self.sessions)
        scan = os.path.join(self.tmp, 'daemons.txt')             # no claude daemons
        open(scan, 'w').close()
        self.env(HOME=os.path.join(self.tmp, 'home'), SLOT_CLAUDE_SESSIONS_DIR=self.sessions,
                 SLOT_DAEMON_SCAN_FILE=scan, SLOT_OWNER_POLL='0.2', SLOT_OWNER_GRACE='0')

    def slot(self, *argv):
        """(exit code, stderr) of `slot ARGV` run in this process; argparse errors exit 2."""
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            try:
                code = self.m.main(list(argv))
            except SystemExit as e:
                code = e.code
        return code, err.getvalue()

    def holder(self, name):
        for x in self.m.locks_status(self.st, time.time()):
            if x['name'] == name:
                return x['holder']
        return None

    def events(self):
        try:
            with open(self.st.lock_log) as f:
                return [json.loads(x) for x in f if x.strip()]
        except OSError:
            return []

    def test_max_hold(self):
        """Replaces Locks.test_max_hold (end to end): a lease ends when its max hold is reached (the
        next owner takes it, `freed` is logged); --max-hold 0 is refused; SLOT_LOCK_MAX_HOLD sets the
        default."""
        lk = self.m.NamedLock(self.st, 'browser')
        lk.ensure()
        now = time.time()
        rec = self.m.lock_lease_record(lk, 'x', self.m.lock_owner(), 1.0, False, now)
        self.assertEqual(rec['expires_at'], now + 1.0)
        self.assertEqual(self.m.lease_check(dict(rec), now + 0.5), (True, None))
        self.assertEqual(self.m.lease_check(dict(rec), now + 1.0), (False, 'max hold reached'))
        self.m.atomic_write_json(lk.holderpath, self.m.lock_lease_record(
            lk, 'x', self.m.lock_owner(), 1.0, False, now - 2.0))
        self.assertEqual(self.m.lock_holder(self.st, lk, write=True), (None, 'max hold reached'))
        self.assertEqual([e.get('why') for e in self.events() if e['event'] == 'freed'], ['max hold reached'])
        self.assertEqual(self.slot('lock', 'acquire', 'browser')[0], 0)    # the next owner gets it
        self.assertEqual(self.slot('lock', 'acquire', 'x', '--max-hold', '0')[0], 2)
        self.env(SLOT_LOCK_MAX_HOLD='30')
        self.assertEqual(self.slot('lock', 'acquire', 'x')[0], 0)
        self.assertEqual(self.holder('x')['max_hold'], 30)

    def test_bad_names_and_usage(self):
        """Replaces Locks.test_bad_names_and_usage (one CLI process per call): bad lock names and a
        bare `slot lock` are usage errors (exit 2) and create nothing."""
        self.assertEqual(self.slot('lock', 'acquire', '-x')[0], 2)   # an option to argparse
        for bad in ('a/b', '..', '_x', 'x' * 65):
            code, err = self.slot('lock', 'acquire', bad)
            self.assertEqual(code, 2, bad)
            self.assertIn('invalid lock name', err)
            self.assertEqual(self.slot('run', '--lock', bad, '--', 'true')[0], 2, bad)
        self.assertFalse(os.path.exists(os.path.join(self.state, 'locks', 'a')))
        self.assertEqual(self.slot('lock')[0], 2)

    def test_owner_gone_waits_for_the_grace(self):
        """Replaces Locks.test_owner_gone_waits_for_the_grace (end to end): a lease whose session is
        gone is kept for SLOT_OWNER_GRACE seconds (shown as owner_missing), and freed without one."""
        owner = subprocess.Popen(['sleep', '600'])
        self.addCleanup(lambda: (owner.poll() is None and os.kill(owner.pid, signal.SIGKILL), owner.wait()))
        with open(os.path.join(self.sessions, '%d.json' % owner.pid), 'w') as f:
            json.dump({'pid': owner.pid, 'cwd': os.path.join(self.tmp, 'project-a'), 'kind': 'interactive',
                       'name': 'sess-a'}, f)
        self.env(CLAUDE_PID=owner.pid, SLOT_OWNER_GRACE='60')
        self.assertEqual(self.slot('lock', 'acquire', 'browser')[0], 0)
        os.kill(owner.pid, signal.SIGKILL)
        owner.wait()
        lk = self.m.NamedLock(self.st, 'browser')
        h, why = self.m.lock_holder(self.st, lk, write=True, force=True)
        self.assertIsNotNone(h)                                  # kept during the grace
        self.assertTrue(self.holder('browser')['owner_missing'])
        self.env(SLOT_OWNER_GRACE='0')                           # a zero grace frees it
        self.assertEqual(self.m.lock_holder(self.st, lk, write=True, force=True), (None, 'session gone'))
        self.assertIsNone(self.holder('browser'))


if __name__ == '__main__':
    unittest.main()

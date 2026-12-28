"""Session watch: a job whose owning session (CLAUDE_PID) ends.

A queued job of a gone session leaves the queue without running (exit 69, one log record); a running
one is marked (holder record, `slot status`, log) and keeps running, unless SLOT_ORPHAN=stop. The
owner is simulated with a `sleep` process started here and killed by its exact PID. A session moved
to the background lives on in a `claude daemon run ... --spawned-by {..."pid": <session pid>}`
process; it is simulated with /bin/sh started under the name `claude` (see start_fake_daemon).
Run: SLOT_BIN=/path/to/slot python3 -m unittest test_owner_watch"""
import importlib.machinery, importlib.util, json, os, signal, subprocess, sys, tempfile, time, unittest

SLOT = os.environ.get('SLOT_BIN') or os.path.join(os.path.dirname(os.path.abspath(__file__)), os.pardir, 'bin', 'slot')
loader = importlib.machinery.SourceFileLoader('slot_owner', SLOT)
spec = importlib.util.spec_from_loader('slot_owner', loader)
m = importlib.util.module_from_spec(spec)
loader.exec_module(m)

BASE_ENV = dict(os.environ)
for k in list(BASE_ENV):
    if k.startswith('SLOT_') or k in ('CLAUDE_PID', 'CLAUDE_CODE_SESSION_ID', 'CLAUDE_CONFIG_DIR'):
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


def spawned_by(pid, cwd='/work/my project'):
    return json.dumps({'label': 'claude', 'cwd': cwd, 'pid': pid}, separators=(',', ':'))


def start_fake_daemon(base, spawned, scan=True):
    """A process whose command line reads `claude daemon run --origin transient --spawned-by <spawned>`
    on macOS and Linux: /bin/sh, started with argv[0] 'claude', runs the script file named `daemon`
    in its cwd and keeps its argv. The script sleeps in 1 s steps, so killing the shell by its exact
    PID leaves at most one `sleep 1` behind for a second."""
    d = os.path.join(base, 'fake-daemon')
    if not os.path.isdir(d):
        os.makedirs(d)
    with open(os.path.join(d, 'daemon'), 'w') as f:
        f.write('while :; do sleep 1; done\n')
    p = subprocess.Popen(['claude', 'daemon', 'run', '--origin', 'transient', '--spawned-by', spawned],
                         executable='/bin/sh', cwd=d)
    try:
        if scan:                      # (the wrapper tests read a scan file instead: no need to wait)
            wait_for(lambda: any(x[0] == p.pid for x in m.session_daemons()), timeout=5)
    except BaseException:
        end_owner(p)
        raise
    return p


def proc_start_text(pid):
    """The procStart a Claude Code session file carries for a process: macOS `ps -o lstart` in UTC;
    elsewhere this process's start as slot reads it."""
    if sys.platform == 'darwin':
        out = subprocess.run(['ps', '-o', 'lstart=', '-p', str(pid)], capture_output=True, text=True,
                             env=dict(os.environ, TZ='UTC0', LC_ALL='C')).stdout
        return ' '.join(out.split())
    return m.process_identity(pid)[1]


def write_session(folder, pid_, kind, project, **extra):
    """A session file like the ones Claude Code writes to ~/.claude/sessions/<pid>.json (made-up
    values): cwd = project. extra overrides keys; None drops one (cwd=None: no cwd)."""
    data = {'pid': pid_, 'sessionId': '00000000-0000-4000-8000-%012d' % pid_, 'cwd': project, 'kind': kind,
            'entrypoint': 'cli', 'name': 'test-session', 'status': 'idle', 'startedAt': 1700000000000,
            'updatedAt': 1700000000000, 'version': '0.0.0', 'pidDomain': sys.platform}
    for k, v in extra.items():
        if v is None:
            data.pop(k, None)
        else:
            data[k] = v
    path = os.path.join(folder, '%d.json' % pid_)
    with open(path + '.tmp', 'w') as f:
        json.dump(data, f)
    os.replace(path + '.tmp', path)
    return path


SAMPLE = '/opt/tools/bin/claude daemon run --origin transient --spawned-by '


class DaemonParse(unittest.TestCase):
    """parse_daemon_command: a command line -> None (not a daemon), the pid --spawned-by names, or
    DAEMON_UNREADABLE (a daemon whose --spawned-by cannot be read)."""
    def test_names_a_pid(self):
        self.assertEqual(m.parse_daemon_command(SAMPLE + spawned_by(4242, '/x')), 4242)
        self.assertEqual(m.parse_daemon_command(SAMPLE + spawned_by(5151)), 5151)

    def test_cwd_with_spaces_and_more_args(self):
        self.assertEqual(m.parse_daemon_command(SAMPLE + spawned_by(4242, '/a b/c  d') + ' --verbose'), 4242)

    def test_equals_form_and_bare_name(self):
        self.assertEqual(m.parse_daemon_command('claude daemon run --spawned-by=' + spawned_by(4242)), 4242)

    def test_path_with_a_space(self):
        self.assertEqual(m.parse_daemon_command('/Users/me/My Tools/claude daemon run --spawned-by '
                                                + spawned_by(4242)), 4242)

    def test_malformed_json(self):
        self.assertEqual(m.parse_daemon_command(SAMPLE + '{"label":"claude","pid":42'), m.DAEMON_UNREADABLE)
        self.assertEqual(m.parse_daemon_command(SAMPLE + 'not-json'), m.DAEMON_UNREADABLE)

    def test_missing_flag(self):
        self.assertEqual(m.parse_daemon_command('/opt/tools/bin/claude daemon run --origin transient'),
                         m.DAEMON_UNREADABLE)
        self.assertEqual(m.parse_daemon_command('claude daemon run'), m.DAEMON_UNREADABLE)

    def test_no_usable_pid(self):
        for js in ('{"label":"claude"}', '{"pid":"4242"}', '{"pid":true}', '{"pid":0}', '[4242]'):
            self.assertEqual(m.parse_daemon_command(SAMPLE + js), m.DAEMON_UNREADABLE, js)

    def test_not_a_daemon(self):
        for cmd in ('claude bg-pty-host --bg-pty-host /x/y.sock 200 50 -- claude',
                    '/opt/tools/bin/claude daemon status',
                    '/opt/tools/bin/claude --resume my-session',
                    'grep claude daemon run --spawned-by {"pid":4242}',
                    'sh -c claude daemon run --spawned-by {"pid":4242}',
                    '/usr/bin/python3 server.py', '', 'claudex daemon run --spawned-by {"pid":4242}'):
            self.assertIsNone(m.parse_daemon_command(cmd), cmd)

    def test_ps_lines(self):
        text = ('    1 Mon Dec 14 08:00:00 2026     /sbin/launchd\n'
                ' 9001 Mon Dec  7 09:15:03 2026     ' + SAMPLE + spawned_by(4242) + '\n'
                ' 9002 Mon Dec 14 10:00:00 2026     claude daemon run --origin transient\n'
                ' 9003 Mon Dec 14 10:00:01 2026     claude bg-pty-host --bg-pty-host /x.sock 200 50 -- x\n')
        self.assertEqual(m.parse_ps_daemons(text), [(9001, 'Mon Dec 7 09:15:03 2026', 4242),
                                                     (9002, 'Mon Dec 14 10:00:00 2026', m.DAEMON_UNREADABLE)])

    def test_linux_proc_scan(self):
        root = tempfile.mkdtemp(dir=os.environ.get('TMPDIR'))
        def proc(pid, argv, start):
            d = os.path.join(root, str(pid))
            os.makedirs(d)
            with open(os.path.join(d, 'cmdline'), 'wb') as f:
                f.write(b'\0'.join(a.encode() for a in argv) + (b'\0' if argv else b''))
            with open(os.path.join(d, 'stat'), 'w') as f:
                f.write('%d (x) S 1 1 1 0 -1 0 0 0 0 0 0 0 0 0 20 0 1 0 %s 1000 50' % (pid, start))
        proc(9001, ['/opt/tools/bin/claude', 'daemon', 'run', '--origin', 'transient', '--spawned-by',
                    spawned_by(4242, '/a b')], 555)
        proc(9002, ['claude', 'daemon', 'run', '--spawned-by', '{broken'], 556)
        proc(9003, ['sleep', '600'], 557)
        proc(9004, [], 558)                                         # a zombie: empty cmdline
        os.makedirs(os.path.join(root, 'self'))
        self.assertEqual(sorted(m.session_daemons(proc=root, linux=True)),
                         [(9001, '555', 4242), (9002, '556', m.DAEMON_UNREADABLE)])

    def test_scan_file_replaces_the_process_table(self):
        # testing knob: SLOT_DAEMON_SCAN_FILE = one `pid<TAB>start<TAB>command` line per daemon
        base = tempfile.mkdtemp(dir=os.environ.get('TMPDIR'))
        path = os.path.join(base, 'daemons.txt')
        with open(path, 'w') as f:
            f.write('9001\tstart one\t' + SAMPLE + spawned_by(4242) + '\n'
                    '9002\t\tclaude daemon run --origin transient\n'
                    '9003\tx\t/usr/bin/python3 server.py\n\n')
        saved = os.environ.get('SLOT_DAEMON_SCAN_FILE')
        os.environ['SLOT_DAEMON_SCAN_FILE'] = path
        try:
            self.assertEqual(m.session_daemons(), [(9001, 'start one', 4242), (9002, None, m.DAEMON_UNREADABLE)])
            open(path, 'w').close()
            self.assertEqual(m.session_daemons(), [])               # empty file: no daemon at all
            os.unlink(path)
            self.assertRaises(OSError, m.session_daemons)           # unreadable: the caller counts alive
        finally:
            if saved is None:
                os.environ.pop('SLOT_DAEMON_SCAN_FILE', None)
            else:
                os.environ['SLOT_DAEMON_SCAN_FILE'] = saved

    def test_real_scan_sees_a_fake_daemon(self):
        base = tempfile.mkdtemp(dir=os.environ.get('TMPDIR'))
        d = start_fake_daemon(base, spawned_by(4242))
        try:
            found = [x for x in m.session_daemons() if x[0] == d.pid]
            self.assertEqual(len(found), 1, m.session_daemons())
            self.assertEqual(found[0][2], 4242)
            self.assertEqual(found[0][1], m.process_identity(d.pid)[1])
        finally:
            end_owner(d)


class DaemonDecision(unittest.TestCase):
    """find_session_daemon: where did a session that looks gone go? moved (follow that daemon), none
    (gone), unknown (count it alive)."""
    def test_matching_daemon_means_moved(self):
        scan = lambda: [(9000, 's0', 1111), (9001, 's1', 4242)]
        self.assertEqual(m.find_session_daemon([4242], scan=scan), ('moved', 9001, 's1'))

    def test_match_wins_over_an_unreadable_one(self):
        scan = lambda: [(9000, 's0', m.DAEMON_UNREADABLE), (9001, 's1', 4242)]
        self.assertEqual(m.find_session_daemon([4242], scan=scan), ('moved', 9001, 's1'))

    def test_no_daemon_at_all_means_gone(self):
        self.assertEqual(m.find_session_daemon([4242], scan=lambda: [])[0], 'none')

    def test_daemon_naming_other_sessions_means_unknown(self):
        # one daemon can host several background sessions while --spawned-by names only the first
        self.assertEqual(m.find_session_daemon([4242], scan=lambda: [(9001, 's1', 5151)])[0], 'unknown')

    def test_unreadable_daemon_means_unknown(self):
        scan = lambda: [(9001, 's1', 5151), (9002, 's2', m.DAEMON_UNREADABLE)]
        self.assertEqual(m.find_session_daemon([4242], scan=scan)[0], 'unknown')

    def test_matching_daemon_without_start_means_unknown(self):
        self.assertEqual(m.find_session_daemon([4242], scan=lambda: [(9001, None, 4242)])[0], 'unknown')

    def test_scan_error_means_unknown(self):
        def boom():
            raise OSError('ps broke')
        self.assertEqual(m.find_session_daemon([4242], scan=boom)[0], 'unknown')

    def test_any_of_several_pids(self):
        self.assertEqual(m.find_session_daemon([4242, 9001], scan=lambda: [(9005, 's5', 9001)]),
                         ('moved', 9005, 's5'))

    def test_a_daemon_never_follows_itself(self):
        self.assertEqual(m.find_session_daemon([4242, 9001], scan=lambda: [(9001, 's1', 4242)])[0], 'none')


class WatchFollowsDaemon(unittest.TestCase):
    def setUp(self):
        self.real = (m.owner_gone, m.find_session_daemon)
        self.gone = set()
        self.where = {}
        m.owner_gone = lambda pid, start, probe=None: pid in self.gone
        m.find_session_daemon = lambda pids, scan=None: self.where.get(tuple(sorted(set(pids))),
                                                                     ('none', None, None))

    def tearDown(self):
        m.owner_gone, m.find_session_daemon = self.real

    def test_owner_gone_with_daemon_is_followed_until_the_daemon_ends(self):
        w = m.OwnerWatch(4242, 'x', 100.0)
        moves = []
        w.on_move = lambda: moves.append((w.moved_to, w.pid))
        self.assertFalse(w.check(force=True))
        self.gone.add(4242)
        self.where[(4242,)] = ('moved', 9001, 'd1')
        self.assertFalse(w.check(force=True))                 # moved: alive, now watching 9001
        self.assertEqual((w.pid, w.start, w.owner_pid, w.moved_to), (9001, 'd1', 4242, 9001))
        self.assertIsNotNone(w.moved_at)
        self.assertEqual(moves, [(9001, 9001)])
        self.assertIsNone(w.gone_at)
        self.assertFalse(w.check(force=True))                 # the daemon lives
        self.gone.add(9001)
        self.assertTrue(w.check(force=True))                  # the daemon ended too, none other
        self.assertIsNotNone(w.gone_at)
        self.assertEqual(w.owner_pid, 4242)

    def test_owner_gone_with_unreadable_daemon_is_alive(self):
        w = m.OwnerWatch(4242, 'x', 100.0)
        self.gone.add(4242)
        self.where[(4242,)] = ('unknown', None, None)
        self.assertFalse(w.check(force=True))
        self.assertEqual((w.pid, w.moved_to, w.gone_at), (4242, None, None))
        self.where[(4242,)] = ('none', None, None)            # the unreadable daemon ended
        self.assertTrue(w.check(force=True))

    def test_owner_gone_without_daemon_is_gone(self):
        w = m.OwnerWatch(4242, 'x', 100.0)
        self.gone.add(4242)
        self.assertTrue(w.check(force=True))
        self.assertIsNone(w.moved_to)

    def test_live_owner_never_scans(self):
        calls = []
        m.find_session_daemon = lambda pids, scan=None: calls.append(pids) or ('none', None, None)
        w = m.OwnerWatch(4242, 'x', 100.0)
        self.assertFalse(w.check(force=True))
        self.assertEqual(calls, [])


class SessionsFolder(object):
    """A fake ~/.claude/sessions folder, two project folders, and live dummy processes."""
    def setUp(self):
        self.base = tempfile.mkdtemp(dir=os.environ.get('TMPDIR'))
        self.dir = os.path.join(self.base, 'sessions')
        self.proj = os.path.join(self.base, 'project-a')
        self.other = os.path.join(self.base, 'project-b')
        for d in (self.dir, self.proj, self.other):
            os.makedirs(d)
        self.procs = []

    def tearDown(self):
        for p in self.procs:
            end_owner(p)

    def live(self):
        p = start_owner()
        self.procs.append(p)
        return p

    def dead(self):
        p = start_owner()
        end_owner(p)
        return p


class BgSessionFind(SessionsFolder, unittest.TestCase):
    """find_bg_session: a live `kind: "bg"` session file in the owner's project folder means the
    session moved to the background; doubt means fall back to the daemon rule."""
    def find(self, folder=None, sessions=None):
        return m.find_bg_session(folder or self.proj, sessions=sessions or self.dir)

    def test_bg_session_in_the_same_folder_is_a_move(self):
        p = self.live()
        write_session(self.dir, p.pid, 'bg', self.proj)
        self.assertEqual(self.find(), ('moved', p.pid, m.process_identity(p.pid)[1], 1))

    def test_interactive_session_in_the_same_folder_is_not(self):
        p = self.live()
        write_session(self.dir, p.pid, 'interactive', self.proj)
        self.assertEqual(self.find()[0], 'none')

    def test_bg_session_in_another_folder_is_not(self):
        p = self.live()
        write_session(self.dir, p.pid, 'bg', self.other)
        self.assertEqual(self.find()[0], 'none')

    def test_dead_bg_session_is_not(self):
        write_session(self.dir, self.dead().pid, 'bg', self.proj)
        self.assertEqual(self.find()[0], 'none')

    def test_empty_folder_is_none(self):
        self.assertEqual(self.find()[0], 'none')

    def test_unreadable_folder_is_unknown(self):
        self.assertEqual(self.find(sessions=os.path.join(self.base, 'missing'))[0], 'unknown')

    def test_bad_bg_file_is_unknown(self):
        p = self.live()
        for extra in ({'cwd': None}, {'pid': None}, {'pid': 'x'}, {'cwd': 42}, {'cwd': ''}):
            path = write_session(self.dir, p.pid, 'bg', self.proj, **extra)
            self.assertEqual(self.find()[0], 'unknown', extra)
            os.unlink(path)

    def test_unparseable_session_file_is_unknown(self):
        with open(os.path.join(self.dir, '4242.json'), 'w') as f:
            f.write('{"pid": 4242, "kind": "bg", "cwd": ')
        self.assertEqual(self.find()[0], 'unknown')

    def test_other_files_are_ignored(self):
        with open(os.path.join(self.dir, '4242.0123abcd.key'), 'w') as f:
            f.write('not json')
        with open(os.path.join(self.dir, 'notes.txt'), 'w') as f:
            f.write('{')
        with open(os.path.join(self.dir, '4343.json'), 'w') as f:
            json.dump({'procStart': 'x', 'pidDomain': 'darwin'}, f)          # no kind: not a session
        os.makedirs(os.path.join(self.dir, 'sub.json'))
        self.assertEqual(self.find()[0], 'none')

    def test_a_match_wins_over_a_bad_file(self):
        p = self.live()
        write_session(self.dir, p.pid, 'bg', self.proj)
        with open(os.path.join(self.dir, '4242.json'), 'w') as f:
            f.write('{broken')
        self.assertEqual(self.find()[:2], ('moved', p.pid))

    def test_several_sessions_in_the_same_folder(self):
        a, b = self.live(), self.live()
        write_session(self.dir, a.pid, 'bg', self.proj)
        write_session(self.dir, b.pid, 'bg', self.proj)
        kind, pid, start, n = self.find()
        self.assertEqual((kind, n), ('moved', 2))
        self.assertIn(pid, (a.pid, b.pid))

    def test_a_dead_one_and_a_live_one(self):
        a = self.live()
        write_session(self.dir, self.dead().pid, 'bg', self.proj, startedAt=1800000000000)
        write_session(self.dir, a.pid, 'bg', self.proj)
        self.assertEqual(self.find()[:2] + self.find()[3:], ('moved', a.pid, 1))

    def test_path_normalisation(self):
        p = self.live()
        write_session(self.dir, p.pid, 'bg', self.proj + '/')
        self.assertEqual(self.find()[:2], ('moved', p.pid))
        link = os.path.join(self.base, 'link-to-a')
        os.symlink(self.proj, link)
        self.assertEqual(self.find(folder=link)[:2], ('moved', p.pid))
        write_session(self.dir, p.pid, 'bg', os.path.join(link, 'sub', '..'))
        self.assertEqual(self.find()[:2], ('moved', p.pid))

    def test_proc_start_is_checked(self):
        p = self.live()
        write_session(self.dir, p.pid, 'bg', self.proj, procStart=proc_start_text(p.pid))
        self.assertEqual(self.find()[:2], ('moved', p.pid))
        # another start time: the PID may have been reused by another process -> doubt
        other = '1' if sys.platform != 'darwin' else 'Mon Jan  1 00:00:00 2001'
        write_session(self.dir, p.pid, 'bg', self.proj, procStart=other)
        self.assertEqual(self.find()[0], 'unknown')


class OwnerFolder(SessionsFolder, unittest.TestCase):
    """owner_folder: the owner session's project folder from <sessions>/<CLAUDE_PID>.json."""
    def test_reads_cwd(self):
        write_session(self.dir, 4242, 'interactive', self.proj)
        self.assertEqual(m.owner_folder(4242, sessions=self.dir), self.proj)
        with Env(SLOT_CLAUDE_SESSIONS_DIR=self.dir):
            self.assertEqual(m.owner_folder(4242), self.proj)

    def test_default_folder_honours_home_and_config_dir(self):
        home = os.path.join(self.base, 'home')
        with Env(SLOT_CLAUDE_SESSIONS_DIR=None, CLAUDE_CONFIG_DIR=None, HOME=home):
            self.assertEqual(m.claude_sessions_dir(), os.path.join(home, '.claude', 'sessions'))
        with Env(SLOT_CLAUDE_SESSIONS_DIR=None, CLAUDE_CONFIG_DIR=os.path.join(self.base, 'cfg'), HOME=home):
            self.assertEqual(m.claude_sessions_dir(), os.path.join(self.base, 'cfg', 'sessions'))
        with Env(SLOT_CLAUDE_SESSIONS_DIR=self.dir, CLAUDE_CONFIG_DIR=None, HOME=home):
            self.assertEqual(m.claude_sessions_dir(), self.dir)

    def test_missing_or_bad_file_is_none(self):
        self.assertIsNone(m.owner_folder(4242, sessions=self.dir))
        self.assertIsNone(m.owner_folder(4242, sessions=os.path.join(self.base, 'missing')))
        write_session(self.dir, 4242, 'interactive', self.proj, cwd=None)
        self.assertIsNone(m.owner_folder(4242, sessions=self.dir))
        write_session(self.dir, 4242, 'interactive', 'relative/path')
        self.assertIsNone(m.owner_folder(4242, sessions=self.dir))
        with open(os.path.join(self.dir, '4242.json'), 'w') as f:
            f.write('[1, 2')
        self.assertIsNone(m.owner_folder(4242, sessions=self.dir))

    def test_owner_watch_records_folder_and_grace(self):
        p = self.live()
        write_session(self.dir, p.pid, 'interactive', self.proj)
        with Env(CLAUDE_PID=str(p.pid), SLOT_OWNER_WATCH=None, SLOT_CLAUDE_SESSIONS_DIR=self.dir,
                 SLOT_OWNER_GRACE=None):
            w = m.owner_watch()
        self.assertEqual((w.owner_pid, w.folder, w.grace), (p.pid, self.proj, 30.0))
        with Env(CLAUDE_PID=str(p.pid), SLOT_OWNER_WATCH=None,
                 SLOT_CLAUDE_SESSIONS_DIR=os.path.join(self.base, 'missing'), SLOT_OWNER_GRACE='2.5'):
            w = m.owner_watch()
        self.assertEqual((w.folder, w.grace), (None, 2.5))


class WatchFollowsBgSession(SessionsFolder, unittest.TestCase):
    """OwnerWatch with a recorded project folder: follow a same-folder bg session; otherwise gone
    after the grace even while daemons run; doubt falls back to the daemon rule."""
    def setUp(self):
        SessionsFolder.setUp(self)
        self.real_find = m.find_session_daemon
        self.daemon_rule = ('unknown', None, None)          # as if a daemon for another folder ran
        self.daemon_calls = []
        m.find_session_daemon = lambda pids, scan=None: self.daemon_calls.append(pids) or self.daemon_rule
        self.env = Env(SLOT_CLAUDE_SESSIONS_DIR=self.dir)
        self.env.__enter__()

    def tearDown(self):
        self.env.__exit__()
        m.find_session_daemon = self.real_find
        SessionsFolder.tearDown(self)

    def watch(self, grace=0.0, folder='default'):
        owner = self.live()
        write_session(self.dir, owner.pid, 'interactive', self.proj)
        w = m.OwnerWatch(owner.pid, m.process_identity(owner.pid)[1], 100.0,
                         folder=self.proj if folder == 'default' else folder, grace=grace)
        self.assertFalse(w.check(force=True))
        return owner, w

    def lose(self, owner):
        end_owner(owner)
        os.unlink(os.path.join(self.dir, '%d.json' % owner.pid))

    def test_follows_a_bg_session_in_the_same_folder(self):
        owner, w = self.watch(grace=30.0)
        moves = []
        w.on_move = lambda: moves.append(w.moved_to)
        bg = self.live()
        write_session(self.dir, bg.pid, 'bg', self.proj)
        self.lose(owner)
        self.assertFalse(w.check(force=True))
        self.assertEqual((w.pid, w.moved_to, w.owner_pid), (bg.pid, bg.pid, owner.pid))
        self.assertEqual((w.kept_by, w.bg_matches, moves), ('bg-session', 1, [bg.pid]))
        self.assertIsNotNone(w.kept_at)
        self.assertEqual(self.daemon_calls, [])                 # the daemon rule was never needed
        self.assertFalse(w.check(force=True))                   # the bg session lives
        end_owner(bg)
        self.assertFalse(w.check(force=True))                   # missing, but inside the grace
        w.grace = 0.0
        self.assertTrue(w.check(force=True))
        self.assertEqual(w.moved_to, bg.pid)

    def test_bg_in_another_folder_and_a_daemon_is_gone_after_the_grace(self):
        owner, w = self.watch(grace=0.5)
        bg = self.live()
        write_session(self.dir, bg.pid, 'bg', self.other)
        self.lose(owner)
        self.assertFalse(w.check(force=True))
        time.sleep(0.6)
        self.assertTrue(w.check(force=True))
        self.assertEqual((w.moved_to, w.kept_by), (None, None))
        self.assertEqual(self.daemon_calls, [])

    def test_a_bg_file_written_after_a_second_is_found(self):
        owner, w = self.watch(grace=5.0)
        self.lose(owner)
        self.assertFalse(w.check(force=True))
        time.sleep(1.0)
        bg = self.live()
        write_session(self.dir, bg.pid, 'bg', self.proj)
        self.assertFalse(w.check(force=True))
        self.assertEqual(w.moved_to, bg.pid)

    def test_bad_bg_file_falls_back_to_the_daemon_rule(self):
        owner, w = self.watch()
        bg = self.live()
        write_session(self.dir, bg.pid, 'bg', self.proj, cwd=None)
        self.lose(owner)
        self.assertFalse(w.check(force=True))                   # a daemon runs: kept
        self.assertEqual((w.kept_by, w.moved_to), ('daemon-fallback', None))
        kept_at = w.kept_at
        self.assertIsNotNone(kept_at)
        self.assertFalse(w.check(force=True))
        self.assertEqual(w.kept_at, kept_at)                    # the first time stays
        self.daemon_rule = ('none', None, None)                 # no daemon left
        self.assertTrue(w.check(force=True))
        self.assertEqual(w.kept_by, 'daemon-fallback')

    def test_unreadable_sessions_folder_falls_back(self):
        owner, w = self.watch()
        self.lose(owner)
        with Env(SLOT_CLAUDE_SESSIONS_DIR=os.path.join(self.base, 'missing')):
            self.assertFalse(w.check(force=True))
            self.assertEqual(w.kept_by, 'daemon-fallback')
            self.daemon_rule = ('none', None, None)
            self.assertTrue(w.check(force=True))

    def test_no_owner_folder_uses_the_daemon_rule(self):
        owner, w = self.watch(folder=None)
        bg = self.live()
        write_session(self.dir, bg.pid, 'bg', self.proj)       # not looked at without a folder
        self.daemon_rule = ('moved', 9001, 'd1')
        self.lose(owner)
        self.assertFalse(w.check(force=True))
        self.assertEqual((w.pid, w.moved_to, w.kept_by), (9001, 9001, 'daemon-fallback'))

    def test_the_next_same_folder_session_is_followed(self):
        owner, w = self.watch()
        a = self.live()
        write_session(self.dir, a.pid, 'bg', self.proj, startedAt=1700000000002)
        b = self.live()
        write_session(self.dir, b.pid, 'bg', self.proj, startedAt=1700000000001)
        self.lose(owner)
        self.assertFalse(w.check(force=True))
        self.assertEqual((w.moved_to, w.bg_matches), (a.pid, 2))    # the newest first
        end_owner(a)
        self.assertFalse(w.check(force=True))
        self.assertEqual((w.moved_to, w.bg_matches), (b.pid, 2))
        end_owner(b)
        self.assertTrue(w.check(force=True))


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
        # the start is stable; the state letter is not (ps shows R while the process runs, S when it sleeps)
        self.assertEqual(m.process_identity(os.getpid())[1], start)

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
        real_find = m.find_session_daemon
        try:
            m.owner_gone = lambda pid, start, probe=None: calls.append(pid) or len(calls) >= 2
            m.find_session_daemon = lambda pids, scan=None: ('none', None, None)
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
            m.find_session_daemon = real_find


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
        self.sessions = os.path.join(self.base, 'sessions')
        os.makedirs(self.sessions)
        self.procs = []
        # The daemon rule reads this file instead of the real process table, so a real
        # `claude daemon run` on the machine cannot change the result (see self.daemon).
        self.scan = os.path.join(self.base, 'daemons.txt')
        self.live_daemons = []
        self.write_scan()

    def write_scan(self):
        with open(self.scan, 'w') as f:
            for p, cmd in self.live_daemons:
                f.write('%d\t%s\t%s\n' % (p.pid, m.process_identity(p.pid)[1], cmd))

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
                 SLOT_SKIP_FOREIGN_CHECK='1', SLOT_QUEUE_POLL='0.05', SLOT_METER='0', SLOT_KEEP_AWAKE='0',
                 SLOT_RULES=os.path.join(self.base, 'no-rules.json'), SLOT_LOAD_MAX_SECONDS='0',
                 SLOT_OWNER_GRACE='0', SLOT_CLAUDE_SESSIONS_DIR=self.sessions,
                 SLOT_DAEMON_SCAN_FILE=self.scan)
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

    def slot_run(self, args, env, job_dir=None, cmd=None, err_path=None):
        """err_path: the wrapper's stderr goes to that file (readable while it runs), else to a pipe."""
        cmd = cmd or ['sh', '-c', JOB, 'sh', job_dir]
        ef = open(err_path, 'wb') if err_path else None
        try:
            p = subprocess.Popen([sys.executable, SLOT, 'run'] + args + ['--'] + cmd, env=env,
                                 stdout=subprocess.DEVNULL, stderr=ef or subprocess.PIPE)
        finally:
            if ef:
                ef.close()
        self.procs.append(p)
        return p

    def text(self, path):
        try:
            with open(path) as f:
                return f.read()
        except OSError:
            return ''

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

    def check_owner_gone(self, lane):
        """The owner's running job R and its queued job Q (behind R, one seat) when the owner ends:
        Q leaves the queue without running (exit 69, one record); R is marked and keeps running."""
        extra = ['--weight', 'light'] if lane == 'light' else []
        owner = start_owner()
        try:
            env = self.env(SLOT_LIGHT_MAX='1', CLAUDE_PID=str(owner.pid))
            d = self.job_dir('job')
            r = self.slot_run(extra + ['--label', 'orphan-run'], env, d)
            self.assertTrue(wait_for(lambda: os.path.exists(os.path.join(d, 'started'))))
            hs = self.holders(lane)
            self.assertEqual(len(hs), 1)
            self.assertIs(hs[0]['owner_gone'], False)
            self.assertEqual(hs[0]['owner_pid'], owner.pid)
            qd = self.job_dir('orphan')
            q = self.slot_run(extra + ['--label', 'orphan-queued'], env, cmd=['sh', '-c', 'touch "$1/ran"', 'sh', qd])
            self.assertTrue(wait_for(lambda: self.queued(lane, 'orphan-queued')), 'never queued')
            end_owner(owner)
            # the queued job leaves without running
            rc = q.wait(timeout=20)
            err = q.stderr.read().decode()
            self.assertEqual(rc, 69, err)
            self.assertIn('session', err)
            self.assertFalse(self.queued(lane, 'orphan-queued'))
            recs = self.log('orphan-queued')
            self.assertEqual(len(recs), 1, recs)
            rq = recs[0]
            self.assertEqual(rq['exit'], 69)
            self.assertIs(rq['owner_gone'], True)
            self.assertEqual(rq['orphan'], 'left_queue')
            self.assertEqual(rq['owner_pid'], owner.pid)
            self.assertIsNone(rq['started_at'])
            self.assertEqual(rq['lane'], lane)
            # the running job is marked and keeps running
            gone = wait_for(lambda: [h for h in self.holders(lane) if h.get('owner_gone')], timeout=10)
            self.assertTrue(gone, self.holders(lane))
            self.assertIsInstance(gone[0]['owner_gone_at'], (int, float))
            self.assertIsNone(r.poll())                                  # still running
            self.assertIn('session gone', self.status_text(verbose=False))
            self.assertIn('SESSION GONE', self.status_text(verbose=True))
            open(os.path.join(d, 'go'), 'w').close()
            rc = r.wait(timeout=20)
            self.assertEqual(rc, 0, r.stderr.read().decode())
            self.assertTrue(os.path.exists(os.path.join(d, 'done')))
            recs = self.log('orphan-run')
            self.assertEqual(len(recs), 1)
            rr = recs[0]
            self.assertEqual(rr['exit'], 0)
            self.assertIs(rr['owner_gone'], True)
            self.assertEqual(rr['orphan'], 'kept')
            self.assertIsInstance(rr['owner_gone_at'], (int, float))
            self.assertEqual(self.holders(lane), [])
            # the seat came free and the queued job never ran
            self.assertFalse(os.path.exists(os.path.join(qd, 'ran')))
            log_text = subprocess.run([sys.executable, SLOT, 'log'], env=self.env(), capture_output=True,
                                      text=True).stdout
            self.assertIn('session-gone=left_queue', log_text)
            self.assertIn('session-gone=kept', log_text)
        finally:
            end_owner(owner)

    def test_heavy_jobs_when_owner_gone(self):
        self.check_owner_gone('heavy')

    def test_light_jobs_when_owner_gone(self):
        self.check_owner_gone('light')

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

    # A session moved to the background ("Move to background and exit") lives on in a
    # `claude daemon run --spawned-by {..."pid": <session pid>}` process: follow it.

    def daemon(self, spawned):
        d = start_fake_daemon(self.base, spawned, scan=False)
        self.procs.append(d)
        self.live_daemons.append((d, 'claude daemon run --origin transient --spawned-by ' + spawned))
        self.write_scan()
        return d

    def end_daemon(self, d):
        end_owner(d)
        self.live_daemons = [x for x in self.live_daemons if x[0] is not d]
        self.write_scan()

    def test_jobs_follow_the_session_daemon(self):
        # No session file for the owner, so no project folder: the daemon rule decides. The owner's
        # running job R holds the seat; its queued job Q waits behind it.
        owner = start_owner()
        try:
            env = self.env(CLAUDE_PID=str(owner.pid))
            d = self.job_dir('job')
            r = self.slot_run(['--label', 'moved-run'], env, d)
            self.assertTrue(wait_for(lambda: os.path.exists(os.path.join(d, 'started'))))
            qd = self.job_dir('moved')
            qerr = os.path.join(self.base, 'moved-queued.err')
            q = self.slot_run(['--label', 'moved-queued'], env, cmd=['sh', '-c', 'touch "$1/ran"', 'sh', qd],
                              err_path=qerr)
            self.assertTrue(wait_for(lambda: self.queued('heavy', 'moved-queued')), 'never queued')
            dmn = self.daemon(spawned_by(owner.pid))
            end_owner(owner)
            moved = wait_for(lambda: [h for h in self.holders('heavy') if h.get('owner_moved_to')], timeout=10)
            self.assertTrue(moved, self.holders('heavy'))
            h = moved[0]
            self.assertEqual(h['owner_moved_to'], dmn.pid)
            self.assertEqual(h['owner_pid'], owner.pid)
            self.assertIs(h['owner_gone'], False)
            self.assertIsInstance(h['owner_moved_at'], (int, float))
            # the queued job follows the daemon too (it says so), and stays queued
            self.assertTrue(wait_for(lambda: 'following its daemon (pid %d)' % dmn.pid in self.text(qerr)),
                            self.text(qerr))
            self.assertIsNone(q.poll(), self.text(qerr))
            self.assertTrue(self.queued('heavy', 'moved-queued'))
            self.assertEqual(self.log('moved-queued'), [])
            self.assertIs(self.holders('heavy')[0]['owner_gone'], False)
            self.assertNotIn('session gone', self.status_text(verbose=False))
            self.assertIn('SESSION IN BACKGROUND', self.status_text(verbose=True))
            # the daemon ends too: now the session is gone
            self.end_daemon(dmn)
            rc = q.wait(timeout=20)
            err = self.text(qerr)
            self.assertEqual(rc, 69, err)
            self.assertIn('background', err)
            rq = self.log('moved-queued')[0]
            self.assertEqual(rq['orphan'], 'left_queue')
            self.assertEqual(rq['owner_pid'], owner.pid)
            self.assertEqual(rq['owner_moved_to'], dmn.pid)
            self.assertIsInstance(rq['owner_moved_at'], (int, float))
            gone = wait_for(lambda: [h for h in self.holders('heavy') if h.get('owner_gone')], timeout=10)
            self.assertTrue(gone, self.holders('heavy'))
            self.assertIsNone(r.poll())                                   # still running
            open(os.path.join(d, 'go'), 'w').close()
            self.assertEqual(r.wait(timeout=20), 0, r.stderr.read().decode())
            rr = self.log('moved-run')[0]
            self.assertEqual(rr['orphan'], 'kept')
            self.assertIs(rr['owner_gone'], True)
            self.assertEqual(rr['owner_moved_to'], dmn.pid)
            self.assertFalse(os.path.exists(os.path.join(qd, 'ran')))
            log_text = subprocess.run([sys.executable, SLOT, 'log'], env=self.env(), capture_output=True,
                                      text=True).stdout
            self.assertIn('session-moved=%d' % dmn.pid, log_text)
        finally:
            end_owner(owner)

    # Folder match: the owner session's project folder (cwd of its session file) is recorded; a
    # session moved to the background is the live `kind: "bg"` session file in the same folder.

    def test_jobs_follow_a_bg_session_in_the_same_folder(self):
        proj = self.job_dir('project-a')
        owner = start_owner()
        dummy = start_owner()
        self.procs.append(dummy)
        try:
            write_session(self.sessions, owner.pid, 'interactive', proj)
            env = self.env(CLAUDE_PID=str(owner.pid), SLOT_OWNER_GRACE='1')
            rdir = self.job_dir('run')
            r = self.slot_run(['--label', 'bg-run'], env, rdir)
            self.assertTrue(wait_for(lambda: os.path.exists(os.path.join(rdir, 'started'))))
            qdir = self.job_dir('queued')
            q = self.slot_run(['--label', 'bg-queued'], env, cmd=['sh', '-c', 'touch "$1/ran"', 'sh', qdir])
            self.assertTrue(wait_for(lambda: self.queued('heavy', 'bg-queued')), 'never queued')
            self.assertEqual(self.holders('heavy')[0]['owner_cwd'], proj)
            end_owner(owner)
            os.unlink(os.path.join(self.sessions, '%d.json' % owner.pid))    # deleted when it exits
            write_session(self.sessions, dummy.pid, 'bg', proj)
            moved = wait_for(lambda: [h for h in self.holders('heavy') if h.get('owner_moved_to')], timeout=10)
            self.assertTrue(moved, self.holders('heavy'))
            h = moved[0]
            self.assertEqual((h['owner_moved_to'], h['owner_kept_by'], h['owner_bg_matches']),
                             (dummy.pid, 'bg-session', 1))
            self.assertIsInstance(h['owner_kept_at'], (int, float))
            self.assertIs(h['owner_gone'], False)
            time.sleep(1.5)                                          # past the grace: still kept
            self.assertIsNone(q.poll())
            self.assertTrue(self.queued('heavy', 'bg-queued'))
            self.assertIs(self.holders('heavy')[0]['owner_gone'], False)
            self.assertIn('SESSION IN BACKGROUND', self.status_text(verbose=True))
            t0 = time.time()
            end_owner(dummy)
            rc = q.wait(timeout=20)
            err = q.stderr.read().decode()
            self.assertEqual(rc, 69, err)
            self.assertGreaterEqual(time.time() - t0, 0.7)           # only after the grace (1 s)
            rq = self.log('bg-queued')[0]
            self.assertEqual((rq['orphan'], rq['owner_moved_to'], rq['owner_kept_by'], rq['owner_cwd']),
                             ('left_queue', dummy.pid, 'bg-session', proj))
            self.assertIsInstance(rq['owner_kept_at'], (int, float))
            gone = wait_for(lambda: [h for h in self.holders('heavy') if h.get('owner_gone')], timeout=10)
            self.assertTrue(gone, self.holders('heavy'))
            self.assertIsNone(r.poll())                              # still running
            open(os.path.join(rdir, 'go'), 'w').close()
            self.assertEqual(r.wait(timeout=20), 0, r.stderr.read().decode())
            rr = self.log('bg-run')[0]
            self.assertEqual((rr['orphan'], rr['owner_moved_to'], rr['owner_kept_by'], rr['owner_bg_matches']),
                             ('kept', dummy.pid, 'bg-session', 1))
            self.assertFalse(os.path.exists(os.path.join(qdir, 'ran')))
            log_text = subprocess.run([sys.executable, SLOT, 'log'], env=self.env(), capture_output=True,
                                      text=True).stdout
            self.assertIn('kept-by=bg-session', log_text)
        finally:
            end_owner(owner)
            end_owner(dummy)

    def test_bg_session_of_another_folder_and_a_daemon_do_not_keep_the_job(self):
        bdir = self.job_dir('blocker')
        blocker = self.slot_run(['--label', 'blocker'], self.env(), bdir)
        self.assertTrue(wait_for(lambda: os.path.exists(os.path.join(bdir, 'started'))))
        proj, other = self.job_dir('project-a'), self.job_dir('project-b')
        owner = start_owner()
        dummy = start_owner()
        self.procs.append(dummy)
        try:
            write_session(self.sessions, owner.pid, 'interactive', proj)
            q = self.slot_run(['--label', 'other-folder'], self.env(CLAUDE_PID=str(owner.pid), SLOT_OWNER_GRACE='1'),
                              cmd=['true'])
            self.assertTrue(wait_for(lambda: self.queued('heavy', 'other-folder')), 'never queued')
            write_session(self.sessions, dummy.pid, 'bg', other)
            self.daemon(spawned_by(dummy.pid, other))        # the daemon rule alone counts this alive
            end_owner(owner)
            os.unlink(os.path.join(self.sessions, '%d.json' % owner.pid))
            self.assertEqual(q.wait(timeout=20), 69, q.stderr.read().decode())
            r = self.log('other-folder')[0]
            self.assertEqual((r['orphan'], r['owner_moved_to'], r['owner_kept_by']), ('left_queue', None, None))
            open(os.path.join(bdir, 'go'), 'w').close()
            self.assertEqual(blocker.wait(timeout=20), 0)
        finally:
            end_owner(owner)
            end_owner(dummy)

    def test_bad_bg_file_and_a_daemon_keep_the_job_and_say_so(self):
        bdir = self.job_dir('blocker')
        blocker = self.slot_run(['--label', 'blocker'], self.env(), bdir)
        self.assertTrue(wait_for(lambda: os.path.exists(os.path.join(bdir, 'started'))))
        proj = self.job_dir('project-a')
        owner = start_owner()
        try:
            write_session(self.sessions, owner.pid, 'interactive', proj)
            qerr = os.path.join(self.base, 'fallback.err')
            q = self.slot_run(['--label', 'fallback'], self.env(CLAUDE_PID=str(owner.pid)), cmd=['true'],
                              err_path=qerr)
            self.assertTrue(wait_for(lambda: self.queued('heavy', 'fallback')), 'never queued')
            with open(os.path.join(self.sessions, '4242.json'), 'w') as f:
                f.write('{"kind": "bg", "cwd": ')                  # cannot be read: doubt
            dmn = self.daemon(spawned_by(4242, '/work/elsewhere'))
            end_owner(owner)
            # a queued job kept by the daemon rule says so once (stderr), after its next session check
            self.assertTrue(wait_for(lambda: 'kept while a claude daemon runs' in self.text(qerr), timeout=10),
                            self.text(qerr))
            self.assertEqual(self.text(qerr).count('kept while a claude daemon runs'), 1)
            self.assertIsNone(q.poll())                             # kept by the daemon rule
            self.assertTrue(self.queued('heavy', 'fallback'))
            self.end_daemon(dmn)
            self.assertEqual(q.wait(timeout=20), 69, self.text(qerr))
            r = self.log('fallback')[0]
            self.assertEqual((r['orphan'], r['owner_kept_by'], r['owner_moved_to']),
                             ('left_queue', 'daemon-fallback', None))
            self.assertIsInstance(r['owner_kept_at'], (int, float))
            open(os.path.join(bdir, 'go'), 'w').close()
            self.assertEqual(blocker.wait(timeout=20), 0)
        finally:
            end_owner(owner)


from unittest import mock  # noqa: E402


class WatchFollowsBgSessionUnit(SessionsFolder, unittest.TestCase):
    """WatchFollowsBgSession tests on a test clock instead of real waits."""

    def test_a_bg_file_written_after_a_second_is_found(self):
        """Replaces WatchFollowsBgSession.test_a_bg_file_written_after_a_second_is_found (which
        slept 1 s): the owner is missing, inside its grace; a bg session file written a second later
        (on the watch's clock) is still found and followed."""
        clock = [0.0]

        class Clock(object):
            def __getattr__(self, name):
                return getattr(time, name)

            def monotonic(self):
                return time.monotonic() + clock[0]
        with mock.patch.object(m, 'time', Clock()):
            owner, w = self.watch(grace=5.0)
            self.lose(owner)
            self.assertFalse(w.check(force=True))
            clock[0] += 1.0
            bg = self.live()
            write_session(self.dir, bg.pid, 'bg', self.proj)
            self.assertFalse(w.check(force=True))
            self.assertEqual(w.moved_to, bg.pid)


for _n in ('setUp', 'tearDown', 'watch', 'lose'):
    setattr(WatchFollowsBgSessionUnit, _n, WatchFollowsBgSession.__dict__[_n])


if __name__ == '__main__':
    unittest.main()

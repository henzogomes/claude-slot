"""In-process harness for the queue decisions (shared by the *Unit test classes).

The end-to-end suites start real `slot run` wrappers and wait for them to poll the queue. The decisions
they check (queue order, who takes a seat, why the head waits, what `slot status` shows) are plain
functions of bin/slot that read the state folder: read_queue, heavy_decision, light_decision,
build_status. This harness writes that state folder the way real wrappers do and calls the functions
in this process, so a decision takes milliseconds instead of seconds of queue polls.

- A waiting job is a ticket file holding the fields `slot run` writes (cmd_run's make_ticket call),
  flocked by this process like a wrapper holds its ticket. Its file name (the queue order) comes from
  its queue time, as a real ticket's does.
- A running job is a seat lock flocked by this process on its own open file (flock locks of two open
  files conflict even in one process) plus a holder record with the fields `slot run` writes
  (new_holder plus the fields set when the command starts).
- Holders carry this process's parent pid and tickets this process's pid: heavy_decision and
  light_decision drop the tickets of a pid that holds a seat (a wrapper's own ticket).
- The clock: read_queue reads time.time() itself, so a job that waited is a ticket whose queued_at
  (and queued_mono) lie in the past. `asleep` makes part of that wait time the machine slept: the wall
  clock moved, the monotonic clock did not (awake_since).

test_slot_v2_light2.TestInProcessFormat checks that these fields are the ones a real wrapper writes.

These tests are tied to bin/slot's internals by name: renaming read_queue, heavy_decision,
light_decision, build_status, make_ticket or new_holder, or changing their arguments, breaks them
even when slot still behaves correctly. Update them in the same change (see the README's
"Running the tests").
"""
import contextlib
import fcntl
import importlib.machinery
import importlib.util
import io
import json
import os
import shutil
import signal
import tempfile
import time
import unittest
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
SLOT = os.environ.get('SLOT_BIN') or os.path.join(os.path.dirname(HERE), 'bin', 'slot')

DROP = object()      # ticket(..., field=DROP) / seat(..., field=DROP): leave the field out

_MODULE = []


def slot_module():
    """bin/slot loaded as a module, once per process (tests never patch it without restoring)."""
    if not _MODULE:
        # A name of its own: this helper is the module `slot_inproc`.
        loader = importlib.machinery.SourceFileLoader('slot_bin_inproc', SLOT)
        spec = importlib.util.spec_from_loader('slot_bin_inproc', loader)
        mod = importlib.util.module_from_spec(spec)
        loader.exec_module(mod)
        _MODULE.append(mod)
    return _MODULE[0]


def ticket_fields(m, label, lane, queued_at, queued_mono, cwd, **kw):
    """A ticket's fields, as cmd_run passes them to make_ticket (same keys, same defaults for a
    plain `slot run --label LABEL [--weight LANE] -- CMD` outside a Claude Code session)."""
    t = {'label': label, 'class': 'gate', 'cwd': cwd, 'pid': os.getpid(),
         'queued_at': queued_at, 'est': None, 'weight': lane, 'urgent': False,
         'uses': 'containers', 'uses_src': 'default', 'v': m.SLOT_VERSION, 'pred_s': None,
         'weight_src': 'caller', 'queued_mono': queued_mono, 'locks': None,
         'owner_pid': None, 'owner_start': None, 'owner_cwd': None}
    if queued_mono is DROP:
        del t['queued_mono']
    return _apply(t, kw)


def holder_fields(m, label, lane, seat_n, started_at, started_mono, cwd, **kw):
    """A running job's holder record, as cmd_run writes it: new_holder() (owner fields included),
    then started_at / started_mono / preflight once the command starts."""
    h = {'token': 'tok-%s-%s-%d' % (label, lane, seat_n), 'pid': os.getppid(), 'label': label,
         'class': 'gate', 'cwd': cwd, 'cmd': 'sh -c job', 'started_at': started_at,
         'preflight': False, 'queued_at': started_at, 'weight': lane, 'urgent': False,
         'lane': lane, 'uses': 'containers', 'uses_src': 'default', 'seat': seat_n,
         'v': m.SLOT_VERSION, 'owner_start': None, 'locks': None,
         'owner_pid': None, 'owner_cwd': None, 'owner_moved_to': None, 'owner_moved_at': None,
         'owner_kept_by': None, 'owner_kept_at': None, 'owner_bg_matches': None,
         'started_mono': started_mono}
    return _apply(h, kw)


def v1_holder_fields(started_at):
    """The holder record a v1 wrapper wrote (no weight, lane, uses, seat or v)."""
    return {'token': 'oldtoken', 'pid': os.getppid(), 'label': 'old-holder', 'class': 'gate',
            'cwd': '/', 'cmd': 'old cmd', 'started_at': started_at, 'preflight': False}


def v1_ticket_fields(queued_at):
    """The ticket a v1 wrapper wrote (no weight, urgent, uses, v or queued_mono)."""
    return {'label': 'old-ticket', 'class': 'gate', 'cwd': '/', 'pid': os.getpid(),
            'queued_at': queued_at, 'est': None}


def read_json(path):
    try:
        with open(path) as f:
            return json.load(f)
    except (OSError, ValueError):
        return None


def _apply(d, kw):
    for k, v in kw.items():
        if v is DROP:
            d.pop(k, None)
        else:
            d[k] = v
    return d


class InProcess(unittest.TestCase):
    """A fresh state folder and environment per test; tickets and seats held by this process."""

    # The environment the end-to-end suites give their wrappers: the 2026-12-10 defaults off (no
    # shortest-first, the load checks on, no automatic light lane), no foreign check, no gate.
    ENV = dict(SLOT_SKIP_FOREIGN_CHECK='1', SLOT_LOAD_MAX_SECONDS='0', SLOT_HEAVY_LOAD_CHECK='1',
               SLOT_LIGHT_LOAD_CHECK='1', SLOT_SJF='0', SLOT_AUTO_LIGHT='0', SLOT_METER='0',
               SLOT_KEEP_AWAKE='0')

    def setUp(self):
        self.m = slot_module()
        self.tmp = tempfile.mkdtemp(prefix='slotunit-')
        self.state = os.path.join(self.tmp, 'state')
        self._env = dict(os.environ)
        self._cwd = os.getcwd()
        self._signals = dict((s, signal.getsignal(s)) for s in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP))
        for k in list(os.environ):
            if k.startswith('SLOT_') or k in ('CLAUDE_PID', 'CLAUDE_CODE_SESSION_ID'):
                del os.environ[k]
        os.environ.update(self.ENV)
        os.environ.update(SLOT_STATE_DIR=self.state, SLOT_RULES=os.path.join(self.tmp, 'no-rules.json'))
        self.st = self.m.State()
        self.st.ensure()
        self.fds = []
        self.seat_fds = {}
        self.ticket_fds = {}
        self.n = 0
        self.addCleanup(self._cleanup)

    def _cleanup(self):
        for fd in self.fds:
            try:
                os.close(fd)
            except OSError:
                pass
        os.environ.clear()
        os.environ.update(self._env)
        os.chdir(self._cwd)
        for s, h in self._signals.items():
            signal.signal(s, h)
        shutil.rmtree(self.tmp, ignore_errors=True)

    def env(self, **kv):
        """Set (or, with None, remove) environment variables for the rest of the test."""
        for k, v in kv.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = str(v)

    def write_state(self, name, text):
        with open(os.path.join(self.state, name), 'w') as f:
            f.write(text)

    # -- jobs ---------------------------------------------------------------------------------
    def ticket(self, label, lane='heavy', age=0.0, asleep=0.0, mono=True, **kw):
        """A waiting job: its ticket, queued `age` seconds ago (`asleep` of them while the machine
        slept). mono=False: a ticket without queued_mono (written before it existed)."""
        now, now_mono = time.time(), time.monotonic()
        queued_at = now - age
        meta = ticket_fields(self.m, label, lane, queued_at,
                             (now_mono - (age - asleep)) if mono else DROP, self.tmp, **kw)
        return self.raw_ticket(meta, lane, queued_at)

    def raw_ticket(self, meta, lane='heavy', queued_at=None):
        """Any ticket dict (a hand-written or old-format one), flocked by this process. Its queue
        position comes from its queue time, like a real ticket's file name."""
        self.n += 1
        qa = queued_at if queued_at is not None else meta.get('queued_at') or time.time()
        path, fd = self.m.make_ticket(self.st.lane(lane), meta, seq_ns=int(qa * 1e9) + self.n)
        self.fds.append(fd)
        self.ticket_fds[path] = fd
        return path

    def drop_ticket(self, path):
        """The wrapper that holds this ticket lets go of it (it starts, or it is gone): read_queue
        then treats the ticket as dead."""
        fd = self.ticket_fds.pop(path)
        self.fds.remove(fd)
        os.close(fd)

    def start(self, path, label, lane='heavy', n=1, **kw):
        """The job of the ticket at `path` starts in seat n: its ticket goes, its holder record and
        seat lock appear."""
        self.drop_ticket(path)
        return self.seat(label, lane=lane, n=n, **kw)

    def seat(self, label, lane='heavy', n=1, age=1.0, **kw):
        """A running job: the seat lock held by this process and its holder record."""
        h = holder_fields(self.m, label, lane, n, time.time() - age, time.monotonic() - age,
                          self.tmp, **kw)
        return self.raw_seat(h, lane, n)

    def raw_seat(self, holder, lane='heavy', n=1):
        s = self.st.lane(lane).seats[n - 1]
        fd = os.open(s.lockpath, os.O_RDWR | os.O_CREAT, 0o600)
        fcntl.flock(fd, fcntl.LOCK_EX)
        self.fds.append(fd)
        self.seat_fds[(lane, n)] = fd
        self.m.atomic_write_json(s.holderpath, holder)
        return holder

    def everyone_gone(self):
        """Every wrapper of this test is gone: all its tickets and seat locks are let go."""
        for fd in self.fds:
            os.close(fd)
        self.fds = []
        self.seat_fds = {}
        self.ticket_fds = {}

    def end_seat(self, lane='heavy', n=1):
        """The running job ends: its wrapper drops the seat lock and its holder record."""
        fd = self.seat_fds.pop((lane, n))
        self.fds.remove(fd)
        os.close(fd)
        os.unlink(self.st.lane(lane).seats[n - 1].holderpath)

    # -- decisions ----------------------------------------------------------------------------
    def queue(self, lane='heavy'):
        return self.m.read_queue(self.st.lane(lane))

    def order(self, lane='heavy'):
        return [t['label'] for t in self.queue(lane)]

    def heavy(self):
        return self.m.heavy_decision(self.st, self.queue('heavy'), time.time())

    def light(self, lane='light'):
        return self.m.light_decision(self.st, self.queue(lane), lane=self.st.lane(lane))

    def status(self):
        """`slot status --json` for this state. Session tags are left out: the seats here belong to
        this process's parent, whose environment is whatever started the tests."""
        with self.quiet(), mock.patch.object(self.m, 'session_names_for', lambda pids: {}):
            return self.m.build_status(self.st)

    def status_text(self, verbose=False):
        """What `slot status` prints for this state (the readable table; verbose: the long form)."""
        out = io.StringIO()
        self.env(SLOT_STATUS_VERBOSE='1' if verbose else '0')
        with contextlib.redirect_stdout(out), self.quiet(), \
                mock.patch.object(self.m, 'session_names_for', lambda pids: {}):
            self.assertEqual(self.m.main(['status']), 0)
        return out.getvalue()

    @contextlib.contextmanager
    def quiet(self):
        """Collect what bin/slot says on stderr (self.said) instead of printing it."""
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            try:
                yield err
            finally:
                self.said = err.getvalue()

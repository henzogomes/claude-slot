"""Tests for slot v2 (slot.v2 until installed, then slot).

slot-light2 copy (2026-11-19, v4 "1 heavy + 2 light"): Part 2 runs with SLOT_LIGHT_MAX=1 by
default (the v4 kill switch = the v2/v3 single light seat), override with V2_LIGHT_MAX=2. Three
assertions changed, each marked `v4:` (a gated light ticket now holds no seat; the light lane's
status keys are additive).
Run: cd plugins/slot/tests && python3 -m unittest -v test_slot_v2_light2
Point at another binary with SLOT_BIN=/path/to/slot.

Part 1 = the 18 v1 cases, copied verbatim from test_slot.py (one assertion in test_10 widened: the
status --json key set gains `lanes`). Part 2 (TestSlotV2) = the two-lane features.

stdlib unittest only. Every test uses a fresh temp SLOT_STATE_DIR and
SLOT_SKIP_FOREIGN_CHECK=1 SLOT_LOAD_MAX_SECONDS=0. Processes are only ever signalled by the exact
PID / PGID the test captured; nothing here kills by name or pattern.
"""
import hashlib
import importlib.machinery
import importlib.util
import json
import os
import re
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import time
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
SLOT = os.environ.get('SLOT_BIN') or os.path.join(os.path.dirname(HERE), 'bin', 'slot')   # the repo's bin/slot
SLOT_V1 = os.path.join(HERE, 'fixtures', 'slot_v1')     # frozen copy of the v1 script

# sh job: appends "S <id> <ts>" / "E <id> <ts>" to a shared events file; optional pidfile ($$ is
# the job's own PID, which is also its PGID because slot starts it in a new session).
JOB_SCRIPT = (
    'ts() { perl -MTime::HiRes=time -e "printf q(%.3f), time"; }; '
    '[ -z "$4" ] || echo $$ > "$4"; '
    'echo "S $1 $(ts)" >> "$2"; sleep "$3"; echo "E $1 $(ts)" >> "$2"'
)


def load_slot_module():
    loader = importlib.machinery.SourceFileLoader('slot_under_test', SLOT)
    spec = importlib.util.spec_from_loader('slot_under_test', loader)
    mod = importlib.util.module_from_spec(spec)
    loader.exec_module(mod)
    return mod



def group_running(pgid):
    """True while any process of the group is still running.

    A killed process that nobody has reaped stays a zombie, and killpg(pgid, 0) still finds it.
    That happens when its parent died and the system's first process does not reap orphans
    (a container whose PID 1 is `tail -f /dev/null`, as in GitHub's container jobs). On Linux,
    look at /proc and ignore zombies; elsewhere fall back to killpg.
    """
    if os.path.isdir('/proc/self'):
        for name in os.listdir('/proc'):
            if not name.isdigit():
                continue
            try:
                with open('/proc/%s/stat' % name) as f:
                    fields = f.read().rsplit(')', 1)[1].split()
            except (OSError, IndexError):
                continue
            if int(fields[2]) == pgid and fields[0] not in ('Z', 'X'):
                return True
        return False
    try:
        os.killpg(pgid, 0)
    except ProcessLookupError:
        return False
    return True

class SlotTestCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix='slottest-')
        self.state = os.path.join(self.tmp, 'state')
        self.events = os.path.join(self.tmp, 'events')
        self.procs = []
        self.pidfiles = []
        self.addCleanup(self._cleanup)

    # -- plumbing ---------------------------------------------------------------------------
    def env(self, **extra):
        e = dict(os.environ)
        for k in ('SLOT_HELD', 'SLOT_BATCH_MAX_WAIT', 'SLOT_OVERDUE_SECONDS'):
            e.pop(k, None)
        e.update(SLOT_STATE_DIR=self.state, SLOT_SKIP_FOREIGN_CHECK='1', SLOT_LOAD_MAX_SECONDS='0')
        # the 2026-12-10 defaults (no load checks, shortest-job-first, automatic light lane) are
        # off here: these suites test the earlier queue semantics
        e.update(SLOT_HEAVY_LOAD_CHECK='1', SLOT_LIGHT_LOAD_CHECK='1', SLOT_SJF='0', SLOT_AUTO_LIGHT='0')
        e.update(extra)
        return e

    def slot(self, *args, **kw):
        env = kw.pop('env', None) or self.env()
        stdin = kw.pop('stdin', subprocess.DEVNULL)
        p = subprocess.Popen([SLOT] + [str(a) for a in args], env=env, stdin=stdin,
                             stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                             universal_newlines=True, **kw)
        self.procs.append(p)
        return p

    def job(self, ident, dur, pidfile=None):
        if pidfile:
            self.pidfiles.append(pidfile)
        return ['sh', '-c', JOB_SCRIPT, 'job', str(ident), self.events, str(dur), pidfile or '']

    def run_job(self, ident, dur, label=None, opts=(), env=None, pidfile=None):
        args = ['run', '--label', label or ('job%s' % ident)] + list(opts) + ['--'] + \
            self.job(ident, dur, pidfile)
        return self.slot(*args, env=env)

    def read_events(self):
        try:
            with open(self.events) as f:
                return [l.split() for l in f.read().splitlines() if l.strip()]
        except OSError:
            return []

    def read_log(self):
        with open(os.path.join(self.state, 'log.jsonl')) as f:
            return [json.loads(l) for l in f.read().splitlines()]

    def assert_serial(self, expected_jobs):
        ev = self.read_events()
        self.assertEqual(len(ev), 2 * expected_jobs, ev)
        for i in range(0, len(ev), 2):
            self.assertEqual(ev[i][0], 'S', ev)
            self.assertEqual(ev[i + 1][0], 'E', ev)
            self.assertEqual(ev[i][1], ev[i + 1][1], 'jobs overlapped: %s' % ev)
        return [ev[i][1] for i in range(0, len(ev), 2)]

    def wait_for_file(self, path, timeout=15):
        end = time.time() + timeout
        while time.time() < end:
            if os.path.exists(path) and os.path.getsize(path) > 0:
                return
            time.sleep(0.05)
        self.fail('timed out waiting for %s' % path)

    def wait_queue(self, n, timeout=30):
        """Wait until exactly n live tickets are queued (robust against slow process start)."""
        end = time.time() + timeout
        while time.time() < end:
            if len(self.queue_files()) == n:
                return
            time.sleep(0.05)
        self.fail('queue never reached %d tickets (has %d)' % (n, len(self.queue_files())))

    def finish(self, p, timeout=60):
        out, err = p.communicate(timeout=timeout)
        return p.returncode, out, err

    def queue_files(self):
        q = os.path.join(self.state, 'queue')
        return [n for n in os.listdir(q) if n.endswith('.json')] if os.path.isdir(q) else []

    def _cleanup(self):
        # 1) wrappers still alive: exact PID. 2) orphaned job groups: exact PGID from pidfiles.
        for p in self.procs:
            if p.poll() is None:
                try:
                    os.kill(p.pid, signal.SIGTERM)
                except OSError:
                    pass
        for p in self.procs:
            try:
                p.wait(timeout=8)
            except subprocess.TimeoutExpired:
                try:
                    os.kill(p.pid, signal.SIGKILL)
                except OSError:
                    pass
                p.wait()
            for f in (p.stdout, p.stderr):
                try:
                    f.close()
                except Exception:
                    pass
        for pf in self.pidfiles:
            try:
                with open(pf) as f:
                    pgid = int(f.read().strip())
            except (OSError, ValueError):
                continue
            try:
                os.killpg(pgid, signal.SIGKILL)
            except OSError:
                pass
        try:
            os.chmod(self.tmp, 0o700)
            for root, dirs, _ in os.walk(self.tmp):
                for d in dirs:
                    os.chmod(os.path.join(root, d), 0o700)
        except OSError:
            pass
        shutil.rmtree(self.tmp, ignore_errors=True)


class TestSlot(SlotTestCase):

    # (1)
    def test_01_mutual_exclusion_8_concurrent(self):
        ps = [self.run_job(i, 0.3) for i in range(8)]
        for p in ps:
            rc, _, err = self.finish(p)
            self.assertEqual(rc, 0, err)
        order = self.assert_serial(8)
        self.assertEqual(sorted(order), [str(i) for i in range(8)])

    # (2)
    def test_02_fifo_order(self):
        ps = [self.run_job(0, 8.0)]
        self.wait_for_file(self.events)
        for i in range(1, 6):
            ps.append(self.run_job(i, 0.2))
            self.wait_queue(i)          # ticket i exists before the next one is submitted
            time.sleep(0.2)
        for p in ps:
            self.assertEqual(self.finish(p)[0], 0)
        self.assertEqual(self.assert_serial(6), ['0', '1', '2', '3', '4', '5'])

    # (3)
    def test_03_exit_code_passthrough(self):
        for script, want in (('exit 0', 0), ('exit 3', 3), ('kill -KILL $$', 128 + signal.SIGKILL),
                             ('kill -TERM $$', 128 + signal.SIGTERM)):
            rc, _, err = self.finish(self.slot('run', '--', 'sh', '-c', script))
            self.assertEqual(rc, want, '%s -> %s (%s)' % (script, rc, err))

    def test_03b_stdio_is_inherited_not_captured(self):
        p = self.slot('run', '--', 'sh', '-c', 'cat; echo err-line >&2', stdin=subprocess.PIPE)
        out, err = p.communicate('hello-stdin\n', timeout=30)
        self.assertEqual(p.returncode, 0)
        self.assertEqual(out, 'hello-stdin\n')
        self.assertIn('err-line', err)
        self.assertRegex(err, r"slot: running '.*' \(waited \d+s\)")

    # (4)
    def test_04_crash_of_holder_wrapper_releases(self):
        pidfile = os.path.join(self.tmp, 'a.pid')
        a = self.run_job('A', 60, pidfile=pidfile)
        self.wait_for_file(pidfile)
        b = self.run_job('B', 0.1)
        self.wait_queue(1)
        time.sleep(0.5)
        self.assertIsNone(b.poll())
        t0 = time.time()
        os.kill(a.pid, signal.SIGKILL)       # exact PID of the holder wrapper
        a.wait()
        rc, _, err = self.finish(b, timeout=30)
        took = time.time() - t0
        self.assertEqual(rc, 0, err)
        self.assertLess(took, 6.0, 'next waiter took %.1fs after the holder crashed' % took)
        self.assertIn(['S', 'B'], [e[:2] for e in self.read_events()])

    # (5)
    def _dead_waiter(self, reap):
        a = self.run_job('A', 4.0, label='holder')
        self.wait_for_file(self.events)
        b = self.run_job('B', 0.1, label='doomed')
        self.wait_queue(1)
        c = self.run_job('C', 0.1, label='survivor')
        self.wait_queue(2)
        os.kill(b.pid, signal.SIGKILL)       # exact PID of the queued waiter
        if reap:
            b.wait()
        t0 = time.time()
        self.assertEqual(self.finish(a)[0], 0)
        rc, _, err = self.finish(c, timeout=30)
        self.assertEqual(rc, 0, err)
        self.assertLess(time.time() - t0, 15.0)
        self.assertEqual(self.assert_serial(2), ['A', 'C'])   # B never ran
        self.assertEqual(self.queue_files(), [])

    def test_05_dead_waiter_is_pruned(self):
        self._dead_waiter(reap=True)

    def test_05b_dead_waiter_that_is_still_a_zombie_is_pruned(self):
        self._dead_waiter(reap=False)

    # (6)
    def _batch_scenario(self, env):
        h = self.run_job('H', 5.0, label='holder', env=env)
        self.wait_for_file(self.events)
        b = self.run_job('B', 0.2, label='batchy', opts=['--class', 'batch'], env=env)
        self.wait_queue(1)
        time.sleep(0.4)
        g = self.run_job('G', 0.2, label='gatey', env=env)
        self.wait_queue(2)
        for p in (h, b, g):
            rc, _, err = self.finish(p)
            self.assertEqual(rc, 0, err)
        return self.assert_serial(3)

    def test_06a_batch_yields_to_later_gate(self):
        self.assertEqual(self._batch_scenario(self.env()), ['H', 'G', 'B'])

    def test_06b_batch_is_promoted_by_aging(self):
        order = self._batch_scenario(self.env(SLOT_BATCH_MAX_WAIT='2'))
        self.assertEqual(order, ['H', 'B', 'G'])   # B kept its original (earlier) queue time

    # (7)
    def test_07a_reentrant_nested_call_does_not_deadlock_and_is_not_logged(self):
        marker = os.path.join(self.tmp, 'nested')
        p = self.slot('run', '--label', 'outer', '--', 'sh', '-c',
                      '"$0" run --label inner -- sh -c "echo nested-ran > $1"; echo outer-done',
                      SLOT, marker)
        rc, out, err = self.finish(p, timeout=20)
        self.assertEqual(rc, 0, err)
        self.assertIn('outer-done', out)
        self.assertTrue(os.path.exists(marker))
        recs = self.read_log()
        self.assertEqual([r['label'] for r in recs], ['outer'])

    def test_07b_bogus_slot_held_is_ignored(self):
        h = self.run_job('H', 2.0, label='holder')
        self.wait_for_file(self.events)
        digest = hashlib.sha256(os.path.realpath(self.state).encode()).hexdigest()[:12]
        bogus = [self.run_job('X', 0.2, label='bogus1', env=self.env(SLOT_HELD='nonsense')),
                 self.run_job('Y', 0.2, label='bogus2',
                              env=self.env(SLOT_HELD='%s:deadbeefdeadbeef' % digest))]
        for p in [h] + bogus:
            self.assertEqual(self.finish(p)[0], 0)
        self.assertEqual(self.assert_serial(3)[0], 'H')        # they queued behind the holder
        recs = self.read_log()
        self.assertEqual(len(recs), 3)                          # and were logged as real jobs

    # (8)
    def test_08_max_wait_expiry_exits_124_without_running(self):
        h = self.run_job('H', 8.0, label='holder')
        self.wait_for_file(self.events)
        marker = os.path.join(self.tmp, 'must-not-exist')
        t0 = time.time()
        p = self.slot('run', '--max-wait', '1', '--', 'sh', '-c', 'echo ran > "$0"', marker)
        rc, _, err = self.finish(p)
        self.assertEqual(rc, 124, err)
        self.assertLess(time.time() - t0, 6.0)
        self.assertFalse(os.path.exists(marker))
        self.assertEqual(len(self.queue_files()), 0)           # it left the queue
        self.assertEqual(self.finish(h)[0], 0)

    # (9)
    def test_09_sigterm_terminates_child_group_and_exits_143(self):
        pidfile = os.path.join(self.tmp, 'job.pid')
        p = self.run_job('T', 60, pidfile=pidfile)
        self.wait_for_file(pidfile)
        with open(pidfile) as f:
            pgid = int(f.read().strip())
        os.killpg(pgid, 0)                                     # group is alive (probe only)
        t0 = time.time()
        os.kill(p.pid, signal.SIGTERM)
        rc, _, err = self.finish(p, timeout=20)
        self.assertEqual(rc, 143, err)
        self.assertLess(time.time() - t0, 8)
        end = time.time() + 5
        while time.time() < end:
            if not group_running(pgid):
                break
            time.sleep(0.1)
        else:
            self.fail('child process group %d survived SIGTERM to the wrapper' % pgid)
        self.assertFalse(os.path.exists(os.path.join(self.state, 'holder.json')))
        self.assertEqual(self.finish(self.slot('run', '--', 'true'))[0], 0)   # lock was released

    # (10)
    def test_10_status_json_shape_and_log(self):
        h = self.run_job('H', 10.0, label='the-holder', opts=['--est', '120'])
        self.wait_for_file(self.events)
        w = self.run_job('W', 0.2, label='the-waiter', opts=['--est', '60', '--class', 'batch'])
        self.wait_queue(1)
        rc, out, err = self.finish(self.slot('status', '--json'))
        self.assertEqual(rc, 0, err)
        data = json.loads(out)
        self.assertEqual(set(data), {'holder', 'queue', 'overdue', 'state_dir', 'lanes'})   # v2: +lanes
        self.assertEqual(data['state_dir'], os.path.abspath(self.state))
        self.assertFalse(data['overdue'])
        hd = data['holder']
        for k in ('label', 'class', 'pid', 'cwd', 'cmd', 'age_s', 'started_at', 'token'):
            self.assertIn(k, hd)
        self.assertEqual((hd['label'], hd['class'], hd['pid']), ('the-holder', 'gate', h.pid))
        self.assertEqual(len(data['queue']), 1)
        q = data['queue'][0]
        for k in ('position', 'class', 'label', 'waited_s', 'cwd', 'est', 'pid'):
            self.assertIn(k, q)
        self.assertEqual((q['position'], q['label'], q['class'], q['est']), (1, 'the-waiter', 'batch', 60))
        rc, out, _ = self.finish(self.slot('status'))
        self.assertIn("holder: 'the-holder'", out)
        self.assertIn("'the-waiter'", out)
        self.assertNotIn('OVERDUE', out)
        rc, out, _ = self.finish(self.slot('status', env=self.env(SLOT_OVERDUE_SECONDS='0')))
        self.assertIn('OVERDUE', out)
        rc, out, _ = self.finish(self.slot('status', '--json', env=self.env(SLOT_OVERDUE_SECONDS='0')))
        self.assertTrue(json.loads(out)['overdue'])
        for p in (h, w):
            self.assertEqual(self.finish(p)[0], 0)
        rc, out, _ = self.finish(self.slot('status', '--json'))
        idle = json.loads(out)
        self.assertEqual((idle['holder'], idle['queue']), (None, []))
        rc, out, _ = self.finish(self.slot('log', '--tail', '1'))
        self.assertEqual(len(out.strip().splitlines()), 1)
        self.assertIn('the-waiter', out)
        rc, out, _ = self.finish(self.slot('log'))
        self.assertEqual(len(out.strip().splitlines()), 2)
        raw = self.read_log()
        self.assertEqual([r['label'] for r in raw], ['the-holder', 'the-waiter'])
        for k in ('ts', 'label', 'class', 'cwd', 'pid', 'queued_at', 'started_at', 'ended_at',
                  'wait_s', 'run_s', 'exit', 'cmd'):
            self.assertIn(k, raw[0])
        self.assertGreater(raw[1]['wait_s'], 1.0)

    # (11)
    @unittest.skipIf(os.geteuid() == 0, 'root ignores directory permissions')
    def test_11_unwritable_state_dir_fails_closed(self):
        ro = os.path.join(self.tmp, 'ro')
        os.mkdir(ro)
        os.chmod(ro, stat.S_IRUSR | stat.S_IXUSR)
        marker = os.path.join(self.tmp, 'must-not-exist')
        p = self.slot('run', '--', 'sh', '-c', 'echo ran > "$0"', marker,
                      env=self.env(SLOT_STATE_DIR=os.path.join(ro, 'sub')))
        rc, _, err = self.finish(p)
        self.assertEqual(rc, 70, err)
        self.assertFalse(os.path.exists(marker))
        self.assertIn('NOT run', err)

    # extras
    def test_12_foreign_process_detection_rules(self):
        mod = load_slot_module()
        self.assertIn('[m]ypy', mod.HEAVY_PATTERN)
        me = 1000
        rows = [
            (1, 0, '10:00', '/sbin/launchd'),
            (900, 1, '10:00', 'zsh -c git push origin x'),                       # ancestor: skipped
            (1000, 900, '09:00', 'python3 /home/x/.claude/bin/slot run -- vitest'),  # me
            (1001, 1000, '01:00', 'sh -c vitest run'),                           # my descendant
            (2000, 1, '05:00', 'node /x/node_modules/.bin/vitest run'),          # foreign
            (2001, 1, '05:00', '/usr/bin/python3 -m mypy src'),                  # foreign (mypy)
            (2002, 1, '05:00', 'python3 /home/x/.claude/bin/slot run -- pytest -q'),  # wrapper
            (2003, 1, '05:00', 'zsh -c source /home/x/.claude/shell-snapshots/s.sh && pytest'),
            (2004, 1, '05:00', 'sh /home/x/.claude/bin/wait-idle.sh pytest'),
            (2005, 1, '05:00', 'vim notes.txt'),                                  # unrelated
            (2006, 1, '05:00', 'python -m pytest -q'),                            # foreign
            (2007, 1, '05:00', 'dotnet test X.csproj'),                           # foreign
        ]
        found = sorted(f[0] for f in mod.find_foreign(rows, me))
        self.assertEqual(found, [2000, 2001, 2006, 2007])

    def test_13_batch_class_and_label_defaults(self):
        rc, _, err = self.finish(self.slot('run', '--class', 'batch', '--', 'sh', '-c', 'exit 0'))
        self.assertEqual(rc, 0, err)
        rec = self.read_log()[-1]
        self.assertEqual(rec['class'], 'batch')
        self.assertEqual(rec['label'], '%s sh -c exit 0' % os.path.basename(os.getcwd()))

    def test_14_waiting_lines_on_stderr(self):
        h = self.run_job('H', 3.0, label='holdlabel')
        self.wait_for_file(self.events)
        w = self.run_job('W', 0.1, label='waitlabel')
        rc, _, err = self.finish(w)
        self.assertEqual(rc, 0, err)
        self.assertRegex(err, r"slot: queued #1 \(0 ahead\) behind 'holdlabel' running \d+s")
        self.assertRegex(err, r"slot: running 'waitlabel' \(waited \d+s\)")
        self.assertEqual(self.finish(h)[0], 0)


# ============================================================================================
# Part 2: slot v2 (two lanes, light gate, --urgent, overrun)
# ============================================================================================

# Like JOB_SCRIPT, but the job ends only when a flag file appears (state-based, not sleep-based).
FLAG_JOB_SCRIPT = (
    'ts() { perl -MTime::HiRes=time -e "printf q(%.3f), time"; }; '
    '[ -z "$4" ] || echo $$ > "$4"; '
    'echo "S $1 $(ts)" >> "$2"; while [ ! -e "$3" ]; do sleep 0.1; done; echo "E $1 $(ts)" >> "$2"'
)

# Stand-in for a v1 wrapper: hand-written v1-format files (no weight / urgent fields).
FAKE_V1 = r'''
import fcntl, json, os, sys, time
state, mode = sys.argv[1], sys.argv[2]
os.makedirs(os.path.join(state, 'queue'), exist_ok=True)
now = time.time()
if mode == 'holder':
    fd = os.open(os.path.join(state, 'holder.lock'), os.O_RDWR | os.O_CREAT, 0o600)
    fcntl.flock(fd, fcntl.LOCK_EX)
    h = {'token': 'oldtoken', 'pid': os.getpid(), 'label': 'old-holder', 'class': 'gate',
         'cwd': '/', 'cmd': 'old cmd', 'started_at': now, 'preflight': False}
    with open(os.path.join(state, 'holder.json'), 'w') as f:
        f.write(json.dumps(h))
else:
    path = os.path.join(state, 'queue', '%020d-%d.json' % (time.time_ns(), os.getpid()))
    fd = os.open(path, os.O_RDWR | os.O_CREAT, 0o600)
    fcntl.flock(fd, fcntl.LOCK_EX)
    os.write(fd, json.dumps({'label': 'old-ticket', 'class': 'gate', 'cwd': '/',
                             'pid': os.getpid(), 'queued_at': now, 'est': None}).encode())
print('ready', flush=True)
sys.stdin.read()
'''


class TestSlotV2(SlotTestCase):
    def env(self, **extra):
        e = SlotTestCase.env(self)
        for k in ('SLOT_FAKE_LOAD', 'SLOT_FAKE_MEM_FREE_PCT', 'SLOT_LIGHT_LOAD_MAX',
                  'SLOT_LIGHT_MEM_FREE_PCT', 'SLOT_LIGHT_MAX_SECONDS', 'SLOT_LIGHT_GATE_POLL',
                  'SLOT_LIGHT_MAX', 'SLOT_PARK_POLL'):
            e.pop(k, None)
        e['SLOT_LIGHT_MAX'] = os.environ.get('V2_LIGHT_MAX', '1')     # v4: v2 = one light seat
        e.update(extra)
        return e

    def gate_env(self, **extra):
        """Light gate ON, deterministic: explicit limits, fast polling, healthy fake probes."""
        base = dict(SLOT_LOAD_MAX_SECONDS='600', SLOT_LIGHT_LOAD_MAX='5', SLOT_LIGHT_MEM_FREE_PCT='15',
                    SLOT_LIGHT_GATE_POLL='0.2', SLOT_FAKE_LOAD='0.1', SLOT_FAKE_MEM_FREE_PCT='80')
        base.update(extra)
        return self.env(**base)

    # -- plumbing ---------------------------------------------------------------------------
    def run_job(self, ident, dur, label=None, opts=(), env=None, pidfile=None):
        return SlotTestCase.run_job(self, ident, dur, label=label or str(ident), opts=opts,
                                    env=env, pidfile=pidfile)

    def flag(self, name):
        return os.path.join(self.tmp, 'flag-' + name)

    def release(self, name):
        with open(self.flag(name), 'w') as f:
            f.write('go')

    def run_flag(self, ident, opts=(), env=None, pidfile=None, binary=None):
        """A slot-wrapped job that runs until self.release(ident)."""
        if pidfile:
            self.pidfiles.append(pidfile)
        args = ['run', '--label', str(ident)] + list(opts) + ['--', 'sh', '-c', FLAG_JOB_SCRIPT, 'job',
                str(ident), self.events, self.flag(ident), pidfile or '']
        return self.slotb(binary or SLOT, *args, env=env)

    def slotb(self, binary, *args, **kw):
        env = kw.pop('env', None) or self.env()
        p = subprocess.Popen([binary] + [str(a) for a in args], env=env, stdin=subprocess.DEVNULL,
                             stdout=subprocess.PIPE, stderr=subprocess.PIPE, universal_newlines=True)
        self.procs.append(p)
        return p

    def slot_err(self, *args, env=None):
        """Run slot with stderr going to a file we can poll while it is alive. Returns (proc, path)."""
        path = os.path.join(self.tmp, 'err-%d' % len(self.procs))
        with open(path, 'w') as ef:
            p = subprocess.Popen([SLOT] + [str(a) for a in args], env=env or self.env(),
                                 stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=ef)
        self.procs.append(p)
        return p, path

    def err_text(self, path):
        try:
            with open(path) as f:
                return f.read()
        except OSError:
            return ''

    def wait_text(self, path, regex, timeout=30):
        end = time.time() + timeout
        while time.time() < end:
            if re.search(regex, self.err_text(path)):
                return
            time.sleep(0.05)
        self.fail('never saw %r in stderr; got:\n%s' % (regex, self.err_text(path)))

    def wait_event(self, kind, ident, timeout=30):
        end = time.time() + timeout
        while time.time() < end:
            if any(e[0] == kind and e[1] == str(ident) for e in self.read_events()):
                return
            time.sleep(0.05)
        self.fail('event %s %s never happened: %s' % (kind, ident, self.read_events()))

    def has_event(self, kind, ident):
        return any(e[0] == kind and e[1] == str(ident) for e in self.read_events())

    def light_queue_files(self):
        q = os.path.join(self.state, 'queue-light')
        return [n for n in os.listdir(q) if n.endswith('.json')] if os.path.isdir(q) else []

    def wait_light_queue(self, n, timeout=30):
        end = time.time() + timeout
        while time.time() < end:
            if len(self.light_queue_files()) == n:
                return
            time.sleep(0.05)
        self.fail('light queue never reached %d tickets (has %d)' % (n, len(self.light_queue_files())))

    def status(self, *a, **kw):
        rc, out, err = self.finish(self.slot('status', *a, **kw))
        self.assertEqual(rc, 0, err)
        return json.loads(out) if '--json' in a else out

    def wait_status(self, pred, timeout=30, **kw):
        end = time.time() + timeout
        last = None
        while time.time() < end:
            last = self.status('--json', **kw)
            if pred(last):
                return last
            time.sleep(0.1)
        self.fail('status never satisfied the predicate: %s' % json.dumps(last))

    def intervals(self):
        iv = {}
        for kind, ident, ts in [e[:3] for e in self.read_events()]:
            iv.setdefault(ident, {})[kind] = float(ts)
        return iv

    def assert_lane_serial(self, prefix):
        """Jobs whose id starts with prefix never overlap in time; returns ids in start order."""
        iv = sorted(((v['S'], v['E'], k) for k, v in self.intervals().items() if k.startswith(prefix)))
        for (s1, e1, k1), (s2, e2, k2) in zip(iv, iv[1:]):
            self.assertLessEqual(e1, s2, '%s overlapped %s: %s' % (k1, k2, iv))
        return [k for _, _, k in iv]

    def finish_all(self, *ps):
        for p in ps:
            rc, _, err = self.finish(p)
            self.assertEqual(rc, 0, err)

    # (a) ---------------------------------------------------------------------------------
    def test_a_heavy_and_light_overlap(self):
        h = self.run_flag('H')
        self.wait_event('S', 'H')
        l = self.run_job('L', 0.3, opts=['--weight', 'light'])
        self.wait_event('E', 'L')                  # the light job finished while H is still running
        self.assertIsNone(h.poll())
        self.assertFalse(self.has_event('E', 'H'))
        self.release('H')
        self.finish_all(h, l)
        iv = self.intervals()
        self.assertLess(iv['H']['S'], iv['L']['S'])
        self.assertLess(iv['L']['E'], iv['H']['E'])

    # (b) ---------------------------------------------------------------------------------
    def test_b1_light_jobs_never_overlap(self):
        ps = [self.run_job('L%d' % i, 0.2, opts=['--weight', 'light']) for i in range(6)]
        self.finish_all(*ps)
        self.assert_serial(6)

    def test_b2_heavy_jobs_never_overlap(self):
        ps = [self.run_job('H%d' % i, 0.2, opts=['--weight', 'heavy']) for i in range(5)]
        self.finish_all(*ps)
        self.assert_serial(5)

    def test_b3_mixed_lanes_never_overlap_within_a_lane(self):
        ps = []
        for i in range(4):
            ps.append(self.run_job('H%d' % i, 0.3))
            ps.append(self.run_job('L%d' % i, 0.3, opts=['--weight', 'light']))
        self.finish_all(*ps)
        self.assertEqual(len(self.assert_lane_serial('H')), 4)
        self.assertEqual(len(self.assert_lane_serial('L')), 4)

    def test_b4_light_lane_is_fifo(self):
        l0 = self.run_flag('L0', opts=['--weight', 'light'])
        self.wait_event('S', 'L0')
        ps = [l0]
        for i in range(1, 5):
            ps.append(self.run_job('L%d' % i, 0.1, opts=['--weight', 'light']))
            self.wait_light_queue(i)
            time.sleep(0.2)
        self.release('L0')
        self.finish_all(*ps)
        self.assertEqual(self.assert_lane_serial('L'), ['L0', 'L1', 'L2', 'L3', 'L4'])

    # (c) ---------------------------------------------------------------------------------
    def test_c_default_weight_is_heavy(self):
        h = self.run_flag('H')
        self.wait_event('S', 'H')
        x = self.run_job('X', 0.1)                                   # no --weight
        y = self.run_job('Y', 0.1, opts=['--weight', 'heavy'])
        self.wait_queue(2)                                            # both sit in the HEAVY queue
        self.assertEqual(self.light_queue_files(), [])
        time.sleep(0.5)
        self.assertFalse(self.has_event('S', 'X'))
        self.assertFalse(self.has_event('S', 'Y'))
        self.release('H')
        self.finish_all(h, x, y)
        self.assert_serial(3)
        recs = {r['label']: r for r in self.read_log()}
        for k in ('X', 'Y', 'H'):
            self.assertEqual((recs[k]['weight'], recs[k]['lane'], recs[k]['urgent']),
                             ('heavy', 'heavy', False), recs[k])

    # (d) ---------------------------------------------------------------------------------
    def atomic_write(self, path, text):
        tmp = path + '.new'
        with open(tmp, 'w') as f:
            f.write(text)
        os.replace(tmp, path)

    def test_d1_load_gate_waits_then_drops_through(self):
        loadf = os.path.join(self.tmp, 'load')
        self.atomic_write(loadf, '99')
        p, errp = self.slot_err('run', '--weight', 'light', '--label', 'gated', '--',
                                *self.job('G', 0.1), env=self.gate_env(SLOT_FAKE_LOAD=loadf))
        self.wait_text(errp, r'slot: light lane gated: load 99\.0 >= 5\.0')
        time.sleep(0.6)                                               # several polls, still closed
        self.assertFalse(self.has_event('S', 'G'))
        st = self.status('--json')
        # v4: the gated ticket waits in the queue WITHOUT a seat (v2/v3: held the lane in preflight)
        self.assertIsNone(st['lanes']['light']['holder'])
        self.assertEqual(len(st['lanes']['light']['queue']), 1)
        self.atomic_write(loadf, '0.2')                               # load falls
        self.assertEqual(p.wait(timeout=30), 0)
        self.assertTrue(self.has_event('E', 'G'))
        self.assertNotIn('LOADED', self.err_text(errp))
        self.assertRegex(self.err_text(errp), r"slot: running 'gated'")

    def test_d2_gate_gives_up_after_load_max_seconds(self):
        t0 = time.time()
        p, errp = self.slot_err('run', '--weight', 'light', '--', *self.job('G', 0.1),
                                env=self.gate_env(SLOT_FAKE_LOAD='99', SLOT_LOAD_MAX_SECONDS='2'))
        self.assertEqual(p.wait(timeout=60), 0)
        took = time.time() - t0
        self.assertGreaterEqual(took, 2.0)
        self.assertRegex(self.err_text(errp), r'slot: light lane gated: load 99\.0 >= 5\.0')
        self.assertRegex(self.err_text(errp), r'slot: LOADED: .*load 99\.0 >= 5\.0.*proceeding')
        self.assertTrue(self.has_event('E', 'G'))                     # it did run

    def test_d3_memory_gate(self):
        memf = os.path.join(self.tmp, 'mem')
        self.atomic_write(memf, '5')
        p, errp = self.slot_err('run', '--weight', 'light', '--', *self.job('G', 0.1),
                                env=self.gate_env(SLOT_FAKE_MEM_FREE_PCT=memf))
        self.wait_text(errp, r'slot: light lane gated: memory free 5% < 15%')
        time.sleep(0.5)
        self.assertFalse(self.has_event('S', 'G'))
        self.atomic_write(memf, '60')
        self.assertEqual(p.wait(timeout=30), 0)
        self.assertTrue(self.has_event('E', 'G'))

    def test_d4_failing_memory_probe_fails_open_with_a_note(self):
        t0 = time.time()
        p, errp = self.slot_err('run', '--weight', 'light', '--', *self.job('G', 0.1),
                                env=self.gate_env(SLOT_FAKE_MEM_FREE_PCT='fail'))
        self.assertEqual(p.wait(timeout=30), 0)
        err = self.err_text(errp)
        self.assertRegex(err, r'slot: light gate: memory probe failed \(.*\) - failing open')
        self.assertEqual(err.count('memory probe failed'), 1)         # noted once, not every poll
        self.assertNotIn('gated', err)
        self.assertNotIn('LOADED', err)
        self.assertTrue(self.has_event('E', 'G'))

    def test_d5_failing_load_probe_fails_open_too(self):
        p, errp = self.slot_err('run', '--weight', 'light', '--', *self.job('G', 0.1),
                                env=self.gate_env(SLOT_FAKE_LOAD='fail'))
        self.assertEqual(p.wait(timeout=30), 0)
        self.assertRegex(self.err_text(errp), r'light gate: load probe failed .* failing open')

    def test_d6_real_probes_on_this_machine(self):
        e = self.gate_env(SLOT_LIGHT_LOAD_MAX='100000', SLOT_LIGHT_MEM_FREE_PCT='0')
        e.pop('SLOT_FAKE_LOAD')
        e.pop('SLOT_FAKE_MEM_FREE_PCT')
        p, errp = self.slot_err('run', '--weight', 'light', '--', *self.job('G', 0.1), env=e)
        self.assertEqual(p.wait(timeout=30), 0)
        if sys.platform == 'darwin' or sys.platform.startswith('linux'):
            self.assertNotIn('failing open', self.err_text(errp))     # memory_pressure / /proc/meminfo parsed fine
            pct = load_slot_module().probe_mem_free_pct()
            self.assertTrue(0 <= pct <= 100, pct)

    def test_d7_gate_off_with_load_max_seconds_zero_and_light_skips_foreign_check(self):
        # SLOT_SKIP_FOREIGN_CHECK unset on purpose: a light job must not look at foreign processes.
        e = self.gate_env(SLOT_FAKE_LOAD='99', SLOT_LOAD_MAX_SECONDS='0')
        e.pop('SLOT_SKIP_FOREIGN_CHECK')
        p, errp = self.slot_err('run', '--weight', 'light', '--', *self.job('G', 0.1), env=e)
        self.assertEqual(p.wait(timeout=30), 0)
        self.assertNotIn('foreign', self.err_text(errp))
        self.assertNotIn('gated', self.err_text(errp))

    def test_d8_gate_honours_max_wait(self):
        p, errp = self.slot_err('run', '--weight', 'light', '--max-wait', '1', '--',
                                *self.job('G', 0.1), env=self.gate_env(SLOT_FAKE_LOAD='99'))
        self.assertEqual(p.wait(timeout=30), 124)
        self.assertFalse(self.has_event('S', 'G'))
        self.assertEqual(self.light_queue_files(), [])

    def test_d9_light_queue_head_is_gated_and_others_wait_behind_it(self):
        loadf = os.path.join(self.tmp, 'load')
        self.atomic_write(loadf, '99')
        p1, e1 = self.slot_err('run', '--weight', 'light', '--', *self.job('G1', 0.1),
                               env=self.gate_env(SLOT_FAKE_LOAD=loadf))
        self.wait_text(e1, r'light lane gated')
        p2, e2 = self.slot_err('run', '--weight', 'light', '--', *self.job('G2', 0.1),
                               env=self.gate_env(SLOT_FAKE_LOAD=loadf))
        self.wait_light_queue(2)              # v4: the gated head keeps its ticket (no seat)
        self.atomic_write(loadf, '0.1')
        self.assertEqual(p1.wait(timeout=30), 0)
        self.assertEqual(p2.wait(timeout=30), 0)
        self.assertEqual(self.assert_serial(2), ['G1', 'G2'])

    def test_d10_heavy_foreign_check_ignores_descendants_of_any_holder(self):
        mod = load_slot_module()
        rows = [
            (1, 0, '10:00', '/sbin/launchd'),
            (500, 1, '10:00', 'python3 /home/x/.claude/bin/slot run --weight light -- sh -c lint'),  # light holder
            (501, 500, '00:30', 'git commit -m x'),                  # its child: queue-aware
            (502, 501, '00:30', 'python -m mypy src'),               # grandchild
            (900, 1, '05:00', 'zsh -c git commit -m y'),             # a real foreign process
        ]
        self.assertEqual(sorted(f[0] for f in mod.find_foreign(rows, 1000)), [501, 502, 900])
        self.assertEqual(sorted(f[0] for f in mod.find_foreign(rows, 1000, extra_roots=(500,))), [900])

    def test_d11_default_light_load_max_is_the_core_count(self):
        cores = os.cpu_count() or 4
        e = self.gate_env(SLOT_FAKE_LOAD='100000', SLOT_LOAD_MAX_SECONDS='1')
        e.pop('SLOT_LIGHT_LOAD_MAX')
        p, errp = self.slot_err('run', '--weight', 'light', '--', *self.job('G', 0.1), env=e)
        self.assertEqual(p.wait(timeout=60), 0)
        self.assertIn('slot: light lane gated: load 100000.0 >= %.1f' % cores, self.err_text(errp))
        # just under the core count the default gate is open
        e = self.gate_env(SLOT_FAKE_LOAD='%.1f' % (cores - 0.5))
        e.pop('SLOT_LIGHT_LOAD_MAX')
        p, errp = self.slot_err('run', '--weight', 'light', '--', *self.job('H', 0.1), env=e)
        self.assertEqual(p.wait(timeout=30), 0)
        self.assertNotIn('gated', self.err_text(errp))

    # (e) ---------------------------------------------------------------------------------
    def test_e1_urgent_order_in_heavy_lane_incl_batch_aging(self):
        env = self.env(SLOT_BATCH_MAX_WAIT='1')
        h = self.run_flag('H', env=env)
        self.wait_event('S', 'H')
        ps = [h]
        ps.append(self.run_job('A', 0.1, env=env));                             self.wait_queue(1)
        ps.append(self.run_job('C', 0.1, opts=['--class', 'batch'], env=env));  self.wait_queue(2)
        time.sleep(1.6)                                    # C is now aged: promoted to gate class
        ps.append(self.run_job('U1', 0.1, opts=['--urgent', '--class', 'batch'], env=env))
        self.wait_queue(3)
        ps.append(self.run_job('U2', 0.1, opts=['--urgent'], env=env))
        self.wait_queue(4)
        data = self.status('--json', env=env)
        self.assertEqual([(q['label'], q['urgent']) for q in data['queue']],
                         [('U1', True), ('U2', True), ('A', False), ('C', False)])
        self.assertIn('URGENT', self.status(env=env))
        self.assertIsNone(h.poll())                         # urgent arrivals never preempted H
        self.assertFalse(self.has_event('S', 'U1'))
        self.release('H')
        self.finish_all(*ps)
        self.assertEqual(self.assert_serial(5), ['H', 'U1', 'U2', 'A', 'C'])
        recs = {r['label']: r for r in self.read_log()}
        self.assertTrue(recs['U1']['urgent'])
        self.assertFalse(recs['A']['urgent'])

    def test_e2_urgent_order_in_light_lane_and_no_preemption(self):
        l0 = self.run_flag('L0', opts=['--weight', 'light'])
        self.wait_event('S', 'L0')
        ps = [l0]
        ps.append(self.run_job('L1', 0.1, opts=['--weight', 'light']));                self.wait_light_queue(1)
        ps.append(self.run_job('L2', 0.1, opts=['--weight', 'light']));                self.wait_light_queue(2)
        ps.append(self.run_job('L3', 0.1, opts=['--weight', 'light', '--urgent']));    self.wait_light_queue(3)
        ps.append(self.run_job('L4', 0.1, opts=['--weight', 'light', '--urgent']));    self.wait_light_queue(4)
        data = self.status('--json')
        lq = data['lanes']['light']['queue']
        self.assertEqual([(q['label'], q['urgent']) for q in lq],
                         [('L3', True), ('L4', True), ('L1', False), ('L2', False)])
        self.assertEqual(data['queue'], [])                              # the heavy lane is untouched
        time.sleep(0.5)
        self.assertIsNone(l0.poll())
        self.assertFalse(self.has_event('S', 'L3'))                      # urgent did not preempt L0
        self.release('L0')
        self.finish_all(*ps)
        self.assertEqual(self.assert_lane_serial('L'), ['L0', 'L3', 'L4', 'L1', 'L2'])

    def test_e3_urgent_does_not_cross_lanes(self):
        h = self.run_flag('H')
        self.wait_event('S', 'H')
        l = self.run_job('L', 0.1, opts=['--weight', 'light', '--urgent'])
        self.wait_event('E', 'L')                                        # urgent light, heavy lane busy
        self.assertIsNone(h.poll())
        x = self.run_job('X', 0.1, opts=['--urgent'])                    # urgent heavy still waits
        self.wait_queue(1)
        time.sleep(0.4)
        self.assertFalse(self.has_event('S', 'X'))
        self.release('H')
        self.finish_all(h, l, x)
        iv = self.intervals()
        self.assertLessEqual(iv['H']['E'], iv['X']['S'])

    # (f) ---------------------------------------------------------------------------------
    def test_f_light_overrun_flag_and_log_field_never_killed(self):
        env = self.env(SLOT_LIGHT_MAX_SECONDS='1')
        l = self.run_flag('L', opts=['--weight', 'light'], env=env)
        self.wait_event('S', 'L')
        out = self.status(env=env)
        data = self.wait_status(lambda d: d['lanes']['light']['overrun'], env=env)
        self.assertTrue(data['lanes']['light']['holder']['overrun'])
        self.assertFalse(data['lanes']['heavy']['overdue'])
        end = time.time() + 20
        while 'LIGHT-OVERRUN' not in out and time.time() < end:
            out = self.status(env=env)
            time.sleep(0.1)
        self.assertIn('LIGHT-OVERRUN', out)
        self.assertNotIn('OVERDUE', out)
        self.assertIsNone(l.poll())                                      # flagged, never killed
        self.assertFalse(self.has_event('E', 'L'))
        self.release('L')
        self.finish_all(l)
        rec = self.read_log()[-1]
        self.assertEqual((rec['label'], rec['weight'], rec['lane'], rec['overrun'], rec['exit']),
                         ('L', 'light', 'light', True, 0))
        rc, out, _ = self.finish(self.slot('log', '--tail', '1', env=env))
        self.assertIn('OVERRUN', out)

    def test_f2_quick_light_job_and_long_heavy_job_are_not_flagged(self):
        env = self.env(SLOT_LIGHT_MAX_SECONDS='1')
        self.finish_all(self.run_job('Q', 0.1, opts=['--weight', 'light'], env=env))
        h = self.run_flag('H', env=env)
        self.wait_event('S', 'H')
        time.sleep(1.5)
        out = self.status(env=env)
        self.assertNotIn('LIGHT-OVERRUN', out)                           # heavy jobs are never flagged
        self.release('H')
        self.finish_all(h)
        recs = {r['label']: r for r in self.read_log()}
        self.assertFalse(recs['Q']['overrun'])
        self.assertFalse(recs['H']['overrun'])

    # (g) ---------------------------------------------------------------------------------
    def test_g_status_json_has_lanes_and_legacy_top_level(self):
        h = self.run_flag('H', opts=['--est', '99'])
        self.wait_event('S', 'H')
        w = self.run_job('W', 0.1, opts=['--class', 'batch'])
        lh = self.run_flag('LH', opts=['--weight', 'light'])
        self.wait_event('S', 'LH')
        lw = self.run_job('LW', 0.1, opts=['--weight', 'light', '--urgent'])
        self.wait_queue(1)
        self.wait_light_queue(1)
        data = self.status('--json')
        self.assertEqual(set(data), {'holder', 'queue', 'overdue', 'state_dir', 'lanes'})
        self.assertEqual(set(data['lanes']), {'heavy', 'light'})
        self.assertTrue(set(data['lanes']['heavy']) >= {'holder', 'queue', 'overdue'})   # v3: additive keys
        self.assertTrue(set(data['lanes']['light']) >= {'holder', 'queue', 'overrun'})   # v4: additive keys
        self.assertEqual(data['holder'], data['lanes']['heavy']['holder'])    # legacy = heavy lane
        self.assertEqual(data['queue'], data['lanes']['heavy']['queue'])
        self.assertEqual((data['holder']['label'], data['holder']['pid'], data['holder']['weight'],
                          data['holder']['lane']), ('H', h.pid, 'heavy', 'heavy'))
        self.assertEqual((data['queue'][0]['label'], data['queue'][0]['class']), ('W', 'batch'))
        for k in ('label', 'class', 'pid', 'cwd', 'cmd', 'age_s', 'started_at', 'token'):
            self.assertIn(k, data['holder'])
        light = data['lanes']['light']
        self.assertEqual((light['holder']['label'], light['holder']['pid'], light['holder']['weight'],
                          light['holder']['lane']), ('LH', lh.pid, 'light', 'light'))
        self.assertEqual([(q['label'], q['urgent'], q['weight']) for q in light['queue']],
                         [('LW', True, 'light')])
        out = self.status()
        self.assertIn("holder: 'H'", out)
        self.assertIn("light holder: 'LH'", out)
        self.assertIn("light queue: 1 waiting", out)
        self.assertIn("'LW'", out)
        self.release('H')
        self.release('LH')
        self.finish_all(h, w, lh, lw)
        idle = self.status('--json')
        self.assertEqual((idle['holder'], idle['queue'], idle['lanes']['light']['holder'],
                          idle['lanes']['light']['queue']), (None, [], None, []))
        rc, out, _ = self.finish(self.slot('log'))
        self.assertEqual(len(out.strip().splitlines()), 4)
        self.assertIn('light', out)
        for r in self.read_log():
            for k in ('ts', 'label', 'class', 'cwd', 'pid', 'queued_at', 'started_at', 'ended_at',
                      'wait_s', 'run_s', 'exit', 'cmd', 'weight', 'urgent', 'lane', 'overrun'):
                self.assertIn(k, r)

    # (h) ---------------------------------------------------------------------------------
    def fake_v1(self, mode):
        p = subprocess.Popen(['python3', '-c', FAKE_V1, self.state, mode], stdin=subprocess.PIPE,
                             stdout=subprocess.PIPE, stderr=subprocess.PIPE, universal_newlines=True)
        self.procs.append(p)
        self.assertEqual(p.stdout.readline().strip(), 'ready')
        return p

    def stop_fake(self, p):
        p.stdin.close()
        p.wait(timeout=20)

    def test_h1_hand_written_v1_holder_json_is_honoured(self):
        fake = self.fake_v1('holder')
        data = self.status('--json')
        self.assertEqual((data['holder']['label'], data['holder']['weight'], data['holder']['lane']),
                         ('old-holder', 'heavy', 'heavy'))
        self.assertEqual(data['lanes']['heavy']['holder']['label'], 'old-holder')
        self.assertIsNone(data['lanes']['light']['holder'])
        n = self.run_job('N', 0.1)                                        # new heavy: blocked by it
        self.wait_queue(1)
        l = self.run_job('L', 0.1, opts=['--weight', 'light'])            # new light: not blocked
        self.finish_all(l)
        time.sleep(0.4)
        self.assertFalse(self.has_event('S', 'N'))
        digest = hashlib.sha256(os.path.realpath(self.state).encode()).hexdigest()[:12]
        nested = self.slot('run', '--', 'sh', '-c', 'echo nested-ok',
                           env=self.env(SLOT_HELD='%s:oldtoken' % digest))   # v1 token = re-entrant
        rc, out, err = self.finish(nested, timeout=20)
        self.assertEqual((rc, out.strip()), (0, 'nested-ok'), err)
        self.stop_fake(fake)                                              # old holder goes away
        self.finish_all(n)
        self.assertTrue(self.has_event('E', 'N'))

    def test_h2_hand_written_v1_ticket_is_honoured_in_the_heavy_queue(self):
        fake = self.fake_v1('ticket')
        data = self.status('--json')
        self.assertEqual(len(data['queue']), 1)
        q = data['queue'][0]
        self.assertEqual((q['label'], q['class'], q['weight'], q['urgent']), ('old-ticket', 'gate', 'heavy', False))
        self.assertEqual(data['lanes']['light']['queue'], [])
        # a new heavy job sorts BEHIND the old ticket (FIFO), so it cannot start while that lives
        p = self.slot('run', '--max-wait', '1.5', '--', *self.job('N', 0.1))
        self.assertEqual(self.finish(p)[0], 124)
        self.assertFalse(self.has_event('S', 'N'))
        # a new urgent heavy job outranks the v1 ticket (it has no urgent field)
        self.finish_all(self.run_job('U', 0.1, opts=['--urgent']))
        self.stop_fake(fake)                                              # ticket owner dies: pruned
        self.finish_all(self.run_job('M', 0.1))
        self.assertEqual(self.assert_serial(2), ['U', 'M'])

    @unittest.skipUnless(os.path.exists(SLOT_V1), 'v1 reference script missing')
    def test_h3_real_v1_wrappers_interoperate_with_v2_wrappers(self):
        # v1 holder, v2 heavy waiter, v2 light runs alongside
        h1 = self.run_flag('H1', binary=SLOT_V1)
        self.wait_event('S', 'H1')
        h2 = self.run_job('H2', 0.1)
        self.wait_queue(1)
        l1 = self.run_job('L1', 0.1, opts=['--weight', 'light'])
        self.finish_all(l1)
        self.assertFalse(self.has_event('S', 'H2'))
        self.assertIsNone(h1.poll())
        data = self.status('--json')                                      # v2 status sees the v1 holder
        self.assertEqual((data['holder']['label'], data['holder']['weight']), ('H1', 'heavy'))
        self.release('H1')
        self.finish_all(h1, h2)
        # v2 holder, v1 waiter
        h3 = self.run_flag('H3')
        self.wait_event('S', 'H3')
        h4 = self.slotb(SLOT_V1, 'run', '--label', 'H4', '--', *self.job('H4', 0.1))
        self.wait_queue(1)
        self.assertFalse(self.has_event('S', 'H4'))
        self.release('H3')
        self.finish_all(h3, h4)
        self.assertEqual(self.assert_lane_serial('H'), ['H1', 'H2', 'H3', 'H4'])
        self.assertTrue(os.path.isdir(os.path.join(self.state, 'queue-light')))

    # (i) ---------------------------------------------------------------------------------
    def test_i_crash_of_light_holder_wrapper_releases_the_light_lane(self):
        pidfile = os.path.join(self.tmp, 'la.pid')
        a = self.run_flag('LA', opts=['--weight', 'light'], pidfile=pidfile)
        self.wait_for_file(pidfile)
        b = self.run_job('LB', 0.1, opts=['--weight', 'light'])
        self.wait_light_queue(1)
        time.sleep(0.5)
        self.assertIsNone(b.poll())
        self.assertFalse(self.has_event('S', 'LB'))
        t0 = time.time()
        os.kill(a.pid, signal.SIGKILL)                                    # exact PID, light holder
        a.wait()
        rc, _, err = self.finish(b, timeout=30)
        self.assertEqual(rc, 0, err)
        self.assertLess(time.time() - t0, 8.0)
        self.assertTrue(self.has_event('E', 'LB'))
        self.assertEqual(self.light_queue_files(), [])
        st = self.status('--json')                                        # stale holder file ignored
        self.assertIsNone(st['lanes']['light']['holder'])

    def test_i2_dead_light_waiter_is_pruned_and_heavy_lane_unaffected(self):
        a = self.run_flag('LA', opts=['--weight', 'light'])
        self.wait_event('S', 'LA')
        b = self.run_job('LB', 0.1, opts=['--weight', 'light']);  self.wait_light_queue(1)
        c = self.run_job('LC', 0.1, opts=['--weight', 'light']);  self.wait_light_queue(2)
        os.kill(b.pid, signal.SIGKILL)
        b.wait()
        h = self.run_job('H', 0.1)                                        # heavy lane free: runs now
        self.finish_all(h)
        self.release('LA')
        self.finish_all(a, c)
        self.assertEqual(self.assert_lane_serial('L'), ['LA', 'LC'])
        self.assertEqual(self.light_queue_files(), [])

    # (j) ---------------------------------------------------------------------------------
    def test_j1_reentrancy_from_a_light_holder(self):
        h = self.run_flag('H')                                            # heavy lane is busy
        self.wait_event('S', 'H')
        m1, m2 = os.path.join(self.tmp, 'n1'), os.path.join(self.tmp, 'n2')
        p = self.slot('run', '--weight', 'light', '--label', 'outer', '--', 'sh', '-c',
                      '"$0" run --label inner1 -- sh -c "echo x > $1"; '
                      '"$0" run --weight heavy --label inner2 -- sh -c "echo x > $2"; echo outer-done',
                      SLOT, m1, m2)
        rc, out, err = self.finish(p, timeout=30)    # would hang behind H if SLOT_HELD were ignored
        self.assertEqual(rc, 0, err)
        self.assertIn('outer-done', out)
        self.assertTrue(os.path.exists(m1) and os.path.exists(m2))
        self.assertIsNone(h.poll())
        self.release('H')
        self.finish_all(h)
        self.assertEqual(sorted(r['label'] for r in self.read_log()), ['H', 'outer'])

    def test_j2_reentrancy_from_a_heavy_holder_into_light(self):
        l = self.run_flag('L', opts=['--weight', 'light'])                # light lane is busy
        self.wait_event('S', 'L')
        m = os.path.join(self.tmp, 'n')
        p = self.slot('run', '--label', 'outer', '--', 'sh', '-c',
                      '"$0" run --weight light --label inner -- sh -c "echo x > $1"', SLOT, m)
        rc, _, err = self.finish(p, timeout=30)
        self.assertEqual(rc, 0, err)
        self.assertTrue(os.path.exists(m))
        self.release('L')
        self.finish_all(l)
        self.assertEqual(sorted(r['label'] for r in self.read_log()), ['L', 'outer'])

    def test_j3_slot_held_of_a_dead_light_holder_is_ignored(self):
        digest = hashlib.sha256(os.path.realpath(self.state).encode()).hexdigest()[:12]
        h = self.run_flag('H')
        self.wait_event('S', 'H')
        p = self.run_job('X', 0.1, env=self.env(SLOT_HELD='%s:%s' % (digest, 'f' * 32)))
        self.wait_queue(1)                                                # queued, not exec'd directly
        self.release('H')
        self.finish_all(h, p)
        self.assertEqual(len(self.read_log()), 2)

    # (k) ---------------------------------------------------------------------------------
    def test_k1_light_job_with_idle_heavy_lane_runs_at_once(self):
        self.finish_all(self.run_job('L', 0.1, opts=['--weight', 'light']))
        self.assertFalse(os.path.exists(os.path.join(self.state, 'holder.json')))
        rec = self.read_log()[0]
        self.assertEqual((rec['lane'], rec['weight']), ('light', 'light'))
        self.assertEqual(self.queue_files(), [])

    def test_k2_light_job_does_not_wait_for_heavy_holder_or_heavy_waiters(self):
        h = self.run_flag('H')
        self.wait_event('S', 'H')
        w1 = self.run_job('W1', 0.1);  self.wait_queue(1)
        w2 = self.run_job('W2', 0.1);  self.wait_queue(2)
        l = self.run_job('L', 0.1, opts=['--weight', 'light'])
        self.wait_event('E', 'L')
        self.assertIsNone(h.poll())
        self.assertFalse(self.has_event('S', 'W1'))
        self.release('H')
        self.finish_all(h, w1, w2, l)
        self.assertEqual(self.assert_lane_serial('W'), ['W1', 'W2'])

    # misc ----------------------------------------------------------------------------------
    def test_m1_light_max_wait_exits_124(self):
        l = self.run_flag('L', opts=['--weight', 'light'])
        self.wait_event('S', 'L')
        marker = os.path.join(self.tmp, 'must-not-exist')
        p = self.slot('run', '--weight', 'light', '--max-wait', '1', '--', 'sh', '-c', 'echo > "$0"', marker)
        self.assertEqual(self.finish(p)[0], 124)
        self.assertFalse(os.path.exists(marker))
        self.assertEqual(self.light_queue_files(), [])
        self.release('L')
        self.finish_all(l)

    def test_m2_waiting_line_for_light_lane(self):
        l = self.run_flag('LH', opts=['--weight', 'light'])
        self.wait_event('S', 'LH')
        w, errp = self.slot_err('run', '--weight', 'light', '--label', 'lw', '--', *self.job('LW', 0.1))
        self.wait_text(errp, r"slot: queued #1 \(0 ahead\) \[light lane\] behind 'LH' running \d+s")
        self.release('LH')
        self.assertEqual(w.wait(timeout=30), 0)
        self.finish_all(l)

    def test_m3_bad_weight_is_a_usage_error_and_help_documents_v2(self):
        rc, _, err = self.finish(self.slot('run', '--weight', 'medium', '--', 'true'))
        self.assertEqual(rc, 2)
        rc, out, _ = self.finish(self.slot('--help'))
        for word in ('--weight', '--urgent', 'SLOT_LIGHT_LOAD_MAX', 'SLOT_LIGHT_MEM_FREE_PCT',
                     'SLOT_LIGHT_MAX_SECONDS', 'SLOT_FAKE_LOAD', 'SLOT_FAKE_MEM_FREE_PCT',
                     'LIGHT-OVERRUN', 'lint', 'gitleaks', 'mypy', 'Docker/Testcontainers',
                     'WHEN UNSURE: HEAVY', 'SLOT_LIGHT_SWAP_GROWTH_MB', 'at the cost of delay', 'blocks a merge or a teammate', 'light lane gated',
                     'queue-light', 'holder-light.lock', 'run_in_background'):
            self.assertIn(word, out)

    def test_m4_light_and_heavy_tickets_use_separate_directories(self):
        h = self.run_flag('H')
        self.wait_event('S', 'H')
        lh = self.run_flag('LH', opts=['--weight', 'light'])
        self.wait_event('S', 'LH')
        w = self.run_job('W', 0.1)
        lw = self.run_job('LW', 0.1, opts=['--weight', 'light'])
        self.wait_queue(1)
        self.wait_light_queue(1)
        with open(os.path.join(self.state, 'holder-light.json')) as f:
            self.assertEqual(json.load(f)['weight'], 'light')
        with open(os.path.join(self.state, 'holder.json')) as f:
            self.assertEqual(json.load(f)['weight'], 'heavy')
        self.release('H')
        self.release('LH')
        self.finish_all(h, lh, w, lw)


if __name__ == '__main__':
    unittest.main()

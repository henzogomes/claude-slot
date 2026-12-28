"""Tests for slot v2 (slot.v2 until installed, then slot).

slot-light2 copy (2026-11-19, v4 "1 heavy + 2 light"): Part 2 runs with SLOT_LIGHT_MAX=1 by
default (the v4 kill switch = the v2/v3 single light seat), override with V2_LIGHT_MAX=2. Three
assertions changed, each marked `v4:` (a gated light ticket now holds no seat; the light lane's
status keys are additive).
Run: cd plugins/slot/tests && python3 -m unittest -v test_slot_v2_light2
Point at another binary with SLOT_BIN=/path/to/slot.

Part 1 (TestSlot) = the v1 cases: the single heavy queue. Part 2 (TestSlotV2) = the two-lane features.
SlotTestCase is also the shared harness of test_slot_trial and test_slot_light2. Jobs that must
outlast a check run until a flag file appears (run_flag / release), never for a fixed time, and
"it is still waiting" is read from the wrapper's own `queued` line (waits) instead of a sleep.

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

# Like JOB_SCRIPT, but the job ends only when a flag file appears (state-based, not sleep-based).
FLAG_JOB_SCRIPT = (
    'ts() { perl -MTime::HiRes=time -e "printf q(%.3f), time"; }; '
    '[ -z "$4" ] || echo $$ > "$4"; '
    'echo "S $1 $(ts)" >> "$2"; while [ ! -e "$3" ]; do sleep 0.1; done; echo "E $1 $(ts)" >> "$2"'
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
        e.update(SLOT_STATE_DIR=self.state, SLOT_SKIP_FOREIGN_CHECK='1', SLOT_LOAD_MAX_SECONDS='0',
                 SLOT_QUEUE_POLL='0.3')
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

    def flag(self, name):
        return os.path.join(self.tmp, 'flag-' + name)

    def release(self, name):
        with open(self.flag(name), 'w') as f:
            f.write('go')

    def run_flag(self, ident, opts=(), env=None, pidfile=None, binary=None):
        """A slot-wrapped job that runs until self.release(ident). Its stderr goes to
        self.err_path(ident), so a test can read the wrapper's own lines while it waits."""
        if pidfile:
            self.pidfiles.append(pidfile)
        args = ['run', '--label', str(ident)] + list(opts) + ['--', 'sh', '-c', FLAG_JOB_SCRIPT, 'job',
                str(ident), self.events, self.flag(ident), pidfile or '']
        return self.slotb(binary or SLOT, *args, env=env, stderr_path=self.err_path(ident))

    def err_path(self, ident):
        return self.flag(str(ident)) + '.err'

    def slotb(self, binary, *args, **kw):
        env = kw.pop('env', None) or self.env()
        path = kw.pop('stderr_path', None)
        ef = open(path, 'w') if path else None
        try:
            p = subprocess.Popen([binary] + [str(a) for a in args], env=env, stdin=subprocess.DEVNULL,
                                 stdout=subprocess.PIPE, stderr=ef or subprocess.PIPE,
                                 universal_newlines=True)
        finally:
            if ef:
                ef.close()
        self.procs.append(p)
        return p

    def waits(self, ident, why=''):
        """The wrapper of `ident` (started with run_flag) checked the queue, was not let in and said
        so: its first `queued #N` line (followed by the regex `why`, if given) is on its stderr, and
        its job has not started. This replaces a fixed sleep: the wrapper prints that line only
        after a decision that kept it waiting."""
        self.wait_text(self.err_path(ident), r'slot: queued #\d+ \(\d+ ahead\).*' + why)
        self.assertFalse(self.has_event('S', ident), '%s started: %s' % (ident, self.read_events()))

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
    def test_05_dead_waiters_are_pruned_reaped_or_zombie(self):
        a = self.run_flag('A')
        self.wait_event('S', 'A')
        b1 = self.run_job('B1', 0.1, label='doomed-reaped')
        self.wait_queue(1)
        b2 = self.run_job('B2', 0.1, label='doomed-zombie')
        self.wait_queue(2)
        c = self.run_job('C', 0.1, label='survivor')
        self.wait_queue(3)
        os.kill(b1.pid, signal.SIGKILL)      # exact PIDs of the queued waiters
        b1.wait()                            # reaped
        os.kill(b2.pid, signal.SIGKILL)      # left a zombie until cleanup
        t0 = time.time()
        self.release('A')
        self.assertEqual(self.finish(a)[0], 0)
        rc, _, err = self.finish(c, timeout=30)
        self.assertEqual(rc, 0, err)
        self.assertLess(time.time() - t0, 15.0)
        self.assertEqual(self.assert_serial(2), ['A', 'C'])   # neither B ran
        self.assertEqual(self.queue_files(), [])

    # (6)
    def _batch_scenario(self, env, hold=0.0):
        h = self.run_flag('H', env=env)
        self.wait_event('S', 'H')
        b = self.run_job('B', 0.2, label='batchy', opts=['--class', 'batch'], env=env)
        self.wait_queue(1)
        queued = time.time()
        time.sleep(0.4)
        g = self.run_job('G', 0.2, label='gatey', env=env)
        self.wait_queue(2)
        time.sleep(max(0.0, hold - (time.time() - queued)))   # B's age when the holder ends
        self.release('H')
        for p in (h, b, g):
            rc, _, err = self.finish(p)
            self.assertEqual(rc, 0, err)
        return self.assert_serial(3)

    def test_06a_batch_yields_to_later_gate(self):
        self.assertEqual(self._batch_scenario(self.env()), ['H', 'G', 'B'])

    def test_06b_batch_is_promoted_by_aging(self):
        order = self._batch_scenario(self.env(SLOT_BATCH_MAX_WAIT='1'), hold=1.5)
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
        h = self.run_flag('H')
        self.wait_event('S', 'H')
        digest = hashlib.sha256(os.path.realpath(self.state).encode()).hexdigest()[:12]
        bogus = [self.run_job('X', 0.2, label='bogus1', env=self.env(SLOT_HELD='nonsense')),
                 self.run_job('Y', 0.2, label='bogus2',
                              env=self.env(SLOT_HELD='%s:deadbeefdeadbeef' % digest))]
        self.wait_queue(2)                                      # both queued behind the holder
        self.release('H')
        for p in [h] + bogus:
            self.assertEqual(self.finish(p)[0], 0)
        self.assertEqual(self.assert_serial(3)[0], 'H')        # they queued behind the holder
        recs = self.read_log()
        self.assertEqual(len(recs), 3)                          # and were logged as real jobs

    # (8)
    def test_08_max_wait_expiry_exits_124_without_running(self):
        h = self.run_flag('H')
        self.wait_event('S', 'H')
        marker = os.path.join(self.tmp, 'must-not-exist')
        t0 = time.time()
        p = self.slot('run', '--max-wait', '1', '--', 'sh', '-c', 'echo ran > "$0"', marker)
        rc, _, err = self.finish(p)
        self.assertEqual(rc, 124, err)
        self.assertLess(time.time() - t0, 6.0)
        self.assertFalse(os.path.exists(marker))
        self.assertEqual(len(self.queue_files()), 0)           # it left the queue
        self.release('H')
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
        h = self.run_flag('the-holder', opts=['--est', '120'])
        self.wait_event('S', 'the-holder')
        w = self.run_job('W', 0.2, label='the-waiter', opts=['--est', '60', '--class', 'batch'])
        self.wait_queue(1)
        queued = time.time()
        rc, out, err = self.finish(self.slot('status', '--json'))
        self.assertEqual(rc, 0, err)
        data = json.loads(out)
        self.assertEqual(set(data), {'holder', 'queue', 'overdue', 'state_dir', 'lanes', 'locks', 'version', 'stale_hooks'})   # v2: +lanes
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
        time.sleep(max(0.0, 1.2 - (time.time() - queued)))   # the waiter's wait_s is checked below
        self.release('the-holder')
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
        h = self.run_flag('holdlabel')
        self.wait_event('S', 'holdlabel')
        w, errp = self.slot_err('run', '--label', 'waitlabel', '--', *self.job('W', 0.1))
        self.wait_text(errp, r"slot: queued #1 \(0 ahead\) behind 'holdlabel' running \d+s")
        self.release('holdlabel')
        self.assertEqual(w.wait(timeout=60), 0)
        self.assertRegex(self.err_text(errp), r"slot: running 'waitlabel' \(waited \d+s\)")
        self.assertEqual(self.finish(h)[0], 0)


# ============================================================================================
# Part 2: slot v2 (two lanes, light gate, --urgent, overrun)
# ============================================================================================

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
                    SLOT_LIGHT_GATE_POLL='0.2', SLOT_FAKE_LOAD='0.1', SLOT_FAKE_MEM_FREE_PCT='80',
                    SLOT_FAKE_MEM_PRESSURE='1')
        base.update(extra)
        return self.env(**base)

    # -- plumbing ---------------------------------------------------------------------------
    def run_job(self, ident, dur, label=None, opts=(), env=None, pidfile=None):
        return SlotTestCase.run_job(self, ident, dur, label=label or str(ident), opts=opts,
                                    env=env, pidfile=pidfile)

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

    # (b) ---------------------------------------------------------------------------------
    def test_b3_mixed_lanes_never_overlap_within_a_lane(self):
        ps = []
        for i in range(4):
            ps.append(self.run_job('H%d' % i, 0.3))
            ps.append(self.run_job('L%d' % i, 0.3, opts=['--weight', 'light']))
        self.finish_all(*ps)
        self.assertEqual(len(self.assert_lane_serial('H')), 4)
        self.assertEqual(len(self.assert_lane_serial('L')), 4)

    # (d) ---------------------------------------------------------------------------------
    def atomic_write(self, path, text):
        tmp = path + '.new'
        with open(tmp, 'w') as f:
            f.write(text)
        os.replace(tmp, path)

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
        ps.append(self.run_job('G', 0.1, env=env));                             self.wait_queue(3)
        ps.append(self.run_job('U1', 0.1, opts=['--urgent', '--class', 'batch'], env=env))
        self.wait_queue(4)
        ps.append(self.run_job('U2', 0.1, opts=['--urgent'], env=env))
        self.wait_queue(5)
        data = self.status('--json', env=env)
        self.assertEqual([(q['label'], q['urgent']) for q in data['queue']],     # aged C before later G
                         [('U1', True), ('U2', True), ('A', False), ('C', False), ('G', False)])
        self.assertIn('URGENT', self.status(env=env))
        self.assertIsNone(h.poll())                         # urgent arrivals never preempted H
        self.assertFalse(self.has_event('S', 'U1'))
        self.release('H')
        self.finish_all(*ps)
        self.assertEqual(self.assert_serial(6), ['H', 'U1', 'U2', 'A', 'C', 'G'])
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
        self.assertEqual(set(data), {'holder', 'queue', 'overdue', 'state_dir', 'lanes', 'locks', 'version', 'stale_hooks'})
        self.assertEqual(set(data['lanes']), {'heavy', 'light', 'lowcpu'})   # 0.4.0: +lowcpu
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

    # (k) ---------------------------------------------------------------------------------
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
    def test_m3_bad_weight_or_uses_is_a_usage_error_and_help_documents_v2(self):
        rc, _, err = self.finish(self.slot('run', '--weight', 'medium', '--', 'true'))
        self.assertEqual(rc, 2)
        self.assertEqual(self.finish(self.slot('run', '--uses', 'bogus', '--', 'true'))[0], 2)
        rc, out, _ = self.finish(self.slot('--help'))
        for word in ('--weight', '--urgent', 'SLOT_LIGHT_LOAD_MAX', 'SLOT_LIGHT_MEM_FREE_PCT',
                     'SLOT_LIGHT_MAX_SECONDS', 'SLOT_FAKE_LOAD', 'SLOT_FAKE_MEM_FREE_PCT',
                     'LIGHT-OVERRUN', 'lint', 'gitleaks', 'mypy', 'Docker/Testcontainers',
                     'WHEN UNSURE: HEAVY', 'SLOT_LIGHT_SWAP_GROWTH_MB', 'at the cost of delay', 'blocks a merge or a teammate', 'light lane gated',
                     'queue-light', 'holder-light.lock', 'run_in_background'):
            self.assertIn(word, out)



# ------------------------------------------------------------------------------ in-process twins
# The queue decisions above, checked in this process against the state files a wrapper writes
# (slot_inproc.py): same scenario, same assertions on the decision, without waiting for polls.
# Each test has the name of the end-to-end test it replaced and names it in its docstring.

import slot_inproc  # noqa: E402


class TestInProcessFormat(unittest.TestCase):
    def test_unit_tickets_and_holders_match_what_slot_run_writes(self):
        """The in-process tests write tickets and holder records with slot_inproc's fields. Those
        must be the fields a real `slot run` writes, or the unit tests would check a stale shape."""
        m = slot_inproc.slot_module()
        tmp = tempfile.mkdtemp(prefix='slotfmt-')
        state, flag = os.path.join(tmp, 'state'), os.path.join(tmp, 'go')
        env = dict((k, v) for k, v in os.environ.items()
                   if not k.startswith('SLOT_') and k not in ('CLAUDE_PID', 'CLAUDE_CODE_SESSION_ID'))
        env.update(SLOT_STATE_DIR=state, SLOT_SKIP_FOREIGN_CHECK='1', SLOT_LOAD_MAX_SECONDS='0',
                   SLOT_QUEUE_POLL='0.05', SLOT_METER='0', SLOT_KEEP_AWAKE='0', SLOT_AUTO_LIGHT='0',
                   SLOT_RULES=os.path.join(tmp, 'no-rules.json'))
        ps = []
        try:
            ps.append(subprocess.Popen([SLOT, 'run', '--label', 'H', '--', 'sh', '-c',
                                        'while [ ! -e "$0" ]; do sleep 0.05; done', flag], env=env,
                                       stdin=subprocess.DEVNULL, stderr=subprocess.DEVNULL))
            holder_path = os.path.join(state, 'holder.json')
            end = time.time() + 15
            while time.time() < end and (slot_inproc.read_json(holder_path) or {}).get('preflight') is not False:
                time.sleep(0.02)
            ps.append(subprocess.Popen([SLOT, 'run', '--label', 'W', '--', 'true'], env=env,
                                       stdin=subprocess.DEVNULL, stderr=subprocess.DEVNULL))
            qdir = os.path.join(state, 'queue')
            names = []
            while time.time() < end and not names:
                names = [n for n in os.listdir(qdir) if n.endswith('.json')] if os.path.isdir(qdir) else []
                time.sleep(0.02)
            with open(os.path.join(qdir, names[0])) as f:
                real_ticket = json.load(f)
            with open(holder_path) as f:
                real_holder = json.load(f)
        finally:
            open(flag, 'w').close()
            for p in ps:
                try:
                    p.wait(timeout=20)
                except subprocess.TimeoutExpired:
                    p.kill()
                    p.wait()
            shutil.rmtree(tmp, ignore_errors=True)
        made_ticket = slot_inproc.ticket_fields(m, 'W', 'heavy', 1.0, 1.0, '/')
        made_holder = slot_inproc.holder_fields(m, 'H', 'heavy', 1, 1.0, 1.0, '/')
        self.assertEqual(sorted(made_ticket), sorted(real_ticket))
        self.assertEqual(sorted(made_holder), sorted(real_holder))
        for k in ('class', 'weight', 'urgent', 'uses', 'uses_src', 'v', 'weight_src', 'locks'):
            self.assertEqual(made_ticket[k], real_ticket[k], k)
        for k in ('class', 'weight', 'urgent', 'lane', 'uses', 'uses_src', 'seat', 'v', 'preflight'):
            self.assertEqual(made_holder[k], real_holder[k], k)


class TestSlotUnit(slot_inproc.InProcess):
    def test_06a_batch_yields_to_later_gate(self):
        """Replaces TestSlot.test_06a (end to end): a young batch ticket sorts behind a later gate one."""
        self.seat('H')
        self.ticket('B', age=0.6, **{'class': 'batch'})
        self.ticket('G', age=0.2)
        self.assertEqual(self.order(), ['G', 'B'])
        self.assertIsNone(self.heavy()['chosen'])                     # H still holds the seat
        self.end_seat()
        self.assertEqual(self.heavy()['chosen']['label'], 'G')

    def test_06b_batch_is_promoted_by_aging(self):
        """Replaces TestSlot.test_06b (end to end): past SLOT_BATCH_MAX_WAIT a batch ticket keeps its
        place in arrival order."""
        self.env(SLOT_BATCH_MAX_WAIT='1')
        self.seat('H')
        self.ticket('B', age=1.5, **{'class': 'batch'})
        self.ticket('G', age=1.1)
        q = self.queue()
        self.assertEqual([(t['label'], t['_promoted']) for t in q], [('B', True), ('G', False)])
        self.end_seat()
        self.assertEqual(self.heavy()['chosen']['label'], 'B')

    def test_07b_bogus_slot_held_is_ignored(self):
        """Replaces TestSlot.test_07b (end to end): a SLOT_HELD that names no live holder is not
        re-entrant (the job queues like any other)."""
        h = self.seat('H')
        for held in ('nonsense', '%s:deadbeefdeadbeef' % self.st.hash, 'otherhash0000:%s' % h['token']):
            self.env(SLOT_HELD=held)
            self.assertFalse(self.m.nested_ok(self.st), held)
        self.env(SLOT_HELD='%s:%s' % (self.st.hash, h['token']))     # the holder's own token is
        self.assertTrue(self.m.nested_ok(self.st))


class TestSlotV2Unit(slot_inproc.InProcess):
    ENV = dict(slot_inproc.InProcess.ENV, SLOT_LIGHT_MAX=os.environ.get('V2_LIGHT_MAX', '1'))
    GATE = dict(SLOT_LOAD_MAX_SECONDS='600', SLOT_LIGHT_LOAD_MAX='5', SLOT_LIGHT_MEM_FREE_PCT='15',
                SLOT_LIGHT_GATE_POLL='0.2', SLOT_FAKE_LOAD='0.1', SLOT_FAKE_MEM_FREE_PCT='80',
                SLOT_FAKE_MEM_PRESSURE='1')

    def gate(self, queued_at, lane='light', **kv):
        self.env(**dict(self.GATE, **kv))
        return self.m.LightGate(queued_at, lane)

    def test_d2_gate_gives_up_after_load_max_seconds(self):
        """Replaces TestSlotV2.test_d2 (end to end): the light gate stays closed until
        SLOT_LOAD_MAX_SECONDS, then lets the job through with a LOADED line."""
        t0 = time.time()
        g = self.gate(t0, SLOT_FAKE_LOAD='99', SLOT_LOAD_MAX_SECONDS='2')
        with self.quiet():
            self.assertFalse(g.open(t0))
            self.assertFalse(g.open(t0 + 1.9))
        self.assertRegex(self.said, r'slot: light lane gated: load 99\.0 >= 5\.0')
        self.assertNotIn('LOADED', self.said)
        with self.quiet():
            self.assertTrue(g.open(t0 + 2.0))
        self.assertRegex(self.said, r'slot: LOADED: .*load 99\.0 >= 5\.0.*proceeding')

    def test_d9_light_queue_head_is_gated_and_others_wait_behind_it(self):
        """Replaces TestSlotV2.test_d9 (end to end): only the head of the light queue asks the gate;
        the ticket behind it waits without asking, and nobody holds a seat meanwhile."""
        g1 = self.ticket('G1', lane='light', age=0.5)
        g2 = self.ticket('G2', lane='light', age=0.1)
        d = self.light()
        self.assertEqual([t['label'] for t in d['eligible']], ['G1'])
        gate1 = self.gate(time.time(), SLOT_FAKE_LOAD='99')
        with self.quiet():
            self.assertFalse(gate1.open(time.time()))
        self.assertEqual(self.light()['running'], [])                 # gated: no seat held
        gate2 = self.m.LightGate(time.time(), 'light')
        with self.quiet(), self.assertRaises(self.m.WaitTimeout):
            self.m.wait_turn_light(self.st, g2, time.time() + 0.1, lambda s, d: None, gate2)
        self.assertIsNone(gate2.gated_since)                          # G2 never asked the gate
        self.env(SLOT_FAKE_LOAD='0.1')
        with self.quiet():
            self.assertTrue(gate1.open(time.time() + 1))
        self.assertTrue(g1 and g2)

    def test_d11_default_light_load_max_is_the_core_count(self):
        """Replaces TestSlotV2.test_d11 (end to end): without SLOT_LIGHT_LOAD_MAX the light gate's
        load limit is the core count."""
        cores = os.cpu_count() or 4
        t0 = time.time()
        g = self.gate(t0, SLOT_FAKE_LOAD='100000', SLOT_LOAD_MAX_SECONDS='1', SLOT_LIGHT_LOAD_MAX=None)
        self.assertEqual(g.limit, float(cores))
        with self.quiet():
            self.assertFalse(g.open(t0))
            self.assertTrue(g.open(t0 + 1.0))                          # gives up after 1 s
        self.assertIn('slot: light lane gated: load 100000.0 >= %.1f' % cores, self.said)
        g = self.gate(t0, SLOT_FAKE_LOAD='%.1f' % (cores - 0.5), SLOT_LIGHT_LOAD_MAX=None)
        with self.quiet():
            self.assertTrue(g.open(t0))                                # just under: open
        self.assertNotIn('gated', self.said)

    def test_e1_urgent_order_in_heavy_lane_incl_batch_aging(self):
        """Replaces TestSlotV2.test_e1 (end to end): urgent tickets first (in arrival order, batch or
        not), then an aged batch ticket in its arrival place; nothing preempts the holder."""
        self.env(SLOT_BATCH_MAX_WAIT='1')
        self.seat('H')
        self.ticket('A', age=3.0)
        self.ticket('C', age=2.5, **{'class': 'batch'})                # aged: promoted
        self.ticket('G', age=0.5)
        self.ticket('U1', age=0.3, urgent=True, **{'class': 'batch'})
        self.ticket('U2', age=0.1, urgent=True)
        data = self.status()
        self.assertEqual([(q['label'], q['urgent']) for q in data['queue']],
                         [('U1', True), ('U2', True), ('A', False), ('C', False), ('G', False)])
        self.assertIn('URGENT', self.status_text(verbose=True))
        self.assertIsNone(self.heavy()['chosen'])                     # H keeps its seat
        self.end_seat()
        self.assertEqual(self.heavy()['chosen']['label'], 'U1')

    def test_e2_urgent_order_in_light_lane_and_no_preemption(self):
        """Replaces TestSlotV2.test_e2 (end to end): the light lane is FIFO with urgent first, the
        class ignored; nothing preempts the light holder; the heavy lane is untouched."""
        self.seat('L0', lane='light')
        self.ticket('L1', lane='light', age=0.4)
        self.ticket('L2', lane='light', age=0.3)
        self.ticket('L3', lane='light', age=0.2, urgent=True)
        self.ticket('L4', lane='light', age=0.1, urgent=True)
        data = self.status()
        self.assertEqual([(q['label'], q['urgent']) for q in data['lanes']['light']['queue']],
                         [('L3', True), ('L4', True), ('L1', False), ('L2', False)])
        self.assertEqual(data['queue'], [])
        self.assertEqual(self.light()['eligible'], [])                # L0 keeps its seat
        self.end_seat('light')
        self.assertEqual([t['label'] for t in self.light()['eligible']], ['L3'])

    def test_f2_quick_light_job_and_long_heavy_job_are_not_flagged(self):
        """Replaces TestSlotV2.test_f2 (end to end): a light job that ends within
        SLOT_LIGHT_MAX_SECONDS is logged without overrun, and a heavy job is never flagged
        LIGHT-OVERRUN, however long it runs. The light job is a real `true`, run by `slot run` in
        this process."""
        self.env(SLOT_LIGHT_MAX_SECONDS='1')
        with self.quiet():
            self.assertEqual(self.m.main(['run', '--weight', 'light', '--label', 'Q', '--', 'true']), 0)
        with open(self.st.logpath) as f:
            recs = [json.loads(x) for x in f]
        self.assertEqual([(r['label'], r['lane'], r['overrun']) for r in recs], [('Q', 'light', False)])
        self.seat('H', age=1.5)                                       # longer than the light limit
        data = self.status()
        self.assertFalse(data['lanes']['heavy']['holder']['overrun'])
        self.assertFalse(data['lanes']['light']['overrun'])
        self.assertNotIn('LIGHT-OVERRUN', self.status_text(verbose=True))
        self.seat('L', lane='light', age=1.5)                         # a light one is flagged
        self.assertTrue(self.status()['lanes']['light']['overrun'])

    def test_g_status_json_has_lanes_and_legacy_top_level(self):
        """Replaces TestSlotV2.test_g (end to end): `slot status --json` keeps the v1 top-level keys
        (the heavy lane) beside the lanes, each lane with its own holder and queue."""
        self.seat('H', est=99)
        self.ticket('W', **{'class': 'batch'})
        self.seat('LH', lane='light')
        self.ticket('LW', lane='light', urgent=True)
        data = self.status()
        self.assertEqual(set(data), {'holder', 'queue', 'overdue', 'state_dir', 'lanes', 'locks', 'version', 'stale_hooks'})
        self.assertEqual(set(data['lanes']), {'heavy', 'light', 'lowcpu'})
        self.assertTrue(set(data['lanes']['heavy']) >= {'holder', 'queue', 'overdue'})
        self.assertTrue(set(data['lanes']['light']) >= {'holder', 'queue', 'overrun'})
        self.assertEqual(data['holder'], data['lanes']['heavy']['holder'])
        self.assertEqual(data['queue'], data['lanes']['heavy']['queue'])
        self.assertEqual((data['holder']['label'], data['holder']['pid'], data['holder']['weight'],
                          data['holder']['lane']), ('H', os.getppid(), 'heavy', 'heavy'))
        self.assertEqual([(q['label'], q['class']) for q in data['queue']], [('W', 'batch')])
        for k in ('label', 'class', 'pid', 'cwd', 'cmd', 'age_s', 'started_at', 'token'):
            self.assertIn(k, data['holder'])
        light = data['lanes']['light']
        self.assertEqual((light['holder']['label'], light['holder']['weight'], light['holder']['lane']),
                         ('LH', 'light', 'light'))
        self.assertEqual([(q['label'], q['urgent'], q['weight']) for q in light['queue']],
                         [('LW', True, 'light')])
        out = self.status_text(verbose=True)
        for s in ("holder: 'H'", "light holder: 'LH'", 'light queue: 1 waiting', "'LW'"):
            self.assertIn(s, out)
        for fd in self.fds:
            os.close(fd)
        self.fds = []
        idle = self.status()
        self.assertEqual((idle['holder'], idle['queue'], idle['lanes']['light']['holder'],
                          idle['lanes']['light']['queue']), (None, [], None, []))

    def test_h1_hand_written_v1_holder_json_is_honoured(self):
        """Replaces TestSlotV2.test_h1 (end to end): a v1 holder record (no weight, lane or uses) is
        the heavy holder: it blocks heavy jobs, not light ones, and its token is re-entrant."""
        self.raw_seat(slot_inproc.v1_holder_fields(time.time() - 1))
        data = self.status()
        self.assertEqual((data['holder']['label'], data['holder']['weight'], data['holder']['lane']),
                         ('old-holder', 'heavy', 'heavy'))
        self.assertEqual(data['lanes']['heavy']['holder']['label'], 'old-holder')
        self.assertIsNone(data['lanes']['light']['holder'])
        self.ticket('N')
        self.ticket('L', lane='light')
        self.assertIsNone(self.heavy()['chosen'])                     # new heavy: blocked by it
        self.assertEqual([t['label'] for t in self.light()['eligible']], ['L'])   # light: not blocked
        self.env(SLOT_HELD='%s:oldtoken' % self.st.hash)               # v1 token = re-entrant
        self.assertTrue(self.m.nested_ok(self.st))
        self.end_seat()                                               # old holder goes away
        self.assertEqual(self.heavy()['chosen']['label'], 'N')

    def test_h2_hand_written_v1_ticket_is_honoured_in_the_heavy_queue(self):
        """Replaces TestSlotV2.test_h2 (end to end): a v1 ticket (no weight, urgent, uses, v) waits in
        the heavy queue in arrival order; an urgent job outranks it; once its owner is gone it is
        pruned."""
        self.raw_ticket(slot_inproc.v1_ticket_fields(time.time() - 1))
        data = self.status()
        self.assertEqual(len(data['queue']), 1)
        q = data['queue'][0]
        self.assertEqual((q['label'], q['class'], q['weight'], q['urgent']), ('old-ticket', 'gate', 'heavy', False))
        self.assertEqual(data['lanes']['light']['queue'], [])
        self.ticket('N')                                              # sorts BEHIND the old ticket
        self.assertEqual(self.order(), ['old-ticket', 'N'])
        self.assertEqual(self.heavy()['chosen']['label'], 'old-ticket')
        self.ticket('U', urgent=True)                                 # urgent outranks it
        self.assertEqual(self.order(), ['U', 'old-ticket', 'N'])
        os.close(self.fds.pop(0))                                     # its owner is gone: pruned
        self.assertEqual(self.order(), ['U', 'N'])
        self.assertEqual(len(os.listdir(self.st.heavy.queue)), 2)

    def test_k2_light_job_does_not_wait_for_heavy_holder_or_heavy_waiters(self):
        """Replaces TestSlotV2.test_k2 (end to end): `--weight light` goes to the light lane (heavy is
        the default), which neither a heavy holder nor heavy waiters block."""
        self.assertEqual(self.m.build_parser().parse_args(['run', '--label', 'x']).weight, 'heavy')
        self.assertIs(self.st.lane('light'), self.st.light)
        self.seat('H')
        self.ticket('W1', age=0.3)
        self.ticket('W2', age=0.2)
        self.ticket('L', lane='light', age=0.1)
        self.assertEqual([t['label'] for t in self.light()['eligible']], ['L'])
        self.assertIsNone(self.heavy()['chosen'])
        self.assertEqual(self.order(), ['W1', 'W2'])


if __name__ == '__main__':
    unittest.main()

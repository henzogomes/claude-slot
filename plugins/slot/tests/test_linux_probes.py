"""Linux port (2026-12-11): the OS probes behind one function each, macOS and Linux side by side.

The Linux parsers take /proc or /sys text, so the fixture tests below run on macOS too. The
`Real*` classes run only on the OS they name. Run:
  SLOT_BIN=/path/to/slot python3 -m unittest test_linux_probes
"""
import importlib.machinery, importlib.util, os, subprocess, sys, tempfile, unittest

SLOT = os.environ.get('SLOT_BIN') or os.path.join(os.path.dirname(os.path.abspath(__file__)), os.pardir, 'bin', 'slot')
loader = importlib.machinery.SourceFileLoader('slot_linux_probes', SLOT)
spec = importlib.util.spec_from_loader('slot_linux_probes', loader)
m = importlib.util.module_from_spec(spec)
loader.exec_module(m)

MEMINFO = """MemTotal:        4005036 kB
MemFree:          310224 kB
MemAvailable:    2002518 kB
Buffers:           61232 kB
Cached:          1650896 kB
SwapCached:         1024 kB
SwapTotal:       2097148 kB
SwapFree:        1048574 kB
HugePages_Total:       0
Hugepagesize:       2048 kB
"""
MEMINFO_OLD_KERNEL = """MemTotal:        1000 kB
MemFree:          100 kB
Buffers:           50 kB
Cached:           150 kB
"""
PSI_CALM = """some avg10=0.00 avg60=0.12 avg300=0.05 total=123456
full avg10=0.00 avg60=0.00 avg300=0.00 total=2345
"""
PSI_WARN = """some avg10=23.50 avg60=10.00 avg300=3.00 total=99999999
full avg10=4.10 avg60=1.00 avg300=0.20 total=8888888
"""
PSI_CRIT = """some avg10=71.02 avg60=40.00 avg300=12.00 total=99999999
full avg10=38.70 avg60=20.00 avg300=5.00 total=8888888
"""
PSI_SOME_ONLY = "some avg10=12.00 avg60=1.00 avg300=0.10 total=10\n"   # some kernels print no full line
# comm with spaces and a ')' inside: fields after the last ')' start at field 3 (state)
STAT = ('4242 (my (odd) proc) S 4200 4242 4242 0 -1 4194560 1500 0 0 0 '
        '250 50 0 0 20 0 3 0 98765 123456789 2048 18446744073709551615 1 1 0 0 0 0 0 0 0 0 0 0 17 2 0 0 0 0 0\n')


class Restore(unittest.TestCase):
    """Patch module globals for one test and put them back afterwards."""

    def patch(self, **kw):
        for k, v in kw.items():
            old = getattr(m, k)
            self.addCleanup(setattr, m, k, old)
            setattr(m, k, v)


class Meminfo(Restore):
    def test_parse_and_free_pct(self):
        kv = m.parse_meminfo(MEMINFO)
        self.assertEqual(kv['MemTotal'], 4005036)
        self.assertEqual(kv['HugePages_Total'], 0)
        self.assertEqual(m.meminfo_free_pct(kv), 50.0)

    def test_old_kernel_without_memavailable(self):
        self.assertEqual(m.meminfo_free_pct(m.parse_meminfo(MEMINFO_OLD_KERNEL)), 30.0)

    def test_no_total_is_a_probe_error(self):
        with self.assertRaises(m.ProbeError):
            m.meminfo_free_pct(m.parse_meminfo('MemFree: 10 kB\n'))

    def test_linux_free_pct_reads_proc_meminfo(self):
        seen = []
        self.patch(IS_LINUX=True, _read_text=lambda p: seen.append(p) or MEMINFO)
        self.assertEqual(m.os_mem_free_pct(), 50.0)
        self.assertEqual(seen, ['/proc/meminfo'])

    def test_linux_free_pct_unreadable_is_a_probe_error(self):
        def boom(p):
            raise OSError(2, 'No such file')
        self.patch(IS_LINUX=True, _read_text=boom)
        with self.assertRaises(m.ProbeError):
            m.os_mem_free_pct()

    def test_fake_still_wins_over_the_os_probe(self):
        self.patch(IS_LINUX=True, _read_text=lambda p: self.fail('must not read %s' % p))
        os.environ['SLOT_FAKE_MEM_FREE_PCT'] = '42'
        self.addCleanup(os.environ.pop, 'SLOT_FAKE_MEM_FREE_PCT', None)
        self.assertEqual(m.probe_mem_free_pct(), 42.0)

    def test_swap_used_leaves_zram_out(self):
        # zram is compressed RAM: pages moved there do not mean the disk is being used
        head = 'Filename\t\t\t\tType\t\tSize\t\tUsed\t\tPriority\n'
        zram = '/dev/zram0                              partition\t8388604\t\t1239776\t\t100\n'
        disk = '/swapfile                               file\t\t16777212\t\t524288\t\t-1\n'
        for text, want in ((head + disk + zram, 512), (head + zram, 0), (head, 0)):
            self.patch(IS_LINUX=True, _read_text=lambda p, t=text: {'/proc/swaps': t}.get(p, MEMINFO))
            self.assertEqual(m.swap_used_mb(), want, text)

    def swap_with(self, swaps, meminfo):
        def read(path):
            if path != '/proc/swaps':
                return meminfo
            if swaps is None:
                raise OSError('no /proc/swaps')
            return swaps
        self.patch(IS_LINUX=True, _read_text=read)
        return m.swap_used_mb()

    def test_swap_used_leaves_zswap_out(self):
        # zswap keeps pages compressed in RAM, yet they count as Used on the swap device under it
        head = 'Filename Type Size Used Priority\n'
        disk = '/swapfile file 16777212 524288 -1\n'                     # 512 MB
        zram = '/dev/zram0 partition 8388604 1048576 100\n'              # 1024 MB
        for swaps, zswapped_kb, want in ((disk, 307200, 212), (disk, 9999999, 0),
                                         (disk + zram, 1048576, 512),    # all of it may sit on zram
                                         (disk + zram, 1150976, 412)):   # 100 MB more than zram holds
            got = self.swap_with(head + swaps, MEMINFO + 'Zswapped: %d kB\n' % zswapped_kb)
            self.assertEqual(got, want, (swaps, zswapped_kb))

    def test_swap_used_falls_back_to_meminfo(self):
        for swaps in (None, 'Filename Type Size Used Priority\n/dev/sda2 partition\n'):
            self.assertEqual(self.swap_with(swaps, MEMINFO), 1024, swaps)


class Psi(Restore):
    def test_parse(self):
        p = m.parse_psi(PSI_WARN)
        self.assertEqual(p['some']['avg10'], 23.5)
        self.assertEqual(p['full']['avg60'], 1.0)
        self.assertEqual(p['some']['total'], 99999999.0)

    def test_levels(self):
        self.assertEqual(m.psi_level(m.parse_psi(PSI_CALM)), 1)
        self.assertEqual(m.psi_level(m.parse_psi(PSI_WARN)), 2)
        self.assertEqual(m.psi_level(m.parse_psi(PSI_CRIT)), 4)
        self.assertEqual(m.psi_level(m.parse_psi(PSI_SOME_ONLY)), 2)

    def test_thresholds_from_env(self):
        os.environ['SLOT_PSI_WARN_SOME'] = '50'
        os.environ['SLOT_PSI_CRIT_FULL'] = '3'
        self.addCleanup(os.environ.pop, 'SLOT_PSI_WARN_SOME', None)
        self.addCleanup(os.environ.pop, 'SLOT_PSI_CRIT_FULL', None)
        self.assertEqual(m.psi_level(m.parse_psi(PSI_WARN)), 4)     # full 4.1 >= 3
        self.assertEqual(m.psi_level(m.parse_psi(PSI_SOME_ONLY)), 1)  # some 12 < 50

    def test_empty_psi_is_a_probe_error(self):
        with self.assertRaises(m.ProbeError):
            m.psi_level(m.parse_psi(''))

    def test_memavail_fallback_levels(self):
        self.assertEqual(m.memavail_level(50.0), 1)
        self.assertEqual(m.memavail_level(9.9), 2)
        self.assertEqual(m.memavail_level(4.0), 4)

    def test_linux_pressure_uses_psi(self):
        self.patch(IS_LINUX=True, _read_text=lambda p: {'/proc/pressure/memory': PSI_CRIT}[p])
        self.assertEqual(m.os_mem_pressure_raw(), '4')
        os.environ.pop('SLOT_FAKE_MEM_PRESSURE', None)
        self.assertEqual(m.probe_mem_pressure(), 4)

    def test_linux_pressure_without_psi_falls_back_to_memavailable(self):
        low = MEMINFO.replace('MemAvailable:    2002518', 'MemAvailable:     300000')   # 7.5%
        def read(p):
            if p == '/proc/pressure/memory':
                raise OSError(95, 'Operation not supported')   # psi=0 on the kernel command line
            return low
        self.patch(IS_LINUX=True, _read_text=read)
        self.assertEqual(m.os_mem_pressure_raw(), '2')

    def test_linux_pressure_nothing_readable_is_a_probe_error(self):
        def boom(p):
            raise OSError(2, 'No such file')
        self.patch(IS_LINUX=True, _read_text=boom)
        with self.assertRaises(m.ProbeError):
            m.os_mem_pressure_raw()


class ProcTable(Restore):
    def test_parse_proc_stat_odd_comm(self):
        comm, ppid, ticks, start, rss = m.parse_proc_stat(STAT)
        self.assertEqual((comm, ppid, ticks, start, rss), ('my (odd) proc', 4200, 300, 98765, 2048))

    def test_reaped_children_cpu_for_the_lowcpu_guard(self):
        stat = STAT.replace('250 50 0 0 ', '250 50 40 10 ')           # utime stime cutime cstime
        self.assertEqual(m.parse_reaped_ticks(stat), 50)
        d = tempfile.mkdtemp(dir=os.environ.get('TMPDIR'))
        os.makedirs(os.path.join(d, '4242'))
        with open(os.path.join(d, '4242', 'stat'), 'w') as f:
            f.write(stat)
        os.makedirs(os.path.join(d, '4300'))                          # ended mid-scan
        self.patch(IS_LINUX=True)
        self.assertEqual(m.cpu_stats(d), {4242: (4200, 0, 350 / float(os.sysconf('SC_CLK_TCK')))})

    def test_parse_cmdline(self):
        self.assertEqual(m.parse_cmdline(b'git\x00push\x00origin\x00x y\x00', 'git'), 'git push origin x y')
        self.assertEqual(m.parse_cmdline(b'', 'kworker/0:1'), '[kworker/0:1]')

    def test_parse_environ(self):
        env = m.parse_environ(b'CLAUDE_PID=123\x00PATH=/bin:/usr/bin\x00EQ=a=b\x00junk\x00\x00')
        self.assertEqual(env, {'CLAUDE_PID': '123', 'PATH': '/bin:/usr/bin', 'EQ': 'a=b'})

    def test_fmt_etime_matches_ps(self):
        self.assertEqual(m.fmt_etime(5), '00:05')
        self.assertEqual(m.fmt_etime(3725), '01:02:05')
        self.assertEqual(m.fmt_etime(90061), '1-01:01:01')
        self.assertEqual(m.fmt_etime(-3), '00:00')
        # and the existing cputime parser reads both styles back
        self.assertEqual(m.parse_cputime('1-01:01:01'), 90061)
        self.assertEqual(m.parse_cputime('0:01.50'), 1.5)    # BSD TIME

    def fixture_proc(self):
        d = tempfile.mkdtemp(dir=os.environ.get('TMPDIR'))
        tck = os.sysconf('SC_CLK_TCK')
        with open(os.path.join(d, 'uptime'), 'w') as f:
            f.write('%.2f 1.00\n' % (98765 / float(tck) + 3725.5))   # started 3725.5 s ago
        os.makedirs(os.path.join(d, '4242'))
        with open(os.path.join(d, '4242', 'stat'), 'w') as f:
            f.write(STAT)
        with open(os.path.join(d, '4242', 'cmdline'), 'wb') as f:
            f.write(b'python3\x00-m\x00pytest\x00')
        with open(os.path.join(d, '4242', 'environ'), 'wb') as f:
            f.write(b'CLAUDE_CODE_SESSION_ID=abcdef12-x\x00')
        os.makedirs(os.path.join(d, '4300'))                 # ended mid-scan: no stat file
        os.makedirs(os.path.join(d, 'self'))                 # not a pid
        with open(os.path.join(d, 'meminfo'), 'w') as f:
            f.write(MEMINFO)
        return d

    def test_linux_proc_rows_from_a_fixture_tree(self):
        d = self.fixture_proc()
        tck = float(os.sysconf('SC_CLK_TCK'))
        page_kb = os.sysconf('SC_PAGE_SIZE') // 1024
        rows = m.linux_proc_rows(d, with_cmd=True)
        self.assertEqual(rows, [(4242, 4200, 300 / tck, 2048 * page_kb, '01:02:05', 'python3 -m pytest')])
        self.assertEqual(m.linux_proc_rows(d), [(4242, 4200, 300 / tck, 2048 * page_kb, None, None)])

    def test_ps_table_and_proc_stats_map_the_linux_rows(self):
        rows = [(10, 1, 2.5, 4096, '00:07', 'git push')]
        self.patch(IS_LINUX=True, linux_proc_rows=lambda proc='/proc', with_cmd=False: rows)
        self.assertEqual(m.ps_table(), [(10, 1, '00:07', 'git push')])
        self.assertEqual(m.proc_stats(), {10: (1, 4096, 2.5)})

    def test_process_envs_linux(self):
        d = self.fixture_proc()
        self.patch(IS_LINUX=True)
        self.assertEqual(m.process_envs([4242, 4300], proc=d),
                         {4242: {'CLAUDE_CODE_SESSION_ID': 'abcdef12-x'}})


class Containers(Restore):
    def cg(self, root, rel, usec, current, inactive=None):
        d = os.path.join(root, rel)
        os.makedirs(d)
        with open(os.path.join(d, 'cpu.stat'), 'w') as f:
            f.write('usage_usec %d\nuser_usec 1\nsystem_usec 2\n' % usec)
        if current is not None:
            with open(os.path.join(d, 'memory.current'), 'w') as f:
                f.write('%d\n' % current)
        if inactive is not None:
            with open(os.path.join(d, 'memory.stat'), 'w') as f:
                f.write('anon 1\nfile 2\ninactive_file %d\nactive_file 5\n' % inactive)
        return d

    def fixture_cgroup(self):
        root = tempfile.mkdtemp(dir=os.environ.get('TMPDIR'))
        open(os.path.join(root, 'cgroup.controllers'), 'w').close()
        a = self.cg(root, 'system.slice/docker-aaa.scope', 2500000, 300 * 1024 * 1024, 100 * 1024 * 1024)
        b = self.cg(root, 'docker/bbb', 1000000, 50 * 1024 * 1024)
        c = self.cg(root, 'machine.slice/libpod-ccc.scope', 500000, 10 * 1024 * 1024)
        self.cg(root, 'machine.slice/libpod-conmon-ccc.scope', 9000000, 1024)       # monitor, not a container
        self.cg(root, 'system.slice/docker-broken.scope', 1, None)                  # no memory.current
        self.cg(root, 'system.slice/sshd.service', 7000000, 1024)                   # not a container
        open(os.path.join(root, 'docker', 'cgroup.procs'), 'w').close()            # a file, not a cgroup
        return root, a, b, c

    def test_parse_cpu_stat(self):
        self.assertEqual(m.parse_cpu_stat_usec('usage_usec 123\nuser_usec 100\n'), 123)
        with self.assertRaises(ValueError):
            m.parse_cpu_stat_usec('user_usec 100\n')

    def test_cgroup_container_usage(self):
        root, a, b, c = self.fixture_cgroup()
        got = m.cgroup_container_usage(root)
        self.assertEqual(got, {a: (2.5, 200 * 1024), b: (1.0, 50 * 1024), c: (0.5, 10 * 1024)})

    def test_no_containers_is_empty_not_an_error(self):
        root = tempfile.mkdtemp(dir=os.environ.get('TMPDIR'))
        open(os.path.join(root, 'cgroup.controllers'), 'w').close()
        self.assertEqual(m.cgroup_container_usage(root), {})
        self.assertEqual(m.linux_container_usage({}, root), {})
        self.assertEqual(m.cgroup_container_usage(os.path.join(root, 'missing')), {})

    def test_shim_trees_for_cgroup_v1(self):
        stats = {1: (0, 10, 1.0), 50: (1, 2000, 0.5), 51: (50, 30000, 7.0), 52: (51, 1000, 1.0),
                 60: (1, 999, 9.0)}
        comms = {50: 'containerd-shim', 51: 'postgres', 52: 'postgres', 60: 'sshd', 1: 'init'}
        got = m.shim_container_usage(stats, comm_of=comms.get)
        self.assertEqual(got, {('pid', 50): (0.5, 2000), ('pid', 51): (7.0, 30000), ('pid', 52): (1.0, 1000)})

    def test_dispatch_v2_vs_v1(self):
        root, a, _, _ = self.fixture_cgroup()
        self.patch(shim_container_usage=lambda stats, comm_of=None: {'shim': (1.0, 1)})
        self.assertIn(a, m.linux_container_usage({}, root))
        v1 = tempfile.mkdtemp(dir=os.environ.get('TMPDIR'))                 # no cgroup.controllers
        self.assertEqual(m.linux_container_usage({}, v1), {'shim': (1.0, 1)})

    def meter(self):
        class St(object):
            pass
        st = St()
        st.dir = tempfile.mkdtemp(dir=os.environ.get('TMPDIR'))
        return m.JobMeter(st, 1, 999999)

    def test_meter_linux_counter_survives_containers_coming_and_going(self):
        samples = iter([{'a': (10.0, 100)},
                        {'a': (12.0, 200), 'b': (3.0, 50)},     # b started since the last sample
                        {'b': (4.0, 60)},                       # a ended: its CPU must not go negative
                        {}])
        self.patch(IS_LINUX=True, linux_container_usage=lambda stats, root=None: next(samples))
        mt = self.meter()
        self.assertEqual(mt._vm_sample({}), (0.0, 100))
        self.assertEqual(mt._vm_sample({}), (5.0, 250))
        self.assertEqual(mt._vm_sample({}), (6.0, 60))
        self.assertEqual(mt._vm_sample({}), (6.0, 0))

    def test_meter_linux_probe_failure_reports_no_vm_data(self):
        def boom(stats, root=None):
            raise OSError('cgroupfs gone')
        self.patch(IS_LINUX=True, linux_container_usage=boom)
        self.assertEqual(self.meter()._vm_sample({}), (0.0, 0))

    def test_meter_macos_path_is_the_vm_process(self):
        self.patch(IS_LINUX=False)
        mt = self.meter()
        mt._vm_pids = lambda stats: [7, 8, 99]                 # 99 vanished between the two ps calls
        self.assertEqual(mt._vm_sample({7: (1, 1000, 3.0), 8: (1, 24, 1.5), 9: (1, 5, 5.0)}), (4.5, 1024))


class KeepAwake(Restore):
    def test_linux_needs_systemd(self):
        has = lambda name: '/usr/bin/' + name
        self.assertEqual(m.keep_awake_cmd('linux', 42, has, systemd_booted=True)[0], 'systemd-inhibit')
        self.assertIsNone(m.keep_awake_cmd('linux', 42, has, systemd_booted=False))
        self.assertEqual(m.keep_awake_cmd('darwin', 42, has, systemd_booted=False),
                         ['caffeinate', '-i', '-w', '42'])

    def test_failed_inhibitor_is_not_claimed_on_linux(self):
        class P(object):
            def __init__(self, rc):
                self.rc = rc

            def poll(self):
                return self.rc
        self.patch(IS_LINUX=True)
        self.assertTrue(m.keep_awake_failed(P(1)))       # could not reach logind / polkit refused
        self.assertFalse(m.keep_awake_failed(P(0)))      # the watched job ended first
        self.assertFalse(m.keep_awake_failed(P(-15)))    # we terminated it
        self.assertFalse(m.keep_awake_failed(P(None)))
        self.assertFalse(m.keep_awake_failed(None))
        self.patch(IS_LINUX=False)
        self.assertFalse(m.keep_awake_failed(P(1)))      # macOS record unchanged


class Platform(unittest.TestCase):
    def run_as(self, prelude):
        code = 'import runpy, sys\n%s\nsys.argv = ["slot", "status"]\nrunpy.run_path(%r, run_name="__main__")\n' % (
            prelude, SLOT)
        return subprocess.run([sys.executable, '-c', code], capture_output=True, text=True, timeout=30,
                              env=dict(os.environ, SLOT_STATE_DIR=tempfile.mkdtemp(dir=os.environ.get('TMPDIR'))))

    def test_windows_fails_fast(self):
        p = self.run_as('sys.platform = "win32"')
        self.assertEqual(p.returncode, 70, p.stderr)
        self.assertIn('slot needs macOS or Linux', p.stderr)

    def test_no_fcntl_fails_fast(self):
        p = self.run_as('sys.modules["fcntl"] = None')
        self.assertEqual(p.returncode, 70, p.stderr)
        self.assertIn('slot needs macOS or Linux', p.stderr)

    def test_cpu_cores(self):
        n = m.cpu_cores()
        self.assertGreaterEqual(n, 1)
        if sys.platform.startswith('linux'):
            self.assertEqual(n, len(os.sched_getaffinity(0)))
        else:
            self.assertEqual(n, os.cpu_count())


@unittest.skipUnless(sys.platform.startswith('linux'), 'real /proc probes: Linux only')
class RealLinux(unittest.TestCase):
    def test_free_pct_and_pressure(self):
        self.assertTrue(0 < m.os_mem_free_pct() <= 100)
        self.assertIn(m.probe_mem_pressure(), (1, 2, 4))
        self.assertIsNotNone(m.swap_used_mb())

    def test_ps_table_sees_this_process(self):
        rows = dict((r[0], r) for r in m.ps_table())
        me = rows[os.getpid()]
        self.assertEqual(me[1], os.getppid())
        self.assertIn('python', me[3])
        self.assertRegex(me[2], r'^(\d+-)?(\d\d:)?\d\d:\d\d$')
        stats = m.proc_stats()
        self.assertGreater(stats[os.getpid()][1], 1000)          # rss kB
        self.assertGreater(stats[os.getpid()][2], 0.0)           # cpu s

    def test_process_envs_of_a_child(self):
        # Wait until the child runs: before its exec, /proc/<pid>/environ is still the parent's.
        p = subprocess.Popen([sys.executable, '-c', "import time; print('up', flush=True); time.sleep(30)"],
                             stdout=subprocess.PIPE, env=dict(os.environ, CLAUDE_PID='31337'))
        p.stdout.readline()
        try:
            self.assertEqual(m.process_envs([p.pid])[p.pid].get('CLAUDE_PID'), '31337')
        finally:
            p.kill(); p.wait(); p.stdout.close()

    def test_container_probe_never_raises(self):
        self.assertIsInstance(m.linux_container_usage(m.proc_stats()), dict)


@unittest.skipUnless(sys.platform == 'darwin', 'real macOS probes')
class RealMac(unittest.TestCase):
    def test_free_pct_and_pressure(self):
        self.assertTrue(0 <= m.os_mem_free_pct() <= 100)
        self.assertIn(int(m.os_mem_pressure_raw()), (1, 2, 4))
        self.assertIsNotNone(m.swap_used_mb())

    def test_ps_table_sees_this_process(self):
        rows = dict((r[0], r) for r in m.ps_table())
        self.assertEqual(rows[os.getpid()][1], os.getppid())


if __name__ == '__main__':
    unittest.main()

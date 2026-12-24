"""/slot:install-cli (scripts/install-cli): the launcher and link it writes in the home folder.

Every test uses its own HOME and its own fake plugin cache.
Run: python3 -m unittest test_install_cli"""
import os, shutil, subprocess, sys, tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
SCRIPT = os.path.join(os.path.dirname(HERE), 'scripts', 'install-cli')


class InstallCli(unittest.TestCase):
    def setUp(self):
        self.base = tempfile.mkdtemp(dir=os.environ.get('TMPDIR'))
        self.home = os.path.join(self.base, 'home with space')
        os.makedirs(self.home)
        self.versions = os.path.join(self.home, '.claude', 'plugins', 'cache', 'claude-slot', 'slot')
        self.launcher = os.path.join(self.home, '.claude', 'bin', 'slot')
        self.local_bin = os.path.join(self.home, '.local', 'bin')
        self.link = os.path.join(self.local_bin, 'slot')

    def tearDown(self):
        shutil.rmtree(self.base, ignore_errors=True)

    def plugin(self, version, root=None):
        """A fake plugin folder whose slot prints its version and arguments."""
        root = root or os.path.join(self.versions, version)
        os.makedirs(os.path.join(root, 'bin'))
        slot = os.path.join(root, 'bin', 'slot')
        with open(slot, 'w') as f:
            f.write('#!/bin/sh\necho "%s $*"\n' % version)
        os.chmod(slot, 0o755)
        return root

    def install(self, root, on_path=True, path=None):
        extra = path or (self.local_bin if on_path else '')
        path = os.pathsep.join(p for p in (extra, '/usr/bin', '/bin') if p)
        return subprocess.run([sys.executable, SCRIPT, root], env={'HOME': self.home, 'PATH': path},
                              capture_output=True, text=True, timeout=30)

    def run_slot(self, path):
        return subprocess.run([path, 'status', 'a b'], env={'HOME': self.home, 'PATH': '/usr/bin:/bin'},
                              capture_output=True, text=True, timeout=30)

    def test_launcher_and_link_run_the_newest_version(self):
        root = self.plugin('0.4.9')
        r = self.install(root)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn('run: slot status', r.stdout)
        self.assertEqual(os.readlink(self.link), self.launcher)
        self.assertEqual(self.run_slot(self.link).stdout, '0.4.9 status a b\n')
        self.plugin('0.4.10')                                    # an update: no second install needed
        self.assertEqual(self.run_slot(self.launcher).stdout, '0.4.10 status a b\n')

    def test_second_run_changes_nothing(self):
        root = self.plugin('1.0.0')
        self.install(root)
        r = self.install(root)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(r.stdout.count(': unchanged'), 2, r.stdout)

    def test_a_file_it_did_not_write_is_left_alone(self):
        root = self.plugin('1.0.0')
        os.makedirs(os.path.dirname(self.launcher))
        with open(self.launcher, 'w') as f:
            f.write('#!/bin/sh\necho mine\n')
        r = self.install(root)
        self.assertEqual(r.returncode, 1, r.stdout)
        with open(self.launcher) as f:
            self.assertEqual(f.read(), '#!/bin/sh\necho mine\n')
        self.assertFalse(os.path.lexists(self.link))

    def test_another_slot_in_local_bin_is_left_alone(self):
        root = self.plugin('1.0.0')
        os.makedirs(self.local_bin)
        os.symlink('/somewhere/else', self.link)
        r = self.install(root)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(os.readlink(self.link), '/somewhere/else')
        self.assertIn('~/.claude/bin/slot status', r.stdout)

    def test_says_when_local_bin_is_not_on_path(self):
        r = self.install(self.plugin('1.0.0'), on_path=False)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn('export PATH="$HOME/.local/bin:$PATH"', r.stdout)

    def test_a_folder_outside_the_cache_is_run_as_it_is(self):
        root = self.plugin('dev', root=os.path.join(self.base, 'check out', 'slot'))
        self.install(root)
        self.assertEqual(self.run_slot(self.launcher).stdout, 'dev status a b\n')

    def other_slot(self, folder):
        os.makedirs(folder)
        path = os.path.join(folder, 'slot')
        with open(path, 'w') as f:
            f.write('#!/bin/sh\necho other\n')
        os.chmod(path, 0o755)

    def test_an_edited_launcher_is_left_alone(self):
        root = self.plugin('1.0.0')
        self.install(root)
        with open(self.launcher) as f:
            edited = f.read().replace('exec "$s"', 'export SLOT_GUARD=deny\nexec "$s"')
        with open(self.launcher, 'w') as f:
            f.write(edited)
        r = self.install(root)
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        with open(self.launcher) as f:
            self.assertEqual(f.read(), edited)

    def test_no_link_when_another_slot_is_on_path(self):
        root = self.plugin('1.0.0')
        other = os.path.join(self.home, 'opt', 'bin')
        self.other_slot(other)
        for extra in (self.local_bin + os.pathsep + other, other + os.pathsep + self.local_bin):
            r = self.install(root, path=extra)
            self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
            self.assertFalse(os.path.lexists(self.link))
            self.assertIn('~/opt/bin/slot', r.stdout)
            self.assertNotIn('run: slot status', r.stdout)

    def test_the_plugin_bin_on_path_is_not_another_slot(self):
        old, new = self.plugin('1.0.0'), self.plugin('1.0.1')
        r = self.install(new, path=os.path.join(old, 'bin') + os.pathsep + self.local_bin)
        self.assertEqual(os.readlink(self.link), self.launcher, r.stdout)

    def test_a_version_marked_orphaned_is_not_run(self):
        root = self.plugin('0.4.3')
        newer = self.plugin('0.5.0')
        self.install(root)
        open(os.path.join(newer, '.orphaned_at'), 'w').close()      # rolled back
        self.assertEqual(self.run_slot(self.launcher).stdout, '0.4.3 status a b\n')
        open(os.path.join(root, '.orphaned_at'), 'w').close()       # uninstalled
        r = self.run_slot(self.launcher)
        self.assertEqual(r.returncode, 70, r.stdout + r.stderr)
        self.assertIn('not installed', r.stderr)

    def test_a_moved_plugin_cache_still_follows_updates(self):
        self.versions = os.path.join(self.home, 'shared', 'cache', 'claude-slot', 'slot')
        self.install(self.plugin('1.0.0'))
        self.plugin('1.0.1')
        self.assertEqual(self.run_slot(self.launcher).stdout, '1.0.1 status a b\n')

    def test_local_bin_that_is_not_a_folder(self):
        os.makedirs(os.path.dirname(self.local_bin))
        open(self.local_bin, 'w').close()
        r = self.install(self.plugin('1.0.0'))
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(r.stderr, '')
        self.assertIn('Could not create ~/.local/bin/slot', r.stdout)


if __name__ == '__main__':
    unittest.main()

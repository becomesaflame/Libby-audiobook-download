"""Tests for scheduled one-shot runs: libby-start.sh --once, the systemd timer, the cron example."""
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import unittest

REPO = os.path.dirname(os.path.abspath(__file__))
SCRIPT = os.path.join(REPO, 'scripts', 'libby-start.sh')


def read(*parts):
    with open(os.path.join(REPO, *parts)) as handle:
        return handle.read()


def directives(text):
    """KEY=VALUE lines of a unit or env-style file, comments left out."""
    out = []
    for line in text.splitlines():
        line = line.strip()
        if line and not line.startswith('#') and '=' in line:
            key, value = line.split('=', 1)
            out.append((key.strip(), value.strip()))
    return out


class TestDeployFiles(unittest.TestCase):
    def test_scripts_pass_bash_syntax_check(self):
        if not shutil.which('bash'):
            self.skipTest('needs bash')
        for name in sorted(os.listdir(os.path.join(REPO, 'scripts'))):
            if name.endswith('.sh'):
                done = subprocess.run(['bash', '-n', os.path.join(REPO, 'scripts', name)],
                                      capture_output=True, text=True, timeout=30)
                self.assertEqual(done.returncode, 0, f'{name}: {done.stderr}')

    def test_systemd_service_is_oneshot_once(self):
        unit = directives(read('deploy', 'systemd', 'libby-downloader.service'))
        self.assertIn(('Type', 'oneshot'), unit)
        starts = [v for k, v in unit if k == 'ExecStart']
        self.assertEqual(len(starts), 1)
        self.assertTrue(starts[0].endswith('/scripts/libby-start.sh --once'), starts)
        self.assertIn(('TimeoutStartSec', 'infinity'), unit)
        self.assertNotIn('Restart', [k for k, _ in unit])
        self.assertNotIn('StandardOutput', [k for k, _ in unit])
        self.assertNotIn('StandardError', [k for k, _ in unit])
        self.assertIn('must be an account that can read AND write', read('deploy', 'systemd', 'libby-downloader.service'))

    def test_systemd_timer_every_six_hours_and_persistent(self):
        timer = directives(read('deploy', 'systemd', 'libby-downloader.timer'))
        self.assertIn(('OnCalendar', '*-*-* 00/6:00:00'), timer)
        self.assertIn(('Persistent', 'true'), timer)
        self.assertTrue(any(k == 'RandomizedDelaySec' for k, _ in timer))
        self.assertIn(('Unit', 'libby-downloader.service'), timer)
        self.assertIn(('WantedBy', 'timers.target'), timer)

    def test_loop_unit_is_kept_under_its_own_name(self):
        unit = directives(read('deploy', 'systemd', 'libby-downloader-loop.service'))
        self.assertIn(('Type', 'simple'), unit)
        self.assertTrue(any(k == 'ExecStart' and v.endswith('--foreground') for k, v in unit))
        self.assertTrue(any(k == 'ExecStop' and v.endswith('--stop') for k, v in unit))

    def test_cron_example_runs_once_every_six_hours(self):
        lines = [l.strip() for l in read('deploy', 'cron', 'libby-downloader.cron').splitlines()
                 if l.strip() and not l.strip().startswith('#')]
        jobs = [l for l in lines if not l.startswith('SHELL=')]
        self.assertEqual(len(jobs), 1, lines)
        self.assertRegex(jobs[0], r'^0 \*/6 \* \* \* /\S+/scripts/libby-start\.sh --once\b')

    def test_units_verify_with_systemd_analyze(self):
        if not shutil.which('systemd-analyze'):
            self.skipTest('needs systemd-analyze')
        with tempfile.TemporaryDirectory() as tmp:
            paths = []
            for name in ('libby-downloader.service', 'libby-downloader.timer', 'libby-downloader-loop.service'):
                text = read('deploy', 'systemd', name).replace('/path/to/Libby-audiobook-download', REPO)
                path = os.path.join(tmp, name)
                with open(path, 'w') as handle:
                    handle.write(text)
                paths.append(path)
            done = subprocess.run(['systemd-analyze', 'verify'] + paths, capture_output=True, text=True, timeout=60)
            noise = [l for l in done.stderr.splitlines() if 'libby' in l.lower()]
            self.assertEqual(noise, [], done.stderr)

    def test_readme_makes_timer_and_cron_the_default(self):
        readme = read('README.md')
        self.assertIn('## Scheduling', readme)
        self.assertIn('deploy/systemd/libby-downloader.timer', readme)
        self.assertIn('deploy/cron/libby-downloader.cron', readme)
        self.assertIn('libby-start.sh --once', readme)
        self.assertIn('--ensure', readme)
        self.assertIn('--foreground', readme)
        self.assertNotIn('## Quick start on a managed bot environment', readme)

    def test_help_lists_once(self):
        if not shutil.which('bash'):
            self.skipTest('needs bash')
        done = subprocess.run(['bash', SCRIPT, '--help'], capture_output=True, text=True, timeout=30)
        self.assertEqual(done.returncode, 0)
        self.assertIn('--once', done.stdout)
        self.assertIn('--foreground', done.stdout)
        self.assertIn('--ensure', done.stdout)


def alive(pid):
    try:
        os.kill(pid, 0)
    except OSError:
        return False
    try:
        with open(f'/proc/{pid}/status') as handle:
            return not any(l.startswith('State:') and 'Z' in l for l in handle)
    except OSError:
        return False


def holds_lock_file(pid, lock_path):
    """True if any open descriptor of pid points at lock_path."""
    try:
        fds = os.listdir(f'/proc/{pid}/fd')
    except OSError:
        return False
    for fd in fds:
        try:
            if os.path.realpath(f'/proc/{pid}/fd/{fd}') == os.path.realpath(lock_path):
                return True
        except OSError:
            pass
    return False


@unittest.skipUnless(shutil.which('bash') and shutil.which('flock') and shutil.which('pgrep'),
                     'needs bash, flock and pgrep')
class TestOnceMode(unittest.TestCase):
    """libby-start.sh --once with a fake pass, a fake Xvfb and a fake copy hook."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.home = self.tmp.name
        os.makedirs(os.path.join(self.home, 'locks'))
        self.bin = os.path.join(self.home, 'bin')
        os.makedirs(self.bin)
        # A stand-in Xvfb: records its pid and whether it inherited the run lock, then waits.
        xvfb = os.path.join(self.bin, 'Xvfb')
        with open(xvfb, 'w') as handle:
            handle.write('#!/usr/bin/env bash\n'
                         'lock="$LIBBY_HOME/libby-run.lock"\n'
                         'held=no\n'
                         'for fd in /proc/$$/fd/*; do\n'
                         '  [[ "$(readlink "$fd" 2>/dev/null)" == "$lock" ]] && held=yes\n'
                         'done\n'
                         'echo "$$ $held" >"$LIBBY_HOME/xvfb.info"\n'
                         'exec sleep 300\n')
        os.chmod(xvfb, 0o755)
        self.fake_pass = os.path.join(self.home, 'fake_pass.py')
        self.env = dict(os.environ,
                        PATH=self.bin + os.pathsep + os.environ.get('PATH', ''),
                        LIBBY_REPO=self.home, LIBBY_HOME=self.home, LIBBY_PASS_PY=self.fake_pass,
                        LIBBY_PYTHON=sys.executable, LIBBY_SKIP_ENSURE_ENV='1', LIBBY_XVFB='1',
                        LIBBY_DISPLAY=':97', LIBBY_KILL_GRACE='3',
                        LIBBY_ENV_FILE=os.path.join(self.home, 'none.env'))
        for key in ('LIBBY_RSYNC_TARGET', 'LIBBY_PUSH_HOST', 'LIBBY_PUSH_DEST'):
            self.env.pop(key, None)
        self.procs = []
        self.addCleanup(self.cleanup_procs)

    def cleanup_procs(self):
        pids = [p.pid for p in self.procs]
        for name in ('pass.pids', 'xvfb.info'):
            path = os.path.join(self.home, name)
            if os.path.exists(path):
                pids += [int(x) for x in open(path).read().split() if x.isdigit()]
        for pid in pids:
            try:
                os.kill(pid, signal.SIGKILL)
            except OSError:
                pass
        for p in self.procs:
            try:
                p.wait(timeout=5)
            except Exception:
                pass

    def write_pass(self, body):
        with open(self.fake_pass, 'w') as handle:
            handle.write('import os, subprocess, sys, time\n'
                         'home = os.environ["LIBBY_HOME"]\n'
                         'lock = os.path.join(home, "libby-run.lock")\n'
                         'held = any(os.path.realpath("/proc/self/fd/" + fd) == lock\n'
                         '           for fd in os.listdir("/proc/self/fd")\n'
                         '           if os.path.exists("/proc/self/fd/" + fd))\n'
                         'open(os.path.join(home, "pass.started"), "a").write("%d %s\\n" % (os.getpid(), held))\n'
                         + body)

    def run_once(self, timeout=60, env=None):
        return subprocess.run(['bash', SCRIPT, '--once'], env=env or self.env,
                              capture_output=True, text=True, timeout=timeout)

    def lock_is_free(self):
        lock = os.path.join(self.home, 'libby-run.lock')
        if not os.path.exists(lock):
            return True
        return subprocess.run(['flock', '-n', lock, 'true'], timeout=10).returncode == 0

    def wait_for(self, name, seconds=15):
        path = os.path.join(self.home, name)
        for _ in range(int(seconds * 10)):
            if os.path.exists(path) and open(path).read().strip():
                return path
            time.sleep(0.1)
        self.fail(f'{name} did not appear')

    def test_once_runs_one_pass_and_returns_its_exit_code(self):
        self.write_pass('sys.exit(0)\n')
        done = self.run_once()
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        self.assertIn('sync pass start', done.stdout)
        self.assertIn('sync pass exit 0', done.stdout)
        self.assertEqual(len(open(os.path.join(self.home, 'pass.started')).read().splitlines()), 1)
        self.assertFalse(os.path.exists(os.path.join(self.home, 'libby-start.pid')))
        self.assertTrue(self.lock_is_free())

    def test_once_passes_a_failure_exit_code_through_and_does_not_sleep(self):
        self.write_pass('sys.exit(3)\n')
        started = time.time()
        done = self.run_once()
        self.assertEqual(done.returncode, 3, done.stdout + done.stderr)
        self.assertLess(time.time() - started, 30)
        self.assertEqual(len(open(os.path.join(self.home, 'pass.started')).read().splitlines()), 1)

    def test_xvfb_started_by_once_does_not_hold_the_lock_and_is_stopped_afterwards(self):
        self.write_pass('sys.exit(0)\n')
        done = self.run_once()
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        xvfb_pid, held = open(self.wait_for('xvfb.info')).read().split()
        self.assertEqual(held, 'no', 'Xvfb inherited the run lock')
        _, pass_held = open(os.path.join(self.home, 'pass.started')).read().split()
        self.assertEqual(pass_held, 'False', 'the pass inherited the run lock')
        for _ in range(50):
            if not alive(int(xvfb_pid)):
                break
            time.sleep(0.1)
        self.assertFalse(alive(int(xvfb_pid)), 'Xvfb left running after --once')
        self.assertFalse(os.path.exists(os.path.join(self.home, 'xvfb.pid')))
        self.assertTrue(self.lock_is_free())

    def test_an_xvfb_that_was_already_running_is_left_alone(self):
        self.write_pass('sys.exit(0)\n')
        other = subprocess.Popen(['sleep', '300'])
        self.procs.append(other)
        with open(os.path.join(self.home, 'xvfb.pid'), 'w') as handle:
            handle.write(str(other.pid))
        done = self.run_once()
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        self.assertFalse(os.path.exists(os.path.join(self.home, 'xvfb.info')), 'started a second Xvfb')
        self.assertTrue(alive(other.pid))
        self.assertTrue(os.path.exists(os.path.join(self.home, 'xvfb.pid')))

    def test_overlapping_once_runs_skip_cleanly(self):
        self.write_pass('time.sleep(300)\n')
        first = subprocess.Popen(['bash', SCRIPT, '--once'], env=self.env,
                                 stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        self.procs.append(first)
        self.wait_for('pass.started')
        second = self.run_once(timeout=30)
        self.assertEqual(second.returncode, 0, second.stdout + second.stderr)
        self.assertIn('skipping this pass', second.stdout)
        self.assertEqual(len(open(os.path.join(self.home, 'pass.started')).read().splitlines()), 1)
        ensure = subprocess.run(['bash', SCRIPT, '--ensure'], env=self.env, capture_output=True, text=True, timeout=30)
        self.assertEqual(ensure.returncode, 0, ensure.stderr)
        self.assertIn('--once pass is running', ensure.stdout)
        self.assertFalse(os.path.exists(os.path.join(self.home, 'logs', 'libby-start.log')))
        first.send_signal(signal.SIGTERM)
        first.communicate(timeout=30)
        self.assertTrue(self.lock_is_free())
        self.write_pass('sys.exit(0)\n')
        third = self.run_once()
        self.assertEqual(third.returncode, 0, third.stdout + third.stderr)
        self.assertEqual(len(open(os.path.join(self.home, 'pass.started')).read().splitlines()), 2)

    def test_stop_ends_a_once_pass_its_child_and_releases_claims(self):
        self.write_pass('child = subprocess.Popen(["sleep", "300"])\n'
                        'open(os.path.join(home, "locks", "sync-%d-book.claim" % os.getpid()), "w").write("{}")\n'
                        'open(os.path.join(home, "pass.pids"), "w").write("%d %d" % (os.getpid(), child.pid))\n'
                        'time.sleep(300)\n')
        once = subprocess.Popen(['bash', SCRIPT, '--once'], env=self.env,
                                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        self.procs.append(once)
        pass_pid, child_pid = (int(p) for p in open(self.wait_for('pass.pids')).read().split())
        xvfb_pid = int(open(self.wait_for('xvfb.info')).read().split()[0])
        done = subprocess.run(['bash', SCRIPT, '--stop'], env=self.env, capture_output=True, text=True, timeout=60)
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertIn('stopped libby-start', done.stdout)
        once.wait(timeout=15)
        for _ in range(60):
            if not any(alive(p) for p in (pass_pid, child_pid, xvfb_pid)):
                break
            time.sleep(0.1)
        self.assertFalse(alive(pass_pid), 'pass still running')
        self.assertFalse(alive(child_pid), 'pass child still running')
        self.assertFalse(alive(xvfb_pid), 'Xvfb still running')
        self.assertEqual([n for n in os.listdir(os.path.join(self.home, 'locks')) if n.endswith('.claim')], [])
        self.assertFalse(os.path.exists(os.path.join(self.home, 'libby-start.pid')))
        self.assertTrue(self.lock_is_free())

    def test_push_hook_runs_after_the_pass_when_configured(self):
        self.write_pass('sys.exit(0)\n')
        # push_done.sh is found relative to the repo, so point LIBBY_REPO at a copy with a fake hook.
        fake_repo = os.path.join(self.home, 'repo')
        shutil.copytree(os.path.join(REPO, 'scripts'), os.path.join(fake_repo, 'scripts'))
        with open(os.path.join(fake_repo, 'scripts', 'push_done.sh'), 'w') as handle:
            handle.write('#!/usr/bin/env bash\n'
                         'held=no\n'
                         'for fd in /proc/$$/fd/*; do\n'
                         '  [[ "$(readlink "$fd" 2>/dev/null)" == "$LIBBY_HOME/libby-run.lock" ]] && held=yes\n'
                         'done\n'
                         'echo "pushed $held" >>"$LIBBY_HOME/push.calls"\n')
        env = dict(self.env, LIBBY_REPO=fake_repo, LIBBY_RSYNC_TARGET=os.path.join(self.home, 'dest'))
        done = self.run_once(env=env)
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        self.assertEqual(open(os.path.join(self.home, 'push.calls')).read().split(), ['pushed', 'no'])

    def test_the_loop_still_runs_and_holds_the_lock_against_once(self):
        self.write_pass('time.sleep(300)\n')
        env = dict(self.env, LIBBY_XVFB='0', DISPLAY=':0')
        loop = subprocess.Popen(['bash', SCRIPT, '--foreground'], env=env,
                                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        self.procs.append(loop)
        self.wait_for('pass.started')
        self.assertFalse(self.lock_is_free(), 'the loop does not hold the run lock')
        done = self.run_once(env=env)
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        self.assertIn('skipping this pass', done.stdout)
        second = subprocess.run(['bash', SCRIPT, '--foreground'], env=env, capture_output=True, text=True, timeout=30)
        self.assertNotEqual(second.returncode, 0)
        self.assertIn('not starting a second one', second.stdout)
        stop = subprocess.run(['bash', SCRIPT, '--stop'], env=env, capture_output=True, text=True, timeout=60)
        self.assertEqual(stop.returncode, 0, stop.stderr)
        loop.wait(timeout=15)
        self.assertTrue(self.lock_is_free())


if __name__ == '__main__':
    unittest.main()

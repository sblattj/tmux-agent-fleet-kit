"""Check that unsupported Python is refused before touching a scratch install."""
import errno
import hashlib
import os
from pathlib import Path
import shlex
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import time
import unittest


ROOT = Path(__file__).resolve().parents[1]


def snapshot(root):
    files = {}
    for path in root.rglob("*"):
        info = path.lstat()
        if path.is_symlink():
            contents = os.readlink(path)
        elif path.is_file():
            contents = hashlib.sha256(path.read_bytes()).hexdigest()
        else:
            contents = None
        files[path.relative_to(root)] = (stat.S_IMODE(info.st_mode), contents)
    return files


class PythonMinimum(unittest.TestCase):
    def test_refuses_before_writes(self):
        # CI can use a version-reporting stub. The release probe passes a real 3.8.
        old_python = os.environ.get("FLEET_TEST_OLD_PYTHON")
        bash = shutil.which("bash")
        with tempfile.TemporaryDirectory(prefix="fleet-test-python-") as directory:
            scratch = Path(directory).resolve()
            kit = scratch / "kit"
            kit.mkdir()
            for name in ("bin", "install", "lib"):
                shutil.copytree(ROOT / name, kit / name, symlinks=True,
                                ignore=shutil.ignore_patterns("__pycache__"))
            for name in ("VERSION", "bootstrap.sh"):
                shutil.copyfile(ROOT / name, kit / name)
            for name in ("home", "state", "prefix", "tmp", "path"):
                (scratch / name).mkdir()
            (scratch / "prefix" / "bin").mkdir()
            (scratch / "prefix" / "bin" / "fleet").symlink_to(kit / "bin/fleet")
            (scratch / "state" / "roster.json").write_text("{}\n")
            (scratch / "home" / "AGENTS.md").write_text("existing instructions\n")

            # Prevent fallback to a system Python, real CLIs, network or tmux.
            path = scratch / "path"
            for tool in ("bash", "date", "dirname", "readlink", "sed"):
                (path / tool).symlink_to(shutil.which(tool))
            python = path / "python3"
            env = {
                "HOME": str(scratch / "home"),
                "FLEET_STATE": str(scratch / "state"),
                "FLEET_PREFIX": str(scratch / "prefix"),
                "FLEET_NO_DESKS": "1",
                "FLEET_BOOTSTRAP_OS": "Linux",
                "TMPDIR": str(scratch / "tmp"),
                "PATH": str(path),
            }
            commands = [
                (f"install/{cli}.sh", "--no-desks")
                for cli in ("agy", "claude", "codex", "kiro", "opencode")
            ] + [
                ("install/kiro-lane-home.sh", str(scratch / "lane-home"), "worker"),
                ("bin/fleet", "rules", "refresh", "--rules-scope", "lanes"),
                ("bin/fleet", "uninstall"),
                ("bin/fleet", "update"),
                ("bin/fleet", "update", "--check"),
                ("bin/fleet", "update", "--dry-run"),
                ("bin/fleet", "doctor", "install"),
                ("bin/fleet", "bootstrap", "--no-desks"),
                ("bootstrap.sh", "--no-desks"),
            ]
            for kind, error in (
                ("missing", "python3 is missing from PATH"),
                ("broken", f"python3 at {python} could not report its version"),
                ("invalid output", f"python3 at {python} could not report its version"),
                ("old", f"python3 at {python} is Python 3.8.20"),
            ):
                if kind == "old" and old_python:
                    python.symlink_to(old_python)
                elif kind != "missing":
                    body = {
                        "broken": "echo 'developer tools are missing' >&2; exit 1",
                        "invalid output": "echo unexpected",
                        "old": self.version_stub((3, 8, 20)),
                    }[kind]
                    python.write_text(f"#!/bin/sh\n{body}\n")
                    python.chmod(0o755)
                before = snapshot(scratch)
                for command in commands:
                    with self.subTest(kind=kind, command=command):
                        exe, *args = command
                        result = subprocess.run(
                            [bash, kit / exe, *args], cwd=kit, env=env,
                            capture_output=True, text=True, timeout=60,
                        )
                        self.assertEqual(snapshot(scratch), before, command)
                        self.assertEqual(result.returncode, 1, result)
                        self.assertIn(error, result.stderr)
                        self.assertIn("Python 3.9 or newer is required", result.stderr)
                        if kind == "broken":
                            self.assertNotIn("developer tools are missing", result.stderr)
                        if args and args[0] == "update":
                            self.assertIn("nothing changed", result.stderr)
                        else:
                            self.assertTrue(result.stderr.startswith("FAIL "), result)
                with self.subTest(kind=kind, command="piped bootstrap"):
                    result = subprocess.run(
                        [bash], cwd=kit, env=env, input=(kit / "bootstrap.sh").read_text(),
                        capture_output=True, text=True, timeout=60,
                    )
                    self.assertEqual(snapshot(scratch), before)
                    self.assertEqual(result.returncode, 1, result)
                    self.assertIn(error, result.stderr)
                if kind != "missing":
                    python.unlink()

    @staticmethod
    def version_stub(version):
        patch = shlex.quote(f"import sys; sys.version_info = {version!r}; exec(sys.argv.pop(1))")
        return f'shift 2; exec {shlex.quote(sys.executable)} -B -c {patch} "$@"'

    def test_supported_versions(self):
        with tempfile.TemporaryDirectory(prefix="fleet-test-python-path-") as directory:
            python = Path(directory) / "python3"
            env = dict(os.environ, PATH=directory + os.pathsep + os.environ["PATH"])
            for version in ((3, 9, 6), (3, 10, 0)):
                with self.subTest(version=version):
                    # A working but slow shim is a different case from no response.
                    delay = 12 if version == (3, 9, 6) else 0
                    python.write_text(f"#!/bin/sh\nsleep {delay}\necho 'startup warning' >&2\n"
                                      + self.version_stub(version) + "\n")
                    python.chmod(0o755)
                    result = subprocess.run(
                        ["/bin/bash", "-c", '. "$1"; fleet_python_check', "_", ROOT / "bootstrap.sh"],
                        env=env, capture_output=True, text=True, timeout=60,
                    )
                    self.assertEqual(result.returncode, 0, result)
                    self.assertEqual(result.stderr, "")

    def test_environment_does_not_interfere_with_the_version_probe(self):
        with tempfile.TemporaryDirectory(prefix="fleet-test-python-environment-") as directory:
            path = Path(directory)
            for tool in ("cat", "head", "mkfifo", "mktemp", "rm", "sleep"):
                (path / tool).symlink_to(shutil.which(tool))
            (path / "python3").symlink_to(sys.executable)
            perl = path / "perl"
            env = dict(os.environ, PATH=directory, LC_ALL="C")
            command = ["/bin/bash", "-c", '. "$1"; fleet_python_check', "_", ROOT / "bootstrap.sh"]
            for kind, probe in (
                ("missing", None),
                ("fails", "exit 1"),
                ("noisy", "echo 'Perl startup noise' >&2; exec /usr/bin/perl \"$@\""),
                ("hangs", "sleep 3; exit 1"),
            ):
                with self.subTest(perl=kind):
                    if probe:
                        perl.write_text("#!/bin/sh\n" + probe + "\n")
                        perl.chmod(0o755)
                    result = subprocess.run(command, env=env, capture_output=True,
                                            text=True, timeout=45, start_new_session=True)
                    self.assertEqual(result.returncode, 0, result)
                    self.assertEqual(result.stdout + result.stderr, "")
            for variable in ("LANG", "LC_ALL", "LC_CTYPE"):
                with self.subTest(locale=variable):
                    locale_env = {key: value for key, value in os.environ.items()
                                  if key != "LANG" and not key.startswith("LC_")}
                    locale_env[variable] = "fleet_TEST.UTF-8"
                    result = subprocess.run(command, env=locale_env, capture_output=True,
                                            text=True, timeout=45)
                    self.assertEqual(result.returncode, 0, result)
                    self.assertNotIn("could not report", result.stderr)

    def test_unusable_temp_dir_does_not_affect_probe(self):
        with tempfile.TemporaryDirectory(prefix="fleet-test-python-no-scratch-") as directory:
            root = Path(directory)
            (root / "python3").symlink_to(sys.executable)
            readonly = root / "readonly"
            readonly.mkdir(mode=0o500)
            command = ["/bin/bash", "-euo", "pipefail", "-c",
                       '. "$1"; fleet_python_check', "_", ROOT / "bootstrap.sh"]
            paths = {
                "missing": root / "missing",
                "read-only": Path(os.environ.get("FLEET_TEST_READONLY_TMPDIR", readonly)),
            }
            full = os.environ.get("FLEET_TEST_FULL_TMPDIR")
            if full:
                paths["full"] = Path(full)
            for name, path in paths.items():
                with self.subTest(name=name):
                    if name == "read-only" and os.access(path, os.W_OK):
                        self.skipTest("test account can write to the read-only directory")
                    if name == "full":
                        test_file = path / "fleet-full-control"
                        try:
                            with self.assertRaises(OSError) as error:
                                test_file.write_bytes(b"x")
                            self.assertEqual(error.exception.errno, errno.ENOSPC)
                        finally:
                            test_file.unlink(missing_ok=True)
                    env = dict(os.environ, TMPDIR=str(path),
                               PATH=str(root) + os.pathsep + os.environ["PATH"])
                    result = subprocess.run(command, env=env, capture_output=True,
                                            text=True, timeout=45)
                    self.assertEqual(result.returncode, 0, result)
                    self.assertEqual(result.stdout + result.stderr, "")

    def test_interpreter_statuses_and_optional_old_version(self):
        with tempfile.TemporaryDirectory(prefix="fleet-test-python-status-") as directory:
            python = Path(directory) / "python3"
            command = ["/bin/bash", "-c", '. "$1"; fleet_python_check', "_", ROOT / "bootstrap.sh"]
            env = dict(os.environ, PATH=directory + os.pathsep + os.environ["PATH"])
            for status in (0, 1, 74, 124, 126, 127, 129, 130, 143):
                with self.subTest(status=status):
                    python.write_text(f"#!/bin/sh\nexit {status}\n")
                    python.chmod(0o755)
                    result = subprocess.run(command, env=env, capture_output=True,
                                            text=True, timeout=45)
                    self.assertEqual(result.returncode, 1, result)
                    message = "is older than Python 3.9" if status == 74 else "could not report its version"
                    self.assertIn(message, result.stderr)

    def test_deadline_and_interrupt_clean_up_the_probe_group(self):
        with tempfile.TemporaryDirectory(prefix="fleet-test-python-deadline-") as directory:
            scratch = Path(directory).resolve()
            home = scratch / "home"
            home.mkdir()
            kit = scratch / "kit"
            for name in ("bin", "install", "lib"):
                shutil.copytree(ROOT / name, kit / name, symlinks=True,
                                ignore=shutil.ignore_patterns("__pycache__"))
            shutil.copyfile(ROOT / "bootstrap.sh", kit / "bootstrap.sh")
            python = scratch / "python3"
            pids = scratch / "pids"
            env = dict(os.environ, PATH=str(scratch) + os.pathsep + os.environ["PATH"],
                       HOME=str(home), FLEET_STATE=str(home / "state"), PROBE_PIDS=str(pids))
            for command, probe, interrupt in (
                (("bin/fleet", "update", "--check"),
                 'echo "$$" > "$PROBE_PIDS"; exec sleep 120', False),
                (("bin/fleet", "doctor", "install"),
                 "trap '' TERM; sleep 120 2>/dev/null & echo \"$$ $!\" > \"$PROBE_PIDS\"; wait", False),
                (("bin/fleet", "update", "--check"),
                 'sleep 120 & echo "$$ $!" > "$PROBE_PIDS"; wait', True),
            ):
                with self.subTest(command=command, interrupt=interrupt):
                    python.write_text("#!/bin/sh\n" + probe + "\n")
                    python.chmod(0o755)
                    before = (snapshot(home), snapshot(kit))
                    exe, *args = command
                    try:
                        cmd = ["/bin/bash", kit / exe, *args]
                        if interrupt:
                            with subprocess.Popen(
                                cmd, cwd=kit, env=env, stdout=subprocess.PIPE,
                                stderr=subprocess.PIPE, text=True, start_new_session=True,
                            ) as process:
                                try:
                                    end = time.monotonic() + 60
                                    while not pids.is_file() and process.poll() is None and time.monotonic() < end:
                                        time.sleep(0.05)
                                    self.assertTrue(pids.is_file(), "the shim must have started")
                                    os.killpg(process.pid, signal.SIGINT)
                                    stdout, stderr = process.communicate(timeout=10)
                                    self.assertIn(process.returncode, (130, -signal.SIGINT))
                                    self.assertEqual(stdout + stderr, "")
                                finally:
                                    if process.poll() is None:
                                        process.kill()
                        else:
                            result = subprocess.run(cmd, cwd=kit, env=env, capture_output=True,
                                                    text=True, timeout=60)
                            self.assertEqual(result.returncode, 1, result)
                            self.assertIn(f"python3 at {python} did not answer within 15 seconds", result.stderr)
                            if args[0] == "update":
                                self.assertIn("nothing changed", result.stderr)
                            else:
                                self.assertTrue(result.stderr.startswith("FAIL "), result)
                        self.assertEqual((snapshot(home), snapshot(kit)), before)
                        self.assertTrue(pids.is_file(), "the shim must have started")
                        for pid in pids.read_text().split():
                            # A killed orphan can briefly remain as a zombie until reaped.
                            end = time.monotonic() + 5
                            while self.running(pid) and time.monotonic() < end:
                                time.sleep(0.05)
                            self.assertFalse(self.running(pid), f"probe process {pid} is still running")
                    finally:
                        if pids.exists():
                            for pid in pids.read_text().split():
                                if self.running(pid):
                                    os.kill(int(pid), signal.SIGKILL)
                            pids.unlink()

    @staticmethod
    def running(pid):
        status = subprocess.run(["ps", "-o", "stat=", "-p", pid], capture_output=True,
                                text=True, timeout=10).stdout.strip()
        return bool(status and not status.startswith("Z"))


if __name__ == "__main__":
    unittest.main()

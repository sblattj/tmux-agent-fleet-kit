"""Check that unsupported Python is refused before touching a scratch install."""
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
            for tool in ("bash", "date", "dirname", "perl", "readlink", "sed"):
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
                        "broken": (
                            "printf '%s\\n' 'developer tools are missing' second third fourth >&2; exit 1"
                        ),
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
                            self.assertIn("developer tools are missing", result.stderr)
                            self.assertIn("third", result.stderr)
                            self.assertNotIn("fourth", result.stderr)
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
        patch = shlex.quote(f"import sys; sys.version_info = {version!r}; exec(sys.argv[1])")
        return f'exec {shlex.quote(sys.executable)} -B -c {patch} "$3"'

    def test_supported_versions(self):
        with tempfile.TemporaryDirectory(prefix="fleet-test-python-path-") as directory:
            python = Path(directory) / "python3"
            env = dict(os.environ, PATH=directory + os.pathsep + os.environ["PATH"])
            for version in ((3, 9, 6), (3, 10, 0)):
                with self.subTest(version=version):
                    # A working but slow shim is a different case from no response.
                    python.write_text("#!/bin/sh\nsleep 2\necho 'startup warning' >&2\n"
                                      + self.version_stub(version) + "\n")
                    python.chmod(0o755)
                    result = subprocess.run(
                        ["/bin/bash", "-c", '. "$1"; fleet_python_check', "_", ROOT / "bootstrap.sh"],
                        env=env, capture_output=True, text=True, timeout=60,
                    )
                    self.assertEqual(result.returncode, 0, result)
                    self.assertEqual(result.stderr, "")

    def test_deadline_cleans_up_the_probe_group(self):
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
            for command, probe in (
                (("bin/fleet", "update", "--check"),
                 'echo "$$" > "$PROBE_PIDS"; exec sleep 120'),
                (("bin/fleet", "doctor", "install"),
                 "trap '' TERM; sleep 120 2>/dev/null & echo \"$$ $!\" > \"$PROBE_PIDS\"; exit 0"),
            ):
                with self.subTest(command=command):
                    python.write_text("#!/bin/sh\n" + probe + "\n")
                    python.chmod(0o755)
                    before = (snapshot(home), snapshot(kit))
                    exe, *args = command
                    try:
                        result = subprocess.run(
                            ["/bin/bash", kit / exe, *args], cwd=kit, env=env,
                            capture_output=True, text=True, timeout=60,
                        )
                        self.assertEqual(result.returncode, 1, result)
                        self.assertIn(f"python3 at {python} did not answer within 15 seconds", result.stderr)
                        self.assertEqual((snapshot(home), snapshot(kit)), before)
                        if args[0] == "update":
                            self.assertIn("nothing changed", result.stderr)
                        else:
                            self.assertTrue(result.stderr.startswith("FAIL "), result)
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

"""Check that unsupported Python is refused before touching a scratch install."""
import hashlib
import os
from pathlib import Path
import shlex
import shutil
import stat
import subprocess
import sys
import tempfile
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
                        "broken": "exit 1",
                        "invalid output": "echo unexpected",
                        "old": (
                            f"exec {shlex.quote(sys.executable)} -B -c "
                            "'import sys; sys.version_info = (3, 8, 20); exec(sys.argv[1])'"
                            ' "$3"'
                        ),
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


if __name__ == "__main__":
    unittest.main()

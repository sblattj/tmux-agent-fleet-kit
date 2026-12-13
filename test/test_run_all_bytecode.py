#!/usr/bin/env python3
"""run_all.py writes the kit's bytecode once, before any file starts (issue #678).

Every child runs with PYTHONDONTWRITEBYTECODE, and a fresh checkout has no __pycache__, so before this each python
start compiled every lib module it imported. These tests prove the runner's precompile leaves bytecode a child reads
without writing any, that a source edit is never hidden by that bytecode, and that main() runs it before any file.
"""
import importlib.util
import os
import shutil
import subprocess
import sys
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import run_all  # noqa: E402

CHECKED_HASH = 0b11  # pyc header flags (PEP 552): hash-based, checked against the source on every import


def flags(pyc):
    with open(pyc, "rb") as f:
        head = f.read(8)
    return int.from_bytes(head[4:8], "little")


class Precompile(unittest.TestCase):
    def setUp(self):
        self.root = tempfile.mkdtemp(prefix="tafk-bytecode.")
        self.addCleanup(shutil.rmtree, self.root, True)
        for d in run_all.BYTECODE_DIRS:
            os.makedirs(os.path.join(self.root, d))
        self.src = os.path.join(self.root, "lib", "probe_mod.py")
        with open(self.src, "w") as f:
            f.write("X = 1\n")
        with open(os.path.join(self.root, "test", "probe_test_mod.py"), "w") as f:
            f.write("Y = 1\n")
        self.env = run_all.clean_env()

    def child(self, code):
        """A child the way run_all starts one: its env, PYTHONDONTWRITEBYTECODE set."""
        return subprocess.run([sys.executable, "-v", "-c", "import sys; sys.path.insert(0, 'lib'); " + code],
                              cwd=self.root, env=self.env, capture_output=True, text=True, timeout=60)

    def pyc(self, d, name):
        return importlib.util.cache_from_source(os.path.join(self.root, d, name))

    def test_children_never_write_bytecode(self):
        self.assertEqual(self.env.get("PYTHONDONTWRITEBYTECODE"), "1")
        p = self.child("import probe_mod")
        self.assertEqual(p.returncode, 0, p.stderr[-2000:])
        self.assertFalse(os.path.exists(self.pyc("lib", "probe_mod.py")), "without the precompile no child wrote one")

    def test_precompile_leaves_checked_hash_bytecode_in_every_dir(self):
        ran = run_all.precompile(self.env, root=self.root)
        self.assertIn(sys.executable, ran)
        for d, name in (("lib", "probe_mod.py"), ("test", "probe_test_mod.py")):
            pyc = self.pyc(d, name)
            self.assertTrue(os.path.exists(pyc), pyc)
            self.assertEqual(flags(pyc), CHECKED_HASH, "%s is checked against its source on every import" % pyc)

    def test_a_child_reads_the_bytecode(self):
        run_all.precompile(self.env, root=self.root)
        p = self.child("import probe_mod; print(probe_mod.X)")
        self.assertEqual(p.stdout.strip(), "1", p.stderr[-2000:])
        self.assertRegex(p.stderr, r"probe_mod\.cpython-\d+\.pyc matches .*probe_mod\.py",
                         "the child loaded the precompiled bytecode instead of compiling the source")

    def test_an_edit_with_the_same_size_and_time_is_never_hidden(self):
        run_all.precompile(self.env, root=self.root)
        st = os.stat(self.src)
        with open(self.src, "w") as f:
            f.write("X = 2\n")  # same size as "X = 1\n"
        os.utime(self.src, ns=(st.st_atime_ns, st.st_mtime_ns))  # and the same mtime: a timestamp pyc would match
        self.assertEqual(os.path.getsize(self.src), st.st_size)
        p = self.child("import probe_mod; print(probe_mod.X)")
        self.assertEqual(p.stdout.strip(), "2", "a test that rewrites a source file runs the new source: " + p.stderr[-2000:])

    def test_a_tree_it_cannot_write_only_costs_the_speed(self):
        os.chmod(os.path.join(self.root, "lib"), 0o500)
        self.addCleanup(os.chmod, os.path.join(self.root, "lib"), 0o700)
        run_all.precompile(self.env, root=self.root)  # no exception
        p = self.child("import probe_mod; print(probe_mod.X)")
        self.assertEqual(p.stdout.strip(), "1", p.stderr[-2000:])

    def test_main_precompiles_before_any_file_starts(self):
        calls = []

        class Planned(Exception):
            pass

        def plan(*a, **kw):
            calls.append("plan")
            raise Planned  # stop before any file runs or any timing is saved

        real_precompile, real_plan = run_all.precompile, run_all.plan
        run_all.precompile = lambda env, **kw: calls.append("precompile") or []
        run_all.plan = plan
        self.addCleanup(setattr, run_all, "precompile", real_precompile)
        self.addCleanup(setattr, run_all, "plan", real_plan)
        argv = sys.argv
        sys.argv = ["run_all.py", "-o", self.root, "test_run_all_bytecode.py"]
        self.addCleanup(setattr, sys, "argv", argv)
        with open(os.devnull, "w") as quiet:
            out = sys.stdout
            sys.stdout = quiet
            try:
                run_all.main()
            except Planned:
                pass
            finally:
                sys.stdout = out
        self.assertEqual(calls[:2], ["precompile", "plan"])


if __name__ == "__main__":
    unittest.main()

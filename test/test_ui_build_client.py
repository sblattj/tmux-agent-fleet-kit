#!/usr/bin/env python3
"""`fleet ui build --client` and the `client` field of `fleet ui url --json` (#922).

Inside Linux (WSL on Windows, a new Ubuntu box) the hub only needs the web page in ui/dist: `fleet ui build --client`
runs bun install + bun run build and never the Tauri build (that needs Rust and webkit). `fleet ui url --json` says
whether the page is built, so the Windows app can build it once instead of showing "client is not built".
A stub bun on PATH records its argv and writes a one-line page; the kit under test is a copy, so nothing here runs the
real bun or touches this checkout's ui/dist.
Run: python3 -m unittest test.test_ui_build_client -v"""
import json
import os
import shutil
import stat
import subprocess
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from ui_harness import ROOT, UiCase  # noqa: E402


class TestBuildClient(UiCase):
    def setUp(self):
        UiCase.setUp(self)
        self.bin = os.path.join(self.tmp, "stub-bin")
        os.makedirs(self.bin)
        self.bun_log = os.path.join(self.tmp, "bun.log")
        self.stub_bun(self.bin)
        self.env["PATH"] = self.bin + os.pathsep + self.env["PATH"]
        self.kit = os.path.join(self.tmp, "kit")
        for d in ("bin", "lib"):
            shutil.copytree(os.path.join(ROOT, d), os.path.join(self.kit, d), symlinks=True,
                            ignore=shutil.ignore_patterns("__pycache__"))
        os.makedirs(os.path.join(self.kit, "ui"))

    def stub_bun(self, where, name=""):
        """A bun in WHERE that logs "<dir>|<argv>"; NAME also logs which bun a script in the build would find."""
        os.makedirs(where, exist_ok=True)
        bun = os.path.join(where, "bun")
        with open(bun, "w") as f:
            f.write('#!/bin/sh\nprintf "%%s|%%s\\n" "$PWD" "$*" >> "%s"\n'
                    '[ "$3" != --outDir ] || { mkdir -p "$4"; echo new > "$4/index.html"; }\n'
                    '%sexit "${BUN_STUB_RC:-0}"\n' % (
                        self.bun_log, 'echo "%s $(command -v bun)" >> "%s.who"\n' % (name, self.bun_log) if name else ""))
        os.chmod(bun, os.stat(bun).st_mode | stat.S_IEXEC)
        return bun

    def dock(self, **extra):
        """`fleet ui build --client` as an app opened from the Dock runs it (#1020): a home, and system folders only."""
        self.home = os.path.join(self.tmp, "home")
        path = "/usr/bin:/bin:/usr/sbin:/sbin"
        if shutil.which("bun", path=path):
            self.skipTest("this computer has bun in a system folder")
        return self.run_ui("build", "--client", **dict({"HOME": self.home, "PATH": path}, **extra))

    def who(self):
        """The bun that ran each step and the one a script in it would find."""
        with open(self.bun_log + ".who") as f:
            return sorted(set(f.read().splitlines()))

    def run_ui(self, *args, **extra):
        env = dict(self.env, **extra)
        return subprocess.run([sys.executable, os.path.join(self.kit, "lib", "fleet_ui.py")] + list(args), env=env,
                              capture_output=True, text=True, timeout=60)

    def bun_calls(self):
        if not os.path.exists(self.bun_log):
            return []
        with open(self.bun_log) as f:
            return [ln.rstrip("\n").split("|", 1) for ln in f if ln.strip()]

    def test_client_build_runs_install_and_build_only(self):
        p = self.run_ui("build", "--client")
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertIn("OK fleet ui build --client", p.stdout)
        calls = self.bun_calls()
        self.assertEqual([c[1].split(" --outDir ")[0] for c in calls], ["install --frozen-lockfile", "run build"])
        for cwd, _ in calls:
            self.assertEqual(os.path.realpath(cwd), os.path.realpath(os.path.join(self.kit, "ui")))

    def test_client_build_through_bin_fleet(self):
        p = subprocess.run([os.path.join(self.kit, "bin", "fleet"), "ui", "build", "--client"], env=self.env, capture_output=True, text=True,
                           timeout=60)
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertNotIn("tauri", " ".join(c[1] for c in self.bun_calls()))

    def test_client_build_failure_is_reported(self):
        p = self.run_ui("build", "--client", BUN_STUB_RC="7")
        self.assertEqual(p.returncode, 7)
        self.assertIn("FAIL fleet ui build --client: install --frozen-lockfile exited 7", p.stderr)

    def test_bun_only_in_the_home_directory(self):
        for rel in (".bun/bin", ".local/bin"):
            with self.subTest(rel):
                bun = self.stub_bun(os.path.join(self.tmp, "home", rel), "home")
                p = self.dock()
                self.assertEqual(p.returncode, 0, p.stderr)
                self.assertEqual(self.who(), ["home " + bun])
                os.remove(bun)
                os.remove(self.bun_log + ".who")

    def test_bun_install_is_looked_at_before_the_home_directory(self):
        own = os.path.join(self.tmp, "own")
        bun = self.stub_bun(os.path.join(own, "bin"), "own")
        self.stub_bun(os.path.join(self.tmp, "home", ".bun", "bin"), "home")
        p = self.dock(BUN_INSTALL=own)
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertEqual(self.who(), ["own " + bun])

    def test_bun_on_path_wins(self):
        own, path = os.path.join(self.tmp, "own"), os.path.join(self.tmp, "on-path")
        bun = self.stub_bun(path, "path")
        self.stub_bun(os.path.join(own, "bin"), "own")
        self.stub_bun(os.path.join(self.tmp, "home", ".bun", "bin"), "home")
        p = self.dock(BUN_INSTALL=own, PATH=path + ":/usr/bin:/bin")
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertEqual(self.who(), ["path " + bun])

    def test_no_bun_anywhere_says_what_to_run(self):
        p = self.dock()
        self.assertEqual(p.returncode, 1, p.stderr)
        self.assertEqual(p.stderr, "FAIL bun was not found. It builds the Fleet UI page. To install it, run in a "
                                   "terminal: curl -fsSL https://bun.sh/install | bash\n")
        self.assertEqual(self.bun_calls(), [])

    def test_client_build_refuses_lane_roles(self):
        p = self.run_ui("build", "--client", FLEET_ROLE="worker")
        self.assertEqual(p.returncode, 4, p.stderr)
        self.assertEqual(self.bun_calls(), [])

    def test_build_help_lists_client(self):
        # bootstrap.sh runs the page build only when this help lists --client (an older kit lacks it)
        p = self.run_ui("build", "--help")
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertIn("--client", p.stdout)
        self.assertEqual(self.bun_calls(), [])

    def test_build_rejects_unknown_flags(self):
        p = self.run_ui("build", "--nope")
        self.assertEqual(p.returncode, 2, p.stdout + p.stderr)
        self.assertEqual(self.bun_calls(), [])

    def test_url_json_says_whether_the_page_is_built(self):
        dist = os.path.join(self.tmp, "dist")
        os.makedirs(dist)
        self.env["FLEET_UI_DIST"] = dist
        with self.hub():
            p = self.run_ui("url", "--json")
            self.assertEqual(p.returncode, 0, p.stderr)
            self.assertIs(json.loads(p.stdout)["client"], False)
            with open(os.path.join(dist, "index.html"), "w") as f:
                f.write("<!doctype html><html><head></head><body></body></html>")
            p = self.run_ui("url", "--json")
            self.assertIs(json.loads(p.stdout)["client"], True)


if __name__ == "__main__":
    unittest.main()

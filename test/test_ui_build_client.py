#!/usr/bin/env python3
"""`fleet ui build --client` and the `client` field of `fleet ui url --json` (#922).

Inside Linux (WSL on Windows, a new Ubuntu box) the hub only needs the web page in ui/dist: `fleet ui build --client`
runs bun install + bun run build and never the Tauri build (that needs Rust and webkit). `fleet ui url --json` says
whether the page is built, so the Windows app can build it once instead of showing "client is not built".
A stub bun on PATH records its argv; nothing here runs the real bun or writes ui/dist.
Run: python3 -m unittest test.test_ui_build_client -v"""
import json
import os
import stat
import subprocess
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from ui_harness import LIB, ROOT, UiCase  # noqa: E402

FLEET = os.path.join(ROOT, "bin", "fleet")


class TestBuildClient(UiCase):
    def setUp(self):
        UiCase.setUp(self)
        self.bin = os.path.join(self.tmp, "stub-bin")
        os.makedirs(self.bin)
        self.bun_log = os.path.join(self.tmp, "bun.log")
        bun = os.path.join(self.bin, "bun")
        with open(bun, "w") as f:
            f.write('#!/bin/sh\nprintf "%%s|%%s\\n" "$PWD" "$*" >> "%s"\nexit "${BUN_STUB_RC:-0}"\n' % self.bun_log)
        os.chmod(bun, os.stat(bun).st_mode | stat.S_IEXEC)
        self.env["PATH"] = self.bin + os.pathsep + self.env["PATH"]

    def run_ui(self, *args, **extra):
        env = dict(self.env, **extra)
        return subprocess.run([sys.executable, os.path.join(LIB, "fleet_ui.py")] + list(args), env=env,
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
        self.assertEqual([c[1] for c in calls], ["install --frozen-lockfile", "run build"])
        for cwd, _ in calls:
            self.assertEqual(os.path.realpath(cwd), os.path.realpath(os.path.join(ROOT, "ui")))

    def test_client_build_through_bin_fleet(self):
        p = subprocess.run([FLEET, "ui", "build", "--client"], env=self.env, capture_output=True, text=True,
                           timeout=60)
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertNotIn("tauri", " ".join(c[1] for c in self.bun_calls()))

    def test_client_build_failure_is_reported(self):
        p = self.run_ui("build", "--client", BUN_STUB_RC="7")
        self.assertEqual(p.returncode, 7)
        self.assertIn("FAIL fleet ui build --client: install --frozen-lockfile exited 7", p.stderr)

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

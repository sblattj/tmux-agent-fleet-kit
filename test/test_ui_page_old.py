#!/usr/bin/env python3
"""A Fleet UI page from an older kit is noticed after an update and rebuilt, and never lost (#1009).

Every case runs on a copy of the kit with a stub bun, so nothing here builds for real or touches this checkout's
ui/dist. The one real bun call (skipped without bun) compares ui/page-stamp.ts with lib/fleet_ui.py page_inputs().
Run: python3 -m unittest test.test_ui_page_old -v"""
import json
import os
import shutil
import subprocess
import sys
import unittest
import unittest.mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from ui_harness import ROOT, UiCase  # noqa: E402

BUILD = "fleet ui build --client"
PAGE = "<!doctype html><html><head></head><body>%s</body></html>"
BUN = """#!/bin/sh
echo "$*" >> "$BUN_LOG"
[ "$1" != install ] || exit "${BUN_INSTALL_RC:-0}"
[ "$3" != --outDir ] || { mkdir -p "$4/assets"; echo half > "$4/assets/x.js"; }
[ "${BUN_BUILD_RC:-0}" = 0 ] || exit "$BUN_BUILD_RC"
[ -n "$BUN_NO_INDEX" ] || printf '%s' '<!doctype html><html><head></head><body>new page</body></html>' > "$4/index.html"
"$PY" -c 'import sys; sys.path.insert(0, "../lib"); import fleet_ui; print(fleet_ui.page_inputs())' > "$4/built-from.txt"
"""


def write(path, text, mode=0o644):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w") as f:
        f.write(text)
    os.chmod(path, mode)


class Case(UiCase):
    def setUp(self):
        UiCase.setUp(self)
        self.kit = os.path.join(self.tmp, "kit")
        self.copy_kit(self.kit)
        self.dist = os.path.join(self.kit, "ui", "dist")
        self.bin = os.path.join(self.tmp, "stub-bin")
        self.opened = os.path.join(self.tmp, "opened")
        write(os.path.join(self.bin, "bun"), BUN, 0o755)
        write(os.path.join(self.bin, "opener"), '#!/bin/sh\necho "$1" > "%s.tmp"; mv "%s.tmp" "%s"\n' % (
            (self.opened,) * 3), 0o755)
        self.env.update(PATH=self.bin + os.pathsep + self.env["PATH"], BUN_LOG=os.path.join(self.tmp, "bun.log"),
                        PY=sys.executable, FLEET_OPEN_CMD=os.path.join(self.bin, "opener"),
                        CARGO_TARGET_DIR=os.path.join(self.tmp, "no-app"))
        self.env.pop("FLEET_UI_DIST", None)

    @staticmethod
    def copy_kit(dst):
        shutil.copytree(ROOT, dst, symlinks=True, ignore=shutil.ignore_patterns(
            ".git", "__pycache__", "node_modules", "dist", "target", "gen", "docs"))

    def page(self, stamp=None, body="old page"):
        write(os.path.join(self.dist, "index.html"), PAGE % body)
        if stamp is not None:
            write(os.path.join(self.dist, "built-from.txt"), stamp + "\n")

    def py(self, code, **extra):
        return subprocess.run([sys.executable, "-c", "import sys; sys.path.insert(0, %r); import fleet_ui\n%s" % (
            os.path.join(self.kit, "lib"), code)], env=dict(self.env, **extra), capture_output=True, text=True,
            timeout=60)

    def current(self):
        return self.py("print(fleet_ui.page_inputs())").stdout.strip()

    def old(self, **extra):
        p = self.py("print(fleet_ui.client_old())", **extra)
        self.assertEqual(p.returncode, 0, p.stderr)
        return p.stdout.strip() == "True"

    def ui(self, *args, **extra):
        return subprocess.run([os.path.join(self.kit, "bin", "fleet"), "ui"] + list(args),
                              env=dict(self.env, **extra), capture_output=True, text=True, timeout=90)

    def body(self):
        with open(os.path.join(self.dist, "index.html")) as f:
            return f.read()

    def left_over(self):
        d = os.path.join(self.kit, "ui", "node_modules")
        return os.listdir(d) if os.path.isdir(d) else []


class TestIsThePageOld(Case):
    def test_no_stamp_another_stamp_and_the_current_one(self):
        self.assertFalse(self.old(), "no page at all is missing, not old")
        self.page()
        self.assertTrue(self.old(), "a page from before stamps")
        self.page("0" * 64)
        self.assertTrue(self.old(), "a page from another kit")
        self.page(self.current())
        self.assertFalse(self.old(), "a page from this kit")
        with open(os.path.join(self.kit, "ui", "src", "App.tsx"), "a") as f:
            f.write("// changed\n")
        self.assertTrue(self.old(), "the source changed after the build")

    def test_a_page_of_your_own_is_never_old(self):
        self.page()
        own = os.path.join(self.tmp, "own")
        write(os.path.join(own, "index.html"), PAGE % "own")
        self.assertFalse(self.old(FLEET_UI_DIST=own))

    def test_the_build_and_the_kit_compute_the_same_stamp(self):
        bun = shutil.which("bun")
        if not bun:
            self.skipTest("no bun")
        p = subprocess.run([bun, "-e", "import {pageInputs} from %s; console.log(pageInputs(%s))" % (
            json.dumps(os.path.join(ROOT, "ui", "page-stamp.ts")), json.dumps(os.path.join(ROOT, "ui")))],
            capture_output=True, text=True, timeout=60)
        self.assertEqual(p.returncode, 0, p.stderr)
        q = subprocess.run([sys.executable, "-c", "import sys; sys.path.insert(0, %r); import fleet_ui; "
                            "print(fleet_ui.page_inputs())" % os.path.join(ROOT, "lib")], capture_output=True,
                           text=True, timeout=60)
        self.assertEqual(len(p.stdout.strip()), 64)
        self.assertEqual(p.stdout, q.stdout)


class TestOpenAndBuild(Case):
    def open_page(self, **extra):
        """`fleet ui --browser` with its own hub; (process, what /app/ serves)."""
        with self.hub_of_kit() as h:
            p = self.ui("--browser", **extra)
            code, body, _ = h.get("/app/?t=" + h.token)
            self.assertEqual(code, 200)
            data = json.loads(self.ui("url", "--json").stdout)
            self.assertIs(data["client"], True)
            return p, body if isinstance(body, str) else body.decode(), data["clientOld"]

    def hub_of_kit(self):
        import ui_harness
        lib = os.path.join(self.kit, "lib")
        patch = unittest.mock.patch.object(ui_harness, "LIB", lib)
        patch.start()
        self.addCleanup(patch.stop)
        return self.hub()

    def test_open_rebuilds_an_old_page(self):
        self.page("0" * 64)
        p, body, old = self.open_page()
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertIn("from an older kit", p.stdout)
        self.assertIn("new page", body)
        self.assertIs(old, False)
        self.assertEqual(self.left_over(), [])

    def test_open_leaves_a_current_page_alone(self):
        self.page(self.current())
        p, body, old = self.open_page()
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertIn("old page", body)
        self.assertIs(old, False)
        self.assertFalse(os.path.exists(self.env["BUN_LOG"]), "no build for a current page")

    def test_a_failed_build_opens_the_old_page_and_says_so(self):
        for extra in ({"BUN_INSTALL_RC": "7"}, {"BUN_BUILD_RC": "2"}, {"BUN_NO_INDEX": "1"}):
            with self.subTest(**extra):
                self.page()
                p, body, old = self.open_page(**extra)
                self.assertEqual(p.returncode, 0, p.stderr)
                self.assertIn("Opening the old one", p.stderr)
                self.assertIn(BUILD, p.stderr)
                self.assertIn("OK fleet ui: browser", p.stdout)
                self.assertIn("old page", body)
                self.assertIs(old, True)
                self.assertEqual(self.left_over(), [])

    def test_no_bun_opens_the_old_page_and_says_so(self):
        self.page()
        code = ("import shutil\nfrom unittest import mock\nreal = shutil.which\n"
                "with mock.patch('shutil.which', lambda n, *a, **k: None if n == 'bun' else real(n, *a, **k)), "
                "mock.patch.object(fleet_ui, 'ensure_hub', return_value='http://127.0.0.1:1/?t=x'):\n"
                "    sys.exit(fleet_ui.main(['open', '--browser']))")
        p = self.py(code)
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertIn("bun was not found", p.stderr)
        self.assertIn("Opening the old one", p.stderr)
        self.assertIn("old page", self.body())

    def test_a_failed_build_command_keeps_the_page(self):
        self.page()
        p = self.ui("build", "--client", BUN_BUILD_RC="2")
        self.assertEqual(p.returncode, 2, p.stderr)
        self.assertIn("old page", self.body())
        self.assertFalse(os.path.exists(os.path.join(self.dist, "assets")), "no half-written build in the page")


class TestAfterUpdate(Case):
    """bin/fleet-update from v0.8.1 to v0.9.0: the new tree says what to run. FLEET_TEST_OLD_UPDATER=<kit tree> takes
    the updater (bin/fleet-update) of that older kit for the installed side."""

    def git(self, repo, *args):
        subprocess.run(["git", "-C", repo] + list(args), check=True, env=self.env, capture_output=True, timeout=120)

    def setUp(self):
        Case.setUp(self)
        for who in ("AUTHOR", "COMMITTER"):
            self.env.update({"GIT_%s_NAME" % who: "t", "GIT_%s_EMAIL" % who: "t@example.invalid"})
        self.env.update(GIT_CONFIG_NOSYSTEM="1", FLEET_PREFIX=os.path.join(self.tmp, "prefix"),
                        CLAUDE_CONFIG_DIR=os.path.join(self.tmp, "claude"), FLEET_UPDATE_TIMEOUT="10")
        src, origin = self.kit, os.path.join(self.tmp, "origin.git")
        self.src, updater = src, os.path.join(src, "bin", "fleet-update")
        with open(updater) as f:
            mine = f.read()
        older = os.environ.get("FLEET_TEST_OLD_UPDATER")
        if older:
            shutil.copy(os.path.join(older, "bin", "fleet-update"), updater)
        write(os.path.join(src, "VERSION"), "0.8.1\n")
        self.git(src, "init", "-q", "-b", "main")
        self.git(src, "add", "-A")
        self.git(src, "commit", "-q", "-m", "c1")
        self.git(src, "tag", "-a", "v0.8.1", "-m", "v0.8.1")
        subprocess.run(["git", "init", "-q", "--bare", "-b", "main", origin], check=True, env=self.env)
        self.git(src, "remote", "add", "origin", origin)
        self.git(src, "push", "-q", "origin", "main", "v0.8.1")
        self.kit = os.path.join(self.tmp, "inst")
        self.dist = os.path.join(self.kit, "ui", "dist")
        subprocess.run(["git", "clone", "-q", origin, self.kit], check=True, env=self.env, capture_output=True)
        write(updater, mine, 0o755)
        write(os.path.join(src, "VERSION"), "0.9.0\n")
        with open(os.path.join(src, "ui", "src", "App.tsx"), "a") as f:
            f.write("// v0.9.0\n")
        self.git(src, "commit", "-q", "-am", "c2")
        self.git(src, "tag", "-a", "v0.9.0", "-m", "v0.9.0")
        self.git(src, "push", "-q", "origin", "main", "v0.9.0")

    def update(self, to="v0.9.0", **extra):
        p = subprocess.run(["bash", os.path.join(self.kit, "bin", "fleet-update")], env=dict(self.env, **extra),
                           stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
                           timeout=180)
        self.assertEqual(p.returncode, 0, p.stdout)
        self.assertIn(to, p.stdout)
        return p.stdout

    def test_a_clone_keeps_the_old_page_and_is_told_how_to_build_the_new_one(self):
        self.page(self.current())
        self.assertFalse(self.old())
        out = self.update(FLEET_NAME="ROUTE", FLEET_ROLE="route")  # an agent may run the update; the note still shows
        self.assertIn("updated: v0.8.1 -> v0.9.0", out)
        self.assertIn("the page is from an older kit. To get the new one, run: " + BUILD, out)
        self.assertNotIn("the hub still runs", out)
        self.assertIn("old page", self.body())
        self.assertFalse(os.path.exists(self.env["BUN_LOG"]), "the update itself builds nothing")
        self.assertIn(BUILD, self.update(), "said again until the page is built")
        self.assertEqual(self.ui("build", "--client").returncode, 0)
        self.assertNotIn("Fleet UI:", self.update())

    def test_after_an_update_the_dock_build_works_with_an_old_and_with_no_page(self):
        # the app's environment for a click in the Dock (#1020): bun is only in the home directory
        home = os.path.join(self.tmp, "dock-home")
        os.makedirs(os.path.join(home, ".bun", "bin"))
        shutil.move(os.path.join(self.bin, "bun"), os.path.join(home, ".bun", "bin", "bun"))
        dock = dict(HOME=home, PATH="/usr/bin:/bin:/usr/sbin:/sbin")
        if shutil.which("bun", path=dock["PATH"]):
            self.skipTest("this computer has bun in a system folder")
        self.page(self.current())
        self.update()
        self.assertTrue(self.old())
        for what in ("old", "none"):
            with self.subTest(page=what):
                if what == "none":
                    shutil.rmtree(self.dist)
                p = self.py("sys.exit(fleet_ui.main(['build', '--client']))", **dock)
                self.assertEqual(p.returncode, 0, p.stderr)
                self.assertIn("new page", self.body())
                self.assertFalse(self.old())

    def test_no_page_and_your_own_page_say_nothing(self):
        self.assertNotIn("Fleet UI:", self.update())
        self.page()
        self.assertNotIn("Fleet UI:", self.update(FLEET_UI_DIST=self.dist))

    def test_a_hub_from_before_is_named(self):
        import ui_harness
        self.page(self.current())
        with unittest.mock.patch.object(ui_harness, "LIB", os.path.join(self.kit, "lib")), self.hub() as h:
            out = self.update()
            self.assertIn("the hub still runs the kit from before", out)
            self.assertIn("lsof -tiTCP:%d " % h.port, out)
            self.assertNotIn(h.token, out)
            self.assertEqual(h.get("/app/?t=" + h.token)[0], 200)
        with unittest.mock.patch.object(ui_harness, "LIB", os.path.join(self.kit, "lib")), self.hub():
            self.assertNotIn("the hub still runs", self.update(), "a hub started after the update")

    def test_a_copied_install_is_told_its_page_is_gone(self):
        self.page(self.current())
        shutil.rmtree(os.path.join(self.kit, ".git"))
        tars = os.path.join(self.tmp, "tars")
        os.makedirs(tars)
        self.git(self.src, "archive", "--format=tar.gz", "--prefix=kit-0.9.0/", "-o",
                 os.path.join(tars, "v0.9.0.tar.gz"), "v0.9.0")
        write(os.path.join(tars, "api", "releases", "latest"), json.dumps({"tag_name": "v0.9.0"}))
        out = self.update(FLEET_UPDATE_API="file://%s/api" % tars, FLEET_UPDATE_TARBALLS="file://%s" % tars)
        self.assertIn("updated: v0.8.1 -> v0.9.0", out)
        self.assertIn("this update left the page unbuilt. To build it, run: " + BUILD, out)


if __name__ == "__main__":
    unittest.main()

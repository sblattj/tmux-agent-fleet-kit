#!/usr/bin/env python3
"""Fleet Hands, the Mac app that holds the two permissions (issue #935, part A1).

  build    hands/build.sh builds it with the Command Line Tools alone; the ad hoc copy carries the hardened runtime,
           no entitlements, the fixed name and bundle id, and is one program with nothing else bundled in.
  library  started with DYLD_INSERT_LIBRARIES the app doesn't load a foreign library. Controls, or the pass would
           prove nothing: the same app signed without the hardened runtime does load it. Two more copies tell the two
           protections apart: one that listens to DYLD_ variables still refuses the library (library validation), and
           it loads once that check is off too. Skipped after the control where macOS says System Integrity
           Protection is off.
  button   the test button's steps against a made-up Mac (hands/checks/button_checks.swift, its own program).
  install  the refusals of `build.sh install`: wrong commit, changed files, no certificate. HOME is a scratch folder, so
           macOS sees no login keychain and nothing can land in the real ~/Applications. An install that succeeds needs
           the certificate, so no test runs one; the placing step it shares with `adhoc` is tested in build.

The app is started here, straight from the terminal, and stopped as soon as it says it runs. macOS then charges it to
the terminal, whose permissions it may borrow, so nothing here presses its button, sends a click or key, or takes a
picture. macOS only; elsewhere everything skips but the last class.
"""
import os
import platform
import plistlib
import re
import shutil
import signal
import subprocess
import tempfile
import time
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
BUILD = os.path.join(ROOT, "hands", "build.sh")
CLT = "/Library/Developer/CommandLineTools"
APP = "Fleet Hands.app"
BUNDLE_ID = "dev.fleetkit.hands"
MAC = platform.system() == "Darwin"
WAIT = 60  # seconds a started app gets to say it runs
LIB_C = """#include <stdio.h>
#include <stdlib.h>
__attribute__((constructor)) static void loaded(void) {
    const char *path = getenv("HANDS_TEST_MARK");
    FILE *f = path ? fopen(path, "w") : NULL;
    if (f) { fputs("loaded", f); fclose(f); }
}
"""


def run(*argv, **kw):
    return subprocess.run(argv, capture_output=True, text=True, timeout=600, **kw)


@unittest.skipUnless(MAC, "Fleet Hands is a Mac app: this needs macOS")
class Mac(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.mkdtemp(prefix="fleet-hands-test.", dir="/tmp")
        cls.addClassCleanup(shutil.rmtree, cls.tmp, ignore_errors=True)
        cls.home = os.path.join(cls.tmp, "home")
        os.mkdir(cls.home)
        # CFFIXED_USER_HOME: the app's own idea of home, so nothing it might save lands in the real one
        cls.env = {"HOME": cls.home, "CFFIXED_USER_HOME": cls.home, "PATH": "/usr/bin:/bin:/usr/sbin:/sbin",
                   "TMPDIR": cls.tmp, "DEVELOPER_DIR": CLT}

    def ok(self, *argv, **kw):
        r = run(*argv, env=self.env, **kw)
        self.assertEqual(r.returncode, 0, "%s\n%s%s" % (argv, r.stdout, r.stderr))
        return r.stdout + r.stderr


class Built(Mac):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        out = os.path.join(cls.tmp, "out")
        os.mkdir(out)
        cls.built = run("/bin/bash", BUILD, "adhoc", out, env=cls.env)
        cls.app = os.path.join(out, APP)

    def setUp(self):
        self.assertEqual(self.built.returncode, 0, self.built.stdout + self.built.stderr)

    def signature(self, app):
        return self.ok("/usr/bin/codesign", "-d", "--verbose=4", app)

    def flags(self, app):
        return re.search(r"flags=0x[0-9a-f]+\(([^)]*)\)", self.signature(app)).group(1).split(",")

    def entitlements(self, app):
        r = run("/usr/bin/codesign", "-d", "--entitlements", "-", "--xml", app, env=self.env)
        self.assertEqual(r.returncode, 0, r.stderr)
        return r.stdout.strip()

    def copy(self, name, *sign):
        """A copy of the app, signed again (ad hoc) with these codesign options."""
        app = os.path.join(self.tmp, name, APP)
        shutil.copytree(self.app, app, symlinks=True)
        self.ok("/usr/bin/codesign", "--force", "--sign", "-", *sign, app)
        return app

    def rights(self, name, *keys):
        path = os.path.join(self.tmp, name)
        with open(path, "wb") as f:
            plistlib.dump({"com.apple.security.cs." + k: True for k in keys}, f)
        return path

    def loads(self, app):
        """Start the app with the test library in DYLD_INSERT_LIBRARIES: did the library's code run?"""
        lib, mark = os.path.join(self.tmp, "foreign.dylib"), os.path.join(self.tmp, "mark")
        if not os.path.exists(lib):
            with open(os.path.join(self.tmp, "foreign.c"), "w") as f:
                f.write(LIB_C)
            self.ok("/usr/bin/clang", "-dynamiclib", os.path.join(self.tmp, "foreign.c"), "-o", lib)
        if os.path.exists(mark):
            os.unlink(mark)
        self.stop(self.started(app, DYLD_INSERT_LIBRARIES=lib, HANDS_TEST_MARK=mark))
        return os.path.exists(mark)

    def needs_sip(self):
        """macOS enforces the hardened runtime only while System Integrity Protection is on. Called after the control
        loaded, so a machine that says it is on still has to refuse the library."""
        said = run("/usr/bin/csrutil", "status", env=self.env).stdout.strip()
        if "status: disabled" in said:  # "Custom Configuration" may still enforce it, so the test runs
            self.skipTest("this Mac doesn't enforce the hardened runtime: " + said.splitlines()[0])

    def test_1_build(self):
        self.ok("/usr/bin/codesign", "--verify", "--strict", "--deep", self.app)
        self.assertIn("runtime", self.flags(self.app))
        self.assertIn("adhoc", self.flags(self.app))
        self.assertEqual(self.entitlements(self.app), "")
        with open(os.path.join(self.app, "Contents/Info.plist"), "rb") as f:
            info = plistlib.load(f)
        self.assertEqual((info["CFBundleIdentifier"], info["CFBundleName"], info["CFBundleExecutable"]),
                         (BUNDLE_ID, "Fleet Hands", "Fleet Hands"))
        self.assertTrue(info["LSUIElement"])
        self.assertNotIn("CFBundleURLTypes", info)  # no link opens it with an order in it
        self.assertNotIn("LSEnvironment", info)
        files = sorted(os.path.relpath(os.path.join(d, f), self.app) for d, _, fs in os.walk(self.app) for f in fs)
        self.assertEqual(files, ["Contents/Info.plist", "Contents/MacOS/Fleet Hands",
                                 "Contents/_CodeSignature/CodeResources"])
        libs = self.ok("/usr/bin/otool", "-L", os.path.join(self.app, "Contents/MacOS/Fleet Hands")).splitlines()[1:]
        self.assertTrue(libs)
        self.assertEqual([x for x in libs if not x.strip().startswith(("/usr/lib/", "/System/Library/"))], [])

    def test_1_window_opens(self):
        """Past its first line the app gets as far as its window, and doesn't end by itself."""
        self.assertIsNone(self.started(self.app, until="window open").poll())

    def test_1_controls(self):
        """The two readings above can tell: a copy without the runtime, and one with an entitlement."""
        self.assertNotIn("runtime", self.flags(self.copy("no-runtime")))
        rights = self.rights("one.plist", "allow-jit")
        self.assertIn("allow-jit", self.entitlements(self.copy("one-right", "-o", "runtime", "--entitlements", rights)))

    def test_2_foreign_library(self):
        self.assertTrue(self.loads(self.copy("soft")), "control: without the hardened runtime the library must load, "
                                                       "or this test can't tell")
        self.needs_sip()
        self.assertFalse(self.loads(self.app), "the app loaded a foreign library")

    def test_2_library_validation_alone(self):
        env_only = self.rights("env.plist", "allow-dyld-environment-variables")
        both = self.rights("both.plist", "allow-dyld-environment-variables", "disable-library-validation")
        self.assertTrue(self.loads(self.copy("both", "-o", "runtime", "--entitlements", both)),
                        "control: with both protections off the library must load")
        self.needs_sip()
        self.assertFalse(self.loads(self.copy("env-only", "-o", "runtime", "--entitlements", env_only)),
                         "library validation let a foreign library in")

    def started(self, app, until="Fleet Hands runs", **more):
        """Start the app straight from its file; returns it once it printed `until` (default: its first line of code)."""
        out = os.path.join(self.tmp, "app.out")
        with open(out, "wb") as f:
            p = subprocess.Popen([os.path.join(app, "Contents/MacOS/Fleet Hands")], stdout=f, stderr=f,
                                 env=dict(self.env, **more))
        self.addCleanup(self.stop, p)
        end = time.time() + WAIT
        text = ""
        while until not in text:  # libraries load before the first line
            self.assertIsNone(p.poll(), "the app ended before it said it runs: " + text)
            self.assertLess(time.time(), end, "the app didn't say it runs: " + text)
            time.sleep(0.02)
            with open(out, errors="replace") as f:
                text = f.read()
        return p

    @staticmethod
    def stop(p):
        if p.poll() is None:
            p.send_signal(signal.SIGKILL)
        p.wait()

    def test_replaces_only_its_own_app(self):
        out = os.path.join(self.tmp, "again")
        os.mkdir(out)
        app = os.path.join(out, APP)
        build = ("/bin/bash", BUILD, "adhoc", out)
        os.makedirs(os.path.join(app, "Contents"))
        with open(os.path.join(app, "Contents/Info.plist"), "wb") as f:
            plistlib.dump({"CFBundleIdentifier": "com.example.other"}, f)
        r = run(*build, env=self.env)
        self.assertIn("some other app", r.stderr)
        self.assertEqual(os.listdir(os.path.join(app, "Contents")), ["Info.plist"])
        shutil.rmtree(app)
        shutil.copytree(self.app, app, symlinks=True)
        p = self.started(app)
        r = run(*build, env=self.env)
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("quit it first", r.stderr)
        self.stop(p)
        self.ok("/usr/bin/codesign", "--force", "--sign", "-", app)
        self.assertNotIn("runtime", self.flags(app))
        said = self.ok(*build)
        self.assertIn("same signature rule as the app it replaced: NO", said)  # a throwaway signature is new each time
        self.assertIn("runtime", self.flags(app))
        self.assertEqual(os.listdir(out), [APP])

    def test_stopped_half_way_puts_the_old_app_back(self):
        """A copy of the script that is stopped between moving the old app aside and placing the new one."""
        out = os.path.join(self.tmp, "stopped")
        os.mkdir(out)
        app = os.path.join(out, APP)
        shutil.copytree(self.app, app, symlinks=True)
        before = self.signature(app)
        hands = os.path.join(self.tmp, "hands-stopped")
        shutil.copytree(os.path.join(ROOT, "hands"), hands)
        with open(BUILD) as f:
            text = f.read()
        place = '/bin/mv "$new" "$old" ||'
        self.assertEqual(text.count(place), 1)
        with open(os.path.join(hands, "build.sh"), "w") as f:
            f.write(text.replace(place, "[ ! -e \"$old\" ] && echo half way; kill -TERM $$\n" + place))
        r = run("/bin/bash", os.path.join(hands, "build.sh"), "adhoc", out, env=self.env)
        self.assertEqual(r.returncode, 130, r.stderr)
        self.assertIn("half way", r.stdout)
        self.assertEqual(os.listdir(out), [APP])
        self.assertEqual(self.signature(app), before)

    def test_adhoc_only_under_tmp(self):
        outside = os.path.join(ROOT, "hands")
        link = os.path.join(self.tmp, "link")
        os.symlink(outside, link)
        full = os.path.join(self.tmp, "full")
        os.mkdir(full)
        open(os.path.join(full, "x"), "w").close()
        for where, says in ((outside, "/tmp"), (link, "/tmp"), (full, "empty"), (self.tmp + "/none", "no folder")):
            r = run("/bin/bash", BUILD, "adhoc", where, env=self.env)
            self.assertNotEqual(r.returncode, 0, where)
            self.assertIn(says, r.stderr)
        self.assertFalse(os.path.exists(os.path.join(outside, APP)))


class Button(Mac):
    def test_button_steps(self):
        exe = os.path.join(self.tmp, "button_checks")
        self.ok("/usr/bin/swiftc", "-swift-version", "5", "-target", platform.machine() + "-apple-macosx14.0", "-o", exe,
                os.path.join(ROOT, "hands/TestButton.swift"), os.path.join(ROOT, "hands/checks/button_checks.swift"))
        # the program must not be able to touch the Mac: it holds no code that sends events, reads the screen or asks
        syms = self.ok("/usr/bin/nm", "-u", exe)
        self.assertNotRegex(syms, r"_CG(Event|Window|Preflight|Request)|_AX|SCScreenshot")
        r = run(exe, env=self.env)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertRegex(r.stdout, r"(?m)^\d+ checks, 0 failed$")


class Install(Mac):
    """build.sh install in a scratch clone, with a scratch HOME."""

    def setUp(self):
        self.repo = tempfile.mkdtemp(prefix="repo.", dir=self.tmp)
        shutil.copytree(os.path.join(ROOT, "hands"), os.path.join(self.repo, "hands"))
        self.git("init", "-q")
        self.git("add", "hands")
        self.git("-c", "user.name=t", "-c", "user.email=t@example.invalid", "-c", "commit.gpgsign=false",
                 "-c", "core.hooksPath=/dev/null", "commit", "-q", "-m", "x")
        self.sha = self.git("rev-parse", "HEAD").strip()
        keychains = self.ok("/usr/bin/security", "list-keychains")
        self.assertNotIn("login.keychain", keychains, "this HOME must not show the login keychain")

    def git(self, *a):
        return self.ok("/usr/bin/git", "-C", self.repo, *a)

    def refused(self, says, *args):
        r = run("/bin/bash", os.path.join(self.repo, "hands/build.sh"), *args, env=self.env)
        self.assertNotEqual(r.returncode, 0, r.stdout)
        self.assertIn(says, r.stderr)
        self.assertEqual(len(r.stderr.strip().splitlines()), 1, r.stderr)
        self.assertFalse(os.path.exists(os.path.join(self.home, "Applications")))

    def test_no_certificate(self):
        self.refused('no certificate named "Fleet Hands Signing"', "install", self.sha)
        self.refused('no certificate named "Fleet Hands Signing"', "install", self.sha, "2")

    def test_wrong_commit(self):
        self.refused("not at the commit", "install", "0" * 40)
        self.refused("full 40-character", "install", self.sha[:12])
        self.refused("full 40-character", "install")

    def test_changed_files(self):
        with open(os.path.join(self.repo, "hands/TestButton.swift"), "a") as f:
            f.write("// changed\n")
        self.refused("not committed", "install", self.sha)
        self.git("checkout", "-q", "--", "hands")
        open(os.path.join(self.repo, "hands/extra.swift"), "w").close()
        self.refused("not committed", "install", self.sha)

    def test_changed_script_git_was_told_to_overlook(self):
        self.git("update-index", "--skip-worktree", "hands/build.sh")
        with open(os.path.join(self.repo, "hands/build.sh"), "a") as f:
            f.write("# changed\n")
        self.assertEqual(self.git("status", "--porcelain"), "")
        self.refused("build.sh holds changes", "install", self.sha)

    def test_build_number(self):
        for bad in ("0", "x", "2;ls", "1000"):
            self.refused("build number", "install", self.sha, bad)


class Source(unittest.TestCase):
    """Read on every system: the app takes no option, variable or settings file, and asks for nothing by itself."""

    def test_no_outside_input(self):
        names = [n for n in os.listdir(os.path.join(ROOT, "hands")) if n.endswith(".swift")]
        self.assertTrue(names)
        for n in names:
            with open(os.path.join(ROOT, "hands", n)) as f:
                code = re.sub(r"//.*", "", f.read())
            for word in ("CommandLine", "ProcessInfo", "getenv", "environ", "UserDefaults", "NSAppleEventManager",
                         "Process()", "dlopen", "NSAppleScript", "contentsOf"):
                self.assertNotIn(word, code, n)


if __name__ == "__main__":
    unittest.main()

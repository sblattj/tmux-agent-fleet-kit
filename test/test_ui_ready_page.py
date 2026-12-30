#!/usr/bin/env python3
"""The Fleet UI page that comes ready built with a kit release (#1021): used when it fits, never when it doesn't.

The release is a file:// folder written by the same `pack` the workflow runs. Every case runs on a copy of the kit, and
"no bun" is a PATH of system folders with a home of its own.
Run: python3 -m unittest test.test_ui_ready_page -v"""
import gzip
import io
import json
import os
import shutil
import subprocess
import sys
import tarfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import test_ui_page_old as old_page  # noqa: E402
from ui_harness import ROOT  # noqa: E402

NO_BUN = "FAIL bun was not found. It builds the Fleet UI page. To install it, run in a terminal: "
SYSTEM = "/usr/bin:/bin:/usr/sbin:/sbin"


class Ready(old_page.Case):
    def setUp(self):
        old_page.Case.setUp(self)
        self.pages = os.path.join(self.tmp, "releases")
        self.env["FLEET_UI_PAGES"] = "file://" + self.pages

    def version(self, kit=None):
        with open(os.path.join(kit or self.kit, "VERSION")) as f:
            return f.read().strip()

    def publish(self, kit=None, body="ready page", at=None):
        """What ready-page.yml puts on the release of KIT's version; AT files it under another version."""
        kit = kit or self.kit
        dist = os.path.join(kit, "ui", "dist")
        keep = os.path.join(self.tmp, "kept-dist")
        if os.path.isdir(dist):
            os.rename(dist, keep)
        stamp = subprocess.run([sys.executable, "-c", "import sys; sys.path.insert(0, 'lib'); import fleet_ui; "
                                "print(fleet_ui.page_inputs())"], cwd=kit, env=self.env, capture_output=True, text=True).stdout
        old_page.write(os.path.join(dist, "index.html"), old_page.PAGE % body)
        old_page.write(os.path.join(dist, "assets", "a.js"), "ready()\n")
        old_page.write(os.path.join(dist, "built-from.txt"), stamp)
        v = self.version(kit)
        out = os.path.join(self.pages, "v" + (at or v))
        p = subprocess.run([sys.executable, os.path.join(kit, "lib", "fleet_ui_page.py"), "pack", "--out", out,
                            "--commit", "c" * 40], env=self.env, capture_output=True, text=True, timeout=60)
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        shutil.rmtree(dist)
        if os.path.isdir(keep):
            os.rename(keep, dist)
        if at:
            for ext in ("json", "tar.gz"):
                os.rename(os.path.join(out, "fleet-page-%s.%s" % (v, ext)), os.path.join(out, "fleet-page-%s.%s" % (at, ext)))
        return os.path.join(out, "fleet-page-%s" % (at or v))

    def no_bun(self):
        if shutil.which("bun", path=SYSTEM):
            self.skipTest("this computer has bun in a system folder")
        home = os.path.join(self.tmp, "bare-home")
        os.makedirs(home, exist_ok=True)
        return {"HOME": home, "PATH": SYSTEM}

    def build(self, *more, **extra):
        return self.py("sys.exit(fleet_ui.main(['build', '--client'] + %r))" % (list(more),), **extra)

    def bun_ran(self):
        return os.path.exists(self.env["BUN_LOG"])

    def assertNothingUsed(self, p):
        self.assertEqual(p.returncode, 1, p.stdout + p.stderr)
        self.assertIn(NO_BUN, p.stderr)
        self.assertFalse(os.path.exists(self.dist), "no page, so nothing wrong is served")
        self.assertEqual(self.left_over(), [])


class TestNoBun(Ready):
    def open_it(self):
        return self.py("from unittest import mock\n"
                       "with mock.patch.object(fleet_ui, 'ensure_hub', return_value='http://127.0.0.1:1/?t=x'):\n"
                       "    sys.exit(fleet_ui.main(['open', '--browser']))", **self.no_bun())

    def test_the_ready_page_opens_and_without_it_the_message_shows(self):
        p = self.open_it()  # the control: the same start, nothing on the release
        self.assertNothingUsed(p)
        self.assertIn("this release has no ready page (yet)", p.stdout)
        self.assertFalse(os.path.exists(self.opened))
        self.publish()
        p = self.open_it()  # and the next open picks it up
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertIn("OK fleet ui: browser", p.stdout)
        self.assertIn("ready page", self.body())
        self.assertEqual(self.left_over(), [])
        shutil.rmtree(self.pages)  # offline from here on
        p = self.open_it()
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertNotIn("looking for", p.stdout, "a page that fits is opened without asking the network")

    def test_the_hub_serves_it(self):
        import ui_harness
        self.publish()
        self.assertEqual(self.build(**self.no_bun()).returncode, 0)
        with unittest.mock.patch.object(ui_harness, "LIB", os.path.join(self.kit, "lib")), self.hub() as h:
            code, body, _ = h.get("/app/?t=" + h.token)
            self.assertEqual(code, 200)
            self.assertIn("ready page", body if isinstance(body, str) else body.decode())
            old_page.write(os.path.join(self.dist, "assets", "a.js"), "broken")
            self.assertEqual(h.get("/app/?t=" + h.token)[0], 503, "a page damaged on disk is not served")

    def test_an_old_page_opens_when_the_network_is_down(self):
        self.page()
        self.env["FLEET_UI_PAGES"] = "http://127.0.0.1:9/nothing-listens"
        p = self.open_it()
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertIn("Is this computer online?", p.stdout)
        self.assertIn("Opening the old one", p.stderr)
        self.assertIn("old page", self.body())

    def test_a_release_without_a_page_is_not_called_offline(self):
        """A 404 over HTTP/2 ends macOS's curl 8.7.1 with 56, as a broken connection does; the status tells them apart."""
        curl = os.path.join(self.bin, "curl")
        for status, want in (("404", "this release has no ready page (yet)"), ("000", "Is this computer online?")):
            old_page.write(curl, "#!/bin/sh\nprintf 'curl: (56) it ended\\n%s' >&2\nexit 56\n" % status, 0o755)
            self.assertIn(want, self.ui("page").stdout)

    def test_a_network_that_never_answers_ends_in_time(self):
        import socket
        import time
        s = socket.socket()
        self.addCleanup(s.close)
        s.bind(("127.0.0.1", 0))
        s.listen(5)  # takes the connection and says nothing
        self.page()
        self.env["FLEET_UI_PAGES"] = "http://127.0.0.1:%d" % s.getsockname()[1]
        t = time.monotonic()
        p = self.open_it()
        self.assertLess(time.monotonic() - t, 30)
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertIn("Opening the old one", p.stderr)


class TestOnlyTheRightPage(Ready):
    def test_a_page_of_another_version_is_refused(self):
        old_page.write(os.path.join(self.kit, "VERSION"), "0.8.1\n")
        self.publish(at="0.9.0")
        old_page.write(os.path.join(self.kit, "VERSION"), "0.9.0\n")
        p = self.build(**self.no_bun())
        self.assertNothingUsed(p)
        self.assertIn("is for v0.8.1, this kit is v0.9.0", p.stderr)
        self.publish()  # the control: this version's own
        self.assertEqual(self.build(**self.no_bun()).returncode, 0)

    def test_a_damaged_page_is_refused_and_named(self):
        f = self.publish()
        with open(f + ".tar.gz", "rb") as fh:
            good = fh.read()
        for what, data in (("a changed byte", good[:-9] + bytes([good[-9] ^ 1]) + good[-8:]), ("cut short", good[:-20]),
                           ("not an archive", b"<html>sign in</html>")):
            with self.subTest(what):
                with open(f + ".tar.gz", "wb") as fh:
                    fh.write(data)
                p = self.build(**self.no_bun())
                self.assertNothingUsed(p)
                self.assertIn("wrong checksum", p.stderr)
                self.assertIn("fleet-page-%s.tar.gz" % self.version(), p.stderr)
        with open(f + ".tar.gz", "wb") as fh:
            fh.write(good)
        self.assertEqual(self.build(**self.no_bun()).returncode, 0)

    def test_a_damaged_record_is_refused(self):
        f = self.publish()
        old_page.write(f + ".json", "{not json")
        p = self.build(**self.no_bun())
        self.assertNothingUsed(p)
        self.assertIn(".json is damaged", p.stderr)

    def test_a_refused_page_keeps_the_old_one_and_bun_still_builds(self):
        f = self.publish()
        old_page.write(f + ".tar.gz", "damaged")
        self.page("0" * 64)
        self.assertEqual(self.build(**self.no_bun()).returncode, 1)
        self.assertIn("old page", self.body())
        p = self.build()
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertIn("wrong checksum", p.stderr)
        self.assertIn("new page", self.body())

    def test_unsafe_names_in_an_archive_are_refused(self):
        import hashlib
        f = self.publish()
        with open(f + ".json") as fh:
            good = json.load(fh)
        for name, kind in (("../out.html", tarfile.REGTYPE), ("/tmp/out.html", tarfile.REGTYPE),
                           ("index.html", tarfile.SYMTYPE)):
            with self.subTest(name=name, kind=kind):
                raw = io.BytesIO()
                with tarfile.open(fileobj=raw, mode="w") as t:
                    m = tarfile.TarInfo(name)
                    m.type, m.linkname = kind, "/etc/hosts" if kind == tarfile.SYMTYPE else ""
                    t.addfile(m, io.BytesIO(b""))
                data = gzip.compress(raw.getvalue())
                with open(f + ".tar.gz", "wb") as fh:
                    fh.write(data)
                old_page.write(f + ".json", json.dumps(dict(good, sha256=hashlib.sha256(data).hexdigest(), size=len(data))))
                p = self.build(**self.no_bun())
                self.assertNothingUsed(p)
                self.assertIn("holds %r" % name, p.stderr)

    def test_an_edited_ui_builds_with_bun(self):
        self.publish()
        p = self.build()  # the control: unchanged, so bun is not needed
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertFalse(self.bun_ran())
        with open(os.path.join(self.kit, "ui", "src", "App.tsx"), "a") as f:
            f.write("// mine\n")
        self.assertTrue(self.old(), "the installed ready page is old at once")
        p = self.build()
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertIn("ui/ here is not the source of v", p.stdout)
        self.assertTrue(self.bun_ran())
        self.assertIn("new page", self.body())
        self.assertFalse(os.path.exists(os.path.join(self.dist, "ready.json")), "a page built here carries no record")

    def test_from_source_always_builds(self):
        self.publish()
        self.assertEqual(self.build("--from-source").returncode, 0)
        self.assertTrue(self.bun_ran())
        self.assertIn("new page", self.body())

    def test_a_page_damaged_after_the_install_is_fetched_again(self):
        self.publish()
        self.assertEqual(self.build().returncode, 0)
        built = "print(fleet_ui.client_built())"
        self.assertEqual(self.py(built).stdout, "True\n")
        for hurt in (lambda: old_page.write(os.path.join(self.dist, "assets", "a.js"), "x"),
                     lambda: os.remove(os.path.join(self.dist, "assets", "a.js")),
                     lambda: old_page.write(os.path.join(self.dist, "ready.json"), "")):
            hurt()
            self.assertEqual(self.py(built).stdout, "False\n")
            self.assertEqual(self.build(**self.no_bun()).returncode, 0)
            self.assertEqual(self.py(built).stdout, "True\n")


class TestCommands(Ready):
    def test_page_runs_for_a_lane_and_never_builds(self):
        p = self.ui("page", FLEET_ROLE="route")
        self.assertEqual(p.returncode, 1, p.stderr)
        self.assertIn("no ready page was installed", p.stdout)
        self.assertFalse(self.bun_ran())
        self.publish()
        self.assertIn("the ready page of v", self.ui("page", FLEET_ROLE="route").stdout)
        self.assertIn("already here", self.ui("page").stdout)

    def test_check_passes_a_good_release_and_fails_a_bad_one(self):
        def check():
            return subprocess.run([sys.executable, os.path.join(self.kit, "lib", "fleet_ui_page.py"), "check"],
                                  env=self.env, capture_output=True, text=True, timeout=60)
        self.assertEqual(check().returncode, 1, "nothing published yet")
        f = self.publish()
        p = check()
        self.assertEqual(p.returncode, 0, p.stdout)
        self.assertIn("built from commit " + "c" * 40, p.stdout)
        self.assertFalse(os.path.exists(self.dist), "check installs nothing")
        old_page.write(f + ".tar.gz", "swapped")
        self.assertEqual(check().returncode, 1)

    def test_pack_is_the_same_twice_and_refuses_an_old_build(self):
        with open(self.publish() + ".tar.gz", "rb") as f:
            first = f.read()
        with open(self.publish() + ".tar.gz", "rb") as f:
            self.assertEqual(first, f.read())
        self.page("0" * 64)
        p = subprocess.run([sys.executable, os.path.join(self.kit, "lib", "fleet_ui_page.py"), "pack", "--out", self.pages,
                            "--commit", "c"], env=self.env, capture_output=True, text=True, timeout=60)
        self.assertNotEqual(p.returncode, 0)
        self.assertIn("was not built from this ui/", p.stderr)

    def test_a_fresh_install_brings_the_page(self):
        home = os.path.join(self.tmp, "fresh-home")
        os.makedirs(home)

        def install(**extra):
            env = dict({k: v for k, v in self.env.items() if not k.startswith(("CODEX_", "XDG_"))}, HOME=home,
                       FLEET_PREFIX=os.path.join(home, ".local"), FLEET_CDP_INSTALL="0", **extra)
            p = subprocess.run(["bash", os.path.join(self.kit, "install", "codex.sh"), "--no-desks", "--prefix",
                                os.path.join(home, ".local")], env=env, capture_output=True, text=True, timeout=120)
            self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
            return p.stdout
        self.assertIn("no ready page was installed", install())  # the control: nothing published, the install goes on
        self.assertFalse(os.path.exists(self.dist))
        self.publish()
        self.assertIn("OK fleet ui page: the ready page of v", install())
        self.assertTrue(os.path.isfile(os.path.join(self.dist, "ready.json")))
        self.assertFalse(self.bun_ran())

    def test_every_installer_fetches_it_before_the_desks(self):
        for cli in ("agy", "claude", "codex", "kiro", "opencode"):
            with open(os.path.join(ROOT, "install", cli + ".sh")) as f:
                text = f.read()
            self.assertIn("fc_ui_page\nfc_desks_up %s\n" % cli, text)


class TestUpdate(Ready, old_page.TestAfterUpdate):
    """bin/fleet-update brings the page of the new version. FLEET_TEST_OLD_UPDATER works here too."""

    def setUp(self):
        old_page.TestAfterUpdate.setUp(self)
        self.pages = os.path.join(self.tmp, "releases")
        self.env["FLEET_UI_PAGES"] = "file://" + self.pages

    def new_release(self):
        self.publish(kit=self.src)

    def test_a_clone_gets_the_new_page(self):
        self.page(self.current())
        out = self.update(FLEET_NAME="ROUTE", FLEET_ROLE="route")  # the control: not on the release yet
        self.assertIn("To get the new one, run: fleet ui build --client", out)
        self.assertIn("Fleet UI: v0.9.0 has no ready page yet. To look again later, run: fleet ui page", out)
        self.assertIn("old page", self.body())
        self.new_release()
        out = self.update(FLEET_NAME="ROUTE", FLEET_ROLE="route")
        self.assertIn("Fleet UI: the page of v0.9.0 is in place", out)
        self.assertIn("ready page", self.body())
        self.assertFalse(self.old())
        self.assertFalse(self.bun_ran())
        self.assertNotIn("Fleet UI:", self.update(), "and says nothing the next time")

    def test_a_page_that_still_fits_is_said_to(self):
        self.new_release()
        self.update()
        old_page.write(os.path.join(self.src, "VERSION"), "0.10.0\n")  # the next release, with the same ui/
        self.git(self.src, "commit", "-q", "-am", "c3")
        self.git(self.src, "tag", "-a", "v0.10.0", "-m", "v0.10.0")
        self.git(self.src, "push", "-q", "origin", "main", "v0.10.0")
        out = self.update("v0.10.0")
        self.assertIn("updated: v0.9.0 -> v0.10.0", out)
        self.assertIn("v0.10.0 has no ready page yet; the page you have still fits. To look again", out)
        self.assertNotIn("older kit", out)
        self.new_release()
        self.assertIn("Fleet UI: the page of v0.10.0 is in place", self.update("v0.10.0"))
        self.assertNotIn("Fleet UI:", self.update("v0.10.0"))

    def test_offline_is_not_called_a_release_without_a_page(self):
        self.assertNotIn("no ready page yet", self.update(FLEET_UI_PAGES="http://127.0.0.1:9/nothing-listens"))

    def test_a_first_page_comes_with_the_update(self):
        self.new_release()
        self.assertIn("the page of v0.9.0 is in place", self.update())
        self.assertIn("ready page", self.body())

    def test_a_damaged_one_is_named_and_the_update_goes_on(self):
        self.page(self.current())
        self.new_release()
        old_page.write(os.path.join(self.pages, "v0.9.0", "fleet-page-0.9.0.tar.gz"), "damaged")
        out = self.update()
        self.assertIn("the ready page was refused", out)
        self.assertIn("old page", self.body())

    def test_a_copied_install_gets_it_too(self):
        self.page(self.current())
        self.new_release()
        shutil.rmtree(os.path.join(self.kit, ".git"))
        tars = os.path.join(self.tmp, "tars")
        os.makedirs(tars)
        self.git(self.src, "archive", "--format=tar.gz", "--prefix=kit-0.9.0/", "-o",
                 os.path.join(tars, "v0.9.0.tar.gz"), "v0.9.0")
        old_page.write(os.path.join(tars, "api", "releases", "latest"), json.dumps({"tag_name": "v0.9.0"}))
        out = self.update(FLEET_UPDATE_API="file://%s/api" % tars, FLEET_UPDATE_TARBALLS="file://%s" % tars)
        self.assertIn("Fleet UI: the page of v0.9.0 is in place", out)
        self.assertNotIn("left the page unbuilt", out)
        self.assertIn("ready page", self.body())


# the cases of test_ui_page_old.py run there
for _name in [n for n in dir(old_page.TestAfterUpdate) if n.startswith("test_")]:
    setattr(TestUpdate, _name, None)
del _name


if __name__ == "__main__":
    unittest.main()

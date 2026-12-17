"""Issue #858: the AUTH sign-in view (lib/fleet_signin_view.py, bin/fleet-signin-view), `fleet auth tab`, and
`fleet show --probe`.

State and text cases use a temp FLEET_STATE with hand-written slot.json and auth-log rows: free, active, stale, ended,
the tab link from the slot, a `tab` row and an auth-<id> lease, and the screen at 100 and 48 columns. The picture cases
start one headless test browser on its own throwaway profile and debug port (--use-mock-keychain, never the human's
browser, never Google Chrome) with a data: page that repaints, and check the stream: more than two frames (so every
frame was acked), the kept rate capped at fps, the captureScreenshot fallback, a tab that is not open giving no
picture, and nothing written to disk. No tmux anywhere: FLEET_GFX and TERM pick fleet show's mode."""
import glob
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
import urllib.parse
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, os.path.join(ROOT, "lib"))
VIEW = os.path.join(ROOT, "bin", "fleet-signin-view")
SHOW = os.path.join(ROOT, "bin", "fleet-show")
FA = os.path.join(ROOT, "bin", "fleet-auth")
TID = "5555B687D3835E248CDDCE0BEE89306B"
BROWSERS = ("/Applications/Helium.app/Contents/MacOS/Helium", "/Applications/Chromium.app/Contents/MacOS/Chromium",
            "chromium", "chromium-browser", "chrome-headless-shell")
PAGE = ("data:text/html,<body style='margin:0'><div id=b style='width:100vw;height:100vh'></div><script>"
        "let i=0;setInterval(()=>{i++;document.getElementById('b').style.background='hsl('+(i*37%360)+',80%,50%)'},50)"
        "</script></body>")

SANDBOX_DIED = re.compile(r"No usable sandbox|setuid sandbox|Failed to move to new namespace|zygote_host_impl_linux"
                          r"|ZygoteHostImpl::Init")  # as in test_auth_idp_front.py


def iso(secs_ago=0):
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() - secs_ago))


def clean_env(**kw):
    env = {k: v for k, v in os.environ.items() if not k.startswith(("FLEET_", "CDP_", "TMUX"))}
    env.update(kw)
    return env


def png(w, h, rgb):
    """A plain w x h PNG made in memory."""
    import struct
    import zlib
    raw = b"".join(b"\0" + bytes(rgb) * w for _ in range(h))

    def chunk(t, d):
        return struct.pack(">I", len(d)) + t + d + struct.pack(">I", zlib.crc32(t + d) & 0xffffffff)
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", w, h, 8, 2, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(raw)) + chunk(b"IEND", b""))


def find_browser():
    cands = [os.environ.get("FLEET_TEST_BROWSER") or ""] + list(BROWSERS)
    cands += sorted(glob.glob(os.path.expanduser(
        "~/Library/Caches/ms-playwright/chromium_headless_shell-*/*/chrome-headless-shell")))
    cands += sorted(glob.glob(os.path.expanduser("~/.cache/ms-playwright/chromium_headless_shell-*/*/chrome-headless-shell")))
    for c in cands:
        p = c if os.path.isabs(c) else (shutil.which(c) if c else "")
        if p and os.path.isfile(p) and os.access(p, os.X_OK) and "Google Chrome" not in p:
            return p
    return ""


class StateCase(unittest.TestCase):
    def setUp(self):
        self.st = tempfile.mkdtemp(prefix="signin-view.")
        os.makedirs(os.path.join(self.st, "auth"))
        self.art = os.path.join(self.st, "cdp-art")
        os.makedirs(self.art)
        self.old = {k: os.environ.get(k) for k in ("FLEET_STATE", "CDP_ARTIFACT_DIR", "FLEET_AUTH_SLOT_SECS")}
        os.environ.update(FLEET_STATE=self.st, CDP_ARTIFACT_DIR=self.art)
        os.environ.pop("FLEET_AUTH_SLOT_SECS", None)
        import fleet_signin_view as V
        self.V = V

    def tearDown(self):
        for k, v in self.old.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        shutil.rmtree(self.st, ignore_errors=True)

    def log(self, *rows):
        with open(os.path.join(self.st, "auth", "auth-log.jsonl"), "a") as f:
            for r in rows:
                f.write(json.dumps(r) + "\n")

    def slot(self, **kw):
        d = dict({"id": "A2", "at": iso(5), "by": "AUTH", "for": "lane-x", "what": "tracker web sign-in",
                  "flow": "password"}, **kw)
        with open(os.path.join(self.st, "auth", "slot.json"), "w") as f:
            json.dump(d, f)

    def running(self, match=None, **slotkw):
        rows = [{"id": "A1", "at": iso(60), "event": "requested", "by": "lane-x", "for": "lane-x",
                 "what": "tracker token expired"},
                {"id": "A2", "at": iso(5), "event": "started", "by": "AUTH", "for": "lane-x",
                 "what": "tracker web sign-in", "flow": "password", "ask": "A1", "site": "tracker"}]
        if match:
            rows.append({"id": "A2", "at": iso(2), "event": "number-shown", "by": "AUTH", "for": "lane-x",
                         "what": "tracker web sign-in", "match": match})
        self.log(*rows)
        self.slot(**slotkw)

    # ---- takeover
    def test_free_slot_is_no_takeover(self):
        self.assertIsNone(self.V.takeover())
        self.assertFalse(self.V.is_signin_active())

    def test_running_signin_is_a_takeover_with_its_facts(self):
        self.running(match="47")
        s = self.V.takeover()
        self.assertTrue(self.V.is_signin_active())
        self.assertEqual((s["id"], s["for"], s["ask"], s["askWhat"], s["site"], s["match"], s["flow"]),
                         ("A2", "lane-x", "A1", "tracker token expired", "tracker", "47", "password"))
        self.assertEqual(s["tab"], "")

    def test_now_accepts_epoch_seconds_and_naive_utc(self):
        import datetime
        self.running(match="47")
        for now in (time.time(), int(time.time()), datetime.datetime.utcnow(),
                    datetime.datetime.now(datetime.timezone.utc)):
            s = self.V.takeover(now)
            self.assertIsNotNone(s, repr(now))
            self.assertEqual(s["match"], "47")

    def test_stale_slot_is_no_takeover(self):
        os.environ["FLEET_AUTH_SLOT_SECS"] = "1"
        self.running()
        self.slot(at=iso(30))
        self.assertIsNone(self.V.takeover())

    def test_ended_signin_is_no_takeover(self):
        self.running()
        self.log({"id": "A2", "at": iso(0), "event": "ended", "by": "AUTH", "for": "lane-x", "what": "x",
                  "result": "ok"})
        self.assertIsNone(self.V.takeover())

    def test_tab_comes_only_from_slot_tab_row_or_auth_lease(self):
        self.running()
        self.assertEqual(self.V.takeover()["tab"], "")
        with open(os.path.join(self.art, "lease-chrome-%s.json" % ("B" * 32)), "w") as f:
            json.dump({"nonce": "n", "pid": 1, "label": "some-other-lane", "targetId": "B" * 32}, f)
        self.assertEqual(self.V.takeover()["tab"], "", "a lease for another label is never picked")
        with open(os.path.join(self.art, "lease-chrome-%s.json" % ("C" * 32)), "w") as f:
            json.dump({"nonce": "n", "pid": 1, "label": "auth-a2-tracker", "targetId": "C" * 32}, f)
        self.assertEqual((self.V.takeover()["tab"], self.V.takeover()["tabFrom"]), ("C" * 32, "lease"))
        self.log({"id": "A2", "at": iso(1), "event": "tab", "by": "AUTH", "for": "lane-x", "what": "x", "target": TID})
        self.assertEqual((self.V.takeover()["tab"], self.V.takeover()["tabFrom"]), (TID, "log"))
        self.slot(tab="D" * 32)
        self.assertEqual((self.V.takeover()["tab"], self.V.takeover()["tabFrom"]), ("D" * 32, "slot"))

    # ---- the screen
    def test_lines_fit_width_and_rows_and_show_the_number_big(self):
        self.running(match="47")
        s = self.V.takeover()
        big = self.V._auth().big("47").replace("#", "\u2588").split("\n")
        for w, r in ((100, 34), (48, 34), (48, 12)):
            out = self.V.lines(s, w, r, color=True)
            self.assertLessEqual(len(out), r)
            for ln in out:
                self.assertLessEqual(self.V.width_of(ln), w, (w, ln))
        plain = "\n".join(self.V.lines(s, 100, 34))
        for want in ("SIGN-IN A2", "asked by lane-x (A1: tracker token expired)", "> number to match",
                     "x fresh sign-in", "back to the lane", "NUMBER TO MATCH", "AUTH log today: 1 sign-in, 0 anomalies"):
            self.assertIn(want, plain)
        for row in big:
            self.assertIn(row.rstrip(), plain)
        self.assertIn("the sign-in tab: no tab linked", "\n".join(self.V.lines(s, 100, 34, gfx="symbols")))

    def test_ladder_without_a_number_marks_the_signin_current(self):
        self.running()
        plain = "\n".join(self.V.lines(self.V.takeover(), 100, 34))
        self.assertIn("> fresh sign-in", plain)
        self.assertNotIn("NUMBER TO MATCH", plain)

    def test_wide_number_falls_back_to_spaced_digits_on_a_phone(self):
        self.running(match="123456")
        out = self.V.lines(self.V.takeover(), 48, 34)
        self.assertIn("  1 2 3 4 5 6", out)

    @unittest.skipUnless(shutil.which("chafa"), "chafa not installed")
    def test_kitty_picture_takes_exactly_its_rows_and_each_frame_replaces_the_last(self):
        self.running(match="47")
        st = self.V.takeover()
        for tmux in ("", os.path.join(self.st, "no-such-socket") + ",1,0"):
            if tmux:
                os.environ["TMUX"] = tmux  # a socket that does not exist: chafa only reads it, the shim drops sets
            else:
                os.environ.pop("TMUX", None)
            try:
                self.V.KITTY.update(id=None, tmux=False, drawn=False)
                first = self.V.lines(st, 100, 34, frame=png(160, 100, (200, 30, 90)), gfx="kitty")
                second = self.V.lines(st, 100, 34, frame=png(160, 100, (30, 90, 200)), gfx="kitty")
            finally:
                os.environ.pop("TMUX", None)
            for out in (first, second):
                self.assertLessEqual(len(out), 34)
                pic = [i for i, ln in enumerate(out) if "\x1b_G" in ln]
                self.assertEqual(len(pic), 1, "one line draws the picture")
                ln = out[pic[0]]
                self.assertTrue(ln.startswith("\x1b7") and ln.endswith("\x1b8"), "cursor saved and restored")
                n = int(re.search(r"\br=(\d+)", ln).group(1))
                self.assertGreater(n, 1)
                self.assertEqual(out[pic[0] - n + 1:pic[0]], [""] * (n - 1), "blank rows the picture covers")
                self.assertIn("\x1b[%dA" % (n - 1), ln)
                for x in out:
                    self.assertLessEqual(self.V.width_of(x), 100, repr(x[:60]))
                self.assertEqual(out[-1], "AUTH log today: 1 sign-in, 0 anomalies")
            if tmux:
                self.assertIn("\x1bPtmux;", "".join(second), "wrapped for tmux passthrough")
                old = re.search(r"\x1b_Ga=T[^;]*?\bi=(\d+)", "".join(first)).group(1)
                self.assertIn("a=d,d=I,i=%s," % old, "".join(second), "the old image goes by its own id")
                self.assertNotIn("d=A", "".join(second), "never every image: other panes keep theirs")
            else:
                self.assertNotIn("a=d", "".join(first))
                self.assertIn("\x1b_Ga=d,d=A,q=2\x1b\\", "".join(second))
            self.assertIn("a=d", self.V.clear_picture())
            self.assertEqual(self.V.clear_picture(), "", "nothing left to clear")

    def test_keys(self):
        self.running(match="47")
        s = self.V.takeover()
        self.assertIn("A2 number-shown", self.V.keys("l", s))
        on = self.V.PICTURE["on"]
        self.assertEqual(self.V.keys("p", s), "picture %s" % ("off" if on else "on"))
        self.V.keys("p", s)
        self.assertIsNone(self.V.keys("x", s))

    def test_cli_once_and_json(self):
        self.running(match="47")
        env = clean_env(FLEET_STATE=self.st, CDP_ARTIFACT_DIR=self.art)
        p = subprocess.run([sys.executable, VIEW, "--once", "--gfx", "text", "--size", "100x34"], env=env,
                           capture_output=True, text=True, timeout=30)
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertIn("NUMBER TO MATCH", p.stdout)
        p = subprocess.run([sys.executable, VIEW, "--json"], env=env, capture_output=True, text=True, timeout=30)
        self.assertEqual(json.loads(p.stdout)["match"], "47")
        os.remove(os.path.join(self.st, "auth", "slot.json"))
        p = subprocess.run([sys.executable, VIEW, "--once", "--gfx", "text", "--size", "100x34"], env=env,
                           capture_output=True, text=True, timeout=30)
        self.assertIn("none running", p.stdout)
        p = subprocess.run([sys.executable, VIEW, "--until-idle", "--gfx", "text"], env=env, capture_output=True,
                           text=True, timeout=30)
        self.assertEqual(p.returncode, 0)

    # ---- fleet auth tab
    def auth(self, *args, role="auth"):
        env = clean_env(FLEET_STATE=self.st, FLEET_ROLE=role, FLEET_NAME="AUTH" if role == "auth" else "W1")
        return subprocess.run([FA, *args], env=env, capture_output=True, text=True, timeout=30)

    def test_auth_tab_links_the_slot_and_logs_a_row(self):
        self.running()
        p = self.auth("tab", TID)
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        with open(os.path.join(self.st, "auth", "slot.json")) as f:
            self.assertEqual(json.load(f)["tab"], TID)
        with open(os.path.join(self.st, "auth", "auth-log.jsonl")) as f:
            rows = [json.loads(x) for x in f]
        self.assertEqual((rows[-1]["event"], rows[-1]["id"], rows[-1]["target"]), ("tab", "A2", TID))
        self.assertEqual(self.V.takeover()["tab"], TID)

    def test_auth_tab_refusals(self):
        self.assertNotEqual(self.auth("tab", TID).returncode, 0, "no sign-in in progress")
        self.running()
        p = self.auth("tab", TID, role="worker")
        self.assertNotEqual(p.returncode, 0)
        self.assertIn("only AUTH", p.stdout + p.stderr)
        p = self.auth("tab", "https://example.invalid/login")
        self.assertNotEqual(p.returncode, 0)
        self.assertIn("target id", p.stdout + p.stderr)


class ProbeCase(unittest.TestCase):
    def probe(self, **kw):
        env = clean_env(**kw)
        p = subprocess.run(["bash", SHOW, "--probe"], env=env, capture_output=True, text=True, timeout=30)
        self.assertEqual(p.returncode, 0, p.stderr)
        return p.stdout.split(" ", 1)[0]

    def test_probe_picks_fleet_shows_mode_without_an_image(self):
        self.assertEqual(self.probe(TERM="xterm-ghostty"), "kitty" if shutil.which("chafa") else "text")
        self.assertEqual(self.probe(TERM="xterm-256color"), "symbols" if shutil.which("chafa") else "text")
        self.assertEqual(self.probe(FLEET_GFX="text"), "text")
        self.assertEqual(self.probe(TERM="xterm-ghostty", FLEET_CHAFA_BIN="no-such-chafa-858"), "text")
        self.assertEqual(self.probe(FLEET_GFX="iterm"), "iterm")

    def test_the_view_draws_blocks_where_fleet_show_would_use_iterm(self):
        code = "import sys; sys.path.insert(0, %r); import fleet_signin_view as v; print(v.gfx_mode()[0])" % os.path.join(ROOT, "lib")
        for chafa, want in (("sh", "symbols"), ("no-such-chafa-857", "text")):
            p = subprocess.run([sys.executable, "-c", code], env=clean_env(FLEET_GFX="iterm", FLEET_CHAFA_BIN=chafa),
                               capture_output=True, text=True, timeout=30)
            self.assertEqual(p.stdout.strip(), want, p.stderr)


@unittest.skipUnless(find_browser(), "no test browser (FLEET_TEST_BROWSER, Helium, Chromium or a headless shell)")
class StreamCase(unittest.TestCase):
    """One headless test browser for the class: its own profile in a temp dir, a free debug port."""

    @classmethod
    def _start(cls, extra):
        """Start the browser; "" once its debug port answers, else its stderr."""
        cls.dir = tempfile.mkdtemp(prefix="signin-view-browser.")
        log = os.path.join(cls.dir, "stderr.log")
        with open(log, "wb") as err:
            cls.proc = subprocess.Popen(
                [find_browser(), "--headless=new", "--user-data-dir=" + cls.dir, "--remote-debugging-port=0",
                 "--no-first-run", "--no-default-browser-check", "--disable-sync", "--use-mock-keychain",
                 "--password-store=basic"] + extra + ["about:blank"],
                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=err, start_new_session=True)
        cls.base, end = "", time.time() + 30
        while time.time() < end and not cls.base and cls.proc.poll() is None:
            try:
                with open(os.path.join(cls.dir, "DevToolsActivePort")) as f:
                    base = "http://127.0.0.1:%s" % f.read().split()[0]
                urllib.request.urlopen(base + "/json/version", timeout=2).read()
                cls.base = base
            except (OSError, IndexError, ValueError):
                time.sleep(0.2)
        if cls.base:
            return ""
        with open(log, errors="replace") as f:
            return "exit %s, stderr: %s" % (cls.proc.poll(), f.read() or "(empty)")

    @classmethod
    def setUpClass(cls):
        try:  # any failure here (a missing module on main, too) still stops the browser: no tearDownClass then
            err = cls._start([])
            if err and sys.platform.startswith("linux") and SANDBOX_DIED.search(err):
                # Ubuntu 24.04 and later block the sandbox of a Chromium snapshot build through AppArmor (#576; GitHub's
                # runners ship one). This throwaway instance only loads the data: page above: relaunch it once without.
                print("signin-view: the test browser cannot start its sandbox here; relaunched once with --no-sandbox",
                      file=sys.stderr)
                cls.tearDownClass()
                err = cls._start(["--no-sandbox"])
            if err:
                raise RuntimeError("the test browser opened no debug port: " + err[:3000])
            req = urllib.request.Request(cls.base + "/json/new?" + urllib.parse.quote(PAGE, safe=""), method="PUT")
            cls.tid = json.loads(urllib.request.urlopen(req, timeout=10).read())["id"]
            import fleet_signin_view as V
            cls.V = V
        except BaseException:
            cls.tearDownClass()
            raise

    @classmethod
    def tearDownClass(cls):
        try:
            cls.proc.terminate()
            cls.proc.wait(timeout=10)
        except Exception:
            cls.proc.kill()
        shutil.rmtree(cls.dir, ignore_errors=True)

    def wait_kept(self, s, n, secs=15):
        end = time.time() + secs
        while time.time() < end and s.kept < n and not s.error:
            time.sleep(0.05)

    def test_screencast_streams_acked_frames_at_the_capped_rate(self):
        s = self.V.Stream(self.base, self.tid, fps=2)
        try:
            self.wait_kept(s, 1)
            t0, k0 = time.monotonic(), s.kept
            time.sleep(3)
            secs, kept, seen = time.monotonic() - t0, s.kept - k0, s.seen
        finally:
            s.stop()
        self.assertEqual(s.error, "")
        self.assertEqual(s.source, "screencast")
        self.assertGreater(seen, 2, "more than two frames means every frame was acked")
        self.assertGreaterEqual(kept, 2)
        self.assertLessEqual(kept, secs * 2 + 1, "kept at most fps a second")
        self.assertGreater(seen, s.kept, "frames beyond the cap were acked and dropped")
        self.assertTrue(s.frame().startswith(b"\x89PNG\r\n\x1a\n"))

    def test_screenshot_fallback_when_no_frame_comes(self):
        # headless test browsers keep screencasting even a still page, so the quiet-tab case is made by not starting
        # the screencast at all: the same loop must then keep captureScreenshot frames, still at most fps a second
        s = self.V.Stream(self.base, self.tid, fps=2, fallback_secs=0.5, screencast=False)
        try:
            end = time.time() + 15
            while time.time() < end and s.shots < 2 and not s.error:
                time.sleep(0.05)
            t0, k0 = time.monotonic(), s.kept
            time.sleep(2)
            secs, kept = time.monotonic() - t0, s.kept - k0
        finally:
            s.stop()
        self.assertEqual((s.seen, s.source), (0, "screenshot"))
        self.assertLessEqual(kept, secs * 2 + 1)
        self.assertEqual(s.error, "")
        self.assertGreaterEqual(s.shots, 1, "captureScreenshot frames were kept")
        self.assertTrue(s.frame().startswith(b"\x89PNG"))

    def test_a_tab_that_is_not_open_gives_no_picture(self):
        w = self.V.Watcher(self.base)
        w.follow({"tab": "F" * 32})
        end = time.time() + 10
        while time.time() < end and not w.stream.error:
            time.sleep(0.05)
        self.assertIsNone(w.frame())
        self.assertIn("not open", w.note)
        w.stop()
        self.assertIsNone(w.follow({"id": "A2", "tab": ""}))
        self.assertEqual(w.note, "no tab linked")

    def test_cli_draws_block_art_of_the_linked_tab_and_writes_nothing(self):
        if not shutil.which("chafa"):
            self.skipTest("chafa not installed")
        st = tempfile.mkdtemp(prefix="signin-view-cli.")
        tmp = tempfile.mkdtemp(prefix="signin-view-tmp.")
        try:
            os.makedirs(os.path.join(st, "auth"))
            with open(os.path.join(st, "auth", "auth-log.jsonl"), "w") as f:
                f.write(json.dumps({"id": "A9", "at": iso(3), "event": "started", "by": "AUTH", "for": "lane-y",
                                    "what": "test page", "flow": "session"}) + "\n")
            with open(os.path.join(st, "auth", "slot.json"), "w") as f:
                json.dump({"id": "A9", "at": iso(3), "by": "AUTH", "for": "lane-y", "what": "test page",
                           "flow": "session", "tab": self.tid}, f)
            before = set(os.listdir(st)) | {"auth"}
            env = clean_env(FLEET_STATE=st, FLEET_SIGNIN_CDP=self.base, TMPDIR=tmp, CDP_ARTIFACT_DIR=tmp)
            p = subprocess.run([sys.executable, VIEW, "--once", "--gfx", "symbols", "--size", "100x40"], env=env,
                               capture_output=True, text=True, timeout=60)
            self.assertEqual(p.returncode, 0, p.stderr)
            self.assertIn("the sign-in tab, live", p.stdout)
            plain = re.sub(r"\x1b\[[0-9;]*m", "", p.stdout)
            self.assertIn("> your signed-in browser", plain)
            self.assertRegex(p.stdout, r"\x1b\[[0-9;]*48;2;", "colored block art of the frame")
            self.assertEqual(os.listdir(tmp), [], "no frame on disk")
            self.assertEqual(set(os.listdir(st)) | {"auth"}, before)
            self.assertEqual(sorted(os.listdir(os.path.join(st, "auth"))), ["auth-log.jsonl", "slot.json"])
        finally:
            shutil.rmtree(st, ignore_errors=True)
            shutil.rmtree(tmp, ignore_errors=True)


if __name__ == "__main__":
    unittest.main()

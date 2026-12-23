"""`fleet browse wake-tab`: a lane's own hidden tab works by itself, before anyone asks the human to click it.

Quiet first (focus emulation, held while the caller's command runs), then the front for at most 5 s with the human's tab
and app put back, else a failure that names the step. Every case runs bin/fleet against its own headless browser (the
harness of test_auth_idp_front.py: own profile and port, mock keychain, killed after) with scratch state and a scratch
cdp-toolkit record folder; the human's browser and front app are never touched (lsappinfo and osascript are stubs).
Real Chromium always takes focus emulation, so the front cases run the same command with that one CDP call refused.
Skipped when no Chromium-family browser is found (FLEET_TEST_BROWSER names one)."""
import itertools
import json
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import unittest
import unittest.mock
from http.client import HTTPException

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import test_auth_idp_front as F  # noqa: E402  (as a module: a name bound here would run its suite again)

ROOT = os.path.dirname(HERE)
LIB = os.path.join(ROOT, "lib")
STATE_JS = "[document.visibilityState, document.hasFocus()]"
# What the caller's work sees: its own, separate connection to the tab, like a cdp-toolkit call.
READ = r"""
import json, os, sys, time
sys.path.insert(0, sys.argv[1])
import fleet_browse as b
t = b.targets()[sys.argv[2]]
print(json.dumps(b.page_eval(t["webSocketDebuggerUrl"], "[document.visibilityState, document.hasFocus()]")), flush=True)
open(sys.argv[3], "a").write("ran\n")
time.sleep(float(sys.argv[4])); sys.exit(int(sys.argv[5]))
"""
# The same command in a browser where some CDP calls do not work: REFUSE is a comma list of methods and paths.
REFUSING = r"""
import os, sys, time
sys.path.insert(0, sys.argv[1])
import fleet_browse as b, fleet_cdp_wake as w
no = os.environ["REFUSE"].split(",")
covered, fronted = os.environ.get("COVERED", "").split(","), []
call, http = b.Cdp.call, b.http
def refuse_call(self, method, params=None, timeout=None):
    if method in no and (params or {}).get("enabled") is not False:
        raise OSError("refused by the test")
    return call(self, method, params, timeout)
def refuse_http(path, *a, **k):
    if path.startswith("/json/activate/"):
        fronted.append(path)
    if "activate" in no and path.startswith("/json/activate/"):
        return ""  # answers, and nothing comes forward
    r = http(path, *a, **k)
    if "crash" in no and path.startswith("/json/activate/"):
        raise MemoryError("the step crashes right after it took the front")
    return r
b.Cdp.call, b.http = refuse_call, refuse_http
page_eval, only, slow = b.page_eval, os.environ.get("ONLY_FOCUS"), os.environ.get("SLOW_LOOK")
def real_focus(ws, expr, *a):
    v = page_eval(ws, expr, *a)  # a headless browser gives every window the focus; a real one gives it to one tab
    if expr == w.STATE_JS and only and v and not ws.endswith("/" + only):
        v[1] = False
    if expr == w.STATE_JS and v and ws.split("/")[-1] in covered and not fronted:
        return ["hidden", False]  # headless has no covered windows: in one, the selected tab reads hidden until it is raised
    if slow and ws.endswith("/" + slow) and not os.path.exists(os.environ["SLOW_LOOK_DONE"]):
        open(os.environ["SLOW_LOOK_DONE"], "w").close()
        time.sleep(0.5)  # the other tabs have answered by then
        b.http("/json/activate/" + os.environ["SLOW_LOOK_TO"])  # the human goes to another tab, then it takes long
        time.sleep(3)
    return v
b.page_eval = real_focus
sys.exit(w.main(sys.argv[2:]))
"""


class WakeTab(F.FrontBrowser, unittest.TestCase):
    def setUp(self):
        self.t = tempfile.mkdtemp(prefix="wake-tab.")
        self.addCleanup(shutil.rmtree, self.t, True)
        self.art, self.bin = os.path.join(self.t, "art"), os.path.join(self.t, "bin")
        os.makedirs(self.art)
        os.makedirs(self.bin)
        self.ran = os.path.join(self.t, "ran")
        self.app = os.path.join(self.t, "app")  # the front app's pid; osascript writes the one it was told to raise
        self.stub("lsappinfo", 'if [ "$1" = front ]; then echo ASN:0x0-0x1:; else echo "\\"pid\\"=$(cat "%s")"; fi' % self.app)
        self.stub("osascript", 'echo "$*" | sed -E "s/.*unix id is ([0-9]+).*/\\1/" > "%s"; echo x >> "%s.set"'
                  % (self.app, self.app))
        with open(self.app, "w") as f:
            f.write("4242")
        self.idle(3600)
        self.env = {k: v for k, v in os.environ.items() if not k.startswith(("FLEET_", "CDP_"))}
        self.env.update(FLEET_STATE=os.path.join(self.t, "state"), FLEET_CDP_URL=self.browser.base,
                        CDP_BASE=self.browser.base, CDP_ARTIFACT_DIR=self.art, FLEET_NAME="lane-a",
                        FLEET_CONFIG_DIR=os.path.join(self.t, "config"), PATH=self.bin + ":" + os.environ["PATH"])
        self.open_human()

    def stub(self, name, body):
        p = os.path.join(self.bin, name)
        with open(p, "w") as f:
            f.write("#!/bin/sh\n" + body + "\n")
        os.chmod(p, 0o755)

    def idle(self, *secs):
        """What the stub ioreg answers as the seconds since the last key or mouse input: one per call, then the last."""
        with open(os.path.join(self.t, "idle"), "w") as f:
            f.write("".join("%d\n" % (s * 1e9) for s in secs))
        self.stub("ioreg", 'f="%s/idle"; echo "      \\"HIDIdleTime\\" = $(head -1 "$f")"; echo x >> "$f.asked"\n'
                  '[ "$(wc -l < "$f")" -gt 1 ] && sed 1d "$f" > "$f.new" && mv "$f.new" "$f"; exit 0' % self.t)

    def activate(self, tid):  # answers with plain text, so not through cdp_http
        self.browser_ws().call("Target.activateTarget", {"targetId": tid})

    def browser_ws(self):
        ws = F.G.WS(F.G.cdp_http(self.browser.base, "/json/version")["webSocketDebuggerUrl"])
        self.addCleanup(ws.close)
        return ws

    def open_tab(self, label="lane-a", record=True, **how):
        tid = self.browser_ws().call("Target.createTarget", dict(
            {"url": self.web + "/human?mine", "background": True}, **how))["targetId"]
        self.addCleanup(self.browser.close_tab, tid)
        end = time.time() + 10
        while time.time() < end:
            try:
                if self.read(tid, "typeof window.hid + document.readyState") == "numbercomplete":
                    break
            except (OSError, StopIteration, KeyError):
                pass
            time.sleep(0.1)
        if record:
            self.origin(tid, label)
        self.assertEqual(self.read(tid)[0], "hidden")
        return tid

    def origin(self, tid, label="lane-a", **more):
        with open(os.path.join(self.art, "origin-chrome-%s.json" % tid), "w") as f:
            json.dump(dict({"backend": "chrome", "targetId": tid, "label": label, "pid": os.getpid(),
                            "createdAt": 1, "openedBy": "server", "kept": False}, **more), f)

    def lease(self, tid, label):
        with open(os.path.join(self.art, "lease-chrome-%s.json" % tid), "w") as f:
            json.dump({"backend": "chrome", "targetId": tid, "label": label, "pid": os.getpid(), "nonce": "a" * 24,
                       "lastUsedAt": time.time() * 1000, "ttlMs": 600000}, f)

    def read(self, tid, expr=STATE_JS):
        t = next(t for t in F.G.cdp_http(self.browser.base, "/json/list") if t["id"] == tid)  # hidden targets too
        ws = F.G.WS(t["webSocketDebuggerUrl"])
        try:
            return ws.call("Runtime.evaluate", {"expression": expr, "returnByValue": True})["result"].get("value")
        finally:
            ws.close()

    def job(self, tid, secs=0, rc=0):
        return ["--", sys.executable, "-c", READ, LIB, tid, self.ran, str(secs), str(rc)]

    def argv(self, args, refuse):
        if not refuse:
            return [os.path.join(ROOT, "bin", "fleet"), "browse", "wake-tab"] + args
        self.env["REFUSE"] = refuse
        return [sys.executable, "-c", REFUSING, LIB] + args

    def wake(self, args, refuse=""):
        return subprocess.run(self.argv(args, refuse), env=self.env, capture_output=True, text=True, timeout=60)

    def times_run(self):
        try:
            with open(self.ran) as f:
                return len(f.readlines())
        except OSError:
            return 0

    def seen(self, r):
        self.assertTrue(r.stdout.strip(), r)
        return json.loads(r.stdout.splitlines()[0])

    def human_back(self, hid):
        """The human's tab is visible again and was hidden exactly `hid` times."""
        self.assertEqual(self.human_state(), ["visible", hid])

    def lock_free(self):
        self.assertFalse(os.path.exists(os.path.join(self.t, "state", "browse", "fg.lock")))

    # ---- quiet
    def test_own_tab_behind_another_works_and_nothing_moves(self):
        tid = self.open_tab()
        r = self.wake(["--target", tid] + self.job(tid))
        self.assertEqual(r.returncode, 0, r)
        self.assertEqual(self.seen(r), ["visible", True])
        self.assertIn("quiet", r.stderr)
        self.human_back(0)
        self.assertEqual(self.read(tid)[0], "hidden", "emulation is off again")
        self.assertEqual(self.times_run(), 1)
        self.assertFalse(os.path.exists(self.app + ".set"))

    def test_own_tab_in_a_minimized_window(self):
        tid = self.minimized()
        r = self.wake(["--target", tid] + self.job(tid))
        self.assertEqual((r.returncode, self.seen(r)), (0, ["visible", True]), r)
        self.human_back(0)
        self.assertEqual(self.window(tid)["windowState"], "minimized")

    def close_window(self, tid):
        """Close the only tab of a second window and wait until it is gone: until then the next test's tab can open there.
        Only here: right after a busy page closes, a tab that waited for that can land in its still busy process."""
        self.browser.close_tab(tid)
        end = time.time() + 5
        while time.time() < end and any(t["id"] == tid for t in self.browser.pages()):
            time.sleep(0.05)

    def minimized(self):
        ws = self.browser_ws()
        tid = ws.call("Target.createTarget", {"url": self.web + "/human?min", "newWindow": True, "background": True})[
            "targetId"]
        self.addCleanup(self.close_window, tid)
        time.sleep(0.7)
        ws.call("Browser.setWindowBounds", {"windowId": ws.call("Browser.getWindowForTarget", {"targetId": tid})[
            "windowId"], "bounds": {"windowState": "minimized"}})
        self.origin(tid)
        end = time.time() + 5
        while self.read(tid)[0] != "hidden" and time.time() < end:
            time.sleep(0.1)
        self.assertEqual(self.read(tid)[0], "hidden")
        return tid

    def window(self, tid):
        return self.browser_ws().call("Browser.getWindowForTarget", {"targetId": tid})["bounds"]

    def test_a_hidden_target_works_quietly(self):
        tid = self.open_tab(hidden=True)
        r = self.wake(["--target", tid] + self.job(tid))
        self.assertEqual((r.returncode, self.seen(r)), (0, ["visible", True]), r)
        self.human_back(0)

    def test_the_commands_own_exit_code_comes_back_and_emulation_ends(self):
        tid = self.open_tab()
        r = self.wake(["--target", tid] + self.job(tid, rc=7))
        self.assertEqual(r.returncode, 7, r)
        self.assertEqual(self.read(tid)[0], "hidden")
        r = self.wake(["--target", tid, "--", "/no/such/command"])
        self.assertEqual(r.returncode, 127, r)
        self.assertEqual(self.read(tid)[0], "hidden")

    def test_focus_comes_back_when_another_session_drops_it(self):
        tid = self.open_tab()
        p = subprocess.Popen(self.argv(["--target", tid, "--hold", "8"], ""), env=self.env, stderr=subprocess.PIPE,
                             text=True)
        try:
            self.assertIn("quiet", p.stderr.readline())
            t = next(t for t in self.browser.pages() if t["id"] == tid)
            ws = F.G.WS(t["webSocketDebuggerUrl"])  # what cdp-toolkit's click_focus_gated does
            ws.call("Emulation.setFocusEmulationEnabled", {"enabled": True})
            ws.close()
            end = time.time() + 4
            while self.read(tid) != ["visible", True] and time.time() < end:
                time.sleep(0.1)
            self.assertEqual(self.read(tid), ["visible", True])
            p.send_signal(signal.SIGTERM)
            p.wait(10)
        finally:
            p.kill()
            p.wait()
            p.stderr.close()
        self.assertEqual(self.read(tid)[0], "hidden")

    def test_a_tab_held_awake_is_not_taken_for_the_humans_front_tab(self):
        tid = self.open_tab()
        p = subprocess.Popen(self.argv(["--target", tid, "--hold", "20"], ""), env=self.env, stderr=subprocess.PIPE,
                             text=True)
        try:
            self.assertIn("quiet", p.stderr.readline())
            r = subprocess.run([os.path.join(ROOT, "bin", "fleet"), "browse", "fg", "--", "true"], env=self.env,
                               capture_output=True, text=True, timeout=60)
            self.assertIn("front tab %s restored" % self.human, r.stdout)
        finally:
            p.terminate()
            p.wait(10)
            p.stderr.close()
        self.human_back(0)

    def hold(self, tid, secs=20):
        p = subprocess.Popen(self.argv(["--target", tid, "--hold", str(secs)], ""), env=self.env, stderr=subprocess.PIPE,
                             text=True)
        self.addCleanup(p.stderr.close)
        self.addCleanup(p.wait, 10)
        self.addCleanup(p.terminate)
        self.assertIn("quiet", p.stderr.readline())
        return p

    def fg(self):
        return subprocess.run([os.path.join(ROOT, "bin", "fleet"), "browse", "fg", "--", "true"], env=self.env,
                              capture_output=True, text=True, timeout=60)

    def test_a_second_wake_does_not_end_the_first_ones_hold(self):
        tid = self.open_tab()
        self.hold(tid)
        self.assertEqual(self.wake(["--target", tid, "--", "true"]).returncode, 0)
        self.assertEqual(len(os.listdir(os.path.join(self.t, "state", "browse", "awake", tid))), 1)
        r = self.fg()
        self.assertIn("front tab %s restored" % self.human, r.stdout)
        self.human_back(0)

    def test_fg_gives_a_held_tab_back_to_a_human_who_looks_at_it(self):
        tid = self.open_tab()
        self.hold(tid)
        self.activate(tid)
        time.sleep(0.5)
        self.assertEqual(self.human_state()[0], "hidden")
        self.assertIn("front tab %s restored" % tid, self.fg().stdout)

    # ---- the front, when quiet does not work
    NO_QUIET = "Emulation.setFocusEmulationEnabled"

    def test_front_when_quiet_fails_then_the_humans_tab_is_back(self):
        tid = self.open_tab()
        r = self.wake(["--target", tid] + self.job(tid), self.NO_QUIET)
        self.assertEqual((r.returncode, self.seen(r)[0]), (0, "visible"), r)
        self.assertIn("front", r.stderr)
        self.human_back(1)
        self.assertEqual(self.times_run(), 1)
        self.lock_free()

    def test_front_is_given_back_after_the_cap_while_the_command_still_runs(self):
        tid = self.open_tab()
        self.env["FLEET_BROWSE_WAKE_SECS"] = "1"
        p = subprocess.Popen(self.argv(["--target", tid] + self.job(tid, secs=6), self.NO_QUIET), env=self.env,
                             stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        self.assertIn("visible", p.stdout.readline())
        time.sleep(2.5)
        self.assertIsNone(p.poll())
        self.human_back(1)
        out, err = p.communicate(timeout=30)
        self.assertEqual(p.returncode, 0, err)
        self.assertIn("still ran", err)
        self.assertEqual(self.times_run(), 1)

    def test_the_cap_can_not_be_raised(self):
        sys.path.insert(0, LIB)
        import fleet_cdp_wake as w
        for given, want in (("60", 5.0), ("nan", 5.0), ("x", 5.0), ("2", 2.0)):
            os.environ["FLEET_BROWSE_WAKE_SECS"] = given
            self.addCleanup(os.environ.pop, "FLEET_BROWSE_WAKE_SECS", None)
            self.assertEqual(w.cap_secs(), want, given)

    def test_human_tab_is_back_when_the_step_crashes(self):
        tid = self.open_tab()
        r = self.wake(["--target", tid] + self.job(tid), self.NO_QUIET + ",crash")
        self.assertNotEqual(r.returncode, 0, r)
        self.assertEqual(self.times_run(), 0)
        self.human_back(1)
        self.lock_free()

    def test_human_tab_is_back_when_the_step_is_killed(self):
        for sig in (signal.SIGTERM, signal.SIGKILL):
            with self.subTest(sig=sig):
                before = self.human_state()[1]
                tid = self.open_tab()
                p = subprocess.Popen(self.argv(["--target", tid] + self.job(tid, secs=3), self.NO_QUIET), env=self.env,
                                     stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True)
                self.assertIn("visible", p.stdout.readline())
                self.assertEqual(self.human_state()[0], "hidden")
                p.send_signal(sig)
                p.wait(15)
                p.stdout.close()
                end = time.time() + 3
                while self.human_state()[0] != "visible" and time.time() < end:
                    time.sleep(0.1)
                self.human_back(before + 1)
                end = time.time() + 5  # the lock goes last, after the app
                while os.path.exists(os.path.join(self.t, "state", "browse", "fg.lock")) and time.time() < end:
                    time.sleep(0.1)
                self.lock_free()

    def test_the_humans_app_is_put_back(self):
        tid = self.open_tab()
        pid = next(p["id"] for p in self.browser_ws().call("SystemInfo.getProcessInfo")["processInfo"]
                   if p["type"] == "browser")
        r = self.wake(["--target", tid, "--", "sh", "-c", "echo %d > %s" % (pid, self.app)], self.NO_QUIET)
        self.assertEqual(r.returncode, 0, r)
        if sys.platform == "darwin":
            with open(self.app) as f:
                self.assertEqual(f.read().strip(), "4242")
        else:
            self.assertFalse(os.path.exists(self.app + ".set"))

    def test_an_app_the_human_switched_to_meanwhile_stays_in_front(self):
        tid = self.open_tab()
        r = self.wake(["--target", tid, "--", "sh", "-c", "echo 777 > " + self.app], self.NO_QUIET)
        self.assertEqual(r.returncode, 0, r)
        self.assertFalse(os.path.exists(self.app + ".set"))

    def test_a_minimized_window_never_comes_forward(self):
        tid = self.minimized()
        r = self.wake(["--target", tid] + self.job(tid), self.NO_QUIET)
        self.failed(r, "front")
        self.assertIn("minimized", r.stderr)
        self.assertEqual(self.window(tid)["windowState"], "minimized")
        self.human_back(0)

    def busy(self, tid, secs):
        """A command that leaves the tab's page busy, so it answers nobody for `secs`."""
        return ["--", sys.executable, "-c", "import sys; sys.path.insert(0, sys.argv[1]); import fleet_browse as b; "
                "b.page_eval(b.targets()[sys.argv[2]]['webSocketDebuggerUrl'], sys.argv[3]); import time; time.sleep(0.5)", LIB, tid,
                "setTimeout(() => { const e = Date.now() + %d; while (Date.now() < e); }, 100)" % (secs * 1000)]

    def test_human_tab_is_back_when_the_page_is_busy(self):
        tid = self.open_tab()
        r = self.wake(["--target", tid] + self.busy(tid, 6), self.NO_QUIET)
        self.assertEqual(r.returncode, 0, r)
        self.assertNotIn("put-back", r.stderr)
        self.human_back(1)

    def test_a_page_that_does_not_answer_is_not_brought_forward(self):
        tid = self.open_tab()
        self.read(tid, "document.addEventListener('visibilitychange', () => { const e = Date.now() + 9000; "
                       "while (Date.now() < e); }), 1")
        r = self.wake(["--target", tid] + self.job(tid))
        self.failed(r, "quiet")
        self.assertIn("does not answer", r.stderr)
        self.human_back(0)
        self.lock_free()

    def click_link(self, tid):
        """A command that clicks a link which opens a new tab in front."""
        return ["--", sys.executable, "-c", "import sys, time; sys.path.insert(0, sys.argv[1]); import fleet_browse as b\n"
                "with b.Cdp(b.targets()[sys.argv[2]]['webSocketDebuggerUrl']) as c: c.call('Runtime.evaluate', "
                "{'expression': sys.argv[3], 'userGesture': True})\ntime.sleep(1)", LIB, tid,
                "(() => { const a = document.createElement('a'); a.href = '/human?child'; a.target = '_blank'; "
                "document.body.append(a); a.click(); })()"]

    def children(self):
        ids = [t["id"] for t in self.browser.pages() if t["url"].endswith("?child")]
        for i in ids:
            self.addCleanup(self.browser.close_tab, i)
        return ids

    def test_human_tab_is_back_when_the_work_opened_a_tab_in_front(self):
        for idle in ("3600", "0.1", "unread"):  # nobody at the keyboard; someone; can't tell
            with self.subTest(idle=idle):
                before = self.human_state()[1]
                tid = self.open_tab()
                if idle == "unread":
                    self.stub("ioreg", "exit 1")
                else:
                    self.idle(3600, 3600, float(idle))  # the wait, the look before the front, the put-back
                r = self.wake(["--target", tid] + self.click_link(tid), self.NO_QUIET)
                self.assertEqual(r.returncode, 0, r)
                self.assertTrue(self.children(), "the link opened a tab")
                self.human_back(before + 1)

    def test_nobody_at_the_keyboard_means_nobody_went_to_another_tab(self):
        tid = self.open_tab()
        code = ("import sys, time; sys.path.insert(0, sys.argv[1]); import fleet_cdp_wake as w; "
                "w.browser_call().call('Target.createTarget', {'url': sys.argv[2]}); time.sleep(1)")
        r = self.wake(["--target", tid, "--", sys.executable, "-c", code, LIB, self.web + "/human?child"], self.NO_QUIET)
        self.assertEqual(r.returncode, 0, r)
        self.assertTrue(self.children())
        self.human_back(1)

    def test_a_human_who_went_to_another_tab_stays_there(self):
        other = self.browser.open_front(self.web + "/human?other")
        self.addCleanup(self.browser.close_tab, other)
        self.activate(self.human)
        time.sleep(0.5)
        self.assertEqual(self.human_state()[0], "visible")
        go = ["--", sys.executable, "-c", "import sys, time; sys.path.insert(0, sys.argv[1]); import fleet_browse as b; "
              "b.http('/json/activate/' + sys.argv[2]); time.sleep(0.5)", LIB, other]
        for idle in ("0.1", "unread"):
            with self.subTest(idle=idle):
                self.activate(self.human)
                time.sleep(0.5)
                tid = self.open_tab()
                self.idle(3600, 3600, 0.1)
                if idle == "unread":
                    self.stub("ioreg", "exit 1")
                r = self.wake(["--target", tid] + go, self.NO_QUIET)
                self.assertEqual(r.returncode, 0, r)
                self.assertEqual((self.read(other)[0], self.human_state()[0]), ("visible", "hidden"), r)

    def two_windows(self):
        """The human's front tab, and a second window that shows a tab of the human's with the lane's tab behind it."""
        ws = self.browser_ws()
        shown = ws.call("Target.createTarget", {"url": self.web + "/human?second", "newWindow": True})["targetId"]
        self.addCleanup(self.close_window, shown)
        time.sleep(1)
        tid = self.open_tab()
        for t in self.browser.pages():  # the human's tab is shown last, so it is the front one
            if t["url"] == "about:blank":
                self.activate(t["id"])
                time.sleep(0.5)
        self.activate(self.human)
        time.sleep(0.5)
        wid = [ws.call("Browser.getWindowForTarget", {"targetId": i})["windowId"] for i in (shown, tid, self.human)]
        if wid[0] != wid[1] or wid[1] == wid[2]:
            self.skipTest("this browser puts a new background tab in another window")
        self.assertEqual((self.read(shown)[0], self.human_state()[0]), ("visible", "visible"))
        return shown, tid

    def test_the_tab_shown_in_the_other_window_is_back_too(self):
        shown, tid = self.two_windows()
        self.env["ONLY_FOCUS"] = self.human
        r = self.wake(["--target", tid] + self.job(tid), self.NO_QUIET)
        self.assertEqual((r.returncode, self.seen(r)[0]), (0, "visible"), r)
        self.assertEqual((self.read(shown), self.read(tid)[0], self.human_state()[0]),
                         (["visible", True], "hidden", "visible"))

    # ---- another agent's focus emulation makes its tab read visible and focused, but the human does not see it
    def emulate(self, tid):
        ws = F.G.WS(next(t for t in self.browser.pages() if t["id"] == tid)["webSocketDebuggerUrl"])
        self.addCleanup(ws.close)
        ws.call(self.NO_QUIET, {"enabled": True})
        self.assertEqual(self.read(tid), ["visible", True])
        return ws

    def work(self, code, *args):
        """A command: `code` with fleet_browse as b, a = args."""
        return ["--", sys.executable, "-c", "import subprocess, sys, time; sys.path.insert(0, sys.argv[1]); "
                "import fleet_browse as b; a = sys.argv[2:]\n" + code, LIB] + list(args)

    def other_tab(self):
        other = self.browser.open_front(self.web + "/human?other")
        self.addCleanup(self.browser.close_tab, other)
        self.activate(self.human)
        time.sleep(0.5)
        return other

    def test_another_agents_awake_tab_is_not_taken_for_the_humans(self):
        theirs, tid = self.open_tab(label="lane-b"), self.open_tab()
        ws = self.emulate(theirs)
        r = self.wake(["--target", tid] + self.job(tid), self.NO_QUIET)
        self.assertEqual((r.returncode, self.seen(r)[0]), (0, "visible"), r)
        ws.call(self.NO_QUIET, {"enabled": False})
        time.sleep(0.3)
        self.human_back(1)
        self.assertEqual(self.read(theirs)[0], "hidden")

    def test_no_guess_when_an_agents_tab_and_the_humans_can_not_be_told_apart(self):
        theirs, tid = self.open_tab(label="lane-b"), self.open_tab()
        self.origin(self.human, "lane-c")  # the human looks at a tab an agent opened
        self.emulate(theirs)
        self.failed(self.wake(["--target", tid] + self.job(tid), self.NO_QUIET), "front")
        self.human_back(0)
        self.lock_free()

    def test_no_guess_when_the_human_watches_a_tab_that_is_held_awake(self):
        shown, tid = self.two_windows()
        self.origin(self.human)
        self.hold(self.human)
        self.env["ONLY_FOCUS"] = self.human
        self.failed(self.wake(["--target", tid] + self.job(tid), self.NO_QUIET), "front")
        self.assertEqual((self.read(shown)[0], self.human_state()[0], self.read(tid)[0]), ("visible", "visible", "hidden"))

    def test_no_guess_when_this_tab_is_the_selected_one_in_the_covered_window(self):
        ws = self.browser_ws()
        tid = ws.call("Target.createTarget", {"url": self.web + "/human?own", "newWindow": True})["targetId"]
        self.addCleanup(self.close_window, tid)
        self.origin(tid)
        time.sleep(1)
        theirs = self.open_tab(label="lane-b")
        wid = [ws.call("Browser.getWindowForTarget", {"targetId": i})["windowId"] for i in (tid, theirs)]
        if wid[0] != wid[1]:
            self.skipTest("this browser puts a new background tab in another window")
        self.activate(self.human)
        time.sleep(0.5)
        self.env["COVERED"] = tid
        self.emulate(theirs)
        self.failed(self.wake(["--target", tid] + self.job(tid), self.NO_QUIET), "front")
        self.assertEqual((self.read(tid)[0], self.human_state()[0]), ("visible", "visible"), "both windows show what they did")

    def test_the_humans_page_that_is_slow_once_it_is_shown_is_back(self):
        """It is activated once: a second time could take the front from a tab the human chose meanwhile."""
        tid = self.open_tab()
        self.read(self.human, "window.slow = () => { if (document.visibilityState === 'visible') { const e = Date.now() + 3000; "
                  "while (Date.now() < e); } }, document.addEventListener('visibilitychange', slow), 1")
        self.addCleanup(self.read, self.human, "document.removeEventListener('visibilitychange', slow), 1")
        r = self.wake(["--target", tid] + self.job(tid), self.NO_QUIET)
        self.assertEqual(r.returncode, 0, r)
        said = r.stderr
        if sys.platform != "darwin":  # the idle time is read on macOS only, and that one line says so
            said = said.replace("WARN the idle time could not be read, so it did not wait for a pause in typing\n", "", 1)
        self.assertNotIn("WARN", said)
        self.human_back(1)

    def test_the_humans_tab_is_activated_again_only_when_the_first_time_did_not_work(self):
        sys.path.insert(0, LIB)
        import fleet_cdp_wake as w
        up, no = ["visible", False], ["hidden", False]
        cases = [  # how long the human's page is busy, what it answers then, what the agent's tab answers, does activate work
            (0, up, no, True, 1, ""), (1.15, up, no, True, 1, ""), (9, up, no, True, 1, ""),
            (0.3, no, no, True, 1, ""), (1.15, no, no, True, 1, ""),  # the human chose another tab meanwhile
            (0, no, up, True, 2, "tab"), (0, no, no, False, 2, "tab"), (9, None, no, False, 2, "tab"),
            (0, up, no, False, 1, ""),  # activate gave no answer, but it worked
            (0, no, None, True, 1, "tab"),  # the agent's tab is silent: no proof that the human chose another one
            (0, no, "closed", True, 1, ""),
            (0, up, "apart", False, 2, "tab"), (0, up, "apart", True, 1, "")]  # in two windows both read visible all along
        for busy, says, agent, works, times, bad in cases:
            asked = []

            def http(path):
                asked.append(time.monotonic())
                if not works:
                    raise OSError("no such tab")

            def state(tab, timeout=1.5):
                if tab == "agent":
                    return {"closed": None, "apart": up}.get(agent, agent) if isinstance(agent, str) else agent
                left = asked[0] + busy - time.monotonic()
                time.sleep(max(0, min(left, timeout)))
                return None if left > timeout else says
            was = {"target": "agent", "front": "human", "beside": None, "app": None, "browser": None, "seen": {}, "at": 0,
                   "apart": agent == "apart"}
            tabs = {"human": {}} if agent == "closed" else {"human": {}, "agent": {}}
            with self.subTest(busy=busy, says=says, agent=agent, works=works), unittest.mock.patch.multiple(
                    w, state=state, moved_on=lambda *a: False), unittest.mock.patch.multiple(
                    w.fb, http=http, targets=lambda: tabs):
                self.assertEqual((w.put_back(was, time.monotonic() + 1), len(asked)), (bad, times))

    def test_which_app_is_put_back(self):
        sys.path.insert(0, LIB)
        import fleet_cdp_wake as w
        b = 1  # the browser; 2 and 3 are other apps
        for was, during, last, want in [
                (2, b, b, 2), (2, 2, 2, 2), (2, None, None, 2), (b, b, b, b), (b, None, None, b),
                (2, 3, 3, 3), (2, b, 3, 3), (2, 3, None, 3), (b, 3, None, 3), (b, b, 3, 3), (b, None, 3, 3),
                (2, 3, b, 3),  # the browser took the front, or they came back to it: can't be told, so their last app
                (b, 3, b, b),  # they were in the browser and are there again
                (None, None, None, None)]:
            with self.subTest(was=was, during=during, last=last):
                self.assertEqual(w.app_back({"app": was, "browser": b}, during, last), want)

    def test_an_answer_that_comes_during_the_last_question_still_counts(self):
        sys.path.insert(0, LIB)
        import fleet_cdp_wake as w
        was = {"target": "agent", "front": "human", "beside": None, "app": 2, "browser": 1, "seen": {}, "at": 0, "apart": False}
        for stays in (True, False):
            asked, raised, now = [], [], [1]

            def moved_on(*a):
                time.sleep(0.8 if stays else 0)
                return stays

            def front_app(timeout=2):  # the first answer, 3, comes after the wait of 0.7 s and before the last question ends
                if timeout == 2 and not asked:
                    time.sleep(0.8)
                    return 3
                time.sleep(0.25 if timeout < 2 else 0)
                return None if timeout < 2 else now[0]

            def raise_app(pid):
                raised.append(pid)
                now[0] = pid
            with self.subTest(stays=stays), unittest.mock.patch.multiple(
                    w, moved_on=moved_on, front_app=front_app, raise_app=raise_app, state=lambda *a: ["visible", True]), \
                    unittest.mock.patch.object(w.fb, "http", asked.append):
                self.assertEqual(w.put_back(was, time.monotonic() + 1), "")
                self.assertEqual((len(asked), raised), (0, []) if stays else (1, [3]))

    @unittest.skipUnless(sys.platform == "darwin", "the front app is read on macOS only")
    def test_a_slow_answer_about_the_app_in_front_is_waited_for(self):
        tid, flag = self.open_tab(), os.path.join(self.t, "slow")
        pid = next(p["id"] for p in self.browser_ws().call("SystemInfo.getProcessInfo")["processInfo"]
                   if p["type"] == "browser")
        self.stub("lsappinfo", '[ -e "%s" ] && sleep 0.2; if [ "$1" = front ]; then echo ASN:0x0-0x1:; '
                  'else echo "\\"pid\\"=$(cat "%s")"; fi' % (flag, self.app))
        self.idle(3600, 3600, 0.1)
        r = self.wake(["--target", tid, "--", "sh", "-c", 'echo 777 > "$0"; touch "$1"; (sleep 0.8; echo "$2" > "$0") >/dev/null 2>&1 &',
                       self.app, flag, str(pid)], self.NO_QUIET)
        self.assertEqual(r.returncode, 0, r)
        time.sleep(1)
        with open(self.app) as f:
            self.assertEqual(f.read().strip(), "777", "the app the human went to, not the one from before")

    def silence(self, tid):
        """The tab's page answers nobody for 8 s from now."""
        self.read(tid, "setTimeout(() => { const e = Date.now() + 8000; while (Date.now() < e); }, 100), 1")
        time.sleep(1.3)  # a hidden page runs its timers once a second

    def test_no_guess_when_an_agents_tab_is_awake_in_a_covered_window(self):
        theirs, tid = self.open_tab(label="lane-b"), self.open_tab()
        self.env["COVERED"] = self.human
        ws = self.emulate(theirs)
        for focus in ("", self.human):  # the awake tab can lose its focus to another connection and stay visible
            self.env["ONLY_FOCUS"] = focus
            with self.subTest(focus=focus):
                self.failed(self.wake(["--target", tid] + self.job(tid), self.NO_QUIET), "front")
        self.assertEqual(self.read(theirs), ["visible", True])
        ws.call(self.NO_QUIET, {"enabled": False})
        time.sleep(0.3)
        self.human_back(0)

    def test_no_guess_when_an_agents_tab_is_awake_in_this_tabs_covered_window(self):
        shown, tid = self.two_windows()
        theirs = self.open_tab(label="lane-b")
        self.env["COVERED"] = shown
        ws = self.emulate(theirs)
        if self.browser_ws().call("Browser.getWindowForTarget", {"targetId": theirs})["windowId"] != \
                self.browser_ws().call("Browser.getWindowForTarget", {"targetId": tid})["windowId"]:
            self.skipTest("this browser puts a new background tab in another window")
        self.failed(self.wake(["--target", tid] + self.job(tid), self.NO_QUIET), "front")
        ws.call(self.NO_QUIET, {"enabled": False})
        time.sleep(0.3)
        self.assertEqual((self.read(shown)[0], self.read(theirs)[0], self.human_state()[0]), ("visible", "hidden", "visible"))

    def test_no_guess_when_the_humans_own_page_does_not_answer(self):
        shown, tid = self.two_windows()
        self.env["ONLY_FOCUS"] = self.human
        self.silence(self.human)
        self.failed(self.wake(["--target", tid] + self.job(tid), self.NO_QUIET), "front")
        self.assertEqual((self.read(shown)[0], self.human_state()[0], self.read(tid)[0]), ("visible", "visible", "hidden"))

    def test_a_silent_tab_in_a_minimized_window_is_no_reason_to_refuse(self):
        asleep, tid = self.minimized(), self.open_tab()
        self.env["ONLY_FOCUS"] = tid  # the human is in another app: no tab of theirs has the focus
        self.silence(asleep)
        r = self.wake(["--target", tid] + self.job(tid), self.NO_QUIET)
        self.assertEqual((r.returncode, self.seen(r)[0]), (0, "visible"), r)
        self.human_back(1)

    def test_a_human_who_went_on_stays_there_also_when_the_time_is_cut_short(self):
        other, tid = self.other_tab(), self.open_tab()
        self.env["FLEET_BROWSE_WAKE_SECS"] = "1.6"
        self.idle(3600, 3600, 0.1)
        r = self.wake(["--target", tid] + self.work("b.http('/json/activate/' + a[0]); time.sleep(0.3)", other), self.NO_QUIET)
        self.assertEqual(r.returncode, 0, r)
        self.assertEqual((self.read(other)[0], self.human_state()[0]), ("visible", "hidden"))

    @unittest.skipUnless(sys.platform == "darwin", "the idle time is read on macOS only")
    def test_looking_again_and_again_ends_with_the_wait(self):
        tid = self.open_tab()
        self.env["FLEET_BROWSE_WAKE_IDLE_WAIT"] = "1"
        self.idle(*[5, 0.1, 2.5, 0.1, 2.5, 0.1, 2.5, 0.1, 3600])  # a key during each look, then a pause
        self.stub("ioreg", 'sleep 0.4\n' + open(os.path.join(self.bin, "ioreg")).read().split("\n", 1)[1])
        r = self.wake(["--target", tid] + self.job(tid), self.NO_QUIET)
        self.failed(r, "front")
        self.assertIn("the keyboard or mouse was in use", r.stderr)
        self.human_back(0)
        self.lock_free()

    def test_which_tab_the_human_sees(self):
        sys.path.insert(0, LIB)
        import fleet_cdp_wake as w
        up, on, no = ["visible", False], ["visible", True], ["hidden", False]
        cases = [  # {tab: (its window, what it answers)} in the browser's order; tabs named a* are an agent's
            ({"h": (1, on), "x": (1, no)}, "h"), ({"a": (1, up), "x": (1, no)}, "?"), ({"a": (1, up)}, "?"), ({"h": (1, up), "h2": (1, up)}, "?"), ({"h": (1, no)}, None),
            ({"a": (1, on), "h": (1, up)}, "h"), ({"a": (1, on), "x": (1, None)}, "?"), ({"a": (1, on), "a2": (1, on)}, "?"),
            ({"h": (1, up), "h2": (2, on)}, "h2"), ({"a": (1, on), "h": (2, on)}, "h"), ({"a": (1, on), "h": (2, up)}, "?"),
            ({"h": (1, up), "a": (2, up)}, "h"), ({"a": (1, up), "h": (2, up)}, "?"), ({"h": (1, on), "h2": (2, on)}, "?"),
            ({"h": (1, up), "h2": (2, up)}, "h"), ({"a": (1, up), "a2": (2, up)}, "?"),
            # focus emulation in a covered window, where the selected tab reads hidden; t is the caller's own tab
            ({"a": (1, on), "x": (1, no)}, "?"), ({"a": (1, on), "t": (1, no)}, "?"), ({"a": (1, on), "t": (2, no)}, "?"), ({"a": (1, up), "h": (2, no)}, "?"),
            ({"h": (1, on), "a": (2, on), "x": (2, no)}, "?"),
            ({"x": (1, None), "h": (2, up)}, "?"), ({"h": (1, up), "x": (2, None)}, "?"),
            ({"x": (1, None), "h": (2, on)}, "h"), ({"x": (1, None), "a": (2, on)}, "?"), ({"x": (1, None)}, None)]
        with unittest.mock.patch.object(w, "driven", lambda i: i.startswith("a")):
            for tabs, want in cases:
                with self.subTest(tabs=tabs):
                    try:
                        got = w.on_screen({i: t[1] for i, t in tabs.items() if i != "t"}, {i: t[0] for i, t in tabs.items()})[1]
                    except w.Failed:
                        got = "?"
                    self.assertEqual(got, want)

    def test_the_tab_taken_for_the_humans_is_never_a_wrong_one(self):
        """Every mix of up to three tabs next to the caller's (t, in window 1) in two windows: whose they are, awake by
        focus emulation (2: another connection took its focus), silent, which one each window has selected, which windows are covered, which has the focus."""
        sys.path.insert(0, LIB)
        import fleet_cdp_wake as w
        kinds = [("h", 0, 0), ("h", 0, 1), ("a", 0, 0), ("a", 1, 0), ("a", 2, 0), ("a", 0, 1), ("a", 1, 1)]  # whose, awake, silent
        right, wrong = 0, []
        with unittest.mock.patch.object(w, "driven", lambda i: i.startswith("a")):
            for ks in (ks for n in (1, 2, 3) for ks in itertools.product(kinds, repeat=n)):
                names = ["%s%d" % (k[0], i) for i, k in enumerate(ks)]
                for where in itertools.product((1, 2), repeat=len(ks)):
                    window = dict(zip(names, where), t=1)
                    wins = sorted(set(window.values()))
                    picks = itertools.product(*[[i for i in window if window[i] == n] for n in wins])
                    for pick, cov in itertools.product(picks, itertools.product((0, 1), repeat=len(wins))):
                        chosen, covered = dict(zip(wins, pick)), dict(zip(wins, cov))
                        if chosen[1] == "t" and not covered[1]:
                            continue  # it is visible: nothing to bring forward
                        bare = [n for n in wins if not covered[n]]
                        for focus in [None] + bare:
                            seen = {}
                            for i, (_, awake, silent) in zip(names, ks):
                                n = window[i]
                                up = chosen[n] == i and not covered[n]
                                seen[i] = (None if silent else ["visible", awake == 1 or (up and focus == n)] if awake else
                                           ["visible", focus == n] if up else ["hidden", False])
                            try:
                                shown, front = w.on_screen(seen, window)
                            except w.Failed:
                                continue
                            if not front:
                                continue
                            n = window[front]
                            if (not bare or chosen[n] != front or (focus and n != focus) or covered[n]
                                    or (n != 1 and shown.get(1, chosen[1]) != chosen[1])):
                                wrong.append((seen, window, chosen, covered, focus, front))
                            right += 1
        self.assertEqual(wrong[:3], [])
        self.assertGreater(right, 500, "it does find the human's tab when it can be told")

    def test_another_agents_tab_in_front_is_no_proof_that_the_human_left(self):
        theirs, tid = self.open_tab(label="lane-b"), self.open_tab()
        self.idle(3600, 3600, 0.1)
        r = self.wake(["--target", tid] + self.work("b.http('/json/activate/' + a[0]); time.sleep(0.5)", theirs), self.NO_QUIET)
        self.assertEqual(r.returncode, 0, r)
        self.human_back(1)

    @unittest.skipUnless(sys.platform == "darwin", "the idle time is read on macOS only")
    def test_a_tab_switch_while_it_looks_is_seen(self):
        other, tid = self.other_tab(), self.open_tab()
        self.idle(3600, 2.5, 3600, 3600, 0.1)
        self.env.update(SLOW_LOOK=self.human, SLOW_LOOK_TO=other, SLOW_LOOK_DONE=os.path.join(self.t, "slow"))
        r = self.wake(["--target", tid] + self.job(tid), self.NO_QUIET)
        self.assertEqual(r.returncode, 0, r)
        self.assertEqual((self.read(other)[0], self.human_state()[0]), ("visible", "hidden"))

    @unittest.skipUnless(sys.platform == "darwin", "the front app is read on macOS only")
    def test_a_slow_check_does_not_keep_the_tab_in_front_longer(self):
        tid = self.open_tab()
        flag = os.path.join(self.t, "slow")
        self.stub("ioreg", '[ -e "%s" ] && sleep 1.9; echo "\\"HIDIdleTime\\" = 3600000000000"' % flag)
        self.stub("lsappinfo", '[ -e "%s" ] && sleep 1.9; if [ "$1" = front ]; then echo ASN:0x0-0x1:; else echo "\\"pid\\"=4242"; fi'
                  % flag)
        self.read(self.human, "window.T = [], document.addEventListener('visibilitychange', () => T.push(Date.now())), 1")
        r = self.wake(["--target", tid] + self.work("open(a[0], 'w'); time.sleep(6)", flag), self.NO_QUIET)
        self.assertEqual(r.returncode, 0, r)
        out, back = self.read(self.human, "T")
        self.assertLess(back - out, 5700)

    @unittest.skipUnless(sys.platform == "darwin", "the front app is read on macOS only")
    def test_an_app_the_human_went_to_during_the_check_stays_in_front(self):
        tid = self.open_tab()
        pid = next(p["id"] for p in self.browser_ws().call("SystemInfo.getProcessInfo")["processInfo"]
                   if p["type"] == "browser")
        flag = os.path.join(self.t, "flag")
        # the human goes to app 777 while the check runs, and the browser takes the front once its tab is activated
        self.stub("ioreg", '[ -e "%s" ] && touch "%s.went"; echo "\\"HIDIdleTime\\" = 3600000000000"' % (flag, flag))
        self.stub("lsappinfo", 'if [ "$1" = front ]; then echo ASN:0x0-0x1:; elif [ -e "%s.went" ]; then rm "%s.went"; '
                  'echo "\\"pid\\"=777"; else echo "\\"pid\\"=$(cat "%s")"; fi' % (flag, flag, self.app))
        r = self.wake(["--target", tid] + self.work("open(a[0], 'w').write(a[1]); open(a[2], 'w')", self.app, str(pid), flag),
                      self.NO_QUIET)
        self.assertEqual(r.returncode, 0, r)
        with open(self.app) as f:
            self.assertEqual(f.read().strip(), "777")

    def test_a_tab_another_agent_wakes_meanwhile_is_no_proof_that_the_human_left(self):
        for idle in ("0.1", "unread"):
            with self.subTest(idle=idle):
                before = self.human_state()[1]
                theirs, tid = self.open_tab(label="lane-b"), self.open_tab()
                self.idle(3600, 3600, 0.1)
                if idle == "unread":
                    self.stub("ioreg", "exit 1")
                hold = ("import sys, time; sys.path.insert(0, sys.argv[1]); import fleet_browse as b\n"
                        "with b.Cdp(b.targets()[sys.argv[2]]['webSocketDebuggerUrl']) as c: "
                        "c.call('Emulation.setFocusEmulationEnabled', {'enabled': True}); time.sleep(4)")
                r = self.wake(["--target", tid] + self.work(
                    "subprocess.Popen([sys.executable, '-c', a[0], sys.argv[1], a[1]], stdin=-3, stdout=-3, stderr=-3)\n"
                    "time.sleep(1.2)", hold, theirs), self.NO_QUIET)
                self.assertEqual(r.returncode, 0, r)
                self.assertEqual(self.read(tid)[0], "hidden")
                self.human_back(before + 1)

    def test_human_tab_is_back_when_the_work_closed_its_own_tab(self):
        self.other_tab()
        tid, hid = self.open_tab(), self.human_state()[1]
        self.idle(3600, 3600, 0.1)
        r = self.wake(["--target", tid] + self.work("b.http('/json/close/' + a[0]); time.sleep(0.7)", tid), self.NO_QUIET)
        self.assertEqual(r.returncode, 0, r)
        self.human_back(hid + 1)

    def test_the_old_app_is_not_raised_over_a_human_who_went_to_another_tab(self):
        other, tid = self.other_tab(), self.open_tab()
        hid = self.human_state()[1]
        self.idle(3600, 3600, 0.1)
        pid = next(p["id"] for p in self.browser_ws().call("SystemInfo.getProcessInfo")["processInfo"]
                   if p["type"] == "browser")
        r = self.wake(["--target", tid] + self.work("b.http('/json/activate/' + a[0]); open(a[1], 'w').write(a[2]); "
                                                    "time.sleep(0.5)", other, self.app, str(pid)), self.NO_QUIET)
        self.assertEqual(r.returncode, 0, r)
        self.assertEqual((self.read(other)[0], self.human_state()), ("visible", ["hidden", hid + 1]))
        self.assertFalse(os.path.exists(self.app + ".set"))

    def test_a_slow_answer_about_the_app_in_front_does_not_hide_that_the_human_went_to_another_tab(self):
        other, tid, flag = self.other_tab(), self.open_tab(), os.path.join(self.t, "slow")
        self.stub("lsappinfo", '[ -e "%s" ] && sleep 0.5; if [ "$1" = front ]; then echo ASN:0x0-0x1:; '
                  'else echo "\\"pid\\"=4242"; fi' % flag)
        self.idle(3600, 3600, 0.1)
        r = self.wake(["--target", tid] + self.work("b.http('/json/activate/' + a[0]); open(a[1], 'w'); time.sleep(0.5)",
                                                    other, flag), self.NO_QUIET)
        self.assertEqual(r.returncode, 0, r)
        self.assertEqual((self.read(other)[0], self.human_state()[0]), ("visible", "hidden"))

    # Leaves the page of a[0] busy for a[1] s, also when it is hidden (a hidden page runs its timers once a second).
    BUSY = ("try: b.page_eval(b.targets()[a[0]]['webSocketDebuggerUrl'], "
            "'{const e = Date.now() + %d; while (Date.now() < e);}' % (float(a[1]) * 1000), 0.05)\n"
            "except OSError: pass\n")

    def test_no_answer_in_time_about_a_human_who_went_to_another_tab_is_asked_again(self):
        for slow in ("the idle time", "this tab's page", "the page they went to"):
            with self.subTest(slow=slow):
                other, tid, flag = self.other_tab(), self.open_tab(), os.path.join(self.t, slow.replace(" ", ""))
                self.idle(3600, 3600, 0.1)
                go = "b.http('/json/activate/' + a[2]); time.sleep(0.4)\n"
                if slow == "the idle time":
                    with open(os.path.join(self.bin, "ioreg")) as f:
                        self.stub("ioreg", '[ -e "%s" ] && sleep 1\n%s' % (flag, f.read().split("\n", 1)[1]))
                    go += "open(a[3], 'w')"
                else:
                    go += self.BUSY
                r = self.wake(["--target", tid] + self.work(go, tid if "this" in slow else other, "1.2", other, flag),
                              self.NO_QUIET)
                self.assertEqual(r.returncode, 0, r)
                self.assertEqual((self.read(other)[0], self.human_state()[0]), ("visible", "hidden"))
                self.activate(self.human)

    def test_which_answers_leave_it_open_whether_the_human_went_to_another_tab(self):
        sys.path.insert(0, LIB)
        import fleet_cdp_wake as w
        up, blur, off = ["visible", True], ["visible", False], ["hidden", False]
        window = {"agent": 1, "human": 1, "same": 1, "new": 1, "apart": 2, "fresh": 2, "down": 3, "theirs": 1}

        class Browser:
            def __enter__(self):
                return self

            def __exit__(self, *exc):
                pass

            def call(self, method, params=None):
                if method == "Target.getTargets":
                    return {"targetInfos": [{"targetId": i} for i in window]}
                w = window[params["targetId"]]
                return {"windowId": w, "bounds": {"windowState": "minimized" if w == 3 else "normal"}}
        for before, now, want in [
                ({"same": off}, {"agent": off, "same": up}, True),
                ({"same": off}, {"agent": off, "same": off}, False),
                ({"same": off}, {"agent": up, "same": None}, False),
                ({"same": off}, {"agent": blur, "same": None}, False),  # both in one window: nobody sees that one
                ({}, {"agent": blur, "new": None}, False),
                ({"apart": off}, {"agent": blur, "apart": None}, None),
                ({}, {"agent": blur, "fresh": None}, None),
                ({"apart": off}, {"agent": blur, "apart": up}, True),
                ({"down": off}, {"agent": blur, "down": None}, False),
                ({"same": off}, {"agent": [up, off], "same": None}, None),  # they went there while it was asked
                ({"same": off}, {"agent": [blur, off], "same": None}, None),
                ({"same": off}, {"agent": [up, up, off], "same": None}, None),  # they went during the second round
                ({"same": off}, {"agent": [blur, blur, off], "same": None}, None),
                ({"same": off}, {"agent": off, "same": [off, off, up], "theirs": up}, None),  # from an agent's tab in front
                ({"same": off}, {"agent": off, "same": [off, off, None], "theirs": up}, False),
                ({"same": off, "apart": off}, {"agent": None, "same": [off, up], "apart": off}, None),
                ({"same": off, "apart": off}, {"agent": None, "same": off, "apart": off}, False),
                ({"same": off}, {"agent": off, "same": [off, up]}, None),  # they were asked just before the switch
                ({"same": off}, {"agent": off, "same": off, "theirs": up}, False),  # an agent's tab is in front
                ({}, {"agent": off, "human": None, "theirs": None}, False),  # neither can be proof: not asked
                ({"same": off, "apart": off}, {"agent": off, "same": up, "apart": None}, True),
                ({"same": off}, {"agent": off, "same": None}, None),
                ({"same": off}, {"agent": None, "same": up}, None),
                ({"same": off}, {"agent": None, "same": off}, False),
                ({"same": None}, {"agent": off}, False),  # it never answered, so it is not even asked
                ({}, {"same": up}, False),  # the agent's tab is closed
                ({}, None, None)]:
            asked = []

            def states(tabs, ids, timeout):
                asked.extend(ids)
                return {i: now[i][asked.count(i) - 1] if now[i] and isinstance(now[i][0], list) else now[i] for i in ids}
            tabs = None if now is None else {i: {"type": "page"} for i in [*now, "human", *before]}
            was = {"target": "agent", "front": "human", "at": 0, "seen": dict(before, human=up)}
            with self.subTest(before=before, now=now), unittest.mock.patch.multiple(
                    w, idle_secs=lambda: 0.1, driven=lambda i: i == "theirs", browser_call=Browser,
                    states=lambda t, ids, s: states(t, ids, s)), unittest.mock.patch.object(w.fb, "targets", lambda: tabs):
                if now:
                    now.setdefault("human", up if now.get("agent") in (off, None) else off)
                self.assertIs(w.moved_on(was), want)
                self.assertNotIn(None, [before.get(i, off) for i in asked])
                self.assertFalse({"human", "theirs"} & set(asked))

    def test_an_app_the_human_goes_to_while_it_asks_again_stays_in_front(self):
        sys.path.insert(0, LIB)
        import fleet_cdp_wake as w
        was = {"target": "agent", "front": "human", "beside": None, "app": 2, "browser": 1, "seen": {}, "at": 0, "apart": False}
        begin, raised, http = time.monotonic(), [], []

        def front_app(timeout=2):
            if http:
                return raised[-1] if raised else 1  # the browser took the front with the tab
            return None if timeout < 2 else 3 if time.monotonic() - begin > 0.8 else 2

        def moved_on(*a):
            raise HTTPException("cut off")
        with unittest.mock.patch.multiple(w, moved_on=moved_on, front_app=front_app, raise_app=raised.append,
                                          state=lambda *a: ["visible", True]), \
                unittest.mock.patch.object(w.fb, "http", http.append):
            self.assertEqual(w.put_back(was, begin + 2), "")
        self.assertEqual(raised, [3])
        self.assertGreater(time.monotonic() - begin, 1.5, "an error is no answer, so it was asked again")

    def test_a_human_who_goes_to_a_tab_while_a_page_is_busy_stays_there(self):
        # In the middle of the 0.6 s wait for the busy page. The human's old tab and an agent's are not waited for.
        go = ("import sys, time; sys.path.insert(0, sys.argv[1]); import fleet_browse as b; time.sleep(0.2); "
              "b.http('/json/activate/' + sys.argv[2])")
        for busy in ("the tab they go to", "this tab"):
            with self.subTest(busy=busy):
                other, tid = self.other_tab(), self.open_tab()
                self.idle(3600, 3600, 0.1)
                slow = tid if busy == "this tab" else other
                r = self.wake(["--target", tid] + self.work(
                    "subprocess.Popen([sys.executable, '-c', a[2], sys.argv[1], a[3]], stdin=-3, stdout=-3, stderr=-3)\n"
                    + self.BUSY, slow, "1.5", go, other), self.NO_QUIET)
                self.assertEqual(r.returncode, 0, r)
                time.sleep(1)
                self.assertEqual((self.read(other)[0], self.human_state()[0]), ("visible", "hidden"))
                self.activate(self.human)

    def test_an_agents_tab_left_in_front_does_not_hold_the_humans_tab_back(self):
        theirs, tid = self.open_tab(label="lane-b"), self.open_tab()
        self.idle(3600, 3600, 0.1)
        self.read(self.human, "window.T = [], document.addEventListener('visibilitychange', () => T.push(Date.now())), 1")
        r = self.wake(["--target", tid] + self.work("b.http('/json/activate/' + a[0]); time.sleep(0.3)", theirs), self.NO_QUIET)
        self.assertEqual(r.returncode, 0, r)
        time.sleep(0.3)
        out, back = self.read(self.human, "T")
        self.assertLess(back - out, 2500)
        self.assertEqual(self.human_state()[0], "visible")

    def test_a_busy_page_alone_does_not_hold_the_humans_tab_back(self):
        tid = self.open_tab()
        self.idle(3600, 3600, 0.1)
        self.read(self.human, "window.T = [], document.addEventListener('visibilitychange', () => T.push(Date.now())), 1")
        r = self.wake(["--target", tid] + self.work(self.BUSY, tid, "7"), self.NO_QUIET)
        self.assertEqual(r.returncode, 0, r)
        out, back = self.read(self.human, "T")
        self.assertLess(back - out, 3500)

    def test_busy_pages_do_not_keep_the_tab_in_front_longer(self):
        busy = [self.open_tab(label="lane-b") for _ in range(18)]
        tid = self.open_tab()
        self.idle(3600, 3600, 0.1)
        self.read(self.human, "window.T = [], document.addEventListener('visibilitychange', () => T.push(Date.now())), 1")
        r = self.wake(["--target", tid] + self.work(
            "t = b.targets()\nfor i in a: b.page_eval(t[i]['webSocketDebuggerUrl'], "
            "'setTimeout(() => { const e = Date.now() + 9000; while (Date.now() < e); }, 1500), 1')\ntime.sleep(6)", *busy),
            self.NO_QUIET)
        self.assertEqual(r.returncode, 0, r)
        out, back = self.read(self.human, "T")
        self.assertLess(back - out, 5400)

    @unittest.skipUnless(sys.platform == "darwin", "the idle time is read on macOS only")
    def test_a_tab_the_human_opened_during_the_wait_just_works_and_stays(self):
        tid = self.open_tab()
        self.idle(0.1)
        p = subprocess.Popen(self.argv(["--target", tid] + self.job(tid), self.NO_QUIET), env=self.env,
                             stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        time.sleep(3)
        self.activate(tid)
        time.sleep(0.5)
        self.idle(5)
        out, err = p.communicate(timeout=40)
        self.assertEqual((p.returncode, self.times_run()), (0, 1), err)
        self.assertIn("way: visible", err)
        self.assertEqual((self.read(tid)[0], self.human_state()), ("visible", ["hidden", 1]))
        self.lock_free()

    def test_the_quiet_way_holds_on_while_the_page_is_busy(self):
        tid = self.open_tab()
        self.read(tid, "window.V = [], document.addEventListener('visibilitychange', () => V.push(document.visibilityState)), 1")
        r = self.wake(["--target", tid] + self.work(
            "u = b.targets()[a[0]]['webSocketDebuggerUrl']\n"
            "b.page_eval(u, 'setTimeout(() => { const e = Date.now() + 4000; while (Date.now() < e); }, 50), 1')\n"
            "time.sleep(6); print(b.page_eval(u, 'V'))", tid))
        self.assertEqual((r.returncode, r.stdout.strip()), (0, "['visible']"), r)
        self.assertNotIn("WARN", r.stderr)

    def test_a_marker_that_can_not_be_written_names_the_step(self):
        tid = self.open_tab()
        os.makedirs(os.path.join(self.t, "state", "browse"), exist_ok=True)
        with open(os.path.join(self.t, "state", "browse", "awake"), "w"):
            pass
        self.failed(self.wake(["--target", tid] + self.job(tid)), "quiet")

    # ---- keys typed while the tab is in front would land in it
    @unittest.skipUnless(sys.platform == "darwin", "the idle time is read on macOS only")
    def test_the_front_waits_for_a_pause_in_typing(self):
        tid = self.open_tab()
        self.idle(0.1, 0.3, 0.2, 5)
        r = self.wake(["--target", tid] + self.job(tid), self.NO_QUIET)
        self.assertEqual((r.returncode, self.seen(r)[0]), (0, "visible"), r)
        with open(os.path.join(self.t, "idle.asked")) as f:
            self.assertGreaterEqual(len(f.readlines()), 5, "asked until idle, and once more right before the front")
        self.assertNotIn("could not be read", r.stderr)
        self.human_back(1)

    @unittest.skipUnless(sys.platform == "darwin", "the idle time is read on macOS only")
    def test_typing_that_starts_again_before_the_front_waits_again(self):
        tid = self.open_tab()
        self.idle(5, 0.1, 0.1, 5)  # idle, then a key right before the tab would come forward
        r = self.wake(["--target", tid] + self.job(tid), self.NO_QUIET)
        self.assertEqual(r.returncode, 0, r)
        with open(os.path.join(self.t, "idle.asked")) as f:
            self.assertGreaterEqual(len(f.readlines()), 5)
        self.human_back(1)
        self.lock_free()

    @unittest.skipUnless(sys.platform == "darwin", "the idle time is read on macOS only")
    def test_a_human_who_keeps_typing_is_never_interrupted(self):
        self.env["FLEET_BROWSE_WAKE_IDLE_WAIT"] = "2"
        for idle in ((0.1,), (5, 0.1)):
            with self.subTest(idle=idle):
                tid = self.open_tab()
                self.idle(*idle)
                r = self.wake(["--target", tid] + self.job(tid), self.NO_QUIET)
                self.failed(r, "front")
                self.assertIn("not brought forward, the keyboard or mouse was in use", r.stderr)
                self.human_back(0)
                self.lock_free()

    def test_an_idle_time_that_can_not_be_read_is_said_and_not_waited_for(self):
        tid = self.open_tab()
        self.stub("ioreg", "exit 1")
        r = self.wake(["--target", tid] + self.job(tid), self.NO_QUIET)
        self.assertEqual((r.returncode, self.seen(r)[0]), (0, "visible"), r)
        self.assertIn("the idle time could not be read, so it did not wait for a pause in typing", r.stderr)
        self.human_back(1)

    @unittest.skipUnless(sys.platform == "darwin", "the idle time is read on macOS only")
    def test_the_quiet_way_never_waits_for_typing(self):
        tid = self.open_tab()
        self.idle(0.1)
        r = self.wake(["--target", tid] + self.job(tid))
        self.assertEqual(r.returncode, 0, r)
        self.assertFalse(os.path.exists(os.path.join(self.t, "idle.asked")))

    # ---- both fail
    def failed(self, r, step):
        self.assertEqual(r.returncode, 75, r)
        self.assertRegex(r.stderr, "(?m)^wake-tab: FAIL .*failed step: " + step)
        self.assertEqual(self.times_run(), 0, "nothing was done in the tab")

    def test_no_focus_possible_names_the_step_and_runs_nothing(self):
        self.env["FLEET_BROWSE_WAKE_SECS"] = "1"
        tid = self.open_tab()
        self.failed(self.wake(["--target", tid] + self.job(tid), self.NO_QUIET + ",activate"), "front")
        self.human_back(0)
        self.lock_free()

    def test_a_hidden_target_can_not_come_forward(self):
        tid = self.open_tab(hidden=True)
        self.failed(self.wake(["--target", tid] + self.job(tid), self.NO_QUIET), "front")
        self.human_back(0)

    def test_the_front_is_busy(self):
        self.env["FLEET_BROWSE_WAKE_SECS"] = "1"
        tid = self.open_tab()
        lock = os.path.join(self.t, "state", "browse", "fg.lock")
        os.makedirs(lock)
        with open(os.path.join(lock, "owner"), "w") as f:
            f.write("lane-b pid 1 on x\n%f\n" % time.time())
        r = self.wake(["--target", tid] + self.job(tid), self.NO_QUIET)
        self.failed(r, "front")
        self.assertIn("lane-b", r.stderr)
        self.assertTrue(os.path.isdir(lock), "someone else's lock stays")
        self.human_back(0)

    def test_no_tab_to_give_the_front_back_to(self):
        tid = self.open_tab()
        ws = self.browser_ws()
        wid = ws.call("Browser.getWindowForTarget", {"targetId": self.human})["windowId"]
        ws.call("Browser.setWindowBounds", {"windowId": wid, "bounds": {"windowState": "minimized"}})
        self.addCleanup(ws.call, "Browser.setWindowBounds", {"windowId": wid, "bounds": {"windowState": "normal"}})
        time.sleep(0.5)
        if self.human_state()[0] != "hidden":
            self.skipTest("this browser keeps a minimized window's tab visible")
        self.failed(self.wake(["--target", tid] + self.job(tid), self.NO_QUIET), "front")

    # ---- whose tab
    def refused(self, tid, *say):
        r = self.wake(["--target", tid] + self.job(tid))
        self.assertEqual(r.returncode, 77, r)
        for s in say:
            self.assertIn(s, r.stderr)
        self.assertEqual(self.times_run(), 0)
        self.assertEqual(self.read(tid)[0], "hidden")
        self.human_back(0)

    def test_a_tab_no_agent_opened_is_refused(self):
        self.refused(self.open_tab(record=False), "no record")

    def test_a_tab_shown_to_the_human_is_refused(self):
        tid = self.open_tab()
        self.origin(tid, kept=True, keptWhy="shown")
        self.refused(tid, "no record")

    def test_another_lanes_tab_is_refused(self):
        tid = self.open_tab(label="lane-b")
        self.refused(tid, "claim_page", "lane-a")
        self.lease(tid, "lane-b")
        self.refused(tid, "lane-b")

    def test_a_lease_of_another_lane_beats_the_label(self):
        tid = self.open_tab()
        self.lease(tid, "lane-b")
        self.refused(tid, "lane-b")

    def test_the_unnamed_lease_of_the_server_that_opened_it_is_the_lanes(self):
        tid = self.open_tab()  # new_page with label lane-a, under CDP_REQUIRE_LEASE
        self.lease(tid, "pid-%d" % os.getpid())
        self.assertEqual(self.wake(["--target", tid] + self.job(tid)).returncode, 0)
        self.lease(tid, "pid-1")
        self.times_run() and os.unlink(self.ran)
        self.refused(tid, "leased by pid-1")

    def test_a_reservation_or_a_claim_of_another_lane_refuses(self):
        tid = self.open_tab()
        state = os.path.join(self.t, "state", "browse")
        os.makedirs(state, exist_ok=True)
        sys.path.insert(0, LIB)
        import fleet_browse as b
        for path, rows, say in ((b.RESERVATIONS, {"k": {"target": tid, "lane": "lane-b"}}, "reserved by another lane"),
                                (b.RESERVATIONS, {"k": {"target": tid, "lane": "lane-a", "laneId": "an earlier lane-a"}},
                                 "reserved by another lane"),
                                (b.LEDGER, {"lane-b": [{"backend": "chrome", "target": tid}]}, "claimed by lane-b")):
            with self.subTest(say=say):
                path = os.path.join(self.t, "state", os.path.relpath(path, b.STATE))
                with open(path, "w") as f:
                    json.dump(rows, f)
                self.refused(tid, say)
                os.unlink(path)

    def test_a_tab_with_a_free_label_counts_once_the_lane_claimed_it(self):
        tid = self.open_tab(label="orders page")
        self.lease(tid, "lane-a")
        r = self.wake(["--target", tid] + self.job(tid))
        self.assertEqual((r.returncode, self.seen(r)), (0, ["visible", True]), r)

    def test_no_lane_name_is_refused(self):
        del self.env["FLEET_NAME"]
        self.refused(self.open_tab(), "FLEET_NAME")

    def test_a_closed_tab_and_bad_usage(self):
        self.origin("F" * 32)
        r = self.wake(["--target", "F" * 32, "--", "true"])
        self.assertEqual(r.returncode, 75, r)
        self.assertIn("not open", r.stderr)
        for bad in ([], ["--target", "X"], ["--target", "X", "--hold", "0"], ["--target", "X", "--hold", "nan"],
                    ["--target", "X", "--hold", "5", "--", "true"], ["--", "true"]):
            self.assertEqual(self.wake(bad).returncode, 2, bad)


if __name__ == "__main__":
    unittest.main()

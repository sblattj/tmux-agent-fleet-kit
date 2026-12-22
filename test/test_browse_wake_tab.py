"""`fleet browse wake-tab`: a lane's own hidden tab works by itself, before anyone asks the human to click it.

Quiet first (focus emulation, held while the caller's command runs), then the front for at most 5 s with the human's tab
and app put back, else a failure that names the step. Every case runs bin/fleet against its own headless browser (the
harness of test_auth_idp_front.py: own profile and port, mock keychain, killed after) with scratch state and a scratch
cdp-toolkit record folder; the human's browser and front app are never touched (lsappinfo and osascript are stubs).
Real Chromium always takes focus emulation, so the front cases run the same command with that one CDP call refused.
Skipped when no Chromium-family browser is found (FLEET_TEST_BROWSER names one)."""
import json
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import unittest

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
import os, sys
sys.path.insert(0, sys.argv[1])
import fleet_browse as b, fleet_cdp_wake as w
no = os.environ["REFUSE"].split(",")
call, http = b.Cdp.call, b.http
def refuse_call(self, method, params=None, timeout=None):
    if method in no and (params or {}).get("enabled") is not False:
        raise OSError("refused by the test")
    return call(self, method, params, timeout)
def refuse_http(path, *a, **k):
    if "activate" in no and path.startswith("/json/activate/"):
        return ""  # answers, and nothing comes forward
    r = http(path, *a, **k)
    if "crash" in no and path.startswith("/json/activate/"):
        raise MemoryError("the step crashes right after it took the front")
    return r
b.Cdp.call, b.http = refuse_call, refuse_http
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

    def minimized(self):
        ws = self.browser_ws()
        tid = ws.call("Target.createTarget", {"url": self.web + "/human?min", "newWindow": True, "background": True})[
            "targetId"]
        self.addCleanup(self.browser.close_tab, tid)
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

    def test_a_minimized_window_is_minimized_again(self):
        tid = self.minimized()
        # Headless activates a minimized window's tab without restoring the window; a browser with a screen restores it,
        # so the command does that here.
        code = ("import sys, json; sys.path.insert(0, sys.argv[1]); import fleet_cdp_wake as w; c = w.browser_call(); "
                "i = c.call('Browser.getWindowForTarget', {'targetId': sys.argv[2]})['windowId']; "
                "c.call('Browser.setWindowBounds', {'windowId': i, 'bounds': {'windowState': 'normal'}}); "
                "print(c.call('Browser.getWindowBounds', {'windowId': i})['bounds']['windowState'])")
        r = self.wake(["--target", tid, "--", sys.executable, "-c", code, LIB, tid], self.NO_QUIET)
        self.assertEqual((r.returncode, r.stdout.strip()), (0, "normal"), r)
        self.assertEqual(self.window(tid)["windowState"], "minimized")
        self.assertEqual(self.human_state()[0], "visible")

    # ---- both fail
    def failed(self, r, step):
        self.assertEqual(r.returncode, 75, r)
        self.assertIn("failed step: " + step, r.stderr)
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

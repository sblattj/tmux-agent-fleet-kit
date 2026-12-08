"""Replay a browser job and the tabs it leaves behind across real stops of the on-demand session.

The job tests run a real session without a browser; the tab tests have a browser stand-in and a hand-written job. Here
one tab is handed over by a session that a real request started, and has to outlive that session. The CLI and the
browser are stubs. Run: python3 -m unittest test/test_replay_tabs.py
"""
import importlib.util
import json
import os
from pathlib import Path
import sys
import time
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from test.no_host_tick import no_host_tick  # noqa: E402


def _load(name):
    spec = importlib.util.spec_from_file_location("replay_" + name, str(ROOT / "test" / (name + ".py")))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


J, T = _load("test_browser_job"), _load("test_browse_tabs")


class ReplayTabs(unittest.TestCase):
    def setUp(self):
        # Both boxes are fixtures, their tests don't run here: the jobs' real tmux server and state, the tabs' browser.
        self.box = J.BrowserJobTests("test_off_changes_nothing")
        self.tabs = T.ReservationTest("test_missing_stub_cannot_fall_back_to_host_tmux")
        self.addCleanup(self.tabs.doCleanups)
        self.tabs.setUp()
        self.addCleanup(self.box.doCleanups)  # runs first: the supervisor uses the browser stand-in
        self.box.setUp()
        no_host_tick(self.box.env, str(self.box.root))["FLEET_CONFIG_DIR"] = str(self.box.conf)
        self.box.env.update({k: self.tabs.env[k] for k in (
            "CDP_ARTIFACT_DIR", "CDP_BASE", "FLEET_CDP_URL", "FLEET_CDP_CLI", "TAB_TEST_FIXTURE")})
        rows = self.box.roster()
        for name in rows:
            rows[name]["laneId"] = "id-" + name
        self.box.roster(rows)

    def lane(self, name, *argv, code=0):
        r = self.box.fleet(*argv, lane=name, role="browse" if name == J.NAME else "worker")
        if code is not None:
            self.assertEqual(r.returncode, code, r.stdout + r.stderr + self.box.log())
        return (r.stdout + r.stderr).strip()

    def open_tab(self, target):
        """The session opens and claims a tab, as `new_page` with a label and a claim does. Returns the lease."""
        self.tabs.add_tab(target, label=J.NAME)
        (self.tabs.art / ("lease-chrome-%s.json" % target)).write_text(json.dumps(dict(
            backend="chrome", targetId=target, label=J.NAME, pid=os.getpid(), nonce="a" * 24,
            lastUsedAt=int(time.time() * 1000), ttlMs=600000)))
        lease = "chrome:%s:%s" % (target, "a" * 24)
        self.lane(J.NAME, "browse", "claim", lease)
        return lease

    def reserved(self, lane):
        return {k: r["target"] for k, r in json.loads(self.lane(lane, "browse", "tabs", "list", "--json")).items()}

    def stopped(self):
        self.box.until("idle stop", lambda: self.box.roster()[J.NAME].get("status") == "parked"
                       and self.box.pane_gone())
        self.box.until("supervisor exit", lambda: not self.box.supervisors())

    def back(self, *names):
        """The asking lanes were parked while the session worked. Now they are live again and look at their tabs."""
        rows = self.box.roster()
        for name in names:
            rows[name]["status"] = "live"
        self.box.roster(rows)

    def tick(self):
        self.box.ok(self.box.fleet("tick", lane="ROUTE", role="route"))

    def test_tabs_outlive_the_session_and_each_goes_back_to_its_own_lane(self):
        first = self.box.request("open the page and leave it for me")
        self.assertIn(first, self.lane(J.NAME, "browser-job", "next"))
        given = self.lane(J.NAME, "browser-job", "tab", first, self.open_tab("GIVEN")).split()[-1]
        self.open_tab("OWN")
        own = self.lane(J.NAME, "browse", "tabs", "reserve", "OWN").split()[-1]
        self.box.config(idle="2s")
        self.lane(J.NAME, "browser-job", "done", first, "--result", "left it open")
        told = self.box.until("result", lambda: [t for t in self.box.inbox("asker") if first in t])
        self.assertEqual(len(told), 1)
        self.assertIn("fleet browse tabs reopen " + given, told[0])
        self.assertNotIn(own, told[0])
        self.stopped()
        identity = self.box.roster()[J.NAME]["laneId"]
        self.tick()
        self.assertEqual(self.tabs.targets(), {"GIVEN", "OWN"})
        self.box.config()
        second = self.box.request("another page", lane="other")
        self.assertEqual((self.box.roster()[J.NAME]["laneId"], len(self.box.lines("starts"))), (identity, 2))
        self.assertIn(second, self.lane(J.NAME, "browser-job", "next"))
        self.back("asker", "other")
        self.assertEqual([self.reserved(n) for n in (J.NAME, "asker", "other")], [{own: "OWN"}, {given: "GIVEN"}, {}])
        for lane in (J.NAME, "other"):
            self.assertIn("owned by this lane", self.lane(lane, "browse", "tabs", "reopen", given, code=None))
        self.assertEqual(self.lane("asker", "browse", "tabs", "reopen", given), "GIVEN")
        self.assertEqual(self.lane(J.NAME, "browse", "tabs", "reopen", own), "OWN")
        self.lane(J.NAME, "browser-job", "done", second, "--result", "ok")
        told = self.box.until("result", lambda: [t for t in self.box.inbox("other") if second in t])
        self.assertNotIn("Tabs left open", told[0])
        self.assertEqual(len([t for t in self.box.inbox("asker") if first in t]), 1)

    def test_a_lane_that_ends_gives_up_its_tab_and_a_new_lane_of_that_name_does_not_get_it(self):
        jid = self.box.request()
        self.lane(J.NAME, "browser-job", "next")
        key = self.lane(J.NAME, "browser-job", "tab", jid, self.open_tab("GIVEN")).split()[-1]
        self.lane(J.NAME, "browser-job", "done", jid, "--result", "ok")
        self.tick()
        self.back("asker")
        self.assertEqual(self.reserved("asker"), {key: "GIVEN"})
        rows = self.box.roster()
        rows["asker"]["laneId"] = "id-new-lane"
        self.box.roster(rows)
        self.assertIn("owned by this lane", self.lane("asker", "browse", "tabs", "reopen", key, code=None))
        rows["asker"].update(laneId="id-asker", status="archived")
        self.box.roster(rows)
        self.tick()
        self.assertNotIn(key, json.loads((self.box.state / "browse" / "tab-reservations.json").read_text()))


if __name__ == "__main__":
    unittest.main()

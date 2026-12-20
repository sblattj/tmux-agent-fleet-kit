"""GET /api/v1/lanes on the fixture fleet (docs/ui/lanes.md, row api-lanes; docs/ui/api-v1.md, refs #124).

Run: python3 -m unittest test.test_ui_lanes
"""
import json
import os
import re
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from ui_harness import UiCase, example  # noqa: E402
from ui_shape import NULLABLE, assert_shape  # noqa: E402

import fleet_ui_api  # noqa: E402
import fleet_ui_lanes  # noqa: E402


def by_name(body):
    return {ln["name"]: ln for ln in body["lanes"]}


class LanesHub(UiCase):
    """Through the real hub: the shape, the acceptance values and the 304."""

    def test_acceptance_row(self):
        with self.hub() as h:
            code, body, headers = h.get("/api/v1/lanes")
            self.assertEqual(code, 200, body)
            assert_shape(self, body, example("lanes"), NULLABLE["lanes"])
            self.assertEqual(body["desks"]["decide"], "DECIDE")
            self.assertEqual(sorted(body["desks"]), sorted(fleet_ui_lanes.DESKS))
            for slot, name in body["desks"].items():
                if slot in ("outbox", "inbox"):  # issues #151, #345: opt-in desks, the demo fleet has none
                    self.assertIsNone(name)
                    continue
                self.assertTrue(name, "desk slot %s is empty" % slot)
            lanes = by_name(body)
            self.assertNotIn("demo-parked", lanes)
            self.assertNotIn("DECIDE-old", lanes)
            self.assertEqual(lanes["demo-gone"]["status"], "gone")
            self.assertEqual(lanes["demo-api"]["activity"], "working")
            self.assertEqual(lanes["demo-api"]["status"], "live")
            self.assertEqual(lanes["demo-docs"]["activity"], "waiting")
            self.assertEqual(lanes["ROUTE"]["activity"], "idle")
            self.assertEqual(lanes["demo-codex"]["view"], "terminal")
            self.assertEqual(lanes["demo-api"]["view"], "chat")
            self.assertEqual((lanes["ROUTE"]["unread"], lanes["demo-docs"]["unread"], lanes["demo-api"]["unread"]),
                             (2, 4, 0))
            # #992: the roster's laneId, which the client keeps half-typed text by; null when the row has none
            self.assertEqual(lanes["demo-api"]["laneId"], "00000007-0000-4001-8000-000000000007")
            self.assertIsNone(lanes["ROUTE"]["laneId"])
            for ln in body["lanes"]:
                self.assertFalse(ln["dir"].startswith("/home/"), ln["dir"])
                self.assertFalse(ln["dir"].startswith(os.path.expanduser("~")), ln["dir"])
                self.assertTrue(ln["dir"].startswith("~"), ln["dir"])
            self.assertEqual(lanes["ROUTE"]["dir"], "~/code/kit")
            ats = [ln["at"] for ln in body["lanes"]]
            self.assertEqual(ats, sorted(ats), "lanes are in roster `at` order")
            self.assertEqual(headers.get("ETag"), '"%s"' % body["rev"])

    def test_retired_desks(self):
        """Issue #984: a desk is retired by its record, or on a 1.x kit by having no roster row."""
        def retired():
            return fleet_ui_lanes.lanes(self.ctx())[1]["retired"]
        off = os.path.join(self.state, "desks-off.json")
        self.assertEqual(retired(), [])  # the demo fleet still runs all four
        with open(off, "w") as f:
            json.dump({"WATCH": {"retired": True, "prior": None}, "INBOX": {"by": "human"}, "LEARN": {"by": "human"}}, f)
        self.assertEqual(retired(), ["watch"])  # off is not retired
        with open(off, "w") as f:
            f.write("{not json")
        self.assertEqual(sorted(retired()), ["browse", "learn", "listen", "watch"])
        os.remove(off)
        path = os.path.join(self.state, "roster.json")
        with open(path) as f:
            rows = json.load(f)
        with open(path, "w") as f:
            json.dump({k: v for k, v in rows.items() if k != "LEARN"}, f)
        self.assertEqual(retired(), ["learn"])

    def test_if_none_match_gets_304(self):
        with self.hub() as h:
            code, body, headers = h.get("/api/v1/lanes")
            self.assertEqual(code, 200)
            tag = headers["ETag"]
            code, raw, headers2 = h.get("/api/v1/lanes", headers={"If-None-Match": tag})
            self.assertEqual(code, 304)
            self.assertEqual(raw, b"")
            self.assertEqual(headers2.get("ETag"), tag)
            # a change in the fleet changes the rev: control that the 304 is not unconditional
            with open(os.path.join(self.state, "inbox", "demo-api.jsonl"), "a") as f:
                f.write(json.dumps({"id": "x", "from": "ROUTE", "to": "demo-api", "text": "new"}) + "\n")
            code, body3, headers3 = h.get("/api/v1/lanes", headers={"If-None-Match": tag})
            self.assertEqual(code, 200)
            self.assertNotEqual(headers3["ETag"], tag)
            self.assertEqual(by_name(body3)["demo-api"]["unread"], 1)

    def test_health_lists_lanes(self):
        with self.hub() as h:
            code, body, _ = h.get("/api/v1/health")
            self.assertIn("lanes", body["features"])


class LanesCtx(UiCase):
    """The module function on a fixture Ctx, with the temp copies edited for edge cases."""

    def call(self):
        code, body = fleet_ui_lanes.lanes(self.ctx())
        self.assertEqual(code, 200)
        return body

    def roster(self):
        with open(os.path.join(self.state, "roster.json")) as f:
            return json.load(f)

    def write_roster(self, r):
        with open(os.path.join(self.state, "roster.json"), "w") as f:
            json.dump(r, f)

    def test_no_writes_to_state(self):
        def snap():
            out = {}
            for root, _, files in os.walk(self.state):
                for fn in files:
                    p = os.path.join(root, fn)
                    with open(p, "rb") as f:
                        out[os.path.relpath(p, self.state)] = f.read()
            return out
        before = snap()
        self.call()
        self.assertEqual(snap(), before)
        for argv in self.tmux_calls():
            # has-session: the read-only probe that finds the fleet's socket (#680)
            self.assertIn(argv[0], ("list-panes", "capture-pane", "has-session"), argv)

    def test_last_at_from_transcript(self):
        lanes = by_name(self.call())
        route = os.path.join(self.projects, "-home-demo-code-kit", "00000002-0000-4000-8000-000000000002.jsonl")
        with open(route) as f:
            want = max(re.findall(r'"timestamp"\s*:\s*"([^"]+)"', f.read()), key=fleet_ui_lanes._ts)
        self.assertEqual(lanes["ROUTE"]["lastAt"], want)
        self.assertIsNotNone(lanes["demo-docs"]["lastAt"], "agent-name fallback finds demo-docs")
        self.assertIsNone(lanes["BROWSE"]["lastAt"])
        self.assertIsNone(lanes["demo-codex"]["lastAt"], "no name fallback for codex lanes")
        with open(route, "a") as f:
            f.write(json.dumps({"type": "user", "timestamp": "2026-12-01T00:00:00.5Z", "isSidechain": False}) + "\n")
        self.assertEqual(by_name(self.call())["ROUTE"]["lastAt"], "2026-12-01T00:00:00.5Z")

    def test_timestamps_compare_as_times(self):
        self.assertGreater(fleet_ui_lanes._ts("2026-11-30T20:00:00.5Z"), fleet_ui_lanes._ts("2026-11-30T20:00:00Z"))
        self.assertIsNone(fleet_ui_lanes._ts("nope"))

    def test_live_desk_beats_newer_parked_and_newest_live_wins(self):
        r = self.roster()
        r["DECIDE-old"]["at"] = "2026-12-01T00:00:00Z"  # newer, but parked
        self.write_roster(r)
        self.assertEqual(self.call()["desks"]["decide"], "DECIDE")
        r["DECIDE-old"]["status"] = "live"  # two live: the newest `at` wins
        self.write_roster(r)
        body = self.call()
        self.assertEqual(body["desks"]["decide"], "DECIDE-old")
        self.assertNotIn("DECIDE", by_name(body))

    def test_empty_slot_is_null_and_lone_parked_desk_fills_it(self):
        r = self.roster()
        del r["BROWSE"]
        r["LEARN"]["status"] = "parked"
        self.write_roster(r)
        body = self.call()
        self.assertIsNone(body["desks"]["browse"])
        self.assertEqual(body["desks"]["learn"], "LEARN")
        self.assertEqual(by_name(body)["LEARN"]["status"], "parked")

    def test_unread_cursor_and_native_lines(self):
        os.remove(os.path.join(self.state, "inbox", "ROUTE.cursor"))
        self.assertEqual(by_name(self.call())["ROUTE"]["unread"], 3)
        with open(os.path.join(self.state, "inbox", "ROUTE.jsonl"), "a") as f:
            f.write(json.dumps({"id": "n1", "from": "x", "to": "ROUTE", "text": "t", "via": "native"}) + "\n")
        self.assertEqual(by_name(self.call())["ROUTE"]["unread"], 3, "a native-delivered line is not unread")

    def test_busy_line_and_unreadable_pane(self):
        panes = self.panes()
        panes["%2"]["lines"][0] = "* Thinking (12s, Esc to interrupt)"
        del panes["%9"]
        with open(self.panes_file, "w") as f:
            json.dump(panes, f)
        lanes = by_name(self.call())
        self.assertEqual(lanes["ROUTE"]["activity"], "working")
        self.assertEqual((lanes["demo-codex"]["status"], lanes["demo-codex"]["activity"]), ("gone", "unknown"))

    def test_activity_reads_the_spinner_not_words_in_the_chat(self):
        rule = "─" * 40
        box = ["", rule, "❯ ", rule, "  ~/code/kit on main", "  ctx 48%", "  ⏵⏵ auto mode on (shift+tab to cycle)"]
        for first, want in (("✻ Thinking… (12s · ↓ 1.2k tokens)", "working"), ("✻ Baked for 7m 12s", "idle"),
                            ('⏺ The footer said "esc to interrupt".', "idle")):
            panes = self.panes()
            panes["%2"]["lines"] = [first] + box
            with open(self.panes_file, "w") as f:
                json.dump(panes, f)
            self.assertEqual(by_name(self.call())["ROUTE"]["activity"], want, first)

    def test_no_tmux_server_marks_live_lanes_gone(self):
        os.environ["PATH"] = os.path.join(self.tmp, "nothing")
        lanes = by_name(self.call())
        self.assertEqual(lanes["ROUTE"]["status"], "gone")
        self.assertEqual(lanes["demo-docs"]["activity"], "waiting")

    def test_odd_roster_entries_do_not_break_it(self):
        r = self.roster()
        r["odd"] = {"status": "live"}
        r["junk"] = "not an entry"
        self.write_roster(r)
        lanes = by_name(self.call())
        self.assertEqual(lanes["odd"]["role"], "worker")
        self.assertEqual(lanes["odd"]["status"], "gone")
        self.assertIsNone(lanes["odd"]["dir"])
        os.remove(os.path.join(self.state, "roster.json"))
        body = self.call()
        self.assertEqual(body["lanes"], [])
        self.assertTrue(all(v is None for v in body["desks"].values()))

    def test_home_free_dir(self):
        hf = fleet_ui_lanes._home_free
        self.assertEqual(hf(os.path.join(os.path.expanduser("~"), "x")), "~/x")
        self.assertEqual(hf("/home/someone/code/kit"), "~/code/kit")
        self.assertEqual(hf("/" + "Users" + "/someone"), "~")
        self.assertEqual(hf("/srv/kit"), "/srv/kit")

    def test_dispatch_adds_rev(self):
        status, body, etag = fleet_ui_api.dispatch("GET", "/lanes", {}, {}, ctx=self.ctx())
        self.assertEqual((status, etag), (200, body["rev"]))
        status2, body2, etag2 = fleet_ui_api.dispatch("GET", "/lanes", {}, {}, ctx=self.ctx())
        self.assertEqual(etag2, etag, "an unchanged fleet keeps its rev")


if __name__ == "__main__":
    unittest.main()

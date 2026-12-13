"""refs #644: the burn pane's new data (lib/fleet_burn_extra.py collect()): projection band and basis, wait age, so far
totals, the Claude weekly share and the fits-before-reset line, plus `fleet burn weekly record --account claude`
saving claude-limits.json. Hand counts over made-up transcripts (acme/widget only) in a mktemp home; no model call.

Run: python3 -m unittest test/test_burn_extra.py
"""
import json
import os
import subprocess
import sys
import unittest
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
sys.path.insert(0, os.path.join(os.path.dirname(HERE), "lib"))

from test_burn import FLEET, NOW, SECRET, Base, iso, k  # noqa: E402


class Extra(Base):
    def setUp(self):
        super().setUp()
        env = {a: b for a, b in self.env().items()}
        p = mock.patch.dict(os.environ, env, clear=True)
        p.start()
        self.addCleanup(p.stop)
        import fleet_burn_extra
        self.mod = fleet_burn_extra
        fleet_burn_extra._TPP.clear()

    def goal(self, name, phases, done=(), calls=(), created=NOW - 7200):
        p = os.path.join(self.dir, name + ".goal.json")
        g = {"goal": "widget work", "createdAt": iso(created), "phases": [{"id": i} for i in phases],
             "done": [{"phase": i, "at": iso(NOW - ago)} for i, ago in done], "openCalls": list(calls)}
        with open(p, "w") as f:
            json.dump(g, f)
        return p

    def collect(self):
        with open(os.path.join(self.state, "roster.json"), "w") as f:
            json.dump(self.roster, f)
        return self.mod.collect(NOW, self.state)

    def cli(self, *args, data=None):
        with open(os.path.join(self.state, "roster.json"), "w") as f:
            json.dump(self.roster, f)
        p = subprocess.run([FLEET, "burn", *args], env=self.env(), input=data, capture_output=True, text=True,
                           timeout=30)
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        self.assertNotIn(SECRET, p.stdout + p.stderr)
        return p.stdout

    def limits(self, used, resets, ago=600):
        p = os.path.join(self.state, "claude-limits.json")
        with open(p, "w") as f:
            json.dump({"rate_limits": {"seven_day": {"used_percentage": used, "resets_at": resets}}}, f)
        os.utime(p, (NOW - ago, NOW - ago))


class Projection(Extra):
    def test_phase_basis_band_is_the_cheapest_and_dearest_timed_phase(self):
        g = self.goal("widget", ["P1", "P2", "P3"], done=[("P1", 5400), ("P2", 3600)])
        self.lane("widget", "s1", goalFile=g)
        self.claude_file("s1", [self.msg("m1", 6000, o=100), self.msg("m2", 4000, o=500)])
        x = self.collect()["widget"]
        # since createdAt 600 out over 2 of 3 phases: 300 left; phases cost 100 and 500 out, 1 phase left
        self.assertEqual(x["projected_rest"], k(o=300))
        self.assertEqual(x["projected_low"], k(o=100))
        self.assertEqual(x["projected_high"], k(o=500))
        self.assertIn("2 of 3 phases done", x["projection_basis"])
        self.assertIn("cheapest and dearest of 2 timed phases", x["projection_basis"])
        self.assertEqual(x["so_far_total"], k(o=600))

    def test_an_untimed_done_phase_counts_as_done_for_the_band(self):
        g = self.goal("widget", ["P1", "P2", "P3", "P4"], done=[("P1", 5400), ("P2", 3600)])
        with open(g) as f:
            d = json.load(f)
        d["done"].append({"phase": "P3", "evidence": "no time on this one"})
        with open(g, "w") as f:
            json.dump(d, f)
        self.lane("widget", "s1", goalFile=g)
        self.claude_file("s1", [self.msg("m1", 6000, o=100), self.msg("m2", 4000, o=500)])
        x = self.collect()["widget"]
        # 3 of 4 done: 600 / 3 = 200 left for the one phase left; timed phases cost 100 and 500
        self.assertEqual(x["projected_rest"], k(o=200))
        self.assertEqual(x["projected_low"], k(o=100))
        self.assertEqual(x["projected_high"], k(o=500))
        self.assertIn("times 1 left", x["projection_basis"])

    def test_one_timed_phase_has_a_rest_but_no_band(self):
        g = self.goal("widget", ["P1", "P2", "P3"], done=[("P1", 3600)])
        self.lane("widget", "s1", goalFile=g)
        self.claude_file("s1", [self.msg("m1", 6000, o=100), self.msg("m2", 1000, o=50)])
        x = self.collect()["widget"]
        # P1 cost 100; the open P2 used 50 of that so far: 100 for P3 plus 50 to go (#685; was 150 * 2 / 1)
        self.assertEqual(x["projected_rest"], k(o=150))
        self.assertIsNone(x["projected_low"])
        self.assertIsNone(x["projected_high"])
        self.assertIn("no band", x["projection_basis"])

    def test_median_basis_band_is_p25_to_p75_of_the_same_finished_lanes(self):
        for n in range(1, 6):
            sid = "f%d" % n
            self.lane("done-%d" % n, sid, status="parked", goalState="achieved")
            self.claude_file(sid, [self.msg("mf%d" % n, 3000, o=1000 * n)])
        self.lane("widget", "s1")
        self.claude_file("s1", [self.msg("m1", 600, o=500)])
        x = self.collect()["widget"]
        self.assertEqual(x["projected_rest"], k(o=2500))
        self.assertEqual(x["projected_low"], k(o=1500))
        self.assertEqual(x["projected_high"], k(o=3500))
        self.assertIn("p25 to p75 of the same 5 lanes", x["projection_basis"])

    def test_unknowable_values_are_none(self):
        self.lane("opaque", "s3", cli="kiro")
        self.lane("fresh", "s4", goalFile=self.goal("fresh", ["P1", "P2"]))
        self.claude_file("s4", [self.msg("m1", 600, o=10)])
        d = self.collect()
        for key in ("projected_rest", "projected_low", "projected_high", "so_far_total", "wait_age_s"):
            self.assertIsNone(d["opaque"][key], key)
        for key in ("projected_rest", "projected_low", "projected_high", "wait_age_s"):
            self.assertIsNone(d["fresh"][key], key)
        f = d["_fleet"]
        for key in ("claude_weekly_share_left", "reset_at", "tokens_per_percent", "fits_before_reset"):
            self.assertIsNone(f[key], key)
        self.assertEqual(f["so_far_total"], k(o=10))
        self.assertEqual(f["so_far_lanes_unknown"], 1)

    def test_empty_fleet_still_has_a_fleet_row(self):
        d = self.collect()
        self.assertEqual(list(d), ["_fleet"])
        self.assertIsNone(d["_fleet"]["fits_before_reset"])


class Waits(Extra):
    def marker(self, name, goal, at):
        p = os.path.join(self.state, "goal-wait", name + ".json")
        os.makedirs(os.path.dirname(p), exist_ok=True)
        with open(p, "w") as f:
            json.dump({"lane": name, "goal": goal, "calls": ["Q1"], "at": iso(at),
                       "goalMtime": os.path.getmtime(goal)}, f)

    def calls(self):
        return [{"id": "Q1", "status": "open", "on": "DECIDE", "question": "acme or widget?", "at": iso(NOW - 900)},
                {"id": "R2", "status": "open", "on": "ROUTE", "question": "go?"},
                {"id": "Q0", "status": "answered", "question": "old", "at": iso(NOW - 9000)}]

    def test_wait_age_comes_from_a_valid_marker(self):
        g = self.goal("widget", ["P1"], calls=self.calls())
        self.lane("widget", "s1", goalFile=g)
        self.marker("widget", g, NOW - 300)
        x = self.collect()["widget"]
        self.assertEqual(x["wait_age_s"], 300)
        self.assertEqual([(w["id"], w["on"], w["age_s"]) for w in x["waits"]], [("Q1", "DECIDE", 900), ("R2", "ROUTE", None)])

    def test_stale_marker_falls_back_to_the_oldest_open_call(self):
        g = self.goal("widget", ["P1"], calls=self.calls())
        self.lane("widget", "s1", goalFile=g)
        self.marker("widget", g, NOW - 300)
        later = os.path.getmtime(g) + 60
        os.utime(g, (later, later))  # the goal moved on after the wait
        self.assertEqual(self.collect()["widget"]["wait_age_s"], 900)

    def test_no_open_call_and_no_marker_is_no_wait(self):
        self.lane("widget", "s1", goalFile=self.goal("widget", ["P1"]))
        x = self.collect()["widget"]
        self.assertIsNone(x["wait_age_s"])
        self.assertEqual(x["waits"], [])


class Desks(Extra):
    def test_desk_so_far_is_its_current_session_since_it_started(self):
        self.lane("ROUTE", "s9", role="route")
        self.claude_file("s9", [self.msg("d1", 3 * 86400, o=70), self.msg("d2", 600, o=5)])
        self.session("s9", "idle")
        x = self.collect()["ROUTE"]
        self.assertEqual(x["so_far_total"], k(o=75))
        self.assertEqual(x["so_far_since"], iso(NOW - 3 * 86400).replace(".000Z", "Z"))
        self.assertIsNone(x["projected_rest"])


class Weekly(Extra):
    def fixture(self, rest_out):
        # 2000 out this week (one message from before the week is left out) over 20% used: 100 out per percent
        g = self.goal("widget", ["P1", "P2"], done=[("P1", 3600)], created=NOW - 7200)
        self.lane("widget", "s1", goalFile=g)
        self.claude_file("s1", [self.msg("m1", 5000, o=rest_out)])
        self.claude_file("other", [self.msg("o1", 2 * 86400, o=2000 - rest_out), self.msg("old", 8 * 86400, o=99999)],
                         ago=2 * 86400)

    def test_fits_when_the_rest_needs_less_than_the_share_left(self):
        self.fixture(300)
        self.limits(20, NOW + 3 * 86400)
        f = self.collect()["_fleet"]
        self.assertEqual(f["claude_weekly_share_left"], 80)
        self.assertEqual(f["reset_at"], iso(NOW + 3 * 86400).replace(".000Z", "Z"))
        self.assertEqual(f["tokens_per_percent"], 100)
        self.assertEqual(f["rest_out"], 300)
        self.assertIs(f["fits_before_reset"], True)

    def test_does_not_fit_when_the_rest_needs_more(self):
        self.fixture(1900)
        self.limits(98, NOW + 3 * 86400)  # 2000 out / 98% = 20 per percent; 2% left = about 41 out
        f = self.collect()["_fleet"]
        self.assertEqual(f["rest_out"], 1900)
        self.assertIs(f["fits_before_reset"], False)

    def test_a_reading_from_before_the_reset_is_unknown(self):
        self.fixture(300)
        self.limits(20, NOW - 60, ago=86400)
        f = self.collect()["_fleet"]
        self.assertIsNone(f["claude_weekly_share_left"])
        self.assertIsNone(f["fits_before_reset"])

    def test_record_saves_the_status_line_share_and_skips_a_repeat(self):
        def line(used):
            return json.dumps({"session_id": "x", "model": {"display_name": SECRET},
                               "rate_limits": {"five_hour": {"used_percentage": 5, "resets_at": NOW + 600},
                                               "seven_day": {"used_percentage": used, "resets_at": NOW + 86400}}})
        for used in (30, 30, 31):
            self.cli("weekly", "record", "--account", "claude", data=line(used))
        with open(os.path.join(self.state, "claude-limits.json")) as f:
            saved = f.read()
        self.assertNotIn(SECRET, saved)
        self.assertEqual(json.loads(saved), {"rate_limits": {"seven_day": {"used_percentage": 31.0,
                                                                           "resets_at": NOW + 86400}}})
        with open(os.path.join(self.state, "burn-weekly.jsonl")) as f:
            self.assertEqual([json.loads(r)["usedPercent"] for r in f], [30, 31])
        self.assertEqual(self.collect()["_fleet"]["claude_weekly_share_left"], 69)
        w = json.loads(self.cli("weekly", "--json"))["accounts"]["claude"]
        self.assertEqual(w["remainingPercent"], 69)


if __name__ == "__main__":
    unittest.main()

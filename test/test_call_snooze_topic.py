"""Issue #859: snooze a call until a chosen time (default one day) on the table mechanism, and a parent topic per call
(set by the asker, set or changed by DECIDE, inferred when unset) to snooze by and to list by.

Drives the production entry points (`fleet decisions queue input`, `fleet decisions snooze|topic|ll|lc|lr`, the MCP
server's decision_open, the table watcher's one-sweep run, the lc TUI's key handler) on a temp FLEET_STATE.
Run: python3 -m unittest test/test_call_snooze_topic.py
"""
import datetime
import json
from pathlib import Path
import sys
import unittest

import test.test_decide_queue as tdq
from test.test_decisions import Base, FLEET, ROOT

sys.path.insert(0, str(Path(ROOT, "lib")))
import fleet_lc_tui as lc_tui  # noqa: E402

TQ = tdq.TestDecideQueue
UTC = datetime.timezone.utc


def parse(ref):
    return datetime.datetime.fromisoformat(ref.replace("Z", "+00:00"))


class TestCallSnoozeTopic(Base):
    fixture = TQ.fixture
    opened = TQ.opened
    store_rows = TQ.store_rows
    queue = TQ.queue
    ids = TQ.ids
    receipt = TQ.receipt
    operator_input = TQ.operator_input
    mcp = TQ.mcp
    open_through_mcp = TQ.open_through_mcp

    def stored(self):
        return {r["id"]: r for r in (json.loads(x) for x in self.store.read_text().splitlines() if x.strip())}

    def due(self, cid):
        row = self.stored()[cid]
        self.assertEqual(row["status"], "tabled", row)
        self.assertEqual(row["table"]["trigger"]["kind"], "time")
        return parse(row["table"]["trigger"]["ref"])

    def assertNear(self, got, want, slack=datetime.timedelta(minutes=2)):
        self.assertLessEqual(abs(got - want), slack, "%s is not near %s" % (got, want))

    def two_calls(self, **fields):
        self.opened("Q10", **fields)
        self.opened("Q20", offset=1)
        self.store_rows()
        return self.receipt()

    # ---- snooze in DECIDE input

    def test_later_control_still_tables(self):
        shown = self.two_calls()
        out = self.operator_input("later Q20 2h", shown)
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertNear(self.due("Q20"), datetime.datetime.now(UTC) + datetime.timedelta(hours=2))

    def test_snooze_defaults_to_one_day_past_the_ttl(self):
        shown = self.two_calls()
        out = self.operator_input("snooze 10", shown)
        self.assertEqual(out.returncode, 0, out.stderr + out.stdout)
        # Not clamped to the call's 24h TTL: the human picked the time.
        self.assertNear(self.due("Q10"), datetime.datetime.now(UTC) + datetime.timedelta(days=1))
        self.assertEqual(self.ids(self.queue()), ["Q20"])
        self.assertIn("Q10 snoozed until", out.stdout)

    def test_snooze_with_a_duration(self):
        shown = self.two_calls()
        out = self.operator_input("snooze Q10 3h", shown)
        self.assertEqual(out.returncode, 0, out.stderr + out.stdout)
        self.assertNear(self.due("Q10"), datetime.datetime.now(UTC) + datetime.timedelta(hours=3))

    def test_snooze_to_a_weekday_and_time(self):
        shown = self.two_calls()
        out = self.operator_input("snooze 10 mon 9am", shown)
        self.assertEqual(out.returncode, 0, out.stderr + out.stdout)
        local = self.due("Q10").astimezone()
        today = datetime.datetime.now().astimezone()
        self.assertEqual((local.weekday(), local.hour, local.minute), (0, 9, 0))
        self.assertGreater(local, today)
        self.assertLessEqual(local - today, datetime.timedelta(days=7))

    def test_snooze_to_a_clock_time(self):
        shown = self.two_calls()
        out = self.operator_input("snooze 10 5:30pm", shown)
        self.assertEqual(out.returncode, 0, out.stderr + out.stdout)
        local = self.due("Q10").astimezone()
        self.assertEqual((local.hour, local.minute), (17, 30))
        self.assertLessEqual(local - datetime.datetime.now().astimezone(), datetime.timedelta(days=1))

    def test_snooze_a_bad_time_is_refused_and_changes_nothing(self):
        shown = self.two_calls()
        before = self.store.read_bytes()
        out = self.operator_input("snooze 10 someday", shown)
        self.assertNotEqual(out.returncode, 0)
        self.assertNotIn('"route": "decision"', out.stdout)
        self.assertEqual(self.store.read_bytes(), before)

    def test_snoozed_call_returns_on_time(self):
        shown = self.two_calls()
        self.assertEqual(self.operator_input("snooze 10 2h", shown).returncode, 0)
        self.assertEqual(self.ids(self.queue()), ["Q20"])
        rows = list(self.stored().values())
        rows[0]["table"]["trigger"]["ref"] = self.at.isoformat()
        self.rows_to_write = rows
        self.store_rows()
        self.run_ok([FLEET, "account-dialog", "run", "--once"])
        self.assertEqual(set(self.ids(self.queue())), {"Q10", "Q20"})
        self.assertEqual(self.stored()["Q10"]["status"], "open")

    # ---- snooze from the CLI, the page API and the TUIs

    def test_cli_snooze_default_day_and_bare_minutes_use_the_table(self):
        self.two_calls()
        self.run_ok([FLEET, "decisions", "snooze", "Q10"])
        self.assertNear(self.due("Q10"), datetime.datetime.now(UTC) + datetime.timedelta(days=1))
        self.run_ok([FLEET, "decisions", "snooze", "Q20", "45"])
        self.assertNear(self.due("Q20"), datetime.datetime.now(UTC) + datetime.timedelta(minutes=45))
        ui = Path(self.state, "decisions-ui-state.json")
        self.assertFalse(ui.exists() and json.loads(ui.read_text()).get("snoozed"))

    def test_cli_snooze_reschedules_a_snoozed_call(self):
        self.two_calls()
        self.run_ok([FLEET, "decisions", "snooze", "Q10", "2h"])
        self.run_ok([FLEET, "decisions", "snooze", "Q10", "3d"])
        self.assertNear(self.due("Q10"), datetime.datetime.now(UTC) + datetime.timedelta(days=3))

    def test_lane_cannot_snooze(self):
        self.two_calls()
        out = self.fleet("snooze", "Q10", env={"FLEET_NAME": "lane-a", "FLEET_ROLE": "worker"})
        self.assertNotEqual(out.returncode, 0)
        self.assertEqual(self.stored()["Q10"]["status"], "open")

    def test_page_api_and_tui_snooze_default_a_day(self):
        import fleet_decisions as decisions
        self.two_calls()
        res = decisions.snooze("Q10")
        self.assertTrue(res["ok"])
        self.assertNear(self.due("Q10"), datetime.datetime.now(UTC) + datetime.timedelta(days=1))
        res = decisions.snooze("Q20", minutes=30)  # the page's old payload shape
        self.assertNear(self.due("Q20"), datetime.datetime.now(UTC) + datetime.timedelta(minutes=30))
        snap = decisions.snapshot()
        self.assertEqual(snap["snoozed"], 2)

    def test_lc_tui_snooze_key_runs_snooze_for_the_selected_call(self):
        model = {"groups": [{"n": 1, "id": "other", "title": "other", "calls": [
            {"id": "Q10", "question": "Choose", "options": [{"letter": "Z", "text": "zed"}], "rec": None,
             "pickVersion": "v1"}]}]}
        st = lc_tui.new_state()
        st["sel"] = "c:Q10"
        ran = []
        lc_tui.apply("Z", st, model, run=lambda args: ran.append(args) or (0, "Q10 snoozed until x", ""))
        self.assertEqual(ran, [["decisions", "snooze", "Q10"]])
        self.assertIn("snoozed", st["msg"])
        st2 = lc_tui.new_state()
        st2["sel"] = "c:Q10"
        ran.clear()
        lc_tui.apply(":", st2, model, run=lambda args: ran.append(args) or (0, "", ""))
        lc_tui.apply("Z", st2, model, run=lambda args: ran.append(args) or (0, "", ""))
        self.assertTrue(ran and ran[0][:2] == ["decisions", "pick"], ran)

    # ---- topics

    def test_topic_set_by_the_asker(self):
        cid = self.open_through_mcp("Which billing export?", options=["csv", "json"], topic="billing-export")
        self.assertEqual(self.rows()[cid]["topic"], "billing-export")
        card = next(c for c in json.loads(self.fleet("ll", "--json").stdout)["calls"] if c["id"] == cid)
        self.assertEqual((card["topic"], card["topicFrom"]), ("billing-export", "asker"))

    def test_topic_bad_name_is_refused(self):
        result = self.mcp("decision_open", question="Which?", topic="two words", **{"from": "lane-a"})
        self.assertTrue(result.get("isError"), result)

    def test_topic_inferred_from_subject_repo_lane_dir_then_lane(self):
        repo = Path(self.tmp, "src", "gadget")
        (repo / ".git").mkdir(parents=True)
        (repo / "sub").mkdir()
        self.roster["lane-a"]["dir"] = str(repo / "sub")
        self.write_roster()
        self.opened("Q10", subject={"ref": "example/widget#1"}, **{"from": "lane-b"})
        self.opened("Q20", offset=1)
        self.opened("Q30", offset=2, **{"from": "lane-b"})
        self.store_rows()
        calls = {c["id"]: c for c in json.loads(self.fleet("ll", "--json").stdout)["calls"]}
        self.assertEqual((calls["Q10"]["topic"], calls["Q10"]["topicFrom"]), ("widget", "repo"))
        self.assertEqual((calls["Q20"]["topic"], calls["Q20"]["topicFrom"]), ("gadget", "repo"))
        self.assertEqual((calls["Q30"]["topic"], calls["Q30"]["topicFrom"]), ("lane-b", "lane"))
        text = self.fleet("ll", "--width", "120").stdout
        self.assertIn("topic widget", text)
        self.assertNotIn("topic lane-b", text)  # taken from the asker: `by lane-b` already says it

    def test_decide_sets_and_changes_a_topic_without_bouncing_a_pick(self):
        shown = self.two_calls()
        out = self.operator_input("topic 10 billing", shown)
        self.assertEqual(out.returncode, 0, out.stderr + out.stdout)
        self.assertEqual(self.stored()["Q10"]["topic"], "billing")
        self.run_ok([FLEET, "decisions", "topic", "Q10", "invoices"])
        self.assertEqual(self.stored()["Q10"]["topic"], "invoices")
        # The receipt was taken before both topic changes: a letter still answers.
        answer = self.operator_input("10a", shown)
        self.assertEqual(answer.returncode, 0, answer.stderr + answer.stdout)
        self.assertEqual([line["id"] for line in self.log_lines()], ["Q10"])

    def test_lane_cannot_set_a_topic(self):
        self.two_calls()
        out = self.fleet("topic", "Q10", "billing", env={"FLEET_NAME": "lane-a", "FLEET_ROLE": "worker"})
        self.assertNotEqual(out.returncode, 0)
        self.assertNotIn("topic", self.stored()["Q10"])

    def test_snooze_a_topic(self):
        self.opened("Q10", topic="billing")
        self.opened("Q20", offset=1, topic="billing", allow=["pick", "own"])
        self.opened("Q30", offset=2, topic="billing")
        self.opened("Q40", offset=3, topic="search")
        self.store_rows()
        shown = self.receipt()
        out = self.operator_input("snooze topic billing 2d", shown)
        self.assertEqual(out.returncode, 0, out.stderr + out.stdout)
        want = datetime.datetime.now(UTC) + datetime.timedelta(days=2)
        self.assertNear(self.due("Q10"), want)
        self.assertNear(self.due("Q30"), want)
        rows = self.stored()
        self.assertEqual((rows["Q20"]["status"], rows["Q40"]["status"]), ("open", "open"))
        self.assertIn("Q20", out.stdout + out.stderr)
        # The CLI form, default one day.
        self.run_ok([FLEET, "decisions", "snooze", "--topic", "search"])
        self.assertNear(self.due("Q40"), datetime.datetime.now(UTC) + datetime.timedelta(days=1))

    def test_snooze_an_unknown_topic_is_refused(self):
        shown = self.two_calls()
        out = self.operator_input("snooze topic nothing-here", shown)
        self.assertNotEqual(out.returncode, 0)
        self.assertIn("nothing-here", out.stderr)

    def test_lists_filter_and_group_by_topic(self):
        self.opened("Q10", topic="billing")
        self.opened("Q20", offset=1, topic="billing")
        self.opened("Q30", offset=2, topic="search")
        self.store_rows()
        for verb in ("ll", "lc", "lr"):
            with self.subTest(verb=verb):
                ids = [c["id"] for c in json.loads(self.fleet(verb, "--json", "--topic", "billing").stdout)["calls"]]
                self.assertEqual(sorted(ids), ["Q10", "Q20"])
                text = self.fleet(verb, "--topic", "search", "--width", "100").stdout
                self.assertIn("Q30", text)
                self.assertNotIn("Q10", text)
        grouped = json.loads(self.fleet("lc", "--json", "--by", "topic").stdout)
        self.assertEqual({g["id"]: sorted(c["id"] for c in g["calls"]) for g in grouped["groups"]},
                         {"topic:billing": ["Q10", "Q20"], "topic:search": ["Q30"]})
        text = self.fleet("lc", "--by", "topic", "--width", "100").stdout
        self.assertIn("billing", text)
        self.assertIn("search", text)


del TQ  # keep unittest from collecting the borrowed class


if __name__ == "__main__":
    unittest.main()

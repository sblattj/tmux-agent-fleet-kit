#!/usr/bin/env python3
"""`fleet decisions chat`: the DECIDE desk's chat as cards a UI renders (text, table, chart, live call card), issue #956.

Every case builds its own mktemp state dir and Claude projects root with a synthetic DECIDE transcript and
decisions.jsonl; nothing reads the live fleet. Run: python3 -m unittest test/test_decide_chat_cards.py -v
"""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "lib"))
DECISIONS = os.path.join(ROOT, "lib", "fleet_decisions.py")

SID = "00000000-0000-4000-8000-000000000956"

TABLE_TEXT = ("Cache options measured:\n\n| size | run time | note |\n|:---|---:|---|\n| 256 MB | 4m 10s | a \\| b |\n"
              "| 1 GB | 3m 55s | high |\n\nPick one below.")
FENCED_PIPES = "Not a table:\n```\n| x | y |\n|---|---|\n```\nend"
CHART_TEXT = ("Burn so far:\n```fleet-chart\n{\"title\": \"tokens per lane\", \"unit\": \"tokens\", \"bars\": "
              "[{\"label\": \"lane-a\", \"value\": 41000}, {\"label\": \"lane-b\", \"value\": 9000}]}\n```\nThat is all.")
MONEY_CHART = "```fleet-chart\n{\"title\": \"spend\", \"unit\": \"$\", \"bars\": [{\"label\": \"x\", \"value\": 3}]}\n```"


def rec(kind, uuid, at, content, **extra):
    r = {"type": kind, "uuid": uuid, "timestamp": at, "sessionId": SID, "isSidechain": False,
         "message": {"role": kind, "content": content}}
    r.update(extra)
    return r


def call_row(cid, at, status="open", answer=None, answered_at=None, question="Ship the docs page now?"):
    return {"id": cid, "at": at, "from": "lane-docs", "question": question,
            "options": ["yes, today (rec)", "wait for review"], "status": status, "answer": answer,
            "answeredAt": answered_at}


class ChatCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="decide-chat-")
        self.state = os.path.join(self.tmp, "state")
        self.projects = os.path.join(self.tmp, "projects")
        os.makedirs(self.state)
        os.makedirs(os.path.join(self.projects, "-proj"))
        self.transcript = os.path.join(self.projects, "-proj", SID + ".jsonl")
        with open(os.path.join(self.state, "roster.json"), "w") as f:
            json.dump({"DECIDE": {"name": "DECIDE", "role": "decide", "status": "live", "session_id": SID,
                                  "at": "2026-12-01T00:00:00Z"}}, f)
        self.write_calls([])
        self.write_records([])

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def write_records(self, records, mode="w"):
        with open(self.transcript, mode) as f:
            for r in records:
                f.write(json.dumps(r) + "\n")

    def write_calls(self, rows):
        with open(os.path.join(self.state, "decisions.jsonl"), "w") as f:
            for r in rows:
                f.write(json.dumps(r) + "\n")

    def ctx(self):
        import fleet_ui_api
        return fleet_ui_api.Ctx(state_dir=self.state, projects=self.projects)

    def page(self, after=None, limit=200, now="2026-12-01T12:00:00Z"):
        import fleet_decide_chat
        return fleet_decide_chat.chat(self.ctx(), after=after, limit=limit, now=now)

    def cli(self, *args):
        env = {k: v for k, v in os.environ.items() if not k.startswith(("FLEET_", "TMUX"))}
        env.update({"FLEET_STATE": self.state, "FLEET_UI_CLAUDE_PROJECTS": self.projects, "HOME": self.tmp,
                    "PATH": "/usr/bin:/bin"})
        return subprocess.run([sys.executable, DECISIONS, "chat"] + list(args), capture_output=True, text=True,
                              env=env, timeout=60)


class TestCards(ChatCase):
    def test_text_cards_for_both_sides_and_no_tools_or_thinking(self):
        self.write_records([
            rec("user", "u1", "2026-12-01T10:00:00Z", "what is open?"),
            rec("assistant", "a1", "2026-12-01T10:00:05Z", [
                {"type": "thinking", "thinking": "hmm"},
                {"type": "tool_use", "id": "t1", "name": "Bash", "input": {"command": "ls"}},
                {"type": "text", "text": "Two calls are open."}]),
            rec("user", "u2", "2026-12-01T10:00:06Z", [{"type": "tool_result", "tool_use_id": "t1", "content": "x"}]),
        ])
        body = self.page()
        self.assertEqual(body["decide"], "DECIDE")
        self.assertEqual(body["sessionId"], SID)
        self.assertEqual(body["source"], "claude")
        self.assertEqual([(c["type"], c.get("role"), c.get("text")) for c in body["cards"]],
                         [("text", "user", "what is open?"), ("text", "assistant", "Two calls are open.")])
        self.assertEqual(len({c["id"] for c in body["cards"]}), 2)

    def test_notices_are_never_human_bubbles(self):
        self.write_records([
            rec("user", "n1", "2026-12-01T10:00:00Z", "[fleet] message from lane-a: run peer_inbox to read it"),
            rec("user", "n2", "2026-12-01T10:00:01Z", "Another Claude session sent a message:\n<cross-session-message"
                                                      " from=\"x\">hi</cross-session-message>"),
            rec("user", "n3", "2026-12-01T10:00:02Z", "\n\n<pasted_content id=\"p1\">\nlong paste\n</pasted_content>"),
            rec("user", "n4", "2026-12-01T10:00:03Z", "<system-reminder>\nx\n</system-reminder>"),
            rec("user", "n5", "2026-12-01T10:00:04Z", "<task-notification>\nx\n</task-notification>"),
            rec("user", "n6", "2026-12-01T10:00:05Z", "meta words", isMeta=True),
            rec("user", "h1", "2026-12-01T10:00:06Z", "1a"),
        ])
        self.assertEqual([(c["role"], c["text"]) for c in self.page()["cards"]], [("user", "1a")])

    def test_table_splits_the_text_around_it_with_stable_ids(self):
        self.write_records([rec("assistant", "a1", "2026-12-01T10:00:00Z", [{"type": "text", "text": TABLE_TEXT}])])
        first = self.page()["cards"]
        self.assertEqual([c["type"] for c in first], ["text", "table", "text"])
        self.assertEqual(first[0]["text"], "Cache options measured:")
        table = first[1]
        self.assertEqual(table["columns"], ["size", "run time", "note"])
        self.assertEqual(table["align"], ["left", "right", None])
        self.assertEqual(table["rows"], [["256 MB", "4m 10s", "a | b"], ["1 GB", "3m 55s", "high"]])
        self.assertEqual(first[2]["text"], "Pick one below.")
        self.assertEqual([c["id"] for c in first], [c["id"] for c in self.page()["cards"]])
        self.assertEqual(len({c["id"] for c in first}), 3)

    def test_pipes_inside_a_code_fence_are_not_a_table(self):
        self.write_records([rec("assistant", "a1", "2026-12-01T10:00:00Z", [{"type": "text", "text": FENCED_PIPES}])])
        cards = self.page()["cards"]
        self.assertEqual([c["type"] for c in cards], ["text"])
        self.assertIn("| x | y |", cards[0]["text"])

    def test_chart_fence_becomes_a_bar_chart_card(self):
        self.write_records([rec("assistant", "a1", "2026-12-01T10:00:00Z", [{"type": "text", "text": CHART_TEXT}])])
        cards = self.page()["cards"]
        self.assertEqual([c["type"] for c in cards], ["text", "chart", "text"])
        chart = cards[1]
        self.assertEqual(chart["kind"], "bar")
        self.assertEqual(chart["title"], "tokens per lane")
        self.assertEqual(chart["unit"], "tokens")
        self.assertEqual(chart["bars"], [{"label": "lane-a", "value": 41000}, {"label": "lane-b", "value": 9000}])

    def test_a_money_chart_or_bad_json_stays_text(self):
        bad = "```fleet-chart\n{not json\n```"
        self.write_records([rec("assistant", "a1", "2026-12-01T10:00:00Z", [{"type": "text", "text": MONEY_CHART}]),
                            rec("assistant", "a2", "2026-12-01T10:00:01Z", [{"type": "text", "text": bad}])])
        cards = self.page()["cards"]
        self.assertEqual([c["type"] for c in cards], ["text", "text"])
        self.assertIn("fleet-chart", cards[0]["text"])

    def test_call_card_sits_at_its_open_time_with_live_pick_commands(self):
        self.write_records([rec("user", "u1", "2026-12-01T10:00:00Z", "hi"),
                            rec("assistant", "a1", "2026-12-01T10:10:00Z", [{"type": "text", "text": "later"}])])
        self.write_calls([call_row("Q901", "2026-12-01T10:05:00Z")])
        cards = self.page()["cards"]
        self.assertEqual([c["type"] for c in cards], ["text", "call", "text"])
        call = cards[1]
        self.assertEqual(call["id"], "Q901")
        self.assertEqual(call["call"], "Q901")
        self.assertEqual(call["from"], "lane-docs")
        self.assertEqual(call["question"], "Ship the docs page now?")
        self.assertEqual(call["status"], "open")
        self.assertTrue(call["live"])
        self.assertEqual([(o["letter"], o["text"], o["rec"], o["pick"], o["typed"]) for o in call["options"]],
                         [("a", "yes, today", True, "fleet decisions pick Q901 a", "901a"),
                          ("b", "wait for review", False, "fleet decisions pick Q901 b", "901b")])

    def test_answered_call_is_not_live_and_carries_its_answer(self):
        self.write_records([rec("user", "u1", "2026-12-01T10:00:00Z", "hi")])
        self.write_calls([call_row("Q902", "2026-12-01T10:05:00Z", "answered", "a", "2026-12-01T10:06:00Z")])
        call = [c for c in self.page()["cards"] if c["type"] == "call"][0]
        self.assertEqual((call["status"], call["live"], call["answer"], call["answeredAt"]),
                         ("answered", False, "a", "2026-12-01T10:06:00Z"))

    def test_calls_before_the_window_are_left_out(self):
        self.write_records([rec("user", "u1", "2026-12-01T10:00:00Z", "hi")])
        self.write_calls([call_row("Q800", "2026-11-01T10:00:00Z", "answered", "a", "2026-11-01T11:00:00Z")])
        self.assertEqual([c["type"] for c in self.page()["cards"]], ["text"])

    def test_after_cursor_reads_only_new_lines_and_patches_changed_calls(self):
        self.write_records([rec("user", "u1", "2026-12-01T10:00:00Z", "hi")])
        self.write_calls([call_row("Q901", "2026-12-01T10:05:00Z")])
        first = self.page(now="2026-12-01T10:30:00Z")
        self.assertEqual([c["type"] for c in first["cards"]], ["text", "call"])
        self.write_records([rec("assistant", "a1", "2026-12-01T10:40:00Z", [{"type": "text", "text": "recorded"}])],
                           mode="a")
        self.write_calls([call_row("Q901", "2026-12-01T10:05:00Z", "answered", "a", "2026-12-01T10:39:00Z"),
                          call_row("Q903", "2026-12-01T10:35:00Z", question="New one?")])
        nxt = self.page(after=first["cursor"], now="2026-12-01T10:45:00Z")
        self.assertFalse(nxt["reset"])
        self.assertEqual([(c["type"], c["id"]) for c in nxt["cards"]],
                         [("call", "Q903"), ("text", nxt["cards"][1]["id"])])
        self.assertEqual(nxt["cards"][1]["text"], "recorded")
        self.assertEqual([(p["id"], p["status"], p["live"]) for p in nxt["patches"]], [("Q901", "answered", False)])
        again = self.page(after=nxt["cursor"], now="2026-12-01T10:50:00Z")
        self.assertEqual((again["cards"], again["patches"]), ([], []))

    def test_a_call_written_late_with_an_earlier_stamp_still_arrives(self):
        self.write_records([rec("user", "u1", "2026-12-01T10:00:00Z", "hi")])
        first = self.page(now="2026-12-01T10:30:00Z")
        self.write_calls([call_row("Q904", "2026-12-01T10:29:50Z")])
        nxt = self.page(after=first["cursor"], now="2026-12-01T10:30:05Z")
        self.assertEqual([c["id"] for c in nxt["cards"]], ["Q904"])

    def test_follow_does_not_repeat_an_unchanged_call(self):
        self.write_records([rec("user", "u1", "2026-12-01T10:00:00Z", "hi")])
        self.write_calls([call_row("Q905", "2026-01-01T00:00:00Z")])
        import fleet_decide_chat
        first = fleet_decide_chat.chat(self.ctx())
        self.write_calls([call_row("Q905", fleet_decide_chat._now_iso())])
        p = self.cli("--follow", "--polls", "3", "--interval", "0.2", "--after", first["cursor"])
        self.assertEqual(p.returncode, 0, p.stderr)
        ids = [json.loads(ln).get("id") for ln in p.stdout.splitlines()]
        self.assertEqual(ids.count("Q905"), 1)

    def test_a_foreign_cursor_resets(self):
        self.write_records([rec("user", "u1", "2026-12-01T10:00:00Z", "hi")])
        body = self.page(after="other-session:12:2026-12-01T10:00:00Z")
        self.assertTrue(body["reset"])
        self.assertEqual([c["text"] for c in body["cards"]], ["hi"])

    def test_limit_keeps_the_newest_cards(self):
        self.write_records([rec("user", "u%d" % i, "2026-12-01T10:00:%02dZ" % i, "m%d" % i) for i in range(5)])
        self.assertEqual([c["text"] for c in self.page(limit=2)["cards"]], ["m3", "m4"])

    def test_no_transcript_is_an_empty_stream(self):
        os.unlink(self.transcript)
        body = self.page()
        self.assertEqual((body["source"], body["cards"], body["patches"]), (None, [], []))


class TestCli(ChatCase):
    def test_json_document(self):
        self.write_records([rec("assistant", "a1", "2026-12-01T10:00:00Z", [{"type": "text", "text": TABLE_TEXT}])])
        p = self.cli("--json")
        self.assertEqual(p.returncode, 0, p.stderr)
        body = json.loads(p.stdout)
        self.assertEqual([c["type"] for c in body["cards"]], ["text", "table", "text"])
        self.assertTrue(body["cursor"].startswith(SID + ":"))

    def test_follow_streams_ndjson_cards_then_a_cursor_line(self):
        self.write_records([rec("user", "u1", "2026-12-01T10:00:00Z", "hi")])
        p = self.cli("--follow", "--polls", "1")
        self.assertEqual(p.returncode, 0, p.stderr)
        lines = [json.loads(ln) for ln in p.stdout.splitlines()]
        self.assertEqual([ln["type"] for ln in lines], ["text", "cursor"])
        self.assertTrue(lines[-1]["cursor"].startswith(SID + ":"))

    def test_plain_lines(self):
        self.write_records([rec("user", "u1", "2026-12-01T10:00:00Z", "hi"),
                            rec("assistant", "a1", "2026-12-01T10:00:01Z", [{"type": "text", "text": CHART_TEXT}])])
        p = self.cli()
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertIn("you: hi", p.stdout)
        self.assertIn("chart tokens per lane (tokens): lane-a 41000, lane-b 9000", p.stdout)

    def test_help_and_unknown_flag(self):
        p = self.cli("-h")
        self.assertEqual(p.returncode, 0)
        self.assertIn("fleet decisions chat", p.stdout)
        p = self.cli("--bogus")
        self.assertNotEqual(p.returncode, 0)


if __name__ == "__main__":
    unittest.main()

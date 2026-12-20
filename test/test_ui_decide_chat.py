#!/usr/bin/env python3
"""GET /api/v1/decide/chat (docs/ui/api-v1.md "DECIDE chat", refs #988 #989) on the fixture, with a made-up DECIDE chat.
Run: python3 -m unittest test/test_ui_decide_chat.py -v"""
import json
import os
import subprocess
import sys
import time
import unittest
import urllib.parse
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from ui_harness import LIB, UiCase, example  # noqa: E402
from ui_shape import NULLABLE, assert_shape  # noqa: E402

import fleet_ui_api  # noqa: E402
import fleet_ui_decide_chat as route  # noqa: E402
import fleet_ui_lanes  # noqa: E402

SID = "00000000-0000-4000-8000-000000000988"
BUSY = "  esc to interrupt"
ANSWER = ("Cache options:\n\n| size | run time |\n|---|---:|\n| 256 MB | 4m 10s |\n\n"
          "```fleet-chart\n{\"title\": \"tokens per lane\", \"unit\": \"tokens\", \"bars\": "
          "[{\"label\": \"demo-api\", \"value\": 41000}]}\n```")


def rec(kind, uuid, at, text):
    content = text if kind == "user" else [{"type": "text", "text": text}]
    return {"type": kind, "uuid": uuid, "timestamp": at, "sessionId": SID, "isSidechain": False,
            "message": {"role": kind, "content": content}}


class TestRoute(UiCase):
    def setUp(self):
        super().setUp()
        route._working.clear()
        with open(os.path.join(self.state, "roster.json"), encoding="utf-8") as f:
            roster = json.load(f)
        roster["DECIDE"]["session_id"] = SID
        with open(os.path.join(self.state, "roster.json"), "w", encoding="utf-8") as f:
            json.dump(roster, f)
        self.pane = roster["DECIDE"]["pane"]
        os.makedirs(os.path.join(self.projects, "-demo"), exist_ok=True)
        self.transcript = os.path.join(self.projects, "-demo", SID + ".jsonl")
        self.say(rec("user", "u1", "2026-11-30T19:00:00Z", "what is open?"),
                 rec("assistant", "a1", "2026-11-30T19:00:05Z", ANSWER),
                 rec("user", "u2", "2026-11-30T19:30:00Z", "900a"))

    def say(self, *records):
        with open(self.transcript, "a", encoding="utf-8") as f:
            f.write("".join(json.dumps(r) + "\n" for r in records))

    def get(self, path="/decide/chat", **query):
        return fleet_ui_api.dispatch("GET", path, query, None, self.ctx())

    def test_the_cards_are_the_ones_the_verb_prints(self):
        status, body, _ = self.get()
        self.assertEqual(status, 200)
        p = subprocess.run([sys.executable, os.path.join(LIB, "fleet_decisions.py"), "chat", "--json"], env=self.env,
                           stdout=subprocess.PIPE, stderr=subprocess.PIPE, universal_newlines=True, timeout=60)
        self.assertEqual(p.returncode, 0, p.stderr)
        verb = json.loads(p.stdout)
        self.assertLessEqual({"text", "table", "chart", "call"}, {c["type"] for c in body["cards"]})
        for c in body["cards"] + verb["cards"]:
            c.pop("ageText", None)  # moves with the clock
        for key in ("decide", "sessionId", "source", "older", "reset", "cards", "patches"):
            self.assertEqual(body[key], verb[key], key)

    def test_matches_the_contract_example(self):
        body, want = self.get()[1], example("decide-chat")
        for c in want["cards"]:
            c.pop("allow", None)  # optional: GET /calls has it
        self.assertEqual({c["type"] for c in want["cards"]}, {"text", "table", "chart", "call"})
        self.assertEqual(set(body), set(want))
        assert_shape(self, body, want, NULLABLE["decide-chat"])

    def test_open_calls_carry_a_version_and_are_live(self):
        calls = {c["id"]: c for c in self.get()[1]["cards"] if c["type"] == "call"}
        self.assertEqual([(i, c["live"], bool(c["version"])) for i, c in sorted(calls.items())],
                         [("Q901", True, True)] + ([("Q902", True, True)] if "Q902" in calls else []))

    def test_nothing_new_is_a_304_and_new_words_are_not(self):
        with self.hub() as h:
            _, first, _ = h.get("/api/v1/decide/chat")
            url = "/api/v1/decide/chat?after=" + urllib.parse.quote(first["cursor"])
            code, idle, headers = h.get(url)
            self.assertEqual((code, idle["cards"], idle["cursor"]), (200, [], first["cursor"]))
            tag = {"If-None-Match": headers["ETag"]}
            self.assertEqual(h.get(url, headers=tag)[0], 304)
            self.say(rec("assistant", "a9", "2026-11-30T20:00:00Z", "Recorded."))
            code, body, _ = h.get(url, headers=tag)
            self.assertEqual((code, [c["text"] for c in body["cards"]]), (200, ["Recorded."]))
            self.assertEqual(h.get("/api/v1/decide/chat", token=False)[0], 403)

    def test_a_call_sent_twice_keeps_its_id_so_a_client_can_merge(self):
        _, first, _ = self.get()
        now = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        with open(os.path.join(self.state, "decisions.jsonl"), "a", encoding="utf-8") as f:
            f.write(json.dumps({"id": "Q950", "at": now, "from": "demo-api", "question": "Keep the cache?",
                                "options": ["keep (rec)", "drop"], "status": "open"}) + "\n")
        _, one, _ = self.get(after=first["cursor"])
        _, two, _ = self.get(after=one["cursor"])
        self.assertEqual([c["id"] for c in one["cards"]], ["Q950"])
        self.assertIn([c["id"] for c in two["cards"]], (["Q950"], []))

    def test_no_transcript_is_an_empty_chat(self):
        os.remove(self.transcript)
        status, body, _ = self.get()
        self.assertEqual((status, body["source"], body["cards"], body["older"]), (200, None, [], None))

    def test_before_pages_back(self):
        _, body, _ = self.get(limit="1")
        self.assertIsNotNone(body["older"])
        ids = [c["id"] for c in body["cards"]]
        while body["older"]:
            _, body, _ = self.get(limit="1", before=body["older"])
            ids = [c["id"] for c in body["cards"]] + ids
        self.assertEqual(ids, [c["id"] for c in self.get()[1]["cards"]])

    def test_working_follows_the_pane_and_is_null_without_one(self):
        self.assertIs(self.get()[1]["working"], False)
        panes = self.panes()
        panes[self.pane]["lines"].append(BUSY)
        with open(self.panes_file, "w", encoding="utf-8") as f:
            json.dump(panes, f)
        self.assertIs(self.get()[1]["working"], False)  # the last reading still stands
        with mock.patch.object(route, "WORKING_TTL", 0):
            self.assertIs(self.get()[1]["working"], True)
            del panes[self.pane]
            with open(self.panes_file, "w", encoding="utf-8") as f:
                json.dump(panes, f)
            self.assertIsNone(self.get()[1]["working"])

    def test_working_reads_the_spinner_not_words_in_the_chat(self):
        # every screen shape is in test_pane_turn.py; here, that the route uses that check
        for text, want in (("✻ Thinking… (12s · ↓ 1.2k tokens)\n\n❯ ", True), ("✻ Baked for 7m 12s\n\n❯ ", False),
                           ('⏺ The footer said "esc to interrupt".\n\n\n❯ ', False)):
            route._working.clear()
            with mock.patch.object(fleet_ui_lanes, "_tmux", return_value=text):
                self.assertIs(self.get()[1]["working"], want, text)

    def test_many_clients_read_the_pane_once(self):
        with mock.patch.object(fleet_ui_lanes, "_tmux", return_value=BUSY) as tmux:
            for _ in range(5):
                self.assertIs(self.get()[1]["working"], True)
        self.assertEqual(tmux.call_count, 1)

    def test_a_poll_on_a_large_transcript_reads_only_the_new_bytes(self):
        filler = json.dumps(rec("user", "t", "2026-11-30T19:31:00Z", "[fleet] " + "x" * 200000)) + "\n"
        with open(self.transcript, "a", encoding="utf-8") as f:
            for _ in range(100):  # 20 MB
                f.write(filler)
        self.say(rec("assistant", "a2", "2026-11-30T19:40:00Z", "ready"))
        _, first, _ = self.get(limit="1")
        real, read = open, []

        def spy(path, *a, **kw):
            f = real(path, *a, **kw)
            if path == self.transcript:
                inner = f.read
                f = mock.MagicMock(wraps=f)
                f.__enter__.return_value = f
                f.__exit__.side_effect = lambda *a: f.close()
                f.read.side_effect = lambda n=-1: read.append(inner(n)) or read[-1]
            return f
        self.say(rec("assistant", "a3", "2026-11-30T19:41:00Z", "one more"))
        with mock.patch("builtins.open", spy):
            _, body, _ = self.get(after=first["cursor"])
        self.assertEqual([c["text"] for c in body["cards"]], ["one more"])
        self.assertTrue(read)
        self.assertLess(sum(map(len, read)), 1000)

    def test_the_feature_is_listed(self):
        self.assertIn("decide-chat", fleet_ui_api.features())


if __name__ == "__main__":
    unittest.main()

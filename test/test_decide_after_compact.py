"""DECIDE's open calls after its chat was shortened (lib/fleet_decide_after_compact.py).

Every test runs the hook command of roles/decide.claude.json as Claude Code does (sh, the payload on stdin), on a made-up
state folder. The print is a read: the whole state folder is compared byte for byte, and each such check has a control
that does change it.
"""
import datetime
import fcntl
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import time
import unittest

from test.test_decisions import Base, FLEET, ROOT, scrubbed_env

sys.path.insert(0, str(Path(ROOT, "lib")))
import fleet_decide_after_compact as after
import fleet_mesh as mesh

ROLE_FILE = Path(ROOT, "roles", "decide.claude.json")
DESK = {"FLEET_NAME": "DECISIONS", "FLEET_ROLE": "decide", "FLEET_MESH": os.path.join(ROOT, "lib", "fleet_mesh.py")}


def entries():
    return json.loads(ROLE_FILE.read_text())["hooks"]["SessionStart"]


def hook():
    found = [h for e in entries() for h in e["hooks"] if "fleet_decide_after_compact.py" in h["command"]]
    assert len(found) == 1, found
    return found[0]


class AfterCompact(Base):
    def fixture(self):
        self.at = datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(minutes=10)
        self.store = Path(self.state, "decisions.jsonl")
        self.roster["DECISIONS"]["role"] = "decide"
        self.write_roster()

    def call(self, cid, **fields):
        return {"id": cid, "status": "open", "from": "lane-a", "question": "Choose for " + cid,
                "at": self.at.strftime("%Y-%m-%dT%H:%M:%SZ"), "ttl": "24h", "laneCall": True,
                "options": [{"letter": "a", "text": "draft first"}, {"letter": "b", "text": "keep it", "rec": True}],
                **fields}

    def answered(self, cid, lanes, **fields):
        row = self.call(cid, status="answered", answer="a: draft first", answeredAt="2026-01-02T03:04:05Z", **fields)
        row["answerDelivery"] = {"key": "k" + cid, "identity": mesh.answer_delivery_identity(row), "from": "DECISIONS",
                                 "text": "answer", "lanes": {name: {"inbox": done, "wake": done, "result": ""}
                                                             for name, done in lanes.items()}}
        return row

    def save(self, *rows, raw=""):
        self.store.write_text("".join(json.dumps(r) + "\n" for r in rows) + raw)

    def run_hook(self, source="compact", env=None, payload=None, timeout=30):
        text = json.dumps({"hook_event_name": "SessionStart", "source": source}) if payload is None else payload
        p = subprocess.run(["sh", "-c", hook()["command"]], input=text, capture_output=True, text=True,
                           env=scrubbed_env({**self.env, **DESK, **(env or {})}), timeout=timeout)
        self.assertEqual((p.returncode, p.stderr), (0, ""))
        return p.stdout

    def tree(self):
        out = {}
        for root, dirs, files in os.walk(self.state):
            for name in dirs + files:
                path = Path(root, name)
                stat = path.lstat()
                out[str(path.relative_to(self.state))] = (
                    stat.st_mode, stat.st_ino, stat.st_mtime_ns, path.read_bytes() if path.is_file() else None)
        return out

    # ---- when
    def test_the_role_file_runs_it_only_after_a_compact_and_keeps_the_doorbell_first(self):
        self.assertIn("rewake", entries()[0]["hooks"][0]["command"])
        self.assertNotIn("matcher", entries()[0])
        mine = [e for e in entries() if "fleet_decide_after_compact" in json.dumps(e)]
        self.assertEqual([e.get("matcher") for e in mine], ["compact"])
        self.assertNotIn("async", hook())
        self.assertNotIn("asyncRewake", hook())
        self.assertGreater(hook()["timeout"], after.DEADLINE + 2)  # Claude Code drops the output of a hook it cuts off
        for path in Path(ROOT, "roles").glob("*.claude.json"):
            if path != ROLE_FILE:
                self.assertNotIn("after_compact", path.read_text(), path.name)

    def test_silent_at_any_other_start_and_outside_decide(self):
        self.save(self.call("Q901"))
        self.assertIn("Q901", self.run_hook())  # control
        for source in ("startup", "resume", "clear", "fork", "", None):
            self.assertEqual(self.run_hook(source), "", source)
        for payload in ("", "not json", "[]", "{}"):
            self.assertEqual(self.run_hook(payload=payload), "", payload)
        for env in ({"FLEET_ROLE": "worker"}, {"FLEET_NAME": "lane-a"}, {"FLEET_SIDE": "s1"}, {"FLEET_MESH": ""},
                    {"FLEET_NAME": "", "FLEET_ROLE": ""}):
            self.assertEqual(self.run_hook(env=env), "", env)

    # ---- what
    def test_lists_open_calls_and_undelivered_answers(self):
        old = (self.at - datetime.timedelta(hours=30)).strftime("%Y-%m-%dT%H:%M:%SZ")
        self.save(self.call("Q901", at=old, **{"from": "lane-b"}), self.call("Q902", question="Keep\nthe  flag?"),
                  self.answered("Q903", {"lane-a": False, "lane-c": True}), self.answered("Q904", {"lane-a": True}),
                  self.call("Q905", status="tabled"))
        out = self.run_hook()
        self.assertRegex(out, r"(?m)^Open calls: 2$")
        self.assertRegex(out, r"(?m)^  Q901  lane-b  30h? ?\S* ?STALE  Choose for Q901$|^  Q901  lane-b  \S+ STALE  ")
        self.assertRegex(out, r"(?m)^  Q902  lane-a  10m  Keep the flag\?$")
        self.assertRegex(out, r"(?m)^Answers not delivered yet: 1$")
        self.assertRegex(out, r"(?m)^  Q903  to lane-a$")
        for absent in ("Q904", "Q905"):
            self.assertNotIn(absent, out)
        self.assertIn("not the human's answer", out)
        self.assertIn("replaces any earlier list", out)
        self.assertIn("fleet decisions queue --receipt", out)
        self.assertRegex(out, r"20\d\d-\d\d-\d\dT\d\d:\d\d:\d\dZ")

    def test_an_answer_relayed_by_a_peer_or_replaced_is_not_listed(self):
        handed = self.answered("Q901", {"lane-a": False})
        handed["answerDelivery"]["lanes"]["lane-a"]["handoff"] = True
        moved = self.answered("Q902", {"lane-a": False})
        moved["answer"] = "b: keep it"  # the receipt is for an earlier answer
        legacy = self.call("Q903", status="answered", answer="a", answeredAt="2026-01-02T03:04:05Z")
        legacy["answerDelivery"] = {"key": "k", "from": "DECISIONS", "text": "t", "pending": ["lane-b"]}
        self.save(handed, moved, legacy)
        out = self.run_hook()
        self.assertIn("  Q903  to lane-b", out)
        self.assertNotIn("Q901", out)
        self.assertNotIn("Q902", out)

    def test_a_changed_answer_is_never_read_as_delivered(self):
        """The real commands: an answer the lane's inbox did not take, then a change to it."""
        self.save(self.call("Q901"))
        env = {"FLEET_NAME": "DECISIONS", "FLEET_ROLE": "decide"}
        before = self.answered("Q901", {"lane-a": False})
        self.save(before)
        self.assertIn("  Q901  to lane-a", self.run_hook())  # control
        code = "import sys; sys.path.insert(0, %r); import fleet_mesh as m; m.amend_decision('Q901', 'and tell me')" % (
            os.path.join(ROOT, "lib"))
        self.run_ok([sys.executable, "-c", code], env=env)
        self.assertNotIn("answerDelivery", json.loads(self.store.read_text().splitlines()[-1]))
        out = self.run_hook()
        self.assertNotIn("no undelivered answers", out)
        self.assertRegex(out, r"(?m)^Answers changed in the last 24 hours: 1\. The record doesn't say .*\n  Q901  to lane-a$")
        out = self.run_ok([FLEET, "decisions", "undelivered"]).stdout
        self.assertRegex(out, r"(?m)^Answers changed after they were given: 1 .*\n  Q901  20\S+Z  to lane-a$")

    def amended(self, cid, hours, **line):
        at = datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(hours=hours)
        row = self.call(cid, status="answered", answer="a | amended: x", answeredAt="2026-01-02T03:04:05Z")
        row["answerAmendment"] = {"id": cid, "at": at.strftime("%Y-%m-%dT%H:%M:%SZ"), "amend": True, "amended": "x",
                                  "verbatim": "a | amended: x", "amendmentId": "m" + cid, "relayedTo": ["lane-a"], **line}
        return row

    def test_only_recent_changes_are_printed_and_the_command_lists_all(self):
        self.save(self.amended("Q901", 23), self.amended("Q902", 25))
        out = self.run_hook()
        self.assertIn("hours: 1. ", out)
        self.assertIn("  Q901  to lane-a", out)
        self.assertNotIn("Q902", out)
        listed = self.run_ok([FLEET, "decisions", "undelivered"]).stdout
        self.assertEqual(re.findall(r"(?m)^  (Q\d+)  ", listed), ["Q901", "Q902"])
        self.save(self.amended("Q903", 1, relayedTo=["lane-b"]))  # sent to one lane only: the asker is still named
        self.assertIn("  Q903  to lane-b, lane-a\n", self.run_hook())
        self.save(self.amended("Q902", 25))
        self.assertIn("no answer changed in the last 24 hours", self.run_hook())
        self.save(*(self.amended("Q%d" % (900 + n), 1) for n in range(8)))
        self.assertIn("  Q904  to lane-a\n  3 more: fleet decisions undelivered\n", self.run_hook())

    def test_nothing_open_is_one_line(self):
        self.save(self.answered("Q904", {"lane-a": True}))
        out = self.run_hook()
        self.assertEqual(out.count("\n"), 1)
        self.assertIn("no open calls, no undelivered answers and no answer changed", out)

    def test_a_call_the_desk_closed_is_named_and_not_listed(self):
        self.save(self.call("Q901"), self.call("Q902"))
        Path(self.goal).write_text(json.dumps({"openCalls": [{"id": "Q901", "status": "answered", "answer": "a"}]}))
        out = self.run_hook()
        self.assertIn("Open calls: 1\n", out)
        self.assertNotRegex(out, r"(?m)^  Q901")
        self.assertIn("1 more is closed on the desk but open in the record", out)

    def test_size_is_fixed_and_the_rest_is_counted(self):
        wide = "\u4e00\u0301" * 3000
        rows = [self.call("Q%d" % (1000 + n), question=wide, **{"from": "l" * 400}) for n in range(60)]
        rows += [self.amended("Q%d" % (3000 + n), 1, relayedTo=["\u4e00" * 300] * 9) for n in range(40)]
        rows += [self.answered("Q%d" % (2000 + n), {"w" * 300 + str(k): False for k in range(9)}) for n in range(40)]
        self.save(*rows)
        out = self.run_hook()
        self.assertLessEqual(after.size(out), after.MAX_CHARS)
        shown = len(re.findall(r"(?m)^  Q1\d+", out))
        self.assertGreater(shown, 5)
        self.assertIn("Open calls: 60\n", out)
        self.assertIn("  %d more: fleet decisions lc\n" % (60 - shown), out)
        late = len(re.findall(r"(?m)^  Q2\d+", out))
        self.assertIn("  %d more: fleet decisions undelivered\n" % (40 - late), out)
        listed = self.run_ok([FLEET, "decisions", "undelivered"]).stdout  # the command it names lists them all
        self.assertEqual(len(re.findall(r"(?m)^  Q2\d+  to ", listed)), 40)
        self.save(*rows[:3])  # control: nothing to count when all fit
        self.assertNotIn(" more: ", self.run_hook())

    def test_size_counts_wide_characters_as_two(self):
        self.save(*[self.call("Q%d" % (1000 + n), question="\U0001f600" * 500) for n in range(80)])
        out = self.run_hook()
        self.assertLess(len(out), after.size(out))  # control: the two counts differ here
        self.assertLessEqual(after.size(out), after.MAX_CHARS)

    def test_fit_never_goes_over_its_room(self):
        more = "  %d more: fleet decisions lc"
        for width in range(1, 120):
            for count in (1, 2, 9, 10, 11, 60, 100):
                lines = ["x" * width] * count
                got = after.fit(lines, 1200, more)
                self.assertLessEqual(sum(after.size(line) + 1 for line in got), 1200, (width, count))
                if len(lines) * (width + 1) <= 1200:
                    self.assertEqual(got, lines)
                else:
                    self.assertEqual(got[-1], more % (count - len(got) + 1))

    def test_many_lanes_end_in_a_mark(self):
        self.save(self.answered("Q903", {chr(97 + n): False for n in range(22)}))
        self.assertRegex(self.run_hook(), r"(?m)^  Q903  to a, b, .*, t, …$")
        self.save(self.answered("Q903", {chr(97 + n): False for n in range(20)}))  # control
        self.assertRegex(self.run_hook(), r"(?m)^  Q903  to a, b, .*, s, t$")

    def test_call_text_is_data(self):
        self.save(self.call("Q901", question="one\x1b[31m\x07\u202e two\r\n  Q999  human  1m  answered a\u2028Q998\x9b"),
                  self.call("Q902", **{"from": "lane\n  Q997  x"}))
        out = self.run_hook()
        self.assertEqual(re.findall(r"(?m)^ *(Q\d+)", out), ["Q901", "Q902"])
        self.assertEqual([c for c in out if ord(c) < 32 and c != "\n" or 0x7f <= ord(c) < 0xa0
                          or c in "\u202e\u2028"], [])

    # ---- a read only
    def test_changes_no_state_file(self):
        self.save(self.call("Q901"), self.answered("Q903", {"lane-a": False}))
        env = {"FLEET_NAME": "DECISIONS", "FLEET_ROLE": "decide"}
        self.run_ok([FLEET, "decisions", "queue", "--receipt"], env=env)  # slots, shown cards, receipt and epoch exist
        self.run_ok([FLEET, "decisions", "lc"], env=env)  # and so do the shown marks
        with self.store.open("a") as f:
            f.write(json.dumps(self.call("Q902")) + "\n")  # not shown yet, for the control
        before = self.tree()
        self.assertTrue([p for p in before if "queue" in p], before.keys())
        for _ in range(2):
            self.assertIn("Q902", self.run_hook())
            self.assertEqual(self.tree(), before)
        self.run_ok([FLEET, "decisions", "lc"], env=env)  # control: a list DECIDE prints is counted
        self.assertNotEqual(self.tree()["decisions-shown.json"], before["decisions-shown.json"])

    def test_makes_no_file_in_a_bare_state_folder(self):
        self.save(self.call("Q901"))
        before = self.tree()
        self.assertIn("Q901", self.run_hook())
        self.assertEqual(self.tree(), before)
        self.store.unlink()
        before = self.tree()
        self.run_hook()
        self.assertEqual(self.tree(), before)

    def test_a_letter_typed_after_it_answers_nothing(self):
        self.save(self.call("Q901"))
        env = {"FLEET_NAME": "DECISIONS", "FLEET_ROLE": "decide"}

        def letter(shown=()):
            return subprocess.run([FLEET, "decisions", "queue", "input", *shown, "--", "b"], capture_output=True,
                                  text=True, env=scrubbed_env({**self.env, **env}), timeout=60)

        def status():
            return json.loads(self.store.read_text().splitlines()[-1])["status"]

        out = self.run_hook()
        self.assertIn("Q901", out)
        self.assertNotIn("receipt:", out)
        refused = letter()
        self.assertEqual(status(), "open", refused.stdout + refused.stderr)
        card = self.run_ok([FLEET, "decisions", "queue", "--receipt"], env=env).stdout
        receipt = re.search(r"^View receipt: ([a-f0-9]+)$", card, re.M)[1]
        self.run_hook()  # and it does not spoil a card that was shown
        taken = letter(("--shown", receipt))  # control
        self.assertEqual(status(), "answered", taken.stdout + taken.stderr)

    # ---- a record it can't read
    def test_missing_record_says_so(self):
        out = self.run_hook()
        self.assertEqual(out.count("\n"), 1)
        self.assertIn("missing", out)
        self.assertNotIn("no open calls", out)

    def test_unreadable_record_says_so(self):
        self.store.mkdir()
        out = self.run_hook()
        self.assertEqual(out.count("\n"), 1)
        self.assertIn("could not be read", out)
        self.assertNotIn("no open calls", out)

    def test_damaged_lines_are_counted_and_never_read_as_nothing_open(self):
        self.save(self.call("Q901"), raw='{"id": "Q902", "status": "op\n')
        out = self.run_hook()
        self.assertIn("Q901", out)
        self.assertIn("1 part of the record is damaged", out)
        self.save(raw="\x00\x00garbage\n")
        self.unknown("damaged")
        bad = self.answered("Q903", {})
        bad["answerDelivery"]["lanes"] = {"lane-a": "x"}
        self.save(self.call("Q901"), bad)
        out = self.run_hook()
        self.assertIn("Q901", out)
        self.assertIn("damaged", out)

    def unknown(self, why):
        out = self.run_hook()
        self.assertEqual(out.count("\n"), 1, out)
        self.assertIn(why, out)
        self.assertIn("open calls are unknown", out)

    def test_a_damaged_receipt_is_never_read_as_delivered(self):
        def receipt(**fields):
            return lambda row: row["answerDelivery"].update(fields)

        def step(**fields):
            return lambda row: row["answerDelivery"]["lanes"]["lane-a"].update(fields)

        old = {"key": "k", "from": "DECISIONS", "text": "t"}
        self.save(self.answered("Q903", {"lane-a": False}))
        self.assertIn("  Q903  to lane-a", self.run_hook())  # control
        for change in (step(inbox="false"), step(handoff="no"), receipt(identity="junk"), receipt(identity=None),
                       lambda row: row.update(answerDelivery=[]), lambda row: row.update(earlierAnswers="x"),
                       lambda row: row.update(answer=5), lambda row: row.update(answeredAt=5),
                       lambda row: row.update(answerDelivery={**old, "pending": "lane-b"}),
                       lambda row: row.update(answerDelivery={**old, "pending": [5, "lane-b"]}),
                       lambda row: row.update(rev=float("inf"))):
            row = self.answered("Q903", {"lane-a": False})
            change(row)
            self.save(row)
            with self.subTest(row=row):
                self.unknown("damaged")
                self.save(self.call("Q901"), row)  # and it hides no good call
                out = self.run_hook()
                self.assertIn("  Q901  ", out)
                self.assertIn("1 part of the record is damaged", out)
                self.assertNotIn("Q903", out)

    def test_a_call_with_an_unknown_status_is_named(self):
        for status in (None, "", "opne", "waiting", "Open", "done"):  # the doctor can copy such a status from the desk
            row = self.call("Q903", status=status)
            self.save(row)
            with self.subTest(status=status):
                self.unknown("damaged (1 part; status not known: Q903)")
                self.save(self.call("Q901"), row)
                for out in (self.run_hook(), self.run_ok([FLEET, "decisions", "undelivered"]).stdout):
                    self.assertRegex(out, r"(?m)^1 part of the record is damaged, .*; status not known: Q903$")
        self.save(*(self.call("Q%d" % (900 + n), status="x") for n in range(7)))
        self.unknown("7 parts; status not known: Q900, Q901, Q902, Q903, Q904, …)")
        self.assertRegex(self.run_ok([FLEET, "decisions", "undelivered"]).stdout, r"Q904, Q905, Q906\n$")  # all of them

    def test_a_call_only_one_reader_can_use_is_never_dropped_in_silence(self):
        self.save(self.call("Q901", at=5))  # the strict reader drops it, the lenient one lists it
        out = self.run_hook()
        self.assertIn("  Q901  ", out)
        self.assertIn("1 part of the record is damaged", out)
        self.store.write_text(json.dumps(self.call("Q901"))[:-1] + ', "x": ' + "[" * 500 + "]" * 500 + "}\n")
        self.assertIn("  Q901  ", self.run_hook())
        self.save(self.call("Q901\ud800"))
        self.unknown("damaged")
        self.save(self.call("Q901\ud800"), self.call("Q902"))
        self.assertIn("1 part of the record is damaged", self.run_hook())

    def test_every_status_the_kit_writes_is_no_damage(self):
        self.save(*(self.call("Q90%d" % i, status=status) for i, status in enumerate(
            ("answered", "answered-elsewhere", "overtaken", "tabled", "table-dropped"))))
        self.assertIn("no open calls", self.run_hook())

    def test_a_damaged_goal_file_is_told(self):
        self.save(self.call("Q901"))
        self.assertNotIn("goal file", self.run_hook())  # control
        Path(self.goal).write_text('{"openCalls": [{"id": "Q901", "sta')
        out = self.run_hook()
        self.assertIn("  Q901  ", out)
        self.assertIn("the desk's goal file is damaged or can't be read", out)

    def test_a_long_ttl_is_no_damage(self):
        self.save(self.call("Q901", ttl="400d"))
        out = self.run_hook()
        self.assertIn("  Q901  ", out)
        self.assertNotIn("damaged", out)

    def test_a_link_to_nothing_is_missing(self):
        self.store.symlink_to(Path(self.state, "gone.jsonl"))
        self.unknown("missing")

    def test_a_write_that_may_have_lost_calls_is_told(self):
        self.save()
        self.assertIn("no open calls", self.run_hook())  # control: empty and whole
        pending = Path(str(self.store) + ".pending")
        pending.write_bytes(b"half a journal")
        self.unknown("damaged")
        pending.unlink()
        self.save(self.call("Q901"), raw="   half a row")
        Path(str(self.store) + ".torn-1").write_bytes(b"x")
        self.assertIn("2 parts of the record are damaged", self.run_hook())

    def test_an_input_that_never_ends_is_told(self):
        self.save(self.call("Q901"))
        read_end, write_end = os.pipe()
        try:
            p = subprocess.run(["sh", "-c", hook()["command"]], stdin=read_end, capture_output=True, text=True,
                               env=scrubbed_env({**self.env, **DESK}), timeout=30)
        finally:
            os.close(read_end)
            os.close(write_end)
        self.assertIn("open calls are unknown", p.stdout)
        self.assertEqual(p.stdout.count("\n"), 1)

    def test_undelivered_command_reads_the_store_alone(self):
        self.save(self.call("Q901"), self.answered("Q903", {"lane-a": False}), self.answered("Q904", {"lane-a": True}))
        before = self.tree()
        out = self.run_ok([FLEET, "decisions", "undelivered"]).stdout
        self.assertEqual(out, "Answers not delivered yet: 1 (send one again: fleet decisions retry ID; "
                              "if it finds no relay, message the asker)\n  Q903  to lane-a\n")
        self.assertEqual(self.tree(), before)
        self.save(self.call("Q901"))
        self.assertEqual(self.run_ok([FLEET, "decisions", "undelivered"]).stdout, "Answers not delivered yet: 0\n")

    def test_an_unfinished_write_stays_as_it_is(self):
        self.save(self.call("Q901"))
        Path(str(self.store) + ".pending").write_bytes(b"half a journal")
        before = self.tree()
        self.assertIn("Q901", self.run_hook())
        self.assertEqual(self.tree(), before)

    def test_a_locked_record_ends_within_its_own_limit(self):
        self.save(self.call("Q901"))
        with open(self.store, "rb") as held:
            fcntl.flock(held, fcntl.LOCK_EX)
            start = time.monotonic()
            out = self.run_hook()
            took = time.monotonic() - start
        self.assertEqual(out.count("\n"), 1)
        self.assertIn("could not be read in %d seconds" % after.DEADLINE, out)
        self.assertGreaterEqual(took, after.DEADLINE)
        self.assertLess(took, hook()["timeout"])
        self.assertIn("Q901", self.run_hook())  # control: the lock is gone


if __name__ == "__main__":
    unittest.main()

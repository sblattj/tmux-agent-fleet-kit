#!/usr/bin/env python3
"""Issue #1104: `fleet outbox add` tells OUTBOX by itself, once per new or changed draft, and never as an approval.

Everything runs through bin/fleet with scratch state, a fake chat adapter and a stub for the command the mesh runs to
reopen a parked lane: one stub call is one wake. A case that expects no line has a control next to it that gets one.
usage: test_outbox_saved_tells_outbox.py [unittest args]
"""
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import time
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parent))
from outbox_living_base import FLEET, HERE, LivingBase  # noqa: E402

TEXT = "The quarterly numbers are in.\n"


class Saved(LivingBase):
    def setUp(self):
        super().setUp()
        stub = self.script("fleet-stub", 'echo "$*" >> "$FIXTURE/fleet-argv"\n'
                                         'exit "$(cat "$FIXTURE/stub-rc" 2>/dev/null || echo 0)"\n')
        self.env["FLEET_BIN"] = stub
        self.lane("lane-a")
        self.lane("OUTBOX", role="outbox", status="parked")

    def save(self, mid, text=TEXT, *extra, name="lane-a", **kw):
        return self.add(mid, text, *extra, FLEET_NAME=name, **kw)

    def told(self):
        return self.inbox("OUTBOX", "saved")

    def wakes(self):
        return [x for x in self.lines("fleet-argv") if x.startswith("reopen OUTBOX")]

    def count(self, n, wakes=None):
        self.assertEqual((len(self.told()), len(self.wakes())), (n, n if wakes is None else wakes))
        self.assertEqual(len(self.inbox("OUTBOX")), n, "no other line either")

    # ---- a line for each new or changed draft

    def test_a_new_draft_gives_one_line_and_one_wake(self):
        out = self.save("d1", chat="Pat Doe", thread="19:secret-thread")
        self.count(1)
        line = self.told()[0]
        for word in ("Draft d1", "saved by lane-a", "not an approval"):
            self.assertIn(word, line)
        for private in ("quarterly", "Pat", "secret-thread", "teams"):
            self.assertNotIn(private, line)
        self.assertNotIn("\n", line)
        self.assertLess(out.index("OK d1"), out.index("OUTBOX"), "saved first, told after")

    def test_a_changed_text_and_each_changed_place_give_one_more(self):
        self.save("d1")
        self.save("d1", "Another text.\n")
        self.count(2)
        self.save("d1", "Another text.\n", thread="t-9")
        self.count(3)
        self.save("d1", "Another text.\n", thread="t-9", chat="Sam")
        self.count(4)
        self.save("d1", "Another text.\n", thread="t-9", chat="Sam", app="messages")
        self.count(5)

    def test_back_to_the_first_text_counts_as_a_change(self):
        for n, text in enumerate(("A\n", "B\n", "A\n"), 1):
            self.save("d1", text)
            self.count(n)

    def test_the_same_draft_saved_again_gives_none(self):
        self.save("d1")
        out = self.save("d1")
        self.count(1)
        self.assertIn("OUTBOX: not told again, nothing changed", out)
        self.save("d1", TEXT, "--topic", "A new label")
        self.count(1)
        self.save("d1", "Changed.\n")  # control
        self.count(2)

    def test_a_text_that_was_lost_and_is_written_again_gives_one(self):
        self.save("d1")
        (self.odir / "bodies" / "d1.md").unlink()
        self.save("d1")
        self.count(2)

    def test_a_file_with_new_bytes_at_the_same_path_gives_one(self):
        page = self.root / "page.html"
        page.write_text("one")
        self.save("d1", TEXT, "--attachment", str(page))
        self.save("d1", TEXT, "--attachment", str(page))
        self.count(1)
        page.write_text("two")
        self.save("d1", TEXT, "--attachment", str(page))
        self.save("d1", TEXT, "--attachment", str(page))
        self.count(2)
        self.save("d2", "Part two.\n", "--join", "d1")
        page.write_text("three")
        self.save("d1", TEXT)  # the same file, now on a part
        self.save("d1", TEXT)
        self.count(4)
        self.combine("d1", "Both parts.")
        page.write_text("four")
        self.save("d1", TEXT)  # and now in a combined text
        self.save("d1", TEXT)
        self.count(5)

    def test_a_recheck_gives_none(self):
        self.save("d1")
        self.fleet("recheck", "d1", FLEET_NAME="lane-a")
        self.count(1)

    def test_a_refused_add_gives_none(self):
        self.save("d1", " \n", rc=1)
        self.save("d2", TEXT, "--sha", "0" * 64, rc=1)
        self.count(0)
        self.save("d1")  # control
        self.save("d3", "Another one.\n", app=None, thread=None, rc=3)  # the same chat: ASK, nothing written
        self.count(1)
        self.assertEqual(list(self.ledger()), ["d1"])

    # ---- texts that join another draft

    def test_a_joined_text_gives_one_and_a_changed_part_one_more(self):
        self.save("d1")
        self.save("d2", "Part two.\n", "--join", "d1")
        self.count(2)
        self.assertIn("Draft d2", self.told()[1])
        self.save("d2", "Part two.\n")
        self.count(2)
        self.save("d2", "Part two, changed.\n")
        self.count(3)
        self.combine("d1", "Both parts.")
        self.count(3)
        self.save("d2", "Part two, late.\n")
        self.count(4)

    def test_a_new_label_or_file_on_a_part_gives_one_each(self):
        page = self.root / "page.html"
        page.write_text("one")
        self.save("d1")
        self.save("d2", "Part two.\n", "--join", "d1")
        self.save("d2", "Part two.\n", chat="Pat D")
        self.count(3)
        self.save("d2", "Part two.\n", "--attachment", str(page), chat="Pat D")
        self.count(4)
        self.save("d2", "Part two.\n", chat="Pat D")
        self.count(4)

    def test_a_new_subject_on_a_combined_mail_gives_one(self):
        mail = dict(app="outlook", chat="pat@example.com")
        self.save("d1", TEXT, "--topic", "S1", **mail)
        self.save("d2", "Part two.\n", "--join", "d1", **mail)
        self.combine("d1", "Both parts.")
        self.count(2)
        self.save("d1", TEXT, "--topic", "S1", **mail)
        self.count(2)
        self.save("d1", TEXT, "--topic", "S2", **mail)
        self.count(3)

    def test_two_saved_drafts_that_are_joined_unchanged_give_one(self):
        self.save("d1")
        self.save("d2", "Part two.\n", "--separate")
        self.count(2)
        self.save("d2", "Part two.\n", "--join", "d1")
        self.count(3)
        self.save("e1", chat="Kim", app=None, thread=None)
        self.save("e2", "Another.\n", "--separate", chat="Kim", app=None, thread=None)
        self.count(5)
        self.save("e2", "Another.\n", "--join", "e1", chat="Kim", app=None, thread=None)
        self.count(6)

    def test_a_part_with_new_file_bytes_or_a_lost_text_says_changed(self):
        page = self.root / "page.html"
        page.write_text("one")
        self.save("d1")
        self.save("d2", "Part two.\n", "--join", "d1", "--attachment", str(page))
        page.write_text("two")
        self.assertIn("OK d2 is changed", self.save("d2", "Part two.\n"))
        self.count(3)
        for path in (self.odir / "parts").iterdir():
            if path.read_text().startswith("Part two."):
                path.unlink()
        self.assertIn("OK d2 is changed", self.save("d2", "Part two.\n"))
        self.count(4)
        self.assertIn("OK d2 is unchanged", self.save("d2", "Part two.\n"))
        self.count(4)

    def test_the_combined_text_saved_again_gives_none_unless_it_was_lost(self):
        self.save("d1")
        self.save("d2", "Part two.\n", "--join", "d1")
        self.combine("d1", "Both parts.")
        self.count(2)
        self.assertIn("OK d1 is unchanged", self.save("d1", "Both parts."))
        self.count(2)
        body = self.odir / "bodies" / "d1.md"
        body.unlink()
        self.assertIn("OK d1 is changed", self.save("d1", "Both parts."))
        self.assertEqual(body.read_text(), "Both parts.")
        self.count(3)
        self.save("d1", "Both parts.")
        self.count(3)

    def test_a_part_that_names_another_place_is_refused_and_gives_none(self):
        self.save("d1")
        self.save("d2", "Part two.\n", "--join", "d1")
        self.save("d2", "Part two.\n", thread="t-other", rc=1)
        self.count(2)

    # ---- the draft is saved, but the command stops before OUTBOX heard it

    def test_killed_after_the_save_the_next_save_tells(self):
        self.save("d1", rc=None, CRASH="after:ledger.json", PYTHONPATH=str(self.root / "site"))
        self.assertEqual(self.row("d1")["state"], "drafted")
        self.count(0)
        self.save("d1")
        self.save("d1")
        self.count(1)

    def test_a_part_killed_after_the_save_is_told_by_its_next_save(self):
        self.save("d1")
        self.save("d2", "Part two.\n", "--join", "d1")
        self.save("d2", "New part.\n", rc=None, CRASH="after:ledger.json", PYTHONPATH=str(self.root / "site"))
        self.count(2)
        self.save("d2", "New part.\n")
        self.save("d2", "New part.\n")
        self.count(3)

    def test_an_old_mark_whose_pid_runs_again_does_not_hold_the_line_back(self):
        self.save("d1", rc=None, CRASH="after:ledger.json", PYTHONPATH=str(self.root / "site"))
        mark = self.row("d1")["untold"].split("-")
        self.edit("d1", untold="-".join([str(os.getpid()), mark[1], mark[2]]))
        self.save("d1")  # control: a save that is telling right now is left to it
        self.count(0)
        self.edit("d1", untold="-".join([str(os.getpid()), str(int(mark[1]) - 3600), mark[2]]))
        self.save("d1")
        self.count(1)
        for broken in (5, "x", "9" * 40 + "-1-a", [1]):
            self.edit("d1", untold=broken, fileShas=broken)
            self.save("d1")
        self.count(5)
        self.assertNotIn("untold", self.row("d1"))

    def test_an_older_save_that_ends_late_leaves_the_mark_of_a_newer_one(self):
        self.save("d1")
        self.edit("d1", untold="newer")
        code = "import sys; sys.path.insert(0, %r); import fleet_outbox as ob; ob.heard('d1', %r)"
        for mark, left in (("older", "newer"), ("newer", None)):
            subprocess.run([sys.executable, "-c", code % (str(HERE.parent / "lib"), mark)], env=self.env, check=True, timeout=60)
            self.assertEqual(self.row("d1").get("untold"), left)

    def test_a_log_that_cannot_be_written(self):
        (self.odir / "log.jsonl").mkdir(parents=True)
        self.save("d1", rc=1)
        self.assertEqual(self.row("d1")["state"], "drafted")
        self.count(1)

    def test_nobody_reads_the_output(self):
        read, write = os.pipe()
        os.close(read)
        with os.fdopen(write, "w") as closed:
            subprocess.run(self.argv("add", "d1", "--chat", "Pat", "--app", "teams", "--thread", "t-1", "--text-file", "-"),
                           input=TEXT, encoding="utf-8", stdout=closed, stderr=subprocess.DEVNULL, timeout=90,
                           env=dict(self.env, FLEET_NAME="lane-a"))
        self.assertEqual(self.row("d1")["state"], "drafted")
        self.save("d1")
        self.count(1)

    # ---- OUTBOX is not there to hear it

    def test_a_running_outbox_is_told_and_the_command_says_so(self):
        self.lane("OUTBOX", role="outbox", cli="codex", session_id="x")
        self.env["FLEET_CODEX_BIN"] = self.script("codex-stub", 'echo "$*" >> "$FIXTURE/codex-argv"\n')
        out = self.save("d1")
        self.assertIn("OUTBOX: told, so it needs no message from you", out)
        self.assertNotIn("WARN", out)
        self.assertEqual((len(self.told()), len(self.lines("codex-argv"))), (1, 1))

    def test_outbox_not_running(self):
        self.edit_roster(lambda d: d.pop("OUTBOX"))
        out = self.save("d1")
        self.count(1, wakes=0)
        self.assertIn("OUTBOX: not running now; the line waits in its inbox", out)
        self.assertEqual(self.row("d1")["state"], "drafted")

    def test_a_parked_outbox_that_does_not_come_back(self):
        (self.root / "stub-rc").write_text("1")
        out = self.save("d1")
        self.count(1, wakes=1)
        self.assertIn("WARN OUTBOX was not woken", out)
        self.assertIn("fleet send OUTBOX", out)
        self.assertEqual(self.row("d1")["state"], "drafted")

    def test_paused_or_asleep_holds_the_wake_for_the_resume(self):
        for n, phase in enumerate(({}, {"phase": "asleep"}), 1):
            (self.state / "pause.json").write_text(json.dumps(dict({"since": "2026-12-21T10:00:00Z", "by": "test"}, **phase)))
            out = self.save("d1", "Text %d.\n" % n)
            self.count(n, wakes=0)
            self.assertIn("OUTBOX: the line is in its inbox", out)
            self.assertNotIn("WARN", out)
            held = self.state / "pause-held" / "OUTBOX.json"
            self.assertTrue(held.exists())
            held.unlink()
        (self.state / "pause.json").unlink()
        self.save("d1", "Text 3.\n")  # control: awake again
        self.count(3, wakes=1)

    def test_a_wake_the_kit_tries_again_asks_the_lane_for_nothing(self):
        self.env.update(FLEET_REOPEN_WAIT="1", FLEET_WAKE_DEFER_MAX="1")
        self.script("fleet-stub", 'sleep 3\n')
        slow = self.save("d1")
        self.wait_for("reopen-follow OUTBOX: reopen pid")  # the detached follower's last act
        self.lane("OUTBOX", role="outbox", cli="codex", session_id="x")
        self.env["FLEET_CODEX_BIN"] = self.script("codex-stub", "exit 1\n")
        refused = self.save("d1", "Changed.\n")
        for out, why in ((slow, "woken when it is back"), (refused, "retrying for up to")):
            self.assertIn(why, out)
            self.assertIn("OUTBOX: the line is in its inbox, so it needs no message from you", out)
            self.assertNotIn("fleet send", out)
        self.assertEqual(len(self.told()), 2)

    def test_telling_fails_and_the_next_save_tells(self):
        box = self.state / "inbox"
        box.write_text("in the way")
        self.assertIn("WARN OUTBOX was not told", self.save("d1"))
        self.assertIn("WARN OUTBOX was not told", self.save("d1"))
        box.unlink()
        self.save("d1")
        self.save("d1")
        self.count(1)

    def test_telling_fails_and_the_printed_command_works(self):
        box = self.state / "inbox"
        box.write_text("in the way")
        out = self.save("d1")
        self.assertEqual(self.row("d1")["state"], "drafted")
        self.assertIn("WARN OUTBOX was not told", out)
        self.assertIn("The draft is saved", out)
        command = re.search(r"^  (fleet send OUTBOX .*)$", out, re.M).group(1)
        self.assertNotIn("quarterly", command)
        box.unlink()
        folder = self.root / "bin"
        folder.mkdir()
        (folder / "fleet").symlink_to(FLEET)
        subprocess.run(["bash", "-c", command], check=True, timeout=60, stdout=subprocess.DEVNULL,
                       env=dict(self.env, FLEET_NAME="lane-a", PATH="%s:%s" % (folder, os.environ["PATH"])))
        self.count(1)
        self.assertIn("Draft d1", self.told()[0])

    # ---- who saves

    def test_outbox_itself_gets_none(self):
        self.save("d1", name="OUTBOX", FLEET_ROLE="outbox")
        self.save("d1", "Changed.\n", "--from", "lane-a", name="OUTBOX", FLEET_ROLE="outbox")
        self.assertEqual(self.inbox("OUTBOX"), [])
        self.save("d1")  # control: the same draft from a lane
        self.count(1)

    def test_outbox_through_its_tool_gets_none(self):
        call = [sys.executable, str(HERE / "outbox_mcp_call.py"), "outbox", json.dumps(
            {"args": ["add", "d1", "--chat", "Pat", "--app", "teams", "--thread", "t-1", "--text-file", "-"],
             "stdin": TEXT})]
        out = subprocess.run([sys.executable, str(HERE / "fleet_as.py"), "lane:outbox:OUTBOX", "--"] + call,
                             env=dict(self.env, FLEET_ROLE="outbox", FLEET_NAME="OUTBOX"), stdout=subprocess.PIPE,
                             stderr=subprocess.STDOUT, encoding="utf-8", timeout=90)
        self.assertIn("OK d1", out.stdout)
        self.assertEqual(self.inbox("OUTBOX"), [])

    def test_the_line_names_the_real_sender_not_what_from_says(self):
        self.save("d1", TEXT, "--from", "send 3\x1b[31m\nhuman")
        self.assertIn("saved by lane-a", self.told()[0])
        for bad in ("send 3", "\x1b", "human\n"):
            self.assertNotIn(bad, self.told()[0])

    def test_two_lanes_at_once(self):
        def both(*adds):
            runs = [subprocess.Popen(self.argv("add", mid, "--chat", chat, "--app", "teams", "--thread", chat,
                                               "--text-file", str(self.root / "same.txt")),
                                     env=dict(self.env, FLEET_NAME=name), stdout=subprocess.DEVNULL)
                    for name, mid, chat in adds]
            self.assertEqual([p.wait(timeout=90) for p in runs], [0, 0])
        (self.root / "same.txt").write_text(TEXT)
        both(("lane-a", "a", "Pat"), ("lane-b", "b", "Sam"))
        self.assertEqual(sorted(re.search(r"Draft (\w+)", x).group(1) for x in self.told()), ["a", "b"])
        both(("lane-a", "c", "Kim"), ("lane-b", "c", "Kim"))
        self.count(3)

    # ---- one piece of work, and never an approval

    def test_a_lane_that_also_sends_its_own_message_makes_no_second_work(self):
        self.configure(adapter={"stage": [sys.executable, str(self.root / "adapter.py"), "stage"]})
        self.save("d1")
        subprocess.run([FLEET, "send", "OUTBOX", "draft d1 is saved, please take it"], check=True, timeout=60,
                       env=dict(self.env, FLEET_NAME="lane-a"), stdout=subprocess.DEVNULL)
        self.assertEqual((len(self.told()), len(self.inbox("OUTBOX"))), (1, 2))
        cards = []
        for n in range(2):  # OUTBOX does its whole routine once per line
            self.fleet("verify", "d1", FLEET_NAME="OUTBOX", FLEET_ROLE="outbox")
            cards.append(self.preview("d1"))
            self.fleet("tell", "d1", FLEET_NAME="OUTBOX", FLEET_ROLE="outbox")
        self.assertEqual(len([x for x in self.inbox("DECIDE") if "d1" in x]), 1)
        self.assertEqual((cards[0]["number"], cards[0]["version"]), (cards[1]["number"], cards[1]["version"]))
        self.assertEqual(self.sent(), [])

    def test_a_saved_draft_is_not_approved_and_nothing_is_sent(self):
        self.save("d1")
        self.count(1)
        self.assertFalse((self.odir / "approvals.jsonl").exists())
        self.assertNotIn("approval", self.row("d1"))
        self.send("d1", rc=1)
        self.fleet("verify", "d1")
        self.send("d1", rc=1)
        self.assertEqual(self.sent(), [])
        self.approve("d1")  # control: the human's own send NUMBER
        self.send("d1")
        self.assertEqual(len(self.sent()), 1)

    def test_a_change_after_the_approval_still_voids_it(self):
        self.save("d1")
        self.fleet("verify", "d1")
        self.approve("d1")
        self.save("d1", "Changed.\n")
        self.assertEqual(len(self.told()), 2)
        self.send("d1", rc=1)
        self.assertEqual(self.sent(), [])

    def wait_for(self, words):
        path, due = self.state / "log" / "fleet.log", time.monotonic() + 60
        while time.monotonic() < due:
            if path.exists() and words in path.read_text():
                return
            time.sleep(.05)
        self.fail("no %r in: %s" % (words, path.read_text() if path.exists() else "no log"))

    def edit_roster(self, change):
        path = self.state / "roster.json"
        d = json.loads(path.read_text())
        change(d)
        path.write_text(json.dumps(d))


if __name__ == "__main__":
    unittest.main()

#!/usr/bin/env python3
"""Issue #778: after OUTBOX sends a Teams draft and the sender confirms the press, the kit asks whosaid whether the
message really landed (`whosaid drafts delivered`, the read-back from the Teams app cache, then the open Teams page).
Only a verdict of verified records the draft sent-verified, with the message id, the server time and the source; any
other end records it sent-unverified with a reason and opens one DECIDE call: landed or not landed. Nothing is ever
sent again by itself. `fleet outbox check-delivery ID` and the `outbox_verify {id}` MCP tool run the check again.

The whosaid here is a stub that speaks the contract of whosaid's `drafts delivered`: its last stdout line is the JSON
verdict, exit 0 verified, 3 unconfirmed, 2 usage. An older whosaid without the verb exits 2 with no verdict at all."""
import json
import os
import subprocess
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from outbox_living_base import HERE, LivingBase  # noqa: E402

MID = "1765740000000"
SERVER_TIME = "2026-12-14T20:00:00Z"

# A fake `whosaid drafts delivered ...`: logs its argv and the body file it was given, answers from delivered.json
# ({"rc", "out", "err"}, or a list of them, one per call; the last one repeats).
DELIVERED = r'''
import json, os, sys
from pathlib import Path
root = Path(os.environ["FIXTURE"])
args = sys.argv[1:]
body = args[args.index("--body-file") + 1] if "--body-file" in args else None
with (root / "delivered-calls").open("a") as f:
    f.write(json.dumps({"argv": args, "body": Path(body).read_text() if body else None}) + "\n")
answers = json.loads((root / "delivered.json").read_text())
answers = answers if isinstance(answers, list) else [answers]
n = len((root / "delivered-calls").read_text().splitlines())
a = answers[min(n, len(answers)) - 1]
print(a.get("out", ""))
print(a.get("err", ""), file=sys.stderr, end="")
sys.exit(a["rc"])
'''


def verdict(verified, reason=None, message_id=MID, source="app", **extra):
    row = {"verified": verified, "message_id": message_id if verified else None,
           "server_time": SERVER_TIME if verified else None, "source": source if verified else None,
           "reason": None if verified else reason, "thread_id": "t-1", "since": "2026-12-14T19:59:00Z", "id": "d",
           "waited_seconds": 4.2, "attempts": 2, "app": {"result": "found", "exit": 0}, "browser": None}
    row.update(extra)
    return json.dumps(row)


class Delivered(LivingBase):
    def setUp(self):
        super().setUp()
        (self.root / "delivered.py").write_text(DELIVERED)
        self.check_with(verdict(True))
        self.answer_with('{"sent":true,"mid":"%s"}' % MID)
        self.with_delivered()

    def with_delivered(self, argv=None):
        cfg = json.loads(self.config.read_text())
        cfg["adapter"]["delivered"] = argv if argv is not None else [
            sys.executable, str(self.root / "delivered.py"), "drafts", "delivered", "--thread", "{thread}",
            "--since", "{since}", "--body-file", "{body_file}", "--wait", "5"]
        self.config.write_text(json.dumps(cfg))

    def check_with(self, *answers):
        rows = [a if isinstance(a, dict) else {"rc": 0 if json.loads(a)["verified"] else 3, "out": a} for a in answers]
        (self.root / "delivered.json").write_text(json.dumps(rows if len(rows) > 1 else rows[0]))

    def checks(self):
        return [json.loads(x) for x in self.lines("delivered-calls")]

    def sent_draft(self, mid, rc=0, **env):
        self.ready(mid, text="The report for %s is done.\n" % mid)
        self.approve(mid)
        return self.send(mid, rc=rc, **env)

    def calls(self, mid):
        return [q for q in self.questions() if ("[outbox-delivery %s " % mid) in str(q.get("question"))]

    def events(self, mid):
        rows = [json.loads(x) for x in (self.odir / "log.jsonl").read_text().splitlines()]
        return [r["event"] for r in rows if r["id"] == mid and r["event"].startswith("delivery-")]

    def mcp(self, tool, args):
        code = ("import json, sys; sys.path.insert(0, %r); import fleet_mesh as m; "
                "print(json.dumps(m.call_tool(%r, %r)))" % (str(HERE.parent / "lib"), tool, args))
        p = subprocess.run([sys.executable, "-c", code], env=dict(self.env, FLEET_NAME="ROUTE"), stdout=subprocess.PIPE,
                           stderr=subprocess.STDOUT, encoding="utf-8", timeout=90)
        self.assertEqual(p.returncode, 0, p.stdout)
        return json.loads(p.stdout.strip().splitlines()[-1])

    # ---- the check after a send

    def test_a_verified_read_back_records_sent_verified(self):
        out = self.sent_draft("d-ok")
        m = self.row("d-ok")
        self.assertEqual(m["state"], "sent")
        d = m["delivery"]
        self.assertIs(d["verified"], True)
        self.assertEqual((d["message_id"], d["server_time"], d["source"], d["reason"]), (MID, SERVER_TIME, "app", None))
        self.assertEqual(d["attempts"], 2)
        self.assertEqual(m["messageId"], MID)
        self.assertIn("verified via app", out)
        self.assertIn(MID, out)
        # the check got this draft's thread, the send's start time, the sent text, and the receipt's message id
        [call] = self.checks()
        argv = call["argv"]
        self.assertEqual(argv[argv.index("--thread") + 1], "t-1")
        self.assertEqual(argv[argv.index("--since") + 1], m["delivery"]["since"])
        self.assertEqual(argv[argv.index("--mid") + 1], MID)
        self.assertEqual(call["body"], "The report for d-ok is done.")
        self.assertEqual(self.calls("d-ok"), [])
        self.assertEqual(self.events("d-ok"), ["delivery-verified"])
        self.assertIn("sent-verified", json.loads(self.fleet("ll", "--all", "--json"))[0]["flags"])
        self.assertTrue(any("verified via app" in x for x in self.inbox("DECIDE")))
        self.assertEqual(len(self.sent()), 1)

    def test_an_unconfirmed_read_back_records_sent_unverified_and_asks_decide(self):
        self.check_with(verdict(False, "not_found"))
        out = self.sent_draft("d-miss")
        m = self.row("d-miss")
        self.assertEqual(m["state"], "sent")  # the press happened: it is never sent again
        self.assertIs(m["delivery"]["verified"], False)
        self.assertEqual(m["delivery"]["reason"], "not_found")
        self.assertIn("unverified", out)
        self.assertIn("not_found", out)
        self.assertIn("sent-unverified", json.loads(self.fleet("ll", "--all", "--json"))[0]["flags"])
        [call] = self.calls("d-miss")
        self.assertEqual(call["status"], "open")
        self.assertEqual([o if isinstance(o, str) else o["text"] for o in call["options"]], ["landed", "not landed"])
        self.assertEqual(self.events("d-miss"), ["delivery-unverified"])
        self.assertEqual(len(self.sent()), 1)
        self.tick()
        self.assertEqual(len(self.calls("d-miss")), 1)  # a tick never asks twice
        self.assertEqual(len(self.sent()), 1)

    def test_a_no_id_read_back_is_checked_again_before_it_warns(self):
        """Issue #844: a message just sent from a browser tab renders before Teams gives it an id, so the first read
        says no_id. The kit reads again within the check's own wait and warns (and asks DECIDE) only if it still says
        so; here the second read finds it."""
        self.check_with(verdict(False, "no_id"), verdict(True, source="browser"))
        out = self.sent_draft("d-noid", FLEET_OUTBOX_RECHECK_INTERVAL="0.1")
        m = self.row("d-noid")
        self.assertIs(m["delivery"]["verified"], True, out)
        self.assertEqual(m["delivery"]["source"], "browser")
        self.assertIn("verified via browser", out)
        self.assertNotIn("WARN", out)
        self.assertNotIn("no_id", out)
        self.assertEqual(len(self.checks()), 2)
        self.assertEqual(self.calls("d-noid"), [])
        self.assertEqual(self.events("d-noid"), ["delivery-verified"])
        self.assertEqual(len(self.sent()), 1)

    def test_a_no_id_that_stays_is_unverified_after_the_bounded_recheck(self):
        self.check_with(verdict(False, "no_id"))
        out = self.sent_draft("d-noid2", FLEET_OUTBOX_RECHECK_INTERVAL="0.1", FLEET_OUTBOX_RECHECK_WAIT="0.5")
        m = self.row("d-noid2")
        self.assertIs(m["delivery"]["verified"], False)
        self.assertEqual(m["delivery"]["reason"], "no_id")
        self.assertIn("unverified (no_id)", out)
        self.assertGreaterEqual(len(self.checks()), 2)
        self.assertEqual(len(self.calls("d-noid2")), 1)
        self.assertEqual(self.events("d-noid2"), ["delivery-unverified"])

    def test_every_reason_and_a_check_that_cannot_run_is_unverified(self):
        cases = [
            ("several", {"rc": 3, "out": verdict(False, "several")}),
            ("usage", {"rc": 2, "out": verdict(False, "usage")}),
            # whosaid before `drafts delivered`: argparse refuses the verb and prints no verdict
            ("no_check", {"rc": 2, "err": "whosaid drafts: error: invalid choice: 'delivered'\n"}),
            # a verdict that contradicts its exit code is not trusted
            ("check_failed", {"rc": 0, "out": verdict(False, "not_found")}),
            ("check_failed", {"rc": 3, "out": verdict(True)}),
            ("check_failed", {"rc": 0, "out": verdict(True, source="carrier pigeon")}),
            ("check_failed", {"rc": 0, "out": "sent, trust me"}),
        ]
        for n, (reason, answer) in enumerate(cases):
            with self.subTest(reason=reason, answer=answer):
                mid = "d-r%d" % n
                self.check_with(answer)
                self.sent_draft(mid)
                m = self.row(mid)
                self.assertEqual(m["state"], "sent")
                self.assertIs(m["delivery"]["verified"], False)
                self.assertEqual(m["delivery"]["reason"], reason)
                self.assertEqual(len(self.calls(mid)), 1)
        self.assertEqual(len(self.sent()), len(cases))

    def test_a_missing_whosaid_binary_is_unverified_not_a_failed_send(self):
        self.with_delivered([str(self.root / "no-such-whosaid"), "drafts", "delivered", "{id}"])
        self.sent_draft("d-gone")
        m = self.row("d-gone")
        self.assertEqual(m["state"], "sent")
        self.assertEqual(m["delivery"]["reason"], "no_check")

    def test_no_check_configured_and_no_whosaid_sender_keeps_the_old_send(self):
        cfg = json.loads(self.config.read_text())
        del cfg["adapter"]["delivered"]
        self.config.write_text(json.dumps(cfg))
        out = self.sent_draft("d-plain")
        self.assertEqual(self.row("d-plain")["state"], "sent")
        self.assertNotIn("delivery", self.row("d-plain"))
        self.assertIn("OK sent d-plain", out)
        self.assertEqual(self.checks(), [])
        self.assertEqual(self.calls("d-plain"), [])

    def test_delivered_false_turns_the_check_off(self):
        self.with_delivered(False)
        self.sent_draft("d-off")
        self.assertNotIn("delivery", self.row("d-off"))
        self.assertEqual(self.checks(), [])

    def test_a_bad_delivered_setting_is_refused(self):
        for bad in ("whosaid", [], ["whosaid", "drafts", "delivered"], True):
            with self.subTest(bad=bad):
                self.with_delivered(bad)
                self.assertIn("adapter.delivered", self.fleet("config", rc=1))

    def test_a_sync_keeps_the_delivery_record(self):
        self.check_with(verdict(False, "cannot_tell"))
        self.sent_draft("d-sync")
        self.fleet("sync")
        self.assertEqual(self.row("d-sync")["delivery"]["reason"], "cannot_tell")
        self.assertIn("sent-unverified", json.loads(self.fleet("ll", "--all", "--json"))[0]["flags"])

    def test_a_whosaid_held_draft_derives_the_check_with_whosaids_mentions(self):
        # the real shape: format whosaid, a draft whosaid holds, no adapter.delivered, a whosaid `drafts send` sender
        (self.root / "ws.py").write_text(
            "import os, runpy, sys\n"
            "verb = sys.argv[2]\n"
            "sys.argv = [sys.argv[0], 'send'] + sys.argv[3:] if verb == 'send' else sys.argv\n"
            "runpy.run_path(os.path.join(os.environ['FIXTURE'], 'adapter.py' if verb == 'send' else 'delivered.py'))\n")
        self.whosaid({"id": "w-1", "mentions": ["Pat Doe"], "text": "Pat Doe the report is done."})
        cfg = json.loads(self.config.read_text())
        cfg["send"]["command"] = [sys.executable, str(self.root / "ws.py"), "drafts", "send", "{id}", "{approval_file}"]
        self.config.write_text(json.dumps(cfg))
        self.check_with(verdict(False, "not_found"))
        self.approve("w-1")
        out = self.send("w-1")
        self.assertIn("unverified", out)
        [call] = self.checks()
        argv = call["argv"]
        self.assertEqual(argv[:2], ["drafts", "delivered"])
        self.assertEqual(argv[argv.index("--thread") + 1], "t-1")
        self.assertEqual(argv[argv.index("--mention") + 1], "Pat Doe")  # from whosaid's draft, not the ledger row
        self.assertEqual(argv[argv.index("--mid") + 1], MID)
        self.assertEqual(call["body"], "Pat Doe the report is done.")
        [ask] = self.calls("w-1")
        self.decide(ask["id"], "not landed")
        self.tick()
        m = self.row("w-1")
        self.assertIn(m["state"], ("verified", "drafted", "staged"))
        self.assertTrue(m.get("unsent"))
        # whosaid still lists it sent: a sync keeps the human's word and never flips it back to sent
        rows = json.loads((self.root / "list.json").read_text())
        rows[0]["state"] = "sent"
        (self.root / "list.json").write_text(json.dumps(rows))
        self.fleet("sync")
        m = self.row("w-1")
        self.assertNotEqual(m["state"], "sent")
        self.assertTrue(m.get("whosaidClosed"))
        self.assertEqual(len(self.sent()), 1)

    def test_a_check_cut_off_mid_send_is_asked_about_by_the_tick(self):
        self.sent_draft("d-cut")
        m = self.row("d-cut")
        rec = dict(m["delivery"], verified=None, since="2026-01-01T00:00:00Z")
        for k in ("message_id", "server_time", "source", "reason", "checkedAt"):
            rec.pop(k, None)
        self.edit("d-cut", delivery=rec)
        self.tick()
        d = self.row("d-cut")["delivery"]
        self.assertIs(d["verified"], False)
        self.assertEqual(d["reason"], "interrupted")
        self.assertEqual(len(self.calls("d-cut")), 1)
        self.assertEqual(len(self.sent()), 1)

    def test_a_fresh_pending_check_is_left_to_the_send(self):
        self.sent_draft("d-run")
        rec = dict(self.row("d-run")["delivery"], verified=None)
        self.edit("d-run", delivery=rec)
        self.tick()
        self.assertIsNone(self.row("d-run")["delivery"]["verified"])
        self.assertEqual(self.calls("d-run"), [])

    # ---- the confirm step in DECIDE

    def test_landed_records_it_verified_by_the_human(self):
        self.check_with(verdict(False, "not_found"))
        self.sent_draft("d-land")
        out = self.fleet("delivery-answer", "d-land", "landed", desk="decide")
        self.assertIn("landed", out)
        m = self.row("d-land")
        self.assertEqual(m["state"], "sent")
        self.assertIs(m["delivery"]["verified"], True)
        self.assertEqual(m["delivery"]["source"], "human")
        self.assertEqual(self.calls("d-land")[0]["status"], "answered")
        self.assertIn("sent-verified", json.loads(self.fleet("ll", "--all", "--json"))[0]["flags"])
        self.assertEqual(len(self.sent()), 1)

    def test_not_landed_reopens_it_for_a_new_card_and_sends_nothing(self):
        self.check_with(verdict(False, "not_found"))
        self.sent_draft("d-lost")
        self.fleet("delivery-answer", "d-lost", "not-landed", desk="decide")
        m = self.row("d-lost")
        self.assertIn(m["state"], ("verified", "staged"))
        self.assertIs(m["delivery"]["verified"], False)
        self.assertEqual(m["delivery"]["landed"], False)
        self.assertEqual(self.calls("d-lost")[0]["status"], "answered")
        # the old send N is spent: OUTBOX can't send it again until the human sees a new card and types send N
        self.send("d-lost", rc=1)
        self.assertEqual(len(self.sent()), 1)
        self.approve("d-lost")
        self.check_with(verdict(True))
        self.send("d-lost")
        self.assertEqual(len(self.sent()), 2)
        self.assertIs(self.row("d-lost")["delivery"]["verified"], True)

    def test_the_answers_log_line_decides(self):
        """An answer waits for its line in the decisions log, and without one the draft stays as it is."""
        from answer_log_tools import relog, unlog
        self.check_with(verdict(False, "not_found"))
        self.sent_draft("d-log")
        cid = self.calls("d-log")[0]["id"]
        self.decide(cid, "a")
        lines = unlog(self.state, cid, late=True)
        self.assertNotIn("doesn't count", self.tick())
        self.assertIs(self.row("d-log")["delivery"]["verified"], False)
        relog(self.state, lines)
        unlog(self.state, cid)
        self.assertIn("doesn't count", self.tick())
        self.assertIs(self.row("d-log")["delivery"]["verified"], False)
        relog(self.state, lines)
        self.tick()
        self.assertIs(self.row("d-log")["delivery"]["verified"], True)
        self.assertEqual(self.row("d-log")["delivery"]["source"], "human")
        self.assertEqual(len(self.sent()), 1)

    def test_only_decide_or_the_human_answers_and_only_for_an_unverified_send(self):
        self.check_with(verdict(False, "not_found"))
        self.sent_draft("d-who")
        self.assertIn("only DECIDE", self.fleet("delivery-answer", "d-who", "landed", desk="outbox", rc=1))
        self.fleet("delivery-answer", "d-who", "landed", desk="human")
        self.check_with(verdict(True))
        self.sent_draft("d-fine")
        self.assertIn("verified", self.fleet("delivery-answer", "d-fine", "not-landed", desk="decide", rc=1))
        self.assertEqual(self.row("d-fine")["state"], "sent")

    def test_the_tick_applies_an_answer_given_in_decide(self):
        self.check_with(verdict(False, "not_found"))
        self.sent_draft("d-tick")
        [call] = self.calls("d-tick")
        self.decide(call["id"], "landed")
        self.tick()
        self.assertIs(self.row("d-tick")["delivery"]["verified"], True)
        self.assertEqual(self.row("d-tick")["delivery"]["source"], "human")
        self.check_with(verdict(False, "not_found"))
        self.sent_draft("d-tick2")
        [call] = self.calls("d-tick2")
        self.decide(call["id"], "b: not landed")
        self.tick()
        self.assertIn(self.row("d-tick2")["state"], ("verified", "staged"))
        self.assertEqual(len(self.sent()), 2)

    # ---- the check again: check-delivery and outbox_verify

    def test_check_delivery_upgrades_a_later_verified_read_and_never_downgrades(self):
        self.check_with(verdict(False, "not_found"))
        self.sent_draft("d-again")
        self.check_with(verdict(True, source="browser"))
        out = self.fleet("check-delivery", "d-again", "--json")
        result = json.loads(out.strip().splitlines()[-1])
        self.assertIs(result["verified"], True)
        self.assertEqual(result["source"], "browser")
        d = self.row("d-again")["delivery"]
        self.assertIs(d["verified"], True)
        self.assertEqual(d["source"], "browser")
        # only DECIDE closes a call as overtaken: it is told to, and a late answer changes nothing
        [call] = self.calls("d-again")
        self.assertTrue(any(call["id"] in x and "overtaken" in x for x in self.inbox("DECIDE")))
        self.decide(call["id"], "not landed")
        self.tick()
        self.assertEqual(self.row("d-again")["state"], "sent")
        # a later miss doesn't undo a verified read
        self.check_with(verdict(False, "not_found"))
        self.fleet("check-delivery", "d-again")
        self.assertIs(self.row("d-again")["delivery"]["verified"], True)
        self.assertEqual(self.events("d-again"), ["delivery-unverified", "delivery-verified", "delivery-recheck"])
        self.assertEqual(len(self.sent()), 1)
        # the second check reads the same sent text with the same since
        first, second = self.checks()[:2]
        self.assertEqual(first["body"], second["body"])

    def test_check_delivery_refuses_a_draft_that_was_not_sent(self):
        self.ready("d-unsent")
        self.assertIn("not sent", self.fleet("check-delivery", "d-unsent", rc=1))
        self.assertEqual(self.checks(), [])

    def test_the_outbox_verify_mcp_tool_runs_the_check_again(self):
        self.check_with(verdict(False, "cannot_tell"))
        self.sent_draft("d-mcp")
        self.check_with(verdict(True))
        res = self.mcp("outbox_verify", {"id": "d-mcp"})
        self.assertFalse(res["isError"], res)
        text = res["content"][0]["text"]
        self.assertIn('"verified": true', text)
        self.assertIs(self.row("d-mcp")["delivery"]["verified"], True)
        bad = self.mcp("outbox_verify", {"id": "no-such-draft"})
        self.assertTrue(bad["isError"], bad)
        self.assertEqual(len(self.sent()), 1)


class DeliveredArgv(unittest.TestCase):
    """The check's argv: adapter.delivered, else derived from a whosaid `drafts send` command, else none."""

    def setUp(self):
        sys.path.insert(0, str(HERE.parent / "lib"))
        import fleet_outbox_delivered
        self.d = fleet_outbox_delivered

    def test_derived_from_the_whosaid_send_command(self):
        send = ["env", "WHOSAID_DRAFTS_SEND=1", "whosaid", "drafts", "send", "{id}", "--approval-file", "{approval_file}"]
        argv = self.d.check_argv({"adapter": {}, "send": {"command": send}})
        self.assertEqual(argv[:5], ["env", "WHOSAID_DRAFTS_SEND=1", "whosaid", "drafts", "delivered"])
        for flag in ("--thread", "--since", "--body-file", "--wait"):
            self.assertIn(flag, argv)

    def test_configured_wins_and_false_or_another_sender_means_none(self):
        own = ["my-check", "{id}"]
        self.assertEqual(self.d.check_argv({"adapter": {"delivered": own}, "send": {"command": ["x"]}}), own)
        send = ["whosaid", "drafts", "send", "{id}"]
        self.assertIsNone(self.d.check_argv({"adapter": {"delivered": False}, "send": {"command": send}}))
        self.assertIsNone(self.d.check_argv({"adapter": {}, "send": {"command": ["my-sender", "{id}"]}}))
        self.assertIsNone(self.d.check_argv({"adapter": {}, "send": {"command": None}}))


if __name__ == "__main__":
    os.environ.setdefault("PYTHONDONTWRITEBYTECODE", "1")
    unittest.main()

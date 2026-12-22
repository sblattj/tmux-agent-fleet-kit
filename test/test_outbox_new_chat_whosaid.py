#!/usr/bin/env python3
"""A Teams draft to a new group chat goes out through whosaid 1.77.0 (#948, whosaid#315).

whosaid 1.77.0 can make the chat: `drafts stage-file` takes a stage file with `members` and no `threadId` (it opens New
message to exactly them and stops with reason chat_exists when Teams shows a chat they already have), and `drafts send
--snapshot` takes a receipt with `members` and no `threadId`, presses Send once and names the chat it made as the
receipt's `thread_id`. Its approval echo carries the chat binding, `members` included, only when the receipt has a
`mentions` key (drafts_sender.snapshot_approval), so a new-chat receipt always names one.

The kit stages the draft with its members, sends it once on the human's own send N, and takes the receipt only when it
names a real new thread and echoes exactly the approved members. Anything else is delivery-unclear, never a second send.

A stub `whosaid` (the only one on PATH) models that contract; no real Teams is read, staged or sent to. A chat it makes
goes into chats.json, which the fake lookup (replies.teams.find) prints. WHOSAID_REAL_LIB=<a whosaid checkout> makes the
stub also run whosaid's own read_stage_file on the kit's stage file and read_snapshot and snapshot_approval on its
receipt, and refuse when they refuse or echo otherwise.
usage: test_outbox_new_chat_whosaid.py [unittest args]
"""
import json
import os
import sys
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import outbox_living_base as base  # noqa: E402
from outbox_living_base import LivingBase  # noqa: E402

if os.environ.get("OUTBOX_TEST_FLEET"):
    base.FLEET = os.environ["OUTBOX_TEST_FLEET"]

ANN, BO, CY = "Ann Lee", "Bo Park", "Cy Moss"
OLD = "19:0a1b2c3d4e5f60718293a4b5c6d7e8f9@thread.v2"

# The stub whosaid. Modes are files in $FIXTURE: echo-short (the three-field approval echo), echo-members (JSON: the
# members it echoes), thread-says (JSON: the thread_id it names), find-misses (teams find lists no chat), no-new-id (Teams named no id for the new chat: exit 3),
# copies (the press posted two copies: exit 3, sent true).
WHOSAID = r'''
import hashlib, json, os, sys, time
from pathlib import Path
fx = Path(os.environ["FIXTURE"])
args = sys.argv[1:]
if args == ["--version"]:
    print("whosaid 1.77.0")
    sys.exit(0)
with (fx / "whosaid-calls").open("a") as f:
    f.write(json.dumps(args) + "\n")
if args[:1] == ["teams"] and args[1:2] == ["find"]:
    print(json.dumps({"as_of": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                      "chats": [] if (fx / "find-misses").exists() else json.loads((fx / "chats.json").read_text())}))
    sys.exit(0)
if args[:1] != ["drafts"]:
    sys.exit(2)
verb, rest = args[1], args[2:]
def sha(p):
    return hashlib.sha256(Path(p).read_bytes()).hexdigest()
def chats():
    return json.loads((fx / "chats.json").read_text())
def same(a, b):
    return {x.casefold() for x in a} == {x.casefold() for x in b}
def out(rc, **r):
    print(json.dumps(r))
    sys.exit(rc)
if verb == "list":
    print("[]")
    sys.exit(0)
if verb == "show":
    sys.exit(1)
REAL = os.environ.get("WHOSAID_REAL_LIB")  # a whosaid checkout: its own parsers check the kit's files
if REAL:
    sys.path.insert(0, REAL)
    from lib import drafts as real_drafts, drafts_sender as real_sender
def real_check(what):
    with (fx / "real-checks").open("a") as f:
        f.write(what + "\n")
if verb == "stage-file":
    if REAL:
        try:
            real_drafts.read_stage_file(rest[0])
        except real_drafts.DraftsError as e:
            out(2, staged=False, exit=2, error="real whosaid: %s" % e)
        real_check("stage-file")
    rec = json.loads(Path(rest[0]).read_text())
    with (fx / "stage-argv").open("a") as f:
        f.write(json.dumps(rest[1:]) + "\n")
    app = "--app-only" in rest  # #302: the desktop app's window, the default stage target
    members = rec.get("members") if rec.get("threadId") is None else None
    if members is not None and not (isinstance(members, list) and members):
        out(1, staged=False, exit=1, error="stage file members must be a non-empty list of single-line names")
    if not members and not (isinstance(rec.get("threadId"), str) and rec["threadId"].startswith("19:")):
        out(1, staged=False, exit=1, error="stage file needs a single-line threadId")
    h = sha(rec["body_file"])
    if rec.get("bodyHash") != h:
        out(1, staged=False, exit=1, error="body_file does not match bodyHash")
    if members and any(same(c["members"], members) for c in chats()):
        out(1, staged=False, exit=1, reason="chat_exists", error="Teams shows a chat these people already have")
    with (fx / "staged.jsonl").open("a") as f:
        f.write(json.dumps({"id": rec["id"], "threadId": rec.get("threadId"), "members": rec.get("members"),
                            "has_members_key": "members" in rec, "bodyHash": h}) + "\n")
    (fx / "box").write_text(h)
    out(0, id=rec["id"], to=rec["destination"], thread_id=rec.get("threadId"), bodyHash=h, staged=True, exit=0,
        **({"surface": "app", "target": "A" * 32} if app else {}))
if verb != "send":
    sys.exit(2)
mid, rest = rest[0], rest[1:]
file = rest[rest.index("--approval-file") + 1]
if "--snapshot" not in rest or os.environ.get("WHOSAID_DRAFTS_SEND") != "1":
    sys.exit(2)
rec = json.loads(Path(file).read_text())
members = rec.get("members") if rec.get("threadId") is None else None
h = sha(rec["body_file"])
if not (rec["id"] == mid and rec["hash"] == rec["bodyHash"] == h):
    out(1, ok=False, sent=False, exit=1, error="receipt mismatch")
if not members and not (isinstance(rec.get("threadId"), str) and rec["threadId"].startswith("19:")):
    out(1, ok=False, sent=False, exit=1, error="the snapshot receipt has no threadId")
if not ((fx / "box").exists() and (fx / "box").read_text() == h):
    out(1, ok=False, sent=False, exit=1, error="the compose box is not the staged draft")
if "--dry-run" in rest:  # the read-back before an app send (#843): every check, no press
    tab = rest[rest.index("--tab") + 1] if "--tab" in rest else "A" * 32
    out(0, ok=True, result="dry-run", sent=False, id=mid, chat=rec["destination"], thread_id=rec.get("threadId"),
        hash=h, target=tab)
(fx / "box").write_text("")
with (fx / "presses").open("a") as f:
    f.write(json.dumps({"id": mid, "threadId": rec.get("threadId"), "members": rec.get("members")}) + "\n")
appr = {k: rec[k] for k in ("id", "hash", "by", "words", "decision_id")}
appr["file"] = os.path.abspath(file)
if "mentions" in rec:  # drafts_sender.snapshot_approval: the chat binding is echoed whole or not at all
    appr.update(threadId=rec.get("threadId"), app=rec["app"], destination=rec["destination"], bodyHash=rec["bodyHash"],
                mentions=rec["mentions"], attachments=[{"name": a["name"], "hash": a["hash"]} for a in rec["attachments"]])
    if members:
        appr["members"] = members
if REAL:
    try:
        snap = real_sender.read_snapshot(mid, file)
    except real_sender.SendRefused as e:
        out(1, ok=False, sent=False, exit=1, error="real whosaid: %s" % e)
    real = real_sender.snapshot_approval(snap)
    if real != appr:
        out(1, ok=False, sent=False, exit=1, error="real whosaid echoes %s, the stub %s" % (real, appr))
    real_check("send")
appr["session"] = None
if (fx / "echo-short").exists():
    appr = {k: rec[k] for k in ("by", "words", "decision_id")}
if (fx / "echo-members").exists():
    appr["members"] = json.loads((fx / "echo-members").read_text())
thread = rec.get("threadId")
result = {"ok": True, "result": "sent", "sent": True, "box_emptied": True, "message_shown": True, "mid": "1700000000001"}
code = 0
if members:
    rows = chats()
    if (fx / "no-new-id").exists():
        result = {"ok": False, "result": "unconfirmed", "sent": None, "exit": 3, "retry": False,
                  "error": "Send was pressed and the message showed, but Teams named no id for the new chat",
                  "box_emptied": True, "message_shown": True, "mid": None}
        code = 3
    else:
        thread = "19:%032x@thread.v2" % (len(rows) + 1)
    chats_now = rows + [{"thread": thread or "19:preview-1", "members": members}]
    (fx / "chats.json").write_text(json.dumps(chats_now))
if (fx / "thread-says").exists():
    thread = json.loads((fx / "thread-says").read_text())
if (fx / "copies").exists():
    result = {"ok": False, "result": "unconfirmed", "sent": True, "error": "posted 2 copies", "exit": 3,
              "box_emptied": True, "message_shown": True, "mid": None}
    code = 3
    if (fx / "copies").read_text():  # whosaid's own words, and its retry field
        result.update(error=(fx / "copies").read_text(), retry=False)
receipt = {"id": mid, "chat": rec["destination"], "thread_id": thread, "hash": rec["hash"], "target": "T" * 32,
           "title": "Ann and Bo", "attempt_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), "approval": appr,
           "exit": code, **result}
if receipt.get("sent") is not True:
    receipt.pop("retry", None)
print(json.dumps(receipt))
sys.exit(code)
'''


class NewChatWhosaid(LivingBase):
    def setUp(self):
        super().setUp()
        stub = self.root / "stub"
        stub.mkdir()
        (stub / "whosaid").write_text("#!%s\n%s" % (sys.executable, WHOSAID))
        (stub / "whosaid").chmod(0o755)
        self.env["PATH"] = "%s:%s" % (stub, self.env["PATH"])
        (self.root / "chats.json").write_text("[]")
        self.setcfg_teams({"stageTarget": "agent-tab"})

    def setcfg_teams(self, teams):
        """The whosaid config; teams {} is the default stage target, the desktop app first (#843)."""
        run = [sys.executable, str(self.root / "adapter.py")]
        self.configure(
            adapter={"format": "whosaid", "list": ["whosaid", "drafts", "list", "--all", "--json"],
                     "show": ["whosaid", "drafts", "show", "{id}", "--json"]},
            teams=teams,
            replies={"teams": {"command": run + ["read", "{thread}", "{since}"],
                               "find": ["whosaid", "teams", "find", "--members-file", "{members_file}", "--json"]}},
            send={"command": ["env", "WHOSAID_DRAFTS_SEND=1", "whosaid", "drafts", "send", "{id}", "--approval-file",
                              "{approval_file}"], "apps": ["teams"]})

    def new(self, mid, *members, text="Kicking off the plan.\n", rc=0, attach=()):
        extra = [x for who in members for x in ("--member", who)] + [x for p in attach for x in ("--attachment", p)]
        out = self.add(mid, text, *extra, thread=None, chat="Ann and Bo", rc=rc)
        if rc == 0:
            self.fleet("verify", mid)
        return out

    def rows(self, name):
        return [json.loads(x) for x in self.lines(name)]

    def chats(self):
        return json.loads((self.root / "chats.json").read_text())

    def mode(self, name, value=""):
        (self.root / name).write_text(value if isinstance(value, str) else json.dumps(value))

    # ---- the way it goes

    def test_a_new_chat_draft_stages_with_its_members_and_sends_once(self):
        self.new("d", ANN, BO)
        card = self.preview("d")
        self.assertEqual(card["delivery"]["way"], "send", card)
        self.assertEqual(card["members"], [ANN, BO])
        self.approve("d")
        self.send("d")
        staged = self.rows("staged.jsonl")
        self.assertEqual([(x["id"], x["threadId"], x["members"]) for x in staged], [("d", None, [ANN, BO])])
        presses = self.rows("presses")
        self.assertEqual([(x["id"], x["threadId"], x["members"]) for x in presses], [("d", None, [ANN, BO])])
        made = self.chats()[0]["thread"]
        row = self.row("d")
        self.assertEqual(row["state"], "sent")
        self.assertEqual((row["threadId"], row["createdChat"]), (made, made))
        self.send("d", rc=1)  # the approval is spent: one press
        self.assertEqual(len(self.rows("presses")), 1)
        if os.environ.get("WHOSAID_REAL_LIB"):  # whosaid's own parsers took the stage file and the receipt
            self.assertEqual((self.root / "real-checks").read_text().split(), ["stage-file", "send"])

    def test_an_attachment_and_members_out_of_order_still_confirm(self):
        page = self.root / "plan.html"
        page.write_text("<p>plan</p>")
        self.new("d", CY, ANN, attach=[str(page)])
        self.approve("d")
        self.send("d")
        self.assertEqual([x["members"] for x in self.rows("presses")], [[CY, ANN]])
        row = self.row("d")
        self.assertEqual((row["state"], row["createdChat"]), ("sent", self.chats()[0]["thread"]))

    def test_the_default_stage_target_stages_a_new_chat_in_the_app(self):
        self.setcfg_teams({})
        self.new("d", ANN, BO)
        self.approve("d")
        self.send("d")
        self.assertIn("--app-only", self.rows("stage-argv")[0])
        self.assertEqual([x["members"] for x in self.rows("presses")], [[ANN, BO]])
        self.assertEqual(self.row("d")["createdChat"], self.chats()[0]["thread"])

    def test_the_default_stage_target_stops_at_a_chat_they_already_have(self):
        self.setcfg_teams({})
        self.new("d", ANN, BO)
        self.approve("d")
        self.mode("find-misses")
        (self.root / "chats.json").write_text(json.dumps([{"thread": OLD, "members": [ANN, BO]}]))
        out = self.send("d", rc=1)
        self.assertIn("--app-only", self.rows("stage-argv")[0])
        self.assertEqual((self.rows("presses"), self.row("d")["state"]), ([], "verified"))
        self.assertIn("members already have", out)
        self.assertNotIn("Traceback", out)  # the app stager's Fail is the entry point's own Fail
        self.assertEqual(len(self.rows("stage-argv")), 1)  # never retried in the agent's tab

    def test_the_next_draft_to_them_goes_to_the_chat_it_made(self):
        self.new("d", ANN, BO)
        self.approve("d")
        self.send("d")
        made = self.row("d")["createdChat"]
        self.new("e", BO, ANN, text="And the follow-up.\n")
        card = self.preview("e")
        self.assertEqual(card["delivery"]["way"], "send", card)
        self.approve("e")
        self.send("e")
        last = self.rows("staged.jsonl")[-1]
        self.assertEqual((last["id"], last["threadId"], last["has_members_key"]), ("e", made, False))
        self.assertEqual(self.rows("presses")[-1]["threadId"], made)
        self.assertEqual(self.row("e")["state"], "sent")
        self.assertEqual(len(self.chats()), 1)

    def test_a_draft_with_a_thread_is_staged_without_members(self):
        self.add("t", "To the old chat.\n", thread=OLD)
        self.fleet("verify", "t")
        self.approve("t")
        self.send("t")
        staged = self.rows("staged.jsonl")[-1]
        self.assertEqual((staged["threadId"], staged["has_members_key"]), (OLD, False))
        self.assertEqual(self.row("t")["state"], "sent")

    # ---- the receipt

    def unclear_after(self, mode, value=""):
        self.new("d", ANN, BO)
        self.approve("d")
        self.mode(mode, value)
        self.fleet("send", "d", desk="outbox", rc=None)
        row = self.row("d")
        self.assertEqual(row["state"], "delivery-unclear", row)
        self.assertNotIn("createdChat", row)
        self.assertEqual(len(self.rows("presses")), 1)
        self.send("d", rc=1)  # never a second press
        self.assertEqual(len(self.rows("presses")), 1)

    def test_other_members_in_the_echo_are_unclear(self):
        self.unclear_after("echo-members", [ANN, CY])

    def test_no_members_in_the_echo_is_unclear(self):
        self.unclear_after("echo-members", [])

    def test_the_short_echo_is_unclear_for_a_new_chat(self):
        self.unclear_after("echo-short")

    def test_an_empty_or_missing_new_thread_is_unclear(self):
        self.unclear_after("thread-says", "")

    def test_a_null_new_thread_is_unclear(self):
        self.unclear_after("thread-says", None)

    def test_teams_naming_no_new_id_is_unclear(self):
        self.unclear_after("no-new-id")

    def test_another_thread_than_the_approved_one_is_unclear(self):
        self.add("t", "To the old chat.\n", thread=OLD)
        self.fleet("verify", "t")
        self.approve("t")
        self.mode("thread-says", "19:ffeeddccbbaa99887766554433221100@thread.v2")
        self.fleet("send", "t", desk="outbox", rc=None)
        self.assertEqual(self.row("t")["state"], "delivery-unclear")

    def test_two_copies_are_sent_and_the_chat_is_recorded(self):
        self.new("d", ANN, BO)
        self.approve("d")
        self.mode("copies")
        self.fleet("send", "d", desk="outbox", rc=None)
        row = self.row("d")
        self.assertEqual(row["state"], "sent", row)
        made = self.chats()[0]["thread"]
        self.assertEqual((row.get("threadId"), row.get("createdChat")), (made, made))

    def test_two_copies_in_whosaids_own_words_are_sent_and_never_pressed_again(self):
        self.new("d", ANN, BO)
        self.approve("d")
        self.mode("copies", "Send posted 2 copies of the message. Check the chat before taking any further action")
        out = self.fleet("send", "d", desk="outbox", rc=None)
        self.assertEqual(self.row("d")["state"], "sent", out)
        self.fleet("send", "d", desk="outbox", rc=1)
        self.assertEqual(len(self.rows("presses")), 1)

    # ---- the approval guard

    def test_no_approval_or_a_changed_text_stages_and_presses_nothing(self):
        self.new("d", ANN, BO)
        self.preview("d")
        self.send("d", rc=1)
        self.approve("d")
        self.new("d", ANN, BO, text="Kicking off the plan, changed.\n")
        self.send("d", rc=1)
        self.assertEqual(self.rows("staged.jsonl"), [])
        self.assertEqual(self.rows("presses"), [])

    def test_a_chat_teams_shows_at_the_stage_stops_the_send(self):
        self.new("d", ANN, BO)
        self.approve("d")
        self.mode("find-misses")  # the lookup at the send still sees none; only Teams' New message shows the chat
        rows = [{"thread": OLD, "members": [ANN, BO]}]
        (self.root / "chats.json").write_text(json.dumps(rows))
        out = self.send("d", rc=1)
        self.assertEqual(self.rows("presses"), [])
        self.assertEqual(self.row("d")["state"], "verified")
        self.assertIn("members already have", out)
        calls = [json.loads(x) for x in self.lines("whosaid-calls")]
        self.assertEqual([c[:2] for c in calls if c[:1] == ["drafts"] and c[1] in ("stage-file", "send")],
                         [["drafts", "stage-file"]])

    def test_a_member_with_runs_of_spaces_is_refused(self):
        out = self.new("d", "Ann  Lee", BO, rc=1)
        self.assertIn("--member", out)


if __name__ == "__main__":
    unittest.main()

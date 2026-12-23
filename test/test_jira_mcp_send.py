#!/usr/bin/env python3
"""The outbox's Jira senders through the Atlassian MCP and through a command of the box's own (issue #724).

No Jira and no MCP: the MCP desk's part is played by the test (jira-body, then jira-posted with a made-up comment id
and read-back), and the command sender runs two scratch scripts that write down their argv and answer as told. Keys,
hosts and names are made up.
usage: test_jira_mcp_send.py [unittest args]
"""
import json
import os
from pathlib import Path
import re
import sys
import time
import unittest

HERE = Path(__file__).resolve().parent
sys.path[:0] = [str(HERE), str(HERE.parent / "lib")]
import outbox_living_base as living  # noqa: E402

KEY = "ABC-12"
TEXT = "The fix is in [PR 7](https://example.com/pr/7).\n"
API = "https://jira.example.com"
SAM = "Sam Example=accountid:acct-example-0001"  # made-up person and accountId (#945)
MENTIONED = "Thanks @Sam, the fix is in [PR 7](https://example.com/pr/7).\n"
POSTER = r'''import json, os, sys
fix = os.environ["FIXTURE"]
with open(os.path.join(fix, "post-argv"), "a") as f:
    f.write(json.dumps(sys.argv[1:]) + "\n")
with open(os.path.join(fix, "post-env"), "a") as f:
    f.write(json.dumps(sorted(os.environ)) + "\n")
ap = json.load(open(sys.argv[1]))
open(os.path.join(fix, "posted"), "w").write(open(ap["body_file"]).read())
if len(sys.argv) > 3:  # {mentions_file} (#945)
    open(os.path.join(fix, "mentions-got"), "w").write(open(sys.argv[3]).read())
how = open(os.path.join(fix, "post-how")).read().strip() if os.path.exists(os.path.join(fix, "post-how")) else "ok"
if how == "refuse":
    print(json.dumps({"ok": False, "sent": False}))
    sys.exit(3)
if how == "garbage":
    print("posted, maybe")
    sys.exit(0)
print(json.dumps({"ok": True, "messageId": "jira-comment:20088"}))
'''
READER = r'''import json, os, sys
fix = os.environ["FIXTURE"]
with open(os.path.join(fix, "read-argv"), "a") as f:
    f.write(json.dumps(sys.argv[1:]) + "\n")
over = os.path.join(fix, "read-says")
sys.stdout.write(open(over).read() if os.path.exists(over) else open(os.path.join(fix, "posted")).read())
'''


class JiraMcp(living.LivingBase):
    reads = False  # replies.jira: without it the kit can't read the issue's comments for these two senders (#890)

    def setUp(self):
        super().setUp()
        for k in [k for k in self.env if "TOKEN" in k.upper()]:  # the caller's own tokens are not the kit's (#831)
            del self.env[k]
        self.env.update(FLEET_NAME="OUTBOX")
        (self.root / "poster.py").write_text(POSTER)
        (self.root / "reader.py").write_text(READER)
        self.jira("mcp")

    def jira(self, sender, **block):
        cfg = {"switches": {"teams": True, "jira": True},
               "copy": {"command": [sys.executable, str(self.root / "adapter.py"), "copy", "{body_file}"]},
               "send": {"enabled": True, "apps": [], "builtin": ["jira"]},
               "jira": {"api": API, "sender": sender, **block}}
        if self.reads:
            cfg["replies"] = {"jira": {"command": [sys.executable, str(HERE / "outbox_reader.py"), "{thread}"]}}
        if sender == "rest":
            cfg["jira"]["auth"] = {"type": "bearer", "token": "cmd:/bin/false"}
        self.config.write_text(json.dumps(cfg))

    def command(self, *more):
        self.jira({"command": [sys.executable, str(self.root / "poster.py"), "{approval_file}", "{issue}", *more],
                   "readback": [sys.executable, str(self.root / "reader.py"), "{issue}", "{comment_id}"]})

    def ready(self, mid="j1", text=TEXT, key=KEY, extra=(), **kw):
        self.add(mid, text, *extra, app="jira", thread=key, chat="Issue " + key, **kw)
        self.fleet("verify", mid)

    def handed(self, mid="j1", **kw):
        """Send N for the card: the MCP sender hands the post to the desk. Returns the attempt id."""
        self.ready(mid, **kw)
        self.approve(mid)
        out = self.send(mid)
        got = re.search(r"^POST-MCP %s issue=(\S+) attempt=(\S+)$" % mid, out, re.M)
        self.assertTrue(got, out)
        self.assertEqual(got.group(1), kw.get("key", KEY))
        self.assertIn("with no comment id", out)
        self.assertEqual(self.row(mid)["state"], "delivery-unclear")
        return got.group(2)

    def body(self, mid, attempt, rc=0, desk="outbox", **env):
        return self.fleet("jira-body", mid, "--attempt", attempt, desk=desk, rc=rc, **env)

    def posted(self, mid, attempt, said=None, rc=0, cid="10077", desk="outbox"):
        if said is None:
            return self.fleet("jira-posted", mid, "--attempt", attempt, "--no-comment", desk=desk, rc=rc)
        said_file = self.root / ("readback-%s" % mid)
        said_file.write_text(said)  # the desk helper runs with no stdin; `-` reads stdin the same way
        return self.fleet("jira-posted", mid, "--attempt", attempt, "--comment-id", cid, "--readback-file",
                          str(said_file), desk=desk, rc=rc)

    def tickets(self):
        return sorted(p.name for p in (self.odir / "jira-mcp").glob("*")) if (self.odir / "jira-mcp").exists() else []

    def told(self):
        return "\n".join(self.inbox("DECIDE"))

    def test_press_before_ticket(self):
        self.ready()
        self.approve("j1")
        (self.root / "site/sitecustomize.py").write_text("""
import os, sys, time
from pathlib import Path
if sys.argv[0].endswith("fleet_jira_mcp.py"):
    root = Path(os.environ["FIXTURE"])
    (root / "started").touch()
    due = time.monotonic() + 15
    while (root / "wait").exists() and time.monotonic() < due:
        time.sleep(.02)
""")
        (self.root / "wait").touch()
        p = self.start("send", "j1", desk="outbox", signal="started", PYTHONPATH=str(self.root / "site"))
        report = self.fleet("hand-sent", "j1", desk="outbox", rc=1)
        (self.root / "wait").unlink()
        out = p.communicate(timeout=45)[0]
        self.assertIn("sent 1", report)
        self.assertNotIn("POST-MCP", out)
        self.assertIn("held", out)
        self.assertNotIn("mcpPost", self.row("j1"))
        self.body("j1", self.row("j1")["approval"], rc=1)

    def test_press_after_ticket(self):
        attempt = self.handed()
        report = self.fleet("hand-sent", "j1", desk="outbox", rc=1)
        out = self.body("j1", attempt, rc=1)
        self.assertNotIn(TEXT.strip(), out)
        self.assertIn("held", out)
        self.assertIn("sent 1", report)
        self.env.pop("FLEET_NAME")
        self.assertTrue(self.typed("not sent 1").get("run"))
        self.body("j1", attempt, rc=1)

    def test_another_hold_before_body(self):
        attempt = self.handed()
        self.ready("j2", extra=("--separate",))
        self.fleet("hand-sent", "j2", desk="outbox", rc=1)
        out = self.body("j1", attempt, rc=1)
        self.assertIn("held", out)
        self.assertNotIn(TEXT.strip(), out)

    # ---- the card

    def test_a_jira_draft_gets_a_send_card(self):
        for sender, says in (("mcp", "Atlassian MCP, add only"), ("command", "jira.sender command posts it")):
            with self.subTest(sender=sender):
                self.command() if sender == "command" else self.jira("mcp")
                mid = "c-" + sender
                self.ready(mid, key="ABC-%d" % len(sender))
                card = self.preview(mid)
                self.assertEqual(card["delivery"]["way"], "send", card)
                self.assertIn(says, card["delivery"]["reason"])
                text, number = self.card(mid)
                self.assertIn("Send card: %d " % number, text)
                self.assertIn("Jira issue ABC-%d on jira.example.com" % len(sender), text)
        self.assertEqual(self.tickets(), [])
        self.assertFalse((self.root / "post-argv").exists())

    def test_a_bad_sender_setting_is_copy_only(self):
        for bad in ("smoke", {"command": ["x", "{approval_file}"]}, {"command": ["x", "{token}"], "readback": ["y"]},
                    {"command": ["x", "{approval_file}"], "readback": ["y", "{issue}"]}, ["mcp"]):
            with self.subTest(bad=bad):
                self.jira(bad)
                rows = {x["app"]: x for x in json.loads(self.fleet("switches", "--json"))}
                self.assertEqual(rows["jira"]["way"], "copy", rows["jira"])

    def test_a_junk_sender_gets_a_copy_card_that_names_the_setting(self):
        for i, junk in enumerate(([], ["mcp"], 5, None, "smoke")):
            with self.subTest(junk=junk):
                self.jira("mcp")
                self.ready("junk%d" % i)
                self.jira(junk)
                card = self.preview("junk%d" % i)
                self.assertEqual(card["delivery"]["way"], "copy", card)
                self.assertIn("jira.sender must be rest, mcp or", card["delivery"]["reason"])

    # ---- MCP: posted once, read back

    def test_send_n_posts_once_through_the_desk_and_records_the_comment(self):
        attempt = self.handed()
        self.assertEqual(self.tickets(), [attempt])
        self.assertEqual(self.row("j1")["mcpPost"]["issue"], KEY)
        self.assertEqual(self.body("j1", attempt), TEXT.rstrip())  # the exact approved Markdown
        out = self.posted("j1", attempt, said="The fix is in [PR 7|https://example.com/pr/7].")
        self.assertIn("OK sent j1 (message jira-comment:10077), read back and matched", out)
        row = self.row("j1")
        self.assertEqual((row["state"], row["messageId"], row.get("sentProof"), row.get("flag")),
                         ("sent", "jira-comment:10077", "readback", None))
        self.assertNotIn("mcpPost", row)
        self.assertIn("sent", self.told())
        self.assertEqual(list(self.odir.glob("send-*")), [])

    def test_a_second_send_and_a_second_body_or_record_are_refused(self):
        attempt = self.handed()
        self.assertIn("spent", self.send("j1", rc=1))  # the approval is spent: no second hand-off
        self.assertEqual(self.tickets(), [attempt])
        self.body("j1", attempt)
        self.assertIn("handed out already", self.body("j1", attempt, rc=1))
        self.posted("j1", attempt, said=TEXT)
        self.assertIn("no Jira MCP post waiting", self.posted("j1", attempt, said=TEXT, rc=1))
        self.assertIn("no Jira MCP post waiting", self.body("j1", attempt, rc=1))
        self.send("j1", rc=1)
        self.assertEqual(self.row("j1")["state"], "sent")

    def test_only_the_outbox_desk_runs_the_mcp_steps(self):
        attempt = self.handed()
        self.body("j1", attempt, rc=1, desk="decide")
        self.posted("j1", attempt, said=TEXT, rc=1, desk="decide")
        self.body("j1", attempt)  # the refused runs claimed nothing

    def test_the_read_back_on_stdin_as_the_role_text_says(self):
        """OUTBOX has no Write tool, so the role text pipes the read-back in: `--readback-file -`."""
        attempt = self.handed()
        self.body("j1", attempt)
        said = self.root / "said"
        said.write_text("The fix is in [PR 7|https://example.com/pr/7].")
        piped = [living.FLEET, "outbox", "jira-posted", "j1", "--attempt", attempt, "--comment-id", "10077",
                 "--readback-file", "-"]
        argv = self.argv("status", desk="outbox")[:-3] + ["sh", "-c", 'exec "$@" < "$SAID"', "sh"] + piped
        p = living.subprocess.run(argv, env=dict(self.env, SAID=str(said)), stdout=living.subprocess.PIPE,
                                  stderr=living.subprocess.STDOUT, encoding="utf-8", timeout=90)
        self.assertEqual(p.returncode, 0, p.stdout)
        self.assertIn("read back and matched", p.stdout)
        self.assertEqual((self.row("j1")["state"], self.row("j1").get("sentProof")), ("sent", "readback"))

    def test_a_record_before_the_body_was_handed_out_is_refused(self):
        attempt = self.handed()
        self.assertIn("never handed out", self.posted("j1", attempt, said=TEXT, rc=1))

    def test_another_attempt_id_is_refused(self):
        attempt = self.handed()
        for other in ("x" + attempt, "../" + attempt, "", "-"):
            with self.subTest(other=other):
                self.body("j1", other, rc=None)
                self.assertEqual(self.row("j1")["state"], "delivery-unclear")
        self.body("j1", attempt)

    # ---- approvals

    def test_an_edited_draft_voids_its_approval(self):
        self.ready()
        self.approve("j1")
        self.add("j1", "Another text.\n", app="jira", thread=KEY, chat="Issue " + KEY)
        self.send("j1", rc=1)
        self.fleet("verify", "j1")
        self.assertIn("draft changed", self.send("j1", rc=1))
        self.assertEqual(self.tickets(), [])

    def test_another_sender_voids_the_approval(self):
        self.ready()
        self.approve("j1")
        self.command()
        self.send("j1", rc=None)
        self.assertNotEqual(self.row("j1")["state"], "sent")
        self.assertEqual(self.tickets(), [])
        self.assertFalse((self.root / "post-argv").exists())
        self.reads = True  # the kit's own sender reads the comments from Jira, and there is none here
        self.jira("rest")
        self.ready("j2", key="ABC-13")
        self.approve("j2")
        self.jira("mcp")
        self.send("j2", rc=None)
        self.assertEqual(self.tickets(), [])

    def test_a_hash_mismatch_is_refused(self):
        attempt = self.handed()
        (self.odir / "jira-mcp" / attempt / "body").write_text("Something else.\n")
        self.assertIn("hash mismatch", self.body("j1", attempt, rc=1))
        self.assertEqual(self.row("j1")["state"], "delivery-unclear")
        self.ready("j2", key="ABC-13")  # control: the hash of the snapshot itself is checked before any ticket
        self.approve("j2")
        rows = [json.loads(x) for x in (self.odir / "approvals.jsonl").read_text().splitlines()]
        rows[-1]["bodyHash"] = "0" * 64
        (self.odir / "approvals.jsonl").write_text("".join(json.dumps(r) + "\n" for r in rows))
        self.send("j2", rc=None)
        self.assertEqual(self.tickets(), [attempt])

    # ---- a new comment after the card (#890)

    def test_without_a_reader_the_card_says_nothing_checks(self):
        self.ready()
        card = self.card("j1")[0]
        self.assertIn("Chat not read: jira.sender mcp gives the kit no way to read the issue's comments", card)
        self.assertIn("Nothing checks for a new reply", card)

    def test_with_a_reader_a_new_comment_stops_the_hand_over(self):
        self.reads = True
        chat = self.root / "comments.json"
        self.env["OUTBOX_CHAT"] = str(chat)
        for mid, key, sender in (("j1", KEY, self.jira), ("j2", "ABC-13", lambda _: self.command())):
            with self.subTest(mid):
                chat.write_text("[]")
                sender("mcp")
                self.ready(mid, key=key)
                self.approve(mid)
                chat.write_text(json.dumps([{"id": "c1", "at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), "own": False, "text": "wait"}]))
                self.assertIn("1 new message", self.send(mid, rc=1))
                self.send(mid, rc=1)
        self.assertEqual(self.tickets(), [])
        self.assertFalse((self.root / "post-argv").exists())

    # ---- read-back, failures, the tick

    def test_a_read_back_mismatch_is_flagged_and_never_retried(self):
        for n, (said, why) in enumerate((("The fix is NOT in [PR 7|https://example.com/pr/7].", "differs"),
                                          ("", "could not be read back"))):
            with self.subTest(said=said):
                mid = "m%d" % n
                attempt = self.handed(mid, key="ABC-4%d" % n)
                self.body(mid, attempt)
                out = self.posted(mid, attempt, said=said)
                self.assertIn("unverified", out)
                self.assertIn(why, out)
                row = self.row(mid)
                self.assertEqual(row["state"], "sent")
                self.assertTrue(row["flag"].startswith("sent-unverified: "), row)
                self.assertIn("Sent unverified", self.told())
                self.send(mid, rc=1)
                self.body(mid, attempt, rc=1)
                # recorded by OUTBOX from the read-back, not on a person's word: `not sent N` can't reopen it
                self.assertIn("not on a person's word",
                              self.fleet("mark-unsent", mid, "--reason", "test", desk="decide", rc=1))
                self.assertEqual(self.row(mid)["state"], "sent")

    def test_a_failed_mcp_call_stays_unclear_and_decide_is_asked(self):
        attempt = self.handed()
        self.body("j1", attempt)
        self.assertIn("Nothing is posted again", self.posted("j1", attempt))
        row = self.row("j1")
        self.assertEqual(row["state"], "delivery-unclear")
        self.assertTrue(row["mcpPost"].get("failed"))
        self.tick()
        self.assertTrue([q for q in self.questions() if "j1" in json.dumps(q)], self.questions())
        self.body("j1", attempt, rc=1)

    def test_the_tick_waits_out_the_grace_then_asks(self):
        attempt = self.handed()
        self.tick()
        self.assertEqual([q for q in self.questions() if "j1" in json.dumps(q)], [])
        self.tick(FLEET_OUTBOX_MCP_GRACE="0")
        self.assertTrue([q for q in self.questions() if "j1" in json.dumps(q)])
        self.assertIn("waited too long", self.body("j1", attempt, rc=1, FLEET_OUTBOX_MCP_GRACE="0"))

    # ---- the command sender

    def test_the_command_sender_posts_once_and_reads_back(self):
        self.command()
        self.ready()
        self.approve("j1")
        out = self.send("j1")
        self.assertIn("OK sent j1 (message jira-comment:20088)", out)
        argv = [json.loads(x) for x in self.lines("post-argv")]
        self.assertEqual(len(argv), 1)
        self.assertEqual(argv[0][1], KEY)
        self.assertEqual(self.lines("read-argv"), [json.dumps([KEY, "20088"])])
        self.assertEqual((self.root / "posted").read_text(), TEXT.rstrip())
        row = self.row("j1")
        self.assertEqual((row["state"], row["messageId"], row.get("flag")), ("sent", "jira-comment:20088", None))
        self.send("j1", rc=1)
        self.assertEqual(len(self.lines("post-argv")), 1)
        self.assertFalse(any("TOKEN" in x.upper() for x in self.lines("post-env")[0:1] for x in json.loads(x)))

    def test_the_command_sender_flags_a_read_back_mismatch(self):
        self.command()
        (self.root / "read-says").write_text("Something else entirely.")
        self.ready()
        self.approve("j1")
        out = self.send("j1")
        self.assertIn("unverified", out)
        self.assertIn("differs", out)
        row = self.row("j1")
        self.assertEqual(row["state"], "sent")
        self.assertTrue(row["flag"].startswith("sent-unverified: "), row)
        self.assertIn("Sent unverified", self.told())

    def test_the_command_sender_refusal_and_garbage(self):
        self.command()
        (self.root / "post-how").write_text("refuse")
        self.ready()
        self.approve("j1")
        self.send("j1", rc=None)
        self.assertNotEqual(self.row("j1")["state"], "sent")
        self.assertEqual(self.lines("read-argv"), [])
        (self.root / "post-how").write_text("garbage")
        self.ready("j2", key="ABC-13")
        self.approve("j2")
        self.assertIn("unclear", self.send("j2"))
        self.assertEqual(self.row("j2")["state"], "delivery-unclear")
        self.send("j2", rc=1)  # never retried
        self.assertEqual(len(self.lines("post-argv")), 2)

    # ---- @mentions by accountId (#945)

    def test_the_command_sender_gets_the_mentions_and_reads_them_back(self):
        self.command("{mentions_file}")
        self.ready(text=MENTIONED, extra=("--mention", SAM))
        (self.root / "read-says").write_text(
            "Thanks [~accountid:acct-example-0001], the fix is in [PR 7|https://example.com/pr/7].")
        self.approve("j1")
        out = self.send("j1")
        self.assertIn("OK sent j1 (message jira-comment:20088)", out)
        self.assertEqual(json.loads((self.root / "mentions-got").read_text()),
                         [{"name": "Sam Example", "accountId": "acct-example-0001"}])
        self.assertIsNone(self.row("j1").get("flag"))
        self.assertEqual(self.row("j1").get("sentProof"), "readback")  # the match is recorded (#945)
        # control: a comment that reads back the @Sam as plain text is flagged, and never posted again
        (self.root / "read-says").unlink()
        self.ready("j2", text=MENTIONED, key="ABC-13", extra=("--mention", SAM))
        self.approve("j2")
        out = self.send("j2")
        self.assertIn("unverified", out)
        self.assertIn("differs", out)
        self.assertTrue(self.row("j2")["flag"].startswith("sent-unverified: "))
        self.assertNotIn("sentProof", self.row("j2"))
        self.assertEqual(len(self.lines("post-argv")), 2)

    def test_mentions_never_go_by_a_path_that_cant_make_them(self):
        for mid, setup, says in (("n1", self.command, "doesn't take {mentions_file}"),
                                 ("n2", lambda: self.jira("mcp"), "can't be proven to make a real @mention")):
            with self.subTest(mid):
                setup()
                self.ready(mid, text=MENTIONED, key="ABC-2%s" % mid[1], extra=("--mention", SAM))
                card = self.preview(mid)
                self.assertEqual(card["delivery"]["way"], "copy", card)
                self.assertIn(says, card["delivery"]["reason"])
        self.assertEqual(self.tickets(), [])
        self.assertFalse((self.root / "post-argv").exists())
        self.command("{mentions_file}")  # control: a command that takes the mentions sends it
        self.assertEqual(self.preview("n1")["delivery"]["way"], "send")

    def test_an_at_name_no_mention_covers_is_never_handed_out(self):
        for mid, setup in (("a1", lambda: self.jira("mcp")), ("a2", self.command)):
            with self.subTest(mid):
                setup()
                self.ready(mid, text="Thanks @Pat.\n", key="ABC-3%s" % mid[1])
                self.approve(mid)
                self.assertIn("no --mention covers", self.send(mid, rc=1))
        self.assertEqual(self.tickets(), [])
        self.assertFalse((self.root / "post-argv").exists())

    # ---- never edit, never delete

    def test_no_code_path_edits_or_deletes_a_comment(self):
        root = HERE.parent
        code = "\n".join((root / "lib" / name).read_text() for name in (
            "fleet_jira_send.py", "fleet_jira_mcp.py", "fleet_jira_command.py", "fleet_outbox_living.py"))
        self.assertIsNone(re.search(r"""method\s*=\s*["'](?:PUT|DELETE|PATCH)""", code))
        self.assertIsNone(re.search(r"commentId", code))
        self.assertIsNone(re.search(r"deleteComment|editComment|updateComment", code, re.I))
        for role in sorted((root / "roles").glob("outbox*")):
            text = role.read_text()
            self.assertIsNone(re.search(r"commentId\s*[:=]", text), role.name)
        self.assertIn("no comment id", (root / "roles" / "outbox.md").read_text())


class CommentEditHook(unittest.TestCase):
    """#724: OUTBOX's PreToolUse hook denies addOrEditJiraIssueComment whenever its input names a comment id."""

    def hook(self, tool, tool_input, role="outbox"):
        import subprocess
        out = subprocess.run([sys.executable, str(HERE.parent / "lib" / "fleet_role_guard.py"), "hook", role],
                             input=json.dumps({"hook_event_name": "PreToolUse", "tool_name": tool,
                                               "tool_input": tool_input}),
                             capture_output=True, text=True, timeout=30)
        self.assertEqual(out.returncode, 0, out.stderr)
        return json.loads(out.stdout)["hookSpecificOutput"]["permissionDecision"] if out.stdout.strip() else "silent"

    def test_an_edit_is_denied_and_an_add_passes(self):
        tool = "mcp__atlassian__addOrEditJiraIssueComment"
        add = {"cloudId": "c1", "issueIdOrKey": "ABC-1", "commentBody": "hi"}
        self.assertEqual(self.hook(tool, add), "silent")  # control: an add passes
        self.assertEqual(self.hook(tool, dict(add, commentId=None)), "silent")
        self.assertEqual(self.hook(tool, dict(add, commentId="")), "silent")
        for key in ("commentId", "comment_id", "CommentID", "comment-id", "existingCommentId"):
            self.assertEqual(self.hook(tool, dict(add, **{key: "10001"})), "deny", key)
        self.assertEqual(self.hook(tool, dict(add, options={"commentId": 7})), "deny")  # nested
        self.assertEqual(self.hook("mcp__plugin_x_jira__addOrEditJiraIssueComment", dict(add, commentId="9")), "deny")
        self.assertEqual(self.hook("mcp__atlassian__getJiraIssue", dict(add, commentId="9")), "silent")  # other tools
        self.assertEqual(self.hook(tool, dict(add, commentId="9"), role="worker"), "deny")  # built in for every role

    def test_the_outbox_settings_route_the_tool_through_the_hook(self):
        pre = json.loads((HERE.parent / "roles" / "outbox.claude.json").read_text())["hooks"]["PreToolUse"]
        matchers = [h["matcher"] for h in pre if "hook outbox" in h["hooks"][0]["command"]]
        self.assertTrue(any(re.fullmatch(m, "mcp__atlassian__addOrEditJiraIssueComment") for m in matchers))
        self.assertFalse(any(re.fullmatch(m, "mcp__atlassian__getJiraIssue") for m in matchers))


if __name__ == "__main__":
    unittest.main()

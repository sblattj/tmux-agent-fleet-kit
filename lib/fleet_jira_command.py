"""The outbox's Jira sender for a command of the box's own (issue #724): `jira.sender: {"command": [...], "readback": [...]}`.

The outbox's send verb starts it with the private snapshot of an approval that is already spent, like the REST sender.
It checks the snapshot the same way (approved, spent, the body hash, the issue, the host), then runs

  command   argv with {approval_file} (the snapshot receipt; its body_file is the approved Markdown), {issue} and,
            optionally, {mentions_file}. It posts one comment and prints, as its last line, {"ok": true, "messageId":
            "jira-comment:ID"} with exit 0; {"ok": false, "sent": false} with exit 3 when it proved nothing was posted.
            Anything else is unclear.
            Issue #945: {mentions_file} is a JSON file, [{"name": "Full Name", "accountId": ID}] in the draft's order,
            and passing it is how the command says it makes each @First a real mention by accountId. A draft with
            mentions is never given to a command that doesn't pass it (mentions-command), and a draft whose @Names and
            mentions don't agree is sent by no sender (fleet_jira_send.mention_problem).
  readback  argv with {issue} and {comment_id}: prints that comment's body (an ADF doc as JSON, wiki markup or text).
            The kit compares it with the approved text (fleet_jira_send.same_text, mention-aware: a mention is its
            accountId, so a plain-text @Name is a difference) and writes the verdict next to the snapshot; the send
            verb records a difference, or a read-back that failed, as sent with a `sent-unverified` flag and tells
            DECIDE.

Only those placeholders are filled, so no token reaches either argv from the kit; the commands read their own
credentials. Neither is ever run twice for one approval (an O_EXCL started file), and nothing here edits or deletes a
comment.

  exit 0  posted: {"ok": true, "messageId": "jira-comment:<id>"}
  exit 3  nothing was sent: {"ok": false, "sent": false, "reason": CODE}
  exit 4  unclear

usage: fleet_jira_command.py APPROVAL_FILE
"""
import json
import os
import subprocess
import sys

_LIB = os.path.dirname(os.path.abspath(__file__))
if _LIB not in sys.path:
    sys.path.insert(0, _LIB)

import fleet_jira_send as jira  # noqa: E402

BUILTIN = "builtin:jira-command"
NOT_SENT, UNCLEAR = 3, 4
COMMAND_TIMEOUT, READBACK_TIMEOUT = 60, 30  # seconds; together below the outbox's 120
VERDICT = jira.VERDICT  # match | differs | failed, in the snapshot folder while the send verb runs
MENTIONS_FILE = "mentions.json"

reason_of = jira.reason_of
code_of = jira.code_of


def timeout(name, longest):
    try:
        return min(longest, max(.1, float(os.environ[name])))  # shorter only, for tests
    except (KeyError, ValueError):
        return longest


def run(argv, limit):
    """(exit, stdout) of one run in its own session, or (None, "") on a timeout or a command that can't start."""
    try:
        p = subprocess.run(argv, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                           timeout=limit, start_new_session=True)
    except (OSError, ValueError, subprocess.SubprocessError):
        return None, ""
    return p.returncode, p.stdout.decode("utf-8", "replace")


def last_json(out):
    lines = [x for x in out.splitlines() if x.strip()]
    try:
        got = json.loads(lines[-1]) if lines else None
    except (ValueError, RecursionError):
        return None
    return got if isinstance(got, dict) else None


def comment_id(got):
    mid = got.get("messageId") if got else None
    cid = mid[len("jira-comment:"):] if isinstance(mid, str) and mid.startswith("jira-comment:") else None
    return cid if cid and jira.COMMENT_ID.fullmatch(cid) else None


def main(argv):
    try:
        if len(argv) != 1:
            raise jira.NotSent("not-approved")
        folder, text, key, chat, mentions = jira.load(argv[0], with_mentions=True)
        block = jira.read_block()
        why = jira.settings_error(block)
        if why or jira.sender_of(block) != "command":
            raise jira.NotSent("no-host" if why == jira.REASONS["no-host"] else "no-auth" if why else "sender-changed")
        if jira.target(block["api"], key) != chat:
            raise jira.NotSent("host-changed")
        code = jira.mentions_refusal(block, mentions) or jira.mention_problem(text, mentions)
        if code:
            raise jira.NotSent(code)  # issue #945: never a plain-text @Name
        if len(text) > jira.MAX_BODY:
            raise jira.NotSent("too-long")
        fill = {"{approval_file}": os.path.abspath(argv[0]), "{issue}": key,
                "{mentions_file}": os.path.join(folder, MENTIONS_FILE)}
        command = [jira.PLACEHOLDER.sub(lambda m: fill[m[0]], x) for x in block["sender"]["command"]]
        try:
            jira.write(folder, "started", "")
        except FileExistsError:
            return UNCLEAR  # another run of this very snapshot may have posted
        if any("{mentions_file}" in x for x in block["sender"]["command"]):  # after started: one run only gets here
            jira.write(folder, MENTIONS_FILE, json.dumps(
                [{"name": name, "accountId": acct} for name, acct in jira.jira_mentions(mentions)]))
    except jira.NotSent as e:
        print(json.dumps({"ok": False, "sent": False, "reason": str(e)}))
        return NOT_SENT
    except Exception:
        print(json.dumps({"ok": False, "sent": False, "reason": "failed"}))
        return NOT_SENT
    rc, out = run(command, timeout("FLEET_JIRA_COMMAND_TIMEOUT", COMMAND_TIMEOUT))
    got = last_json(out)
    if rc == NOT_SENT and got and got.get("ok") is False and got.get("sent") is False:
        print(json.dumps({"ok": False, "sent": False, "reason": "command-refused"}))
        return NOT_SENT
    cid = comment_id(got) if rc == 0 and got and got.get("ok") is True else None
    if not cid:
        return UNCLEAR  # it may have posted; only the human can say what came of it
    fill = {"{issue}": key, "{comment_id}": cid}
    rb_rc, said = run([jira.PLACEHOLDER.sub(lambda m: fill[m[0]], x) for x in block["sender"]["readback"]],
                      timeout("FLEET_JIRA_READBACK_TIMEOUT", READBACK_TIMEOUT))
    verdict = "failed" if rb_rc != 0 else "match" if jira.same_text(text, said, mentions or None) else "differs"
    try:
        jira.write(folder, VERDICT, verdict)
    except OSError:
        pass  # no verdict file reads as failed: sent, unverified
    print(json.dumps({"ok": True, "messageId": "jira-comment:%s" % cid}))
    return 0


verdict_of = jira.verdict_of  # match, differs or failed for a receipt's snapshot; failed when nothing was written


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))

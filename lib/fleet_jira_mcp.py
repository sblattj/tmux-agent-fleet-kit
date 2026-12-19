"""The outbox's Jira sender for the Atlassian MCP (issue #724): the OUTBOX desk posts the approved text, the kit checks it.

A python process can't call an MCP tool; the OUTBOX desk session can. So with `jira.sender: "mcp"` a send is three steps,
and every check stays in the kit:

  1. begin   the outbox's send verb spends the approval, as for every sender, and runs this file under the snapshot's
             lease. It checks the snapshot like the REST sender does (approved, spent, the body hash, the issue, the host)
             and writes one post ticket, `outbox/jira-mcp/<approval>/` (mkdir, so once per approval ever): the exact
             approved text, its hash and the issue key. It exits HANDOFF; the send verb prints `POST-MCP ID issue=KEY
             attempt=A` and leaves the draft delivery-unclear with an `mcpPost` mark.
  2. post    the desk runs `jira-body ID --attempt A`, which checks the hashes again and prints the approved text once
             (a second run is refused), then calls the MCP's add-comment tool once with the issue key and that text and
             never a comment id, so it can only add.
  3. record  `jira-posted ID --attempt A --comment-id CID` reads the comment back through the box's replies.jira command
             (issue #980); this process can't call an MCP tool, so without that command the desk reads it and adds
             `--readback-file -`. It is compared with the approved text (fleet_jira_send.compared; ADF, HTML or text).
             Same: sent, `jira-comment:CID`. Not proven the same: sent, flagged `sent-unverified` with the reason, and
             DECIDE hears it. `--no-comment` (the MCP call failed): it stays unclear and DECIDE is
             asked. Nothing is ever posted again by the kit, and nothing edits or deletes a comment.

Issue #945: a draft with mentions never goes this way (mentions-mcp, refused on the card already): the desk hands the
MCP the approved Markdown, and nothing here can prove the tool turns an @First into a real mention by accountId rather
than plain text. An @Name that no mention covers is refused the same way (mention-loose). Such a draft goes by the
REST sender on Cloud or a jira.sender command that takes {mentions_file}.

While a ticket waits for step 3 the tick leaves it alone for MCP_GRACE; after that it is an ordinary unclear delivery,
and step 2 is refused.

  exit 5  handed off: {"handoff": "mcp", "issue": KEY}
  exit 3  nothing was sent: {"ok": false, "sent": false, "reason": CODE}
  exit 4  unclear: a ticket for this approval already exists

usage: fleet_jira_mcp.py APPROVAL_FILE
"""
import hashlib
import json
import os
import re
import sys
import time

_LIB = os.path.dirname(os.path.abspath(__file__))
if _LIB not in sys.path:
    sys.path.insert(0, _LIB)

import fleet_jira_send as jira  # noqa: E402

BUILTIN = "builtin:jira-mcp"
NOT_SENT, UNCLEAR, HANDOFF = 3, 4, 5
TICKETS = "jira-mcp"
APPROVAL = re.compile(r"[A-Za-z0-9_.-]{1,80}")
MCP_GRACE = (float(os.environ["FLEET_OUTBOX_MCP_GRACE"])
             if os.environ.get("FLEET_OUTBOX_MCP_GRACE") else 1800)  # seconds; tests shorten it

reason_of = jira.reason_of
code_of = jira.code_of


def ticket_dir(odir, approval):
    if not (isinstance(approval, str) and APPROVAL.fullmatch(approval) and approval.strip(".")):
        raise ValueError("bad attempt id")
    return os.path.join(odir, TICKETS, approval)


def write_new(path, data):
    with open(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "wb") as f:
        f.write(data)


def main(argv):
    try:
        if len(argv) != 1:
            raise jira.NotSent("not-approved")
        folder, text, key, chat, mentions = jira.load(argv[0], with_mentions=True)
        with open(argv[0], encoding="utf-8") as f:
            ap = json.load(f)
        block = jira.read_block()
        why = jira.settings_error(block)
        if why or jira.sender_of(block) != "mcp":
            raise jira.NotSent("no-host" if why == jira.REASONS["no-host"] else "no-auth" if why else "sender-changed")
        if jira.target(block["api"], key) != chat:
            raise jira.NotSent("host-changed")
        code = jira.mentions_refusal(block, mentions) or jira.mention_problem(text, mentions)
        if code:
            raise jira.NotSent(code)  # issue #945: never a plain-text @Name
        if len(text) > jira.MAX_BODY:
            raise jira.NotSent("too-long")
        body = text.encode("utf-8")
        if hashlib.sha256(body).hexdigest() != ap["bodyHash"]:
            raise jira.NotSent("not-approved")  # load() checked it too; the ticket is written from these very bytes
        tickets = os.path.join(os.path.dirname(folder), TICKETS)
        os.makedirs(tickets, mode=0o700, exist_ok=True)
        where = ticket_dir(os.path.dirname(folder), ap["approval"])
        try:
            os.mkdir(where, 0o700)
        except FileExistsError:
            return UNCLEAR  # this approval was handed off before: only the human can say what came of it
        write_new(os.path.join(where, "body"), body)
        write_new(os.path.join(where, "ticket.json"), json.dumps({
            "id": ap["id"], "approval": ap["approval"], "issue": key, "chatId": chat, "bodyHash": ap["bodyHash"],
            "at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())}).encode("utf-8"))
        print(json.dumps({"handoff": "mcp", "issue": key}))
        return HANDOFF
    except jira.NotSent as e:
        code = str(e)
    except Exception:
        code = "failed"
    print(json.dumps({"ok": False, "sent": False, "reason": code}))
    return NOT_SENT


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))

"""Revocable GitHub PR grants and their action receipts."""
import argparse
from contextlib import closing, contextmanager
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import sqlite3
import subprocess
import sys
from urllib.parse import quote

import fleet_mesh as mesh


REPO = r"[a-zA-Z0-9_-]+/[a-zA-Z0-9_.-]+"
PR = re.compile(rf"({REPO})#([1-9][0-9]*)")
SHA = re.compile(r"[a-f0-9]{40}")
YES = "Yes, grant standing PR actions"
ACTIONS = ("comment", "reply", "review", "approve", "merge", "push-base")
WRITES_BASE = ("merge", "push-base")


class Refused(ValueError):
    pass


class HostError(ValueError):
    def __init__(self, message, rejected=False):
        super().__init__(message)
        self.rejected = rejected


def now():
    return datetime.now(timezone.utc).isoformat(timespec="microseconds")


def timestamp(text):
    try:
        value = datetime.fromisoformat(text.replace("Z", "+00:00"))
        return value.astimezone(timezone.utc).isoformat(timespec="microseconds") if value.tzinfo else None
    except (AttributeError, ValueError):
        return None


def key_for(text):
    hit = PR.fullmatch(text)
    if not hit or hit[1].split("/")[1] in (".", ".."):
        raise argparse.ArgumentTypeError("expected OWNER/REPO#NUMBER")
    return text.lower()


def decision(key, cid):
    if not re.fullmatch(r"Q[1-9][0-9]*", cid):
        raise Refused("expected DECIDE call Q<number>")
    call = mesh.get_decision(cid)
    question = f"Authorize standing PR actions for {key} until stopped or closed?"
    if not call or call.get("id") != cid or call.get("question") != question or call.get("status") != "answered":
        raise Refused("no answered standing grant call for this PR")
    if call.get("answeredRev", call.get("rev", 1)) != call.get("rev", 1):
        raise Refused("grant answer was for a previous call revision")
    rows = [r for r in mesh._parse_lines(mesh.decisions_log_path()) if r.get("id") == cid]
    row = rows[-1] if rows else {}
    words = row.get("verbatim", "")
    picks = {f"{o['letter']}: {YES}".lower(): o["letter"] for o in mesh.option_list(call) if o["text"] == YES}
    expanded = mesh.answer_with_text(call, words)
    answered = timestamp(call.get("answeredAt"))
    # A desk answer can have two log rows. The desk script preserves what the operator typed,
    # while the mesh row names the sender and may expand a bare option letter.
    via_desk = row.get("by") == mesh.desk_name() or (
        set(row) == {"id", "at", "asker", "verbatim", "relayedTo"}
        and any(r.get("by") == mesh.desk_name() and r.get("verbatim") == expanded
                and not r.get("warning") and r.get("human") is not False for r in rows[:-1]))
    via_pick = (not row.get("by") and row.get("via") == "ui"
                and row.get("frontend") in ("web", "cli", "tui") and row.get("kind") in ("pick", "own"))
    if (not (via_desk or via_pick) or row.get("human") is False or row.get("warning") or not answered
            or expanded != call.get("answer") or expanded.strip().lower() not in ({"yes", YES.lower()} | picks.keys())):
        raise Refused("missing an explicit current grant answer from DECIDE")
    if via_pick and row.get("kind") == "pick":
        words = picks.get(words.strip().lower(), words)
    return words, call["answeredAt"], answered


SCHEMA = """
CREATE TABLE IF NOT EXISTS grants (
    call TEXT PRIMARY KEY, pr TEXT NOT NULL, pr_id INTEGER NOT NULL, words TEXT NOT NULL, answered_at TEXT NOT NULL,
    recorded_at TEXT NOT NULL, state TEXT NOT NULL, ended_at TEXT
);
CREATE UNIQUE INDEX IF NOT EXISTS active_grant ON grants(pr) WHERE state = 'active';
CREATE TABLE IF NOT EXISTS stops (pr TEXT PRIMARY KEY, at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS actions (
    id INTEGER PRIMARY KEY, pr TEXT NOT NULL, call TEXT NOT NULL REFERENCES grants(call),
    action TEXT NOT NULL, head TEXT NOT NULL, rulesets TEXT, at TEXT NOT NULL,
    outcome TEXT NOT NULL, finished_at TEXT, host_id TEXT, detail TEXT
);
"""


def connect():
    state = Path(mesh.state_dir())
    state.mkdir(mode=0o700, parents=True, exist_ok=True)
    path = state / "pr-grants.sqlite3"
    # The database includes the operator's words. Set the mode on creation, before SQLite opens it.
    os.close(os.open(path, os.O_CREAT | os.O_RDWR, 0o600))
    db = sqlite3.connect(path, timeout=5)
    db.row_factory = sqlite3.Row
    db.execute("PRAGMA foreign_keys = ON")
    db.executescript(SCHEMA)
    return db


@contextmanager
def write(db):
    with db:
        db.execute("BEGIN IMMEDIATE")
        yield


def active(db, key):
    row = db.execute("SELECT * FROM grants WHERE pr = ? AND state = 'active'", (key,)).fetchone()
    if row is None:
        raise Refused("no active PR grant")
    return row


def grant(db, key, cid, host):
    words, raw_time, answered = decision(key, cid)
    _, _, pr_id = host.open_pr(key, answered)
    with write(db):
        stopped = db.execute("SELECT at FROM stops WHERE pr = ?", (key,)).fetchone()
        if stopped and answered <= stopped["at"]:
            raise Refused("grant predates the stop")
        if db.execute("SELECT 1 FROM grants WHERE call = ?", (cid,)).fetchone():
            raise Refused("grant call has already been used")
        if db.execute("SELECT 1 FROM grants WHERE pr = ? AND state = 'active'", (key,)).fetchone():
            raise Refused("PR already has an active grant")
        db.execute("INSERT INTO grants VALUES (?, ?, ?, ?, ?, ?, 'active', NULL)",
                   (cid, key, pr_id, words, raw_time, now()))
    return {"pr": key, "call": cid, "state": "active"}


def stop(db, key):
    lane = os.environ.get("FLEET_NAME")
    if ((lane and lane != mesh.desk_name())
            or os.environ.get("FLEET_ROLE", "").lower() not in ("", "decide")):
        raise Refused("stop is for the operator or DECIDE")
    with write(db):
        at = now()
        db.execute("INSERT OR REPLACE INTO stops VALUES (?, ?)", (key, at))
        db.execute("UPDATE grants SET state = 'stopped', ended_at = ? WHERE pr = ? AND state = 'active'", (at, key))
    return {"pr": key, "state": "stopped"}


class Closed(Refused):
    pass


class GitHub:
    def api(self, endpoint, method="GET", data=None, pages=False):
        cmd = ["gh", "api", "--hostname", "github.com", "--method", method,
               "-H", "X-GitHub-Api-Version: 2026-03-10", endpoint]
        if pages:
            cmd.extend(["--paginate", "--slurp"])
        if data is not None:
            cmd.extend(["--input", "-"])
        try:
            result = subprocess.run(cmd, input=json.dumps(data) if data is not None else "",
                                    capture_output=True, text=True, timeout=20)
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise HostError(f"GitHub request could not be confirmed ({type(exc).__name__})") from exc
        if result.returncode:
            match = re.search(r"^gh: (.+) \(HTTP ([1-5][0-9][0-9])\)$", result.stderr, re.MULTILINE)
            code = int(match[2]) if match else 0
            detail = f"{match[1][:500]} (HTTP {code})" if match else "no HTTP status"
            raise HostError(f"GitHub request failed: {detail}", rejected=400 <= code < 500 and code != 408)
        try:
            out = json.loads(result.stdout)
            if pages:
                if not isinstance(out, list) or not out or any(not isinstance(page, list) for page in out):
                    raise ValueError("invalid pagination")
                out = [row for page in out for row in page]
            return out
        except ValueError as exc:
            raise HostError("GitHub returned an unreadable response") from exc

    def open_pr(self, key, since):
        repo, number = key.split("#")
        events = self.api(f"repos/{repo}/issues/{number}/events?per_page=100", pages=True)
        for event in events:
            if event.get("event") in ("closed", "merged"):
                at = timestamp(event.get("created_at"))
                if not at:
                    raise HostError("GitHub did not confirm when the PR closed")
                if at >= since:
                    raise Closed("PR closed after the grant answer")
        pr = self.api(f"repos/{repo}/pulls/{number}")
        if pr.get("state") == "closed" or pr.get("merged") is True:
            raise Closed("PR has closed")
        if pr.get("state") != "open" or pr.get("number") != int(number):
            raise HostError("GitHub did not confirm the open PR")
        head = pr["head"]["sha"]
        base = pr["base"]["ref"]
        base_repo = pr["base"]["repo"]["full_name"].lower()
        pr_id = pr["id"]
        if not SHA.fullmatch(head) or not base or base_repo != repo or type(pr_id) is not int or pr_id < 1:
            raise HostError("GitHub did not confirm the PR head and base")
        return head, base, pr_id

    def rulesets(self, repo, base):
        active_rules = self.api(f"repos/{repo}/rules/branches/{quote(base, safe='')}?per_page=100", pages=True)
        branch_ids = {r["ruleset_id"] for r in active_rules}
        # Also verify push rules, which apply to the network even when the base branch is in a fork.
        repository = self.api(f"repos/{repo}")
        fork = repository.get("fork")
        root = repository.get("source") or {}
        push_repo = root.get("full_name", "").lower() if fork else repo
        if type(fork) is not bool or not re.fullmatch(REPO, push_repo):
            raise HostError("GitHub did not confirm the push ruleset source")
        sets = self.api(f"repos/{push_repo}/rulesets?includes_parents=true&targets=push&per_page=100", pages=True)
        push_ids = {r["id"] for r in sets if r["enforcement"] == "active"}
        details = {(repo, rid) for rid in branch_ids} | {(push_repo, rid) for rid in push_ids}
        for source, rid in sorted(details):
            rule = self.api(f"repos/{source}/rulesets/{rid}?includes_parents=true")
            if rule.get("id") != rid or rule.get("enforcement") != "active" or rule.get("bypass_actors") != []:
                raise Refused(f"cannot verify enforcement without bypass for GitHub ruleset {rid}")
        return sorted(branch_ids | push_ids)

    def submit(self, key, action, head, base, options):
        repo, number = key.split("#")
        path = f"repos/{repo}/pulls/{number}"
        if action == "merge":
            response = self.api(f"{path}/merge", "PUT",
                                {"sha": head, "merge_method": options.method, "bypass_rules": False})
            if response.get("merged") is not True:
                message = str(response.get("message") or "GitHub did not confirm the merge")[:500]
                raise HostError(message, rejected=response.get("merged") is False)
            return response["sha"]
        if action == "push-base":
            ref = f"refs/heads/{base}"
            response = self.api(f"repos/{repo}/git/refs/heads/{quote(base, safe='/')}", "PATCH",
                                {"sha": head, "force": False})
            if response.get("ref") != ref or response.get("object", {}).get("sha") != head:
                raise HostError("GitHub did not confirm the requested base ref update")
            return head
        if action in ("review", "approve"):
            event = "APPROVE" if action == "approve" else options.event
            data = {"event": event, "commit_id": head}
            if options.body is not None:
                data["body"] = options.body
            response = self.api(f"{path}/reviews", "POST", data)
            if response.get("commit_id") != head:
                raise HostError("GitHub did not confirm the reviewed commit")
            return response["id"]
        if action == "reply":
            return self.api(f"{path}/comments/{options.comment_id}/replies", "POST", {"body": options.body})["id"]
        return self.api(f"repos/{repo}/issues/{number}/comments", "POST", {"body": options.body})["id"]


def run(db, key, options, host):
    original = active(db, key)
    action = options.action
    since = timestamp(original["answered_at"])
    try:
        head, base, pr_id = host.open_pr(key, since)
        if pr_id != original["pr_id"]:
            raise Closed("GitHub reports a different PR at this address")
        rulesets = None
        if action in WRITES_BASE:
            rulesets = host.rulesets(key.split("#")[0], base)
            after_head, after_base, after_id = host.open_pr(key, since)
            if after_id != pr_id:
                raise Closed("GitHub reports a different PR at this address")
            if (after_head, after_base) != (head, base):
                raise Refused("PR head or base changed while checking the rules")
    except Closed:
        with write(db):
            db.execute("UPDATE grants SET state = 'closed', ended_at = ? WHERE call = ? AND state = 'active'",
                       (now(), original["call"]))
        raise
    if options.head and options.head != head:
        raise Refused("PR head differs from the head supplied by the caller")
    # Commit the receipt and recheck the same grant immediately before submission. Stop does not
    # wait for a host read/write. An action whose receipt has started can already be in flight.
    with write(db):
        if active(db, key)["call"] != original["call"]:
            raise Refused("PR grant changed during preflight")
        receipt = db.execute(
            "INSERT INTO actions (pr, call, action, head, rulesets, at, outcome) VALUES (?, ?, ?, ?, ?, ?, 'started')",
            (key, original["call"], action, head, json.dumps(rulesets), now())).lastrowid
    try:
        host_id = host.submit(key, action, head, base, options)
    except (HostError, AttributeError, KeyError, TypeError) as exc:
        outcome = "rejected" if isinstance(exc, HostError) and exc.rejected else "unknown"
        detail = str(exc) if isinstance(exc, HostError) else "GitHub did not confirm the action"
        with db:
            db.execute("UPDATE actions SET outcome = ?, finished_at = ?, detail = ? WHERE id = ?",
                       (outcome, now(), detail, receipt))
        raise Refused(f"action {receipt} {outcome}: {detail}") from exc
    with write(db):
        at = now()
        db.execute("UPDATE actions SET outcome = 'succeeded', finished_at = ?, host_id = ? WHERE id = ?",
                   (at, str(host_id), receipt))
        if action == "merge":
            db.execute("UPDATE grants SET state = 'closed', ended_at = ? WHERE call = ? AND state = 'active'",
                       (at, original["call"]))
    return {"id": receipt, "pr": key, "action": action, "head": head, "host_id": host_id, "outcome": "succeeded"}


def parser():
    parser = argparse.ArgumentParser(prog="fleet pr-grant", description=__doc__)
    cmds = parser.add_subparsers(dest="cmd", required=True)
    for verb in ("grant", "stop", "status", "log", "run"):
        cmds.add_parser(verb).add_argument("pr", type=key_for)
    cmds.choices["grant"].add_argument("--call", required=True)
    runner = cmds.choices["run"]
    runner.add_argument("action", choices=ACTIONS)
    runner.add_argument("--body-file", type=Path)
    runner.add_argument("--head")
    runner.add_argument("--comment-id", type=int)
    runner.add_argument("--event", choices=["COMMENT", "REQUEST_CHANGES"])
    runner.add_argument("--method", choices=["merge", "squash", "rebase"])
    return parser


def validate_run(args):
    action = args.action
    if (action == "review") != (args.event is not None):
        raise Refused("--event is required for review and applies to review")
    if (action == "reply") != (args.comment_id is not None) or (args.comment_id is not None and args.comment_id < 1):
        raise Refused("--comment-id must be a positive integer and applies to reply")
    if (action == "merge") != (args.method is not None):
        raise Refused("--method is required for merge and applies to merge")
    if args.head is not None and not SHA.fullmatch(args.head):
        raise Refused("--head must be a full lowercase GitHub commit SHA")
    args.body = args.body_file.read_text(encoding="utf-8") if args.body_file else None
    if action in WRITES_BASE and args.body is not None:
        raise Refused("--body-file applies to comments, replies and reviews")
    if action in ("comment", "reply", "review") and not (args.body or "").strip():
        raise Refused("this action requires a nonempty --body-file")
    # Mentions can notify a reviewer without a review-request API call.
    if args.body and re.search(r"(?<![\w@])@[a-zA-Z0-9_-]", args.body):
        raise Refused("PR grant actions do not send mention notifications")


def main(argv=None):
    args = parser().parse_args(argv)
    key = args.pr
    host = GitHub()
    try:
        if args.cmd == "run":
            validate_run(args)
        with closing(connect()) as db:
            if args.cmd == "grant":
                result = grant(db, key, args.call, host)
            elif args.cmd == "stop":
                result = stop(db, key)
            elif args.cmd == "run":
                result = run(db, key, args, host)
            elif args.cmd == "status":
                row = db.execute("SELECT * FROM grants WHERE pr = ? ORDER BY rowid DESC LIMIT 1", (key,)).fetchone()
                result = dict(row) if row else None
            else:
                rows = db.execute("SELECT * FROM actions WHERE pr = ? ORDER BY id", (key,))
                result = [dict(row, rulesets=json.loads(row["rulesets"])) for row in rows]
        print(json.dumps(result))
    except (ValueError, OSError, sqlite3.Error, AttributeError, KeyError, TypeError) as exc:
        print(f"pr-grant: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())

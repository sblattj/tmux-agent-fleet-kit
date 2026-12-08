"""Revocable GitHub PR grants and their action receipts."""
import argparse
from contextlib import closing, contextmanager
from datetime import datetime, timedelta, timezone
from hashlib import sha256
from html import unescape
import json
import os
from pathlib import Path
import re
import sqlite3
import subprocess
import sys
from uuid import uuid4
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
    def __init__(self, message, status=0, rejected=False):
        super().__init__(message)
        self.status = status
        self.rejected = rejected or (400 <= status < 500 and status != 408)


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
    via_ui_pick = (row.get("via") == "ui" and row.get("frontend") in ("web", "cli", "tui")
                   and row.get("kind") in ("pick", "own"))
    via_queue_pick = (row.get("via") == "quiet-queue" and row.get("frontend") == "cli"
                      and row.get("kind") == "pick" and type(row.get("answeredRev")) is int
                      and row["answeredRev"] == call.get("answeredRev") == call.get("rev", 1))
    via_pick = not row.get("by") and (via_ui_pick or via_queue_pick)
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
    try:
        os.close(os.open(path, os.O_CREAT | os.O_EXCL | os.O_RDWR, 0o600))
    except FileExistsError:
        if path.stat().st_size == 0:
            raise Refused("PR grant receipt database is empty")
    db = sqlite3.connect(path, timeout=5)
    db.row_factory = sqlite3.Row
    db.execute("PRAGMA foreign_keys = ON")
    db.executescript(SCHEMA)
    with write(db):
        columns = {row["name"] for row in db.execute("PRAGMA table_info(actions)")}
        for name in ("request_key", "intent_hash", "body_hash", "event", "marker", "classic_protection", "base"):
            if name not in columns:
                db.execute(f"ALTER TABLE actions ADD COLUMN {name} TEXT")
        db.execute("CREATE INDEX IF NOT EXISTS action_requests ON actions(pr, request_key)")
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
    if os.environ.get("FLEET_NAME") and not os.environ.get("FLEET_ROLE"):
        raise Refused("named fleet callers must have a role to record a grant")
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
    hostname = "github.com"

    def gh(self, cmd, data=None, *, cwd=None, checks=False):
        env = dict(os.environ, GH_DEBUG="", GH_PROMPT_DISABLED="1")
        try:
            result = subprocess.run(["gh", *cmd], input=json.dumps(data) if data is not None else "",
                                    capture_output=True, text=True, timeout=20, env=env, cwd=cwd)
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise HostError(f"GitHub request could not be confirmed ({type(exc).__name__})") from exc
        if result.returncode:
            stderr = result.stderr.rstrip("\n")
            if checks and re.fullmatch(r"no required checks reported(?: on the ['\"].*['\"] branch)?", stderr):
                return "[]"
            try:
                payload = json.loads(result.stdout)
            except ValueError:
                payload = None
            if checks and isinstance(payload, list):
                return result.stdout
            statuses = re.findall(r"\(HTTP ([1-5][0-9]{2})\)(?:\s|$)", stderr)
            parts = [stderr] if stderr else []
            if isinstance(payload, dict) and payload.get("errors"):
                parts.append(json.dumps(payload["errors"], ensure_ascii=False, indent=2))
            raise HostError("\n".join(parts) or "GitHub provided no error detail",
                            status=int(statuses[-1]) if statuses else 0)
        return result.stdout

    def api(self, endpoint, method="GET", data=None, pages=False):
        cmd = ["api", "--hostname", self.hostname, "--method", method,
               "-H", "X-GitHub-Api-Version: 2026-03-10", endpoint]
        if pages:
            cmd.extend(["--paginate", "--slurp"])
        if data is not None:
            cmd.extend(["--input", "-"])
        raw = self.gh(cmd, data)
        try:
            out = json.loads(raw)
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

    def base_policy(self, repo, base):
        branch = quote(base, safe="")
        active_rules = self.api(f"repos/{repo}/rules/branches/{branch}?per_page=100", pages=True)
        branch_ids = {r["ruleset_id"] for r in active_rules}
        queued = any(r.get("type") == "merge_queue" for r in active_rules)
        repository = self.api(f"repos/{repo}")
        fork = repository.get("fork")
        root = repository.get("source") or {}
        push_repo = root.get("full_name", "").lower() if fork else repo
        if type(fork) is not bool or not re.fullmatch(REPO, push_repo):
            raise HostError("GitHub did not confirm the push ruleset source")
        sets = self.api(f"repos/{push_repo}/rulesets?includes_parents=true&targets=push&per_page=100", pages=True)
        if any(r["enforcement"] not in ("active", "evaluate", "disabled") for r in sets):
            raise HostError("GitHub did not confirm push ruleset enforcement")
        push_ids = {r["id"] for r in sets if r["enforcement"] == "active"}
        details = {(repo, rid) for rid in branch_ids} | {(push_repo, rid) for rid in push_ids}
        if any(type(rid) is not int or rid < 1 for _, rid in details):
            raise HostError("GitHub did not confirm ruleset identities")

        same_account = (push_repo.split("/")[0] == repo.split("/")[0] or bool(os.environ.get("GH_TOKEN")))
        branch_bypass = False
        push_bypass = False
        for source, rid in sorted(details):
            rule = self.api(f"repos/{source}/rulesets/{rid}?includes_parents=true")
            if rule.get("id") != rid or rule.get("enforcement") != "active":
                raise HostError(f"GitHub did not confirm active ruleset {rid}")
            bypass = rule.get("current_user_can_bypass")
            branch_bypass |= source == repo and rid in branch_ids and bypass != "never"
            # An owner-aware gh wrapper can select a different account at a fork's root.
            push_bypass |= source == push_repo and rid in push_ids and (not same_account or bypass != "never")

        endpoint = f"repos/{repo}/branches/{branch}"
        result = self.api(endpoint)
        protected = result.get("protected")
        classic = (result.get("protection") or {}).get("enabled")
        if (result.get("name") != base or type(protected) is not bool
                or (classic is not None and type(classic) is not bool)
                or (not protected and (classic is True or branch_ids))
                or (protected and classic is False and not (branch_ids or push_ids))):
            raise HostError("GitHub did not confirm branch protection")
        classic_bypass = False
        if protected and classic is not False:
            try:
                protection = self.api(f"{endpoint}/protection")
            except HostError as exc:
                if exc.status not in (403, 404):
                    raise
                classic_bypass = True
            else:
                admins = (protection.get("enforce_admins") or {}).get("enabled")
                if type(admins) is not bool:
                    raise HostError("GitHub did not confirm classic branch protection")
                reviews = protection.get("required_pull_request_reviews") or {}
                allowances = reviews.get("bypass_pull_request_allowances") or {}
                classic_bypass = not admins or any(allowances.values())
            classic = True
        return sorted(branch_ids | push_ids), bool(classic), branch_bypass or classic_bypass, push_bypass, queued

    def require_no_queue(self, repo, base):
        owner, name = repo.split("/")
        query = """query($owner: String!, $name: String!, $branch: String!) {
          repository(owner: $owner, name: $name) { mergeQueue(branch: $branch) { id } }
        }"""
        # The owner-aware gh wrapper takes its GraphQL owner from args outside a git checkout.
        try:
            raw = self.gh(["api", "graphql", "--hostname", self.hostname, "-f", f"owner={owner}",
                           "-f", f"name={name}", "-f", f"branch={base}", "-f", f"query={query}"], cwd="/")
            result = json.loads(raw)
            queue = result["data"]["repository"]["mergeQueue"]
            if result.get("errors"):
                raise ValueError("GraphQL errors")
        except (HostError, ValueError, KeyError, TypeError) as exc:
            raise Refused(f"GitHub did not confirm the merge queue for {base}: {exc}") from exc
        if queue is not None:
            raise Refused(f"GitHub merge queue applies to base branch {base}.")

    def require_clean_merge(self, key, head, base):
        repo, number = key.split("#")
        opts = ["--repo", repo]
        result = json.loads(self.gh(["pr", "view", number, *opts, "--json",
                                    "headRefOid,baseRefName,mergeStateStatus,reviewDecision,isDraft,state"]))
        if (result.get("headRefOid") != head or result.get("baseRefName") != base or result.get("state") != "OPEN"):
            raise Refused("GitHub did not confirm merge eligibility at the exact PR head")
        if result.get("isDraft") is not False:
            raise Refused("GitHub reports a draft PR")
        review = result.get("reviewDecision")
        if review not in ("APPROVED", ""):
            raise Refused(f"GitHub review decision prevents merge: {review or 'unknown'}")
        state = result.get("mergeStateStatus")
        if state == "CLEAN":
            return
        if state in ("BLOCKED", "UNSTABLE"):
            checks = json.loads(self.gh(["pr", "checks", number, *opts, "--required", "--json", "name,state"],
                                        checks=True))
            if not isinstance(checks, list):
                raise Refused("GitHub did not confirm required PR checks")
            failing = [f"{check['name']} ({check['state']})" for check in checks
                       if check["state"] not in ("SUCCESS", "NEUTRAL", "SKIPPED")]
            if failing:
                raise Refused("GitHub required checks prevent merge: " + ", ".join(failing))
            if state == "UNSTABLE":
                return
        raise Refused(f"GitHub merge status at the exact PR head: {state or 'unknown'}")

    def merge_receipt(self, key, receipt):
        repo, number = key.split("#")
        pr = self.api(f"repos/{repo}/pulls/{number}")
        if (pr.get("id") != receipt["pr_id"] or pr["head"]["sha"] != receipt["head"]
                or pr["base"]["ref"] != receipt["base"] or pr["base"]["repo"]["full_name"].lower() != repo):
            raise Refused("GitHub did not confirm the PR and head of the ambiguous merge")
        if pr.get("merged") is True and SHA.fullmatch(pr.get("merge_commit_sha") or ""):
            return pr["merge_commit_sha"], False
        return None, pr.get("state") == "open" and pr.get("merged") is False

    def reconcile(self, key, receipt, options):
        repo, number = key.split("#")
        path = f"repos/{repo}/pulls/{number}"
        action = receipt["action"]
        if not receipt["marker"]:
            # A matching base ref, or a closed PR, alone cannot identify who wrote it.
            return None
        body = marked_body(options.body, receipt["marker"])
        if action in ("review", "approve"):
            rows = self.api(f"{path}/reviews?per_page=100", pages=True)
            expected = {"APPROVE": "APPROVED", "COMMENT": "COMMENTED",
                        "REQUEST_CHANGES": "CHANGES_REQUESTED"}[receipt["event"]]
            rows = [row for row in rows if row.get("commit_id") == receipt["head"] and row.get("state") == expected]
        elif action == "reply":
            rows = self.api(f"{path}/comments?per_page=100", pages=True)
            rows = [row for row in rows if row.get("in_reply_to_id") == options.comment_id]
        else:
            rows = self.api(f"repos/{repo}/issues/{number}/comments?per_page=100", pages=True)
        ids = [row["id"] for row in rows if row.get("body") == body and type(row.get("id")) is int]
        return ids[0] if len(ids) == 1 else None

    def submit(self, key, action, head, base, options, marker):
        repo, number = key.split("#")
        path = f"repos/{repo}/pulls/{number}"
        if action == "merge":
            response = self.api(f"{path}/merge", "PUT",
                                {"sha": head, "merge_method": options.method})
            if response.get("merged") is not True:
                message = str(response.get("message") or "GitHub did not confirm the merge")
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
            data["body"] = marked_body(options.body, marker)
            response = self.api(f"{path}/reviews", "POST", data)
            if response.get("commit_id") != head:
                raise HostError("GitHub did not confirm the reviewed commit")
            return response["id"]
        if action == "reply":
            return self.api(f"{path}/comments/{options.comment_id}/replies", "POST", {"body": marked_body(options.body, marker)})["id"]
        return self.api(f"repos/{repo}/issues/{number}/comments", "POST", {"body": marked_body(options.body, marker)})["id"]


def marked_body(body, marker):
    return (body + "\n\n" if body else "") + f"<!-- fleet-pr-grant:{marker} -->"


def request_intent(options):
    body_hash = sha256(options.body.encode()).hexdigest() if options.body is not None else None
    intent = (options.action, options.event, options.comment_id, options.method, options.head, body_hash)
    return sha256(json.dumps(intent).encode()).hexdigest(), body_hash


def latest_request(db, key, request_id):
    return db.execute(
        """SELECT actions.*, grants.pr_id FROM actions JOIN grants ON actions.call = grants.call
           WHERE actions.pr = ? AND request_key = ? ORDER BY actions.id DESC LIMIT 1""",
        (key, request_id)).fetchone()


def still_sending(row):
    return row["outcome"] == "started" and datetime.now(timezone.utc) < (
        datetime.fromisoformat(row["at"]) + timedelta(seconds=30))


def receipt_result(row):
    return {field: row[field] for field in ("id", "pr", "action", "head", "host_id", "outcome")}


def finish(db, receipt, host_id, detail=None):
    with write(db):
        at = now()
        db.execute("UPDATE actions SET outcome = 'succeeded', finished_at = ?, host_id = ?, detail = ? WHERE id = ?",
                   (at, str(host_id) if host_id is not None else None, detail, receipt))
        row = db.execute("SELECT * FROM actions WHERE id = ?", (receipt,)).fetchone()
        if row["action"] == "merge":
            db.execute("UPDATE grants SET state = 'closed', ended_at = ? WHERE call = ? AND state = 'active'",
                       (at, row["call"]))
    return receipt_result(row)


def resolve(db, key, options):
    name, role = os.environ.get("FLEET_NAME"), os.environ.get("FLEET_ROLE", "").lower()
    if (name and (name != mesh.desk_name() or role != "decide")) or role not in ("", "decide"):
        raise Refused("resolve is for the operator or DECIDE")
    with write(db):
        row = db.execute("SELECT * FROM actions WHERE pr = ? AND id = ?", (key, options.receipt)).fetchone()
        if row is None or row["outcome"] not in ("started", "unknown") or still_sending(row):
            raise Refused("receipt does not have an unresolved outcome")
        outcome = "succeeded" if options.outcome == "posted" else "not-posted"
        at = now()
        db.execute("UPDATE actions SET outcome = ?, finished_at = ?, detail = ? WHERE id = ?",
                   (outcome, at, f"Operator confirmed {options.outcome}", row["id"]))
        if row["action"] == "merge" and outcome == "succeeded":
            db.execute("UPDATE grants SET state = 'closed', ended_at = ? WHERE call = ? AND state = 'active'",
                       (at, row["call"]))
        return receipt_result(db.execute("SELECT * FROM actions WHERE id = ?", (row["id"],)).fetchone())


def run(db, key, options, host):
    intent, body_hash = request_intent(options)
    previous = latest_request(db, key, options.request_id)
    retry_head = None
    if previous is not None:
        if previous["intent_hash"] != intent:
            raise Refused("request ID was already used for different action inputs")
        if previous["outcome"] == "succeeded":
            return receipt_result(previous)
        if previous["outcome"] in ("started", "unknown"):
            if options.action == "merge":
                host_id, retry = host.merge_receipt(key, previous)
                if host_id:
                    return finish(db, previous["id"], host_id)
                if not retry or still_sending(previous):
                    raise Refused(f"action {previous['id']} {previous['outcome']}: merge could not be confirmed")
                retry_head = previous["head"]
            else:
                try:
                    host_id = host.reconcile(key, previous, options)
                except (HostError, AttributeError, KeyError, TypeError) as exc:
                    raise Refused(f"action {previous['id']} {previous['outcome']}: {exc}") from exc
                if host_id is None:
                    raise Refused(f"action {previous['id']} {previous['outcome']}: no matching GitHub confirmation")
                return finish(db, previous["id"], host_id)

    original = active(db, key)
    action = options.action
    since = timestamp(original["answered_at"])
    try:
        head, base, pr_id = host.open_pr(key, since)
        if pr_id != original["pr_id"]:
            raise Closed("GitHub reports a different PR at this address")
        rulesets = None
        classic = None
        if action in WRITES_BASE:
            if (options.head and options.head != head) or (retry_head and retry_head != head):
                raise Refused("PR head differs from the head supplied by the caller or prior merge")
            repo = key.split("#")[0]
            rulesets, classic, branch_bypass, push_bypass, queued = host.base_policy(repo, base)
            if action == "push-base" and (branch_bypass or push_bypass):
                raise Refused("cannot verify this base write without bypass")
            if action == "merge" and (branch_bypass or push_bypass):
                if queued:
                    raise Refused(f"GitHub merge queue applies to base branch {base}.")
                host.require_no_queue(repo, base)
                host.require_clean_merge(key, head, base)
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

    marker = uuid4().hex if action not in WRITES_BASE else None
    event = "APPROVE" if action == "approve" else options.event
    # Reserve the attempt before sending. The final grant check and reservation share the stop lock.
    with write(db):
        if active(db, key)["call"] != original["call"]:
            raise Refused("PR grant changed during preflight")
        current = latest_request(db, key, options.request_id)
        if (current and current["id"]) != (previous and previous["id"]):
            raise Refused("request already reserved by another invocation")
        if current and current["outcome"] == "succeeded":
            return receipt_result(current)
        if current and current["outcome"] in ("started", "unknown") and retry_head is None:
            raise Refused(f"action {current['id']} {current['outcome']}: request could not be confirmed")
        if options.head and options.head != head:
            raise Refused("PR head differs from the head supplied by the caller")
        receipt = db.execute(
            """INSERT INTO actions (pr, call, action, head, base, rulesets, classic_protection, at, outcome,
                                    request_key, intent_hash, body_hash, event, marker)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'started', ?, ?, ?, ?, ?)""",
            (key, original["call"], action, head, base, json.dumps(rulesets), json.dumps(classic),
             now(), options.request_id, intent, body_hash, event, marker)).lastrowid

    try:
        host_id = host.submit(key, action, head, base, options, marker)
    except (HostError, AttributeError, KeyError, TypeError) as exc:
        outcome = "refused" if isinstance(exc, HostError) and exc.rejected else "unknown"
        detail = str(exc) if isinstance(exc, HostError) else "GitHub did not confirm the action"
        with write(db):
            db.execute("UPDATE actions SET outcome = ?, finished_at = ?, detail = ? WHERE id = ? AND outcome = 'started'",
                       (outcome, now(), detail, receipt))
        raise Refused(f"action {receipt} {outcome}: {detail}") from exc
    return finish(db, receipt, host_id)


def parser():
    parser = argparse.ArgumentParser(prog="fleet pr-grant", description=__doc__)
    cmds = parser.add_subparsers(dest="cmd", required=True)
    for verb in ("grant", "stop", "status", "log", "run", "resolve"):
        cmds.add_parser(verb).add_argument("pr", type=key_for)
    cmds.choices["grant"].add_argument("--call", required=True)
    resolver = cmds.choices["resolve"]
    resolver.add_argument("receipt", type=int)
    resolver.add_argument("--outcome", choices=("posted", "not-posted"), required=True)
    runner = cmds.choices["run"]
    runner.add_argument("action", choices=ACTIONS)
    runner.add_argument("--request-id", required=True)
    runner.add_argument("--body-file", type=Path)
    runner.add_argument("--head")
    runner.add_argument("--comment-id", type=int)
    runner.add_argument("--event", choices=["COMMENT", "REQUEST_CHANGES"])
    runner.add_argument("--method", choices=["merge", "squash", "rebase"])
    return parser


# Recognize only contexts that prevent GitHub mention expansion. Leave raw HTML and
# uncertain Markdown structure visible to the mention check.
FENCE = re.compile(r"^ {0,3}(`{3,}|~{3,})(.*)$")
HTML_START = re.compile(r"^ {0,3}(?:<!--|<\?|<![A-Z]|</?[a-zA-Z][\w-]*(?:\s|/?>|$))")
INLINE_TOKEN = re.compile(r"""<!--.*?(?:-->|$)|<(?:[^<>"']|"[^"]*"|'[^']*')*>|(?<![\\`])`+""", re.DOTALL)
CODE_DELIMITER = re.compile(r"`+")
PACKAGE_URL = re.compile(r"https://(?:www\.)?npmjs\.com/package/@[a-zA-Z0-9_-]+/[a-zA-Z0-9_.-]+")
MENTION = re.compile(r"(?<![a-zA-Z0-9])@+[a-zA-Z0-9_-]")


def inline_text(paragraph):
    visible = []
    cursor = 0
    for token in INLINE_TOKEN.finditer(paragraph):
        if token.start() < cursor:
            continue
        if not token[0].startswith("`"):
            continue
        closing = next((hit for hit in CODE_DELIMITER.finditer(paragraph, token.end())
                        if hit[0] == token[0]), None)
        if closing:
            visible.append(paragraph[cursor:token.start()])
            cursor = closing.end()
    visible.append(paragraph[cursor:])
    return " ".join(visible)


def contains_mention(body):
    lines = body.splitlines()
    visible = []
    paragraph = []
    html = False
    comment = False
    index = 0
    while index < len(lines):
        line = lines[index]
        fence = FENCE.fullmatch(line)
        if fence and not html and not (fence[1][0] == "`" and "`" in fence[2]):
            visible.append(inline_text("\n".join(paragraph)))
            paragraph.clear()
            marker = fence[1][0]
            close = re.compile(rf" {{0,3}}{marker}{{{len(fence[1])},}}[ \t]*")
            index += 1
            while index < len(lines) and not close.fullmatch(lines[index]):
                index += 1
        elif HTML_START.match(line) or html or comment:
            visible.append(inline_text("\n".join(paragraph)))
            paragraph.clear()
            visible.append(line)
            html = bool(line.strip())
            if "-->" in line:
                comment = False
            elif "<!--" in line:
                comment = True
        elif line.strip():
            paragraph.append(line)
        else:
            visible.append(inline_text("\n".join(paragraph)))
            paragraph.clear()
        index += 1
    visible.append(inline_text("\n".join(paragraph)))
    return bool(MENTION.search(PACKAGE_URL.sub(" ", unescape("\n".join(visible)))))


def validate_run(args):
    action = args.action
    if not re.fullmatch(r"[A-Za-z0-9_.:-]{1,128}", args.request_id):
        raise Refused("--request-id must contain 1–128 ASCII letters, digits or ._:-")
    if (action == "review") != (args.event is not None):
        raise Refused("--event is required for review and applies to review")
    if (action == "reply") != (args.comment_id is not None) or (args.comment_id is not None and args.comment_id < 1):
        raise Refused("--comment-id must be a positive integer and applies to reply")
    if (action == "merge") != (args.method is not None):
        raise Refused("--method is required for merge and applies to merge")
    if args.head is not None and not SHA.fullmatch(args.head):
        raise Refused("--head must be a full lowercase GitHub commit SHA")
    if action in ("review", "approve") and not args.head:
        raise Refused("--head is required for reviews and approvals")
    args.body = args.body_file.read_text(encoding="utf-8") if args.body_file else None
    if action in WRITES_BASE and args.body is not None:
        raise Refused("--body-file applies to comments, replies and reviews")
    if action in ("comment", "reply", "review") and not (args.body or "").strip():
        raise Refused("this action requires a nonempty --body-file")
    if args.body and contains_mention(args.body):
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
            elif args.cmd == "resolve":
                result = resolve(db, key, args)
            elif args.cmd == "status":
                row = db.execute("SELECT * FROM grants WHERE pr = ? ORDER BY rowid DESC LIMIT 1", (key,)).fetchone()
                result = dict(row) if row else None
            else:
                rows = db.execute("SELECT * FROM actions WHERE pr = ? ORDER BY id", (key,))
                result = [dict(row, rulesets=json.loads(row["rulesets"]),
                               classic_protection=json.loads(row["classic_protection"] or "null")) for row in rows]
        print(json.dumps(result))
    except (ValueError, OSError, sqlite3.Error, AttributeError, KeyError, TypeError) as exc:
        print(f"pr-grant: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())

"""`fleet pr-grant resolve-thread KEY THREAD_ID` (issue #1193): resolve a review thread, checked before it is sent.

GitHub's call names only the thread, so the thread is looked up first. It is resolved only when all of this holds:
- the calling lane owns the PR in pr-loops.json, whether PR lanes are on or off, and the thread is on that PR;
- the account that sends it started the thread, and every other comment in it is that account's too;
- the PR has an active standing grant.
What can't be read, comes back in part or has more than one page is refused, and nothing is sent. With PR lanes on, the
gh shim's check (`guard`) looks at all of it again right before the send, and a receipt is good for one send.
"""
from contextlib import closing
from datetime import datetime, timedelta, timezone
from hashlib import sha256
import json
import os
import re
import sqlite3
import subprocess

ACTION = "resolve-thread"
THREAD = re.compile(r"[A-Za-z0-9][A-Za-z0-9_=-]{0,199}")
WINDOW = timedelta(seconds=15)  # from the receipt to the send; past it, run the command again
COMMENTS = 100  # GitHub's largest page; a longer thread is refused
READ = """query($thread: ID!) { viewer { databaseId } node(id: $thread) { __typename ... on PullRequestReviewThread {
  id isResolved viewerCanResolve resolvedBy { databaseId } pullRequest {
    number state fullDatabaseId repository { nameWithOwner } }
  comments(first: %d) { totalCount pageInfo { hasNextPage } nodes { state author { ... on User { databaseId } } } } } } }""" % COMMENTS
WRITE = "mutation($thread: ID!) { resolveReviewThread(input: {threadId: $thread}) { thread { id isResolved } } }"
SENDS = """CREATE TABLE IF NOT EXISTS thread_sends (
    action INTEGER PRIMARY KEY, thread TEXT NOT NULL, lane TEXT NOT NULL, pid INTEGER NOT NULL, used_by INTEGER)"""


def graphql(key, thread, query):
    # the owner is there for an owner-aware gh wrapper: the read and the send then use one account
    return ["api", "graphql", "--hostname", "github.com", "-f", "owner=" + key.split("/")[0], "-f", "thread=" + thread,
            "-f", "query=" + query]


def request_key(thread):
    return "resolve thread:" + thread  # the space: no `run --request-id` can be the same


def resolve_args(key, thread):
    return graphql(key, thread, WRITE)


def is_send(args):
    return bool(args) and args[-1] == "query=" + WRITE


def ask(host, args, owner):
    import fleet_pr_grant as G
    raw = host.gh(args, cwd="/", owner=owner)
    try:
        doc = json.loads(raw)
    except (ValueError, RecursionError) as exc:
        raise G.HostError("GitHub returned an unreadable response") from exc
    if not isinstance(doc, dict) or doc.get("errors") or not isinstance(doc.get("data"), dict):
        raise G.HostError("GitHub did not answer in full")
    return doc["data"]


def whole(value):
    return type(value) is int and value > 0


def unread(thread):
    import fleet_pr_grant as G
    return G.HostError("GitHub did not show thread %s in full, so it was left alone" % thread)


def fetch(host, key, thread, pr_id):
    """(viewer id, the thread) from GitHub. Raises unless it is a review thread on this PR."""
    import fleet_pr_grant as G
    data = ask(host, graphql(key, thread, READ), key.split("/")[0])
    try:
        node, viewer = data["node"], data["viewer"]["databaseId"]
        if node is None:
            raise G.Refused("GitHub shows no review thread %s" % thread)
        if node["__typename"] != "PullRequestReviewThread" or node["id"] != thread:
            raise G.Refused("%s is not the id of a review thread" % thread)
        pr = node["pullRequest"]
        if type(node["isResolved"]) is not bool or not whole(pr["number"]) or not whole(viewer):
            raise unread(thread)
        where = "%s#%d" % (pr["repository"]["nameWithOwner"].lower(), pr["number"])
        if where != key or str(pr["fullDatabaseId"]) != str(pr_id):
            raise G.Refused("thread %s is not on %s" % (thread, key))
        return viewer, node
    except (KeyError, TypeError, AttributeError) as exc:
        raise unread(thread) from exc


def look(host, key, thread, pr_id, account):
    """Is the thread resolved already? Raises unless it is on this PR and every comment in it is by ACCOUNT."""
    import fleet_pr_grant as G
    viewer, node = fetch(host, key, thread, pr_id)
    try:
        if not whole(account) or viewer != account:
            raise G.Refused("GitHub answered for another account than the posting account")
        if node["pullRequest"]["state"] != "OPEN":
            raise G.Refused("PR has closed")
        comments = node["comments"]
        rows = comments["nodes"]
        if comments["pageInfo"]["hasNextPage"] is not False:
            raise G.Refused("thread %s has more than %d comments; not all of them were read" % (thread, COMMENTS))
        if not rows or type(comments["totalCount"]) is not int or comments["totalCount"] != len(rows):
            raise unread(thread)
        if any(row["state"] != "SUBMITTED" for row in rows):
            raise G.Refused("thread %s has a comment that is not posted yet" % thread)
        ours = [(row["author"] or {}).get("databaseId") == account for row in rows]
        if not ours[0]:
            raise G.Refused("somebody else started thread %s, or its author can't be told" % thread)
        if not all(ours):
            raise G.Refused("somebody else replied in thread %s, or a reply's author can't be told" % thread)
        if not node["isResolved"] and node["viewerCanResolve"] is not True:
            raise G.Refused("GitHub doesn't let this account resolve thread %s" % thread)
        return node["isResolved"]
    except (KeyError, TypeError, AttributeError) as exc:
        raise unread(thread) from exc


def settle(db, host, key, thread, previous):
    """Close an unclear receipt by what GitHub shows, and return it when the send counted. Sends nothing: no grant needed."""
    import fleet_pr_grant as G
    node = fetch(host, key, thread, previous["pr_id"])[1]
    if node["isResolved"]:
        by = node.get("resolvedBy")
        if not isinstance(by, dict) or not whole(by.get("databaseId")):
            raise G.HostError("GitHub doesn't say who resolved thread %s, so action %s stays unclear" % (
                thread, previous["id"]))
    ours = node["isResolved"] and by["databaseId"] == previous["author_id"]
    why = None if ours else ("somebody else resolved the thread" if node["isResolved"]
                             else "GitHub showed the thread open afterwards")
    with G.write(db, busy_message=G.RECEIPTS_BUSY):
        if db.execute("""UPDATE actions SET outcome = ?, finished_at = ?, host_id = ?, detail = ? WHERE id = ?
                         AND outcome IN ('started', 'unknown')""",
                      ("succeeded" if ours else "not-posted", G.now(), thread if ours else None, why,
                       previous["id"])).rowcount != 1:
            raise G.Refused("action %s was settled meanwhile; run it again" % previous["id"])
        row = db.execute("SELECT * FROM actions WHERE id = ?", (previous["id"],)).fetchone()
    return G.receipt_result(row) if ours else None


def owned(key, closed_too=False):
    """The calling lane, when pr-loops.json says this open PR is its own. No row and no lane are refused too."""
    import fleet_pr_grant as G
    import fleet_pr_lanes as lanes
    name = lanes.caller()[0]
    if not name:
        raise G.Refused("no lane is calling; run it from the lane that owns the PR, or resolve the thread on GitHub")
    try:
        k, row = lanes.find(lanes.registry()["loops"], key)
    except lanes.Held as exc:
        raise G.Refused(str(exc)) from exc
    if k is None:
        raise G.Refused("%s has no owner on record" % key)
    if row["lane"] != name:
        raise G.Refused("%s belongs to %s, not %s" % (key, row["lane"], name))
    if row.get("state") == "done" and not closed_too:
        raise G.Refused("%s is closed on record" % key)
    return name


def run(db, authority, key, thread):
    import fleet_pr_grant as G
    import fleet_pr_lanes as lanes
    if not THREAD.fullmatch(thread):
        raise G.Refused("expected a thread id as GitHub's GraphQL gives it (PRRT_...)")
    host, request = G.GitHub(), request_key(thread)
    owned(key, closed_too=True)  # settling sends nothing; a send needs an open PR
    on_its_way = "thread %s is being sent by another run; try again in a minute" % thread
    previous = G.latest_request(db, key, request)
    if previous and G.still_sending(previous):
        raise G.Refused(on_its_way)
    if previous and previous["outcome"] in ("started", "unknown"):
        done = settle(db, host, key, thread, previous)
        if done:
            return done
    owned(key)

    original = G.active(db, authority, key)
    try:
        head, base, pr_id = host.open_pr(key, G.timestamp(original["answered_at"]))
        if pr_id != original["pr_id"]:
            raise G.Closed("GitHub reports a different PR at this address")
    except G.Closed:
        with G.write(db, busy_message=G.RECEIPTS_BUSY):
            db.execute("UPDATE grants SET state = 'closed', ended_at = ? WHERE call = ? AND state = 'active'",
                       (G.now(), original["call"]))
        raise
    account = host.posting_account(key)
    if look(host, key, thread, pr_id, account):
        return {"id": None, "pr": key, "action": ACTION, "head": head, "host_id": thread, "outcome": "already-resolved"}

    with G.write(db, busy_message=G.RECEIPTS_BUSY), G.connect_authority() as current, \
            G.write(current, busy_message=G.AUTHORITY_BUSY):
        try:
            with lanes.registry_soon(key):
                lane = owned(key)
                if G.active(db, current, key)["call"] != original["call"]:
                    raise G.Refused("PR grant changed during preflight")
                latest = G.latest_request(db, key, request)
                if latest and G.still_sending(latest):
                    raise G.Refused(on_its_way)
                if (latest and latest["id"]) != (previous and previous["id"]):
                    raise G.Refused("another run sent thread %s meanwhile; run it again" % thread)
                receipt = db.execute(
                    """INSERT INTO actions (pr, call, action, head, base, rulesets, classic_protection, at, outcome,
                                            request_key, intent_hash, author_id)
                       VALUES (?, ?, ?, ?, ?, 'null', 'null', ?, 'started', ?, ?, ?)""",
                    (key, original["call"], ACTION, head, base, G.now(), request,
                     sha256((ACTION + ":" + thread).encode()).hexdigest(), account)).lastrowid
                db.execute(SENDS)
                db.execute("INSERT OR REPLACE INTO thread_sends VALUES (?, ?, ?, ?, NULL)",
                           (receipt, thread, lane, os.getpid()))
        except lanes.NotOwner as exc:
            raise G.Refused(str(exc)) from exc

    try:
        got = ask(host, resolve_args(key, thread), key.split("/")[0])
        try:
            done = got["resolveReviewThread"]["thread"]
            confirmed = done["id"] == thread and done["isResolved"] is True
        except (KeyError, TypeError):
            confirmed = False
        if not confirmed:
            raise G.HostError("GitHub did not confirm that the thread is resolved")
    except G.HostError as exc:
        outcome = "refused" if exc.rejected or str(exc).startswith("gh: refused by fleet pr-lanes:") else "unknown"
        with G.write(db, busy_message=G.sent_receipt_busy(receipt, ACTION)):
            db.execute("UPDATE actions SET outcome = ?, finished_at = ?, detail = ? WHERE id = ? AND outcome = 'started'",
                       (outcome, G.now(), str(exc), receipt))
        raise G.Refused("action %s %s: %s" % (receipt, outcome, exc)) from exc
    return G.finish(db, receipt, thread, ACTION)


# ---------------------------------------------------------------- the gh shim's side

def standing(db, args, name):
    """The receipt this send may use, checked against the records as they are now. Raises Refused when there is none."""
    import fleet_name_holder as procs
    import fleet_pr_grant as G
    thread = args[-3].partition("=")[2] if len(args) > 3 else ""
    row = db.execute("""SELECT actions.*, s.lane, s.pid, s.used_by FROM actions JOIN thread_sends s ON s.action = actions.id
                        WHERE actions.action = ? AND outcome = 'started' AND s.thread = ? ORDER BY actions.id DESC LIMIT 1""",
                     (ACTION, thread)).fetchone()
    if row is None or row["lane"] != name or args != resolve_args(row["pr"], thread) \
            or row["request_key"] != request_key(thread):
        raise G.Refused("no checked send of this thread by %s is under way" % name)
    # A second kit's shim on PATH checks again before gh starts. It runs in or under the process that used it: one send.
    parents = procs.ppid_table(timeout=5, require_success=True)
    if row["used_by"] is not None and not procs.under(os.getpid(), row["used_by"], parents):
        raise G.Refused("this check was used already")
    age = datetime.now(timezone.utc) - datetime.fromisoformat(row["at"])
    if not timedelta(0) <= age <= WINDOW:
        raise G.Refused("this check is too old; run it again")
    if not procs.under(os.getpid(), row["pid"], parents):
        raise G.Refused("the run that made this check isn't the one that sends")
    owned(row["pr"])
    with G.connect_authority() as authority:
        grant = G.active(db, authority, row["pr"])
    if grant["call"] != row["call"]:
        raise G.Refused("the PR grant changed")
    return dict(row, pr_id=grant["pr_id"], thread=thread)


def guard(args, name):
    """Why the gh shim may not pass this send, or None, which uses its receipt up."""
    import fleet_pr_grant as G
    try:
        if not G.receipt_path().exists():
            raise G.Refused("no checked send is under way")
        with closing(G.connect()) as db:
            db.execute(SENDS)
            row = standing(db, args, name)
            if look(G.GitHub(), row["pr"], row["thread"], row["pr_id"], row["author_id"]):
                raise G.Refused("thread %s is resolved already" % row["thread"])
            with G.write(db, busy_message=G.RECEIPTS_BUSY):
                if standing(db, args, name)["id"] != row["id"]:
                    raise G.Refused("another run took over")
                if db.execute("UPDATE thread_sends SET used_by = ifnull(used_by, ?) WHERE action = ? AND used_by IS ?",
                              (os.getppid(), row["id"], row["used_by"])).rowcount != 1:
                    raise G.Refused("this check was used already")
    except (ValueError, TypeError, OSError, sqlite3.Error, subprocess.SubprocessError) as exc:
        return "%s. Resolve a thread with `fleet pr-grant resolve-thread OWNER/REPO#NUMBER THREAD_ID`" % exc
    return None

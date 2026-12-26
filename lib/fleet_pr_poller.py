"""Periodic PR checks over the existing loop registry, with a durable mailbox outbox."""

import argparse
from collections import Counter, deque
import datetime
import fcntl
import hashlib
import json
import os
import queue
from pathlib import Path
import sys
import threading
import time
import uuid

import fleet_desks_retired
import fleet_mesh as mesh
import fleet_pr_hosts as hosts
import fleet_pr_loop as loops
import fleet_pr_repos as repos
import fleet_pr_unread as unread


INTERVAL = 180
SENDER = "pr-poller"
TERMINAL = {"closed", "declined", "merged"}


def spool_refresh_event(kind, key):
    """A new head or a merge for the OUTBOX refresh engine (issue #557): one JSON line {event, ref, at} appended to
    outbox/refresh-events.jsonl, which its next pass reads (lib/fleet_outbox_refresh.py drain_spool). No lock, no
    outbox import, never raises; nothing when the box has no outbox."""
    try:
        d = os.path.join(loops.state_dir(), "outbox")
        if not os.path.isdir(d):
            return False
        line = (json.dumps({"event": kind, "ref": key, "at": int(time.time())}) + "\n").encode()
        fd = os.open(os.path.join(d, "refresh-events.jsonl"), os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
        try:
            os.write(fd, line)
        finally:
            os.close(fd)
        return True
    except Exception:
        return False
HOST_BUDGET = 120
PASS_BUDGET = 150
WORKERS = 8  # hosts read at a time
READERS = 4  # reads at a time per host
# Seconds between the starts of two GitHub reads: 120 PRs take 84 of the 120 seconds. A tracked read takes GitHub about
# 0.65 s, and it allows an account 60 s of GraphQL work per minute, so more readers or a shorter gap would hit its limit.
READ_GAP = 0.7
HUNG = 30  # a read that ran this long when the time was up failed; a younger one was only late
LATE = object()


def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True).encode()).hexdigest()


REASON_NEXT = {
    "first-comment": "read the comment and draft any reply",
    "new-commit-after-approval": "re-review the head and draft a review",
    "needs-work": "address the review and draft a reply",
    "checks-red": "investigate the failing required checks",
    "ready": "prepare the merge decision for this head",
    "closed": "end the PR loop",
}
REOPEN_WINDOW = datetime.timedelta(days=14)
REOPEN_INTERVAL = datetime.timedelta(hours=6)
MAX_READ_ORDER = (1 << 63) - 1


def merge_ready(pr):
    """True, False, or None when a required observation is still unknown."""
    if pr.get("draft") or pr.get("mergeBlocked") is True:
        return False
    required = [c for c in loops.check_list(pr) if c["required"] is not False]
    states = {c["state"] for c in required} if required else {
        "pending" if pr.get("checksPending") else pr.get("build")}
    approval = pr.get("reviewDecision") or pr.get("reviewState")
    if approval not in (None, "approved") or states & {"failing", "pending"}:
        return False
    if pr.get("mergeBlocked") is not False or states != {"passing"} or approval is None:
        return None
    return True


def action_inputs(snapshot, evaluation):
    """Stable fact identity, revision and the reason seen by the lane."""
    pr = snapshot["pr"]
    role = evaluation["as"]
    head = pr.get("headSha") or ""
    facts, comment_threads = {}, {}
    codes = {r["code"] for r in evaluation["reasons"]}
    stamp = snapshot.get("myStamp") or {}
    if codes & {"new-commits", "stale-stamp", "vote-head-unknown"}:
        facts["review"] = ("new-commit-after-approval", [head, stamp, snapshot.get("lastReviewedSha")])
    elif "no-stamp" in codes:
        facts["review"] = ("needs-work", [head, "review requested"])
    if "needs-work" in codes:
        for reviewer, revision in (pr.get("reviewRevision") or {"review": True}).items():
            facts["reviewer:" + reviewer] = ("needs-work", revision)
    if role == "author" and head and merge_ready(pr):
        facts["ready"] = ("ready", head)
    if role == "author":
        checks = loops.check_list(pr)
        build = dict(pr, build="failing") if any(c["state"] == "failing" for c in checks) else pr
        red, _ = loops.build_verdict(build, snapshot.get("ackedChecks"))
        for name, _ in red:
            facts["check:" + name] = ("checks-red", head)
    for thread in snapshot.get("threads") or []:
        if not isinstance(thread, dict):
            continue
        filtered = dict(thread, comments=[c for c in thread.get("comments") or []
                                          if isinstance(c, dict) and not loops.is_bot(c)])
        status = loops._thread_status(filtered, loops._ids(snapshot), role, snapshot.get("acked"))
        if status and status[0] in {"reply-to-us", "thread-theirs"}:
            code, last, fix = status
            tid = str(thread.get("id") or "?")
            name = "thread:" + tid
            facts[name] = ("first-comment", [code, loops.comment_key(last), last.get("body"), fix])
            comment_threads[digest(name)] = digest(tid)
            # A body edit can land on an older comment while the actionable last reply stays the same.
            for comment in filtered["comments"]:
                if (isinstance(comment, dict) and comment is not last
                        and not loops._is_me(comment.get("author"), loops._ids(snapshot))):
                    name = "comment:" + tid + ":" + loops.comment_key(comment)
                    comment_threads[digest(name)] = digest(tid)
                    facts[name] = (
                        "first-comment", [loops.comment_key(comment), comment.get("body")])
    # issue #551: a reviewer's answered or acked task is no work for it, so it raises no wake
    tasks = Counter(str(t.get("text") or "") for t in loops.task_status(snapshot, loops._ids(snapshot), role)[0])
    for task, count in tasks.items():
        facts["task:" + task] = ("needs-work", count)
    return {digest(name): (reason, digest(value)) for name, (reason, value) in facts.items()}, comment_threads


def resolved_threads(snapshot):
    return {digest(str(th.get("id") or "?")) for th in snapshot.get("threads") or []
            if isinstance(th, dict) and th.get("resolved")}


def event_threads(event, resolved):
    """None denotes an ordinary event; an empty set denotes a cleared comment event."""
    return set(event["threads"]) - resolved if "threads" in event else None


def lane_closed_at(entry):
    closed = any(r.get("code") == "declined" for r in entry.get("reasons") or [] if isinstance(r, dict))
    return (entry.get("closedAt") or entry.get("updated")) if entry.get("state") == "done" and closed else None


def read_checkpoints(path, *, missing_ok=True):
    try:
        doc = json.loads(path.read_text())
    except FileNotFoundError:
        if not missing_ok:
            raise
        return {"prs": {}, "backoff": {}}
    if not isinstance(doc, dict) or not isinstance(doc.get("prs"), dict) or not isinstance(doc.get("backoff"), dict):
        raise ValueError("invalid poller checkpoints")
    return doc


def repair_attempt_history(doc):
    """Recover scheduling metadata independently of observations and deliveries."""
    repairs = []
    now = hosts._now()

    def valid_attempt(row):
        if not isinstance(row, dict):
            return False
        order = row.get("order", 0)
        at = hosts._parse(row.get("at"))
        return (type(order) is int and 0 <= order <= MAX_READ_ORDER
                and (row.get("at") is None or (at is not None and at <= now)))

    attempted = doc.get("attempted", {})
    if not isinstance(attempted, dict):
        doc["attempted"] = attempted = {}
        repairs.append("reset attempted")
    else:
        damaged = [key for key, row in attempted.items() if not valid_attempt(row)]
        for key in damaged:
            del attempted[key]
        if damaged:
            repairs.append("reset %d invalid attempted row(s)" % len(damaged))
    last_order = max((row.get("order", 0) for row in attempted.values()), default=0)
    order = doc.get("attemptOrder", 0)
    if type(order) is not int or not last_order <= order <= MAX_READ_ORDER:
        doc["attemptOrder"] = last_order
        repairs.append("reset attemptOrder")
    return repairs


def repair_unread(doc):
    doc["unread"], note = unread.repair(doc.get("unread", {}))
    return [note] if note else []


def checkpoint(key):
    try:
        record = read_checkpoints(Path(loops.state_dir()) / "pr-poller" / "checkpoints.json")["prs"].get(key)
    except (OSError, ValueError):
        return {}
    return record if valid_record(record) else {}


def record_for_entry(record, entry):
    return record if record.get("bindingRevision") == entry.get("bindingRevision") else {}


def lane_facts(snapshot, record, entry):
    """Normalize unversioned host votes the same way for the lane and the poller."""
    pin = review_pin(snapshot, record, entry) if record else None
    if pin is None:
        return snapshot
    stamp = dict(snapshot["myStamp"], sha=pin[1])
    return dict(snapshot, myStamp=stamp, lastReviewedSha=pin[1],
                voteHeadUnknown=not pin[1])


def visible_events(record, entry, snapshot=None):
    lane = entry.get("lane")
    acked = set(entry.get("seenWakeEvents") or [])
    events = {event["id"]: event for event in record.get("delivered", []) if event.get("owner") == lane}
    events.update({event["id"]: event for event in record.get("pending", [])})
    resolved = resolved_threads(snapshot) if snapshot else set()
    return {eid: event["reason"] for eid, event in events.items()
            if event.get("reason") in REASON_NEXT and eid not in acked
            and event_threads(event, resolved) != set()}


def comment_versions(snapshot):
    """Remember versions even when the lane already replied or acknowledged the thread."""
    ids = loops._ids(snapshot)
    return {
        digest([thread.get("id"), loops.comment_key(comment)]): (
            digest(comment.get("body") or ""), digest(str(thread.get("id") or "?")))
        for thread in snapshot.get("threads") or [] if isinstance(thread, dict) and not thread.get("resolved")
        for comment in thread.get("comments") or [] if isinstance(comment, dict)
        and not loops._is_me(comment.get("author"), ids)
        and not loops.is_bot(comment)
    }


def observed_snapshot(snapshot, key, host):
    snapshot = loops.check_snap(snapshot)
    pr = snapshot["pr"]
    if pr["key"] != key or (pr.get("host") or "github") != host:
        raise ValueError("snapshot does not match the tracked PR")
    state = (pr.get("state") or "").lower()
    if state not in TERMINAL and (state != "open" or not pr.get("headSha")):
        raise ValueError("snapshot lacks an explicit PR state or head")
    return snapshot


def inbox_position(lane, eid):
    for pos, line in enumerate(mesh._read_lines(mesh._inbox_path(lane)), 1):
        try:
            if json.loads(line).get("id") == eid:
                return pos
        except (ValueError, AttributeError):
            continue
    return None


def signal(lane, entry, event, key):
    """Replay a persisted intent without appending the same mailbox event again."""
    mesh._check_name(lane)
    eid = event["id"]
    text = "PR-LOOP WAKE %s [%s]: %s" % (key, eid, ", ".join(event["reasons"]))
    position = inbox_position(lane, eid)
    receipt = Path(loops.state_dir()) / "pr-poller" / "receipt" / eid
    if receipt.is_file() and receipt.read_text() == lane:
        return True, None
    if position is None:
        record = {"id": eid, "at": mesh.now(), "from": SENDER, "to": lane, "text": text}
        mesh._append_line(mesh._inbox_path(lane), json.dumps(record))
    elif position <= max(mesh.read_cursor(lane), mesh._woken(lane)):
        return True, None
    hold = mesh.hold_reason(lane, entry)
    if hold:
        return ("held", None) if "CLI move" not in hold else (False, hold)
    if entry.get("status") in {"parked", "done"} or mesh.stopped(entry, lane):
        prefix, entry, detail = mesh.reopen_or_heal(SENDER, lane, entry)
        if prefix is None:
            return False, "reopen: %s" % detail
    mesh.maybe_rearm(SENDER, lane, text, entry)
    transport, ok, detail = mesh.wake(SENDER, lane, text, entry, eid)
    if ok:
        mesh._atomic_write(str(receipt), lane)
        return True, None
    return False, "%s: %s" % (transport, detail.split(mesh.RETRYING)[0])


def registry_version(entry):
    return [entry.get(key) for key in ("host", "hostName", "createdAt", "seenFingerprint", "updated")]


def valid_record(record):
    def valid_events(events):
        return (isinstance(events, list) and all(
            isinstance(event, dict) and isinstance(event.get("id"), str)
            and isinstance(event.get("reason", ""), str)
            and isinstance(event.get("threads", []), list)
            and all(isinstance(thread, str) for thread in event.get("threads", []))
            and (not event.get("terminal") or all(
                k in event for k in ("head", "fingerprint", "registryVersion")))
            for event in events))

    return (isinstance(record, dict) and isinstance(record.get("actions"), dict)
            and isinstance(record.get("owner"), list) and len(record["owner"]) == 2
            and all(isinstance(record.get(field, {}), dict) for field in
                    ("comments", "threadFacts", "readyDelivered"))
            and isinstance(record.get("redFacts", []), list)
            and all(isinstance(fact, str) for fact in record.get("redFacts", []))
            and (record.get("reopening") is None or isinstance(record["reopening"], dict))
            and valid_events(record.get("pending")) and valid_events(record.get("delivered", [])))


def review_pin(snapshot, record, entry=None):
    stamp = snapshot.get("myStamp")
    if not stamp:
        return None
    revision = snapshot.get("myVoteRevision")
    if "myVoteRevision" not in snapshot:
        return None  # the host supplied a commit on this stamp
    evidence = digest([snapshot.get("me"), stamp.get("value"), revision])
    accepted = (entry or {}).get("recheckedVote")
    if isinstance(accepted, list) and len(accepted) == 2 and accepted[0] == evidence:
        return accepted
    prior = record.get("reviewPin")
    if isinstance(prior, list) and len(prior) == 2 and prior[0] == evidence:
        return prior
    head = snapshot["pr"].get("headSha")
    return [evidence, head if head and head == record.get("head") and revision is not None else None]


class Poller:
    def __init__(self, directory, interval):
        self.directory = directory
        self.interval = interval
        self.doc_path = directory / "checkpoints.json"
        self.doc = None
        self.records = None
        self.save_lock = threading.RLock()
        self.workers = []
        self.review_drafts = True

    def load(self):
        self.doc = read_checkpoints(self.doc_path)
        self.records = self.doc["prs"]
        return repair_attempt_history(self.doc) + hosts.repair_backoff(self.doc["backoff"]) + repair_unread(self.doc)

    def save(self):
        with self.save_lock:
            mesh._atomic_write(str(self.doc_path), json.dumps(self.doc, sort_keys=True) + "\n")

    def observe(self, key, snapshot, tracked):
        def record(registry):
            entry = registry["loops"].get(key)
            if not isinstance(entry, dict) or not entry.get("lane"):
                return
            if any(entry.get(field) != tracked.get(field) for field in ("host", "hostName", "url", "serverKey", "bindingRevision")):
                return
            state = snapshot["pr"]["state"].lower()
            terminal = state if state in TERMINAL else None
            old = self.records.get(key)
            if old is not None and not valid_record(old):
                raise ValueError("invalid PR checkpoint")
            old = record_for_entry(old or {}, entry)
            pin = review_pin(snapshot, old, entry)
            # The first poll must place an unversioned vote even though legacy lane commands haven't switched.
            with_acks = loops.with_acks(snapshot, registry["loops"])
            snap = lane_facts(with_acks, old or {"reviewPin": pin}, entry)
            ev = loops.evaluate(snap, entry.get("as"), review_drafts=self.review_drafts)
            head = ev["headSha"]
            owner = [entry.get("lane"), ev["as"]]
            prior = dict(old.get("actions", {}))
            ready = dict(old.get("readyDelivered", {}))
            current, thread_facts = ({}, {}) if terminal else action_inputs(snap, ev)
            # issue #786: with prSweep.reviewDrafts false, a reviewer has no review to do on a draft, so its new
            # head is saved without a wake; replies on our threads and a close still wake, and the flip to ready does
            draft_hold = not terminal and loops.draft_hold(snap["pr"], ev["as"], self.review_drafts)
            if draft_hold:
                current.pop(digest("review"), None)
            ready_after_hold = bool(old.get("draftHold")) and not draft_hold and not terminal
            lane_fp = entry.get("seenPollFingerprint")
            legacy = loops.sweep_facts(with_acks) if not lane_fp else None
            if lane_fp:
                same_facts = lane_fp == loops.fingerprint(snap, tracked=True)
                checked_after_poll = old.get("observation") == entry.get("seenPollObservation")
            else:
                same_facts = entry.get("seenFingerprint") == loops.fingerprint(legacy)
                checked_after_poll = old.get("laneFingerprint") != entry.get("seenFingerprint")
            seen = same_facts and (not old or checked_after_poll)
            legacy_actions = None
            if seen and legacy:
                # The WATCH hash uses the original Azure shape, but bot comments never supply wake facts.
                legacy = loops.sweep_facts(with_acks, keep_bot_flags=True)
                legacy_actions = action_inputs(legacy, loops.evaluate(legacy, entry.get("as")))[0]
            reopening_after_kill = self.interrupted_reopen(old, entry)
            reopened = bool(old.get("closedAt") or reopening_after_kill or lane_closed_at(entry)) and not terminal
            if not terminal and entry.get("state") == "done" and not reopened:
                return  # a manual disposal is different from a confirmed host close
            if reopened and not reopening_after_kill:
                prior, ready = {}, {}
            resolved = resolved_threads(snap)
            prior_threads = dict(old.get("threadFacts", {}))
            prior_red = set(old.get("redFacts", []))
            red = {fact for fact, (reason, _revision) in current.items() if reason == "checks-red"}
            partial = snap.get("partialRead")
            checks = loops.check_list(snap["pr"])
            known_checks = {digest("check:" + c["name"]) for c in checks if c["state"] in {"pending", "passing"}}
            if not partial and (snap["pr"].get("build") in {"pending", "passing"}
                                or snap["pr"].get("checksPending")):
                known_checks.update(prior_red - red)
            cleared = (prior_red & known_checks) - red
            prior_red.difference_update(cleared)
            prior_red.update(red)
            cleared.update(fact for fact, thread in prior_threads.items() if thread in resolved)
            if not partial and digest("review") not in current:
                cleared.add(digest("review"))
            for fact in cleared:
                prior.pop(fact, None)
                prior_threads.pop(fact, None)

            ready_state = merge_ready(snapshot["pr"])
            current_reasons = {reason for reason, _revision in current.values()}
            old_comments = old.get("comments", {})
            comments = comment_versions(snap)
            edited = {thread for comment, (body, thread) in comments.items()
                      if ev["as"] == "author" and comment in old_comments
                      and old_comments[comment] not in (body, [body, thread])}

            def live_event(event):
                reason = event.get("reason") or ("closed" if event.get("terminal") else "needs-work")
                threads = event_threads(event, resolved)
                if terminal:
                    keep = reason == "closed"
                elif reason == "first-comment":
                    keep = threads != set()
                else:
                    keep = reason != "closed" and event.get("head", old.get("head", head)) == head
                    if reason == "ready" and ready_state is False:
                        keep = False
                    if reason in {"needs-work", "new-commit-after-approval"} and not partial:
                        keep &= reason in current_reasons
                    if reason == "checks-red" and not partial and (known_checks or cleared):
                        keep &= bool(red or prior_red)
                if not keep:
                    return None
                updated = dict(event, reason=reason, head=head, pr=key)
                if threads is not None:
                    updated["threads"] = sorted(threads)
                return updated

            seen_events = set(entry.get("seenWakeEvents") or [])
            pending = [dict(live, owner=owner[0]) for event in old.get("pending", [])
                       if event["id"] not in seen_events and (live := live_event(event))]
            delivered = [live for event in old.get("delivered", [])
                         if event["id"] not in seen_events and (live := live_event(event))]
            reasons = set()
            terminal_fp = loops.fingerprint(loops.sweep_facts(snapshot)) if terminal else None
            new_threads = set()
            has_handoff = bool(old and old.get("owner") != owner)
            if has_handoff and not terminal:
                for event in delivered:
                    if event["owner"] != owner[0] and event["reason"] == "first-comment":
                        reasons.add("first-comment")
                        new_threads.update(event.get("threads", []))
            if terminal:
                if not old.get("closedAt") and not lane_closed_at(entry) and not pending:
                    reasons.add("closed")
            else:
                if edited and (not seen or not lane_fp):
                    reasons.add("first-comment")
                    new_threads.update(edited)
                if not seen and old.get("head") and old["head"] != head:
                    if "needs-work" in current_reasons and any(e.get("reason") == "needs-work"
                                                              for e in old.get("pending", [])):
                        reasons.add("needs-work")
                for fact, (reason, revision) in current.items():
                    if reason == "ready":
                        if owner[0] not in ready.get(head, []):
                            reasons.add(reason)
                    else:
                        lane_saw_fact = seen and (legacy_actions is None or
                                                  legacy_actions.get(fact) == (reason, revision))
                        if (has_handoff or (not lane_saw_fact and prior.get(fact) != revision)
                                or (ready_after_hold and fact == digest("review"))):
                            reasons.add(reason)
                            if fact in thread_facts:
                                new_threads.add(thread_facts[fact])

            for reason in sorted(reasons):
                existing = next((event for event in pending if event["reason"] == reason), None)
                if existing is not None:
                    if reason == "first-comment":
                        existing["threads"] = sorted(set(existing.get("threads", [])) | new_threads)
                    continue
                event = {"id": "pr-poll-" + uuid.uuid4().hex, "reason": reason, "pr": key,
                         "owner": owner[0], "head": head}
                if reason == "first-comment" and new_threads:
                    event["threads"] = sorted(new_threads)
                if terminal:
                    event.update(terminal=terminal, registryVersion=registry_version(entry),
                                 fingerprint=terminal_fp)
                pending.append(event)
            actions = dict(prior, **{fact: revision for fact, (_reason, revision) in current.items()})
            reopening = ({"registryVersion": registry_version(entry)} if reopened and entry.get("state") == "done"
                         else None)
            # A snapshot read before this pass is no newer look at the PR than the lane's own.
            observation = snapshot.get("fromSaved") and old.get("observation") or uuid.uuid4().hex
            fresh = dict(old, owner=owner, actions={} if terminal else actions, pending=pending, delivered=delivered,
                         readyDelivered=ready, reviewPin=pin, head=head,
                         closedAt=(old.get("closedAt") or lane_closed_at(entry) or loops.now_iso()) if terminal else None,
                         terminalState=terminal, bindingRevision=entry.get("bindingRevision"), reopening=reopening,
                         threadFacts=dict(prior_threads, **thread_facts),
                         redFacts=sorted(prior_red), comments=dict(old_comments, **comments),
                         readyUnknown=ready_state is None, observation=observation,
                         laneFingerprint=entry.get("seenFingerprint"), draftHold=True)
            if not draft_hold:
                fresh.pop("draftHold")
            # spool before the save: a poll stopped in between repeats an event (the refresh marks it once) rather than
            # saving the new head with no event behind it
            if old.get("head") and head and old["head"] != head and not terminal:
                spool_refresh_event("pr-push", key)
            if terminal == "merged" and old.get("terminalState") != "merged":
                spool_refresh_event("pr-merge", key)
            with self.save_lock:
                self.records[key] = fresh
                self.save()
            if terminal and entry.get("state") != "done":
                loops._apply_eval(entry, ev, bound=True)
                entry["closedAt"] = fresh["closedAt"]
                entry["seenFingerprint"] = terminal_fp
            elif reopened:
                loops._apply_eval(entry, ev, bound=True)
                entry.pop("closedAt", None)
            for field in ("hostName", "url", "serverKey"):
                if not entry.get(field) and snapshot["pr"].get(field):
                    entry[field] = snapshot["pr"][field]

        loops.edit_registry(record, strict=True)

    def recover_terminal(self, cfg):
        """Finish a confirmed close if the last process died before committing it to the registry."""
        todo = [(key, event) for key, record in self.records.items() if valid_record(record)
                for event in record["pending"] if event.get("terminal") and repos.is_allowed(cfg, key)]
        if not todo:
            return

        def recover(registry):
            for key, event in todo:
                entry = registry["loops"].get(key)
                if not isinstance(entry, dict) or entry.get("state") == "done":
                    continue
                if not record_for_entry(self.records[key], entry) or registry_version(entry) != event["registryVersion"]:
                    continue
                terminal = {"pr": {"key": key, "host": entry.get("host"), "state": event["terminal"],
                                   "headSha": event["head"]}}
                loops._apply_eval(entry, loops.evaluate(terminal, entry.get("as")), bound=True)
                entry["seenFingerprint"] = event["fingerprint"]

        loops.edit_registry(recover, strict=True)

    @staticmethod
    def interrupted_reopen(record, entry):
        return (isinstance(record, dict) and (record.get("reopening") or {}).get("registryVersion")
                == registry_version(entry))

    def flush(self, cfg, key, allow_work):
        record = self.records.get(key)
        if record is None and key not in self.records:
            return 0, 0
        if not valid_record(record):
            raise ValueError("invalid PR checkpoint")
        if not record["pending"]:
            return 0, 0
        entry = loops.load_registry(strict=True)["loops"].get(key)
        lane = entry.get("lane") if isinstance(entry, dict) else None
        if not lane or not repos.is_allowed(cfg, key):
            self.retire(key, record, list(record["pending"]), "PR no longer tracked")
            return 0, 0
        if not record_for_entry(record, entry):
            self.retire(key, record, list(record["pending"]), "registered server changed")
            return 0, 0
        if (entry.get("state") == "done" and not record.get("closedAt") and not lane_closed_at(entry)
                and not self.interrupted_reopen(record, entry)):
            disposed = [event for event in record["pending"] if not event.get("terminal")]
            if disposed:
                self.retire(key, record, disposed, "PR already done")
        events = [event for event in record["pending"]
                  if (entry.get("state") == "done" if event.get("terminal") else
                      allow_work and entry.get("state") != "done"
                      and not (event.get("reason") == "ready" and record.get("readyUnknown")))]
        if not record["pending"]:
            return 0, 0
        if lane in fleet_desks_retired.RETIRED and fleet_desks_retired.damage():  # it may be retired: the events wait
            return 0, 0
        if fleet_desks_retired.entry(lane):  # part of issue #505: events wait for `fleet pr-lanes adopt`
            closed = [event for event in events if event.get("terminal")]
            if closed:  # adopt skips a PR that is done, so nobody would ever get these
                self.retire(key, record, closed, "PR closed while retired desk %s had it" % lane)
            return 0, 0
        target = loops._roster(strict=True).get(lane)
        if not isinstance(target, dict):
            hold = mesh.hold_reason(lane, None)
            return (0, 0) if hold and "is off" in hold else (0, lane)
        if not events:
            return 0, 0
        ids = [event["id"] for event in events]
        bundle = {"id": ids[0] if len(ids) == 1 else "pr-poll-" + digest(ids)[:32],
                  "reasons": sorted({event.get("reason") or ("closed" if event.get("terminal") else "needs-work")
                                     for event in events})}
        delivered, detail = signal(lane, target, bundle, key)
        if delivered == "held":
            return 0, 0
        if not delivered:
            reason = " ".join(detail.split())[:300]
            print("PR poller: wake for %s to %s pending (%s)" % (key, lane, reason), file=sys.stderr)
            with self.save_lock:
                for event in events:
                    event["deliveryError"] = reason
                self.save()
            return 0, 1
        with self.save_lock:
            record["owner"] = [lane, entry.get("as") or record["owner"][1]]
            for event in events:
                event.pop("deliveryError", None)
                if event.get("reason") == "ready":
                    owners = record.setdefault("readyDelivered", {}).setdefault(event["head"], [])
                    if lane not in owners:
                        owners.append(lane)
                record.setdefault("delivered", []).append(dict(
                    event, owner=lane, reason=event.get("reason") or ("closed" if event.get("terminal") else "needs-work")))
            self.retire(key, record, events)
        (self.directory / "receipt" / bundle["id"]).unlink(missing_ok=True)
        return 1, 0

    def retire(self, key, record, events, reason=None):
        if reason:
            print("PR poller: retired event for %s (%s)" % (key, reason), file=sys.stderr)
        with self.save_lock:
            for event in events:
                record["pending"].remove(event)
            self.save()

    def heartbeat(self, data):
        mesh._atomic_write(str(self.directory / "heartbeat.json"), json.dumps(data, sort_keys=True) + "\n")

    def reads(self, source, entries, results, deadline):
        """Read one host's PRs, READERS at a time, in their order. On GitHub only those that changed are read in full."""
        hosts._request_deadline.at = deadline
        hosts._request_deadline.gap = READ_GAP
        try:
            source.find_unchanged(entries)
        except Exception as e:  # it only saves points, so every PR is read in full
            print("PR poller: no change check (%s)" % type(e).__name__, file=sys.stderr)
        if time.monotonic() >= deadline:  # nothing can start any more, which must not pass as merely late
            for key, _entry, _cfg in entries:
                results.put((key, TimeoutError("host poll deadline"), False))
            return
        todo = deque(entries)
        readers = [threading.Thread(target=self.reader, args=(source, todo, results, deadline), daemon=True)
                   for _ in range(min(READERS, len(entries)))]
        for reader in readers:
            reader.start()
        for reader in readers:
            reader.join()

    def reader(self, source, todo, results, deadline):
        hosts._request_deadline.at = deadline
        hosts._request_deadline.gap = READ_GAP
        while time.monotonic() < deadline:
            try:
                key, entry, cfg = todo.popleft()
            except IndexError:
                break
            if source.out_of_quota(key, cfg):  # not started, so it keeps its place in front for the next run
                results.put((key, None, False))
                continue
            results.put((key, None, True))
            started = time.monotonic()
            try:
                result = source.snapshot(key, entry, cfg=cfg)
            except Exception as e:
                result = LATE if time.monotonic() >= deadline > started > deadline - HUNG else e
            results.put((key, result, False))

    def tick(self, config, fixtures):
        report = {"startedAt": loops.now_iso(), "intervalSec": self.interval, "finishedAt": None,
                  "progressAt": loops.now_iso(), "checked": 0, "terminal": 0, "limited": 0,
                  "errors": 0, "late": 0, "sent": 0, "waiting": 0}
        try:
            previous = json.loads((self.directory / "heartbeat.json").read_text())
            report["lastFinished"] = previous if previous.get("finishedAt") else previous.get("lastFinished")
            if report["lastFinished"]:
                report["lastFinished"].pop("lastFinished", None)
        except (OSError, ValueError, AttributeError):
            pass
        self.heartbeat(report)

        broken = []  # what fails this run; a PR that could not be read does so only when its whole host is down
        good, limited, failing = set(), set(), {}

        def failed(key, error):
            print("PR poller: %s failed (%s)" % (key, hosts.failure_reason(error)), file=sys.stderr)
            report["errors"] += 1
            broken.append(key)

        def not_read(key, error):
            failed(key, error)
            broken.remove(key)
            failing[key] = report.setdefault("failedPRs", {})[key] = hosts.failure_reason(error)

        retrying = {}

        def flush(key, allow_work=False):
            try:
                sent, waiting = self.flush(cfg, key, allow_work)
                report["sent"] += sent
                if waiting:
                    retrying[key] = waiting
                else:
                    retrying.pop(key, None)
            except Exception as e:
                failed(key, e)

        def observation(key, result):
            entry = tracked[key]
            try:
                if isinstance(result, Exception):
                    raise result
                if result is None and fixtures is None:
                    report["limited"] += 1
                    limited.add(key)
                    return
                snap = observed_snapshot(result, key, entry.get("host") or "github")
            except Exception as e:
                (failed if fixtures is not None else not_read)(key, e)
                return
            good.add(key)
            try:
                self.observe(key, snap, entry)
                report["checked"] += 1
                if snap.get("partialRead"):
                    report.setdefault("partialPRs", []).append(key)
                    report["partial"] = len(report["partialPRs"])
                    print("PR poller: %s partly read" % key, file=sys.stderr)
                report["terminal"] += snap["pr"]["state"].lower() in TERMINAL
            except Exception as e:
                failed(key, e)
                return
            flush(key, allow_work=True)

        try:
            repairs = self.load() if self.doc is None else []
            if repairs:
                report["checkpointRepairs"] = repairs
                print("PR poller: checkpoints.json: " + ", ".join(repairs), file=sys.stderr)
                self.save()
            cfg = loops.sweep_config(config)
            if not isinstance(cfg, dict):
                raise ValueError("missing prSweep configuration")
            self.review_drafts = cfg.get("reviewDrafts") is not False
            self.recover_terminal(cfg)
            registry = loops.load_registry(strict=True)["loops"]
            if not self.doc_path.exists():
                self.save()
            for key in self.records:
                flush(key)
            tracked = {}
            for key, entry in registry.items():
                if not isinstance(entry, dict):
                    failed(key, ValueError("invalid registry entry"))
                elif entry.get("lane") and repos.is_allowed(cfg, key):
                    record = self.records.get(key, {})
                    if key in self.records and not valid_record(record):
                        continue  # flush already reported the invalid record
                    record = record_for_entry(record, entry)
                    closed = hosts._parse(record.get("closedAt") or lane_closed_at(entry))
                    attempt = self.doc.get("attempted", {}).get(key) or {}
                    tried = hosts._parse(attempt.get("at"))
                    now = datetime.datetime.now(datetime.timezone.utc)
                    if (entry.get("state") != "done" or self.interrupted_reopen(record, entry)
                        or (closed and now - closed < REOPEN_WINDOW
                            and record.get("terminalState") != "merged"
                            and (not tried or now - tried >= REOPEN_INTERVAL))):
                        tracked[key] = entry
            if fixtures is not None:
                for key in tracked:
                    if key in fixtures or tracked[key].get("state") != "done":
                        observation(key, fixtures.get(key))
            else:
                source = hosts.TrackedSnapshots(cfg, loops.state_dir(), self.doc["backoff"], self.save,
                                               lock=self.save_lock)
                groups, late = self.poll_hosts(source, tracked, observation, failed, report)
                self.count_unread(groups, late, good, limited, source.waiting, failing, not_read, broken)
                report["late"] = len(late.keys() - failing.keys())
                self.tell_quota(source.held)
                source.forget_saved(tracked)
                if source.invalid_hosts:
                    report["hostConfigErrors"] = sorted(source.invalid_hosts)
        except Exception as e:
            failed("pass", e)
        report["waiting"] = len(retrying)
        report["waitingOwners"] = {key: owner for key, owner in retrying.items() if isinstance(owner, str)}
        report["finishedAt"] = loops.now_iso()
        self.heartbeat(report)
        print(json.dumps(report, sort_keys=True), flush=True)
        return 1 if broken else 0

    def count_unread(self, groups, late, good, limited, waiting, failing, not_read, broken):
        """Count the PRs that failed, and tell about one that keeps failing. A host is down when it was asked and none of
        its PRs could be read: that fails the run, and says nothing about its single PRs."""
        failed, asked = {}, set()
        for keys in groups:
            started = [key for key in keys if key in failing or late.get(key)]
            if any(key in good for key in keys) or any(key in limited for key in keys) and hosts.only_gone(
                    failing[key] for key in keys if key in failing):
                failed.update({key: failing[key] for key in keys if key in failing})
                asked.update(key for key in keys if key in good or key in failing)
            elif (any(key in failing for key in keys) or started and not any(key in limited for key in keys)
                  ) and not any(key in waiting for key in keys):
                for key in started:
                    if key not in failing:
                        not_read(key, TimeoutError("host poll deadline"))
                broken.extend(started)
        tracked = {key for keys in groups for key in keys}
        rows = self.doc["unread"] = unread.count(self.doc.get("unread", {}), failed,
                                                 lambda key: key in tracked and key not in asked)
        if not unread.tell(SENDER, rows):
            broken.append("unread")
        self.save()

    def tell_quota(self, held):
        """Say which reads wait as an account's hourly GitHub quota is low, and tell ROUTE once until that resets. It is
        no failure, so a message that could not be sent is only tried again."""
        now = time.time()
        told = self.doc.get("quotaTold")
        told = {k: v for k, v in (told if isinstance(told, dict) else {}).items() if type(v) is int and v + 300 > now}
        # 300: GitHub's answers name reset times that are a few minutes apart
        for account, row in sorted(held.items()):
            said = ("%d of %d points left, %d PR(s) not read, it resets at %s. They come first in the next run."
                    % (row["left"], row["limit"], row["prs"], time.strftime("%H:%MZ", time.gmtime(row["reset"]))))
            print("PR poller: a GitHub account's hourly quota is low: " + said, file=sys.stderr)
            if account not in told:
                try:
                    mesh.deliver(SENDER, mesh.orch_name(), "PR-QUOTA a GitHub account's hourly quota is low, so the PR "
                                 "poller stopped early and leaves the rest to other gh commands: " + said)
                    told[account] = row["reset"]
                except Exception as e:  # noqa: BLE001
                    print("PR poller: could not tell ROUTE about it: %s" % type(e).__name__, file=sys.stderr)
        self.doc["quotaTold"] = told
        self.save()

    def poll_hosts(self, source, tracked, observation, failed, report):
        """Read every tracked PR. Returns (the keys of each host, {key: it was started} of those the time left over)."""
        groups, outstanding, began, late = {}, set(), {}, {}
        attempted = self.doc.setdefault("attempted", {})
        for key in sorted(tracked, key=lambda key: (attempted.get(key) or {}).get("order", 0)):
            entry = tracked[key]
            try:
                cfg = source.config_for(key, entry)
                groups.setdefault(json.dumps(cfg, sort_keys=True), []).append((key, entry, cfg))
            except Exception as e:
                failed(key, e)
        members = [[key for key, _entry, _cfg in entries] for entries in groups.values()]
        results = queue.Queue()
        deadline = time.monotonic() + PASS_BUDGET
        self.workers = [(identity, worker) for identity, worker in self.workers if worker.is_alive()]
        active = {identity for identity, _worker in self.workers}
        while groups or outstanding:
            self.workers = [(identity, worker) for identity, worker in self.workers if worker.is_alive()]
            for identity in list(groups):
                if len(self.workers) >= WORKERS or time.monotonic() >= deadline:
                    break
                entries = groups.pop(identity)
                if identity in active:
                    for key, _entry, _cfg in entries:
                        observation(key, TimeoutError("previous host read has not finished"))
                    continue
                host_deadline = min(deadline, time.monotonic() + HOST_BUDGET)
                worker = threading.Thread(target=self.reads, args=(source, entries, results, host_deadline),
                                          daemon=True)
                worker.start()
                self.workers.append((identity, worker))
                outstanding.update(key for key, _entry, _cfg in entries)
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            try:
                key, snapshot, started = results.get(timeout=min(1, remaining))
                if started:
                    began[key] = time.monotonic()
                    with self.save_lock:
                        self.doc["attemptOrder"] = self.doc.get("attemptOrder", 0) + 1
                        attempted[key] = {"at": loops.now_iso(), "order": self.doc["attemptOrder"]}
                        self.save()
                else:
                    outstanding.remove(key)
                    if snapshot is LATE:
                        late[key] = True
                    else:
                        observation(key, snapshot)
            except queue.Empty:
                if not self.workers and not groups:
                    break
            report["progressAt"] = loops.now_iso()
            self.heartbeat(report)
        outstanding.update(key for group in groups.values() for key, _entry, _cfg in group)
        for key in sorted(outstanding):
            if key in began and time.monotonic() - began[key] >= HUNG:
                observation(key, TimeoutError("host poll deadline"))
            else:
                late[key] = key in began
        for key in late:  # also one that had started, else the slow ones at the end would stay there
            if key in attempted:
                attempted[key]["order"] = 0
        self.save()
        return members, late


def status(directory, args):
    try:
        data = json.loads((directory / "heartbeat.json").read_text())
        finished = data["finishedAt"]
        at = hosts._parse(finished or data.get("progressAt") or data["startedAt"])
        if not at:
            raise ValueError("invalid timestamp")
        age = (datetime.datetime.now(datetime.timezone.utc) - at).total_seconds()
        max_age = args.max_age if args.max_age is not None else data["intervalSec"] * 3
        last = data if finished else data.get("lastFinished") or {}
        started = hosts._parse(data["startedAt"])
        now = datetime.datetime.now(datetime.timezone.utc)
        last_at = hosts._parse(last.get("finishedAt"))
        stale = age > max_age or (not finished and (now - started).total_seconds() > min(max_age, PASS_BUDGET))
        unhealthy = (age < 0 or started > now or not last_at or last_at > now
                     or (now - last_at).total_seconds() > max_age
                     or any(last.get(field) for field in ("errors", "waiting", "limited", "late")))
        if not finished:
            with (directory / "poll.lock").open("a") as lock:
                try:
                    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    unhealthy = True
                except BlockingIOError:
                    pass
        state = "stale" if stale else ("degraded" if unhealthy else "ok")
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        data, last, state = {}, {}, "missing"
    try:
        doc = read_checkpoints(directory / "checkpoints.json", missing_ok=not last)
        invalid = any(not valid_record(record) for record in doc["prs"].values())
        repairs = repair_attempt_history(doc) + hosts.repair_backoff(doc["backoff"]) + repair_unread(doc)
    except (OSError, ValueError):
        invalid, repairs = True, []
    diagnostics = {}
    damaged = []
    for field, empty in (("checkpointRepairs", []), ("hostConfigErrors", []),
                         ("partialPRs", []), ("waitingOwners", {}), ("failedPRs", {})):
        value = last.get(field, empty)
        valid = isinstance(value, type(empty)) and all(isinstance(item, str) for item in
                    (value.values() if isinstance(empty, dict) else value))
        if not valid:
            damaged.append(field)
            data.pop(field, None)
            value = empty
        diagnostics[field] = value
    if damaged:
        data["heartbeatError"] = "invalid heartbeat fields: " + ", ".join(damaged)
        if state == "ok":
            state = "degraded"
    notices = list(dict.fromkeys(repairs + diagnostics["checkpointRepairs"]))
    bad_hosts = diagnostics["hostConfigErrors"]
    if (notices or bad_hosts) and state == "ok":
        state = "degraded"
    if notices:
        data["checkpointRepairs"] = notices
    if bad_hosts:
        data["hostConfigErrors"] = bad_hosts
    if invalid:
        state = "degraded"
        data["checkpointError"] = "invalid or unreadable checkpoints.json"
    if args.json:
        print(json.dumps(dict(data, status=state), sort_keys=True))
    else:
        print("PR poller: " + state)
        if invalid:
            print("  " + data["checkpointError"])
        if damaged:
            print("  " + data["heartbeatError"])
        for repair in notices:
            print("  checkpoints.json: " + repair)
        for host in bad_hosts:
            print("  invalid host configuration: " + host)
        for key in sorted(diagnostics["partialPRs"]):
            print("  %s partly read" % key)
        for key, why in sorted(diagnostics["failedPRs"].items()):
            print("  %s not read: %s" % (key, why))
        if type(last.get("late")) is int and last["late"]:
            print("  %d not read in time; they come first in the next run" % last["late"])
        for key, owner in sorted(diagnostics["waitingOwners"].items()):
            print("  %s waiting for %s (owner missing from roster)" % (key, owner))
    return 0 if state == "ok" else 1


def seconds(value):
    n = int(value)
    if n < 1:
        raise argparse.ArgumentTypeError("must be a positive number of seconds")
    return n


def add_commands(ap):
    sub = ap.add_subparsers(dest="verb", required=True)
    once = sub.add_parser("once", help="check tracked PRs once")
    once.add_argument("--config")
    once.add_argument("--snapshots", help="read test snapshots from a JSON or JSONL file")
    run = sub.add_parser("run", help="poll tracked PRs periodically")
    run.add_argument("--config")
    run.add_argument("--interval", type=seconds, default=INTERVAL)
    health = sub.add_parser("status", help="read the poller heartbeat")
    health.add_argument("--max-age", type=seconds)
    health.add_argument("--json", action="store_true")
    ap.set_defaults(fn=run_command)


def run_command(args):
    directory = Path(loops.state_dir()) / "pr-poller"
    if args.verb == "status":
        return status(directory, args)
    try:
        loops._guard("poll")
        fixtures = None
        if args.verb == "once" and args.snapshots:
            fixtures = {}
            for snap in loops.read_snaps(args.snapshots, True):
                key = loops.check_snap(snap)["pr"]["key"]
                if key in fixtures:
                    raise ValueError("duplicate fixture for " + key)
                fixtures[key] = snap
        directory.mkdir(parents=True, exist_ok=True)
        with (directory / "poll.lock").open("a") as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                print("PR poller: another poller holds the lock", file=sys.stderr)
                return 1
            poller = Poller(directory, getattr(args, "interval", INTERVAL))
            if args.verb == "once":
                return poller.tick(args.config, fixtures)
            while True:
                poller.tick(args.config, None)
                time.sleep(args.interval)
    except (OSError, ValueError, AttributeError) as e:
        print("PR poller: %s" % e, file=sys.stderr)
        return 1

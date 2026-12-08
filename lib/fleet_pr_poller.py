"""Periodic PR checks over the existing loop registry, with a durable mailbox outbox."""

import argparse
from collections import Counter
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

import fleet_mesh as mesh
import fleet_pr_hosts as hosts
import fleet_pr_loop as loops
import fleet_pr_repos as repos


INTERVAL = 180
SENDER = "pr-poller"
TERMINAL = {"closed", "declined", "merged"}
HOST_BUDGET = 120
PASS_BUDGET = 150
WORKERS = 8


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


def merge_ready(pr):
    """True, False, or None when a required observation is still unknown."""
    if pr.get("draft") or pr.get("mergeBlocked") is True:
        return False
    required = [c for c in loops.check_list(pr) if c["required"] is not False]
    states = {c["state"] for c in required} if required else {pr.get("build")}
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
    facts = {}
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
        status = loops._thread_status(thread, loops._ids(snapshot), role, snapshot.get("acked"))
        if status and status[0] in {"reply-to-us", "thread-theirs"}:
            code, last, fix = status
            tid = str(thread.get("id") or "?")
            facts["thread:" + tid] = ("first-comment", [code, loops.comment_key(last), last.get("body"), fix])
            # A body edit can land on an older comment while the actionable last reply stays the same.
            for comment in thread.get("comments") or []:
                if (isinstance(comment, dict) and comment is not last
                        and not loops._is_me(comment.get("author"), loops._ids(snapshot))):
                    facts["comment:" + tid + ":" + str(comment.get("id"))] = (
                        "first-comment", [loops.comment_key(comment), comment.get("body")])
    tasks = Counter(str(t.get("text") or "") for t in snapshot.get("tasks") or []
                    if isinstance(t, dict) and t.get("open"))
    for task, count in tasks.items():
        facts["task:" + task] = ("needs-work", count)
    return {digest(name): (reason, digest(value)) for name, (reason, value) in facts.items()}


def checkpoint(key):
    try:
        doc = json.loads((Path(loops.state_dir()) / "pr-poller" / "checkpoints.json").read_text())
    except FileNotFoundError:
        return {}
    if not isinstance(doc, dict) or not isinstance(doc.get("prs"), dict):
        raise ValueError("invalid poller checkpoints")
    record = doc["prs"].get(key)
    if record is None:
        return {}
    if not valid_record(record):
        raise ValueError("invalid PR checkpoint")
    return record


def record_for_entry(record, entry):
    return record if record.get("bindingRevision") == entry.get("bindingRevision") else {}


def lane_facts(snapshot, record):
    """Normalize unversioned host votes the same way for the lane and the poller."""
    pin = review_pin(snapshot, record)
    if pin is None:
        return snapshot
    stamp = dict(snapshot["myStamp"], sha=pin[1])
    return dict(snapshot, myStamp=stamp, lastReviewedSha=pin[1],
                voteHeadUnknown=not pin[1])


def visible_events(record, entry):
    lane = entry.get("lane")
    acked = set(entry.get("seenWakeEvents") or [])
    events = {event["id"]: event for event in record.get("delivered", []) if event.get("owner") == lane}
    events.update({event["id"]: event for event in record.get("pending", [])})
    return {eid: event["reason"] for eid, event in events.items()
            if event.get("reason") in REASON_NEXT and eid not in acked}


def comment_versions(snapshot):
    """Remember versions even when the lane already replied or acknowledged the thread."""
    ids = loops._ids(snapshot)
    return {
        digest([thread.get("id"), loops.comment_key(comment)]): digest(comment.get("body") or "")
        for thread in snapshot.get("threads") or [] if isinstance(thread, dict)
        for comment in thread.get("comments") or [] if isinstance(comment, dict)
        and not loops._is_me(comment.get("author"), ids)
        and not (loops.issue_level(thread) and loops.is_bot(comment))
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
        return True
    if position is None:
        record = {"id": eid, "at": mesh.now(), "from": SENDER, "to": lane, "text": text}
        mesh._append_line(mesh._inbox_path(lane), json.dumps(record))
    elif position <= max(mesh.read_cursor(lane), mesh._woken(lane)):
        return True
    hold = mesh.hold_reason(lane, entry)
    if hold:
        return "held" if "CLI move" not in hold else False
    if entry.get("status") in {"parked", "done"} or mesh.stopped(entry, lane):
        prefix, entry, _ = mesh.reopen_or_heal(SENDER, lane, entry)
        if prefix is None:
            return False
    mesh.maybe_rearm(SENDER, lane, text, entry)
    _, ok, _ = mesh.wake(SENDER, lane, text, entry)
    if ok:
        mesh._atomic_write(str(receipt), lane)
    return bool(ok)


def registry_version(entry):
    return [entry.get(key) for key in ("host", "hostName", "createdAt", "seenFingerprint", "updated")]


def valid_record(record):
    return (isinstance(record, dict) and isinstance(record.get("actions"), dict)
            and isinstance(record.get("owner"), list) and len(record["owner"]) == 2
            and isinstance(record.get("pending"), list)
            and all(isinstance(e, dict) and isinstance(e.get("id"), str)
                    and (not e.get("terminal") or all(k in e for k in ("head", "fingerprint", "registryVersion")))
                    for e in record["pending"]))


def review_pin(snapshot, record):
    stamp = snapshot.get("myStamp")
    if not stamp:
        return None
    revision = snapshot.get("myVoteRevision")
    if "myVoteRevision" not in snapshot:
        return None  # the host supplied a commit on this stamp
    evidence = digest([snapshot.get("me"), stamp.get("value"), revision])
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

    def load(self):
        try:
            doc = json.loads(self.doc_path.read_text())
        except FileNotFoundError:
            doc = {"prs": {}, "backoff": {}}
        if not isinstance(doc, dict) or not isinstance(doc.get("prs"), dict) or not isinstance(doc.get("backoff"), dict):
            raise ValueError("invalid poller checkpoints")
        self.doc = doc
        self.records = doc["prs"]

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
            pin = review_pin(snapshot, old)
            snap = lane_facts(loops.with_acks(snapshot, registry["loops"]), old)
            ev = loops.evaluate(snap, entry.get("as"))
            head = ev["headSha"]
            owner = [entry.get("lane"), ev["as"]]
            prior = old.get("actions", {})
            ready = dict(old.get("readyDelivered", {}))
            current = {} if terminal else action_inputs(snap, ev)
            seen = entry.get("seenFingerprint") == loops.fingerprint(snap)
            reopened = bool(old.get("closedAt")) and not terminal
            if reopened:
                prior, ready = {}, {}
                loops._apply_eval(entry, ev)
            if not terminal and entry.get("state") == "done":
                return  # manually disposed; only resume an observed close
            current_reasons = {reason for reason, _revision in current.values()}
            ready_state = merge_ready(snapshot["pr"])
            old_comments = old.get("comments", {})
            comments = comment_versions(snap)
            edited = (ev["as"] == "author" and any(
                old_comments.get(comment, body) != body for comment, body in comments.items()))
            if edited:
                current_reasons.add("first-comment")
            pending = []
            for event in old.get("pending", []):
                reason = event.get("reason") or ("closed" if event.get("terminal") else "needs-work")
                if terminal:
                    keep = reason == "closed"
                else:
                    keep = reason != "closed" and event.get("head", old.get("head", head)) == head
                    if reason == "ready" and ready_state is False:
                        keep = False
                    if reason in {"needs-work", "new-commit-after-approval"} and not snap.get("partialRead"):
                        keep &= reason in current_reasons
                    if reason == "checks-red" and snapshot["pr"].get("build") == "passing" and not snap.get("partialRead"):
                        keep &= "checks-red" in current_reasons
                if keep:
                    pending.append(dict(event, reason=reason, owner=owner[0], head=head, pr=key))
            delivered = [event for event in old.get("delivered", [])
                         if event["id"] not in (entry.get("seenWakeEvents") or [])
                         and event.get("head") == head and bool(event.get("terminal")) == bool(terminal)
                         and (event.get("reason") != "ready" or "ready" in current_reasons)]
            reasons = set()
            if not terminal and not seen:
                if edited:
                    reasons.add("first-comment")
                # A host change can invalidate the old intent's head without resolving its work.
                if old.get("head") and old["head"] != head:
                    reasons.update(event["reason"] for event in old.get("pending", [])
                                   if event.get("reason") in current_reasons & {"first-comment", "needs-work"})
            has_handoff = old and old.get("owner") != owner
            if terminal:
                if not old.get("closedAt") and not pending:
                    reasons.add("closed")
            else:
                for fact, (reason, revision) in current.items():
                    if reason == "ready":
                        if owner[0] not in ready.get(head, []):
                            reasons.add(reason)
                    elif (not seen or has_handoff) and (prior.get(fact) != revision or has_handoff):
                        reasons.add(reason)
            for reason in sorted(reasons - {event["reason"] for event in pending}):
                event = {"id": "pr-poll-" + uuid.uuid4().hex, "reason": reason, "pr": key,
                         "owner": owner[0], "head": head}
                if terminal:
                    event.update(terminal=terminal, registryVersion=registry_version(entry),
                                 fingerprint=loops.fingerprint(snap))
                pending.append(event)
            actions = dict(prior, **{fact: revision for fact, (_reason, revision) in current.items()})
            red_facts = set(old.get("redFacts", []))
            known_red = {fact for fact, (reason, _revision) in current.items() if reason == "checks-red"}
            if not snap.get("partialRead") and snap["pr"].get("build") == "passing":
                for fact in red_facts - known_red:
                    actions.pop(fact, None)
                red_facts = known_red
            else:
                red_facts.update(known_red)
            if terminal:
                actions = {}
            fresh = dict(old, owner=owner, actions=actions, pending=pending, delivered=delivered,
                         readyDelivered=ready, reviewPin=pin, head=head,
                         closedAt=(old.get("closedAt") or loops.now_iso()) if terminal else None,
                         terminalState=terminal, bindingRevision=entry.get("bindingRevision"),
                         redFacts=sorted(red_facts), comments=dict(old_comments, **comments),
                         readyUnknown=ready_state is None)
            with self.save_lock:
                self.records[key] = fresh
                self.save()
            if terminal and entry.get("state") != "done":
                loops._apply_eval(entry, ev)
                entry["seenFingerprint"] = loops.fingerprint(snap)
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
                loops._apply_eval(entry, loops.evaluate(terminal, entry.get("as")))
                entry["seenFingerprint"] = event["fingerprint"]

        loops.edit_registry(recover, strict=True)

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
        if entry.get("state") == "done" and not record.get("closedAt"):
            disposed = [event for event in record["pending"] if not event.get("terminal")]
            if disposed:
                self.retire(key, record, disposed, "PR already done")
        events = [event for event in record["pending"]
                  if (entry.get("state") == "done" if event.get("terminal") else
                      allow_work and entry.get("state") != "done"
                      and not (event.get("reason") == "ready" and record.get("readyUnknown")))]
        if not events:
            return 0, 0
        target = loops._roster(strict=True).get(lane)
        if not isinstance(target, dict):
            return 0, 0  # the name may return later
        ids = [event["id"] for event in events]
        bundle = {"id": ids[0] if len(ids) == 1 else "pr-poll-" + digest(ids)[:32],
                  "reasons": sorted({event.get("reason") or ("closed" if event.get("terminal") else "needs-work")
                                     for event in events})}
        delivered = signal(lane, target, bundle, key)
        if delivered == "held":
            return 0, 0
        if not delivered:
            return 0, 1
        with self.save_lock:
            record["owner"] = [lane, entry.get("as") or record["owner"][1]]
            for event in events:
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
        hosts._request_deadline.at = deadline
        for key, entry, cfg in entries:
            if time.monotonic() >= deadline:
                break
            results.put((key, None, True))
            try:
                result = source.snapshot(key, entry, cfg=cfg)
            except Exception as e:
                result = e
            results.put((key, result, False))

    def tick(self, config, fixtures):
        report = {"startedAt": loops.now_iso(), "intervalSec": self.interval, "finishedAt": None,
                  "progressAt": loops.now_iso(), "checked": 0, "terminal": 0, "limited": 0,
                  "errors": 0, "sent": 0, "waiting": 0}
        try:
            previous = json.loads((self.directory / "heartbeat.json").read_text())
            report["lastFinished"] = previous if previous.get("finishedAt") else previous.get("lastFinished")
            if report["lastFinished"]:
                report["lastFinished"].pop("lastFinished", None)
        except (OSError, ValueError, AttributeError):
            pass
        self.heartbeat(report)

        def failed(key, error):
            print("PR poller: %s failed (%s)" % (key, type(error).__name__), file=sys.stderr)
            report["errors"] += 1

        def flush(key, allow_work=False):
            try:
                sent, waiting = self.flush(cfg, key, allow_work)
                report["sent"] += sent
                report["waiting"] += waiting
            except Exception as e:
                failed(key, e)

        def observation(key, result):
            entry = tracked[key]
            try:
                if isinstance(result, Exception):
                    raise result
                if result is None and fixtures is None:
                    report["limited"] += 1
                    return
                snap = observed_snapshot(result, key, entry.get("host") or "github")
                self.observe(key, snap, entry)
                report["checked"] += 1
                if snap.get("partialRead"):
                    report["partial"] = report.get("partial", 0) + 1
                report["terminal"] += snap["pr"]["state"].lower() in TERMINAL
            except Exception as e:
                failed(key, e)
                return
            flush(key, allow_work=True)

        try:
            if self.doc is None:
                self.load()
            cfg = loops.sweep_config(config)
            if not isinstance(cfg, dict):
                raise ValueError("missing prSweep configuration")
            self.recover_terminal(cfg)
            registry = loops.load_registry(strict=True)["loops"]
            for key in self.records:
                flush(key)
            tracked = {}
            for key, entry in registry.items():
                if not isinstance(entry, dict):
                    failed(key, ValueError("invalid registry entry"))
                elif entry.get("lane") and repos.is_allowed(cfg, key):
                    record = self.records.get(key)
                    closed = hosts._parse(record.get("closedAt")) if isinstance(record, dict) else None
                    attempt = self.doc.get("attempted", {}).get(key) or {}
                    tried = hosts._parse(attempt.get("at"))
                    now = datetime.datetime.now(datetime.timezone.utc)
                    if entry.get("state") != "done" or (closed and now - closed < REOPEN_WINDOW
                                                        and record.get("terminalState") != "merged"
                                                        and (not tried or now - tried >= REOPEN_INTERVAL)):
                        tracked[key] = entry
            if fixtures is not None:
                for key in tracked:
                    if key in fixtures or tracked[key].get("state") != "done":
                        observation(key, fixtures.get(key))
            else:
                source = hosts.TrackedSnapshots(cfg, loops.state_dir(), self.doc["backoff"], self.save,
                                               lock=self.save_lock)
                self.poll_hosts(source, tracked, observation, failed, report)
        except Exception as e:
            failed("pass", e)
        report["finishedAt"] = loops.now_iso()
        self.heartbeat(report)
        print(json.dumps(report, sort_keys=True), flush=True)
        return 1 if report["errors"] else 0

    def poll_hosts(self, source, tracked, observation, failed, report):
        groups, outstanding = {}, set()
        attempted = self.doc.setdefault("attempted", {})
        for key in sorted(tracked, key=lambda key: (attempted.get(key) or {}).get("order", 0)):
            entry = tracked[key]
            try:
                cfg = source.config_for(key, entry)
                groups.setdefault(json.dumps(cfg, sort_keys=True), []).append((key, entry, cfg))
            except Exception as e:
                failed(key, e)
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
                        failed(key, TimeoutError("previous host read has not finished"))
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
                    with self.save_lock:
                        self.doc["attemptOrder"] = self.doc.get("attemptOrder", 0) + 1
                        attempted[key] = {"at": loops.now_iso(), "order": self.doc["attemptOrder"]}
                        self.save()
                else:
                    outstanding.remove(key)
                    observation(key, snapshot)
            except queue.Empty:
                if not self.workers and not groups:
                    break
            report["progressAt"] = loops.now_iso()
            self.heartbeat(report)
        outstanding.update(key for group in groups.values() for key, _entry, _cfg in group)
        for key in sorted(outstanding):
            failed(key, TimeoutError("host poll deadline"))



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
                     or any(last.get(field) for field in ("errors", "waiting", "limited", "partial")))
        if not finished:
            with (directory / "poll.lock").open("a") as lock:
                try:
                    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    unhealthy = True
                except BlockingIOError:
                    pass
        state = "stale" if stale else ("degraded" if unhealthy else "ok")
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        data, state = {}, "missing"
    if args.json:
        print(json.dumps(dict(data, status=state), sort_keys=True))
    else:
        print("PR poller: " + state)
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

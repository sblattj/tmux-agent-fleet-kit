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


def action_inputs(snapshot, evaluation, ready_heads):
    """Track additions and changes to work the loop evaluator assigned to us."""
    pr = snapshot["pr"]
    role = evaluation["as"]
    head = pr.get("headSha") or ""
    facts = {}
    codes = {r["code"] for r in evaluation["reasons"]}
    if codes & {"no-stamp", "new-commits", "stale-stamp"}:
        facts["review"] = [head, snapshot.get("myStamp"), snapshot.get("lastReviewedSha")]
    if "needs-work" in codes:
        facts["needs-work"] = pr.get("reviewRevision") or True
    checks = loops.check_list(pr)
    required = [c for c in checks if c["required"] is not False]
    green = all(c["state"] == "passing" for c in required) if required else pr.get("build") == "passing"
    approval = pr.get("reviewDecision") or pr.get("reviewState")
    if (role == "author" and head and head not in ready_heads and not pr.get("draft")
            and not pr.get("mergeBlocked") and green and approval == "approved"):
        facts["ready"] = head
        ready_heads.append(head)
    if role == "author":
        # A required check can fail while GitHub's rollup still waits for other checks.
        build = dict(pr, build="failing") if any(c["state"] == "failing" for c in checks) else pr
        red, _ = loops.build_verdict(build, snapshot.get("ackedChecks"))
        for name, _ in red:
            facts["check:" + name] = head
    for thread in snapshot.get("threads") or []:
        if not isinstance(thread, dict):
            continue
        status = loops._thread_status(thread, loops._ids(snapshot), role, snapshot.get("acked"))
        if status and status[0] in {"reply-to-us", "thread-theirs"}:
            code, last, fix = status
            facts["thread:" + str(thread.get("id") or "?")] = [
                code, loops.comment_key(last), last.get("body"), fix,
            ]
    tasks = Counter(str(t.get("text") or "") for t in snapshot.get("tasks") or []
                    if isinstance(t, dict) and t.get("open"))
    for task, count in tasks.items():
        for number in range(count):
            facts["task:%d:%s" % (number, task)] = True
    # The checkpoint needs comparison keys and hashes, not PR content.
    return {digest(name): digest(value) for name, value in facts.items()}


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
    text = "PR-LOOP WAKE %s [%s]: %s" % (key, eid, (
        "PR is %s. Close this PR item." % event["terminal"] if event.get("terminal")
        else "Actionable PR state changed. Refresh the snapshot and run one loop pass."))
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
    evidence = digest([stamp.get("value"), revision])
    prior = record.get("reviewPin")
    return prior if isinstance(prior, list) and len(prior) == 2 and prior[0] == evidence else [
        evidence, stamp.get("sha")]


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
            if not isinstance(entry, dict) or not entry.get("lane") or entry.get("state") == "done":
                return
            if any(entry.get(field) != tracked.get(field) for field in ("host", "hostName", "url")):
                return
            state = snapshot["pr"]["state"].lower()
            terminal = state if state in TERMINAL else None
            old = self.records.get(key)
            if old is not None and not valid_record(old):
                raise ValueError("invalid PR checkpoint")
            old = old or {}
            pin = review_pin(snapshot, old)
            snap = loops.with_acks(snapshot, registry["loops"])
            if pin:
                snap = dict(snap, myStamp=dict(snap["myStamp"], sha=pin[1]), lastReviewedSha=pin[1])
            ev = loops.evaluate(snap, entry.get("as"))
            ready_heads = list(old.get("readyHeads", []))
            current = {} if terminal else action_inputs(snap, ev, ready_heads)
            owner = [entry.get("lane"), ev["as"]]
            prior = (old or {}).get("actions", {})
            pending = list((old or {}).get("pending", []))
            novel = any(prior.get(k) != v for k, v in current.items())
            if old and old.get("owner") != owner and current and not pending:
                novel = True  # a new owner needs the existing work, unless an intent already covers it
            seen = entry.get("seenFingerprint") == loops.fingerprint(snapshot)
            review_key = digest("needs-work")
            new_review = review_key in current and review_key in prior and current[review_key] != prior[review_key]
            if seen and not new_review and (not old or old.get("owner") == owner):
                novel = False
                pending = [e for e in pending if e.get("terminal")]
            if terminal:
                # A pass interrupted between the intent write and the registry update reuses that intent.
                pending = [e for e in pending if e.get("terminal") == terminal]
            else:
                pending = [e for e in pending if not e.get("terminal")] if current else []
            if (terminal and not pending) or (not terminal and novel):
                event = {"id": "pr-poll-" + uuid.uuid4().hex, "terminal": terminal}
                if terminal:
                    event.update(registryVersion=registry_version(entry), head=ev["headSha"],
                                 fingerprint=loops.fingerprint(snapshot))
                pending.append(event)
            fresh = {"owner": owner, "actions": current, "pending": pending,
                     "readyHeads": ready_heads, "reviewPin": pin}
            if old != fresh:
                with self.save_lock:
                    self.records[key] = fresh
                    self.save()
            if terminal:
                loops._apply_eval(entry, ev)
                entry["seenFingerprint"] = loops.fingerprint(snapshot)
            else:
                for field in ("hostName", "url"):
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
                if registry_version(entry) != event["registryVersion"]:
                    continue
                terminal = {"pr": {"key": key, "host": entry.get("host"), "state": event["terminal"],
                                   "headSha": event["head"]}}
                loops._apply_eval(entry, loops.evaluate(terminal, entry.get("as")))
                entry["seenFingerprint"] = event["fingerprint"]

        loops.edit_registry(recover, strict=True)

    def flush(self, cfg, key, allow_work):
        sent = waiting = 0
        record = self.records.get(key)
        if record is None and key not in self.records:
            return 0, 0
        if not valid_record(record):
            raise ValueError("invalid PR checkpoint")
        for event in list(record["pending"]):
            entry = loops.load_registry(strict=True)["loops"].get(key)
            terminal = event.get("terminal")
            lane = entry.get("lane") if isinstance(entry, dict) else None
            target = loops._roster().get(lane)
            reason = None
            if not lane or not repos.is_allowed(cfg, key):
                reason = "PR no longer tracked"
            elif not isinstance(target, dict):
                reason = "owner gone from roster"
            elif entry.get("state") == "done" and not terminal:
                reason = "PR already done"
            elif terminal and entry.get("state") != "done" and registry_version(entry) != event["registryVersion"]:
                reason = "PR changed after terminal observation"
            if reason:
                print("PR poller: retired event for %s (%s)" % (key, reason), file=sys.stderr)
                self.retire(record, event)
                continue
            if (not terminal and not allow_work) or (terminal and entry.get("state") != "done"):
                continue
            delivered = signal(lane, target, event, key)
            if delivered == "held":
                break
            if not delivered:
                waiting += 1
                break
            self.retire(record, event, [lane, entry.get("as") or record["owner"][1]])
            sent += delivered is True
        return sent, waiting

    def retire(self, record, event, owner=None):
        with self.save_lock:
            if owner:
                record["owner"] = owner
            record["pending"].remove(event)
            self.save()
        (self.directory / "receipt" / event["id"]).unlink(missing_ok=True)

    def heartbeat(self, data):
        mesh._atomic_write(str(self.directory / "heartbeat.json"), json.dumps(data, sort_keys=True) + "\n")

    def reads(self, source, entries, results, deadline):
        hosts._request_deadline.at = deadline
        for key, entry, cfg in entries:
            if time.monotonic() >= deadline:
                break
            try:
                result = source.snapshot(key, entry, cfg=cfg)
            except Exception as e:
                result = e
            results.put((key, result))

    def tick(self, config, fixtures):
        report = {"startedAt": loops.now_iso(), "intervalSec": self.interval, "finishedAt": None,
                  "progressAt": loops.now_iso(), "checked": 0, "terminal": 0, "limited": 0,
                  "errors": 0, "sent": 0, "waiting": 0}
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
                elif entry.get("lane") and entry.get("state") != "done" and repos.is_allowed(cfg, key):
                    tracked[key] = entry
            if fixtures is not None:
                for key in tracked:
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
        for key, entry in tracked.items():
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
                key, snapshot = results.get(timeout=min(1, remaining))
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
        state = "stale" if age > max_age else (
            "degraded" if not finished or data.get("errors") or data.get("waiting") or data.get("limited") else "ok")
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

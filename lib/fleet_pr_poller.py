"""Periodic PR checks over the existing loop registry, with a durable mailbox outbox."""

import argparse
from collections import Counter
import datetime
import fcntl
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import time
import uuid

import fleet_mesh as mesh
import fleet_pr_hosts as hosts
import fleet_pr_loop as loops
import fleet_pr_repos as repos


INTERVAL = 180
SENDER = "pr-poller"
TERMINAL = {"closed", "declined", "merged"}


def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True).encode()).hexdigest()


def action_inputs(snapshot, evaluation):
    """Track additions and changes to work the loop evaluator assigned to us."""
    if evaluation["state"] != loops.WAITING:
        return {}
    pr = snapshot["pr"]
    role = evaluation["as"]
    head = pr.get("headSha") or ""
    facts = {}
    codes = {r["code"] for r in evaluation["reasons"]}
    if codes & {"no-stamp", "new-commits", "stale-stamp"}:
        facts["review"] = [head, snapshot.get("myStamp"), snapshot.get("lastReviewedSha")]
    if "needs-work" in codes:
        facts["needs-work"] = [head, pr.get("reviewRevision")]
    if "build-failing" in codes:
        red, _ = loops.build_verdict(pr, snapshot.get("ackedChecks"))
        for name, _ in red:
            facts["check:" + name] = head
    for thread in snapshot.get("threads") or []:
        if not isinstance(thread, dict):
            continue
        status = loops._thread_status(thread, loops._ids(snapshot), role, snapshot.get("acked"))
        if status and status[0] in {"reply-to-us", "thread-theirs"}:
            code, last, fix = status
            facts["thread:" + str(thread.get("id") or "?")] = [
                head, code, loops.comment_key(last), last.get("body"), fix,
            ]
    tasks = Counter(str(t.get("text") or "") for t in snapshot.get("tasks") or []
                    if isinstance(t, dict) and t.get("open"))
    for task, count in tasks.items():
        for number in range(count):
            facts["task:%d:%s" % (number, task)] = head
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
    if mesh.hold_reason(lane, entry):
        return False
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


class Poller:
    def __init__(self, directory, interval):
        self.directory = directory
        self.interval = interval
        self.doc_path = directory / "checkpoints.json"
        try:
            self.doc = json.loads(self.doc_path.read_text())
        except FileNotFoundError:
            self.doc = {"prs": {}, "backoff": {}}
        if not isinstance(self.doc.get("prs"), dict) or not isinstance(self.doc.get("backoff"), dict):
            raise ValueError("invalid poller checkpoints")
        self.records = self.doc["prs"]

    def save(self):
        mesh._atomic_write(str(self.doc_path), json.dumps(self.doc, sort_keys=True) + "\n")

    def observe(self, key, snapshot, tracked):
        def record(registry):
            entry = registry["loops"].get(key)
            if not isinstance(entry, dict) or not entry.get("lane") or entry.get("state") == "done":
                return
            if any(entry.get(field) != tracked.get(field) for field in ("host", "hostName")):
                return
            state = snapshot["pr"]["state"].lower()
            terminal = state if state in TERMINAL else None
            snap = loops.with_acks(snapshot, registry["loops"])
            ev = loops.evaluate(snap, entry.get("as"))
            current = action_inputs(snap, ev)
            old = self.records.get(key)
            owner = [entry.get("lane"), ev["as"]]
            prior = (old or {}).get("actions", {})
            pending = list((old or {}).get("pending", []))
            novel = any(prior.get(k) != v for k, v in current.items())
            if old and old.get("owner") != owner and current and not pending:
                novel = True  # a new owner needs the existing work, unless an intent already covers it
            if old is None and entry.get("seenFingerprint") == loops.fingerprint(snapshot):
                novel = False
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
            fresh = {"owner": owner, "actions": current, "pending": pending}
            if old != fresh:
                self.records[key] = fresh
                self.save()
            if terminal:
                loops._apply_eval(entry, ev)
                entry["seenFingerprint"] = loops.fingerprint(snapshot)

        loops.edit_registry(record)

    def recover_terminal(self, cfg):
        """Finish a confirmed close if the last process died before committing it to the registry."""
        todo = [(key, event) for key, record in self.records.items() for event in record["pending"]
                if event.get("terminal") and repos.is_allowed(cfg, key)]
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

        loops.edit_registry(recover)

    def flush(self, cfg):
        sent = waiting = 0
        for key, record in list(self.records.items()):
            for event in list(record["pending"]):
                # Resolve ownership again after the host reads, including after a restart.
                entry = loops.load_registry()["loops"].get(key) or {}
                terminal = event.get("terminal")
                if entry.get("state") == "done" and not terminal:
                    self.retire(record, event)
                    continue
                lane = entry.get("lane")
                target = loops._roster().get(lane)
                if not lane or not isinstance(target, dict) or not repos.is_allowed(cfg, key):
                    waiting += 1
                    break
                if terminal and entry.get("state") != "done":
                    waiting += 1
                    break
                if not signal(lane, target, event, key):
                    waiting += 1
                    break
                self.retire(record, event)
                sent += 1
        return sent, waiting

    def retire(self, record, event):
        record["pending"].remove(event)
        self.save()
        (self.directory / "receipt" / event["id"]).unlink(missing_ok=True)

    def heartbeat(self, data):
        mesh._atomic_write(str(self.directory / "heartbeat.json"), json.dumps(data, sort_keys=True) + "\n")

    def tick(self, config, fixtures):
        report = {"startedAt": loops.now_iso(), "intervalSec": self.interval, "finishedAt": None,
                  "checked": 0, "terminal": 0, "limited": 0, "errors": 0, "sent": 0, "waiting": 0}
        self.heartbeat(report)
        try:
            cfg = loops.sweep_config(config)
            if not isinstance(cfg, dict):
                raise ValueError("missing prSweep configuration")
            self.recover_terminal(cfg)
            source = hosts.TrackedSnapshots(cfg, loops.state_dir(), self.doc["backoff"], self.save)
            for key, entry in loops.load_registry()["loops"].items():
                if (not isinstance(entry, dict) or not entry.get("lane") or entry.get("state") == "done"
                        or not repos.is_allowed(cfg, key)):
                    continue
                try:
                    snap = source.snapshot(key, entry) if fixtures is None else fixtures.get(key)
                    if snap is None:
                        report["limited" if fixtures is None else "errors"] += 1
                        continue
                    snap = observed_snapshot(snap, key, entry.get("host") or "github")
                except (hosts.HostError, OSError, ValueError, RuntimeError, TypeError, AttributeError,
                        subprocess.SubprocessError) as e:
                    print("PR poller: %s snapshot failed (%s)" % (key, type(e).__name__), file=sys.stderr)
                    report["errors"] += 1
                    continue
                self.observe(key, snap, entry)
                report["checked"] += 1
                report["terminal"] += snap["pr"]["state"].lower() in TERMINAL
            report["sent"], report["waiting"] = self.flush(cfg)
        except (OSError, ValueError) as e:
            print("PR poller: pass failed (%s)" % type(e).__name__, file=sys.stderr)
            report["errors"] += 1
        report["finishedAt"] = loops.now_iso()
        self.heartbeat(report)
        print(json.dumps(report, sort_keys=True), flush=True)
        return 1 if report["errors"] else 0


def status(directory, args):
    try:
        data = json.loads((directory / "heartbeat.json").read_text())
        at = hosts._parse(data["finishedAt"] or data["startedAt"])
        if not at:
            raise ValueError("invalid timestamp")
        age = (datetime.datetime.now(datetime.timezone.utc) - at).total_seconds()
        max_age = args.max_age if args.max_age is not None else data["intervalSec"] * 3
        state = "stale" if age > max_age else (
            "degraded" if data.get("errors") or data.get("waiting") else "ok")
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

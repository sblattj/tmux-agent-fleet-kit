"""Version 1 live transcript snapshots shared by whosaid and the encrypted relay."""

import datetime as dt
import fcntl
import hashlib
import json
import math
import os
from pathlib import Path
import re
import shutil
import tempfile
import time
import uuid
from contextlib import contextmanager

import fleet_mesh as mesh
import fleet_relay as relay
import fleet_relay_file as relay_file

SENDER = "live-intake"
TARGET = "INBOX"
RELAY_TARGET = relay_file.LIVE_INTAKE
RELAY_FILE = relay_file.LIVE_TRANSCRIPT
FOLLOW = "fleet watch live-nudge follow"
STALE_SECONDS = 900  # whosaid live.STALE_SECONDS
FORWARD_MAX_WAIT = 3600
RELAY_STALE_SECONDS = 6 * 3600
STATE_MAX_BYTES = 1 << 20
# issue #605: a Claude Monitor stops after 30 minutes at most, so a follower stops by itself before that and names the
# command that resumes it; INBOX re-arms on its Monitor's end, with no wake needed. <= 0: no bound.
FOLLOW_MAX_SECONDS = 1500
MONITOR_TIMEOUT_MS = 1800000
# issue #605: a stream that has printed nothing this long while the stored call ran past its last printed seq stalled
STALL_SECONDS = 180
CONTENT_ERRORS = (ValueError, TypeError, KeyError, OverflowError, RecursionError)
UTC = dt.timezone.utc
STAMP = re.compile(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(?:\.\d{1,6})?Z\Z")


def _env_secs(name, default):
    try:
        value = float(os.environ.get(name) or default)
    except ValueError:
        return float(default)
    return value if math.isfinite(value) else float(default)


def follow_max_secs():
    return _env_secs("FLEET_LIVE_FOLLOW_MAX_SECS", FOLLOW_MAX_SECONDS)


def stall_secs():
    return _env_secs("FLEET_LIVE_STALL_SECS", STALL_SECONDS)


def follow_command(call_id, after):
    command = "%s %s" % (FOLLOW, call_id)
    return command if after < 0 else "%s --after %d" % (command, after)


def as_uuid(value):
    try:
        parsed = uuid.UUID(value)
    except (ValueError, AttributeError, TypeError):
        raise ValueError("invalid call id") from None
    if str(parsed) != value:
        raise ValueError("invalid call id")
    return parsed


def stamp(value):
    if type(value) not in (int, float):
        raise ValueError("invalid whosaid time")
    try:
        return dt.datetime.fromtimestamp(value, UTC).isoformat(timespec="microseconds").replace("+00:00", "Z")
    except (OverflowError, OSError, ValueError):
        raise ValueError("invalid whosaid time") from None


def row(call_id, seq, event, at, **fields):
    return dict(version=1, call_id=call_id, seq=seq, event=event, time=stamp(at), **fields)


def encode(rows):
    return "".join(json.dumps(record, ensure_ascii=True) + "\n" for record in rows)


def decode(lines):
    try:
        rows = [json.loads(line) for line in lines]
    except (ValueError, RecursionError):
        raise ValueError("invalid transcript JSONL") from None
    if not rows or any(not isinstance(record, dict) for record in rows):
        raise ValueError("invalid transcript snapshot")
    return rows


def limited_read(path):
    if path.stat().st_size > relay_file.LIVE_MAX_BYTES:
        raise ValueError("transcript exceeds the 16 MiB limit")
    with path.open("rb") as stream:
        data = stream.read(relay_file.LIVE_MAX_BYTES + 1)
    if len(data) > relay_file.LIVE_MAX_BYTES:
        raise ValueError("transcript exceeds the 16 MiB limit")
    return data


def decode_bytes(data):
    return decode(data.decode("utf-8").removesuffix("\n").split("\n"))


def read_snapshot(path):
    return decode_bytes(limited_read(path))


def timestamp(record):
    when = record["time"]
    seconds, dot, fraction = when[:-1].partition(".")
    if dot:
        # Python 3.9 accepts six fractional digits, while RFC 3339 allows fewer.
        seconds += "." + fraction.ljust(6, "0")
    return dt.datetime.fromisoformat(seconds + "+00:00").timestamp()


def validate(rows):
    call_id = str(as_uuid(rows[0].get("call_id")))
    ended = False
    active_lines = set()
    for seq, r in enumerate(rows):
        event = r.get("event")
        base = {"version", "call_id", "seq", "event", "time"}
        when = r.get("time")
        if (type(r.get("version")) is not int or r["version"] != 1 or r.get("call_id") != call_id
                or type(r.get("seq")) is not int or r["seq"] != seq
                or not isinstance(when, str) or not STAMP.fullmatch(when)):
            raise ValueError("invalid version, identity, sequence or timestamp at row %d" % seq)
        try:
            timestamp(r)
        except ValueError:
            raise ValueError("invalid transcript timestamp at row %d" % seq) from None
        if seq == 0 and event == "start" and r.keys() == base:
            continue
        if seq and not ended and event == "end" and (r.keys() == base or
                (r.keys() == base | {"reason"} and r["reason"] == "lost")):
            ended = True
            continue
        if ended and event == "resume" and r.keys() == base:
            ended = False
            continue
        if seq and not ended and event == "withdraw" and r.keys() == base | {"revises"}:
            ref = r["revises"]
            if type(ref) is int and ref in active_lines:
                active_lines.remove(ref)
                continue
        if seq and not ended and event in ("line", "revision"):
            keys = base | {"speaker", "text"}
            if event == "revision":
                keys.add("revises")
                ref = r.get("revises")
                if type(ref) is not int or ref not in active_lines:
                    raise ValueError("revision must reference an active line")
            if r.keys() == keys and all(isinstance(r[k], str) and r[k].strip() for k in ("speaker", "text")):
                if event == "line":
                    active_lines.add(seq)
                continue
        raise ValueError("invalid transcript event at row %d" % seq)
    return call_id


def whosaid_rows(raw, call_id, previous, mtime):
    meta = raw[0].get("meta")
    if not isinstance(meta, dict) or type(meta.get("ended")) is not bool:
        raise ValueError("missing whosaid lifecycle metadata")
    started = meta.get("started")
    prior, prior_mtime = previous(call_id)
    entries = raw[1:]
    if all("n" not in entry for entry in entries):
        # Older snapshots are in file order. Current whosaid sorts by time for
        # presentation, so its stable production order comes from n below.
        entries = [dict(entry, n=i) for i, entry in enumerate(entries)]
    if any(type(entry.get("n")) is not int for entry in entries):
        raise ValueError("invalid whosaid source sequence")
    withdrawn = {r["revises"] for r in prior if r["event"] == "withdraw"}
    base = [r for r in prior if r["event"] == "line" and r["seq"] not in withdrawn]
    revisions = {r["revises"]: r for r in prior if r["event"] == "revision"}
    rows = list(prior) or [row(call_id, 0, "start", started)]
    changes = []
    for i, entry in enumerate(sorted(entries, key=lambda entry: entry["n"])):
        offset, body = entry.get("t"), entry.get("text")
        if (entry["n"] != i or type(offset) not in (float, int)
                or not isinstance(body, str) or not body.strip()):
            raise ValueError("invalid whosaid turn at source sequence %d" % i)
        speaker = "me" if entry.get("who") == "me" else (entry.get("name") or entry.get("who") or "unknown")
        at = started + offset
        if i >= len(base):
            changes.append(("line", at, {"speaker": speaker, "text": body}))
        else:
            original = base[i]
            current = revisions.get(original["seq"], original)
            # Name backfills alone do not change a published speaker label.
            if (current["text"], current["time"]) != (body, stamp(at)):
                changes.append(("revision", at, {"speaker": current["speaker"], "text": body,
                                                 "revises": original["seq"]}))
    explicit_end = meta["ended"]
    stale = meta.get("stale") is True
    # A restarted follower can rebuild a short prefix before its later turns arrive.
    if explicit_end and not stale:
        for original in base[len(entries):]:
            changes.append(("withdraw", mtime, {"revises": original["seq"]}))
    if mtime < prior_mtime:
        return rows
    ended = rows[-1]["event"] == "end"
    recovered = (ended and rows[-1].get("reason") == "lost" and not meta["ended"]
                 and mtime > prior_mtime)
    finalized = explicit_end and not stale and rows[-1].get("reason") == "lost"
    if ended and (changes or recovered or finalized):
        rows.append(row(call_id, len(rows), "resume", mtime))
    for event, at, fields in changes:
        rows.append(row(call_id, len(rows), event, at, **fields))
    if explicit_end and rows[-1]["event"] != "end":
        reason = {"reason": "lost"} if stale else {}
        rows.append(row(call_id, len(rows), "end", meta.get("updated"), **reason))

    return rows


class ForwardStopped(ValueError):
    pass


class RouteHeld(Exception):
    """The fleet that gets a new local call is not settled yet."""


class Intake:
    def __init__(self, target_live, renudge=600, retention_days=14, route=None):
        # route(path, header) names the fleet that gets a new local call, None for this one, or raises RouteHeld.
        self.route = route
        self.root = Path(mesh.state_dir()) / "live-intake"
        self.target_live = target_live
        self.renudge = renudge
        self.retention = retention_days * 86400

    @contextmanager
    def locked(self, limit=None):
        """With a limit in seconds, TimeoutError instead of waiting longer than that."""
        self.root.mkdir(parents=True, mode=0o700, exist_ok=True)
        with (self.root / "lock").open("a") as lock:
            end = None if limit is None else time.monotonic() + limit
            while True:
                try:
                    fcntl.flock(lock.fileno(), fcntl.LOCK_EX | (0 if end is None else fcntl.LOCK_NB))
                    break
                except BlockingIOError:
                    if time.monotonic() >= end:
                        raise TimeoutError("live intake is busy")
                    time.sleep(0.05)
            yield

    def _json(self, path, default):
        try:
            with path.open("rb") as stream:
                data = stream.read(STATE_MAX_BYTES + 1)
            if len(data) > STATE_MAX_BYTES:
                raise ValueError("intake state exceeds its size limit")
            return json.loads(data)
        except FileNotFoundError:
            return default

    def _write(self, path, contents):
        path.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
        # mkstemp makes transcripts private before their first byte is written.
        fd, temp = tempfile.mkstemp(dir=str(path.parent))
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as out:
                out.write(contents)
                out.flush()
                os.fsync(out.fileno())
            os.replace(temp, path)
        finally:
            if os.path.exists(temp):
                os.unlink(temp)

    def _meta_path(self, call_id):
        return self.root / "meta" / (call_id + ".json")

    def _call_path(self, call_id):
        return self.root / "calls" / (call_id + ".jsonl")

    def _heartbeat(self, call_id):
        return self.root / "heartbeats" / call_id

    def _progress_path(self, call_id):
        return self.root / "progress" / call_id

    def _progress(self, call_id):
        """(the last seq a follower printed, when) or (-1, 0) before any follower printed (issue #605)."""
        try:
            value = self._json(self._progress_path(call_id), None)
        except CONTENT_ERRORS:
            value = None
        if (isinstance(value, dict) and type(value.get("seq")) is int and type(value.get("at")) in (int, float)
                and math.isfinite(value["at"])):
            return value["seq"], float(value["at"])
        return -1, 0.0

    def _meta(self, call_id):
        value = self._json(self._meta_path(call_id), {})
        if not isinstance(value, dict) or (value and not {"origin", "destination"} <= value.keys()):
            raise ValueError("invalid call metadata")
        return value

    def _save(self, call_id, meta):
        self._write(self._meta_path(call_id), json.dumps(meta) + "\n")

    def _rows(self, call_id):
        try:
            return read_snapshot(self._call_path(call_id))
        except FileNotFoundError:
            return []

    def _namespace(self):
        path = self.root / "namespace"
        try:
            with path.open("rb") as stream:
                return as_uuid(stream.read(38).decode("ascii").strip())
        except FileNotFoundError:
            pass
        except (ValueError, UnicodeError):
            os.replace(path, path.with_name("namespace-damaged-" + uuid.uuid4().hex))
            mesh.log("live-intake: damaged namespace set aside; saved source identities retained")
        seed = uuid.uuid4()
        self._write(path, str(seed) + "\n")
        return seed

    def _source_alias(self, path, raw, mtime):
        """Match a renamed source or a copy of a known transcript in the same directory."""
        started = stamp(raw[0]["meta"]["started"])
        match = None
        for state in (self.root / "meta").glob("*.json"):
            try:
                old_path = self._meta(state.stem).get("source_path")
                if not isinstance(old_path, str) or Path(old_path).parent != path.parent:
                    continue
                rows = self._rows(state.stem)
                if not rows or rows[0]["time"] != started:
                    continue
                proposed = whosaid_rows(raw, state.stem, lambda _: (rows, 0), mtime)
                # Skip the lifecycle rows. A copy with the same turns must not
                # reopen the original call or change its end.
                changes = [r["event"] for r in proposed[len(rows):]
                           if r["event"] not in ("start", "end", "resume")]
                if not any(r["event"] == "line" for r in rows):
                    continue
                if not changes:
                    return state.stem, Path(old_path).exists()
                if (not Path(old_path).exists() and len(raw) > 1
                        and len(changes) < len(raw) - 1 and set(changes) == {"line"}):
                    match = (state.stem, False) if match is None else (None, False)
            except CONTENT_ERRORS:
                continue
        return match or (None, False)

    def _source_id(self, path, started, identity, index):
        known = self._json(index, None)
        if known is not None:
            return str(as_uuid(known))
        namespace = self._namespace()
        call_id = str(uuid.uuid5(namespace, identity))
        legacy = str(uuid.uuid5(namespace, path.name + ":" + stamp(started)))
        if self._meta_path(legacy).exists():
            old = self._meta(legacy)
            if old.get("source_key", index.name) == index.name:
                old["source_key"] = index.name
                self._save(legacy, old)
                call_id = legacy
        self._write(index, json.dumps(call_id) + "\n")
        return call_id

    def _store(self, rows, origin, destination=None):
        call_id = validate(rows)
        meta = self._meta(call_id)
        identity = {"origin": origin, "destination": destination}
        if meta and any(meta[k] != value for k, value in identity.items()):
            raise ValueError("call identity or route conflicts with stored stream")
        previous = self._rows(call_id)
        prefix = min(len(rows), len(previous))
        if previous[:prefix] != rows[:prefix]:
            raise ValueError("transcript conflicts with stored stream")
        if not meta:
            self._save(call_id, identity)
        if len(rows) > len(previous):
            content = encode(rows)
            if len(content) > relay_file.LIVE_MAX_BYTES:
                raise ValueError("canonical transcript exceeds the 16 MiB limit")
            path = self._call_path(call_id)
            self._write(path, content)
            stored_at = time.time()
            os.utime(path, (stored_at, stored_at))
        if len(rows) >= len(previous) and meta.get("stored_seq") != rows[-1]["seq"]:
            # Retry the metadata checkpoint if the snapshot write succeeded on an earlier scan.
            stored = self._call_path(call_id).stat().st_mtime
            meta = self._meta(call_id)
            meta.update(stored_at=min(stored, time.time()), stored_seq=rows[-1]["seq"])
            self._save(call_id, meta)
        return call_id

    def _local(self, path, destination=None, retain_route=False):
        if destination is not None:
            if not relay.is_ref(destination):  # FLEET, or FLEET:LABEL for a peer on a further relay (#888)
                raise ValueError("invalid destination fleet")
            fleet, label = relay.split_ref(destination)
            if label and label not in relay.relays():
                raise ValueError("unknown destination fleet")
            with relay.on_relay(label):
                if fleet not in relay.load_config()["peers"]:
                    raise ValueError("unknown destination fleet")
        st = path.stat()
        now = time.time()
        raw_mtime = st.st_mtime
        file_version = [st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns]
        mtime = min(raw_mtime, now)
        raw = read_snapshot(path)
        header = raw[0].get("meta")
        if not isinstance(header, dict):
            raise ValueError("missing whosaid lifecycle metadata")
        source = path
        path = path.resolve()
        identity = str(path) + ":" + stamp(header.get("started"))
        index = self.root / "source-ids" / hashlib.sha256(os.fsencode(identity)).hexdigest()
        if retain_route and not index.exists():
            alias, duplicate = self._source_alias(path, raw, mtime)
            if alias:
                if duplicate:
                    return alias
                self._write(index, json.dumps(alias) + "\n")
        call_id = self._source_id(path, header["started"], identity, index)

        def previous(call_id):
            return self._rows(call_id), min(self._meta(call_id).get("source_mtime", 0), now)

        meta = self._meta(call_id)
        changed = meta.get("source_version") != file_version
        if (not changed and meta.get("source_path") == str(path) and self._call_path(call_id).exists()
                and (retain_route or meta.get("destination") == destination)):
            return call_id
        # Honor older ordinary snapshots, but a regenerated future-dated file
        # advances from our local observation rather than its foreign clock.
        if raw_mtime > now or meta.get("source_mtime", 0) > now:
            mtime = now
        rows = whosaid_rows(raw, call_id, previous, mtime)
        if retain_route and meta:
            destination = meta["destination"]
        elif retain_route and self.route:
            try:
                destination = self.route(source, header)
            except RouteHeld:
                index.unlink(missing_ok=True)  # still unknown, so a copy of this file is compared again later
                raise
        call_id = self._store(rows, "whosaid", destination)
        if mtime >= min(meta.get("source_mtime", 0), now):
            meta = self._meta(call_id)
            meta.update(source_mtime=mtime, source_observed_at=now, source_version=file_version)
            old_key = meta.get("source_key")
            meta.update(source_key=index.name, source_path=str(path))
            self._save(call_id, meta)
            if isinstance(old_key, str) and old_key != index.name and relay_file.SHA.fullmatch(old_key):
                (index.parent / old_key).unlink(missing_ok=True)
        return call_id

    def settled(self, path):
        """Where a local call goes: "here", "away", "rejected" for one intake can't read, None while unsettled."""
        path = Path(path)
        try:
            started = read_snapshot(path)[0]["meta"]["started"]
            identity = str(path.resolve()) + ":" + stamp(started)
            index = self.root / "source-ids" / hashlib.sha256(os.fsencode(identity)).hexdigest()
            call_id = self._json(index, None)
            meta = self._meta(str(as_uuid(call_id))) if call_id is not None else {}
            if meta:
                return "away" if meta["destination"] else "here"
        except CONTENT_ERRORS:
            pass
        marker = self.root / "rejected-local" / hashlib.sha256(os.fsencode(path)).hexdigest()
        return "rejected" if marker.exists() else None

    def ingest(self, path, destination=None):
        with self.locked():
            call_id = self._local(path, destination)
            self._dispatch(call_id)
            return call_id

    def _forward(self, call_id, meta, rows, now):
        with relay.on_ref(meta["destination"]):  # its transfers and the peer's answers are on that peer's relay
            self._forward_here(call_id, meta, rows, now)

    def _forward_here(self, call_id, meta, rows, now):
        destination = meta["destination"]
        capability = relay_file.peer_live_capability(relay.split_ref(destination)[0])
        if meta.get("forward_failed") or "refused_capability" in meta:
            if not (capability and capability["permitted"] and capability != meta.get("refused_capability")):
                return
            meta.pop("forward_failed", None)
            meta.pop("refused_capability", None)
            self._save(call_id, meta)
        xfer = meta.get("transfer")
        if xfer:
            receipt = relay_file.transfer_state(xfer) or {}
            state = receipt.get("state")
            if state in ("sending", "sent"):
                return
            if state == "delivered":
                meta["delivered_seq"] = meta["transfer_seq"]
                self._clear_transfer(meta)
                for field in ("retry_count", "queue_after", "owed_since", "forward_detail"):
                    meta.pop(field, None)
                self._save(call_id, meta)
                xfer = None
            elif state == "failed" or now - meta.get("transfer_at", now) >= relay_file.expire_s():
                offered_to = meta.get("transfer_capability", capability)
                self._clear_transfer(meta)
                detail = receipt.get("detail", "")
                meta["forward_detail"] = detail or "no answer"
                if self._permanent_refusal(detail):
                    meta["refused_capability"] = offered_to
                    self._save(call_id, meta)
                    raise ForwardStopped("forwarding stopped: %s" % detail)
                self._forward_later(call_id, meta, now)
                return
        if rows[-1]["seq"] <= meta.get("delivered_seq", -1) or now < meta.get("queue_after", 0):
            return
        if not xfer:
            # Persist the selected prefix and transfer id before publishing the spool.
            xfer = uuid.uuid4().hex
            meta.update(transfer=xfer, transfer_seq=rows[-1]["seq"], transfer_at=now, transfer_capability=capability)
            meta.setdefault("owed_since", now)
            self._save(call_id, meta)
        try:
            with tempfile.TemporaryDirectory(dir=self.root) as stage:
                path = Path(stage) / RELAY_FILE
                self._write(path, encode(rows[:meta["transfer_seq"] + 1]))
                relay_file.send_file(SENDER, RELAY_TARGET + "@" + relay.exact(destination), [str(path)], xfer=xfer)
        except (ValueError, OSError) as exc:
            meta["forward_detail"] = str(exc)
            self._forward_later(call_id, meta, now)

    def waiting(self):
        """[(call_id, fleet, since, detail)] of calls another fleet has not confirmed. Damaged ones are left out."""
        found = []
        for path in sorted((self.root / "meta").glob("*.json")):
            try:
                meta = self._meta(path.stem)
                rows = self._rows(path.stem) if meta and meta["destination"] else None
                if rows and self._owed(meta, rows):
                    since = meta.get("owed_since")
                    if type(since) not in (int, float) or not 0 <= since <= time.time():
                        since = self._call_path(path.stem).stat().st_mtime
                    found.append((path.stem, meta["destination"], since, meta.get("forward_detail")))
            except (OSError, *CONTENT_ERRORS):
                continue
        return found

    def keep_here(self, fleet):
        """Stop waiting for a fleet. Its unconfirmed calls become this fleet's own. Returns (their ids, how many could
        not be taken back now)."""
        kept, failed = [], 0
        with self.locked():
            for call_id in [call_id for call_id, owner, _, _ in self.waiting() if owner == fleet]:
                try:
                    meta = self._meta(call_id)
                    if meta.get("transfer"):
                        with relay.on_ref(fleet):
                            relay_file.stop_transfer(meta["transfer"], "kept on this fleet")
                    self._clear_transfer(meta)
                    for field in ("queue_after", "retry_count", "forward_failed", "refused_capability", "owed_since",
                                  "forward_detail"):
                        meta.pop(field, None)
                    meta.update(destination=None, kept_at=time.time())  # retention counts from here
                    self._save(call_id, meta)
                    kept.append(call_id)
                except (OSError, *CONTENT_ERRORS):
                    failed += 1
        return kept, failed

    @staticmethod
    def _owed(meta, rows):
        """True while the destination fleet has not confirmed every row, so retention can't lose the call."""
        if not meta["destination"]:
            return False
        delivered = meta.get("delivered_seq", -1)
        if meta.get("transfer"):
            with relay.on_ref(meta["destination"]):
                state = (relay_file.transfer_state(meta["transfer"]) or {}).get("state")
            if state == "delivered":
                delivered = max(delivered, meta["transfer_seq"])  # a paused source has not recorded it yet
        return rows[-1]["seq"] > delivered

    @staticmethod
    def _permanent_refusal(detail):
        return any(part in detail for part in ("allowlist", "does not take files", "malformed message",
                                               "invalid live transcript", "transcript conflicts",
                                               "invalid version", "invalid transcript"))

    @staticmethod
    def _clear_transfer(meta):
        for field in ("transfer", "transfer_seq", "transfer_at", "transfer_capability", "queue_attempts"):
            meta.pop(field, None)

    def _forward_later(self, call_id, meta, now):
        attempt = meta.get("retry_count", 0)
        meta.update(retry_count=min(8, attempt + 1), queue_after=now + min(FORWARD_MAX_WAIT, 30 * 2 ** attempt))
        self._save(call_id, meta)
        if attempt == 0:
            mesh.log("live-intake: call %s forwarding deferred; will retry" % call_id)

    @staticmethod
    def _view(rows, meta):
        gaps = dict(meta.get("relay_gaps", []))
        if not gaps:
            return rows
        projected, seqs = [], {}
        for record in rows:
            source_seq = record["seq"]
            if source_seq in gaps:
                at = gaps[source_seq]
                projected.append(row(record["call_id"], len(projected), "end", at, reason="lost"))
                projected.append(row(record["call_id"], len(projected), "resume", at))
            seqs[source_seq] = len(projected)
            item = dict(record, seq=len(projected))
            if "revises" in item:
                item["revises"] = seqs[item["revises"]]
            projected.append(item)
        if len(rows) in gaps:
            projected.append(row(rows[0]["call_id"], len(projected), "end", gaps[len(rows)], reason="lost"))
        return projected

    def _delete_call(self, call_id, meta=None):
        self._call_path(call_id).unlink(missing_ok=True)
        self._heartbeat(call_id).unlink(missing_ok=True)
        self._progress_path(call_id).unlink(missing_ok=True)
        self._meta_path(call_id).unlink(missing_ok=True)
        source_key = (meta or {}).get("source_key")
        if source_key and relay_file.SHA.fullmatch(source_key):
            (self.root / "source-ids" / source_key).unlink(missing_ok=True)

    def _dispatch(self, call_id, enabled=True):
        as_uuid(call_id)
        meta = self._meta(call_id)
        source_rows = self._rows(call_id)
        if not source_rows:
            # A crash can leave the route without its first snapshot. Give it the same retention as damage.
            if meta:
                state = self._meta_path(call_id).stat()
                if time.time() - min(state.st_mtime, state.st_ctime) > self.retention:
                    self._delete_call(call_id, meta)
            return
        if not meta or validate(source_rows) != call_id:
            raise ValueError("call state does not match its identity")
        now = time.time()
        rows = self._view(source_rows, meta)
        snapshot = self._call_path(call_id).stat()
        snapshot_at = min(snapshot.st_mtime, meta.get("stored_at", snapshot.st_ctime))
        activity = min(meta.get("source_mtime", snapshot_at), meta.get("source_observed_at", now))
        end = rows[-1]["event"] == "end"
        # Use local storage time for received snapshots, even if the sender's
        # clock disagrees. A locally projected end has a local timestamp too.
        retained_at = max(snapshot_at, activity)
        if end:
            retained_at = max(snapshot_at, dict(meta.get("relay_gaps", [])).get(len(source_rows), 0))
        retained_at = max(retained_at, meta.get("kept_at", 0))
        if now - retained_at > self.retention and not self._owed(meta, source_rows):
            self._delete_call(call_id, meta)
            return
        if not enabled:
            return
        if not end and meta["origin"] == "whosaid" and now - activity >= STALE_SECONDS:
            source_rows.append(row(call_id, len(source_rows), "end", activity + STALE_SECONDS, reason="lost"))
            self._store(source_rows, meta["origin"], meta["destination"])
            rows = source_rows
            end = True
        elif not end and meta["origin"].startswith("relay:"):
            received = max(meta.get("relay_received", snapshot_at), snapshot_at)
            if now - received >= RELAY_STALE_SECONDS:
                meta.setdefault("relay_gaps", []).append([len(source_rows), received + RELAY_STALE_SECONDS])
                self._save(call_id, meta)
                rows = self._view(source_rows, meta)
                end = True
        if meta["destination"]:
            self._forward(call_id, meta, source_rows, now)
            return
        announced = meta.get("announced") is not None
        resumed = next((r["seq"] for r in reversed(rows) if r["event"] == "resume"), 0)
        noticed = meta.get("announced_seq", 0)
        latest = max(timestamp(r) for r in source_rows)
        fresh = not end and now - activity < STALE_SECONDS and now - latest < STALE_SECONDS
        if (not fresh and not (announced and resumed > noticed)) or not self.target_live(TARGET):
            return
        cli = mesh.load_roster().get(TARGET, {}).get("cli")
        command = "%s %s" % (FOLLOW, call_id)
        if announced and resumed <= noticed:
            if not self._stalled(call_id, meta, rows, now, cli) and cli == "claude":
                self._rearm(call_id, meta, command)
            return
        how = ("Run this in Monitor (timeout_ms %d)" % MONITOR_TIMEOUT_MS) if cli == "claude" else "Run this poller"
        prefix = "LIVE-CALL start %s." % call_id
        if announced:
            kind = "update" if end else "resume"
            prefix = "LIVE-CALL %s %s at %d." % (kind, call_id, resumed)
            command += " --after SEQ (use your last applied sequence, or omit --after to replay)"
        notice = "%s %s: %s" % (prefix, how, command)
        # A recorded notice may survive a crash before the wake or metadata write.
        for message in mesh._parse_lines(mesh._inbox_path(TARGET)):
            if (isinstance(message, dict) and message.get("from") == SENDER
                    and str(message.get("text", "")).startswith(prefix)):
                if mesh.woken_for(TARGET, message.get("id")):  # issue #1060: its waker got there first
                    break
                roster = mesh.load_roster().get(TARGET) or {}
                _, woke, _ = mesh.wake(SENDER, TARGET, notice, roster, message.get("id") or "")
                if not woke:
                    return
                break
        else:
            # issue #706: wake a live INBOX, never reopen a parked one (record_only wakes nothing since #698)
            result = mesh.deliver(SENDER, TARGET, notice, reopen=False)
            if result.startswith("queued") or "FAILED" in result or "not reopened" in result:
                return
        meta.update(announced=now, announced_seq=resumed)
        self._save(call_id, meta)

    def _stalled(self, call_id, meta, rows, now, cli=None):
        """Issue #605: True once INBOX's stream has printed nothing for stall_secs() while the stored call ran past the
        last seq it printed (or a follower never printed at all). Then INBOX gets a re-arm naming that seq, with a wake,
        again every renudge interval while the stall lasts (one wake can wait behind unsent text in its box), and
        DECIDE one line per stall."""
        seq, printed = self._progress(call_id)
        last = rows[-1]["seq"]
        if not printed:
            try:  # a follower from before #605 beats its heartbeat but records no progress: it is not a stall
                if now - self._heartbeat(call_id).stat().st_mtime < stall_secs():
                    return False
            except OSError:
                pass
        if seq >= last:
            if "behind_since" in meta or "stalled" in meta:
                meta.pop("behind_since", None)
                meta.pop("stalled", None)
                self._save(call_id, meta)
            return False
        since = meta.get("behind_since")
        if type(since) not in (int, float) or not math.isfinite(since) or since > now:
            announced = meta.get("announced")  # the call was owed to INBOX from its notice on
            since = announced if type(announced) in (int, float) and math.isfinite(announced) and announced <= now else now
            meta["behind_since"] = since
            self._save(call_id, meta)
        quiet = now - max(since, printed)
        if quiet < stall_secs():
            return False
        repeat = meta.get("stalled") == since
        rearmed = meta.get("rearmed", 0)
        if repeat and type(rearmed) in (int, float) and now - rearmed < self.renudge:
            return True
        if not self.target_live(TARGET):
            return repeat
        command = follow_command(call_id, seq)
        how = ("Resume in Monitor (timeout_ms %d) with" % MONITOR_TIMEOUT_MS) if cli == "claude" else "Resume with"
        shown = "stopped at seq %d" % seq if seq >= 0 else "has shown nothing yet"
        mesh.deliver(SENDER, TARGET, "LIVE-CALL re-arm %s. Your stream %s while the call reached seq %d. %s %s"
                     % (call_id, shown, last, how, command))
        if not repeat:
            reported = ("last reported seq %d" % seq) if seq >= 0 else "has reported nothing"
            mesh.deliver(SENDER, mesh.desk_name(),
                         "LIVE-CALL stalled: INBOX's stream on live call %s %s for %d min while the call reached seq"
                         " %d. The kit sent INBOX a re-arm and repeats it every %d min while the stall lasts; if"
                         " INBOX's input box holds unsent text, the wake waits on it."
                         % (call_id, reported, int(quiet // 60), last, max(1, int(self.renudge // 60))),
                         message_id="live-stall-%s-%d" % (call_id, int(since)))
        mesh.log("live-intake: call %s stream %s of %d; re-arm sent" % (call_id, shown, last))
        meta.update(stalled=since, rearmed=now)
        self._save(call_id, meta)
        return True

    def _rearm(self, call_id, meta, command):
        latest = max(meta["announced"], meta.get("rearmed", 0))
        try:
            latest = max(latest, self._heartbeat(call_id).stat().st_mtime)
        except FileNotFoundError:
            pass
        now = time.time()
        if now - latest < self.renudge or not self.target_live(TARGET):
            return
        try:
            updated = self._call_path(call_id).stat().st_mtime
        except FileNotFoundError:
            return
        if now - updated > max(900, self.renudge * 2):
            return
        rows = self._rows(call_id)
        if not rows or rows[-1]["event"] == "end":
            return
        mesh.deliver(SENDER, TARGET, "LIVE-CALL re-arm %s. Resume in Monitor (timeout_ms %d) with %s --after SEQ "
                     "(the last sequence you applied)." % (call_id, MONITOR_TIMEOUT_MS, command), reopen=False)  # #706
        meta["rearmed"] = now
        self._save(call_id, meta)

    def _relay_drop(self, path, fleet):
        manifest = self._json(path.parent / ".relay-manifest.json", {})
        if (manifest.get("from") != fleet or manifest.get("to_lane") != RELAY_TARGET
                or manifest.get("xfer") != path.parent.name):
            raise ValueError("invalid authenticated transcript manifest")
        entry, = manifest["files"]
        if entry.get("name") != RELAY_FILE or path.is_symlink():
            raise ValueError("invalid transcript drop")
        data = limited_read(path)
        if len(data) != entry["size"] or hashlib.sha256(data).hexdigest() != entry["sha256"]:
            raise ValueError("relay transcript does not match manifest")
        rows = decode_bytes(data)
        call_id = validate(rows)
        previous = len(self._rows(call_id))
        self._store(rows, "relay:" + relay.ref(fleet))
        if len(rows) > previous:
            meta = self._meta(call_id)
            meta["relay_received"] = time.time()
            self._save(call_id, meta)

    def _local_scan_checkpoint(self, now):
        """Recover a conservative scan window from calls already in the store."""
        checkpoint = now
        for state in (self.root / "meta").glob("*.json"):
            try:
                meta = self._meta(state.stem)
            except CONTENT_ERRORS:
                continue
            if meta.get("origin") == "whosaid":
                observed = meta.get("source_mtime")
                if type(observed) in (int, float) and math.isfinite(observed):
                    checkpoint = min(checkpoint, max(now - self.retention, observed))
        return checkpoint

    def _scan_time(self, path, now, errors, recover=None):
        try:
            value = self._json(path, None)
            if value is not None and (type(value) not in (int, float) or not math.isfinite(value) or value > now):
                raise ValueError("invalid time")
            return value
        except (ValueError, TypeError, OverflowError, RecursionError):
            errors.append("%s: damaged scan state reset" % path.name)
            path.unlink(missing_ok=True)
            return recover() if recover else None

    @staticmethod
    def _file_key(path):
        try:
            stat = path.stat()
            return [stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns]
        except OSError:
            return []

    def _scan_local(self, local_files, start_at, errors):
        rejected = self.root / "rejected-local"
        retries_path = self.root / "local-retries.json"
        try:
            previous = self._json(retries_path, {})
            if not isinstance(previous, dict):
                raise ValueError("invalid local retry state")
        except CONTENT_ERRORS:
            errors.append("damaged local retry state reset")
            retries_path.unlink(missing_ok=True)
            previous = {}
        now = time.time()
        retries = {path: first for path, first in previous.items()
                   if type(first) in (int, float) and 0 <= now - first <= self.retention}
        fresh = [os.fspath(source) for _, source in local_files(start_at)]
        for source in dict.fromkeys([*fresh, *retries]):
            path = Path(source)
            marker = rejected / hashlib.sha256(os.fsencode(path)).hexdigest()
            key = self._file_key(path)
            try:
                if marker.exists() and self._json(marker, None) == key:
                    retries.pop(source, None)
                    continue
                self._local(path, retain_route=True)
                marker.unlink(missing_ok=True)
            except RouteHeld:
                retries.setdefault(source, now)
                continue
            except CONTENT_ERRORS as exc:
                errors.append("local transcript rejected: %s" % type(exc).__name__)
                self._write(marker, json.dumps(key))
            except Exception as exc:
                if source not in retries:
                    errors.append("local transcript retry: %s" % type(exc).__name__)
                    retries[source] = now
                continue
            retries.pop(source, None)
        if retries != previous:
            self._write(retries_path, json.dumps(retries) + "\n")

    def _scan_relay(self, errors):
        for label in relay.relays():
            with relay.on_relay(label):
                try:
                    self._scan_one_relay(errors)
                except Exception as exc:  # one relay's bad config leaves the others alone
                    errors.append("relay%s scan: %s" % (label and " " + label, type(exc).__name__))

    def _scan_one_relay(self, errors):
        if not os.path.isfile(relay.config_path()):
            return
        cfg = relay.load_config()
        for fleet, peer in cfg["peers"].items():
            if not peer["files"] or RELAY_TARGET not in peer["allow"]:
                continue
            with relay._Lock("files-in-%s" % fleet):
                for folder in relay_file.live_drops(cfg, fleet):
                    path = Path(folder)
                    marker = path / ".intake-processed"
                    try:
                        if not marker.exists():
                            try:
                                self._relay_drop(path / RELAY_FILE, fleet)
                            except CONTENT_ERRORS as exc:
                                errors.append("relay %s rejected: %s" % (path.name, type(exc).__name__))
                                self._write(marker, "refused\n")
                            else:
                                self._write(marker, "stored\n")
                        stored = marker.read_text(encoding="utf-8").strip() == "stored"
                        relay_file.finish_live_drop(cfg, fleet, path.name, stored)
                        shutil.rmtree(path)
                    except Exception as exc:
                        errors.append("relay %s retry: %s" % (path.name, type(exc).__name__))

    def scan(self, local_files, enabled):
        errors = []
        with self.locked():
            now = time.time()
            paused = self.root / "paused.json"
            since = self._scan_time(paused, now, errors, recover=lambda: self._local_scan_checkpoint(now))
            if not enabled and not paused.exists():
                self._write(paused, json.dumps(now if since is None else since) + "\n")
            if enabled:
                if local_files:
                    local_scan = self.root / "local-scan.json"
                    previous = self._scan_time(local_scan, now, errors)
                    if previous is None:
                        previous = self._local_scan_checkpoint(now)
                    self._scan_local(local_files, min(previous, since) if since is not None else previous, errors)
                    self._write(local_scan, json.dumps(now) + "\n")
                try:
                    self._scan_relay(errors)
                except Exception as exc:
                    errors.append("relay scan: %s" % type(exc).__name__)
            call_ids = {path.stem for path in (self.root / "meta").glob("*.json")}
            call_ids.update(path.stem for path in (self.root / "calls").glob("*.jsonl"))
            for call_id in sorted(call_ids):
                path = self._meta_path(call_id)
                snapshot = self._call_path(call_id)
                marker = self.root / "rejected-state" / path.name
                key = [self._file_key(path), self._file_key(snapshot)]
                try:
                    if self._json(marker, None) != key:
                        self._dispatch(call_id, enabled)
                        marker.unlink(missing_ok=True)
                        continue
                except ForwardStopped as exc:
                    errors.append("call %s: %s" % (call_id, exc))
                    continue
                except CONTENT_ERRORS as exc:
                    errors.append("call %s: %s" % (call_id, type(exc).__name__))
                    self._write(marker, json.dumps(key))
                except Exception as exc:
                    errors.append("call %s retry: %s" % (call_id, type(exc).__name__))
                    continue
                newest = max((min(entry[3], entry[4]) / 1e9 for entry in key if entry), default=now)
                if now - newest > self.retention:
                    self._delete_call(call_id)
                    marker.unlink(missing_ok=True)
            for directory in ("rejected-local", "rejected-state"):
                for marker in (self.root / directory).glob("*"):
                    modified = marker.stat()
                    if now - min(modified.st_mtime, modified.st_ctime) > self.retention:
                        marker.unlink(missing_ok=True)
            if enabled and local_files and since is not None:
                paused.unlink(missing_ok=True)
        return errors

    def follow(self, call_id, after, once, poll, enabled, max_secs=None):
        as_uuid(call_id)
        if after < -1 or not math.isfinite(poll) or poll <= 0:
            raise ValueError("expected --after >= -1 and a positive --poll")
        max_secs = follow_max_secs() if max_secs is None else max_secs
        if not math.isfinite(max_secs):
            raise ValueError("expected a finite --max-secs")
        stop_at = time.monotonic() + max_secs if max_secs > 0 else None
        heartbeat = self._heartbeat(call_id)
        beat_due = 0
        reported = None
        while True:
            if stop_at is not None and not once and time.monotonic() >= stop_at:
                # issue #605: stop before the Monitor's cap, with the command that resumes where this one stopped
                print(json.dumps({"event": "rearm", "call_id": call_id, "after": after,
                                  "command": follow_command(call_id, after),
                                  "why": "this follower stops on a time bound (under Claude Monitor's 30-minute cap);"
                                         " run the command now, in a new Monitor with timeout_ms %d if you use"
                                         " Monitor" % MONITOR_TIMEOUT_MS}), flush=True)
                return
            if not enabled():
                if once:
                    return
                time.sleep(poll)
                continue
            # Read the projection with the same lock the scanner uses. Its
            # sequence will still mean the same thing on a later invocation.
            with self.locked():
                rows = self._rows(call_id)
                if not rows:
                    raise ValueError("unknown call id")
                rows = self._view(rows, self._meta(call_id))
            for record in rows[after + 1:]:
                print(json.dumps(record), flush=True)
                after = record["seq"]
            if reported != after:  # issue #605: what this stream has shown, for the stall check
                self._write(self._progress_path(call_id), json.dumps({"seq": after, "at": time.time()}) + "\n")
                reported = after
            if once or rows[-1]["event"] == "end":
                return
            if time.monotonic() >= beat_due:
                heartbeat.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
                heartbeat.touch()
                beat_due = time.monotonic() + min(15, self.renudge / 2)
            time.sleep(poll)

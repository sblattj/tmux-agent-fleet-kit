"""Version 1 live transcript snapshots shared by whosaid and the encrypted relay."""

import datetime as dt
import fcntl
import hashlib
import json
import math
import os
from pathlib import Path
import re
import tempfile
import time
import uuid
from contextlib import contextmanager

import fleet_mesh as mesh
import fleet_relay as relay
import fleet_relay_file as relay_file

SENDER = "live-intake"
TARGET = "INBOX"
RELAY_TARGET = "LIVE-INTAKE"
RELAY_FILE = "live-transcript.jsonl"
FOLLOW = "fleet watch live-nudge follow"
UTC = dt.timezone.utc
STAMP = re.compile(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(?:\.\d{1,6})?Z\Z")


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
    except ValueError:
        raise ValueError("invalid transcript JSONL") from None
    if not rows or any(not isinstance(record, dict) for record in rows):
        raise ValueError("invalid transcript snapshot")
    return rows


def read_snapshot(path):
    with path.open(encoding="utf-8") as stream:
        return decode(stream)


def validate(rows):
    call_id = str(as_uuid(rows[0].get("call_id")))
    for seq, r in enumerate(rows):
        event = r.get("event")
        base = {"version", "call_id", "seq", "event", "time"}
        when = r.get("time")
        if (type(r.get("version")) is not int or r["version"] != 1 or r.get("call_id") != call_id
                or type(r.get("seq")) is not int or r["seq"] != seq
                or not isinstance(when, str) or not STAMP.fullmatch(when)):
            raise ValueError("invalid version, identity, sequence or timestamp at row %d" % seq)
        try:
            fmt = "%Y-%m-%dT%H:%M:%S.%fZ" if "." in when else "%Y-%m-%dT%H:%M:%SZ"
            dt.datetime.strptime(when, fmt)
        except ValueError:
            raise ValueError("invalid transcript timestamp at row %d" % seq) from None
        if seq == 0 and event == "start" and r.keys() == base:
            continue
        if seq and event == "end" and seq == len(rows) - 1 and r.keys() == base:
            continue
        if (seq and event == "line" and r.keys() == base | {"speaker", "text"}
                and all(isinstance(r[k], str) and r[k].strip() for k in ("speaker", "text"))):
            continue
        raise ValueError("invalid transcript event at row %d" % seq)
    return call_id


def whosaid_rows(raw, namespace, path, previous):
    meta = raw[0].get("meta")
    if not isinstance(meta, dict) or type(meta.get("ended")) is not bool:
        raise ValueError("missing whosaid lifecycle metadata")
    started = meta.get("started")
    start_time = stamp(started)
    call_id = str(uuid.uuid5(namespace, path.name + ":" + start_time))
    prior = previous(call_id)
    entries = raw[1:]
    if all("n" not in entry for entry in entries):
        # Older snapshots are in file order. Current whosaid sorts by time for
        # presentation, so its stable production order comes from n below.
        entries = [dict(entry, n=i) for i, entry in enumerate(entries)]
    if any(type(entry.get("n")) is not int for entry in entries):
        raise ValueError("invalid whosaid source sequence")
    rows = [row(call_id, 0, "start", started)]
    for i, entry in enumerate(sorted(entries, key=lambda entry: entry["n"])):
        offset, body = entry.get("t"), entry.get("text")
        if (entry["n"] != i or type(offset) not in (float, int)
                or not isinstance(body, str) or not body.strip()):
            raise ValueError("invalid whosaid turn at source sequence %d" % i)
        speaker = "me" if entry.get("who") == "me" else (entry.get("name") or entry.get("who") or "unknown")
        try:
            at = started + offset
        except OverflowError:
            raise ValueError("invalid whosaid turn time at source sequence %d" % i) from None
        item = row(call_id, i + 1, "line", at, speaker=speaker, text=body)
        if i + 1 < len(prior) and prior[i + 1]["event"] == "line":
            # whosaid can backfill voice names. Preserve the published label,
            # while the store still checks the source sequence, time and text.
            item["speaker"] = prior[i + 1]["speaker"]
        rows.append(item)
    if meta["ended"]:
        ended = row(call_id, len(rows), "end", meta.get("updated"))
        if prior and prior[-1]["event"] == "end" and prior[-1]["seq"] == ended["seq"]:
            ended = prior[-1]
        rows.append(ended)
    return rows


class Intake:
    def __init__(self, target_live, renudge=600):
        self.root = Path(mesh.state_dir()) / "live-intake"
        self.target_live = target_live
        self.renudge = renudge

    @contextmanager
    def locked(self):
        self.root.mkdir(parents=True, mode=0o700, exist_ok=True)
        with (self.root / "lock").open("a") as lock:
            fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
            yield

    def _json(self, path, default):
        try:
            return json.loads(path.read_text(encoding="utf-8"))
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

    def _meta(self, call_id):
        return self._json(self._meta_path(call_id), {})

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
            return as_uuid(path.read_text(encoding="ascii").strip())
        except FileNotFoundError:
            seed = uuid.uuid4()
            self._write(path, str(seed) + "\n")
            return seed

    def _store(self, rows, origin, destination=None):
        call_id = validate(rows)
        meta = self._meta(call_id)
        identity = {"origin": origin, "destination": destination}
        if meta and any(meta[k] != value for k, value in identity.items()):
            raise ValueError("call identity or route conflicts with stored stream")
        previous = self._rows(call_id)
        prefix = min(len(rows), len(previous))
        if previous[:prefix] != rows[:prefix] or (previous and previous[-1]["event"] == "end"
                                                   and len(rows) > len(previous)):
            raise ValueError("transcript conflicts with stored stream")
        if not meta:
            self._save(call_id, identity)
        if len(rows) > len(previous):
            self._write(self._call_path(call_id), encode(rows))
        return call_id

    def _local(self, path, destination=None):
        if destination is not None:
            if not relay.FLEET_NAME.fullmatch(destination):
                raise ValueError("invalid destination fleet")
            if destination not in relay.load_config()["peers"]:
                raise ValueError("unknown destination fleet")
        rows = whosaid_rows(read_snapshot(path), self._namespace(), path, self._rows)
        return self._store(rows, "whosaid", destination)

    def ingest(self, path, destination=None):
        with self.locked():
            call_id = self._local(path, destination)
            self._dispatch(call_id)
            return call_id

    def _forward(self, call_id, meta):
        xfer = meta.get("transfer")
        if xfer:
            state = (relay_file.transfer_state(xfer) or {}).get("state")
            if state == "sending":
                return
            if state == "delivered":
                meta["delivered_seq"] = meta["transfer_seq"]
            meta.pop("transfer")
            meta.pop("transfer_seq")
            self._save(call_id, meta)
        rows = self._rows(call_id)
        if not rows or rows[-1]["seq"] <= meta.get("delivered_seq", -1):
            return
        with tempfile.TemporaryDirectory(dir=str(self.root)) as stage:
            path = Path(stage) / RELAY_FILE
            self._write(path, encode(rows))
            transfer = relay_file.send_file(SENDER, RELAY_TARGET + "@" + meta["destination"], [str(path)])
        meta.update(transfer=transfer["xfer"], transfer_seq=rows[-1]["seq"])
        self._save(call_id, meta)

    def _dispatch(self, call_id):
        meta = self._meta(call_id)
        if meta["destination"]:
            self._forward(call_id, meta)
            return
        cli = mesh.load_roster().get(TARGET, {}).get("cli")
        command = "%s %s" % (FOLLOW, call_id)
        if meta.get("announced"):
            if cli == "claude":
                self._rearm(call_id, meta, command)
            return
        if not self.target_live(TARGET) or not self._call_path(call_id).is_file():
            return
        how = "Run this in Monitor" if cli == "claude" else "Run this poller"
        notice = "LIVE-CALL start %s. %s: %s" % (call_id, how, command)
        # Recover if the process exited after mesh recorded the notice but before
        # this metadata was saved. Match the identity even if the CLI changed.
        prefix = "LIVE-CALL start %s." % call_id
        for message in mesh._parse_lines(mesh._inbox_path(TARGET)):
            if (isinstance(message, dict) and message.get("from") == SENDER
                    and str(message.get("text", "")).startswith(prefix)):
                roster = mesh.load_roster().get(TARGET) or {}
                _, woke, _ = mesh.wake(SENDER, TARGET, notice, roster)
                if not woke:
                    return
                break
        else:
            result = mesh.deliver(SENDER, TARGET, notice, record_only=True)
            if result.startswith("queued") or "FAILED" in result or "not reopened" in result:
                return
        meta["announced"] = time.time()
        self._save(call_id, meta)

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
        mesh.deliver(SENDER, TARGET, "LIVE-CALL re-arm %s. Resume in Monitor with %s --after SEQ "
                     "(the last sequence you applied)." % (call_id, command), record_only=True)
        meta["rearmed"] = now
        self._save(call_id, meta)

    def _relay_drop(self, path, fleet):
        manifest = self._json(path.parent / ".relay-manifest.json", {})
        if (manifest.get("from") != fleet or manifest.get("to_lane") != RELAY_TARGET
                or manifest.get("xfer") != path.parent.name):
            return
        entry = next((e for e in manifest.get("files", []) if e.get("name") == RELAY_FILE), None)
        if entry is None or path.is_symlink():
            return
        data = path.read_bytes()
        if len(data) != entry["size"] or hashlib.sha256(data).hexdigest() != entry["sha256"]:
            raise ValueError("relay transcript does not match manifest")
        self._store(decode(data.splitlines()), "relay:" + fleet)

    def scan(self, local_files, enabled):
        errors = []
        with self.locked():
            paused = self.root / "paused.json"
            since = self._json(paused, None)
            if not enabled:
                if since is None:
                    self._write(paused, json.dumps(time.time()) + "\n")
                return errors
            if local_files:
                scan_started = time.time()
                local_scan = self.root / "local-scan.json"
                last_scan = self._json(local_scan, scan_started)
                # Re-read snapshots retained during a stop or pause. Use the
                # beginning of the previous scan so writes racing it overlap.
                start_at = min(last_scan, since) if since is not None else last_scan
                for _, path in local_files(start_at):
                    try:
                        self._local(Path(path))
                    except (ValueError, OSError) as exc:
                        errors.append("local: %s" % exc)
                if not errors:
                    self._write(local_scan, json.dumps(scan_started) + "\n")
            if os.path.isfile(relay.config_path()):
                try:
                    cfg = relay.load_config()
                    drop = Path(relay_file.drop_dir(cfg))
                    for fleet, peer in cfg["peers"].items():
                        if not peer["files"] or RELAY_TARGET not in peer["allow"]:
                            continue
                        for path in (drop / fleet).glob("*/" + RELAY_FILE):
                            xfer = path.parent.name
                            if not relay_file.XFER.fullmatch(xfer):
                                continue
                            seen = self.root / "relayed" / fleet / xfer
                            if seen.exists():
                                continue
                            try:
                                self._relay_drop(path, fleet)
                            except ValueError as exc:
                                errors.append("relay %s: %s" % (xfer, exc))
                                self._write(seen, "rejected\n")
                            else:
                                self._write(seen, "scanned\n")
                except (ValueError, OSError) as exc:
                    errors.append("relay: %s" % exc)
            for path in (self.root / "meta").glob("*.json"):
                try:
                    self._dispatch(path.stem)
                except (ValueError, OSError) as exc:
                    errors.append("call %s: %s" % (path.stem, exc))
            if since is not None and not errors:
                paused.unlink()
        return errors

    def follow(self, call_id, after, once, poll, enabled):
        as_uuid(call_id)
        if after < -1 or not math.isfinite(poll) or poll <= 0:
            raise ValueError("expected --after >= -1 and a positive --poll")
        heartbeat = self._heartbeat(call_id)
        beat_due = 0
        while True:
            if not enabled():
                if once:
                    return
                time.sleep(poll)
                continue
            rows = self._rows(call_id)
            if not rows:
                raise ValueError("unknown call id")
            for record in rows[after + 1:]:
                print(json.dumps(record), flush=True)
                after = record["seq"]
            if once or rows[-1]["event"] == "end":
                return
            if time.monotonic() >= beat_due:
                heartbeat.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
                heartbeat.touch()
                beat_due = time.monotonic() + min(15, self.renudge / 2)
            time.sleep(poll)

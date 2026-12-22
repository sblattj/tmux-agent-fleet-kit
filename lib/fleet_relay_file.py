#!/usr/bin/env python3
"""fleet relay files (issue #335): send files bigger than the relay's 64 KiB message cap to a lane in another fleet.

Python 3.9+ stdlib only. The relay (lib/fleet_relay_server.py and the Cloudflare Worker) still takes one sealed
envelope of at most 64 KiB; this module splits a payload into chunks that each seal under that cap, and the relay
never knows a file crossed it.

  sender     send_file() packs one or more files, or a directory, into one transfer: the files' bytes back to back
             (the payload) and a manifest {files:[{name,size,sha256}], size, sha256, chunk, chunks}. Both go into a
             spool dir, relay/sending/<xfer>/, made under a temp name and renamed in, so the agent never sees half a
             spool. push() (pump_once calls it every round) seals and pushes the manifest, then the chunks, a bounded
             number per round, each under a fresh wire id (the relay dedups on the wire id for its whole TTL, so a
             resend needs a new one).
  receiver   on_item() takes the file-* kinds out of fleet_relay.receive(), so a chunk never enters the per-pair
             message order (a lost chunk can't hold up ordinary messages). Chunks are kept by (transfer, index) in
             relay/incoming/<fleet>/<xfer>/; once the manifest and every chunk are there, they are streamed into
             <drop>/.staging/<xfer> (one chunk in memory at a time) while the payload's and every file's SHA-256 are
             checked; a mismatch removes the staging dir, a match renames it to <drop>/<fleet>/<xfer> in one step. Only then is a line appended to <drop>/index.jsonl, the receiving
             lane gets a RELAY-FILE notice (deliver(): a parked lane reopens), and a file-ack goes back. A half
             received transfer is never in the drop dir.
  resend     tick() runs every round on both sides. The receiver asks for missing chunks (file-nack) once no chunk
             has come for FLEET_RELAY_FILE_NACK_S (default 60) and again after each such quiet spell; the sender
             answers by queueing those chunks again. A sender with every chunk pushed and no answer for
             FLEET_RELAY_FILE_RETRY_S (default 300) pushes the manifest again (the receiver answers with a nack or a
             repeated ack). Every resend counts one round; past FLEET_RELAY_FILE_ROUNDS (default 6) the sender gives
             up with a RELAY-FILE-ACK failed line, and the receiver drops a partial transfer with no progress for
             FLEET_RELAY_FILE_EXPIRE_S (default 21600) and acks it refused.

Who may drop files: a peer whose relay.json entry has "files": true (the default; "files": false turns it off), and
only to a lane on that peer's allowlist, at most FLEET_RELAY_FILE_MAX bytes (default 64 MiB) per transfer and
MAX_PARTIALS transfers in flight per peer. Names are checked on both sides: relative, `/`-separated, no `..`, no
empty or dot-leading part, no control characters.

Drop dir: relay.json self.files_dir, else $FLEET_RELAY_DROP, else $FLEET_STATE/relay/files.
"""
import base64
import hashlib
import json
import math
import os
from pathlib import Path
import re
import secrets
import shutil
import sys
import subprocess
import time

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)

import fleet_desks_retired  # noqa: E402
import fleet_inbox_text  # noqa: E402
import fleet_mesh as mesh  # noqa: E402

BLOCK = 1 << 20               # read size when copying a file into the spool
CHUNK = 32768                 # raw bytes per chunk: sealed, a chunk body is about 58.6 KB, under the 64 KiB cap
PUSH_PER_ROUND = 64           # chunks pushed per pump round (about 2 MiB)
MAX_PARTIALS = 8              # transfers in flight per peer on the receiving side
MAX_FILES = 10000
LIVE_INTAKE = "LIVE-INTAKE"
LIVE_TRANSCRIPT = "live-transcript.jsonl"
LIVE_MAX_BYTES = 16 * 1024 * 1024
LIVE_MAX_DROPS = 16
LIVE_RETENTION_DAYS = 14
INBOX_INTAKE = "INBOX-INTAKE"        # the lane a peer's `allow` names for routed mail and chat (issue #495)
INBOX_WIRE = INBOX_INTAKE + ":1"     # its name in a manifest: a kit without this path calls that an invalid lane name
                                     # and refuses, instead of announcing a private body as an ordinary file
INBOX_ITEM = "inbox-item.json"
INBOX_MAX_BYTES = 4 * 1024 * 1024
PRIVATE_LANES = (LIVE_INTAKE, INBOX_WIRE)  # no notice in any lane's inbox, on either side
XFER = re.compile(r"^[0-9a-f]{32}$")
SHA = re.compile(r"^[0-9a-f]{64}$")
NAME_PART = re.compile(r"[^/\\]{1,255}")
DETAIL_CAP = 300
KINDS = ("file-manifest", "file-chunk", "file-nack", "file-ack", "file-progress", "live-intake-capability")
LIVE_CAPABILITY = 1
LIVE_ADVERTISE_RETRIES_S = (60, 600)
LIVE_PAUSED = "live transcript source is paused"
PROGRESS_EVERY = 256          # the receiver reports its count every this many new chunks (8 MiB)
NACK_LIST_MAX = 3000          # missing indexes per nack, so a nack stays far under the 64 KiB message cap


def inbox_enabled():
    fleet = os.environ.get("FLEET_BIN") or os.path.join(HERE, "..", "bin", "fleet")
    try:
        result = subprocess.run([fleet, "inbox", "source-enabled", "live"], capture_output=True, timeout=5)
    except (OSError, subprocess.SubprocessError):
        return False
    # The source-enabled exit-status contract is 0 for enabled and 1 for off.
    return result.returncode == 0 and not result.stdout and not result.stderr


def _env_num(name, default):
    try:
        return float(os.environ.get(name, default))
    except ValueError:
        return float(default)


def nack_s():
    return _env_num("FLEET_RELAY_FILE_NACK_S", 60)


def retry_s():
    return _env_num("FLEET_RELAY_FILE_RETRY_S", 300)


def max_rounds():
    return int(_env_num("FLEET_RELAY_FILE_ROUNDS", 6))


def expire_s():
    return _env_num("FLEET_RELAY_FILE_EXPIRE_S", 21600)


def max_bytes():
    return int(_env_num("FLEET_RELAY_FILE_MAX", 4 * 1024 * 1024 * 1024))


def window():
    """Chunks the sender may have pushed past the receiver's last reported count (default 1024 = 32 MiB raw)."""
    return max(1, int(_env_num("FLEET_RELAY_FILE_WINDOW", 1024)))


def _core():
    import fleet_relay
    return fleet_relay


def _routing():
    import fleet_account_routing  # it imports fleet_relay, so not at the top
    return fleet_account_routing


# ---------------------------------------------------------------- paths and small stores

def sending_dir(*parts):
    return _core().relay_dir("sending", *parts)


def incoming_dir(fleet, *parts):
    return _core().relay_dir("incoming", fleet, *parts)


def drop_dir(cfg=None):
    d = (cfg or {}).get("self", {}).get("files_dir") if cfg else None
    return _core().drop_root(d) if not d else d


def _read_json(path, default=None, *, required_object=False, valid=None, rebuild=False):
    try:
        with open(path, "rb") as f:
            raw = f.read()
    except FileNotFoundError:
        return default
    except OSError as exc:
        if required_object:
            raise _core().LocalStateError("could not read file state %s" % os.path.basename(path)) from exc
        raise
    try:
        value = json.loads(raw.decode("utf-8"))
        if required_object and (not isinstance(value, dict) or (valid and not valid(value))):
            raise ValueError("invalid file state")
    except (ValueError, OverflowError, RecursionError):
        _core().preserve_damage(path, raw)
        if rebuild:
            os.unlink(path)
        return default
    return value


def _incoming_meta(fleet, xfer):
    path = incoming_dir(fleet, xfer, "meta.json")

    def valid(record):
        if record.get("xfer") != xfer:
            return False
        mesh._check_name(record.get("from_lane"))
        if record.get("to_lane") != INBOX_WIRE:
            mesh._check_name(record.get("to_lane"))
        check_manifest(record.get("manifest"))
        return all(type(record.get(k, 0)) in (int, float)
                   for k in ("progress", "nacked", "got", "failures", "retry_at"))

    return _read_json(path, required_object=True, valid=valid, rebuild=True)


def _write_json(path, obj):
    _write_bytes(path, json.dumps(obj, sort_keys=True).encode("utf-8"))


def _write_bytes(path, data):
    d = os.path.dirname(path)
    os.makedirs(d, mode=0o700, exist_ok=True)
    tmp = os.path.join(d, ".%s.%d.tmp" % (os.path.basename(path), os.getpid()))
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "wb") as f:
        f.write(data)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)


def _sha(data):
    return hashlib.sha256(data).hexdigest()


def check_name(name):
    """A transfer file name: relative, '/'-separated parts, none empty, '.', '..' or dot-leading, nothing
    that breaks, moves or reorders a line (fleet_inbox_text.UNSAFE)."""
    if not isinstance(name, str) or not name or len(name) > 1024 or name.startswith("/"):
        raise ValueError("bad file name %r" % (name,))
    for part in name.split("/"):
        if not NAME_PART.fullmatch(part) or part.startswith(".") or "\t" in part or fleet_inbox_text.UNSAFE.search(part):
            raise ValueError("bad file name %r" % (name,))
    return name


def check_manifest(m):
    """Raise ValueError unless m is a well-formed manifest within the size cap."""
    if not isinstance(m, dict):
        raise ValueError("manifest is not an object")
    files = m.get("files")
    if not isinstance(files, list) or not files or len(files) > MAX_FILES:
        raise ValueError("manifest files must be a list of 1 to %d entries" % MAX_FILES)
    total, names, dirs = 0, set(), set()
    for f in files:
        if not isinstance(f, dict) or type(f.get("size")) is not int or f["size"] < 0 \
                or not isinstance(f.get("sha256"), str) or not SHA.fullmatch(f["sha256"]):
            raise ValueError("manifest file entry is malformed")
        name = check_name(f.get("name"))
        low = name.lower()
        parts = low.split("/")
        ancestors = ["/".join(parts[:k]) for k in range(1, len(parts))]
        if low in names or low in dirs or any(a in names for a in ancestors):
            raise ValueError("manifest names %r twice or as both a file and a dir" % name)
        names.add(low)
        dirs.update(ancestors)
        total += f["size"]
    if type(m.get("size")) is not int or m["size"] != total:
        raise ValueError("manifest size does not match its files")
    if total > max_bytes():
        raise ValueError("transfer of %d bytes is over this fleet's cap of %d bytes" % (total, max_bytes()))
    if not isinstance(m.get("sha256"), str) or not SHA.fullmatch(m["sha256"]):
        raise ValueError("manifest sha256 is malformed")
    if type(m.get("chunk")) is not int or not 1 <= m["chunk"] <= CHUNK:
        raise ValueError("manifest chunk size is out of range")
    want = max(1, -(-total // m["chunk"]))
    if type(m.get("chunks")) is not int or m["chunks"] != want:
        raise ValueError("manifest chunk count does not match its size")
    return m


# ---------------------------------------------------------------- sender

def collect(paths):
    """[(name, abs_path)] for files and directories (a dir keeps its own name as the prefix). Refuses symlinks."""
    out = []
    for p in paths:
        p = os.path.abspath(p)
        if os.path.islink(p):
            raise ValueError("refused: %s is a symlink" % p)
        base = os.path.basename(p.rstrip("/"))
        if os.path.isfile(p):
            out.append((base, p))
        elif os.path.isdir(p):
            for root, dirs, files in os.walk(p):
                dirs.sort()
                for d in dirs:
                    if os.path.islink(os.path.join(root, d)):
                        raise ValueError("refused: %s is a symlink" % os.path.join(root, d))
                for fn in sorted(files):
                    full = os.path.join(root, fn)
                    if os.path.islink(full):
                        raise ValueError("refused: %s is a symlink" % full)
                    rel = os.path.relpath(full, os.path.dirname(p))
                    out.append((rel.replace(os.sep, "/"), full))
        else:
            raise ValueError("refused: %s is not a file or directory" % p)
    if not out:
        raise ValueError("refused: nothing to send")
    import fleet_calendar  # calendar data never leaves this fleet (#596)
    for _, full in out:
        why = fleet_calendar.refuses_file(full)
        if why:
            raise ValueError("refused: %s: %s" % (full, why))
    for name, _ in out:
        try:
            check_name(name)
        except ValueError as e:
            raise ValueError("refused: %s (rename it, the receiver would refuse it)" % e)
    return out


def send_file(frm, to, paths, *, xfer=None):
    """Queue one transfer of `paths` from local lane `frm` to LANE@FLEET, or to a bare FLEET's door (ROUTE, #340),
    either with :RELAY at the end to name the relay (#888). Returns the transfer meta dict; `ref` in it is the peer
    with its relay, for a caller that follows the transfer later (on_ref)."""
    core = _core()
    if isinstance(to, str) and "@" not in to:
        if not core.FLEET_NAME.fullmatch(to.partition(":")[0]):
            raise ValueError("invalid fleet name %r: use FLEET or LANE@FLEET" % (to,))
        to = "%s@%s" % (core.DOOR, to)
    lane, fleet, label = core.parse_address(to)
    with core.on_relay(core.pick_relay(fleet, label, lane)):
        meta = _send_file_here(frm, lane, fleet, paths, xfer)
        return dict(meta, ref=core.ref(meta["to"]))


def _receipt_lock():
    """The same lock on every relay. Order publishing a receipt against the final check and enqueue of a send."""
    core = _core()
    with core.on_relay(""):
        return core._Lock("file-receipts")


class _FromOtherRelays:
    """What this fleet received on its other relays (none with one relay): a file from there never goes out here. It is
    known by the file itself, so a path, a linked folder or a hard link makes no difference, and by its hash on record,
    so a plain copy is known too. Changed, packed or retyped content is not."""

    def __init__(self):
        core, here = _core(), _core().relay_label()
        self.files, self.hashes = {}, {}
        # A config may have been retired while its receipts are still on disk.
        labels = {""}
        try:
            labels.update(n for n in os.listdir(core.relays_root())
                          if core.FLEET_NAME.fullmatch(n) and n != core.DEFAULT_RELAY)
        except FileNotFoundError:
            pass
        for label in sorted(labels):
            if label == here:
                continue
            with core.on_relay(label):
                try:
                    self._read(core, core.shown(label))
                except (OSError, ValueError, KeyError, TypeError, AttributeError, RecursionError) as exc:
                    raise ValueError("refused: what came in on relay %s can't be read (%s), so a file from there could "
                                     "go out on another relay; nothing was sent" % (
                                         core.shown(label), type(exc).__name__)) from exc

    def _read(self, core, name):
        roots = {core.relay_dir("files"), core.drop_root(None)}
        try:
            with open(core.config_path(), encoding="utf-8") as f:
                doc = json.load(f)
            roots.add(core.drop_root(doc["self"].get("files_dir")))
        except FileNotFoundError:
            pass
        try:
            with open(core.relay_dir("drop-roots.json")) as f:
                previous = json.load(f)
            if not isinstance(previous, list) or not all(isinstance(r, str) and os.path.isabs(r) for r in previous):
                raise ValueError("invalid drop roots")
            roots.update(previous)
        except FileNotFoundError:
            pass

        def fail(exc):
            if not isinstance(exc, FileNotFoundError):
                raise exc

        def record(row):
            files = row.get("files") if isinstance(row, dict) else None
            if not isinstance(files, list) or not files:
                raise ValueError("invalid file receipt")
            for f in files:
                digest = f.get("sha256") if isinstance(f, dict) else None
                if not isinstance(digest, str) or not SHA.fullmatch(digest):
                    raise ValueError("invalid file digest")
                self.hashes[digest] = name

        incoming = core.relay_dir("incoming")
        for top in roots | {incoming}:
            for folder, _, names in os.walk(top, onerror=fail):
                for n in names:
                    path = os.path.join(folder, n)
                    try:
                        st = os.stat(path)
                        self.files[st.st_dev, st.st_ino] = name
                        # A partial transfer protects its files by identity. Only verified bytes
                        # count toward the copy check, never a peer's proposed digest.
                        if n == ".relay-manifest.json" and top != incoming:
                            with open(path, "rb") as f:
                                row = json.load(f)
                            record(row)
                    except FileNotFoundError:
                        continue
            if top != incoming:
                try:
                    with open(os.path.join(top, "index.jsonl"), "rb") as f:
                        for line in f:
                            record(json.loads(line))
                except FileNotFoundError:
                    pass

    def refuse(self, name, identity, sha256):
        came = self.files.get(identity) or self.hashes.get(sha256)
        if came:
            raise ValueError("refused: %s came in on relay %s, and a file received on one relay does not go out on "
                             "another relay; nothing was sent" % (name, came))


def _send_file_here(frm, lane, fleet, paths, xfer):
    """send_file on the current relay."""
    core = _core()
    mesh._check_name(frm)
    before = core.removed_peers()
    cfg = core.load_config()
    fleet = core.resolve_peer(cfg, fleet)  # a peer's old name reaches it after its rename (#722)
    if fleet not in cfg["peers"]:
        raise ValueError("refused: unknown fleet %r (relay.json peers: %s)" % (fleet, ", ".join(cfg["peers"]) or "none"))
    files = collect(paths)
    want = sum(os.path.getsize(full) for _, full in files)
    if want > max_bytes():
        raise ValueError("transfer of %d bytes is over this fleet's cap of %d bytes" % (want, max_bytes()))
    if xfer is not None and (lane not in (LIVE_INTAKE, INBOX_INTAKE) or not XFER.fullmatch(xfer)):
        raise ValueError("reserved transfer id is only for live intake and routed mail and chat")
    if lane.upper() == INBOX_INTAKE:
        if xfer is None:
            raise ValueError("refused: %s takes mail and chat from account routing only" % INBOX_INTAKE)
        lane = INBOX_WIRE
    identities = []
    xfer = xfer or secrets.token_hex(16)
    tmp = sending_dir(".new-%s-%s" % (xfer, secrets.token_hex(8)))
    os.makedirs(tmp, mode=0o700)
    try:
        # Copy into the spool a block at a time, hashing as we go: memory stays flat whatever the size.
        entries, whole, size = [], hashlib.sha256(), 0
        fd = os.open(os.path.join(tmp, "payload"), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "wb") as out:
            for name, full in files:
                h, n = hashlib.sha256(), 0
                with open(full, "rb") as f:
                    st = os.fstat(f.fileno())
                    identities.append((st.st_dev, st.st_ino))
                    for block in iter(lambda: f.read(BLOCK), b""):
                        out.write(block)
                        h.update(block)
                        whole.update(block)
                        n += len(block)
                entries.append({"name": name, "size": n, "sha256": h.hexdigest()})
                size += n
            out.flush()
            os.fsync(out.fileno())
        manifest = {"files": entries, "size": size, "sha256": whole.hexdigest(), "chunk": CHUNK,
                    "chunks": max(1, -(-size // CHUNK)), "report": max(16, min(PROGRESS_EVERY, window() // 4))}
        check_manifest(manifest)
        now = time.time()
        meta = {"xfer": xfer, "to": fleet, "to_lane": lane, "from_lane": frm, "manifest": manifest,
                "state": "sending", "manifest_sent": False, "next": 0, "pending": [], "got": 0, "rounds": 0,
                "created": now, "last": now, "wires": []}
        _write_json(os.path.join(tmp, "meta.json"), meta)
        with _receipt_lock():
            received = _FromOtherRelays()
            for entry, identity in zip(entries, identities):
                received.refuse(entry["name"], identity, entry["sha256"])
            with core.publishing(cfg, fleet, before):
                os.rename(tmp, sending_dir(xfer))
    except BaseException:
        shutil.rmtree(tmp, ignore_errors=True)
        raise
    _core().log("relay: queued file transfer %s %s -> %s@%s: %d files, %d bytes, %d chunks" % (
        xfer, frm, lane, fleet, len(entries), size, manifest["chunks"]))
    return meta


def _sending():
    try:
        names = sorted(os.listdir(sending_dir()))
    except FileNotFoundError:
        return []
    return [n for n in names if XFER.fullmatch(n)]


def _meta(xfer):
    def valid(state):
        return (state.get("xfer") == xfer and isinstance(state.get("to"), str)
                and state.get("state") in ("sending", "sent", "delivered", "failed"))

    return _read_json(sending_dir(xfer, "meta.json"), required_object=True, valid=valid)


def _storage_wait(retries, xfer):
    return time.monotonic() < retries.get(xfer, 0)


def _retry_storage(retries, xfer, exc):
    if xfer not in retries:
        _core().log("relay: file transfer %s will retry local storage (%s)" % (xfer, type(exc).__name__))
    retries[xfer] = time.monotonic() + max(1, retry_s())


def transfer_state(xfer):
    """The sender's view of one transfer: its meta dict (state sending|sent|delivered|failed), or None."""
    return _meta(xfer)


def _sendable(meta):
    """The next chunk index this transfer may push now, or None: resends first, then fresh chunks inside the window."""
    if meta["pending"]:
        return meta["pending"][0]
    if meta["next"] < meta["manifest"]["chunks"] and meta["next"] - meta["got"] < window():
        return meta["next"]
    return None


def pending(retries):
    """True when a transfer has something to push right now (so the agent should not long-poll). A transfer whose
    window is full waits for the receiver's progress, which a long poll brings, so it does not count."""
    for x in _sending():
        if _storage_wait(retries, x):
            continue
        try:
            m = _meta(x)
        except OSError as exc:
            _retry_storage(retries, x, exc)
            continue
        if m and m.get("state") == "sending" and (not m["manifest_sent"] or _sendable(m) is not None):
            return True
    return False


def _seal(cfg, key, fleet, inner):
    core = _core()
    item = dict(inner, id=secrets.token_hex(16), to=fleet)
    return item["id"], core.seal(core.without_removed(cfg), item, key)


def _chunk_inner(meta, i, f):
    """Chunk i read from the open spool file f (a seek and one read: never the whole payload in memory)."""
    c = meta["manifest"]["chunk"]
    f.seek(i * c)
    inner = {"kind": "file-chunk", "xfer": meta["xfer"], "i": i, "n": meta["manifest"]["chunks"],
             "data": base64.b64encode(f.read(c)).decode("ascii")}
    inner["live"] = meta["to_lane"] == LIVE_INTAKE
    return inner


def _write_sender_receipt(meta):
    status = meta["state"]
    text = "RELAY-FILE-ACK %s %s %s@%s: %s" % (meta["xfer"], status, meta["to_lane"],
                                               _core().sender_ref(meta["to"]), meta["detail"])
    ident = "relay-file-ack-%s-%s" % (meta["xfer"], status)
    to, text = fleet_desks_retired.readdress(meta["from_lane"], text, ident)
    rec = _core().receipt_row(ident, to, text, status)
    path = mesh._inbox_path(to)
    if not any(row.get("id") == rec["id"] for row in _core().state_rows(path)):
        mesh._append_line(path, json.dumps(rec))  # record only, like RELAY-ACK; a delivered one is quiet
    meta.pop("receipt_pending")
    _write_json(sending_dir(meta["xfer"], "meta.json"), meta)


def _finish_sender(meta, status, detail):
    """Persist the result before removing its payload and recording the sender's notice."""
    if meta.get("state") in ("delivered", "failed"):
        return False
    meta.update(state=status, detail=(detail or "")[:DETAIL_CAP], finished=time.time())
    if meta["to_lane"] not in PRIVATE_LANES:
        meta["receipt_pending"] = True
    _write_json(sending_dir(meta["xfer"], "meta.json"), meta)
    try:
        os.unlink(sending_dir(meta["xfer"], "payload"))
    except FileNotFoundError:
        pass
    if meta.get("receipt_pending"):
        try:
            _write_sender_receipt(meta)
        except OSError:
            # The durable result remains available to the sender timer.
            _core().log("relay: file transfer %s receipt is pending mailbox storage" % meta["xfer"])
    detail = "".join(c if c.isprintable() else " " for c in str(meta["detail"])[:300])  # it can be the peer's text
    _core().log("relay: file transfer %s %s: %s" % (meta["xfer"], status, detail))
    return True


def push(cfg, client, key, retries):
    """Push a bounded batch. A local storage error delays only the affected transfer."""
    core = _core()
    pushed = 0
    live_enabled = None
    transfers = _sending()
    for x in retries.keys() - set(transfers):
        del retries[x]
    for x in transfers:
        if pushed >= PUSH_PER_ROUND:
            break
        if _storage_wait(retries, x):
            continue
        with core._Lock("files-out"):
            try:
                meta = _meta(x)
                if not meta or meta.get("state") != "sending":
                    continue
                if core.resolve_peer(cfg, meta["to"]) not in cfg["peers"]:
                    _finish_sender(meta, "failed", "fleet %s is no longer a peer in relay.json" % meta["to"])
                    continue
                if meta["to_lane"] == LIVE_INTAKE:
                    if live_enabled is None:
                        live_enabled = _live_enabled(cfg, refresh=True)
                    if not live_enabled:
                        _finish_sender(meta, "failed", LIVE_PAUSED)
                        continue
                path = sending_dir(x, "meta.json")
                before = pushed
                try:
                    if not meta["manifest_sent"]:
                        wid, body = _seal(cfg, key, meta["to"], {"kind": "file-manifest", "xfer": x,
                                                                "from_lane": meta["from_lane"],
                                                                "to_lane": meta["to_lane"],
                                                                "manifest": meta["manifest"]})
                        meta["manifest_sent"] = True
                        meta["wires"] = (meta.get("wires") or [])[-20:] + [wid]
                        meta["last"] = time.time()
                        # The timer retries a manifest if the process stops before the send.
                        _write_json(path, meta)
                        try:
                            client.send(body)
                        except Exception:
                            # A lost reply can also mean the relay accepted it.
                            # Retain the wire ID and retry the same logical transfer.
                            meta["manifest_sent"] = False
                            _write_json(path, meta)
                            raise
                        pushed += 1
                    elif _sendable(meta) is not None:
                        # Verify that progress can be persisted before sending more chunks.
                        _write_json(path, meta)
                    i = _sendable(meta)
                    if i is not None and pushed < PUSH_PER_ROUND:
                        with open(sending_dir(x, "payload"), "rb") as f:
                            while i is not None and pushed < PUSH_PER_ROUND:
                                _, body = _seal(cfg, key, meta["to"], _chunk_inner(meta, i, f))
                                client.send(body)
                                if meta["pending"] and meta["pending"][0] == i:
                                    meta["pending"].pop(0)
                                else:
                                    meta["next"] = i + 1
                                meta["last"] = time.time()
                                pushed += 1
                                i = _sendable(meta)
                    if not meta["pending"] and meta["next"] >= meta["manifest"]["chunks"]:
                        meta["state"] = "sent"
                        _write_json(path, meta)
                    elif pushed != before:
                        _write_json(path, meta)
                except core.RelayHTTPError as exc:
                    if exc.status in (400, 401, 403, 404, 413):
                        _finish_sender(meta, "failed", "refused by the relay before delivery (HTTP %s)" % exc.status)
                    else:
                        if pushed != before:
                            _write_json(path, meta)
                        raise
                except core.RelayError as exc:
                    _finish_sender(meta, "failed", "could not push: %s" % exc)
            except OSError as exc:
                _retry_storage(retries, x, exc)
                continue
            if pushed != before or meta["state"] != "sending":
                retries.pop(x, None)
    return pushed


def _sender_tick(retries):
    """Re-push the manifest of a transfer that went quiet; give up past the round bound."""
    core = _core()
    now = time.time()
    for x in _sending():
        if _storage_wait(retries, x):
            continue
        with core._Lock("files-out"):
            try:
                meta = _meta(x)
                if meta and _tick_sender_transfer(meta, now):
                    retries.pop(x, None)
            except OSError as exc:
                _retry_storage(retries, x, exc)


def _tick_sender_transfer(meta, now):
    """Return whether the timer successfully wrote transfer state."""
    x = meta["xfer"]
    if meta.get("state") in ("delivered", "failed"):
        pending_receipt = bool(meta.get("receipt_pending"))
        if pending_receipt:
            _write_sender_receipt(meta)
        expiry = expire_s()
        if meta["state"] == "delivered" and meta["to_lane"] == LIVE_INTAKE:
            settings = _read_json(os.path.join(mesh.state_dir(), "live-nudge.json"), {})
            days = settings.get("inboxRetentionDays") if isinstance(settings, dict) else None
            days = days if type(days) is int and days > 0 else LIVE_RETENTION_DAYS
            expiry = max(expiry, 86400 * days)
        elif meta["to_lane"] == INBOX_WIRE:  # a receipt can still come in after the sender gave up on the transfer
            expiry = max(expiry, 86400 * LIVE_RETENTION_DAYS)
        if now - meta.get("finished", now) > expiry:
            shutil.rmtree(sending_dir(x), ignore_errors=True)
        return pending_receipt
    stuck = meta.get("state") == "sending" and meta["manifest_sent"] and _sendable(meta) is None
    if not (meta.get("state") == "sent" or stuck) or now - meta.get("last", now) < retry_s():
        return False
    if meta["rounds"] >= max_rounds():
        _finish_sender(meta, "failed", "no answer from fleet %s after %d resend rounds" % (
            meta["to"], meta["rounds"]))
        return True
    meta["rounds"] += 1
    meta["manifest_sent"] = False
    meta["state"] = "sending"
    _write_json(sending_dir(x, "meta.json"), meta)
    _core().log("relay: file transfer %s quiet for %ds: manifest again (round %d)" % (
        x, int(retry_s()), meta["rounds"]))
    return True


def on_nack(cfg, fleet, inner):
    core = _core()
    x = inner.get("xfer")
    if not isinstance(x, str) or not XFER.fullmatch(x):
        return "dropped", "malformed nack"
    with core._Lock("files-out"):
        meta = _meta(x)
        if not meta or core.resolve_peer(cfg, meta.get("to")) != fleet:
            return "dropped", "nack for a transfer this fleet did not send there"
        if meta.get("state") in ("delivered", "failed"):
            return "dup", "transfer already %s" % meta["state"]
        n = meta["manifest"]["chunks"]
        missing = inner.get("missing") if isinstance(inner.get("missing"), list) else []
        # only chunks already sent, and at most a window of them, so one nack never puts more than the window back
        missing = sorted({i for i in missing if type(i) is int and 0 <= i < min(n, meta["next"])})[:window()]
        if type(inner.get("got")) is int and inner["got"] > meta["got"]:
            meta["got"] = min(inner["got"], n)
            meta["rounds"] = 0  # the bound is on rounds without progress, so a big transfer survives many losses
            meta["last"] = time.time()
        if not missing and not inner.get("manifest"):  # nothing sent is lost: a count report, not a round
            _write_json(sending_dir(x, "meta.json"), meta)
            return "progress", "%d chunks held" % meta["got"]
        if meta["rounds"] >= max_rounds():
            _finish_sender(meta, "failed", "fleet %s still misses %d chunks after %d resend rounds" % (
                fleet, len(missing), meta["rounds"]))
            return "failed", "round bound"
        meta["rounds"] += 1
        if inner.get("manifest"):
            meta["manifest_sent"] = False
        meta["pending"] = sorted(set(meta["pending"]) | set(missing))
        meta["state"] = "sending"
        meta["last"] = time.time()
        _write_json(sending_dir(x, "meta.json"), meta)
    _core().log("relay: file transfer %s: %s asks for %d chunks again (round %d)" % (x, fleet, len(missing),
                                                                                 meta["rounds"]))
    return "resend", "%d chunks" % len(missing)


def on_progress(cfg, fleet, inner):
    """file-progress {xfer, got}: the receiver holds `got` distinct chunks. Opens the window; never a resend round."""
    core = _core()
    x, got = inner.get("xfer"), inner.get("got")
    if not isinstance(x, str) or not XFER.fullmatch(x) or type(got) is not int:
        return "dropped", "malformed progress"
    with core._Lock("files-out"):
        meta = _meta(x)
        if not meta or core.resolve_peer(cfg, meta.get("to")) != fleet:
            return "dropped", "progress for a transfer this fleet did not send there"
        if meta.get("state") in ("delivered", "failed"):
            return "dup", "transfer already %s" % meta["state"]
        if got > meta["got"]:  # only real progress resets the quiet clock and the round bound
            meta["got"] = min(got, meta["manifest"]["chunks"])
            meta["rounds"] = 0
            meta["last"] = time.time()
            _write_json(sending_dir(x, "meta.json"), meta)
    return "progress", "%d chunks held" % meta["got"]


def on_file_ack(cfg, fleet, inner):
    core = _core()
    x, status = inner.get("xfer"), inner.get("status")
    if not isinstance(x, str) or not XFER.fullmatch(x) or status not in ("delivered", "refused"):
        return "dropped", "malformed file ack"
    with core._Lock("files-out"):
        meta = _meta(x)
        if not meta or core.resolve_peer(cfg, meta.get("to")) != fleet:
            return "dropped", "file ack for a transfer this fleet did not send there"
        detail = inner.get("detail") if isinstance(inner.get("detail"), str) else ""
        if status == "refused":
            meta["refused"] = True  # the peer said no: it does not have this copy, and it is not merely silent
        elif meta.get("to_lane") == INBOX_WIRE and meta["state"] == "failed":
            meta["state"] = "delivered"
            _write_json(sending_dir(x, "meta.json"), meta)
            return "acked", "late receipt"
        done = _finish_sender(meta, "delivered" if status == "delivered" else "failed", detail)
    return ("acked" if done else "dup"), status


def send_routed_items():
    """Give account routing its turn in a pump round. A fault there never stops the relay."""
    try:
        if os.path.isdir(os.path.join(mesh.state_dir(), "account-routing", "out")):
            _routing().send_waiting()
    except Exception as exc:
        _core().log("relay: routed mail and chat will be tried again (%s)" % type(exc).__name__)


def stop_transfer(xfer, detail):
    """Send no more of a transfer. A receipt that still arrives is recorded."""
    with _core()._Lock("files-out"):
        meta = _meta(xfer)
        if meta:
            _finish_sender(meta, "failed", detail)


def stop_transfers_to(names, detail):
    """stop_transfer for each unfinished transfer to one of these fleets; how many there were."""
    stopped = 0
    for x in _sending():
        meta = _meta(x)
        if meta and meta["to"] in names and meta["state"] in ("sending", "sent"):
            stop_transfer(x, detail)
            stopped += 1
    return stopped


def on_refused_wire(fleet, of, detail, cfg=None):
    """A plain RELAY ack refusing one of our manifest envelopes (an older kit, or a stale envelope): fail it."""
    core = _core()
    read_error = None
    for x in _sending():
        try:
            meta = _meta(x)
        except core.LocalStateError as exc:
            read_error = exc
            continue
        if meta and (core.resolve_peer(cfg, meta.get("to")) if cfg else meta.get("to")) == fleet and of in (meta.get("wires") or []):
            with core._Lock("files-out"):
                meta = _meta(x)
                _finish_sender(meta, "failed", detail or "refused by fleet %s" % fleet)
            return True
    if read_error is not None:
        raise read_error
    return False


# ---------------------------------------------------------------- receiver

def _queue(cfg, fleet, inner, *, item_id=None):
    """A small control item (file-nack, file-ack) for `fleet`, through the ordinary outbox."""
    core = _core()
    if item_id and any(item.get("id") == item_id for _, item in core.read_items()):
        return
    with core.publishing(cfg, fleet):
        core._append_item(dict(inner, id=item_id or secrets.token_hex(16), **{
            "from": cfg["self"]["name"], "to": fleet, "ts": int(time.time())}))


def _ack_file(cfg, fleet, x, status, detail, *, once=False):
    item_id = None
    if once:
        key = "file-ack:%s:%s:%s:%s" % (cfg["self"]["name"], fleet, x, status)
        item_id = hashlib.sha256(key.encode("ascii")).hexdigest()[:32]
    _queue(cfg, fleet, {"kind": "file-ack", "xfer": x, "status": status, "detail": (detail or "")[:DETAIL_CAP]},
           item_id=item_id)


def _done_record(fleet, x):
    def valid(row):
        return (isinstance(row.get("xfer"), str) and row.get("status") in ("delivered", "refused")
                and isinstance(row.get("detail"), str))

    return next((row for row in _core().state_rows(incoming_dir(fleet, "done.jsonl"), valid)
                 if row["xfer"] == x), None)


def _record_done(fleet, x, status, detail):
    mesh._append_line(incoming_dir(fleet, "done.jsonl"), json.dumps(
        {"xfer": x, "status": status, "detail": (detail or "")[:DETAIL_CAP], "at": mesh.now()}))


def _partials(fleet):
    try:
        return [n for n in os.listdir(incoming_dir(fleet)) if XFER.fullmatch(n)]
    except FileNotFoundError:
        return []


def _have(fleet, x):
    try:
        return {int(n) for n in os.listdir(incoming_dir(fleet, x, "c")) if n.isdigit()}
    except FileNotFoundError:
        return set()


def _report_every(manifest):
    """How often to send file-progress: the sender's ask (a quarter of its window), kept within 16..PROGRESS_EVERY."""
    r = manifest.get("report")
    return max(16, min(PROGRESS_EVERY, r)) if type(r) is int else PROGRESS_EVERY


def _missing(fleet, x, upto):
    have = _have(fleet, x)
    return [i for i in range(upto) if i not in have][:NACK_LIST_MAX], len(have)


def _refuse(cfg, fleet, x, detail):
    _record_done(fleet, x, "refused", detail)
    shutil.rmtree(incoming_dir(fleet, x), ignore_errors=True)
    shutil.rmtree(os.path.join(drop_dir(cfg), ".staging", fleet, x), ignore_errors=True)
    _ack_file(cfg, fleet, x, "refused", detail, once=True)
    _core().log("relay: refused file transfer %s from %s: %s" % (x, fleet, detail))
    return "refused", detail


def refuse_storage(cfg, fleet, x, detail):
    """Report a terminal storage error even when the transfer directory is unwritable."""
    if not isinstance(x, str) or not XFER.fullmatch(x):
        return False
    with _core()._Lock("files-in-%s" % fleet):
        try:
            done = _done_record(fleet, x)
            if not done:
                _record_done(fleet, x, "refused", detail)
        except _core().LocalStateError:
            raise
        except OSError:
            done = None
        _ack_file(cfg, fleet, x, done["status"] if done else "refused", done["detail"] if done else detail, once=True)
        shutil.rmtree(incoming_dir(fleet, x), ignore_errors=True)
    return True


def _read_chunk(fleet, x, i, keep):
    path = incoming_dir(fleet, x, "c", str(i))
    with open(path, "rb") as f:
        data = f.read()
    # Ordinary files use one copy's worth of disk as on main. On failure
    # the incomplete stage is removed and the receiver asks for consumed chunks.
    if not keep:
        os.unlink(path)
    return data


def _valid_capability(record):
    return (type(record.get("version")) is int and record["version"] >= 1
            and type(record.get("permitted")) is bool
            and isinstance(record.get("generation"), str) and XFER.fullmatch(record["generation"])
            and type(record.get("revision", 0)) is int and record.get("revision", 0) >= 0)


def peer_live_capability(fleet):
    return _read_json(_core().relay_dir("live-capabilities", fleet), required_object=True,
                      valid=_valid_capability)


def _valid_advertisement(record):
    return (isinstance(record.get("policy"), dict)
            and isinstance(record.get("generation"), str) and XFER.fullmatch(record["generation"])
            and type(record.get("attempts")) is int and record["attempts"] >= 0
            and type(record.get("revision")) is int and record["revision"] >= 0
            and type(record.get("next_at")) in (int, float) and math.isfinite(record["next_at"]))


CAL_EVENTS_FILE = "cal-events.jsonl"  # the calendar forward's one file (#651, fleet_calendar_forward.FILE_NAME)

CAL_EVENTS_MAX_LINES = 5000  # what the sender puts in one file at most (fleet_calendar_forward.LINES_MAX)
CAL_EVENTS_MAX_LINE = 8192  # bytes, newline included (fleet_calendar_ingest.MAX_LINE)
CAL_EVENTS_MAX_BYTES = CAL_EVENTS_MAX_LINES * CAL_EVENTS_MAX_LINE


def _is_calendar(lane, manifest):
    """Whether a checked manifest has the calendar forward's exact shape: one cal-events.jsonl, to INBOX (#993)."""
    files = manifest["files"]
    return (lane == _core().CALENDAR_LANE and len(files) == 1 and files[0]["name"] == CAL_EVENTS_FILE
            and files[0]["size"] <= CAL_EVENTS_MAX_BYTES)


def _unique_keys(pairs):
    keys = dict(pairs)
    if len(keys) != len(pairs):
        raise ValueError("repeated key")  # the JSON parser would drop all but the last, unseen
    return keys


def _calendar_problem(path, fleet):
    """Why the assembled file at `path` is not calendar records from `fleet`, or None (#993). The same check ingest runs
    (fleet_calendar_ingest.validate), on every line, before any lane can see the file. Names no value of a record."""
    n = 0
    with open(path, "rb") as f:
        while True:
            raw = f.readline(CAL_EVENTS_MAX_LINE + 1)
            if not raw:
                return None if n else "the file holds no record"
            n += 1
            if n > CAL_EVENTS_MAX_LINES:
                return "more than %d records" % CAL_EVENTS_MAX_LINES
            try:
                import fleet_calendar_ingest as ingest
                if len(raw) > CAL_EVENTS_MAX_LINE:
                    return "line %d: longer than %d bytes" % (n, CAL_EVENTS_MAX_LINE)
                try:
                    rec = json.loads(raw.decode("utf-8"), object_pairs_hook=_unique_keys)
                except (ValueError, RecursionError):
                    return "line %d: not a JSON record" % n
                try:
                    ingest.validate(rec, fleet)
                except ingest.Refused as e:
                    return "line %d: %s" % (n, "".join(c if c.isprintable() else " " for c in str(e)))
            except Exception as e:  # noqa: BLE001 - a line that can't be checked is a line that does not pass
                return "line %d: could not be checked (%s)" % (n, type(e).__name__)


def _calendar_refusal(cfg, fleet, why):
    return "personal fleet %s takes no automatic forwarding from company fleet %s but calendar records: %s" % (
        cfg["self"]["name"], fleet, why)


def refused_transfer(fleet, x):
    """Why transfer x from `fleet` was refused here, or None when it was not (or has not finished)."""
    done = _done_record(fleet, x)
    return done["detail"] if done and done["status"] == "refused" else None


def _auto_forward(lane, manifest):
    """True for a transfer a box sends by itself (#577): a live call transcript, a routed mail or chat item, or the
    calendar forward's cal-events.jsonl."""
    return (lane in (LIVE_INTAKE, INBOX_INTAKE)
            or any(f.get("name", "").rsplit("/", 1)[-1] == CAL_EVENTS_FILE for f in manifest.get("files") or []))


def live_permitted(cfg, fleet):
    """Whether this fleet tells peer `fleet` it takes live call transcripts: files on, LIVE-INTAKE on its allow list,
    and not refused as automatic forwarding from a company peer into a personal fleet (#577)."""
    peer = cfg["peers"][fleet]
    return bool(peer["files"] and LIVE_INTAKE in peer["allow"] and not _core().auto_forward_refusal(cfg, fleet))


def advertise_live_intake(cfg):
    core = _core()
    now = time.time()
    for fleet, peer in cfg["peers"].items():
        path = core.relay_dir("live-advertised", fleet)
        permitted = live_permitted(cfg, fleet)
        policy = {"version": LIVE_CAPABILITY, "permitted": permitted, "key": peer["pub"].hex()}
        try:
            if not permitted and not os.path.exists(path):
                continue
            with core._Lock("live-advertise-%s" % fleet):
                previous = _read_json(path, required_object=True, valid=_valid_advertisement) or {}
                if previous.get("policy") != policy:
                    previous = {"policy": policy, "generation": secrets.token_hex(16), "attempts": 0,
                                "revision": max(time.time_ns(), previous.get("revision", 0) + 1), "next_at": now}
                attempts = previous["attempts"]
                if now < previous["next_at"] or attempts > len(LIVE_ADVERTISE_RETRIES_S):
                    continue
                previous["attempts"] += 1
                if attempts < len(LIVE_ADVERTISE_RETRIES_S):
                    previous["next_at"] = now + LIVE_ADVERTISE_RETRIES_S[attempts]
                _write_json(path, previous)
                _queue(cfg, fleet, {"kind": "live-intake-capability", "version": LIVE_CAPABILITY,
                                    "permitted": permitted, "generation": previous["generation"],
                                    "revision": previous["revision"]})
        except Exception as exc:
            _core().log("relay: could not advertise live intake to %s (%s)" % (fleet, type(exc).__name__))


def _live_enabled(cfg, refresh=False):
    if "_live_enabled" not in cfg:
        return inbox_enabled()
    if refresh or cfg["_live_enabled"] is None:
        cfg["_live_enabled"] = inbox_enabled()
    return cfg["_live_enabled"]


def _live_replacement(cfg, fleet, path, final):
    from listen_sources.live_intake import read_snapshot, validate

    rows = read_snapshot(Path(path))
    call_id = validate(rows)
    replaced = []
    drops = list(live_drops(cfg, fleet))
    for folder in drops:
        if folder == final:
            continue
        try:
            old = read_snapshot(Path(folder) / LIVE_TRANSCRIPT)
            if old[0].get("call_id") != call_id:
                continue
            validate(old)
        except (OSError, ValueError, RecursionError):
            continue
        prefix = min(len(old), len(rows))
        if rows[:prefix] != old[:prefix]:
            raise ValueError("live transcript conflicts with unread snapshot")
        if len(rows) <= len(old):
            return False, []
        replaced.append(folder)
    if not replaced and final not in drops and len(drops) >= LIVE_MAX_DROPS:
        raise OverflowError("live transcript backlog is full")
    return True, replaced


def live_drop_root(cfg, fleet):
    return os.path.join(drop_dir(cfg), ".live-intake", fleet)


def live_drops(cfg, fleet):
    root = live_drop_root(cfg, fleet)
    try:
        names = os.listdir(root)
    except FileNotFoundError:
        return
    for name in names:
        if XFER.fullmatch(name) and os.path.isdir(os.path.join(root, name)):
            yield os.path.join(root, name)


def finish_live_drop(cfg, fleet, x, stored, detail=None):
    """Acknowledge a live snapshot after the collector has durably applied or rejected it."""
    done = _done_record(fleet, x)
    if done is not None:
        # A replayed manifest can recover a receipt if the outbox write failed.
        return done["status"], done.get("detail")
    status = "delivered" if stored else "refused"
    detail = detail or ("stored by live intake" if stored else "invalid live transcript content")
    _record_done(fleet, x, status, detail)
    _ack_file(cfg, fleet, x, status, detail)
    return status, detail


def _staged_live(cfg, fleet, x):
    return os.path.isdir(os.path.join(live_drop_root(cfg, fleet), x))


def _try_complete(cfg, fleet, x):
    """Retry one transfer's completion independently on the receiver timer."""
    path = incoming_dir(fleet, x, "meta.json")
    rec = _incoming_meta(fleet, x)
    core = _core()
    stage = os.path.join(drop_dir(cfg), ".staging", fleet, x)
    done = None
    try:
        done = _done_record(fleet, x)
        if rec and time.time() < rec.get("retry_at", 0):
            return None
        if done:
            return _finish_incoming(cfg, fleet, x, done["status"], done["detail"], rec)
        if rec:
            return _complete(cfg, fleet, x)
    except OSError as exc:
        shutil.rmtree(stage, ignore_errors=True)
        final = os.path.join(drop_dir(cfg), fleet, x)
        if core.permanent_storage_error(exc) and not done and not os.path.isdir(final):
            return _refuse(cfg, fleet, x, "local file cannot be stored (%s)" % exc.strerror)
        if not rec:
            raise
        if not rec.get("failures"):
            _core().log("relay: held file transfer %s from %s for storage retry (%s)" % (x, fleet, type(exc).__name__))
        # Completion may already have queued a receipt before the mailbox failed.
        rec = _incoming_meta(fleet, x) or rec
        core.storage_backoff(rec, time.time())
        _write_json(path, rec)
        return "partial", "waiting for local file storage"
    except (KeyError, TypeError, ValueError) as exc:
        shutil.rmtree(stage, ignore_errors=True)
        raise core.LocalStateError("invalid file completion state") from exc
    except Exception:
        shutil.rmtree(stage, ignore_errors=True)
        raise


def _remember_drop(root):
    """Keep custom receive paths available to senders with a different environment or a later config."""
    core = _core()
    root = os.path.abspath(root)
    if root == os.path.abspath(core.relay_dir("files")):
        return
    path = core.relay_dir("drop-roots.json")
    with core._Lock("drop-roots"):
        try:
            with open(path) as f:
                roots = json.load(f)
        except FileNotFoundError:
            roots = []
        if root not in roots:
            _write_json(path, roots + [root])


def _complete(cfg, fleet, x):
    """Assemble, verify and drop a transfer whose manifest and chunks are all here. Caller holds the lock."""
    rec = _incoming_meta(fleet, x)
    if not rec:
        return None
    m = rec["manifest"]
    root = drop_dir(cfg)
    _remember_drop(root)
    stage = os.path.join(root, ".staging", fleet, x)
    inbox = rec["to_lane"] == INBOX_WIRE
    private = rec["to_lane"] == LIVE_INTAKE
    target_dir = live_drop_root(cfg, fleet) if private else os.path.join(root, fleet)
    final = os.path.join(target_dir, x)
    if os.path.isdir(final):
        if private:
            shutil.rmtree(incoming_dir(fleet, x), ignore_errors=True)
            return "partial", "waiting for live intake"
        info = _read_json(os.path.join(final, ".relay-manifest.json"), required_object=True)
        if info:
            return _finish_ordinary_drop(cfg, fleet, x, rec, root, final, info, replay=True)
    have = _have(fleet, x)
    if any(i not in have for i in range(m["chunks"])):
        if rec.get("got") != len(have):
            rec["got"] = len(have)
            _write_json(incoming_dir(fleet, x, "meta.json"), rec)
        return None
    shutil.rmtree(stage, ignore_errors=True)
    if private and not _live_enabled(cfg, refresh=True):
        return _refuse(cfg, fleet, x, LIVE_PAUSED)
    if inbox and not _routing().enabled():
        return _refuse(cfg, fleet, x, _routing().OFF)
    for directory in (root, os.path.join(root, ".staging"), os.path.dirname(stage), stage):
        os.makedirs(directory, mode=0o700, exist_ok=True)
    # Stream the chunks into the staged files, one chunk in memory at a time, hashing each file and the whole.
    # The staging dir is outside <drop>/<fleet>/, so a mismatch found here never shows a lane anything.
    whole, size, bad = hashlib.sha256(), 0, None
    chunks = (_read_chunk(fleet, x, i, keep=private or inbox) for i in range(m["chunks"]))
    buf = b""
    for f in m["files"]:
        parent = stage
        parts = f["name"].split("/")
        for component in parts[:-1]:
            parent = os.path.join(parent, component)
            os.makedirs(parent, mode=0o700, exist_ok=True)
        path = os.path.join(parent, parts[-1])
        h, need = hashlib.sha256(), f["size"]
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "wb") as out:
            while need:
                if not buf:
                    buf = next(chunks, b"")
                    if not buf:
                        break
                take, buf = buf[:need], buf[need:]
                out.write(take)
                h.update(take)
                whole.update(take)
                size += len(take)
                need -= len(take)
            out.flush()
            os.fsync(out.fileno())
        if need or h.hexdigest() != f["sha256"]:
            bad = bad or "file %s hash does not match the manifest" % f["name"]
    for rest in [buf] + list(chunks):
        whole.update(rest)
        size += len(rest)
    if size != m["size"] or whole.hexdigest() != m["sha256"]:
        bad = "payload hash or size does not match the manifest"
    if bad:
        shutil.rmtree(stage, ignore_errors=True)
        return _refuse(cfg, fleet, x, bad)
    # Let past the gate as the calendar forward, or begun under `on` and finished under `calendar`: records only (#993).
    if rec.get("calendar_only") or (_core().calendar_only(cfg, fleet) and _auto_forward(rec["to_lane"], m)):
        why = (_calendar_problem(os.path.join(stage, CAL_EVENTS_FILE), fleet) if _is_calendar(rec["to_lane"], m)
               else "not one %s to %s" % (CAL_EVENTS_FILE, _core().CALENDAR_LANE))
        if why:
            shutil.rmtree(stage, ignore_errors=True)
            return _refuse(cfg, fleet, x, _calendar_refusal(cfg, fleet, why))
    if inbox:
        stored = _core().ref(fleet)  # local only: the refusal below goes to the peer, so it names the plain fleet
        try:
            _routing().store(stored, x, os.path.join(stage, INBOX_ITEM))
        except ValueError as exc:
            return _refuse(cfg, fleet, x, str(exc).replace(stored, fleet))
        finally:
            shutil.rmtree(stage, ignore_errors=True)
        _record_done(fleet, x, "delivered", "stored for INBOX")
        return _finish_incoming(cfg, fleet, x, "delivered", "stored for INBOX", rec)
    info = {"xfer": x, "from": fleet, "from_lane": rec["from_lane"], "to_lane": rec["to_lane"],
            "files": m["files"], "size": m["size"], "sha256": m["sha256"], "at": mesh.now()}
    manifest_path = os.path.join(stage, ".relay-manifest.json")
    with _receipt_lock():
        _write_bytes(manifest_path, json.dumps(info, sort_keys=True).encode("utf-8"))
    if private:
        os.makedirs(os.path.dirname(target_dir), mode=0o700, exist_ok=True)
    os.makedirs(target_dir, mode=0o700, exist_ok=True)
    keep, replaced = True, []
    if private:
        try:
            keep, replaced = _live_replacement(cfg, fleet, os.path.join(stage, LIVE_TRANSCRIPT), final)
        except (ValueError, OverflowError) as exc:
            shutil.rmtree(stage, ignore_errors=True)
            return _refuse(cfg, fleet, x, str(exc))
    if not keep:
        shutil.rmtree(stage, ignore_errors=True)
        return _refuse(cfg, fleet, x, "superseded by a newer live transcript")
    if os.path.exists(final):
        shutil.rmtree(stage, ignore_errors=True)
    else:
        with _receipt_lock():
            os.rename(stage, final)
    for folder in replaced:
        finish_live_drop(cfg, fleet, os.path.basename(folder), False, "superseded by a newer live transcript")
        shutil.rmtree(folder)
    if private:
        shutil.rmtree(incoming_dir(fleet, x), ignore_errors=True)
        return "partial", "waiting for live intake"
    return _finish_ordinary_drop(cfg, fleet, x, rec, root, final, info)


def _finish_incoming(cfg, fleet, x, status, detail, rec):
    # Queue the sender's receipt independently from the receiving lane's inbox.
    # The partial record survives until the local notice is durable as well.
    if not rec or not rec.get("receipt_queued"):
        _ack_file(cfg, fleet, x, status, detail, once=True)
    if status == "delivered" and rec and rec["to_lane"] not in PRIVATE_LANES:
        final = os.path.join(drop_dir(cfg), fleet, x)
        sender = "%s@%s" % (rec["from_lane"], _core().sender_ref(fleet))
        note = _core().inbound_tag(cfg, fleet) + "RELAY-FILE %s from %s: %s in %s" % (x, sender, detail, final)
        res = mesh.deliver(sender, rec["to_lane"], note, message_id="relay-file-%s-%s" % (_core().ref(fleet), x))
        _core().log("relay: dropped file transfer %s from %s@%s in %s (%s)" % (x, rec["from_lane"], fleet, final, res))
    shutil.rmtree(incoming_dir(fleet, x), ignore_errors=True)
    return status, detail


def _finish_ordinary_drop(cfg, fleet, x, rec, root, final, info, replay=False):
    index = os.path.join(root, "index.jsonl")
    if not replay or not any(row.get("path") == final for row in _core().state_rows(index)):
        mesh._append_line(index, json.dumps(dict(info, path=final)))
    detail = "%d files, %d bytes, sha256 %s" % (len(info["files"]), info["size"], info["sha256"][:16])
    _record_done(fleet, x, "delivered", detail)
    return _finish_incoming(cfg, fleet, x, "delivered", detail, rec)


def _on_manifest(cfg, fleet, inner):
    x = inner.get("xfer")
    done = _done_record(fleet, x)
    if done:  # A fresh manifest after cleanup requests the receipt again.
        if os.path.isdir(incoming_dir(fleet, x)):
            _try_complete(cfg, fleet, x)
        else:
            _ack_file(cfg, fleet, x, done["status"], done["detail"])
        return "dup", "already %s" % done["status"]
    peer = cfg["peers"][fleet]
    lane, from_lane = inner.get("to_lane"), inner.get("from_lane")
    inbox = lane == INBOX_WIRE
    try:
        if not inbox:
            mesh._check_name(lane)
        mesh._check_name(from_lane)
        check_manifest(inner.get("manifest"))
    except ValueError as e:
        return _refuse(cfg, fleet, x, "refused by fleet %s: %s" % (cfg["self"]["name"], e))
    if lane == LIVE_INTAKE:
        files = inner["manifest"]["files"]
        if (len(files) != 1 or files[0]["name"] != LIVE_TRANSCRIPT
                or files[0]["size"] > LIVE_MAX_BYTES):
            return _refuse(cfg, fleet, x, "invalid live transcript name, count or size")
    if inbox:
        lane, files = INBOX_INTAKE, inner["manifest"]["files"]
        if len(files) != 1 or files[0]["name"] != INBOX_ITEM or files[0]["size"] > INBOX_MAX_BYTES:
            return _refuse(cfg, fleet, x, "invalid mail or chat item name, count or size")
    elif lane.upper() == INBOX_INTAKE:
        return _refuse(cfg, fleet, x, "%s takes mail and chat from account routing only" % INBOX_INTAKE)
    calendar = _core().calendar_only(cfg, fleet) and _is_calendar(lane, inner["manifest"])
    if not calendar and _auto_forward(lane, inner["manifest"]) and _core().auto_forward_refusal(cfg, fleet):
        return _refuse(cfg, fleet, x, _core().auto_forward_refusal(cfg, fleet))
    if not peer.get("files", True):
        return _refuse(cfg, fleet, x, "fleet %s does not take files from fleet %s (relay.json peers.%s.files; "
                       "turn it on there with: fleet relay peer %s --files on)" % (
                           cfg["self"]["name"], fleet, fleet, fleet))
    if not calendar and lane not in peer["allow"]:
        return _refuse(cfg, fleet, x, "%s is not on fleet %s's allowlist for fleet %s" % (
            lane, cfg["self"]["name"], fleet))
    if lane == LIVE_INTAKE and not _live_enabled(cfg):
        return _refuse(cfg, fleet, x, LIVE_PAUSED)
    if inbox and not _routing().enabled():
        return _refuse(cfg, fleet, x, _routing().OFF)
    if lane == LIVE_INTAKE and _staged_live(cfg, fleet, x):
        return "partial", "waiting for live intake"
    path = incoming_dir(fleet, x, "meta.json")
    rec = _incoming_meta(fleet, x)
    if rec is None:
        others = [p for p in _partials(fleet) if p != x and os.path.exists(incoming_dir(fleet, p, "meta.json"))]
        if len(others) >= MAX_PARTIALS:
            return _refuse(cfg, fleet, x, "fleet %s already has %d transfers from %s in flight" % (
                cfg["self"]["name"], len(others), fleet))
        now = time.time()
        have = _have(fleet, x)
        for i in [i for i in have if i >= inner["manifest"]["chunks"]]:
            os.unlink(incoming_dir(fleet, x, "c", str(i)))
            have.discard(i)
        rec = {"xfer": x, "from_lane": from_lane, "to_lane": INBOX_WIRE if inbox else lane, "manifest": inner["manifest"],
               "progress": now, "nacked": 0, "got": len(have)}
        if calendar:
            rec["calendar_only"] = True  # checked line by line in _complete, whatever the setting says by then
        _make_private_incoming(fleet, x)
        _write_json(path, rec)
        try:
            os.unlink(incoming_dir(fleet, x, "asked"))
        except FileNotFoundError:
            pass
    else:
        # the sender went quiet and sent the manifest again: tell it what is missing right away
        missing, got = _missing(fleet, x, rec["manifest"]["chunks"])
        rec["got"] = got
        if missing:
            rec["nacked"] = time.time()
            _write_json(path, rec)
            _queue(cfg, fleet, {"kind": "file-nack", "xfer": x, "missing": missing, "got": got})
    done = _try_complete(cfg, fleet, x) if rec["got"] >= rec["manifest"]["chunks"] else None
    if done:
        return done
    return "partial", "manifest for %d chunks" % rec["manifest"]["chunks"]


def _make_private_incoming(fleet, x):
    for directory in (_core().relay_dir("incoming"), incoming_dir(fleet), incoming_dir(fleet, x)):
        os.makedirs(directory, mode=0o700, exist_ok=True)


def _on_chunk(cfg, fleet, inner):
    x, i, n, data = inner.get("xfer"), inner.get("i"), inner.get("n"), inner.get("data")
    if type(i) is not int or type(n) is not int or not 0 <= i < n or not isinstance(data, str):
        return "dropped", "malformed chunk"
    if _done_record(fleet, x):
        return "dup", "transfer already finished"
    if _staged_live(cfg, fleet, x):
        return "partial", "waiting for live intake"
    rec = _incoming_meta(fleet, x)
    if (inner.get("live") is True or (rec and rec["to_lane"] == LIVE_INTAKE)) and not _live_enabled(cfg):
        return _refuse(cfg, fleet, x, LIVE_PAUSED)
    if inner.get("live") is True and _core().auto_forward_refusal(cfg, fleet):
        return _refuse(cfg, fleet, x, _core().auto_forward_refusal(cfg, fleet))
    if (rec is None and "live" not in inner and LIVE_INTAKE in cfg["peers"][fleet]["allow"]
            and not _live_enabled(cfg)):
        # An older sender did not label its chunks. Wait for a manifest before accepting any bytes.
        asked = incoming_dir(fleet, x, "asked")
        if not os.path.exists(asked) and (x in _partials(fleet) or len(_partials(fleet)) < MAX_PARTIALS):
            _make_private_incoming(fleet, x)
            _queue(cfg, fleet, {"kind": "file-nack", "xfer": x, "missing": [], "manifest": True})
            _write_json(asked, {"at": time.time()})
        return "partial", "waiting for manifest to classify transfer"
    if rec is None:
        if not cfg["peers"][fleet].get("files", True):
            return "dropped", "files are off for fleet %s" % fleet
        if n > max(1, max_bytes() // CHUNK) or (x not in _partials(fleet)
                                                and len(_partials(fleet)) >= MAX_PARTIALS):
            return "dropped", "chunk for an unknown transfer over the bound"
    elif n != rec["manifest"]["chunks"]:
        return "dropped", "chunk count does not match the manifest"
    try:
        raw = base64.b64decode(data, validate=True)
    except ValueError:
        return "dropped", "chunk data is not base64"
    if len(raw) > CHUNK:
        return "dropped", "chunk is over the chunk size"
    path = incoming_dir(fleet, x, "c", str(i))
    if os.path.exists(path):
        if rec:
            result = _try_complete(cfg, fleet, x)
            if result:
                return result
        return "dup", "chunk %d already here" % i
    _make_private_incoming(fleet, x)
    _write_bytes(path, raw)
    if rec is not None:
        rec["progress"] = time.time()
        rec["got"] = rec.get("got", 0) + 1
        _write_json(incoming_dir(fleet, x, "meta.json"), rec)
        if rec["got"] >= n:
            done = _try_complete(cfg, fleet, x)
            if done:
                return done
        elif rec["got"] % _report_every(rec["manifest"]) == 0:
            _queue(cfg, fleet, {"kind": "file-progress", "xfer": x, "got": rec["got"]})
    else:
        os.utime(incoming_dir(fleet, x), None)
    return "partial", "chunk %d of %d" % (i + 1, n)


def on_item(cfg, fleet, wid, inner):
    """Handle one opened file-* item from `fleet`. Returns (status, detail); never raises on peer input."""
    core = _core()
    kind = inner.get("kind")
    if kind == "live-intake-capability":
        version, permitted = inner.get("version"), inner.get("permitted")
        generation = inner.get("generation")
        revision = inner.get("revision", 0)
        if (type(version) is not int or version < 1 or type(permitted) is not bool
                or not isinstance(generation, str) or not XFER.fullmatch(generation)
                or type(revision) is not int or revision < 0):
            return "dropped", "malformed live intake capability"
        with core._Lock("live-capability-%s" % fleet):
            path = core.relay_dir("live-capabilities", fleet)
            value = {"version": version, "permitted": permitted, "generation": generation}
            if revision:
                value["revision"] = revision
            previous = peer_live_capability(fleet) or {}
            if value != previous and revision >= previous.get("revision", 0):
                _write_json(path, value)
        return "acked", "live intake capability recorded"
    if kind == "file-nack":
        return on_nack(cfg, fleet, inner)
    if kind == "file-ack":
        return on_file_ack(cfg, fleet, inner)
    if kind == "file-progress":
        return on_progress(cfg, fleet, inner)
    x = inner.get("xfer")
    if not isinstance(x, str) or not XFER.fullmatch(x):
        return "dropped", "malformed transfer id"
    with core._Lock("files-in-%s" % fleet):
        # An early storage error is held by the relay; completion has its own timer.
        if kind == "file-manifest":
            return _on_manifest(cfg, fleet, inner)
        return _on_chunk(cfg, fleet, inner)


def _tick_partial(cfg, fleet, x, now):
    done = _done_record(fleet, x)
    if done:
        _try_complete(cfg, fleet, x)
        return
    path = incoming_dir(fleet, x, "meta.json")
    rec = _incoming_meta(fleet, x)
    # A process killed during assembly can leave an incomplete stage and
    # already-consumed chunks. Recover the space before asking for those chunks.
    shutil.rmtree(os.path.join(drop_dir(cfg), ".staging", fleet, x), ignore_errors=True)
    if rec is None:  # chunks with no manifest yet
        try:
            age = now - os.stat(incoming_dir(fleet, x)).st_mtime
        except FileNotFoundError:
            return
        if age > expire_s():
            shutil.rmtree(incoming_dir(fleet, x), ignore_errors=True)
        elif age > nack_s() and not os.path.exists(incoming_dir(fleet, x, "asked")):
            _write_json(incoming_dir(fleet, x, "asked"), {"at": now})
            _queue(cfg, fleet, {"kind": "file-nack", "xfer": x, "missing": [], "manifest": True})
        return
    if rec["to_lane"] == LIVE_INTAKE and not _live_enabled(cfg):
        _refuse(cfg, fleet, x, LIVE_PAUSED)
        return
    if rec["to_lane"] != LIVE_INTAKE and os.path.isdir(os.path.join(drop_dir(cfg), fleet, x)):
        _try_complete(cfg, fleet, x)
        return
    quiet = now - max(rec.get("progress", now), rec.get("nacked", 0))
    if now - rec.get("progress", now) > expire_s():
        _refuse(cfg, fleet, x, "no progress for %ds; partial transfer dropped" % int(expire_s()))
        return
    if not rec.get("failures") and quiet < nack_s():
        return
    if now < rec.get("retry_at", 0):
        return
    n = rec["manifest"]["chunks"]
    # every index not here, the tail included (a lost last chunk has nothing after it to show the gap);
    # the sender drops the ones it has not sent yet, and with nothing left it takes this as a count report
    missing, got = _missing(fleet, x, n)
    rec["got"] = got
    if got >= n:
        _try_complete(cfg, fleet, x)
        return
    rec["nacked"] = now
    _write_json(path, rec)
    _queue(cfg, fleet, {"kind": "file-nack", "xfer": x, "missing": missing, "got": got})
    _core().log("relay: file transfer %s from %s: quiet, asked for chunks not yet here (%d held of %d)" % (
        x, fleet, got, n))


def _receiver_tick(cfg):
    core = _core()
    now = time.time()
    for fleet in cfg["peers"]:
        with core._Lock("files-in-%s" % fleet):
            try:
                for path in live_drops(cfg, fleet):
                    try:
                        st = os.stat(path)
                        if now - min(st.st_mtime, st.st_ctime) > LIVE_RETENTION_DAYS * 86400:
                            shutil.rmtree(path)
                    except FileNotFoundError:
                        pass
            except OSError as exc:
                _core().log("relay: could not expire live drops from %s (%s)" % (fleet, type(exc).__name__))
            try:
                partials = _partials(fleet)
            except OSError as exc:
                _core().log("relay: could not scan partial transfers from %s (%s)" % (fleet, type(exc).__name__))
                continue
            for x in partials:
                try:
                    _tick_partial(cfg, fleet, x, now)
                except OSError as exc:
                    _core().log("relay: could not maintain file transfer %s from %s (%s)" % (x, fleet, type(exc).__name__))


def tick(cfg, retries):
    """One round of timers on both sides (pump_once calls it)."""
    _sender_tick(retries)
    _receiver_tick(cfg)


# ---------------------------------------------------------------- CLI: fleet relay send-file

USAGE = ("usage: fleet relay send-file [LANE@]FLEET[:RELAY] PATH... [--from LANE] [--wait SECONDS]\n"
         "  sends the files (a directory keeps its name as the prefix) as one transfer to LANE, or with no LANE to the\n"
         "  fleet's ROUTE; :RELAY is needed only when two relays have a FLEET; exit 0 queued or delivered,\n"
         "  1 refused or failed, 3 still in flight when --wait ran out\n")


def cli(argv):
    frm, wait, args = os.environ.get("FLEET_NAME"), None, []
    it = iter(argv)
    for a in it:
        if a == "--from":
            frm = next(it, None)
        elif a == "--wait":
            try:
                wait = float(next(it, ""))
            except ValueError:
                sys.stderr.write(USAGE)
                return 2
        elif a in ("-h", "--help"):
            sys.stdout.write(USAGE)
            return 0
        else:
            args.append(a)
    if len(args) < 2 or not frm:
        sys.stderr.write(USAGE if frm else "fleet relay send-file: no sender lane (pass --from LANE or set "
                                            "FLEET_NAME)\n" + USAGE)
        return 2
    try:
        meta = send_file(frm, args[0], args[1:])
    except (ValueError, OSError, _core().RelayError) as e:
        sys.stderr.write("FAIL send-file: %s\n" % e)
        return 1
    m = meta["manifest"]
    print("QUEUED %s to %s@%s: %d files, %d bytes, %d chunks" % (meta["xfer"], meta["to_lane"], meta["ref"],
                                                                 len(m["files"]), m["size"], m["chunks"]))
    if wait is None:
        return 0
    with _core().on_ref(meta["ref"]):
        return _follow(meta, wait)


def _follow(meta, wait):
    """Print how the transfer ends, or that it is still in flight after `wait` seconds."""
    deadline = time.monotonic() + wait
    while True:
        st = transfer_state(meta["xfer"]) or {}
        if st.get("state") == "delivered":
            print("DELIVERED %s: %s" % (meta["xfer"], fleet_inbox_text.body(st.get("detail", ""))))
            return 0
        if st.get("state") == "failed":
            print("FAILED %s: %s" % (meta["xfer"], fleet_inbox_text.body(st.get("detail", ""))))
            return 1
        if time.monotonic() >= deadline:
            print("WAITING %s: still %s after %ds (the relay agent carries it: fleet relay status)" % (
                meta["xfer"], st.get("state", "unknown"), int(wait)))
            return 3
        time.sleep(0.2)


if __name__ == "__main__":
    sys.exit(cli(sys.argv[1:]))

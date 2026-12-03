#!/usr/bin/env python3
"""fleet relay files (issue #335): send files bigger than the relay's 64 KiB message cap to a lane in another fleet.

Python 3.8+ stdlib only. The relay (lib/fleet_relay_server.py and the Cloudflare Worker) still takes one sealed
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
             relay/incoming/<fleet>/<xfer>/; once the manifest and every chunk are there, the payload's and every
             file's SHA-256 are checked, the files are written into <drop>/.staging/<xfer> and that dir is renamed to
             <drop>/<fleet>/<xfer> in one step. Only then is a line appended to <drop>/index.jsonl, the receiving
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
import os
import re
import secrets
import shutil
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)

import fleet_mesh as mesh  # noqa: E402

CHUNK = 32768                 # raw bytes per chunk: sealed, a chunk body is about 58.6 KB, under the 64 KiB cap
PUSH_PER_ROUND = 64           # chunks pushed per pump round (about 2 MiB)
MAX_PARTIALS = 8              # transfers in flight per peer on the receiving side
MAX_FILES = 10000
XFER = re.compile(r"^[0-9a-f]{32}$")
SHA = re.compile(r"^[0-9a-f]{64}$")
NAME_PART = re.compile(r"^[^\x00-\x1f\x7f/\\]{1,255}$")
DETAIL_CAP = 300
KINDS = ("file-manifest", "file-chunk", "file-nack", "file-ack")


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
    return int(_env_num("FLEET_RELAY_FILE_MAX", 64 * 1024 * 1024))


def _core():
    import fleet_relay
    return fleet_relay


# ---------------------------------------------------------------- paths and small stores

def sending_dir(*parts):
    return _core().relay_dir("sending", *parts)


def incoming_dir(fleet, *parts):
    return _core().relay_dir("incoming", fleet, *parts)


def drop_dir(cfg=None):
    d = (cfg or {}).get("self", {}).get("files_dir") if cfg else None
    return d or os.environ.get("FLEET_RELAY_DROP") or _core().relay_dir("files")


def _read_json(path, default=None):
    try:
        with open(path) as f:
            return json.load(f)
    except (FileNotFoundError, ValueError):
        return default


def _write_json(path, obj):
    mesh._atomic_write(path, json.dumps(obj, sort_keys=True))


def _write_bytes(path, data):
    d = os.path.dirname(path)
    os.makedirs(d, exist_ok=True)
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
    """A transfer file name: relative, '/'-separated parts, none empty, '.', '..' or dot-leading, no control chars."""
    if not isinstance(name, str) or not name or len(name) > 1024 or name.startswith("/"):
        raise ValueError("bad file name %r" % (name,))
    for part in name.split("/"):
        if not NAME_PART.match(part) or part.startswith("."):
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
                or not isinstance(f.get("sha256"), str) or not SHA.match(f["sha256"]):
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
    if not isinstance(m.get("sha256"), str) or not SHA.match(m["sha256"]):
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
    for name, _ in out:
        try:
            check_name(name)
        except ValueError as e:
            raise ValueError("refused: %s (rename it, the receiver would refuse it)" % e)
    return out


def send_file(frm, to, paths):
    """Queue one transfer of `paths` from local lane `frm` to LANE@FLEET. Returns the transfer meta dict."""
    core = _core()
    lane, fleet = core.split_address(to)
    mesh._check_name(frm)
    cfg = core.load_config()
    if fleet not in cfg["peers"]:
        raise ValueError("refused: unknown fleet %r (relay.json peers: %s)" % (fleet, ", ".join(cfg["peers"]) or "none"))
    files = collect(paths)
    parts, entries = [], []
    for name, full in files:
        with open(full, "rb") as f:
            data = f.read()
        parts.append(data)
        entries.append({"name": name, "size": len(data), "sha256": _sha(data)})
    payload = b"".join(parts)
    manifest = {"files": entries, "size": len(payload), "sha256": _sha(payload), "chunk": CHUNK,
                "chunks": max(1, -(-len(payload) // CHUNK))}
    check_manifest(manifest)
    xfer = secrets.token_hex(16)
    now = time.time()
    meta = {"xfer": xfer, "to": fleet, "to_lane": lane, "from_lane": frm, "manifest": manifest, "state": "sending",
            "manifest_sent": False, "pending": list(range(manifest["chunks"])), "rounds": 0, "created": now,
            "last": now, "wires": []}
    tmp = sending_dir(".new-%s" % xfer)
    os.makedirs(tmp, mode=0o700)
    _write_bytes(os.path.join(tmp, "payload"), payload)
    _write_json(os.path.join(tmp, "meta.json"), meta)
    os.rename(tmp, sending_dir(xfer))
    mesh.log("relay: queued file transfer %s %s -> %s@%s: %d files, %d bytes, %d chunks" % (
        xfer, frm, lane, fleet, len(entries), len(payload), manifest["chunks"]))
    return meta


def _sending():
    try:
        names = sorted(os.listdir(sending_dir()))
    except FileNotFoundError:
        return []
    return [n for n in names if XFER.match(n)]


def _meta(xfer):
    return _read_json(sending_dir(xfer, "meta.json"))


def transfer_state(xfer):
    """The sender's view of one transfer: its meta dict (state sending|sent|delivered|failed), or None."""
    return _meta(xfer)


def pending():
    """True when a transfer still has something to push this round (so the agent should not long-poll)."""
    for x in _sending():
        m = _meta(x)
        if m and m.get("state") == "sending":
            return True
    return False


def _seal(cfg, key, fleet, inner):
    core = _core()
    item = dict(inner, id=secrets.token_hex(16), to=fleet)
    return item["id"], core.seal(cfg, item, key)


def _chunk_inner(meta, i, payload):
    c = meta["manifest"]["chunk"]
    return {"kind": "file-chunk", "xfer": meta["xfer"], "i": i, "n": meta["manifest"]["chunks"],
            "data": base64.b64encode(payload[i * c:(i + 1) * c]).decode("ascii")}


def _finish_sender(meta, status, detail):
    """delivered | failed: one RELAY-FILE-ACK line in the sending lane's inbox, the spool payload removed."""
    if meta.get("state") in ("delivered", "failed"):
        return False
    meta["state"] = status
    meta["detail"] = (detail or "")[:DETAIL_CAP]
    meta["finished"] = time.time()
    _write_json(sending_dir(meta["xfer"], "meta.json"), meta)
    try:
        os.unlink(sending_dir(meta["xfer"], "payload"))
    except FileNotFoundError:
        pass
    text = "RELAY-FILE-ACK %s %s %s@%s: %s" % (meta["xfer"], status, meta["to_lane"], meta["to"], meta["detail"])
    rec = {"id": "relay-file-ack-%s-%s" % (meta["xfer"], status), "at": mesh.now(), "from": "RELAY",
           "to": meta["from_lane"], "text": text}
    mesh._append_line(mesh._inbox_path(meta["from_lane"]), json.dumps(rec))  # record only, like RELAY-ACK
    mesh.log("relay: file transfer %s %s: %s" % (meta["xfer"], status, meta["detail"]))
    return True


def push(cfg, client, key):
    """Push what the spooled transfers still owe: manifest first, then pending chunks, PUSH_PER_ROUND at most.

    Returns the number of envelopes pushed. A 4xx from the relay fails that transfer (RELAY-FILE-ACK failed); any
    other error is raised, so the round stops and the next one retries (nothing is marked pushed)."""
    core = _core()
    budget, pushed = PUSH_PER_ROUND, 0
    for x in _sending():
        if budget <= 0:
            break
        with core._Lock("files-out"):
            meta = _meta(x)
            if not meta or meta.get("state") != "sending":
                continue
            if meta["to"] not in cfg["peers"]:
                _finish_sender(meta, "failed", "fleet %s is no longer a peer in relay.json" % meta["to"])
                continue
            try:
                if not meta["manifest_sent"]:
                    wid, body = _seal(cfg, key, meta["to"], {"kind": "file-manifest", "xfer": x,
                                                             "from_lane": meta["from_lane"],
                                                             "to_lane": meta["to_lane"],
                                                             "manifest": meta["manifest"]})
                    client.send(body)
                    meta["manifest_sent"] = True
                    meta["wires"] = (meta.get("wires") or [])[-20:] + [wid]
                    meta["last"] = time.time()
                    _write_json(sending_dir(x, "meta.json"), meta)
                    budget -= 1
                    pushed += 1
                if meta["pending"]:
                    with open(sending_dir(x, "payload"), "rb") as f:
                        payload = f.read()
                    while meta["pending"] and budget > 0:
                        i = meta["pending"][0]
                        _, body = _seal(cfg, key, meta["to"], _chunk_inner(meta, i, payload))
                        client.send(body)
                        meta["pending"].pop(0)
                        meta["last"] = time.time()
                        budget -= 1
                        pushed += 1
                    if not meta["pending"]:
                        meta["state"] = "sent"
                    _write_json(sending_dir(x, "meta.json"), meta)
                elif meta["state"] == "sending":
                    meta["state"] = "sent"
                    _write_json(sending_dir(x, "meta.json"), meta)
            except core.RelayHTTPError as e:
                _write_json(sending_dir(x, "meta.json"), meta)
                if e.status in (400, 401, 403, 404, 413):
                    _finish_sender(meta, "failed", "refused by the relay before delivery (HTTP %s)" % e.status)
                    continue
                raise
            except (OSError, core.RelayError) as e:
                _finish_sender(meta, "failed", "could not push: %s" % e)
    return pushed


def _sender_tick():
    """Re-push the manifest of a transfer that went quiet; give up past the round bound."""
    core = _core()
    now = time.time()
    for x in _sending():
        with core._Lock("files-out"):
            meta = _meta(x)
            if not meta:
                continue
            if meta.get("state") in ("delivered", "failed"):
                if now - meta.get("finished", now) > expire_s():
                    shutil.rmtree(sending_dir(x), ignore_errors=True)
                continue
            if meta.get("state") != "sent" or now - meta.get("last", now) < retry_s():
                continue
            if meta["rounds"] >= max_rounds():
                _finish_sender(meta, "failed", "no answer from fleet %s after %d resend rounds" % (
                    meta["to"], meta["rounds"]))
                continue
            meta["rounds"] += 1
            meta["manifest_sent"] = False
            meta["state"] = "sending"
            _write_json(sending_dir(x, "meta.json"), meta)
            mesh.log("relay: file transfer %s quiet for %ds: manifest again (round %d)" % (
                x, int(retry_s()), meta["rounds"]))


def on_nack(cfg, fleet, inner):
    core = _core()
    x = inner.get("xfer")
    if not isinstance(x, str) or not XFER.match(x):
        return "dropped", "malformed nack"
    with core._Lock("files-out"):
        meta = _meta(x)
        if not meta or meta.get("to") != fleet:
            return "dropped", "nack for a transfer this fleet did not send there"
        if meta.get("state") in ("delivered", "failed"):
            return "dup", "transfer already %s" % meta["state"]
        n = meta["manifest"]["chunks"]
        missing = inner.get("missing") if isinstance(inner.get("missing"), list) else []
        missing = sorted({i for i in missing if type(i) is int and 0 <= i < n})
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
    mesh.log("relay: file transfer %s: %s asks for %d chunks again (round %d)" % (x, fleet, len(missing),
                                                                                 meta["rounds"]))
    return "resend", "%d chunks" % len(missing)


def on_file_ack(cfg, fleet, inner):
    core = _core()
    x, status = inner.get("xfer"), inner.get("status")
    if not isinstance(x, str) or not XFER.match(x) or status not in ("delivered", "refused"):
        return "dropped", "malformed file ack"
    with core._Lock("files-out"):
        meta = _meta(x)
        if not meta or meta.get("to") != fleet:
            return "dropped", "file ack for a transfer this fleet did not send there"
        detail = inner.get("detail") if isinstance(inner.get("detail"), str) else ""
        done = _finish_sender(meta, "delivered" if status == "delivered" else "failed", detail)
    return ("acked" if done else "dup"), status


def on_refused_wire(fleet, of, detail):
    """A plain RELAY ack refusing one of our manifest envelopes (an older kit, or a stale envelope): fail it."""
    core = _core()
    for x in _sending():
        meta = _meta(x)
        if meta and meta.get("to") == fleet and of in (meta.get("wires") or []):
            with core._Lock("files-out"):
                meta = _meta(x)
                _finish_sender(meta, "failed", detail or "refused by fleet %s" % fleet)
            return True
    return False


# ---------------------------------------------------------------- receiver

def _queue(cfg, fleet, inner):
    """A small control item (file-nack, file-ack) for `fleet`, through the ordinary outbox."""
    core = _core()
    core._append_item(dict(inner, id=secrets.token_hex(16), **{"from": cfg["self"]["name"], "to": fleet,
                                                                 "ts": int(time.time())}))


def _ack_file(cfg, fleet, x, status, detail):
    _queue(cfg, fleet, {"kind": "file-ack", "xfer": x, "status": status, "detail": (detail or "")[:DETAIL_CAP]})


def _done_record(fleet, x):
    for r in mesh._parse_lines(incoming_dir(fleet, "done.jsonl")):
        if r.get("xfer") == x:
            return r
    return None


def _record_done(fleet, x, status, detail):
    mesh._append_line(incoming_dir(fleet, "done.jsonl"), json.dumps(
        {"xfer": x, "status": status, "detail": (detail or "")[:DETAIL_CAP], "at": mesh.now()}))


def _partials(fleet):
    try:
        return [n for n in os.listdir(incoming_dir(fleet)) if XFER.match(n)]
    except FileNotFoundError:
        return []


def _have(fleet, x):
    try:
        return {int(n) for n in os.listdir(incoming_dir(fleet, x, "c")) if n.isdigit()}
    except FileNotFoundError:
        return set()


def _refuse(cfg, fleet, x, detail):
    shutil.rmtree(incoming_dir(fleet, x), ignore_errors=True)
    _record_done(fleet, x, "refused", detail)
    _ack_file(cfg, fleet, x, "refused", detail)
    mesh.log("relay: refused file transfer %s from %s: %s" % (x, fleet, detail))
    return "refused", detail


def _complete(cfg, fleet, x):
    """Assemble, verify and drop a transfer whose manifest and chunks are all here. Caller holds the lock."""
    rec = _read_json(incoming_dir(fleet, x, "meta.json"))
    if not rec:
        return None
    m = rec["manifest"]
    have = _have(fleet, x)
    missing = [i for i in range(m["chunks"]) if i not in have]
    if missing:
        return None
    parts = []
    for i in range(m["chunks"]):
        with open(incoming_dir(fleet, x, "c", str(i)), "rb") as f:
            parts.append(f.read())
    payload = b"".join(parts)
    if len(payload) != m["size"] or _sha(payload) != m["sha256"]:
        return _refuse(cfg, fleet, x, "payload hash or size does not match the manifest")
    pos, files = 0, []
    for f in m["files"]:
        data = payload[pos:pos + f["size"]]
        pos += f["size"]
        if _sha(data) != f["sha256"]:
            return _refuse(cfg, fleet, x, "file %s hash does not match the manifest" % f["name"])
        files.append((f["name"], data))
    root = drop_dir(cfg)
    stage = os.path.join(root, ".staging", x)
    final = os.path.join(root, fleet, x)
    shutil.rmtree(stage, ignore_errors=True)
    for name, data in files:
        _write_bytes(os.path.join(stage, *name.split("/")), data)
    info = {"xfer": x, "from": fleet, "from_lane": rec["from_lane"], "to_lane": rec["to_lane"],
            "files": m["files"], "size": m["size"], "sha256": m["sha256"], "at": mesh.now()}
    _write_json(os.path.join(stage, ".relay-manifest.json"), info)
    os.makedirs(os.path.dirname(final), exist_ok=True)
    if os.path.exists(final):  # a crash after the rename: the drop is whole, only the bookkeeping is missing
        shutil.rmtree(stage, ignore_errors=True)
    else:
        os.rename(stage, final)
    mesh._append_line(os.path.join(root, "index.jsonl"), json.dumps(dict(info, path=final)))
    shutil.rmtree(incoming_dir(fleet, x), ignore_errors=True)
    detail = "%d files, %d bytes, sha256 %s" % (len(files), m["size"], m["sha256"][:16])
    _record_done(fleet, x, "delivered", detail)
    note = "RELAY-FILE %s from %s@%s: %s in %s" % (x, rec["from_lane"], fleet, detail, final)
    try:
        res = mesh.deliver("%s@%s" % (rec["from_lane"], fleet), rec["to_lane"], note)
    except Exception as e:  # the files are dropped either way; the notice is a convenience
        res = "notice failed: %s" % e
    _ack_file(cfg, fleet, x, "delivered", detail)
    mesh.log("relay: dropped file transfer %s from %s@%s in %s (%s)" % (x, rec["from_lane"], fleet, final, res))
    return "delivered", detail


def _on_manifest(cfg, fleet, inner):
    x = inner.get("xfer")
    done = _done_record(fleet, x)
    if done:  # a repeated manifest after the end: answer the same again, write nothing
        _ack_file(cfg, fleet, x, done["status"], done.get("detail"))
        return "dup", "already %s" % done["status"]
    peer = cfg["peers"][fleet]
    lane, from_lane = inner.get("to_lane"), inner.get("from_lane")
    try:
        mesh._check_name(lane)
        mesh._check_name(from_lane)
        check_manifest(inner.get("manifest"))
    except ValueError as e:
        return _refuse(cfg, fleet, x, "refused by fleet %s: %s" % (cfg["self"]["name"], e))
    if not peer.get("files", True):
        return _refuse(cfg, fleet, x, "fleet %s does not take files from fleet %s (relay.json peers.%s.files)" % (
            cfg["self"]["name"], fleet, fleet))
    if lane not in peer["allow"]:
        return _refuse(cfg, fleet, x, "%s is not on fleet %s's allowlist for fleet %s" % (
            lane, cfg["self"]["name"], fleet))
    path = incoming_dir(fleet, x, "meta.json")
    rec = _read_json(path)
    if rec is None:
        others = [p for p in _partials(fleet) if p != x and os.path.exists(incoming_dir(fleet, p, "meta.json"))]
        if len(others) >= MAX_PARTIALS:
            return _refuse(cfg, fleet, x, "fleet %s already has %d transfers from %s in flight" % (
                cfg["self"]["name"], len(others), fleet))
        now = time.time()
        rec = {"xfer": x, "from_lane": from_lane, "to_lane": lane, "manifest": inner["manifest"],
               "progress": now, "nacked": 0}
        _write_json(path, rec)
        have = _have(fleet, x)
        for i in [i for i in have if i >= rec["manifest"]["chunks"]]:
            os.unlink(incoming_dir(fleet, x, "c", str(i)))
    else:
        # the sender went quiet and sent the manifest again: tell it what is missing right away
        have = _have(fleet, x)
        missing = [i for i in range(rec["manifest"]["chunks"]) if i not in have]
        if missing:
            rec["nacked"] = time.time()
            _write_json(path, rec)
            _queue(cfg, fleet, {"kind": "file-nack", "xfer": x, "missing": missing})
    got = _complete(cfg, fleet, x)
    if got:
        return got
    return "partial", "manifest for %d chunks" % rec["manifest"]["chunks"]


def _on_chunk(cfg, fleet, inner):
    x, i, n, data = inner.get("xfer"), inner.get("i"), inner.get("n"), inner.get("data")
    if type(i) is not int or type(n) is not int or not 0 <= i < n or not isinstance(data, str):
        return "dropped", "malformed chunk"
    if _done_record(fleet, x):
        return "dup", "transfer already finished"
    rec = _read_json(incoming_dir(fleet, x, "meta.json"))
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
        return "dup", "chunk %d already here" % i
    _write_bytes(path, raw)
    if rec is not None:
        rec["progress"] = time.time()
        _write_json(incoming_dir(fleet, x, "meta.json"), rec)
        got = _complete(cfg, fleet, x)
        if got:
            return got
    else:
        os.utime(incoming_dir(fleet, x), None)
    return "partial", "chunk %d of %d" % (i + 1, n)


def on_item(cfg, fleet, wid, inner):
    """Handle one opened file-* item from `fleet`. Returns (status, detail); never raises on peer input."""
    core = _core()
    kind = inner.get("kind")
    if kind == "file-nack":
        return on_nack(cfg, fleet, inner)
    if kind == "file-ack":
        return on_file_ack(cfg, fleet, inner)
    x = inner.get("xfer")
    if not isinstance(x, str) or not XFER.match(x):
        return "dropped", "malformed transfer id"
    with core._Lock("files-in-%s" % fleet):
        try:
            if kind == "file-manifest":
                return _on_manifest(cfg, fleet, inner)
            return _on_chunk(cfg, fleet, inner)
        except OSError as e:
            mesh.log("relay: file transfer %s from %s: local write failed: %s" % (x, fleet, e))
            return "error", "local write failed"


def _receiver_tick(cfg):
    core = _core()
    now = time.time()
    for fleet in cfg["peers"]:
        for x in _partials(fleet):
            with core._Lock("files-in-%s" % fleet):
                path = incoming_dir(fleet, x, "meta.json")
                rec = _read_json(path)
                if rec is None:  # chunks with no manifest yet
                    try:
                        age = now - os.stat(incoming_dir(fleet, x)).st_mtime
                    except FileNotFoundError:
                        continue
                    if age > expire_s():
                        shutil.rmtree(incoming_dir(fleet, x), ignore_errors=True)
                    elif age > nack_s() and not os.path.exists(incoming_dir(fleet, x, "asked")):
                        _write_json(incoming_dir(fleet, x, "asked"), {"at": now})
                        _queue(cfg, fleet, {"kind": "file-nack", "xfer": x, "missing": [], "manifest": True})
                    continue
                quiet = now - max(rec.get("progress", now), rec.get("nacked", 0))
                if now - rec.get("progress", now) > expire_s():
                    _refuse(cfg, fleet, x, "no progress for %ds; partial transfer dropped" % int(expire_s()))
                    continue
                if quiet < nack_s():
                    continue
                have = _have(fleet, x)
                missing = [i for i in range(rec["manifest"]["chunks"]) if i not in have]
                if not missing:
                    _complete(cfg, fleet, x)
                    continue
                rec["nacked"] = now
                _write_json(path, rec)
                _queue(cfg, fleet, {"kind": "file-nack", "xfer": x, "missing": missing})
                mesh.log("relay: file transfer %s from %s: asked for %d missing chunks" % (x, fleet, len(missing)))


def tick(cfg):
    """One round of timers on both sides (pump_once calls it)."""
    _sender_tick()
    _receiver_tick(cfg)


# ---------------------------------------------------------------- CLI: fleet relay send-file

USAGE = ("usage: fleet relay send-file LANE@FLEET PATH... [--from LANE] [--wait SECONDS]\n"
         "  sends the files (a directory keeps its name as the prefix) as one transfer; exit 0 queued or delivered,\n"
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
    print("QUEUED %s to %s@%s: %d files, %d bytes, %d chunks" % (meta["xfer"], meta["to_lane"], meta["to"],
                                                                 len(m["files"]), m["size"], m["chunks"]))
    if wait is None:
        return 0
    deadline = time.monotonic() + wait
    while True:
        st = transfer_state(meta["xfer"]) or {}
        if st.get("state") == "delivered":
            print("DELIVERED %s: %s" % (meta["xfer"], st.get("detail", "")))
            return 0
        if st.get("state") == "failed":
            print("FAILED %s: %s" % (meta["xfer"], st.get("detail", "")))
            return 1
        if time.monotonic() >= deadline:
            print("WAITING %s: still %s after %ds (the relay agent carries it: fleet relay status)" % (
                meta["xfer"], st.get("state", "unknown"), int(wait)))
            return 3
        time.sleep(0.2)


if __name__ == "__main__":
    sys.exit(cli(sys.argv[1:]))

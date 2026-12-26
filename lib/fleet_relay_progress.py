"""Relay file transfers for the info pane (Q1272): what `fleet relay send-file` is sending and what peers are sending
here, read from the relay's own state. Python 3.9+ stdlib only. Read-only: no network, no lock, no write, and a
damaged file is skipped, never repaired (the relay agent owns that, lib/fleet_relay_file.py).

  incoming   relay/incoming/<fleet>/<xfer>/meta.json (the manifest, got, progress) and its chunk files c/<i>: one
             row while the transfer comes in. Rate is the chunks whose mtime falls in the last RATE_WINDOW seconds
             (fewer seconds while the transfer is younger than that, never under RATE_MIN_SPAN); no chunk for
             STALE_S seconds shows the row stalled with rate and ETA unknown.
  received   relay/incoming/<fleet>/done.jsonl: a delivered row passed the payload's and every file's SHA-256 check
             (lib/fleet_relay_file.py _complete); its name and size come from the drop dir's index.jsonl, joined by
             xfer. A refused row is a failed transfer (name and size unknown: the receiver keeps no more).
  outgoing   relay/sending/<xfer>/meta.json: state sending|sent|delivered|failed, got (the chunks the receiver said
             it holds), next (pushed), created, last. Rate is the average since created (the receiver reports its
             count every few hundred chunks, so a short window would jump); stalled as above on `last`.

Finished rows (delivered, failed) show for AGE_OUT seconds after they end. Transfers to the private lanes
(live intake, routed mail and chat) are not shown, nor a delivered row with no drop index line (those are the
private ones). Every relay this fleet joined is read: $FLEET_STATE/relay and $FLEET_STATE/relays/<label>/relay.

Unknown is None, never a guess: a value the files don't give stays None and draws as ?.
"""
import json
import os
import re
import time
import sys
sys.path += {os.path.dirname(os.path.realpath(__file__))}.difference(sys.path)  # this file may be loaded on its own
import fleet_state_guard  # noqa: E402,F401  only the installed kit uses the real records

XFER = re.compile(r"^[0-9a-f]{32}$")
LABEL = re.compile(r"^[a-z0-9][a-z0-9-]{0,31}$")
PRIVATE_LANES = ("LIVE-INTAKE", "INBOX-INTAKE:1", "INBOX-INTAKE")
RATE_WINDOW = 60        # seconds of chunk mtimes the incoming rate is measured over
RATE_MIN_SPAN = 10      # fewer seconds than this of chunks: rate unknown
STALE_S = 120           # no chunk (incoming) or push and ack (outgoing) for this long: stalled, rate unknown
AGE_OUT = 1800          # a finished row shows this long after it ended
MAX_STAT = 4096         # chunk files stat()ed per transfer per read, newest index first
INDEX_TAIL = 1 << 20    # bytes of a drop index.jsonl read (its end: the newest drops)
DONE_TAIL = 1 << 20     # bytes of a done.jsonl read


def _state_dir():
    s = os.environ.get("FLEET_STATE")
    if s:
        return s
    base = os.environ.get("XDG_STATE_HOME") or os.path.join(os.path.expanduser("~"), ".local", "state")
    return os.path.join(base, "fleet")


def _json(path):
    """A JSON object from path, or None (missing, unreadable, damaged, not an object)."""
    try:
        with open(path, "rb") as f:
            v = json.loads(f.read().decode("utf-8"))
    except (OSError, ValueError, UnicodeDecodeError, RecursionError):
        return None
    return v if isinstance(v, dict) else None


def _rows(path, tail):
    """The JSON object lines at the end of a .jsonl file (the last `tail` bytes); damaged lines skipped."""
    try:
        with open(path, "rb") as f:
            f.seek(0, 2)
            size = f.tell()
            f.seek(max(0, size - tail))
            raw = f.read()
    except OSError:
        return []
    lines = raw.split(b"\n")
    if size > tail:
        lines = lines[1:]  # the first one is cut
    out = []
    for ln in lines:
        try:
            v = json.loads(ln.decode("utf-8"))
        except (ValueError, UnicodeDecodeError, RecursionError):
            continue
        if isinstance(v, dict):
            out.append(v)
    return out


def _epoch(iso):
    if not isinstance(iso, str):
        return None
    try:
        import calendar
        return float(calendar.timegm(time.strptime(iso[:19], "%Y-%m-%dT%H:%M:%S")))
    except ValueError:
        return None


def _num(v):
    return v if type(v) in (int, float) else None


def clean(text, cap=120):
    """A peer's text, made safe for a terminal: control characters (escapes included) become spaces."""
    return "".join(c if c.isprintable() else " " for c in str(text))[:cap]


def homes(state=None):
    """(label, relay dir) for each relay this fleet joined: the first ("") then the labelled ones."""
    state = state or _state_dir()
    out = []
    if os.path.isdir(os.path.join(state, "relay")):
        out.append(("", os.path.join(state, "relay")))
    try:
        names = sorted(os.listdir(os.path.join(state, "relays")))
    except OSError:
        names = []
    for n in names:
        d = os.path.join(state, "relays", n, "relay")
        if LABEL.fullmatch(n) and n != "default" and os.path.isdir(d):
            out.append((n, d))
    return out


def _peer(fleet, label):
    return "%s:%s" % (fleet, label) if label else fleet


def _manifest_facts(manifest):
    """(name, files, size, chunk, chunks) from a manifest dict; None for what it lacks."""
    m = manifest if isinstance(manifest, dict) else {}
    files = m.get("files") if isinstance(m.get("files"), list) else []
    names = [f.get("name") for f in files if isinstance(f, dict) and isinstance(f.get("name"), str)]
    name = clean(names[0]) if names else None
    chunk, chunks = _num(m.get("chunk")), _num(m.get("chunks"))
    return name, len(files) if files else None, _num(m.get("size")), chunk, chunks


def _drop_dir(home, label):
    """Where this relay's drops land, as lib/fleet_relay.py drop_root says: self.files_dir, else (first relay only)
    $FLEET_RELAY_DROP, else relay/files."""
    cfg_path = os.environ.get("FLEET_RELAY_CONFIG") if not label else None
    cfg = _json(cfg_path or os.path.join(os.path.dirname(home), "relay.json")) or {}
    d = (cfg.get("self") or {}).get("files_dir") if isinstance(cfg.get("self"), dict) else None
    moved = os.environ.get("FLEET_RELAY_DROP") if not label else None
    return os.path.expanduser(d if isinstance(d, str) and d else moved or os.path.join(home, "files"))


def incoming_rate(cdir, now, chunk):
    """Bytes per second from the chunk files' mtimes in cdir over the last RATE_WINDOW seconds, or None."""
    try:
        idx = sorted((int(n) for n in os.listdir(cdir) if n.isdigit()), reverse=True)
    except OSError:
        return None
    since = now - RATE_WINDOW
    count, oldest, full = 0, None, False
    for i in idx[:MAX_STAT]:
        try:
            t = os.stat(os.path.join(cdir, str(i))).st_mtime
        except OSError:
            continue
        if t <= since:
            full = True  # the window starts after this transfer began: it spans the whole RATE_WINDOW
            break
        count += 1
        oldest = t if oldest is None else min(oldest, t)
    if not count or chunk is None:
        return None
    span = RATE_WINDOW if full else now - oldest
    if span < RATE_MIN_SPAN:
        return None
    return count * chunk / span


def _with_eta(row):
    size, chunk, chunks, got, rate = row["size"], row.pop("_chunk"), row["chunks"], row["got"], row["rate"]
    row["pct"] = (100.0 * got / chunks) if got is not None and chunks else None
    left = None
    if got is not None and chunks is not None and chunk is not None:
        left = max(0, chunks - got) * chunk
        if size is not None:
            left = min(left, max(0, size - got * chunk))
    row["eta"] = (left / rate) if rate and left is not None else None
    return row


def _incoming(label, home, now):
    out = []
    base = os.path.join(home, "incoming")
    try:
        fleets = sorted(os.listdir(base))
    except OSError:
        return out
    for fleet in fleets:
        fdir = os.path.join(base, fleet)
        if not os.path.isdir(fdir):
            continue
        try:
            xfers = sorted(n for n in os.listdir(fdir) if XFER.fullmatch(n))
        except OSError:
            xfers = []
        for x in xfers:
            rec = _json(os.path.join(fdir, x, "meta.json"))
            if not rec or rec.get("xfer") != x or rec.get("to_lane") in PRIVATE_LANES:
                continue  # chunks with no manifest yet, a damaged meta.json, or a private lane
            name, files, size, chunk, chunks = _manifest_facts(rec.get("manifest"))
            got, last = _num(rec.get("got")), _num(rec.get("progress"))
            stalled = last is None or now - last > STALE_S
            state = "checking" if got is not None and chunks and got >= chunks else "stalled" if stalled else "receiving"
            rate = None if state != "receiving" else incoming_rate(os.path.join(fdir, x, "c"), now, chunk)
            out.append(_with_eta({
                "dir": "in", "xfer": x, "peer": _peer(fleet, label), "lane": clean(rec.get("to_lane") or "?", 40),
                "fromLane": clean(rec.get("from_lane") or "?", 40), "name": name, "files": files, "size": size,
                "got": got, "chunks": chunks, "rate": rate, "rateBasis": "1m" if rate is not None else None,
                "state": state, "sha": None, "detail": None, "at": last, "_chunk": chunk}))
        index = None
        for d in _rows(os.path.join(fdir, "done.jsonl"), DONE_TAIL):
            x, status, at = d.get("xfer"), d.get("status"), _epoch(d.get("at"))
            if not (isinstance(x, str) and XFER.fullmatch(x)) or status not in ("delivered", "refused") or at is None:
                continue
            if now - at > AGE_OUT or any(r["xfer"] == x and r["peer"] == _peer(fleet, label)
                                           and r["state"] not in ("done", "failed") for r in out):
                continue
            row = {"dir": "in", "xfer": x, "peer": _peer(fleet, label), "lane": None, "fromLane": None, "name": None,
                   "files": None, "size": None, "got": None, "chunks": None, "rate": None, "rateBasis": None,
                   "state": "done" if status == "delivered" else "failed", "sha": status == "delivered" or None,
                   "detail": clean(d.get("detail") or "", 300), "at": at, "pct": None, "eta": None}
            if status == "delivered":
                if index is None:
                    index = {r.get("xfer"): r for r in _rows(os.path.join(_drop_dir(home, label), "index.jsonl"),
                                                              INDEX_TAIL)}
                info = index.get(x)
                if not info or info.get("to_lane") in PRIVATE_LANES:
                    continue  # a private lane's drop: live intake or routed mail and chat
                fs = info.get("files") if isinstance(info.get("files"), list) else []
                names = [f.get("name") for f in fs if isinstance(f, dict) and isinstance(f.get("name"), str)]
                row.update(name=clean(names[0]) if names else None, files=len(fs) or None,
                           size=_num(info.get("size")), lane=clean(info.get("to_lane") or "?", 40),
                           fromLane=clean(info.get("from_lane") or "?", 40), pct=100.0)
            out = [r for r in out if not (r["xfer"] == x and r["peer"] == row["peer"] and r["state"] in ("done", "failed"))]
            out.append(row)
    return out


def _outgoing(label, home, now):
    out = []
    base = os.path.join(home, "sending")
    try:
        xfers = sorted(n for n in os.listdir(base) if XFER.fullmatch(n))
    except OSError:
        return out
    for x in xfers:
        meta = _json(os.path.join(base, x, "meta.json"))
        if not meta or meta.get("xfer") != x or meta.get("to_lane") in PRIVATE_LANES:
            continue
        state = meta.get("state")
        if state not in ("sending", "sent", "delivered", "failed"):
            continue
        name, files, size, chunk, chunks = _manifest_facts(meta.get("manifest"))
        got, created, last = _num(meta.get("got")), _num(meta.get("created")), _num(meta.get("last"))
        finished = _num(meta.get("finished"))
        if state in ("delivered", "failed"):
            if finished is None or now - finished > AGE_OUT:
                continue
            shown = "done" if state == "delivered" else "failed"
        elif last is None or now - last > STALE_S:
            shown = "stalled"
        else:
            shown = state  # sending, or sent (every chunk pushed, waiting for the receiver's ack)
        rate = None
        if shown in ("sending", "sent") and got and chunk and created is not None and now - created >= RATE_MIN_SPAN:
            rate = got * chunk / (now - created)
        to = meta.get("to") if isinstance(meta.get("to"), str) else "?"
        row = _with_eta({
            "dir": "out", "xfer": x, "peer": _peer(clean(to, 40), label), "lane": clean(meta.get("to_lane") or "?", 40),
            "fromLane": clean(meta.get("from_lane") or "?", 40), "name": name, "files": files, "size": size,
            "got": chunks if shown == "done" and chunks else got, "chunks": chunks, "rate": rate,
            "rateBasis": "avg" if rate is not None else None, "state": shown,
            "sha": True if shown == "done" else None,
            "detail": clean(meta.get("detail"), 300) if isinstance(meta.get("detail"), str) else None,
            "at": finished if finished is not None else last, "_chunk": chunk, "pushed": _num(meta.get("next"))})
        out.append(row)
    return out


ORDER = {"receiving": 0, "sending": 0, "sent": 1, "checking": 1, "stalled": 2, "failed": 3, "done": 4}


def transfers(now=None, state=None):
    """Every transfer row on this box, live ones first (then by newest activity). Never raises."""
    now = time.time() if now is None else now
    rows = []
    for label, home in homes(state):
        for read in (_incoming, _outgoing):
            try:
                rows += read(label, home, now)
            except Exception:  # one unreadable relay never hides the others, nor breaks the pane
                continue
    rows.sort(key=lambda r: (ORDER.get(r["state"], 9), -(r.get("at") or 0)))
    return rows


# ---------------------------------------------------------------- text

def size_text(n):
    if n is None:
        return "?"
    for unit, div in (("GB", 1e9), ("MB", 1e6), ("KB", 1e3)):
        if n >= div:
            return "%.1f %s" % (n / div, unit)
    return "%d B" % n


def rate_text(r):
    return "?/s" if r is None else size_text(r) + "/s"


def eta_text(s):
    if s is None:
        return "?"
    s = int(round(s))
    if s >= 3600:
        return "%dh%02dm" % (s // 3600, (s % 3600) // 60)
    if s >= 60:
        return "%dm%02ds" % (s // 60, s % 60)
    return "%ds" % s


STATE_TEXT = {"receiving": "receiving", "sending": "sending", "sent": "sent, waiting for the ack",
              "checking": "all chunks here, checking sha256", "stalled": "stalled", "done": "done, sha256 verified",
              "failed": "failed"}


def row_text(r, narrow=False):
    """One transfer as one line (cut by the caller)."""
    arrow = "<-" if r["dir"] == "in" else "->"
    name = r.get("name") or "?"
    if r.get("files") and r["files"] > 1:
        name += " +%d" % (r["files"] - 1)
    pct = "?" if r.get("pct") is None else "%.1f%%" % r["pct"]
    if narrow:
        if r["state"] in ("done", "failed"):
            return "%s %s %s" % (arrow, name, "done sha ok" if r["state"] == "done" else "failed")
        return "%s %s %s %s ETA %s" % (arrow, name, pct, rate_text(r.get("rate")), eta_text(r.get("eta")))
    got = "?" if r.get("got") is None else str(r["got"])
    chunks = "?" if r.get("chunks") is None else str(r["chunks"])
    peer = ("from " if r["dir"] == "in" else "to ") + r["peer"]
    state = STATE_TEXT.get(r["state"], r["state"])
    if r["state"] == "failed" and r.get("detail"):
        state += ": " + r["detail"]
    if r["state"] in ("done", "failed"):
        return "%s %s  %s  %s  %s" % (arrow, name, size_text(r.get("size")), peer, state)
    rate = rate_text(r.get("rate")) + (" avg" if r.get("rateBasis") == "avg" else "")
    return "%s %s  %s  %s/%s %s  %s  ETA %s  %s  %s" % (
        arrow, name, size_text(r.get("size")), got, chunks, pct, rate, eta_text(r.get("eta")), peer, state)


MAX_ROWS = 5


def lines(rows, narrow=False, cap=MAX_ROWS):
    """(text, state) per drawn line: at most cap rows, then one "+N more" line."""
    out = [(row_text(r, narrow), r["state"]) for r in rows[:cap]]
    if len(rows) > cap:
        out.append(("  +%d more transfers" % (len(rows) - cap), "more"))
    return out

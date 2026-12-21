#!/usr/bin/env python3
"""Calendar forward, sender side (issue #651): scrubbed CAL-EVENT records to the primary fleet's INBOX.

  fleet inbox calendar forward            run once: read, scrub, send what changed (the `calendar-forward` timer job)
  fleet inbox calendar forward --dry-run  build the records and print them; send nothing and change no state (the
                                          salt is made if it is missing)
  fleet inbox calendar forward status     on or off, the primary fleet, and counts from the last run

Opt-in, off by default: `[calendar_forward]` in inbox.toml with `enabled = true` and `primary = "<primary fleet>"`
(the personal fleet, a relay peer). Optional `attendees = "initials" | "none"` (default initials; #868),
`blocklist = ["word", ...]` (removed from titles), `days` (1..120, default 14) and `full_every_hours` (1..720, default
24: every live event is sent again that often, so a lost transfer heals). Off, no relay.json, or this fleet being the
primary fleet: one `skipped` line, exit 0, nothing read. With several relays (#888) a bare name is a peer on the first
one and FLEET:RELAY a peer on a further one.

The read path is the INBOX calendar sources (inbox.toml kind = "calendar", accepted, switch on), run as
`fleet inbox calendar busy` runs them, with FLEET_CALENDAR_FORWARD=1 in their env so the whosaid adapter adds `title`
and attendee display names (they never leave: the scrubber turns them into initials). Each event becomes one CAL-EVENT
v1 record (INTERFACES.md "CAL-EVENT"):

  {"v":1,"fleet","uid","op":"upsert","start","end","allDay","busy","title","attendees","updated"}
  {"v":1,"fleet","uid","op":"cancel","updated"}

uid = sha256 hex of a random per-fleet salt ($FLEET_STATE/calendar/forward-salt, 0600), the source name and the
event's own id with its version cut off (fleet_calendar.event_key), so an edit keeps its uid. The scrubber keeps start,
end, all-day and busy; it cuts emails, phone numbers, URLs, dial-in and meeting-id text, every part of every
attendee's name (first name included) and the blocklist out of the title, and reduces attendees to initials (J.D.),
or to [] with `attendees = "none"` (#868; no setting sends names). It reads no body, location, link or organizer.
After the cut the title is checked again and becomes `busy` if anything is left that looks like an address or a number.

Sent: a record whose content changed since the last send, a cancel the source reports, and a cancel for an event that
is gone from a source that ran fine and whose covered window reaches the event's start. A source that failed, or gave
no covered window, cancels nothing; an event that is over is forgotten, not cancelled.
State: $FLEET_STATE/calendar/forward-state.json (0600; per uid a content hash, the source, start and end, plus the
transfers in flight). It sits in calendar/, which the relay never sends. A transfer that failed, or whose spool is gone
before a delivered ack, sends its records again on the next run. One refused because the primary is a personal fleet
that takes no automatic forwarding from this one (#577: `fleet relay peer <this fleet> --auto-forward calendar` there
turns on this forward alone, `on` every kind) holds the forward instead: runs before `held.until` send nothing and
print why; the wait starts at 10 minutes and doubles per refusal up to an hour, and a delivered transfer clears it. `status` prints `REFUSED by primary P: <its
reason>` from the moment a refusal is back until a transfer is delivered (#993).

Wire: one relay file `cal-events.jsonl` to INBOX@<primary>, then one relay message to the same lane:
`CAL-EVENT <xfer> cal-events.jsonl from <fleet>: N records (U upsert, C cancel)`. The sender lane is INBOX, so the
relay's acks land with this fleet's INBOX as records. One-way: nothing comes back but the relay's own acks. The relay's file gate
(fleet_calendar.refuses_file) lets a `cal-events.jsonl` go only while the forward is on and every line passes
`refuses_events_file`. Output is counts only (the timer job keeps stdout in schedule/). Clock: FLEET_NOW.
"""
import contextlib
import datetime
import fcntl
import hashlib
import json
import os
import re
import secrets
import shutil
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)

import fleet_calendar as C  # noqa: E402

VERSION = 1
FILE_NAME = "cal-events.jsonl"
TITLE_MAX = 120
ATTENDEES_MAX = 20
NAME_MAX = 30
LINES_MAX = 5000
PLACEHOLDER = "busy"
LANE = "INBOX"  # the lane on both sides: the primary fleet's INBOX ingests; acks land with this fleet's INBOX
UPSERT_KEYS = ("v", "fleet", "uid", "op", "start", "end", "allDay", "busy", "title", "attendees", "updated")
CANCEL_KEYS = ("v", "fleet", "uid", "op", "updated")
_UID = re.compile(r"^[0-9a-f]{64}$")
_FLEET = re.compile(r"^[a-z0-9][a-z0-9-]{0,31}$")
_ZTIME = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z$")
_DATE = re.compile(r"^\d{4}-\d{2}-\d{2}$")

# ---------------------------------------------------------------- the scrubber

EMAIL = re.compile(r"[\w.+'-]+@[\w-]+(?:\.[\w-]+)+")
URL = re.compile(r"(?i)\b(?:https?://|www\.)\S+"
                 r"|\b[\w-]+(?:\.[\w-]+)*\.(?:com|net|org|io|us|co|me|gov|edu|app|dev|ly|ms|link|to)\b(?:/\S*)?")
_CODE = r"[\w-]*\d[\w-]*(?:\s+\d[\d-]*)*"  # a token with a digit, then any more digit groups (123 456 789)
MEETING = re.compile(r"(?i)\b(?:meeting\s*id|conference\s*id|webinar\s*id|room\s*id|passcode|access\s*code|"
                     r"dial[\s-]*in)\b\s*[:#=]?\s*(?:%s)?|\b(?:password|pwd|pin|tel)\s*[:#=]\s*[\w-]+"
                     r"|\b(?:password|pwd|pin|tel)\s+%s" % (_CODE, _CODE))
PHONE = re.compile(r"\+?\(?\d[\d\s().-]{5,}\d")
LONG_DIGITS = re.compile(r"\d{6,}")
INITIALS = re.compile(r"^(?:[^\W\d_]\.){1,2}$")
ATTENDEE_MODES = ("initials", "none")
HONORIFIC = re.compile(r"(?i)^(?:dr|mr|mrs|ms|mx|miss|prof|sir|rev)\.?$")
_LEFTOVER = (EMAIL, URL, LONG_DIGITS, re.compile(r"@|://"))


def _word(w):
    return re.compile(r"(?i)(?<!\w)%s(?!\w)" % re.escape(w))


def name_parts(raw):
    """The words of a display name in First ... Last order ("Last, First" turned round), honorifics and bracketed
    tags dropped, letters plus ' and - only; [] for an email or nothing usable."""
    if not isinstance(raw, str) or "@" in raw:
        return []
    s = re.sub(r"[(\[{<].*?[)\]}>]", " ", raw)
    if "," in s:
        last, first = s.split(",", 1)
        s = first + " " + last
    out = []
    for w in s.split():
        if HONORIFIC.match(w):
            continue
        w = re.sub(r"[^\w'-]|[\d_]", "", w).strip("'-")
        if w and len(w) <= NAME_MAX and re.match(r"^[^\W\d_]", w):
            out.append(w)
    return out


def initials(raw, blocklist=()):
    """The initials of a display name, or None (#868): first and last name only, "Doe, Jane" gives J.D., one word
    gives one letter. An email as a name gives None: no initials are made from an address."""
    parts = name_parts(raw)
    if not parts or any(_word(b).fullmatch(w) for b in blocklist for w in parts):
        return None
    pick = parts[:1] + parts[1:][-1:]
    out = "".join(w[0].upper() + "." for w in pick)
    return out if is_initials(out) else None  # a letter that upper-cases to two (ß) would fail the relay's gate


def is_initials(n):
    return isinstance(n, str) and bool(INITIALS.fullmatch(n)) and n == n.upper()


def title_names(raw):
    """Every word of a display name a title must not keep: all of its name parts, first name included (#868), or the
    pieces of an email used as a name."""
    if not isinstance(raw, str):
        return []
    if "@" in raw:
        return [w for w in re.split(r"[._+-]", raw.split("@", 1)[0]) if len(w) > 1]
    s = re.sub(r"[(\[{<].*?[)\]}>]", " ", raw)
    # the raw words too, as cut before #868 (Doe2, Q.Public, a word over NAME_MAX): the cut never narrows
    raw_words = [w for w in re.split(r"[\s,.]+", s) if w and not HONORIFIC.match(w)]
    out = []
    for w in name_parts(raw) + raw_words:
        if len(w) > 1 and w not in out:
            out.append(w)
    return out


def leftover(title, blocklist=()):
    return any(p.search(title) for p in _LEFTOVER) or any(_word(b).search(title) for b in blocklist)


def scrub_title(title, attendees_raw=(), blocklist=()):
    if not isinstance(title, str):
        return PLACEHOLDER
    t = " ".join(title.split())
    for p in (EMAIL, URL, MEETING, PHONE, LONG_DIGITS):
        t = p.sub(" ", t)
    for raw in attendees_raw:
        for w in title_names(raw):
            t = _word(w).sub(" ", t)
    for b in blocklist:
        t = _word(b).sub(" ", t)
    t = re.sub(r"[(\[{<]\s*[)\]}>]", " ", t)
    t = " ".join(t.split()).strip(" -:|,/;")
    t = re.sub(r"\s+([,;:])", r"\1", t)
    t = t[:TITLE_MAX].rstrip()
    if not t or leftover(t, blocklist):
        return PLACEHOLDER
    return t


def scrub_attendees(raw, blocklist=(), mode="initials"):
    """Attendees as initials (J.D.), or [] when [calendar_forward] attendees = "none" (#868). Never a name."""
    if mode != "initials":
        return []
    out = []
    for a in raw or []:
        name = a.get("name") if isinstance(a, dict) else a
        n = initials(name, blocklist)
        if n and n not in out:
            out.append(n)
    return out[:ATTENDEES_MAX]


def _raw_names(item):
    out = []
    for a in item.get("attendees") or []:
        name = a.get("name") if isinstance(a, dict) else a
        if isinstance(name, str):
            out.append(name)
    return out


# ---------------------------------------------------------------- records

def now_iso():
    return C.iso(C.now())


def busy_of(c):
    if c["showAs"] == "free":
        return "free"
    if c["showAs"] == "tentative" or c["status"] == "tentative":
        return "tentative"
    return "busy"


def _wall_date(v):
    """The date an all-day event names on its own calendar (its first 10 characters), never shifted to UTC."""
    if isinstance(v, str) and re.match(r"^\d{4}-\d{2}-\d{2}", v.strip()):
        return v.strip()[:10]
    return None


def _day(t):
    return datetime.datetime.fromtimestamp(t, datetime.timezone.utc).strftime("%Y-%m-%d")


def uid_of(salt, source, item_id):
    return hashlib.sha256(("%s\0%s\0%s" % (salt, source, C.event_key(str(item_id)))).encode("utf-8", "replace")
                          ).hexdigest()


def record(item, *, fleet, uid, updated, blocklist=(), attendees="initials"):
    """A CAL-EVENT v1 record for one source item, or None when it has no usable start."""
    c = C.clean(item)
    if c["status"] == "cancelled":
        return {"v": VERSION, "fleet": fleet, "uid": uid, "op": "cancel", "updated": updated}
    if not c["start"]:
        return None
    if c["allDay"]:
        start, end = _wall_date(item.get("start")) or c["start"][:10], _wall_date(item.get("end"))
        end = end or start
        if end <= start:
            end = _day(C.parse_time(start) + 86400)
    else:
        start, end = c["start"], c["end"] or c["start"]
    names = _raw_names(item)
    return {"v": VERSION, "fleet": fleet, "uid": uid, "op": "upsert", "start": start, "end": end,
            "allDay": c["allDay"], "busy": busy_of(c),
            "title": scrub_title(item.get("title", item.get("subject")), names, blocklist),
            "attendees": scrub_attendees(item.get("attendees"), blocklist, attendees), "updated": updated}


def content_hash(rec):
    body = {k: v for k, v in rec.items() if k != "updated"}
    return hashlib.sha256(json.dumps(body, sort_keys=True).encode()).hexdigest()


def check_record(o, blocklist=(), attendees="initials"):
    """Why a line is not a scrubbed CAL-EVENT v1 record, or None."""
    if not isinstance(o, dict):
        return "not an object"
    op = o.get("op")
    keys = UPSERT_KEYS if op == "upsert" else CANCEL_KEYS if op == "cancel" else None
    if keys is None:
        return "op must be upsert or cancel"
    if sorted(o) != sorted(keys):
        return "keys must be exactly %s" % ", ".join(keys)
    if o["v"] != VERSION or not (isinstance(o["fleet"], str) and _FLEET.match(o["fleet"])) \
            or not (isinstance(o["uid"], str) and _UID.match(o["uid"])) \
            or not (isinstance(o["updated"], str) and _ZTIME.match(o["updated"])):
        return "v, fleet, uid or updated malformed"
    if op == "cancel":
        return None
    if not isinstance(o["allDay"], bool):
        return "allDay must be a bool"
    form = _DATE if o["allDay"] else _ZTIME
    if not all(isinstance(o[k], str) and form.match(o[k]) for k in ("start", "end")) or o["end"] < o["start"]:
        return "start or end malformed"
    if o["busy"] not in ("busy", "free", "tentative"):
        return "busy must be busy, free or tentative"
    t = o["title"]
    if not isinstance(t, str) or not t or len(t) > TITLE_MAX or leftover(t, blocklist):
        return "title is not scrubbed"
    a = o["attendees"]
    if attendees != "initials" and a != []:
        return "attendees must be [] while attendees = \"none\""
    if not isinstance(a, list) or len(a) > ATTENDEES_MAX or len(set(a)) != len(a) or not all(map(is_initials, a)):
        return "attendees must be initials (J.D.), never names (#868)"
    return None


def refuses_events_file(path):
    """Why the relay must refuse a cal-events.jsonl at PATH, or None (fleet_calendar.refuses_file calls this)."""
    import fleet_inbox as I
    try:
        cfg = I.forward_config(I.config_path())
    except Exception:
        return "calendar forward config unreadable: a cal-events.jsonl never leaves this fleet then (#651)"
    if not cfg["enabled"]:
        return "calendar forward is off: a cal-events.jsonl never leaves this fleet (#596, #651)"
    try:
        with open(path, encoding="utf-8") as f:
            lines = f.read().splitlines()
    except (OSError, UnicodeDecodeError):
        return "cal-events.jsonl unreadable"
    if not lines or len(lines) > LINES_MAX:
        return "cal-events.jsonl must hold 1..%d records" % LINES_MAX
    for n, line in enumerate(lines, 1):
        try:
            o = json.loads(line)
        except ValueError:
            return "cal-events.jsonl line %d is not JSON" % n
        why = check_record(o, cfg["blocklist"], cfg["attendees"])
        if why:
            return "cal-events.jsonl line %d: %s (#651)" % (n, why)
    return None


# ---------------------------------------------------------------- state

def state_path():
    return os.path.join(C.busy_dir(), "forward-state.json")


def salt_path():
    return os.path.join(C.busy_dir(), "forward-salt")


def out_dir():
    import fleet_mesh as mesh
    return os.path.join(mesh.state_dir(), "cal-forward-out")  # outside calendar/: the relay refuses that whole dir


def salt():
    p = salt_path()
    os.makedirs(C.busy_dir(), mode=0o700, exist_ok=True)
    try:
        fd = os.open(p, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    except FileExistsError:
        with open(p, encoding="utf-8") as f:
            v = f.read().strip()
        if not re.fullmatch(r"[0-9a-f]{64}", v):
            raise ValueError("forward-salt is malformed")
        return v
    v = secrets.token_hex(32)
    with os.fdopen(fd, "w") as f:
        f.write(v + "\n")
    return v


def load_state():
    try:
        with open(state_path(), encoding="utf-8") as f:
            d = json.load(f)
    except FileNotFoundError:
        d = {}
    except (OSError, ValueError):
        raise ValueError("forward-state.json is unreadable")
    if not isinstance(d, dict):
        d = {}
    return {"v": 1, "events": d.get("events") if isinstance(d.get("events"), dict) else {},
            "pending": d.get("pending") if isinstance(d.get("pending"), dict) else {},
            "fullAt": d.get("fullAt"), "last": d.get("last"),
            **({"held": d["held"]} if isinstance(d.get("held"), dict) else {}),
            **({"lastErrors": C.kept_errors(d)} if C.kept_errors(d) else {}),
            **({"lastRunError": C.kept_entry(d.get("lastRunError"))} if C.kept_entry(d.get("lastRunError")) else {}),
            **({"refused": d["refused"]} if isinstance(d.get("refused"), str) else {})}


def save_state(st):
    from fleet_watch_active import _write_private
    _write_private(state_path(), st)


@contextlib.contextmanager
def locked():
    os.makedirs(C.busy_dir(), mode=0o700, exist_ok=True)
    with open(os.path.join(C.busy_dir(), "forward.lock"), "a+") as f:
        try:
            fcntl.flock(f.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            yield False
            return
        yield True


def note_failure(st, what, at=None):
    """The run's own last failure (#1036). WHAT is one of the kit's fixed words: never a peer's text, a path or an
    exception's message."""
    st["lastRunError"] = {"error": what, "at": C.iso(C.now() if at is None else at)}


def keep_failure(what):
    """note_failure for a run that ended before it read its state. An unreadable state file is left as it is: a new one
    would lose what it holds."""
    try:
        with locked() as got:
            if got:
                st = load_state()
                note_failure(st, what)
                save_state(st)
    except (OSError, ValueError):
        pass


HOLD_FIRST_S, HOLD_MAX_S = 600, 3600
AUTO_FORWARD_REFUSED = "takes no automatic forwarding"  # fleet_relay.auto_forward_refusal's words (#577)


def plain(detail):
    """The peer's words, safe to print on one line."""
    return "".join(c if c.isprintable() else " " for c in str(detail or "")[:300])


def settle_pending(st, at=None):
    """Forget the hashes of records whose transfer failed or vanished before a delivered ack: they go again. A
    transfer the primary refused as automatic forwarding it has not turned on (#577) sets st["held"] (a wait that
    doubles per refusal, see HOLD_*); a delivered one clears it."""
    import fleet_relay_file as RF
    at = C.now() if at is None else at
    for xfer, uids in list(st["pending"].items()):
        try:
            with open(os.path.join(RF.sending_dir(xfer), "meta.json"), encoding="utf-8") as f:
                meta = json.load(f)
            state = meta.get("state") if isinstance(meta, dict) else None
        except (OSError, ValueError):
            meta, state = {}, None
        if state in ("sending", "sent"):
            continue
        if state == "delivered":
            st.pop("held", None)
            st.pop("refused", None)
        elif state == "failed" and meta.get("refused"):
            st["refused"] = plain(meta.get("detail"))
        if state == "failed" and AUTO_FORWARD_REFUSED in str(meta.get("detail") or ""):
            tries = (st.get("held") or {}).get("tries", 0) + 1
            st["held"] = {"until": C.iso(at + min(HOLD_MAX_S, HOLD_FIRST_S * 2 ** (tries - 1))), "tries": tries,
                          "reason": plain(meta["detail"])}
        if state == "failed":
            note_failure(st, "transfer failed", at)
        if state != "delivered":
            for u in uids if isinstance(uids, list) else []:
                ev = st["events"].get(u)
                if isinstance(ev, dict):
                    ev["h"] = None
        del st["pending"][xfer]


# ---------------------------------------------------------------- the run

def read_sources(icfg, switches):
    """{source: {"ok", "covers": (from, to) or None, "items": [latest raw item per event]}}."""
    import fleet_inbox as I
    import fleet_inbox_sources as S
    names = C.calendar_sources(icfg, switches)
    if not names:
        return {}
    doc, _ = S.load(icfg)
    out = {}
    for n in names:
        src = icfg[n]
        if not S.is_read(doc, n, src):
            out[n] = {"ok": False, "covers": None, "items": []}
            continue
        with S.handed(doc, n, src) as env:
            text, err = I.run_source(src["cmd"], src["timeout"], dict(env, FLEET_CALENDAR_FORWARD="1"))
        if err:
            out[n] = {"ok": False, "covers": None, "items": [], "failure": C.kept_error(err, C.now())}
            continue
        items, _ = I.parse_items(text)
        cov = next((o["coverage"] for o in items if C.is_coverage(o)), None)
        latest = {}
        for o in items:
            if C.is_coverage(o) or not isinstance(o.get("id"), str) or not S.lets_through(doc, n, src, o):
                continue
            key = C.event_key(o["id"])
            t = C._iso_or_none(o.get("time") or o.get("changedAt")) or ""
            prev = latest.get(key)
            if prev is None or t >= prev[0]:
                latest[key] = (t, o)
        covers = None
        if cov and not cov.get("changesOnly"):
            frm, to = C.parse_time(cov.get("from")), C.parse_time(cov.get("to"))
            if frm is not None and to is not None and to >= frm:
                covers = (frm, to)
        out[n] = {"ok": True, "covers": covers, "items": [o for _, o in latest.values()]}
    return out


def plan(st, sources, *, fleet, salt_v, blocklist, full, updated, at, attendees="initials"):
    """(records to send, state changes). Pure: reads st, returns what to write after a send. An event gone from its
    source: already ended, forgotten; else, when the source ran fine with a covered window that reaches its start, a
    cancel; else kept, unknown (the source failed or the event lies past the window)."""
    send, changes = [], {}
    seen = set()
    for n, s in sources.items():
        if not s["ok"]:
            continue
        for item in s["items"]:
            uid = uid_of(salt_v, n, item["id"])
            seen.add(uid)
            rec = record(item, fleet=fleet, uid=uid, updated=updated, blocklist=blocklist, attendees=attendees)
            if rec is None:
                continue
            prev = st["events"].get(uid) if isinstance(st["events"].get(uid), dict) else None
            if rec["op"] == "cancel":
                if prev is not None and prev.get("h") == "cancel":
                    continue
                was = {"start": prev.get("start"), "end": prev.get("end")} if prev else {"start": None, "end": None}
                changes[uid] = dict(was, h="cancel", src=n)
                if prev is not None or full:  # one never sent has nothing to cancel, except on a full resend
                    send.append(rec)
                continue
            h = content_hash(rec)
            if full or prev is None or prev.get("h") != h:
                send.append(rec)
                changes[uid] = {"h": h, "src": n, "start": rec["start"], "end": rec["end"]}
    for uid, prev in st["events"].items():
        if uid in seen or not isinstance(prev, dict):
            continue
        t = C.parse_time(prev.get("start") or "")
        e = C.parse_time(prev.get("end") or "")
        if prev.get("h") == "cancel" or (e if e is not None else t) is not None and (e if e is not None else t) < at:
            changes[uid] = None  # cancelled already, or over: nothing left to say
            continue
        s = sources.get(prev.get("src"))
        if not s or not s["ok"] or s["covers"] is None or t is None or t > s["covers"][1] + 86400:
            continue  # the source failed, says nothing about its window, or the event lies past it: keep, unknown
        send.append({"v": VERSION, "fleet": fleet, "uid": uid, "op": "cancel", "updated": updated})
        changes[uid] = None
    return send, changes


def skipped(why):
    print("calendar forward: skipped: %s" % why)
    return 0


def run(dry_run=False):
    def failed(what):
        if not dry_run:
            keep_failure(what)

    try:
        return _start(dry_run, failed)
    except Exception as e:
        failed("crashed (%s)" % type(e).__name__)
        raise


def _start(dry_run, failed):
    import fleet_inbox as I
    import fleet_relay as R
    try:
        cfg = I.forward_config(I.config_path())
    except I.ConfigError as e:
        print("calendar forward: inbox config unreadable: %s" % e, file=sys.stderr)
        if os.path.exists(os.path.join(C.busy_dir(), "forward-state.json")):  # the forward has run here before
            failed("inbox config unreadable")
        return 2
    if not cfg["enabled"]:
        return skipped("off ([calendar_forward] enabled = true in inbox.toml turns it on)")
    # A bare primary is a peer on the first relay; FLEET:LABEL is one on a further relay (#888). Never guessed.
    primary, label = R.split_ref(cfg["primary"])
    if label and label not in R.relays():
        print("calendar forward: primary %s: this fleet is on no relay %s" % (cfg["primary"], label), file=sys.stderr)
        failed("no such relay")
        return 1
    with R.on_relay(label):
        return _run(cfg, primary, dry_run, failed)


def _run(cfg, primary, dry_run, failed_run):
    import fleet_inbox as I
    import fleet_relay as R
    if not os.path.exists(R.config_path()):
        return skipped("no relay.json")
    try:
        rcfg = R.load_config()
    except R.RelayError as e:
        print("calendar forward: relay.json: %s" % C.short_error(e), file=sys.stderr)
        failed_run("relay config unreadable")
        return 1
    me = rcfg["self"]["name"]
    if primary == me:
        return skipped("this fleet is the primary fleet")
    if primary not in rcfg["peers"]:
        print("calendar forward: primary fleet %s is not a relay peer (fleet relay peer ...)" % primary, file=sys.stderr)
        failed_run("primary is not a relay peer")
        return 1
    with locked() as got:
        if not got:
            return skipped("another run holds the lock")
        icfg, switches = I.load_config(I.config_path())
        st = load_state()
        at = C.now()
        if not dry_run:
            settle_pending(st, at)
            held = C.parse_time((st.get("held") or {}).get("until") or "")
            if held is not None and at < held:
                save_state(st)
                print("calendar forward: held until %s: %s" % (st["held"]["until"], st["held"]["reason"]))
                return 0
        full_t = C.parse_time(st.get("fullAt") or "")
        full = full_t is None or at - full_t >= cfg["full_every_hours"] * 3600
        try:
            sources = read_sources(icfg, switches)
        except Exception as e:  # the accepted list unreadable: send nothing
            print("calendar forward: cannot read the sources: %s" % type(e).__name__, file=sys.stderr)
            if not dry_run:
                note_failure(st, "sources unreadable")
                save_state(st)
            return 1
        failed = sum(1 for s in sources.values() if not s["ok"])
        new = {n: s["failure"] for n, s in sources.items() if "failure" in s}
        if new and not dry_run:
            st["lastErrors"] = dict(st.get("lastErrors") or {}, **new)
            save_state(st)  # now: a send that fails below returns without saving
        send, changes = plan(st, sources, fleet=me, salt_v=salt(), blocklist=cfg["blocklist"], full=full,
                             updated=C.iso(at), at=at, attendees=cfg["attendees"])
        ups = sum(1 for r in send if r["op"] == "upsert")
        counts = "%d record(s) (%d upsert, %d cancel), %d source(s), %d failed" % (
            len(send), ups, len(send) - ups, len(sources), failed)
        if dry_run:
            for r in send:
                print(json.dumps(r, sort_keys=True))
            print("calendar forward: dry run: %s; nothing sent" % counts)
            return 0
        if not sources:
            return skipped("no calendar source is on")
        xfer = None
        if send:
            work = os.path.join(out_dir(), secrets.token_hex(8))
            os.makedirs(work, mode=0o700)
            try:
                fp = os.path.join(work, FILE_NAME)
                fd = os.open(fp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
                with os.fdopen(fd, "w", encoding="utf-8") as f:
                    for r in send:
                        f.write(json.dumps(r, sort_keys=True) + "\n")
                import fleet_relay_file as RF
                lane = LANE
                try:
                    meta = RF.send_file(lane, "INBOX@%s" % R.exact(R.ref(primary)), [fp])
                except ValueError as e:
                    print("calendar forward: not sent: %s" % C.short_error(e), file=sys.stderr)
                    note_failure(st, "send failed")
                    save_state(st)
                    return 1
                xfer = meta["xfer"]
            finally:
                shutil.rmtree(work, ignore_errors=True)
            notice = "CAL-EVENT %s %s from %s: %d records (%d upsert, %d cancel)" % (
                xfer, FILE_NAME, me, len(send), ups, len(send) - ups)
            try:
                R.send(lane, "INBOX@%s" % R.exact(R.ref(primary)), notice)
            except ValueError as e:
                print("calendar forward: file queued, notice not sent: %s" % C.short_error(e), file=sys.stderr)
                note_failure(st, "notice not sent")
        for uid, ch in changes.items():
            if ch is None:
                st["events"].pop(uid, None)
            else:
                st["events"][uid] = ch
        if xfer:
            st["pending"][xfer] = [r["uid"] for r in send]
        if full:
            st["fullAt"] = C.iso(at)
        st["last"] = {"at": C.iso(at), "sent": len(send), "upsert": ups, "cancel": len(send) - ups,
                      "sources": len(sources), "failed": failed, "xfer": xfer}
        save_state(st)
    print("calendar forward: %s%s" % (counts, " to INBOX@%s (xfer %s)" % (R.ref(primary), xfer) if xfer else "; nothing changed"))
    return 1 if failed and failed == len(sources) else 0


def status():
    import fleet_inbox as I
    try:
        cfg = I.forward_config(I.config_path())
    except I.ConfigError as e:
        print("calendar forward: inbox config unreadable: %s" % e, file=sys.stderr)
        return 2
    try:
        st = load_state()
    except ValueError:
        st = {"events": {}, "pending": {}, "last": None}
    last = st.get("last") or {}
    print("calendar forward: %s%s; %d event(s) known, %d transfer(s) in flight%s" % (
        "on" if cfg["enabled"] else "off", ", primary %s" % cfg["primary"] if cfg["primary"] else "", len(st["events"]),
        len(st["pending"]), "; last run %s sent %s" % (last.get("at"), last.get("sent")) if last else ""))
    for line in C.failure_lines(st.get("lastErrors") or {}):
        print(line)
    import fleet_mesh as mesh
    try:  # read directly: the schedule's own reader makes its directory, and status writes nothing
        with open(os.path.join(mesh.state_dir(), "schedule", "calendar-forward.json"), encoding="utf-8") as f:
            stop = C.kept_entry(json.load(f).get("lastStop"))
    except (OSError, ValueError, AttributeError, RecursionError):
        stop = None
    for e in (C.kept_entry(st.get("lastRunError")), stop):
        if e:
            print(C.failure_line("calendar forward", e))
    st = json.loads(json.dumps(st))  # what the next run will find, worked out on a copy: status writes nothing
    held = st.get("held")
    try:
        import fleet_relay as R
        with R.on_relay(R.split_ref(cfg["primary"])[1] if cfg["primary"] else None):
            settle_pending(st)
    except Exception:  # noqa: BLE001 - no relay to ask: show what the last run stored
        pass
    if st.get("refused"):
        print("calendar forward: REFUSED by primary %s: %s" % (cfg["primary"], st["refused"]))
    st["held"] = held
    if st.get("held"):
        print("calendar forward: held until %s: %s" % (st["held"].get("until"), st["held"].get("reason")))
    return 0


def main(argv):
    if argv in ([], ["--dry-run"]):
        return run(dry_run=bool(argv))
    if argv == ["status"]:
        return status()
    if argv and argv[0] in ("-h", "--help", "help"):
        print(__doc__.strip())
        return 0
    print("fleet inbox calendar forward: [--dry-run|status]", file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))

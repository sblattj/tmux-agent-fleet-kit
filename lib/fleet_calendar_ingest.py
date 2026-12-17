#!/usr/bin/env python3
"""fleet calendar ingest: write CAL-EVENT records from a peer fleet into a private Google sub-calendar per fleet.

  fleet calendar ingest XFER|PATH [--drop DIR] [--dry-run] [--json]

The sender side and the record schema are under 'CAL-EVENT' in INTERFACES.md. This is the primary fleet's side (INBOX's `fleet inbox poll` runs it on each new transfer, lib/fleet_calendar_trigger.py; no timer here): a relay
file transfer (a RELAY-FILE notice) carries cal-events.jsonl, one CAL-EVENT record per line, and this verb applies
it. XFER is the transfer id from the notice; PATH is the dropped transfer dir the notice names (<drop>/<fleet>/<xfer>)
or its cal-events.jsonl. Either way the transfer is looked up in <drop>/index.jsonl, and the sending fleet is the one
the relay recorded (its `from`), never the record's own `fleet` field: a record whose `fleet` differs is refused.

  opt-in   inbox.toml ($FLEET_INBOX_CONFIG, else <config dir>/inbox.toml), the shared table [calendar_forward]:
             enabled = false         the whole forward; off by default (the sender and conflicts parts add keys too)
             primary = "FLEET"       the designated primary fleet (the sender's key); a fleet that is not it refuses
             ingest_fleets = [...]   the fleets whose records this fleet writes; a fleet not named is refused. In
                                     both, a bare name is a fleet on the first relay, FLEET:RELAY one on a further
                                     relay (#888)
             ingest_token = "REF"    a credential reference (env:, keychain: or cmd:), never a literal; it must give
                                     a Google OAuth access token with the one scope
                                     https://www.googleapis.com/auth/calendar.app.created (make secondary calendars
                                     and write events on them; calendar.events alone cannot create a calendar)
  store    $FLEET_STATE/calendar/fleet-events/<fleet>.jsonl, mode 600: the latest applied CAL-EVENT per uid, one
           record per line as it came with names cut (#868; a cancel is kept as its op=cancel record). The
           conflicts part reads this dir.
  state    $FLEET_STATE/calendar/forward/state.json: per fleet the sub-calendar id. ingest.jsonl next to it logs one
           row per record: the transfer, the line number, the uid (when it is one), the result and, for a refusal,
           the reason. Never a title, time or attendee.

Per record, in file order:
  - validate: exactly the schema's keys (a key outside it is refused), v 1, fleet = the relay's fleet, uid 64 hex,
    op upsert|cancel, start/end ISO 8601 with an offset and end after start, allDay bool, busy busy|free|tentative,
    title 1..200 printable chars, attendees a list of initials (J.D.; a one-word first name from a sender before
    #868 is still taken), updated ISO with an offset.
  - no names (#868): an attendee that is not initials becomes its initial (Jane gives J.), and that name is cut out of
    the title; with this fleet's own [calendar_forward] attendees = "none" the attendees are dropped. The store and
    the event get the result, never the name.
    A cancel needs only v, fleet, uid, op and updated.
  - one way only, failing closed: unless [calendar_forward] primary is set and equals this fleet's relay.json
    self.name, every line is refused. The primary fleet's own name is refused too: its own times stay
    in busy.json for the conflict check (fleet `here`) and are never written to the store.
  - a record whose `updated` is not newer than the one already applied for that uid is skipped: a replayed file
    sends no write request at all. A cancel leaves a tombstone, so a late older upsert cannot bring the event back.
  - the fleet's sub-calendar ("Fleet FLEET") is created when the state has none (calendars.insert).
  - upsert: insert with the uid as the Google event id (a uid is lowercase hex, valid base32hex), or update it when
    it is known; a 409 on insert (the id exists, e.g. a cancelled event) becomes an update. Every event is private
    (visibility private), has no reminders and no Google attendees (the initials go in the description as
    "With: J.D., O.H.", or there is none), and is
    written with sendUpdates=none. busy maps to transparency opaque, free to transparent, tentative to status
    tentative. allDay writes date bodies (end date exclusive, as Google wants).
  - cancel: delete the event; a 404 or 410 counts as done.
--dry-run validates and prints what it would do; it sends no write request (no calendar is created) and changes no
state. Exit: 0 every record applied or skipped; 1 a record refused or a provider error; 2 usage or config; 3 the
token was refused or did not resolve (the line names the scope; hand it to AUTH with `fleet auth ask`).
Endpoint: FLEET_CALENDAR_GOOGLE_API (default https://www.googleapis.com/calendar/v3), as in fleet calendar add.
"""
import datetime
import json
import os
import re
import sys
import tempfile
import urllib.error
import urllib.parse
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)

import fleet_calendar_write as W  # noqa: E402

SCOPE = "https://www.googleapis.com/auth/calendar.app.created"
FILE_NAME = "cal-events.jsonl"
KEYS = ("v", "fleet", "uid", "op", "start", "end", "allDay", "busy", "title", "attendees", "updated")
CANCEL_KEYS = ("v", "fleet", "uid", "op", "updated")
BUSY = {"busy": ("opaque", "confirmed"), "free": ("transparent", "confirmed"), "tentative": ("opaque", "tentative")}
UID = re.compile(r"[0-9a-f]{64}")
# what a record may carry: initials (J.D.), or a one-word first name from a sender before #868 (no_names cuts it)
FIRST_NAME = re.compile(r"[^\W\d_][\w'.-]{0,39}")
INITIALS = re.compile(r"(?:[^\W\d_]\.){1,2}")
MAX_LINE = 8192
MAX_TITLE = 120
MAX_ATTENDEES = 20


class Refused(Exception):
    pass


class HttpError(W.ProviderError):
    """A provider error that keeps the HTTP code (the #650 ProviderError has none)."""

    def __init__(self, code, method):
        super().__init__("google %s answered HTTP %d" % (method, code))
        self.code = code


# ---------------------------------------------------------------- paths and config

def state_root():
    import fleet_mesh
    return os.path.join(fleet_mesh.state_dir(), "calendar", "forward")


def store_dir():
    import fleet_mesh
    return os.path.join(fleet_mesh.state_dir(), "calendar", "fleet-events")


def state_path():
    return os.path.join(state_root(), "state.json")


def log_path():
    return os.path.join(state_root(), "ingest.jsonl")


def load_forward():
    """{"token": REF, "fleets": [names], "primary": name}, or None when forwarding is off. The table is checked by
    fleet_inbox.forward_config, the one check for every [calendar_forward] key."""
    import fleet_inbox
    try:
        t = fleet_inbox.forward_config(fleet_inbox.config_path(), require_primary=False)
    except fleet_inbox.ConfigError as e:
        raise W.Usage(str(e))
    if not t["enabled"]:
        return None
    if t["ingest_fleets"] and not t["ingest_token"]:
        raise W.Usage("[calendar_forward] ingest_token must be a credential reference (env:, keychain: or cmd:), "
                      "not a literal")
    return {"token": t["ingest_token"], "fleets": list(t["ingest_fleets"]), "primary": t["primary"],
            "attendees": t["attendees"]}


def drop_root(arg):
    import fleet_relay
    if arg:
        return arg
    if os.environ.get("FLEET_RELAY_DROP") and not fleet_relay.relay_label():
        return os.environ["FLEET_RELAY_DROP"]
    try:
        cfg = fleet_relay.load_config()
    except Exception:
        cfg = {}
    d = (cfg.get("self") or {}).get("files_dir") if isinstance(cfg, dict) else None
    return d or fleet_relay.relay_dir("files")


def relay_drops(arg=None):
    """[(relay label, drop dir)], the first relay ("") always there; --drop DIR names one dir of one relay (#888)."""
    import fleet_relay
    rows = []
    for label in dict.fromkeys(["", *fleet_relay.relays()]):
        with fleet_relay.on_relay(label):
            rows.append((label, drop_root(None)))
    if arg:
        return [next((r for r in rows if os.path.realpath(r[1]) == os.path.realpath(arg)), ("", arg))]
    return rows


def locate(ref, arg=None):
    """find_transfer over every relay's drop dir. The fleet comes back as a stored ref: FLEET, or FLEET:LABEL for a
    peer on a further relay. An id found on two relays is refused, like one from two fleets."""
    import fleet_relay
    hits, error = [], None
    for label, drop in relay_drops(arg):
        try:
            fleet, xfer, path = find_transfer(ref, drop)
            hits.append((fleet_relay.ref(fleet, label), xfer, path))
        except W.Usage as e:
            error = error or e
    if not hits:
        raise error
    if len(hits) > 1:
        raise W.Usage("%s names transfers from more than one relay; give its dir (<drop>/<fleet>/<xfer>)" % ref)
    return hits[0]


def own_refs():
    """This fleet's own name on each relay it is on, as stored refs."""
    import fleet_relay
    out = []
    for label in fleet_relay.relays():
        with fleet_relay.on_relay(label):
            me = self_fleet()
        if me:
            out.append(fleet_relay.ref(me, label))
    return out


def self_fleet():
    """This fleet's name on the current relay (relay.json self.name), or None with no relay config."""
    import fleet_relay
    try:
        cfg = fleet_relay.load_config()
    except Exception:
        return None
    me = (cfg.get("self") or {}).get("name") if isinstance(cfg, dict) else None
    return me if isinstance(me, str) and me else None


def find_transfer(ref, drop):
    """(fleet, xfer, path of cal-events.jsonl) from <drop>/index.jsonl; the fleet is the relay's `from`."""
    index = os.path.join(drop, "index.jsonl")
    want = os.path.realpath(ref) if os.sep in ref or os.path.exists(ref) else None
    if want and os.path.basename(want) == FILE_NAME:
        want = os.path.dirname(want)
    rows = []
    try:
        with open(index, encoding="utf-8") as f:
            for line in f:
                try:
                    row = json.loads(line)
                except ValueError:
                    continue
                if isinstance(row, dict):
                    rows.append(row)
    except FileNotFoundError:
        raise W.Usage("no relay index in the drop dir: no file transfer has landed")
    hits = {}
    for row in rows:
        p = row.get("path")
        if not isinstance(p, str) or not isinstance(row.get("from"), str):
            continue
        if (want and os.path.realpath(p) == want) or (not want and row.get("xfer") == ref):
            hits[os.path.realpath(p)] = row
    if not hits:
        raise W.Usage("%s is not a transfer in the relay index" % ref)
    if len(hits) > 1:
        # transfer ids are unique per sending fleet only: name the dir instead
        raise W.Usage("%s names transfers from more than one fleet; give its dir (<drop>/<fleet>/<xfer>)" % ref)
    row = next(iter(hits.values()))
    f = os.path.join(row["path"], FILE_NAME)
    if not os.path.isfile(f):
        raise W.Usage("transfer %s has no %s" % (row.get("xfer"), FILE_NAME))
    return row["from"], row.get("xfer") or os.path.basename(row["path"]), f


# ---------------------------------------------------------------- state

def _write_private(path, text):
    os.makedirs(os.path.dirname(path), mode=0o700, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=os.path.dirname(path), prefix=".tmp.")
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(text)
        os.replace(tmp, path)
    except BaseException:
        if os.path.exists(tmp):
            os.unlink(tmp)
        raise


def load_state():
    try:
        with open(state_path(), encoding="utf-8") as f:
            d = json.load(f)
    except FileNotFoundError:
        return {"fleets": {}}
    except (OSError, ValueError):
        raise W.Usage("calendar forward state.json is unreadable; move it aside to start over")
    if not isinstance(d, dict) or not isinstance(d.get("fleets"), dict):
        raise W.Usage("calendar forward state.json has no fleets object")
    return d


def save_state(st):
    _write_private(state_path(), json.dumps(st, indent=1, sort_keys=True) + "\n")


def store_path(fleet):
    return os.path.join(store_dir(), fleet + ".jsonl")


def load_store(fleet):
    """{uid: record} from <fleet>.jsonl (rows that do not read are dropped; they are rewritten on the next save)."""
    out = {}
    try:
        with open(store_path(fleet), encoding="utf-8") as f:
            for line in f:
                try:
                    r = json.loads(line)
                except ValueError:
                    continue
                if isinstance(r, dict) and isinstance(r.get("uid"), str):
                    out[r["uid"]] = r
    except FileNotFoundError:
        pass
    return out


def save_store(fleet, recs):
    _write_private(store_path(fleet), "".join(json.dumps(recs[u], sort_keys=True) + "\n" for u in sorted(recs)))


def log(row):
    os.makedirs(state_root(), mode=0o700, exist_ok=True)
    row = dict(row, at=datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"))
    fd = os.open(log_path(), os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
    with os.fdopen(fd, "a", encoding="utf-8") as f:
        f.write(json.dumps(row, sort_keys=True) + "\n")


# ---------------------------------------------------------------- validation

def _instant(v, key):
    if not isinstance(v, str) or not v.strip():
        raise Refused("%s is not an ISO time" % key)
    s = v.strip()
    try:
        d = datetime.datetime.fromisoformat(s[:-1] + "+00:00" if s.endswith(("Z", "z")) else s)
    except ValueError:
        raise Refused("%s is not an ISO time" % key)
    if d.tzinfo is None:
        raise Refused("%s has no offset" % key)
    return d


def _date(v, key):
    if not isinstance(v, str) or not re.fullmatch(r"\d{4}-\d{2}-\d{2}", v):
        raise Refused("%s of an all-day event must be a date" % key)
    try:
        return datetime.date.fromisoformat(v)
    except ValueError:
        raise Refused("%s of an all-day event must be a date" % key)


def initials_of(n):
    """J.D. stays J.D.; a first name from a sender before #868 becomes its initial (Jane gives J.)."""
    if INITIALS.fullmatch(n) and n == n.upper():
        return n
    parts = [w for w in re.split(r"[\s.]+", n) if w]
    return "".join(w[0].upper() + "." for w in parts[:1] + parts[1:][-1:])


def no_names(title, attendees, mode="initials"):
    """(title, attendees) with no name in either (#868): attendees as initials ([] when this fleet's own
    [calendar_forward] attendees = "none"), and a name an older sender left in the title cut out of it."""
    names = [n for n in attendees if not (INITIALS.fullmatch(n) and n == n.upper())]
    for n in names:
        for w in re.split(r"[\s.]+", n):
            if len(w) > 1:
                title = re.sub(r"(?i)(?<!\w)%s(?!\w)" % re.escape(w), " ", title)
    if names:
        title = " ".join(title.split()).strip(" -:|,/;") or "busy"
    out = []
    for n in attendees if mode == "initials" else []:
        i = initials_of(n)
        if i not in out:
            out.append(i)
    return title, out


def validate(rec, fleet, attendees="initials"):
    """The checked record, with no name in it (no_names). Raises Refused with a reason that names no value of the
    record."""
    if not isinstance(rec, dict):
        raise Refused("not a JSON object")
    extra = sorted(set(rec) - set(KEYS))
    if extra:
        raise Refused("fields outside the CAL-EVENT schema: %s" % ", ".join(k[:40] for k in extra[:5]))
    if rec.get("v") != 1 or isinstance(rec.get("v"), bool):
        raise Refused("v must be 1")
    if rec.get("fleet") != fleet:
        raise Refused("fleet does not match the sending fleet")
    if not isinstance(rec.get("uid"), str) or not UID.fullmatch(rec["uid"]):
        raise Refused("uid must be 64 lowercase hex")
    if rec.get("op") not in ("upsert", "cancel"):
        raise Refused("op must be upsert or cancel")
    need = CANCEL_KEYS if rec["op"] == "cancel" else KEYS
    missing = [k for k in need if k not in rec]
    if missing:
        raise Refused("missing fields: %s" % ", ".join(missing))
    if rec["op"] == "cancel" and set(rec) != set(CANCEL_KEYS):
        raise Refused("a cancel carries only v, fleet, uid, op and updated")
    out = {"uid": rec["uid"], "op": rec["op"], "updated": _instant(rec["updated"], "updated")}
    if rec["op"] == "cancel":
        return out
    if not isinstance(rec["allDay"], bool):
        raise Refused("allDay must be true or false")
    if rec["allDay"]:
        start, end = _date(rec["start"], "start"), _date(rec["end"], "end")
    else:
        start, end = _instant(rec["start"], "start"), _instant(rec["end"], "end")
    if end <= start:
        raise Refused("end is not after start")
    if rec["busy"] not in BUSY:
        raise Refused("busy must be busy, free or tentative")
    t = rec["title"]
    if not isinstance(t, str) or not t.strip() or len(t) > MAX_TITLE or any(not c.isprintable() for c in t):
        raise Refused("title must be 1..%d printable characters" % MAX_TITLE)
    a = rec["attendees"]
    if not isinstance(a, list) or len(a) > MAX_ATTENDEES or len(set(a)) != len(a) or \
            not all(isinstance(n, str) and FIRST_NAME.fullmatch(n) for n in a):
        raise Refused("attendees must be at most %d distinct initials" % MAX_ATTENDEES)
    title, a = no_names(t.strip(), a, attendees)
    out.update(start=start, end=end, allDay=rec["allDay"], busy=rec["busy"], title=title, attendees=a)
    return out


def newer(rec, known):
    if not known:
        return True
    try:
        return rec["updated"] > _instant(known.get("updated"), "updated")
    except Refused:
        return True


# ---------------------------------------------------------------- google

def call(token, method, url, body=None):
    h = {"Authorization": "Bearer " + token, "Accept": "application/json"}
    data = None
    if body is not None:
        data = json.dumps(body).encode("utf-8")
        h["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, method=method, headers=h)
    opener = urllib.request.build_opener(W._SameHostRedirects)
    try:
        with opener.open(req, timeout=W.TIMEOUT) as r:
            raw = r.read()
    except urllib.error.HTTPError as e:
        if e.code in (401, 403):
            raise W.AuthNeeded("google refused the token (HTTP %d)" % e.code) from None
        raise HttpError(e.code, method) from None
    except (urllib.error.URLError, OSError) as e:
        raise W.ProviderError("google %s failed: %s" % (method, type(e).__name__)) from None
    if not raw:
        return {}
    try:
        return json.loads(raw.decode("utf-8"))
    except (ValueError, UnicodeDecodeError):
        raise W.ProviderError("google %s printed no JSON" % method) from None


def event_body(rec):
    transparency, status = BUSY[rec["busy"]]
    if rec["allDay"]:
        when = lambda d: {"date": d.isoformat()}  # noqa: E731
    else:
        when = lambda d: {"dateTime": d.isoformat()}  # noqa: E731
    b = {"summary": rec["title"], "start": when(rec["start"]), "end": when(rec["end"]),
         "transparency": transparency, "status": status, "visibility": "private",
         "reminders": {"useDefault": False}, "attendees": []}
    if rec["attendees"]:
        b["description"] = "With: " + ", ".join(rec["attendees"])
    return b


class Google:
    def __init__(self, token):
        self.base, self.token = W.api_base("google"), token

    def _ev(self, cal, ev_id=""):
        u = self.base + "/calendars/" + W._q(cal) + "/events"
        return u + ("/" + W._q(ev_id) if ev_id else "")

    def create_calendar(self, fleet):
        doc = call(self.token, "POST", self.base + "/calendars",
                   {"summary": "Fleet %s" % fleet, "description": "Events forwarded from fleet %s" % fleet})
        if not isinstance(doc, dict) or not isinstance(doc.get("id"), str) or not doc["id"]:
            raise W.ProviderError("google created a calendar but gave no id")
        return doc["id"]

    def upsert(self, cal, uid, body, known):
        if known:
            try:
                call(self.token, "PUT", self._ev(cal, uid) + "?sendUpdates=none", body)
                return "updated"
            except HttpError as e:
                if e.code not in (404, 410):
                    raise W.ProviderError(str(e)) from None
        try:
            call(self.token, "POST", self._ev(cal) + "?sendUpdates=none", dict(body, id=uid))
            return "created"
        except HttpError as e:
            if e.code != 409:
                raise W.ProviderError(str(e)) from None
        try:
            call(self.token, "PUT", self._ev(cal, uid) + "?sendUpdates=none", body)
        except HttpError as e:
            raise W.ProviderError(str(e)) from None
        return "updated"

    def delete(self, cal, uid):
        try:
            call(self.token, "DELETE", self._ev(cal, uid) + "?sendUpdates=none")
            return "deleted"
        except HttpError as e:
            if e.code in (404, 410):
                return "gone"
            raise W.ProviderError(str(e)) from None


# ---------------------------------------------------------------- ingest

def ingest(fleet, xfer, path, dry_run=False, api=None):
    """The per-line results and the exit code. Writes the store, state and log unless dry_run."""
    fw = load_forward()
    results = []

    def note(line, uid, result, reason=None):
        results.append({"line": line, "uid": uid, "result": result, "reason": reason})
        if not dry_run:
            log({"from": fleet, "xfer": xfer, "line": line, "uid": uid, "result": result, "reason": reason})

    lines = []
    with open(path, encoding="utf-8", errors="replace") as f:
        for n, raw in enumerate(f, 1):
            if raw.strip():
                lines.append((n, raw))
    import fleet_relay
    me = own_refs()
    # one way only, and fail closed: with no primary named, or no relay name for this fleet, nothing is written
    not_primary = fw is not None and (not fw["primary"] or fw["primary"] not in me)
    if fw is None or not_primary or fleet not in fw["fleets"] or fleet in me:
        why = ("calendar forwarding is off" if fw is None else
               "[calendar_forward] primary is not set" if not fw["primary"] else
               "this fleet has no relay name (relay.json self.name)" if not me else
               "this fleet is not the primary fleet" if not_primary else
               "the primary fleet's own events are not ingested" if fleet in me else
               "fleet %s is not opted in" % fleet)
        for n, _ in lines:
            note(n, None, "refused", why)
        return results, 1
    if not fleet_relay.is_ref(fleet):  # the store file is named for it
        raise ValueError("invalid fleet name: %r" % (fleet,))
    sender = fleet_relay.split_ref(fleet)[0]  # the name its records carry
    st = load_state()
    fs = st["fleets"].setdefault(fleet, {"calendar_id": None})
    store = load_store(fleet)
    g = api
    code = 0
    for n, raw in lines:
        uid = None
        try:
            if len(raw) > MAX_LINE:
                raise Refused("line longer than %d bytes" % MAX_LINE)
            try:
                rec = json.loads(raw)
            except ValueError:
                raise Refused("not JSON")
            if isinstance(rec, dict) and isinstance(rec.get("uid"), str) and UID.fullmatch(rec["uid"]):
                uid = rec["uid"]
            chk = validate(rec, sender, fw["attendees"])
        except Refused as e:
            note(n, uid, "refused", str(e))
            code = 1
            continue
        known = store.get(uid)
        if not newer(chk, known):
            note(n, uid, "skipped", "not newer than the applied version")
            continue
        live = known is not None and known.get("op") == "upsert"
        if dry_run:
            if chk["op"] == "upsert" and not fs.get("calendar_id"):
                note(n, uid, "would-create-calendar")
            note(n, uid, "would-" + ("delete" if chk["op"] == "cancel" else ("update" if live else "create")))
            continue
        if g is None:
            g = Google(W.resolve_token(fw["token"]))
        if chk["op"] == "cancel":
            res = g.delete(fs["calendar_id"], uid) if fs.get("calendar_id") else "gone"
        else:
            if not fs.get("calendar_id"):
                fs["calendar_id"] = g.create_calendar(fleet)
                save_state(st)
                note(n, uid, "created-calendar")
            res = g.upsert(fs["calendar_id"], uid, event_body(chk), live)
        # what is stored is what was written: no name an older sender sent is kept (#868)
        store[uid] = dict(rec, title=chk["title"], attendees=chk["attendees"]) if chk["op"] == "upsert" else rec
        save_store(fleet, store)
        note(n, uid, res)
    return results, code


def parse(argv):
    a = {"ref": None, "drop": None, "dry_run": False, "json": False}
    i = 0
    while i < len(argv):
        x = argv[i]
        if x == "--dry-run":
            a["dry_run"] = True
        elif x == "--json":
            a["json"] = True
        elif x == "--drop":
            i += 1
            if i >= len(argv):
                raise W.Usage("--drop needs a dir")
            a["drop"] = argv[i]
        elif x.startswith("-"):
            raise W.Usage("unknown option %s" % x)
        elif a["ref"] is None:
            a["ref"] = x
        else:
            raise W.Usage("one transfer at a time")
        i += 1
    if not a["ref"]:
        raise W.Usage("usage: fleet calendar ingest XFER|PATH [--drop DIR] [--dry-run] [--json]")
    return a


def cmd_ingest(argv):
    try:
        a = parse(argv)
        fleet, xfer, path = locate(a["ref"], a["drop"])
        results, code = ingest(fleet, xfer, path, a["dry_run"])
    except W.Usage as e:
        sys.stderr.write("fleet calendar ingest: %s\n" % e)
        return 2
    except W.AuthNeeded as e:
        sys.stderr.write("fleet calendar ingest: %s; the token needs the scope %s; hand it to AUTH "
                         "(fleet auth ask)\n" % (e, SCOPE))
        return 3
    except W.ProviderError as e:
        sys.stderr.write("fleet calendar ingest: %s\n" % e)
        return 1
    if a["json"]:
        print(json.dumps({"from": fleet, "xfer": xfer, "dry_run": a["dry_run"], "results": results}))
    else:
        for r in results:
            print("line %d %s %s%s" % (r["line"], (r["uid"] or "-")[:12], r["result"],
                                       ": " + r["reason"] if r["reason"] else ""))
    return code


if __name__ == "__main__":
    sys.exit(cmd_ingest(sys.argv[1:]))

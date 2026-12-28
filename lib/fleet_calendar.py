#!/usr/bin/env python3
"""INBOX calendar kind (issue #596): a read-only calendar, times only, that never leaves this fleet.

  fleet inbox calendar whosaid [--days N] [--cache DIR]
      Adapter: read whosaid's offline Teams calendar cache (`whosaid teams calendar events --json`, no sign-in, no
      network) and print one JSONL item per event with id EVENTID@LASTMODIFIED, so a move or a cancel is a new item,
      plus one coverage line. FLEET_WHOSAID_BIN names another whosaid (tests). --cache DIR, else
      FLEET_WHOSAID_TEAMS_CACHE, names the IndexedDB dir whosaid reads (issue #632; on Linux, Chrome's Teams web store
      <profile>/Default/IndexedDB/https_teams.cloud.microsoft_0.indexeddb.leveldb); it reaches whosaid as
      WHOSAID_TEAMS_CACHE. With neither, whosaid keeps its own default (WHOSAID_TEAMS_CACHE or the Teams app's).
  fleet inbox calendar busy
      Run every enabled, accepted calendar source once and write $FLEET_STATE/calendar/busy.json (0600): busy blocks
      as start and end only, and the window each source covers. No model, no seen ids marked. `fleet schedule` runs it.
  fleet inbox calendar now [--json]
      Read busy.json: busy now, until when, the next block, and whether now is inside a covered window.
  fleet inbox calendar forward [--dry-run|status]
      Issue #651, opt-in ([calendar_forward] in inbox.toml, off by default): scrubbed CAL-EVENT records to the
      primary fleet's INBOX over the relay (lib/fleet_calendar_forward.py).
  fleet inbox calendar conflicts [--json] [--no-mark]
      Overlapping busy events of the merged calendar as CAL-CONFLICT lines for DECIDE (lib/fleet_calendar_conflicts.py).

A calendar item from any source is cut down by the kit to id, time, start, end, allDay, status and showAs; its
title, attendees, organizer, body and links are dropped here, whatever the source printed. A line with a
`coverage` object ({"from", "to", "syncedAt", "changesOnly"}) is not an item: the poll drops it, the busy job reads it.
Outside a source's covered window the answer is unknown, never free.
The one way calendar data leaves the fleet is the opt-in forward (#651): `fleet inbox calendar forward` runs the
sources with FLEET_CALENDAR_FORWARD=1 (the whosaid adapter then adds `title` and attendee names, nothing else), scrubs
them on this side and sends only a `cal-events.jsonl` whose every line is a scrubbed CAL-EVENT record.
Clock: FLEET_NOW (epoch seconds, tests), else the wall clock.
"""
import datetime
import hashlib
import json
import os
import re
import subprocess
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)
import fleet_state_guard  # noqa: E402,F401  only the installed kit uses the real records

KIND = "calendar"
SOON_SECONDS = 24 * 3600
STATUSES = ("confirmed", "tentative", "cancelled")
SHOW_AS = {"busy": "busy", "free": "free", "tentative": "tentative", "oof": "away", "away": "away",
           "workingelsewhere": "busy", "unknown": "busy"}
DEFAULT_DAYS = 14
BUSY_VERSION = 1
_DATE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


# ---------------------------------------------------------------- time

def now():
    v = os.environ.get("FLEET_NOW")
    try:
        if v:
            return float(v)
    except ValueError:
        pass
    return datetime.datetime.now(datetime.timezone.utc).timestamp()


def _zone(tz):
    """The zone a naive time is read in: an IANA name the item gives, else this machine's own (a floating time)."""
    if isinstance(tz, str) and tz.strip():
        try:
            from zoneinfo import ZoneInfo
            return ZoneInfo(tz.strip())
        except Exception:
            pass
    return None


def parse_time(v, tz=None):
    """Epoch seconds for an ISO time (Z or offset) or a YYYY-MM-DD date (UTC midnight). A time with no zone is wall
    time: read in `tz` when it names a known zone, else in this machine's zone, never guessed as UTC."""
    if not isinstance(v, str) or not v.strip():
        return None
    s = v.strip()
    try:
        if _DATE.match(s):
            d = datetime.datetime.strptime(s, "%Y-%m-%d")
        else:
            d = datetime.datetime.fromisoformat(s[:-1] + "+00:00" if s.endswith(("Z", "z")) else s)
    except ValueError:
        return None
    if d.tzinfo is None:
        if _DATE.match(s):
            d = d.replace(tzinfo=datetime.timezone.utc)
        else:
            zone = _zone(tz)
            return d.replace(tzinfo=zone).timestamp() if zone else d.timestamp()  # naive .timestamp() = local
    return d.timestamp()


def iso(t):
    return datetime.datetime.fromtimestamp(t, datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _iso_or_none(v):
    t = parse_time(v)
    return None if t is None else iso(t)


# ---------------------------------------------------------------- the kit's own cut of an item

def is_coverage(item):
    return isinstance(item.get("coverage"), dict)


def status_of(item):
    if item.get("cancelled") is True or str(item.get("method") or "").upper() == "CANCEL":
        return "cancelled"
    st = str(item.get("status") or "").strip().lower()
    return st if st in STATUSES else "confirmed"


def show_as_of(item):
    v = item.get("showAs", item.get("show_as"))
    return SHOW_AS.get(re.sub(r"[^a-z]", "", str(v).lower()), "busy") if v not in (None, "") else "busy"


def clean(item):
    """The only fields of a calendar item the kit keeps. A subject is made here from the times, never taken in."""
    start, end = parse_time(item.get("start"), item.get("tz")), parse_time(item.get("end"), item.get("tz"))
    all_day = item.get("allDay", item.get("all_day")) is True or (isinstance(item.get("start"), str)
                                                                  and bool(_DATE.match(item["start"].strip())))
    if start is not None and (end is None or end < start):
        end = start
    st = status_of(item)
    out = {"id": item["id"], "kind": KIND, "time": _iso_or_none(item.get("time") or item.get("changedAt")),
           "start": iso(start) if start is not None else None, "end": iso(end) if end is not None else None,
           "allDay": all_day, "status": st, "showAs": show_as_of(item)}
    out["subject"] = subject(out)
    return out


def subject(c):
    if not c["start"]:
        return "calendar event, time unknown (%s)" % c["status"]
    when = c["start"][:10] + " all day" if c["allDay"] else "%s %s-%s UTC" % (
        c["start"][:10], c["start"][11:16], (c["end"] or c["start"])[11:16])
    extra = "" if c["status"] == "confirmed" else " " + c["status"]
    shown = "" if c["showAs"] == "busy" else " (shown as %s)" % c["showAs"]
    return "calendar %s%s%s" % (when, extra, shown)


def category(item, at=None):
    """(category, priority). A change to an event that is under way or starts within 24 hours goes to DECIDE as
    attention; everything else waits in the backlog as an update. The item's own category is never read."""
    at = now() if at is None else at
    start, end = parse_time(item.get("start"), item.get("tz")), parse_time(item.get("end"), item.get("tz"))
    if start is None:
        return "attention", 0  # can't tell when: the human sees it
    end = end if end is not None and end >= start else start
    if end >= at and start <= at + SOON_SECONDS:
        return "attention", 2
    return "update", 0


# ---------------------------------------------------------------- whosaid adapter

def whosaid_bin():
    return os.environ.get("FLEET_WHOSAID_BIN") or "whosaid"


def _attendee_names(ev):
    """Display names only (never an email) for the opt-in forward; the sender's scrubber cuts them to initials
    (#868)."""
    out = []
    for a in ev.get("attendees") or []:
        name = a.get("name") if isinstance(a, dict) else a
        if isinstance(name, str) and name.strip() and "@" not in name:  # an email shown as a name is no name
            out.append(name.strip())
    return out


def from_whosaid(doc, forward=False):
    """Map `whosaid teams calendar events --json` to calendar items plus one coverage line. With `forward` (the #651
    sender sets FLEET_CALENDAR_FORWARD=1) each item also carries `title` and `attendees` (names) for its scrubber."""
    lines = []
    for ev in doc.get("events") or []:
        if not isinstance(ev, dict) or not ev.get("id") or not ev.get("start"):
            continue
        lm = ev.get("last_modified")
        if not isinstance(lm, str) or not lm.strip():
            # no change stamp: a digest of what makes a change, so a move or a cancel still gives a new id
            key = json.dumps([ev.get("start"), ev.get("end"), bool(ev.get("cancelled")), ev.get("show_as")])
            lm = "v" + hashlib.sha256(key.encode()).hexdigest()[:12]
        lines.append({"id": "%s@%s" % (ev["id"], lm.strip()), "time": lm if parse_time(lm) else None,
                      "start": ev.get("start"), "end": ev.get("end"), "allDay": ev.get("all_day") is True,
                      "status": "cancelled" if ev.get("cancelled") else (
                          "tentative" if str(ev.get("response") or "").lower().startswith("tentative") else "confirmed"),
                      "showAs": show_as_of({"showAs": ev.get("show_as")})})
        if forward:
            lines[-1]["title"] = ev.get("subject") if isinstance(ev.get("subject"), str) else ""
            lines[-1]["attendees"] = _attendee_names(ev)
    win, cov = doc.get("window") or {}, doc.get("covers") or {}
    lo = [t for t in (parse_time(win.get("from")), parse_time(cov.get("first_start"))) if t is not None]
    hi = [t for t in (parse_time(win.get("to")), parse_time(cov.get("last_start"))) if t is not None]
    frm = max(lo) if len(lo) == 2 else None
    to = min(hi) if len(hi) == 2 else None
    if frm is None or to is None or to < frm:
        frm = to = None
    lines.append({"id": "coverage@whosaid", "coverage": {
        "from": iso(frm) if frm is not None else None, "to": iso(to) if to is not None else None,
        "syncedAt": _iso_or_none(doc.get("synced_at")), "changesOnly": False}})
    return lines


def cmd_whosaid(argv):
    days, cache = DEFAULT_DAYS, None
    i = 0
    while i < len(argv):
        if argv[i] == "--days" and i + 1 < len(argv) and argv[i + 1].isdigit() and 0 < int(argv[i + 1]) <= 120:
            days = int(argv[i + 1])
            i += 2
            continue
        if argv[i] == "--cache" and i + 1 < len(argv) and argv[i + 1].strip():
            cache = argv[i + 1]
            i += 2
            continue
        print("fleet inbox calendar whosaid: unknown argument %s (--days 1..120, --cache DIR)" % argv[i],
              file=sys.stderr)
        return 2
    if cache is None:
        cache = os.environ.get("FLEET_WHOSAID_TEAMS_CACHE", "").strip() or None
    env = None
    if cache is not None:
        # issue #632: a source cmd is argv with no shell, so the kit expands ~ and hands whosaid the dir itself
        cache = os.path.expanduser(cache)
        if not os.path.isdir(cache):
            print("calendar whosaid: cache %s is not a directory" % cache, file=sys.stderr)
            return 1
        env = dict(os.environ, WHOSAID_TEAMS_CACHE=cache)
    argv = [whosaid_bin(), "teams", "calendar", "events", "--json", "--cancelled", "--free",
            "--from", "today", "--days", str(days), "--limit", "0"]
    try:
        p = subprocess.run(argv, stdin=subprocess.DEVNULL, capture_output=True, timeout=120, env=env)
    except (OSError, subprocess.SubprocessError) as e:
        print("calendar whosaid: cannot run whosaid: %s" % type(e).__name__, file=sys.stderr)
        return 1
    if p.returncode != 0:
        print("calendar whosaid: whosaid exit %d" % p.returncode, file=sys.stderr)  # its stderr may name a meeting
        return 1
    try:
        doc = json.loads(p.stdout.decode("utf-8"))
        if not isinstance(doc, dict):
            raise ValueError("not an object")
    except (ValueError, UnicodeDecodeError):
        print("calendar whosaid: whosaid printed no JSON object", file=sys.stderr)
        return 1
    for line in from_whosaid(doc, forward=os.environ.get("FLEET_CALENDAR_FORWARD") == "1"):
        print(json.dumps(line))
    return 0


# ---------------------------------------------------------------- one invite, two copies

MAIL_REFS_DAYS = 30


def mail_refs_path():
    import fleet_inbox as I
    return os.path.join(I.state_dir(), "calendar-mail-refs.json")


def mail_ref(item_id):
    return hashlib.sha256(("mail\0" + str(item_id)).encode("utf-8", "replace")).hexdigest()[:32]


def invite_mail_refs(texts, at, mark):
    """Digests (mail_ref) of the mail item ids that a calendar item names in its `mail` field (an invite parsed from
    that mail). The calendar copy wins: INBOX drops a mail item whose mail_ref is here. Kept 30 days, digests only, so a mail that comes in a later
    poll than its invite is dropped too. `mark` False reads and writes nothing new to disk."""
    import fleet_inbox as I
    refs = {}
    try:
        with open(mail_refs_path(), encoding="utf-8") as f:
            got = json.load(f)
        if isinstance(got, dict):
            refs = {k: v for k, v in got.items() if isinstance(k, str) and isinstance(v, (int, float))
                    and v >= at - MAIL_REFS_DAYS * 86400}
    except (OSError, ValueError):
        pass
    before = dict(refs)
    for text in texts:
        for o in I.parse_items(text or "")[0]:
            m = o.get("mail")
            if isinstance(m, str) and m and not is_coverage(o):
                refs.setdefault(mail_ref(m), int(at))
    if mark and refs != before:
        from fleet_watch_active import _write_private
        os.makedirs(os.path.dirname(mail_refs_path()), mode=0o700, exist_ok=True)
        _write_private(mail_refs_path(), refs)
    return set(refs)


# ---------------------------------------------------------------- busy.json

def busy_dir():
    import fleet_mesh as mesh
    return os.path.join(mesh.state_dir(), "calendar")


def busy_path():
    return os.path.join(busy_dir(), "busy.json")


def calendar_sources(cfg, switches):
    return [n for n in sorted(cfg) if cfg[n]["kind"] == KIND and switches.get(KIND)]


def short_error(e):
    return str(e).split(":", 1)[0][:60]  # an exporter's own stderr line may hold a title: keep the kind of fault only


# A source's last failure (#1036): the `lastErrors` map {source: {"error", "at"}} of busy.json and forward-state.json.
# It is history only: whether a source works now is its latest run's `ok`.

def kept_error(err, at):
    what = short_error(err)
    if what.startswith("cannot run "):  # short_error leaves the command's path in that one
        what = "cannot run"
    return {"error": what, "at": iso(at)}


def kept_entry(e):
    """A well-formed {"error", "at"} of a kept failure, or None."""
    if isinstance(e, dict) and isinstance(e.get("error"), str) and parse_time(e.get("at")) is not None:
        return {"error": e["error"], "at": e["at"]}
    return None


def kept_errors(doc):
    """The well-formed lastErrors of a busy.json or forward-state.json document; {} for an older file."""
    got = doc.get("lastErrors") if isinstance(doc, dict) else None
    return {n: kept_entry(e) for n, e in (got.items() if isinstance(got, dict) else ()) if kept_entry(e)}


def read_state(filename):
    """calendar/FILENAME as a dict; {} when it is missing or unreadable."""
    try:
        with open(os.path.join(busy_dir(), filename), encoding="utf-8") as f:
            doc = json.load(f)
    except (OSError, ValueError, RecursionError):
        return {}
    return doc if isinstance(doc, dict) else {}


def failure_line(label, e, at=None):
    """`LABEL: last failed AGE ago (AT): ERROR` for a kept_entry."""
    s = max(0, int((now() if at is None else at) - parse_time(e["at"])))
    age = "%ds" % s if s < 60 else "%dm" % (s // 60) if s < 3600 else \
        "%dh" % (s // 3600) if s < 86400 else "%dd" % (s // 86400)
    return "%s: last failed %s ago (%s): %s" % (label, age, e["at"], e["error"])


def failure_lines(errors):
    return [failure_line("calendar source %s" % n, e) for n, e in sorted(errors.items())]


def event_key(item_id):
    """The event an item id is a version of: UID@VERSION gives UID, and UID@VERSION#RECURRENCE-ID keeps the
    occurrence (one changed occurrence of a series is its own event)."""
    m = re.match(r"^(.*)@[^@#]*(#.*)?$", item_id)
    return m.group(1) + (m.group(2) or "") if m else item_id


def blocks(items):
    """Busy blocks, times only: the latest version of each event, not cancelled, not free."""
    latest = {}
    for o in items:
        key = event_key(o["id"])
        prev = latest.get(key)
        if prev is None or (o.get("time") or "") >= (prev.get("time") or ""):
            latest[key] = o
    out = set()
    for o in latest.values():
        if o["status"] == "cancelled" or o["showAs"] == "free" or not o["start"]:
            continue
        out.add((o["start"], o["end"] or o["start"], o["status"] == "tentative" or o["showAs"] == "tentative"))
    return [dict({"start": s, "end": e}, **({"tentative": True} if t else {})) for s, e, t in sorted(out)]


def cmd_busy(argv):
    if argv:
        print("fleet inbox calendar busy: takes no arguments", file=sys.stderr)
        return 2
    import fleet_inbox as I
    import fleet_inbox_sources as S
    from fleet_watch_active import _write_private
    cfg, switches = I.load_config(I.config_path())
    names = calendar_sources(cfg, switches)
    path = busy_path()
    last = kept_errors(read_state("busy.json"))
    if not names:
        if os.path.exists(path):  # a source went away: say unknown, never leave an old answer standing
            os.makedirs(busy_dir(), mode=0o700, exist_ok=True)
            _write_private(path, dict({"version": BUSY_VERSION, "generatedAt": iso(now()), "sources": {}, "busy": []},
                                      **({"lastErrors": last} if last else {})))
        print("calendar busy: no calendar source is on")
        return 0
    try:
        doc, _ = S.load(cfg)
    except S.ListError:
        print("calendar busy: the accepted list is unreadable", file=sys.stderr)
        return 1
    sources, every, failed = {}, [], 0
    for n in names:
        src = cfg[n]
        if not S.is_read(doc, n, src):
            sources[n] = {"ok": False, "error": "not accepted", "covers": None}
            continue
        with S.handed(doc, n, src) as env:
            text, err = I.run_source(src["cmd"], src["timeout"], env)
        if err:
            failed += 1
            last[n] = kept_error(err, now())
            sources[n] = {"ok": False, "error": short_error(err), "covers": None}
            continue
        items, _ = I.parse_items(text)
        cov = next((o["coverage"] for o in items if is_coverage(o)), None)
        kept = [clean(o) for o in items if not is_coverage(o) and S.lets_through(doc, n, src, o)]
        every += kept
        covers = None
        if cov is not None:
            frm, to = _iso_or_none(cov.get("from")), _iso_or_none(cov.get("to"))
            covers = {"from": frm, "to": to} if frm and to else None
        sources[n] = {"ok": True, "covers": covers, "syncedAt": _iso_or_none((cov or {}).get("syncedAt")),
                      "changesOnly": (cov or {}).get("changesOnly") is True, "events": len(kept)}
    os.makedirs(busy_dir(), mode=0o700, exist_ok=True)
    out = {"version": BUSY_VERSION, "generatedAt": iso(now()), "sources": sources, "busy": blocks(every)}
    if last:
        out["lastErrors"] = last
    _write_private(path, out)
    print("calendar busy: %d source(s), %d busy block(s), %d failed" % (len(names), len(out["busy"]), failed))
    return 1 if failed and failed == len(names) else 0


def answer(doc, at=None):
    """{busy, until, next, covered} from a busy.json document. covered False means unknown, never free."""
    at = now() if at is None else at
    covered = False
    for s in (doc.get("sources") or {}).values():
        c = s.get("covers") if isinstance(s, dict) else None
        if c and not s.get("changesOnly") and parse_time(c.get("from")) is not None \
                and parse_time(c["from"]) <= at <= (parse_time(c.get("to")) or 0) + 86400:
            covered = True
    busy_until, nxt = None, None
    for b in doc.get("busy") or []:
        s, e = parse_time(b.get("start")), parse_time(b.get("end"))
        if s is None or e is None:
            continue
        if s <= at < e:
            busy_until = max(busy_until or e, e)
        elif s > at and (nxt is None or s < parse_time(nxt["start"])):
            nxt = {"start": b["start"], "end": b["end"]}
    return {"at": iso(at), "busy": busy_until is not None, "until": iso(busy_until) if busy_until else None,
            "next": nxt, "covered": covered}


def cmd_now(argv):
    as_json = argv == ["--json"]
    if argv and not as_json:
        print("fleet inbox calendar now: [--json]", file=sys.stderr)
        return 2
    try:
        with open(busy_path(), encoding="utf-8") as f:
            doc = json.load(f)
    except FileNotFoundError:
        doc = {}
    except (OSError, ValueError):
        print("calendar now: busy.json is unreadable", file=sys.stderr)
        return 1
    a = answer(doc if isinstance(doc, dict) else {})
    if as_json:
        print(json.dumps(a))
    elif not a["covered"] and not a["busy"]:
        print("calendar unknown at %s: no source covers now" % a["at"])
    else:
        print("calendar %s%s%s" % ("busy until %s" % a["until"] if a["busy"] else "free now",
                                   "" if a["covered"] else " (outside the covered window)",
                                   ", next %s-%s" % (a["next"]["start"], a["next"]["end"]) if a["next"] else ""))
    return 0


# ---------------------------------------------------------------- never relayed

def private_paths():
    """Calendar state that never crosses to a peer fleet: busy.json, and INBOX's seen and backlog files of calendar
    sources. The personal-fleet busy/free opt-in waits on the fleet type (#577); until then nothing crosses."""
    import fleet_inbox as I
    out = [busy_dir()]
    try:
        out.append(mail_refs_path())
        out.append(I.last_errors_path())  # may name a calendar source's fault (#1039)
        cfg, _ = I.load_config(I.config_path())
    except Exception:  # an unreadable config must not open the gate: block every INBOX state file then
        return out + [I.state_dir()]
    for n, src in cfg.items():
        if src["kind"] == KIND:
            out += [I.seen_path(n), I.backlog_path(n)]
    return out


def refuses_file(path):
    """Why a relay send-file must refuse PATH, or None. A `cal-events.jsonl` goes only while the forward is on and
    only when every line is a scrubbed CAL-EVENT record (#651)."""
    real = os.path.realpath(path)
    if os.path.basename(real) == "cal-events.jsonl":
        import fleet_calendar_forward as F
        why = F.refuses_events_file(real)
        if why:
            return why
    for p in private_paths():
        rp = os.path.realpath(p)
        if real == rp or real.startswith(rp.rstrip(os.sep) + os.sep) or real.startswith(rp + "."):
            return "calendar data never leaves this fleet (#596)"
    return None


_TEXT_MARKS = (re.compile(r'"kind"\s*:\s*"calendar"'),
               re.compile(r"\bcalendar (?:\d{4}-\d{2}-\d{2} |busy until |free now|unknown at )"),
               re.compile(r'"busy"\s*:\s*\[.*"generatedAt"|"generatedAt".*"busy"\s*:\s*\[', re.S),
               re.compile(r"\bcalendar (?:source \S+|forward|read job): last failed "),
               re.compile(r'"(?:lastErrors|lastRunError|lastStop)"\s*:\s*\{\s*"'),
               re.compile(r"\bCAL-CONFLICT(?:-CLEAR)? cc-[0-9a-f]{12}\b"))


def refuses_text(text):
    """Why a relay message must be refused, or None: it carries a calendar item, a busy answer or busy.json."""
    if not isinstance(text, str):
        return None
    names = []
    try:
        import fleet_inbox as I
        cfg, _ = I.load_config(I.config_path())
        names = [n for n, src in cfg.items() if src["kind"] == KIND]
    except Exception:
        pass
    if re.search(r"\binbox source [a-z0-9_-]+: last failed ", text):
        return "an inbox source's failures never leave this fleet (#1039)"
    if any(m.search(text) for m in _TEXT_MARKS) or any(
            re.search(r"(?m)^\s*INBOX %s " % re.escape(n), text) or '"source": "%s"' % n in text for n in names):
        return "calendar data never leaves this fleet (#596)"
    return None


def main(argv):
    if not argv or argv[0] in ("-h", "--help", "help"):
        print(__doc__.strip(), file=sys.stdout if argv else sys.stderr)
        return 0 if argv else 2
    verb, rest = argv[0], argv[1:]
    if verb == "whosaid":
        return cmd_whosaid(rest)
    if verb == "busy":
        import fleet_inbox as I
        try:
            return cmd_busy(rest)
        except I.ConfigError as e:
            print("calendar busy: inbox config unreadable: %s" % short_error(e), file=sys.stderr)
            return 2
    if verb == "now":
        return cmd_now(rest)
    if verb == "forward":
        import fleet_calendar_forward
        return fleet_calendar_forward.main(rest)
    if verb == "conflicts":
        import fleet_inbox as I
        import fleet_calendar_conflicts as X
        path = I.config_path()
        try:
            table = I.forward_config(path, require_primary=False)  # the one [calendar_forward] check
        except I.ConfigError as e:  # the check's own words (a key name, never a value) after the path
            print("calendar conflicts: inbox config: %s" % str(e).replace(path + ": ", "", 1), file=sys.stderr)
            return 2
        return X.cmd_conflicts(rest, table)
    print("fleet inbox calendar: unknown verb %s (whosaid|busy|now|forward|conflicts)" % verb, file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))

"""Durable reminders for calls and work (issue #416)."""
import argparse
import datetime as dt
import fcntl
import json
import os
from pathlib import Path
import re
import sys
import time
import uuid

import fleet_mesh as mesh
import fleet_stale as stale

FROM = "table"
WORK_ID = re.compile(r"T[0-9a-f]{32}")
CALL_ID = re.compile(r"Q[1-9][0-9]*")
ISSUE_POLL = 60
_issue_cache = {}


def _root():
    return Path(mesh.state_dir()) / "table"


def _read(path, default=None):
    try:
        return json.loads(path.read_text())
    except FileNotFoundError:
        return default


def _write(path, value):
    mesh._atomic_write(str(path), json.dumps(value, ensure_ascii=True) + "\n")


def _lock():
    _root().mkdir(mode=0o700, parents=True, exist_ok=True)
    fd = (_root() / "lock").open("a")
    fcntl.flock(fd, fcntl.LOCK_EX)
    return fd


def _work_path(item_id):
    return _root() / (item_id + ".json")


def _calls():
    return [dict(row["table"], id=row["id"], title=row["question"], options=row.get("options", []))
            for row in mesh.decisions() if row.get("status") == mesh.TABLED and isinstance(row.get("table"), dict)]


def pending():
    items = _calls()
    for path in _root().glob("T*.json"):
        try:
            item = _read(path)
            if item and item.get("state") == "tabled":
                items.append(item)
        except (OSError, ValueError, AttributeError) as exc:
            mesh.log("table could not read %s: %s" % (path.name, exc))
    return items


def _clock(value):
    # An unspecified zone would read differently after moving state to another machine.
    value = dt.datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    if value.utcoffset() is None:
        raise ValueError("give a date and time with a timezone, e.g. 2030-01-05T17:00:00Z")
    return value.astimezone(dt.timezone.utc)


def _named(value):
    if not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9._-]*", value):
        raise ValueError("use a local lane or reset name (letters, numbers, dots, underscores or hyphens)")
    return value


def _trigger(args):
    if args.until:
        return {"kind": "time", "ref": _clock(args.until).isoformat()}
    kind, _, ref = args.event.partition(":")
    if kind in ("account-reset", "goal-done"):
        _named(ref)
    elif kind == "call-answered" and CALL_ID.fullmatch(ref):
        ref = mesh.canonical_id(ref)
    elif kind != "issue-closed" or not stale.parse_pr_ref(ref):
        raise ValueError("use --event account-reset:NAME, call-answered:Qn, goal-done:LANE or issue-closed:OWNER/REPO#N")
    return {"kind": kind, "ref": ref}


def _due(value):
    return "ready" if _clock(value) <= dt.datetime.now(dt.timezone.utc) else "waiting"


def _goal(ref):
    goal_path = (mesh.load_roster().get(ref) or {}).get("goalFile")
    if not goal_path:
        return "unknown"
    goal = _read(Path(goal_path))
    if not isinstance(goal, dict) or not goal.get("phases") or not isinstance(goal.get("done"), list):
        return "unknown"
    required = [p["id"] for p in goal["phases"]]
    gates = goal.get("gates", {})
    required.extend(gates if isinstance(gates, dict) else [g["id"] for g in gates])
    done = {e.get(k) for e in goal["done"] if isinstance(e, dict) for k in ("id", "phase", "step", "gate")}
    calls = goal.get("openCalls", goal.get("openForHuman", []))
    return "ready" if set(required) <= done and not any(c["status"] == "open" for c in calls) else "waiting"


def _issue(ref, cached):
    now = time.monotonic()
    if cached and ref in _issue_cache and now - _issue_cache[ref][0] < ISSUE_POLL:
        return _issue_cache[ref][1]
    try:
        rc, out, _ = stale._gh_view("issue", stale.parse_pr_ref(ref), "state", 5)
        state = json.loads(out).get("state") if rc == 0 else None
        result = {"OPEN": "waiting", "CLOSED": "ready"}.get(state, "unknown")
    except (OSError, RuntimeError, ValueError, AttributeError, TypeError):  # TypeError: a hand-written Jira key
        result = "unknown"
    if cached and result != "ready":
        _issue_cache[ref] = (now, result)
    return result


def status(item, cached=False):
    kind, ref = item["trigger"]["kind"], item["trigger"]["ref"]
    try:
        if kind == "time":
            return _due(ref)
        if kind == "account-reset":
            reset = _read(_root() / ("reset-" + ref + ".json"), {})
            at = reset.get("at")
            if at is None or max(_clock(at), _clock(reset["reportedAt"])) < _clock(item["at"]):
                return "unknown"
            return _due(at)
        if kind == "call-answered":
            row = mesh.effective_answer_row(mesh.get_decision(ref))
            if not row:
                return "unknown"
            return "ready" if row.get("status") in ("answered", "answered-elsewhere") and row.get("answer") else "waiting"
        if kind == "goal-done":
            return _goal(ref)
        if kind == "issue-closed":
            return _issue(ref, cached)
    except (OSError, ValueError, AttributeError, TypeError, KeyError):
        return "unknown"
    return "unknown"


def _state(args, kind, owner):
    if not args.reason.strip() or (kind == "work" and (not args.title.strip() or not args.next.strip())):
        raise ValueError("give a reason and, for work, a title and next step")
    return dict(kind=kind, owner=mesh._check_name(owner), token=uuid.uuid4().hex, at=dt.datetime.now(dt.timezone.utc).isoformat(),
                trigger=_trigger(args), reason=args.reason, note=args.note, next=args.next, files=args.file)


def table_call(args):
    import fleet_decisions as decisions

    mesh.overtaken_fence("table a call")
    if not CALL_ID.fullmatch(args.id):
        raise ValueError("use a decision ID such as Q12 (see fleet decisions ll)")
    item = _state(args, "call", mesh.desk_name())
    with _lock(), decisions._lock():
        cid = mesh.canonical_id(args.id)
        card = decisions.find_open(cid)
        if card.get("conflict"):
            raise ValueError("%s has conflicting versions; run fleet decisions doctor" % cid)
        if not mesh.get_decision(cid):
            # Legacy desk-only call. Keep its id; the desk's original stays an open mirror.
            source = decisions._goal_item(cid)
            if source is None:
                raise ValueError("%s: the desk call changed; show it again before tabling" % cid)
            question, inline = decisions.split_inline(source["question"])
            mesh.append_decision(dict(id=cid, question=question, options=source.get("options") or inline,
                                      status="open", at=source.get("at"), **{"from": source.get("from")}),
                                 desk_item=source)

        def save(row):
            if row["status"] != "open":
                raise mesh.closed_error(row)
            if row.get("allow") and "snooze" not in row["allow"]:
                raise ValueError("%s does not allow deferral" % cid)
            earlier = (row.get("table") or {}).get("notes")
            if earlier:  # tabled before: its added notes stay with the call
                item["notes"] = earlier
            row.update(status=mesh.TABLED, table=item)

        mesh.update_decision(cid, save)
        ui = decisions.ui_state()
        if cid in (ui.get("snoozed") or {}):
            del ui["snoozed"][cid]
            decisions._save_ui_state(ui)
        return cid


def reschedule_call(cid, requested):
    mesh.overtaken_fence("reschedule a tabled call")
    with _lock():
        def save(row):
            if row.get("status") != mesh.TABLED or not row.get("table"):
                raise ValueError("%s is no longer tabled. Run fleet decisions queue." % cid)
            row["table"].update(token=uuid.uuid4().hex, trigger={"kind": "time", "ref": requested.isoformat()})

        mesh.update_decision(cid, save)


SNOOZE_DEFAULT = dt.timedelta(days=1)
SNOOZE_REASON = "Snoozed in DECIDE"
SNOOZE_PRESETS = ("3h", "tomorrow 9am", "2d", "mon 9am")  # the buttons on both pages; parse_when reads each (#1069)
_WEEKDAYS = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")
_CLOCK = re.compile(r"(\d{1,2})(?::(\d{2}))?\s*(am|pm)?", re.I)
WHEN_HELP = ("a duration (30m, 3h, 2d), a time (17:30, 9am, 5:30pm), tomorrow or a weekday (mon, friday) with an "
             "optional time, or a date and time with a timezone")


def _clock_of(text):
    """'9am', '5:30pm', '17:30' -> datetime.time, else None. A bare hour needs am or pm (a bare number is minutes)."""
    m = _CLOCK.fullmatch(text.strip())
    if not m or (m[2] is None and m[3] is None):
        return None
    hh, mm = int(m[1]), int(m[2] or 0)
    if m[3]:
        if not 1 <= hh <= 12:
            return None
        hh = hh % 12 + (12 if m[3].lower() == "pm" else 0)
    try:
        return dt.time(hh, mm)
    except ValueError:
        return None


def parse_when(text, now=None, default=SNOOZE_DEFAULT):
    """_parse_when, with a plain refusal for a value that is no text or a time past what a clock can show (#1069)."""
    if text is not None and not isinstance(text, str):
        raise ValueError("The return time must be text.")
    try:
        at = _parse_when(text, now, default)
    except OverflowError:
        at = None
    if at is None or at.year >= dt.MAXYEAR:
        raise ValueError("That return time is too far away.")
    return at


def _parse_when(text, now, default):
    """Issue #859: the human's return time for a snooze, as an aware UTC datetime. Empty -> now + default (one day).
    Takes 30m/3h/2d, a clock time (17:30, 9am; the next one to come), tomorrow [time], a weekday [time] (the next
    one after today, 9am without a time) or an ISO date and time with a zone. Raises ValueError for anything else."""
    import fleet_stale as fstale

    now = now or dt.datetime.now(dt.timezone.utc)
    words = " ".join((text or "").split()).lower()
    if words.startswith("until "):
        words = words[6:]
    if not words:
        return now + default
    span = fstale.parse_duration(words)
    if span:
        return now + span
    local = now.astimezone()
    day, _, rest = words.partition(" ")
    clock = _clock_of(rest) if rest else dt.time(9)
    days = None
    if day == "tomorrow":
        days = 1
    elif day[:3] in _WEEKDAYS and any(full.startswith(day) for full in (
            "monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday")) and len(day) >= 3:
        days = (_WEEKDAYS.index(day[:3]) - local.weekday() - 1) % 7 + 1
    if days is not None:
        if clock is None:
            raise ValueError("Use a time such as 9am or 17:30 after %s." % day)
        return dt.datetime.combine(local.date() + dt.timedelta(days=days), clock).astimezone().astimezone(dt.timezone.utc)
    clock = _clock_of(words)
    if clock:
        for days, fold in ((0, 0), (0, 1), (1, 0)):  # fold 1: the second 01:30 of the night the clocks go back
            at = dt.datetime.combine(local.date() + dt.timedelta(days=days), clock.replace(fold=fold)).astimezone()
            if at > now:
                break
        return at.astimezone(dt.timezone.utc)
    try:
        return _clock(text.strip()[6:] if text.strip().lower().startswith("until ") else text)
    except ValueError:
        raise ValueError("Use %s." % WHEN_HELP) from None


def snooze_call(cid, requested, reason=SNOOZE_REASON):
    """Issue #859: hide one call until `requested` on the table mechanism (no second store): table it, or move the
    return time of a call already tabled by time. Never clamped to the call's TTL: the human chose the time, and a
    call that comes back past it shows STALE so its asker re-checks. Returns the canonical id."""
    if requested <= dt.datetime.now(dt.timezone.utc):
        raise ValueError("Give a return time in the future.")
    cid = mesh.canonical_id(cid)
    row = mesh.get_decision(cid)
    if row and row.get("status") == mesh.TABLED:
        if (row.get("table") or {}).get("trigger", {}).get("kind") != "time":
            raise ValueError("%s waits on an event; fleet table resume %s first" % (cid, cid))
        reschedule_call(cid, requested)
        return cid
    args = argparse.Namespace(id=cid, until=requested.isoformat(), event=None, reason=reason, note="", next="",
                              file=[])
    return table_call(args)


def _work_fence(owner):
    mesh.side_refuse("table work")
    name, role = os.environ.get("FLEET_NAME"), os.environ.get("FLEET_ROLE")
    if role != "route" and (name or role) and (not name or name != owner or role == "probe"):
        raise PermissionError("you can table your own work; ask ROUTE to manage work for another lane")


def table_work(args):
    owner = args.owner or os.environ.get("FLEET_NAME") or mesh.orch_name()
    _work_fence(owner)
    item = _state(args, "work", owner)
    item.update(id="T" + item["token"], title=args.title, state="tabled")
    with _lock():
        _write(_work_path(item["id"]), item)
    return item["id"]


def note_lines(item):
    """The notes added while the item waited (fleet table note), oldest first, one line each. A note some other hand
    half wrote must not stop a return or a card, so a missing part shows as "?"."""
    notes = item.get("notes")
    return ["Note %s by %s: %s" % (n.get("at") or "?", n.get("by") or "?", n.get("text") or "?")
            for n in (notes if isinstance(notes, list) else []) if isinstance(n, dict)]


def _why_not_tabled(item_id):
    """Why ITEM_ID takes no note, in plain words, or None while it is tabled. Under _lock for work."""
    if CALL_ID.fullmatch(item_id):
        row = mesh.get_decision(item_id)
        if not row:
            return "there is no tabled call %s; fleet table ls lists what is tabled" % item_id
        state = row.get("status")
        if state == mesh.TABLED and row.get("table"):
            return None
        if state in ("answered", "answered-elsewhere"):
            return "%s is already answered" % item_id
        if state == mesh.TABLE_DROPPED:
            return "%s was dropped from the table" % item_id
        if state == "open" and (row.get("table") or {}).get("state") == "returned":
            return "%s is already back from the table and open" % item_id
        return "%s is not tabled (it is %s)" % (item_id, state)
    item = _read(_work_path(item_id))
    if not item:
        return "there is no tabled work %s; fleet table ls lists what is tabled" % item_id
    state = item.get("state")
    if state == "tabled":
        return None
    return "%s %s" % (item_id, "is already back from the table" if state == "returned" else "was dropped from the table")


def add_note(item_id, text):
    """Keep one more note on a tabled item. Its trigger and token stay, nobody is woken and nothing is answered."""
    def printable(value):
        return "".join(c for c in " ".join(value.split()) if c.isprintable())

    text = printable(text)
    if not text:
        raise ValueError("give the note's text")
    if CALL_ID.fullmatch(item_id):
        mesh.overtaken_fence("add a note to a tabled call")
    elif not WORK_ID.fullmatch(item_id):
        raise ValueError("use a Q or T id from fleet table ls")
    author = printable(os.environ.get("FLEET_NAME") or os.environ.get("FLEET_ROLE") or "")
    note = {"at": mesh.now(), "by": author or "human", "text": text}

    def append(item):
        notes = item.get("notes")
        item["notes"] = (notes if isinstance(notes, list) else []) + [note]

    with _lock():
        if CALL_ID.fullmatch(item_id):
            item_id = mesh.canonical_id(item_id)
        why = _why_not_tabled(item_id)
        if why:
            raise ValueError(why)
        if CALL_ID.fullmatch(item_id):
            def save(row):
                if row.get("status") != mesh.TABLED or not row.get("table"):
                    raise mesh.closed_error(row)
                append(row["table"])

            mesh.update_decision(item_id, save)
        else:
            item = _read(_work_path(item_id))
            _work_fence(item["owner"])
            append(item)
            _write(_work_path(item_id), item)
    return item_id


def _return_text(item):
    lines = ["[table %s returned] %s" % (item["id"], item["title"]), "Reason: " + item["reason"]]
    if item["note"]:
        lines.append("Saved note: " + item["note"])
    lines.extend(note_lines(item))
    if item["next"]:
        lines.append("Next step: " + item["next"])
    if item["files"]:
        lines.append("Files: " + ", ".join(item["files"]))
    return "\n".join(lines)


def _owner_unavailable(name, entry):
    if not entry:
        return "owner is no longer on the roster"
    if entry.get("status") in ("parked", "done"):
        return "owner is %s" % entry["status"]
    held = mesh.hold_reason(name, entry)
    if held:
        return "owner is held (%s)" % held
    if mesh.stopped(entry, name):
        return "owner is stopped"
    return None


def _key(item):
    # A note added after a notice went out but before the return was saved (a watcher that died in between) must not
    # be taken as already said.
    added = len(note_lines(item))
    return "table-" + item["token"] + ("-n%d" % added if added else "")


def _write_notice(to, items, text, suffix=""):
    # The item token doubles as the inbox id, and a notice for several lists each one's in `covers`. If the watcher
    # dies after appending the notice and before committing the returns, its replacement can safely retry.
    # TEXT is a string, or a function of the items no notice names yet.
    path = Path(mesh._inbox_path(to))
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a+") as f:
        fcntl.flock(f.fileno(), fcntl.LOCK_EX)
        said = set()
        for row in mesh._locked_rows(f):
            said.update([row.get("id")], row.get("covers") or [])
        items = [i for i in items if _key(i) + suffix not in said]
        if items:
            row = dict(id=_key(items[0]) + suffix, at=mesh.now(), **{"from": FROM}, to=to,
                       text=text(items) if callable(text) else text)
            if len(items) > 1:
                row["covers"] = [_key(i) for i in items]
            mesh._drop_old_woken(mesh._inbox_path(to))
            f.write(json.dumps(row) + "\n")
            f.flush()
            os.fsync(f.fileno())


def _notify_return(item):
    roster = mesh.load_roster()
    owner = mesh.live_name(item["owner"], roster, sure=True)
    route = mesh.live_name(mesh.orch_name(), roster)
    unavailable = _owner_unavailable(owner, roster.get(owner))
    _write_notice(owner, [item], _return_text(item))
    if not unavailable:
        return owner
    if item["kind"] == "work" and owner != route:
        if unavailable in ("owner is parked", "owner is stopped"):
            next_step = "reopen it when you want this to go on"
        else:
            next_step = "route the work when you want it to go on"
        _write_notice(route, [item], "[table %s returned] %s (%s). %s: %s." %
                      (item["id"], item["title"], owner, unavailable, next_step), suffix="-route")
        return route
    return None


def _batch_text(items):
    """One line for several returned calls. Each card shows its own saved note and next step."""
    if len(items) == 1:
        return _return_text(items[0])
    return "[table returned] %d calls are open again: %s. Their saved notes are on the cards (fleet decisions ll)." % (
        len(items), " ".join(i["id"] for i in items))


def _item(item_id, action, expected=None):
    """The tabled item, or None when a watcher's EXPECTED token is out of date. Under _lock."""
    if CALL_ID.fullmatch(item_id):
        row = mesh.get_decision(item_id)
        item = dict(row["table"], id=row["id"], title=row["question"]) if (
            row and row.get("status") == mesh.TABLED and row.get("table")) else None
    elif WORK_ID.fullmatch(item_id):
        item = _read(_work_path(item_id))
        if item and item.get("state") != "tabled":
            item = None
    else:
        raise ValueError("use a Q or T id from fleet table ls")
    if not item or (expected and expected != item["token"]):
        if expected:
            return None
        raise ValueError("%s is no longer tabled; run fleet table ls" % item_id)
    if not expected:
        if item["kind"] == "call":
            mesh.overtaken_fence("resume a tabled call" if action == "returned" else "drop a tabled call")
        else:
            _work_fence(item["owner"])
    return item


def _commit(item, action):
    if item["kind"] == "call":
        def save(row):
            if row["status"] != mesh.TABLED:
                raise mesh.closed_error(row)
            stamp = mesh.now()
            if action == "returned":
                mesh.reopen_decision(row, stamp)
            else:
                row["status"] = mesh.TABLE_DROPPED
            row["table"].update(state=action, resolvedAt=stamp)
        mesh.update_decision(item["id"], save)
    else:
        item.update(state=action, resolvedAt=mesh.now())
        _write(_work_path(item["id"]), item)


def _wake(recipient, what):
    if recipient:
        # Wakes use the committed inbox entry. Keep out of deliver's reopen/re-arm path.
        entry = mesh.load_roster().get(recipient)
        if not _owner_unavailable(recipient, entry):
            mesh.wake(FROM, recipient, "[fleet table] Read peer_inbox for %s" % what, entry)


def _finish(item_id, action, expected=None):
    with _lock():
        item = _item(item_id, action, expected)
        if not item:
            return False
        recipient = _notify_return(item) if action == "returned" else None
        _commit(item, action)
    _wake(recipient, item_id)
    return True


def _return_calls(wanted):
    """Open the tabled calls in WANTED, [(id, expected token or None)], again: one notice and one wake per desk, however
    many they are. Returns ([(id, owner)], [error])."""
    done, errors, owners = [], [], {}
    with _lock():
        for item_id, expected in dict(wanted).items():
            try:
                item = _item(item_id, "returned", expected)
            except PermissionError:  # this caller may not resume calls: nothing is returned
                raise
            except (OSError, ValueError) as exc:
                errors.append(str(exc))
                continue
            if item:
                owners.setdefault(item["owner"], []).append(item)
        wake = {}
        for owner, items in owners.items():
            roster = mesh.load_roster()
            to = mesh.live_name(owner, roster, sure=True)
            _write_notice(to, items, _batch_text)
            for item in items:
                try:
                    _commit(item, "returned")
                except (OSError, ValueError) as exc:
                    errors.append("%s: %s" % (item["id"], exc))
                    continue
                done.append((item["id"], owner))
                if not _owner_unavailable(to, roster.get(to)):
                    wake.setdefault(to, []).append(item["id"])
    for to, ids in wake.items():
        _wake(to, ids[0] if len(ids) == 1 else "%d returned calls" % len(ids))
    return done, errors


def sweep(items):
    checks, calls = {}, []
    for item in items:
        trigger = item["trigger"]
        key = (trigger["kind"], trigger["ref"], item["at"] if trigger["kind"] == "account-reset" else None)
        if key not in checks:
            checks[key] = status(item, cached=True)
        if checks[key] != "ready":
            continue
        if item["kind"] == "call":
            calls.append((item["id"], item["token"]))
            continue
        try:
            if _finish(item["id"], "returned", expected=item["token"]):
                print("%s returned to %s" % (item["id"], item["owner"]), flush=True)
        except (OSError, ValueError) as exc:
            mesh.log("table %s: %s" % (item["id"], exc))
    if not calls:
        return
    try:
        done, errors = _return_calls(calls)
    except (OSError, ValueError) as exc:
        done, errors = [], [str(exc)]
    for cid, owner in done:
        print("%s returned to %s" % (cid, owner), flush=True)
    for error in errors:
        mesh.log("table %s" % error)


def _arg_parser(strict=True):
    """strict=False leaves `call` able to parse with no time, event or reason (see _refuse_call_note)."""
    parser = argparse.ArgumentParser(prog="fleet table", description=__doc__)
    sub = parser.add_subparsers(dest="cmd", required=True)
    ls = sub.add_parser("ls", help="list tabled items and their trigger status")
    ls.add_argument("--json", action="store_true")
    for cmd, label in (("call", "id"), ("work", "title")):
        p = sub.add_parser(cmd, help="table a " + cmd)
        p.add_argument(label)
        needed = strict or cmd != "call"
        when = p.add_mutually_exclusive_group(required=needed)
        when.add_argument("--until", metavar="ISO-TIME", help="date and time with a timezone")
        when.add_argument("--event", metavar="KIND:REF",
                          help="account-reset:NAME, call-answered:Qn, goal-done:LANE, issue-closed:OWNER/REPO#N")
        p.add_argument("--reason", required=needed, help="why this is tabled")
        p.add_argument("--note", default="", help="saved context or current state")
        p.add_argument("--next", default="", required=cmd == "work", help="next action on return")
        p.add_argument("--file", action="append", default=[], help="associated path (repeatable)")
        if cmd == "work":
            p.add_argument("--owner", help="destination lane (default your own lane, or ROUTE from a human shell)")
    note = sub.add_parser("note", help="add a note to a tabled item; its time or event stays and nobody is woken")
    note.add_argument("id")
    note.add_argument("text")
    resume = sub.add_parser("resume", help="bring back one item or several now; name all calls in one command, so DECIDE "
                                           "gets one line for them")
    resume.add_argument("ids", nargs="+", metavar="id")
    sub.add_parser("drop", help="drop an item without answering it").add_argument("id")
    reset = sub.add_parser("reset", help="AUTH or the human records a named account's reset time")
    reset.add_argument("name")
    reset.add_argument("--at", required=True, metavar="ISO-TIME")
    return parser


def _refuse_call_note(argv):
    """`table call Qn --note` on a call that is already tabled: name the command that adds one, whatever else the line
    lacks."""
    args = argv if argv is not None else sys.argv[1:]
    if args[:1] != ["call"] or "-h" in args or "--help" in args or not any(CALL_ID.fullmatch(a) for a in args):
        return None
    loose = _arg_parser(strict=False).parse_known_args(args)[0]
    if not loose.note or not CALL_ID.fullmatch(loose.id):
        return None
    cid = mesh.canonical_id(loose.id)
    if (mesh.get_decision(cid) or {}).get("status") != mesh.TABLED:
        return None
    try:
        mesh.overtaken_fence("add a note to a tabled call")
    except PermissionError:  # this caller may not add one either: the usual refusal says who may
        return None
    return '%s is already tabled; add a note with: fleet table note %s "text"' % (cid, cid)


def main(argv=None):
    try:
        hint = _refuse_call_note(argv)
        if hint:
            print("FAIL %s" % hint, file=sys.stderr)
            return 1
    except (OSError, ValueError) as exc:
        print("FAIL %s" % exc, file=sys.stderr)
        return 1
    args = _arg_parser().parse_args(argv)
    try:
        if args.cmd == "ls":
            items = pending()
            for item in items:
                item["status"] = status(item)
            if args.json:
                print(json.dumps(items))
            else:
                for item in items:
                    trigger = item["trigger"]
                    print("{id} {kind} {owner} [{status}] {title} | {event} | {reason}".format(
                        **item, event=trigger["kind"] + ":" + trigger["ref"]))
                    for line in note_lines(item):
                        print("    " + line)
                if not items:
                    print("No tabled items")
        elif args.cmd == "note":
            print("%s noted" % add_note(args.id, args.text))
        elif args.cmd == "drop":
            _finish(args.id, "dropped")
            print("%s dropped" % args.id)
        elif args.cmd == "resume":
            done, errors = _return_calls([(i, None) for i in args.ids if not WORK_ID.fullmatch(i)])
            for cid, _ in done:
                print("%s returned" % cid)
            refused = []
            for item_id in dict.fromkeys(i for i in args.ids if WORK_ID.fullmatch(i)):
                try:
                    _finish(item_id, "returned")
                    print("%s returned" % item_id)
                except PermissionError as exc:
                    refused.append(str(exc))
                except (OSError, ValueError) as exc:
                    errors.append(str(exc))
            if refused:
                raise PermissionError("; ".join(dict.fromkeys(refused + errors)))
            if errors:
                raise ValueError("; ".join(dict.fromkeys(errors)))
        elif args.cmd == "reset":
            mesh.side_refuse("record an account reset")
            role = os.environ.get("FLEET_ROLE")
            if role != "auth" and (role or os.environ.get("FLEET_NAME")):
                raise PermissionError("only AUTH or the human records reset times")
            name, at = _named(args.name), _clock(args.at).isoformat()
            with _lock():
                _write(_root() / ("reset-" + name + ".json"), dict(at=at, reportedAt=dt.datetime.now(dt.timezone.utc).isoformat()))
            print("%s resets at %s" % (name, at))
        else:
            item_id = (table_call if args.cmd == "call" else table_work)(args)
            print("%s tabled" % item_id)
            import fleet_account_dialog
            started = fleet_account_dialog.ensure()
            if started.startswith("WARN"):
                print(started + "; retry with fleet account-dialog ensure", file=sys.stderr)
    except PermissionError as exc:
        print("FAIL %s" % exc, file=sys.stderr)
        return 4
    except (OSError, ValueError) as exc:
        print("FAIL %s" % exc, file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())

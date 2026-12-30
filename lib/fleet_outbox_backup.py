"""fleet outbox, copies of the three lists: `fleet outbox backups` and `fleet outbox restore COPY`.
restore --apply is off in this version (APPLY).

Right before a write changes ledger.json, approvals.jsonl or holds.json, the file as it is on disk goes to
<outbox>/backups, under the lock the writer holds. A copy that fails says so once on stderr and never stops the write.
Nothing else in the kit reads that folder.

Which copies stay (plan). A copy's name says how long its content had stood before it was replaced. A copy goes only when
KEEP newer ones stood at least as long, so the newest KEEP always stay and a burst of quick writes, however many, never
pushes out what stood before it. On top stays, per hour for a day and per day for two weeks, the copy that stood longest.
Over LIMIT the ones with the most such newer copies go first (the burst), the spaced ones last, and FLOOR are never cut.

Restore joins one copy into the live list; it never swaps the file, and the live row wins. A restore that has something to
do closes every open draft, live or from the copy, and lists it; a text still wanted is added again as a new draft. A draft
is closed only when log.jsonl covers it from its first event and neither the log nor the approvals, live and copy together,
show a try to send it that isn't settled as not sent. Otherwise it is delivery-unclear, and a person answers.
The writes go in this order. A crash after any of them leaves nothing sendable without a new card and a new typed send, and
running it again finishes the work:
  1. the current lists are copied; if that fails, nothing is restored
  2. preview-sequence goes up past every number in the copy, so no old card number is given out again
  3. ledger.json: drafts closed or made unclear, without a card and with a new revision, which no approval matches
  4. approvals.jsonl: every unused approval is voided, and rows from the copy come back voided
  5. holds.json: rows are only added, and a hold that a new row would answer is written down as its own row
It works on the rows as they are on disk, so a list nobody can read doesn't stop it."""
import contextlib
import errno
import hashlib
import json
import os
import re
import stat
import sys
import time

ob = None  # fleet_outbox, bound by it
APPLY = False             # restore --apply is off in this version
OFF = ("restore --apply is off in this version; nothing was changed. `fleet outbox restore COPY` still shows what a copy "
       "would bring back.")
KEEP = 20
HOURS, DAYS = 24, 14
LIMIT = 20 * 1024 * 1024  # bytes per list
SPARE = 1024 * 1024       # bytes a copy leaves free, on top of room for the write that follows
FLOOR = 3                 # copies per list that stay whatever they weigh
LISTS = {"ledger.json": "ledger", "approvals.jsonl": "approvals", "holds.json": "holds"}
# list, when it was taken (microseconds), how long its content had stood (milliseconds), the start of its sha256
NAME = re.compile(r"(ledger|approvals|holds)-(\d{8}T\d{6})\.(\d{6})Z-(\d{1,15})-([0-9a-f]{16})\.copy")
TEMP = ".new-"
_warned = False

# What log.jsonl says about a draft without anybody trying to send it. Every other event counts as a try.
QUIET = {"add", "update", "drafted", "verified", "staged", "stale", "drop", "dropped", "drop-ask", "merged", "void",
         "recheck", "refresh", "approve", "approval-changed", "card-voided", "snooze", "unsnooze", "snooze-ended", "readback",
         "whosaid-staged", "chat-found", "remind", "not-sent", "sent-ask-withdrawn", "restored", "sync-new", "sync-drafted",
         "sync-verified", "sync-staged", "sync-stale", "sync-orphan"}
# Tries that a `not sent` for the same approval settles
TRIES = {"send-start", "send-failed", "send-unconfirmed", "send-handed-off", "hand-begin", "hand-sent",
         "hand-cancel-unclear", "jira-body"}
FIRST = {"add", "sync-new"}
CARD = ("sendPreview", "approval", "sendSnapshot", "stagedAt", "stagedTab", "stagedSha", "stagedBy", "stagedSurface",
        "stagedWhy")


def bind(names):
    global ob
    ob = names["living"].Core(names)


# ---- making copies ------------------------------------------------------------------------------------------

def before(path, new=None):
    """Called right before path is written. new: the bytes it will hold, or a call for them."""
    global _warned
    try:
        _copy(path, new)
    except Exception as e:  # whatever it is, the real write goes on
        if not _warned:
            _warned = True
            with contextlib.suppress(Exception):
                print("WARN no backup of %s was made (%s)" % (os.path.basename(path), getattr(e, "strerror", None)
                                                              or type(e).__name__), file=sys.stderr)


@contextlib.contextmanager
def _folder(path, make=False):
    """The backups folder next to path, as a descriptor, so a link put in its place is never followed."""
    folder = os.path.join(os.path.dirname(path), "backups")
    if make:
        with contextlib.suppress(FileExistsError):
            os.mkdir(folder, 0o700)
    fd = os.open(folder, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        if make and stat.S_IMODE(os.fstat(fd).st_mode) != 0o700:
            os.fchmod(fd, 0o700)
        yield fd
    finally:
        os.close(fd)


def _read(path, dir_fd=None):
    """(bytes, change time) of a regular file, or None when there is none."""
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK | (os.O_NOFOLLOW if dir_fd is not None else 0), dir_fd=dir_fd)
    except FileNotFoundError:
        return None
    with os.fdopen(fd, "rb") as f:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            raise OSError("not a regular file")
        return f.read(), info.st_mtime


def _copy(path, new=None, spare=None):
    got = _read(path)
    if got is None or not got[0] or got[0] == (new() if callable(new) else new):
        return
    old, changed = got
    kind, digest = LISTS[os.path.basename(path)], hashlib.sha256(old).hexdigest()[:16]
    with _folder(path, make=True) as fd:
        have = _entries(fd, kind)
        if have and have[-1]["sha"] == digest:
            return
        room = os.fstatvfs(fd)
        if room.f_bavail * room.f_frsize < 2 * len(old) + SPARE:  # what is left belongs to the write itself
            raise OSError(errno.ENOSPC, os.strerror(errno.ENOSPC))
        now = time.time()
        # The newest copy was made when this content came. The file's own time is younger after a write of the same bytes.
        since = have[-1]["at"] / 1e6 if have else changed
        at = max(int(now * 1e6), have[-1]["at"] + 1 if have else 0)  # in write order, also when the clock went back
        name = "%s-%s.%06dZ-%d-%s.copy" % (kind, time.strftime("%Y%m%dT%H%M%S", time.gmtime(at // 10 ** 6)), at % 10 ** 6,
                                           max(0, int((now - since) * 1000)), digest)
        tmp = "%s%d-%s" % (TEMP, os.getpid(), os.urandom(4).hex())
        try:
            out = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=fd)
            with os.fdopen(out, "wb") as f:
                os.fchmod(out, 0o600)
                f.write(old)
                f.flush()
                os.fsync(out)
            os.rename(tmp, name, src_dir_fd=fd, dst_dir_fd=fd)
        except BaseException:
            with contextlib.suppress(OSError):
                os.unlink(tmp, dir_fd=fd)
            raise
        have.append(_entry(name, len(old)))
        for gone in plan(have, at):
            if gone != spare:
                os.unlink(gone, dir_fd=fd)
        for left in os.listdir(fd):  # what a run that was killed left behind
            if left.startswith(TEMP):
                with contextlib.suppress(OSError):
                    if now - os.stat(left, dir_fd=fd, follow_symlinks=False).st_mtime > 600:
                        os.unlink(left, dir_fd=fd)


def _entry(name, size):
    m = NAME.fullmatch(name)
    if not m:
        return None
    try:
        at = ob.calendar.timegm(time.strptime(m[2], "%Y%m%dT%H%M%S")) * 10 ** 6 + int(m[3])
    except ValueError:
        return None
    return {"name": name, "list": m[1], "at": at, "stood": int(m[4]), "sha": m[5], "size": size}


def _entries(fd, kind=None):
    """The copies in the folder, oldest first."""
    out = []
    for name in os.listdir(fd):
        entry = _entry(name, 0)
        if entry and kind in (None, entry["list"]):
            with contextlib.suppress(FileNotFoundError):
                info = os.stat(name, dir_fd=fd, follow_symlinks=False)
                if stat.S_ISREG(info.st_mode):
                    out.append(dict(entry, size=info.st_size))
    return sorted(out, key=lambda e: (e["at"], e["name"]))


def plan(entries, now, keep=None, limit=None):
    """The names of the copies of one list that go. now is in microseconds, like each entry's `at`."""
    keep, limit = KEEP if keep is None else keep, LIMIT if limit is None else limit
    entries = sorted(entries, key=lambda e: e["at"])
    beaten = {e["name"]: sum(n["stood"] >= e["stood"] for n in entries[i + 1:]) for i, e in enumerate(entries)}
    longest = {}
    for e in entries:
        age = max(0, now - e["at"]) / 3.6e9
        for unit, most in ((1, HOURS), (24, DAYS * 24)):
            slot = (unit, e["at"] // int(unit * 3.6e9))
            if age < most and (slot not in longest or e["stood"] >= longest[slot]["stood"]):
                longest[slot] = e
    spaced = {e["name"] for e in longest.values()}
    stay = [e for e in entries if beaten[e["name"]] < keep or e["name"] in spaced]
    size = sum(e["size"] for e in stay)
    out = [e["name"] for e in entries if e not in stay]
    for e in sorted(stay[:-1], key=lambda e: (e["name"] in spaced, -beaten[e["name"]], e["stood"], e["at"])):
        if size <= limit or len(entries) - len(out) <= FLOOR:
            break
        out.append(e["name"])
        size -= e["size"]
    return out


# ---- reading lists ------------------------------------------------------------------------------------------

def parse(kind, data):
    """The rows of one list, or None when it can't be read as that list. Approvals: (rows, damaged raw lines)."""
    if kind == "approvals":
        rows, bad = [], []
        for raw in data.splitlines(keepends=True):
            row = _approval(raw)
            if row:
                rows.append(row)
            else:
                bad.append(raw)
        return (rows, bad) if rows or not bad else None
    try:
        found = json.loads(data)
    except (ValueError, RecursionError):
        return None
    if kind == "ledger":
        return found if isinstance(found, dict) else None
    return found if isinstance(found, list) and all(ob.hand.row_ok(r) for r in found) else None


def _approval(raw):
    """One line of approvals.jsonl by the rules of fleet_outbox.approval_history, or None."""
    try:
        row = json.loads(raw)
        good = (raw.endswith(b"\n") and ob.ID_RE.fullmatch(row["id"]) and isinstance(row["approval"], str)
                and type(row["used"]) is bool and ("version" not in row or (
                    isinstance(row["version"], str) and isinstance(row["fingerprint"], str)
                    and type(row["number"]) is int and row["number"] > 0)))
        return row if good else None
    except (ValueError, RecursionError, KeyError, TypeError):
        return None


def _paths():
    return {"ledger": ob.LEDGER, "approvals": os.path.realpath(ob.APPROVALS), "holds": ob.hand.path()}


def _live():
    """The three lists as they are now: rows, and what couldn't be read. A list nobody can read has no rows here; the
    copy taken first keeps its bytes."""
    out, bad = {}, []
    for kind, path in _paths().items():
        got = _read(path)
        data = got[0] if got else b""
        rows = parse(kind, data) if data else None
        if data and rows is None:
            bad.append(kind)
        out[kind] = rows if rows is not None else ([], data.splitlines(keepends=True)) if kind == "approvals" else (
            {} if kind == "ledger" else [])
    return out, bad


# ---- the commands -------------------------------------------------------------------------------------------

def _at(us):
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(us // 10 ** 6))


def cmd_backups(a):
    out = []
    try:
        with _folder(ob.LEDGER) as fd:
            for e in _entries(fd):
                got = _read(e["name"], fd)
                if got is None:
                    continue
                rows = parse(e["list"], got[0]) if hashlib.sha256(got[0]).hexdigest()[:16] == e["sha"] else None
                out.append({"copy": e["name"], "list": e["list"], "at": _at(e["at"]), "bytes": e["size"],
                            "rows": None if rows is None else len(rows[0] if e["list"] == "approvals" else rows)})
    except FileNotFoundError:
        pass
    except OSError as e:
        raise ob.Fail("backups: cannot read the copies (%s)" % (e.strerror or type(e).__name__))
    if a.json:
        print(json.dumps({"backups": out}, indent=1))
        return 0
    for r in out:
        print("%-9s  %s  %9d bytes  %s  %s" % (r["list"], r["at"], r["bytes"], "damaged" if r["rows"] is None
                                               else "%d row%s" % (r["rows"], "" if r["rows"] == 1 else "s"), r["copy"]))
    if not out:
        print("outbox: no copies yet; one is made before each change to a list")
    return 0


def _load(name):
    entry = _entry(name, 0)
    if not entry:
        raise ob.Fail("restore: COPY is a name from fleet outbox backups, without a path")
    try:
        with _folder(ob.LEDGER) as fd:
            got = _read(name, fd)
    except OSError as e:
        raise ob.Fail("restore: cannot read %s (%s)" % (name, e.strerror or type(e).__name__))
    if got is None:
        raise ob.Fail("restore: there is no copy %s" % name)
    rows = parse(entry["list"], got[0]) if hashlib.sha256(got[0]).hexdigest()[:16] == entry["sha"] else None
    if rows is None:
        raise ob.Fail("restore: %s is damaged, so nothing was restored" % name)
    return entry["list"], rows


def cmd_restore(a):
    if a.apply and not APPLY:
        raise ob.Fail(OFF)
    kind = ob.card_caller("restore", "restores a list")
    which, copy = _load(a.copy)
    with ob.Locked():
        if ob.card_caller("restore", "restores a list") != kind:
            raise ob.Fail("restore: this runs no longer in the live DECIDE desk, so it restores nothing")
        live, bad = _live()
        if a.apply and which != "ledger" and "ledger" in bad:
            raise ob.Fail("restore: the live ledger can't be read, so no draft can be closed; restore a ledger copy first")
        lines, back, numbers = [], {}, list(_numbers([copy, live]))
        for x in bad:
            lines.append("the live %s list can't be read, so none of its rows count here" % x)
        ledger, (journal, torn) = ob.living.split_damaged(live["ledger"]), live["approvals"]
        if a.apply:
            for m in ledger.values():
                if ob.snapshot_active(m):
                    raise ob.Fail("restore: %s is being sent right now; wait for the result" % m["id"])
        ob.living.finish_not_sent(ledger, journal)  # as every load does
        reason = "closed by the restore of %s" % a.copy
        if which == "ledger":
            back = _ledger(copy, live["ledger"], ledger, lines)
            unused = {r["id"] for r in journal if not r["used"] and not r.get("voided")}
            todo = back or any(m.get("droppedReason") == reason and mid in unused for mid, m in ledger.items())
        elif which == "approvals":
            todo = _approvals(copy, live, ledger, lines)
            journal, torn = todo or (journal, torn)
        else:
            todo = {r["key"] for r in copy} - {r["key"] for r in live["holds"]}
        touched = _close(ledger, back, journal, torn, live["holds"], reason, lines, a.apply) if todo else []
        journal = [r if r["used"] else {**r, "voided": True} for r in journal]
        holds = _holds(copy, live["holds"], ledger, journal, lines) if which == "holds" else None
        print("%s %s" % ("restoring" if a.apply else "dry run, nothing was changed:", a.copy))
        for line in lines:
            print("  " + line)
        if not todo:
            print("OK nothing to restore: the live list has everything in this copy")
            return 0
        if not a.apply:
            if APPLY:
                print("To do it: fleet outbox restore %s --apply. That closes every open draft and voids every approval not used "
                      "yet" % a.copy)
            return 0
        print("Don't stop it half way. If it was stopped, run it again: a second run is safe", flush=True)
        for path in (ob.LEDGER, ob.APPROVALS, ob.hand.path()):
            try:
                _copy(path, spare=a.copy)
            except Exception as e:  # unlike a normal write: this one is made by hand and can wait
                raise ob.Fail("restore: the current lists couldn't be copied first (%s), so nothing was restored"
                              % (getattr(e, "strerror", None) or type(e).__name__))
        ob.save_preview_sequence({}, [{"number": n} for n in numbers], allocate=False)
        ob.save_ledger(ledger)
        ob.living.write_private(_paths()["approvals"], _dump_approvals(journal, torn))
        if holds:
            ob.living.write_private(_paths()["holds"], holds)
        for m in touched:
            ob.log("restored", m, state=m["state"], copy=a.copy)
    print("OK restored; the lists as they were before are in fleet outbox backups")
    return 0


def _numbers(x):
    """Every card number anywhere in these rows."""
    if isinstance(x, dict):
        for k, v in x.items():
            if k in ("number", "sendNumber") and type(v) is int and v > 0:
                yield v
            else:
                yield from _numbers(v)
    elif isinstance(x, (list, tuple)):
        for v in x:
            yield from _numbers(v)


# ---- joining a copy into the live list ----------------------------------------------------------------------

def _dump_approvals(rows, bad):
    return b"".join(x if x.endswith(b"\n") else x + b"!\n" for x in bad) + b"".join(map(ob.approval_record, rows))


def _event(row):
    """What names one line of approvals.jsonl: all of it but the marks a later rewrite adds."""
    return json.dumps({k: v for k, v in row.items() if k not in ("voided", "takenOver")}, sort_keys=True)


def _approvals(copy, live, ledger, lines):
    (old, old_bad), (now, now_bad) = copy, live["approvals"]
    known, open_now = {_event(r) for r in now}, {r["approval"] for r in ob.living.unsettled(now)}
    unclear = {mid for mid, m in ledger.items() if m["state"] == ob.UNCLEAR}
    was = {_event(r): r for r in old}
    added, voided = [], 0
    for r in old:
        if _event(r) in known:
            continue
        known.add(_event(r))
        r = {**r, "voided": True}
        if r.get("outcome") and (r["approval"] in open_now or r["id"] in unclear):
            r["outcomeInCopy"] = r.pop("outcome")  # the question is open now, and an old answer must not close it
        added.append(r)
        lines.append("comes back voided: approval %s of %s%s" % (r["approval"], r["id"], ", used" if r["used"] else ""))
    kept = []
    for r in now:
        if _event(r) not in was:
            lines.append("only in the live list, stays: approval %s of %s%s" % (
                r["approval"], r["id"], ", used" if r["used"] else ", voided" if r.get("voided") else ""))
        elif was[_event(r)].get("voided") and not r.get("voided"):
            r, voided = {**r, "voided": True}, voided + 1
            lines.append("voided again, as in the copy: approval %s of %s" % (r["approval"], r["id"]))
        kept.append(r)
    more = [x if x.endswith(b"\n") else x + b"!\n" for x in old_bad]
    more = [x for x in more if x not in now_bad]
    if more:
        lines.append("%d damaged line(s) come back too and block sends until fleet outbox repair-approvals" % len(more))
    # older first: the last row of a card counts
    return (added + kept, more + now_bad) if added or voided or more else None


def _holds(copy, now, ledger, journal, lines):
    known = {r["key"] for r in now}
    added = [r for r in copy if r["key"] not in known]
    for r in added:
        lines.append("comes back: hold %s of %s (%s)" % (r["key"], r["id"], r["reason"]))
    for r in now:
        if r["key"] not in {x["key"] for x in copy}:
            lines.append("only in the live list, stays: hold %s of %s (%s)" % (r["key"], r["id"], r["reason"]))
    if not added:
        return None
    joined = now + added
    # A hold that only follows from the ledger can end when the record gets a row about the same text: write it down
    after = {r["key"] for r in ob.hand.derived(ledger, joined, journal) + joined}
    held = {(r["id"], r.get("sha")) for r in joined if ob.hand.status(r, ledger.get(r["id"]), journal) == ob.hand.HELD}
    joined += [{k: v for k, v in r.items() if k != "derived"} for r in ob.hand.derived(ledger, now, journal)
               if r["key"] not in after and (r["id"], r["sha"]) not in held]
    return json.dumps(joined, indent=1, sort_keys=True).encode("utf-8")


def _ledger(copy, now, ledger, lines):
    copy, back = ob.living.split_damaged(copy), {}
    for mid in sorted(copy.damaged):
        lines.append("damaged in the copy, left out: %s" % mid)
    for mid, m in sorted(copy.items()):
        if mid not in now:
            back[mid] = m
        elif now[mid] != m:
            state = now[mid].get("state") if mid in ledger else "damaged"
            lines.append("differs, the live row stays: %s (%s; in the copy %s)" % (mid, state, m["state"]))
    for mid in sorted(set(now) - set(copy) - set(copy.damaged)):
        lines.append("only in the live list, stays: %s (%s)" % (mid, ledger[mid]["state"] if mid in ledger else "damaged"))
    return back


def _close(ledger, back, journal, torn, holds, reason, lines, full):
    """Close every open draft, or make it a question. full: say chat, topic and text too. Gives the drafts to log."""
    history, before, touched = _history(), dict(ledger), []
    ledger.update(back)
    for mid, m in sorted(ledger.items()):
        was, again = m["state"], m.get("droppedReason") == reason
        if mid not in back and not again and (was not in ob.OPEN or m.get("orphan")):
            continue  # an orphan is text in a chat app's box; sync keeps those rows
        state, why = (was, (None, None)) if again else _state(m, before, journal, torn, holds, history)
        if m.get("sendPreview") or was in ob.OPEN:
            ob.living.new_revision(m)
        if state == "dropped" and was in ob.OPEN:
            for k in CARD:
                m.pop(k, None)
            m["droppedReason"] = reason
        if state == ob.UNCLEAR and was != ob.UNCLEAR:
            m.pop("sendSnapshot", None)
            m.pop("approval", None)
            if why[1]:
                m["approval"] = why[1]
        if state == ob.UNCLEAR and m.get("approval"):
            m["restoredTry"] = m["approval"]  # what was settled about it since is only known to a person now
        lines.append("%s: %s as %s%s" % ("comes back" if mid in back else "closed before by this restore" if again else
                                         "live draft", mid, state, " (%s)" % why[0] if why[0] else ""))
        if state != was:
            ob.set_state(m, state)
        touched.append(m)
        if full and (again or was in ob.OPEN):
            lines += _tell(m, was, journal)
    return touched


def _tell(m, was, journal):
    """The lines a person needs to go on with a draft that was open."""
    parts = (m.get("merge") or {}).get("parts") or []
    try:
        texts = [ob.living.read_part(p) for p in parts] or [ob.hand.local_text(m)]
    except ob.Fail:
        texts = [None]
    out = ["  chat: %s, topic: %s" % tuple(ob.living.plain(str(m.get(k) or "none")) for k in ("chat", "topic"))]
    for text in texts:
        shown = "its text isn't in the outbox" if text is None else ob.desk.plain(ob.mask_preview(text)[0], keep="\n\t")[0]
        out += ["  | " + x for x in shown.split("\n")]
    if parts or m.get("mergedFrom"):
        out.append("  it joins more than one text: look in the chat for each of them before you add it again")
    if was == "staged":
        out.append("  it may still stand in the chat app's box")
    if m["state"] == ob.UNCLEAR:
        n = ob.desk.label(next((r for r in journal if r["approval"] == m.get("approval") and r.get("version")), None)
                          or m.get("sendPreview") or {})
        out.append("  look in the chat, then " + ("have DECIDE show its card and type sent %s or not sent %s" % (n, n) if n else
                   "run fleet outbox mark-sent %s or fleet outbox drop %s in your own shell" % (m["id"], m["id"])))
    return out


def _history():
    """draft id -> its events in log.jsonl, or None when the log is missing or one of its lines can't be read."""
    try:
        got = _read(ob.LOG)
        out = {}
        for raw in got[0].splitlines(keepends=True) if got else ():
            row = json.loads(raw)
            if not raw.endswith(b"\n") or not isinstance(row.get("event"), str):
                return None
            out.setdefault(row.get("id"), []).append(row)
        return out if got else None
    except (OSError, ValueError, AttributeError, TypeError, RecursionError):
        return None


def _soon(at, copied):
    """The log line of a copy that the row knows about; it is written right after the row."""
    at, copied = ob.parse_iso(at), ob.parse_iso(copied)
    return at is not None and copied is not None and at <= copied + 5


def _state(m, ledger, journal, bad, holds, history):
    """(state, (why, approval)) for a draft that comes back from a copy. The approval is the try nobody has settled."""
    mid, state = m["id"], m["state"]
    if state == ob.UNCLEAR:
        return state, (None, None)
    if state not in ob.OPEN:
        # a draft that is over ends its hold, and that could let another draft with the same text go
        if any(r["id"] == mid and ob.hand.status(r, None, journal) in (ob.hand.HELD, ob.hand.WATCH) for r in holds):
            return ob.UNCLEAR, ("a hold on its text is still open", None)
        return state, (None, None)
    tried = [r for r in journal if r["id"] == mid and r["used"]]
    settled = {r["approval"] for r in tried if r.get("outcome") == ob.living.NOT_SENT}
    for r in tried:
        if r["approval"] not in settled:
            return ob.UNCLEAR, ("its approval was used", r["approval"])
    if any(ob.approval_prefix_id(raw) in (None, mid) for raw in bad):
        return ob.UNCLEAR, ("the approval list has damaged lines", None)
    if m.get("sentAsk"):
        return ob.UNCLEAR, ("it had an open question whether it was sent by hand", None)
    for host in ledger.values():
        parts = (host.get("merge") or {}).get("parts", []) + host.get("mergedFrom", [])
        if host["id"] != mid and any(p["id"] == mid for p in parts):
            return ob.UNCLEAR, ("its text went into %s" % host["id"], None)
    if ob.desk.copied(m) and not any(r["id"] == mid and ob.hand.status(r, m, journal) == ob.hand.HELD for r in holds):
        return ob.UNCLEAR, ("it was copied by hand and may have been pasted", None)
    events = (history or {}).get(ob.living.log_names(m)[0]) or []
    if history is None or not events or events[0]["event"] not in FIRST:
        return ob.UNCLEAR, ("the log can't show that it wasn't sent", None)
    settled |= {e.get("attempt") for e in events if e["event"] == "not-sent"}
    for e in events:
        if (e["event"] in QUIET or e["event"] in TRIES and e.get("approval") and e["approval"] in settled
                or e["event"] == "merge" and e.get("into") in (None, mid)
                or e["event"] == "copy" and m.get("copiedAt") and _soon(e.get("at"), m["copiedAt"])):
            continue
        return ob.UNCLEAR, ("the log says %s" % e["event"], e.get("approval") or e.get("attempt"))
    return "dropped", (None, None)


def add_parsers(sp):
    x = sp.add_parser("backups", help="list the copies kept of the outbox lists: list, time, size and rows, never a text")
    x.add_argument("--json", action="store_true")
    x = sp.add_parser("restore", help="DECIDE or the human's own shell: show what joining a copy into the live list would "
                                      "change (--apply is off in this version)")
    x.add_argument("copy", metavar="COPY", help="a name from fleet outbox backups")
    x.add_argument("--apply", action="store_true", help="off in this version")
    return {"backups": cmd_backups, "restore": cmd_restore}

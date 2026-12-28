"""fleet outbox, the snooze of a draft (issue #1054): `fleet outbox snooze ID [WHEN]`, `snooze draft N [WHEN]` in DECIDE.

The same times and the same one-day default as a call's snooze (#859). The ledger row holds it: `snooze` = {until, at,
token, by, number, letter, replies}. It is no draft state: a draft is out of the lists while `until` is ahead, so it is back
on time without any tick, and `fleet tick` then writes the one line to DECIDE and takes the field away.

Snoozing sends and approves nothing. Under the ledger lock, the one a send spends its approval under, it drops the card, gives
the draft a new revision and marks an approval nobody used as void, so nothing shown or typed before counts afterwards. A send
that already began is refused here, and check() in fleet_outbox.py refuses every step towards a send while it is snoozed.
"""
import contextlib
import datetime
import json
import os
import re
import sys
import tempfile
import time
import uuid
from pathlib import Path

ob = None  # fleet_outbox, bound by it
TOWARDS_A_SEND = ("stage", "copy", "preview", "approve", "send", "hand-sent", "tell")
TICK_BUDGET = 10  # seconds: after this a tick starts no further chat read; the next one goes on


def bind(names):
    global ob
    ob = names["living"].Core(names)


# ---- what the other parts ask ----------------------------------------------------------------------------------

def pending(m):
    """Snoozed, or due and not yet announced."""
    return isinstance(m.get("snooze"), dict) and m.get("state") in ob.OPEN


def until(m):
    """The return time (ISO) while the draft is snoozed, else None. Wall time, so a machine that slept is right too."""
    t = ob.parse_iso(m["snooze"].get("until")) if pending(m) else None
    return ob.iso(t) if t is not None and t > ob.now() else None


def local(at):
    """An ISO time as DECIDE prints a call's snooze."""
    return time.strftime("%a %Y-%m-%d %H:%M %Z", time.localtime(ob.parse_iso(at)))


def told(m):
    """How a list or a line names a snoozed draft: its return time, and texts that wait in it for OUTBOX."""
    parts = len((m.get("merge") or {}).get("parts") or [])
    return "snoozed until %s%s" % (local(until(m)), ", %d texts to combine" % parts if parts else "")


def refuse(m, verb):
    if verb in TOWARDS_A_SEND and until(m):
        if verb == "hand-sent":
            raise ob.Fail("hand-sent: %s is snoozed until %s. If it was already posted, tell DECIDE now to reconcile "
                          "delivery before a new send. Do not post it again." % (m["id"], local(until(m))))
        raise ob.Fail("%s: %s is snoozed until %s; fleet outbox unsnooze %s brings it back now"
                      % (verb, m["id"], local(until(m)), m["id"]))


# ---- snooze and unsnooze ---------------------------------------------------------------------------------------

def human_only(verb):
    import fleet_caller
    try:
        fleet_caller.answer_caller()
    except fleet_caller.NotAllowed as e:
        raise ob.Fail("%s: only the human or DECIDE snoozes a draft or brings it back (%s)" % (verb, e))
    if not ob.living.mesh().human_caller(allow_decide=True):
        raise ob.Fail("%s: only the human or DECIDE snoozes a draft or brings it back" % verb)


def name(m):
    """The draft for a line the human reads: its id, with the card label they last saw."""
    shown = m.get("sendPreview") or m.get("snooze") or {}
    label = ob.desk.label(shown)
    return "Draft %s (%s)" % (label, m["id"]) if label else "Draft %s" % m["id"]


def find(d, a):
    """The draft a.id names. --typed: the words typed in DECIDE, so a card label (3, 3b) comes before an id."""
    if not a.typed:
        return ob.get(d, a.id)
    ref, hits = a.id.lower(), []
    for m in d.values():
        shown = m.get("sendPreview") or m.get("snooze") or {}
        label = ob.desk.label(shown) if m.get("state") in ob.OPEN + (ob.UNCLEAR,) and isinstance(shown, dict) else None
        if label and ref in (label, str(shown["number"])):
            hits.append(m)
    if len(hits) == 1:
        return hits[0]
    if not hits and a.id in d:
        return d[a.id]
    raise ob.Fail("no open draft is shown as %s, so nothing was changed; use its id (fleet outbox status)" % a.id
                  if not hits else "the draft list is damaged: %d drafts are shown as %s; use an id" % (len(hits), a.id))


def requested(words):
    import fleet_table
    text = " ".join(words)
    try:
        if re.fullmatch(r"\d+(\.\d+)?", text):  # a bare number is minutes, as in fleet decisions snooze
            at = datetime.datetime.now(datetime.timezone.utc) + datetime.timedelta(minutes=float(text))
        else:
            at = fleet_table.parse_when(text)
    except (ValueError, OverflowError) as e:
        raise ob.Fail("snooze: %s" % (e if isinstance(e, ValueError) else "that time is too far away"))
    if at <= datetime.datetime.now(datetime.timezone.utc):
        raise ob.Fail("snooze: Give a return time in the future.")
    return ob.iso(at.timestamp())


def refuse_begun(m, rows, damaged):
    mid = m["id"]
    if ob.living.unsettled(rows, mid):
        raise ob.Fail("snooze: a send of %s began and nobody has said whether it arrived; settle that first" % mid)
    if {owner for _, owner in damaged} & {None, mid}:
        raise ob.Fail("snooze: the approval list has damaged lines, so an approval of %s can't be voided; run fleet outbox "
                      "repair-approvals first" % mid)
    if ob.sent_ask(m, ageless=True):
        raise ob.Fail("snooze: %s has an open question whether you sent it by hand; answer it first (confirm sent N or "
                      "not sent N)" % mid)
    if m.get("orphan"):
        raise ob.Fail("snooze: %s is gone from the place it came from, so there is nothing to snooze" % mid)


def void_unused(mid, rows):
    """Mark every approval of this draft that nobody used as voided, in place. Damaged lines of others stay as they are. It
    runs after the ledger is saved: the card is gone and the revision changed, so one that a crash or a full
    disk leaves unmarked can't send, and the return marks it."""
    used = {r["approval"] for r in rows if r["used"]}
    if not any(r["id"] == mid and r["approval"] not in used and not r.get("voided") for r in rows):
        return
    out, path = [], os.path.realpath(ob.APPROVALS)  # a link stays a link, as in record_approvals
    with open(path, "rb") as f:
        for raw in f:
            try:
                row = json.loads(raw)
                if row["id"] == mid and row["approval"] not in used:
                    raw = ob.approval_record({**row, "voided": True})
            except (ValueError, KeyError, TypeError, RecursionError):
                pass
            out.append(raw)
    ob.backup.before(ob.APPROVALS, b"".join(out))
    with tempfile.NamedTemporaryFile(dir=os.path.dirname(path), prefix=".approval-snooze-", delete=False) as tmp:
        try:
            tmp.writelines(out)
            tmp.flush()
            os.fsync(tmp.fileno())
            os.replace(tmp.name, path)
        finally:
            Path(tmp.name).unlink(missing_ok=True)
    directory = os.open(os.path.dirname(path), os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(directory)  # or a power loss brings the old file back, as in record_approvals
    finally:
        os.close(directory)


def mark_void(mid):
    try:
        void_unused(mid, ob.approval_history()[0])
    except (OSError, ob.Fail) as e:
        print("WARN the old approval of %s can't send any more, but the approval list couldn't be written (%s)"
              % (mid, getattr(e, "strerror", None) or type(e).__name__), file=sys.stderr)


def log_saved(event, row, **details):
    try:
        ob.log(event, row, **details)
    except (OSError, ob.Fail) as e:
        print("WARN %s saved for %s but the log failed (%s)" % (event, row["id"], type(e).__name__), file=sys.stderr)


def cmd_snooze(a):
    human_only("snooze")
    at = requested(a.when)
    with ob.Locked():
        d = ob.load_ledger()
        m = find(d, a)
        if ob.snapshot_active(m):
            raise ob.Fail("snooze: %s is being sent right now; wait for the result" % m["id"])
        ob.check(m, "snooze")
        rows, damaged = ob.approval_history()
        refuse_begun(m, rows, damaged)
        label, shown = name(m), m.get("sendPreview") or {}
        old = m["snooze"] if pending(m) else {}
        ob.save_preview_sequence(d, rows, allocate=False)  # the card goes, and its number never comes back
        ob.living.new_revision(m)
        m.pop("sendPreview", None)
        keep = shown or old
        m["snooze"] = {"until": at, "at": ob.iso() if shown or not old.get("at") else old["at"], "token": uuid.uuid4().hex,
                       "by": ob.who(), "number": keep.get("number"), "letter": keep.get("letter"),
                       "replies": keep.get("replies")}
        ob.save_ledger(d)
        mark_void(m["id"])
        log_saved("snooze", m, until=at)
    if a.json:
        print(json.dumps({"ok": True, "id": m["id"], "snoozedUntil": at}))
    else:
        print("%s snoozed until %s." % (label, local(at)))
    return 0


def cmd_unsnooze(a):
    human_only("unsnooze")
    with ob.Locked():
        m = find(ob.load_ledger(), a)
        if not pending(m):
            raise ob.Fail("unsnooze: %s isn't snoozed" % m["id"])
    chat = news(m)
    row = end(m, chat)
    if not row:
        raise ob.Fail("unsnooze: %s changed meanwhile; look at fleet outbox status" % m["id"])
    text = line(row, chat)
    print(json.dumps({"ok": True, "id": m["id"], "line": text}) if a.json else text)
    return 0


# ---- the return ------------------------------------------------------------------------------------------------

def since(m, cfg):
    """What happened in the chat since the card, or since the snooze when there was none. Counts and times only."""
    app, base = ob.living.app_of(m), m["snooze"].get("replies")
    own = ob.living.for_app(cfg, app)
    if not app or ob.replies.source(own, app)[0] in (None, "missing"):
        return "the kit has no way to read its chat, so look there for new messages"
    binding = {"app": app, "chat": m.get("chat"), "threadId": None if m.get("channelTarget") else ob.living.thread_of(m),
               "channelTarget": m.get("channelTarget"), **ob.living.bound_chat(cfg, app, m)}
    if m.get("members") and not binding["threadId"]:
        binding["members"] = m["members"]
        binding["threadId"] = ob.new_chat_thread(own, binding, m["id"])
        if not binding["threadId"]:
            return "no chat with exactly these members was found yet. Its new card will check again"
    known = ob.replies.usable(base) and base.get("source") != ob.replies.NEW_CHAT
    began = ob.parse_iso(m["snooze"].get("at")) or 0
    # A long sleep can put the start outside a new card's normal read window.
    start = base["since"] if known else (int(began) if began < ob.now() - ob.replies.SPAN else None)
    now_ = ob.replies.read(own, app, binding, m["id"], start)
    if not known:  # no card before the snooze: what was there when it began is what the human knew
        base = {**now_, "ids": [x for x in now_["ids"] if x[2] < began]}
    elif ob.replies.went_back(base, now_):
        raise ob.replies.Unread("what was read is older than what the card saw")
    found = ob.replies.changes(base, now_)
    text = ob.replies.told(found) if found else "no new message in the chat since the card"
    return text if known else text.replace("since the card", "since the snooze")


def news(m):
    """What the return line says of the chat. It reads the chat, so it runs outside the ledger lock."""
    try:
        return since(m, ob.load_config())
    except ob.replies.Unread as e:
        return "the chat couldn't be read (%s), so look there for new messages" % e
    except Exception:  # whatever is wrong with the draft or the config, it still comes back
        return "the chat couldn't be read, so look there for new messages"


def line(m, chat):
    """The one line about a draft that is back."""
    back = "Draft %s is back from its snooze: %s. " % (m["id"], chat)
    if m.get("sendPreview"):  # the human was quicker than the tick; its state is in the list, approved or not
        return back + "Its new card was already shown: fleet outbox status says what it waits for"
    return back + "Nothing is approved: it needs %s%sa new card and a new send" % (
        "its texts combined, then " if m.get("merge") else "", "" if m["state"] in ob.READY else "its text checked, then ")


def end(m, chat, *, tick=False):
    """Take this very snooze off the draft and return its row. None when it moved, ended or closed meanwhile."""
    with ob.Locked(ob.living.TICK_LOCK_WAIT if tick else None):
        d = ob.load_ledger()
        row = d.get(m["id"])
        if not row or not pending(row) or row["snooze"].get("token") != m["snooze"].get("token"):
            return None
        # Keep the token check, inbox line and removal together. A reschedule can win during the chat read.
        if until(row):
            if tick:
                return None
        elif not announce(row, chat):
            if tick:
                return None
            raise ob.Fail("unsnooze: DECIDE could not be told. The next tick will retry.")
        row.pop("snooze")
        row["waitingSince"] = ob.iso()  # the reminders start again, or the return would be told twice
        ob.save_ledger(d)
        if not row.get("sendPreview"):  # with a new card an approval can be a new one
            mark_void(m["id"])
        log_saved("snooze-ended", row)
    return row


@contextlib.contextmanager
def short_reads():
    """Inside a tick one read may not take a tick's whole time."""
    old = os.environ.get("FLEET_OUTBOX_TIMEOUT")
    os.environ["FLEET_OUTBOX_TIMEOUT"] = str(min(ob.adapter_timeout(), ob.living.TICK_ADAPTER_TIMEOUT))
    try:
        yield
    finally:
        if old is None:
            del os.environ["FLEET_OUTBOX_TIMEOUT"]
        else:
            os.environ["FLEET_OUTBOX_TIMEOUT"] = old


def announce(m, chat):
    said = ob.desk.tell("OUTBOX", None, "[outbox snooze %s] %s" % (m["id"], line(m, chat)),
                        "outbox-snooze-%s-%s" % (m["id"], m["snooze"].get("token")), again=False)
    if said.startswith("not told"):
        print("WARN DECIDE was %s; tried again next time" % said, file=sys.stderr)
        return False
    return True


def tick_job(d):
    """One line to DECIDE per draft whose time came. The line first, then the ledger: its inbox id is the snooze's own, so a
    tick that died in between doesn't write it twice."""
    began = time.monotonic()
    for m in d.values():
        if not pending(m) or until(m):
            continue
        if time.monotonic() - began > TICK_BUDGET:
            return
        with short_reads():
            chat = news(m)
        end(m, chat, tick=True)


def add_parsers(sp):
    for verb in ("snooze", "unsnooze"):
        x = sp.add_parser(verb)
        x.add_argument("id")
        if verb == "snooze":
            x.add_argument("when", nargs="*", help="3h, 2d, 17:30, 9am, mon 9am, tomorrow (default 1 day)")
        x.add_argument("--typed", action="store_true", help="ID is what the human typed in DECIDE: a card number first")
        x.add_argument("--json", action="store_true")
    return {"snooze": cmd_snooze, "unsnooze": cmd_unsnooze}

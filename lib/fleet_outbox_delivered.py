"""fleet outbox: did the Teams message land? (issue #778)

After OUTBOX's send command confirms the press (exit 0), the kit asks the chat app to read the message back: whosaid's
`drafts delivered` reads the Teams app cache (the notes-to-self chat included), then, read-only, an open Teams page,
and waits up to --wait seconds. Its last stdout line is the verdict:

  {"verified", "message_id", "server_time", "source": "app"|"browser"|null,
   "reason": null|"not_found"|"several"|"no_id"|"mid_mismatch"|"cannot_tell"|"usage", ...}
  exit 0 verified, 3 unconfirmed, 2 usage

A verdict of no_id (a match that has no message id yet: a message just sent from a browser tab renders before Teams
gives it one) is read again every 5 s, for up to the check's own wait, before it counts (issue #844); only a no_id still
standing then records the send unverified and asks DECIDE. FLEET_OUTBOX_RECHECK_INTERVAL and FLEET_OUTBOX_RECHECK_WAIT
(seconds) tune that.

The draft stays sent either way: the press happened, and nothing is ever sent again by itself. What the check adds is
the ledger's `delivery` record and one of two flags:

  sent-verified    exit 0 and a verdict that says verified, with a message id, a server time and a source
  sent-unverified  anything else, with a reason: whosaid's own, or no_check (the check is missing: an older whosaid
                   without the verb, or no such program), interrupted (the send stopped before a verdict; the
                   tick finds it) or check_failed (no verdict, or one that contradicts its exit code). DECIDE
                   gets one call: landed or not landed. Landed records it verified by the human; not landed
                   puts the draft back for a new card and a new send N, and sends nothing

Which check runs: adapter.delivered (an argv with {id}, or with {thread}, {since} and {body_file}; false turns it
off), else for a whosaid `drafts send` command the same whosaid's `drafts delivered --thread {thread} --since {since}
--body-file {body_file} --wait 60`. Any other sender gets no check, as before. To a whosaid `drafts delivered` argv the
kit adds --mid with the receipt's message id and --mention per mentioned name.

`fleet outbox check-delivery ID [--json]` and the fleet-mesh MCP tool `outbox_verify {id}` run the check again for a
sent draft, read-only towards the chat. A verified read upgrades an unverified record; nothing downgrades a verified
one. State: ledger.json `delivery`, and delivered/<id>.md (mode 600): the text that was sent, which a later check
compares with.
"""
import json
import os
import re
import subprocess
import sys
import time
sys.path += {os.path.dirname(os.path.realpath(__file__))}.difference(sys.path)  # this file may be loaded on its own
import fleet_state_guard  # noqa: E402,F401  only the installed kit uses the real records

import fleet_outbox_tab as tabs

ob = None  # fleet_outbox's globals (it runs as __main__), bound by bind()

WAIT = int(os.environ.get("FLEET_OUTBOX_DELIVERED_WAIT") or 60)  # whosaid's --wait in the derived argv
SLACK = 30          # the check's timeout is its --wait plus this
SKEW = 30           # seconds before the send's start that a post can count from (clock skew between box and server)
REASONS = ("not_found", "several", "no_id", "mid_mismatch", "cannot_tell", "usage")
KIT_REASONS = ("no_check", "check_failed", "interrupted")
SOURCES = ("app", "browser")
LANDED, NOT_LANDED = "landed", "not landed"
SENDER = "OUTBOX"
PLACES = ("thread", "since", "body_file", "mid")
TRANSIENT = ("no_id",)  # a read the next seconds can change: read again before warning (#844)
RECHECK_INTERVAL = 5    # seconds between those reads (FLEET_OUTBOX_RECHECK_INTERVAL)
RECHECK_WAIT = WAIT     # how long they go on (FLEET_OUTBOX_RECHECK_WAIT)


def bind(names):
    global ob
    from fleet_outbox_living import Core
    ob = Core(names)


# ---- config ---------------------------------------------------------------------------------------------------

def read_setting(ad, path):
    """adapter.delivered: None (not set), False (off) or an argv. Anything else is refused."""
    v = ad.get("delivered")
    if v is None or v is False:
        return v
    if not (isinstance(v, list) and v and all(isinstance(x, str) for x in v)
            and (any("{id}" in x for x in v) or all(any("{%s}" % f in x for x in v) for f in PLACES[:3]))):
        raise ob.Fail("outbox config %s: adapter.delivered must be an argv list with {id}, or with {thread}, {since} "
                      "and {body_file}, or false" % path)
    return list(v)


def check_argv(cfg):
    """The check's argv for this config, or None: no check runs."""
    ad = cfg.get("adapter") or {}
    if ad.get("delivered") is not None:
        return list(ad["delivered"]) if ad["delivered"] else None
    cmd = (cfg.get("send") or {}).get("command")
    if not tabs.is_whosaid_send(cmd):
        return None
    i = next(i for i in range(len(cmd) - 1) if cmd[i] == "drafts" and cmd[i + 1] == "send")
    return cmd[:i] + ["drafts", "delivered", "--thread", "{thread}", "--since", "{since}", "--body-file", "{body_file}",
                      "--wait", str(WAIT)]


def wait_of(argv):
    try:
        return max(0, float(argv[argv.index("--wait") + 1]))
    except (ValueError, IndexError):
        return WAIT


# ---- the check --------------------------------------------------------------------------------------------------

def text_path(mid):
    return os.path.join(ob.ODIR, "delivered", "%s.md" % mid)


def plan(cfg, app, mid, text, mentions, start):
    """Before the send: the record a check will fill, or None when no check runs for this draft. The sent text is kept
    privately so a later check compares with the same words."""
    argv = check_argv(cfg)
    if not argv or app != "teams":
        return None
    from fleet_outbox_living import write_private
    write_private(text_path(mid), text.encode("utf-8"))
    return {"verified": None, "since": ob.iso(start - SKEW), "mentions": [m for m in mentions or [] if isinstance(m, str)]}


def verdict_of(rc, out):
    """(verified, fields) from the check's exit code and last stdout line, strictly. fields are the ledger's."""
    line = next((x for x in reversed((out or "").splitlines()) if x.strip()), "")
    try:
        v = json.loads(line, object_pairs_hook=ob.unique_receipt)
    except (ValueError, RecursionError):
        v = None
    if not isinstance(v, dict) or not isinstance(v.get("verified"), bool):
        return False, {"reason": "no_check" if rc == 2 or rc is None else "check_failed"}
    keep = {k: v.get(k) for k in ("waited_seconds", "attempts") if type(v.get(k)) in (int, float)}
    if v["verified"]:
        mid = ob.receipt_message_id(v.get("message_id"))
        when = v.get("server_time")
        if rc == 0 and mid and isinstance(when, str) and ob.parse_iso(when) is not None and v.get("source") in SOURCES:
            return True, dict(keep, message_id=mid, server_time=when, source=v["source"], reason=None)
        return False, dict(keep, reason="check_failed")
    reason = v.get("reason")
    if rc in (2, 3) and reason in REASONS and (reason == "usage") == (rc == 2):
        return False, dict(keep, reason=reason)
    return False, dict(keep, reason="check_failed")


def run_check(cfg, mid, rec, message=None):
    """Run the check once for the sent draft mid. Read-only towards the chat. (verified, fields)."""
    argv = check_argv(cfg)
    if not argv:
        return False, {"reason": "no_check"}
    m_thread = rec.get("thread") or ""
    if tabs.whosaid_drafts(argv, ("delivered",)):
        # whosaid takes only a Teams message id (digits) as --mid and calls anything else usage
        if message and str(message).isdigit() and not any("{mid}" in x for x in argv):
            argv = argv + ["--mid", "{mid}"]
        for name in rec.get("mentions") or []:
            argv = argv + ["--mention", name]
    fields = {"thread": m_thread, "since": rec.get("since") or "", "body_file": text_path(mid), "mid": message or ""}
    try:
        rc, out, _ = ob.run_adapter("delivered", argv, mid=mid, ok=tuple(range(256)), with_rc=True,
                                    timeout=wait_of(argv) + SLACK, fields=fields)
    except ob.AdapterFail as e:
        missing = "can't be run" in str(e)
        return False, {"reason": "no_check" if missing else "check_failed"}
    return verdict_of(rc, out)


def flags(m):
    d = m.get("delivery")
    if m.get("state") != "sent" or not isinstance(d, dict) or d.get("verified") is None:
        return []
    return ["sent-verified" if d["verified"] is True else "sent-unverified"]


def line(mid, d, message=None):
    """The result line's words for a record."""
    if d.get("verified"):
        return "verified via %s, message %s at %s" % (d.get("source"), d.get("message_id"), d.get("server_time") or "?")
    return "unverified (%s)" % d.get("reason")


def record(mid, ok, fields, how):
    """Write the verdict into the ledger. Never downgrades a verified record. Returns the record now in the ledger."""
    with ob.Locked():
        d = ob.load_ledger()
        m = ob.get(d, mid)
        rec = dict(m.get("delivery") or {})
        before = rec.get("verified")
        rec["checkedAt"] = ob.iso()
        rec["checks"] = int(rec.get("checks") or 0) + 1
        if before is True:
            event = "delivery-recheck"
        else:
            rec.update(fields, verified=ok)
            if not ok:
                for k in ("message_id", "server_time", "source"):
                    rec.pop(k, None) if k not in fields else None
            event = "delivery-verified" if ok else "delivery-unverified" if before is None else "delivery-recheck"
            if ok and not ob.receipt_message_id(m.get("messageId")):
                m["messageId"] = fields["message_id"]
        m["delivery"] = rec
        ob.save_ledger(d)
        ob.log(event, m, how=how, verified=rec.get("verified"), reason=rec.get("reason"),
               source=rec.get("source"), messageId=rec.get("message_id"))
    return rec


def recheck(cfg, mid, rec, message, sleep=time.sleep, clock=time.monotonic):
    """Issue #844: a message just sent from a browser tab renders before Teams gives it an id, so the first read can
    say no_id although the message landed (an older whosaid also stops its own wait there). A no_id read is read
    again every RECHECK_INTERVAL seconds for up to RECHECK_WAIT; only a verdict still standing then is the answer.
    Every other verdict is the answer at once."""
    ok, fields = run_check(cfg, mid, rec, message)
    interval = max(0.05, _env_float("FLEET_OUTBOX_RECHECK_INTERVAL", RECHECK_INTERVAL))
    end = clock() + max(0.0, _env_float("FLEET_OUTBOX_RECHECK_WAIT", RECHECK_WAIT))
    while not ok and fields.get("reason") in TRANSIENT and clock() < end:
        sleep(min(interval, max(0.0, end - clock())))
        ok, fields = run_check(cfg, mid, rec, message)
    return ok, fields


def _env_float(name, default):
    try:
        return float(os.environ.get(name) or default)
    except ValueError:
        return default


def after_send(cfg, mid, approval_row, message):
    """Run by cmd_send after a confirmed press. Returns (ok, record, note for DECIDE)."""
    with ob.Locked():
        rec = dict(ob.get(ob.load_ledger(), mid).get("delivery") or {})
    ok, fields = recheck(cfg, mid, rec, message)
    rec = record(mid, ok, fields, "send")
    if rec.get("verified"):
        return True, rec, "Delivery verified via %s (message %s, %s)" % (rec["source"], rec["message_id"],
                                                                         rec.get("server_time"))
    asked = ask(mid, rec, approval_row)
    return False, rec, "Sent, but unverified (%s): nothing read it back. %s" % (rec.get("reason"), asked)


# ---- the confirm step in DECIDE ------------------------------------------------------------------------------------

def marker(mid, rec):
    return "[outbox-delivery %s %s]" % (mid, rec.get("since") or "?")


def mesh():
    import fleet_mesh
    return fleet_mesh


def find_call(mid, rec):
    want = marker(mid, rec)
    for row in mesh().decisions():
        if isinstance(row, dict) and row.get("from") == SENDER and str(row.get("question") or "").startswith(want):
            return row
    return None


def ask(mid, rec, approval_row=None):
    """One DECIDE call for an unverified send, once. A failure is tried again by the tick."""
    try:
        if find_call(mid, rec):
            return "DECIDE already asks whether it landed"
        with ob.Locked():
            m = ob.get(ob.load_ledger(), mid)
        number = (approval_row or {}).get("number") or (m.get("sendPreview") or {}).get("number")
        mesh().t_decision_open({
            "from": SENDER, "sendApproval": False, "options": [LANDED, NOT_LANDED], "question": (
                "%s Did draft %s%s for %s land? OUTBOX pressed Send and whosaid confirmed the press, but the read-back "
                "didn't find it (%s). It is never sent again by itself. `landed` records it delivered; `not landed` "
                "sends nothing and puts the draft back, so it needs a new card and a new send N."
                % (marker(mid, rec), mid, " (card %s)" % number if number else "", m.get("chat") or "?",
                   rec.get("reason")))})
        return "DECIDE asks whether it landed"
    except Exception as e:
        print("WARN the landed question about %s is asked at a later tick: %s" % (mid, e), file=sys.stderr)
        return "The landed question is asked at the next tick"


def answer_words(row):
    words = re.sub(r"^[a-z]: ", "", str(row.get("answer") or "").strip().lower())
    return {"landed": LANDED, "not landed": NOT_LANDED, "not-landed": NOT_LANDED}.get(words)


def settle(mid, answer, by):
    """The human's answer to an unverified send. landed: verified by the human. not landed: the draft goes back to
    its earlier open state with a new send revision, so the spent send N can't send it; a new card and send N can."""
    with ob.Locked():
        d = ob.load_ledger()
        m = ob.get(d, mid)
        rec = dict(m.get("delivery") or {})
        if m["state"] != "sent" or rec.get("verified") is not False:
            raise ob.Fail("%s has no unverified send to answer about (%s%s); nothing changed" % (
                mid, m["state"], ", delivery verified" if rec.get("verified") else ""))
        rec.update(answeredBy=by, answeredAt=ob.iso())
        if answer == LANDED:
            rec.update(verified=True, source="human", reason=None, landed=True)
            m["delivery"] = rec
            event, msg = "delivery-landed", "%s landed: recorded as delivered on the human's word" % mid
        else:
            rec.update(landed=False, reason="not_landed")
            m["delivery"] = rec
            # Like a `not sent` answer (living.not_sent): the journal first, so a crash before the ledger write is
            # finished by the next load (finish_not_sent); then the draft goes on with a new revision and no card.
            this = m.get("approval") or ob.living.attempt(m, ob.read_send_approvals(mid))
            left = ob.living.other_tries(m, this)
            for row in ob.living.unsettled(ob.read_send_approvals(mid), mid):
                if row["approval"] == this:
                    ob.record_approval({**row, "outcome": ob.living.NOT_SENT, "outcomeBy": by, "outcomeAt": ob.iso()})
            was = {k: m.pop(k) for k in ("sentAt", "sentBy", "sentProof", "messageId", "sentPrior") if k in m}
            at = ob.iso()
            ob.living.reopen(m, this, by, at, ob.uuid.uuid4().hex)
            ob.living.wait_for(m, left)
            m.setdefault("unsent", []).append({"at": at, "by": by, "reason": "not landed (delivery check)",
                                               "sentBy": was.get("sentBy"), "sentAt": was.get("sentAt")})
            if ob.load_config()["adapter"]["format"] == "whosaid" and m.get("source") == "adapter":
                m["whosaidClosed"] = True  # whosaid closed its copy at the send; the card says copy (#619)
            event, msg = "delivery-not-landed", "%s didn't land: %s" % (mid, ob.living.OTHER_TRY if left else (
                "back to %s. Nothing is sent by itself; it needs a new card and a new send N" % m["state"]))
        ob.save_ledger(d)
        ob.log(event, m, by=by)
    return rec, msg


def close_call(mid, rec, words):
    try:
        row = find_call(mid, rec)
        if row and row.get("status") == "open":
            return mesh().t_decision_answer({"id": row["id"], "answer": words})
    except Exception as e:
        print("WARN the landed question for %s is still open in DECIDE: %s" % (mid, e), file=sys.stderr)
    return None


def cmd_delivery_answer(a):
    by = ob.desk.recorder(a, "delivery-answer")
    answer = LANDED if a.answer == "landed" else NOT_LANDED
    with ob.Locked():
        rec = dict(ob.get(ob.load_ledger(), a.id).get("delivery") or {})
    _, msg = settle(a.id, answer, by)
    print("OK " + msg)
    close_call(a.id, rec, answer)
    return 0


def cmd_check_delivery(a):
    """Run the check again for a sent draft (read-only towards the chat) and record what it found."""
    cfg = ob.load_config()
    with ob.Locked():
        m = dict(ob.get(ob.load_ledger(), a.id))
    rec = m.get("delivery")
    if m["state"] != "sent" or not isinstance(rec, dict) or not os.path.isfile(text_path(a.id)):
        raise ob.Fail("%s was not sent by OUTBOX with a delivery check (%s); there is nothing to check"
                      % (a.id, m["state"]))
    ok, fields = run_check(cfg, a.id, rec, ob.receipt_message_id(m.get("messageId")))
    was = rec.get("verified")
    rec = record(a.id, ok, fields, "check-delivery")
    if rec.get("verified") and was is False:
        row = None
        try:
            row = find_call(a.id, rec)
        except Exception:
            pass
        if row and row.get("status") == "open":
            ob.desk.tell(SENDER, None, "[outbox delivery %s] %s is verified now (%s): close %s as overtaken; an answer "
                         "to it changes nothing" % (a.id, a.id, line(a.id, rec), row["id"]),
                         "outbox-delivery-%s-%s" % (a.id, row["id"]))
    result = {"id": a.id, "verified": rec.get("verified"), "message_id": rec.get("message_id"),
              "server_time": rec.get("server_time"), "source": rec.get("source"), "reason": rec.get("reason"),
              "checkedAt": rec.get("checkedAt"), "thisCheck": {"verified": ok, **fields}}
    if a.json:
        print(json.dumps(result))
    else:
        print("%s %s %s" % ("OK" if rec.get("verified") else "WARN", a.id, line(a.id, rec)))
    return 0


# ---- the tick ---------------------------------------------------------------------------------------------------

def tick_job():
    """Ask about unverified sends nobody asked about yet, and apply answers given in DECIDE."""
    with ob.Locked(5):
        d = ob.load_ledger()
    for mid, m in d.items():
        rec = m.get("delivery")
        if not isinstance(rec, dict) or m.get("state") != "sent" or rec.get("answeredBy"):
            continue
        if rec.get("verified") is None:
            # the send stopped between recording the press and the verdict: nobody will finish that check
            started = ob.parse_iso(rec.get("since"))
            if started is None or ob.now() - started < SKEW + WAIT + SLACK + 300:
                continue
            rec = record(mid, False, {"reason": "interrupted"}, "tick")
        if rec.get("verified") is not False:
            continue
        row = find_call(mid, rec)
        if row is None:
            ask(mid, rec)
            continue
        if row.get("status") != "answered":
            continue
        check = mesh().check_answer(row)
        if not check.ok:
            if not check.wait:
                print("WARN %s: its answer doesn't count, %s; %s stays unverified" % (row["id"], check.why, mid))
            continue
        row = mesh().effective_answer_row(row)
        answer = answer_words(row)
        if not answer:
            print("WARN %s was answered with something else than landed or not landed; %s stays unverified"
                  % (row["id"], mid))
            continue
        try:
            _, msg = settle(mid, answer, "human")
            print("outbox: " + msg)
        except ob.Fail as e:
            print("WARN %s: %s" % (mid, e))


# ---- MCP: outbox_verify {id} ------------------------------------------------------------------------------------

def mcp_verify(args):
    """The fleet-mesh tool: `fleet outbox check-delivery ID --json` in a child, its JSON as the answer."""
    mid = str((args or {}).get("id") or "")
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._:@-]{0,127}", mid):
        raise ValueError("outbox_verify: id must be a draft id")
    script = os.path.join(os.path.dirname(os.path.abspath(__file__)), "fleet_outbox.py")
    p = subprocess.run([sys.executable, script, "check-delivery", mid, "--json"], stdout=subprocess.PIPE,
                       stderr=subprocess.PIPE, stdin=subprocess.DEVNULL, encoding="utf-8", timeout=WAIT + SLACK + 60)
    if p.returncode != 0:
        raise ValueError((p.stderr or p.stdout).strip()[-400:] or "check-delivery exited %d" % p.returncode)
    return p.stdout.strip().splitlines()[-1]


def add_parsers(sp):
    x = sp.add_parser("check-delivery", help="run the delivery check again for a sent draft (#778)")
    x.add_argument("id")
    x.add_argument("--json", action="store_true")
    x = sp.add_parser("delivery-answer", help="DECIDE or the human: an unverified send landed or not (#778)")
    x.add_argument("id")
    x.add_argument("answer", choices=("landed", "not-landed"))
    return {"check-delivery": cmd_check_delivery, "delivery-answer": cmd_delivery_answer}


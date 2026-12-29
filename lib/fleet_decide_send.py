"""`send NUMBER` in DECIDE (issue #503): the card, who may record a send, the status list and the desks' inbox lines.

fleet_outbox.py binds its names here, so this module never imports a second copy of it. The queue uses drafts_line()
and sent_route(), which read `fleet outbox status --json` in a child process: no fault in a draft can reach the calls.
Approval and sending stay in fleet_outbox.py. approvals.jsonl is the only authority; an inbox line only wakes a desk.
"""
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import shlex
import subprocess
import sys
import time
import unicodedata
import uuid
sys.path += {os.path.dirname(os.path.realpath(__file__))}.difference(sys.path)  # this file may be loaded on its own
import fleet_state_guard  # noqa: E402,F401  only the installed kit uses the real records

READY = ("verified", "staged")
COMBINE = "texts waiting to be combined"
OLD = "old approval, not used"


class Core:
    pass


ob = Core()


def bind(names):
    """Use the running fleet_outbox's own globals, whether it runs as a script or was imported."""
    ob.__dict__ = names


def later_piece(name):
    """A function of the living-drafts module when that is installed, else None."""
    return getattr(getattr(ob, "living", None), name, None)


# ---- send or copy, and what was shown -----------------------------------------------------------------------

def way(cfg, app, m):
    """("send" | "copy", why). The card, approve, send and status all ask here."""
    decided = later_piece("way")
    if decided:
        return decided(cfg, app, m)
    send = cfg["send"]
    if not send["enabled"]:
        return "copy", "sending is off on this machine"
    if not (send["snapshot"] and any("{approval_file}" in arg for arg in send["command"])):
        return "copy", "the send command doesn't take the approved snapshot"
    return "send", "OUTBOX sends it after you approve it"


def what(m):
    """Hash of what the human saw. It leaves out sendRevision, which a copy changes without changing the message."""
    seen = [m.get("app"), m.get("chat"), m.get("threadId"), m.get("sha"),
            [Path(path).name for path in m.get("attachments") or []]]
    if m.get("channelTarget"):  # issue #1047; only then, so what was copied before the upgrade still counts
        seen.append(m["channelTarget"])
    if m.get("email"):  # issue #1003: its addresses are in the threadId; the subject is only here
        seen.append(m.get("topic"))
    return hashlib.sha256(json.dumps(seen).encode()).hexdigest()


#: issue #950 (Q1331): a draft keeps its card number, and each new version of its card adds a letter (3, 3b, 3c, ... 3z,
#: 3z2), so the words typed for one card (send 3b) never approve another version's text.
LETTER = r"(?:[b-z](?:[1-9][0-9]*)?)?"
LABEL = r"[1-9][0-9]*" + LETTER


def next_letter(letter):
    """The letter of the version after one with this letter: '' -> 'b', 'b' -> 'c', 'z' -> 'z2', 'z2' -> 'z3'."""
    if not letter:
        return "b"
    if len(letter) == 1 and letter < "z":
        return chr(ord(letter) + 1)
    return "z%d" % (int(letter[1:] or 1) + 1)


def label(shown):
    """The card's label, its number and the version letter ('3', '3b'), or None when it has no number."""
    number = (shown or {}).get("number")
    if type(number) is not int or number < 1:
        return None
    letter = shown.get("letter")
    return "%d%s" % (number, letter if isinstance(letter, str) and re.fullmatch(LETTER, letter) else "")


def tag(entry):
    """The label of a status entry or an approval row: its own 'label', else its number alone."""
    found = entry.get("label")
    if isinstance(found, str) and re.fullmatch(LABEL, found):
        return found
    return label({"number": entry.get("number")})


def copied(m):
    """Whether what is in the draft now was put on the clipboard, and not only an older text."""
    return bool(m.get("copiedAt")) and m.get("copiedWhat") == what(m)


def copy_hint(m, number):
    if later_piece("cmd_copy"):
        return "run fleet outbox copy %s, paste it, then type sent %s" % (m["id"], number)
    return "copy the text by hand, then type sent %s" % number


def require_way(cfg, app, m, shown, verb):
    """Send or copy is part of what was shown: a change either way needs a new card."""
    current, why = way(cfg, app, m)
    if shown.get("way") != current:
        raise ob.Changed("%s: this draft now goes out by %s (%s); show a new card in DECIDE" % (verb, current, why))
    if current != "send":
        raise ob.Fail("%s: this draft isn't sent from here (%s); %s" % (verb, why, copy_hint(m, label(shown))))


def unread(cfg, app, shown):
    """Issue #1047: whether the card shown is a send card whose chat could not be read. approve refuses its send N, so
    nothing may offer it: the list, the status and the pane ask here too."""
    return (shown.get("way") == "send" and not ob.replies.usable(shown.get("replies"))
            and ob.replies.source(ob.living.for_app(cfg, app), app)[0] is not None)


def require_shown(mid, version):
    """Say early, and with the changed exit code, that the card the human answered is gone. approve checks it all
    again under the lock it records in."""
    with ob.Locked():
        d = ob.load_ledger()
        m = ob.get(d, mid)
        ob.hand.check_combination(d, m, "approve")
        gone = m["state"] in ob.OPEN and ((m.get("sendPreview") or {}).get("version") != version or m["state"] not in READY)
        held = ob.hand.own(d, m) if gone else None
        if held:  # a new card can't answer whether the text was posted
            raise ob.Fail("approve: " + ob.hand.told(held, d, ob.hand.journal_rows()))
    ob.snooze.refuse(m, "approve")
    if not (m.get("sendPreview") or {}).get("version"):
        raise ob.Changed("approve: no card was shown for this draft; show its card in DECIDE (fleet outbox preview %s "
                         "--card), then answer that card" % mid)
    if m["sendPreview"]["version"] != version or not version:
        raise ob.Changed("approve: that card was replaced; %s. Show the current card in DECIDE" % ob.numbers.say(mid, m, ob.numbers.approvals(os.path.dirname(ob.ODIR))))
    if m["state"] in ob.OPEN and m["state"] not in READY:
        raise ob.Changed("approve: the draft changed after it was shown and is %s; verify it, then show a new card in "
                         "DECIDE" % m["state"])


# ---- the card -----------------------------------------------------------------------------------------------

# Cyrillic, Greek and other letters that look like Latin ones.
LOOKALIKE = frozenset(
    "аеорсухіїјѕԁһӏԛԝ"
    "АВЕКМНОРСТУХІЈЅ"
    "ΑΒΕΖΗΙΚΜΝΟΡΤΥΧ"
    "αινορυıɡɑոսօ")
HIDDEN = ("Cc", "Cf", "Cs", "Cn", "Co", "Zl", "Zp")


def escaped(char):
    return ascii(char)[1:-1]


def plain(value, keep="", names=False):
    """(printable text, how many characters were escaped). names also escapes look-alike letters."""
    value = value if isinstance(value, str) else str(value)
    suspects = set()
    if names:
        odd = {c for c in value if c in LOOKALIKE or (c.isalnum() and unicodedata.normalize("NFKC", c) != c)}
        if any(c.isascii() and c.isalpha() for c in value) or all(c in odd for c in value if c.isalpha()):
            suspects = odd
    out = [escaped(c) if c in suspects or (unicodedata.category(c) in HIDDEN and c not in keep) else c for c in value]
    return "".join(out), sum(a != b for a, b in zip(out, value))


def card(result, m, how, why, unclear=None):
    """The whole draft as plain text, so nobody retypes it. The last line is what DECIDE keeps."""
    number = result.get("label") or label(result)
    lines = ["Draft %s: %s" % (number, "delivery unclear" if unclear else how)]

    def field(label, value):
        text, odd = plain(value, names=True)
        lines.append("%s: %s%s" % (label, text, "  (WARNING: %d hidden or look-alike character%s shown as \\ codes)"
                                   % (odd, "" if odd == 1 else "s") if odd else ""))
    field("App", result["app"])
    target, mail = result.get("channelTarget"), result.get("email")
    if mail:  # issue #1003: every address, and whether it is a reply, as bound to the approval
        field("From", mail["account"])
        field("To", ", ".join(mail["to"]))
        field("Cc", ", ".join(mail["cc"]) or "none")
        field("Reply", ob.living.gmail.reply_line(mail))
    else:
        field("To", result["destination"])
    if target:  # issue #1047: a new post and a reply never look alike
        field("Goes to", ob.channel.goes_to(target))
        field("Channel", target["channelId"])
    elif not mail:
        field("Thread", result["threadId"] or "none")
    if result.get("members"):  # issue #948: the exact members, as bound to the approval
        field("Members", ", ".join(result["members"]))
    if "subject" in result:  # issue #944: an email's subject, part of what send N approves
        field("Subject", result["subject"] or "none")
    chat_kind = later_piece("chat_kind")
    kind = chat_kind and chat_kind(result.get("chatId"))
    if kind:
        field("Goes to", kind)
    if how == "send" and result.get("chatRead") and not unclear:
        lines.append(ob.replies.card_line(result["chatRead"]))
    if not unclear:
        for id_, at in result.get("saidNotSent") or []:
            t = ob.parse_iso(at) if at else None
            lines.append("You said%s that %s was not sent. If it did arrive, this sends the same text a second time." % (
                time.strftime(" on %Y-%m-%d %H:%M", time.localtime(t)) if t is not None else "", plain(id_, names=True)[0]))
    if result.get("mentions"):
        field("Mentions", ", ".join(result["mentions"]))
    field("Attachments", ", ".join(result["attachments"]) or "none")
    lines.append("Masked pieces: %s" % result["maskedCount"])
    if result.get("maskNotice"):
        lines.append(result["maskNotice"])
    if m.get("copiedAt"):
        field("Copied", m["copiedAt"])
    if m.get("sentOutside"):
        field("An earlier text was already sent", ", ".join(sorted(m["sentOutside"])))
    if result.get("sameChat"):
        field("Other unsent drafts for this chat", ", ".join(result["sameChat"]))
    if result["text"] is None:
        lines.append("The text can't be read right now.")
    else:
        text, odd = plain(result["text"], keep="\n\t")
        count = len(text.splitlines())
        if odd:
            lines.append("WARNING: %d hidden character%s in the text shown as \\ codes" % (odd, "" if odd == 1 else "s"))
        tail = result["text"][len(result["text"].rstrip()):]
        if tail:  # the text below hides it, and a message must never end in a blank line (#870)
            lines.append("WARNING: the text ends in %d whitespace character%s (%s) that the text below doesn't show"
                         % (len(tail), "" if len(tail) == 1 else "s", "".join("\\x20" if c == " " else escaped(c) for c in tail)))
        lines += ["--- text, %d line%s ---" % (count, "" if count == 1 else "s"), text.rstrip("\n"),
                  "--- end of text ---"]
    held = result.get("held") or {}
    if held.get("open"):
        lines.append("OUTBOX started a hand press and hasn't said how it went. It runs fleet outbox hand-sent %s, or "
                     "hand-cancel %s if it didn't press. If you see the post, type sent %s."
                     % (result["id"], result["id"], number))
    elif held.get("differs"):
        lines.append("A hand press was read back with other words, so something was posted and this text can't go out. "
                     "Check the chat, then type sent %s, or change the text." % number)
    elif held and not unclear:
        lines.append("This text may already be posted (%s), so it can't go out now. Check the chat, then type sent %s or "
                     "not sent %s." % (ob.hand.WHY.get(held["reason"], ob.hand.WHY["unclear"]), number, number))
    elif unclear:
        lines.append("It may or may not have arrived, and it won't be tried again by itself. Check the chat, then type "
                     "sent %s or not sent %s." % (number, number))
    elif how == "send" and (result.get("chatRead") or {}).get("why") and not (
            result["chatRead"].get("base") or result["chatRead"].get("unchecked")):
        lines.append("It can't be sent yet; show this card again once the chat can be read.")
    elif how == "send":
        lines.append("To send exactly this, type send %s." % number)
        if copied(m):
            lines.append("If you already pasted and sent it, type sent %s instead." % number)
    else:
        lines.append("It isn't sent from here: %s. To deliver it, %s." % (plain(why)[0], copy_hint(m, number)))
        if target or ob.living.is_channel(result["app"], result["threadId"]):
            lines.append("If it is already posted, only type sent %s." % number)
    lines.append("Send card: %s %s %s" % (number, result["id"], result["version"]))
    return "\n".join(lines)


def unclear_card(a, cfg):
    """Print the card of a draft whose delivery is unclear. None when the draft isn't in that state."""
    with ob.Locked():
        ledger = ob.load_ledger()
        m = ob.get(ledger, a.id)
        if m["state"] != ob.UNCLEAR:
            return None
        if ob.snapshot_active(m):
            raise ob.Fail("preview: %s is being sent right now; wait for the result" % a.id)
        row = next((r for r in reversed(ob.read_send_approvals(a.id)) if r["id"] == a.id and r["used"]
                    and r.get("version") and r["approval"] == m.get("approval")), {})
        pressed = ob.hand.press_state(ledger, a.id)
    shown = m.get("sendPreview") or {}
    number, version = row.get("number") or shown.get("number"), row.get("version") or shown.get("version")
    if not (number and version):
        raise ob.Fail("preview: this unclear draft was never shown with a number; check the chat, then run fleet outbox "
                      "mark-sent %s or fleet outbox drop %s in your own shell" % (a.id, a.id))
    text, masked = None, "unknown"
    try:
        with ob.checked_payload(a.id, cfg, "show") as (_, _, (binding, body, _, _)):
            if binding["bodyHash"] == row.get("bodyHash", binding["bodyHash"]):
                text, masked = ob.mask_preview(body)
    except ob.Fail:
        pass  # the recipient and the number are enough to answer
    result = {"id": a.id, "number": number, "label": tag(row) if row.get("number") else label(shown), "version": version,
              "app": row.get("app") or m.get("app") or "unknown",
              "destination": row.get("destination") or m.get("chat") or "unknown",
              "threadId": row.get("threadId") or m.get("threadId"),
              "channelTarget": row.get("channelTarget") or m.get("channelTarget"), "chatId": row.get("chatId"), "mentions": row.get("mentions"),
              **({"email": row["email"], "subject": row.get("subject")} if row.get("email") else {}),
              "attachments": [x["name"] for x in row["attachments"]] if row.get("attachments") is not None
              else [Path(path).name for path in m.get("attachments") or []],
              "text": text, "maskedCount": masked, **({"held": pressed} if pressed else {})}
    if masked not in ("unknown", 0):
        result["maskNotice"] = ob.mask_notice(a.id, version, masked)[1]
    with ob.Locked():
        ledger = ob.load_ledger()
        current = ob.get(ledger, a.id)
        if current["state"] != ob.UNCLEAR or current.get("approval") != m.get("approval"):
            raise ob.Fail("preview: the draft changed while reading it; show it again")
        current["sendPreview"] = {**(current.get("sendPreview") or {}), "number": number, "version": version,
                                  "what": what(current), "card": "unclear"}
        ob.save_ledger(ledger)
    print(card(result, m, None, None, unclear=True))
    return 0


# ---- who may record a send ----------------------------------------------------------------------------------

def pane_words(a, verb):
    """The words the human must have typed in the info pane for this mark: sent N, confirm sent N or not sent N, with
    the card's own number."""
    with ob.Locked():
        m = ob.get(ob.load_ledger(), a.id)
    number = label(m.get("sendPreview") or {})
    if number is None:
        raise ob.Fail("%s: %s has no card number, so nothing was recorded" % (verb, a.id))
    if verb == "mark-unsent":
        return "not sent %s" % number
    return ("confirm sent %s" if a.confirmed else "sent %s") % number


def recorder(a, verb="mark-sent"):
    """Who records this mark-sent (or mark-unsent, #619): "decide", "info-pane" (#683: the human typed it in the info
    pane, checked like a send there) or "human". Everyone else is refused, OUTBOX included: the desk that sends must
    not also declare an unclear send delivered, or undo one."""
    if getattr(a, "from_info_pane", False):
        if verb == "mark-sent" and not a.version:
            raise ob.Fail("mark-sent: the info pane passes the --version of the card it showed")
        ob.pane_check(a, verb, pane_words(a, verb))
        return "info-pane"
    role = ob.caller_role()
    try:
        kind, why = ob.resolve_caller()
    except (OSError, subprocess.SubprocessError):
        raise ob.Fail("%s: could not resolve the caller" % verb)
    if kind not in ("decide", "human") or (role and (role != "decide" or kind != "decide")):
        raise ob.Fail("%s: only DECIDE, after the human typed %s NUMBER, or the human's own shell records %s (%s)" % (
            verb, "sent" if verb == "mark-sent" else "not sent", "a send" if verb == "mark-sent" else "that",
            why if kind not in ("decide", "human") else "FLEET_ROLE is " + role))
    if verb == "mark-sent" and kind == "decide" and not a.version:
        raise ob.Fail("mark-sent: DECIDE passes the --version of the card it showed")
    if getattr(a, "by", None):
        print("WARN --by is ignored; the caller is recorded as %s" % kind, file=sys.stderr)
    return kind


def as_shown(version):
    """The check mark-sent makes under the lock when a version was named."""
    def check(m):
        shown = m.get("sendPreview") or {}
        if version and (shown.get("version") != version or shown.get("what") != what(m)):
            raise ob.Changed("mark-sent: the draft changed after it was shown; show its current card in DECIDE")
    return check


# ---- inbox lines --------------------------------------------------------------------------------------------

def tell(sender, to, text, key, again=True):
    """One inbox line and a wake. It can fail without changing what was recorded."""
    try:
        import fleet_mesh as mesh
        return mesh.deliver(sender or mesh.desk_name(), to or mesh.desk_name(), text,
                            message_id=key, wake_duplicate=again)
    except (Exception, SystemExit) as error:
        return "not told: %s" % (plain(error)[0] or type(error).__name__)


def clock(at):
    return time.strftime("%H:%M", time.localtime(ob.parse_iso(at) + ob.AUTHORITY_TTL))


def tell_outbox(row):
    told = tell(None, "OUTBOX", "[outbox approved %s] Draft %s was approved in %s. Run fleet outbox status."
                % (row["approval"], row["id"], "the info pane" if row.get("frontend") else "DECIDE"),
                "outbox-approved-" + row["approval"])
    print("OUTBOX: %s. The approval is good until %s; fleet outbox status shows it." % (told, clock(row["at"])))


def tell_saved(mid, heard):
    """Issue #1104: one line and one wake for a draft `fleet outbox add` saved or changed. It names the draft and the lane
    that ran the add, never the text, person or chat, and OUTBOX gets none for its own. Call it without the ledger lock:
    a parked OUTBOX is reopened first. heard() runs once OUTBOX has the line, or needs none."""
    try:
        import fleet_mesh as mesh
        sender = mesh.sender_name()
    except (Exception, SystemExit):
        sender = "UNNAMED"
    if sender == "OUTBOX":
        return heard()
    text = ("[outbox saved] Draft %s was saved by %s. Take it from fleet outbox ll; this is not an approval."
            % (mid, plain(sender)[0] or "UNNAMED"))
    told = tell(sender, "OUTBOX", text, "outbox-saved-" + uuid.uuid4().hex, again=False)
    if not told.startswith("not told"):
        heard()  # before anything is printed: a closed pipe must not undo it
    again = "  fleet send OUTBOX %s" % shlex.quote(text)
    if told.startswith("not told"):
        print("WARN OUTBOX was %s. The draft is saved. Tell it with:\n%s" % (told, again))
    elif "FAILED" in told and mesh.RETRYING not in told and "woken when it is back" not in told:
        print("WARN OUTBOX was not woken: %s. The draft is saved and the line waits in its inbox. Wake it with:\n%s"
              % (told, again))
    elif told.startswith("queued"):
        print("OUTBOX: not running now; the line waits in its inbox")
    elif mesh.wake_landed(told):
        print("OUTBOX: told, so it needs no message from you")
    else:
        print("OUTBOX: the line is in its inbox, so it needs no message from you (%s)" % told)


def tell_decide(row, state, more="", again=True):
    told = tell("OUTBOX", None, "[outbox result %s] Draft %s (%s): %s%s"
                % (row["approval"], tag(row), row["id"], state, more and ". " + more),
                "outbox-result-%s-%s" % (row["approval"], state), again)
    if told.startswith("not told"):
        print("WARN DECIDE was %s" % told, file=sys.stderr)


# ---- status -------------------------------------------------------------------------------------------------

TOKEN = re.compile(r'"(?:[^"\\]|\\.)*"|[{}\[\],]', re.S)
NAMED = re.compile(r'\s*("(?:[^"\\]|\\.)*")\s*:(.*)', re.S)


def split_object(text):
    """({key: value text}, complete) of a JSON object, without parsing the values. One bad value can't hide the rest."""
    found, depth, start = {}, 0, None
    for token in TOKEN.finditer(text):
        char = token[0]
        if char in "{[":
            depth += 1
            if depth == 1:
                start = token.end()
        elif char in "}],":
            if depth == 1:
                part = NAMED.fullmatch(text, start, token.start())
                if part:
                    try:
                        found[json.loads(part[1])] = part[2]
                    except ValueError:
                        pass
                start = token.end()
            if char != ",":
                depth -= 1
                if depth == 0:
                    return found, not text[token.end():].strip()
    return found, False


def read_drafts():
    """({id: row or None when unreadable}, warnings), read without the outbox lock: writers replace the file whole."""
    try:
        text = Path(ob.LEDGER).read_text(encoding="utf-8", errors="replace")
    except FileNotFoundError:
        return {}, []
    except OSError:
        return {}, ["the draft list can't be read"]
    warnings = []
    try:
        drafts = json.loads(text)
        if not isinstance(drafts, dict):
            return {}, ["the draft list is damaged"]
    except (ValueError, RecursionError):
        parts, complete = split_object(text)
        drafts = {}
        for key, value in parts.items():
            try:
                drafts[key] = json.loads(value)
            except (ValueError, RecursionError):
                drafts[key] = None
        if not complete:
            warnings.append("the draft list is damaged; some drafts may be missing here")
    return {key: row if isinstance(row, dict) else None for key, row in drafts.items()}, warnings


def sending(m):
    """Like snapshot_active, with a shared lock, so looking never looks like sending to anyone else."""
    name = m.get("sendSnapshot") or ""
    if not ob.SNAPSHOT_NAME.fullmatch(name):
        return False
    try:
        opened = ob.open_lease(Path(ob.ODIR) / name)
    except OSError:
        return False
    with opened as lease:
        try:
            fcntl.flock(lease.fileno(), fcntl.LOCK_SH | fcntl.LOCK_NB)
        except BlockingIOError:
            return True
    return False


def describe(mid, m, approvals, blocked, cfg):
    """One draft's status entry, or None for one that needs no line."""
    if m["state"] not in ob.STATES + (ob.UNCLEAR,):
        raise ValueError("unknown state")
    if m["state"] == "dropped" or m.get("orphan"):
        return None
    shown = m.get("sendPreview") or {}
    entry = {"id": mid, "number": shown.get("number"), "label": label(shown), "version": shown.get("version"),
             "card": shown.get("card")}
    if copied(m):
        entry["copied"] = True
    if shown.get("cardCopied") is True:
        entry["cardCopied"] = True
    if m["state"] == "sent":
        # A send recorded on a person's word can be undone with not sent N (#619); say whose word it was.
        if ob.posted_copies(m):
            entry.update(copiesPosted=ob.posted_copies(m), where=ob.where(m))
        return {**entry, "state": "sent", "sentBy": m.get("sentBy")} if ob.fresh(m.get("sentAt")) else None
    if ob.sent_ask(m, ageless=True):
        entry["sentAsk"] = True
    rows = [r for r in approvals if r["id"] == mid]
    unsettled = later_piece("unsettled") or (lambda rs: [r for r in rs if r["used"] and r.get("version")])
    spent = unsettled(rows)
    if spent or m["state"] == ob.UNCLEAR:
        attempt = later_piece("attempt")
        if attempt:
            entry["attempt"] = attempt({**m, "id": mid}, rows)
        if spent:  # the number typed is the one of the try it answers
            row = next((r for r in rows if r["approval"] == entry.get("attempt") and r.get("version")), spent[-1])
            entry.update(number=row["number"], label=tag(row), version=row["version"])
        return {**entry, "state": "sending" if sending(m) else "unclear"}
    away = ob.snooze.until(m)
    if away:  # issue #1054: out of every list, only counted
        return {**entry, "state": "snoozed", "snoozedUntil": away, "snoozedText": ob.snooze.told(m)}
    if m.get("merge"):
        return {**entry, "state": COMBINE}
    if m["state"] not in READY:
        return {**entry, "state": "not verified"}
    if cfg:
        app = m.get("app") or ("teams" if m.get("source") == "adapter" and cfg["adapter"]["format"] == "whosaid" else None)
        how, why = way(cfg, app, m)
        if how == "copy":
            return {**entry, "state": "copy", **({"why": why} if app == "email" else {})}
    live = [r for r in rows if r.get("version") and not r["used"] and not r.get("voided")
            and r["version"] == shown.get("version") and r.get("revision") == m.get("sendRevision")
            and shown.get("way") == "send"]
    if live and not blocked & {None, mid}:
        if live[-1].get("retryOf"):
            entry["notSent"] = "nothing typed"  # the adapter refused before typing; this is its one retry (#630)
        if ob.fresh(live[-1].get("at")):
            return {**entry, "state": "approved", "until": clock(live[-1]["at"])}
        return {**entry, "state": "expired"}
    if not shown and any(not r.get("version") and not r["used"] for r in rows):
        return {**entry, "state": OLD}
    stopped = (later_piece("stopped") or (lambda *_: None))(m, rows)
    if stopped:
        entry["stopped"] = ob.replies.told(stopped.get("stop"))
    if cfg and unread(cfg, app, shown):
        entry["unread"] = True
    if "what" in shown and shown["what"] != what(m) or shown.get("way") == "send" and "stamp" in shown and (
            shown["stamp"] != ob.numbers.stamp(m)):
        entry["stale"] = True
    return {**entry, "state": "waiting"}


def status():
    return status_and_holds()[:2]


def status_and_holds():
    drafts, warnings = read_drafts()
    approvals, blocked, cfg = [], set(), None
    try:
        approvals, damaged = ob.approval_history()
        blocked = {owner for _, owner in damaged}
        if damaged:
            warnings.append("the approval list has damaged lines; run fleet outbox repair-approvals")
    except (ob.Fail, RecursionError):
        blocked = {None}
        warnings.append("the approval list can't be read")
    if drafts:
        try:
            cfg = ob.load_config()
        except (ob.Fail, RecursionError):
            warnings.append("outbox.json can't be read, so nothing can be sent")
    entries = []
    for mid in sorted(drafts):
        try:
            # a run that died after the journal said not sent: say what the next load makes of it (#890)
            ob.living.finish_not_sent({mid: drafts[mid]}, [r for r in approvals if r["id"] == mid])
            entry = describe(mid, drafts[mid], approvals, blocked, cfg)
        except Exception:  # whatever is wrong with this draft, the others still get their line
            entry = {"id": mid, "number": None, "state": "unreadable"}
        if entry:
            entries.append(entry)
    holds, stops = [], {}
    try:
        if None not in blocked:
            known = {k: {**m, "id": k} for k, m in drafts.items() if m}
            holds = ob.hand.listed(known, approvals)
            stops = ob.hand.blocked(known, approvals)
            odd = sorted(k for k, v in stops.items() if v.get("damaged"))
            if odd:
                warnings.append("%s can't go out: its row in ledger.json, or a row in holds.json, is damaged" % ", ".join(odd))
    except Exception as e:  # nothing goes out until it is right again; the list still comes out
        known = isinstance(e, ob.Fail)
        warnings.append(str(e) if known else "the holds on texts that may be posted can't be read")
        stops = {k: {"id": k, "asks": False, "damaged": NO_HOLDS if known else DAMAGED_ROW}
                 for k, m in drafts.items() if m and m.get("state") in ob.OPEN}
    put_holds(entries, holds)
    put_blocked(entries, stops)
    waits_on(entries, warnings)
    return entries, warnings, holds


def put_holds(entries, holds):
    """Mark each entry whose own text may already be posted."""
    kept = {h["id"]: h for h in holds if h["own"]}
    for entry in entries:
        if entry["id"] in kept:
            entry["held"] = kept[entry["id"]]["reason"]
            entry["heldDiffers"] = kept[entry["id"]]["differs"]
            entry["heldLabel"] = next(iter(kept[entry["id"]]["labels"]), None)  # a snooze takes the card, not this (#1054)


NO_HOLDS = "hold: holds.json can't be read; see fleet outbox status"
DAMAGED_ROW = "hold: a row in ledger.json or holds.json can't be read; see fleet outbox status"


def put_blocked(entries, blocked):
    """Mark each draft that another hold or a sent part keeps from going out. Its own key: what a typed `send N` does
    reads `held`. One whose card lacks what the human said since needs a new card, approved or not: no send takes that one."""
    for entry in entries:
        if entry["id"] in blocked and not entry.get("held") and entry.get("state") not in ("sending", "unclear", "sent"):
            if not blocked[entry["id"]].get("card"):
                entry["blocked"] = blocked[entry["id"]]
            elif entry.get("state") in (None, "approved", "expired", "waiting"):
                entry.update(state="waiting", stale=True, lacks=True)
                entry.pop("until", None)
                entry.pop("notSent", None)


def blocked_line(entry):
    """What the lists say about such a draft: what to do comes first, since a list may cut the end."""
    b = entry["blocked"]
    if b.get("damaged"):
        return b["damaged"]
    if b["sent"]:
        return "hold: drop it and add the unsent texts as new drafts: joined draft %s was already sent" % b["id"]
    answer = held_answer({"held": True, "heldLabel": b["label"], "heldDiffers": b["differs"]})
    return "hold: %s: %s" % (
        "%s in DECIDE first" % answer if answer else "waits on DECIDE's card number",
        "joined draft %s may already be posted" % b["id"] if b["part"] else "its text may already be posted" + (
            "" if b["id"] == entry["id"] else " by draft %s" % b["id"]))


def held_answer(entry):
    """What the human types for a held draft: `sent 3 or not sent 3`, or `sent 3` when only that is possible. None for a
    draft that isn't held or has no number to type."""
    n = entry.get("held") and (tag(entry) if type(entry.get("number")) is int else entry.get("heldLabel"))
    return ("sent %s" % n if entry.get("heldDiffers") else "sent %s or not sent %s" % (n, n)) if n else None


def held_line(entry):
    """What the draft list, the info pane and the Fleet UI say about a held draft: never `send N`."""
    answer = held_answer(entry)
    return "hold: may already be posted; %s" % ("%s in DECIDE" % answer if answer else "waits on DECIDE's card")


def held_send(number, state_dir):
    """Why a typed `send N` can't be used when N is the card of a held draft or of one whose send is unclear, else None."""
    for e in (ask_status(state_dir) or {}).get("drafts", []):
        if not isinstance(e, dict) or number not in (tag(e), e.get("heldLabel")):
            continue
        if e.get("state") == "unclear":
            return "Send %s can't be used: the last send of draft %s is unclear. Check the chat, then type sent %s or not sent %s." % (
                number, plain(e["id"])[0], number, number)
        if held_answer(e):
            return "Send %s can't be used: the text of draft %s may already be posted. Type %s." % (
                number, plain(e["id"])[0], held_answer(e))
    return None


def email_not_sent(draft_id, state_dir):
    """Issue #1003: why `send N` can't be used for the card of an email the kit doesn't send, else None. Any other draft,
    and one whose state can't be read, is left to approve, which checks the same and more."""
    try:
        with open(os.path.join(state_dir, "outbox", "ledger.json"), encoding="utf-8") as f:
            if json.load(f)[draft_id].get("app") != "email":
                return None
    except (OSError, ValueError, KeyError, TypeError, AttributeError, RecursionError):
        return None
    for e in (ask_status(state_dir) or {}).get("drafts", []):
        if isinstance(e, dict) and e.get("id") == draft_id and e.get("state") == "copy":
            return "draft %s is an email, and it isn't sent from here: %s. Run fleet outbox copy %s, paste it into your mail " \
                "app, then type sent %s." % (plain(draft_id)[0], e.get("why") or "email sending is off", plain(draft_id)[0], tag(e))
    return None


def uncarded(entry):
    """The hold that stops this draft has no number to type yet: DECIDE's preview of either draft gives it one."""
    b = entry.get("blocked") or {}
    return bool(b.get("asks") and not b["label"])


def waits_on(entries, warnings):
    """Issue #824: say what each waiting draft waits on. One without a card number waits for DECIDE's preview, which
    only the registered live DECIDE desk can make; when the desk session runs in a pane the roster does not register,
    say so and name the repair. The desk check runs once, only when such a draft exists, and fails quiet."""
    name = os.environ.get("FLEET_DECIDE") or "DECIDE"
    unnumbered = [e for e in entries if e.get("state") == "waiting" and type(e.get("number")) is not int
                  and not e.get("heldLabel") and (not e.get("blocked") or uncarded(e))]
    for e in entries:
        if e.get("blocked"):
            e["waitsOn"] = blocked_line(e)[len("hold: "):]
        elif e.get("held") and not held_answer(e) and e.get("state") in ("snoozed", "not verified"):  # no preview now
            e["waitsOn"] = "its text may already be posted; %s can number its card once it is %s" % (
                name, "back from the snooze" if e["state"] == "snoozed" else "verified")
        elif held_answer(e):
            e["waitsOn"] = "the human's %s in %s: its text may already be posted" % (held_answer(e), name)
        elif e.get("state") == "waiting" and type(e.get("number")) is int:
            e["waitsOn"] = ("a new card by %s: card %s is out of date" % (name, tag(e)) if e.get("stale") else
                            "a new card by %s: the chat couldn't be read for card %s" % (name, tag(e)) if e.get("unread") else
                            "the human's send %s in %s" % (tag(e), name))
    if not unnumbered:
        return
    why = "preview by %s, which numbers its card" % name
    try:
        import fleet_desk_adopt as adoption
        state, detail = adoption.decide_state()
    except Exception:  # never break the list on the desk check
        state, detail = "unknown", ""
    if state == "unregistered":
        why += "; the %s, so its preview is refused: %s" % (detail, adoption.way_in(name))
        warnings.append("%s: drafts can't get a card number until it is adopted; %s" % (detail, adoption.way_in(name)))
    elif state == "down":
        why += "; no live %s session runs (%s). %s" % (name, detail, adoption.way_in(name))
    for e in unnumbered:
        e["waitsOn"] = ("its text may already be posted; " if e.get("held") or e.get("blocked") else "") + why


def cmd_status(a):
    entries, warnings, holds = status_and_holds()
    if a.json:
        over = []
        try:
            rows, damaged = ob.approval_history()
            if not damaged:
                over = ob.hand.answered_labels(ob.load_ledger(), rows)
        except (ob.Fail, OSError):
            pass  # the warnings above say what can't be read
        print(json.dumps({"drafts": entries, "warnings": warnings, **({"holds": holds} if holds else {}),
                          **({"answered": over} if over else {})}, indent=1))
        return 0
    away = [e for e in entries if only_snoozed(e)]
    for entry in entries:
        if entry in away:
            continue
        state = entry.get("snoozedText", entry["state"]) + (", until " + entry["until"] if entry.get("until") else "")
        if entry.get("copiesPosted"):
            state += " %d times; delete the extra copies in the %s" % (entry["copiesPosted"], entry["where"])
        if entry.get("notSent"):
            state += "; not sent, nothing typed" + (": one retry left" if entry["state"] == "approved" else "")
        if entry.get("stopped"):
            state += "; not sent, %s; it needs a new card and a new send" % entry["stopped"]
        if entry.get("waitsOn"):
            state += ": " + entry["waitsOn"]
        number = entry["number"] if type(entry["number"]) is int else entry.get("heldLabel") or "-"
        print("%4s  %-30s %s" % (number, plain(entry["id"])[0], state))
    if away:
        print("%d snoozed: %s" % (len(away), "; ".join("%s %s" % (
            plain(e["id"])[0], e["snoozedText"][len("snoozed "):]) for e in away)))
    for warning in warnings:
        print("WARN " + warning)
    if not entries and not warnings:
        print("outbox: no drafts waiting")
    return 0


# ---- used by fleet decisions queue --------------------------------------------------------------------------

def ask_status(state_dir):
    """The status list from a child process, or None when it can't be had."""
    if not os.path.lexists(os.path.join(state_dir, "outbox", "ledger.json")):
        return {"drafts": [], "warnings": []}
    try:
        done = subprocess.run([sys.executable, str(Path(__file__).with_name("fleet_outbox.py")), "status", "--json"],
                              env={**os.environ, "FLEET_STATE": state_dir}, stdin=subprocess.DEVNULL,
                              stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=10)
        found = json.loads(done.stdout)
        return found if done.returncode == 0 and isinstance(found["drafts"], list) else None
    except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError):
        return None


#: issue #950: what a draft in `fleet outbox status` needs from the human, in the order the counts are shown. The queue's
#: Drafts line and the info pane's NEEDS YOU line both count by this one rule.
NEEDS = ("to send", "expired", "needs a card", "to copy", "unclear", "unreadable")


def need(entry):
    """Which of NEEDS one status entry counts in, or None when it needs nobody (approved, sending, sent, not
    verified)."""
    state = entry.get("state")
    if entry.get("held") and state != "sent":
        return "unclear"
    if entry.get("blocked"):  # its number sends nothing now; the question counts once, and a sent part is its owner's
        if entry["blocked"].get("damaged"):
            return "unreadable"
        if uncarded(entry) and state == "waiting":
            return "needs a card"
        return "unclear" if entry["blocked"]["asks"] else None
    if state == "waiting":
        return "to send" if type(entry.get("number")) is int and not (entry.get("unread") or entry.get("stale")) else "needs a card"
    if state in ("expired", OLD):
        return "expired"
    return {"copy": "to copy", "unclear": "unclear", "unreadable": "unreadable"}.get(state)


def only_snoozed(entry):
    """Issue #1054: a snoozed draft that asks nothing. One whose text is held keeps its line and counts as unclear."""
    return entry.get("state") == "snoozed" and need(entry) is None


def tally(entries):
    """[(count, what)] of NEEDS, in order, for the status entries given."""
    found = [need(e) for e in entries if isinstance(e, dict)]
    return [(found.count(what), what) for what in NEEDS]


def drafts_line(state_dir):
    """One line for under the calls when a draft needs the human or is snoozed, else ''."""
    found = ask_status(state_dir)
    if found is None:
        return "Drafts: the list can't be read. Run fleet outbox status."
    parts = ["%d %s" % pair for pair in tally(found["drafts"]) if pair[0]]
    away = sum(1 for e in found["drafts"] if isinstance(e, dict) and only_snoozed(e))
    if away:
        parts.append("%d snoozed" % away)
    if found["warnings"]:
        parts.append("a problem (run fleet outbox status)")
    return "Drafts: %s." % ", ".join(parts) if parts else ""


def snooze_typed(verb, ref, when=None):
    """Issue #1054: `snooze draft N [WHEN]` and `unsnooze draft N`, as the human typed them. Returns the kit's line; raises
    ValueError with its reason."""
    argv = [sys.executable, str(Path(__file__).with_name("fleet_outbox.py")), verb, "--typed", "--", ref] + (when or "").split()
    try:
        done = subprocess.run(argv, stdin=subprocess.DEVNULL, capture_output=True, encoding="utf-8", errors="replace",
                              timeout=100)
    except (OSError, subprocess.SubprocessError) as e:
        raise ValueError("The draft couldn't be changed (%s). Look at fleet outbox status." % type(e).__name__)
    if done.returncode:
        raise ValueError((done.stderr.strip().splitlines() or ["fleet outbox %s failed" % verb])[-1].removeprefix("FAIL "))
    return done.stdout.strip()


def sent_on_a_word(state_dir, ref):
    """Sent drafts recorded on a person's word whose card was `number`, read from the ledger itself: the status list
    drops a send after AUTHORITY_TTL, and an old wrong record must still be undone with `not sent N` (#619). Card numbers
    are never reused, so the number names one draft."""
    try:
        with open(os.path.join(state_dir, "outbox", "ledger.json"), encoding="utf-8") as f:
            rows = json.load(f)
        hits = [{"id": mid, "version": (m.get("sendPreview") or {}).get("version"),
                 "number": (m.get("sendPreview") or {}).get("number"), "label": ref, "state": "sent"}
                for mid, m in rows.items() if isinstance(m, dict) and m.get("state") == "sent"
                and m.get("sentBy") in ("decide", "human", "info-pane")
                and label(m.get("sendPreview") or {}) == ref]
    except (OSError, ValueError, AttributeError):
        return []
    return hits if len(hits) == 1 else []


def hold_route(words, found, number, arrived):
    """The route of `sent N` / `not sent N` for a card whose text is held (fleet_outbox_hand); the label to go on with when
    the draft's own card takes the answer; None when no hold was named by this number."""
    holds = [h for h in found.get("holds") or [] if number in h["labels"]]
    if not holds:
        # He answered this one, and that card may be gone. The other word is his last one; the same word changes nothing.
        over = [h for h in found.get("answered") or [] if h["label"] == number]
        h = max(over, key=lambda x: x["at"], default=None)
        # An open draft keeps the number, but a `not sent` that takes back a `sent` only this hold knows passes.
        now = [d["state"] for d in found["drafts"] if tag(d) == number]
        if not h or now and (arrived or h["answer"] != "sent" or h["recorded"]
                             or any(s in ("sending", "unclear", "approved") for s in now)):
            return None
        said = "%s %s" % ("sent" if arrived else "not sent", number)
        if arrived == (h["answer"] == "sent"):
            run = None
        elif h["recorded"]:
            run = ["fleet", "outbox", "mark-unsent", h["id"], "--reason", "%s, the human said in DECIDE" % said]
        else:
            run = ["fleet", "outbox", "hold-answer", h["id"], "sent" if arrived else "not-sent", "--hold", h["hold"]]
        return {"route": "sent", "text": words, "words": said, "number": h["number"], "label": number, "id": h["id"],
                "version": h["version"] or "", "run": run,
                "note": "" if run else "Nothing to record: draft %s is recorded as %s already." % (
                    number, "sent" if arrived else "not sent")}
    h = next((x for x in holds if x["own"] or x["asked"]), holds[0])
    d = next((x for x in found["drafts"] if x["id"] == h["id"]), None) if h["same"] else None
    said = "%s %s" % ("sent" if arrived else "not sent", number)

    def route(*run):
        return {"route": "sent", "text": words, "words": said, "number": h["number"], "label": number, "id": h["id"],
                "version": h["version"] or "", "run": ["fleet", "outbox", *run], "note": ""}
    if d and d["state"] == "sending":
        return None
    if d and d["state"] == "unclear":
        if not (h["asked"] or h["open"] or d.get("card") == "unclear"):
            return None  # nothing has asked about it yet: its card does
        return route("answer", h["id"], "sent" if arrived else "not-sent", "--attempt", h.get("attempt") or d["attempt"])
    if d and h["state"] in ("drafted", "stale", *READY) and type(d.get("number")) is int and d.get("version"):
        if arrived and d["state"] in ("approved", "expired", "waiting", "copy") or not arrived and (
                d.get("sentAsk") or not any(x["own"] or x["asked"] or x["reason"] == "copied" for x in holds)):
            return tag(d)
    return route("hold-answer", h["id"], "sent" if arrived else "not-sent", "--hold", h["hold"])


def sent_route(words, state_dir, call_showing):
    """The route for `sent 3`, `not sent 3`, `confirm sent 3`, or the bare words; None when they're ordinary input. It
    records nothing. Issue #619: `sent N` alone never records a send. Its `run` asks the kit, which records it on one
    post of the human's own in the chat or else asks `confirm sent N`; `not sent N` undoes a send recorded on a word."""
    typed = re.fullmatch(r"(confirm\s+)?(not\s+)?sent(?:\s+(%s))?" % LABEL, words.strip(), re.I)
    if not typed or typed[1] and typed[2]:
        return None
    # number is the card label typed (3, 3b): #950, the letter names the version the human copied
    confirm, arrived, number = bool(typed[1]), not typed[2], typed[3].lower() if typed[3] else None
    found = ask_status(state_dir)
    if found is None:
        if number is None and not confirm:
            return None
        raise ValueError("The draft list can't be read, so nothing was recorded. Run fleet outbox status.")
    if confirm:
        if number is None:
            raise ValueError("Confirm which draft? Type confirm sent NUMBER.")
        hit = [d for d in found["drafts"] if d.get("sentAsk") and tag(d) == number]
        if len(hit) != 1:
            raise ValueError("No sent %s question is open, so nothing was recorded. Type sent %s first." % (number, number))
        d = hit[0]
        return {"route": "sent", "text": words, "words": "confirm sent %s" % number, "number": d["number"],
                "label": number, "id": d["id"],
                "version": d["version"], "run": ["fleet", "outbox", "mark-sent", d["id"], "--version", d["version"],
                                                 "--confirmed"], "note": ""}
    if number is not None:
        # Numbers are never reused, so two drafts with one number mean a damaged list, whatever state the other is in.
        digits = int(re.match(r"[0-9]+", number)[0])
        same = [d["id"] for d in found["drafts"] if type(d.get("number")) is int and d["number"] == digits]
        if len(same) > 1:
            raise ValueError("The draft list is damaged: %s have the same card number %d, so nothing was recorded."
                             % (" and ".join(same), digits))
        kept = hold_route(words, found, number, arrived)
        if isinstance(kept, dict):
            return kept
        number = kept or number
    if number is not None and not arrived:
        # Undo a send recorded on a person's word, or withdraw an open question about it.
        recorded = [d for d in found["drafts"] if tag(d) == number
                    and (d["state"] == "sent" and d.get("sentBy") in ("decide", "human", "info-pane")
                         # an unclear delivery is answered on its own card, below
                         or d.get("sentAsk") and d["state"] not in ("sending", "unclear"))]
        if not recorded:
            recorded = sent_on_a_word(state_dir, number)
        if len(recorded) == 1:
            d = recorded[0]
            return {"route": "sent", "text": words, "words": "not sent %s" % number, "number": d["number"],
                    "label": number, "id": d["id"],
                    "version": d["version"], "run": ["fleet", "outbox", "mark-unsent", d["id"], "--reason",
                                                     "not sent %s, the human said in DECIDE" % number], "note": ""}
    # A draft that could be sent from here may have been copied and sent by hand all the same.
    asked = [d for d in found["drafts"] if d["state"] in ("copy", "unclear") and d.get("card") == d["state"]
             or d["state"] in ("copy", "waiting", "expired") and d.get("copied") and d.get("card")]
    numbered = [d for d in asked if type(d["number"]) is int]
    # Issue #607: an approved draft the human then sent by hand before OUTBOX did. Only by its number: the bare word
    # answers a card that asked, and nothing asked about this one. Recording it closes the draft, so OUTBOX's send of it
    # is refused; a send already under way shows as sending or unclear, never as approved.
    # Issue #619: a card whose send N was refused or never typed ("waiting") too; the kit asks before it records.
    hand = [d for d in found["drafts"] if d["state"] in ("approved", "expired", "waiting", "copy") and type(d.get("number")) is int
            and d.get("version") and d not in asked]
    if number is None:
        if not asked:
            return None
        # A draft with a damaged number still counts here, or the bare word could close the other one.
        damaged = [d["id"] for d in asked if d not in numbered]
        if damaged:
            raise ValueError("The card number of %s is damaged, so nothing was recorded.%s" % (
                ", ".join(damaged), numbered and " For another draft, type the number: %s." % ", ".join(
                    "%s %s (%s)" % ("sent" if arrived else "not sent", tag(d), d["id"]) for d in numbered) or ""))
        # The bare word answers a card that said copied or unclear. A copy made after the card needs the number.
        told = asked[0].get("card") == asked[0]["state"] or asked[0].get("cardCopied")
        if len(asked) > 1 or not told or call_showing():
            raise ValueError("Which draft? Type the number: %s." % ", ".join(
                "%s %s (%s)" % ("sent" if arrived else "not sent", tag(d), d["id"]) for d in asked))
    else:
        asked = [d for d in numbered + hand if tag(d) == number]
        if not asked:
            raise ValueError("No copied, unclear or approved draft is shown as %s, so nothing was recorded. Run fleet "
                             "outbox status, then show its card." % number)
    draft = asked[0]
    canonical = "%s %s" % ("sent" if arrived else "not sent", tag(draft))
    if draft["state"] == "unclear" and draft.get("attempt"):
        run = ["answer", draft["id"], "sent" if arrived else "not-sent", "--attempt", draft["attempt"]]
    elif arrived:
        run = ["mark-sent", draft["id"], "--version", draft["version"]]
    elif draft["state"] == "unclear":
        run = ["drop", draft["id"], "--reason", "not sent, the human checked"]
    else:
        run = None
    return {"route": "sent", "text": words, "words": canonical, "number": draft["number"], "label": tag(draft),
            "id": draft["id"], "version": draft["version"], "run": ["fleet", "outbox"] + run if run else None,
            "note": "" if run else "Nothing to record: draft %s stays open." % tag(draft)}

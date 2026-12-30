"""fleet outbox, a press by hand and the hold on its text: `hand-begin`, `hand-cancel` and holds.json.

  hand-begin ID --tab T   OUTBOX runs it right before it presses Send by hand. It makes the checks of a send, compares the
                          compose box in tab T with the card, spends the approval and marks the press open. Refused: nothing
                          is spent and nobody presses.
  hand-sent ID            reports the press (fleet_outbox.cmd_hand_sent) and closes it.
  hand-cancel ID          no press was made. Only a box that still holds the whole card text shows that; otherwise the
                          draft stays unclear and the human is asked.
  hold-answer             what DECIDE runs for `sent N` / `not sent N` when the draft itself can't take the answer any more
                          (it was dropped or edited, or its card is gone).

One hold per text and place, in holds.json: a text that may already be posted (its delivery is unclear, a press is open,
it was copied, or a press was reported that no approval covers) goes out from no other draft to the same place, until the
post is found or the human types `sent N` or `not sent N`. A row says what was pressed and where; whether it still holds
is derived from the row, the ledger and the approval journal (`status`), so a crash between two writes leaves nothing
half done. Texts are compared as the chat shows them: spaces, "@" and link markup don't count. Two places that can't be
compared count as the same place.

Every function here that takes the ledger is called under the outbox lock, except the cmd_ ones and `watch`."""
import hashlib
import json
import os
import re
import time
import uuid
import sys
sys.path += {os.path.dirname(os.path.realpath(__file__))}.difference(sys.path)  # this file may be loaded on its own
import fleet_state_guard  # noqa: E402,F401  only the installed kit uses the real records

ob = None
HELD, WATCH, ENDED, INACTIVE = "held", "watch", "ended", "inactive"
SENT, NOT_SENT = "sent", "not-sent"
KEEP = 30 * 86400        # an ended row of a sent draft: `not sent N` may still undo that send
NUDGE = 10 * 60          # a press open this long: DECIDE is told that hand-cancel is next
WATCH_TIMEOUT = 30       # one look at the chat before a card
_KEYS = {}               # bodyHash -> text keys, of the texts this process read


class Core:
    """fleet_outbox's globals as attributes. It runs as __main__, so importing it here would make a second copy."""


def bind(names):
    global ob
    ob = Core()
    ob.__dict__ = names


# ---- text and place -----------------------------------------------------------------------------------------

def plain_forms(text):
    """The text as the chat may show it, without what the comparison leaves out: spaces and "@"."""
    forms = ob.living.body_forms(text) | {text}
    bare = {re.sub(r"[\s@]+", "", ob.living.post_key(x)) for x in forms}
    return bare - {""}


def text_keys(text):
    return sorted(hashlib.sha256(x.encode("utf-8", "surrogatepass")).hexdigest() for x in plain_forms(text))


def read_keys(text, said=False):
    """Keys that compare a read-back with a text the way hand-sent does (readback_matches), without keeping the words."""
    jira = ob.living.jira
    tokens = [jira.text_tokens(x) for x in ([text] if said else jira.told_again(text))]
    return sorted({*text_keys(text), *(hashlib.sha256(repr(x).encode("utf-8", "surrogatepass")).hexdigest()
                                       for x in tokens if x)})


def remember(binding, text):
    """checked_payloads calls it with each text it read: the preview masks the text and the approval drops it."""
    if binding["bodyHash"] not in _KEYS:
        _KEYS[binding["bodyHash"]] = text_keys(text)


def place(src):
    """Where a draft goes. src is a binding, an approval row or a ledger row."""
    app = src.get("app") or ("teams" if src.get("threadId") and src.get("source") == "adapter" else None)
    name = src.get("destination") or src.get("chat")
    thread = src.get("threadId")
    if app == "jira":
        thread = ob.living.jira.issue_of({**src, "chat": name}) or thread
    return {"app": app, "thread": thread or src.get("chatId"), "channel": src.get("channelTarget"),
            "members": list(src.get("members") or []), "name": name}


def recipient(x):
    """Who a thread names. One person in Messages has a chat id per service besides the bare number or address, and the
    order and case of mail addresses mean nothing."""
    app, thread = x.get("app"), x["thread"]
    if app == "email":  # issue #1003: the order and case of its addresses mean nothing either
        return ob.living.gmail.place(thread) or thread
    if app == "messages":
        got = ob.living.messages.target(thread)
        return (got[0], got[1].casefold() if got[0] == "person" else got[1]) if got else thread
    return app == "outlook" and ob.living.outlook.recipients(thread) or thread


def same_place(a, b):
    """False only when the two are known to differ."""
    if a.get("app") and b.get("app") and a["app"] != b["app"]:
        return False
    if a.get("channel") and b.get("channel"):
        return ob.channel.key(a["channel"]) == ob.channel.key(b["channel"])
    if a.get("channel") or b.get("channel"):
        target, other = (a["channel"], b) if a.get("channel") else (b["channel"], a)
        if other.get("thread"):
            return other["thread"].split(";")[0] == target["channelId"]
        return True
    if a.get("thread") and b.get("thread"):
        if a.get("app") == b.get("app") == "email":  # issue #1003: another Cc doesn't make it another place
            shared = ob.living.gmail.share_somebody(a["thread"], b["thread"])
            if shared is not None:
                return shared
        return a["thread"] == b["thread"] or a.get("app") == b.get("app") and recipient(a) == recipient(b)
    if a.get("members") and b.get("members"):
        return ob.replies.member_set(a["members"]) == ob.replies.member_set(b["members"])
    if not any(x.get("thread") or x.get("members") for x in (a, b)) and a.get("name") and b.get("name"):
        return a["name"].strip().casefold() == b["name"].strip().casefold()
    return True


def same_target(a, b):
    """Settling a hold needs a known match. Incomparable destinations block sends but cannot answer one another."""
    for field in ("channel", "thread", "members"):
        if field == "thread" and a.get("app") == b.get("app") == "email" and a.get("thread") and b.get("thread"):
            return recipient(a) == recipient(b)  # and an answer about one email settles only that very one
        if a.get(field) or b.get(field):
            return bool(a.get(field) and b.get(field)) and same_place(a, b)
    return same_place(a, b)


def current(r, m):
    """The same draft ID can be reused for unchanged text in a different chat."""
    return m.get("sha") == r.get("sha") and any(same_target(x, place(m)) for x in r["places"])


def pressed(ap, m):
    """What the human approved on the card that was pressed. `hash` is the draft's own sha, also for a whosaid draft.
    None when the draft has another card by now: that card names the hold, so nobody knows which one was pressed."""
    card = card_of(m)
    if not ap or card and (ob.desk.label(card), card.get("version")) != (ob.desk.tag(ap), ap["version"]):
        return None
    return {"hash": ap.get("hash"), "place": place(ap), "attachments": ap.get("attachments") or [],
            "mentions": ap.get("mentions") or [], "subject": ap.get("subject")}


def as_pressed(r, m):
    """The draft is again exactly what was pressed for this hold: text, chat, files, mentions and subject."""
    was = r.get("pressed")
    if not isinstance(was, dict) or not m.get("sha") or m["sha"] != was.get("hash") or not same_target(
            was.get("place") or {}, place(m)):
        return False
    if r.get("read"):  # every read-back has to say this text; the text of a whosaid draft isn't here to compare
        text = local_text(m)
        if text is None or not all(set(x) & set(read_keys(text)) for x in r["read"]):
            return False
    if not ob.living.local(m):
        return True  # whosaid's hash covers its pages and mentions
    try:
        files = [{"name": os.path.basename(x), "hash": hashlib.sha256(ob.read_attachment(x)).hexdigest()}
                 for x in m.get("attachments") or []]
    except (ob.Fail, OSError):
        return False
    return (files == was.get("attachments") and list(m.get("mentions") or []) == was.get("mentions")
            and (m.get("app") != "outlook" and not m.get("email") or m.get("topic") == was.get("subject")))


def matches(row, digest, keys, where):
    return ((digest in row["hashes"] or bool(set(keys) & set(row["keys"])))
            and any(same_place(x, where) for x in row["places"]))


def has_text(row, parts, exact=False):
    """One of these joined texts is this row's text, whatever id it came in with. Unless exact, formatting and spaces don't
    count: "now here" is "nowhere" then too, which is fine for a sentence on a card but not for holding a join. A text
    that can't be read may be this one, so the card says it."""
    if any(p.get("sha") in row["hashes"] for p in parts):
        return True
    for p in () if exact else parts:
        try:
            if set(text_keys(ob.living.read_part(p))) & set(row["keys"]):
                return True
        except ob.Fail:
            return True
    return False


def covers(row, binding, keys=None):
    return matches(row, binding["bodyHash"], _KEYS.get(binding["bodyHash"], []) if keys is None else keys, place(binding))


# ---- the record ---------------------------------------------------------------------------------------------

def path():
    return os.path.join(ob.ODIR, "holds.json")


def place_ok(x):
    return (isinstance(x, dict) and all(isinstance(x.get(k), (str, type(None))) for k in ("app", "thread", "name"))
            and isinstance(x.get("members") or [], list) and all(isinstance(y, str) for y in x.get("members") or [])
            and (x.get("channel") is None or ob.channel.problem(x["channel"]) is None))


def row_ok(r):
    return (isinstance(r, dict) and isinstance(r.get("key"), str) and isinstance(r.get("id"), str)
            and isinstance(r.get("reason"), str)
            and all(isinstance(r.get(k), list) for k in ("hashes", "keys", "places"))
            and all(isinstance(x, (str, type(None))) for x in r["hashes"] + r["keys"])
            and bool(r["places"]) and all(place_ok(x) for x in r["places"]) and isinstance(r.get("card"), dict))


def load():
    try:
        with open(path(), encoding="utf-8") as f:
            rows = json.load(f)
    except FileNotFoundError:
        return []
    except (OSError, ValueError, RecursionError):
        rows = None
    if not isinstance(rows, list) or not all(row_ok(r) for r in rows):
        raise ob.Fail("cannot read %s, which says what may already be posted; nothing goes out until it is restored or, "
                      "once the chats were checked, moved away" % path())
    return rows


def save(rows, d, journal, keep=None):
    """Write the rows, without the ones nothing asks for any more."""
    kept = []
    for r in rows:
        how, m = status(r, d.get(r["id"]), journal), d.get(r["id"]) or {}
        confirmed = ob.parse_iso(r.get("answeredAt")) if r.get("answer") == SENT else None
        age = ob.now() - (confirmed or ob.parse_iso(r.get("since")) or 0)
        if r["key"] == keep:  # it names the post it was found in, which no other draft may claim
            kept.append({k: v for k, v in r.items() if k != "derived"})
            continue
        if how == INACTIVE and age > ob.AUTHORITY_TTL:
            continue
        if how == ENDED and not ((r.get("messageId") or r.get("answer") == SENT) and age < KEEP
                                 or m.get("state") == "sent" and (age < KEEP or m.get("sentBy") in ob.BY_WORD)):
            continue
        kept.append({k: v for k, v in r.items() if k != "derived"})
    data = json.dumps(kept, indent=1, sort_keys=True).encode("utf-8")
    ob.backup.before(path(), data)
    ob.living.write_private(path(), data)


def journal_rows():
    return ob.approval_history()[0]


def older_sent(r, m):
    """Is the ledger's `sent` an older word than this row's `not sent`? A run that died after it wrote the row leaves that,
    and so does a tick of v1.0.48, which put the answer he had taken back into the ledger again, with a new time."""
    at, sent = ob.parse_iso(r.get("answeredAt")), ob.parse_iso(m.get("sentAt"))
    if r.get("answer") != NOT_SENT or m.get("sentBy") not in ob.BY_WORD or at is None:
        return False
    again = m.get("unsent") and not m.get("sentProof") and r.get("attempt") and m.get("approval") == r["attempt"]
    return sent is None or at >= sent or bool(again)


def status(r, m, journal):
    """held: no other draft sends this text there. watch: the human said it wasn't sent; the chat is read once more before
    a card. ended. inactive: the hold was written, then the run died before the approval was spent."""
    m = m or {}
    if r.get("answer") == SENT:
        return ENDED
    # An adapter receipt settles its own send, not a separate press reported during it.
    if r.get("duringSend") and not r.get("answer") and m.get("sentBy") in ("outbox", "reconciled"):
        return HELD
    if sent_by_other(r, m) and r["attempt"] in [x["approval"] for x in ob.living.unsettled(journal, r["id"])]:
        return HELD if r.get("answer") != NOT_SENT else WATCH  # another try of it went out; nobody has settled this one
    if m.get("state") == "sent" and (current(r, m) or r.get("attempt") and m.get("approval") == r["attempt"]):
        return WATCH if older_sent(r, m) else ENDED
    if r.get("answer") == NOT_SENT:
        return WATCH
    if r.get("attempt"):
        tries = [x for x in journal if x.get("approval") == r["attempt"]]
        ends = [x for x in tries if x.get("outcome")]
        if ends:
            if ends[-1]["outcome"] == ob.living.EARLIER_TEXT:
                return ENDED
            return ENDED if ends[-1].get("outcomeBy") in ("adapter", ob.replies.STOPPED) else WATCH
        if not any(x.get("used") for x in tries) and not (m.get("state") == ob.UNCLEAR and current(r, m)):
            return INACTIVE
    return HELD


def differs(r, journal):
    """The press was read back with other words: those words are posted, so `not sent N` is no answer."""
    return bool(r.get("differs")) or bool(r.get("attempt")) and any(
        x.get("approval") == r["attempt"] and x.get("readback") == "differs" for x in journal)


def local_text(m):
    try:
        if ob.living.local(m):
            with open(ob.body_path(m["id"]), encoding="utf-8") as f:
                text = f.read()
            if hashlib.sha256(text.encode("utf-8")).hexdigest() == m.get("sha"):
                return text
    except (OSError, ValueError):
        pass
    return None


def body_keys(m):
    text = local_text(m)
    return text_keys(text) if text is not None else []


def kept_text(binding):
    return [binding["bodyHash"], *_KEYS.get(binding["bodyHash"], [])]


def shown_text(m):
    """(hash, text keys) that `refuse` will compare for this draft. The text of a whosaid draft isn't here: its card keeps them."""
    kept = (m.get("sendPreview") or {}).get("text")
    if kept and not ob.living.local(m) and m["sendPreview"].get("what") == ob.desk.what(m):
        return kept[0], kept[1:]
    return m.get("sha"), body_keys(m)


def card_of(m):
    shown = m.get("sendPreview") or {}
    if shown.get("what") and shown["what"] != ob.desk.what(m):
        return {}  # the previous card named a different text or destination
    return {k: shown.get(k) for k in ("number", "letter", "version", "at")} if ob.desk.label(shown) else {}


def word(d, m):
    """His `not sent` about what is in m now, for the ledger: the text, the place and the card. The record can fail or get
    lost, and m can be edited, joined or dropped, and the text stays held all the same (words)."""
    shown = m.get("sendPreview") or {}
    about = shown.get("about") if isinstance(shown.get("about"), dict) and card_of(m) else {}
    hashes, keys = {m.get("sha"), about.get("hash")}, {*(about.get("keys") or []), *body_keys(m)}
    try:
        for r in everything(d)[0]:
            if r["id"] == m["id"] and current(r, m):
                hashes.update(r["hashes"])
                keys.update(r["keys"])
    except (ob.Fail, OSError):
        pass
    return {"at": ob.iso(), "sha": m.get("sha"), "hashes": sorted(hashes - {None}), "keys": sorted(keys),
            "places": [place(m)], "card": card_of(m)}


def keep_word(m, said):
    """The last word for each text and place. A draft without a text has nothing to hold."""
    if not said["sha"]:
        return
    m["saidNotSent"] = [e for e in good_words(m) if (e["sha"], e["places"]) != (said["sha"], said["places"])] + [said]


def good_words(m):
    said = m.get("saidNotSent", [])
    if not isinstance(said, list) or not all(
            isinstance(e, dict) and isinstance(e.get("sha"), str) and (e.get("hashes") or e.get("keys"))
            and row_ok({**e, "key": "", "id": "", "reason": ""}) for e in said):
        raise ob.Fail("cannot read saidNotSent of %s in %s, which says what the human called not sent; nothing goes out "
                      "until it is repaired or, once the chats were checked, removed" % (m.get("id"), ob.LEDGER))
    return said


def words(m, rows):
    """Rows for each `not sent` in the ledger that the record doesn't have: that text is held until he says it again."""
    out, known = [], {r["key"] for r in rows}
    for e in good_words(m):
        row = {**{k: e[k] for k in ("sha", "hashes", "keys", "places", "card")}, "id": m["id"], "since": e.get("at"),
               "reason": "said", "attempt": None, "derived": True, "key": "draft-%s-said-%s" % (m["id"], hashlib.sha256(
                   ("%s %s %s" % (e["sha"], e.get("at"), json.dumps(e["places"], sort_keys=True))).encode()).hexdigest()[:12])}
        at = ob.parse_iso(e.get("at"))
        if at is not None and ob.now() - at > KEEP or row["key"] in known:
            continue
        if m.get("state") in ("sent", ob.UNCLEAR) and current(row, m):
            continue  # recorded as sent since, or held as unclear
        if any(r["id"] == m["id"] and r.get("sha") == e["sha"] and any(same_target(x, e["places"][0]) for x in r["places"])
               and at is not None and (ob.parse_iso(r.get("answeredAt")) or 0) >= at + (r.get("answer") == SENT)
               for r in rows if r.get("answer")):
            continue
        out.append(row)
    return out


def derived(d, rows, journal):
    """Rows for drafts the record doesn't know: unclear or copied before the record existed, or made unclear by a repair,
    and what he called not sent when the record couldn't be written or was lost since."""
    out = []
    for mid, raw in getattr(d, "damaged", {}).items():  # the draft is set aside, his word about it isn't
        if isinstance(raw, dict) and "saidNotSent" in raw:
            out += words({"id": mid, "saidNotSent": raw["saidNotSent"]}, rows)
    for m in d.values():
        if not m.get("orphan"):
            out += words(m, rows)
        if m.get("orphan") or not m.get("sha"):
            continue
        own = [r for r in rows if r["id"] == m["id"] and current(r, m)]
        if m.get("state") == ob.UNCLEAR:
            if any(status(r, m, journal) == HELD for r in own):
                continue
            attempt, left = m.get("approval"), [x["approval"] for x in ob.living.unsettled(journal, m["id"])]
            if attempt and left and attempt not in left:
                attempt = left[-1]  # the one it names is settled, another one isn't
            tried = [x for x in journal if x["approval"] == attempt]
            reason, since = "unclear", (tried[0].get("at") if tried else None)
        elif m.get("state") in ob.OPEN and not m.get("merge") and ob.desk.copied(m):
            if any(r["reason"] == "copied" and r.get("since") == m["copiedAt"] for r in own):
                continue
            reason, since, attempt = "copied", m["copiedAt"], None
        else:
            continue
        out.append({"key": "draft-%s-%s-%s" % (m["id"], reason, hashlib.sha256(
                        ("%s %s" % (m["sha"], since)).encode()).hexdigest()[:12]),
                    "id": m["id"], "sha": m["sha"], "hashes": [m["sha"]], "keys": body_keys(m), "places": [place(m)],
                    "card": card_of(m), "since": since or m.get("createdAt"), "reason": reason, "attempt": attempt, "derived": True})
    return out


def inherited(d, journal):
    """Remember older holds before an edit can overwrite even the text file. Reading a ledger never writes a hold."""
    candidates = {k: m for k, m in d.items() if m.get("state") == ob.UNCLEAR or m.get("copiedAt")
                  or m.get("saidNotSent")}
    return derived(candidates, load(), journal) if candidates else []


def preserve(d):
    """Persist inherited evidence before a drop, merge or edit makes it impossible to reconstruct."""
    lost = []
    for r in getattr(d, "inherited", ()):
        m = d.get(r["id"])
        if not m or m.get("state") == "dropped" or m.get("merge") or not current(r, m):
            lost.append(r)
    if lost:
        rows = load()
        known = {x["key"] for x in rows}
        save(rows + [r for r in lost if r["key"] not in known], d, journal_rows())


def everything(d, journal=None):
    """(rows, journal): the record and what the ledger alone says."""
    journal = journal_rows() if journal is None else journal
    rows = load()
    return rows + derived(d, rows, journal), journal


def sent_by_other(r, m):
    """The draft is sent by another try than the one this hold is about."""
    return bool(m and m.get("state") == "sent" and r.get("attempt") and m.get("approval") not in (None, r["attempt"]))


def labels(r, m):
    """The card labels that answer this hold; the first is the one to type. A draft shown again keeps the older ones. Once
    the draft is sent by another try, only the hold's own card answers it."""
    now = ob.desk.label(card_of(m)) if m and current(r, m) and not (sent_by_other(r, m) and ob.desk.label(r["card"])) else None
    return list(dict.fromkeys(x for x in (now, ob.desk.label(r["card"])) if x))


def put(d, m, reason, src, digest, attempt=None, since=None, hashes=(), keys=(), rows=None, **more):
    """Write one hold. src is where it goes (a binding, an approval row or the draft)."""
    journal = journal_rows()
    rows = load() if rows is None else rows
    old = [r for r in rows if r["id"] == m["id"] and (
        r.get("attempt") == attempt if attempt else
        r["reason"] == reason and current(r, m) and not r.get("attempt"))]
    starts = [r["since"] for r in old if r.get("since") and status(r, m, journal) in (HELD, WATCH)]
    row = {"key": uuid.uuid4().hex, "id": m["id"], "sha": m.get("sha"), "hashes": sorted({digest, *hashes} - {None}),
           "keys": sorted({*_KEYS.get(digest, ()), *keys}), "places": [place(src)], "card": card_of(m),
           "since": min([since or ob.iso(), *starts]), "reason": reason, "attempt": attempt, "open": None, "answer": None,
           "ignored": sorted({x for r in old for x in r.get("ignored") or []}), **more}
    if reason == "reported":
        for prior in old:
            if status(prior, m, journal) != HELD:
                continue
            for field in ("keys", "hashes"):
                row[field] = sorted(set(row[field]) | set(prior[field]))
            if differs(prior, journal):
                row["differs"] = True
            if prior.get("card"):
                row["card"] = prior["card"]
            row["pressed"] = prior.get("pressed")  # the card that names the hold; a later approval may not be pressed
            row["read"] = (prior.get("read") or []) + (row.get("read") or [])
            for target in prior["places"]:
                if target not in row["places"]:
                    row["places"].append(target)
    save([r for r in rows if r not in old] + [row], d, journal)
    return row


def name(r, d):
    """The label to type for a held row; a hold without a card gets a number of its own now."""
    found = labels(r, d.get(r["id"]))
    if not found:
        r["card"] = {**r["card"], "number": ob.save_preview_sequence(d, journal_rows(), allocate=True), "letter": ""}
        found = labels(r, d.get(r["id"]))
    return found[0]


WHY = {"unclear": "its send may have arrived", "send": "its send may have arrived",
       "pressed": "OUTBOX pressed Send by hand for it", "reported": "OUTBOX reported a press for it",
       "said": "what was last typed about it isn't in the record of holds",
       "copied": "it was copied and may have been pasted", "found": "the chat shows it"}


def told(r, d, journal):
    """What a refusal says about a held row: which draft, why, and how it ends."""
    label = name(r, d)
    why = WHY.get(r["reason"], WHY["unclear"])
    if r.get("found"):
        why = "the chat shows a post with this text (%s, %s)" % (r["found"].get("mid"), r["found"].get("at"))
    if r.get("open"):
        why += "; the press is still open, so OUTBOX runs hand-sent or hand-cancel %s first" % r["id"]
    if differs(r, journal):
        end = "type sent %s in DECIDE once you see it in the chat, or change this text" % label
    elif r["id"] in getattr(d, "damaged", {}):  # sent N needs the draft's row, not sent N doesn't
        end = "type not sent %s in DECIDE once you checked the chat; the draft's own ledger row is damaged" % label
    else:
        end = "type sent %s or not sent %s in DECIDE" % (label, label)
    return "this text is held for this place by draft %s %s: %s. To end the hold, %s" % (label, r["id"], why, end)


def own(d, m, binding=None, journal=None):
    """The held row that keeps this draft itself from going out, or None: a press was reported or found for its text. What
    the human copied never blocks the draft it was copied from."""
    rows, journal = everything(d, journal)
    for r in rows:
        if r["id"] != m["id"] or status(r, m, journal) != HELD or r["reason"] == "copied" and current(r, m) and ob.desk.copied(m):
            continue
        if covers(r, binding) if binding else current(r, m):
            return r
    return None


def already_sent(verb, mid):
    raise ob.Fail("%s: this combination includes draft %s, already sent. Editing the words does not remove the join. "
                  "Please drop the combination and add every text that hasn't gone out yet as its own draft, "
                  "a rewritten text of %s included" % (verb, mid, mid))


def check_combination(d, m, verb):
    """Give the way out before a stale state or a missing card masks it. Unanswered holds still allow verify."""
    if m.get("mergedFrom") and m["state"] in ob.OPEN:
        refuse(d, m, m, verb, posted_only=True)


def refuse(d, m, binding, verb, *, continuing=None, posted_only=False):
    """A combination keeps its draft IDs even after a rewrite. Never infer membership from snippets of prose."""
    rows, journal = everything(d)
    parts = m.get("mergedFrom", [])
    joined = {p["id"] for p in parts}
    for part in parts:
        if part.get("posted"):
            already_sent(verb, part["id"])
    for r in rows:
        source = d.get(r["id"]) or {}
        how = status(r, source, journal)
        here = bool(parts) and any(same_place(x, place(binding)) for x in r["places"])
        included = here and (r["id"] in joined or not posted_only and how == HELD
                             and has_text(r, parts, exact=r["reason"] != "said"))
        if included and how == ENDED and (r.get("answer") == SENT or source.get("state") == "sent"
                                          and source.get("sentBy") in ob.BY_WORD and current(r, source)):
            already_sent(verb, r["id"])
        if posted_only or how != HELD:
            continue
        if r["id"] == m["id"]:
            if continuing and r.get("attempt") == continuing and r["reason"] == "send":
                continue
            if current(r, m) and (verb == "preview" or r["reason"] == "copied" and ob.desk.copied(m)):
                continue
        if not included and not covers(r, binding):
            continue
        why = told(r, d, journal)
        if included:
            why += ". To send the other text separately, drop the combination and add it as its own draft"
        r["asked"] = True
        save([x for x in rows if not x.get("derived") or x is r], d, journal)
        raise ob.Fail("%s: %s" % (verb, why))


def open_row(d, mid, journal=None):
    """The held row of a press that hand-begin started and nothing closed."""
    journal = journal_rows() if journal is None else journal
    m = d.get(mid) or {}
    return next((r for r in load() if r["id"] == mid and r.get("open") and m.get("state") == ob.UNCLEAR
                 and status(r, m, journal) == HELD), None)


def open_presses(d):
    """The drafts whose hand press began and was never closed (issue #1053: fleet pause names them)."""
    journal = journal_rows()
    return [mid for mid in sorted({r["id"] for r in load() if r.get("open")}) if open_row(d, mid, journal)]


def press_state(d, mid):
    """What an unclear card says about a hand press (fleet_decide_send.card), or None."""
    rows, journal = everything(d)
    m = d.get(mid) or {}
    for r in rows:
        if r["id"] == mid and current(r, m) and status(r, m, journal) == HELD and (
                r.get("open") or differs(r, journal)):
            return {"reason": r["reason"], "open": bool(r.get("open")), "differs": differs(r, journal)}
    return None


def asked_about(mid):
    """"open" while a hand press is open, "differs" when one was read back with other words, else None. For the tick."""
    with ob.Locked():
        got = press_state(ob.load_ledger(), mid) or {}
    return "open" if got.get("open") else "differs" if got.get("differs") else None


def not_open(d, mid, verb):
    if open_row(d, mid):
        raise ob.Fail("%s: OUTBOX has a hand press open for %s; it runs hand-sent %s, or hand-cancel %s if it didn't press. "
                      "Nothing changed" % (verb, mid, mid, mid))


def keep_readback(d, key, said):
    """A post with different words holds both texts, even if the reporter dies before closing the press."""
    rows = load()
    r = next(r for r in rows if r["key"] == key)
    r.update(keys=sorted(set(r["keys"]) | set(text_keys(said))), differs=True)
    save(rows, d, journal_rows())


def close(d, mid, key):
    journal, rows = journal_rows(), load()
    for r in rows:
        if r["key"] == key:
            r["open"] = None
    save(rows, d, journal)


# ---- a press reported without hand-begin ----------------------------------------------------------------------

def concurrent_notice(d, m):
    """Under the result lock, check for a press on this attempt before offering any next step."""
    for row in load():
        if row["id"] == m["id"] and row.get("duringSend") and row["duringSend"] == m.get("approval") and not row.get("answer"):
            return told(row, d, journal_rows())
    return ""


def report(d, m, said, verified_text=None, during=None):
    """hand-sent was refused but the press was made: hold the text. The label to answer, and whether `not sent` answers."""
    journal = journal_rows()
    ap = next((r for r in reversed(journal) if r["id"] == m["id"] and r.get("version")), None)
    text = verified_text if verified_text is not None else local_text(m)
    other = {}
    if during:
        other.update(duringSend=during, asked=True)
    if during and not ob.living.mcp_pending(m):
        # The leased snapshot holds the approved body even for a draft kept by the adapter.
        try:
            body = ob.read_attachment(ob.Path(ob.ODIR) / m["sendSnapshot"] / "body")
            if ap and hashlib.sha256(body).hexdigest() == ap.get("bodyHash"):
                text = body.decode("utf-8")
        except (ob.Fail, OSError, UnicodeError):
            pass  # the sender may have exited; still record the press
    keys = set(text_keys(text)) if text is not None else set()
    if (said or "").strip():
        keys.update(text_keys(said))
        other["read"] = [read_keys(said, said=True)]
        # Use the same comparison as an approved hand-sent, including rendered links.
        if (during and text is None) or (text is not None and not ob.readback_matches(said, text)[0]):
            other["differs"] = True
    row = put(d, m, "reported", ap or m, m.get("sha"), since=(ap or {}).get("at") or (m.get("sendPreview") or {}).get("at")
              or m.get("createdAt"), hashes=[(ap or {}).get("bodyHash")], keys=keys, pressed=pressed(ap, m), **other)
    if ap and not row["card"]:  # a takeover or a refresh took the card away: the number the human saw still names it
        row["card"] = {"number": ap["number"], "letter": ob.desk.tag(ap)[len(str(ap["number"])):],
                       "version": ap["version"], "at": ap.get("at")}
    if ap and place(ap) != place(m):
        row["places"].append(place(m))
    rows = [row if r["key"] == row["key"] else r for r in load()]
    if not labels(row, m):
        name(row, d)
    save(rows, d, journal)
    return labels(row, m)[0], not differs(row, journal)


# ---- hand-begin, hand-cancel ----------------------------------------------------------------------------------

def cmd_hand_begin(a):
    ob.require_sender("hand-begin")
    cfg = ob.load_config()
    if not cfg["send"]["enabled"]:
        raise ob.Fail("hand-begin: send is off (send.enabled in %s), so nothing may be pressed" % cfg["path"])
    with ob.Locked():
        row = ob.get(ob.load_ledger(), a.id)
        if cfg["sendBuiltin"]:
            cfg = ob.living.for_app(cfg, row.get("app"))
    done = "; nothing was spent, so don't press"
    try:
        ob.not_while_paused("hand-begin")  # issue #1053; hand-sent and hand-cancel of an open press go on
        ap = ob.send_readback_approval(a, cfg)
        if row.get("stagedSurface") == "app" and row.get("stagedTab") == a.tab:
            tab = ob.tabs.valid(a.tab)
        else:
            tab = ob.tabs.need_agent(a.id, a.tab, "press Send in")
        ob.readback(a.id, cfg, tab, ap, sent=True)
        stop, read_at = ob.reply_stop(ap, cfg, a.id), time.time()
        if stop:
            raise ob.Fail("hand-begin: %s, so the card is out of date; show a new card in DECIDE" % ob.replies.told(stop))
        with ob.checked_payload(a.id, cfg, "hand-begin") as (d, m, (binding, _text, _files, fingerprint)):
            ob.clean_snapshots()
            shown, ap = ob.sendable(a, m, binding, fingerprint, cfg, ap["approval"], read_at, "hand-begin")
            ob.row_as_approved(d, m, ap, cfg)
            refuse(d, m, binding, "hand-begin")
            told_on_card(d, m, binding, "hand-begin")
            # The hold first, then the spend, then the ledger: a run that dies in between leaves the text held or nothing
            # spent, never a spent approval nobody knows about.
            put(d, m, "pressed", binding, binding["bodyHash"], attempt=ap["approval"], since=ap["at"],
                open={"tab": tab, "at": ob.iso()})
            ob.record_approval({**ap, "used": True, "handBegin": ob.iso()})
            ob.set_state(m, ob.UNCLEAR)
            m["approval"] = ap["approval"]
            ob.save_ledger(d)
            ob.log("hand-begin", m, approval=ap["approval"], words=ap["words"], stagedTab=tab)
    except ob.Fail as e:
        e.args = ("%s%s" % (e, done),)
        raise
    print("OK hand-begin %s on approval %s: the box in tab %s holds the approved text and the approval is spent. Press Send "
          "once, then run fleet outbox hand-sent %s. If you don't press, run fleet outbox hand-cancel %s"
          % (a.id, ap["approval"], tab, a.id, a.id))
    return 0


def begun(d, mid):
    """(the open row, the approval it spent) for hand-sent on an open press."""
    journal = journal_rows()
    r = open_row(d, mid, journal)
    ap = r and next((x for x in reversed(journal) if x["approval"] == r["attempt"]), None)
    if not ap:
        raise ob.Fail("hand-sent: the hand press of %s was closed meanwhile" % mid)
    return r, ap


def cmd_hand_cancel(a):
    ob.require_sender("hand-cancel")
    cfg = ob.load_config()
    with ob.Locked():
        d = ob.load_ledger()
        m = ob.get(d, a.id)
        r = open_row(d, a.id)
        if not r:
            raise ob.Fail("hand-cancel: %s has no open hand press (it is %s); nothing changed" % (a.id, m["state"]))
        ap = begun(d, a.id)[1]
        if cfg["sendBuiltin"]:
            cfg = ob.living.for_app(cfg, m.get("app"))
    tab = r["open"]["tab"]
    if a.tab and a.tab != tab:
        raise ob.Fail("hand-cancel: the press of %s was opened in tab %s, not %s; nothing changed" % (a.id, tab, a.tab))
    try:
        ob.readback(a.id, cfg, tab, sent=True, verb="show")
        why = None
    except ob.Fail as e:
        why = str(e)
    with ob.Locked():
        d = ob.load_ledger()
        m = ob.get(d, a.id)
        now = open_row(d, a.id)
        if not now or now["key"] != r["key"]:
            raise ob.Fail("hand-cancel: the hand press of %s was closed meanwhile; nothing changed" % a.id)
        if why is None:
            ob.living.not_sent(d, m, "hand-cancel", this=ap["approval"])
            ob.save_ledger(d)
        close(d, a.id, r["key"])
        after = ob.living.OTHER_TRY if m["state"] == ob.UNCLEAR else "it needs a new card and a new send"
        if why is not None:
            ob.log("hand-cancel-unclear", m, approval=ap["approval"], reason="the box no longer holds the whole text")
    label = ob.desk.tag(ap)
    if why is None:
        ob.desk.tell_decide(ap, "not sent", "OUTBOX didn't press; the compose box still holds the whole text. %s"
                            % (after[0].upper() + after[1:]))
        print("OK %s: not pressed, the box still holds the whole text. The approval is spent: %s" % (a.id, after))
        return 0
    ob.desk.tell_decide(ap, "unclear", "OUTBOX took its hand press back, but the compose box can't show that nothing was sent. "
                        "The human checks the chat and types sent %s or not sent %s" % (label, label))
    print("UNCLEAR %s: the box can't show that nothing was pressed (%s). It stays held until the human types sent %s or not "
          "sent %s in DECIDE" % (a.id, why.split(";")[0], label, label))
    return 3


# ---- answers --------------------------------------------------------------------------------------------------

def answer_check(d, m, verb="answer"):
    """living.settle calls it before a person's `not sent` is recorded."""
    not_open(d, m["id"], verb)
    rows, journal = everything(d)
    for r in rows:
        if r["id"] == m["id"] and status(r, m, journal) == HELD and current(r, m) and differs(r, journal):
            label = labels(r, m)[0] if labels(r, m) else "N"
            e = ob.Fail("%s: OUTBOX read the press of %s back with other words, so something was posted; type sent %s, or "
                        "drop the draft and write a new text. Nothing changed" % (verb, m["id"], label))
            e.final = True  # the tick doesn't try this answer again
            raise e


def answered(d, m, by, again=True, this=None):
    """A person typed `not sent N` for what is in m now: its rows take the answer. True when a row changed. again False:
    he only took back a question, so a row he already called not sent keeps that word. this: the try he answered about, by
    default the one the draft names; a row about another open one keeps its hold."""
    rows, journal = everything(d)
    hit, apart = False, []
    if m["state"] == ob.UNCLEAR:
        tries = ob.read_send_approvals(m["id"])
        apart = [x["approval"] for x in ob.living.other_tries(m, this or ob.living.attempt(m, tries))]
    for r in rows:
        if r["id"] != m["id"] or not current(r, m) or not (
                status(r, m if m["state"] == ob.UNCLEAR else {}, journal) in (HELD, WATCH) or r.get("answer") == SENT):
            continue
        if r.get("attempt") in apart:
            continue
        if r.get("open") or differs(r, journal) or not again and status(r, m, journal) == WATCH:
            continue
        mark(r, NOT_SENT, by)
        r.pop("derived", None)
        hit = True
    if hit:
        save([r for r in rows if not r.get("derived")], d, journal)
    return hit


def mark(r, answer, by):
    r.update(answer=answer, answeredBy=by, answeredAt=ob.iso(), open=None)
    if answer == NOT_SENT and r.get("found"):
        r["ignored"] = sorted({*(r.get("ignored") or []), r["found"]["mid"]})
        r["found"] = None


def joined_host(d, m, r):
    """Find the draft holding this earlier text at this destination, in either join order."""
    host = ob.living.host_of(d, m)
    if not host or not any(same_target(target, place(host)) for target in r["places"]):
        return None
    if host is m and current(r, m):
        return host if host.get("merge") else None  # a finished combination may itself be the held text
    parts = (host.get("merge") or {}).get("parts", []) + host.get("mergedFrom", [])
    if host["state"] in ob.OPEN or host["state"] == ob.UNCLEAR and host.get("sendSnapshot"):
        return host if any(p["id"] == r["id"] for p in parts) else None
    return None


def unposted(d, m, r, rows):
    """He takes back `sent` about a text that waits in a joined draft: the join can be shown again."""
    host = joined_host(d, m, r) or (m if m and m["state"] in ob.OPEN and current(r, m) else None)
    if not host or any(x["id"] == r["id"] and x.get("answer") == SENT
                       and any(same_place(y, place(host)) for y in x["places"]) for x in rows):
        return
    hit = [p for p in (host.get("merge") or {}).get("parts", []) + host.get("mergedFrom", [])
           if p["id"] == r["id"] and p.pop("posted", None)]
    notes = host.get("sentOutside") or {}
    if hit and notes.get(r["id"]) == "unknown":  # an id the chat showed stays
        del notes[r["id"]]
        if not notes:
            del host["sentOutside"]


def called_sent(r):
    return r.get("answer") == SENT and r.get("answeredBy") in ob.BY_WORD


def cmd_hold_answer(a):
    by = ob.desk.recorder(a, "hold-answer")
    with ob.Locked():
        d = ob.load_ledger()
        rows, journal = everything(d)
        m = d.get(a.id)
        r = next((x for x in rows if x["key"] == a.hold and x["id"] == a.id), None)

        def takes(x):  # his last word counts, so `sent N` also answers a hold he ended, and `not sent N` one he called sent
            return status(x, m, journal) in ((HELD, WATCH) if a.answer == SENT else (HELD,)) or (
                a.answer == NOT_SENT and called_sent(x)
                and (sent_by_other(x, m) or not ((m or {}).get("state") == "sent" and current(x, m))))
        if not r or not takes(r):
            raise ob.Fail("hold-answer: that hold of %s is over; nothing changed" % a.id)
        same = bool(m) and current(r, m)
        if same and m["state"] == ob.UNCLEAR:
            raise ob.Fail("hold-answer: %s is unclear; its own card takes the answer (fleet outbox answer)" % a.id)
        label = name(r, d)
        if a.answer == NOT_SENT and differs(r, journal):
            raise ob.Fail("hold-answer: OUTBOX read the press of %s back with other words, so something was posted; type sent "
                          "%s, or change the text. Nothing changed" % (a.id, label))
        was = r.get("pressed")
        if (a.answer == SENT and same and m["state"] in ob.OPEN and isinstance(was, dict) and was.get("hash") != m["sha"]
                and not card_of(m)):
            # The number names the approved text. The draft was edited before the report and has no card of its own.
            raise ob.Changed("hold-answer: the draft changed after it was shown; show its current card in DECIDE")
        undone, held = False, status(r, m, journal) == HELD
        apart = {x["approval"] for x in ob.living.unsettled(journal, a.id)} - {r["attempt"]} if (
            a.answer == NOT_SENT and r.get("attempt")) else ()  # `not sent N` is about one try; another open one keeps its hold
        for x in rows:  # one answer for everything else this draft's text is held for
            if (x["id"] == a.id and x.get("sha") == r.get("sha") and same_target(x["places"][0], r["places"][0])
                    and x.get("attempt") not in apart and takes(x) and not (a.answer == NOT_SENT and differs(x, journal))):
                if m and called_sent(x):  # ended until now: the ledger holds the text if the record can't be written
                    undone = True
                    keep_word(m, {"at": ob.iso(), **{k: x[k] for k in ("sha", "hashes", "keys", "places", "card")}})
                mark(x, a.answer, by)
                x.pop("derived", None)
        # A press reported after an edit: the hold has the edited draft's sha. The draft may be what was pressed again.
        back = a.answer == SENT and bool(m) and not same and as_pressed(r, m)
        if back:
            r["sha"] = m["sha"]  # so `not sent N` finds this hold for the draft it closed
        changed = (same or back) and m["state"] in ob.OPEN
        host = joined_host(d, m, r) if a.answer == SENT else None
        if a.answer == SENT and m and (host or not changed):
            # The draft itself won't say sent, so until the record does, the ledger holds the text for every draft.
            before = m.get("saidNotSent")
            keep_word(m, {"at": ob.iso(ob.now() + 1), **{k: r[k] for k in ("sha", "hashes", "keys", "places", "card")}})
            try:
                ob.save_ledger(d)
                held = held or bool(r["sha"])
            except (ob.Fail, OSError):
                pass  # the record may still take it
            m["saidNotSent"] = before
            if before is None:
                del m["saidNotSent"]
        if host:
            host.setdefault("sentOutside", {}).setdefault(a.id, "unknown")
            for part in (host.get("merge") or {}).get("parts", []) + host.get("mergedFrom", []):
                if part["id"] == a.id:
                    part["posted"] = True
            if host["state"] in ob.OPEN:
                if host.get("merge"):
                    host["merge"]["token"] = uuid.uuid4().hex[:12]
                fresh_start(host)
                host.pop("approval", None)
                ob.set_state(host, "drafted" if host.get("merge") else "stale")
            ob.log("sent-earlier-text", m, into=host["id"], settledBy=by)
        elif changed and a.answer == SENT:
            m["sentPrior"] = m["state"]
            if not card_of(m) and ob.desk.label(r["card"]):  # so `not sent N` still finds the draft by that number
                m["sendPreview"] = {**r["card"], "version": r["card"].get("version") or uuid.uuid4().hex,
                                    "what": ob.desk.what(m)}
            ob.set_state(m, "sent")
            m.update(sentAt=ob.iso(), sentBy=by, sentProof="confirmed")
            m.pop("sentAsk", None)
        elif changed and r["reason"] == "copied":
            # The copy card can still answer sent N. The old send approval cannot be reused.
            ob.living.new_revision(m)
        elif changed:
            fresh_start(m)
        if undone:
            unposted(d, m, r, rows)
        lost = None
        if (changed or undone) and not host:
            try:
                ob.save_ledger(d)
            except (ob.Fail, OSError) as e:
                if a.answer == SENT:
                    raise ob.Fail("hold-answer: nothing was recorded about %s: %s. Once that is fixed, type sent %s again"
                                  % (a.id, e, label))
                lost, undone, changed = e, False, False  # the record alone stops every card from before this word
        try:
            save([x for x in rows if not x.get("derived")], d, journal)
        except (ob.Fail, OSError) as e:
            if a.answer == SENT and changed and not host:
                raise ob.Fail("hold-answer: %s is recorded as sent, but not in the record of holds: %s" % (a.id, e))
            raise ob.Fail("hold-answer: the answer about %s couldn't be written, %s: %s. Once that is fixed, type %s %s "
                          "again" % (a.id, "so its text stays held for every draft" if held or undone or changed and not host else
                                     "nor could the ledger hold its text, so NOTHING holds it yet", e,
                                     "sent" if a.answer == SENT else "not sent", label))
        if a.answer == SENT and m and (host or not changed):  # last: the record alone already stops what holds this text
            try:
                ob.save_ledger(d)
            except (ob.Fail, OSError) as e:
                raise ob.Fail("hold-answer: %s is in the record of holds as sent, but the ledger couldn't be written: %s. "
                              "Once that is fixed, type sent %s again if its text still shows as held" % (a.id, e, label))
        if lost:
            raise ob.Fail("hold-answer: %s is in the record of holds as not sent, but the ledger couldn't be written: %s. "
                          "Once that is fixed, type sent %s and then not sent %s again, so both have it" % (a.id, lost, label, label))
        ob.log("hold-" + a.answer, m or {"id": a.id}, settledBy=by, number=r["card"].get("number"))
    if host:
        print("OK the held text of %s is sent. The other text stays in %s" % (a.id, host["id"]))
        return 0
    left = any(x["id"] == a.id and x.get("sha") == r.get("sha") and x.get("attempt") in apart and status(x, m, journal) == HELD
               for x in rows)
    print("OK draft %s %s: %s. %s%s" % (
        label, a.id, "recorded as sent" if a.answer == SENT else "not sent",
        "Another send of it is still unclear, so its text stays held" if left else "The hold on its text is over",
        "" if a.answer == SENT else "; nothing else changed, because another try of it is recorded as sent" if sent_by_other(r, m)
        else "" if left else "; it needs a new card and a new send"))
    return 0


def fresh_start(m):
    """An earlier send N doesn't carry over a press: the next step is a new card and a new send."""
    ob.living.new_revision(m)
    for key in ("sendPreview", "sentAsk"):
        m.pop(key, None)


def withdrawn(d, m, by, recorded=False):
    """mark-unsent on a draft with an open sent question, or (recorded) on a send recorded on a word. The caller saves the
    ledger. A draft he pasted without the kit has no hold yet: his word writes one, so another draft's card can say it."""
    pressed = own(d, m)
    hit = answered(d, m, by, again=recorded)
    if hit and pressed:
        fresh_start(m)
    if hit or not recorded:
        return
    said = word(d, m)
    put(d, m, "said", m, m.get("sha"), since=(m.get("sendPreview") or {}).get("at") or m.get("createdAt"),
        hashes=said["hashes"], keys=said["keys"],
        answer=NOT_SENT, answeredBy=by, answeredAt=ob.iso())


def written(d, m):
    """Read the record back after a `not sent`: his word is there, or the caller holds the text some other way."""
    if not any(r["id"] == m["id"] and current(r, m) and r.get("answer") == NOT_SENT for r in load()):
        raise ob.Fail("the answer isn't in %s" % path())


# ---- his last word on this text ---------------------------------------------------------------------------------

def said_not_sent(d, binding, m, keys=None, journal=None):
    """[(key, draft, when or None)] of every time the human called this text, or a text joined into this draft, not sent for
    this place, this draft's own earlier send included, unless that draft was sent since. The key names the row and the
    word, so a later word is another one. A time that can't be read counts as now. What the chat showed is no word of his.
    keys: the text's own, for a list that read it itself."""
    journal, out = journal_rows() if journal is None else journal, []
    parts = m.get("mergedFrom", [])
    for r in load():
        if status(r, d.get(r["id"]), journal) != WATCH:
            continue
        by, at = r.get("answeredBy"), r.get("answeredAt")
        if r.get("answer") != NOT_SENT:
            end = [x for x in journal if x.get("approval") == r.get("attempt") and x.get("outcome")][-1]
            by, at = end.get("outcomeBy"), end.get("outcomeAt")
        when = ob.parse_iso(at)
        if by not in ob.BY_WORD or when is not None and ob.now() - when > KEEP:
            continue
        if not covers(r, binding, keys) and not (
                any(same_place(x, place(binding)) for x in r["places"]) and has_text(r, parts)):
            continue
        out.append(("%s %s" % (r["key"], at), r["id"], None if when is None else at))
    return sorted(out, key=lambda x: (x[1], str(x[2])))


def about(binding):
    """What the card shown is about, so a word on it can be compared with another draft's text."""
    return {"hash": binding["bodyHash"], "keys": list(_KEYS.get(binding["bodyHash"], ()))}


def said_lines(said):
    """The card's sentences, one per draft with the last time he said it."""
    last = {}
    for _key, id_, at in said:
        last[id_] = max((x for x in (at, last.get(id_)) if x), key=ob.parse_iso, default=None)
    return [[id_, at] for id_, at in sorted(last.items())]


def sent_since(d, known, said):
    """The drafts a card calls not sent (known: its keys) that he called sent since: that card is out of date. Only
    his word counts here."""
    gone = [x for x in known if x not in {y[0] for y in said}]
    journal = journal_rows() if gone else []
    return [r["id"] for r in (load() if gone else []) if any(x.startswith(r["key"] + " ") for x in gone)
            and status(r, d.get(r["id"]), journal) == ENDED
            and (called_sent(r) or (d.get(r["id"]) or {}).get("sentBy") in ob.BY_WORD)]


def keys_on(shown):
    """The keys a card holds for the drafts it calls not sent; damaged ones count as not there."""
    known = shown.get("saidNotSent")
    return [x for x in known if isinstance(x, str)] if isinstance(known, list) else []


def card_lacks(d, m, binding, keys=None, journal=None):
    """(what he said since that this draft's card doesn't say, the drafts it calls not sent that he called sent since)."""
    known = keys_on(m.get("sendPreview") or {})
    said = said_not_sent(d, binding, m, keys, journal)
    new = [x for x in said if x[0] not in known]
    return new, [] if new else sent_since(d, known, said)


def told_on_card(d, m, binding, verb):
    """A card shown before he called this text not sent doesn't say so, and nothing goes out on it: one stop, then the new
    card says it and a fresh send N on that one counts. The same once for a card that says it when he called it sent since."""
    shown = m.get("sendPreview") or {}
    new, since = card_lacks(d, m, binding)
    if since:
        raise ob.Changed("%s: card %s says that %s was not sent, and it was called sent since; nothing went out. Show a "
                         "new card in DECIDE if this should still go out" % (verb, ob.desk.label(shown) or "shown", ", ".join(since)))
    if new:
        raise ob.Changed("%s: the human said that %s was not sent, and card %s doesn't say so; nothing went out. Show a new "
                         "card in DECIDE: it says that this may arrive a second time" % (
                             verb, ", ".join(sorted({x[1] for x in new})), ob.desk.label(shown) or "shown"))


def listed(d, journal):
    """The holds for `status --json`, from the ledger as read."""
    out = []
    rows, journal = everything(d, journal)
    for r in rows:
        m = d.get(r["id"])
        if status(r, m, journal) != HELD:
            continue
        same = bool(m) and current(r, m)
        entry = {"hold": r["key"], "id": r["id"], "labels": labels(r, m), "reason": r["reason"], "asked": bool(r.get("asked")),
                 "state": m["state"] if m else "gone", "same": same, "open": bool(r.get("open")), "differs": differs(r, journal),
                 "own": same and m["state"] in ob.OPEN and not (r["reason"] == "copied" and ob.desk.copied(m)),
                 "number": r["card"].get("number"), "version": r["card"].get("version")}
        if same and m["state"] == ob.UNCLEAR:
            entry["attempt"] = ob.living.attempt(m, journal)
            if r.get("attempt") != entry["attempt"] and r.get("attempt") in [
                    x["approval"] for x in ob.living.unsettled(journal, m["id"])]:  # its own card's number names its own try
                entry.update(attempt=r["attempt"], labels=[x for x in [ob.desk.label(r["card"])] if x])
        out.append(entry)
    return out


def blocked(d, journal):
    """{draft: the hold or the sent text that `refuse` stops it for}, for the lists, which say it before a verb does. The
    same tests in the same order as `refuse`; a draft whose own hold `listed` names is left to that. `part`: the other draft
    is joined into this one. `card`: no hold, but `told_on_card` stops the card it has. `asks`: the one draft the list asks the human about that hold with, when its own can't.
    A whosaid draft with the text of another held draft is known once it had a card."""
    found, asked = {}, set()
    rows, journal = everything(d, journal)
    rows = [(r, status(r, d.get(r["id"]) or {}, journal)) for r in rows]
    own = {x["id"] for x in listed(d, journal) if x["own"]}  # these ask with their own line
    for mid, m in d.items():
        try:
            if m.get("state") not in ob.OPEN or m.get("orphan") or mid in own:  # an orphan has no line to ask with
                continue
            parts, where = m.get("mergedFrom") or [], place(m)
            ids = {p["id"] for p in parts}
            sent, held, text = [p["id"] for p in parts if p.get("posted")], [], None
            for r, how in rows:
                source = d.get(r["id"]) or {}
                part = bool(parts) and any(same_place(x, where) for x in r["places"]) and (
                    r["id"] in ids or how == HELD and has_text(r, parts, exact=r["reason"] != "said"))
                if part and how == ENDED and (r.get("answer") == SENT or source.get("state") == "sent"
                                              and source.get("sentBy") in ob.BY_WORD and current(r, source)):
                    sent.append(r["id"])
                if how != HELD or r["id"] == m["id"] and r["reason"] == "copied" and current(r, m) and ob.desk.copied(m):
                    continue
                if not part and text is None:
                    text = shown_text(m)
                if part or matches(r, *text, where):
                    held.append((r, source, part))
            if sent:
                found[m["id"]] = {"id": sent[0], "sent": True, "part": True, "asks": False}
            elif held:
                r, source, part = held[0]
                question = r["id"], r.get("sha")  # one answer ends every hold on it
                asks = question not in asked and not (r["id"] in own and current(r, source)) and (
                    source.get("state") not in ob.OPEN + (ob.UNCLEAR,) or not current(r, source)
                    or source["state"] != ob.UNCLEAR and r["reason"] == "copied" and ob.desk.copied(source))
                if asks:
                    asked.add(question)
                found[m["id"]] = {"id": r["id"], "sent": False, "part": r["id"] in ids - {m["id"]} and part, "asks": asks,
                                  "differs": differs(r, journal), "label": next(iter(labels(r, d.get(r["id"]))), None)}
            elif (m.get("sendPreview") or {}).get("way") == "send" and (keys_on(m["sendPreview"]) or any(
                    how == WATCH for _, how in rows)):
                digest, keys = shown_text(m)
                if any(card_lacks(d, m, {**m, "bodyHash": digest}, keys, journal)):
                    found[m["id"]] = {"id": m["id"], "sent": False, "part": False, "asks": False, "card": True}
        except (KeyError, TypeError, AttributeError):  # `refuse` stops on it too; the other drafts still get their line
            found[mid] = {"id": mid, "asks": False, "damaged": ob.desk.DAMAGED_ROW}
    return found


def answered_labels(d, journal):
    """The holds he ended, for the route of a later word: their own number still names them, also when the draft has another
    card by now. `recorded`: the draft itself is recorded as sent on his word, so mark-unsent takes the `not sent`."""
    out = []
    for r in load():
        m, at = d.get(r["id"]) or {}, ob.parse_iso(r.get("answeredAt"))
        sent = m.get("state") == "sent"
        if not ob.desk.label(r["card"]) or at is None or ob.now() - at > KEEP:
            continue
        recorded = called_sent(r) and sent and current(r, m) and not sent_by_other(r, m)
        if (r.get("answer") == NOT_SENT and status(r, m, journal) == WATCH and not sent
                or called_sent(r) and (not recorded or m.get("sentBy") in ob.BY_WORD)):
            out.append({"hold": r["key"], "id": r["id"], "label": ob.desk.label(r["card"]), "number": r["card"].get("number"),
                        "version": r["card"].get("version"), "answer": r["answer"], "at": at, "recorded": recorded})
    return out


# ---- the chat, before a card ------------------------------------------------------------------------------------

def looks_for(rows, d, journal, binding):
    return [r for r in rows if status(r, d.get(r["id"]), journal) == WATCH and covers(r, binding)]


def watch(mid, cfg):
    """The human said this text wasn't sent, and now a card for it is asked for: read the chat once more. An own post with
    this text, newer than the first pressed card, holds it again and the human sees the post. A chat that can't be read
    changes nothing."""
    if not os.path.exists(path()) or not (cfg["adapter"].get("posted") or cfg["adapter"].get("arrived")):
        return
    with ob.Locked():
        d = ob.load_ledger()
        journal = journal_rows()
        if not any(status(r, d.get(r["id"]), journal) == WATCH for r in load()):
            return
    with ob.checked_payload(mid, cfg, "preview") as (d, m, (binding, _text, _files, _fp)):
        rows = looks_for(load(), d, journal_rows(), binding)
        used = claimed(d)
        thread = binding.get("threadId") or next((x["thread"] for r in rows for x in r["places"] if x.get("thread")), None)
    if not rows or not thread:
        return
    since = min(r["since"] for r in rows)
    c = {"id": mid, "thread": thread, "since": since, "whosaid": m.get("source") == "adapter",
         "mentions": list(binding.get("mentions") or []), "textSha": binding["bodyHash"]}
    keys = set(_KEYS.get(binding["bodyHash"], ())) | {k for r in rows for k in r["keys"]}
    try:
        with ob.living.posted_body(c, cfg) as body:
            posts = own_posts(c, cfg, body)
    except ob.Fail:
        return
    for post in posts:
        at = ob.parse_iso(post.get("at"))
        if not (post.get("matches") is True or keys & set(text_keys(post["text"]))) or at is None:
            continue
        hit = [r["key"] for r in rows if at >= ob.parse_iso(r["since"]) and post["mid"] not in (r.get("ignored") or [])]
        if hit and ob.receipt_message_id(post["mid"]) not in used:
            again(hit[0], post)


def claimed(d):
    """The posts that belong to a draft or an ended hold already."""
    return {ob.receipt_message_id(x.get("messageId")) for x in [*d.values(), *load()]} - {None}


def own_posts(c, cfg, body):
    """The human's own posts in the chat since c["since"], from adapter.posted, then adapter.arrived."""
    found = {}
    fields = {"thread": c["thread"], "since": c["since"], "body_file": body}
    for which, ok in (("posted", (0, 1, 3)), ("arrived", (0, 1, 3, 4))):
        argv = cfg["adapter"].get(which)
        if not argv:
            continue
        if c["mentions"] and (ob.living.posted_takes_mentions(argv) if which == "posted"
                              else ob.tabs.whosaid_drafts(argv, ("arrived",))):
            argv = ob.living.with_mentions(argv, c)
        try:
            _rc, out, _ = ob.run_adapter(which, argv, mid=c["id"], ok=ok, with_rc=True, timeout=WATCH_TIMEOUT, fields=fields)
            data = json.loads(out)
        except (ob.Fail, ValueError, RecursionError):
            continue
        for post in (data.get("posts") if isinstance(data, dict) else None) or []:
            if isinstance(post, dict) and post.get("mine") is True and isinstance(post.get("mid"), str):
                found.setdefault(post["mid"], {**post, "text": post["text"] if isinstance(post.get("text"), str) else ""})
    return found.values()


def again(key, post):
    """Hold the first draft again on a post found after `not sent`, and say so instead of showing a card."""
    with ob.Locked():
        d = ob.load_ledger()
        journal, rows = journal_rows(), load()
        r = next((x for x in rows if x["key"] == key), None)
        if not r or status(r, d.get(r["id"]), journal) != WATCH:
            raise ob.Fail("preview: the hold changed while the chat was read; show the card again")
        r.update(reason="found", found={"mid": post["mid"], "at": post.get("at")}, answer=None, attempt=None, open=None)
        label = name(r, d)
        m = d.get(r["id"])
        if m and m["state"] in ob.READY and current(r, m) and not m.get("merge"):
            ob.set_state(m, ob.UNCLEAR)
            shown = m.get("sendPreview") or {}
            if not ob.desk.label(shown):
                shown = {**r["card"], "version": r["card"].get("version") or uuid.uuid4().hex, "at": ob.iso()}
            m["sendPreview"] = {**shown, "what": ob.desk.what(m), "card": "unclear"}
            m.pop("sentAsk", None)
        why = told(r, d, journal)
        r["asked"] = True
        save(rows, d, journal)
        ob.save_ledger(d)
        if m:
            ob.log("hold-found", m, messageId=post["mid"], number=r["card"].get("number"))
    text = ob.mask_preview(post["text"])[0]
    raise ob.Fail("preview: no card for this text, %s. The post (%s): %s\n%s" % (
        why, post["mid"], ob.desk.plain(text, keep="\n\t")[0][:400], "Draft %s keeps the question" % label))


# ---- the tick ---------------------------------------------------------------------------------------------------

def candidates(d, cfg):
    """Holds that a look at the chat can end and that posted_candidates doesn't know from the draft's state: a press reported
    for a draft that is still open, and a held text whose draft was dropped."""
    out, seen = [], set()
    rows, journal = everything(d)
    whosaid = cfg["adapter"].get("format") == "whosaid"
    for r in sorted(rows, key=lambda x: str(x.get("since"))):
        m = d.get(r["id"])
        if (not m or m["id"] in seen or not current(r, m) or m.get("merge") or m.get("orphan")
                or status(r, m, journal) != HELD or m["state"] not in ob.READY + ("dropped",)
                or m["state"] in ob.READY and r["reason"] == "copied" and ob.desk.copied(m)
                or ob.living.app_of(m) != "teams" or "teams" in cfg["sendBuiltin"]):
            continue
        thread = next((x["thread"] for x in r["places"] if x.get("thread")), None)
        local = m.get("source") != "adapter" and body_keys(m)
        if not thread or not (local or whosaid and m.get("source") == "adapter" and m["state"] in ob.READY):
            continue
        if ob.parse_iso(r.get("since")) is None:
            continue
        seen.add(m["id"])
        out.append({"id": m["id"], "state": m["state"], "attempt": None, "thread": thread, "since": r["since"],
                    "sha": m.get("sha"), "copiedAt": m.get("copiedAt"), "approval": None, "held": r["key"],
                    "whosaid": not local, "mentions": list(m.get("mentions") or []) if local else None,
                    "textSha": m.get("sha") or "" if local else None})
    return out


def found(d, c, mid):
    """The post of a held text was found (posted_once, under the lock). True when the draft itself stays as it is: it was
    dropped, so only its hold ends. None when the hold is over already."""
    rows, journal = everything(d)
    m = d.get(c["id"])
    r = next((x for x in rows if x["key"] == c["held"]), None)
    if not r or status(r, m, journal) != HELD:
        return None
    if m["state"] != "dropped":
        return False
    for x in rows:
        if x["id"] == m["id"] and current(x, m) and status(x, m, journal) == HELD:
            mark(x, SENT, "sync")
            x["messageId"] = mid
            x.pop("derived", None)
    save([x for x in rows if not x.get("derived")], d, journal, keep=c["held"])
    ob.log("hold-sent", m, settledBy="sync", messageId=mid)
    return True


def nudge(d):
    """A press that stays open: DECIDE is told once that hand-cancel is next."""
    journal = journal_rows()
    for r in load():
        m = d.get(r["id"])
        at = ob.parse_iso((r.get("open") or {}).get("at"))
        if not at or ob.living.now() - at < NUDGE or (m or {}).get("state") != ob.UNCLEAR or status(r, m, journal) != HELD:
            continue
        ap = next((x for x in reversed(journal) if x["approval"] == r["attempt"]), None)
        if ap:
            ob.desk.tell_decide(ap, "press open", "OUTBOX started a hand press and never reported it. OUTBOX runs hand-sent %s, "
                                "or hand-cancel %s if it didn't press" % (r["id"], r["id"]), again=False)


def add_parsers(sp):
    x = sp.add_parser("hand-begin", help="OUTBOX only: record a hand press before it is made. Checks the draft as a send does, "
                      "compares the box in --tab with the card and spends the approval")
    x.add_argument("id")
    x.add_argument("--tab", required=True, metavar="TARGET-ID", help="the tab whose compose box holds the draft")
    x = sp.add_parser("hand-cancel", help="OUTBOX only: the press that hand-begin recorded was not made")
    x.add_argument("id")
    x.add_argument("--tab", metavar="TARGET-ID", help="must be the tab of hand-begin; the default")
    x = sp.add_parser("hold-answer", help="DECIDE only: sent N or not sent N for a held text whose draft was dropped or changed")
    x.add_argument("id")
    x.add_argument("answer", choices=(SENT, NOT_SENT))
    x.add_argument("--hold", required=True, metavar="KEY")
    return {"hand-begin": cmd_hand_begin, "hand-cancel": cmd_hand_cancel, "hold-answer": cmd_hold_answer}

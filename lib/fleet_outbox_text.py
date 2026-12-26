"""`fleet outbox text ID`: one draft in full for the person at the screen, read only (issue #997).

`ll --json` gives the person a draft's first line, and gives a lane no other lane's text (#777). This verb gives the whole
text to the person only: a caller with no lane, desk, fleet launch env or fleet pane above it. Any other caller, or one
the kit can't identify, gets the reason and no text.

It takes no lock, allocates no number and writes nothing, so reading a draft never counts as showing its card. `number`
and `version` are those of the live card, and only when a typed send would mean exactly this text; else `cardWhy` says
why there is none. Credentials are masked as on the card."""
import hashlib
import json
from pathlib import Path
import subprocess
import sys
import unicodedata

ob = None  # fleet_outbox, bound by it
TRIES = 3  # reads of a draft that keeps changing before the answer is "changed"


class Core:
    def __init__(self, names):
        self.names = names

    def __getattr__(self, key):
        try:
            return self.names[key]
        except KeyError:
            raise AttributeError(key)


def bind(names):
    global ob
    ob = Core(names)


class Withheld(Exception):
    def __init__(self, code, why):
        super().__init__(why)
        self.code = code


def require_person():
    """Fails closed: only a caller proven to be the human's own shell or app reads a draft here."""
    role = ob.caller_role()
    try:
        kind, why, _ = ob.resolve_caller_lane()
    except (OSError, subprocess.SubprocessError):
        kind, why = "", "the caller can't be identified"
    if kind == "human" and role and role.lower() != "human":
        kind, why = "lane", "FLEET_ROLE=%s is set" % role
    if kind != "human":
        raise Withheld("caller", "only the person at the screen reads a draft in full here: %s. A lane reads its own "
                       "drafts with fleet outbox ll --json; DECIDE shows a card" % why)


def full_text(m, adapter):
    """The draft's whole text, checked against the ledger's hash of it. A draft kept in whosaid is read from there."""
    if m.get("source") == "adapter" and adapter is None:
        raise Withheld("unreadable", "outbox.json can't be read, so the app that holds this draft can't be asked")
    if m.get("source") == "adapter" and adapter["format"] == "whosaid":
        if not adapter["show"]:
            raise Withheld("unreadable", "whosaid holds this draft and adapter.show isn't set")
        try:
            row = json.loads(ob.run_adapter("show", adapter["show"], mid=m["id"]))
        except (ValueError, RecursionError, ob.Fail):
            raise Withheld("unreadable", "whosaid holds this draft and it can't be read from there")
        if not isinstance(row, dict) or row.get("id") != m["id"] or not isinstance(row.get("text"), str):
            raise Withheld("unreadable", "whosaid returned something that isn't this draft")
        if row.get("content_hash") != m.get("sha"):
            raise Withheld("changed", "the draft changed in whosaid; run fleet outbox sync")
        return row["text"]
    try:
        body = Path(ob.body_path(m["id"])).read_bytes()
        text = body.decode("utf-8")
    except (OSError, ValueError):
        raise Withheld("unreadable", "the draft's text file is missing or can't be read")
    if hashlib.sha256(body).hexdigest() != m.get("sha"):
        raise Withheld("changed", "the draft's text file differs from the hash in the ledger; add the text again")
    return text


def live_card(m, cfg, text, masked):
    """(card, None) when a typed send would mean exactly this text, else (None, why). The checks are approve's."""
    shown = m.get("sendPreview") or {}
    try:
        entry, approvals = {"id": m["id"]}, ob.approval_history()[0]
        ob.desk.put_holds([entry], ob.hand.listed({m["id"]: m}, approvals))
        ob.desk.put_blocked([entry], ob.hand.blocked({**ob.load_ledger(), m["id"]: m}, approvals))
        if entry.get("held") or entry.get("blocked"):
            return None, (ob.desk.held_line if entry.get("held") else ob.desk.blocked_line)(entry)[len("hold: "):]
        if entry.get("lacks"):
            return None, "its last card is out of date; DECIDE shows a new one"
    except ob.Fail as e:
        return None, str(e)
    except (KeyError, TypeError, AttributeError):  # a damaged row, maybe another draft's; every verb stops on it too
        return None, ob.desk.DAMAGED_ROW[len("hold: "):]
    if m["state"] not in ob.desk.READY:
        return None, "the draft is %s, so it has no card to send" % m["state"]
    if not shown:
        return None, "its card hasn't been shown yet"
    if cfg is None:
        return None, "outbox.json can't be read, so its card can't be checked"
    try:
        rows = ob.read_send_approvals(m["id"])
        binding, body, _, fingerprint = ob.send_payload(m, cfg, "preview")
        way, _ = ob.desk.way(cfg, binding["app"], m)
    except ob.Fail as e:
        return None, str(e)
    if body != text:
        return None, "the draft changed while it was read"
    mine = [r for r in rows if r["id"] == m["id"] and r.get("version") == shown.get("version")]
    last = mine[-1] if mine else None
    label = ob.numbers.current_label(m, last)
    if (not label or not isinstance(shown.get("version"), str) or shown.get("fingerprint") != fingerprint
            or shown.get("way") != way or shown.get("maskedCount") != masked):
        return None, "its last card is out of date; DECIDE shows a new one"
    if way == "send":
        if last and cfg["send"]["require_typed_turn"] and not last.get("turn"):
            return None, "its last card has an approval that can't be used; DECIDE shows a new one"
        source = ob.replies.source(ob.living.for_app(cfg, binding["app"]), binding["app"])[0]
        if source is not None and not ob.replies.usable(shown.get("replies")):
            return None, "the chat wasn't read when its card was shown; DECIDE shows a new one"
    return {"number": label, "version": shown["version"], "way": way}, None


def snapshot(mid):
    """The draft's row and the approvals its card depends on: the same before and after a read, or the read is void."""
    d = ob.load_ledger()
    if mid in getattr(d, "damaged", {}):
        raise Withheld("unreadable", "the draft's ledger row is damaged")
    if mid not in d:
        raise Withheld("unknown", "no such draft in the outbox")
    rows, damaged = ob.approval_history()
    return json.dumps([d[mid], [r for r in rows if r["id"] == mid], damaged], sort_keys=True), d[mid]


def read(mid):
    require_person()  # first, so a lane learns nothing about the draft, not even that it exists
    try:
        ob.check_id(mid)
    except ob.Fail as e:
        raise Withheld("unknown", str(e))
    try:
        cfg = ob.load_config()
    except ob.Fail:
        cfg = None
    late = None
    for _ in range(TRIES):
        try:
            before, m = snapshot(mid)
            late = None
            try:
                text = full_text(m, cfg and cfg["adapter"])
                shown, masked = ob.mask_preview(text)
                card, why = live_card(m, cfg, text, masked)
            except Withheld as e:
                late = e
            if snapshot(mid)[0] != before:
                late = Withheld("changed", "the draft changed while it was read; read it again")
                continue
        except ob.Fail as e:
            raise Withheld("unreadable", str(e))
        if late:
            raise late
        return {"id": mid, "state": m["state"], "text": shown, "sha": m["sha"], "maskedCount": masked,
                **(card or {"number": None, "version": None, "way": None}), "cardWhy": why, "withheld": None}
    raise late


def cmd_text(a):
    try:
        out = read(a.id)
    except Withheld as e:
        if not a.json:
            raise ob.Fail("text: %s" % e)
        out = {"id": a.id, "state": None, "text": None, "sha": None, "maskedCount": None, "number": None,
               "version": None, "way": None, "cardWhy": None, "withheld": {"code": e.code, "why": str(e)}}
    if a.json:
        print(json.dumps(out, indent=1))
        return 0
    text = out["text"]
    if sys.stdout.isatty():  # a control or direction character must not change what the terminal shows
        text = "".join(ascii(c)[1:-1] if unicodedata.category(c) in ("Cc", "Cf", "Zl", "Zp") and c != "\n" else c
                       for c in text)
    print(text)
    print("%s is %s; %s" % (a.id, out["state"], "card %s" % out["number"] if out["number"] else out["cardWhy"]),
          file=sys.stderr)
    return 0


def add_parsers(sp):
    x = sp.add_parser("text", help="the person only: one draft in full and its live card's version; read only (#997)")
    x.add_argument("id")
    x.add_argument("--json", action="store_true")
    return {"text": cmd_text}

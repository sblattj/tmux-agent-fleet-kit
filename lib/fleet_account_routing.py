"""Send live calls, mail and chats to the fleet that owns the account they came in on (issue #495).

Off unless $FLEET_STATE/account-routing.json says {"enabled": true}. fleet_accounts.lookup is the only rule for who
owns an account, and the account is the one the source itself reports, never one found in a participant, a title or a
text. An item whose owner is not known stays here and DECIDE gets one question per account or source.

State, all private, in $FLEET_STATE/account-routing/: questions.json (what DECIDE was asked), holds.json (items whose
lookup is still incomplete), told.json (faults ROUTE has heard about), owners.json (what waits for which fleet),
out/ (mail and chat until the owner has it), in/FLEET/ (received, until `fleet inbox poll` takes it), kept/ (given
back to this fleet with keep-here) and damaged/. settle() only writes that state, so it is safe under another store's
lock. tick() talks to the desks and runs after those locks are released. The relay agent calls send_waiting().
"""

import contextlib
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import sys
import tempfile
import time
import uuid

import fleet_accounts as accounts
import fleet_mesh as mesh
import fleet_relay as relay
import fleet_relay_file as files

SENDER = "INBOX"
HOLD_SECONDS = 90  # a claim can lapse for about a minute after a short outage
HOLD_KEEP = 86400
STATE_MAX_BYTES = 4 << 20
OFF = "account routing is off"
WAIT_SECONDS = 120  # before DECIDE hears that an owner is not taking its items
RETRY_SECONDS, RETRY_MAX = 30, 3600
IN_FLIGHT = 3  # per owner; a receiver takes files.MAX_PARTIALS transfers per peer, calls included
RECEIVED_MAX = 1000  # per peer, waiting for this fleet's INBOX
KINDS = ("mail", "chat")
FIELDS = ("id", "time", "from", "subject", "chat", "body", "thread", "link", "category", "for_operator", "automated",
          "auto_submitted", "precedence", "list_id", "list_unsubscribe", "via")
# What a receipt's text may say, in this fleet's own words. The other fleet's text is never shown.
REASONS = (
    ("invalid lane name", "its version does not take mail and chat yet"),
    ("allowlist", "the intake lane is not in its allow list for this fleet"),
    ("does not take files", "it takes no files from this fleet"),
    (OFF, "account routing is off there"),
    ("source is paused", "live calls are switched off"),
    ("backlog is full", "too much is already waiting there"),
    ("in flight", "too many transfers at once"),
    ("no answer", "no answer"),
    ("still misses", "no answer"),
    ("no longer a peer", "it is not in relay.json any more"),
    ("unknown fleet", "it is not in relay.json any more"),
    ("refused by the relay", "the relay refused it"),
)
DAMAGE = (ValueError, TypeError, KeyError, AttributeError, RecursionError)
PROBLEMS = {
    "owner": "no fleet's account list names it, or not every fleet has answered yet",
    "conflict": "more than one fleet lists it",
    "account": "the source does not say which account it was read with",
    "settings": "this fleet's own account or relay settings can't be read",
}


def switch_path():
    return Path(mesh.state_dir()) / "account-routing.json"


def root():
    return Path(mesh.state_dir()) / "account-routing"


def _switch():
    """(on, damage): damage is a digest of a switch file that can't be understood."""
    try:
        data = switch_path().read_bytes()
    except FileNotFoundError:
        return False, None
    except OSError as exc:
        return False, "unreadable-%s" % type(exc).__name__
    try:
        doc = json.loads(data)
        if not isinstance(doc, dict):
            raise ValueError("not an object")
        return doc.get("enabled") is True, None
    except (ValueError, RecursionError):
        return False, hashlib.sha256(data).hexdigest()


def enabled():
    return _switch()[0]


def active():
    """True when the switch is on and there is another fleet to send to. A damaged relay file still counts, because
    lookup then reports it instead of quietly treating every account as local."""
    if not enabled():
        return False
    try:
        return bool(relay.load_config()["peers"])
    except (OSError, ValueError, RecursionError):
        return os.path.lexists(relay.config_path())


@contextlib.contextmanager
def locked():
    root().mkdir(parents=True, mode=0o700, exist_ok=True)
    with (root() / ".lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        yield


def write_private(path, text):
    """Replace a 0600 file so that a crash leaves either the old or the new content."""
    path.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
    fd, temp = tempfile.mkstemp(dir=str(path.parent), prefix=".tmp-")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as out:
            out.write(text)
            out.flush()
            os.fsync(out.fileno())
        os.replace(temp, path)
    finally:
        with contextlib.suppress(FileNotFoundError):
            os.unlink(temp)


def _save(name, doc):
    write_private(root() / name, json.dumps(doc, indent=1, sort_keys=True) + "\n")


def _load(name):
    """A state file as a dict of dicts or values. Damage is set aside with its bytes kept, and ROUTE hears once."""
    path = root() / name
    try:
        with path.open("rb") as stream:
            data = stream.read(STATE_MAX_BYTES + 1)
    except FileNotFoundError:
        return {}
    try:
        if len(data) > STATE_MAX_BYTES:
            raise ValueError("too big")
        doc = json.loads(data)
        if not isinstance(doc, dict) or (name == "questions.json" and not all(map(_valid_question, doc.values()))):
            raise ValueError("wrong shape")
        return doc
    except DAMAGE:
        kept = "%s.damaged-%s" % (name, hashlib.sha256(data).hexdigest()[:12])
        os.replace(path, root() / kept)
        if name != "told.json":
            _fault("damaged-" + kept, "%s was damaged and is kept as %s; routing goes on with an empty one"
                   % (name, kept))
        return {}


def _valid_question(row):
    return (isinstance(row, dict) and isinstance(row.get("ref"), str) and isinstance(row.get("source"), str)
            and isinstance(row.get("asks"), list) and bool(row["asks"])
            and all(isinstance(ask, dict) and ask.get("problem") in PROBLEMS for ask in row["asks"]))


# --- faults ROUTE hears about once -------------------------------------------------------------------------------
def _fault(key, text):
    """Record a fault for tick() to send. Needs locked()."""
    told = _load("told.json")
    if key not in told:
        told[key] = {"text": text, "sent": False}
        _save("told.json", told)


def fault(key, text):
    with locked():
        _fault(key, text)


# --- who gets an item --------------------------------------------------------------------------------------------
def _question_key(source, account, result):
    candidate = accounts._normalize(account)
    if candidate is None:
        return "source:" + source, None, "account"
    if result["status"] == "unreadable":
        return "settings", None, "settings"
    return "account:" + candidate, candidate, "conflict" if result["status"] == "conflict" else "owner"


def settle(source, account, item, started=None):
    """Who gets a new item: ("here", None), ("away", FLEET) or ("hold", None). The caller saves the result before
    anything acts on the item and never asks again for it. `item` names the item in the hold record only."""
    result = accounts.lookup(account)
    now = time.time()
    hold_key = hashlib.sha256(item.encode("utf-8", "surrogateescape")).hexdigest()
    with locked():
        holds = _load("holds.json")
        if result["status"] in ("local", "owner"):
            if holds.pop(hold_key, None) is not None:
                _save("holds.json", holds)
            return ("here", None) if result["status"] == "local" else ("away", result["owner"])
        questions = _load("questions.json")
        key, candidate, problem = _question_key(source, account, result)
        row = questions.get(key)
        if result["status"] == "incomplete" and row is None:
            first = holds.get(hold_key)
            if type(first) not in (int, float) or not 0 <= now - first <= HOLD_KEEP:
                first = now
            if type(started) in (int, float) and started < first:
                first = started
            if now - first < HOLD_SECONDS:
                if holds.get(hold_key) != first:
                    holds = {k: v for k, v in holds.items() if type(v) in (int, float) and 0 <= now - v <= HOLD_KEEP}
                    holds[hold_key] = first
                    _save("holds.json", holds)
                return "hold", None
        if row is None:
            row = questions[key] = {"ref": _reference(questions), "account": candidate, "source": source, "asks": []}
        # A new question for a known account only when it turns out that two fleets list it.
        if not row["asks"] or (problem == "conflict" and all(ask["problem"] != "conflict" for ask in row["asks"])):
            row["asks"].append({"problem": problem, "state": "new", "at": mesh.now()})
            _save("questions.json", questions)
        if holds.pop(hold_key, None) is not None:
            _save("holds.json", holds)
        return "here", None


def _reference(questions):
    used = {row["ref"] for row in questions.values()}
    while True:
        ref = "acct-" + secrets.token_hex(3)
        if ref not in used:
            return ref


# --- the question ------------------------------------------------------------------------------------------------
def _question_text(row, ask):
    return ("Account %s (source %s): which fleet should get its items? Right now %s. They stay here meanwhile. "
            "`fleet inbox routing status` shows the account." % (row["ref"], row["source"], PROBLEMS[ask["problem"]]))


OPTIONS = [
    {"text": "leave these items here", "downside": "if another fleet owns the account, its items keep arriving here"},
    {"text": "another fleet owns it; this answer alone moves nothing, the account has to be added to that fleet's own "
             "list", "downside": "items already here stay here, and new ones too until that fleet's list is updated"},
]


def _opened(ref, problem_text):
    """The call an earlier run opened before it could save the id."""
    for row in mesh.decisions():
        question = str(row.get("question") or "")
        if row.get("source") == "inbox" and question.startswith("Account %s " % ref) and problem_text in question:
            return row
    return None


def _ask(row, ask):
    """Open the call, or pick up one that was opened just before a crash. Returns its id."""
    earlier = _opened(row["ref"], PROBLEMS[ask["problem"]])
    if earlier is None:
        res = mesh.t_decision_open({"from": os.environ.get("FLEET_NAME") or SENDER, "source": "inbox",
                                    "question": _question_text(row, ask), "options": OPTIONS,
                                    "allow": ["pick", "own", "snooze", "refuse"]})
        match = re.match(r"opened (Q\d+)", res or "")
        if not match:
            raise ValueError("DECIDE did not take the question")
        return match.group(1)
    cid = earlier["id"]
    desk = mesh.desk_name()
    if not any("[decision %s " % cid in str(m.get("text")) for m in mesh._parse_lines(mesh._inbox_path(desk))):
        mesh.deliver(earlier.get("from") or SENDER, desk, "[decision %s from %s (inbox)] %s" % (
            cid, earlier.get("from") or SENDER, earlier["question"]))
    return cid


def _read_answer(ask):
    """Move an open ask on once its call is closed. True when something changed."""
    import fleet_watch_repos as W
    call = mesh.get_decision(ask["call"])
    if call is None or call.get("status") in ("open", "tabled"):
        return False
    ask["state"] = "closed"  # nobody answered: not asked again, and status keeps showing it
    if call.get("status") == "answered" and W._authentic(call)[0]:
        # _choice names an option by its first word: "leave these ..." is a, "another fleet ..." is b.
        ask.update(state="answered", choice={"leave": "a", "another": "b"}.get(W._choice(call)))
    return True


def _tell_route(key, text):
    mesh.deliver(SENDER, "ROUTE", text, message_id="account-routing-" + hashlib.sha256(key.encode()).hexdigest()[:24])


def _tick_questions():
    with locked():
        work = [(key, i) for key, row in _load("questions.json").items() for i, ask in enumerate(row["asks"])
                if ask.get("state") in ("new", "open") or (ask.get("choice") == "b" and not ask.get("routeTold"))]
    for key, i in work:
        with locked():
            questions = _load("questions.json")
            if key not in questions:
                return
            row, ask = questions[key], questions[key]["asks"][i]
            if ask["state"] == "new":
                ask["call"] = _ask(row, ask)
                ask["state"] = "open"
                _save("questions.json", questions)
            if ask["state"] == "open" and _read_answer(ask):
                _save("questions.json", questions)
            if ask.get("choice") == "b" and not ask.get("routeTold"):
                _tell_route("owner-%s-%d" % (row["ref"], i),
                            "ACCOUNT-ROUTE owner %s: the human says another fleet owns this account. Its items move "
                            "once that fleet adds the account to its own list (`fleet inbox routing status` here shows "
                            "which account it is)." % row["ref"])
                ask["routeTold"] = True
                _save("questions.json", questions)


def _tick_faults():
    damage = _switch()[1]
    if damage:
        fault("switch-" + damage, "account-routing.json can't be read, so nothing new is routed and items stay here")
    if not root().is_dir():
        return
    with locked():
        told = _load("told.json")
        for key, row in told.items():
            if isinstance(row, dict) and not row.get("sent"):
                _tell_route("fault-" + key, "ACCOUNT-ROUTE fault: %s" % row.get("text"))
                row["sent"] = True
                _save("told.json", told)


def tick():
    """Everything that talks to a desk. Never raises: a fault here holds and is tried again on the next pass."""
    on, damage = _switch()
    if not on and not damage and not root().is_dir():
        return
    # With the switch off again, what was already sent on can still be waiting, so that is still reported.
    for step in (_tick_faults, _tick_questions, _tick_waiting) if on else (_tick_faults, _tick_waiting):
        try:
            step()
        except Exception as exc:
            mesh.log("account-routing: %s will be tried again: %s" % (step.__name__[6:], type(exc).__name__))


# --- mail and chat: the item -------------------------------------------------------------------------------------
def source_name(kind):
    return "relay-" + kind


def kind_of(kind, item):
    """mail or chat. A source with no clear kind is read by the item's own label, the same way on every fleet."""
    return kind if kind in KINDS else "chat" if "chat" in item and "subject" not in item else "mail"


def item_key(kind, account, item_id):
    return hashlib.sha256(json.dumps([kind, account, item_id]).encode("ascii")).hexdigest()


def shown_id(key, item_id, kept=False):
    """The id INBOX sees for a received item. Two accounts can use the same item id, so it carries part of the key."""
    return "%s~%s%s" % (item_id, key[:16], "~kept" if kept else "")


def _valid_item(doc):
    if not (isinstance(doc, dict) and doc.get("kind") in KINDS and isinstance(doc.get("item"), dict)
            and isinstance(doc["item"].get("id"), str) and doc["item"]["id"]
            and doc.get("account") is not None and accounts._normalize(doc["account"]) == doc["account"]):
        raise ValueError("invalid mail or chat item")
    return doc


def _read(path, check=_valid_item):
    """One stored item, or None for a damaged one, which is set aside with its bytes kept. Needs locked()."""
    try:
        with path.open("rb") as stream:
            data = stream.read(2 * files.INBOX_MAX_BYTES + 1)
    except FileNotFoundError:
        return None
    try:
        return check(json.loads(data))
    except DAMAGE:
        _set_aside(path)
        return None


def _set_aside(path):
    kept = root() / "damaged" / ("%s-%s" % (path.parent.name, path.name))
    kept.parent.mkdir(mode=0o700, exist_ok=True)
    os.replace(path, kept)
    _fault("item-" + kept.name, "a stored mail or chat item can't be used and is kept as account-routing/damaged/%s; "
           "the others go on" % kept.name)


def _paths(*where):
    return sorted(root().joinpath(*where).glob("*.json"))


# --- mail and chat: the reading fleet ----------------------------------------------------------------------------
class Reader:
    """Routes the new items of one polled source. Used under the inbox lock; `mark` False changes nothing."""

    def __init__(self, inbox, source, kind, mark):
        self.inbox, self.source, self.kind, self.mark = inbox, source, kind, mark
        self.handled = {k: inbox.load_seen(source_name(k)) for k in KINDS}
        self.new = {k: [] for k in KINDS}

    def _identity(self, item):
        account = accounts._normalize(item.get("account"))
        kind = kind_of(self.kind, item)
        return kind, account, None if account is None else item_key(kind, account, item["id"])

    def note(self, item):
        """This fleet's INBOX has handled the item, so a copy from another fleet is not shown again."""
        kind, _, key = self._identity(item)
        shown = key and shown_id(key, item["id"])
        if shown and shown not in self.handled[kind]:
            self.handled[kind].add(shown)
            self.new[kind].append(shown)

    def route(self, item):
        """None: handle it here. "done": it is another fleet's, or already handled. "hold": look again next time."""
        kind, account, key = self._identity(item)
        if key and shown_id(key, item["id"]) in self.handled[kind]:
            return "done"
        if not self.mark:
            return "done" if accounts.lookup(item.get("account"))["status"] == "owner" else None
        path = root() / "out" / ("%s.json" % key)
        if key and (path.exists() or (root() / "kept" / path.name).exists()):
            return "done"  # saved just before a crash
        where, owner = settle(self.source, item.get("account"), "%s:%s:%s" % (kind, self.source, item["id"]))
        if where == "hold":
            return "hold"
        if where == "here":
            return None
        doc = {"kind": kind, "account": account, "item": {k: item[k] for k in FIELDS if k in item}}
        if len(json.dumps(doc)) > files.INBOX_MAX_BYTES:
            fault("big-" + key, "an item for %s is too big to send, so it stays here" % owner)
            return None
        write_private(path, json.dumps(dict(doc, to=owner, at=time.time(), xfers=[])) + "\n")
        return "done"

    def save(self):
        for kind, ids in self.new.items():
            self.inbox.mark_seen(source_name(kind), ids)


def _valid_out(doc):
    _valid_item(doc)
    if not (isinstance(doc["to"], str) and type(doc["at"]) in (int, float) and isinstance(doc["xfers"], list)
            and all(isinstance(x, str) and files.XFER.fullmatch(x) for x in doc["xfers"])):
        raise ValueError("invalid outgoing item")
    return doc


def _delivered(doc):
    return any((files.transfer_state(x) or {}).get("state") == "delivered" for x in doc["xfers"])


def _owner(owners, fleet):
    row = owners.get(fleet)
    if not (isinstance(row, dict) and all(type(row.get(k, 0)) in (int, float) for k in ("attempts", "next", "progress"))):
        row = owners[fleet] = {}
    return row


def reason_text(detail):
    return next((text for part, text in REASONS if part in str(detail or "")), "not delivered yet")


def send_waiting():
    """One pass over out/: close what has a receipt, plan a retry for what failed, start what is due."""
    on, now = enabled(), time.time()
    with locked():
        owners = _load("owners.json")
        before = json.dumps(owners, sort_keys=True)
        ready, flying, failed = {}, {}, set()
        for path in _paths("out"):
            doc = _read(path, _valid_out)
            if doc is None:
                continue
            fleet = doc["to"]
            if (root() / "kept" / path.name).exists():  # keep-here stopped before it removed this copy
                path.unlink()
                continue
            owner = _owner(owners, fleet)
            try:
                if _delivered(doc):
                    path.unlink()
                    owner.update(attempts=0, next=0, progress=now, reason=None)
                    continue
                last = (files.transfer_state(doc["xfers"][-1]) or {}) if doc["xfers"] else {}
            except relay.LocalStateError:
                continue  # its transfer record can't be read right now
            if last.get("state") in ("sending", "sent"):
                flying[fleet] = flying.get(fleet, 0) + 1
                continue
            if last.get("state") == "failed" and doc.get("failed") != doc["xfers"][-1]:
                if last.get("refused") and "invalid mail or chat item" in str(last.get("detail")):
                    _set_aside(path)
                    continue
                doc["failed"] = doc["xfers"][-1]
                doc["maybe"] = bool(doc.get("maybe") or (last.get("wires") and not last.get("refused")))
                write_private(path, json.dumps(doc) + "\n")
                owner["reason"] = reason_text(last.get("detail"))
                failed.add(fleet)
            ready.setdefault(fleet, []).append((len(doc["xfers"]), doc["at"], path, doc))
        for fleet in failed:
            owner = _owner(owners, fleet)
            attempts = owner.get("attempts", 0)
            owner.update(attempts=min(attempts + 1, 8), next=now + min(RETRY_MAX, RETRY_SECONDS * 2 ** attempts))
        for fleet, rows in ready.items():
            owner = _owner(owners, fleet)
            if not on or 0 < owner.get("next", 0) - now <= RETRY_MAX:  # further off than that: the clock was set back
                continue
            rows.sort(key=lambda row: row[:3])
            for _, _, path, doc in rows[:max(0, IN_FLIGHT - flying.get(fleet, 0))]:
                # The id is saved first, so a receipt always finds its item.
                doc["xfers"] = doc["xfers"][-19:] + [uuid.uuid4().hex]
                write_private(path, json.dumps(doc) + "\n")
                try:
                    _send(doc)
                except (ValueError, relay.RelayError) as exc:
                    attempts = owner.get("attempts", 0)
                    owner.update(attempts=min(attempts + 1, 8), reason=reason_text(exc),
                                 next=now + min(RETRY_MAX, RETRY_SECONDS * 2 ** attempts))
                    break
        if json.dumps(owners, sort_keys=True) != before:
            _save("owners.json", owners)


def _send(doc):
    with tempfile.TemporaryDirectory(dir=str(root())) as stage:
        path = Path(stage) / files.INBOX_ITEM
        write_private(path, json.dumps({k: doc[k] for k in ("kind", "account", "item")}))
        files.send_file(SENDER, "%s@%s" % (files.INBOX_INTAKE, doc["to"]), [str(path)], xfer=doc["xfers"][-1])


# --- mail and chat: the owning fleet -----------------------------------------------------------------------------
def store(fleet, xfer, path):
    """Keep one received item until the next poll. The receipt goes out only after this returns."""
    folder = root() / "in" / fleet
    target = folder / ("%s.json" % xfer)
    try:
        with open(path, "rb") as stream:
            doc = _valid_item(json.loads(stream.read(files.INBOX_MAX_BYTES + 1)))
    except DAMAGE as exc:
        raise ValueError("invalid mail or chat item") from exc
    if not target.exists() and len(_paths("in", fleet)) >= RECEIVED_MAX:
        raise ValueError("the mail and chat backlog is full")
    item = {k: doc["item"][k] for k in FIELDS if k in doc["item"]}
    write_private(target, json.dumps({"kind": doc["kind"], "account": doc["account"], "item": item}) + "\n")


def sources(cfg):
    """relay-mail and relay-chat for `fleet inbox`, while routing is on or something received is still here."""
    found = {}
    if not root().is_dir() and not enabled():
        return found
    import fleet_inbox as inbox
    waiting = enabled() or any(root().glob("in/*/*.json")) or any(root().glob("kept/*.json"))
    for kind in KINDS:
        name = source_name(kind)
        if name in cfg and waiting:
            fault("name-" + name, "inbox.toml has its own source called %s, so received items of that kind wait. "
                  "Rename that source" % name)
        if name not in cfg and (waiting or os.path.exists(inbox.backlog_path(name))):
            found[name] = {"cmd": [], "list_cmd": None, "timeout": 0.0, "kind": kind, "possible_kinds": KINDS,
                           "relay": True}
    return found


class Received:
    """What waits for this fleet's INBOX as one kind. Files go away only after finish() knows the item is recorded."""

    def __init__(self, kind):
        self.items, self.files, self.closed = [], [], []
        with locked():
            for path in sorted(root().glob("in/*/*.json")) + _paths("kept"):
                kept = path.parent.name == "kept" and path.parent.parent == root()
                doc = _read(path, _valid_out if kept else _valid_item)
                if doc is None or doc["kind"] != kind:
                    continue
                if kept and _delivered(doc):
                    self.closed.append(path)  # the owner's receipt came after keep-here
                    continue
                key = item_key(kind, doc["account"], doc["item"]["id"])
                item = dict(doc["item"], id=shown_id(key, doc["item"]["id"], kept))
                if kept and doc.get("maybe"):
                    item["ownerMayHave"] = doc["to"]
                self.items.append(item)
                self.files.append((item["id"], path))

    def finish(self, recorded):
        for path in self.closed + [path for shown, path in self.files if shown in recorded]:
            with contextlib.suppress(FileNotFoundError):
                path.unlink()


# --- what waits for another fleet --------------------------------------------------------------------------------
def _intake():
    import fleet_live_nudge  # here, not at the top: it imports this module
    return fleet_live_nudge.live_intake()


def _out():
    """[(path, item)] another fleet has not confirmed. Needs locked()."""
    found = []
    for path in _paths("out"):
        doc = _read(path, _valid_out)
        if doc is not None and not (root() / "kept" / path.name).exists() and not _delivered(doc):
            found.append((path, doc))
    return found


def waiting(owners):
    """{fleet: {"calls", "items", "since", "reason"}}. Needs locked()."""
    found = {}

    def add(fleet, what, since, reason):
        row = found.setdefault(fleet, {"calls": 0, "items": 0, "since": since, "reason": reason})
        row[what] += 1
        if since < row["since"]:
            row["since"] = since
        row["reason"] = row["reason"] or reason

    if (Path(mesh.state_dir()) / "live-intake" / "meta").is_dir():
        for _, fleet, since, detail in _intake().waiting():
            add(fleet, "calls", since, detail and reason_text(detail))
    off = None if enabled() else "account routing is off here"
    for _, doc in _out():
        owner = _owner(owners, doc["to"])
        add(doc["to"], "items", max(doc["at"], owner.get("progress", 0)), off or owner.get("reason"))
    for row in found.values():
        row["reason"] = row["reason"] or "no answer yet"
    return found


def _utc(at):
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(at))


def _tell_decide(key, text):
    mesh.deliver(SENDER, mesh.desk_name(), text,
                 message_id="account-routing-" + hashlib.sha256(key.encode()).hexdigest()[:24])


def _tick_waiting():
    """One line to DECIDE when an owner takes nothing for a while, and one when it has everything."""
    if not root().is_dir() and not (Path(mesh.state_dir()) / "live-intake" / "meta").is_dir():
        return
    with locked():
        owners = _load("owners.json")
        now_waiting = waiting(owners)
        for fleet, row in now_waiting.items():
            owner = _owner(owners, fleet)
            if owner.get("told") or time.time() - row["since"] < WAIT_SECONDS:
                continue
            _tell_decide("waiting-%s-%s" % (fleet, row["since"]),
                         "ACCOUNT-ROUTE waiting %s calls=%d items=%d since=%s reason=%s. They are kept and tried again. "
                         "If that fleet is not coming back: fleet inbox routing keep-here %s" % (
                             fleet, row["calls"], row["items"], _utc(row["since"]), json.dumps(row["reason"]), fleet))
            owner["told"] = row["since"]
            _save("owners.json", owners)
        for fleet, owner in list(owners.items()):
            if isinstance(owner, dict) and owner.get("told") and fleet not in now_waiting:
                _tell_decide("arrived-%s-%s" % (fleet, owner["told"]),
                             "ACCOUNT-ROUTE arrived %s: everything that waited for it has arrived." % fleet)
                owner["told"] = None
                _save("owners.json", owners)


def keep_here(fleet):
    """Give what waits for a fleet to this fleet's INBOX. Returns (calls, items, items the owner may already have)."""
    calls = []
    if (Path(mesh.state_dir()) / "live-intake" / "meta").is_dir():
        calls = _intake().keep_here(fleet)
    items = maybe = 0
    with locked():
        for path, doc in _out():
            if doc["to"] != fleet:
                continue
            if doc["xfers"]:
                files.stop_transfer(doc["xfers"][-1], "kept on this fleet")
                if _delivered(doc):
                    continue  # its receipt came in just now
                last = files.transfer_state(doc["xfers"][-1]) or {}
                doc["maybe"] = bool(doc.get("maybe") or (last.get("wires") and not last.get("refused")))
            write_private(root() / "kept" / path.name, json.dumps(doc) + "\n")
            path.unlink()
            items += 1
            maybe += bool(doc.get("maybe"))
        owners = _load("owners.json")
        if owners.pop(fleet, None) is not None:
            _save("owners.json", owners)
    return calls, items, maybe


def status():
    on, damage = _switch()
    doc = {"enabled": on, "damaged": bool(damage), "accounts": [], "waiting": {}, "received": 0, "kept": 0}
    if root().is_dir():
        with locked():
            questions = _load("questions.json")
            doc["waiting"] = waiting(_load("owners.json"))
        doc["received"] = len(list(root().glob("in/*/*.json")))
        doc["kept"] = len(_paths("kept"))
        for row in questions.values():
            found = accounts.lookup(row["account"]) if row["account"] else {"status": "unreadable"}
            ask = row["asks"][-1]
            doc["accounts"].append({
                "ref": row["ref"], "account": row["account"], "source": row["source"], "lookup": found["status"],
                "owner": found.get("owner"), "call": ask.get("call"), "question": ask["state"],
                "answer": ask.get("choice"),
                "settled": found["status"] in ("local", "owner") or ask.get("choice") == "a"})
    for row in doc["waiting"].values():
        row["since"] = _utc(row["since"])
    return doc


USAGE = """fleet inbox routing status [--json]
    Whether account routing is on, the accounts DECIDE was asked about, and what waits for which fleet. No bodies.
fleet inbox routing keep-here FLEET
    Stop waiting for that fleet and give what waits to this fleet's INBOX. For the human's shell and DECIDE."""


def main(argv):
    if argv and argv[0] == "status" and argv[1:] in ([], ["--json"]):
        doc = status()
        if argv[1:]:
            print(json.dumps(doc))
            return 0
        print("account routing: %s" % ("on" if doc["enabled"] else "off (account-routing.json can't be read)"
                                       if doc["damaged"] else "off"))
        for row in doc["accounts"]:
            print("%s %s source=%s lookup=%s%s question=%s%s%s %s" % (
                row["ref"], row["account"] or "(no usable account)", row["source"], row["lookup"],
                " owner=%s" % row["owner"] if row["owner"] else "", row["question"],
                " call=%s" % row["call"] if row["call"] else "", " answer=%s" % row["answer"] if row["answer"] else "",
                "settled" if row["settled"] else "UNSETTLED, its items stay here"))
        for fleet, row in sorted(doc["waiting"].items()):
            print("waiting %s calls=%d items=%d since=%s reason=%s" % (
                fleet, row["calls"], row["items"], row["since"], json.dumps(row["reason"])))
        if doc["received"] or doc["kept"]:
            print("for the next `fleet inbox poll` here: received=%d kept-here=%d" % (doc["received"], doc["kept"]))
        return 0
    if len(argv) == 2 and argv[0] == "keep-here" and relay.FLEET_NAME.match(argv[1]):
        role = os.environ.get("FLEET_ROLE") or ""
        if role not in ("", "decide"):
            print("fleet inbox routing: role %s can't do this; only the human's shell and DECIDE can" % role,
                  file=sys.stderr)
            return 3
        fleet = argv[1]
        calls, items, maybe = keep_here(fleet)
        if not calls and not items:
            print("nothing waits for %s" % fleet)
            return 0
        print("kept here: calls=%d items=%d. INBOX gets the items at its next poll.%s" % (
            len(calls), items, " %s may already have %d of them; those are marked." % (fleet, maybe) if maybe else ""))
        for call_id in calls:
            print("call %s (%s may have part of it): fleet watch live-nudge follow %s" % (call_id, fleet, call_id))
        print("New items for an account that %s lists still go there." % fleet)
        return 0
    print(USAGE, file=sys.stderr)
    return 2

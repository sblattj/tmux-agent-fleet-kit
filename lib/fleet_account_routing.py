"""Send live calls, mail and chats to the fleet that owns the account they came in on (issue #495).

Off unless $FLEET_STATE/account-routing.json says {"enabled": true}. fleet_accounts.lookup is the only rule for who
owns an account, and the account is the one the source itself reports, never one found in a participant, a title or a
text. An item whose owner is not known stays here and DECIDE gets one question per account or source.

State, all private, in $FLEET_STATE/account-routing/: questions.json (what DECIDE was asked), holds.json (items whose
lookup is still incomplete), told.json (faults ROUTE has heard about), owners.json (what waits for which fleet), out/
(mail and chat until the owner has it), in/FLEET/ (received, until `fleet inbox poll` takes it), kept/ (given back to
this fleet with keep-here) and damaged/. One bad item, row or file never stops the others: what can't be read right
now is held and tried again, and what is damaged goes to damaged/ with its bytes and ROUTE hears once. settle() only
writes that state, so it is safe under another store's lock. tick() talks to the desks and runs after those locks are
released. The relay agent calls send_waiting().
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
NO_REASON = "not delivered yet"
DAMAGE = (ValueError, TypeError, KeyError, AttributeError, OverflowError, RecursionError)
TIME_MAX = 32503680000  # the year 3000
DEPTH_MAX = 8  # nested values in an item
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
    """A state file as a dict. A damaged file or row is set aside with its bytes kept, and the other rows go on.
    Needs locked()."""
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
        if not isinstance(doc, dict):
            raise ValueError("not an object")
    except DAMAGE:
        _set_aside(path)
        return {}
    bad = [key for key, row in doc.items() if not _valid_row(name, key, row)]
    for key in bad:
        text = json.dumps({key: doc.pop(key)})
        write_private(_damaged(name, text.encode("ascii")), text + "\n")
    if bad:
        _save(name, doc)
    return doc


def _number(value, top=TIME_MAX):
    return type(value) in (int, float) and 0 <= value <= top


def _valid_ask(ask):
    return (ask["problem"] in PROBLEMS and ask["state"] in ("new", "open", "closed", "answered")
            and (ask["state"] == "new" or re.fullmatch(r"Q\d+", ask["call"]) is not None)
            and ask.get("choice") in (None, "a", "b"))


def _valid_row(name, key, row):
    try:
        if name == "questions.json":
            return bool(isinstance(row["ref"], str) and isinstance(row["source"], str)
                        and (row["account"] is None or isinstance(row["account"], str))
                        and isinstance(row["asks"], list) and row["asks"] and all(map(_valid_ask, row["asks"])))
        if name == "owners.json":
            return bool(relay.FLEET_NAME.match(key) and type(row.get("attempts", 0)) is int
                        and _number(row.get("attempts", 0), 8) and _number(row.get("next", 0))
                        and _number(row.get("progress", 0)) and (row.get("told") is None or _number(row["told"]))
                        and isinstance(row.get("reason"), (str, type(None))))
        if name == "told.json":
            return isinstance(row["text"], str) and isinstance(row["sent"], bool)
        return _number(row)  # holds.json
    except DAMAGE:
        return False


def _damaged(name, data):
    return root() / "damaged" / ("%s-%s.json" % (name.replace(".json", ""), hashlib.sha256(data).hexdigest()[:12]))


def _set_aside(path):
    """Move a damaged file to damaged/. _tick_faults tells ROUTE about what it finds there. Needs locked()."""
    name = path.name if path.parent == root() else "%s-%s" % (path.parent.name, path.name)
    kept = _damaged(name, path.read_bytes())
    kept.parent.mkdir(mode=0o700, exist_ok=True)
    os.replace(path, kept)


def _each(what, rows, act):
    """act(row) for every row. One that fails is tried again on the next pass, and the others go on."""
    failed = []
    for row in rows:
        try:
            act(row)
        except Exception as exc:
            failed.append(type(exc).__name__)
    if failed:
        mesh.log("account-routing: %d %s will be tried again: %s" % (len(failed), what, ", ".join(sorted(set(failed)))))
    return len(failed)


# --- faults ROUTE hears about once -------------------------------------------------------------------------------
def _fault(key, text):
    """Record a fault for tick() to send. A record that can't be written never stops the caller. Needs locked()."""
    try:
        told = _load("told.json")
        if key not in told:
            told[key] = {"text": text, "sent": False}
            _save("told.json", told)
    except OSError as exc:
        mesh.log("account-routing: a fault could not be recorded: %s" % type(exc).__name__)


def fault(key, text):
    try:
        with locked():
            _fault(key, text)
    except OSError as exc:
        mesh.log("account-routing: a fault could not be recorded: %s" % type(exc).__name__)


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
    hold_key = hashlib.sha256(item.encode("utf-8", "surrogatepass")).hexdigest()
    if result["status"] in ("local", "owner"):
        _forget_hold(hold_key)
        return ("here", None) if result["status"] == "local" else ("away", result["owner"])
    with locked():
        questions = _load("questions.json")
        key, candidate, problem = _question_key(source, account, result)
        row = questions.get(key)
        if result["status"] == "incomplete" and row is None:
            holds = _load("holds.json")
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
    _forget_hold(hold_key)
    return "here", None


def _forget_hold(hold_key):
    """Only tidies up: a hold that stays behind runs out on its own."""
    with contextlib.suppress(OSError):
        with locked():
            holds = _load("holds.json")
            if holds.pop(hold_key, None) is not None:
                _save("holds.json", holds)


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
                if ask["state"] in ("new", "open") or (ask.get("choice") == "b" and not ask.get("routeTold"))]
    _each("question(s)", work, _tick_question)


def _tick_question(where):
    key, i = where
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
        for path in sorted((root() / "damaged").glob("*")):
            if "damaged-" + path.name not in told and not path.name.startswith(".tmp-"):
                told["damaged-" + path.name] = {"sent": False, "text": (
                    "something stored for account routing can't be used and is kept as account-routing/damaged/%s; "
                    "the rest goes on" % path.name)}

        def tell(key):
            if not told[key]["sent"]:
                _tell_route("fault-" + key, "ACCOUNT-ROUTE fault: %s" % told[key]["text"])
                told[key]["sent"] = True
                _save("told.json", told)

        _each("fault(s)", list(told), tell)


def tick():
    """Everything that talks to a desk. Never raises: a fault here holds and is tried again on the next pass."""
    def steps():
        on, damage = _switch()
        if not on and not damage and not root().is_dir():
            return
        # With the switch off again, what was already sent on can still be waiting, so that is still reported.
        _each("step(s)", (_tick_faults, _tick_questions, _tick_waiting) if on else (_tick_faults, _tick_waiting),
              lambda step: step())
    _each("pass(es)", (steps,), lambda step: step())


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


def _clean(value, depth=0):
    """Text another program can always write: half a character (a lone surrogate) becomes its escape."""
    if isinstance(value, str):
        return value.encode("utf-8", "backslashreplace").decode("utf-8")
    if depth >= DEPTH_MAX and isinstance(value, (dict, list)):
        raise ValueError("nested too deep")
    if isinstance(value, dict):
        return {_clean(k): _clean(v, depth + 1) for k, v in value.items()}
    return [_clean(v, depth + 1) for v in value] if isinstance(value, list) else value


def clean_item(item):
    """The fields of a mail or chat item that routing handles. Every item passes here once when it comes in, from an
    exporter or from another fleet."""
    return {k: _clean(item[k]) for k in FIELDS if k in item}


def _valid_item(doc):
    if not (isinstance(doc, dict) and doc.get("kind") in KINDS and isinstance(doc.get("item"), dict)
            and isinstance(doc["item"].get("id"), str) and doc["item"]["id"]
            and doc.get("account") is not None and accounts._normalize(doc["account"]) == doc["account"]):
        raise ValueError("invalid mail or chat item")
    return doc


def _read(path, check=_valid_item):
    """One stored item. None for one that can't be read right now, which stays for the next pass, and for a damaged
    one, which is set aside. Needs locked()."""
    try:
        with path.open("rb") as stream:
            data = stream.read(2 * files.INBOX_MAX_BYTES + 1)
        try:
            return check(json.loads(data))
        except DAMAGE:
            _set_aside(path)
    except FileNotFoundError:
        pass
    except OSError as exc:
        _fault("unreadable-" + type(exc).__name__, "a stored mail or chat item can't be read right now (%s). It is "
               "kept and tried again, the others go on, and `fleet inbox routing status` counts such items"
               % type(exc).__name__)
    return None


def _unreadable(paths):
    """How many of these stored items can't be read right now."""
    count = 0
    for path in paths:
        try:
            path.open("rb").close()
        except FileNotFoundError:
            pass
        except OSError:
            count += 1
    return count


def _paths(*where):
    return sorted(root().joinpath(*where).glob("*.json"))


# --- mail and chat: the reading fleet ----------------------------------------------------------------------------
class Reader:
    """Routes the new items of one polled source. Used under the inbox lock; `mark` False changes nothing."""

    def __init__(self, inbox, source, kind, mark):
        self.inbox, self.source, self.kind, self.mark = inbox, source, kind, mark
        self.seen = {}
        self.new = {k: [] for k in KINDS}

    def _handled(self, kind):
        if kind not in self.seen:
            self.seen[kind] = self.inbox.load_seen(source_name(kind))
        return self.seen[kind]

    def _enter(self, item):
        """(kind, account, key, cleaned item). The key is None without a usable account."""
        account, clean = accounts._normalize(item.get("account")), clean_item(item)
        kind = kind_of(self.kind, item)
        return kind, account, None if account is None else item_key(kind, account, clean["id"]), clean

    def note(self, item):
        """This fleet's INBOX has handled the item, so a copy from another fleet is not shown again. One that can't be
        noted now is noted at a later poll, when the exporter prints it again."""
        try:
            kind, _, key, clean = self._enter(item)
            shown = key and shown_id(key, clean["id"])
            if shown and shown not in self._handled(kind):
                self._handled(kind).add(shown)
                self.new[kind].append(shown)
        except (OSError, *DAMAGE):
            pass

    def route(self, item):
        """None: handle it here. "done": it is another fleet's, or already handled. "hold": look again next time."""
        try:
            kind, account, key, clean = self._enter(item)
        except DAMAGE:
            if self.mark:
                fault("item-" + self.source, "source %s has an item that can't be sent on, so it stays here; others "
                      "like it stay here too" % self.source)
            return None
        if key and shown_id(key, clean["id"]) in self._handled(kind):
            return "done"
        if not self.mark:
            return "done" if accounts.lookup(item.get("account"))["status"] == "owner" else None
        path = root() / "out" / ("%s.json" % key)
        if key and (path.exists() or (root() / "kept" / path.name).exists()):
            return "done"  # saved just before a crash
        where, owner = settle(self.source, item.get("account"), "%s:%s:%s" % (kind, self.source, clean["id"]))
        if where == "hold":
            return "hold"
        if where == "here":
            return None
        doc = {"kind": kind, "account": account, "item": clean}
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
    if not (relay.FLEET_NAME.match(doc["to"]) and _number(doc["at"]) and isinstance(doc["xfers"], list)
            and _number(doc.get("next", 0)) and type(doc.get("tries", 0)) is int and _number(doc.get("tries", 0), 8)
            and all(isinstance(x, str) and files.XFER.fullmatch(x) for x in doc["xfers"])):
        raise ValueError("invalid outgoing item")
    return doc


def _delivered(doc):
    return any((files.transfer_state(x) or {}).get("state") == "delivered" for x in doc["xfers"])


def _later(row, name, now):
    """Plan the next try of an item or an owner, each time twice as far off."""
    tries = row.get(name, 0)
    row.update({name: min(tries + 1, 8), "next": now + min(RETRY_MAX, RETRY_SECONDS * 2 ** tries)})


def _due(row, now):
    return not 0 < row.get("next", 0) - now <= RETRY_MAX  # further off than that: the clock was set back


def reason_text(detail):
    return next((text for part, text in REASONS if part in str(detail or "")), NO_REASON)


def send_waiting():
    """One pass over out/: close what has a receipt, plan a retry for what failed, start what is due."""
    on, now = enabled(), time.time()
    with locked():
        owners = _load("owners.json")
        before = json.dumps(owners, sort_keys=True)
        ready, flying, failed = {}, {}, set()

        def look(path):
            doc = _read(path, _valid_out)
            if doc is None:
                return
            fleet = doc["to"]
            if (root() / "kept" / path.name).exists():  # keep-here stopped before it removed this copy
                path.unlink()
                return
            owner = owners.setdefault(fleet, {})
            if _delivered(doc):
                path.unlink()
                owner.update(attempts=0, next=0, progress=now, reason=None)
                return
            last = (files.transfer_state(doc["xfers"][-1]) or {}) if doc["xfers"] else {}
            if last.get("state") in ("sending", "sent"):
                flying[fleet] = flying.get(fleet, 0) + 1
                return
            if last.get("state") == "failed" and doc.get("failed") != doc["xfers"][-1]:
                if last.get("refused") and "invalid mail or chat item" in str(last.get("detail")):
                    _set_aside(path)
                    return
                doc["failed"] = doc["xfers"][-1]
                doc["maybe"] = bool(doc.get("maybe") or (last.get("wires") and not last.get("refused")))
                reason = reason_text(last.get("detail"))
                alone = last.get("refused") and reason == NO_REASON  # refused for what it is: the others don't wait
                if alone:
                    _later(doc, "tries", now)
                write_private(path, json.dumps(doc) + "\n")
                owner["reason"] = reason
                if not alone:
                    failed.add(fleet)
            if _due(doc, now):
                ready.setdefault(fleet, []).append((len(doc["xfers"]), doc["at"], path, doc))

        def start(row):
            _, _, path, doc = row
            # The id is saved first, so a receipt always finds its item.
            doc["xfers"] = doc["xfers"][-19:] + [uuid.uuid4().hex]
            write_private(path, json.dumps(doc) + "\n")
            try:
                _send(doc)
            except Exception as exc:  # nothing has left this fleet, so only this item waits
                owners[doc["to"]]["reason"] = reason_text(exc)
                _later(doc, "tries", now)
                write_private(path, json.dumps(doc) + "\n")

        _each("outgoing item(s)", _paths("out"), look)
        for fleet in failed:
            _later(owners[fleet], "attempts", now)
        for fleet, rows in ready.items():
            if on and _due(owners[fleet], now):
                rows.sort(key=lambda row: row[:3])
                _each("outgoing item(s)", rows[:max(0, IN_FLIGHT - flying.get(fleet, 0))], start)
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
        item = clean_item(doc["item"])
    except DAMAGE as exc:
        raise ValueError("invalid mail or chat item") from exc
    if not target.exists() and len(_paths("in", fleet)) >= RECEIVED_MAX:
        raise ValueError("the mail and chat backlog is full")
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
        self.kind, self.items, self.files, self.closed = kind, [], [], []
        with locked():
            _each("received item(s)", sorted(root().glob("in/*/*.json")) + _paths("kept"), self._take)

    def _take(self, path):
        kept = path.parent == root() / "kept"
        doc = _read(path, _valid_out if kept else _valid_item)
        if doc is None or doc["kind"] != self.kind:
            return
        if kept and _delivered(doc):
            self.closed.append(path)  # the owner's receipt came after keep-here
            return
        key = item_key(self.kind, doc["account"], doc["item"]["id"])
        item = dict(doc["item"], id=shown_id(key, doc["item"]["id"], kept))
        if kept and doc.get("maybe"):
            item["ownerMayHave"] = doc["to"]
        self.items.append(item)
        self.files.append((item["id"], path))

    def finish(self, recorded):
        _each("handled item(s)", self.closed + [path for shown, path in self.files if shown in recorded],
              lambda path: path.unlink() if path.exists() else None)


# --- what waits for another fleet --------------------------------------------------------------------------------
def _intake():
    import fleet_live_nudge  # here, not at the top: it imports this module
    return fleet_live_nudge.live_intake()


def _out():
    """[(path, item)] another fleet has not confirmed. Needs locked()."""
    found = []
    for path in _paths("out"):
        doc = _read(path, _valid_out)
        if doc is None or (root() / "kept" / path.name).exists():
            continue
        try:
            if _delivered(doc):
                continue
        except OSError:
            pass  # its transfer record can't be read right now, so it still waits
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

    def calls(folder):
        if folder.is_dir():
            for _, fleet, since, detail in _intake().waiting():
                add(fleet, "calls", since, detail and reason_text(detail))

    _each("look(s) at waiting calls", [Path(mesh.state_dir()) / "live-intake" / "meta"], calls)
    off = None if enabled() else "account routing is off here"
    for _, doc in _out():
        owner = owners.get(doc["to"], {})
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

        def tell(fleet):
            owner, row = owners.setdefault(fleet, {}), now_waiting.get(fleet)
            if row and not owner.get("told") and time.time() - row["since"] >= WAIT_SECONDS:
                _tell_decide("waiting-%s-%s" % (fleet, row["since"]),
                             "ACCOUNT-ROUTE waiting %s calls=%d items=%d since=%s reason=%s. They are kept and tried "
                             "again. If that fleet is not coming back: fleet inbox routing keep-here %s" % (
                                 fleet, row["calls"], row["items"], _utc(row["since"]), json.dumps(row["reason"]),
                                 fleet))
                owner["told"] = row["since"]
                _save("owners.json", owners)
            elif not row and owner.get("told") and not held:
                _tell_decide("arrived-%s-%s" % (fleet, owner["told"]),
                             "ACCOUNT-ROUTE arrived %s: everything that waited for it has arrived." % fleet)
                owner["told"] = None
                _save("owners.json", owners)

        held = _unreadable(_paths("out"))  # one of these may still wait for a fleet, so nothing is called complete meanwhile
        _each("waiting line(s)", sorted({*owners, *now_waiting}), tell)


def keep_here(fleet):
    """Give what waits for a fleet to this fleet's INBOX. Returns (calls, items, items the owner may already have, what
    could not be taken back now)."""
    calls, counts, held = [], {"items": 0, "maybe": 0}, 0
    if (Path(mesh.state_dir()) / "live-intake" / "meta").is_dir():
        try:
            calls, held = _intake().keep_here(fleet)
        except Exception as exc:  # the items below are still taken back
            mesh.log("account-routing: waiting calls could not be taken back: %s" % type(exc).__name__)
            held = 1

    def keep(row):
        path, doc = row
        if doc["xfers"]:
            files.stop_transfer(doc["xfers"][-1], "kept on this fleet")
            if _delivered(doc):
                return  # its receipt came in just now
            last = files.transfer_state(doc["xfers"][-1]) or {}
            doc["maybe"] = bool(doc.get("maybe") or (last.get("wires") and not last.get("refused")))
        write_private(root() / "kept" / path.name, json.dumps(doc) + "\n")
        path.unlink()
        counts["items"] += 1
        counts["maybe"] += bool(doc.get("maybe"))

    with locked():
        held += _each("item(s)", [row for row in _out() if row[1]["to"] == fleet], keep) + _unreadable(_paths("out"))
        with contextlib.suppress(OSError):  # only tidies up: what was taken back is already safe
            owners = _load("owners.json")
            if owners.pop(fleet, None) is not None:
                _save("owners.json", owners)
    return calls, counts["items"], counts["maybe"], held


def status():
    """What can be shown. A part that can't be read is named in "problems" and leaves the others alone."""
    on, damage = _switch()
    doc = {"enabled": on, "damaged": bool(damage), "accounts": [], "waiting": {}, "received": 0, "kept": 0,
           "unreadable": 0, "problems": []}

    def part(what, read):
        try:
            return read()
        except Exception as exc:
            doc["problems"].append("%s can't be read right now (%s)" % (what, type(exc).__name__))
            return {}

    def load(name):
        with locked():
            return _load(name)

    def see_waiting(owners):
        with locked():
            return waiting(owners)

    def see_account(row):
        found = accounts.lookup(row["account"]) if row["account"] else {"status": "unreadable"}
        ask = row["asks"][-1]
        doc["accounts"].append({
            "ref": row["ref"], "account": row["account"], "source": row["source"], "lookup": found["status"],
            "owner": found.get("owner"), "call": ask.get("call"), "question": ask["state"], "answer": ask.get("choice"),
            "settled": found["status"] in ("local", "owner") or ask.get("choice") == "a"})

    if root().is_dir():
        owners = part("owners.json", lambda: load("owners.json"))
        doc["waiting"] = part("what waits for other fleets", lambda: see_waiting(owners))
        doc["received"] = len(list(root().glob("in/*/*.json")))
        doc["kept"] = len(_paths("kept"))
        doc["unreadable"] = _unreadable(_paths("out") + sorted(root().glob("in/*/*.json")) + _paths("kept"))
        for row in part("questions.json", lambda: load("questions.json")).values():
            part("account %s" % row["ref"], lambda: see_account(row))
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
        for text in doc["problems"]:
            print("problem: " + text)
        if doc["unreadable"]:
            print("stored items that can't be read right now: %d. They are kept and tried again" % doc["unreadable"])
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
        calls, items, maybe, held = keep_here(fleet)
        if held:
            print("%d stored item(s) or call(s) can't be read or moved right now. Run this again later." % held)
        if not calls and not items:
            if held:
                return 1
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

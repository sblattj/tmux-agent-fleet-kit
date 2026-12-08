"""Send live calls, mail and chats to the fleet that owns the account they came in on (issue #495).

Off unless $FLEET_STATE/account-routing.json says {"enabled": true}. fleet_accounts.lookup is the only rule for who
owns an account, and the account is the one the source itself reports, never one found in a participant, a title or a
text. An item whose owner is not known stays here and DECIDE gets one question per account or source.

State, all private, in $FLEET_STATE/account-routing/: questions.json (what DECIDE was asked), holds.json (items whose
lookup is still incomplete) and told.json (faults ROUTE has heard about). settle() only writes that state, so it is
safe under another store's lock. tick() talks to the desks and runs after those locks are released.
"""

import contextlib
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import tempfile
import time

import fleet_accounts as accounts
import fleet_mesh as mesh
import fleet_relay as relay

SENDER = "INBOX"
HOLD_SECONDS = 90  # a claim can lapse for about a minute after a short outage
HOLD_KEEP = 86400
STATE_MAX_BYTES = 4 << 20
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
    if not on and not damage:
        return
    for step in (_tick_faults, _tick_questions):
        if step is not _tick_faults and not on:
            continue
        try:
            step()
        except Exception as exc:
            mesh.log("account-routing: %s will be tried again: %s" % (step.__name__[6:], type(exc).__name__))

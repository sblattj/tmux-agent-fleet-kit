"""Send live calls, mail and chats to the fleet that owns the account they came in on (issue #495).

Off unless $FLEET_STATE/account-routing.json says {"enabled": true}. fleet_accounts.lookup is the only rule for who
owns an account, and the account is the one the source itself reports, never one found in a participant, a title or a
text. An item whose owner is not known stays here and DECIDE gets one question per account or source.

State, all private, in $FLEET_STATE/account-routing/: questions.json (what DECIDE was asked), holds.json (items whose
lookup is still incomplete), told.json (faults ROUTE has heard about), owners.json (what waits for which fleet), out/
(mail and chat until the owner has it), in/FLEET/ (received, until `fleet inbox poll` takes it), kept/ (given back to
this fleet with keep-here) and damaged/.

One rule for faults: if routing can't work for any reason, this fleet's own items are handled as if it were off, and
what is already saved for or from another fleet is held. So an item with a known owner needs none of the shared files.
One bad item, row or file never stops the others: what can't be read right now is held and tried again, what is damaged
or of the wrong type is set aside, and ROUTE hears once.

settle() only writes that state, so it is safe under another store's lock. tick() talks to the desks, holds no routing
lock while it does, and runs after those other locks are released. The relay agent calls send_waiting().
"""

import contextlib
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import stat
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
NOT_OURS = "this fleet does not list the account"
LOCK_SECONDS = float(os.environ["FLEET_ACCOUNT_ROUTING_LOCK_SECONDS"]) \
    if os.environ.get("FLEET_ACCOUNT_ROUTING_LOCK_SECONDS") else 10  # tests shorten it: FLEET_ACCOUNT_ROUTING_LOCK_SECONDS (issue #611)
LOCK_PAUSE = 30
WAIT_SECONDS = 120  # before DECIDE hears that an owner is not taking its items
RETRY_SECONDS, RETRY_MAX = 30, 3600
IN_FLIGHT = 3  # per owner; a receiver takes files.MAX_PARTIALS transfers per peer, calls included
RECEIVED_MAX = 1000  # per peer, waiting for this fleet's INBOX
STORE_MAX_BYTES = 256 << 20  # of mail and chat in out/, and in in/ for each peer
ID_MAX = 1024  # characters in an item id, which the seen lists keep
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
    ("takes no automatic forwarding", "it is a personal fleet that takes no automatic forwarding from this one"),  # #577
    ("backlog is full", "too much is already waiting there"),
    ("in flight", "too many transfers at once"),
    (NOT_OURS, "it does not list the account (any more)"),
    ("no answer", "no answer"),
    ("still misses", "no answer"),
    ("no longer a peer", "it is not in relay.json any more"),
    ("unknown fleet", "it is not in relay.json any more"),
    ("refused by the relay", "the relay refused it"),
)
NO_REASON = "not delivered yet"
ASIDE = ".damaged"
STATE_FILES = ("questions.json", "holds.json", "told.json", "owners.json")
DAMAGE = (ValueError, TypeError, KeyError, AttributeError, OverflowError, RecursionError)
TIME_MAX = 32503680000  # the year 3000
DEPTH_MAX = 8  # nested values in a field of an item
JSON_TOKEN = re.compile(r'\\.|["\[\]{}]', re.S)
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
    for label in relay.relays():
        with relay.on_relay(label):
            try:
                if relay.load_config()["peers"]:
                    return True
            except (OSError, ValueError, RecursionError):
                return True
    return False


_lock_failed = [None]  # when this process last gave up on the lock


@contextlib.contextmanager
def locked():
    """One process at a time changes the routing state. The lock is on the folder itself, so no lock file can break. It
    gives up after a while, and then at once for some time, so that a stuck process never stops this fleet's items."""
    root().mkdir(parents=True, mode=0o700, exist_ok=True)
    fd = os.open(str(root()), os.O_RDONLY)
    try:
        end = time.monotonic() + LOCK_SECONDS
        if _lock_failed[0] is not None and time.monotonic() - _lock_failed[0] < LOCK_PAUSE:
            end = 0
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() >= end:
                    if end:
                        _lock_failed[0] = time.monotonic()
                    raise TimeoutError("account routing is busy")
                time.sleep(0.02)
        _lock_failed[0] = None
        yield
    finally:
        os.close(fd)


_logged = {}


def _log(text):
    """One line per text in ten minutes, however many items meet the same fault."""
    if time.monotonic() - _logged.get(text, -600) >= 600:
        _logged[text] = time.monotonic()
        mesh.log("account-routing: " + text)


def _bytes(path, limit):
    """A stored file. Anything but a regular file counts as a directory."""
    if not stat.S_ISREG(os.stat(str(path)).st_mode):
        raise IsADirectoryError(str(path))
    with open(str(path), "rb") as stream:
        return stream.read(limit)


def _there(path):
    try:
        return stat.S_ISREG(os.lstat(str(path)).st_mode)
    except (FileNotFoundError, NotADirectoryError):
        return False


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
        data = _bytes(path, STATE_MAX_BYTES + 1)
    except FileNotFoundError:
        return {}
    except IsADirectoryError:
        _set_aside(path)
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
        _aside(path, text.encode("ascii"), lambda kept: write_private(kept, text + "\n"))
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
            return bool(relay.is_ref(key) and type(row.get("attempts", 0)) is int
                        and _number(row.get("attempts", 0), 8) and _number(row.get("next", 0))
                        and _number(row.get("progress", 0)) and (row.get("told") is None or _number(row["told"]))
                        and isinstance(row.get("reason"), (str, type(None))))
        if name == "told.json":
            return isinstance(row["text"], str) and isinstance(row["sent"], bool)
        return _number(row)  # holds.json
    except DAMAGE:
        return False


def _aside(path, data, move):
    """Run move() to a name in damaged/, or beside the file when damaged/ can't be used. _tick_faults finds both."""
    name = path.name if path.parent == root() else "%s-%s" % (path.parent.name, path.name)
    name = "%s-%s" % (name.replace(".json", ""), hashlib.sha256(data).hexdigest()[:12])
    folder = root() / "damaged"
    try:
        folder.mkdir(mode=0o700, exist_ok=True)
        move(folder / (name + ".json"))
    except OSError:
        move(path.with_name(name + ASIDE))


def _set_aside(path):
    """Move a damaged file, or a thing of the wrong type, out of the way. Needs locked()."""
    try:
        data = _bytes(path, 2 * files.INBOX_MAX_BYTES + 1)
        if len(data) > 2 * files.INBOX_MAX_BYTES:
            data = secrets.token_bytes(8)
    except OSError:
        data = secrets.token_bytes(8)
    _aside(path, data, lambda kept: os.replace(str(path), str(kept)))


def _names(*where):
    try:
        return sorted(os.listdir(str(root().joinpath(*where))))
    except FileNotFoundError:
        return []


def _paths(*where):
    """The .json files of one folder. A folder that can't be listed raises, so it never looks empty."""
    return [root().joinpath(*where, name) for name in _names(*where) if name.endswith(".json")]


def _peers():
    return [name for name in _names("in") if relay.is_ref(name)]


def _incoming(failed=None):
    """What was received from every peer. A peer's folder that can't be listed leaves the others alone."""
    found = []
    count = _each("peer folder(s)", _peers(), lambda name: found.extend(_paths("in", name)))
    if failed is not None and count:
        failed.append(count)
    return found


def _each(what, rows, act):
    """act(row) for every row. One that fails is tried again on the next pass, and the others go on."""
    failed = []
    for row in rows:
        try:
            act(row)
        except Exception as exc:
            failed.append(type(exc).__name__)
    if failed:
        _log("%d %s will be tried again: %s" % (len(failed), what, ", ".join(sorted(set(failed)))))
    return len(failed)


# --- faults ROUTE hears about once -------------------------------------------------------------------------------
def _fault(key, text):
    """Record a fault for tick() to send. A record that can't be written never stops the caller. Needs locked()."""
    try:
        told = _load("told.json")
        if key not in told:
            told[key] = {"text": text, "sent": False}
            _save("told.json", told)
    except Exception as exc:
        _log("a fault could not be recorded: %s" % type(exc).__name__)


def fault(key, text):
    try:
        with locked():
            _fault(key, text)
    except Exception as exc:
        _log("a fault could not be recorded: %s" % type(exc).__name__)


def _troubles():
    """{name: what is wrong} for each shared part that can't be used right now. Looks only, and needs no lock."""
    found = {}

    def look(name, folder=True):
        path = root() / name if name else root()
        label = "account-routing" + ("/" + name if name else "")
        try:
            mode = os.stat(str(path)).st_mode
            if folder and not stat.S_ISDIR(mode):
                found[name] = "%s is not a folder" % label
            elif not folder and not stat.S_ISREG(mode):
                found[name] = "%s is not a file" % label
            elif not os.access(str(path), os.R_OK | os.W_OK | os.X_OK if folder else os.R_OK):
                found[name] = "%s can't be %s" % (label, "read and written" if folder else "read")
        except FileNotFoundError:
            pass
        except OSError as exc:
            found[name] = "%s can't be reached (%s)" % (label, type(exc).__name__)

    look("")
    if "" in found:
        return found  # everything below it fails for the same reason
    for name in STATE_FILES:
        look(name, folder=False)
    for name in ("out", "in", "kept", "damaged"):
        look(name)
    if "in" not in found:
        for name in _peers():
            look("in/" + name)
    if "out" not in found and _size(_paths("out")) >= STORE_MAX_BYTES:
        found["full"] = ("account-routing/out is full (%d MiB), so new items for other fleets wait at their source"
                         % (STORE_MAX_BYTES >> 20))
    return found


# --- who gets an item --------------------------------------------------------------------------------------------
def _question_key(source, account, result):
    candidate = accounts._normalize(account)
    if candidate is None:
        return "source:" + source, None, "account"
    if result["status"] == "unreadable":
        return "settings", None, "settings"
    return "account:" + candidate, candidate, "conflict" if result["status"] == "conflict" else "owner"


def settle(source, account, item, started=None):
    """Who gets a new item: ("here", None), ("away", FLEET) or ("hold", None). FLEET is a stored ref, FLEET:LABEL for a
    peer on a further relay (#888). The caller saves the result before
    anything acts on the item and never asks again for it. `item` names the item in the hold record only."""
    try:
        result = accounts.lookup(account)
        if result["status"] in ("local", "owner"):  # needs no shared file
            return ("here", None) if result["status"] == "local" else ("away", result["owner"])
        with locked():
            return _settle_unsure(source, account, item, started, result)
    except Exception as exc:
        _log("the routing state can't be used, so items without a known owner stay here: %s" % type(exc).__name__)
        return "here", None


def _settle_unsure(source, account, item, started, result):
    now = time.time()
    hold_key = hashlib.sha256(item.encode("utf-8", "surrogatepass")).hexdigest()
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
                holds = {k: v for k, v in holds.items() if 0 <= now - v <= HOLD_KEEP}
                holds[hold_key] = first
                _save("holds.json", holds)
            return "hold", None
    if row is None:
        row = questions[key] = {"ref": _reference(questions), "account": candidate, "source": source, "asks": []}
    # A new question for a known account only when it turns out that two fleets list it.
    if not row["asks"] or (problem == "conflict" and all(ask["problem"] != "conflict" for ask in row["asks"])):
        row["asks"].append({"problem": problem, "state": "new", "at": mesh.now()})
        _save("questions.json", questions)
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
        if (row.get("source") == "inbox" and question.startswith("Account %s " % ref) and problem_text in question
                and not mesh.answer_changed(row)):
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
    call = mesh.effective_answer_row(mesh.get_decision(ask["call"]))
    if call is None or call.get("status") in ("open", "tabled"):
        return False
    check = mesh.check_answer(call)
    if check.wait:
        return False  # just answered: its log line isn't there yet, so the next pass looks again
    ask["state"] = "closed"  # no actionable answer
    ask.pop("choice", None)
    if call.get("status") == "answered" and call.get("answerAmendment"):
        ask["state"] = "new"  # a changed answer decides nothing: the next pass opens a new call
        return True
    if call.get("status") == "answered" and not check.ok:
        print("WARN %s: %s" % (ask["call"], W.refused(check)))
    elif check.ok:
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
        row = _load("questions.json").get(key)
    if row is None or i >= len(row["asks"]):
        return
    ask = row["asks"][i]

    def keep():
        with locked():
            questions = _load("questions.json")
            if questions.get(key, {}).get("ref") == row["ref"]:
                questions[key]["asks"][i] = ask  # settle() only adds asks, so this one is still ours
                _save("questions.json", questions)

    if ask["state"] == "new":
        ask["call"] = _ask(row, ask)
        ask["state"] = "open"
        keep()
    if ask["state"] == "open" and _read_answer(ask):
        keep()
    if ask.get("choice") == "b" and not ask.get("routeTold"):
        # A retry can have inherited an answer from before a withdrawal.
        if not _read_answer(ask) or ask.get("choice") != "b":
            keep()
            return
        _tell_route("owner-%s-%d" % (row["ref"], i),
                    "ACCOUNT-ROUTE owner %s: the human says another fleet owns this account. Its items move once that "
                    "fleet adds the account to its own list (`fleet inbox routing status` here shows which account it "
                    "is)." % row["ref"])
        ask["routeTold"] = True
        keep()


def _tidy():
    """Set aside what is damaged or of the wrong kind, whether or not an item needs it now. Needs locked()."""
    def check(path):
        if os.path.lexists(str(path)) and not os.path.isdir(str(path)):
            _set_aside(path)

    _each("folder(s)", [root() / name for name in ("damaged", "out", "in", "kept")], check)
    _each("folder(s)", [root() / "in" / name for name in _peers()], check)
    _each("state file(s)", STATE_FILES, _load)


def _set_aside_files():
    """Everything in damaged/, and what had to stay beside its old place."""
    found = [root() / "damaged" / name for name in _names("damaged") if not name.startswith(".tmp-")]
    for where in [(), ("out",), ("in",), ("kept",)] + [("in", name) for name in _peers()]:
        with contextlib.suppress(OSError):
            found += [root().joinpath(*where, name) for name in _names(*where) if name.endswith(ASIDE)]
    return found


def _tick_faults():
    damage = _switch()[1]
    if damage:
        fault("switch-" + damage, "account-routing.json can't be read, so nothing new is routed and items stay here")
    if not root().is_dir():
        return
    with locked():
        _tidy()
        told = _load("told.json")
        for path in _set_aside_files():
            told.setdefault("damaged-" + path.name, {"sent": False, "text": (
                "something stored for account routing can't be used and is kept as account-routing/%s; the rest goes on"
                % path.relative_to(root()))})

    def tell(key):
        _tell_route("fault-" + key, "ACCOUNT-ROUTE fault: %s" % told[key]["text"])
        with locked():
            now_told = _load("told.json")
            now_told[key] = dict(told[key], sent=True)
            _save("told.json", now_told)

    _each("fault(s)", [key for key in told if not told[key]["sent"]], tell)


def _trouble_path():
    return Path(mesh.state_dir()) / "account-routing-trouble.json"  # not in the folder that may be the broken part


def _tick_troubles():
    """ROUTE hears once each time a shared part breaks, also when nothing can be saved in the routing folder."""
    found, now = _troubles(), time.time()
    try:
        before = json.loads(_bytes(_trouble_path(), STATE_MAX_BYTES))
        before = {k: v for k, v in before.items() if _number(v)}
    except (OSError, *DAMAGE):
        before = {}
    since = {key: before.get(key, now) for key in found}
    saved = True
    if since != before:
        try:
            write_private(_trouble_path(), json.dumps(since) + "\n")
        except OSError as exc:
            saved = False
            _log("a fault could not be recorded: %s" % type(exc).__name__)

    def tell(key):
        _log(found[key])
        # The same id on every pass, so ROUTE gets one row.
        _tell_route("trouble-%s-%s" % (key, since[key] if saved else ""),
                    "ACCOUNT-ROUTE fault: %s. This fleet's own items are handled here meanwhile, and what is saved for "
                    "or from other fleets waits. `fleet inbox routing status` shows when it works again" % found[key])

    _each("fault(s)", sorted(found), tell)


@contextlib.contextmanager
def _talking():
    """True for the one process that may talk to the desks, so two never ask the same thing. The others don't wait:
    their next pass finds what is left. The lock is on the state folder, which nothing else locks."""
    fd = os.open(mesh.state_dir(), os.O_RDONLY)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            yield False
        else:
            yield True
    finally:
        os.close(fd)


_calls_looked = [None]


def _forwarded_call_waits():
    """For a fleet that never used routing: a call sent on with `ingest --to` waits too long. Looks once a minute."""
    if not _calls_folder().is_dir():
        return False
    if _calls_looked[0] is not None and time.monotonic() - _calls_looked[0] < 60:
        return False
    _calls_looked[0] = time.monotonic()
    return any(time.time() - since >= WAIT_SECONDS for _, _, since, _ in _intake().waiting())


def tick():
    """Everything that talks to a desk. Never raises: a fault here holds and is tried again on the next pass. No
    routing lock is held while a desk is told something."""
    def steps():
        on, damage = _switch()
        if not on and not damage and not os.path.lexists(str(root())) and not _forwarded_call_waits():
            return
        # With the switch off again, what was already sent on can still be waiting, so that is still reported.
        # What _tick_faults can set aside is no trouble any more, so ROUTE hears of it once.
        todo = [_tick_faults, _tick_troubles, _tick_waiting]
        if on:
            todo.insert(2, _tick_questions)
        with _talking() as mine:
            if mine:
                _each("step(s)", todo, lambda step: step())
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


def same_copy(shown, clean):
    """The entry in a seen list that says: handled, with exactly these fields."""
    text = json.dumps(clean, sort_keys=True)
    return "%s=%s" % (shown, hashlib.sha256(text.encode("ascii")).hexdigest()[:32])


def _short_int(text):
    if len(text) > 20:
        raise ValueError("number too long")
    return int(text)


def _parse(data):
    """json.loads for an item, with limits that don't depend on the Python version."""
    text = data.decode("utf-8")
    depth, quoted = 0, False
    for found in JSON_TOKEN.finditer(text):
        token = found.group()
        if token == '"':
            quoted = not quoted
        elif not quoted and token in "[{":
            depth += 1
            if depth > DEPTH_MAX + 2:  # the document and the item around a field
                raise ValueError("nested too deep")
        elif not quoted and token in "]}":
            depth -= 1
    return json.loads(text, parse_int=_short_int)


def _clean(value, depth=0):
    """Text another program can always write: half a character (a lone surrogate) becomes its escape."""
    if isinstance(value, str):
        return value.encode("utf-8", "backslashreplace").decode("utf-8")
    if type(value) is int and abs(value) >= 10 ** 19:
        raise ValueError("number too long")  # _parse would not read it back
    if depth >= DEPTH_MAX and isinstance(value, (dict, list)):
        raise ValueError("nested too deep")
    if isinstance(value, dict):
        return {_clean(k): _clean(v, depth + 1) for k, v in value.items()}
    return [_clean(v, depth + 1) for v in value] if isinstance(value, list) else value


def clean_item(item):
    """The fields of a mail or chat item that routing handles. Every item passes here once when it comes in, from an
    exporter or from another fleet."""
    clean = {k: _clean(item[k]) for k in FIELDS if k in item}
    if len(clean["id"]) > ID_MAX:
        raise ValueError("id too long")
    return clean


def _valid_item(doc):
    if not (isinstance(doc, dict) and doc.get("kind") in KINDS and isinstance(doc.get("item"), dict)
            and isinstance(doc["item"].get("id"), str) and 0 < len(doc["item"]["id"]) <= ID_MAX
            and doc.get("account") is not None and accounts._normalize(doc["account"]) == doc["account"]):
        raise ValueError("invalid mail or chat item")
    return doc


def _read(path, check=_valid_item, touch=True):
    """One stored item. None for one that can't be read right now, which stays for the next pass, and for a damaged
    one, which is set aside. touch False (a preview, issue #819) sets nothing aside and records no fault: it only
    reads. Needs locked()."""
    try:
        try:
            return check(_parse(_bytes(path, 2 * files.INBOX_MAX_BYTES + 1)))
        except (IsADirectoryError, *DAMAGE):
            if touch:
                _set_aside(path)
    except FileNotFoundError:
        pass
    except OSError as exc:
        if touch:
            _fault("unreadable-" + type(exc).__name__, "a stored mail or chat item can't be read right now (%s). It is "
                   "kept and tried again, the others go on, and `fleet inbox routing status` counts such items"
                   % type(exc).__name__)
    return None


def _unreadable(paths):
    """How many of these stored items can't be read right now."""
    count = 0
    for path in paths:
        try:
            _bytes(path, 0)
        except FileNotFoundError:
            pass
        except OSError:
            count += 1
    return count


def _size(paths):
    total = 0
    for path in paths:
        with contextlib.suppress(FileNotFoundError):
            total += path.stat().st_size
    return total


# --- mail and chat: the reading fleet ----------------------------------------------------------------------------
class Reader:
    """Routes the new items of one polled source. Used under the inbox lock; `mark` False changes nothing."""

    def __init__(self, inbox, source, kind, mark):
        self.inbox, self.source, self.kind, self.mark = inbox, source, kind, mark
        self.seen = {}
        self.new = {k: [] for k in KINDS}
        self.stored = None  # bytes in out/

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
                for entry in (shown, same_copy(shown, clean)):
                    self._handled(kind).add(entry)
                    self.new[kind].append(entry)
        except Exception as exc:
            if not isinstance(exc, DAMAGE):
                _log("an item could not be noted as handled: %s" % type(exc).__name__)

    def _before(self, kind, key, clean):
        """The item was handled in an earlier poll. A copy from another fleet counts only if it was the same in every
        field, so nobody can hide this fleet's own item by sending another one under its id."""
        try:
            if same_copy(shown_id(key, clean["id"]), clean) in self._handled(kind):
                return True
            # Saved just before a crash.
            return self.mark and any(_there(root() / where / ("%s.json" % key)) for where in ("out", "kept"))
        except Exception as exc:
            _log("what was handled before can't be read, so items are handled again: %s" % type(exc).__name__)
            return False

    def route(self, item):
        """None: handle it here. "done": it is another fleet's, or already handled. "hold": look again next time. An
        error means that another fleet's item could not be saved, so only that item waits."""
        try:
            kind, account, key, clean = self._enter(item)
        except DAMAGE:
            if self.mark:
                fault("item-" + self.source, "source %s has an item that can't be sent on, so it stays here; others "
                      "like it stay here too" % self.source)
            return None
        if key and self._before(kind, key, clean):
            return "done"
        if not self.mark:
            return "done" if accounts.lookup(item.get("account"))["status"] == "owner" else None
        where, owner = settle(self.source, item.get("account"), "%s:%s:%s" % (kind, self.source, clean["id"]))
        if where == "hold":
            return "hold"
        if where == "here":
            return None
        doc = {"kind": kind, "account": account, "item": clean}
        if len(json.dumps(doc)) > files.INBOX_MAX_BYTES:
            fault("big-" + key, "an item for %s is too big to send, so it stays here" % owner)
            return None
        if self.stored is None:
            self.stored = _size(_paths("out"))
        if self.stored >= STORE_MAX_BYTES:
            return "hold"  # _troubles() says so
        text = json.dumps(dict(doc, to=owner, at=time.time(), xfers=[])) + "\n"
        write_private(root() / "out" / ("%s.json" % key), text)
        self.stored += len(text)
        return "done"

    def save(self):
        for kind, ids in self.new.items():
            self.inbox.mark_seen(source_name(kind), ids)


# Refused for what the item itself is, so only that item waits longer.
ALONE = (NO_REASON, dict(REASONS)[NOT_OURS])


def _valid_out(doc):
    _valid_item(doc)
    if not (relay.is_ref(doc["to"]) and _number(doc["at"]) and isinstance(doc["xfers"], list)
            and _number(doc.get("next", 0)) and type(doc.get("tries", 0)) is int and _number(doc.get("tries", 0), 8)
            and doc.get("reason") in (None, *ALONE)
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
    """One pass over out/ for the current relay's peers: close what has a receipt, plan a retry for what failed, start
    what is due."""
    on, now = enabled(), time.time()
    with locked():
        owners = _load("owners.json")
        before = json.dumps(owners, sort_keys=True)
        ready, flying, failed = {}, {}, {}

        def look(path):
            doc = _read(path, _valid_out)
            if doc is None:
                return
            fleet = doc["to"]
            if relay.split_ref(fleet)[1] != relay.relay_label():
                return  # another relay's item: that relay's agent sends it, and only there (#888)
            if _there(root() / "kept" / path.name):  # keep-here stopped before it removed this copy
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
                doc.pop("reason", None)
                if last.get("refused") and reason in ALONE:
                    doc["reason"] = reason
                    _later(doc, "tries", now)
                else:
                    failed[fleet] = reason
                write_private(path, json.dumps(doc) + "\n")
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
        for fleet, reason in failed.items():  # after the loop, so a receipt in the same pass doesn't hide it
            owners[fleet]["reason"] = reason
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
        files.send_file(SENDER, "%s@%s" % (files.INBOX_INTAKE, relay.exact(doc["to"])), [str(path)],
                        xfer=doc["xfers"][-1])


# --- mail and chat: the owning fleet -----------------------------------------------------------------------------
def store(fleet, xfer, path):
    """Keep one received item until the next poll. The receipt goes out only after this returns."""
    target = root() / "in" / fleet / ("%s.json" % xfer)
    with open(path, "rb") as stream:
        data = stream.read(files.INBOX_MAX_BYTES + 1)
    try:
        doc = _valid_item(_parse(data))
        text = json.dumps({"kind": doc["kind"], "account": doc["account"], "item": clean_item(doc["item"])}) + "\n"
    except MemoryError:
        raise
    except Exception as exc:  # whatever an item causes refuses that item; only a fault of this fleet's own holds it
        raise ValueError("invalid mail or chat item") from exc
    if not _there(target):
        try:
            ours = accounts._read_local() or ()
        except (accounts.SettingsError, OSError):
            ours = ()
        if doc["account"] not in ours:
            raise ValueError(NOT_OURS)
        paths = _paths("in", fleet)
        if len(paths) >= RECEIVED_MAX or _size(paths) >= STORE_MAX_BYTES:
            raise ValueError("the mail and chat backlog is full")
    write_private(target, text)


def sources(cfg):
    """relay-mail and relay-chat for `fleet inbox`, while routing is on or something received is still here."""
    found = {}
    if not root().is_dir() and not enabled():
        return found
    import fleet_inbox as inbox
    try:
        waiting = enabled() or bool(_incoming() or _paths("kept"))
    except OSError:
        waiting = True  # something may be there; Received says what is wrong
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

    def __init__(self, kind, mark=True):
        """mark False (`fleet inbox poll --no-mark`, issue #819): read only, nothing damaged is set aside."""
        self.kind, self.items, self.files, self.closed, self.copies, self.mark = kind, [], [], [], {}, mark
        with locked():
            _each("received item(s)", _incoming() + _paths("kept"), self._take)

    def _take(self, path):
        kept = path.parent == root() / "kept"
        doc = _read(path, _valid_out if kept else _valid_item, self.mark)
        if doc is None or doc["kind"] != self.kind:
            return
        if kept and _delivered(doc):
            self.closed.append(path)  # the owner's receipt came after keep-here
            return
        key = item_key(self.kind, doc["account"], doc["item"]["id"])
        item = dict(doc["item"], id=shown_id(key, doc["item"]["id"], kept))
        if kept and doc.get("maybe"):
            item["ownerMayHave"] = doc["to"]
        if not kept:
            self.copies[item["id"]] = same_copy(item["id"], doc["item"])
        self.items.append(item)
        self.files.append((item["id"], path))

    def finish(self, inbox, name):
        recorded = inbox.load_seen(name)
        # This fleet's own copy is left out later only if it is the same as the one shown here.
        inbox.mark_seen(name, [copy for shown, copy in self.copies.items()
                               if shown in recorded and copy not in recorded])
        _each("handled item(s)", self.closed + [path for shown, path in self.files if shown in recorded],
              lambda path: path.unlink() if _there(path) else None)


# --- what waits for another fleet --------------------------------------------------------------------------------
def _nudge():
    import fleet_live_nudge  # here, not at the top: it imports this module
    return fleet_live_nudge


def _intake():
    return _nudge().live_intake()


def _calls_folder():
    return Path(mesh.state_dir()) / "live-intake" / "meta"


def _out():
    """[(path, item)] another fleet has not confirmed. Needs locked()."""
    found = []
    for path in _paths("out"):
        doc = _read(path, _valid_out)
        if doc is None:
            continue
        try:
            if _there(root() / "kept" / path.name) or _delivered(doc):
                continue
        except OSError:
            pass  # one of these can't be read right now, so it still waits
        found.append((path, doc))
    return found


def waiting(owners):
    """({fleet: {"calls", "items", "since", "reason"}}, how much can't be read right now and may wait too). Needs
    locked()."""
    found, unsure = {}, []

    def add(fleet, what, since, reason):
        row = found.setdefault(fleet, {"calls": 0, "items": 0, "since": since, "reason": reason})
        row[what] += 1
        if since < row["since"]:
            row["since"] = since
        row["reason"] = row["reason"] or reason

    def calls():
        if _calls_folder().is_dir():
            for _, fleet, since, detail in _intake().waiting():
                add(fleet, "calls", since, detail and reason_text(detail))
            unsure.append(_unreadable(sorted(_calls_folder().glob("*.json"))))

    def items():
        off = None if enabled() else "account routing is off here"
        for _, doc in _out():
            owner = owners.get(doc["to"], {})
            # One that is refused for itself has waited since it was saved, whatever else has arrived meanwhile.
            since = doc["at"] if doc.get("reason") else max(doc["at"], owner.get("progress", 0))
            add(doc["to"], "items", since, off or doc.get("reason") or owner.get("reason"))
        unsure.append(_unreadable(_paths("out")))

    unsure.append(_each("look(s) at what waits", (calls, items), lambda look: look()))
    for row in found.values():
        row["reason"] = row["reason"] or "no answer yet"
    return found, sum(unsure)


def _utc(at):
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(at))


def _tell_decide(key, text):
    mesh.deliver(SENDER, mesh.desk_name(), text,
                 message_id="account-routing-" + hashlib.sha256(key.encode()).hexdigest()[:24])


def _tick_waiting():
    """One line to DECIDE when an owner takes nothing for a while, and one when it has everything."""
    with locked():
        owners = _load("owners.json")
        now_waiting, unsure = waiting(owners)

    def keep(fleet, told):
        with locked():
            rows = _load("owners.json")  # send_waiting() may have changed the rest of the row
            rows.setdefault(fleet, {})["told"] = told
            _save("owners.json", rows)

    def tell(fleet):
        told, row = owners.get(fleet, {}).get("told"), now_waiting.get(fleet)
        if row and not told and time.time() - row["since"] >= WAIT_SECONDS:
            _tell_decide("waiting-%s-%s" % (fleet, row["since"]),
                         "ACCOUNT-ROUTE waiting %s calls=%d items=%d since=%s reason=%s. They are kept and tried "
                         "again. If that fleet is not coming back: fleet inbox routing keep-here %s" % (
                             fleet, row["calls"], row["items"], _utc(row["since"]), json.dumps(row["reason"]), fleet))
            keep(fleet, row["since"])
        elif not row and told and not unsure:  # what can't be read may still wait, so nothing is called complete
            _tell_decide("arrived-%s-%s" % (fleet, told),
                         "ACCOUNT-ROUTE arrived %s: everything that waited for it has arrived." % fleet)
            keep(fleet, None)

    _each("waiting line(s)", sorted({*owners, *now_waiting}), tell)


def keep_here(fleet):
    """Give what waits for a fleet to this fleet's INBOX. Returns (calls, items, items the owner may already have, what
    could not be taken back now)."""
    calls, counts, held = [], {"items": 0, "maybe": 0}, 0
    if _calls_folder().is_dir():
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

    try:
        with relay.on_ref(fleet), locked():  # its transfers are on that peer's relay
            held += _each("item(s)", [row for row in _out() if row[1]["to"] == fleet], keep)
            held += _unreadable(_paths("out"))
            with contextlib.suppress(OSError):  # only tidies up: what was taken back is already safe
                owners = _load("owners.json")
                if owners.pop(fleet, None) is not None:
                    _save("owners.json", owners)
    except OSError as exc:
        _log("waiting items could not be taken back: %s" % type(exc).__name__)
        held += 1
    return calls, counts["items"], counts["maybe"], held


def status():
    """What can be shown. A part that can't be read is named in "problems" and leaves the others alone."""
    on, damage = _switch()
    doc = {"enabled": on, "damaged": bool(damage), "routed": {}, "accounts": [], "waiting": {}, "received": 0,
           "kept": 0, "unreadable": 0, "unsettledCalls": 0, "heardUnsettled": 0, "problems": []}

    def part(what, read, empty=()):
        try:
            return read()
        except Exception as exc:
            doc["problems"].append("%s can't be read right now (%s)" % (what, type(exc).__name__))
            return empty

    def load(name):
        with locked():
            return _load(name)

    def see_waiting():
        with locked():
            return waiting(_load("owners.json"))[0]

    def see_stored():
        received, kept = _incoming(), _paths("kept")
        doc.update(received=len(received), kept=len(kept))
        doc["unreadable"] = _unreadable(_paths("out") + received + kept)

    def see_account(row):
        found = accounts.lookup(row["account"]) if row["account"] else {"status": "unreadable"}
        ask = dict(row["asks"][-1])
        if ask.get("choice"):
            try:
                if not _read_answer(ask):
                    ask.pop("choice", None)
            except OSError:
                ask.pop("choice", None)
        doc["accounts"].append({
            "ref": row["ref"], "account": row["account"], "source": row["source"], "lookup": found["status"],
            "owner": found.get("owner"), "call": ask.get("call"), "question": ask["state"], "answer": ask.get("choice"),
            "settled": found["status"] in ("local", "owner") or ask.get("choice") == "a"})

    doc["owners"] = part("the account lists", accounts.summary, {})
    doc["liveAccounts"] = part("the live transcripts", _live_accounts, {})
    doc["routed"] = {"mail and chat": part("relay.json", active, False),
                     "calls": part("the live settings", lambda: _nudge().calls_routed(), False)}
    if doc["routed"]["calls"]:
        doc["unsettledCalls"], doc["heardUnsettled"] = part("the live calls", lambda: _nudge().unsettled(), (0, 0))
    if os.path.lexists(str(root())):
        troubles = part("account-routing", _troubles, {})
        doc["problems"] += troubles.values()
        doc["waiting"] = part("what waits for other fleets", see_waiting, {})
        part("what is stored", see_stored)
        broken = "questions.json" in troubles or "" in troubles  # already named
        for row in ({} if broken else part("questions.json", lambda: load("questions.json"), {})).values():
            part("account %s" % row["ref"], lambda: see_account(row))
    for row in doc["waiting"].values():
        row["since"] = _utc(row["since"])
    return doc


LIVE_CHECKED = 5  # newest live transcripts status reads for an account


def _live_accounts():
    """How many of the newest live transcripts name the account they were read with. Only the first line is read and
    nothing of it is kept or shown: without meta.account a call can never be routed (issue #495)."""
    import glob
    paths = sorted(glob.glob(_nudge().live_glob()), key=lambda p: os.stat(p).st_mtime, reverse=True)[:LIVE_CHECKED]
    named = 0
    for path in paths:
        try:
            with open(path, "rb") as stream:
                head = json.loads(stream.readline(65536) or b"{}")
            meta = head.get("meta") if isinstance(head, dict) else None
            named += bool(isinstance(meta, dict) and accounts._normalize(meta.get("account")))
        except (OSError, ValueError, RecursionError):
            continue
    return {"checked": len(paths), "named": named}


def _owner_lines(doc):
    """The owner map and what each peer may send here, in counts. Never an account."""
    owners, lines = doc.get("owners") or {}, []
    if owners.get("problem"):
        lines.append("accounts: problem: %s, so lookups say unreadable and items stay here" % owners["problem"])
    elif owners.get("listed") is None:
        lines.append("accounts: no accounts.json, so this fleet lists no accounts of its own")
    else:
        lines.append("accounts: this fleet lists %d (accounts.json)" % owners["listed"])
    if owners.get("relay"):
        lines.append("account claims: %s" % ("shared with the peers in relay.json" if owners.get("claims") else
                     "not shared (no accounts.json here and no \"account_claims\": true in relay.json), so no "
                     "peer's accounts are known here"))
    for fleet, row in sorted((owners.get("peers") or {}).items()):
        claims = row["claims"] + (" %d account(s)" % row["accounts"] if row["accounts"] is not None else "")
        lines.append("peer %s: claims %s; calls from it %s; mail and chat from it %s" % (
            fleet, claims, "allowed" if row["liveIntake"] and row["files"] else "refused (needs LIVE-INTAKE in allow"
            " and files on)", "allowed" if row["inboxIntake"] and row["files"] else "refused (needs INBOX-INTAKE in"
            " allow and files on)"))
    live = doc.get("liveAccounts") or {}
    if live.get("checked"):
        lines.append("live transcripts: %d of the newest %d name their account%s" % (
            live["named"], live["checked"], "" if live["named"] else
            "; without meta.account (whosaid 1.61.0 or later) every call stays here"))
    return lines


NEEDS = {"mail and chat": "relay.json names no other fleet",
         "calls": "needs another fleet in relay.json, \"inbox\": true in live-nudge.json without "
                  "\"inboxLocal\": false, and the live switch on in inbox.toml"}
USAGE = """fleet inbox routing status [--json]
    Whether account routing is on and what it really routes, the accounts DECIDE was asked about, and what waits for
    which fleet. No bodies. Text messages are never routed: they stay on the fleet that reads them.
fleet inbox routing keep-here FLEET
    Stop waiting for that fleet and give what waits to this fleet's INBOX. For the human's shell and DECIDE.
    A fleet on a further relay is FLEET:LABEL, as status shows it."""



def _is_fleet(value):
    try:
        return bool(relay.split_ref(value))
    except ValueError:
        return False


def main(argv):
    if argv and argv[0] == "status" and argv[1:] in ([], ["--json"]):
        doc = status()
        if argv[1:]:
            print(json.dumps(doc))
            return 0
        print("account routing: %s" % ("on" if doc["enabled"] else "off (account-routing.json can't be read)"
                                       if doc["damaged"] else "off"))
        for what, yes in doc["routed"].items():
            print("%s: %s" % (what, "routed" if yes else "not routed, they stay here" + (" (%s)" % NEEDS[what]
                                                                                        if doc["enabled"] else "")))
        if not doc["enabled"] and not doc["damaged"]:
            print("to turn it on: write {\"enabled\": true} to %s (mode 0600) on each fleet, owners first"
                  % switch_path())
        for line in _owner_lines(doc):
            print(line)
        for row in doc["accounts"]:
            print("%s %s source=%s lookup=%s%s question=%s%s%s %s" % (
                row["ref"], row["account"] or "(no usable account)", row["source"], row["lookup"],
                " owner=%s" % row["owner"] if row["owner"] else "", row["question"],
                " call=%s" % row["call"] if row["call"] else "", " answer=%s" % row["answer"] if row["answer"] else "",
                "settled" if row["settled"] else "UNSETTLED, its items stay here"))
        if doc["unsettledCalls"]:
            print("problem: %d live call(s) not settled yet; each is heard here after %d seconds" % (
                doc["unsettledCalls"], _nudge().route_wait()))
        if doc["heardUnsettled"]:
            print("%d call(s) in the last 14 days were not settled in time, so they were heard here and stayed"
                  % doc["heardUnsettled"])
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
    if len(argv) == 2 and argv[0] == "keep-here" and _is_fleet(argv[1]):
        role = os.environ.get("FLEET_ROLE") or ""
        if role not in ("", "decide"):
            print("fleet inbox routing: role %s can't do this; only the human's shell and DECIDE can" % role,
                  file=sys.stderr)
            return 3
        try:
            fleet = relay.typed_ref(argv[1])
        except ValueError as error:  # a peer on two relays: the human names the one
            print("fleet inbox routing: %s" % error, file=sys.stderr)
            return 1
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

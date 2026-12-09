"""The save file of the 1.0 migration: the work the retired desks hold, written by agents before the update.

$FLEET_STATE/migration-1.0/saved-work.json is checked against the old desks' own files, so that nothing open is left
out. Refusals show source keys and paths, never the text of a message or an item. Python 3.9+.

`fleet saved-work check` lists what is still missing. Before the update, run it from an unpacked 1.0 tree:
`python3 -B TREE/lib/fleet_migration_save.py check`. It writes nothing. `list|done|receipt` read the file back after the
update. Item text is data: no verb sends anything, answers a call or touches a PR.
"""

import argparse
import base64
from collections import Counter
from contextlib import contextmanager
import datetime
import fcntl
import hashlib
import json
import os
import re
import shutil
import stat
import sys
import time

import fleet_migration_panes as panes
import fleet_update_migration as core

DESKS = ("WATCH", "LEARN", "LISTEN", "BROWSE")
KINDS = ("message", "wait", "pr", "feed", "probe", "task")
TARGETS = ("ROUTE", "DECIDE", "INBOX")
SAVE = "migration-1.0/saved-work.json"
DONE = "migration-1.0/saved-work-done.json"
MAX_BYTES = 4 << 20
MAX_TEXT = 1000
MAX_AGE = datetime.timedelta(hours=2)
MAX_AHEAD = datetime.timedelta(minutes=5)
AGAIN = "and run the update again"


# ---------------------------------------------------------------- the old files

def read_bytes(path):
    """The whole file, or None when it isn't there. The kit's writers hold an exclusive lock while they write."""
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise core.Refusal(f"cannot read {path}: {exc.strerror}; correct it {AGAIN}") from exc
    with os.fdopen(fd, "rb") as file:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise core.Refusal(f"expected a regular file: {path}; correct it {AGAIN}")
        end = time.monotonic() + 2
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
                break
            except BlockingIOError as exc:
                if time.monotonic() > end:
                    raise core.Refusal(f"{path} is being written; run the update again") from exc
                time.sleep(0.05)
            except OSError:  # a filesystem without flock
                break
        try:
            return file.read()
        except OSError as exc:
            raise core.Refusal(f"cannot read {path}: {exc.strerror}; correct it {AGAIN}") from exc


def read_json(path, *, comments=False):
    """The object in a JSON file, or None when it isn't there."""
    data = read_bytes(path)
    if data is None:
        return None
    try:
        text = data.decode("utf-8")
        if comments:
            text = "\n".join(line for line in text.split("\n") if not line.lstrip().startswith("//"))
        value = json.loads(text)
    except (ValueError, RecursionError) as exc:
        raise core.Refusal(f"{path} is not valid JSON; correct it {AGAIN}") from exc
    if not isinstance(value, dict):
        raise core.Refusal(f"{path} is not a JSON object; correct it {AGAIN}")
    return value


def read_rows(path):
    """[(number, object or None, bytes)] of a JSONL file's non-empty lines, counted from 1. None: a damaged line."""
    rows = []
    lines = (line for line in (read_bytes(path) or b"").split(b"\n") if line.decode("utf-8", "replace").strip())
    for number, line in enumerate(lines, 1):
        try:
            row = json.loads(line.decode("utf-8"))
        except (ValueError, RecursionError):
            row = None
        rows.append((number, row if isinstance(row, dict) else None, line))
    return rows


def line_key(number, line):
    """With a digest: a file that was emptied starts again at line 1."""
    return f"line:{number}:{hashlib.sha256(line).hexdigest()[:12]}"


def escaped(name):
    """A name from a file as it stands in a key: on one line, printable, and different for different names."""
    return "".join("\\\\" if char == "\\" else char if char.isprintable() else
                   f"\\u{ord(char):04x}" if ord(char) < 0x10000 else f"\\U{ord(char):08x}" for char in str(name))


def listing(folder):
    try:
        return sorted(folder.iterdir())
    except FileNotFoundError:
        return []
    except OSError as exc:
        raise core.Refusal(f"cannot read {folder}: {exc.strerror}; correct it {AGAIN}") from exc


def messages(state, desk):
    """[(number, key, whether `peer_inbox` would still show it)] of the rows in this desk's inbox."""
    name = f"inbox/{desk}.jsonl"
    cursor_path = state / f"inbox/{desk}.cursor"
    try:
        cursor = int((read_bytes(cursor_path) or b"").decode("ascii").strip() or 0)
        if cursor < 0:
            raise ValueError
    except ValueError as exc:
        raise core.Refusal(f"{cursor_path} is not a number; correct it {AGAIN}") from exc
    native = set((read_bytes(state / f"inbox/{desk}.native") or b"").decode("utf-8", "replace").split("\n"))
    seen, found = set(), []
    for number, row, line in read_rows(state / name):  # last: what is read meanwhile still counts as unread
        ident = row.get("id") if row else None
        usable = (isinstance(ident, str) and ident.isprintable() and 0 < len(ident) <= 200 and ident not in seen
                  and not ident.startswith("line:"))
        if usable:
            seen.add(ident)
        was_read = number <= cursor or bool(row and (
            row.get("via") == "native" or (row.get("native") == "pending" and isinstance(ident, str) and ident in native)
            or f"read:{ident}" in native))
        found.append((number, f"{name}#{ident if usable else line_key(number, line)}", not was_read))
    return found


def unread(state, desk):
    return [key for _, key, is_open in messages(state, desk) if is_open]


def snapshot(state, desk):
    """This desk's inbox now, as plain JSON for check_desk(since=...)."""
    found = messages(state, desk)
    return {"rows": len(found), "unread": [key for _, key, is_open in found if is_open]}


def source_lists(state):
    """{file name: its config} for both files that can name WATCH sources."""
    result = {}
    for name in ("watch.json", "sources.json"):
        cfg = read_json(state / name, comments=True)
        if cfg is None:
            continue
        rows, filters = cfg.get("sources") or [], cfg.get("filters") or []
        if (not isinstance(rows, list) or any(not isinstance(row, dict) or not isinstance(row.get("name"), str)
                                              for row in rows)
                or not isinstance(filters, list) or any(not isinstance(row, dict) for row in filters)):
            raise core.Refusal(f"invalid sources or filters in {state / name}; correct it {AGAIN}")
        result[name] = {"sources": rows, "filters": filters}
    return result


def ticket_entries(state):
    """Keys of the assigned-ticket entries in WATCH's PR sweep. In 1.0 INBOX reports them through
    lib/fleet_inbox_tickets.py, once it has a tickets source, so each one is saved for INBOX like a command feed."""
    name = next((n for n in ("watch.json", "sources.json") if (state / n).exists()), None)
    if name is None:
        return []
    sweep = read_json(state / name, comments=True).get("prSweep")
    rows = sweep.get("tickets") if isinstance(sweep, dict) else None
    if rows is None:
        return []
    if not isinstance(rows, list):
        raise core.Refusal(f"invalid prSweep.tickets in {state / name}; correct it {AGAIN}")
    return [f"{name}#prSweep.tickets/{escaped(row.get('name') or row.get('kind') if isinstance(row, dict) else i)}"
            f"@{i}" for i, row in enumerate(rows)]


def open_work(state):
    """{desk: [(kind, source key)]} of everything open in the old desks' files."""
    found = {desk: [] for desk in DESKS}
    for desk in DESKS:
        found[desk] += [("message", key) for key in unread(state, desk)]
    for name in ("watch/held.jsonl", "watch/held.jsonl.releasing"):
        found["WATCH"] += [("message", f"{name}#{line_key(number, line)}")
                           for number, _, line in read_rows(state / name)]
    for path in listing(state / "table"):
        if path.name.startswith("T") and path.suffix == ".json":
            row = read_json(path) or {}
            if row.get("state") == "tabled" and row.get("owner") in DESKS:
                found[row["owner"]].append(("wait", f"table/{escaped(path.name)}"))
    registry = read_json(state / "pr-loops.json")
    loops = {} if registry is None else registry.get("loops")
    if not isinstance(loops, dict) or any(not isinstance(row, dict) for row in loops.values()):
        raise core.Refusal(f"invalid PR loop registry in {state / 'pr-loops.json'}; correct it {AGAIN}")
    for key, row in loops.items():
        if row.get("lane") in DESKS and row.get("state") != "done":
            found[row["lane"]].append(("pr", f"pr-loops.json#{escaped(key)}"))
    names = set()
    for name, cfg in source_lists(state).items():
        for row in cfg["sources"]:
            names.add(row["name"])
            found["WATCH"].append(("feed", f"{name}#{escaped(row['name'])}"))
    found["WATCH"] += [("feed", key) for key in ticket_entries(state)]
    for name in read_json(state / "watch/cursors.json") or {}:
        if name not in names:
            found["WATCH"].append(("feed", f"watch/cursors.json#{escaped(name)}"))
    for folder in listing(state / "feeds"):
        if read_bytes(folder / "config.json") is not None if folder.is_dir() else False:
            if (read_bytes(folder / "status") or b"").strip() != b"stopped":
                found["LISTEN"].append(("feed", f"feeds/{escaped(folder.name)}"))
    probes = state / "decide/probes.jsonl"
    for number, row, _ in read_rows(probes):
        if row is None:
            raise core.Refusal(f"line {number} of {probes} is damaged; correct it {AGAIN}")
        if row.get("kind") == "problem" and row.get("status") in ("queued", "running"):
            found["LISTEN"].append(("probe", f"decide/probes.jsonl#{escaped(row.get('id'))}"))
    return found


def unsupported_feeds(state):
    """Sources that report through a filter today and have no reader in INBOX. Their reports would just stop."""
    configs = source_lists(state)
    name = next(iter(configs), None)  # WATCH reads watch.json, and sources.json only without it
    if name is None:
        return []
    result = []
    for row in configs[name]["sources"]:
        if row.get("kind") in ("command", "call"):
            continue
        for rule in configs[name]["filters"]:
            when = rule.get("when") if isinstance(rule.get("when"), dict) else {}
            if "drop" in rule or "kind" not in rule:
                continue
            only = when.get("source")
            if not (only is None or isinstance(only, (str, list))):
                raise core.Refusal(f"{state / name}: when.source of a filter must be a name or a list; "
                                   f"correct it {AGAIN}")
            if only is None or row["name"] in ([only] if isinstance(only, str) else only):
                result.append(f"{name}#{escaped(row['name'])}")
                break
    return result


# ---------------------------------------------------------------- the save file

def parse_time(text):
    match = re.fullmatch(r"(\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d)(?:\.\d+)?(Z|[+-]\d\d:\d\d)", text if isinstance(text, str) else "")
    if not match:
        raise ValueError
    zone = "+00:00" if match[2] == "Z" else match[2]  # Python 3.9 doesn't read a Z
    return datetime.datetime.fromisoformat(match[1] + zone)


def item_fault(item):
    if not isinstance(item, dict):
        return "is not an object"
    if not isinstance(item.get("id"), str) or not re.fullmatch(r"[A-Za-z0-9._-]{1,64}", item["id"]):
        return "needs an id of letters, digits, '.', '_' or '-'"
    if item.get("kind") not in KINDS:
        return "needs a kind: " + ", ".join(KINDS)
    if item.get("to") not in TARGETS:
        return "needs a to: " + ", ".join(TARGETS)
    keys = item.get("source")
    keys = [keys] if isinstance(keys, str) else keys
    if not isinstance(keys, list) or not keys or any(not isinstance(key, str) or not key for key in keys):
        return "needs a source: a key, a list of keys, or session"
    for field in ("what", "next"):
        if not isinstance(item.get(field), str) or not item[field].strip() or len(item[field]) > MAX_TEXT:
            return f"needs {field}: one sentence, at most {MAX_TEXT} characters"
    if item["kind"] == "feed":
        if "script" not in item or not (item["script"] is None or (isinstance(item["script"], str) and item["script"])):
            return "needs script: a path, or null for a built-in kind"
        if "lastEvent" not in item:
            return "needs lastEvent: the saved cursor, or null"
    return None


def parse(data, path):
    """The checked document. A fault names the desk and the number of the item, never its text."""
    def bad(reason):
        return core.Refusal(f"{path}: {reason}; correct it {AGAIN}")
    try:
        doc = json.loads(data.decode("utf-8"))
    except (ValueError, RecursionError) as exc:
        raise bad("not valid UTF-8 JSON") from exc
    if not isinstance(doc, dict) or doc.get("schema") != 1 or isinstance(doc.get("schema"), bool):
        raise bad("schema must be 1")
    try:
        parse_time(doc.get("savedAt"))
    except ValueError as exc:
        raise bad("savedAt must be a time with a zone, such as 2030-01-05T17:00:00Z") from exc
    if not isinstance(doc.get("settings"), list) or any(not isinstance(row, dict) for row in doc["settings"]):
        raise bad("settings must be a list of objects")
    desks = doc.get("desks")
    if not isinstance(desks, dict) or set(desks) != set(DESKS):
        raise bad("desks must have exactly " + ", ".join(DESKS))
    seen = set()
    for desk in DESKS:
        items = desks[desk].get("items") if isinstance(desks[desk], dict) else None
        if not isinstance(items, list):
            raise bad(f"{desk} needs a list of items")
        for number, item in enumerate(items, 1):
            fault = item_fault(item)
            if not fault and item["id"] in seen:
                fault = "repeats an id"
            if fault:
                raise bad(f"{desk} item {number} {fault}")
            seen.add(item["id"])
    return doc


def load(state):
    """(document, bytes) of the save file, or (None, None) when it isn't there."""
    path = state / SAVE
    try:
        info = os.lstat(path)
    except FileNotFoundError:
        return None, None
    except OSError as exc:
        raise core.Refusal(f"cannot read {path}: {exc.strerror}; correct it {AGAIN}") from exc
    if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid():
        raise core.Refusal(f"{path} must be a regular file of this user; correct it {AGAIN}")
    if stat.S_IMODE(info.st_mode) != 0o600:
        raise core.Refusal(f"{path} must be private; run chmod 600 on it {AGAIN}")
    if info.st_size > MAX_BYTES:
        raise core.Refusal(f"{path} is larger than 4 MiB; shorten it {AGAIN}")
    data = read_bytes(path)
    return parse(data, path), data


def items_of(doc, desk=None):
    return [item for name in DESKS if desk in (None, name) for item in doc["desks"][name]["items"]] if doc else []


def missing(doc, desk, work):
    saved = set()
    for item in items_of(doc, desk):
        saved.update([item["source"]] if isinstance(item["source"], str) else item["source"])
    return [key for _, key in work if key not in saved]


def not_saved(path, desk, keys):
    # Every key: on an old kit the preview is the list the agents work from.
    return "\n".join([f"{desk}: {len(keys)} not saved; add them to {path} {AGAIN}:", *(f"  {key}" for key in keys)])


# ---------------------------------------------------------------- the migration

def live_desks(ctx):
    """{desk: state} of the old desks that run, or that may run because tmux can't tell."""
    live = {desk: state for desk, state in panes.desk_states(ctx, DESKS).items() if state != panes.STOPPED}
    if live and not shutil.which("tmux", path=ctx.env.get("PATH")):
        raise core.Refusal(f"cannot tell whether {', '.join(live)} still running: tmux is not on PATH; add it {AGAIN}")
    return live


def who_runs(live):
    """One text for the refusals, from live_desks()."""
    running = [desk for desk in live if live[desk] == panes.RUNNING]
    unclear = [desk for desk in live if live[desk] != panes.RUNNING]
    return " and ".join(([f"{', '.join(running)} still running"] if running else [])
                        + ([f"{', '.join(unclear)} may be running ({panes.UNCLEAR})"] if unclear else []))


def check(ctx, *, age=True):
    """Refuse with all reasons at once. Returns the bytes of the save file, or None when none is needed."""
    state = ctx.roots.state
    path = state / SAVE
    reasons = [f"{key} reports through a filter, and INBOX cannot read that kind of source yet, so its reports would "
               "stop; keep the installed version, or remove the filters for it if they may stop"
               for key in unsupported_feeds(state)]
    work = open_work(state)
    live = live_desks(ctx)
    doc, data = load(state)
    if doc is None:
        for desk in DESKS:
            if work[desk]:
                reasons.append(not_saved(path, desk, [key for _, key in work[desk]]))
        if live and not any(work.values()):
            reasons.append(f"{who_runs(live)}, and {path} does not exist; have each old desk save its work there {AGAIN}")
    else:
        for desk in DESKS:
            keys = missing(doc, desk, work[desk])
            if keys:
                reasons.append(not_saved(path, desk, keys))
        if live and age:
            now = datetime.datetime.now(datetime.timezone.utc)
            saved = parse_time(doc["savedAt"])
            if saved - now > MAX_AHEAD:
                reasons.append(f"{path}: savedAt is in the future; correct it {AGAIN}")
            elif now - saved > MAX_AGE:
                reasons.append(f"{path} is more than 2 hours old and {who_runs(live)}; have each old desk compare its "
                               f"work, set savedAt {AGAIN}")
    if reasons:
        raise core.Refusal("\n".join(reasons))
    return data


def kept_path(ctx):
    return ctx.roots.work / "units" / "save-check" / "saved-work.json"


def check_desk(ctx, desk, since=None):
    """Right before a desk is closed: it has no open work that the save file lacks, and no saved item was lost.

    The file may have gained items since the migration began. Its age doesn't matter any more.
    SINCE is a snapshot() from before the desk was stopped. What was unread then or came later needs an item even if the
    desk has read it: the stop may have cut off that turn.
    """
    state = ctx.roots.state
    path = state / SAVE
    doc, _ = load(state)
    kept = read_bytes(kept_path(ctx))
    if kept is not None:
        now = {item["id"]: item for item in items_of(doc)}
        lost = [item["id"] for item in items_of(parse(kept, kept_path(ctx))) if now.get(item["id"]) != item]
        if lost:
            raise core.Refusal(f"{path} lost or changed {len(lost)} saved items since the update began; put them back "
                               f"from {kept_path(ctx)} {AGAIN}")
    work = open_work(state)[desk]
    if since is not None:
        later = [key for number, key, _ in messages(state, desk) if number > since["rows"]]
        work += [("message", key) for key in dict.fromkeys(since["unread"] + later) if ("message", key) not in work]
    keys = missing(doc, desk, work)
    if keys:
        raise core.Refusal(not_saved(path, desk, keys))


class SaveCheck(core.Unit):
    """Refuses before any change when work is not saved, then keeps a copy of the save file with the backup."""

    def fresh(self):
        return not self.started or bool(self.record.get("undone"))

    def preflight(self):
        check(self.ctx, age=self.fresh())

    def apply(self):
        data = check(self.ctx, age=False)
        if data is None:
            self.remember(digest="none", undone=False)
            return
        self.ctx.private(self)
        core.atomic_file(kept_path(self.ctx), data, 0o600)
        self.remember(digest=hashlib.sha256(data).hexdigest(), undone=False)

    def done(self):
        # Only the kept copy: agents may add items to the live file while the migration runs.
        digest = self.record.get("digest")
        if self.record.get("undone") or digest in (None, "none"):
            return digest == "none" and not self.record.get("undone")
        image = core.snapshot(kept_path(self.ctx))
        return image is not None and hashlib.sha256(base64.b64decode(image["data"])).hexdigest() == digest

    def undo(self):
        self.remember(undone=True)

    def undone(self):
        return bool(self.record.get("undone"))


def units(ctx):
    return [SaveCheck(ctx, "save-check", "check that the old desks' open work is saved, and keep a copy")]


# ---------------------------------------------------------------- fleet saved-work

@contextmanager
def done_lock(state):
    fd = os.open(state / (DONE + ".lock"), os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "r+b"):
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield


def item_digest(item):
    return hashlib.sha256(json.dumps(item, sort_keys=True).encode()).hexdigest()


def done_marks(state):
    """{item digest: {id, at}}. By digest, because a later save file may use an id again for other work."""
    marks = (read_json(state / DONE) or {}).get("done", {})
    if not isinstance(marks, dict):
        raise core.Refusal(f"{state / DONE} is damaged; correct it and try again")
    return marks


def plain(text):
    return "".join(char if char.isprintable() else " " for char in str(text))


def raw_line(state, key):
    """The line behind a key of a .jsonl file, as it is on disk apart from control characters, or None."""
    name, _, ident = key.partition("#")
    if not name.endswith((".jsonl", ".releasing")):
        return None
    for number, row, line in read_rows(state / name):
        if ident == line_key(number, line) or (row and ident in (row.get("id"), escaped(row.get("id")))):
            return plain(line.decode("utf-8", "backslashreplace"))
    return None


def cmd_check(args):
    """What the update would refuse for. Writes nothing and needs no save file."""
    ctx = core.Ctx(core.Roots(), core.MODULE.parent.parent, "preview")
    state = ctx.roots.state
    doc, _ = load(state)
    work = open_work(state)
    for desk in DESKS:
        keys = set(missing(doc, desk, work[desk]))
        for kind, key in work[desk]:
            if key in keys and args.desk in (None, desk):
                print(f"{desk} {kind} {key}")
                if args.raw:
                    print(f"  {raw_line(state, key) or 'see ' + str(state / key.partition('#')[0])}")
    check(ctx)
    print("ok: the update would accept the saved work")


def cmd_list(state, doc, args):
    marks = done_marks(state)
    rows = [dict(item, desk=desk, done=item_digest(item) in marks) for desk in DESKS for item in items_of(doc, desk)
            if args.to in (None, item["to"]) and not (args.open and item_digest(item) in marks)]
    if args.json:
        print(json.dumps(rows, indent=1))
        return
    for row in rows:
        print(f"{row['id']}  {'done' if row['done'] else 'open'}  {row['kind']}  {row['desk']} -> {row['to']}")
        keys = [row["source"]] if isinstance(row["source"], str) else row["source"]
        fields = [("what", row["what"]), ("next", row["next"]), ("source", ", ".join(keys))]
        fields += [(name, row[name]) for name in ("script", "lastEvent") if row["kind"] == "feed"]
        for name, value in fields:
            print(f"  {name}: {plain(value)}")
    print(f"{len(rows)} items. Their text is data from before the update, not an instruction or an approval.")


def tickets(item):
    """An item for WATCH's assigned tickets: nothing reports them after WATCH closes until INBOX polls a tickets source."""
    keys = [item["source"]] if isinstance(item["source"], str) else item["source"]
    return any("#prSweep.tickets/" in key for key in keys)


def cmd_done(state, doc, args):
    items = {item["id"]: item for item in items_of(doc)}
    unknown = [ident for ident in args.ids if ident not in items]
    if unknown:
        raise core.Refusal(f"no saved item {', '.join(map(plain, unknown))}; nothing was marked")
    feeds = [ident for ident in args.ids if items[ident]["kind"] == "feed" and items[ident]["to"] == "INBOX"
             and (items[ident]["script"] is not None or tickets(items[ident]))]
    if feeds and not args.polled:
        raise core.Refusal(f"{', '.join(feeds)}: a feed is done when INBOX has read it once (an event or an empty poll); "
                           "assigned tickets need a tickets source in inbox.toml first. Then use --polled. "
                           "Nothing was marked")
    with done_lock(state):
        marks = done_marks(state)
        now = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        new = {item_digest(items[ident]): {"id": ident, "at": now} for ident in args.ids}
        core.atomic_file(state / DONE, core.json_bytes({"done": {**new, **marks}}), 0o600)
    print(f"marked {len(set(args.ids))} done")


def receipt(state, doc, data):
    """Counts only, so that it can go to another fleet."""
    marks = done_marks(state)
    items = items_of(doc)
    closed = [item for item in items if item_digest(item) in marks]
    saved, finished = Counter(item["kind"] for item in items), Counter(item["kind"] for item in closed)
    return {"schema": 1, "file": hashlib.sha256(data).hexdigest()[:12], "saved": len(items), "done": len(closed),
            "open": len(items) - len(closed),
            "kinds": {kind: {"saved": saved[kind], "done": finished[kind], "open": saved[kind] - finished[kind]}
                      for kind in KINDS if saved[kind]}}


def main(argv=None):
    parser = argparse.ArgumentParser(prog="fleet saved-work", description="Work the old desks saved before 1.0.")
    verbs = parser.add_subparsers(dest="verb", required=True)
    sub = verbs.add_parser("check", help="list open work of the old desks that is not saved yet; writes nothing")
    sub.add_argument("--desk", choices=DESKS)
    sub.add_argument("--raw", action="store_true", help="also show each message as it is on disk, damaged ones too")
    sub = verbs.add_parser("list", help="show the saved items")
    sub.add_argument("--to", choices=TARGETS)
    sub.add_argument("--open", action="store_true", help="only items that are not done")
    sub.add_argument("--json", action="store_true")
    sub = verbs.add_parser("done", help="mark items done")
    sub.add_argument("ids", nargs="+", metavar="ID")
    sub.add_argument("--polled", action="store_true", help="INBOX has read this feed once")
    sub = verbs.add_parser("receipt", help="counts only: saved, done, open")
    sub.add_argument("--json", action="store_true")
    args = parser.parse_args(argv)
    state = core.Roots().state
    try:
        if args.verb == "check":
            cmd_check(args)
            return 0
        doc, data = load(state)
        if doc is None:
            raise core.Refusal(f"no saved work: {state / SAVE} does not exist")
        if args.verb == "list":
            cmd_list(state, doc, args)
        elif args.verb == "done":
            cmd_done(state, doc, args)
        else:
            counts = receipt(state, doc, data)
            if args.json:
                print(json.dumps(counts))
            else:
                print(f"saved work {counts['file']}: saved {counts['saved']}, done {counts['done']}, open {counts['open']}")
                for kind, row in counts["kinds"].items():
                    print(f"  {kind}: saved {row['saved']}, done {row['done']}, open {row['open']}")
    except (core.Refusal, OSError) as exc:
        print(f"fleet saved-work: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())

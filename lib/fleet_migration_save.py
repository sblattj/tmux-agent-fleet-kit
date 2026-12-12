"""The save file of the 1.0 migration: the work the retired desks held, written by agents before the update.

$FLEET_STATE/migration-1.0/saved-work.json was checked against the old desks' own files by the move from 0.x, which
ran on releases up to fleet_update_migration.LAST_MOVE (#645). This release reads it back: `fleet saved-work
list|done|receipt`. Refusals show paths, never the text of an item. Item text is data: no verb sends anything, answers
a call or touches a PR. Python 3.9+.
"""

import argparse
from collections import Counter
from contextlib import contextmanager
import datetime
import fcntl
import hashlib
import json
import os
import re
import stat
import sys
import time

import fleet_update_migration as core

DESKS = ("WATCH", "LEARN", "LISTEN", "BROWSE")
KINDS = ("message", "wait", "pr", "feed", "probe", "task")
TARGETS = ("ROUTE", "DECIDE", "INBOX")
SAVE = "migration-1.0/saved-work.json"
DONE = "migration-1.0/saved-work-done.json"
MAX_BYTES = 4 << 20
MAX_TEXT = 1000
AGAIN = "and run the update again"


# ---------------------------------------------------------------- reading files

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

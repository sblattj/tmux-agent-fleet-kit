"""Settings units of the 1.0 migration: what is on after the update. Python 3.9+.

A setting that is already there is the human's choice and stays. Each unit adds only what is missing, as text, so the
comments and the order in a settings file stay too. An undo takes out only what its unit added.
"""

import base64
import copy
import fcntl
import importlib
import json
import os
import re
import tempfile
import time
from contextlib import contextmanager, nullcontext

import fleet_update_migration as core


PR_LANES = {"state": "on", "author": "shared", "reviewer": "dedicated", "rebuildAfter": 5}
SHARED_LANES = ("prs-authored", "prs-reviewed")


def read_text(path):
    """The text and the mode, or (None, 0o600) without a file."""
    image = core.snapshot(path)
    if image is None:
        return None, 0o600
    try:
        return base64.b64decode(image["data"]).decode("utf-8"), image["mode"]
    except UnicodeDecodeError as exc:
        raise core.Refusal(f"{path} is not UTF-8 text; correct it and run the update again") from exc


@contextmanager
def registry_lock(state):
    """The lock that every writer of pr-loops.json takes."""
    with open(state / "pr-loops.json.lock", "a+") as file:
        fcntl.flock(file, fcntl.LOCK_EX)
        yield


class Added(core.Unit):
    """Keys added to one object of a settings file.

    plan: root, name, at (path to the object), add (the keys), new (the document when there is no file),
    comments (whole // lines are allowed).
    """

    @property
    def path(self):
        return self.ctx.roots.target(self.plan["root"], self.plan["name"])

    def parse(self, text):
        if self.plan.get("comments"):
            text = "\n".join(line for line in text.split("\n") if not line.lstrip().startswith("//"))
        doc = json.loads(text)
        if not isinstance(doc, dict):
            raise ValueError("not an object")
        return doc

    def read(self, text):
        try:
            return self.parse(text)
        except (ValueError, RecursionError) as exc:
            raise core.Refusal(f"{self.path} can't be read ({exc}); correct it and run the update again") from exc

    def place(self, doc):
        for key in self.plan["at"]:
            doc = doc.get(key) if isinstance(doc, dict) else None
        return doc

    def missing(self, doc):
        place = self.place(doc)
        if not isinstance(place, dict):
            raise core.Refusal(f"{self.path} has no {'.'.join(self.plan['at'])} object any more; "
                               "put it back and run the update again")
        return {key: value for key, value in self.plan["add"].items() if key not in place}

    def fragment(self, add):
        return json.dumps(add)[1:-1]

    def candidates(self, text, add):
        """Texts that may be the result. The caller keeps the one that reads back right."""
        at = self.plan["at"]
        for match in re.finditer(r'"%s"\s*:\s*\{' % re.escape(at[-1]) if at else r"\{", text):
            yield text[:match.end()] + self.fragment(add) + ", " + text[match.end():]
            yield text[:match.end()] + self.fragment(add) + text[match.end():]  # the object was empty

    def without(self, text, add):
        for piece in (self.fragment(add) + ", ", self.fragment(add)):
            if piece in text:
                yield text.replace(piece, "", 1)

    def rewritten(self, doc):
        """For a file that another program wrote again since."""
        return core.json_bytes(doc).decode("utf-8")

    def pick(self, texts, wanted):
        for text in texts:
            try:
                if self.parse(text) == wanted:
                    return text
            except (ValueError, RecursionError):
                continue
        return None

    def result(self):
        """The text and mode to write, or None when nothing is missing."""
        text, mode = read_text(self.path)
        if text is None:
            if self.plan["new"] is None:
                raise core.Refusal(f"{self.path} is gone; put it back and run the update again")
            return self.new_text(), mode
        doc = self.read(text)
        add = self.missing(doc)
        if not add:
            return None
        wanted = copy.deepcopy(doc)
        self.place(wanted).update(add)
        text = self.pick(self.candidates(text, add), wanted)
        if text is None:
            raise core.Refusal(f"{self.path}: can't add {self.fragment(add).strip()} there; "
                               "add it by hand and run the update again")
        return text, mode

    def new_text(self):
        return core.json_bytes(self.plan["new"]).decode("utf-8")

    def lock(self):
        return nullcontext()

    def write(self, change):
        text, mode = change
        core.atomic_file(self.path, text.encode("utf-8"), mode)

    def preflight(self):
        self.result()

    def apply(self):
        with self.lock():
            if "added" not in self.record:
                text, _ = read_text(self.path)
                self.remember(created=text is None,
                              added=self.plan["add"] if text is None else self.missing(self.read(text)))
            change = self.result()
            if change:
                self.write(change)

    def done(self):
        text, _ = read_text(self.path)
        return text is not None and not self.missing(self.read(text))

    def left(self):
        """(text, mode, document, our keys that still have our value)"""
        text, mode = read_text(self.path)
        if text is None:
            return None, mode, {}, {}
        doc = self.read(text)
        place = self.place(doc)
        place = place if isinstance(place, dict) else {}
        ours = {key: value for key, value in self.record.get("added", {}).items() if place.get(key) == value}
        return text, mode, doc, ours

    def earlier(self):
        """The text and mode without our keys (no text: a file we made), or None when there is nothing to take out."""
        text, mode, doc, ours = self.left()
        if not ours:
            return None
        if self.record.get("created") and doc == self.plan["new"]:
            return None, mode
        wanted = copy.deepcopy(doc)
        place = self.place(wanted)
        for key in ours:
            del place[key]
        before = self.pick(self.without(text, ours), wanted)
        if before is None and not (self.plan.get("comments") and self.has_comments(text)):
            before = self.rewritten(wanted)
        if before is None:
            raise core.Refusal(f"{self.path}: take out {self.fragment(ours).strip()} by hand and run the rollback again")
        return before, mode

    @staticmethod
    def has_comments(text):
        return any(line.lstrip().startswith("//") for line in text.split("\n"))

    def preflight_undo(self):
        self.earlier()

    def undo(self):
        with self.lock():
            change = self.earlier()
            if change and change[0] is None:
                core.put_image(self.path, None)
            elif change:
                self.write(change)

    def undone(self):
        return not self.left()[3]


class RegistryMark(Added):
    """pr-loops.json, which other processes keep writing."""

    def lock(self):
        return registry_lock(self.ctx.roots.state)


class PrLanes(Added):
    def preflight_undo(self):
        loops, _ = core.read_object(self.ctx.roots.target("state", "pr-loops.json"))
        rows = loops.get("loops")
        busy = [key for key, row in (rows if isinstance(rows, dict) else {}).items() if isinstance(row, dict)
                and ("handoff" in row or (row.get("lane") in SHARED_LANES and row.get("state") != "done"))]
        text, _, doc, ours = self.left()
        changed = text is not None and self.record.get("added") and not ours and "lanes" in (self.place(doc) or {})
        if busy or changed:
            raise core.Refusal("PR lanes are in use or were changed since the update; "
                               "run fleet pr-lanes off until it says off, then the rollback again")
        super().preflight_undo()


class TomlSwitch(Added):
    """One boolean in [switches] of inbox.toml."""

    def parse(self, text):
        return parse_toml(text)

    def fragment(self, add):
        return "".join(f"{key} = {json.dumps(value)}\n" for key, value in add.items())

    def new_text(self):
        return "[switches]\n" + self.fragment(self.plan["add"])

    def candidates(self, text, add):
        for match in re.finditer(r"(?m)^[ \t]*\[\s*switches\s*\][^\n]*(\n|\Z)", text):
            yield text[:match.end()] + ("" if match.group(1) else "\n") + self.fragment(add) + text[match.end():]
        yield text + "\n[switches]\n" + self.fragment(add)
        yield text + "\n\n[switches]\n" + self.fragment(add)  # no newline at the end of the file

    def without(self, text, add):
        yield text.replace("\n[switches]\n" + self.fragment(add), "", 1)
        yield text.replace(self.fragment(add), "", 1)

    def rewritten(self, doc):
        return None


def parse_toml(text):
    """With the reader that INBOX uses, so that a file it would refuse is found before the first change."""
    inbox = importlib.import_module("fleet_inbox")
    with tempfile.TemporaryDirectory() as place:
        path = os.path.join(place, "inbox.toml")
        with open(path, "w", encoding="utf-8") as file:
            file.write(text)
        try:
            inbox.load_config(path)
        except inbox.ConfigError as exc:
            raise ValueError(str(exc).replace(path + ": ", "")) from exc
    try:
        doc = importlib.import_module("tomllib").loads(text)
    except ImportError:
        doc = inbox.parse_subset(text)
    doc.setdefault("switches", {})
    return doc


def listens(ctx):
    """Did LISTEN follow calls on this fleet, and will INBOX run to take them over?"""
    off, _ = core.read_object(ctx.roots.target("state", "desks-off.json"))
    auto, _ = core.read_object(ctx.roots.target("state", "auto.json"))
    entry = auto.get("listen")
    paused = isinstance(entry, dict) and entry.get("on") is False and not entry.get("until")
    inbox = importlib.import_module("fleet_desks_retired").inbox_runs(ctx.roles().get("desks"), off)
    return inbox and "LISTEN" in ctx.roster() and "LISTEN" not in off and not paused


def units(ctx):
    result = []

    def add(kind, key, label, root, name, keys, at=(), new=None, comments=False):
        unit = kind(ctx, key, label, {"root": root, "name": name, "at": list(at), "add": keys, "new": new,
                                      "comments": comments})
        text, _ = read_text(unit.path)
        if text is None:
            wanted = new is not None
        else:
            place = unit.place(unit.read(text))
            wanted = isinstance(place, dict) and any(name not in place for name in keys)
        if wanted:
            result.append(unit)
        return wanted

    add(Added, "browser-jobs", "turn browser jobs on", "config", "browser-jobs.json", {"enabled": True},
        new={"enabled": True})
    add(Added, "pr-schedule", "set the PR poll interval", "state", "pr-poller/schedule.json", {"intervalSec": 180},
        new={"intervalSec": 180})

    text, _ = read_text(ctx.roots.target("state", "watch.json"))
    if text is not None:
        sweep = core.read_object(ctx.roots.target("state", "watch.json"), comments=True)[0].get("prSweep")
        if isinstance(sweep, dict) and "lanes" not in sweep:
            # The mark comes first, as in fleet pr-lanes on: with it, an unreadable watch.json keeps the owner checks.
            add(RegistryMark, "pr-lanes-mark", "mark PR lanes as used", "state", "pr-loops.json", {"lanesUsed": True},
                new={"lanesUsed": True, "loops": {}})
            add(PrLanes, "pr-lanes", "turn PR lanes on", "state", "watch.json", {"lanes": PR_LANES}, at=["prSweep"],
                comments=True)

    if listens(ctx):
        path = ctx.roots.target("config", "inbox.toml")
        text, _ = read_text(path)
        try:
            live = parse_toml(text or "")["switches"].get("live")
        except ValueError as exc:
            raise core.Refusal(f"{path} can't be read ({exc}); correct it and run the update again") from exc
        nudge, _ = core.read_object(ctx.roots.target("state", "live-nudge.json"))
        if live is not False and nudge.get("inbox") is not False:
            add(TomlSwitch, "inbox-live", "let INBOX take live calls", "config", "inbox.toml", {"live": True},
                at=["switches"], new={"switches": {"live": True}})
            keys = {"inbox": True, "inboxProbes": True}
            add(Added, "live-calls", "send live calls to INBOX", "state", "live-nudge.json", keys, new=keys)
    return result


def parsed(line):
    """One log row, or None for a line a kill cut short."""
    try:
        return json.loads(line)
    except ValueError:
        return None


class InboxAccepted(core.Unit):
    """INBOX's accepted-sources list (#402), written once so that a source added to inbox.toml later waits for the
    human's yes. Without it the poll's first load would accept every source inbox.toml has by then.

    plan: sources (accepted whole: the ones in inbox.toml without a list_cmd at the move; none on a fleet that moved
    before this step existed, since its later sources can't be told apart). A list or a sources log already there is
    the human's and is never touched; undo leaves the list, which only narrows what INBOX reads.
    """

    @property
    def lists(self):
        return self.ctx.roots.target("state", "inbox-poll")

    def apply(self):
        core.mkdir_durable(self.lists)
        accepted, log = self.lists / "accepted.json", self.lists / "sources-log.jsonl"
        with open(self.lists / ".lock", "a") as lock:  # the poll's own lock (fleet_inbox_sources.locked)
            fcntl.flock(lock, fcntl.LOCK_EX)
            at = self.record.get("at")
            if at is None:
                if accepted.exists() or log.exists():
                    self.remember(kept=True)
                    return
                at = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
                self.remember(at=at)  # before the write: a retry knows the list is this step's own
            mine = {"sources": {name: at for name in self.plan["sources"]}, "conversations": {}, "declined": {},
                    "at": at, "by": "upgrade"}
            current, image = core.read_object(accepted)
            if image is None:
                core.atomic_file(accepted, core.json_bytes(mine), 0o600)
            elif current != mine:
                return  # changed by the human since: theirs, and the log row belongs to that change
            row = {"at": at, "by": "upgrade", "how": "upgrade", "source": None, "added": sorted(self.plan["sources"]),
                   "dropped": []}
            text, _ = read_text(log)
            if text is None or row not in [parsed(line) for line in text.splitlines()]:
                fd = os.open(log, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
                with os.fdopen(fd, "a", encoding="utf-8") as file:
                    cut = text is not None and text != "" and not text.endswith("\n")  # a kill's half line
                    file.write(("\n" if cut else "") + json.dumps(row, sort_keys=True) + "\n")
                    file.flush()
                    os.fsync(file.fileno())
                core.fsync_dir(self.lists)

    def done(self):
        return (self.lists / "accepted.json").exists() or (self.lists / "sources-log.jsonl").exists()


def inbox_units(ctx):
    """Added after rc.4, so a fleet that moved on rc.1 to rc.4 gets it on its next update."""
    lists = ctx.roots.target("state", "inbox-poll")
    if (lists / "accepted.json").exists() or (lists / "sources-log.jsonl").exists():
        return []
    # Planned with a fresh move (no plan yet, or one rolled back) or added to an earlier release's plan, finished or
    # not. Asked before that plan is finished, so the preview and the run that finishes it give the same answer.
    journal = core.Journal(ctx.roots)
    late = bool(journal.entries) and journal.phase != "rolled-back"
    sources = []
    if not late:
        path = os.environ.get("FLEET_INBOX_CONFIG") or str(ctx.roots.target("config", "inbox.toml"))  # as the poll reads
        try:
            cfg, _ = importlib.import_module("fleet_inbox").load_config(path)
        except Exception as exc:
            raise core.Refusal(f"{path} can't be read ({exc}); correct it and run the update again") from exc
        sources = sorted(name for name, src in cfg.items() if not src.get("list_cmd"))
    label = ("write INBOX's accepted sources: none yet, the next poll asks about each" if late else
             "write INBOX's accepted sources from inbox.toml")
    return [InboxAccepted(ctx, "inbox-accepted", label, {"sources": sources, "late": late})]

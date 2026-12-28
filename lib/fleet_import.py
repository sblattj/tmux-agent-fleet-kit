#!/usr/bin/env python3
"""fleet import: bring the lanes, calls, reminders and settings of a `fleet export` file into an empty fleet (#1012).

  fleet import FILE            show what would be added; nothing is changed
  fleet import FILE --apply    add it (the human or ROUTE)

The fleet here has to be empty: no worker lane in the roster (desks are fine and stay as they are), no call number ever
used, no work saved with `fleet table`. Its timers have to be stopped (`fleet schedule stop`). A setting that is here
already is kept, and what the file says is printed next to it.

The file is checked whole before anything is written: a plain file (no link), the format number (a newer one is
refused), a checksum per item, every field against the lists in lib/fleet_export.py, each goal against `fleet-goal
check`, each lane name and folder. Then, under the roster lock:
  1. import-journal.json names every file this import will make
  2. schedule/hold, so no timer runs until the human types `fleet schedule start`
  3. the goal files, reminders and settings (each a new file, never over one), the calls, and one `import` row in
     decisions-log.jsonl with the highest call number, so a number is never given out twice
  4. the roster rows, last: until they are there, nothing points at the rest
  5. the journal goes away
A failure at any step takes back what was made. After a crash the next `fleet import FILE --apply` does that first.

A lane arrives parked with "startFromGoal": true and no session: nothing here starts a lane or sends a message.
Python 3.9+, stdlib only.
"""
import argparse
import contextlib
import fcntl
import hashlib
import json
import os
import re
import shlex
import stat
import sys
import uuid

sys.dont_write_bytecode = True
HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)
import fleet_desks_off as desks_off  # noqa: E402
import fleet_desks_retired as desks_retired  # noqa: E402
import fleet_export as export  # noqa: E402
import fleet_launch_tools as launch_tools  # noqa: E402
import fleet_mesh as mesh  # noqa: E402
import fleet_names as names  # noqa: E402
import fleet_roles as roles  # noqa: E402
import fleet_roster as roster  # noqa: E402
import fleet_rules_env as rules_env  # noqa: E402
import fleet_schedule as schedule  # noqa: E402
import fleet_table as table  # noqa: E402
from fleet_export import Fail, show, tilde  # noqa: E402

MAX_BYTES = 64 * 1024 * 1024
JOURNAL = "import-journal.json"
HEADER = {"format", "kind", "kitVersion", "createdAt", "highestCall", "contents", "settings", "lanes", "calls", "reminders"}
RESERVED = {d.casefold() for d in desks_off.DESKS + tuple(desks_retired.RETIRED)} | {"live-intake", "browser-jobs"} | names.RESERVED


def damaged(why):
    return Fail("the file is damaged (%s); copy it again or make a new one with fleet export" % why)


# ---- the file --------------------------------------------------------------------------------------------------------

def read_bytes(path):
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except FileNotFoundError:
        raise Fail("there is no file %s" % show(tilde(path)))
    except OSError:
        raise Fail("can't open %s as a plain file (a link is refused)" % show(tilde(path)))
    info = os.fstat(fd)
    if not stat.S_ISREG(info.st_mode):
        os.close(fd)
        raise Fail("%s is not a plain file" % show(tilde(path)))
    with os.fdopen(fd, "rb") as f:
        if info.st_size > MAX_BYTES:
            raise Fail("%s is larger than any export (%d MB)" % (show(tilde(path)), MAX_BYTES >> 20))
        return f.read()


def parse(data):
    def once(pairs):
        out = dict(pairs)
        if len(out) != len(pairs):
            raise ValueError("a name is there twice")
        return out

    def no(_):
        raise ValueError("not a number")
    try:
        doc = json.loads(data.decode("utf-8"), object_pairs_hook=once, parse_constant=no)
    except (ValueError, RecursionError):
        raise damaged("it is not whole JSON")
    if not isinstance(doc, dict) or doc.get("kind") != export.KIND:
        raise Fail("this is not a file fleet export wrote")
    version = doc.get("format")
    if type(version) is not int or version < 1:
        raise damaged("no format number")
    if version > export.FORMAT:  # before any other check: a newer file may look different everywhere else
        raise Fail("the file has format %d and this kit reads up to %d: run fleet update here first" % (version, export.FORMAT))
    if set(doc) != HEADER or type(doc["highestCall"]) is not int or not 0 <= doc["highestCall"] < 10 ** 9 \
            or not isinstance(doc["settings"], dict) or not all(isinstance(doc[k], str) for k in ("kitVersion", "createdAt")) \
            or not all(isinstance(doc[k], list) and all(isinstance(x, dict) for x in doc[k])
                       for k in ("contents", "lanes", "calls", "reminders")):
        raise damaged("its parts are not where they belong")
    try:
        want = export.contents(doc)
    except (KeyError, TypeError, AttributeError, ValueError, RecursionError):
        raise damaged("its parts are not where they belong")
    if doc["contents"] != want:
        bad = [w for w, h in zip(want, doc["contents"]) if w != h]
        raise damaged("the checksum of %s is wrong" % show(" ".join((bad[0]["kind"], str(bad[0]["name"]))), 60)
                      if bad and len(want) == len(doc["contents"]) else "the content list does not match")
    return doc


def safe_dir(path):
    return (os.path.isabs(path) and os.path.normpath(path) == path and not path.startswith("//") and path.isprintable())


class Plan:
    """The checked file, ready to write: paths are for this computer and every field passed the lists again."""

    def __init__(self, path):
        doc = parse(read_bytes(path))
        self.version, self.highest = doc["kitVersion"], doc["highestCall"]
        self.settings, self.lanes, self.calls, self.reminders = {}, [], [], []
        self.extra, self.skipped = [], {}
        for name, value in doc["settings"].items():
            self.setting(name, value)
        for v in doc["lanes"]:
            self.lane(v)
        for v in doc["calls"]:
            self.call(v)
        for v in doc["reminders"]:
            self.reminder(v)
        for what, seen in (("lane", [lane["name"].casefold() for lane, _ in self.lanes]),
                           ("call", [c["id"] for c in self.calls])):
            if len(set(seen)) != len(seen):
                raise damaged("a %s is in it twice" % what)

    def take(self, kind, spec, v):
        pick = export.Pick(kind, export.unpack)
        out = pick.take(spec, v)
        if out is None or pick.held:
            raise damaged("a %s is not in the form the kit writes" % kind)
        for field in pick.unknown:
            self.skipped[(kind, field)] = self.skipped.get((kind, field), 0) + 1
        return out

    def setting(self, name, value):
        bad = damaged("the setting %s" % export.show_name(name))
        if name == "roles" and isinstance(value, dict):
            def text(v):
                if isinstance(v, (dict, list)):
                    return {k: text(x) for k, x in v.items()} if isinstance(v, dict) else [text(x) for x in v]
                return export.unpack(v) if isinstance(v, str) else v
            value = text(value)
            for t, kv in [("", value)] + [(t, kv) for t, kv in value.items() if isinstance(kv, dict)]:
                if not re.fullmatch(r"[a-z_]*(\.[a-z]+)?", t) or not all(re.fullmatch(r"[A-Za-z0-9_.-]+", k) for k in kv):
                    raise bad
            got, findings, _ = roles.read(export.toml(value))
            for e in findings:
                self.skipped[("setting", "roles.toml " + show(e.key, 60))] = 1
            if got:
                self.settings["roles"] = got
        elif name == "names" and isinstance(value, dict):
            value = {k: export.unpack(v) for k, v in value.items() if k in export.NAME_KEYS and isinstance(v, str)}
            if not value or not all(export.NAME.fits(v) for v in value.values()):
                raise bad
            self.settings["names"] = value
        elif name == "browserJobs" and isinstance(value, dict):
            value = {k: value[k] for k, ok in (("enabled", export.YES), ("idle", export.IDLE)) if k in value and ok.fits(value[k])}
            if not value:
                raise bad
            self.settings["browserJobs"] = value
        elif name == "desksOff" and isinstance(value, dict):
            spec = {d: {"since": export.WHEN, "by": export.S, "why": export.S}
                    for d in desks_off.DESKS if d not in desks_retired.RETIRED}
            self.settings["desksOff"] = self.take("setting", spec, value)
        else:
            self.skipped[("setting", export.show_name(name))] = 1

    def lane(self, v):
        if not {"row", "goal"} <= set(v) or not isinstance(v["row"], dict) or not isinstance(v["goal"], dict):
            raise damaged("a lane without its goal")
        if launch_tools.damaged(v["row"].get("tools")):
            raise damaged("the tool answer of a lane can't be read")
        row, goal = self.take("lane", export.ROW, v["row"]), self.take("goal", export.GOAL, v["goal"])
        if not {"name", "cli", "dir"} <= set(row):
            raise damaged("a lane without its name, CLI or folder")
        if row["name"].casefold() in RESERVED:
            raise Fail("the file is not safe to use: a lane has the name of a desk")
        if not safe_dir(row["dir"]):
            raise Fail("the file is not safe to use: the folder of lane %s is not a plain full path" % row["name"])
        if "tools" in row:  # out null: no start here yet, so what it leaves out isn't known (lib/fleet_tools_ask.py)
            row["tools"] = dict({"out": None, "by": None, "at": None, "adds": [], "asks": []}, **row["tools"])
        export.prune_blocks(goal)
        if export.goal_problem(goal):
            raise damaged("the goal of lane %s does not pass fleet-goal check" % row["name"])
        if v.get("extraSettings") is True:
            self.extra.append(row["name"])
        self.lanes.append((row, goal))

    def call(self, v):
        row = self.take("call", export.CALL, v)
        if not {"id", "question", "status"} <= set(row) or (row["status"] == mesh.TABLED) != ("table" in row):
            raise damaged("a call is not in the form the kit writes")
        if int(row["id"][1:]) > self.highest:
            raise damaged("a call number is above the highest one")
        if any(k in v and row.get(k) != v[k] for k in ("from", "askers")):  # an answer is written to these inboxes
            raise damaged("a call is from a name that is not a lane name")
        if "table" in row:
            row["table"] = self.saved("call", row["table"])
        row.setdefault("from", "human")
        row.setdefault("at", mesh.now())
        self.calls.append(dict(row, answer=None, answeredAt=None))

    def reminder(self, v):
        row = self.saved("work", self.take("reminder", export.WORK, v))
        if "title" not in row:
            raise damaged("a reminder is not in the form the kit writes")
        self.reminders.append(dict(row, id="T" + row["token"], state="tabled"))

    def saved(self, kind, row):
        """Saved work or a tabled call, with a new token: the old one is used up in the old fleet's inboxes."""
        trigger = row.get("trigger", {})
        kinds = {"time": export.ISO, "account-reset": r"[A-Za-z0-9][A-Za-z0-9._-]*", "goal-done": names.LANE_NAME_RX,
                 "call-answered": export.CALL_ID, "issue-closed": r"[A-Za-z0-9._/:-]+#[0-9]+"}
        if not {"owner", "at", "reason"} <= set(row) or set(trigger) != {"kind", "ref"} \
                or not re.fullmatch(kinds[trigger["kind"]], trigger["ref"]):
            raise damaged("saved work is not in the form the kit writes")
        if not all({"at", "by", "text"} <= set(note) for note in row.get("notes", [])):
            raise damaged("saved work is not in the form the kit writes")
        return dict({"note": "", "next": "", "files": []}, **row, kind=kind, token=uuid.uuid4().hex)


# ---- the fleet here --------------------------------------------------------------------------------------------------

def rows_here(state):
    try:
        return roster._load(roster.roster_path(state))
    except roster.RosterUnreadable as e:
        raise Fail("the roster here can't be read: %s" % show(e))


def refuse_unless_empty(state, plan):
    """Stop when this fleet holds anything an import could mix with. Reads only."""
    lanes = [n for n, r in rows_here(state).items() if not (isinstance(r, dict) and n in desks_off.DESKS)]
    if lanes:
        raise Fail("this fleet has %d lane%s already (%s): import only goes into a fleet with no lanes"
                   % (len(lanes), "s"[:len(lanes) != 1], show(", ".join(lanes[:3]))))
    rows, broken = mesh._with_decisions(lambda r, d: ([dict(x) for x in r], list(d)), write=False, with_damage=True, repair=False)
    if rows or broken or mesh.next_decision_id(rows, broken) != "Q1":
        raise Fail("this fleet has calls already: import only goes into a fleet that never had one")
    folder = os.path.join(state, "table")
    if os.path.isdir(folder) and any(re.fullmatch(r"T.*\.json", n) for n in os.listdir(folder)):
        raise Fail("this fleet has saved work already (fleet table ls): import only goes into a fleet with none")
    for path in [goal_path(state, row["name"]) for row, _ in plan.lanes]:
        if os.path.lexists(path):
            raise Fail("%s is there already" % show(tilde(path)))
    for rel in ("handoff", "handoff/peers", "table", "schedule", "decisions.jsonl", "decisions-log.jsonl", "roster.json",
                "schedule/hold", JOURNAL):
        if os.path.islink(os.path.join(state, rel)):
            raise Fail("%s is a link: import only writes inside the fleet's own folder" % show(tilde(os.path.join(state, rel))))
    if timers_run(state):
        raise Fail("the timers of this fleet are running: fleet schedule stop, then import")


def timers_run(state):
    """Whether the schedule runs. Only asked when its folder is there: fleet_schedule makes it on every look."""
    return os.path.exists(os.path.join(state, "schedule", "run.lock")) and schedule.running()


def goal_path(state, name):
    return os.path.join(state, "handoff", "peers", name + ".goal.json")


def setting_files(state, plan):
    """(name, path, text, lines about what is here already) for each setting in the file."""
    cfg = export.config_dir()
    s = plan.settings
    out = []
    if "roles" in s:
        out.append(("roles", roles.path(), export.toml(s["roles"]), s["roles"]))
    if "names" in s:
        path = os.path.join(cfg, "rules.env")
        text = None if os.path.lexists(path) else rules_env.render(path, dict(rules_env.DEFAULTS, **s["names"]))
        out.append(("names", path, text, s["names"]))
    if "browserJobs" in s:
        out.append(("browserJobs", os.path.join(cfg, "browser-jobs.json"), json.dumps(s["browserJobs"]) + "\n", s["browserJobs"]))
    if "desksOff" in s:
        out.append(("desksOff", desks_off.path(), json.dumps(s["desksOff"], indent=1, sort_keys=True) + "\n", s["desksOff"]))
    return [(n, p, t, differences(n, p, v) if os.path.lexists(p) else None) for n, p, t, v in out]


def differences(name, path, want):
    try:
        if name == "roles":
            with open(path, encoding="utf-8") as f:
                here = roles.read(f.read())[0]
        elif name == "names":
            here = rules_env.parse(path)[2]
        else:
            with open(path, encoding="utf-8") as f:
                here = json.load(f)
    except (OSError, ValueError, RecursionError, rules_env.Bad):
        return ["it can't be read"]

    def flat(v, at=""):
        if isinstance(v, dict):
            return {k2: x2 for k, x in v.items() for k2, x2 in flat(x, at + "." + k if at else k).items()}
        return {at: v}
    here = flat(here)

    def say(v):
        return "(not shown)" if export.key_in(str(v)) else show(json.dumps(v, ensure_ascii=False), 80)
    return ["%s: the file has %s, here it is %s" % (show(k, 60), say(v), say(here[k]) if k in here else "not set")
            for k, v in flat(want).items() if here.get(k) != v]


# ---- writing ---------------------------------------------------------------------------------------------------------

class Writer:
    """Makes files that are not there yet, and can take every one of them back."""

    def __init__(self, state):
        self.state, self.path = state, os.path.join(state, JOURNAL)
        self.files, self.dirs, self.calls, self.lanes, self.log = [], [], [], [], None
        self.first = os.path.join(state, "started-on-1.json")  # the first roster write makes it (fleet_roster._first)
        self.log_made = not os.path.lexists(mesh.decisions_log_path())
        self.first_made = not os.path.lexists(self.first) and not os.path.lexists(roster.roster_path(state))

    def note(self):
        mesh._atomic_write(self.path, json.dumps({"files": self.files, "dirs": self.dirs, "calls": self.calls, "lanes": self.lanes, "log": self.log,
                                                "firstMade": self.first_made, "logMade": self.log_made}) + "\n")

    def plan(self, files):
        """Say in the journal what will be made. FILES is [(path, text)]."""
        for path, text in files:
            folder, made = os.path.dirname(path), []
            while not os.path.isdir(folder):
                made.append(folder)
                folder = os.path.dirname(folder)
            self.dirs += [d for d in reversed(made) if d not in self.dirs]
            self.files.append([path, hashlib.sha256(text.encode("utf-8")).hexdigest()])
        self.note()

    def make(self, path, text):
        os.makedirs(os.path.dirname(path), mode=0o700, exist_ok=True)
        tmp = path + ".import-tmp"
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(text)
            f.flush()
            os.fsync(f.fileno())
        os.link(tmp, path)  # fails when something is there, a link included
        os.unlink(tmp)

    def finish(self):
        os.unlink(self.path)

    def undo(self):
        """Take back what the journal names, and nothing that changed since."""
        for path, sha in reversed(self.files):
            with contextlib.suppress(FileNotFoundError):
                os.unlink(path + ".import-tmp")
            try:
                with open(path, "rb") as f:
                    same = hashlib.sha256(f.read()).hexdigest() == sha
            except FileNotFoundError:
                continue
            if same:
                os.unlink(path)
        if self.calls and os.path.exists(mesh._decisions_path()):
            mine = {c["id"]: c for c in self.calls}
            mesh._with_decisions(lambda rows: rows.__setitem__(slice(None), [r for r in rows if mine.get(r["id"]) != r]))
        if self.log:
            self.drop_log_line()
            if self.log_made and os.path.exists(mesh.decisions_log_path()) and not os.path.getsize(mesh.decisions_log_path()):
                os.unlink(mesh.decisions_log_path())
        if self.first_made and not os.path.lexists(roster.roster_path(self.state)):
            with contextlib.suppress(FileNotFoundError):
                os.unlink(self.first)
        for folder in reversed(self.dirs):
            with contextlib.suppress(OSError):
                os.rmdir(folder)
        with contextlib.suppress(FileNotFoundError):
            os.unlink(self.path)

    def drop_log_line(self):
        with contextlib.suppress(FileNotFoundError), open(mesh.decisions_log_path(), "r+b") as f:
            fcntl.flock(f, fcntl.LOCK_EX)
            data = f.read()
            mine = (json.dumps(self.log) + "\n").encode("utf-8")
            if mine in data:
                f.seek(0)
                f.write(data.replace(mine, b"", 1))
                f.truncate()
                f.flush()
                os.fsync(f.fileno())


def recover(state):
    """Take back an import that a crash cut short. The roster was written last, so its rows say whether it was whole."""
    writer = Writer(state)
    try:
        with open(writer.path, encoding="utf-8") as f:
            was = json.load(f)
        writer.files, writer.dirs, writer.calls, writer.lanes, writer.log = (was[k] for k in ("files", "dirs", "calls", "lanes", "log"))
        writer.first_made, writer.log_made = was["firstMade"] is True, was["logMade"] is True
    except FileNotFoundError:
        return
    except (OSError, ValueError, KeyError, TypeError):
        raise Fail("%s can't be read: an import stopped part way and left it" % show(tilde(writer.path)))
    if writer.lanes and set(writer.lanes) <= set(rows_here(state)):
        writer.finish()
    else:
        writer.undo()


def apply(state, plan):
    os.makedirs(state, mode=0o700, exist_ok=True)
    with open(os.path.join(state, "import.lock"), "a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            raise Fail("another import is running here")
        with roster.locked(state):
            recover(state)
            refuse_unless_empty(state, plan)
            settings = [s for s in setting_files(state, plan) if s[3] is None]
            at, hold = mesh.now(), os.path.join(state, "schedule", "hold")  # fleet_schedule.blocked() reads it
            files = [] if os.path.lexists(hold) else [(hold, at + "\n")]
            files += [(goal_path(state, row["name"]), json.dumps(goal, indent=2, ensure_ascii=False) + "\n") for row, goal in plan.lanes]
            files += [(str(table._work_path(r["id"])), json.dumps(r) + "\n") for r in plan.reminders]
            files += [(path, text) for _, path, text, _ in settings]
            writer = Writer(state)
            writer.calls, writer.lanes = plan.calls, [row["name"] for row, _ in plan.lanes]
            if plan.highest:
                # no "id": the numbering reads aliases too, and a row with an id would show as an answered call
                writer.log = {"kind": "import", "aliases": ["Q%d" % plan.highest], "at": at,
                              "text": "fleet import: numbers up to here were used in the fleet this came from"}
            try:
                writer.plan(files)
                for path, text in files:
                    writer.make(path, text)
                    if path == hold and timers_run(state):
                        raise Fail("the timers of this fleet started just now: fleet schedule stop, then import")
                if writer.log:
                    mesh._append_line(mesh.decisions_log_path(), json.dumps(writer.log))
                if plan.calls:
                    mesh._with_decisions(add_calls(plan.calls), with_damage=True)
                if plan.lanes:
                    add_lanes(state, plan.lanes, at)
            except BaseException:
                writer.undo()
                raise
            writer.finish()


def add_calls(calls):
    def add(rows, broken):
        if rows or broken:
            raise Fail("a call was opened here just now: import only goes into a fleet that never had one")
        rows.extend(calls)
    return add


def add_lanes(state, lanes, at):
    """The same three steps as fleet_roster.update, whose lock is held already."""
    rows = roster._load(roster.roster_path(state))
    for row, _ in lanes:
        rows[row["name"]] = dict(row, role="worker", mode="goal", status="parked", parkedAt=at, at=at, goalState="active",
                                 goalFile=os.path.abspath(goal_path(state, row["name"])), startFromGoal=True)
    roster._first(state)
    roster._write(roster.roster_path(state), rows)


# ---- the screen ------------------------------------------------------------------------------------------------------

LABEL = {"roles": "roles.toml", "names": "names", "browserJobs": "the browser-job switch", "desksOff": "which desks are off"}


def some(n, what):
    return "%d %s%s" % (n, what, "s"[:n != 1])


def untrusted(plan):
    """The folders of Claude lanes that Claude has not been told to trust here. Reads only: trusting is the human's step."""
    own = os.environ.get("FLEET_CLAUDE_JSON") or os.path.join(os.environ.get("CLAUDE_CONFIG_DIR") or os.path.expanduser("~"), ".claude.json")
    try:
        with open(own, encoding="utf-8") as f:
            known = json.load(f)["projects"]
        trusted = {d for d, v in known.items() if isinstance(v, dict) and v.get("hasTrustDialogAccepted") is True}
    except (OSError, ValueError, KeyError, TypeError, AttributeError, RecursionError):
        trusted = set()
    out = []
    for path in sorted({row["dir"] for row, _ in plan.lanes if row["cli"] == "claude"}):
        at = real = os.path.realpath(path)
        while at not in trusted and os.path.dirname(at) != at:  # Claude takes a trusted folder above it too
            at = os.path.dirname(at)
        if at not in trusted:
            out.append(real)
    return out, own == os.path.join(os.path.expanduser("~"), ".claude.json")


def report(state, plan, settings, applied):
    new = [LABEL[n] for n, _, _, diff in settings if diff is None]
    if applied:
        print("OK %s parked, %s, %s, %s. Timers are on hold."
              % (some(len(plan.lanes), "lane"), some(len(plan.calls), "call"), some(len(plan.reminders), "reminder"), some(len(new), "setting")))
    else:
        print("  would add  %s (parked), %s, %s, %s%s"
              % (some(len(plan.lanes), "lane"), some(len(plan.calls), "call"), some(len(plan.reminders), "reminder"),
                 some(len(new), "setting"), " (%s)" % ", ".join(new) if new else ""))
        print("  the next call here would be Q%d" % (plan.highest + 1))
        for row, _ in plan.lanes:
            print("    %s" % row["name"])
    runs = [(k, v) for k, v in (("cost_source", plan.settings.get("roles", {}).get("cost_source")),
                                ("register_renew.run", plan.settings.get("roles", {}).get("register_renew", {}).get("run"))) if v]
    if runs and "roles.toml" in new:
        print("Commands the new roles.toml lets the kit run")
        for k, v in runs:
            print("  %-18s %s" % (k, "(not shown)" if export.key_in(v) else show(v)))
    missing = {}
    for row, _ in plan.lanes:
        if not os.path.isdir(row["dir"]):
            missing[row["dir"]] = missing.get(row["dir"], 0) + 1
    if missing:
        print("Missing here")
        for path, n in sorted(missing.items()):
            print("  %s     %s; clone it first" % (show(tilde(path)), "1 lane needs this folder" if n == 1 else "%d lanes need this folder" % n))
    folders, plain = untrusted(plan)
    if folders:
        print("Claude does not trust these folders here yet, so a lane's first start would stop and ask. If you trust them%s"
              % (", run" if plain else ", open Claude in each once and accept"))
        for path in folders:
            print("  " + ("bash %s --trust %s --trust-only" % (shlex.quote(os.path.join(export.ROOT, "install", "claude.sh")), shlex.quote(path))
                          if plain else show(path)))
    kept = [(LABEL[n], d) for n, _, _, diff in settings if diff is not None for d in (diff or ["the same in both"])]
    if kept:
        print("Kept as it is here")
        for label, d in kept:
            print("  %s   %s" % (label, d))
    if plan.skipped:
        print("Skipped (this kit does not know it)")
        for (kind, field), n in sorted(plan.skipped.items()):
            print("  %s %s   in %d" % (kind, field, n))
    if plan.extra:
        print("Set again by hand: env or MCP settings of %s" % ", ".join(plan.extra))


def steps(missing, untrusted_folders):
    todo = ["On the old computer: fleet schedule stop, then stop its desks", "Sign in to the CLIs and git hosts here"]
    todo += ["Clone the missing folder%s" % "s"[:missing != 1]] if missing else []
    todo += ["Trust the folder%s listed above, if you do" % "s"[:untrusted_folders != 1]] if untrusted_folders else []
    todo += ["Pair the relay as a new fleet", "fleet desks up, then fleet schedule start"]
    print("By hand, in this order")
    for n, line in enumerate(todo, 1):
        print("  %d. %s" % (n, line))


def main(argv=None):
    ap = argparse.ArgumentParser(allow_abbrev=False, prog="fleet import", description="Show, or add with --apply, what a fleet export file "
                                 "holds. The fleet here must have no lanes, calls or saved work.")
    ap.add_argument("file", metavar="FILE")
    ap.add_argument("--apply", action="store_true", help="add it; without this nothing is changed")
    args = ap.parse_args(argv)
    state = os.path.abspath(mesh.state_dir())
    try:
        plan = Plan(args.file)
        cut_short = os.path.lexists(os.path.join(state, JOURNAL))
        if not cut_short:
            refuse_unless_empty(state, plan)
        settings = setting_files(state, plan)
        if args.apply:
            apply(state, plan)
            report(state, plan, settings, True)
            steps(len({row["dir"] for row, _ in plan.lanes if not os.path.isdir(row["dir"])}), len(untrusted(plan)[0]))
            return 0
        print("Preview only, nothing changed. Export format %d, from kit %s." % (export.FORMAT, show(plan.version, 40)))
        if cut_short:
            print("  An import stopped part way here. --apply takes back what it left, then checks this fleet again.")
        report(state, plan, settings, False)
        print("Do it: fleet import %s --apply" % show(tilde(args.file)))
    except (Fail, OSError, rules_env.Bad, roster.RosterLockTimeout, roster.RosterUnreadable) as e:
        reason = str(e) if not isinstance(e, OSError) else "%s (%s)" % (e.strerror, show(tilde(str(e.filename or "a file"))))
        print("FAIL import: %s%s" % (show(reason, 400), "; nothing was changed" if "nothing" not in reason else ""), file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())

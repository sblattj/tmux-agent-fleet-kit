#!/usr/bin/env python3
"""fleet export: one file that holds what a fleet needs to carry on, on another computer (issue #1012).

  fleet export [--all-parked]              show what would go into the file; nothing is written
  fleet export --to FILE [--all-parked]    write it (mode 600; a FILE that is there already is refused)

What goes in: roles.toml, the three names in rules.env, the browser-job switch, which desks are off; each worker lane
that is live, or parked while it waits (a goal-wait marker), with its goal file; open and tabled calls and the highest
call number; work saved with `fleet table`. --all-parked adds the other parked lanes whose goal is not finished.

Nothing is copied because it is there. Every field, at every depth, is on a list in this file (ROW, GOAL, CALL, WORK,
and the checks the kit already has for its settings); anything else is left out and its name printed. LEFT holds the
fields the kit writes that only mean something on this computer (panes, processes, sessions) or are history: those stay
without a line each. Text that does travel is checked for the shape of a key (key_in). A hit holds back that one lane,
call, reminder or setting and prints the place, never the text. A secret in ordinary words has no shape, so the preview
asks the human to read what travels.

The file is JSON: {"format": 1, "kind": "fleet-export", "kitVersion", "createdAt", "highestCall", "contents": [{"kind",
"name", "sha256"}], "settings": {}, "lanes": [{"row", "goal", "extraSettings"}], "calls": [], "reminders": []}. There is
one checksum per item and one for the header (which covers the others), so `fleet import` finds a damaged file. They are
not a signature. The home folder is written as @{home}, so import can put the new one there.
Python 3.9+, stdlib only.
"""
import argparse
import hashlib


import json
import os
import re
import subprocess
import sys
import tempfile

sys.dont_write_bytecode = True
HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
if HERE not in sys.path:
    sys.path.insert(0, HERE)
import fleet_desks_off as desks_off  # noqa: E402
import fleet_desks_retired as desks_retired  # noqa: E402
import fleet_launch_tools as launch_tools  # noqa: E402
import fleet_mesh as mesh  # noqa: E402
import fleet_names as names  # noqa: E402
import fleet_roles as roles  # noqa: E402
import fleet_roster as roster  # noqa: E402
import fleet_rules_env as rules_env  # noqa: E402

FORMAT = 1
KIND = "fleet-export"
READ_FIRST = ("Read it before you share it: a secret written in ordinary words has no shape a check can find, and goal "
              "notes and calls travel as they are.")


class Fail(Exception):
    """A reason to stop, in one line for the human."""


# ---- keys in text ----------------------------------------------------------------------------------------------------

# No boundary in front: a key glued to a word ("G1-ghp_...") is still a key.
SHAPES = re.compile(
    r"gh[pousr]_[A-Za-z0-9]{20,}|github_pat_\w{20,}|glpat-[\w-]{16,}|npm_[A-Za-z0-9]{20,}|pypi-[\w-]{20,}|"
    r"(?<![A-Za-z])[sr]k[-_](?:live|test|ant|proj|or)[-_][\w-]{8,}|(?<![A-Za-z])sk-(?=[\w-]*\d)[\w-]{16,}|"
    r"(?:AKIA|ASIA)[0-9A-Z]{16}|xox[a-z]-[\w-]{10,}|xapp-[\w-]{10,}|AIza[\w-]{30,}|ya29\.[\w-]{10,}|"
    r"eyJ[\w-]{8,}\.[\w-]{8,}|tskey-[\w-]{10,}|-----BEGIN [A-Z ]*PRIVATE KEY")
USERINFO = re.compile(r"[a-z][a-z0-9+.-]*://[^\s/@:?#]*:[^\s/@<>{}$]+@[^\s/@]", re.I)
BEARER = re.compile(r"\b(?:bearer|basic)\s+(?=[\w.+/=~-]*\d)(?=[\w.+/=~-]*[a-z])[\w.+/=~-]{16,}", re.I)
ASSIGN = re.compile(
    r"(?:password|passwd|passphrase|secret|token|api[ _-]?key|access[ _-]?key|private[ _-]?key|client[ _-]?key|"
    r"credentials?|cookie|signature|\bpwd|\bsig)[\"']?\s*[:=]\s*[\"']?"
    r"(?=[^\s\"']*\d)(?=[^\s\"']*[A-Za-z])[^\s\"'(){}<>$/]{8,}", re.I)
RUN = re.compile(r"[A-Za-z0-9]{32,}")
RUN40 = re.compile(r"(?<![A-Za-z0-9+/=_.-])[A-Za-z0-9+/]{40}(?![A-Za-z0-9+/=_-])")


def _mixed(s, upper, digits):
    return (sum(c.isupper() for c in s) >= upper and sum(c.isdigit() for c in s) >= digits
            and any(c.islower() for c in s))


def key_in(text):
    """True when TEXT holds something shaped like a key."""
    if SHAPES.search(text) or USERINFO.search(text) or BEARER.search(text) or ASSIGN.search(text):
        return True
    if any(_mixed(m.group(), 3, 3) for m in RUN.finditer(text)):
        return True
    return any(_mixed(m.group(), 4, 3) and m.group().count("/") <= 3 for m in RUN40.finditer(text))


# ---- the home folder -------------------------------------------------------------------------------------------------

MARK = re.compile(r"@\{([^{}]*)\}?")


def _homes():
    home = os.path.expanduser("~").rstrip("/")
    return [h for h in sorted({home, os.path.realpath(home)}, key=len, reverse=True) if len(h) > 1]


def pack(text):
    """TEXT with the home folder as @{home}, and any @{ of its own as @{esc}."""
    homes = _homes()
    here = r"(?<![\w.-])(?:%s)(?![\w-]|\.\w)" % "|".join(map(re.escape, homes)) if homes else r"(?!)"
    return re.sub(r"@\{|" + here, lambda m: "@{esc}" if m.group() == "@{" else "@{home}", text)


def unpack(text):
    home = os.path.expanduser("~").rstrip("/")

    def put(m):
        if m.group() not in ("@{home}", "@{esc}"):
            raise Fail("the file is damaged: it holds a mark this kit does not write")
        return home if m.group(1) == "home" else "@{"
    return MARK.sub(put, text)


# ---- the lists -------------------------------------------------------------------------------------------------------

class Text:
    """A string. With a pattern, only one that matches it whole."""

    def __init__(self, pattern=None):
        self.pattern = re.compile(pattern) if pattern else None

    def fits(self, v):
        return isinstance(v, str) and (self.pattern is None or self.pattern.fullmatch(v) is not None)


class Plain:
    """A true/false, or a whole number that is not below LEAST."""

    def __init__(self, kind, least=0):
        self.kind, self.least = kind, least

    def fits(self, v):
        return type(v) is self.kind and (self.kind is bool or self.least <= v <= 10 ** 9)


class Names:
    """A list of names that travels whole or not at all: a tool answer with a name missing would take that tool away."""


class Either:
    def __init__(self, *specs):
        self.specs = specs


class Keyed:
    """An object whose names are data (gate ids): each name has to match, or the whole item stays behind."""

    def __init__(self, pattern, spec):
        self.pattern, self.spec = re.compile(pattern), spec


ISO = r"\d{4}-\d\d-\d\dT\d\d:\d\d(?::\d\d(?:\.\d{1,9})?)?(?:Z|[+-]\d\d:?\d\d)"  # what fleet-goal check takes, whole
SLUG = r"[A-Za-z][A-Za-z0-9_.-]{0,79}"
CALL_ID = r"Q[1-9][0-9]{0,8}"
WORDS = r"[A-Za-z0-9_*., -]*"
MODEL = r"[A-Za-z0-9][A-Za-z0-9._:/@\[\]-]*"
S, WHEN, YES, NUM = Text(), Text(ISO), Plain(bool), Plain(int)
ID = Text(r"[A-Za-z0-9][A-Za-z0-9_.:#/ -]{0,119}")
LANE = Text(names.LANE_NAME_RX)
WHO = Text(names.LANE_NAME_RX + r"(?:@[a-z0-9][a-z0-9-]{0,31})?")  # a lane, or NAME@FLEET: its inbox path is built from this
NOTE = Either(S, {"at": WHEN, "note": S})

ROW = {"name": LANE, "cli": Text("|".join(roles.CLIS)), "dir": S, "model": Text(MODEL), "modelSource": Text(SLUG),
       "effort": Text(SLUG), "effortSource": Text(SLUG), "keepTools": Text(WORDS), "blockedTools": Text(WORDS),
       "needs": Text(WORDS), "items": [S], "bundleReason": S, "decisionIds": [Text(CALL_ID)],
       "decisionSource": Text(SLUG), "tools": {"answer": Either(Names(), Text("unanswered")), "adds": Names(), "by": S, "at": WHEN}}

GOAL_CALL = {"id": ID, "question": S, "status": S, "blocks": [ID], "answer": S, "at": WHEN, "answeredAt": WHEN,
             "openedAt": WHEN, "answeredBy": S, "on": S, "to": S, "desk": S, "rec": S, "note": S, "why": S, "resource": S}
GOAL = {
    "goal": Either(S, {"title": S, "objective": S}), "owner": S, "reportTo": S, "createdAt": WHEN, "lastReconciled": WHEN,
    "phases": [{"id": ID, "title": S, "name": S, "exit": S}],
    "gates": Either(Keyed(SLUG, S), [{"id": Text(SLUG), "title": S, "check": S}]),
    "mustNot": [S], "nextAction": S,
    "done": [Either(S, {"id": ID, "phase": ID, "step": S, "gate": S, "at": WHEN, "what": S, "change": S, "verdict": S,
                        "note": S, "evidence": Either(S, [S])})],
    "openCalls": [GOAL_CALL], "openForHuman": [GOAL_CALL],
    "decisions": [{"id": ID, "decision": S, "at": WHEN, "by": S, "why": S, "from": S, "question": S, "answer": S,
                   "status": S, "note": S, "blocks": [ID]}],
    "changelog": [Either(S, {"at": WHEN, "change": S, "why": S, "note": S, "what": S})],
    "followUps": [NOTE], "notes": Either(S, [NOTE]), "findings": Either(S, [NOTE]), "deliverables": [S], "issue": S,
    "authorizedBy": [Text(r"Q[0-9]{1,9}")], "complexity": Plain(int, 1), "parent": S, "bundleReason": S,
    "costTag": S, "keepTools": [Text(SLUG)], "tools": Either(Names(), S), "desktop": {"apps": [S], "trust": NUM},
}

TRIGGER = {"kind": Text("time|account-reset|call-answered|goal-done|issue-closed"), "ref": S}
TABLED = {"owner": LANE, "at": WHEN, "trigger": TRIGGER, "reason": S, "note": S, "next": S, "files": [S],
          "notes": [{"at": WHEN, "by": S, "text": S}]}
WORK = dict(TABLED, title=S)
CALL = {
    "id": Text(CALL_ID), "aliases": [Text(CALL_ID)], "question": S, "summary": S, "topic": S, "from": WHO, "source": S,
    "at": WHEN, "ttl": S, "status": Text("open|tabled"), "laneCall": YES, "urgent": YES, "rev": NUM,
    "askers": [WHO], "allow": [Text("|".join(mesh.ALLOW_TYPES))], "external": YES, "recheckAfter": WHEN,
    "watch": {k: Text(r"https?://[^\s\"'<>\\]{1,490}" if k == "url" else r"[^\r\n]{1,500}") for k in mesh.WATCH_KEYS},
    "options": [Either(S, {"letter": Text("[A-Za-z]"), "text": S, "rec": YES, "downside": S, "impact": S, "action": S,
                           "irreversible": YES})],
    "claims": [{"id": ID, "text": S, "source": S, "options": [S], "refs": [S]}],
    "verified": [{"claim": S, "how": S, "result": Text("held|refuted|unchecked")}],
    "subject": {"ref": S, "kind": S, "host": S, "state": S, "reviewDecision": S, "headSha": S, "updatedAt": WHEN, "pinnedAt": WHEN},
    "factsRefreshedAt": WHEN, "refreshedAt": WHEN, "refreshedBy": S, "table": TABLED,
}

# What the kit itself writes and leaves here: it is about this computer, or it is history. Any other name is printed.
LEFT = {
    "lane": set("""at acp acpHost account browseStopped cliSource compactedAt fallbackReason goalFile goalLaunchAt
        goalSnapshot goalSnapshotRetry goalState goalStoppedAt idleParked laneId lastActive lastWorking launchPending
        launchWasContinuation legacyLaneSession mode nightParked opencodeApi pane parkLeft parkedAt pid port
        restorePending resume resumedAt retiredArchive retiredAt retiredFrom retiredWhy role session_id sidSince
        startFromGoal status tools.asks tools.out toolsHalt toolsTyped transport""".split()),
    "call": set("""answer answeredAt appendedAt refreshes revisions subjectCheck table.kind table.token pr alerted
        hash""".split()),
    "reminder": set("kind token id state resolvedAt".split()),
}


class Pick:
    """Copies only what a list names. text(value) is what happens to each string that travels."""

    def __init__(self, kind, text, left=()):
        self.kind, self.text, self.left = kind, text, left
        self.unknown, self.held, self.keys = [], [], []

    def leave(self, at, name):
        field = ".".join([p for p in at if isinstance(p, str)] + [show_name(name)])
        if field not in self.left:
            self.unknown.append(field)

    def take(self, spec, v, at=()):
        """The copy of V, or None when it does not fit. None itself never travels."""
        if isinstance(spec, Either):
            for one in spec.specs:
                if type(v) is {dict: dict, Keyed: dict, list: list, Names: list}.get(type(one), str):
                    return self.take(one, v, at)
            return None
        if isinstance(spec, dict):
            if not isinstance(v, dict):
                return None
            out = {}
            for k, x in v.items():
                if k not in spec:
                    self.leave(at, k)
                elif x is not None:
                    got = self.take(spec[k], x, at + (k,))
                    if got is None:
                        self.leave(at, k)
                    else:
                        out[k] = got
            return out
        if isinstance(spec, Keyed):
            if not isinstance(v, dict):
                return None
            out = {}
            for n, (k, x) in enumerate(v.items(), 1):
                here = at + (n,)
                if not spec.pattern.fullmatch(k):
                    self.held.append("%s: a name this kit can't carry" % place(here))
                    continue
                got = self.take(spec.spec, x, here)
                if got is None:
                    self.held.append("%s: not text" % place(here))
                else:
                    out[self.string(k, here)] = got
            return out
        if isinstance(spec, Names):
            if not isinstance(v, list) or not all(isinstance(x, str) and x for x in v):
                return None
            return [self.string(x, at + (n,)) for n, x in enumerate(v, 1)]
        if isinstance(spec, list):
            if not isinstance(v, list):
                return None
            out = []
            for n, x in enumerate(v, 1):
                got = self.take(spec[0], x, at + (n,))
                if got is None:
                    self.leave(at, "(entry of another kind)")
                else:
                    out.append(got)
            return out
        if not spec.fits(v):
            return None
        return self.string(v, at) if isinstance(v, str) else v

    def string(self, v, at):
        if key_in(v):
            self.keys.append(place(at))
        return self.text(v)


def place(at):
    """("done", 4, "evidence") -> "done, entry 4, evidence". Only names from the lists above and numbers are in it."""
    return ", ".join("entry %d" % p if isinstance(p, int) else p for p in at) or "its name"


def show_name(name):
    """A field name for the screen. A name can hold a key as well, or anything else, so only a plain one is printed."""
    if name.startswith("(") or (re.fullmatch(r"[A-Za-z_][A-Za-z0-9_-]{0,39}", name) and not key_in(name)
                                and sum(c.isdigit() for c in name) < 6):
        return name
    return "(a name not shown)"


def show(text, limit=200):
    """TEXT as one safe line for the screen."""
    text = "".join(c if c.isprintable() else "?" for c in str(text))
    return text if len(text) <= limit else text[:limit - 3] + "..."


def tilde(path):
    home = os.path.expanduser("~").rstrip("/")
    return "~" + path[len(home):] if home and (path == home or path.startswith(home + "/")) else path


# ---- one item at a time ----------------------------------------------------------------------------------------------

def goal_problem(goal):
    """What `fleet-goal check` says about GOAL, or None."""
    with tempfile.NamedTemporaryFile("w", prefix="fleet-export.", suffix=".json") as f:  # mode 600, gone right after
        json.dump(goal, f)
        f.flush()
        try:
            done = subprocess.run([os.path.join(ROOT, "bin", "fleet-goal"), "check", f.name], stdout=subprocess.PIPE,
                                  stderr=subprocess.STDOUT, text=True, timeout=60)
        except subprocess.TimeoutExpired:
            raise Fail("fleet-goal check did not answer in a minute")
    return None if done.returncode == 0 else (done.stdout.strip() or "FAIL").splitlines()[0]


def prune_blocks(goal):
    """Drop a `blocks` id that names no phase or gate that travels (fleet-goal check refuses it)."""
    gates = goal.get("gates") or {}
    known = {p["id"] for p in goal.get("phases", []) if p.get("id")}
    known |= set(gates) if isinstance(gates, dict) else {g["id"] for g in gates if g.get("id")}
    for c in goal.get("openCalls", []) + goal.get("openForHuman", []):
        if "blocks" in c:
            c["blocks"] = [b for b in c["blocks"] if b in known]


def setting_strings(v, at, pick):
    """A setting the kit's own check let through, with each string checked and packed."""
    if isinstance(v, dict):
        return {k: setting_strings(x, at + (show_name(k),), pick) for k, x in v.items()}
    if isinstance(v, list):
        return [setting_strings(x, at + (n,), pick) for n, x in enumerate(v, 1)]
    return pick.string(v, at) if isinstance(v, str) else v


def toml(settings):
    """roles.toml text for what fleet_roles.read gives."""
    def value(v):
        if isinstance(v, list):
            return "[%s]" % ", ".join(value(x) for x in v)
        if isinstance(v, bool):
            return "true" if v else "false"
        return json.dumps(v) if isinstance(v, str) else repr(v)
    top = ["%s = %s" % (k, value(v)) for k, v in settings.items() if not isinstance(v, dict)]
    out = ["\n".join(top)] if top else []
    out += ["[%s]\n%s" % (t, "\n".join("%s = %s" % (k, value(v)) for k, v in kv.items()))
            for t, kv in settings.items() if isinstance(kv, dict) and kv]
    return "\n\n".join(out) + "\n"


def config_dir():
    return os.environ.get("FLEET_CONFIG_DIR") or os.path.join(
        os.environ.get("XDG_CONFIG_HOME") or os.path.expanduser("~/.config"), "fleet")


def read_json(path, empty):
    """The JSON in PATH, EMPTY when there is no file. Another kind of value, or damage, stops the export."""
    try:
        with open(path, encoding="utf-8") as f:
            v = json.load(f)
    except FileNotFoundError:
        return empty
    except (OSError, ValueError, RecursionError):
        raise Fail("can't read %s, so nothing was exported" % tilde(path))
    if not isinstance(v, type(empty)):
        raise Fail("%s is not in the form the kit writes, so nothing was exported" % tilde(path))
    return v


NAME_KEYS = rules_env.NAME_KEYS
NAME = Text(r"[^\x00-\x1f\x7f]{1,100}")
IDLE = Text(r"\d{1,6}[smh]")


def read_settings():
    """(name, value, problem) for each setting that has a file."""
    out = []
    path = roles.path()
    if os.path.exists(path):
        try:
            with open(path, encoding="utf-8") as f:
                settings, findings, _ = roles.read(f.read())
        except (OSError, UnicodeDecodeError):
            raise Fail("can't read %s, so nothing was exported" % tilde(path))
        lines = sorted({e.line for e in findings})
        settings = {k: v for k, v in settings.items() if v != {}}
        if settings:
            out.append(("roles", settings, "line %s" % ", ".join(map(str, lines)) if lines else None))
    try:
        values = rules_env.parse(os.path.join(config_dir(), "rules.env"))[2]
    except (rules_env.Bad, OSError):
        raise Fail("can't read the names in %s, so nothing was exported" % tilde(os.path.join(config_dir(), "rules.env")))
    got = {k: values[k] for k in NAME_KEYS if NAME.fits(values.get(k))}
    if got:
        out.append(("names", got, None))
    job = read_json(os.path.join(config_dir(), "browser-jobs.json"), {})
    got = {k: job[k] for k, ok in (("enabled", YES), ("idle", IDLE)) if k in job and ok.fits(job[k])}
    if got:
        out.append(("browserJobs", got, ", ".join(show_name(k) for k in job if k not in got) or None))
    off = read_json(desks_off.path(), {})
    got = {d: {k: e[k] for k, ok in (("since", WHEN), ("by", S), ("why", S)) if ok.fits(e.get(k))}
           for d, e in off.items() if d in desks_off.DESKS and d not in desks_retired.RETIRED and isinstance(e, dict)
           and not e.get("retired") and e.get("by") != "night"}  # the night's own marks end with the night
    if got:
        out.append(("desksOff", got, None))
    return out


# ---- the export ------------------------------------------------------------------------------------------------------

def digest(v):
    return hashlib.sha256(json.dumps(v, sort_keys=True, ensure_ascii=True, separators=(",", ":"),
                                     allow_nan=False).encode("ascii")).hexdigest()


def items_of(doc):
    """(kind, name, value) for each item, in file order."""
    for name, v in doc["settings"].items():
        yield "setting", name, v
    for v in doc["lanes"]:
        yield "lane", v["row"]["name"], v
    for v in doc["calls"]:
        yield "call", v["id"], v
    for n, v in enumerate(doc["reminders"], 1):
        yield "reminder", str(n), v


def contents(doc):
    rows = [{"kind": k, "name": n, "sha256": digest(v)} for k, n, v in items_of(doc)]
    head = {k: doc[k] for k in ("format", "kind", "kitVersion", "createdAt", "highestCall")}
    return [{"kind": "header", "name": "header", "sha256": digest([head, rows])}] + rows


class Export:
    def __init__(self, state, all_parked=False):
        self.state, self.all_parked = state, all_parked
        self.settings, self.lanes, self.calls, self.reminders = {}, [], [], []
        self.held, self.unknown, self.left, self.extra = [], {}, [], []
        self.live = self.waiting = self.parked = self.others = 0
        self.highest = 0

    def picked(self, kind, name, pick):
        """True when the item may travel; else it goes on the held list with the place."""
        why = ["something shaped like a key (%s)" % p for p in dict.fromkeys(pick.keys)] + pick.held
        if why:
            more = "" if len(why) < 4 else " and %d more" % (len(why) - 3)
            self.held.append((kind, name, "; ".join(why[:3]) + more))
            return False
        for field in pick.unknown:
            self.unknown.setdefault((kind, field), set()).add(name)
        return True

    def gather(self):
        self.gather_settings()
        self.gather_lanes()
        self.gather_calls()
        self.gather_reminders()
        return self

    def gather_settings(self):
        for name, value, problem in read_settings():
            pick = Pick("setting", pack)
            value = setting_strings(value, (name,), pick)
            if self.picked("setting", name, pick):
                self.settings[name] = value
                if problem:
                    self.left.append("%s: what the kit can't use there (%s)" % (name, problem))

    def gather_lanes(self):
        rows = read_json(roster.roster_path(self.state), {})
        loops = read_json(os.path.join(self.state, "pr-loops.json"), {}).get("loops")
        loops = {e.get("lane") for e in loops.values() if isinstance(e, dict)} if isinstance(loops, dict) else set()
        pr_lanes = 0
        for name, row in sorted(rows.items()):
            if not isinstance(row, dict) or row.get("role") != "worker":
                continue
            live = row.get("status") == "live"
            halt = row.get("toolsHalt") or {}
            paused = row.get("goalState") == "stopped" and "wait" in halt and halt.get("sid") == row.get("session_id")  # by the kit, while it waits
            unfinished = row.get("status") == "parked" and (row.get("goalState") == "active" or paused)
            waits = unfinished and (
                row.get("startFromGoal") is True or os.path.exists(os.path.join(self.state, "goal-wait", name + ".json")))
            if not (live or unfinished):
                continue
            label = name if names.is_lane_name(name) and not key_in(name) else "(a lane whose name is not shown)"
            path = row.get("goalFile")
            if not isinstance(path, str) or not os.path.isfile(path):
                if live or waits:
                    self.left.append("lane %s: it has no goal file to start from" % label)
                continue
            try:
                with open(path, encoding="utf-8") as f:
                    goal = json.load(f)
                if not isinstance(goal, dict):
                    raise ValueError
            except (OSError, ValueError, RecursionError):
                if live or waits or self.all_parked:
                    self.held.append(("lane", label, "its goal file can't be read"))
                continue
            if name in loops or goal.get("prLoop") or goal.get("prLanes"):
                pr_lanes += 1
                continue
            if not (live or waits or self.all_parked):
                self.others += 1
                continue
            if self.lane(name, label, row, goal):
                if live:
                    self.live += 1
                elif waits:
                    self.waiting += 1
                else:
                    self.parked += 1
        if pr_lanes:
            self.left.append("%d PR lane%s (set PR sweeps up again there)" % (pr_lanes, "s"[:pr_lanes != 1]))

    def lane(self, name, label, row, goal):
        if row.get("name") != name or not names.is_lane_name(name):
            self.held.append(("lane", label, "its name in the roster does not match"))
            return False
        pick = Pick("lane", pack, LEFT["lane"])
        lost = launch_tools.damaged(row.get("tools"))
        out = pick.take(ROW, {k: v for k, v in row.items() if k != "tools" or not lost})
        goal_pick = Pick("goal", pack)
        new = goal_pick.take(GOAL, goal)
        pick.keys += ["goal: " + p for p in goal_pick.keys]
        pick.held += ["goal: " + p for p in goal_pick.held]
        pick.unknown += ["goal." + f for f in goal_pick.unknown]
        prune_blocks(new)
        if not pick.keys and not pick.held:
            if "cli" not in out or not os.path.isabs(row.get("dir") or ""):
                pick.held.append("its roster row has no usable CLI or folder")
            elif goal_problem(new):
                pick.held.append("its goal file does not pass fleet-goal check without what stays here")
        if not self.picked("lane", label, pick):
            return False
        launch = {}
        try:
            with open(os.path.join(self.state, "launch", name + ".launch.json"), encoding="utf-8") as f:
                launch = json.load(f)
        except (OSError, ValueError, RecursionError):
            pass
        mcp = launch.get("mcp") if isinstance(launch, dict) else None
        extra = bool(isinstance(launch, dict) and launch.get("env")) or bool(
            isinstance(mcp, dict) and (mcp.get("add") or mcp.get("only")))
        if extra:
            self.extra.append(name)
        if lost:
            self.left.append("lane %s: its saved tool answer can't be read, so it starts with everything there" % label)
        self.lanes.append({"row": out, "goal": new, "extraSettings": extra})
        return True

    def gather_calls(self):
        rows, damaged = mesh._with_decisions(lambda r, d: ([dict(x) for x in r], list(d)), write=False, with_damage=True,
                                             repair=False)
        if damaged:
            raise Fail("the call list holds a damaged line, so nothing was exported: run fleet decisions doctor first")
        self.highest = int(mesh.next_decision_id(rows, damaged)[1:]) - 1
        last = {}
        for row in rows:
            last[row["id"]] = row
        drafts = 0
        for cid, row in last.items():
            if row.get("status") not in ("open", mesh.TABLED):
                continue
            if row.get("sendApproval") or row.get("outboxDraftId"):
                drafts += 1
                continue
            pick = Pick("call", pack, LEFT["call"])
            out = pick.take(CALL, row)
            if not {"id", "question", "status"} <= set(out) or (row["status"] == mesh.TABLED) != ("table" in out):
                pick.held.append("it is not in the form the kit writes")
            label = cid if re.fullmatch(CALL_ID, str(cid)) else "(a call whose number is not shown)"
            if self.picked("call", label, pick):
                self.calls.append(out)
        if drafts:
            self.left.append("%d call%s about a draft (drafts stay here)" % (drafts, "s"[:drafts != 1]))

    def gather_reminders(self):
        folder = os.path.join(self.state, "table")
        for name in sorted(os.listdir(folder)) if os.path.isdir(folder) else []:
            if not re.fullmatch(r"T[0-9a-f]{32}\.json", name):
                continue
            item = read_json(os.path.join(folder, name), {})
            if item.get("state") != "tabled":
                continue
            pick = Pick("reminder", pack, LEFT["reminder"])
            out = pick.take(WORK, item)
            if not {"owner", "at", "trigger", "reason", "title", "next"} <= set(out) or len(out["trigger"]) != 2:
                pick.held.append("it is not in the form the kit writes")
            if self.picked("reminder", name[:9], pick):
                self.reminders.append(out)

    def document(self):
        doc = {"format": FORMAT, "kind": KIND, "kitVersion": kit_version(), "createdAt": mesh.now(),
               "highestCall": self.highest, "contents": [], "settings": self.settings, "lanes": self.lanes,
               "calls": self.calls, "reminders": self.reminders}
        doc["contents"] = contents(doc)
        return doc

    def lines(self):
        tabled = sum(c["status"] == mesh.TABLED for c in self.calls)
        parked = ", %d other parked" % self.parked if self.all_parked else ""
        labels = {"roles": "roles.toml", "names": "names", "browserJobs": "the browser-job switch",
                  "desksOff": "which desks are off"}
        out = ["  settings   %s" % (", ".join(labels[k] for k in self.settings) or "none"),
               "  lanes      %d  (%d live, %d parked while they wait%s)" % (len(self.lanes), self.live, self.waiting, parked)]
        out += ["               %s" % lane["row"]["name"] for lane in self.lanes]
        out += ["  calls      %d tabled, %d open; the highest number used is Q%d" % (tabled, len(self.calls) - tabled, self.highest),
                "  reminders  %d" % len(self.reminders)]
        if self.held:
            out.append("Held back (fix it and export again, or leave it here)")
            out += ["  %-8s %s   %s" % row for row in self.held]
        if self.unknown:
            out.append("Left out (fields that are not on the list)")
            out += ["  %s %s   in %d" % (kind, field, len(who)) for (kind, field), who in sorted(self.unknown.items())]
        stays = list(self.left)
        if self.extra:
            stays.append("env or MCP settings of %s (set them again there)" % ", ".join(self.extra))
        if self.others:
            stays.append("%d other parked lane%s with an unfinished goal (add them with --all-parked)"
                         % (self.others, "s"[:self.others != 1]))
        stays.append("sign-ins, keys, relay pairing, drafts, PR sweeps, inbox sources, sessions, history")
        return out + ["Stays here"] + ["  " + s for s in stays]


def kit_version():
    try:
        with open(os.path.join(ROOT, "VERSION")) as f:
            return f.read().strip() or "unknown"
    except OSError:
        return "unknown"


def write_file(path, text):
    """A new file at PATH, mode 600, whole or not at all. Never over something that is there, a link included."""
    folder = os.path.dirname(os.path.abspath(path))
    if os.path.lexists(path):
        raise Fail("%s is there already: pick another name" % tilde(path))
    if not os.path.isdir(folder):
        raise Fail("there is no folder %s" % tilde(folder))
    fd, tmp = tempfile.mkstemp(prefix=".fleet-export.", dir=folder)  # mkstemp makes it mode 600
    try:
        with os.fdopen(fd, "w", encoding="ascii") as f:
            f.write(text)
            f.flush()
            os.fsync(f.fileno())
        try:
            os.link(tmp, path)
        except FileExistsError:
            raise Fail("%s is there already: pick another name" % tilde(path))
    finally:
        os.unlink(tmp)


def main(argv=None):
    ap = argparse.ArgumentParser(allow_abbrev=False, prog="fleet export", description="Show, or write with --to, one file that holds this "
                                 "fleet's lanes, calls, reminders and settings for another computer.")
    ap.add_argument("--to", metavar="FILE", help="write the file (mode 600); without it nothing is written")
    ap.add_argument("--all-parked", action="store_true", help="also take the other parked lanes whose goal is not finished")
    args = ap.parse_args(argv)
    try:
        if args.to is not None and os.path.lexists(args.to):
            raise Fail("%s is there already: pick another name" % tilde(args.to))
        export = Export(mesh.state_dir(), args.all_parked).gather()
        if args.to is None:
            print("Preview only, nothing written.")
        else:
            write_file(args.to, json.dumps(export.document(), indent=1, ensure_ascii=True, allow_nan=False) + "\n")
        print("\n".join(export.lines()))
        print(READ_FIRST)
        if args.to is None:
            print("Write it: fleet export --to ~/fleet-export.json" + (" --all-parked" if args.all_parked else ""))
        else:
            print("OK wrote %s (only you can read it). Next, on the other computer: fleet import %s"
                  % (show(tilde(args.to)), show(os.path.basename(args.to))))
    except (Fail, OSError) as e:
        reason = e if isinstance(e, Fail) else "%s (%s)" % (e.strerror, show(tilde(str(e.filename or "a file"))))
        print("FAIL export: %s" % reason, file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())

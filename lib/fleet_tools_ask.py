"""A lane asks for a tool it was started without, and ROUTE or the human answers (issue #1135).

  fleet tools [LANE]                         what a lane was given, what its last start left out, what it asked for
  fleet tools ask NAME --why TEXT            a worker lane, for itself only
  fleet tools add LANE NAME[,NAME] [--why TEXT] [--now]
  fleet tools deny ID --why TEXT             ROUTE, or the human in their own shell

The records are in the lane's roster row, `tools.asks` and `tools.adds`, written in one locked update each. An add is an
answer, not a tool: a CLI reads its tool set when it starts, so lib/fleet_tools_apply.py closes the lane at a safe moment
and opens it again on its own session. Until that has seen the tool, the ask is `coming` and nothing says that the lane
has it. INTERFACES.md, "Lean tools", 7 and 8.
"""
import argparse
import json
import os
import re
import shlex
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)
import fleet_artifact_tool  # noqa: E402
import fleet_caller  # noqa: E402
import fleet_compact_cap  # noqa: E402
import fleet_launch_tools as launch  # noqa: E402
import fleet_mcp_direct  # noqa: E402
import fleet_mesh  # noqa: E402
import fleet_pause  # noqa: E402
import fleet_roles  # noqa: E402
import fleet_roster  # noqa: E402
import fleet_tools  # noqa: E402
from fleet_tools import BROWSER, ToolsError  # noqa: E402

OPEN, COMING, APPROVED, DENIED = "open", "coming", "approved", "denied"  # coming: a yes whose tool isn't there yet
MARK = "toolsPending"  # the row's record of an add that is on its way (lib/fleet_tools_apply.py)
STEPS = ("waiting", "live", "closing", "opening", "back", "telling")
ON_ITS_WAY = "approved, on its way, not there yet"
ID = re.compile(r"T([1-9][0-9]{0,8})")
WHY_MAX = 300
LATE, LATE_BY = 1800, "fleet:late"  # a probe's ask that nobody answered is closed then, and by whom its row says it was
USAGE = "usage: fleet tools [LANE] | fleet tools ask NAME --why TEXT\n" \
        "       fleet tools add LANE NAME[,NAME] [--why TEXT] [--now] | fleet tools deny ID --why TEXT   (ROUTE or the human)"


class Refused(Exception):
    """Nothing was changed, and why."""


class Nothing(Exception):
    """Nothing to change: it is already so."""


class _Moved(Exception):
    """The row is another lane's by now, or on another CLI: look again."""


# ---- the row -----------------------------------------------------------------------------------------------------

def _good_ask(a):
    return isinstance(a, dict) and all(isinstance(a.get(k), str) for k in ("id", "name", "state", "why", "by")) \
        and isinstance(a.get("answer"), (str, type(None))) and bool(ID.fullmatch(a["id"])) \
        and a["state"] in (OPEN, COMING, APPROVED, DENIED)


def _tools(name, row):
    """The row's `tools`, whole, or Refused: a record that can't be read is a human's to mend, never overwritten."""
    rec = row.get("tools")
    if rec is None:  # a lane from before the answers: only the kit's own block and the Artifact tool can be out
        out = launch.probe_out(row.get("cli") or "claude", gen=row.get("opencodeApi")) if _is_probe(row) else _blocked(row) + _artifact_out(name, row)
        return {"answer": launch.UNANSWERED, "out": out, "by": None, "at": None, "adds": [], "asks": []}
    asks, out = (rec.get("asks"), rec.get("out")) if isinstance(rec, dict) else (None, None)
    if launch.damaged(rec) or not (asks is None or isinstance(asks, list) and all(map(_good_ask, asks))) \
            or not (out is None or isinstance(out, list) and all(isinstance(n, str) for n in out)):
        raise Refused("the saved tools of %s can't be read in its roster row, so nothing is changed there. Look at "
                      "`tools` of %s in %s and mend it" % (name, name, fleet_roster.roster_path(launch.state_dir())))
    adds = list(rec.get("adds") or [])
    if out is None:  # an imported lane that has not started here: each add waits for that start
        out = adds + [n for n in (_blocked(row) + _artifact_out(name, row) if rec["answer"] == launch.UNANSWERED and not _is_probe(row) else [])
                      if n not in adds]
    return dict(rec, adds=adds, asks=[dict(a) for a in asks or []], out=list(out))


def _unstarted(row):
    """An imported lane that has not started here yet: its record has no `out`, and only a start writes one."""
    return isinstance(row.get("tools"), dict) and row["tools"].get("out") is None


def _again(row, ask):
    """This ask is open again, as if it had not been answered. A probe's waits its full time once more (`againAt`)."""
    ask["state"] = OPEN
    for k in ("answer", "answeredAt", "answeredBy"):
        ask.pop(k, None)
    if _is_probe(row):
        ask["againAt"] = launch._now()


def _late(tools, names):
    """An ask nobody answered in time that these names would answer after all. Its probe was told to finish without."""
    return next((a for a in tools["asks"] if a["state"] == DENIED and a.get("answeredBy") == LATE_BY
                 and (a["name"] in names or "all" in names or a["name"] == "all")), None)


def _csv(value):
    return launch._csv(value) if isinstance(value, str) else []


def _blocked(row):
    """The launcher's own block in a Claude lane without an answer."""
    kept = _csv(row.get("keepTools"))
    return ["tool:" + t for t in _csv(row.get("blockedTools")) if t in launch.BLOCK and t not in kept] \
        if row.get("cli") in (None, "claude") else []


def _is_worker(row):
    return row.get("role") in (None, "", "worker")


def _is_probe(row):
    return row.get("role") == "probe"


def _role(row):
    return "probe" if _is_probe(row) else "worker"


def _held_back(row, tools):
    """What a lane without an answer doesn't have: the launcher's own block in a worker, and in a probe whatever of the
    read-only list it was started without."""
    return [n for n in tools["out"] if n not in tools["adds"]] if _is_probe(row) else _blocked(row)


def _lane(roster, name):
    """The row of a worker or a probe that can still get a tool, or Refused."""
    if "@" in name:
        raise Refused("%s is a lane of another fleet: its own ROUTE answers there" % ascii(name))
    row = roster.get(name)
    if not isinstance(row, dict):
        raise Refused("no lane %s in the roster" % ascii(name))
    if not (_is_worker(row) or _is_probe(row)):
        raise Refused("%s is a %s: its tools are its role's, only a worker's or a probe's can change" % (name, one_line(str(row["role"]))))
    if row.get("status") in ("done", "archived"):
        raise Refused("%s is %s, so nothing was changed or sent. A new lane gets its tools at its launch" % (
            name, row["status"]))
    if fleet_mesh.move_pending(name):
        raise Refused("%s is being moved to another CLI right now. Try again when that is done" % name)
    return row


def _load():
    """The roster, only to look at. A damaged one is said, not read as empty."""
    path = fleet_roster.roster_path(launch.state_dir())
    try:
        with open(path, encoding="utf-8") as f:
            roster = json.load(f)
    except FileNotFoundError:
        return {}
    except (OSError, ValueError) as e:
        raise Refused("can't read %s: %s" % (path, e))
    if not isinstance(roster, dict):
        raise Refused("%s is not a JSON object" % path)
    return roster


def _next_id(roster):
    """Under the roster lock. The counter is written before the row, so a crash in between skips a number and never
    gives one twice. A counter that is gone, damaged or beyond any id starts above every id in the roster and the log."""
    path = os.path.join(launch.state_dir(), "tools-asks.seq")
    seen = [0]
    for row in roster.values():
        rec = row.get("tools") if isinstance(row, dict) else None
        asks = rec.get("asks") if isinstance(rec, dict) else None
        for a in asks if isinstance(asks, list) else []:
            m = ID.fullmatch(str(a.get("id"))) if isinstance(a, dict) else None
            seen += [int(m.group(1))] if m else []
    try:
        with open(path, encoding="utf-8") as f:
            n = int(f.read())
        if not 0 <= n < 10 ** 8:
            raise ValueError(n)
        seen.append(n)
    except (OSError, ValueError):
        try:
            with open(os.path.join(launch.state_dir(), "tools-log.jsonl"), encoding="utf-8", errors="replace") as f:
                seen += [int(m) for ln in f for m in re.findall(r'"event": "ask".*"id": "T([1-9][0-9]{0,8})"', ln)]
        except OSError:
            pass
    n, tmp = max(seen) + 1, "%s.%d" % (path, os.getpid())
    with open(tmp, "w", encoding="utf-8") as f:
        f.write("%d\n" % n)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)
    return "T%d" % n


def _change(name, look, edit):
    """look(row) -> what this box has, outside the lock; edit(roster, row, tools, seen) -> a result, under it. The row's
    `tools` is written whole with what edit changed; an exception writes nothing."""
    def key(row):
        return [row.get(k) for k in ("laneId", "cli", "dir", "opencodeApi")]

    for _ in range(5):
        row = _lane(_load(), name)
        _tools(name, row)  # a damaged record is said before anything else
        before, seen, got = key(row), look(row), []

        def apply(roster):
            now = dict(_lane(roster, name))
            if key(now) != before:
                raise _Moved()
            tools = _tools(name, now)
            got.append(edit(roster, now, tools, seen))
            if _unstarted(now):
                tools["out"] = None
            roster[name] = dict(now, tools=tools)
            return roster
        try:
            fleet_roster.update(apply, launch.state_dir())
            return got[-1]
        except _Moved:
            continue
        except (OSError, fleet_roster.RosterLockTimeout, fleet_roster.RosterUnreadable) as e:
            raise Refused("nothing was saved: %s" % e)
    raise Refused("%s keeps changing. Try again in a moment" % name)


def _log(event, lane, **more):
    try:
        with open(os.path.join(launch.state_dir(), "tools-log.jsonl"), "a", encoding="utf-8") as f:
            f.write(json.dumps(dict({"at": launch._now(), "event": event, "lane": lane}, **more)) + "\n")
    except OSError as e:
        sys.stderr.write("WARN could not write tools-log.jsonl: %s\n" % e)


# ---- what can be given -------------------------------------------------------------------------------------------

def _lane_env(name):
    """The env the lane was launched with (--env), which its next start gets again."""
    env = launch._load(os.path.join(launch.state_dir(), "launch", name + ".launch.json"), []).get("env")
    return {k: v for k, v in env.items() if isinstance(v, str)} if isinstance(env, dict) else {}


def _artifact_env(name):
    """The lane's own --env for the Artifact tool, which has the last word at its start: True (off), False, or None."""
    own = _lane_env(name).get(fleet_artifact_tool.ENV)
    return None if own is None else fleet_compact_cap.truthy(own)


def _artifact_out(name, row):
    """Is a Claude lane from before the answers without the Artifact tool? Its row doesn't say, so this goes by what its
    next start would do. A start writes it into `out` (publish_lane_launch in bin/fleet)."""
    off = _artifact_env(name)
    if off is None:
        off = "Artifact" not in _csv(row.get("keepTools")) and fleet_artifact_tool.lane() == "off"
    return ["tool:Artifact"] if off and row.get("cli") in (None, "claude") else []


def _full(row):
    """A CLI that leaves nothing out, whatever the answer. Never so for a probe: its role is a list of what it has."""
    return "" if _is_probe(row) else "%s starts with everything" % row["cli"] if row.get("cli") in ("kiro", "agy") else \
        "OpenCode 2 starts with everything" if row.get("opencodeApi") == "v2" else ""


def _waiting(tools):
    """Approved, and the last start didn't give it: a name of the answer or an add that is in `out`."""
    names = _answered(tools) + tools["adds"]
    if "all" in names and "all" not in tools["out"]:  # it had `all`, so what is out was asked for by name beside it
        names += [n for n in tools["out"] if n != "tool:Artifact"]
    return [n for n in dict.fromkeys(names) if n in tools["out"]]


def _answered(tools):
    return [] if tools["answer"] == launch.UNANSWERED else [_plain(n) for n in fleet_tools._split(tools["answer"])]


class Box:
    """What the lane's CLI has on this box, and what may be given of it."""

    def __init__(self, name, row, names):
        self.name, self.cli, self.unread = name, row.get("cli") or "claude", []
        self.full = _full(row)
        self.v2 = row.get("opencodeApi") == "v2"
        env, cwd = _lane_env(name), row["dir"] if row.get("dir") and isinstance(row["dir"], str) else os.getcwd()
        try:
            denied = launch._denied(self.cli, fleet_roles.mcp_deny_strict(_role(row)))
            if _is_probe(row):
                self._read_only(denied)
                return
            self.b = launch._box_here(self.cli, cwd, denied, names, env)
            box, deny, _, _ = launch._servers(self.cli, cwd, env, denied, self.unread, self.b)
        except (fleet_roles.McpDenyError, ToolsError) as e:
            raise Refused(str(e))
        self.known = fleet_tools._Names("worker", self.cli, box, deny, {})
        self.choices = ["all"] + [n for n in self.known.choices if n not in ("desktop", "base", "tool:Monitor")
                                  and not self.known.elsewhere(n)]

    def _read_only(self, denied):
        """A probe: the fixed list and nothing else (lib/fleet_tools.py), whatever its CLI has on this box."""
        try:
            servers = fleet_tools.probe_servers(fleet_mcp_direct.load())
        except fleet_mcp_direct.ConfigError as e:
            raise Refused("mcp.json: %s" % e)
        self.b, self.known = None, fleet_tools._Names("probe", self.cli, [], denied, servers)
        elsewhere = self.known.elsewhere
        self.known.elsewhere = lambda n: elsewhere(n) or self.v2 and n in fleet_tools.PROBE_EXTRAS
        self.choices = ["all"] + [n for n in self.known.choices if n != "base" and not self.known.elsewhere(n)]

    def covers(self, have, name):
        """Does a lane with these names have this one already?"""
        if name in ("base", "tool:Monitor") or (name == "skills" and self.cli == "codex"):  # as they are, whatever the answer
            return True
        have = [_plain(n) for n in have]
        return self.known.order(have + [name]) == self.known.order(have)

    def check(self, names, strict):
        """The names as the row spells them, or Refused with the reason. strict: an add, which also has to work at the
        next start. An ask runs inside the lane, whose own config hides what is left out."""
        for n in names:
            if not n.isprintable():  # a server's name can come from any project's file, and this one would go into ROUTE's pane
                raise Refused("%s: a name with control characters or line breaks can't be asked for or added" % ascii(n))
            why = self.known.why_not(n, True) if n else "the name is empty"
            if not why and self.known.elsewhere(n):
                why = "%s can't give a lane %s" % (self.cli, n)
            elif not why and strict:
                why = self._off(_plain(n))
                if why:
                    raise Refused(why)
            if why:
                raise Refused(self._explain(n, why))
        return list(dict.fromkeys(map(_plain, names)))

    def _off(self, name):
        if name == "tool:Artifact":
            files = [x["file"] for x in fleet_artifact_tool.blocked_by()[0]]
            return "tool:Artifact is switched off in the human's own Claude settings (%s)" % ", ".join(files) if files else None
        if not self.b:
            return None
        here = [s["on"] for n, s in self.b.servers.items()
                if (launch._is_browser(n) if name == "browser" else "mcp:" + n == name)]
        if here and not any(here):
            return "%s is switched off in the lane's own %s config" % (name, self.cli)
        if name == "browser" and not here and not any(map(launch._is_browser, fleet_mcp_direct.load()["servers"])):
            return "browser: the lane's %s config has no cdp-toolkit server" % self.cli
        return None

    def _explain(self, name, why):
        if "[mcp_deny]" in why:
            return why + ". If the work can't go on without it, ROUTE opens a call for the human in DECIDE"
        if "is blocked for a" in why or "only at launch" in why or "never named" in why:
            return why
        if self.unread:
            why += "\ncan't read %s, so what is in it is not known" % ", ".join(dict.fromkeys(self.unread))
        close = [c for c in ("tool:" + name, "mcp:" + name) if c in self.choices]
        return "%s\ntake: %s" % (why, _s(close or self.choices))


def _plain(name):
    return "browser" if name == "mcp:" + BROWSER else name


def _given(box, tools, have, name):
    """Do these names give it? Not when the last start left it out all the same: web, taken back while agents stayed."""
    return box.covers(have, name) and (name not in tools["out"] or box.covers(_waiting(tools), name))


def _still_out(box, row, tools, names):
    """Those of the names that neither the answer nor an add gives. For a lane without an answer only the launcher's own
    block is out, and `all` means that block."""
    if box.full:
        raise Nothing("nothing to add: %s, whatever the answer" % box.full)
    if box.cli == "claude" and "tool:Artifact" in names:
        off = _artifact_env(box.name)
        if off:
            raise Refused("tool:Artifact is switched off by the --env %s that %s was started with, and each start gets that "
                          "again" % (fleet_artifact_tool.ENV, box.name))
        if off is False:  # it has the tool, whatever the answer
            names = [n for n in names if n != "tool:Artifact"]
    if tools["answer"] != launch.UNANSWERED:
        have = fleet_tools._split(tools["answer"]) + tools["adds"]
        if box.cli == "claude" and not _unstarted(row) and "tool:Artifact" not in tools["out"]:
            have.append("tool:Artifact")  # roles.toml artifact_tool = "on" gave it, whatever the answer
        return [n for n in names if not _given(box, tools, have, n)]
    if box.cli != "claude" and not _is_probe(row):
        raise Nothing("nothing to add: %s was started without an answer, so with everything" % box.name)
    out = _held_back(row, tools) + [n for n in tools["out"] if n == "tool:Artifact"]
    if "all" in names:
        names = names + [n for n in out if n != "tool:Artifact"]
    return [n for n in dict.fromkeys(names) if n in out and n not in tools["adds"]]


def _waits(box, row, tools, name):
    """Is it one of _waiting, or does such a name bring it?"""
    waiting = _waiting(tools)
    if tools["answer"] == launch.UNANSWERED:
        return name in waiting or name == "all" and bool(waiting) and not _held_back(row, tools)
    given = [n for n in _answered(tools) + tools["adds"] if n not in waiting]
    return name in waiting or bool(waiting) and box.covers(waiting, name) and (name in tools["out"] or not box.covers(given, name))


def _why_not(box, name):
    try:
        box.check([name], True)
    except Refused as e:
        return str(e).splitlines()[0]
    return None


def _needs(tools, ask, names):
    """Those of the names this ask can't do without: its own, and each tool for the `all` of a lane without an answer."""
    if ask["name"] == "all" and tools["answer"] == launch.UNANSWERED:
        return [n for n in names if n != "tool:Artifact"]
    return [n for n in names if n == ask["name"]]


def _lost(tools, asks, more=()):
    """{id: the names this ask needs and the last start left out}, but for those the next reopen brings."""
    lost = {a["id"]: _needs(tools, a, [n for n in tools["out"] if n not in more]) for a in asks}
    return {i: names for i, names in lost.items() if names}


def _yes(mark, name):
    """The words of ROUTE's yes that this name of the mark stands on: itself, or the `all` that brought it."""
    return (mark.get("yes") or {}).get(name) or [name]


def _own_name(box, row, tools, names):
    """Of these, the ones that wait only through a wider name: they are added by their own name too."""
    if tools["answer"] == launch.UNANSWERED:
        return []
    names = [n for n in dict.fromkeys(names) if n != "all" and n not in _waiting(tools) and _waits(box, row, tools, n)]
    _add(row, tools, names)
    return names


def _add(row, tools, names, has=False):
    """Put them in the row. A name the last start knew nothing of goes into `out` too: `out` is worked out anew at every
    start, so a name in both adds and out is one that waits for a reopen. has: the lane has it already, only not for good."""
    tools["adds"] += [n for n in names if n not in tools["adds"]]
    tools["out"] += [n for n in names if n not in tools["out"] and not has]
    if tools["answer"] == launch.UNANSWERED and not _is_probe(row):  # what its reopen goes by
        row["keepTools"] = ",".join(dict.fromkeys(_csv(row.get("keepTools")) + [n[len("tool:"):] for n in names]))


# ---- the text ----------------------------------------------------------------------------------------------------

def one_line(text):
    text = " ".join("".join(c if c.isprintable() else " " for c in text).split())
    return text if len(text) <= WHY_MAX else text[:WHY_MAX - 3] + "..."


def _s(names):
    return ", ".join(launch._shown(n) for n in names)


def _deliver(sender, to, text, key=None):
    """(did it arrive, what the mailbox says)"""
    try:
        said = fleet_mesh.deliver(sender, to, text, **({"message_key": key} if key else {}))
    except Exception as e:  # noqa: BLE001  the record stands, and the caller hears that nobody was told
        return False, "%s: %s" % (type(e).__name__, e)
    return re.match(r"(reopened \S+; )?(delivered|queued)", said) is not None and "reopen FAILED" not in said, said


def asked_text(ask, before, probe=False):
    text = '%s: %s asks for %s. Its words: "%s"' % (ask["id"], ask["by"], launch._shown(ask["name"]), ask["why"])
    if before:
        text += ' It was denied before, %s: "%s"' % (before["id"], before.get("answer") or "")
    text += "\nYes: fleet tools add %s %s\nNo: fleet tools deny %s --why TEXT\nUnsure means add." % (
        shlex.quote(ask["by"]), shlex.quote(ask["name"]), ask["id"])
    return text + (" It is a probe and waits for your answer. After %d minutes it finishes without the tool." % (
        LATE // 60) if probe else "")


def wait_line(row, what):
    if not row.get("goalFile"):
        return "end your turn"
    return 'run `fleet-goal wait %s --on ROUTE --reason "tools %s"`' % (shlex.quote(str(row["goalFile"])), what)


def _tail(row, what):
    if _is_probe(row):
        return "Go on with your question."
    text = "This answers %s only: any other hold ROUTE set, such as a PUBLISH GO, still stands." % what
    if row.get("goalFile") and (row.get("cli") == "opencode" or row.get("transport") == "acp"):  # nothing re-arms their goal
        text += " Go on with %s, but not with a step ROUTE still holds." % row["goalFile"]
    return text


def _who(kind):
    return "" if kind == "route" else " by the human"


def approved_text(ids, names, why, row, kind, had=False, live=False):
    """What the lane hears, once, after a check has seen the tools. had: its last start didn't leave them out. live: given
    in the running session (OpenCode 1), without a reopen."""
    what = " and ".join(ids) or _s(names)
    text = "%s approved%s: %s.%s" % (what, _who(kind), _s(names), " Why: %s." % why.rstrip(".") if why else "")
    if had:
        return "%s Your last start didn't leave it out, so there is no reopen to wait for: go on. %s" % (text, _tail(row, what))
    text += " Added: %s. Try it now, even if it failed before; if it isn't there, %s." % (
        _s(names), "say so in your report" if _is_probe(row) else "tell ROUTE what you see (peer_send)")
    if live:
        text += " You have it in this session; your subagents may not."
    else:
        text += " Your session was closed and opened again for it. The \"Left out here\" line from your first start no longer counts " \
            "for %s, even if you still read it there, also after a compaction." % _s(names)
    return "%s %s" % (text, _tail(row, what))


WITHOUT = "Finish your question with the tools you have, and say in your report what you could not check."


def late_text(ask):
    """What a probe hears when nobody answered its ask."""
    return "%s is closed: nobody answered your ask for %s in %d minutes. %s" % (ask["id"], launch._shown(ask["name"]), LATE // 60, WITHOUT)


def denied_text(ask, row, kind):
    return "%s denied%s: %s. Why: %s. Go on without it. %s" % (
        ask["id"], _who(kind), launch._shown(ask["name"]), ask["answer"].rstrip("."),
        WITHOUT if _is_probe(row) else _tail(row, ask["id"]))


# ---- the verbs ---------------------------------------------------------------------------------------------------

def _asker():
    """The lane above this process, by what the roster knows of it, never by its settings."""
    _, why, name = fleet_caller.resolve_caller_lane()
    if not name:
        raise Refused("only a lane can ask, for itself, and none was found here: %s. If you are one, tell ROUTE which tool "
                      "and why (peer_send)" % why)
    return name


def ask(name, why, lane=None):
    """lane: a probe, which asks through its own MCP server (lib/fleet_probe.py) and has no shell to be found by."""
    why = one_line(why)
    if not why:
        raise Refused("say what you need it for: %s" % ("why" if lane else "fleet tools ask NAME --why TEXT"))
    if "," in name:
        raise Refused("one tool per ask, so that ROUTE can say yes to one and no to another")
    lane = lane or _asker()

    def look(row):
        box = Box(lane, row, [name])
        return box, box.check([name], False)[0]

    def edit(roster, row, tools, seen):
        box, one = seen
        same = [a for a in tools["asks"] if a["name"] == one]
        if _is_probe(row):
            late = _late(tools, [one])
            if late:
                raise Refused("%s was closed: %s. Go on without it. %s" % (late["id"], late.get("answer") or "", WITHOUT))
            wide = [a for a in tools["asks"] if a["state"] in (OPEN, COMING) and a["name"] != one and "all" in (a["name"], one)]
            if wide:  # two asks for one tool could get two answers
                raise Nothing("%s, for %s, covers this and %s. Wait for that one" % (wide[0]["id"], launch._shown(wide[0]["name"]),
                              "ROUTE has not answered yet" if wide[0]["state"] == OPEN else "is " + ON_ITS_WAY))
        for a in same:
            if a["state"] == OPEN:
                raise Nothing("asked already, %s: ROUTE has not answered yet" % a["id"])
            if a["state"] == DENIED and _is_probe(row):  # else it could wait for ever, one ask after the other
                raise Refused("%s was answered with no: %s. Go on without it. %s" % (a["id"], a.get("answer") or "no reason given", WITHOUT))
        if not _still_out(box, row, tools, [one]):
            if isinstance(row.get(MARK), dict) and any(a["state"] == COMING for a in same) or _coming(row, one):
                raise Nothing("%s is %s. You hear it when it is there. Keep working on the rest; when nothing else is left, %s" % (
                    launch._shown(one), ON_ITS_WAY, wait_line(row, "reopen")))
            if _waits(box, row, tools, one):
                raise Nothing("%s is approved already. It comes when this session is closed and opened again: when nothing "
                              "else is left, %s" % (launch._shown(one), wait_line(row, "reopen")))
            raise Nothing("%s: your last start didn't leave it out. If it doesn't work, %s" % (
                launch._shown(one), "say so in your report" if _is_probe(row) else "tell ROUTE what you see (peer_send)"))
        new = {"id": _next_id(roster), "name": one, "why": why, "state": OPEN, "at": launch._now(), "by": lane}
        tools["asks"].append(new)
        return new, ([a for a in same if a["state"] == DENIED] or [None])[-1], row

    new, before, row = _change(lane, look, edit)
    _log("ask", lane, id=new["id"], name=new["name"], why=why)
    ok, said = _deliver(lane, fleet_mesh.orch_name(), asked_text(new, before, _is_probe(row)))
    print("Asked, %s. Keep working on the rest. When nothing is left, or at a good stopping point, %s." % (
        new["id"], wait_line(row, new["id"])))
    if row.get("goalFile"):
        print("That tells the kit it may close and reopen you in this session; background commands and monitors will end.")
    if _is_probe(row):
        print("You are not stopped while it is open. You hear the answer here; after %d minutes without one you go on without it." % (LATE // 60))
        return 0  # if ROUTE didn't hear it, its reminders say it
    if ok:
        return 0
    print("ROUTE may not have heard it (%s). Send it with peer_send:\n%s" % (said, asked_text(new, before)), file=sys.stderr)
    return 1


def _answerer():
    try:
        return fleet_caller.tools_caller()
    except fleet_caller.NotAllowed as e:
        raise Refused("only ROUTE, or the human in their own shell, can add or deny a tool: %s" % e)


def _only_by_all(tools, names):
    """Of these, the ones that by the asks alone stand on a yes to `all` and on none of their own (a lane without an answer)."""
    asks = tools.get("asks") if isinstance(tools, dict) else None
    asks = [a for a in asks if isinstance(a, dict)] if isinstance(asks, list) else []
    if not any(a.get("name") == "all" and a.get("state") in (COMING, OPEN) for a in asks) or tools.get("answer") != launch.UNANSWERED:
        return []
    return [n for n in names if n not in [a.get("name") for a in asks if a.get("state") in (COMING, APPROVED)]]


def _record(row):
    """The row's record of an add, or None when there is none to go on with. A damaged part of it is written anew from the row:
    an add that is still left out is on its way, and so is an ask that is `coming`. So a lane that was closed for its add
    comes back, and a yes or a no to another ask loses nothing."""
    m, tools = row.get(MARK), row.get("tools")
    if not isinstance(m, dict):
        return None
    m, tools = dict(m), tools if isinstance(tools, dict) and not launch.damaged(tools) else {}
    words = lambda v: isinstance(v, list) and all(isinstance(x, str) for x in v)
    bad = [k for k in ("names", "ids") if not words(m.get(k))]
    bad += [k for k in ("more", "moreIds", "missing", "missingIds", "sent", "nowFor") if m.get(k) and not words(m[k])]
    bad += ["more"] if m.get("moreIds") and not m.get("more") else []  # an ask for the next reopen, and no name
    for k in bad:
        m[k] = [x for x in m[k] if isinstance(x, str)] if isinstance(m.get(k), list) else []
    if m.get("step") not in STEPS:  # nobody knows how far it was: from the start, with all of it
        m.update(step="waiting", names=m["names"] + (m.get("more") or []), ids=m["ids"] + (m.get("moreIds") or []), more=[], moreIds=[])
        bad += ["names", "ids"]
    adds, out = tools.get("adds") or [], tools.get("out")
    left = [n for n in adds if out is None or words(out) and n in out]
    # what one reopen brings is in `names` until that is over, and what was added since is in `more`
    for k, other in (("names", "more"), ("more", "names")):
        if k in bad and m["step"] not in (("back", "telling") if k == "names" else ("waiting",)):
            m[k] = m[k] + [n for n in left if n not in m[k] + (m.get(other) or [])]
    if "names" in bad and m["step"] == "waiting" and not m["names"]:
        return None
    every = [a for a in tools["asks"] if _good_ask(a)] if isinstance(tools.get("asks"), list) else []
    asks = [a for a in every if a["state"] == COMING]
    if "names" in bad and m["step"] == "telling":  # seen already, so the lane still hears of what it asked for
        m["names"] += [n for n in dict.fromkeys(a["name"] for a in every if a["id"] in m["ids"] and a["state"] == APPROVED) if n not in m["names"]]
    for k, ids in (("names", "ids"), ("more", "moreIds")):
        carried = [i for x in ("ids", "moreIds", "missingIds") for i in m.get(x) or []]
        lost = [a["id"] for a in asks if a["id"] not in carried and _needs(tools, a, m.get(k) or [])]
        if lost:
            m[ids] = (m.get(ids) or []) + lost
    if type(m.get("tries")) is not int:
        m["tries"] = 0
    names = (m["names"] if m["step"] not in ("back", "telling") else []) + (m.get("more") or [])  # those _settle keeps a yes for
    yes = {n: v for n, v in m["yes"].items() if words(v)} if isinstance(m.get("yes"), dict) else {}
    m["yes"] = {**yes, **{n: ["all"] for n in _only_by_all(tools, [n for n in names if n not in yes])}}
    return m


def _on_its_way(row):
    mark = _record(row) or {}
    return (mark.get("names") or []) + (mark.get("more") or [])


def close_late(lane, which, now):
    """Close a probe's ask that nobody has answered, under the roster lock: a yes or a no that came first stands, and one
    that comes after is refused by add() and deny(). -> was it closed now"""
    def edit(roster, row, tools, seen):
        for a in tools["asks"]:
            if a["id"] == which and a["state"] == OPEN and _is_probe(row):
                a.update(state=DENIED, answeredAt=now, answeredBy=LATE_BY, answer="nobody answered in %d minutes" % (LATE // 60),
                         tell=["lane", "route"])
                return a
        raise Nothing("it is answered")
    try:
        found = _change(lane, lambda row: None, edit)
    except (Nothing, Refused):
        return False
    _log("ask-late", lane, id=which, name=found["name"])
    return True


def _told(lane, which, left):
    """Keep in the row who hasn't heard of this answer yet."""
    def edit(roster, row, tools, seen):
        for x in tools["asks"]:
            if x["id"] == which:
                x.pop("tell", None)
                x.update({"tell": left} if left else {})
    try:
        _change(lane, lambda row: None, edit)
    except Refused:  # said by its key only once, so another try does no harm
        pass


def _answer_key(lane, ask, to):
    return "tool-ask-%s-%s-%s-%s" % ("late" if ask.get("answeredBy") == LATE_BY else "no", lane, ask["id"], to)


def tell_late(lane, over=False):
    """Say a no or a close to a probe, and the close to ROUTE, each once: what could not be written then is written now.
    over: the probe has reported, so only ROUTE still has something to hear."""
    try:
        row = _lane(_load(), lane)
        waiting = [a for a in _tools(lane, row)["asks"] if isinstance(a.get("tell"), list) and a["state"] == DENIED]
    except Refused:  # nothing could be saved there either, and it would be said at every tick
        return
    for a in waiting:
        name, late = launch._shown(a["name"]), a.get("answeredBy") == LATE_BY
        texts = {"lane": (lane, late_text(a) if late else denied_text(a, row, str(a.get("answeredBy") or "route").split(":", 1)[0])), "route": (fleet_mesh.orch_name(), "%s closed: nobody answered %s's ask for %s in %d "
                 "minutes. The probe finishes without it and says in its report what it could not check. Nothing to do." % (
                     a["id"], lane, name, LATE // 60))}
        left = []
        for to in a["tell"]:
            if to in texts and not (over and to == "lane"):
                try:
                    # wake_existing: a run that was killed after it wrote the message may not have woken anybody yet
                    said = fleet_mesh.deliver("fleet", *texts[to], reopen=False, wake_existing=True, message_key=_answer_key(lane, a, to))
                    ok = re.match(r"delivered|queued", said) is not None
                except Exception:  # noqa: BLE001  tried again
                    ok = False
                left += [] if ok else [to]
        _told(lane, a["id"], left)


def _still_asks(lane, row):
    import fleet_tools_watch as watch
    if _is_probe(row) and watch.over(lane):
        raise Refused("%s is a probe and its question is over, so no tool helps it now. Nothing was changed or sent" % lane)


def _coming(row, name):
    return name in _on_its_way(row)


def _tell_lane(lane, text, done, key=None):
    ok, said = _deliver(fleet_mesh.orch_name(), lane, text, *[key] * bool(key))  # in ROUTE's name, whoever answers: a wait on ROUTE goes by it
    print(done)
    if ok:
        print("Told %s: %s" % (lane, said))
        return 0
    if key:
        print("It is saved, but %s was not told (%s). The next fleet tick tells it." % (lane, said), file=sys.stderr)
        return 1
    print("It is saved, but %s was not told (%s). Send it with peer_send:\n%s" % (lane, said, text), file=sys.stderr)
    return 1


def _can_reopen(lane, row):
    """An add that needs a reopen is refused at once when no reopen can bring it."""
    if "desktop" in _csv(row.get("needs")):
        raise Refused("%s has the desktop, and such a lane is never closed and opened again. For another tool it needs a fresh "
                      "lane" % lane)
    if fleet_pause.on():
        raise Refused("the fleet is paused, so no lane is closed or opened now. Add it after fleet resume")
    if not row.get("session_id") and not _unstarted(row):
        raise Refused("%s has no session id in its row, so it could not come back on its own session" % lane)


def _find_lost(box, row, tools, mark):
    """The asks with a yes that no record carries, since it was lost. -> (those whose tool is there by now: they are over,
    those that go on with the next record). Any other is open again, as if it had not been answered."""
    carried = [i for k in ("ids", "moreIds", "missingIds") for i in (mark or {}).get(k) or []]
    there, on = [], []
    for a in [a for a in tools["asks"] if a["state"] == COMING and a["id"] not in carried]:
        out = _lost(tools, [a]).get(a["id"]) or []
        if all(_waits(box, row, tools, n) for n in out) and (out or not _unstarted(row)):  # one that never started has nothing yet
            a["state"] = APPROVED
            (on if out else there).append(a)
        else:
            _again(row, a)
    return there, on


def _part_of_all(box, row, tools, good):
    """A probe asked for `all` and gets some names of it: that is the answer to its ask, which from here on is one for the
    first of them it hasn't got yet, so a close, a no, a failure and a lost record go the way of any ask."""
    part = [a for a in tools["asks"] if a["state"] == OPEN and a["name"] == "all"] if _is_probe(row) and "all" not in good else []
    first = part and [n for n in good if _coming(row, n) or _waits(box, row, tools, n) or n in _still_out(box, row, tools, good)][:1]
    if not first:
        return []
    for a in part:
        a["name"] = first[0]
    return part


def add(lane, given, why, now=False):
    import fleet_tools_apply as apply
    kind, name = _answerer()
    names, why = [n.strip() for n in given.split(",")], one_line(why)

    def look(row):
        box = Box(lane, row, names)
        return box, box.check(names, True)

    def edit(roster, row, tools, seen):
        coming = [a for a in tools["asks"] if a["state"] == COMING]
        _still_asks(lane, row)
        late = _late(tools, seen[1])
        if late:
            raise Refused("%s was closed unanswered after %d minutes, and %s was told to finish without %s. Nothing was changed or sent" % (
                late["id"], LATE // 60, lane, launch._shown(late["name"])))
        row[MARK] = mark = _record(row)  # None too for a damaged one, which nothing would ever bring: this yes writes it anew
        if mark and mark.get("laneId") and row.get("laneId") and mark["laneId"] != row["laneId"]:
            mark = None  # an earlier lane's of this name
        there, on = _find_lost(seen[0], row, tools, mark)
        part = []
        try:
            part = _part_of_all(seen[0], row, tools, seen[1])
            got = change(row, tools, seen, mark, on)
        except Nothing:
            for a in part:
                a["name"] = "all"
            for a in on:
                a["state"] = COMING
            if not there and all(a["state"] == COMING for a in coming):
                raise
            got = [], [], row, False
        return (*got, there, [a for a in coming if a["state"] == OPEN])

    def change(row, tools, seen, mark, done):
        box, good = seen
        before = list(tools["adds"])
        new = _still_out(box, row, tools, good)
        _add(row, tools, new)
        new += _own_name(box, row, tools, [n for n in good if n not in new])
        have = fleet_tools._split(tools["answer"]) + tools["adds"]
        had = []
        # agents brings web, all brings everything: an ask that such a name answers is added by its own name too, so from
        # here on each ask goes by its name alone. One that would be refused stays open,
        # too. Not one that went back while `all` stayed: that takes a yes to it, or to `all` once more
        own = [n for n in have if n in tools["out"]] + ["all"] * ("all" in good)
        asked = [a["name"] for a in tools["asks"] if a["state"] == OPEN and a["name"] not in good
                 and _given(box, tools, have, a["name"]) and (a["name"] not in tools["out"] or box.covers(own, a["name"]))]
        refused = [n for n in asked if tools["answer"] != launch.UNANSWERED and _why_not(box, n)]
        new += _own_name(box, row, tools, [n for n in asked if n not in refused])
        for a in tools["asks"]:
            if a["name"] in refused:
                continue
            if a["state"] == OPEN and (a["name"] in good or tools["answer"] != launch.UNANSWERED and a["name"] in asked
                                       or a["name"] in tools["adds"]
                                       or a["name"] == "all" and tools["answer"] == launch.UNANSWERED and not _held_back(row, tools)):
                a.update(state=APPROVED, answeredAt=launch._now(), answeredBy="%s:%s" % (kind, name), answer=why)
                done.append(a)
                if a["name"] == "tool:Artifact" and a["name"] not in tools["adds"]:
                    _add(row, tools, [a["name"]], has=True)  # a setting gave it since the ask; the yes outlasts that setting
                    had.append(a["name"])
        # a lane without an answer never has `all` in its row, only the tools: the mark goes by those, or `all` would outlast them
        single = lambda ns: [m for n in ns for m in (_waiting(tools) if n == "all" and tools["answer"] == launch.UNANSWERED else [n])]
        wait = list(dict.fromkeys(single([n for n in good if _waits(box, row, tools, n)])))
        old = {n: _yes(mark, n) for n in _on_its_way(row)} if mark else {}
        mine = [a["name"] for a in tools["asks"] if a["state"] in (APPROVED, COMING)]

        def words(n):  # what this yes says for it: --now and a later deny go by that, not by what it brings
            by_name = n in good or n in mine or n in before and n not in old
            return [n] * by_name + ["all"] * ("all" in good and n != "all" and tools["answer"] == launch.UNANSWERED) or old.get(n) or [n]
        # an `all` that stands already waits for nothing, but --now said with it is for what it brings and is on its way
        stands = [n for n in good if now and n not in new + wait]
        brought = [n for n in old if stands and n not in wait and _waits(box, row, tools, n) and box.covers(stands, n)
                   and not set(old[n]) & set(mark.get("nowFor") or [])]
        # it was seen, but one more start left it out before the lane was told: this yes is for the next reopen
        lost = [n for n in wait if mark and mark.get("step") == "telling" and n in mark["names"] and n not in (mark.get("more") or [])]
        if not (new or done or brought or lost or any(set(words(n)) - set(old.get(n) or []) or now and
                                   set(words(n)) & set(good) - set(mark.get("nowFor") or []) for n in wait)):
            raise Nothing("nothing to add, so nothing was changed or sent: %s" % (
                "%s is %s, for %s" % (_s(wait), ON_ITS_WAY, lane) if wait else
                "%s gets %s at its first start here anyway" % (lane, _s(good)) if _unstarted(row) else
                "the last start of %s didn't leave out %s" % (lane, _s(good))))
        # what it has already stays out of the mark, else a reopen that fails would take it away
        said = list(dict.fromkeys(new + had + wait + brought + single([a["name"] for a in done if _waits(box, row, tools, a["name"])]))) or good
        ids = [a["id"] for a in done]
        yes, now_for = {n: list(dict.fromkeys((old.get(n) or []) + words(n))) for n in said}, list(good) if now else []
        for n in yes if stands else ():
            if not set(good) & set(yes[n]) and box.covers(stands, n):
                now_for += [w for w in yes[n] if w not in now_for]
        if any(_waits(box, row, tools, n) for n in said + [a["name"] for a in done]):
            _can_reopen(lane, row)
            for a in done:
                a["state"] = COMING
            if mark:  # one reopen brings them all
                # past the check, `names` is what was seen and is told as added: a new one waits for the next reopen
                to = ("more", "moreIds") if mark.get("step") in ("back", "telling") else ("names", "ids")
                mark = dict(mark, **{k: list(dict.fromkeys((mark.get(k) or []) + v)) for k, v in zip(to, (said, ids))})
                mark.update(yes=dict(mark.get("yes") or {}, **yes), nowFor=list(dict.fromkeys((mark.get("nowFor") or []) + now_for)))
                if to[0] == "names":
                    mark.update(why=why or mark.get("why") or "")
                else:
                    mark.update(moreWhy=why or mark.get("moreWhy") or "")
                mark.pop("waits", None)
            else:
                mark = apply.new_mark(said, ids, why, "%s:%s" % (kind, name), now_for, row.get("laneId"), yes)
            row[MARK] = _settle(mark)
            return said, ids, row, True
        return said, ids, row, False

    new, ids, row, later, there, again = _change(lane, look, edit)
    rc = 0
    if again:
        print("The yes to %s of %s was lost, and its tool isn't there. It is open again: fleet tools add or fleet tools deny." % (
            ", ".join("%s (%s)" % (a["id"], launch._shown(a["name"])) for a in again), lane))
        _log("add-reopened", lane, ids=[a["id"] for a in again], names=[a["name"] for a in again], by="%s:%s" % (kind, name))
    if there:  # told on its own: this yes may be for another tool
        got, names = [a["id"] for a in there], list(dict.fromkeys(a["name"] for a in there))
        _log("add-settled", lane, ids=got, names=names, by="%s:%s" % (kind, name))
        rc = _tell_lane(lane, approved_text(got, names, "", row, kind, had=True), "%s has %s already (%s), though the record of that add "
                        "was lost. That ask is over." % (lane, _s(names), ", ".join(got)))
    if not new:
        return rc
    _log("add", lane, ids=ids, names=new, why=why, by="%s:%s" % (kind, name))
    done = "Approved for %s: %s%s. " % (lane, _s(new), " (%s)" % ", ".join(ids) if ids else "")
    move = " From then on it can't move to a CLI without cdp-toolkit." if "browser" in new else ""
    if not later:
        return max(rc, _tell_lane(lane, approved_text(ids, new, why, row, kind, had=True), done + "Its last start didn't leave it "
                                  "out, so it needs no reopen." + move))
    done += "It is on its way, not there yet. "
    if row.get("status") == "parked" or fleet_mesh.stopped(row, lane):
        done += "%s isn't running: it is opened for this if it waits for it, else its next start brings it." % lane
    else:
        done += "The kit closes %s and opens it again on its own session once its turn is over and nothing runs in it, or it waits " \
            "for this." % lane
        if not now and row.get("cli") not in (None, "claude"):
            done += " %s doesn't show whether a background command runs, so if it doesn't wait for this: fleet tools add %s %s --now " \
                "(that ends such a command, never a turn)." % (row["cli"], shlex.quote(lane), shlex.quote(",".join(new)))
    print("%s%s\n%s hears it once a check has seen it. How far it is: fleet tools %s" % (done, move, lane, lane))
    apply.spawn(lane)
    return rc


def deny(which, why):
    kind, name = _answerer()
    why = one_line(why)
    if not ID.fullmatch(which):
        raise Refused("deny takes the id of an ask, such as T7: fleet tools deny ID --why TEXT")
    if not why:
        raise Refused("say why, the lane reads it: fleet tools deny %s --why TEXT" % which)
    lane = _find(which)

    def edit(roster, row, tools, seen):
        _still_asks(lane, row)
        row[MARK] = _record(row)
        for a in tools["asks"]:
            if a["id"] == which:
                if a["state"] not in (COMING, OPEN):
                    raise Refused("%s is answered already: %s was %s%s. Nothing was changed or sent" % (
                        which, launch._shown(a["name"]), a["state"], " (%s)" % a["answer"] if a.get("answer") else ""))
                again = _cancel(lane, row, tools, a) if a["state"] == COMING or _brings(row, tools, a) else []
                a.update(state=DENIED, answeredAt=launch._now(), answeredBy="%s:%s" % (kind, name), answer=why)
                if _is_probe(row):  # until it has heard it: a tick says it when this run can't
                    a["tell"] = ["lane"]
                return a, row, again
        raise Refused("%s has no ask %s any more" % (lane, which))

    found, row, again = _change(lane, lambda row: None, edit)
    _log("deny", lane, id=which, name=found["name"], why=why, by="%s:%s" % (kind, name))
    rc = _tell_lane(lane, denied_text(found, row, kind), "Denied, %s: %s for %s.%s" % (
        which, launch._shown(found["name"]), lane, " Open again, since it asked for that too: %s." % ", ".join(
            "%s (%s)" % (a["id"], launch._shown(a["name"])) for a in again) if again else ""),
        _answer_key(lane, found, "lane") if _is_probe(row) else None)
    if rc == 0 and _is_probe(row):
        _told(lane, which, [])
    return rc


def _settle(mark):
    """`yes` and `nowFor` hold only what a name of the mark still goes by, and `now` follows from them."""
    names, more = mark["names"], mark.get("more") or []
    if mark.get("step") in ("back", "telling"):  # that reopen is over, and so is the --now said for it: ROUTE may add the same once more
        names = []
    mark["yes"] = {n: _yes(mark, n) for n in names + more}
    mark["nowFor"] = [w for w in mark.get("nowFor") or [] if any(w in ws for ws in mark["yes"].values())]
    mark["now"] = any(w in mark["yes"][n] for n in names or more for w in mark["nowFor"])
    return mark


def _brings(row, tools, ask):
    """Is a yes to this `all` still bringing tools, though the ask is open again (one of its tools was denied)?"""
    mark = row.get(MARK)
    if not isinstance(mark, dict) or ask["name"] != "all" or tools["answer"] != launch.UNANSWERED:
        return False
    there = mark.get("step") in ("back", "telling")
    return any("all" in _yes(mark, n) for n in (mark.get("more") or []) + ([] if there else mark["names"]))


def _cancel(lane, row, tools, ask):
    """Take back a yes whose tool is still on its way, as long as nothing was closed for it. -> an ask for `all` of a lane
    without an answer, which this leaves without one of its tools: it is open again."""
    mark, name = row.get(MARK), ask["name"]
    if isinstance(mark, dict) and name in (mark.get("sent") or []):
        raise Refused("%s is being given to %s in its running session, so it can't be denied any more. Nothing was changed or sent" % (
            launch._shown(name), lane))
    # it waits for the next reopen
    later = isinstance(mark, dict) and (ask["id"] in (mark.get("moreIds") or []) or any(
        name in _yes(mark, n) for n in mark.get("more") or []))
    if isinstance(mark, dict) and mark.get("step") not in ("waiting", "live") and not later:
        raise Refused("%s was closed for %s a moment ago and comes back with it, so it can't be denied any more. Nothing was "
                      "changed or sent" % (lane, launch._shown(name)))
    rest = [n for n in tools["adds"] if n != name]
    order = fleet_tools._Names(_role(row), row.get("cli") or "claude", [], [], {}).order
    wider = [n for n in rest if order([n, name]) == order([n])]
    names = [name]
    if name == "all" and tools["answer"] == launch.UNANSWERED and isinstance(mark, dict):  # its tools, but for those with a yes of their own
        names = [n for n in mark["more" if later else "names"] if _yes(mark, n) == ["all"]]
        if mark.get("laneId") and row.get("laneId") and mark["laneId"] != row["laneId"]:  # a new lane with that name was never given them
            names = [n for n in names if n in tools["adds"]]
    elif name == "all" and _only_by_all(tools, _waiting(tools)):  # its record was lost
        names = _only_by_all(tools, _waiting(tools))
    elif wider or name not in tools["adds"]:
        raise Refused("%s was added to %s as part of %s, so it can't be taken back alone. Nothing was changed or sent" % (
            launch._shown(name), lane, _s(wider or tools["adds"])))
    tools["adds"] = [n for n in tools["adds"] if n not in names]
    if tools["answer"] == launch.UNANSWERED and not _is_probe(row):
        row["keepTools"] = ",".join(n for n in _csv(row.get("keepTools")) if "tool:" + n not in names)
    if isinstance(mark, dict):
        ns, ids = ("more", "moreIds") if later else ("names", "ids")
        mark = _settle(dict(mark, **{ns: [n for n in mark[ns] if n not in names], ids: [i for i in mark.get(ids) or [] if i != ask["id"]],
                                     "yes": {n: [w for w in _yes(mark, n) if w != name] for n in _on_its_way(row) if n not in names}}))
        again = [a for a in tools["asks"] if a is not ask and a["state"] == COMING and a["id"] in mark[ids]
                 and (_needs(tools, a, names) if a["name"] == "all" and tools["answer"] == launch.UNANSWERED else
                      a["name"] not in tools["adds"] + _answered(tools))]
        mark[ids] = [i for i in mark[ids] if i not in [a["id"] for a in again]]
        for a in again:
            _again(row, a)
        row[MARK] = mark if mark["names"] or later else None
        return again
    return []


def _find(which):
    bad = []
    for n, row in _load().items():
        if isinstance(row, dict) and row.get("tools") is not None:
            try:
                if any(a["id"] == which for a in _tools(n, row)["asks"]):
                    return n
            except Refused as e:
                bad.append(str(e))
    raise Refused("\n".join(["no lane in the roster has an ask %s. A lane that was forgotten took its asks along" % which] + bad))


def show(lane):
    roster = _load()
    if lane is None:
        lane = fleet_caller.resolve_caller_lane()[2]
        if not isinstance(roster.get(lane), dict) or not (_is_worker(roster[lane]) or _is_probe(roster[lane])):
            return _show_open(roster)
    row = roster.get(lane)
    if not isinstance(row, dict):
        raise Refused("no lane %s in the roster" % ascii(lane))
    if not (_is_worker(row) or _is_probe(row)):
        raise Refused("%s is a %s: its tools are its role's" % (lane, one_line(str(row["role"]))))
    tools, cli = _tools(lane, row), row.get("cli") or "claude"
    print("%s (%s)" % (lane, cli))
    print("given at launch: %s" % (("no answer, so the usual set of a probe" if _is_probe(row) else "no answer, so everything but what is left out") if tools["answer"] == launch.UNANSWERED
                                   else _s(fleet_tools._split(tools["answer"]))))
    names, full = fleet_tools._Names(_role(row), cli, [], [], {}), _full(row)
    order, waiting = names.order, _waiting(tools)
    since = [n for n in tools["adds"] if n not in waiting]
    left = [n for n in tools["out"] if not waiting or order(waiting + [n]) != order(waiting)]
    never = {n: "%s can't give it" % cli for n in waiting + since if names.elsewhere(n)}
    for n in waiting + since:  # one from a newer kit, or one a role file blocks since; the servers aren't looked at here
        if n not in never and n != "browser" and not n.startswith("mcp:") and names.why_not(n, False):
            never[n] = names.why_not(n, False)
    if "tool:Artifact" in waiting and "tool:Artifact" not in never and _artifact_env(lane):
        never["tool:Artifact"] = "the lane's own --env %s switches it off" % fleet_artifact_tool.ENV
    waiting, since = [[n for n in x if n not in never] for x in (waiting, since)]
    if full:
        since, waiting, never = [], [], {}
        if tools["adds"]:
            print("approved: %s" % _s(tools["adds"]))
        left = ["nothing, %s it has" % full]
    if since:
        print("approved, and the last start didn't leave it out: %s" % _s(since))
    mark = row.get(MARK) if isinstance(row.get(MARK), dict) else {}
    coming = [n for n in waiting if n in _on_its_way(row)]
    waiting = [n for n in waiting if n not in coming]
    if coming:
        print("%s: %s%s" % (ON_ITS_WAY, _s(coming), " (now: %s)" % one_line(str(mark["waits"])) if mark.get("waits") else ""))
    if waiting:
        print("approved, comes with the next reopen: %s%s" % (_s(waiting), " (a server only if this box can give it then)" if any(
            n == "browser" or n.startswith("mcp:") for n in waiting) else ""))
    for n, why in never.items():
        print("approved, but %s: %s" % (why, launch._shown(n)))
    print("left out: %s" % ("known once it has started here" if _unstarted(row) else _s(left) or "nothing"))
    for a in tools["asks"]:
        print("asked: %s %s, %s%s" % (a["id"], launch._shown(a["name"]), ON_ITS_WAY if a["state"] == COMING else a["state"],
                                      ": " + one_line(a["answer"]) if a.get("answer") else ""))
    return 0


def _show_open(roster):
    n = 0
    for lane, row in roster.items():
        if not isinstance(row, dict) or row.get("tools") is None or row.get("status") in ("done", "archived"):
            continue
        try:
            asks = [a for a in _tools(lane, row)["asks"] if a["state"] == OPEN]
        except Refused as e:
            print("WARN %s" % e)
            continue
        for a in asks:
            n += 1
            print('%s %s: %s, "%s"' % (a["id"], lane, launch._shown(a["name"]), one_line(a["why"])))
    if not n:
        print("no lane waits for a tool. One lane: fleet tools LANE")
    return 0


class _Parser(argparse.ArgumentParser):
    def error(self, message):
        self.exit(2, "fleet tools: %s\n%s\n" % (message, USAGE))


def main(argv):
    if argv in (["-h"], ["--help"], ["help"]):
        print(USAGE)
        return 0
    try:
        if argv[:1] not in (["ask"], ["add"], ["deny"]):
            if len(argv) > 1 or argv[:1] and argv[0].startswith("-"):
                sys.stderr.write(USAGE + "\n")
                return 2
            return show(argv[0] if argv else None)
        p = _Parser(prog="fleet tools " + argv[0], usage=USAGE[len("usage: "):], allow_abbrev=False)
        for k in {"ask": ("name",), "add": ("lane", "names"), "deny": ("id",)}[argv[0]]:
            p.add_argument(k)
        p.add_argument("--why", default="")
        if argv[0] == "add":
            p.add_argument("--now", action="store_true")
        o = p.parse_args(argv[1:])
        if argv[0] == "ask":
            return ask(o.name, o.why)
        return add(o.lane, o.names, o.why, o.now) if argv[0] == "add" else deny(o.id, o.why)
    except Nothing as e:
        print(e)
        return 0
    except Refused as e:
        sys.stderr.write("refused: %s\n" % e)
        return 1

"""Which tools a worker or a probe gets for ROUTE's answer, on each CLI, with every safety block put on last.

  resolve(role, cli, answer, adds=(), servers=(), denied=(), probe_servers=None, saved=False,
          own_env=None) -> dict

answer and adds are names, a comma list or a list: `all`, or `base` plus any of skills, agents (brings web), web,
browser, desktop, mcp:NAME, tool:NAME. servers are the MCP servers this box has, denied is what `fleet roles mcp-deny
--strict ROLE` printed, probe_servers is {server: [its read-only tools]}, own_env is the env the person set themselves
(their shell and their settings files). The caller passes them all in: this file reads nothing of the box but the kit's
own role files. INTERFACES.md ("Lean tools") has the shape of the result.

A name that is unknown, blocked, or not on this box is a ToolsError; one this CLI can't give is a NotOnThisCli. With
saved=True (an answer read back from the roster) such a name is dropped with a note instead, so a lane can still reopen.
The blocks are the role files' denies, the ask-the-human tools and [mcp_deny]. _put_blocks_last adds them to the
finished set, so nothing before it can lift one, `all` and a wrong line in the tables here included.
Python 3.9+, stdlib only.
"""
import json
import os
import re
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)
import fleet_roles  # noqa: E402

ROLES_DIR = os.path.join(os.path.dirname(HERE), "roles")
CLIS = ("claude", "codex", "opencode", "kiro", "agy")
GROUPS = ("base", "skills", "agents", "web", "browser", "desktop")
BROWSER = "cdp-toolkit"
OWN_SERVERS = fleet_roles.STRICT_KEEP
HUMAN_TOOLS = ("AskUserQuestion", "EnterPlanMode")  # they wait for a human who isn't there

# Claude's tools by the name that gives them
CLAUDE = {"agents": ("Agent", "Task"), "web": ("WebSearch", "WebFetch"),
          "tool:Workflow": ("Workflow",), "tool:ScheduleWakeup": ("ScheduleWakeup",),
          "tool:ReportFindings": ("ReportFindings",)}
OPENCODE = {"agents": ("task",), "web": ("webfetch", "websearch", "codesearch")}
# No answer takes the skills away: a lane that can't see a skill's name may report DONE without it. On Claude, without
# `skills` this cap keeps every name in the list and drops nearly all descriptions (as roles/decide.claude.json does)
SKILLS_CAP = {"SLASH_COMMAND_TOOL_CHAR_BUDGET": "3000"}
# Artifact has its own switch (an env variable, lib/fleet_artifact_tool.py) and isn't in `all`. Monitor is in base.
CLAUDE_ONLY = ("tool:Workflow", "tool:ScheduleWakeup", "tool:ReportFindings", "tool:Artifact", "tool:Monitor")

# Probes: an allow list. The extras are read-only; what each CLI calls them. No entry: that CLI can't give it (yet).
PROBE_BASE = {"claude": ("Read", "Grep", "Glob", "WebFetch")}
# The advisor is no tool of the allow list: Claude's API adds it by itself, unless this switch is on.
PROBE_EXTRAS = {"advisor": {"claude": ()}, "web": {"claude": ("WebSearch",), "opencode": ("websearch",)}}
# The second key, for what an extra brings: a name that isn't here too gets no probe a tool, whatever PROBE_EXTRAS says.
# Only a tool that reads and can do nothing else belongs here: no shell, no edit, no subagent, no sending, no decision.
PROBE_READS = {"claude": PROBE_BASE["claude"] + ("WebSearch",), "opencode": ("websearch",)}
NO_ADVISOR = "CLAUDE_CODE_DISABLE_ADVISOR_TOOL"

_norm = fleet_roles.norm_server
_TOOL = re.compile(r"[A-Za-z][A-Za-z0-9_-]*")
_ALL_SKILLS = re.compile(r"skill(\(\*\))?", re.I)  # a deny of the whole Skill tool; Skill(name) is one skill


class ToolsError(ValueError):
    """The answer can't be used; the text says why and what can be named."""


class NotOnThisCli(ToolsError):
    """Good names this CLI can't give (names): the launcher falls back or refuses, as for --needs."""

    def __init__(self, cli, names):
        self.cli, self.names = cli, names
        ToolsError.__init__(self, "%s can't give a lane %s" % (cli, ", ".join(names)))


def _uniq(items):
    return list(dict.fromkeys(items))


def probe_servers(cfg):
    """{server: [its read-only tools]} from mcp.json (lib/fleet_mcp_direct.py load): only what is listed for probes there
    and names its tools. A server without such a list, or with a gateway tool that runs any other, is none for a probe."""
    own, out = {_norm(x) for x in OWN_SERVERS}, {}
    for s in cfg["roles"].get("probe") or []:
        tools = (cfg["servers"].get(s) or {}).get("tools")
        if _norm(s) not in own and _plain_tools(tools):
            out[s] = list(tools)
    return out


def _plain_tools(tools):
    return isinstance(tools, (list, tuple)) and bool(tools) and all(
        isinstance(t, str) and _TOOL.fullmatch(t) and not t.endswith("call_tool") for t in tools)


def _strings(what, value):
    if not isinstance(value, (list, tuple)) or not all(isinstance(x, str) and x for x in value):
        raise ToolsError("%s must be a list of names" % what)
    return list(value)


def _denied(value):
    """[mcp_deny]'s names. One that --strict would never print means the list was split or read wrong: an error, since
    a block under a wrong name blocks nothing."""
    own = {_norm(x) for x in OWN_SERVERS}
    for x in _strings("denied", value):
        if not fleet_roles._MCP_NAME.fullmatch(x) or x.lower().startswith("mcp:"):
            raise ToolsError("denied: %s is no server name; pass what `mcp-deny --strict` printed" % ascii(x))
        if _norm(x) in own:
            raise ToolsError("denied: %s is the fleet's own server, which stays on" % ascii(x))
    return list(value)


# ---- the role files' own blocks ----------------------------------------------------------------------------------

def _role_text(name):
    try:
        with open(os.path.join(ROLES_DIR, name), encoding="utf-8") as f:
            return f.read()
    except (OSError, ValueError) as e:
        raise ToolsError("can't read the role file %s (%s), so its blocks are not known" % (name, e))


def _role_part(name, *path):
    """The non-empty list or table at path in a role's JSON file. Not there: an error, never "no blocks"."""
    try:
        part = json.loads(_role_text(name))
        for k in path:
            part = part[k]
    except (ValueError, KeyError, TypeError) as e:
        if isinstance(e, ToolsError):
            raise
        part = None
    if not part or not isinstance(part, (list, dict)):
        raise ToolsError("the role file %s has no %s, so its blocks are not known" % (name, ".".join(path)))
    return part


def _codex_blocks(name):
    """What a Codex profile switches off, nested as in the file: each `key = false` and tool list of its [features],
    [tools.*] and [mcp_servers.*] tables. Python 3.9 has no TOML reader, so a line this can't read there is an error."""
    out, table, quoted = {}, None, False
    for raw in _role_text(name).splitlines():
        if raw.count('"""') % 2:
            quoted = not quoted
            continue
        line = "" if quoted else fleet_roles._strip_comment(raw)
        if line.startswith("["):
            table = line.strip("[] \t").split(".")
        elif line and table and table[0] in ("features", "tools", "mcp_servers"):
            key, eq, value = (x.strip() for x in line.partition("="))
            try:
                value = json.loads(value)
            except ValueError:
                raise ToolsError("can't read this line of the role file %s: %s" % (name, line))
            if value is False or key in ("enabled_tools", "disabled_tools"):
                at = out
                for k in table:
                    at = at.setdefault(k, {})
                at[key] = value
    if not all(out.get(k) for k in ("features", "tools", "mcp_servers")):
        raise ToolsError("the role file %s is missing blocks it should have" % name)
    return out


def _merge(base, top):
    for k, v in top.items():
        if isinstance(v, dict) and isinstance(base.get(k), dict):
            _merge(base[k], v)
        else:
            base[k] = v


def _drop_skills_note(r):
    r["notes"] = [n for n in r["notes"] if not n.startswith("skills")]


def opencode_prefix(server):
    """How the names of its tools begin on OpenCode."""
    return re.sub(r"[^A-Za-z0-9_-]", "_", server) + "_"


def opencode_clash(server, stay):
    """True when a rule for its tools could take one of a server that stays, or of the fleet's own: `docs` has a tool
    `two_x`, `docs_two` a tool `x`, and OpenCode calls both docs_two_x."""
    own = opencode_prefix(server)
    return any(p.startswith(own) or own.startswith(p) for p in ["fleet_"] + [opencode_prefix(s) for s in stay])


def _put_blocks_last(result, role, cli, servers, denied):
    """Every block, on the finished result. Nothing may change the result after this."""
    r, got = result, result["set"]
    r["guard"] = _role_part(role + ".guard.json", "deny") if role == "worker" else []  # a probe has no shell to guard
    deny = {_norm(x) for x in denied}
    r["blocked"] = _uniq(denied + [s for s in servers if _norm(s) in deny])
    r["servers_off"] = _uniq(r["servers_off"] + r["blocked"])
    r["servers"] = {s: t for s, t in r["servers"].items() if _norm(s) not in deny}
    name = "%s.%s.json" % (role, cli)
    if cli == "claude":
        blocks = list(HUMAN_TOOLS) + _role_part(name, "permissions", "deny")
        got["deny"] = _uniq(blocks + got["deny"])
        if any(_ALL_SKILLS.fullmatch(d) for d in got["deny"]):  # no list left to cap or to talk about
            for k in SKILLS_CAP:
                got["env"].pop(k, None)
            _drop_skills_note(r)
        if got["tools"] is not None:
            low = {b.lower() for b in blocks}
            got["tools"] = [t for t in got["tools"] if t.lower() not in low]
        if role == "probe":
            got["tools"] = [t for t in got["tools"] or [] if t in PROBE_READS[cli]]
    elif cli == "codex":
        # only a server Codex has: for any other it would find one with no command, and refuse its whole config
        # (lib/fleet_tools_other_clis.py gives each a dummy one, and knows which ones Codex really has)
        off = {s: {"enabled": False} for s in servers if s in r["blocked"]}
        _merge(got["config"], {"mcp_servers": off})
        _merge(got["config"], _codex_blocks("%s.codex.toml" % role))
    elif cli == "opencode":
        # the last rule that matches wins, so the role's go to the end, in the file's order
        for key, rule in _role_part(name, "permission").items():
            if got["permission"].pop(key, None) == "deny":
                rule = "deny"
            got["permission"][key] = rule
        for key, on in _role_part(name, "tools").items():
            if on is False and key != "*":
                got["tools"].pop(key, None)
                got["tools"][key] = False
        rule = got["permission"].get("skill")
        if got["tools"].get("skill") is False or "deny" in (rule, rule.get("*") if isinstance(rule, dict) else None):
            _drop_skills_note(r)
        if role == "probe":
            own = _role_part(name, "tools")
            got["tools"] = dict({"*": False}, **{k: v is True and (own.get(k) is True or k in PROBE_READS[cli])
                                                 for k, v in got["tools"].items() if k != "*"})
    elif cli == "kiro":
        rules = _role_part(name, "permissions", "rules")
        got["rules"] = [x for x in rules if x.get("effect") == "deny"]
        allowed = _role_part(name, "tools")
        got["tools"] = [t for t in got["tools"] if t in allowed]
    else:
        got["deny"] = _uniq(_role_part(name, "permissions", "deny") + got["deny"])
    return r


# ---- names -------------------------------------------------------------------------------------------------------

def _split(answer):
    """The names of an answer as given; None when it isn't a list of names."""
    if isinstance(answer, str):
        return [x.strip(" ") for x in answer.split(",")]
    if isinstance(answer, (list, tuple)) and all(isinstance(x, str) for x in answer):
        return list(answer)
    return None


class _Names:
    """What can be named by this role on this box, and why a name can't."""

    def __init__(self, role, cli, servers, denied, probe_servers):
        self.role, self.cli = role, cli
        self.asked, self.dropped = [], []  # what read() took, and what it can't give, before `all` swallows a name
        self.deny = {_norm(x) for x in denied}
        own = {_norm(x) for x in OWN_SERVERS}
        self.own = own
        box = list(probe_servers) if role == "probe" else servers
        self.box = [s for s in _uniq(box) if _norm(s) not in own]
        self.free = [s for s in self.box if _norm(s) not in self.deny]
        if role == "probe":
            self.choices = ["base"] + list(PROBE_EXTRAS)
        else:
            self.choices = [g for g in GROUPS if g != "browser" or BROWSER in self.free] + list(CLAUDE_ONLY)
        self.choices += ["mcp:" + s for s in self.free if role == "probe" or s != BROWSER]

    def why_not(self, name, adding):
        """None when the name may be named."""
        kind, sep, rest = name.partition(":")
        server = rest if sep and kind == "mcp" else BROWSER if name == "browser" and self.role == "worker" else None
        if server is not None:
            if _norm(server) in self.own:
                return "%s is the fleet's own server: always there, never named" % name
            if _norm(server) in self.deny:
                return "%s is switched off in roles.toml [mcp_deny]; only the human can lift that" % name
            if server not in self.box:
                where = "for probes" if self.role == "probe" else "on this box"
                return "%s: no MCP server %s %s" % (ascii(name), ascii(server), where)
            return None
        if name == "desktop" and adding and self.role == "worker":
            return "desktop can be given only at launch: a lane that has it can't reopen"
        if kind == "tool" and rest.lower() in self.blocked_tools():
            return "%s is blocked for a %s: no answer can name it" % (name, self.role)
        if name == "all" or name in self.choices:
            return None
        return "unknown name %s" % ascii(name)

    def blocked_tools(self):
        return {t.lower() for t in list(HUMAN_TOOLS) + _role_part(self.role + ".claude.json", "permissions", "deny")}

    def elsewhere(self, name):
        """A good name this CLI can't give."""
        if self.role == "probe":
            if name.startswith("mcp:"):
                return self.cli != "claude"  # only Claude probes get servers of their own (lib/fleet_mcp_direct.py)
            return name in PROBE_EXTRAS and self.cli not in PROBE_EXTRAS[name]
        return self.cli != "claude" and (name == "desktop" or name in CLAUDE_ONLY)

    def refuse(self, why):
        here = [n for n in self.choices if not self.elsewhere(n)]
        raise ToolsError("%s\ntake: all, or any of %s\nnot sure? --tools all" % (why, ", ".join(here)))

    def read(self, given, adding, saved, notes):
        names = _split(given)
        if names is None or not (names or adding):
            self.refuse("the answer must be names, as a comma list or a list of strings")
        if adding and names == [""]:
            names = []
        good, elsewhere = [], []
        for n in names:
            why = "the answer is empty" if not n else self.why_not(n, adding)
            if why and not (saved and n):
                self.refuse(why)
            if not why and self.elsewhere(n):
                why = "%s can't give a lane %s" % (self.cli, n)
                elsewhere.append(n)
            n = "browser" if self.role == "worker" and n == "mcp:" + BROWSER else n  # one name for it
            if why:
                notes.append("dropped: " + why)
                self.dropped.append(n)
            else:
                good.append(n)
        if elsewhere and not saved:
            raise NotOnThisCli(self.cli, elsewhere)
        self.asked += good
        return self.order(good)

    def order(self, names):
        """One form: `all` swallows what it already gives, base is always there, groups first."""
        if "all" in names:
            apart = () if self.role == "probe" else ("desktop", "tool:Artifact")
            return ["all"] + [n for n in apart if n in names]
        names = set(names) | {"base"} | ({"web"} if "agents" in names else set())
        first = GROUPS if self.role == "worker" else ("base",) + tuple(PROBE_EXTRAS)
        return [g for g in first if g in names] + sorted(n for n in names if ":" in n)


# ---- the sets ----------------------------------------------------------------------------------------------------

def _worker_set(r, cli, have, box, wanted, own_env):
    """have(name): is it in? Fills set, servers_off and out for a worker, before any block."""
    off = [s for s in box if s not in wanted]
    out = [g for g in ("agents", "web") if not have(g)]
    if cli == "claude":
        r["set"] = {"tools": None, "deny": [t for n, ts in CLAUDE.items() if not have(n) for t in ts], "env": {}}
        if not have("skills"):
            if any(own_env.get(k) is not None for k in SKILLS_CAP):
                r["notes"].append("skills: the list follows your own " + ", ".join(SKILLS_CAP))
            else:
                r["set"]["env"] = dict(SKILLS_CAP)
                r["notes"].append("skills: names only; add `skills` for the descriptions")
    elif cli == "codex":
        config = {"mcp_servers": {s: {"enabled": False} for s in off}}
        if not have("agents"):
            config["agents"] = {"enabled": False}
        if not have("web"):
            config["web_search"] = "disabled"
        if not have("all"):
            config["features"] = {"apps": False}  # the account's connectors, which are in no file here
        r["set"] = {"config": config}
    elif cli == "opencode":
        rules = {t: "deny" for n, ts in OPENCODE.items() if not have(n) for t in ts}
        by_entry = {}
        for s in off:
            if opencode_clash(s, wanted):
                by_entry[s] = {"enabled": False}
            else:
                rules[opencode_prefix(s) + "*"] = "deny"
        r["set"] = {"permission": rules, "tools": {}, "mcp": by_entry}
    if cli == "codex":
        if not have("skills"):
            r["notes"].append("skills stay as they are on codex: the answer changes nothing there")
    elif cli in ("kiro", "agy"):
        r["set"] = {"tools": ["*"], "rules": []} if cli == "kiro" else {"deny": []}
        r["lean"], off, out = False, [], []
        r["notes"].append("%s starts with all, whatever the answer: nothing is left out" % cli)
    r["servers_off"] = off
    r["out"] = out + ["browser" if s == BROWSER else "mcp:" + s for s in off]
    if cli == "claude":
        r["out"] += [n for n in CLAUDE_ONLY if n != "tool:Monitor" and not have(n)]


def _probe_set(r, cli, have, box, probe_servers):
    extras = [n for n in PROBE_EXTRAS if have(n) and cli in PROBE_EXTRAS[n]]
    more = [t for n in extras for t in PROBE_EXTRAS[n][cli]]
    if cli == "claude":
        r["set"] = {"tools": _uniq(list(PROBE_BASE["claude"]) + more), "deny": [],
                    "env": {} if "advisor" in extras else {NO_ADVISOR: "1"}}
        r["servers"] = {s: list(probe_servers[s]) for s in box if have("mcp:" + s)}
        r["out"] = [n for n in PROBE_EXTRAS if n not in extras]
        r["out"] += ["mcp:" + s for s in box if s not in r["servers"]]
    elif cli == "opencode":
        on = [k for k, v in _role_part("probe.opencode.json", "tools").items() if v is True]
        r["set"] = {"permission": {}, "tools": {k: True for k in on + more}}
        r["out"] = [n for n in PROBE_EXTRAS if n not in extras and cli in PROBE_EXTRAS[n]]
    else:
        r["set"] = {"tools": list(_role_part("probe.kiro.json", "tools")), "rules": []}


def _check_probe_servers(probe_servers):
    if not isinstance(probe_servers, dict):
        raise ToolsError("the probe servers must be {server: [its read-only tools]}")
    own = {_norm(x) for x in OWN_SERVERS}
    for s, tools in probe_servers.items():
        if not isinstance(s, str) or not s or _norm(s) in own:
            raise ToolsError("a probe server needs a name, and can't be the fleet's own: %s" % ascii(s))
        if not _plain_tools(tools):
            raise ToolsError("the probe server %s needs a list of its read-only tools, by name" % ascii(s))


def resolve(role, cli, answer, adds=(), servers=(), denied=(), probe_servers=None, saved=False, own_env=None):
    """The tool set for this answer. See the top of the file."""
    if role not in fleet_roles.STRICT_ROLES:
        raise ToolsError("only a worker or a probe has a tool answer, not %s" % ascii(role))
    if cli not in CLIS:
        raise ToolsError("unknown CLI %s" % ascii(cli))
    servers, denied = _strings("servers", servers), _denied(denied)
    probe_servers = {} if probe_servers is None else probe_servers
    own_env = {} if own_env is None else own_env
    if not isinstance(own_env, dict):
        raise ToolsError("own_env must be {name: value}, the env the person set themselves")
    if role == "probe":
        import fleet_probe  # here: a worker's launch doesn't need it
        ok, why = fleet_probe.can_host(cli)
        if not ok:
            raise ToolsError("%s can't host a probe: %s" % (cli, why))
        _check_probe_servers(probe_servers)
    names, notes = _Names(role, cli, servers, denied, probe_servers), []
    first = names.read(answer, False, saved, notes)
    every = names.order(first + names.read(adds, True, saved, notes))
    notes = _uniq(notes)
    r = {"answer": first, "names": every, "out": [], "lean": True, "notes": notes, "servers": {}, "servers_off": [],
         "blocked": [], "guard": [], "asked": _uniq(names.asked), "dropped": _uniq(names.dropped)}

    def have(name):
        return name in every or ("all" in every and name != "tool:Artifact")

    if role == "probe":
        _probe_set(r, cli, have, names.free, probe_servers)
    else:
        wanted = [s for s in names.free if have("browser" if s == BROWSER else "mcp:" + s)]
        _worker_set(r, cli, have, names.free, wanted, own_env)
    return _put_blocks_last(r, role, cli, servers + list(probe_servers), denied)

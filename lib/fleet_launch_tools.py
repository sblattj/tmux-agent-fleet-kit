#!/usr/bin/env python3
"""ROUTE's tool answer at a lane's start: where it comes from, what this box has, and what the launcher puts in.

  fleet_launch_tools.py gate ROLE LANE [--quiet]
      Before a worker or a probe starts, on every CLI: prints the [mcp_deny] list (JSON). Exit 1 when roles.toml has a
      mistake that could hide an entry; the finding is on stderr and, without --quiet, ROUTE and DECIDE get one message
      per broken file. The lanes that wait are in $FLEET_STATE/roles-broken.json until the file reads well again.
  fleet_launch_tools.py pick OPTIONS
      Before the CLI is chosen: {given, needs, claude_only, saved}. claude_only names what only Claude can give; saved:
      the answer is one read back (the lane's row, or --tools-saved), not one given now.
  fleet_launch_tools.py set OPTIONS --cli CLI --dir DIR [--deny JSON] [--env KEY=VALUE]... [--mcp-attached A,B]
                          [--config-stdin] [--gen v1|v2] [--local-model]
      The whole answer, checked by lib/fleet_tools.py: {given, record, source, notes}, and for a CLI in APPLIED also
      line, with {deny, servers_off, env, kept, blocked} on Claude and {cut} on Codex and OpenCode, which
      lib/fleet_tools_other_clis.py puts in. Those two get a cut without an answer as well, when the lane has a server
      the human denied. mcp_add names servers of mcp.json the launcher must attach. --config-stdin: the config the
      lane gets with --env is on stdin (its values are nobody else's business). --gen: OpenCode's version.
  fleet_launch_tools.py log NAME CLI ROLE SOURCE RECORD
      One line for this launch in $FLEET_STATE/tools-log.jsonl.

OPTIONS: --name N --role R --mode M --arg A [--tools ANSWER] [--needs A,B] [--keep-tools A,B] [--mcp A,B]
[--mcp-only A,B]. The answer is --tools or the goal file's `tools`; both and different is refused. A lane that starts
again keeps what its roster row says: a worker can edit its own goal file. No answer is not `all`: the lane starts as
it did before there were answers (the launcher's own short block stays), and its row says `unanswered`. An explicit
`all` lifts that block too.
Python 3.9+, stdlib only.
"""
import argparse
import fcntl
import glob
import hashlib
import json
import os
import re
import shlex
import sys
import time
import zipfile

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)
import fleet_compact_cap  # noqa: E402
import fleet_claude_mesh  # noqa: E402
import fleet_mcp_direct  # noqa: E402
import fleet_roles  # noqa: E402
import fleet_tools  # noqa: E402
import fleet_tools_other_clis as other_clis  # noqa: E402
from fleet_tools import BROWSER, ToolsError  # noqa: E402

ROOT = os.path.dirname(HERE)
UNANSWERED = "unanswered"
APPLIED = ("claude",) + other_clis.CLIS  # the CLIs whose launch puts the set in; on the others the answer is checked and recorded
BLOCK = ("Workflow", "ScheduleWakeup", "ReportFindings")  # bin/fleet WORKER_BLOCK, for the row's keepTools
CLAUDE_AI_ENV = "ENABLE_CLAUDEAI_MCP_SERVERS"
CLAUDE_AI = "claude.ai "  # how Claude Code names the servers of the account's connectors
# The one place that tells a lane how to get a tool it lacks (lib/fleet_tools_ask.py).
HOW_TO_ASK = "Need one: `fleet tools ask NAME --why TEXT`. A rule that names a skill: read its SKILL.md."
HOW_A_PROBE_ASKS = "Need one: call probe_tool_ask."  # it has no shell


def state_dir():
    return fleet_roles.state_dir()


NOT_PASSED = ("OPENCODE_CONFIG", "OPENCODE_PERMISSION")  # of bin/fleet OC_STRIP, those that say where a config is: a lane doesn't get them
BUILT_IN = ("claude-in-chrome", "computer-use")  # servers inside Claude Code, in no file


def _load(path, unread):
    """The JSON object in a file, {} when there is none. One that can't be read goes on the unread list."""
    try:
        with open(path, encoding="utf-8") as f:
            doc = json.load(f)
        if isinstance(doc, dict):
            return doc
        unread.append(path)
    except (FileNotFoundError, NotADirectoryError):
        pass
    except (OSError, ValueError, RecursionError):
        unread.append(path)
    return {}


def _names(table):
    return [k for k in table if isinstance(k, str) and k] if isinstance(table, dict) else []


def _path_ok(text):
    """Can the system take it as (part of) a path?"""
    try:
        return b"\0" not in os.fsencode(text)
    except ValueError:
        return False


def _ups(d):
    """The directory and every one above it."""
    d = os.path.realpath(d)
    while True:
        yield d
        if d == os.path.dirname(d):
            return
        d = os.path.dirname(d)


# ---- what this box has -------------------------------------------------------------------------------------------

def _bundle_server(root, spec, unread):
    """The server of an MCP bundle (.mcpb, .dxt) has the name in the bundle's own manifest."""
    path = os.path.join(root, spec)
    try:
        with zipfile.ZipFile(path) as z:
            name = json.loads(z.read("manifest.json").decode("utf-8"))["name"]
        if isinstance(name, str) and name:
            return [name]
    except FileNotFoundError:
        if "://" not in spec:
            return []
    except Exception:  # noqa: BLE001  a damaged zip raises an error of whatever packed it
        pass
    unread.append(spec if "://" in spec else path)
    return []


def _plugin_servers(root, name, unread, entry=None):
    """The MCP servers of the plugin in a directory, as Claude names them: plugin:PLUGIN:SERVER. entry is what its
    marketplace says of it, which is the manifest of a plugin without one."""
    own = _load(os.path.join(root, ".claude-plugin", "plugin.json"), unread)
    names, files, found = [name], [".mcp.json"], []
    if isinstance(own.get("name"), str) and own["name"]:
        names = [own["name"]]
    for doc in (own, entry or {}):
        given = doc.get("mcpServers")
        for x in given if isinstance(given, list) else [given]:
            if not isinstance(x, str):
                found += _names(x)
                continue
            x = x.replace("${CLAUDE_PLUGIN_ROOT}/", "")
            if x.endswith((".mcpb", ".dxt")):
                found += _bundle_server(root, x, unread)
            else:
                files.append(x)
    for f in files:
        doc = _load(os.path.join(root, f), unread)
        found += _names(doc.get("mcpServers", doc))
    return ["plugin:%s:%s" % (n, s) for n in names for s in dict.fromkeys(found)]


def _plugins(home, cwd, env, unread):
    """(directory, name, marketplace entry, not switched off?) of every plugin Claude Code could load: installed or
    switched on, in place from a local marketplace, from a seed, in a skills folder, synced, or named in
    CLAUDE_CODE_PLUGIN_DIRS."""
    out, on, fetched, known, here = [], {}, set(), {"claude-plugins-official"}, set()
    mine = os.path.join(home, "settings.json")
    theirs, local = [os.path.join(cwd, ".claude", n) for n in ("settings.json", "settings.local.json")]
    vals = {}
    for f in [mine, theirs, local] + fleet_claude_mesh.managed_files():  # the later one wins
        doc = _load(f, [])  # a broken one is reported when the lane's own settings are built
        plugins = doc.get("enabledPlugins")
        got = {k: plugins[k] is not False for k in _names(plugins) if _path_ok(k)}
        on.update(got)
        if f != theirs or os.path.realpath(theirs) == os.path.realpath(mine):  # one only the project switches on is not fetched: it waits until the person installs it
            fetched.update(k for k in got if got[k])
        known.update(_names(doc.get("extraKnownMarketplaces")))
        more = doc.get("env") if isinstance(doc.get("env"), dict) else {}
        vals.update({k: v for k, v in more.items() if isinstance(v, str)})
    env = dict(vals, **env)

    def paths(key):
        both = [env.get(key), os.environ.get(key)]
        return [os.path.expanduser(p) for v in dict.fromkeys(both) if v for p in v.split(":") if p]

    seeds = paths("CLAUDE_CODE_PLUGIN_SEED_DIR")
    for base in dict.fromkeys(paths("CLAUDE_CODE_PLUGIN_CACHE_DIR") + [os.path.join(home, "plugins")] + seeds):
        shops, keys = {}, {k: [] for k in on}
        for f in ("known_marketplaces.json", "known_marketplaces_claudeai.json"):
            for shop, x in _load(os.path.join(base, f), unread).items():
                known.add(shop)
                at = x.get("installLocation") if isinstance(x, dict) else None
                if not isinstance(at, str):
                    continue
                if base in seeds and not os.path.exists(at):  # a seed can be mounted elsewhere than it was built
                    at = os.path.join(base, "marketplaces", shop)
                if at.endswith(".json"):
                    doc, top = _load(at, unread), os.path.dirname(at)
                    top = os.path.dirname(top) if os.path.basename(top) == ".claude-plugin" else top
                else:
                    doc, top = _load(os.path.join(at, ".claude-plugin", "marketplace.json"), unread), at
                meta = doc.get("metadata") if isinstance(doc.get("metadata"), dict) else {}
                sub = meta.get("pluginRoot") if isinstance(meta.get("pluginRoot"), str) else ""
                for e in doc.get("plugins") if isinstance(doc.get("plugins"), list) else []:
                    if isinstance(e, dict) and isinstance(e.get("name"), str):
                        shops["%s@%s" % (e["name"], shop)] = (e, top, sub)
        got = _load(os.path.join(base, "installed_plugins.json"), unread).get("plugins")
        for key, installs in (got.items() if isinstance(got, dict) else ()):
            for x in [] if not _path_ok(key) else installs if isinstance(installs, list) else [installs]:
                if isinstance(x, dict) and isinstance(x.get("installPath"), str):
                    keys.setdefault(key, []).append(x["installPath"])
        for key, dirs in keys.items():
            name, _, shop = key.partition("@")
            entry, top, sub = shops.get(key, ({}, "", ""))
            if isinstance(entry.get("source"), str):  # its files in the marketplace itself, which load in place
                dirs = dirs + [os.path.join(top, entry["source"]), os.path.join(top, sub, entry["source"])]
            dirs = dirs + glob.glob(os.path.join(glob.escape(base), "cache", glob.escape(shop), glob.escape(name), "*"))
            here.update(key for d in dirs if os.path.isdir(d))
            out += [(d, name, entry, on.get(key, True)) for d in dirs or [os.path.join(base, "none")]]
    for key in [k for k in on if on[k] and k in fetched and k not in here and k.partition("@")[2] in known]:
        unread.append("the plugin %s, which is on and not downloaded yet" % key)  # Claude Code gets it at the start
    for f in glob.glob(os.path.join(glob.escape(home), "plugins", "synced", "**", ".claude-plugin", "plugin.json"),
                       recursive=True):
        out.append((os.path.dirname(os.path.dirname(f)), "", None, True))
    for d in [home] + [os.path.join(d, ".claude") for d in _ups(cwd)]:
        for f in glob.glob(os.path.join(glob.escape(d), "skills", "*", ".claude-plugin", "plugin.json")):
            out.append((os.path.dirname(os.path.dirname(f)), "", None, True))
    for d in paths("CLAUDE_CODE_PLUGIN_DIRS"):
        if os.path.isfile(d):
            unread.append(d)  # a .zip
        out.append((d, "", None, True))
    return [(d, name or os.path.basename(os.path.normpath(d)), e, live) for d, name, e, live in out]


def claude_servers(cwd, env, unread):
    """(names, others): every MCP server a Claude lane in cwd could load, from every place Claude Code reads one, and
    those another directory has under its own name. One missed here stays on in a `base` lane, so a doubt adds a name.
    env is the lane's own --env set."""
    own = env.get("CLAUDE_CONFIG_DIR") or (os.path.join(env["HOME"], ".claude") if env.get("HOME") else "")
    home = own or os.environ.get("FLEET_CLAUDE_HOME") or os.environ.get("CLAUDE_CONFIG_DIR") \
        or os.path.expanduser("~/.claude")
    if own:
        conf = os.path.join(env.get("CLAUDE_CONFIG_DIR") or env["HOME"], ".claude.json")
    else:
        conf = os.environ.get("FLEET_CLAUDE_JSON") or os.path.join(
            os.environ.get("CLAUDE_CONFIG_DIR") or os.path.expanduser("~"), ".claude.json")
    doc = _load(conf, unread)
    names, others = _names(doc.get("mcpServers")), []
    ups = list(_ups(cwd))
    projects = doc.get("projects") if isinstance(doc.get("projects"), dict) else {}
    for d, p in projects.items():
        found = _names(p.get("mcpServers")) if isinstance(p, dict) else []
        if _path_ok(d) and os.path.realpath(d) in ups:
            names += found
        else:
            others += found  # a git worktree can count as its main checkout
    ever = doc.get("claudeAiMcpEverConnected")
    names += [x for x in ever if isinstance(x, str) and x] if isinstance(ever, list) else []
    for d in ups:
        names += _names(_load(os.path.join(d, ".mcp.json"), unread).get("mcpServers"))
    managed = os.environ.get("FLEET_CLAUDE_MANAGED_DIRS")
    for d in fleet_claude_mesh.MANAGED_DIRS if managed is None else [d for d in managed.split(":") if d]:
        names += _names(_load(os.path.join(d, "managed-mcp.json"), unread).get("mcpServers"))
    for f in fleet_claude_mesh.managed_files() + [os.path.join(home, "remote-settings.json")]:  # its copy of the org's
        names += _names(_load(f, []).get("managedMcpServers"))
    for d, name, entry, live in [(ROOT, "fleet", None, True)] + _plugins(home, cwd, env, unread):
        names += _plugin_servers(d, name, unread if live else [], entry)  # one that is off can't start a server
    # Claude Code's own two: named when they are switched on, left out without a word when not
    on = ["claude-in-chrome"] if doc.get("claudeInChromeDefaultEnabled") is True else []
    for d, p in projects.items():
        opted = p.get("enabledMcpServers") if isinstance(p, dict) and _path_ok(d) else None
        if isinstance(opted, list) and "computer-use" in opted and os.path.realpath(d) in ups:
            on.append("computer-use")
    names += on
    others += [n for n in BUILT_IN if n not in names]
    return names, others


def other_servers(cli, cwd, unread):
    """The MCP servers in the config files of the other CLIs, for the check of an mcp:NAME."""
    home, ups = os.path.expanduser("~"), list(_ups(cwd))
    if cli == "codex":
        names = []
        for p in [os.path.join(os.environ.get("CODEX_HOME") or os.path.join(home, ".codex"), "config.toml")] + [
                os.path.join(d, ".codex", "config.toml") for d in ups]:
            try:
                with open(p, encoding="utf-8") as f:
                    text = f.read()
            except (FileNotFoundError, NotADirectoryError):
                continue
            except (OSError, ValueError):
                unread.append(p)
                continue
            names += [a or b for a, b in re.findall(
                r"""^\s*\[\s*mcp_servers\s*\.\s*(?:["']([^"']+)["']|([A-Za-z0-9_-]+))""", text, re.M)]
        return names
    if cli == "opencode":
        conf = os.path.join(os.environ.get("XDG_CONFIG_HOME") or os.path.join(home, ".config"), "opencode")
        files, key = [os.path.join(d, n) for d in [conf] + ups for n in ("opencode.json", "opencode.jsonc")], "mcp"
    elif cli == "kiro":
        kiro = os.environ.get("KIRO_HOME") or os.path.join(home, ".kiro")
        files, key = [os.path.join(kiro, "settings", "mcp.json")] + [
            os.path.join(d, ".kiro", "settings", "mcp.json") for d in ups], "mcpServers"
    else:
        agy = os.environ.get("FLEET_AGY_HOME") or os.path.join(home, ".gemini")
        files, key = [os.path.join(agy, "config", "mcp_config.json")] + [
            os.path.join(d, ".agents", "mcp_config.json") for d in ups], "mcpServers"
    return [n for p in files for n in _names(_load(p, unread).get(key))]


def _is_browser(name):
    """cdp-toolkit in any spelling: the kit's own plugin serves it as plugin:fleet:cdp-toolkit."""
    return fleet_roles.norm_server(name.rpartition(":")[2]) == fleet_roles.norm_server(BROWSER)


def _own_env(cwd, lane_env):
    """The env the person set: the lane's --env, their shell (not what a desk's own settings put there, #920) and
    their Claude settings files."""
    trim = os.environ.get("FLEET_DESK_TRIM", "").split()
    out = {k: os.environ[k] for k in fleet_tools.SKILLS_CAP if k in os.environ and k not in trim}
    for f in fleet_claude_mesh.settings_files(cwd):
        env = _load(f, []).get("env")
        out.update(env if isinstance(env, dict) else {})
    out.update(lane_env)
    return out


# ---- where the answer comes from ---------------------------------------------------------------------------------

def _csv(text):
    return [x.strip() for x in (text or "").split(",") if x.strip()]


def _row(o):
    """(the lane's roster row or None, does this start carry on the same lane?)."""
    state, stage = state_dir(), os.environ.get("FLEET_MOVE_STAGE")
    moving = bool(stage) and os.path.realpath(stage) == os.path.realpath(
        os.path.join(state, "moves", o.name, "roster.json"))
    row, unread = None, []
    for p in ([stage] if moving else []) + [os.path.join(state, "roster.json")]:
        row = _load(p, unread).get(o.name)
        if isinstance(row, dict) and "tools" in row:
            break
    row = row if isinstance(row, dict) else None
    handoff = os.path.join(os.path.realpath(state), "handoff", o.name)
    again = moving or o.mode == "resume" or (o.mode, os.path.realpath(o.arg)) in (
        ("prompt", handoff + ".md"), ("goal", handoff + ".goal.txt"))
    if again and unread:
        raise ToolsError("can't read %s, so what %s had is unknown" % (", ".join(unread), o.name))
    # a launch that failed after its row was written, tried again: the launcher keeps the lane's identity too. ROUTE may
    # give another --tools with it: that lane never ran
    retry = bool(row) and row.get("launchPending") is True and row.get("launchWasContinuation") is not True
    return row, bool(row) and (again or (retry and o.tools is None))


def _goal_file(o):
    """The living goal file's (path, tools), (None, None) without one."""
    if o.mode != "goal" or o.role != "worker":
        return None, None
    import fleet_items
    try:
        with open(o.arg, encoding="utf-8") as f:
            path = fleet_items.condition_goal(f.read())
    except (OSError, ValueError):
        return None, None
    doc = _load(os.path.expanduser(path), []) if path else {}
    if "tools" in doc and doc["tools"] is None:
        return path, []  # refused as an answer without names
    return path, doc.get("tools")


def _read_names(given):
    """The names of an answer as given. If they are good ones is for the resolver, which knows this box."""
    names = fleet_tools._split(given)
    if not names or not all(names):
        raise ToolsError("the answer must be names, as a comma list or a list of strings\nnot sure? --tools all")
    return names


def _same(role, given):
    """One form of an answer, only to compare two: order, repeats and the two names of the browser don't count."""
    names = ["browser" if n == "mcp:" + BROWSER else n for n in _read_names(given)]
    known = fleet_tools._Names(role, "claude", [], [], {}).order(names)
    return sorted(set(known) | set(names))


def _differs(role, given, answer):
    """A goal file a worker edited since: whatever is in it, the lane starts again."""
    try:
        return _same(role, given) != _same(role, answer)
    except ToolsError:
        return True


def _spelled(answer):
    return ",".join(answer) if isinstance(answer, list) else str(answer)


def _good(answer):
    """Can it be read as an answer?"""
    try:
        return bool(_read_names(answer))
    except ToolsError:
        return False


def check_kept(cli, given, cwd):
    """The names of an answer a PR's lane is started with later (issue #1135), or ToolsError. Looked at like a launch looks
    at them, now that the one who gives them is there: a name that is gone later is only dropped."""
    names = _read_names(given)
    if "desktop" in names:
        raise ToolsError("desktop can't be given to a PR's lane: it sleeps and reopens, and a lane that has desktop can't reopen")
    try:
        denied = _denied(cli, fleet_roles.mcp_deny_strict("worker"))
    except fleet_roles.McpDenyError as e:
        raise ToolsError(str(e)) from e
    unread, cwd = [], cwd or os.environ.get("FLEET_DIR") or os.getcwd()
    b = _box_here(cli, cwd, denied, names)
    box, deny, _, _ = _servers(cli, cwd, {}, denied, unread, b)
    if unread and (b and denied or "all" not in names):
        raise ToolsError(_unread(unread, "left out") + "\nmend it%s" % ("" if b and denied else ", or give --tools all"))
    if b and cli == "opencode" and b.unnamed:
        raise ToolsError(_unnamed(b))
    known = fleet_tools._Names("worker", cli, box, deny, {})
    known.choices = [n for n in known.choices if n != "desktop"]  # what a refusal offers
    for n in names:
        why = known.why_not(n, False)
        if not why and known.elsewhere(n):
            why = "%s can't give a lane %s" % (cli, n)
        if why:
            known.refuse(why)
    return names


def _box_here(cli, cwd, denied, names, lane_env=None):
    """_box for a lane nobody has launched yet: what this shell's own env says. None when only the launch can tell.
    lane_env: for a lane that runs, its own --env set. It goes over this shell's, whose config may be another lane's."""
    if cli not in other_clis.CLIS:
        return None
    if cli == "codex":
        try:
            import tomllib  # noqa: F401
        except ImportError:  # the launch looks for a Python that has it
            return None
    env = {k: v for k, v in os.environ.items() if v and (k in ("HOME", "CODEX_HOME", "XDG_CONFIG_HOME")
                                                         or k.startswith("OPENCODE_") and k not in NOT_PASSED)}
    given = os.environ.get("OPENCODE_CONFIG_CONTENT", "") if cli == "opencode" else ""
    if lane_env is not None:
        env = {k: v for k, v in dict(env, **lane_env).items() if v and (k != "OPENCODE_CONFIG_CONTENT" or k in lane_env)}
        given = lane_env.get("CODEX_CONFIG" if cli == "codex" else "OPENCODE_CONFIG_CONTENT", "")
    try:
        return other_clis.box(cli, cwd, env, "worker", "", given)
    except ToolsError as e:
        if denied or "all" not in names:
            raise ToolsError("%s\nmend it%s" % (e, "" if denied else ", or give --tools all"))
        return None


def _unnamed(b):
    return "can't tell what OpenCode calls the agent in %s, so what is left out can't be taken from it: write its name on " \
        "one line, as name: my-agent" % ", ".join(b.unnamed)


def _names_saved(v):
    """Is it a saved list of names, with one at least that a kit can have written there?"""
    if not isinstance(v, list) or not _good(v):
        return False
    known = fleet_tools._Names("worker", "claude", [], [], {}).choices
    known = known + list(fleet_tools.PROBE_EXTRAS)
    return any(n in known or n in ("all", "browser") or n.startswith(("mcp:", "tool:")) for n in v)


def damaged(rec):
    """Is there a saved `tools` field that isn't one a kit writes, in `answer` or in `adds`? Such a lane starts with
    everything, and it is said: half of an answer would take away tools the lane was given. No field, or null, is a lane
    from before. One unknown name among good ones is no damage: a newer kit can have written it. It is dropped with a note."""
    if rec is None:
        return False
    if not isinstance(rec, dict) or not (rec.get("answer") == UNANSWERED or _names_saved(rec.get("answer"))):
        return True
    return rec.get("adds") not in (None, []) and not _names_saved(rec["adds"])


def for_the_next(row):
    """The names of an add that this start leaves out: the lane is on its way back to the set it had, or to the one that was
    seen, and what came meanwhile waits for the reopen after it (`more`, lib/fleet_tools_apply.py). It could break this start. The
    record of an earlier lane of this name takes nothing from this one."""
    m = row.get("toolsPending")
    if isinstance(m, dict) and m.get("laneId") and row.get("laneId") and m["laneId"] != row["laneId"]:
        return []
    return m.get("more") or [] if isinstance(m, dict) and m.get("step") in ("back", "telling") else []


def read_answer(o):
    """{given, source, answer, record, saved, notes}. record: the row's own, for a lane that starts again."""
    out = {"given": False, "source": "none", "answer": None, "record": None, "saved": False, "notes": []}
    row, again = _row(o)
    path, goal = _goal_file(o)
    if again:
        rec = row.get("tools")
        bad = damaged(rec)
        old = bad or rec is None
        if bad:
            out["notes"].append("the saved tools of %s can't be read in its row, so it starts with everything, like a lane "
                                "without an answer" % o.name)
        answer = "everything (its saved tools can't be read)" if bad else \
            "what it had (its row is from before tool answers)" if old else rec["answer"]
        given = not old and answer != UNANSWERED
        if not old and rec.get("adds"):  # the row keeps them: bin/fleet puts what this start didn't have into `out`
            rec = dict(rec, adds=[n for n in rec["adds"] if n not in for_the_next(row)])
        if o.tools is not None and (not given or _same(o.role, o.tools) != _same(o.role, answer)):
            raise ToolsError("--tools is for a first launch; %s starts again with %s" % (o.name, _spelled(answer)))
        if goal is not None and (not given or _differs(o.role, goal, answer)):
            out["notes"].append("the goal file's tools are not used: %s starts again with %s" % (
                o.name, _spelled(answer)))
        out.update(given=given, source="old" if old else "row", answer=answer if given else None,
                   record=None if old else rec, saved=True)
        return out
    if o.tools is not None and goal is not None and _same(o.role, o.tools) != _same(o.role, goal):
        raise ToolsError("--tools %s and the goal file's tools (%s in %s) are different; give one, or make them the "
                         "same" % (o.tools, _spelled(goal), path))
    answer = o.tools if o.tools is not None else goal
    if answer is None:
        return out
    names = _read_names(answer)
    # the older flags name things too
    names += [n for n in _csv(o.needs) if n != "monitor"]  # Monitor is in base
    names += ["mcp:" + n for n in _csv(o.mcp) + ([] if o.mcp_only in (None, "none") else _csv(o.mcp_only))]
    doc = _load(os.path.expanduser(path), []) if path else {}
    keep = _csv(o.keep_tools) + (doc["keepTools"] if isinstance(doc.get("keepTools"), list) else [])
    names += ["tool:%s" % t for k in keep for t in (BLOCK if k == "all" else (k,))]
    out.update(given=True, source="flag" if o.tools is not None else "goal", answer=list(dict.fromkeys(names)))
    return out


def _caller():
    import fleet_caller
    try:
        kind, name = fleet_caller.tools_caller()
        return "%s:%s" % (kind, name)
    except fleet_caller.NotAllowed:
        return "other:%s" % (os.environ.get("FLEET_LANE") or os.environ.get("FLEET_NAME") or "?")


# What ROUTE is shown when it gave no answer. test/test_tools_refused.py holds the names against the resolver's own.
WORKER_NAMES = (
    ("base", "always: files, the shell, the fleet's own tools"),
    ("agents", "it sends out helpers of its own (brings web)"),
    ("web", "it searches or reads the web, without helpers"),
    ("skills", "it works by skills, a release for example: their descriptions, not only the names"),
    ("browser", "it works on a web site in the browser"),
    ("desktop", "it works this Mac's screen; can't be added later"),
    ("mcp:NAME", "one MCP server this box has"),
    ("tool:NAME", "one tool workers start without: tool:Workflow, tool:ScheduleWakeup, tool:ReportFindings, tool:Artifact"),
    ("all", "everything, when you can't tell"),
)
PROBE_NAMES = (
    ("base", "always: reads files, and web pages on Claude; its fleet-probe tools"),
    ("web", "it searches the web (Claude, OpenCode 1)"),
    ("advisor", "it may ask the advisor (Claude)"),
)


def _table(rows):
    return ["  %-10s %s" % r for r in rows]


def answer_table(role):
    """The names of an answer, one a line, each with when to give it."""
    if role != "probe":
        return _table(WORKER_NAMES)
    try:
        listed = ["mcp:" + n for n in fleet_tools.probe_servers(fleet_mcp_direct.load())]
    except (OSError, fleet_mcp_direct.ConfigError):
        listed = []
    return _table(PROBE_NAMES + tuple((n, "a server mcp.json lists for probes") for n in listed)
                  + (("all", "all of this list, nothing else"),))


def asked_by_route():
    """Is it ROUTE who starts this? Only ROUTE has to answer: the human's own shell, a timer and anyone who can't be told
    apart start a lane without one, and its row says unanswered."""
    return _caller().startswith("route:")


def unanswered_text(o):
    start = "base,agents" if o.role == "worker" else "base"
    cmd = ["fleet", "launch"] + (["--role", "probe"] if o.role == "probe" else []) + ["--tools", start, o.name, o.mode, o.arg]
    return "\n".join(
        ["%s has no tool answer. Say what it may need (--tools%s):" % (
            o.name, "" if o.role == "probe" else ', or "tools" in its goal file')]
        + answer_table(o.role)
        + ["for example, with the other options you gave:", "  " + shlex.join([x for x in cmd if x]),
           "not sure? --tools all"])


def pick(o):
    a = read_answer(o)
    if a["source"] == "none" and not getattr(o, "tools_unanswered", False) and asked_by_route():
        raise ToolsError(unanswered_text(o))
    names = fleet_tools._split(a["answer"]) + ((a["record"] or {}).get("adds") or []) if a["given"] else []
    names = ["browser" if n == "mcp:" + BROWSER else n for n in names]
    needs = [n for n in ("browser", "desktop") if n in names]
    saved = a["saved"] or getattr(o, "tools_saved", False)
    only = [] if saved else [n for n in names if n == "desktop" or n in fleet_tools.CLAUDE_ONLY]
    return {"given": a["given"], "needs": ",".join(n for n in needs if n not in _csv(o.needs)),
            "claude_only": ", ".join(only), "saved": bool(saved)}


# ---- the set -----------------------------------------------------------------------------------------------------

def _servers(cli, cwd, lane_env, denied, unread, b=None):
    """(box, denied, browsers, others) for the resolver, which knows the browser by one name only. b: the lane's own
    servers on Codex and OpenCode."""
    others = []
    if b:
        names = list(b.servers)
        unread += b.unread
    elif cli == "claude":
        names, others = claude_servers(cwd, lane_env, unread)
    else:
        names = other_servers(cli, cwd, unread)
    try:
        names += list(fleet_mcp_direct.load()["servers"])
    except (OSError, fleet_mcp_direct.ConfigError):
        unread.append(fleet_mcp_direct.config_path())
    if cli != "claude":
        names.append(BROWSER)  # --needs browser looks for it itself
    names = list(dict.fromkeys(names))
    browsers = [n for n in names if _is_browser(n)]
    box = [n for n in names if n not in browsers]
    if browsers:
        box.append(BROWSER)
        if BROWSER not in denied and all(n in denied for n in browsers):
            denied = denied + [BROWSER]
    return box, denied, browsers, [n for n in others if n not in names]


def make(o):
    a = read_answer(o)
    out = {"given": a["given"], "source": a["source"], "notes": a["notes"], "record": a["record"], "mcp_add": ""}
    fresh = {"answer": UNANSWERED, "out": [], "by": None, "at": None, "adds": [], "asks": []}
    if o.role == "probe" and not a["given"] and (out["record"] or {}).get("adds"):
        return _probe(o, a, out, dict(out["record"]))
    if not a["given"]:
        if a["source"] == "none":
            out["record"] = dict(fresh, by=_caller(), at=_now(), out=probe_out(o.cli, _csv(o.mcp_attached), o.gen) if o.role == "probe" else [])
        elif o.role == "probe" and out["record"]:
            out["record"] = dict(out["record"], out=probe_out(o.cli, _csv(o.mcp_attached), o.gen))
        elif out["record"] and o.cli == "claude":  # an add a role file blocks since; bin/fleet puts the launcher's block to it
            known = fleet_tools._Names(o.role, o.cli, [], [], {})
            out["record"] = dict(out["record"], out=[n for n in out["record"].get("adds") or [] if known.why_not(n, True)])
        denied = _denied(o.cli, json.loads(o.deny))
        if o.cli in other_clis.CLIS and denied:
            b = _box(o)
            if b.unread:
                raise ToolsError(_unread(b.unread, "switched off as [mcp_deny] says") + "\nmend it, then start again")
            blocked = _denied_here(b, o, denied)
            if blocked:
                out["cut"] = other_clis.cut(o.cli, b, [], blocked, _csv(o.mcp_attached), None, "")
        return out
    if o.role == "probe":
        return _probe(o, a, out, dict(a["record"] or dict(fresh, by=_caller(), at=_now())))
    lane_env = dict(e.split("=", 1) for e in o.env if "=" in e)
    denied, unread = _denied(o.cli, json.loads(o.deny)), []
    saved = a["saved"] or getattr(o, "tools_saved", False)  # a server that is gone since is dropped with a note
    b = None
    if o.cli in other_clis.CLIS:
        try:
            b = _box(o)
        except ToolsError as e:
            if denied or "all" not in a["answer"]:
                raise ToolsError("%s\nmend it%s" % (e, "" if denied else ", or start with --tools all"))
            out["notes"].append(str(e))  # `all` leaves nothing out, so there is nothing to miss
    box, deny, browsers, others = _servers(o.cli, o.dir, lane_env, denied, unread, b)
    if unread:
        why = _unread(unread, "left out")
        if b and denied:
            raise ToolsError(why + "\nmend it, then start again")
        if not saved and "all" not in a["answer"]:
            raise ToolsError(why + "\nmend it, or start with --tools all")
        out["notes"].append(why)
    if o.cli == "opencode" and b and b.unnamed:
        why = _unnamed(b)
        if not saved:  # `all` too: the tools that ask a human stay out for every answer
            raise ToolsError(why)
        out["notes"].append(why)
    rec = a["record"] or dict(fresh, by=_caller(), at=_now())
    r = fleet_tools.resolve(o.role, o.cli, a["answer"], adds=rec.get("adds") or [], servers=box, denied=deny,
                            saved=saved, own_env=_own_env(o.dir, lane_env))
    out["notes"] += r["notes"]
    applied = o.cli in APPLIED
    if not applied and r["lean"] and r["names"][0] != "all":
        out["notes"].append("the answer is recorded; %s lanes still start with everything" % o.cli)
    left = list(r["out"]) if applied else []
    out["record"] = dict(rec, answer=a["answer"] if saved else r["answer"], out=left)
    attached = _csv(o.mcp_attached)
    direct = _direct_only(o.cli, o.dir, lane_env, b) if any(n.startswith("mcp:") for n in r["names"]) else []
    out["mcp_add"] = ",".join(n for n in direct if "mcp:" + n in r["names"] and n not in attached)
    if not applied:
        return out
    got, off = r["set"], list(r["servers_off"])
    if BROWSER in off:
        off += browsers
    if o.cli != "claude":
        if b:
            _other_cut(o, r, b, off, _denied_here(b, o, denied), left, out)
        return out
    wanted = [n[4:] for n in r["names"] if n.startswith("mcp:")]
    all_in = r["names"][0] == "all"
    env = dict(got["env"])
    if not all_in:
        off += [n for n in others if n not in wanted and not (_is_browser(n) and "browser" in r["names"])]
        if "desktop" in r["names"]:  # --needs desktop is this server
            blocked = [fleet_roles.norm_server(n) for n in denied]
            off = [n for n in off if n != "computer-use" or fleet_roles.norm_server(n) in blocked]
            left = [n for n in left if n != "mcp:computer-use"]
        if not any(n.startswith(CLAUDE_AI) for n in wanted):
            env[CLAUDE_AI_ENV] = "false"  # a connector this box has not seen yet has no name to deny
    own = {fleet_roles.norm_server(x) for x in fleet_tools.OWN_SERVERS}
    off = [n for n in dict.fromkeys(off + denied) if fleet_roles.norm_server(n) not in own]
    kept = [t for t in BLOCK if t not in got["deny"]]
    if "tool:Artifact" in r["names"]:
        kept.append("Artifact")
    own = lane_env.get("CLAUDE_CODE_DISABLE_ARTIFACT")  # the lane's own --env has the last word (bin/fleet)
    if o.artifact_on if own is None else not fleet_compact_cap.truthy(own):  # roles.toml artifact_tool = "on"
        left = [n for n in left if n != "tool:Artifact"]
    elif own is not None and "tool:Artifact" not in left:
        left.append("tool:Artifact")
    left = _with_missing(left, r["dropped"])
    out["record"]["out"] = left
    out.update(deny=got["deny"], servers_off=off, env=env, kept=",".join(kept),
               blocked=",".join(t for t in BLOCK if t in got["deny"]), line=line(left))
    return out


def probe_out(cli, attached=None, gen=None):
    """What a probe without an answer was started without: the extras its CLI can give, and the listed servers that
    --mcp-only left out (attached; None: not known, so none)."""
    left = [n for n, by in fleet_tools.PROBE_EXTRAS.items() if cli in by and not (cli == "opencode" and gen == "v2")]
    if cli == "claude" and attached is not None:
        left += ["mcp:" + n for n in sorted(fleet_tools.probe_servers(fleet_mcp_direct.load())) if n not in attached]
    return left


def _probe(o, a, out, rec):
    """A probe's set: only what is on the read-only list (lib/fleet_tools.py). Without an answer it keeps what it started
    with, and gets the tools ROUTE has added since."""
    cfg = fleet_mcp_direct.load()
    servers = fleet_tools.probe_servers(cfg)
    answer, attached = a["answer"], [n for n in _csv(o.mcp_attached) if n in servers]
    if not a["given"]:
        answer = ["base"] + (["mcp:" + n for n in attached] if o.cli == "claude" else [])
    saved = a["saved"] or getattr(o, "tools_saved", False)
    denied = _denied(o.cli, json.loads(o.deny))
    r = fleet_tools.resolve("probe", o.cli, answer, adds=rec.get("adds") or [], denied=denied, probe_servers=servers,
                            saved=saved)
    out["notes"] += r["notes"]
    left = list(r["out"])
    env = dict(r["set"].get("env") or {})
    names = r["names"]
    if o.cli == "opencode" and o.gen == "v2":  # its web search and how it is switched on were not measured
        if any(n in fleet_tools.PROBE_EXTRAS for n in names) and not saved:
            raise fleet_tools.ToolsError("OpenCode 2 can't give a probe %s; leave it out, or launch it with --cli claude" % ", ".join(
                n for n in names if n in fleet_tools.PROBE_EXTRAS))
        names, left = [n for n in names if n not in fleet_tools.PROBE_EXTRAS and n != "all"], []
    if o.cli == "claude":
        if a["given"] or "advisor" in names:
            env.setdefault(fleet_tools.NO_ADVISOR, None)  # None: the launcher takes the switch away, a lean start's too
        else:
            env = {}  # as it started
    elif o.cli == "opencode" and any(n in names for n in ("web", "all")):
        env["OPENCODE_ENABLE_EXA"] = "1"  # OpenCode offers its web search only with this
    left = _with_missing(left, r["dropped"])
    out["record"] = dict(rec, answer=UNANSWERED if not a["given"] else a["answer"] if saved else r["answer"], out=left)
    on = [t for t, v in (r["set"]["tools"] if o.cli == "opencode" else {}).items() if v is True]
    out["probe"] = {"tools": on if o.cli == "opencode" else r["set"]["tools"], "servers": list(r["servers"]), "env": env}
    # without an answer it is as its start had it, and a start with the full home files has the advisor
    out["line"] = line([n for n in left if a["given"] or n != "advisor"], HOW_A_PROBE_ASKS, "here")
    return out


def _unread(paths, what):
    return "can't read %s, so an MCP server in it can't be %s" % (", ".join(dict.fromkeys(paths)), what)


def _box(o):
    """What a Codex or OpenCode lane has: its config files, as they read with the lane's own env."""
    env = {k: v for k, v in (e.split("=", 1) for e in o.env if "=" in e) if v}
    return other_clis.box(o.cli, o.dir, env, o.role, o.gen, sys.stdin.read() if o.config_stdin else "")


def _denied(cli, names):
    """[mcp_deny]'s names. Claude calls a plugin's server plugin:PLUGIN:SERVER; the others know it as SERVER."""
    if cli in other_clis.CLIS:
        more = [n.rsplit(":", 1)[1] for n in names if n.startswith("plugin:")]
        names = names + [n for n in more if fleet_roles.norm_server(n) not in map(fleet_roles.norm_server, fleet_tools.OWN_SERVERS)]
    return names


def _denied_here(b, o, denied):
    """The lane's servers the human switched off, as this lane spells them."""
    no = {fleet_roles.norm_server(n) for n in denied}
    own = {fleet_roles.norm_server(n) for n in fleet_tools.OWN_SERVERS}
    here = list(dict.fromkeys(list(b.servers) + _csv(o.mcp_attached)))
    return [n for n in here if fleet_roles.norm_server(n) in no - own
            or _is_browser(n) and fleet_roles.norm_server(BROWSER) in no]


def _with_missing(left, missing):
    """What a start records as left out: also what was asked for and not given. `fleet tools` takes a name of the
    answer or an add that isn't in it for one that this start gave."""
    return list(dict.fromkeys(left + missing))


def _other_cut(o, r, b, off, blocked, left, out):
    """The set of a Codex or OpenCode lane, and what is really out there."""
    have = list(dict.fromkeys(list(b.servers) + _csv(o.mcp_attached)))
    lean, skills = r["names"][0] != "all", None
    if not any(_is_browser(n) for n in have) and "browser" in left:
        left.remove("browser")  # there is none to miss
    left = [n for n in left if b.servers.get(n[4:] if n.startswith("mcp:") else "", {"on": True})["on"]]
    missing = list(r["dropped"])
    for n in r["asked"]:
        if n.startswith("mcp:") and not b.servers.get(n[4:], {"on": True})["on"]:
            out["notes"].append("%s is switched off in %s's own config, so the lane doesn't get it" % (n, o.cli))
            missing.append(n)
        elif n == "browser" and not any(_is_browser(x) and b.servers.get(x, {"on": True})["on"] for x in have):
            missing.append(n)
    got = r["set"]
    if o.cli == "opencode" and o.gen == "v2":
        got, off, left, missing = None, [], [], []
        if lean:
            out["notes"].append("OpenCode 2 starts with everything, whatever the answer%s" % (
                "" if blocked else ": nothing is left out"))
    elif o.cli == "opencode" and lean and "skills" not in r["names"] and not o.local_model \
            and got["permission"].get("skill") != "deny":
        skills = b.skills()
        if skills is None:
            out["notes"].append("skills: the list follows your own OPENCODE_DISABLE_* settings")
        elif skills:
            out["notes"].append("skills: names only; add `skills` for the descriptions")
    left = _with_missing(left, missing)
    out["record"]["out"] = left
    out["line"] = line([n for n in left if n not in fleet_tools.CLAUDE_ONLY and n != "desktop"])  # nothing to ask for here
    cut = out["cut"] = other_clis.cut(o.cli, b, off, blocked, _csv(o.mcp_attached), got, out["line"], skills)
    back = [n for n in off if n in b.managed] + b.back(cut["config"]) if o.cli == "codex" \
        else [n for n in cut["off"] if n in b.managed] + b.back(cut["deny"])
    if back:
        out["notes"].append("this Mac's managed %s config may bring these back, since it goes over everything a launch can "
                            "set: %s" % (o.cli, ", ".join(back)))


def _direct_only(cli, cwd, lane_env, b=None):
    """The servers only mcp.json has: a lane that names one gets it from the launcher."""
    seen = b.servers if b else claude_servers(cwd, lane_env, [])[0] if cli == "claude" else other_servers(cli, cwd, [])
    return [n for n in fleet_mcp_direct.load()["servers"] if n not in seen]


def line(out, how=None, where="here and in your subagents"):
    """What the lane reads about it at every start; "" when nothing is left out."""
    if not out:
        return ""
    return "Left out %s: %s. A left-out tool looks like it doesn't exist. %s" % (
        where, ", ".join(_shown(n) for n in out), how or HOW_TO_ASK)


def _shown(name):
    """A server's name comes from any project's file, and this goes into the lane's instructions: one line, no more."""
    name = "".join(c if c.isprintable() else "?" for c in name)
    return name if len(name) <= 100 else name[:100] + "..."


def _now():
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def log(name, cli, role, source, record):
    rec = json.loads(record)
    row = {"at": _now(), "event": "launch", "lane": name, "cli": cli, "role": role, "source": source,
           "answer": rec["answer"], "out": rec["out"], "by": rec["by"]}
    with open(os.path.join(state_dir(), "tools-log.jsonl"), "a", encoding="utf-8") as f:
        f.write(json.dumps(row) + "\n")


# ---- the gate ----------------------------------------------------------------------------------------------------

def _broken():
    """{role: McpDenyError} of the roles that can't start. The two can differ, since each can have its own list."""
    out = {}
    for role in fleet_roles.STRICT_ROLES:
        try:
            fleet_roles.mcp_deny_strict(role)
        except fleet_roles.McpDenyError as e:
            out[role] = e
    return out


def gate(role, lane, quiet):
    """The [mcp_deny] list; McpDenyError when it can't be trusted, after telling ROUTE and DECIDE."""
    note = os.path.join(state_dir(), "roles-broken.json")
    try:
        names = fleet_roles.mcp_deny_strict(role)
    except fleet_roles.McpDenyError as e:
        if not quiet:
            try:
                _tell(note, lane, role, e.file, _broken() or {role: e})
            except Exception as x:  # noqa: BLE001  the refusal stands, told or not
                sys.stderr.write("WARN could not tell ROUTE and DECIDE about it: %s\n" % x)
        raise
    if not quiet and os.path.exists(note) and not _broken():
        with _lock(note):
            try:
                os.unlink(note)
            except FileNotFoundError:
                pass
    return names


class _lock:
    def __init__(self, path):
        self.path = path + ".lock"

    def __enter__(self):
        self.f = open(self.path, "a")
        fcntl.flock(self.f, fcntl.LOCK_EX)

    def __exit__(self, *_):
        self.f.close()


def broken_text(path, errors, findings, lanes, age=None):
    """age: how long it has been so, when it is said again (lib/fleet_tools_watch.py)."""
    return "ROLES-BROKEN %s%s: no %s starts until it is mended, since a mistake in it could lift an " \
        "[mcp_deny] block. %s. Waiting: %s. Next: mend that line (fleet roles check), then start or reopen them." % (
            path, " (still, after %s)" % age if age else "", " or ".join(errors), "; ".join(findings), ", ".join(lanes) or "no lane")


def _tell(note, lane, role, path, errors):
    import fleet_mesh
    os.makedirs(state_dir(), exist_ok=True)
    findings = list(dict.fromkeys(x for e in errors.values() for x in str(e).splitlines()))
    what = hashlib.sha256("\0".join([path] + list(errors) + findings).encode()).hexdigest()[:16]
    with _lock(note):
        st = _load(note, [])
        if st.get("what") != what:
            st = {"what": what, "file": path, "findings": findings, "since": time.time(),
                  "lanes": {} if not st else st.get("lanes", {})}
        lanes = {n: x for n, x in st["lanes"].items()  # the others can start again
                 if isinstance(x, dict) and x.get("role") in errors}
        lanes[lane] = {"at": lanes.get(lane, {}).get("at") or _now(), "role": role}
        st["lanes"] = lanes
        tmp = "%s.%d" % (note, os.getpid())
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(st, f, indent=1)
        os.replace(tmp, note)
    text = broken_text(st["file"], errors, st["findings"], sorted(st["lanes"]))
    for desk, env in (("ROUTE", "FLEET_ROUTE"), ("DECIDE", "FLEET_DECIDE")):
        try:
            fleet_mesh.deliver("fleet", os.environ.get(env) or desk, text, reopen=False,
                               message_key="roles-broken-%s-%d" % (what, int(st["since"])))
        except Exception as x:  # noqa: BLE001  one desk that can't be told must not keep the other from hearing it
            sys.stderr.write("WARN could not tell %s about it: %s\n" % (desk, x))


# ---- the command line --------------------------------------------------------------------------------------------

def main(argv):
    if argv[:1] == ["gate"] and len(argv) in (3, 4) and argv[3:] in ([], ["--quiet"]):
        try:
            print(json.dumps(gate(argv[1], argv[2], argv[3:] == ["--quiet"])))
            return 0
        except fleet_roles.McpDenyError as e:
            sys.stderr.write("%s\n" % e)
            return 1
    if argv[:1] == ["log"] and len(argv) == 6:
        log(*argv[1:])
        return 0
    if argv[:1] not in (["pick"], ["set"]):
        sys.stderr.write(__doc__)
        return 2
    p = argparse.ArgumentParser(prog="fleet_launch_tools.py", allow_abbrev=False)
    for k in ("name", "role", "mode"):
        p.add_argument("--" + k, required=True)
    p.add_argument("--arg", default="")
    for k in ("tools", "needs", "keep-tools", "mcp", "mcp-only", "mcp-attached"):
        p.add_argument("--" + k)
    p.add_argument("--cli")
    p.add_argument("--dir")
    p.add_argument("--deny", default="[]")
    p.add_argument("--env", action="append", default=[])
    p.add_argument("--artifact-on", action="store_true")
    p.add_argument("--config-stdin", action="store_true")
    p.add_argument("--gen", default="")
    p.add_argument("--local-model", action="store_true")
    p.add_argument("--tools-saved", action="store_true")  # --tools was checked when it was given and kept since
    p.add_argument("--tools-unanswered", action="store_true")  # the kit's own start of a lane nobody can answer for
    o = p.parse_args(argv[1:])
    try:
        print(json.dumps((pick if argv[0] == "pick" else make)(o)))
        return 0
    except ToolsError as e:
        sys.stderr.write("%s\n" % e)
        return 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))

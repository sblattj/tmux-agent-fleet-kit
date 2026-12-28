#!/usr/bin/env python3
"""Lean tools on Codex and OpenCode (issue #1135): what a lane there really has, and how its answer is put in.

lib/fleet_tools.py decides what is left out, lib/fleet_launch_tools.py asks it and hands the launcher a "cut". This file
reads the box for the first and writes the cut into the lane's start for the second. It decides nothing itself.

  codex-args                stdin: the cut. The -c options of a tmux lane as shell words, for after all others.
  codex-odd-args            the same for servers with an odd name (a dot, a space), for before all others.
  codex-config              stdin: the cut on one line, then the lane's CODEX_CONFIG (ACP). Prints the new one.
  opencode-config FILE      stdin: the cut on one line, then an OPENCODE_CONFIG_CONTENT. Prints the new one. FILE is where
                            the launcher puts the cut's text for the lane.
  opencode-permission       the same for an OPENCODE_PERMISSION.

What each CLI does with it (measured on Codex 0.177.4 and OpenCode 1.19.0, against a stub model):
  Codex     A server switched off with enabled = false and nothing else makes Codex refuse to start when it doesn't know
            that server, and a wrong transport does the same for one it knows. So each gets a dummy transport of its own
            kind (command or url). developer_instructions given with -c replace the profile's, so the line goes after the
            text the lane would have had.
  OpenCode  The last rule that matches wins, and a key a person's config already has keeps its place there, so a deny
            also gets a second spelling ("webfetc?") that comes after everything. A subagent's own allow beats the top
            level, so every agent this box configures gets the denies too.
A server left out by the answer is hidden by rules on OpenCode; one the human switched off ([mcp_deny]) is off, on both.
Python 3.9+, stdlib only; reading Codex's own config needs a Python with tomllib (3.11+).
"""
import base64
import fnmatch
import functools
import io
import json
import os
import plistlib
import re
import shlex
import sys
from xml.parsers.expat import ExpatError

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)
import fleet_opencode_sources as oc  # noqa: E402
import fleet_roles  # noqa: E402
import fleet_tools  # noqa: E402
from fleet_tools import OWN_SERVERS, ToolsError  # noqa: E402

CLIS = ("codex", "opencode")
SYSTEM, PREFERENCES = "/etc/codex", "/Library/Managed Preferences"
OFF = {"command": "true", "url": "http://127.0.0.1:9/"}  # a dummy transport; the server never starts
GONE = {"type": "local", "command": ["true"], "enabled": False}  # as lib/fleet_local_model.py switches one off
SKILLS_OFF = "OPENCODE_DISABLE_CLAUDE_CODE_SKILLS"
SKILLS_HIDDEN = (SKILLS_OFF, "OPENCODE_DISABLE_CLAUDE_CODE", "OPENCODE_DISABLE_EXTERNAL_SKILLS")
SKILLS_CHARS = 3000

_norm = fleet_roles.norm_server
_own = {_norm(x) for x in OWN_SERVERS}


def obj(v):
    return v if isinstance(v, dict) else {}


def _ups(d):
    """The directory and every one above it, the outermost first."""
    out = [os.path.realpath(d)]
    while out[-1] != os.path.dirname(out[-1]):
        out.append(os.path.dirname(out[-1]))
    return out[::-1]


# ---- what the lane has -------------------------------------------------------------------------------------------

class Codex:
    """servers: {name: {"kind", "on"}} of every config layer and plugin Codex could read for this lane. text: the
    developer instructions it would start with."""

    def __init__(self, cwd, env, role, given):
        try:
            import tomllib
        except ImportError:
            raise ToolsError("Codex's config needs a Python with tomllib (3.11 or newer) to know its MCP servers; "
                             "install one (brew install python)")
        self.servers, self.unread, self.text = {}, [], ""
        self.toml, self.error = tomllib.load, tomllib.TOMLDecodeError
        home = env.get("CODEX_HOME") or os.path.join(env.get("HOME") or os.path.expanduser("~"), ".codex")
        mine = os.path.realpath(os.path.join(home, "config.toml"))
        docs = [self.read(p) for p in (os.path.join(SYSTEM, "config.toml"), mine,
                                       os.path.join(home, "fleet-%s.config.toml" % role))]
        # the launcher trusts the lane's folder, so Codex reads the project's own config, from the checkout's top down.
        # What marks that top is the person's to say.
        marks = [m for m in (d.get("project_root_markers") for d in docs + [given]) if isinstance(m, list)]
        marks = [m for m in (marks[-1] if marks else [".git"]) if isinstance(m, str) and m]
        ups = _ups(cwd)
        top = next((i for i in range(len(ups) - 1, -1, -1)
                    if any(os.path.exists(os.path.join(ups[i], m)) for m in marks)), len(ups) - 1)
        docs += [self.read(p) for p in (os.path.join(d, ".codex", "config.toml") for d in ups[top:])
                 if os.path.realpath(p) != mine]
        # these two go over whatever a launch says, so nothing here could switch off what they switch on
        managed = [self.read(os.path.join(SYSTEM, "managed_config.toml"))] + self.preferences()
        plugins = {}
        for doc in docs + managed + [given]:
            self.add(obj(doc.get("mcp_servers")))
            for name, spec in obj(doc.get("plugins")).items():
                _over(plugins.setdefault(name, {}), obj(spec))
            if doc is not given and isinstance(doc.get("developer_instructions"), str):
                self.text = doc["developer_instructions"]
        self.over = {}
        for doc in managed:
            _over(self.over, doc)
        self.managed = [n for n, s in obj(self.over.get("mcp_servers")).items() if obj(s).get("enabled") is True]
        own = set(self.servers)
        for key, conf in plugins.items():  # a folder in the cache with no entry here is a leftover
            name, _, shop = key.rpartition("@")
            root = _version(os.path.join(home, "plugins", "cache", shop, name)) if name and shop else None
            if conf.get("enabled") is False or not root:
                continue
            for s, spec in _plugin(root).items():
                if s not in own and not self.servers.get(s, {}).get("on"):  # of two plugins with it, the one that has it on
                    self.servers.pop(s, None)
                    self.add({s: dict(obj(spec), **{k: v for k, v in obj(obj(conf.get("mcp_servers")).get(s)).items()
                                                    if k == "enabled"})})

    def read(self, path):
        try:
            with open(path, "rb") as f:
                return self.toml(f)
        except (FileNotFoundError, NotADirectoryError):
            return {}
        except (OSError, ValueError):
            self.unread.append(path)
            return {}

    def add(self, table):
        for name, spec in table.items():
            spec, was = obj(spec), self.servers.get(name, {"kind": "command", "on": True})
            kind = "url" if "url" in spec else "command" if "command" in spec else was["kind"]
            self.servers[name] = {"kind": kind, "on": spec.get("enabled", was["on"]) is not False}

    def preferences(self):
        """The config an organization puts in this Mac's managed preferences."""
        out = []
        for d in (PREFERENCES, os.path.join(PREFERENCES, os.environ.get("USER") or "")):
            path = os.path.join(d, "com.openai.codex.plist")
            try:
                with open(path, "rb") as f:
                    text = plistlib.load(f).get("config_toml_base64")
                out += [self.toml(io.BytesIO(base64.b64decode(text)))] if text else []
            except (FileNotFoundError, NotADirectoryError):
                pass
            except (OSError, ValueError, TypeError, AttributeError, plistlib.InvalidFileException, ExpatError):
                self.unread.append(path)
        return out

    def back(self, config):
        """What the managed config brings back, of the tools the cut's config switches off."""
        def at(doc, *keys):
            for k in keys:
                doc = obj(doc).get(k)
            return doc
        return [name for name, *keys in (("web", "web_search"), ("agents", "agents", "enabled"), ("apps", "features", "apps"))
                if at(config, *keys) in (False, "disabled") and at(self.over, *keys) not in (None, at(config, *keys))]


# Codex 0.177.4's own rules, from its source: core-plugin-common/src/installed.rs (the version),
# utils/plugins/src/plugin_namespace.rs (the manifest), core-plugins/src/loader.rs (the servers). It starts without the
# servers of a plugin whose files are broken, so a broken file here is no reason to refuse a launch.
SEMVER = re.compile(r"(0|[1-9]\d*)\.(0|[1-9]\d*)\.(0|[1-9]\d*)"
                    r"(?:-((?!(?:[^+]*\.)?0\d+(?:[.+]|$))[0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*))?(?:\+([0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*))?")


def _version(folder):
    """The one version folder of a plugin that Codex reads: local, or the newest."""
    try:
        names = [e.name for e in os.scandir(folder) if e.is_dir(follow_symlinks=False)
                 and re.fullmatch(r"[A-Za-z0-9._+-]+", e.name)]
    except OSError:
        return None

    def parts(text, none):
        return (none,) + tuple((0, int(x), "0" * len(x)) if x.isdigit() else (1, 0, x) for x in text.split(".")) if text else (1 - none,)

    def order(a, b):
        x, y = SEMVER.fullmatch(a), SEMVER.fullmatch(b)
        if x and y:  # a version with a pre-release part is older than the same one without, build parts are the reverse
            a, b = ([tuple(map(int, m.groups()[:3])), parts(m.group(4), 0), parts(m.group(5), 1)] for m in (x, y))
        return (a > b) - (a < b)
    names.sort(key=functools.cmp_to_key(order))
    return os.path.join(folder, "local" if "local" in names else names[-1]) if names else None


def _plugin(root):
    """{name: entry} of the servers a plugin brings. Only the first manifest counts, and one that is broken is no plugin."""
    def load(rel):
        try:
            with open(os.path.join(root, rel), encoding="utf-8") as f:
                return json.load(f)
        except (OSError, ValueError, RecursionError):
            return None
    if str(obj(load("plugin.json")).get("$schema")).startswith("https://agent-plugins.org/schemas/"):
        return obj(obj(load("mcp.json")).get("mcpServers"))
    first = next((p for p in (os.path.join(d, "plugin.json") for d in (".codex-plugin", ".claude-plugin", ".cursor-plugin"))
                  if os.path.lexists(os.path.join(root, p))), None)
    manifest = load(first) if first else None
    if not isinstance(manifest, dict):
        return {}
    doc = manifest.get("mcpServers")
    if not isinstance(doc, dict):
        named = isinstance(doc, str) and re.match(r"\./[^/]", doc) and ".." not in doc.split("/")
        doc = load(doc if named else ".mcp.json")
    doc = obj(doc)
    inner = doc.pop("mcpServers", None)
    return inner if isinstance(inner, dict) else doc


class OpenCode:
    """servers: as above, of every config file OpenCode could read for this lane. agents: each agent one configures."""

    def __init__(self, cwd, env, gen, given):
        try:
            self.src = oc.Sources(cwd, env, gen)
        except oc.SourceError as e:
            raise ToolsError(str(e))
        self.env, self.cwd = env, cwd
        self.servers, self.unread = {}, []
        self.docs = [d for _, d in self.src.docs] + [given]
        self.agents, self.unnamed = [], []  # unnamed: files whose agent has a name only a full YAML reader could tell
        for _, name, path in self.src.agents:
            names, sure = ([name], True) if gen == "v2" else oc.maybe_names(path, name)  # v2 always uses the path
            self.agents += names if gen else names + [name]
            self.unnamed += [] if sure else [path]
        for doc in self.docs + [d for _, d in self.src.managed]:
            for name, spec in oc.servers(doc).items():
                was = self.servers.get(name, {"on": True})
                self.servers[name] = {"kind": "command", "on": obj(spec).get("enabled", was["on"]) is not False}
            self.agents += [n for k in ("agent", "mode") for n in obj(doc.get(k))]
        self.agents = list(dict.fromkeys(self.agents))
        # what an organization manages is read after the lane's own config, so nothing here could switch it off
        self.managed = [n for _, d in self.src.managed for n, s in oc.servers(d).items()
                        if obj(s).get("enabled") is not False]

    def back(self, deny):
        """What the managed config may bring back: its rules come after everything a launch can set."""
        docs = [x for _, d in self.src.managed for x in [d] + [obj(a) for k in ("agent", "mode") for a in obj(d.get(k)).values()]]
        rules = [d.get("permission") for d in docs]
        allowed = [p for r in rules for p, v in ({"*": r} if isinstance(r, str) else obj(r)).items() if v != "deny"]
        allowed += [p for d in docs for p, v in obj(d.get("tools")).items() if v is True]  # the older way to say it
        return [k for k in deny if any(fnmatch.fnmatchcase(k, p) or fnmatch.fnmatchcase(p, k) for p in allowed)]

    # ---- the skills OPENCODE_DISABLE_CLAUDE_CODE_SKILLS hides

    def skills(self):
        """[(directory, [names])] of the .claude skills this lane loses from its list, the nearest directory first."""
        if any(self.env.get(k) for k in SKILLS_HIDDEN):
            return None  # the person has decided that one already
        root, dirs, more = os.path.realpath(self.cwd), [], []
        while True:  # OpenCode looks up to the top of the checkout, or of the disk outside one
            dirs.append(root)
            if os.path.exists(os.path.join(root, ".git")) or root == os.path.dirname(root):
                break
            root = os.path.dirname(root)
        homes = [h for h in (self.env.get("OPENCODE_TEST_HOME") or self.src.home,) if h]
        dirs = list(dict.fromkeys(dirs + [os.path.realpath(h) for h in homes]))
        for d in dirs:
            more += _skills(os.path.join(d, ".agents", "skills"))
        places = list(self.src.globals) + [os.path.join(h, ".opencode") for h in dirs]
        if self.env.get("OPENCODE_CONFIG_DIR"):
            places.append(os.path.join(self.cwd, self.env["OPENCODE_CONFIG_DIR"]))
        for d in places:
            more += _skills(os.path.join(d, "skill")) + _skills(os.path.join(d, "skills"))
        for doc in self.docs:
            paths = obj(doc.get("skills")).get("paths")
            for p in paths if isinstance(paths, list) else []:
                if isinstance(p, str):
                    more += _skills(os.path.join(self.cwd, os.path.expanduser(p)))
        seen, out = {name for name, _ in more}, []
        for d in dirs:
            base, names = os.path.join(d, ".claude", "skills"), []
            for name, rel in _skills(base):
                if name not in seen and self.may(name):
                    seen.add(name)
                    names.append(rel)
            if names:
                out.append((base, names))
        return out

    def may(self, skill):
        """Not one the person's own rules keep from a lane."""
        last = "allow"
        for doc in self.docs:
            rules = obj(doc.get("permission")).get("skill")
            for pattern, action in ({"*": rules} if isinstance(rules, str) else obj(rules)).items():
                if fnmatch.fnmatchcase(skill, pattern):
                    last = action
        return last != "deny"


def _skills(base):
    """[(name, directory below base)] of the skills OpenCode lists from a directory: those with a description."""
    out, seen = [], set()

    def walk(d, rel):
        real = os.path.realpath(d)
        if real in seen:
            return
        seen.add(real)
        try:
            names = sorted(os.listdir(d))
        except OSError:
            return
        if rel and "SKILL.md" in names:
            try:
                head = oc.front(os.path.join(d, "SKILL.md"))
            except oc.SourceError:
                head = {}
            if head.get("name") and head.get("description"):
                out.append((head["name"], rel))
        for n in names:
            if os.path.isdir(os.path.join(d, n)):
                walk(os.path.join(d, n), os.path.join(rel, n))

    walk(base, "")
    return out


def _plain(text):
    return "".join(c if c.isprintable() else "?" for c in text)


def skills_text(found):
    """What the lane reads instead of the list: every name, as far as SKILLS_CHARS goes."""
    if not found:
        return ""
    parts, room = [], SKILLS_CHARS
    for base, names in found:
        base, shown = _plain(base), []
        for n in map(_plain, names):
            if len(n) + 2 > room:
                break
            room -= len(n) + 2
            shown.append(n)
        rest = len(names) - len(shown)
        more = "%d%s (list that folder)" % (rest, " more" if shown else "") if rest else ""
        parts.append("%s: %s" % (base, ", ".join(shown + ([more] if more else []))))
    return "Skills that are here but not in your skill tool's list. Before a task one of them fits, read " \
        "FOLDER/NAME/SKILL.md and follow it. By folder:\n%s" % "\n".join("- " + p for p in parts)


def box(cli, cwd, env, role, gen, given):
    """given: the text of the CODEX_CONFIG or OPENCODE_CONFIG_CONTENT the person passes with --env, "" without one."""
    try:
        doc = oc.loads(given) if given.strip() else {}
    except (ValueError, RecursionError):
        doc = None
    if not isinstance(doc, dict):
        raise ToolsError("the config given with --env is no JSON object, so its MCP servers are not known")
    return Codex(cwd, env, role, doc) if cli == "codex" else OpenCode(cwd, env, gen, doc)


# ---- the cut -----------------------------------------------------------------------------------------------------

def cut(cli, b, off, blocked, attached, got, line, skills=None):
    """What the launcher passes on. off: servers the answer leaves out, whether the lane has them or not, blocked: those
    the human switched off (by the names this lane has), attached: the direct ones, got: the resolver's set, None for a
    lane without an answer. skills: OpenCode.skills()."""
    got, have = got or {}, list(dict.fromkeys(list(b.servers) + attached))
    here = [n for n in off if n in have]
    stuck = [n for n in blocked if n in b.managed]
    if stuck:
        raise ToolsError("%s is switched off in roles.toml [mcp_deny], and this Mac's managed %s config switches it "
                         "on after everything a launch can set; take it out there"
                         % (", ".join(stuck), "Codex" if cli == "codex" else "OpenCode"))
    if cli == "codex":
        config = dict(obj(got.get("config")))
        own = {n: {k: v for k, v in spec.items() if k != "enabled"}
               for n, spec in obj(config.pop("mcp_servers", None)).items() if _norm(n) in _own}
        servers = {}
        for name in dict.fromkeys(here + blocked):
            kind = "command" if name in attached else b.servers[name]["kind"]
            servers[name] = {kind: OFF[kind], "enabled": False}
        # the fleet's own: over tmux only when Codex has it, since a tool list alone would be a server with no command
        return {"config": config, "off": servers, "own": own, "here": [n for n in own if n in b.servers],
                "line": line, "text": b.text}
    deny = [k for k, v in obj(got.get("permission")).items() if v == "deny"]
    # The last word on every server's rule: the resolver knows the browser by one name only. One whose rule could take a
    # tool of a server that stays is switched off instead, and the resolver's own rule for it goes
    stay = [n for n in have if n not in off + blocked]
    clash = [n for n in off if n in obj(got.get("mcp")) or fleet_tools.opencode_clash(n, stay)]
    deny = [k for k in deny if k not in map(tools_of, clash)]
    switched = blocked + [n for n in here if n in clash and n not in blocked]
    deny += [x for x in (tools_of(n) for n in here if n not in switched) if deny and x not in deny]
    return {"deny": deny, "agents": b.agents if deny else [], "off": switched, "env": {SKILLS_OFF: "1"} if skills else {},
            "text": "\n\n".join(x for x in (line, skills_text(skills)) if x)}


def tools_of(server):
    """The pattern of its tools on OpenCode, as lib/fleet_tools.py spells it."""
    return fleet_tools.opencode_prefix(server) + "*"


def _toml(v):
    if isinstance(v, bool):
        return "true" if v else "false"
    if isinstance(v, str):  # JSON's own \u pairs for an emoji are no TOML, and TOML wants DEL escaped
        return json.dumps(v, ensure_ascii=False).replace("\x7f", "\\u007f")
    if isinstance(v, list):
        return "[%s]" % ",".join(map(_toml, v))
    return "{%s}" % ",".join("%s=%s" % (_toml(k), _toml(x)) for k, x in v.items())


def _flat(prefix, v):
    if isinstance(v, dict):
        for k, x in v.items():
            yield from _flat(prefix + [k], x)
    else:
        yield "%s=%s" % (".".join(prefix), _toml(v))


def text_with(text, line):
    return "%s\n\n%s\n" % (text.rstrip("\n"), line) if text.strip() else line + "\n"


def codex_args(c):
    """-c options, for after every other one. A server name -c can't spell in a dotted key goes in a table of its own,
    which would replace what other options said of the servers: odd_args, for before them."""
    out = list(_flat([], c["config"]))
    servers = dict(c["off"], **{n: s for n, s in c["own"].items() if n in c["here"]})
    out += [x for n, s in servers.items() if not _odd(n) for x in _flat(["mcp_servers", n], s)]
    if c["line"]:
        out.append("developer_instructions=" + _toml(text_with(c["text"], c["line"])))
    return [x for v in out for x in ("-c", v)]


def _odd(name):
    return not re.fullmatch(r"[A-Za-z0-9_-]+", name)


def odd_args(c):
    odd = {n: s for n, s in c["off"].items() if _odd(n)}
    return ["-c", "mcp_servers=" + _toml(odd)] if odd else []


def _over(base, top):
    for k, v in top.items():
        if isinstance(v, dict) and isinstance(base.get(k), dict):
            _over(base[k], v)
        else:
            base[k] = v


def codex_config(c, doc):
    _over(doc, c["config"])
    servers = doc["mcp_servers"] = obj(doc.get("mcp_servers"))
    servers.update(c["off"])  # whole: in the lane's own config a server's transport may be of the other kind
    for n, s in c["own"].items():
        if n in servers or n in c["here"]:
            servers[n] = dict(obj(servers.get(n)))
            _over(servers[n], s)
    if c["line"]:
        own = doc.get("developer_instructions")
        doc["developer_instructions"] = text_with(own if isinstance(own, str) else c["text"], c["line"])
    return doc


def _late(key):
    """The same rule in a spelling no config has, so that it comes after every one of them."""
    return key[:-1] + ("?*" if key.endswith("*") else "?")


def _denied(rules, deny):
    rules = {"*": rules} if isinstance(rules, str) else obj(rules)
    for k in deny:
        for spelled in (k, _late(k)):
            rules.pop(spelled, None)
            rules[spelled] = "deny"
    return rules


def opencode_config(c, doc, path):
    if c["deny"]:
        doc["permission"] = _denied(doc.get("permission"), c["deny"])
        agents = doc["agent"] = obj(doc.get("agent"))
        for n in dict.fromkeys(c["agents"] + list(agents)):
            agents[n] = dict(obj(agents.get(n)))
            agents[n]["permission"] = _denied(agents[n].get("permission"), c["deny"])
    if c["off"]:
        mcp = doc["mcp"] = obj(doc.get("mcp"))
        mcp.update({n: dict(GONE) for n in c["off"]})
        if not oc.direct_server(mcp.get("servers")):
            for n in c["off"]:
                obj(mcp.get("servers")).pop(n, None)
    if c["text"]:
        had = doc.get("instructions")
        doc["instructions"] = (had if isinstance(had, list) else []) + [path]
    return doc


def opencode_permission(c, doc):
    """OpenCode puts OPENCODE_PERMISSION over the finished config, so a new pattern in it would come last."""
    rules = {"*": doc} if isinstance(doc, str) else obj(doc)
    for k in c["deny"]:
        third = k + "*" if k.endswith("*") else k[:-2] + "?" + k[-1]  # the config above already has the other two
        for spelled in (k, third):
            rules.pop(spelled, None)
        rules[third] = "deny"
    return rules


def main(argv):
    if argv in (["codex-args"], ["codex-odd-args"]):
        c = json.loads(sys.stdin.read())
        print(shlex.join((codex_args if argv == ["codex-args"] else odd_args)(c)))
        return 0
    if argv[:1] in (["codex-config"], ["opencode-permission"]) and len(argv) == 1 \
            or argv[:1] == ["opencode-config"] and len(argv) == 2:
        first, _, rest = sys.stdin.read().partition("\n")
        try:
            doc = oc.loads(rest)
        except (ValueError, RecursionError):
            doc = None
        if not isinstance(doc, (dict, str) if argv[0] == "opencode-permission" else dict):
            sys.stderr.write("the lane's config is no JSON object, so its tool answer can't go in\n")
            return 1
        c = json.loads(first)
        if argv[0] == "codex-config":
            doc = codex_config(c, doc)
        elif argv[0] == "opencode-config":
            doc = opencode_config(c, doc, argv[1])
        else:
            doc = opencode_permission(c, doc)
        print(json.dumps(doc, separators=(",", ":")))
        return 0
    sys.stderr.write(__doc__)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))

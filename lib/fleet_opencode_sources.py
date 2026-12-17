"""Issue #894: every config file on this box that OpenCode loads for a lane, read the way OpenCode reads it.

A lane on a local model (lib/fleet_local_model.py) has to know each agent, MCP server and provider rule the user's own
config declares, to keep the lane on that model. OpenCode v1 and v2 look in slightly different places; this reads the
union, so a file only one of them loads can cost a needless override, never a missed one.

Read, in load order (checked against OpenCode 1.19.0 src/config/{config,paths,agent,command}.ts and 2.2.5
core/src/config/discovery.ts):
  global      ${XDG_CONFIG_HOME:-~/.config}/opencode (and $FLEET_OC_CONFIG_DIR when set): config.json, opencode.json,
              opencode.jsonc
  explicit    $OPENCODE_CONFIG
  project     opencode.json and opencode.jsonc in the lane's dir and every parent
  directories .opencode in the lane's dir and every parent, ~/.opencode, $OPENCODE_CONFIG_DIR: the same two files
  markdown    {agent,agents}/**/*.md, {mode,modes}/*.md and {command,commands}/**/*.md in the global dir and in each of
              those directories
  managed     the system dir and macOS managed preferences. v1 applies them after the lane's own config, so the caller
              has to refuse what it cannot override.
$OPENCODE_DISABLE_PROJECT_CONFIG=1 (or true) skips the project files and the .opencode dirs, as it does in OpenCode.

Not read, and why: an organisation's remote config (a signed-in account, or a well-known URL) is fetched by OpenCode at
start and is in no local file; a plugin can change the config in code.

JSONC is allowed in every file (comments, trailing commas), as in OpenCode. A file that exists and can't be read or
parsed raises SourceError naming the file, never its text: OpenCode logs such a file and goes on without it, or stops,
depending on the version and the file, so nobody can say what the lane would run with.
"""
import json
import os
import re
import subprocess
import sys

STRING = r'"(?:\\.|[^"\\])*"'
COMMENTS = re.compile(STRING + r'|//[^\r\n]*|/\*[\s\S]*?\*/')
COMMAS = re.compile(STRING + r'|,\s*(?=[}\]])')
NAMES = ("opencode.json", "opencode.jsonc")
PLIST = "ai.opencode.managed.plist"


class SourceError(Exception):
    pass


def obj(v):
    return v if isinstance(v, dict) else {}


def loads(text):
    def keep(m):
        return m.group(0) if m.group(0).startswith('"') else " "
    return json.loads(COMMAS.sub(keep, COMMENTS.sub(keep, text)))


def _text(path):
    """The file's text, or None when there is no such file."""
    try:
        with open(path, "rb") as f:
            return f.read().decode("utf-8-sig")
    except (FileNotFoundError, NotADirectoryError):
        return None
    except (OSError, ValueError) as e:
        raise SourceError("cannot read the OpenCode config %s (%s)" % (path, type(e).__name__)) from None


def read(path):
    """The config object in PATH; {} for a missing or empty file."""
    text = _text(path)
    if not text:
        return {}
    try:
        doc = loads(text)
    except (ValueError, RecursionError):
        raise SourceError("cannot parse the OpenCode config %s as JSON with comments" % path) from None
    if not isinstance(doc, dict):
        raise SourceError("the OpenCode config %s is not a JSON object" % path)
    return doc


def _ups(d):
    """D and its parents, the outermost first."""
    out = [d]
    while os.path.dirname(d) != d:
        d = os.path.dirname(d)
        out.append(d)
    return out[::-1]


def _unique(paths):
    seen, out = set(), []
    for p in paths:
        r = os.path.realpath(p)
        if r not in seen:
            seen.add(r)
            out.append(p)
    return out


def _markdown(d, tops, deep):
    """(name, path) of each .md file under D/<top>; the name is the path below <top> without .md."""
    for top in tops:
        root, seen = os.path.join(d, top), set()
        for cur, dirs, files in os.walk(root, followlinks=True):
            real = os.path.realpath(cur)
            if real in seen:  # a symlink loop
                dirs[:] = []
                continue
            seen.add(real)
            if not deep:
                dirs[:] = []
            dirs.sort()
            for f in sorted(files):
                if f.endswith(".md"):
                    p = os.path.join(cur, f)
                    yield os.path.relpath(p, root)[:-3].replace(os.sep, "/"), p


def front(path):
    """The plain top-level `key: value` lines of a markdown file's front matter."""
    m = re.match(r"\s*---[ \t]*\r?\n([\s\S]*?)\r?\n---", _text(path) or "")
    out = {}
    for line in (m.group(1).splitlines() if m else ()):
        k = re.match(r"""["']?([A-Za-z_]+)["']?\s*:\s*(.*?)\s*$""", line)
        if k:
            v = k.group(2)
            q = re.match(r"""(["'])(.*?)\1""", v)
            out[k.group(1)] = q.group(2) if q else re.sub(r"\s+#.*$", "", v)
    return out


def _managed(env):
    test = env.get("OPENCODE_TEST_MANAGED_CONFIG_DIR")  # OpenCode v1's own override
    d = test or ("/Library/Application Support/opencode" if sys.platform == "darwin" else "/etc/opencode")
    docs = [(p, read(p)) for p in (os.path.join(d, n) for n in NAMES)]
    if sys.platform == "darwin" and not test:
        import getpass
        base = "/Library/Managed Preferences"
        for p in (os.path.join(base, getpass.getuser(), PLIST), os.path.join(base, PLIST)):
            if not os.path.exists(p):
                continue
            try:
                r = subprocess.run(["plutil", "-convert", "json", "-o", "-", p], stdout=subprocess.PIPE,
                                   stderr=subprocess.DEVNULL, timeout=20)
                doc = json.loads(r.stdout.decode("utf-8"))
            except (OSError, ValueError, subprocess.SubprocessError):
                doc = None
            if not isinstance(doc, dict):
                raise SourceError("cannot read the managed OpenCode preferences %s" % p)
            docs.append((p, doc))
    return d, [(p, doc) for p, doc in docs if doc]


class Sources:
    """docs: (path, config) in load order. agents: (kind, name, path) and commands: (name, path) of markdown files."""

    def __init__(self, cwd=None, env=None):
        env = os.environ if env is None else env
        cwd = os.path.abspath(cwd or os.getcwd())
        home = env.get("HOME") or os.path.expanduser("~")
        homes = _unique([h for h in (home, env.get("OPENCODE_TEST_HOME")) if h])
        self.cwd, self.home = cwd, home
        self.globals = _unique([p for p in (
            os.path.join(cwd, env.get("XDG_CONFIG_HOME") or os.path.join(home, ".config"), "opencode"),
            env.get("FLEET_OC_CONFIG_DIR")) if p])
        ups = [] if env.get("OPENCODE_DISABLE_PROJECT_CONFIG") in ("1", "true") else \
            _unique(_ups(os.path.realpath(cwd)) + _ups(cwd))
        self.project = bool(ups)
        extra = env.get("OPENCODE_CONFIG_DIR")
        dirs = [os.path.join(d, ".opencode") for d in ups + homes] + ([os.path.join(cwd, extra)] if extra else [])
        files = [os.path.join(g, n) for g in self.globals for n in ("config.json",) + NAMES]
        if env.get("OPENCODE_CONFIG"):
            files.append(os.path.join(cwd, env["OPENCODE_CONFIG"]))
        files += [os.path.join(d, n) for d in ups + dirs for n in NAMES]
        for g in self.globals:
            if os.path.exists(os.path.join(g, "config")):
                raise SourceError("%s is OpenCode's old TOML config; start opencode once to convert it, or remove it"
                                  % os.path.join(g, "config"))
        self.docs = [(p, doc) for p, doc in ((p, read(p)) for p in _unique(files)) if doc]
        managed_dir, self.managed = _managed(env)
        roots = _unique(self.globals + dirs)
        self.agents = [(kind, n, p) for d in roots for kind, tops, deep in
                       (("agent", ("agent", "agents"), True), ("mode", ("mode", "modes"), False))
                       for n, p in _markdown(d, tops, deep)]
        self.commands = [(n, p) for d in roots for n, p in _markdown(d, ("command", "commands"), True)]
        self.managed_markdown = [p for tops in (("agent", "agents"), ("mode", "modes"), ("command", "commands"))
                                 for _, p in _markdown(managed_dir, tops, True) if front(p).get("model")]


def direct_server(v):
    """A server entry itself, not the map of servers (or the timeouts) OpenCode v2 keeps under the same key."""
    return isinstance(v, dict) and (v.get("type") in ("local", "remote") or isinstance(v.get("enabled"), bool))


def servers(doc):
    """{name: entry} of a config's MCP servers: mcp.NAME (v1) and mcp.servers.NAME (v2)."""
    out = {}
    for name, v in obj(doc.get("mcp")).items():
        if name in ("servers", "timeout") and not direct_server(v):
            if name == "servers":
                for n, s in obj(v).items():
                    out.setdefault(n, s)
            continue
        out[name] = v
    return out

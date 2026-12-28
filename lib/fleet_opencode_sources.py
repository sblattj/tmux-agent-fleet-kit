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
On v2 $OPENCODE_CONFIG_DIR stands in for the global dir (util/src/global.ts); on v1 it is one more dir. With gen given,
only that version's places are read. $OPENCODE_DISABLE_PROJECT_CONFIG=1 (or true) skips the project files and the
.opencode dirs, as it does in OpenCode; on v2 $OPENCODE_CONFIG_PROJECT_DISABLE is read first. An OPENCODE_CONFIG_DIR the
kit made itself for a local lane (it holds MARKER) is nobody's config and is skipped.

Not read, and why: an organisation's remote config (a signed-in account, or a well-known URL) is fetched by OpenCode at
start and is in no local file; a plugin can change the config in code. A file written after the launch is not seen either:
on v2 the lane's own rules hold for it (fleet_local_model.py start_env), and v1 does not load it.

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
VARIABLE = r'\{(?:env|file):[^{}\r\n]+\}'
COMMENTS = re.compile(STRING + "|" + VARIABLE + r'|//[^\r\n]*|/\*[\s\S]*?\*/')
COMMAS = re.compile(STRING + r'|,\s*(?=[}\]])')
NAMES = ("opencode.json", "opencode.jsonc")
MARKER = ".fleet-local-lane"
PLIST = "ai.opencode.managed.plist"


class SourceError(Exception):
    pass


def obj(v):
    return v if isinstance(v, dict) else {}


def loads(text):
    """JSON with comments and trailing commas. A {env:NAME} or {file:PATH} outside a string, which OpenCode replaces
    before it parses, reads as that text: the caller sees a variable, not its value."""
    def keep(m):
        t = m.group(0)
        return t if t.startswith('"') else json.dumps(t) if t.startswith("{") else " "
    return json.loads(COMMAS.sub(keep, COMMENTS.sub(keep, text)))


def is_variable(v):
    return isinstance(v, str) and re.fullmatch(VARIABLE, v) is not None


def on(v):
    """OpenCode's reading of a flag in the environment."""
    return v in ("1", "true")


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
    """(name, path) of each .md file under D/<top>; the name is the path below <top> without .md. A dir linked twice is
    read under both names, as OpenCode does; only a link back to a dir it is inside of stops the walk."""
    def walk(cur, rel, above):
        real = os.path.realpath(cur)
        if real in above:
            return
        try:
            names = sorted(os.listdir(cur))
        except (FileNotFoundError, NotADirectoryError):
            return
        except OSError as e:
            raise SourceError("cannot read the OpenCode config dir %s (%s)" % (cur, type(e).__name__)) from None
        for n in names:
            p = os.path.join(cur, n)
            if os.path.isdir(p):
                if deep:
                    yield from walk(p, rel + n + "/", above | {real})
            elif n.lower().endswith(".md"):  # a Mac's disk doesn't tell .MD from .md, nor does OpenCode there
                yield rel + (n[:-3] or n), p

    for top in tops:
        yield from walk(os.path.join(d, top), "", frozenset())


def front(path):
    """The plain top-level `key: value` lines of a markdown file's front matter."""
    m = re.match(r"\s*---[ \t]*\r?\n([\s\S]*?)\r?\n---", _text(path) or "")
    out = {}
    for line in (m.group(1).splitlines() if m else ()):
        k = re.match(r"""["']?([A-Za-z_]+)["']?\s*:(.*)""", line)
        if k:
            v = k.group(2).strip()
            q = re.match(r"""(["'])(.*?)\1""", v)
            out[k.group(1)] = q.group(2) if q else re.sub(r"(?<!\s)\s+#.*$", "", v)
    return out


NAME = re.compile(r"""(["']?)name\1([\s\ufeff]*):(.*)""")  # any blank: OpenCode's second reading takes them all
# what else a line of YAML can start with that may turn out to be the key `name`
HIDDEN = re.compile(r"""\?|\{|<<|&\S|!(?!\[)\S*(?:\s|$)|\*\S+\s*:|\[.*\]\s*:|"[^"]*\\""")
# lines that end with no quote, bracket or tag open, so a `name:` line below them is a key of its own. Every other line
# only costs one more name, so this list stays short.
_VALUE = r"""(?:[|>][+-]?|"[^"\\]*"|'[^']*'|\[[^][{}"'#]*\]|\{[^][{}"'#]*\})[ \t]*(?:[ \t]\#.*)?"""
_KEY = r"""(?:[\w.][\w./*-]*|"[\w./* -]+"|'[\w./* -]+')[ \t]*:"""
_WORD = r"""[^][\s"'{}&!*|>?%@`#,:-]"""
PLAIN = re.compile(r"""%s(?:[ \t]+(?:%s|%s.*)?)?|[ \t]+(?:-[ \t]+)?(?:%s(?:[ \t]+|$))?(?:%s|%s(?:[^:]|:(?![ \t]|$))*)?"""
                   % (_KEY, _VALUE, _WORD, _KEY, _VALUE, _WORD))


def maybe_names(path, name):
    """(names, sure): every name OpenCode 1 may give the agent of a markdown file, for a rule on each. Python has no YAML
    reader, so this doesn't try to be one: any line that could be the name counts, and the path's own name (name) too,
    unless there is one such line and all above it are PLAIN. Not sure: a name can be written there in a way this doesn't
    see, and the file may have rules."""
    try:
        with open(path, "rb") as f:
            text = f.read().decode("utf-8", "replace").lstrip("\ufeff")
    except OSError:
        return [name], True  # OpenCode can't read it either
    m = re.match(r"\s*---(?!-)([^\n]*)(?:\n|$)", text)
    if not m:
        return [name], True
    if m.group(1).strip():
        return [name], False  # another language than YAML
    head = re.split(r"(?m)^---", text[m.end():], maxsplit=1)[0]
    lines = [x for x in re.split(r"\r\n|\n|\r", head) if x.strip(" \t") and x[0] != "#"]
    names, sure, plain, first = [], True, True, True
    for n, x in enumerate(lines):
        note = x.lstrip(" \t")[0] == "#"
        if first and x[0] in " \t" and not note:
            sure = False
        if x[0] == "\t":
            x = x.lstrip(" \t")  # a tab is no indent in YAML: the key is a top-level one
        if HIDDEN.match(x):
            sure = False
        first = first and note
        k = NAME.match(x)
        if not k:
            plain = plain and (bool(names) or note or PLAIN.fullmatch(x) is not None)
            continue
        gap, value = k.group(2), k.group(3)
        # no key without a blank behind the colon or with an odd one before it, unless OpenCode reads it again
        plain = plain and value[:1] in ("", " ", "\t") and not gap.strip(" \t")
        got = _scalar(value)
        rest = (lines[i] for i in range(n + 1, len(lines)))
        below = next((y for y in rest if ":" in value or y.lstrip(" \t")[0] != "#"), "-")
        if not got or below[0] in " \t":
            sure = False
        names += got
    if len(names) != 1 or not plain:
        names.append(name)
    rules = re.search(r"permission|tools|\\[uxU\r\n]|!!|(?m:^[ \t]*\?)", head)
    return list(dict.fromkeys(names)), sure or not rules


def _scalar(v):
    """What a one-line YAML value may be read as: none when that takes a YAML reader. OpenCode reads a file that is no valid
    YAML a second time, with every value that has a colon in it as it stands, its comment included."""
    raw = v.strip(" \t")
    q = re.fullmatch(r"""(?:"([^"\\]+)"|'((?:[^']|'')+)')(?:[ \t]+#.*)?""", raw)
    if q:
        return [q.group(1) or q.group(2).replace("''", "'")]
    v = re.sub(r"(?<![ \t])[ \t]+#.*$", "", raw)
    if any(c == "\ufeff" or c.isspace() and c != " " for c in raw):
        return []
    if not v or v[0] in "-?:,[]{}#&*!|>'\"%@`.~+" or re.search(r":( |$)", v):
        return []
    if v.lower() in ("null", "true", "false"):
        return []
    if re.fullmatch(r"0[xXoObB][\da-fA-F_]*|\d[\d_.,:eETZtz+ -]*", v) and not re.fullmatch(r"[1-9]\d{0,14}", v):
        return []  # a number or a date, which YAML writes in its own way
    return [v] + ([raw] if raw != v and ":" in raw else [])


def agent_names(name, head, gen=""):
    """What OpenCode calls the agent of a markdown file. v1 lets its front matter (head) name it, v2 always uses the path
    (name). A generation nobody knows: both."""
    if not head.get("name"):
        return [name]
    return {"v1": [head["name"]], "v2": [name]}.get(gen, [name, head["name"]])


def _managed(env):
    test = env.get("OPENCODE_TEST_MANAGED_CONFIG_DIR")  # v1's own override; the kit's tests use it for v2 too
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

    def __init__(self, cwd=None, env=None, gen=""):
        env = os.environ if env is None else env
        cwd = os.path.abspath(cwd or os.getcwd())
        home = env.get("HOME") or os.path.expanduser("~")
        homes = _unique([h for h in (home, env.get("OPENCODE_TEST_HOME")) if h])
        self.cwd, self.home = cwd, home
        extra = os.path.join(cwd, env["OPENCODE_CONFIG_DIR"]) if env.get("OPENCODE_CONFIG_DIR") else None
        if extra and os.path.exists(os.path.join(extra, MARKER)):
            extra = None
        if gen == "v2" and extra:
            self.globals, extra = [extra], None
        else:
            self.globals = _unique([p for p in (
                os.path.join(cwd, env.get("XDG_CONFIG_HOME") or os.path.join(home, ".config"), "opencode"),
                env.get("FLEET_OC_CONFIG_DIR")) if p])
        off = env.get("OPENCODE_DISABLE_PROJECT_CONFIG")
        if gen == "v2":
            off = env.get("OPENCODE_CONFIG_PROJECT_DISABLE", off)
        ups = [] if on(off) else _unique(_ups(os.path.realpath(cwd)) + _ups(cwd))
        self.project = bool(ups)
        dirs = [os.path.join(d, ".opencode") for d in ups + homes] + ([extra] if extra else [])
        names = NAMES if gen == "v2" else ("config.json",) + NAMES
        files = [os.path.join(g, n) for g in self.globals for n in names]
        self.explicit = os.path.join(cwd, env["OPENCODE_CONFIG"]) if env.get("OPENCODE_CONFIG") else None
        files += [self.explicit] if self.explicit else []
        files += [os.path.join(d, n) for d in ups + dirs for n in NAMES]
        for g in self.globals if gen != "v2" else ():
            if os.path.isfile(os.path.join(g, "config")):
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

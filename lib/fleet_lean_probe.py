#!/usr/bin/env python3
"""Lean probes: what a probe lane starts with instead of the human's home files and the shared fleet rules.

  fleet_lean_probe.py plan --cli claude|opencode     one JSON object on stdout, always exit 0:
      {"lean": false, "why": TEXT}                   the probe starts as before, with the full home files
      {"lean": true, "text": TEXT, "settings": {}}   claude: TEXT is the whole appended prompt, settings is merged into
                                                     the lane's --settings file
      {"lean": true, "text": TEXT, "plugin": []}     opencode: TEXT is the agent prompt, plugin one more plugin entry

A lean start needs all of: roles.toml `lean_probe` not "off", the human's own short rules in
$FLEET_CONFIG_DIR/probe-rules.md, readable, not empty and ending with the END line, and the kit's roles/probe.md and roles/probe-rules.txt.
Anything missing gives the full start, so a probe never runs without rules. `why` starts with "warn: " when the human
should hear about it (the file is there but can't be used); a missing file or the setting is a choice and is not one.
Only text and the list of unused tools change here. The read-only limits stay in roles/probe.* and bin/fleet.
"""
import glob
import json
import os
import re
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import fleet_browser_need  # noqa: E402
import fleet_roles  # noqa: E402

ROOT = os.path.dirname(HERE)
RULES = "probe-rules.md"
END = "<!-- end of probe rules -->"  # the last line of that file: without it the file was cut short
# mesh tools a probe has no use for, over the ones roles/probe.claude.json already denies; its inbox stays
MESH_EXTRA = ("decision_refresh", "decision_revise", "outbox_verify", "peer_list", "side_end", "side_list", "side_start")
KEY = "leanprobe"  # lean_probe without what is not a letter
SETS = re.compile(r"""[ \t]*lean_probe[ \t]*=[ \t]*(["'])(on|off)\1[ \t]*(#.*)?""")
STRING = r"""(?:"(?:\\.|[^"\\])*"|'[^']*'|[\w.+-]+)"""
HEADER = re.compile(r"\s*\[[\w. -]+\]\s*(?:#.*)?")
PLAIN = re.compile(r"\s*(?:%s|\[\s*(?:%s\s*(?:,\s*|(?=\])))*\])\s*(?:#.*)?" % (STRING, STRING))  # one value, or one list of them


def resembles(text):
    """Could TEXT, a line or a key, be a damaged lean_probe? Also anything called lean, but not clean."""
    return distance(text, "anywhere") <= 3 or bool(re.search(r"(?i)(?<!c)lean", text.rsplit("=", 1)[0]))


def distance(text, starts="word", within=None):
    """How many letters TEXT's nearest piece is away from lean_probe: lost, added, changed or swapped. A piece starts
    with a word, or anywhere; with WITHIN, in that many first characters."""
    letters, start = "", []  # start[j]: letter j starts a word
    for i, c in enumerate(text):
        if c.isalpha():
            letters += c.lower()
            word = i == 0 or not text[i - 1].isalpha() or (c.isupper() and text[i - 1].islower())
            start.append((word or starts == "anywhere") and i < (within or len(text)))
    text, rows = letters, [[0]]  # rows[i][j]: the edits that turn i letters of the name into a piece ending at j
    for j in range(1, len(text) + 1):
        rows[0].append(0 if j < len(text) and start[j] else rows[0][-1] + 1)
    for i, k in enumerate(KEY, 1):
        rows.append([i])
        for j, c in enumerate(text, 1):
            rows[i].append(min([rows[i - 1][j] + 1, rows[i][j - 1] + 1, rows[i - 1][j - 1] + (k != c)] + [
                rows[i - 2 - a][j - 2 - b] + 1 + a + b for a in range(3) for b in range(3 - a)  # swapped, a or b between
                if i > 1 + a and j > 1 + b and k == text[j - 2 - b] and c == KEY[i - 2 - a]]))
    return min(rows[-1])


def config_dir():
    d = os.environ.get("FLEET_CONFIG_DIR")
    return d or os.path.join(os.environ.get("XDG_CONFIG_HOME") or os.path.expanduser("~/.config"), "fleet")


def setting():
    """(value, error). It is on when roles.toml has no such setting, or one plain line that says on.

    Nothing here lists wrong spellings. A line the loader took as another setting is that setting; anything else that
    resembles lean_probe, wherever it is, is an error, and the caller then starts full. A comment line is no setting."""
    path = fleet_roles.path()
    try:
        with open(path) as f:
            text = f.read()
    except FileNotFoundError:
        if os.path.islink(path):
            return None, "can't read %s (it links to a file that isn't there)" % path
        return fleet_roles.KIT_TOP["lean_probe"], None
    except (OSError, ValueError) as e:
        return None, "can't read %s (%s)" % (path, getattr(e, "strerror", None) or "not text")
    _, findings, _ = fleet_roles.read(text)
    bad = {e.line for e in findings}
    took = {n: (table, k) for table, keys in fleet_roles.parse(text, []).items() for k, (_, n) in keys.items()
            if n not in bad}
    said, odd, left = [], [], []

    def look():  # the lines in a row that nobody took, as one text: a stray line break can split the name
        hit = [n for n, line in left if resembles(line)]
        if hit or distance("\n".join(line for _, line in left)) <= 3:
            odd.extend(hit or [n for n, _ in left])
        left.clear()
    lines = text.splitlines()
    for n, line in enumerate(lines, 1):
        table, k = took.get(n, (None, None))
        if (table, k) == ("top", "lean_probe") and SETS.fullmatch(line):
            said.append(SETS.fullmatch(line).group(2))
        elif k and k != "lean_probe" and PLAIN.fullmatch(line.split("=", 1)[1]):
            look()
            if (table != "top" or k not in fleet_roles.TOP) and resembles(k):
                odd.append(n)
        elif line.replace("\ufeff", "").lstrip().startswith("#"):
            # a comment, unless a stray break put the end of the name there: at most 3 breaks, so 3 lines back
            before = "\n".join(x for _, x in left[-3:])
            after = [line] + [x for x in lines[n:n + 1] if n + 1 not in took]  # the break can be on both sides
            if left and any(distance("\n".join([before] + after[:i]), within=len(before)) <= 3 for i in (1, 2)):
                left.append((n, line))
        elif n not in bad and HEADER.fullmatch(line):
            look()
        elif line.strip():
            left.append((n, line))
    look()
    if odd or len(said) > 1:
        return None, '%s%s: lean_probe goes in once, on a line of its own above the first [table], as ' \
            'lean_probe = "on" or "off"' % (path, ":" + ",".join(map(str, odd)) if odd else "")
    return said[0] if said else fleet_roles.KIT_TOP["lean_probe"], None


def read(path):
    if not os.path.isfile(path):  # a pipe would hang the launch
        raise OSError(0, "not a file") if os.path.exists(path) else FileNotFoundError(2, "no such file")
    with open(path, encoding="utf-8-sig") as f:
        text = f.read().strip()
    if "\0" in text:
        raise OSError(0, "not text")
    return text


def homes():
    """The home folder as given and as resolved: a CLI may name a file by either."""
    h = os.path.expanduser("~")
    return list(dict.fromkeys([h, os.path.realpath(h)]))


def claude_files():
    """Home files Claude Code loads by itself. A probe's folder is under home by default, so home's own files, .claude
    ones included, also count as a parent folder's; the AGENTS.md ones load once no CLAUDE.md is left."""
    out = []
    for h in homes():
        for c in (os.environ.get("CLAUDE_CONFIG_DIR"), os.path.join(h, ".claude")):
            out += [os.path.join(c, n) for n in ("CLAUDE.md", "AGENTS.md", os.path.join("rules", "**"))] if c else []
        out += [os.path.join(h, n) for n in ("CLAUDE.md", "CLAUDE.local.md", "AGENTS.md")]
    return list(dict.fromkeys(out))


def opencode_files():
    """Home files OpenCode loads by itself, and those the home config lists under `instructions` (the installer lists the
    shared fleet rules there). A URL or a path relative to the project stays."""
    out = [os.path.join(config_dir(), "AGENTS.fleet.md")]
    for h in homes():
        x = os.environ.get("XDG_CONFIG_HOME") or os.path.join(h, ".config")
        out += [os.path.join(x, "opencode", "AGENTS.md"), os.path.join(h, ".claude", "CLAUDE.md"),
                os.path.join(h, "AGENTS.md"), os.path.join(h, "CLAUDE.md")]
        for n in ("config.json", "opencode.json", "opencode.jsonc"):
            try:
                listed = fleet_browser_need.load_jsonc(read(os.path.join(x, "opencode", n))).get("instructions")
            except (OSError, ValueError, AttributeError):  # no such file, or one OpenCode can't use either
                continue
            for f in listed if isinstance(listed, list) else []:
                f = os.path.join(h, f[2:]) if isinstance(f, str) and f.startswith("~/") else f
                if isinstance(f, str) and os.path.isabs(f):
                    out += [f] + glob.glob(f, recursive=True)
    return list(dict.fromkeys(out))


def plan(cli):
    if cli not in ("claude", "opencode"):
        return {"lean": False, "why": "no lean start for %s" % cli}
    s, err = setting()
    if err:
        return {"lean": False, "why": "warn: " + err}
    if s != "on":
        return {"lean": False, "why": "roles.toml lean_probe is %s" % s}
    mine = os.path.join(config_dir(), RULES)
    if not os.path.lexists(mine):
        return {"lean": False, "why": "no %s" % mine}
    try:
        own = read(mine)
    except (OSError, UnicodeDecodeError) as e:
        return {"lean": False, "why": "warn: can't read %s (%s)" % (mine, getattr(e, "strerror", None) or "not text")}
    if own.split("\n")[-1].strip() != END:
        return {"lean": False, "why": "warn: %s is %s" % (mine, "cut short: its last line is not " + END if own else "empty")}
    own = own[:-len(END)].strip()
    if all(not x.strip() or x.startswith("#") for x in own.split("\n")):
        return {"lean": False, "why": "warn: %s holds no rules" % mine}
    text = "\n\n".join([read(os.path.join(ROOT, "roles", "probe.md")),
                        read(os.path.join(ROOT, "roles", "probe-rules.txt")),
                        "## The human's own rules\n\n" + own]) + "\n"
    out = {"lean": True, "text": text}
    if cli == "claude":
        # easel: a chart tool Claude Code itself brings, whatever the MCP settings say
        out["settings"] = {"claudeMdExcludes": claude_files(),
                           "deny": ["mcp__fleet__" + t for t in MESH_EXTRA] + ["mcp__easel__chart"],
                           "env": {"CLAUDE_CODE_DISABLE_ADVISOR_TOOL": "1"}}
    else:
        out["plugin"] = ["file://" + os.path.join(HERE, "fleet_lean_probe_opencode.js"), {"files": opencode_files()}]
    return out


def main(argv):
    if len(argv) != 4 or argv[1:3] != ["plan", "--cli"]:
        sys.stderr.write(__doc__)
        return 2
    try:
        out = plan(argv[3])
    except Exception as e:  # anything unforeseen: the full start, said out loud
        out = {"lean": False, "why": "warn: %s: %s" % (type(e).__name__, e)}
    print(json.dumps(out))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))

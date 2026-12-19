#!/usr/bin/env python3
"""fleet artifact-tool: whether the Claude lanes and desks this box starts load the Artifact tool (issue #976).

  fleet artifact-tool status [--json]   the setting and where it comes from, what a new lane gets, and any Claude
                                        settings file that turns the tool off on its own
  fleet artifact-tool on|off [--json]   write artifact_tool = "on"|"off" in roles.toml; only that line changes

It costs a kit lane about 8k tokens at the start of every session (Claude Code 2.1.353, where it comes as the built-in
claude-artifacts MCP server; about 14k as the single Artifact tool under --strict-mcp-config), so the default is off. The setting is read
at each launch, reopen, move and desk start (bin/fleet exports CLAUDE_CODE_DISABLE_ARTIFACT); a running session keeps
what it started with. Cost mode takes the tool out too, whatever the setting says (#147). One lane keeps it with
keepTools ["Artifact"] in its goal file or --keep-tools Artifact (a worker), or --env CLAUDE_CODE_DISABLE_ARTIFACT=0.

Any "off" in Claude's own settings wins over all of that (measured on Claude Code 2.1.353): enableArtifact false, a
permissions deny on Artifact, or CLAUDE_CODE_DISABLE_ARTIFACT=1 in an env block. The kit only reports those files, it
never writes them. It reads the user's settings.json and the managed settings files; a project's own .claude/settings
files are not read.

  python3 lib/fleet_artifact_tool.py lane [--keep]   off or on: what bin/fleet gives a lane (--keep: it asked for the tool)
"""
import json
import os
import re
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import fleet_compact_cap  # noqa: E402
import fleet_roles  # noqa: E402

KEY = "artifact_tool"
ENV = "CLAUDE_CODE_DISABLE_ARTIFACT"
TOOL = "Artifact"


class Refused(Exception):
    pass


# ---- what a lane gets ------------------------------------------------------------------------------------------

def setting():
    """(on|off, file|kit): roles.toml, else the kit default; a bad value is warned about and reads as the default."""
    return fleet_roles.resolve(KEY)


def lane(keep=False):
    if keep:
        return "on"
    return "off" if fleet_roles.cost_mode()["on"] else setting()[0]


# ---- Claude's own settings, read-only --------------------------------------------------------------------------

def claude_settings_files():
    home = (os.environ.get("FLEET_CLAUDE_HOME") or os.environ.get("CLAUDE_CONFIG_DIR")
            or os.path.join(os.path.expanduser("~"), ".claude"))
    return [os.path.join(home, "settings.json")] + fleet_compact_cap.managed_files()


def why_off(doc):
    """What in this Claude settings document turns the tool off, or None."""
    if not isinstance(doc, dict):
        return None
    if doc.get("enableArtifact") is False:
        return "enableArtifact is false"
    env = doc.get("env")
    if isinstance(env, dict) and fleet_compact_cap.truthy(str(env.get(ENV, ""))):
        return "env %s=%s" % (ENV, env[ENV])
    perms = doc.get("permissions")
    deny = perms.get("deny") if isinstance(perms, dict) else None
    if isinstance(deny, list) and TOOL in deny:
        return "permissions.deny has %s" % TOOL
    return None


def blocked_by():
    """([{file, why}] for each file that turns the tool off, [{file, error}] for each one that could not be read)."""
    found, unread = [], []
    for f in claude_settings_files():
        try:
            with open(f, encoding="utf-8") as fh:
                doc = json.load(fh)
        except FileNotFoundError:
            continue
        except (OSError, ValueError) as e:
            unread.append({"file": f, "error": str(e)})
            continue
        why = why_off(doc)
        if why:
            found.append({"file": f, "why": why})
    return found, unread


# ---- status ----------------------------------------------------------------------------------------------------

def status():
    value, source = setting()
    cost = fleet_roles.cost_mode()["on"]
    found, unread = blocked_by()
    return {"setting": value, "source": source, "path": fleet_roles.path(), "costMode": cost,
            "lanes": "off" if found else lane(), "blockedBy": found, "unread": unread}


def status_lines(st):
    where = "kit default" if st["source"] == "kit" else "%s in %s" % (KEY, st["path"])
    lines = ["artifact tool: %s (%s)" % (st["setting"], where)]
    if st["costMode"] and st["setting"] == "on":
        lines.append("cost mode is on, so new lanes start without it until fleet cost-mode off")
    for b in st["blockedBy"]:
        lines.append("NOTE your Claude settings turn it off: %s (%s). Claude goes by that, so the kit can't bring the tool "
                     "back, not with on, keepTools or --env" % (b["why"], b["file"]))
    for u in st["unread"]:
        lines.append("NOTE could not read %s (%s), so a setting there that turns the tool off would not show here"
                     % (u["file"], u["error"]))
    lines.append("a new Claude lane or desk: %s" % ("without the tool" if st["lanes"] == "off" else "with the tool"))
    return lines


# ---- the roles.toml line ---------------------------------------------------------------------------------------

_LINE = re.compile(r"""^([ \t]*(?:"%s"|%s)[ \t]*=[ \t]*)("[^"]*"|'[^']*'|[^#\s]*)""" % (KEY, KEY))


def with_line(text, value):
    """TEXT with artifact_tool = "VALUE" among the top-level keys: its line rewritten in place (a comment after it
    stays), else a new line before the first [table], else at the end."""
    lines = text.splitlines(keepends=True)
    at = next((i for i, ln in enumerate(lines) if ln.lstrip().startswith("[")), len(lines))
    for i in range(at):
        if _LINE.match(lines[i]):
            lines[i] = _LINE.sub(lambda m: '%s"%s"' % (m.group(1), value), lines[i], count=1)
            return "".join(lines)
    if at and not lines[at - 1].endswith("\n"):
        lines[at - 1] += "\n"
    return "".join(lines[:at]) + '%s = "%s"\n' % (KEY, value) + "".join(lines[at:])


def _values(text):
    """Every key's value without line numbers, and how many lines the parser refused."""
    bad = []
    doc = fleet_roles.parse(text, bad)
    return {(t, k): v[0] for t, keys in doc.items() for k, v in keys.items()}, len(bad)


def write(value):
    """Set the key. False when the file already says so."""
    p = os.path.realpath(fleet_roles.path())  # a symlinked file stays a symlink
    mode = 0o600
    try:
        with open(p, encoding="utf-8", newline="") as f:
            text = f.read()
        mode = os.stat(p).st_mode & 0o777
    except FileNotFoundError:
        text = ""
    except (OSError, UnicodeDecodeError) as e:
        raise Refused("can't read %s: %s" % (p, e))
    before, bad = _values(text)
    new = with_line(text, value)
    after, bad_after = _values(new)
    before[("top", KEY)] = value
    if after != before or bad_after != bad or _twice(new):
        raise Refused("%s: could not set %s without touching another line; fix the file first (fleet roles check)"
                      % (p, KEY))
    if new == text:
        return False
    os.makedirs(os.path.dirname(p), exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=".roles-", dir=os.path.dirname(p))
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="") as f:
            f.write(new)
            os.fchmod(f.fileno(), mode)
        os.replace(tmp, p)
    except BaseException:
        os.unlink(tmp)
        raise
    return True


def _twice(text):
    n = 0
    for ln in text.splitlines():
        if ln.lstrip().startswith("["):
            break
        n += bool(_LINE.match(ln))
    return n > 1


def switch(value):
    """Turn the setting on or off; the lines to print."""
    if value == "off" and setting() == ("off", "kit") and fleet_roles.load(warn=False)[2] is None:
        return ["artifact tool: already off (kit default); nothing written"]
    changed = write(value)
    out = ["artifact tool: %s%s (%s)" % ("" if changed else "already ", value, fleet_roles.path())]
    if changed:
        out.append("new lanes, reopens and desk starts use it; a running session keeps what it started with")
    st = status()
    out += [ln for ln in status_lines(st)[1:] if value == "on"]
    return out


# ---- CLI -------------------------------------------------------------------------------------------------------

def main(argv):
    args = list(argv)
    if not args or args[0] in ("-h", "--help", "help"):
        sys.stdout.write("\n\n".join(__doc__.split("\n\n")[:4]) + "\n")
        return 0 if args else 2
    verb, rest = args[0], args[1:]
    if verb == "lane" and rest in ([], ["--keep"]):
        print(lane(bool(rest)))
        return 0
    if verb not in ("on", "off", "status") or rest not in ([], ["--json"]):
        sys.stderr.write("usage: fleet artifact-tool on|off|status [--json]\n")
        return 2
    lines = None
    if verb != "status":
        try:
            lines = switch(verb)
        except Refused as e:
            sys.stderr.write("fleet artifact-tool: %s\n" % e)
            return 1
    if rest:
        print(json.dumps(status(), indent=1))
    else:
        print("\n".join(lines or status_lines(status())))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))

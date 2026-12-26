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
import json
import os
import subprocess
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
RULES = "probe-rules.md"
END = "<!-- end of probe rules -->"  # the last line of that file: without it the file was cut short
# mesh tools a probe has no use for, over the ones roles/probe.claude.json already denies; its inbox stays
MESH_EXTRA = ("decision_refresh", "decision_revise", "outbox_verify", "peer_list", "side_end", "side_list", "side_start")


def config_dir():
    d = os.environ.get("FLEET_CONFIG_DIR")
    return d or os.path.join(os.environ.get("XDG_CONFIG_HOME") or os.path.expanduser("~/.config"), "fleet")


def setting():
    r = subprocess.run([sys.executable, os.path.join(HERE, "fleet_roles.py"), "get", "lean_probe"],
                       capture_output=True, text=True, timeout=20)
    return r.stdout.strip()


def read(path):
    with open(path, encoding="utf-8") as f:
        return f.read().strip()


def homes():
    """The home folder as given and as resolved: a CLI may name a file by either."""
    h = os.path.expanduser("~")
    return list(dict.fromkeys([h, os.path.realpath(h)]))


def claude_files():
    """Home files Claude Code loads by itself. ~/AGENTS.md counts as a parent folder's file once no CLAUDE.md is left."""
    out = []
    for h in homes():
        c = os.environ.get("CLAUDE_CONFIG_DIR") or os.path.join(h, ".claude")
        out += [os.path.join(c, "CLAUDE.md"), os.path.join(c, "rules", "**")]
        out += [os.path.join(h, n) for n in ("CLAUDE.md", "CLAUDE.local.md", "AGENTS.md")]
    return list(dict.fromkeys(out))


def opencode_files():
    out = []
    for h in homes():
        x = os.environ.get("XDG_CONFIG_HOME") or os.path.join(h, ".config")
        out += [os.path.join(x, "opencode", "AGENTS.md"), os.path.join(h, ".claude", "CLAUDE.md"),
                os.path.join(h, "AGENTS.md"), os.path.join(h, "CLAUDE.md")]
    return list(dict.fromkeys(out))


def plan(cli):
    if cli not in ("claude", "opencode"):
        return {"lean": False, "why": "no lean start for %s" % cli}
    s = setting()
    if s != "on":
        return {"lean": False, "why": "roles.toml lean_probe is %s" % (s or "unreadable")}
    mine = os.path.join(config_dir(), RULES)
    if not os.path.lexists(mine):
        return {"lean": False, "why": "no %s" % mine}
    try:
        own = read(mine)
    except (OSError, UnicodeDecodeError) as e:
        return {"lean": False, "why": "warn: can't read %s (%s)" % (mine, getattr(e, "strerror", None) or "not text")}
    if not own.endswith(END):
        return {"lean": False, "why": "warn: %s is %s" % (mine, "cut short: its last line is not " + END if own else "empty")}
    own = own[:-len(END)].strip()
    if not own:
        return {"lean": False, "why": "warn: %s holds no rules" % mine}
    text = "\n\n".join([read(os.path.join(ROOT, "roles", "probe.md")),
                        read(os.path.join(ROOT, "roles", "probe-rules.txt")),
                        "## The human's own rules\n\n" + own]) + "\n"
    out = {"lean": True, "text": text}
    if cli == "claude":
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

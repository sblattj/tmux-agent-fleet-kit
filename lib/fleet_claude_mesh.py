#!/usr/bin/env python3
"""fleet_claude_mesh.py: issue #756, a Claude lane loads the fleet mesh MCP server once.

Every non-probe Claude lane gets `--plugin-dir <kit>` (bin/fleet, tmux and ACP), and the kit plugin's
`.claude-plugin/plugin.json` starts the mesh as `plugin:fleet:fleet`. Proven on Claude Code 2.1.346: --plugin-dir alone
loads that server whether or not fleet@fleet-kit is installed or enabled (enabledPlugins false does not stop it); only a
settings scope that blocks `plugin:fleet:fleet` does. So the launcher leaves its own `fleet` --mcp-config entry out
unless the plugin's server is blocked for the lane, and keeps it then (and on any doubt: an unreadable settings file),
so a lane never ends up with no mailbox. A probe lane keeps its own entry (--strict-mcp-config, no plugin).

  fleet_claude_mesh.py launcher-entry --dir DIR [--settings FILE]...
      prints `plugin` (leave the launcher's fleet entry out, the plugin serves the mesh) or `keep: <why>` (keep it).
      Reads managed settings (FLEET_CLAUDE_MANAGED_DIRS, as lib/fleet_compact_cap.py), the user settings
      (CLAUDE_CONFIG_DIR or ~/.claude), DIR/.claude/settings.json and settings.local.json, and each --settings file.
  fleet_claude_mesh.py twice [--state DIR]
      one line per launch record under DIR/launch (tmux) and DIR/acp (ACP) that loads the mesh twice: the launcher's
      fleet entry next to the plugin. Exit 0 either way.
"""
import glob
import json
import os
import re
import shlex
import sys
sys.path += {os.path.dirname(os.path.realpath(__file__))}.difference(sys.path)  # this file may be loaded on its own
import fleet_state_guard  # noqa: E402,F401  only the installed kit uses the real records

PLUGIN_SERVER = "plugin:fleet:fleet"
MANAGED_DIRS = ("/Library/Application Support/ClaudeCode", "/etc/claude-code")


def managed_files():
    dirs = os.environ.get("FLEET_CLAUDE_MANAGED_DIRS")
    dirs = [d for d in dirs.split(":") if d] if dirs is not None else MANAGED_DIRS
    out = []
    for d in dirs:
        f = os.path.join(d, "managed-settings.json")
        if os.path.isfile(f):
            out.append(f)
        dd = os.path.join(d, "managed-settings.d")
        if os.path.isdir(dd):
            out.extend(os.path.join(dd, n) for n in sorted(os.listdir(dd)) if n.endswith(".json"))
    return out


def settings_files(cwd, extra=()):
    cdir = os.environ.get("CLAUDE_CONFIG_DIR") or os.path.join(os.path.expanduser("~"), ".claude")
    files = managed_files() + [os.path.join(cdir, "settings.json")]
    if cwd:
        files += [os.path.join(cwd, ".claude", "settings.json"), os.path.join(cwd, ".claude", "settings.local.json")]
    return files + list(extra)


def blocks(doc):
    """Why this settings document blocks the plugin's mesh server, or None."""
    if not isinstance(doc, dict):
        return "not a JSON object"
    for d in doc.get("deniedMcpServers") or []:
        if not isinstance(d, dict):
            return "deniedMcpServers has an entry that is not an object"
        if d.get("serverName") == PLUGIN_SERVER:
            return "deniedMcpServers names %s" % PLUGIN_SERVER
        if "serverCommand" in d:  # could match the plugin's command line; never guess
            return "deniedMcpServers has a serverCommand entry"
    allow = doc.get("allowedMcpServers")
    if allow is not None:
        if not isinstance(allow, list) or not any(
                isinstance(a, dict) and a.get("serverName") == PLUGIN_SERVER for a in allow):
            return "allowedMcpServers does not name %s" % PLUGIN_SERVER
    return None


def launcher_entry(cwd, extra=()):
    """('plugin', None) when the plugin serves the lane's mesh, else ('keep', why)."""
    for f in settings_files(cwd, extra):
        if not os.path.exists(f):
            continue
        try:
            with open(f) as fh:
                doc = json.load(fh)
        except (OSError, ValueError) as e:
            return "keep", "%s is unreadable (%s)" % (f, e.__class__.__name__)
        why = blocks(doc)
        if why:
            return "keep", "%s: %s" % (f, why)
    return "plugin", None


MESH = re.compile(r"fleet_mesh(_serve)?\.py")


def twice_tmux(path):
    """A tmux launch record (launch/NAME.sh) loads the mesh twice: --plugin-dir with a --mcp-config holding the mesh."""
    try:
        with open(path, errors="replace") as fh:
            text = fh.read()
    except OSError:
        return False
    for line in text.splitlines():
        if "--plugin-dir" in line and "--mcp-config" in line and "--strict-mcp-config" not in line:
            cfg = line.split("--mcp-config", 1)[1].split(" --", 1)[0]
            try:
                words = shlex.split(cfg)
            except ValueError:
                words = []
            if len(words) == 1 and not words[0].lstrip().startswith("{"):  # issue #1024: a 0600 file path
                try:
                    with open(words[0], errors="replace") as fh:
                        cfg = fh.read()
                except OSError:
                    cfg = ""
            if MESH.search(cfg):
                return True
    return False


def twice_acp(path):
    """An ACP config (acp/NAME.config.json) loads the mesh twice: a fleet_mesh.py mcpServer and extraArgs plugin-dir."""
    try:
        with open(path) as fh:
            cfg = json.load(fh)
    except (OSError, ValueError):
        return False
    if not isinstance(cfg, dict) or cfg.get("cli") != "claude":
        return False
    extra = ((((cfg.get("meta") or {}).get("claudeCode") or {}).get("options") or {}).get("extraArgs") or {})
    if "plugin-dir" not in extra:
        return False
    return any(MESH.search(json.dumps(s)) for s in cfg.get("mcpServers") or [])


def twice(state):
    out = []
    for p in sorted(glob.glob(os.path.join(state, "launch", "*.sh"))):
        if twice_tmux(p):
            out.append((os.path.basename(p)[:-3], p))
    for p in sorted(glob.glob(os.path.join(state, "acp", "*.config.json"))):
        if twice_acp(p):
            out.append((os.path.basename(p)[:-len(".config.json")], p))
    return out


def main(argv):
    if argv[:1] == ["launcher-entry"]:
        cwd, extra, i = None, [], 1
        while i < len(argv):
            if argv[i] == "--dir" and i + 1 < len(argv):
                cwd = argv[i + 1]
            elif argv[i] == "--settings" and i + 1 < len(argv):
                extra.append(argv[i + 1])
            else:
                sys.exit(__doc__)
            i += 2
        verdict, why = launcher_entry(cwd, extra)
        print(verdict if verdict == "plugin" else "keep: %s" % why)
        return 0
    if argv[:1] == ["twice"]:
        state = argv[2] if argv[1:2] == ["--state"] and len(argv) > 2 else (os.environ.get("FLEET_STATE") or os.path.join(
            os.environ.get("XDG_STATE_HOME") or os.path.join(os.path.expanduser("~"), ".local", "state"), "fleet"))
        for name, p in twice(state):
            print("%s %s" % (name, p))
        return 0
    sys.exit(__doc__)


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))

#!/usr/bin/env python3
"""#664: can an AUTH desk on agy reach the password injector's fill_totp?

  fleet_auth_totp.py check [--agy-home H] [--dir D] [--agent fleet-auth] [--lane AUTH]
        Prints `ok <server>` (exit 0), or `missing <why>` (exit 1) when no MCP server the agy desk gets exposes a tool
        named fill_totp (a gateway's prefixed name such as `<server>_fill_totp` counts).

An agy desk gets only agy's own MCP config (its agent file says inheritMcp): the global
$FLEET_AGY_HOME/config/mcp_config.json (default ~/.gemini) and the workspace <dir>/.agents/mcp_config.json, the same
files lib/fleet_browser_need.py reads for `--needs browser`. `fleet launch` attaches no direct servers from mcp.json on
agy (bin/fleet warns), so AUTH's stored-TOTP sign-in (step 3, docs/design/auth-desk.md) is there only when one of
those files lists a server with fill_totp. #666 gives an agy lane mcp.json's role servers through a per-lane agent,
$FLEET_STATE/launch/<lane>.agy-agent/.agents/agents/fleet-<role>-direct.md, whose frontmatter `mcpServers:` list has
one JSON flow item per server (`  - {"name": ..., "command": ..., "args": [...], "env"?: {...}}`, the mesh first as
"fleet"). Where that file exists, its servers count too (the kit's own "fleet" skipped). Before a launch has written it,
fleet_mcp_direct.AGY_DIRECT (#666's constant, read when the check runs) says the launch will attach mcp.json's role
servers, and those count. Both are probed the way `fleet mcp check` does.

Read-only. An HTTP server is asked `initialize` and `tools/list` only (lib/fleet_mcp_catalog.py: one wall-clock
budget, no redirects, no OAuth); a server that needs client-managed auth is skipped. A stdio server is started with its
own configured command and env, asked `tools/list`, then killed (lib/fleet_mcp_direct.py probe); no tool is ever
called. Nothing is printed from a config but server names, so no secret reaches the output."""
import os
import re
import sys
from pathlib import Path

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)

import fleet_browser_need as bn  # noqa: E402
import fleet_mcp_direct as direct  # noqa: E402
from fleet_mcp_catalog import find_tool  # noqa: E402

TOOL = "fill_totp"
STDIO_SECS = float(os.environ.get("FLEET_AUTH_TOTP_STDIO_SECS") or 10)


def is_totp(name):
    return isinstance(name, str) and (name == TOOL or name.endswith("_" + TOOL))


def agy_home():
    return Path(os.environ.get("FLEET_AGY_HOME") or os.path.join(os.path.expanduser("~"), ".gemini"))


def _allowed(spec, tool):
    enabled = spec.get("enabled_tools", spec.get("enabledTools"))
    disabled = spec.get("disabled_tools", spec.get("disabledTools")) or []
    return (enabled is None or tool in enabled) and tool not in disabled


def state_dir():
    return os.environ.get("FLEET_STATE") or os.path.join(
        os.environ.get("XDG_STATE_HOME") or os.path.join(os.path.expanduser("~"), ".local", "state"), "fleet")


def lane_agent(lane, role="auth"):
    """#666: the per-lane agy agent that carries mcp.json's servers for the role."""
    return os.path.join(state_dir(), "launch", "%s.agy-agent" % lane, ".agents", "agents", "fleet-%s-direct.md" % role)


def direct_servers(lane, role="auth"):
    """({name: spec}, note): the direct servers the agy lane gets, else ({}, ""). The lane's #666 agent file wins
    when it exists; before a launch has written it, mcp.json's role list when fleet_mcp_direct.AGY_DIRECT is on."""
    path = lane_agent(lane, role) if lane else ""
    if path and os.path.isfile(path):
        return agent_servers(path), ""
    if not getattr(direct, "AGY_DIRECT", False):
        return {}, ""
    try:
        return direct.resolve(direct.load(), role), ""
    except direct.ConfigError as e:
        return {}, "mcp.json: %s" % e


def agent_servers(path):
    """{name: spec} from an agy agent file's frontmatter `mcpServers:` list of JSON flow items; "fleet" skipped."""
    import json
    out, inside = {}, False
    try:
        with open(path, encoding="utf-8") as f:
            text = f.read()
    except OSError:
        return out
    parts = text.split("---", 2)
    if len(parts) < 3:
        return out
    for line in parts[1].splitlines():
        if re.match(r"^mcpServers:\s*$", line):
            inside = True
            continue
        if inside and re.match(r"^\S", line):
            break
        m = re.match(r"^\s+-\s+(\{.*\})\s*$", line) if inside else None
        if not m:
            continue
        try:
            item = json.loads(m.group(1))
        except ValueError:
            continue
        name, cmd = item.get("name"), item.get("command")
        if not isinstance(name, str) or name == "fleet" or not isinstance(cmd, str) or not cmd:
            continue
        args = item.get("args") if isinstance(item.get("args"), list) else []
        env = item.get("env") if isinstance(item.get("env"), dict) else {}
        out[name] = {"command": cmd, "args": [str(a) for a in args], "env": {k: str(v) for k, v in env.items()}}
    return out


def check(home=None, workdir=None, agent="fleet-auth", lane="AUTH", role="auth"):
    """(ok, detail): detail is the server that has fill_totp, or why none does."""
    home = Path(home) if home else agy_home()
    cwd = Path(workdir or os.getcwd())
    attached, note = direct_servers(lane, role)
    for name, spec in attached.items():
        res = direct.probe(name, spec, timeout=STDIO_SECS)
        if res.get("ok") and any(is_totp(t) for t in res.get("names") or []):
            return True, "%s (the lane's direct servers)" % name
    try:
        regs = bn.agy(cwd, home, agent if (home / "config/agents" / ("%s.md" % agent)).is_file() else None)
    except bn.ConfigError as e:
        return False, str(e)
    except (OSError, ValueError, TypeError):
        return False, "cannot read the agy MCP config"
    if not regs:
        why = "agy's MCP config lists no server for AUTH"
        if attached:
            why += ", and its direct servers (%s) have no %s" % (", ".join(attached), TOOL)
        return False, why + ("; %s" % note if note else "")
    names, skipped = [], []
    for name, reg in sorted(regs.items()):
        spec = bn.object_value(reg)
        if not bn.usable(spec, "agy"):
            continue
        names.append(name)
        url = spec.get("url") or spec.get("serverUrl")
        if isinstance(url, str) and url:
            if any(spec.get(k) for k in ("oauth", "authProviderType", "bearer_token_env_var", "env_http_headers")):
                skipped.append(name)
                continue
            headers = bn.object_value(spec.get("headers"))
            if any(not isinstance(v, str) or re.search(r"\{(?:env:|file:)|\$\{", v) for v in [url, *headers.values()]):
                skipped.append(name)
                continue
            if find_tool([(name, url, headers)], lambda _n, t: is_totp(t) and _allowed(spec, t)):
                return True, name
            continue
        cmd = spec.get("command")
        if not isinstance(cmd, str) or not cmd.strip():
            continue
        args = spec.get("args") if isinstance(spec.get("args"), list) else []
        env = bn.object_value(spec.get("env"))
        try:
            full = direct.expand_spec({"command": cmd, "args": [str(a) for a in args],
                                       "env": {k: str(v) for k, v in env.items()}})
        except (TypeError, ValueError):
            continue
        full.setdefault("env", {})
        res = direct.probe(name, full, timeout=STDIO_SECS)
        if res.get("ok") and any(is_totp(t) and _allowed(spec, t) for t in res.get("names") or []):
            return True, name
    if not names:
        return False, "agy's MCP config lists no enabled server for AUTH" + ("; %s" % note if note else "")
    why = "no server in agy's MCP config (%s) exposes %s" % (", ".join(names), TOOL)
    if skipped:
        why += " (not checked, they need client-managed auth: %s)" % ", ".join(skipped)
    if attached:
        why += ", nor do its direct servers (%s)" % ", ".join(attached)
    return False, why + ("; %s" % note if note else "")


FIX = ("put the password injector in mcp.json's roles.auth (an agy lane gets those servers with #666), or list it in "
       "agy's MCP config (global config/mcp_config.json or the desk dir's .agents/mcp_config.json; env names only, no "
       "secrets)")


def main(argv):
    if not argv or argv[0] != "check":
        print(__doc__.strip().split("\n\n")[0], file=sys.stderr)
        return 2
    home, workdir = direct._opt(argv, "--agy-home"), direct._opt(argv, "--dir")
    agent, lane = direct._opt(argv, "--agent", "fleet-auth"), direct._opt(argv, "--lane", "AUTH")
    ok, detail = check(home, workdir, agent, lane)
    print("%s %s" % ("ok" if ok else "missing", detail))
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))

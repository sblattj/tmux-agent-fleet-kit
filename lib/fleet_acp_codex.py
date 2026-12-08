#!/usr/bin/env python3
"""fleet_acp_codex: the codex lane's CODEX_CONFIG under --transport acp (issue #295).

    fleet_acp_codex.py config --role R --name N --state DIR --mesh PATH [--rules FILE] [--codex-home DIR] [--roles DIR]

prints the JSON the codex-acp adapter reads from CODEX_CONFIG. codex-acp has no `-p PROFILE` passthrough, so the
role profile the tmux launch selects with `-p fleet-ROLE` is read here and sent as session config instead:

  - the profile: $CODEX_HOME/fleet-ROLE.config.toml (what install/codex.sh wrote, fleet rules already merged when
    rules scope is lanes), else the kit's roles/ROLE.codex.toml with --rules FILE appended to its
    developer_instructions (the same merge install/codex.sh makes), else none (a warning, as the tmux launch does).
  - the mesh: a complete mcp_servers.fleet (this checkout's lib/fleet_mesh.py, this fleet's FLEET_STATE and the lane's
    FLEET_NAME and FLEET_ROLE in its env) merged with the profile's mcp_servers.fleet keys (enabled_tools). It rides in
    the config, not in session/new mcpServers: codex-acp drops a requested mcpServers entry whose name the config
    already defines (createSessionConfig, DISABLE_MCP_CONFIG_FILTERING), and an ACP McpServer has no enabled_tools,
    so the mesh through mcpServers would lose the role's tool allowlist or be dropped. Codex also starts stdio MCP
    servers with a cleared env, so the fleet vars are passed explicitly.
  - approval_policy, sandbox_mode and sandbox_workspace_write are refused: under ACP the danger is the session mode
    (agent-full-access), and these keys alone downgrade it to Guardian review (probe c5).

Exit 2 with FAIL on a bad profile (no tomllib, a TOML error, a mode-fighting key): never a silent launch without the role.
"""
import argparse
import json
import os
import sys

FIGHTS_MODE = ("approval_policy", "sandbox_mode", "sandbox_workspace_write")


def fail(msg):
    print("FAIL %s" % msg, file=sys.stderr)
    sys.exit(2)


def load_toml(path):
    try:
        import tomllib
    except ImportError:
        fail("python3 has no tomllib (3.11+ needed) to read the codex role profile %s" % path)
    try:
        with open(path, "rb") as f:
            return tomllib.load(f)
    except (OSError, ValueError) as e:
        fail("codex role profile %s: %s" % (path, e))


def profile(role, codex_home, roles_dir, rules):
    """(dict, source path or None, note) for the role."""
    inst = os.path.join(codex_home, "fleet-%s.config.toml" % role)
    if os.path.isfile(inst):
        return load_toml(inst), inst, None
    kit = os.path.join(roles_dir, "%s.codex.toml" % role)
    if os.path.isfile(kit):
        d = load_toml(kit)
        if rules and os.path.isfile(rules) and isinstance(d.get("developer_instructions"), str):
            with open(rules) as f:
                d["developer_instructions"] = d["developer_instructions"].rstrip("\n") + "\n\n" + f.read().rstrip("\n") + "\n"
        return d, kit, "codex profile fleet-%s not installed (%s); using the kit's %s" % (role, inst, kit)
    return {}, None, "no codex profile for role %s (%s or %s); launching without role text" % (role, inst, kit)


def build(role, name, state, mesh, codex_home, roles_dir, rules=None):
    d, src, note = profile(role, codex_home, roles_dir, rules)
    bad = [k for k in FIGHTS_MODE if k in d]
    if bad:
        fail("codex role profile %s sets %s: under --transport acp the lane's danger is the agent-full-access mode, and "
             "these keys alone downgrade it (Guardian review); remove them from the profile" % (src, ", ".join(bad)))
    servers = dict(d.get("mcp_servers") or {})
    fleet = dict(servers.get("fleet") or {})
    env = dict(fleet.get("env") or {})
    env.update({"FLEET_STATE": state, "FLEET_NAME": name, "FLEET_ROLE": role})
    if role == "decide":
        env["FLEET_DECIDE"] = name
    fleet.update({"command": sys.executable or "python3", "args": [mesh, "serve"], "env": env})
    servers["fleet"] = fleet
    d["mcp_servers"] = servers
    return d, src, note


def main(argv):
    ap = argparse.ArgumentParser(prog="fleet_acp_codex.py")
    sub = ap.add_subparsers(dest="cmd", required=True)
    c = sub.add_parser("config")
    c.add_argument("--role", required=True)
    c.add_argument("--name", required=True)
    c.add_argument("--state", required=True)
    c.add_argument("--mesh", required=True)
    c.add_argument("--rules")
    c.add_argument("--codex-home", default=os.environ.get("CODEX_HOME") or os.path.join(os.path.expanduser("~"), ".codex"))
    c.add_argument("--roles", default=os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "roles"))
    a = ap.parse_args(argv)
    d, src, note = build(a.role, a.name, a.state, os.path.abspath(a.mesh), a.codex_home, a.roles, a.rules)
    if note:
        print("warn: %s" % note, file=sys.stderr)
    print(json.dumps(d))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))

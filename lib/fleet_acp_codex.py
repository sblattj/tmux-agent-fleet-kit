#!/usr/bin/env python3
"""fleet_acp_codex: the codex lane's CODEX_CONFIG under --transport acp (issue #295).

    fleet_acp_codex.py config --role R --name N --state DIR --mesh PATH [--rules FILE] [--cwd DIR] [--codex-home DIR] [--roles DIR]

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

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import fleet_codex_goal as codex_goal  # noqa: E402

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


def fill_root(d, root):
    """The kit's own profile names the role guard hook at @FLEET_ROOT@ (issue #672): put the kit path in, as
    install/codex.sh does for the installed copy. A command left with the marker fails, and the hook blocks."""
    for groups in ((d.get("hooks") or {}).values()):
        for group in groups if isinstance(groups, list) else []:
            for h in (group.get("hooks") or []) if isinstance(group, dict) else []:
                if isinstance(h, dict) and isinstance(h.get("command"), str):
                    h["command"] = h["command"].replace("@FLEET_ROOT@", root)
    return d


def profile(role, codex_home, roles_dir, rules):
    """(dict, source path or None, note) for the role."""
    inst = os.path.join(codex_home, "fleet-%s.config.toml" % role)
    if os.path.isfile(inst):
        return load_toml(inst), inst, None
    kit = os.path.join(roles_dir, "%s.codex.toml" % role)
    if os.path.isfile(kit):
        d = fill_root(load_toml(kit), os.path.dirname(os.path.abspath(roles_dir)))
        if rules and os.path.isfile(rules) and isinstance(d.get("developer_instructions"), str):
            with open(rules) as f:
                d["developer_instructions"] = d["developer_instructions"].rstrip("\n") + "\n\n" + f.read().rstrip("\n") + "\n"
        return d, kit, "codex profile fleet-%s not installed (%s); using the kit's %s" % (role, inst, kit)
    return {}, None, "no codex profile for role %s (%s or %s); launching without role text" % (role, inst, kit)


def apply_nonblock(d, codex_home, cwd=None):
    d.setdefault("check_for_update_on_startup", False)
    tui = dict(d.get("tui") or {})
    tui.setdefault("resume_cwd", "current")
    d["tui"] = tui
    tools = dict(d.get("tools") or {})
    rui = dict(tools.get("experimental_request_user_input") or {})
    rui["enabled"] = False
    tools["experimental_request_user_input"] = rui
    d["tools"] = tools
    apps = dict(d.get("apps") or {})
    app_def = dict(apps.get("_default") or {})
    app_def.setdefault("default_tools_approval_mode", "auto")
    apps["_default"] = app_def
    d["apps"] = apps
    feats = dict(d.get("features") or {})
    for feat in codex_goal.NONBLOCK_FEATURES:
        feats[feat] = False
    d["features"] = feats
    notice = dict(d.get("notice") or {})
    for key in (*codex_goal.NONBLOCK_NOTICES, "hide_gpt-5.1-codex-max_migration_prompt"):
        notice.setdefault(key, True)
    ext = dict(notice.get("external_config_migration_prompts") or {})
    ext["home"] = True
    ext_projects = dict(ext.get("projects") or {})
    projects = dict(d.get("projects") or {})
    for proj in codex_goal.trusted_project_paths(cwd):
        pentry = dict(projects.get(proj) or {})
        pentry["trust_level"] = "trusted"
        projects[proj] = pentry
        ext_projects[proj] = True
    if ext_projects:
        ext["projects"] = ext_projects
    if projects:
        d["projects"] = projects
    notice["external_config_migration_prompts"] = ext
    mig = dict(codex_goal.model_migrations(codex_home))
    mig.update(dict(notice.get("model_migrations") or {}))
    notice["model_migrations"] = mig
    d["notice"] = notice


def build(role, name, state, mesh, codex_home, roles_dir, rules=None, cwd=None):
    d, src, note = profile(role, codex_home, roles_dir, rules)
    bad = [k for k in FIGHTS_MODE if k in d]
    if bad:
        fail("codex role profile %s sets %s: under --transport acp the lane's danger is the agent-full-access mode, and "
             "these keys alone downgrade it (Guardian review); remove them from the profile" % (src, ", ".join(bad)))
    apply_nonblock(d, codex_home, cwd=cwd)
    servers = dict(d.get("mcp_servers") or {})
    fleet = dict(servers.get("fleet") or {})
    env = dict(fleet.get("env") or {})
    env.update({"FLEET_STATE": state, "FLEET_NAME": name, "FLEET_ROLE": role})
    if role == "decide":
        env["FLEET_DECIDE"] = name
    fleet.update({"command": sys.executable or "python3", "args": [mesh, "serve"], "env": env})
    servers["fleet"] = fleet
    d["mcp_servers"] = servers
    if os.environ.get("FLEET_KEYS_GIVEN"):  # issue #1209: the snapshot file would hold the given keys' values
        d["features"] = dict(d.get("features") or {}, shell_snapshot=False)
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
    c.add_argument("--cwd")
    c.add_argument("--codex-home", default=os.environ.get("CODEX_HOME") or os.path.join(os.path.expanduser("~"), ".codex"))
    c.add_argument("--roles", default=os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "roles"))
    a = ap.parse_args(argv)
    d, src, note = build(a.role, a.name, a.state, os.path.abspath(a.mesh), a.codex_home, a.roles, a.rules, a.cwd)
    if note:
        print("warn: %s" % note, file=sys.stderr)
    print(json.dumps(d))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))

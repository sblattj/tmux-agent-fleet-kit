"""fleet_start_cost (issue #527): what a standing desk pays in context before its first message, split by source.

  python3 lib/fleet_start_cost.py [static] [ROLE...] [--kit DIR] [--json]
  python3 lib/fleet_start_cost.py live [ROLE...] [--kit DIR] [--model M] [--runs N] [--json]

static (the default) reads the files and estimates tokens as chars / 2.6 (an estimate, never a count; live runs on
Opus put this kit's role and rules text at 2.5 to 2.8 chars per token):
  role     roles/<role>.md, the role text appended to the system prompt
  rules    rules/AGENTS.fleet.md, appended after it under rules scope lanes (else read through the home import)
  mcp      the fleet mesh tools/list JSON for that role (FLEET_ROLE set), what a CLI that loads every MCP schema at
           start pays (Codex, OpenCode, Kiro); Claude Code defers MCP schemas behind tool search, see live
  skills   the plugin's skills listing (fleet:<name>: <description>), one line per skills/*/SKILL.md

live runs `claude -p` once per arm in a scratch dir with no user MCP servers (--strict-mcp-config) and a stub fleet
plugin in place of an installed one, so each arm adds one source and the difference between arms is that source's
exact cost on Claude (input + cache_creation + cache_read of the first reply):
  bare -> +role -> +rules -> +mesh -> +skills (the kit plugin's skills and hooks, without its MCP servers)
A -p session reads lower in absolute terms than an interactive one (a smaller system prompt), so the deltas are the
result, not the totals. Each arm's init event is checked: the MCP servers and fleet skills must be the arm's own.
The scratch FLEET_STATE is empty and no lane, desk or user MCP server is reachable from an arm.
"""
import json
import math
import os
import shutil
import subprocess
import sys
import tempfile
sys.path += {os.path.dirname(os.path.realpath(__file__))}.difference(sys.path)  # this file may be loaded on its own
import fleet_state_guard  # noqa: E402,F401  only the installed kit uses the real records

DESKS = ("route", "decide", "auth", "inbox", "outbox")
PROMPT = "Reply with the single word OK."
CHARS_PER_TOKEN = 2.6


def est(chars):
    return int(math.ceil(chars / CHARS_PER_TOKEN))


def _skills_listing(kit):
    lines = []
    sdir = os.path.join(kit, "skills")
    for name in sorted(os.listdir(sdir)) if os.path.isdir(sdir) else []:
        p = os.path.join(sdir, name, "SKILL.md")
        if not os.path.isfile(p):
            continue
        desc = ""
        with open(p, encoding="utf-8") as f:
            text = f.read()
        if text.startswith("---"):
            for line in text.split("\n---", 1)[0].splitlines():
                if line.startswith("description:"):
                    desc = line[len("description:"):].strip().strip('"')
        lines.append("- fleet:%s: %s" % (name, desc))
    return "\n".join(lines)


def _mesh_tools(kit, role):
    """The tools/list result the role's mesh serves, as compact JSON text."""
    env = {k: v for k, v in os.environ.items() if not k.startswith("FLEET_")}
    with tempfile.TemporaryDirectory(prefix="start-cost-mesh-") as st:
        env.update(FLEET_STATE=st, FLEET_CONFIG_DIR=st, FLEET_ROLE=role, FLEET_NAME=role.upper())
        msgs = [{"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}},
                {"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}}]
        p = subprocess.run([sys.executable, os.path.join(kit, "lib", "fleet_mesh.py"), "serve"], env=env,
                           input="".join(json.dumps(m) + "\n" for m in msgs), capture_output=True, text=True,
                           timeout=60)
    for line in p.stdout.splitlines():
        try:
            msg = json.loads(line)
        except ValueError:
            continue
        if msg.get("id") == 2:
            return json.dumps(msg["result"]["tools"])
    raise SystemExit("FAIL no tools/list reply from %s/lib/fleet_mesh.py (exit %s): %s"
                     % (kit, p.returncode, p.stderr.strip()[-300:]))


def static(kit, roles):
    rules = os.path.join(kit, "rules", "AGENTS.fleet.md")
    rules_chars = len(open(rules, encoding="utf-8").read())
    skills_chars = len(_skills_listing(kit))
    rows = []
    for role in roles:
        role_chars = len(open(os.path.join(kit, "roles", role + ".md"), encoding="utf-8").read())
        mcp_chars = len(_mesh_tools(kit, role))
        parts = {"role": role_chars, "rules": rules_chars, "mcp": mcp_chars, "skills": skills_chars}
        rows.append({"role": role, "chars": parts, "est": {k: est(v) for k, v in parts.items()},
                     "estTotal": sum(est(v) for v in parts.values())})
    return rows


# ---------------------------------------------------------------- live

def _plugin_copy(kit, dst, with_skills):
    """A plugin named fleet: empty (stub), or the kit's skills and hooks without its MCP servers."""
    os.makedirs(os.path.join(dst, ".claude-plugin"))
    with open(os.path.join(kit, ".claude-plugin", "plugin.json"), encoding="utf-8") as f:
        meta = json.load(f)
    meta.pop("mcpServers", None)
    if not with_skills:
        meta = {"name": meta["name"], "version": meta.get("version", "0")}
    else:
        for sub in ("skills", "hooks"):
            if os.path.isdir(os.path.join(kit, sub)):
                shutil.copytree(os.path.join(kit, sub), os.path.join(dst, sub))
    with open(os.path.join(dst, ".claude-plugin", "plugin.json"), "w", encoding="utf-8") as f:
        json.dump(meta, f)


def _arm(kit, role, arm, scratch, model, claude):
    cwd = os.path.join(scratch, "cwd")
    os.makedirs(cwd, exist_ok=True)
    state = os.path.join(scratch, "state")
    os.makedirs(state, exist_ok=True)
    plug = os.path.join(scratch, "plugin-" + ("skills" if arm == "skills" else "stub"))
    if not os.path.isdir(plug):
        _plugin_copy(kit, plug, arm == "skills")
    argv = [claude, "-p", PROMPT, "--output-format", "json", "--verbose", "--no-session-persistence", "--model", model,
            "--settings", os.path.join(kit, "roles", role + ".claude.json"), "--plugin-dir", plug,
            "--strict-mcp-config"]
    order = ["bare", "role", "rules", "mesh", "skills"]
    level = order.index(arm)
    if level >= 1:
        text = open(os.path.join(kit, "roles", role + ".md"), encoding="utf-8").read()
        if level >= 2:  # rules scope lanes: bin/fleet cats the role file, a newline, then the rules
            text += "\n" + open(os.path.join(kit, "rules", "AGENTS.fleet.md"), encoding="utf-8").read()
        pf = os.path.join(scratch, "%s.%s.prompt.md" % (role, arm))
        with open(pf, "w", encoding="utf-8") as f:
            f.write(text)
        argv += ["--append-system-prompt-file", pf]
    mcp = {"mcpServers": {}}
    if level >= 3:
        mcp["mcpServers"]["fleet"] = {"command": sys.executable,
                                      "args": [os.path.join(kit, "lib", "fleet_mesh.py"), "serve"]}
    argv += ["--mcp-config", json.dumps(mcp)]
    env = {"HOME": os.environ["HOME"], "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
           "USER": os.environ.get("USER", ""), "TERM": "xterm", "FLEET_STATE": state, "FLEET_CONFIG_DIR": state,
           "FLEET_ROLE": role}
    p = subprocess.run(argv, cwd=cwd, env=env, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=300)
    try:
        events = json.loads(p.stdout)
    except ValueError:
        raise SystemExit("FAIL %s/%s: claude -p gave no JSON (exit %s): %s" % (role, arm, p.returncode,
                                                                              p.stderr.strip()[-300:]))
    init = next((e for e in events if e.get("type") == "system" and e.get("subtype") == "init"), {})
    first = next((e for e in events if e.get("type") == "assistant"), None)
    if not first:
        raise SystemExit("FAIL %s/%s: no assistant reply" % (role, arm))
    u = first["message"]["usage"]
    servers = sorted(s["name"] for s in init.get("mcp_servers", []))
    want = ["fleet"] if level >= 3 else []
    bad = [s for s in init.get("mcp_servers", []) if s.get("status") != "connected"]
    if servers != want or bad:
        raise SystemExit("FAIL %s/%s: MCP servers %s (want %s, all connected)" % (role, arm, servers, want))
    fleet_skills = sorted(s for s in init.get("skills", []) if str(s).startswith("fleet:"))
    if (level >= 4) != bool(fleet_skills):
        raise SystemExit("FAIL %s/%s: fleet skills %s in an arm that %s them" % (
            role, arm, fleet_skills, "wants" if level >= 4 else "must not have"))
    return u["input_tokens"] + u.get("cache_creation_input_tokens", 0) + u.get("cache_read_input_tokens", 0)


def live(kit, roles, model, runs, claude):
    out = []
    with tempfile.TemporaryDirectory(prefix="start-cost-live-") as scratch:
        for role in roles:
            totals = {}
            for arm in ("bare", "role", "rules", "mesh", "skills"):
                seen = [_arm(kit, role, arm, scratch, model, claude) for _ in range(runs)]
                totals[arm] = min(seen)
                totals[arm + "Runs"] = seen
            d = {"role": totals["role"] - totals["bare"], "rules": totals["rules"] - totals["role"],
                 "mcp": totals["mesh"] - totals["rules"], "skills": totals["skills"] - totals["mesh"]}
            d["total"] = totals["skills"] - totals["bare"]
            out.append({"role": role, "tokens": d, "arms": totals, "model": model})
    return out


def _table(rows, key, cols):
    head = "%-8s" % "desk" + "".join("%9s" % c for c in cols)
    lines = [head]
    for r in rows:
        lines.append("%-8s" % r["role"] + "".join("%9s" % r[key].get(c, "") for c in cols))
    return "\n".join(lines)


def main(argv):
    mode = "static"
    if argv and argv[0] in ("static", "live"):
        mode = argv.pop(0)
    kit = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    model, runs, as_json, roles = "opus", 1, False, []
    claude = shutil.which("claude") or "claude"
    i = 0
    while i < len(argv):
        a = argv[i]
        if a in ("--kit", "--model", "--runs", "--claude") and i + 1 < len(argv):
            v = argv[i + 1]
            i += 2
            if a == "--kit":
                kit = os.path.abspath(v)
            elif a == "--model":
                model = v
            elif a == "--claude":
                claude = v
            else:
                runs = max(1, int(v))
            continue
        if a == "--json":
            as_json = True
        elif a in ("-h", "--help"):
            print(__doc__.strip())
            return 0
        elif a.startswith("-"):
            print("FAIL unknown flag %s (see --help)" % a, file=sys.stderr)
            return 2
        else:
            roles.append(a)
        i += 1
    roles = roles or list(DESKS)
    for r in roles:
        if not os.path.isfile(os.path.join(kit, "roles", r + ".md")):
            print("FAIL no role file %s/roles/%s.md" % (kit, r), file=sys.stderr)
            return 2
    if mode == "static":
        rows = static(kit, roles)
        if as_json:
            print(json.dumps(rows, indent=1))
        else:
            for r in rows:
                r["est"]["total"] = r["estTotal"]
            print("start cost per desk, estimated tokens (chars/%s), kit %s" % (CHARS_PER_TOKEN, kit))
            print(_table(rows, "est", ("role", "rules", "mcp", "skills", "total")))
            print("mcp is the full tools/list schema; Claude Code defers it behind tool search (measure with live)")
        return 0
    rows = live(kit, roles, model, runs, claude)
    if as_json:
        print(json.dumps(rows, indent=1))
    else:
        print("start cost per desk, exact tokens on claude -p (%s, min of %d run(s) per arm), kit %s" % (model, runs, kit))
        print(_table(rows, "tokens", ("role", "rules", "mcp", "skills", "total")))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))

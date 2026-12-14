"""Issue #760: OpenCode lanes on a model served on the box itself, opt-in per box in roles.toml [local_models].

  python3 fleet_local_model.py model SPEC [--cli C] [--role R]
        SPEC is `local` (the table's default) or `local:NAME`. Prints the OpenCode model id the lane runs with
        (`fleet-local/NAME`). Refused (one `FAIL ...` line on stdout, exit 3) when the box has [local_models] off or
        missing, the CLI is not opencode, the role is probe, no name and no default is set, or NAME is not in models.
  python3 fleet_local_model.py merge SPEC
        OPENCODE_CONFIG_CONTENT JSON on stdin -> the same on stdout with: a `fleet-local` provider
        (@ai-sdk/openai-compatible, baseURL = endpoint, the model with limit.context = window, or 0 when unset so
        OpenCode leaves compaction to the compact plugin), `model` and `small_model` on it, the compaction, title and
        summary agents and every agent the user's global opencode.json pins to a model moved onto it (nothing leaves
        the box), every MCP server but the kit's fleet one (and [local_models] mcp) turned off and the skills
        listing denied (permission.skill, unless [local_models] skills = true) so the opening request fits a local
        window, the goal plugin entry with its own compaction off (compactAtTokens 0) and the compact plugin entry
        at the cap. lib/fleet_opencode_compact.py merge runs after this and keeps the lower of this cap and the
        [compact] threshold. A missing goal plugin is refused (exit 3), as a missing compact plugin is.
  python3 fleet_local_model.py cap      the cap a local lane gets on this box (one integer)
  python3 fleet_local_model.py is-local SPEC     exit 0 when SPEC names a local model, else 1

Cap: [local_models] context_cap, kit default 75000 (fleet_roles.LOCAL_KIT_CAP), or "auto" = RAM in GiB x 1000
tokens, floor 16000, ceiling 128000. With window set, the cap is at most 70% of it rounded down to 1000, so the
plugin compacts before the server does (mlx-vlm's server compacts on its own at 75% of its limit). RAM: $FLEET_LOCAL_RAM_GIB (tests), else the OS page count.
The API key is never written: api_key_env becomes OpenCode's `{env:NAME}` reference, else the placeholder "local".
Env: FLEET_OC_GOAL_PLUGIN_DIR overrides the goal plugin dir (default
${XDG_DATA_HOME:-~/.local/share}/opencode-goal-pro-max-complete-plugin, where install/opencode.sh clones it).
"""
import json
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import fleet_roles  # noqa: E402
import fleet_opencode_compact  # noqa: E402

PROVIDER = "fleet-local"
GOAL_PLUGIN = "opencode-goal-pro-max-complete-plugin"
AUTO_PER_GIB = 1000
AUTO_FLOOR = 16000
AUTO_CEILING = 128000
WINDOW_SHARE = 0.70
KIT_MCP = ("fleet",)
HELPER_AGENTS = ("compaction", "title", "summary")


class Refused(Exception):
    pass


def is_local(spec):
    return spec == "local" or spec.startswith("local:")


def table():
    return (fleet_roles.load()[0] or {}).get("local_models") or {}


def ram_gib():
    v = os.environ.get("FLEET_LOCAL_RAM_GIB")
    if v:
        return float(v)
    try:
        return os.sysconf("SC_PAGE_SIZE") * os.sysconf("SC_PHYS_PAGES") / float(1 << 30)
    except (ValueError, OSError, AttributeError):
        return 0.0


def cap(t=None):
    t = table() if t is None else t
    v = t.get("context_cap", fleet_roles.LOCAL_KIT_CAP)
    if v == "auto":
        v = int(min(AUTO_CEILING, max(AUTO_FLOOR, int(ram_gib()) * AUTO_PER_GIB)))
    w = t.get("window")
    if w:
        v = min(v, int(w * WINDOW_SHARE) // 1000 * 1000)
    return int(v)


def name_of(spec, cli="opencode", role="worker", t=None):
    t = table() if t is None else t
    if cli != "opencode":
        raise Refused("FAIL local model %s: local models run on OpenCode lanes only (--cli opencode), not %s (#760)"
                      % (spec, cli))
    if role == "probe":
        raise Refused("FAIL local model %s: a probe lane keeps its own model (#760)" % spec)
    path = fleet_roles.path()
    if not t:
        raise Refused("FAIL local model %s: this box has no [local_models] table in %s; add one with enabled = true "
                      "and an endpoint (#760)" % (spec, path))
    if t.get("enabled") is not True:
        raise Refused("FAIL local model %s: [local_models] enabled is not true in %s, so this box runs no local "
                      "lanes (#760)" % (spec, path))
    if not t.get("endpoint"):
        raise Refused("FAIL local model %s: [local_models] has no endpoint in %s (#760)" % (spec, path))
    name = spec[len("local:"):] if spec.startswith("local:") else t.get("default")
    if not name:
        raise Refused("FAIL local model %s: no name given and no [local_models] default in %s (#760)" % (spec, path))
    if not fleet_roles._LOCAL_NAME.match(name):
        raise Refused("FAIL local model %s: %r is not a model name (#760)" % (spec, name))
    allowed = t.get("models")
    if allowed and name not in allowed:
        raise Refused("FAIL local model %s: %s is not in [local_models] models (%s) in %s (#760)"
                      % (spec, name, ", ".join(allowed), path))
    return name


def goal_plugin_dir():
    d = os.environ.get("FLEET_OC_GOAL_PLUGIN_DIR")
    if not d:
        base = os.environ.get("XDG_DATA_HOME") or os.path.join(os.path.expanduser("~"), ".local", "share")
        d = os.path.join(base, GOAL_PLUGIN)
    return d, os.path.isfile(os.path.join(d, "package.json"))


def user_agents():
    """Agent names the user's global opencode.json pins to a model (read only)."""
    try:
        with open(fleet_opencode_compact.user_config_path()) as f:
            agents = json.load(f).get("agent") or {}
    except (OSError, ValueError, AttributeError):
        return []
    if not isinstance(agents, dict):
        return []
    return sorted(k for k, v in agents.items() if isinstance(v, dict) and v.get("model"))


def user_mcp():
    """MCP server names the user's global opencode.json declares (read only)."""
    try:
        with open(fleet_opencode_compact.user_config_path()) as f:
            mcp = json.load(f).get("mcp") or {}
    except (OSError, ValueError, AttributeError):
        return []
    return sorted(mcp) if isinstance(mcp, dict) else []


def merge(occ, spec, t=None):
    t = table() if t is None else t
    name = name_of(spec, t=t)
    gdir, ok = goal_plugin_dir()
    if not ok:
        raise Refused("FAIL local model %s: the OpenCode goal plugin is not installed at %s; run install/opencode.sh "
                      "(or point FLEET_OC_GOAL_PLUGIN_DIR at it) (#760)" % (spec, gdir))
    cdir, cok = fleet_opencode_compact.plugin_dir()
    if not cok:
        raise Refused("FAIL local model %s: the OpenCode compact plugin is not installed at %s; run "
                      "install/opencode.sh (#760, #704)" % (spec, cdir))
    mid = "%s/%s" % (PROVIDER, name)
    key = t.get("api_key_env")
    window = int(t.get("window") or 0)
    providers = occ.get("provider") if isinstance(occ.get("provider"), dict) else {}
    providers[PROVIDER] = {
        "npm": "@ai-sdk/openai-compatible",
        "name": "Fleet local model (#760)",
        "options": {"baseURL": t["endpoint"], "apiKey": "{env:%s}" % key if key else "local"},
        "models": {name: {"name": name, "limit": {"context": window, "output": 0}}},
    }
    occ["provider"] = providers
    occ["model"] = mid
    occ["small_model"] = mid
    agents = occ.get("agent") if isinstance(occ.get("agent"), dict) else {}
    for a in sorted(set(HELPER_AGENTS) | set(user_agents())):
        cur = agents.get(a) if isinstance(agents.get(a), dict) else {}
        cur["model"] = mid
        agents[a] = cur
    occ["agent"] = agents
    # The opening request has to fit the local window: every tool schema and the skills listing ride in it. Only
    # the kit's own MCP server (plus [local_models] mcp) stays on; the skills listing is off unless skills = true.
    keep = set(KIT_MCP) | set(t.get("mcp") or [])
    mcp = occ.get("mcp") if isinstance(occ.get("mcp"), dict) else {}
    for m in sorted(set(user_mcp()) | set(mcp)):
        if m in keep:
            continue
        cur = mcp.get(m) if isinstance(mcp.get(m), dict) else {}
        cur["enabled"] = False
        mcp[m] = cur
    if mcp:
        occ["mcp"] = mcp
    if not t.get("skills"):
        perm = occ.get("permission")
        perm = perm if isinstance(perm, dict) else ({"*": perm} if isinstance(perm, str) else {})
        perm["skill"] = "deny"
        occ["permission"] = perm
    gref, cref = "file://" + gdir, "file://" + cdir
    plugins = [p for p in (occ.get("plugin") or []) if (p[0] if isinstance(p, list) and p else p) not in (gref, cref)]
    occ["plugin"] = plugins + [[gref, {"compactAtTokens": 0}], [cref, {"limit": cap(t)}]]
    return occ


def main(argv):
    cmd = argv[1] if len(argv) > 1 else ""
    args = argv[2:]
    opts = {}
    while len(args) >= 2 and args[-2].startswith("--"):
        opts[args[-2][2:]] = args[-1]
        args = args[:-2]
    spec = args[0] if args else ""
    try:
        if cmd == "is-local":
            return 0 if is_local(spec) else 1
        if cmd == "cap":
            print(cap())
            return 0
        if cmd == "model":
            print("%s/%s" % (PROVIDER, name_of(spec, cli=opts.get("cli", "opencode"), role=opts.get("role", "worker"))))
            return 0
        if cmd == "merge":
            try:
                occ = json.loads(sys.stdin.read() or "{}")
            except ValueError:
                occ = None
            if not isinstance(occ, dict):
                print("FAIL local model %s: OPENCODE_CONFIG_CONTENT is not a JSON object (#760)" % spec)
                return 2
            print(json.dumps(merge(occ, spec), separators=(",", ":")))
            return 0
    except Refused as e:
        print(str(e))
        return 3
    print(__doc__, file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv))

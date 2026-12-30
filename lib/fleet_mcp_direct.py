#!/usr/bin/env python3
"""fleet_mcp_direct: per-role MCP servers a lane gets straight from fleet launch, no gateway in between.

A shared MCP gateway (one HTTP facade in front of many backends) is one more process that can be down while
the backend itself is fine. This file lets fleet launch hand each lane the stdio servers its role needs, the
way the kit already hands every lane the fleet mesh server.

Config: ${FLEET_CONFIG_DIR:-${XDG_CONFIG_HOME:-~/.config}/fleet}/mcp.json ("//" comment lines allowed)

  {
    "servers": {
      "<name>": {"command": "/abs/or/~/path", "args": ["..."], "env": {"KEY": "value"},
                 "tools": ["tool_a", "tool_b"]}
    },
    "roles": {
      "auth":   ["<name>"],
      "worker": ["<name>", "<name>"],
      "probe":  ["<name with a tools list>"],
      "*":      []
    }
  }

  - roles[<role>] is that role's list; a role with no key gets roles["*"]; no roles key at all = nothing.
  - "~" at the start of command/args/env values and ${VAR} anywhere in them are expanded at launch. Not a key that
    [secret_env] in roles.toml holds back (issue #1209): its value would stay in the lane's launch files. Such a server
    starts through lib/fleet_mcp_env.py, which fills in a key the lane was given when the server starts.
  - A server keeps its name, so its tools keep their names (mcp__<name>__<tool> in Claude Code). A server
    attached here replaces a same-named one from the user's own CLI config for that lane (Claude Code: the
    --mcp-config entry wins; codex: the -c override wins; opencode: OPENCODE_CONFIG_CONTENT is merged last;
    agy: the servers ride in a per-lane agent, see agy-agent below; kiro: not attached, a launch warning).
  - "tools" (optional) is the server's tool allowlist: the lane talks to lib/fleet_mcp_filter.py, which starts the
    real server, hides every other tool from tools/list and refuses a tools/call for it. That is the enforcement,
    since lanes run with permission prompts off and Claude Code's --tools only cuts built-ins.
  - The probe role gets only roles["probe"] (never "*"), and every server in it must have a "tools" list; a
    gateway tool that runs other tools by name (any name ending in call_tool) is refused in a probe's list, so a
    probe can't reach a write tool through it. Only claude probes attach them (the launcher drops them, with a
    warning, for an opencode or kiro probe, whose agent allowlists hold only fleet and fleet-probe).

Usage:
  fleet_mcp_direct.py path
  fleet_mcp_direct.py resolve --role R [--add a,b] [--only a,b|none]          JSON {name: spec} for the lane
  fleet_mcp_direct.py render --cli claude|codex|codex-env|opencode|agy --role R [--add ..] [--only ..] [--base JSON]
                       [--env-file FILE]
        claude:   the --mcp-config JSON ({"mcpServers": base + attached}); the launcher writes it to a 0600 file
                  (launch/<lane>.mcp.json) and passes the path, since any local ps reads a command line (issue #1024)
        codex:    NUL-separated argv items (-c, key=value, ...) for the codex command line; a server with env starts
                  through lib/fleet_mcp_env.py, which reads the values from --env-file, so they are not in the items
        codex-env: the JSON for that --env-file, empty when no attached server has env
        opencode: the OPENCODE_CONFIG_CONTENT JSON ({"mcp": {...}}), empty when nothing is attached
        agy:      the agent frontmatter `mcpServers:` list, empty when nothing is attached
  fleet_mcp_direct.py agy-agent --name NAME --src FILE [--src FILE ..] [--mesh PATH] --role R [--add ..] [--only ..]
        issue #666: the per-lane agy agent on stdout: the --src files joined (the role agent, frontmatter first),
        renamed NAME, with the role's servers (and the fleet mesh first when --mesh is given) as `mcpServers:`.
        The launcher writes it to $FLEET_STATE/launch/<lane>.agy-agent/.agents/agents/NAME.md and starts agy with
        --add-dir <that dir> --agent NAME (agy loads agents from an added dir's .agents/agents/, tmux and ACP)
  fleet_mcp_direct.py names --role R [--add ..] [--only ..]                   comma list of attached names
  fleet_mcp_direct.py keys-held --role R [--add ..] [--only ..]               "SERVER KEY" lines: keys a server uses that the
                                                                              lane is not given (issue #1209)
  fleet_mcp_direct.py ls [--json]                                             every role's resolved list
  fleet_mcp_direct.py check [NAME ...] [--role R] [--call NAME:TOOL:JSON] [--timeout S] [--json]
        start each server over stdio, initialize, tools/list (and the one --call); one line per server:
        "OK <name> tools=<n>" or "FAIL <name> <reason>"; exit 1 on any FAIL
Errors print "FAIL <reason>" to stderr and exit 2.
"""
import json
import os
import re
import select
import subprocess
import sys
import time
sys.path += {os.path.dirname(os.path.realpath(__file__))}.difference(sys.path)  # this file may be loaded on its own
import fleet_state_guard  # noqa: E402,F401  only the installed kit uses the real records

# issue #666: agy lanes get their direct servers (and the mesh, when the agy home lacks it) through a per-lane agent
# at $FLEET_STATE/launch/<lane>.agy-agent/.agents/agents/fleet-<role>-direct.md. Other modules read this flag (with
# getattr(..., False)) to tell whether this kit attaches direct MCP on agy at all.
AGY_DIRECT = True
AGY_AGENT_DIR = ".agents/agents"

ROLES = ("route", "decide", "watch", "learn", "auth", "browse", "listen", "outbox", "inbox", "worker", "probe")
NAME_RE = re.compile(r"^[A-Za-z0-9_.-]+$")
ENV_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")


class ConfigError(Exception):
    pass


def config_dir():
    d = os.environ.get("FLEET_CONFIG_DIR")
    if d:
        return d
    return os.path.join(os.environ.get("XDG_CONFIG_HOME") or os.path.expanduser("~/.config"), "fleet")


def config_path():
    return os.path.join(config_dir(), "mcp.json")


def load(path=None):
    path = path or config_path()
    if not os.path.exists(path):
        return {"servers": {}, "roles": {}}
    with open(path) as f:
        text = "".join(l for l in f if not l.lstrip().startswith("//"))
    try:
        cfg = json.loads(text) if text.strip() else {}
    except ValueError as e:
        raise ConfigError("%s: not JSON (%s)" % (path, e))
    if not isinstance(cfg, dict):
        raise ConfigError("%s: top level must be an object" % path)
    servers = cfg.get("servers", {})
    roles = cfg.get("roles", {})
    if not isinstance(servers, dict) or not isinstance(roles, dict):
        raise ConfigError("%s: servers and roles must be objects" % path)
    for n, s in servers.items():
        if not NAME_RE.match(n):
            raise ConfigError("%s: server name %r must match [A-Za-z0-9_.-]+" % (path, n))
        if n == "fleet" or n == "fleet-probe":
            raise ConfigError("%s: server name %r is the kit's own; pick another" % (path, n))
        if not isinstance(s, dict) or not isinstance(s.get("command"), str) or not s["command"]:
            raise ConfigError("%s: server %s needs a command string" % (path, n))
        if not isinstance(s.get("args", []), list) or not all(isinstance(a, str) for a in s.get("args", [])):
            raise ConfigError("%s: server %s args must be a list of strings" % (path, n))
        tools = s.get("tools")
        if tools is not None and (not isinstance(tools, list) or not tools
                                  or not all(isinstance(t, str) and NAME_RE.match(t) for t in tools)):
            raise ConfigError("%s: server %s tools must be a non-empty list of tool names" % (path, n))
        env = s.get("env", {})
        if not isinstance(env, dict) or not all(ENV_RE.match(k) and isinstance(v, str) for k, v in env.items()):
            raise ConfigError("%s: server %s env must map env names to strings" % (path, n))
    for r, lst in roles.items():
        if r != "*" and r not in ROLES:
            raise ConfigError("%s: unknown role %r in roles (%s or *)" % (path, r, "|".join(ROLES)))
        if not isinstance(lst, list) or not all(isinstance(x, str) for x in lst):
            raise ConfigError("%s: roles.%s must be a list of server names" % (path, r))
        for x in lst:
            if x not in servers:
                raise ConfigError("%s: roles.%s names server %s, which servers does not define" % (path, r, x))
    return {"servers": servers, "roles": roles}


_REF = re.compile(r"\$(?:\{([A-Za-z_][A-Za-z0-9_]*)\}|([A-Za-z_][A-Za-z0-9_]*))")


def launch_keys():
    """(given, held back): the key names of the lane being launched (bin/fleet sets both; issue #1209)."""
    return tuple((os.environ.get(k) or "").split() for k in ("FLEET_PLAN_GIVEN", "FLEET_PLAN_HELD"))


def _refs(spec):
    """The variable names SPEC (as written in mcp.json) uses."""
    text = [spec["command"], *spec.get("args", []), *spec.get("env", {}).values()]
    return list(dict.fromkeys(a or b for t in text for a, b in _REF.findall(t)))


def wrap_keys(written, spec):
    """SPEC, started through fleet_mcp_env.py when WRITTEN uses a secret key: @@NAME@@ stands for it until then. An env text
    with a key in it waits under another name in env, which is never on a command line; only the names go there."""
    given, held = launch_keys()
    used = [n for n in _refs(written) if n in given or n in held]
    if not used:
        return spec
    late = [k for k, v in (spec.get("env") or {}).items() if any("@@%s@@" % n in v for n in used)]
    env = {FILL + k if k in late else k: v for k, v in (spec.get("env") or {}).items()}
    args = [ENVWRAP, "--keys", ",".join(used), "--given", ",".join(n for n in used if n in given), "--fill", ",".join(late)]
    out = {"command": "python3", "args": args + ["--", spec["command"]] + spec["args"]}
    if env:
        out["env"] = env
    return out


def _given(args):
    """The keys a server that wrap_keys wrapped is given; [] for any other, whatever its own arguments are."""
    return _split(args[4]) if args[:2] == [ENVWRAP, "--keys"] and args[3:4] == ["--given"] else []


def _expand(v):
    given, held = launch_keys()
    v = _REF.sub(lambda m: "@@%s@@" % (m[1] or m[2]) if (m[1] or m[2]) in given + held else m[0], v)
    v = os.path.expandvars(v)
    if v == "~" or v.startswith("~/"):
        v = os.path.expanduser(v)
    return v


def expand_spec(spec):
    out = {"command": _expand(spec["command"]), "args": [_expand(a) for a in spec.get("args", [])]}
    env = {k: _expand(v) for k, v in spec.get("env", {}).items()}
    if env:
        out["env"] = env
    return out


FILTER = os.path.join(os.path.dirname(os.path.abspath(__file__)), "fleet_mcp_filter.py")
ENVWRAP = os.path.join(os.path.dirname(os.path.abspath(__file__)), "fleet_mcp_env.py")
FILL = "FLEET_MCP_FILL_"  # the same in fleet_mcp_env.py


def wrap_filter(name, spec, tools):
    """The lane starts the allowlist proxy, which starts the real server (same env)."""
    out = {"command": "python3",
           "args": [FILTER, "--allow", ",".join(tools), "--name", name, "--", spec["command"]] + spec["args"]}
    if spec.get("env"):
        out["env"] = spec["env"]
    return out


def _split(s):
    return [x for x in (s or "").split(",") if x]


def resolve(cfg, role, add="", only=None):
    """Ordered {name: expanded spec} for one lane. only='none' attaches nothing; only=list replaces the role list."""
    if only is not None:
        names = [] if only == "none" else _split(only)
    elif role == "probe":
        names = list(cfg["roles"].get("probe", []))  # never "*": a probe gets only what is named for it
    else:
        roles = cfg["roles"]
        names = list(roles.get(role, roles.get("*", [])))
    for n in _split(add):
        if n not in names:
            names.append(n)
    if role == "probe":  # whatever flag, answer or saved launch names it
        off = [n for n in names if n in cfg["servers"] and n not in cfg["roles"].get("probe", [])]
        if off:
            raise ConfigError("server %s is not one of the read-only servers a probe can have: %s lists those under roles.probe"
                              % (", ".join(off), config_path()))
    out = {}
    for n in names:
        if n not in cfg["servers"]:
            raise ConfigError("server %s is not defined in %s" % (n, config_path()))
        key = [k for k in _refs({"command": cfg["servers"][n]["command"]}) if k in sum(launch_keys(), [])]
        if key:
            raise ConfigError("server %s: command can't use %s, one of your secret keys; if it is not secret, put it under keep in "
                              "[secret_env]" % (n, key[0]))
        spec = expand_spec(cfg["servers"][n])
        cmd = spec["command"]
        if os.sep in cmd:
            if not (os.path.isfile(cmd) and os.access(cmd, os.X_OK)):
                raise ConfigError("server %s: command is not an executable file: %s" % (n, cmd))
        elif not _which(cmd):
            raise ConfigError("server %s: command not on PATH: %s" % (n, cmd))
        tools = cfg["servers"][n].get("tools")
        if role == "probe":
            if not tools:
                raise ConfigError("server %s has no tools allowlist, so role probe can't have it (add \"tools\": [...])" % n)
            gw = [t for t in tools if t.endswith("call_tool")]
            if gw:
                raise ConfigError("server %s: role probe can't allow gateway tool %s (it runs any tool by name)"
                                  % (n, ", ".join(gw)))
        out[n] = wrap_keys(cfg["servers"][n], wrap_filter(n, spec, tools) if tools else spec)
    return out


def probe_listed(cfg, names):
    """The names that are listed for probes now; says which ones are not."""
    if names == "none":
        return "none"
    listed = cfg["roles"].get("probe", [])
    gone = [n for n in _split(names) if n not in listed]
    if gone:
        sys.stderr.write("warn: %s: not listed for probes in mcp.json, so this probe starts without\n" % ", ".join(gone))
    return ",".join(n for n in _split(names) if n in listed)


def _which(cmd):
    for d in os.environ.get("PATH", "").split(os.pathsep):
        p = os.path.join(d, cmd)
        if os.path.isfile(p) and os.access(p, os.X_OK):
            return p
    return None


def _toml_str(s):
    return json.dumps(s)  # a JSON string is a valid TOML basic string (escapes \" \\ \n \uXXXX)


def render(cli, servers, base=None, env_file=None):
    if cli == "claude":
        m = dict((base or {}).get("mcpServers", {}))
        for n, s in servers.items():
            m[n] = dict(s)
        return json.dumps({"mcpServers": m}, separators=(",", ":"))
    if cli == "codex":
        items = []
        for n, s in servers.items():
            cmd, args = s["command"], s["args"]
            if s.get("env"):  # issue #1024: argv is public, so the values stay in env_file and the wrapper reads them
                if not env_file:
                    raise ConfigError("render --cli codex: server %s has env, so --env-file is needed" % n)
                cmd, args = "python3", [ENVWRAP, "--file", env_file, "--server", n, "--", cmd] + args
            items += ["-c", "mcp_servers.%s.command=%s" % (n, _toml_str(cmd))]
            items += ["-c", "mcp_servers.%s.args=[%s]" % (n, ",".join(_toml_str(a) for a in args))]
            if _given(s["args"]):  # codex starts a server without its own variables
                items += ["-c", "mcp_servers.%s.env_vars=[%s]" % (n, ",".join(map(_toml_str, _given(s["args"]))))]
            if s.get("env"):  # as before, a same-named server's env in config.toml does not mix in
                items += ["-c", "mcp_servers.%s.env={}" % n]
        return "\0".join(items)
    if cli == "codex-env":
        envs = {n: {"env": s["env"]} for n, s in servers.items() if s.get("env")}
        return json.dumps({"mcpServers": envs}, separators=(",", ":")) if envs else ""
    if cli == "opencode":
        if not servers:
            return ""
        mcp = {}
        for n, s in servers.items():
            e = {"type": "local", "command": [s["command"]] + s["args"], "enabled": True}
            if s.get("env"):
                e["environment"] = s["env"]
            mcp[n] = e
        return json.dumps({"mcp": mcp}, separators=(",", ":"))
    if cli == "agy":
        return agy_block(servers, None)
    raise ConfigError("render: no direct MCP form for --cli %s (claude|codex|codex-env|opencode|agy)" % cli)


def agy_block(servers, mesh=None):
    """issue #666: the agy agent frontmatter `mcpServers:` key. agy (1.5.30, observed) takes a LIST of
    {name, command, args, env}; a map keyed by name makes it drop the whole agent as unknown. Each item is one JSON
    flow mapping, which is valid YAML, so no value needs YAML quoting. mesh (lib/fleet_mesh.py) adds the fleet
    server first, for a lane whose agy home has no fleet server in config/mcp_config.json."""
    items = []
    if mesh:
        items.append({"name": "fleet", "command": "python3", "args": [mesh, "serve"]})
    for n, s in servers.items():
        d = {"name": n, "command": s["command"], "args": list(s.get("args") or [])}
        if s.get("env"):
            d["env"] = dict(s["env"])
        items.append(d)
    if not items:
        return ""
    return "mcpServers:\n" + "".join("  - %s\n" % json.dumps(d) for d in items)


def agy_agent(text, name, block):
    """An agy markdown agent (--- frontmatter --- body) renamed to name, with block as its mcpServers key. A
    name or mcpServers key already in the frontmatter is replaced (mcpServers with its indented lines)."""
    lines = text.splitlines(True)
    if not lines or lines[0].strip() != "---":
        raise ConfigError("agy agent source does not start with a --- frontmatter line")
    try:
        end = next(i for i in range(1, len(lines)) if lines[i].strip() == "---")
    except StopIteration:
        raise ConfigError("agy agent source has no closing --- frontmatter line")
    fm, skip = [], False
    for l in lines[1:end]:
        if skip and (l[:1] in (" ", "\t", "-") or not l.strip()):
            continue
        skip = False
        if l.startswith("mcpServers:"):
            skip = True
            continue
        if l.startswith("name:"):
            continue
        fm.append(l if l.endswith("\n") else l + "\n")
    return "---\nname: %s\n%s%s---\n%s" % (name, "".join(fm), block, "".join(lines[end + 1:]))


# ---------------------------------------------------------------- check: stdio initialize + tools/list
def _rpc(proc, buf, msg, want_id, deadline):
    proc.stdin.write((json.dumps(msg) + "\n").encode())
    proc.stdin.flush()
    if want_id is None:
        return None, buf
    fd = proc.stdout.fileno()
    while True:
        while b"\n" in buf:
            line, buf = buf.split(b"\n", 1)
            try:
                o = json.loads(line)
            except ValueError:
                continue
            if isinstance(o, dict) and o.get("id") == want_id:
                return o, buf
        left = deadline - time.time()
        if left <= 0:
            raise TimeoutError("no answer to %s" % msg.get("method"))
        r, _, _ = select.select([fd], [], [], left)
        if not r:
            continue
        chunk = os.read(fd, 65536)
        if not chunk:
            raise EOFError("server exited during %s" % msg.get("method"))
        buf += chunk


def probe(name, spec, call=None, timeout=60.0):
    """-> dict(name, ok, tools, reason?, call?)"""
    env = dict(os.environ)
    env.update(spec.get("env", {}))
    res = {"name": name, "ok": False, "tools": 0}
    try:
        proc = subprocess.Popen([spec["command"]] + spec["args"], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                stderr=subprocess.DEVNULL, env=env)
    except OSError as e:
        res["reason"] = "spawn: %s" % e
        return res
    deadline = time.time() + timeout
    buf = b""
    try:
        r, buf = _rpc(proc, buf, {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {
            "protocolVersion": "2025-06-18", "capabilities": {},
            "clientInfo": {"name": "fleet-mcp-check", "version": "1"}}}, 1, deadline)
        if "result" not in r:
            res["reason"] = "initialize: %s" % json.dumps(r.get("error"))[:200]
            return res
        res["server"] = (r["result"].get("serverInfo") or {}).get("name", "")
        _rpc(proc, buf, {"jsonrpc": "2.0", "method": "notifications/initialized"}, None, deadline)
        r, buf = _rpc(proc, buf, {"jsonrpc": "2.0", "id": 2, "method": "tools/list"}, 2, deadline)
        if "result" not in r:
            res["reason"] = "tools/list: %s" % json.dumps(r.get("error"))[:200]
            return res
        names = [t.get("name") for t in r["result"].get("tools", [])]
        res["tools"] = len(names)
        res["names"] = names
        res["ok"] = True
        if call:
            tool, args = call
            if tool not in names:
                res["ok"] = False
                res["reason"] = "tool %s not listed" % tool
                return res
            r, buf = _rpc(proc, buf, {"jsonrpc": "2.0", "id": 3, "method": "tools/call",
                                      "params": {"name": tool, "arguments": args}}, 3, deadline)
            if "result" not in r or r["result"].get("isError"):
                res["ok"] = False
                res["reason"] = "tools/call %s: %s" % (tool, json.dumps(r.get("error") or r.get("result"))[:300])
            else:
                text = "".join(c.get("text", "") for c in r["result"].get("content", []) if isinstance(c, dict))
                res["call"] = {"tool": tool, "bytes": len(text)}
        return res
    except (TimeoutError, EOFError, OSError, ValueError) as e:
        res["reason"] = str(e)
        return res
    finally:
        try:
            proc.kill()
            proc.wait(timeout=5)
        except Exception:
            pass


# ---------------------------------------------------------------- cli
def _opt(argv, flag, default=None):
    if flag in argv:
        i = argv.index(flag)
        if i + 1 >= len(argv):
            raise ConfigError("%s needs a value" % flag)
        v = argv[i + 1]
        del argv[i:i + 2]
        return v
    return default


def main(argv):
    if not argv or argv[0] in ("-h", "--help"):
        print(__doc__.strip())
        return 0
    verb, argv = argv[0], list(argv[1:])
    try:
        if verb == "path":
            print(config_path())
            return 0
        cfg = load()
        if verb == "probe-listed":  # the launcher's: of NAMES (a comma list), those a probe can have now
            print(probe_listed(cfg, argv[0] if argv else ""))
            return 0
        if verb == "keys-held":
            role, add, only = _opt(argv, "--role", "worker"), _opt(argv, "--add", ""), _opt(argv, "--only", None)
            for n in resolve(cfg, role, add, only):
                for k in _refs(cfg["servers"][n]):
                    if k in launch_keys()[1]:
                        print(n, k)
            return 0
        if verb == "agy-agent":  # issue #666: the per-lane agy agent (role agent + mcpServers) on stdout
            role = _opt(argv, "--role", "worker")
            add = _opt(argv, "--add", "")
            only = _opt(argv, "--only", None)
            name = _opt(argv, "--name", None)
            mesh = _opt(argv, "--mesh", None)
            srcs = []
            while "--src" in argv:
                srcs.append(_opt(argv, "--src"))
            if not name or not NAME_RE.match(name) or not srcs:
                raise ConfigError("agy-agent needs --name NAME and at least one --src FILE")
            text = []
            for p in srcs:
                with open(p) as f:
                    text.append(f.read())
            sys.stdout.write(agy_agent("\n".join(text), name, agy_block(resolve(cfg, role, add, only), mesh)))
            return 0
        if verb in ("resolve", "render", "names"):
            role = _opt(argv, "--role", "worker")
            add = _opt(argv, "--add", "")
            only = _opt(argv, "--only", None)
            cli = _opt(argv, "--cli", None)
            base = _opt(argv, "--base", None)
            env_file = _opt(argv, "--env-file", None)
            if verb == "resolve" and "FLEET_PLAN_HELD" not in os.environ:  # typed by a person: a key shows as @@NAME@@
                import fleet_secret_env
                try:
                    os.environ["FLEET_PLAN_HELD"] = " ".join(fleet_secret_env.every_secret(strict=True))
                except fleet_secret_env.SecretEnvError as e:
                    raise ConfigError("can't tell which values are secret: %s" % e)
            servers = resolve(cfg, role, add, only)
            if verb == "resolve":
                print(json.dumps(servers, indent=2))
            elif verb == "names":
                print(",".join(servers))
            else:
                if not cli:
                    raise ConfigError("render needs --cli")
                sys.stdout.write(render(cli, servers, json.loads(base) if base else None, env_file))
            return 0
        if verb == "ls":
            as_json = "--json" in argv
            rows = {}
            for r in ROLES:
                try:
                    rows[r] = list(resolve(cfg, r))
                except ConfigError as e:
                    rows[r] = "FAIL %s" % e
            if as_json:
                print(json.dumps({"config": config_path(), "servers": sorted(cfg["servers"]), "roles": rows}, indent=2))
            else:
                print("config %s%s" % (config_path(), "" if os.path.exists(config_path()) else " (missing: no direct MCP servers)"))
                for r in ROLES:
                    v = rows[r]
                    print("%-7s %s" % (r, v if isinstance(v, str) else (", ".join(v) or "-")))
            return 0
        if verb == "check":
            as_json = "--json" in argv
            if as_json:
                argv.remove("--json")
            role = _opt(argv, "--role", None)
            timeout = float(_opt(argv, "--timeout", "60"))
            calls = {}
            while "--call" in argv:
                c = _opt(argv, "--call")
                parts = c.split(":", 2)
                if len(parts) < 2:
                    raise ConfigError("--call wants NAME:TOOL[:JSON]: %s" % c)
                try:
                    calls[parts[0]] = (parts[1], json.loads(parts[2]) if len(parts) == 3 and parts[2] else {})
                except ValueError as e:
                    raise ConfigError("--call %s: arguments are not JSON (%s)" % (c, e))
            if role:
                servers = resolve(cfg, role)
            else:
                servers = resolve(cfg, "worker", only=",".join(argv or list(cfg["servers"])) or "none")
            fails = 0
            out = []
            for n, s in servers.items():
                r = probe(n, s, calls.get(n), timeout)
                out.append(r)
                if not r["ok"]:
                    fails += 1
                if not as_json:
                    if r["ok"]:
                        extra = " call=%s bytes=%d" % (r["call"]["tool"], r["call"]["bytes"]) if r.get("call") else ""
                        print("OK %s tools=%d%s" % (n, r["tools"], extra))
                    else:
                        print("FAIL %s %s" % (n, r.get("reason", "")))
            if as_json:
                print(json.dumps(out, indent=2))
            if not servers and not as_json:
                print("no direct MCP servers to check (%s)" % config_path())
            return 1 if fails else 0
        raise ConfigError("unknown verb %s (path|resolve|render|names|ls|check)" % verb)
    except ConfigError as e:
        sys.stderr.write("FAIL %s\n" % e)
        return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))

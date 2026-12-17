"""Issue #760: OpenCode lanes on a model served on the box itself, opt-in per box in roles.toml [local_models].

  python3 fleet_local_model.py model SPEC [--cli C] [--role R] [--gen v1|v2] [--dry 1]
        SPEC is `local` (the table's default) or `local:NAME`. Prints the OpenCode model id the lane runs with: on v1
        `fleet-local/NAME`, else this box's own provider name (provider_name()) and NAME. --dry 1 saves no new name.
        Refused (one `FAIL ...` line on stdout, exit 3) when the box has [local_models] off or missing, the CLI is not opencode, the role is probe, no name and no default is set, or NAME is not in models.
  python3 fleet_local_model.py merge SPEC [--gen v1|v2] [--provider P] [--dir D] [--text-bytes N] [--env KEY=VALUE]...
        OPENCODE_CONFIG_CONTENT JSON on stdin -> the same on stdout with: a provider P (from `model`)
        (@ai-sdk/openai-compatible, baseURL = endpoint, the model with limit.context = window, or 0 when unset so
        OpenCode leaves compaction to the compact plugin), `model` and `small_model` on it, the compaction, title and
        summary agents and every agent the user's config declares moved onto it, every other provider off
        (enabled_providers) and sharing off, so no agent leaves that model (#894), every MCP server but the kit's fleet
        one (and [local_models] mcp) turned off with a whole stand-in entry (#893) and the skills listing denied
        (permission.skill, unless [local_models] skills = true) so the opening request fits a local window, the goal
        plugin entry with its own compaction off (compactAtTokens 0) and the compact plugin entry at the cap.
        With a window: the output limit, OpenCode's compaction reserve and the recent text it keeps are shares of the
        window (sizes()), whatever the user's config says (#892).
        The user's config is every file lib/fleet_opencode_sources.py lists, read for a lane in --dir with the env
        given by --env (default: this process's); --gen is the OpenCode generation, --text-bytes the size of the lane's
        first text. Refused (exit 3): a config file that can't be parsed, managed config that sets a model, a provider
        rule the lane can't override, a window the first request does not fit in, a missing plugin.
        Web search is denied (its queries go to a remote server).
        lib/fleet_opencode_compact.py merge runs after this and keeps the lower of this cap and the [compact] threshold.
  python3 fleet_local_model.py lane-env --lane NAME --gen v1|v2 --provider P --dir D --endpoint URL [--mcp A,B]
        Issue #899, run by the lane's own script once its environment is complete: `export` lines for what the lane's
        config can't do (start_env()). v2: the lane's own config dir, made here. Exit 3 when it can't be made.
  python3 fleet_local_model.py lane-args        --endpoint and --mcp for lane-env, from roles.toml, shell-quoted
  python3 fleet_local_model.py cap      the cap a local lane gets on this box (one integer)
  python3 fleet_local_model.py is-local SPEC     exit 0 when SPEC names a local model, else 1
  python3 fleet_local_model.py key-source       the [local_models] api_key_from of a non-loopback endpoint, else nothing
  python3 fleet_local_model.py key --from SRC   the per-device key on stdout (the lane wrapper captures it into
        $FLEET_LOCAL_MODEL_KEY when it starts). SRC: ferry-client (api_key in $FERRY_CLIENT_JSON, else
        ~/.config/ferry/client.json; a profile with only the shared master_key is refused) or keychain:SERVICE
        (macOS `security find-generic-password -s SERVICE -w`, else `secret-tool lookup service SERVICE`). Exit 3 and
        nothing on stdout when there is no key.

Issue #765, a model served by another machine on the LAN: an endpoint whose URL host is not loopback needs the host on
[local_models] lan (exact names, or private CIDRs an IP literal falls in; no DNS, no substring match). Any fleet may use
it. A gateway with keys takes api_key_from: the lane config then holds only {env:FLEET_LOCAL_MODEL_KEY}, and the key is
never in argv, the lane script, the dry run or a log; with no api_key_from (a keyless gateway) apiKey is the placeholder
"local". The window and cap come from the host: GET <endpoint>/ferry/info ($FLEET_LOCAL_INFO_URL in tests), with the
key as a bearer header when there is one,
3 s timeout, {"models": {NAME: {"window": N, "cap": N}}}; else the configured window. A remote lane with neither is
refused, and context_cap "auto" never sizes it from this box's RAM. The lan list is a guardrail on the client; who may
reach the gateway is the serving host's call.

Cap: [local_models] context_cap, kit default 75000 (fleet_roles.LOCAL_KIT_CAP), or "auto" = RAM in GiB x 1000
tokens, floor 16000, ceiling 128000. With window set, the cap is at most 70% of it rounded down to 1000, so the
plugin compacts before the server does (mlx-vlm's server compacts on its own at 75% of its limit). RAM: $FLEET_LOCAL_RAM_GIB (tests), else the OS page count.
The API key is never written: api_key_env becomes OpenCode's `{env:NAME}` reference, else the placeholder "local".
Env: FLEET_OC_GOAL_PLUGIN_DIR overrides the goal plugin dir (default
${XDG_DATA_HOME:-~/.local/share}/opencode-goal-pro-max-complete-plugin, where install/opencode.sh clones it).
"""
import ipaddress
import glob
import json
import os
import re
import secrets
import shlex
import subprocess
import sys
import tempfile
import urllib.parse
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import fleet_roles  # noqa: E402
import fleet_opencode_compact  # noqa: E402
import fleet_opencode_sources  # noqa: E402

PROVIDER = "fleet-local"
PACKAGE = "@ai-sdk/openai-compatible"
NAME_FILE = "local-provider.json"
GOAL_PLUGIN = "opencode-goal-pro-max-complete-plugin"
AUTO_PER_GIB = 1000
AUTO_FLOOR = 16000
AUTO_CEILING = 128000
WINDOW_SHARE = 0.70
KIT_MCP = ("fleet",)
HELPER_AGENTS = ("compaction", "title", "summary")
KEY_ENV = "FLEET_LOCAL_MODEL_KEY"
INFO_TIMEOUT = 3
# The first request of a lane with a one-line prompt and both plugins, in tokens at 4 bytes each, rounded up: 51,166
# bytes on OpenCode 1.19.0 and 22,831 on 2.2.5 (issue #892).
FIRST_REQUEST = {"v1": 13000, "v2": 6000}
BYTES_PER_TOKEN = 3.5  # the lane's own text and instruction files: prose measures 3.5, tool schemas nearer 4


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


def endpoint_host(endpoint):
    try:
        return (urllib.parse.urlsplit(endpoint).hostname or "").lower()
    except ValueError:
        return ""


def _ip(host):
    try:
        return ipaddress.ip_address(host)
    except ValueError:
        return None


def is_remote(t):
    """issue #765: True when the endpoint's URL host is not this box (loopback or localhost)."""
    host = endpoint_host(t.get("endpoint") or "")
    if host == "localhost":
        return False
    ip = _ip(host)
    return not (ip is not None and ip.is_loopback)


def on_lan(host, lan):
    """Exact host name, or an IP literal inside one of the private CIDRs. Never a substring, prefix or DNS lookup."""
    ip = _ip(host)
    for entry in lan or []:
        try:
            net = ipaddress.ip_network(entry, strict=False)
        except ValueError:
            if ip is None and host == entry.lower():
                return True
            continue
        if ip is not None and net.is_private and ip in net:
            return True
    return False


def check_remote(spec, t, path):
    host = endpoint_host(t.get("endpoint") or "")
    if not on_lan(host, t.get("lan")):
        raise Refused("FAIL local model %s: endpoint host %r is not loopback and not on [local_models] lan in %s; add "
                      "its exact name or a private CIDR it falls in (#765)" % (spec, host, path))
    if t.get("api_key_from") and t.get("api_key_env"):
        raise Refused("FAIL local model %s: set api_key_from or api_key_env in %s, not both (#765)" % (spec, path))


class NoKey(Exception):
    pass


def read_key(src):
    """The per-device key from SRC. Raises NoKey with a reason that never holds the key."""
    if src == "ferry-client":
        p = os.environ.get("FERRY_CLIENT_JSON") or os.path.join(os.path.expanduser("~"), ".config", "ferry", "client.json")
        try:
            with open(p) as f:
                d = json.load(f)
        except (OSError, ValueError) as e:
            raise NoKey("no ferry client profile at %s (%s); join the host with its client-bootstrap first"
                        % (p, type(e).__name__))
        k = d.get("api_key") if isinstance(d, dict) else None
        if not isinstance(k, str) or not k.strip():
            raise NoKey("%s has no per-device api_key (a shared master_key is never used); re-run the host's "
                        "client-bootstrap to enroll this machine for its own key" % p)
        return k.strip()
    if src.startswith("keychain:"):
        svc = src[len("keychain:"):]
        if sys.platform == "darwin":
            argv = ["security", "find-generic-password", "-s", svc, "-w"]
        else:
            argv = ["secret-tool", "lookup", "service", svc]
        try:
            r = subprocess.run(argv, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=20)
        except (OSError, subprocess.TimeoutExpired) as e:
            raise NoKey("could not run %s (%s)" % (argv[0], type(e).__name__))
        k = r.stdout.decode("utf-8", "replace").strip()
        if r.returncode != 0 or not k:
            raise NoKey("no keychain item for service %s (%s exit %d); ask AUTH to store the device key there"
                        % (svc, argv[0], r.returncode))
        return k
    raise NoKey("unknown key source %r" % src)


def host_info(t, name, key):
    """{"window": N, "cap": N} the serving host reports for NAME, or {} when it can't be read."""
    url = os.environ.get("FLEET_LOCAL_INFO_URL") or t["endpoint"].rstrip("/") + "/ferry/info"
    headers = {"Accept": "application/json"}
    if key:  # a keyless gateway (no api_key_from) gets no Authorization header
        headers["Authorization"] = "Bearer " + key
    req = urllib.request.Request(url, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=INFO_TIMEOUT) as r:
            doc = json.loads(r.read(1 << 20).decode("utf-8"))
        m = (doc.get("models") or {}).get(name) or {}
    except Exception:  # noqa: BLE001 - any failure means "no host info": the configured window is the fallback
        return {}
    out = {}
    for k in ("window", "cap"):
        v = m.get(k) if isinstance(m, dict) else None
        if type(v) is int and v >= (16000 if k == "window" else fleet_roles.COMPACT_MIN):
            out[k] = v
    return out


def remote_cap(t, window, host_cap=None):
    """A remote lane's cap: context_cap (an int; "auto" means the kit default, never this box's RAM), at most 70% of
    the host window, at most the host's own cap."""
    v = t.get("context_cap", fleet_roles.LOCAL_KIT_CAP)
    if not isinstance(v, int) or isinstance(v, bool):
        v = fleet_roles.LOCAL_KIT_CAP
    v = min(v, int(window * WINDOW_SHARE) // 1000 * 1000)
    if host_cap:
        v = min(v, host_cap)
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
    if is_remote(t):
        check_remote(spec, t, path)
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


def user_agents(src, gen=""):
    """{"agent": {name: disabled}, "mode": {...}} of every agent the user's config declares, under the key it was found
    in: v1 merges `mode` over `agent`, so an override has to sit where the user's entry does. Pinned or not: an agent
    with no model of its own loses nothing by naming the lane's."""
    out = {"agent": {}, "mode": {}}
    for _, doc in src.docs:
        for key, kind in (("agents", "agent"), ("agent", "agent"), ("mode", "mode")):
            for name, v in fleet_opencode_sources.obj(doc.get(key)).items():
                off = [v[k] is True for k in ("disable", "disabled") if k in v] if isinstance(v, dict) else []
                out[kind][name] = off[-1] if off else out[kind].get(name, False)
    for kind, name, path in src.agents:
        head = fleet_opencode_sources.front(path)
        names = [name]
        if head.get("name"):  # v1 lets the front matter name the agent; v2 always uses the path
            names = {"v1": [head["name"]], "v2": [name]}.get(gen, [name, head["name"]])
        for n in names:
            off = head.get("disable", head.get("disabled"))
            out[kind][n] = off in ("true", "True", "TRUE") if off else out[kind].get(n, False)
    return out


def state_dir(env):
    return os.path.abspath(env.get("FLEET_STATE") or os.path.join(os.path.expanduser("~"), ".local", "state", "fleet"))


def provider_name(gen, dry=False, env=None):
    """The provider a local lane runs on. v2's rules allow a provider by name and can't see its address, and any config
    file may give a provider of that name, or one of its models, an address of its own. So there the name is random:
    made once per box, kept in $FLEET_STATE so a reopened session still finds it. The file holds JSON, never the bare
    name: a config can put a whole file in place of a name ({file:...}), and this one then isn't it. v1 has no such hole
    (the lane's address beats the file's) and keeps the plain name. A dry run saves nothing."""
    if gen == "v1":
        return PROVIDER
    path = os.path.join(state_dir(os.environ if env is None else env), NAME_FILE)

    def saved():
        with open(path, errors="replace") as f:
            try:
                name = fleet_opencode_sources.obj(json.load(f)).get("provider")
            except (ValueError, RecursionError):
                name = None
        if not re.fullmatch(PROVIDER + "-[0-9a-f]{16}", str(name)):
            raise Refused("FAIL local model: %s does not hold a provider name; delete it and launch again (#899)" % path)
        return name

    try:
        if os.path.exists(path):
            return saved()
        name = "%s-%s" % (PROVIDER, secrets.token_hex(8))
        if dry:
            return name
        os.makedirs(os.path.dirname(path), exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=os.path.dirname(path), prefix=".%s." % NAME_FILE)
        with os.fdopen(fd, "w") as f:
            json.dump({"provider": name}, f)
        try:
            os.link(tmp, path)  # never replaces the name a launch at the same moment made
        except FileExistsError:
            pass
        finally:
            os.unlink(tmp)
        return saved()
    except OSError as e:
        raise Refused("FAIL local model: cannot keep its provider name in %s (%s) (#899)" % (path, e.strerror))


def config_files(src):
    """The user's own config files that v2 loads before the project's, in load order: up to two in the global dir and
    $OPENCODE_CONFIG. Returned as (files that go in the lane's global dir, the one for OPENCODE_CONFIG or None)."""
    files = [os.path.join(src.globals[0], n) for n in fleet_opencode_sources.NAMES]
    files = [p for p in files if os.path.exists(p)]
    last = src.explicit if src.explicit and os.path.exists(src.explicit) else None
    if last:
        files = [p for p in files if os.path.realpath(p) != os.path.realpath(last)]
    elif len(files) == 2 or files and looks_up(files[0]):
        last = files.pop()
    return files, last


def looks_up(path):
    """OpenCode reads {file:../x} and "./sub/../../plugin" from the dir it finds the config in, which a link changes."""
    try:
        with open(path, errors="replace") as f:
            text = f.read()
    except OSError:
        return False  # check_sources names a file that can't be read
    try:  # every key and string as OpenCode reads it, so \/ and \u002e count; else the text as it is
        strings = list(_strings(fleet_opencode_sources.loads(text)))
    except (ValueError, RecursionError):
        text = text.replace("\\/", "/")
        strings = [text] + re.findall(r'"([^"\n]*)"', text)
    # a sentence that starts with ../ counts too: refused with a plain message beats a path that silently breaks
    paths = [p for s in strings for p in re.findall(r"\{file:([^}]*)\}", s)] + strings
    return any(os.path.normpath(p.strip()).split("/")[0] == ".." for p in paths)


def _strings(v):
    if isinstance(v, str):
        yield v
    elif isinstance(v, dict):
        for k, x in v.items():
            yield k
            yield from _strings(x)
    elif isinstance(v, list):
        for x in v:
            yield from _strings(x)


def no_room(src):
    """Why the user's config files can't go in a v2 lane's dir, or None."""
    files, last = config_files(src)
    if len(files) > 1:
        return "%s is a third config file next to opencode.json and opencode.jsonc in %s, and a local lane on OpenCode 2 " \
               "has room for two; merge two of them" % (last, src.globals[0])
    if files and looks_up(files[0]):
        return "%s points at a ../ path, which a local lane on OpenCode 2 can't follow next to a second config file (%s); " \
               "write that path in full" % (files[0], last)


def rules(mcp, provider=PROVIDER):
    """Issue #899: what a v2 lane may use. v2 lets the earliest loaded rule win and loads OPENCODE_CONFIG_CONTENT last,
    so these go in the first file it loads; they then hold for a command, a subagent's own model, a file written later
    and a session moved to another directory. No integration: web search providers are integrations too."""
    out = []
    for action, allowed in (("provider.use", [provider]), ("mcp.use", sorted(mcp)), ("integration.use", [provider])):
        out += [{"action": action, "resource": r, "effect": e}
                for r, e in [("*", "deny")] + [(a, "allow") for a in allowed]]
    return out


def make_config_dir(where, src, mcp, provider):
    """The v2 lane's global config dir: opencode.json with the kit's rules, links to everything else in the user's.
    Their opencode.json can't keep its name there: it becomes opencode.jsonc, which loads next, and a second file goes in
    OPENCODE_CONFIG (returned). That keeps their order. Links only: no value of theirs is copied."""
    files, last = config_files(src)
    why = no_room(src)  # checked at launch too; a file may have changed since
    if why:
        raise Refused("FAIL local lane: %s (#899)" % why)
    os.makedirs(where, mode=0o700, exist_ok=True)
    for n in os.listdir(where):
        if os.path.islink(os.path.join(where, n)) or n == "opencode.jsonc":
            os.unlink(os.path.join(where, n))
    with open(os.path.join(where, fleet_opencode_sources.MARKER), "w") as f:
        f.write("made by fleet_local_model.py lane-env at each start of this lane\n")
    links = {}
    if os.path.isdir(src.globals[0]):
        links = {n: os.path.join(src.globals[0], n) for n in os.listdir(src.globals[0])
                 if n not in fleet_opencode_sources.NAMES + ("config.json", fleet_opencode_sources.MARKER)}
    if files:
        links["opencode.jsonc"] = files[0]
    for n, target in links.items():
        p = os.path.join(where, n)
        if not os.path.lexists(p):  # a file OpenCode wrote here itself stays
            os.symlink(os.path.abspath(target), p)
    fd, tmp = tempfile.mkstemp(dir=where, prefix=".opencode.json.")
    with os.fdopen(fd, "w") as f:
        json.dump({"policies": rules(mcp, provider)}, f, indent=2)
        os.fchmod(fd, 0o400)  # OpenCode reads it again when it changes; the next start replaces it
    os.replace(tmp, os.path.join(where, "opencode.json"))
    return os.path.abspath(last) if last else None


def organisation_sign_in(env):
    """Whether a sign-in OpenCode 1 would read brings an organisation's config. Only the types are looked at."""
    data = os.path.join(env.get("XDG_DATA_HOME") or os.path.join(env.get("HOME") or os.path.expanduser("~"), ".local", "share"),
                        "opencode", "auth.json")
    try:
        docs = [json.loads(env.get("OPENCODE_AUTH_CONTENT") or "{}")]
        if os.path.exists(data):
            with open(data) as f:
                docs.append(json.load(f))
    except (OSError, ValueError):
        return True  # can't tell
    obj = fleet_opencode_sources.obj
    return any(not isinstance(d, dict) or any(obj(v).get("type") not in ("api", "oauth") for v in d.values()) for d in docs)


def start_env(gen, lane, cwd, endpoint, mcp=(), env=None, provider=PROVIDER):
    """Issue #899: the variables a local lane needs besides OPENCODE_CONFIG_CONTENT, from the lane's own environment ENV.
    Both versions: no proxy for the model's host. v1: no stored sign-ins when one of them brings an organisation's
    config with it; otherwise they stay, since OpenCode would rewrite its file without the ones it can't see. v2: the lane's own config dir, whose rules load before any other file's."""
    env = os.environ if env is None else env
    host = endpoint_host(endpoint)
    direct = [h for k in ("NO_PROXY", "no_proxy") for h in env.get(k, "").split(",")]
    direct = ",".join(dict.fromkeys(h.strip() for h in direct + [host, "127.0.0.1", "localhost", "::1"] if h.strip()))
    out = {"NO_PROXY": direct, "no_proxy": direct}
    if gen != "v2":
        if organisation_sign_in(env):
            out["OPENCODE_AUTH_CONTENT"] = "{}"
        return out
    where = os.path.join(state_dir(env), "opencode-config", lane)
    try:
        src = fleet_opencode_sources.Sources(cwd, env, gen)
        last = make_config_dir(where, src, set(KIT_MCP) | set(mcp), provider)
    except fleet_opencode_sources.SourceError as e:
        raise Refused("FAIL local lane %s: %s (#894)" % (lane, e))
    except OSError as e:
        raise Refused("FAIL local lane %s: cannot make its config dir %s (%s) (#899)" % (lane, where, e.strerror))
    out["OPENCODE_CONFIG_DIR"] = where
    if last:
        out["OPENCODE_CONFIG"] = last
    return out


def check_sources(spec, src, gen, mid, keep):
    """Refuse what the lane's config can't put right."""
    def no(path, why):
        raise Refused("FAIL local model %s: %s %s (#894)" % (spec, path, why))

    obj = fleet_opencode_sources.obj
    for path, doc in src.docs + src.managed:
        provs = [n for k in ("provider", "providers") for n in obj(doc.get(k))]
        if PROVIDER in provs or mid.partition("/")[0] in provs:
            no(path, "declares a provider named %s, the kit's own name for the local model; rename it" % PROVIDER)
        if any("{env:" in n or "{file:" in n for n in provs):
            no(path, "names a provider through {env:...} or {file:...}, so the kit can't tell which")
        names = [n for k in ("agent", "agents", "mode", "mcp") for n in obj(doc.get(k))]
        whole = [doc.get(k) for k in ("agent", "agents", "mode", "mcp", "provider", "providers")]
        if any(map(fleet_opencode_sources.is_variable, whole + [obj(doc.get("mcp")).get("servers")])) or any("{env:" in n or "{file:" in n for n in names + list(fleet_opencode_sources.servers(doc))):
            no(path, "names an agent or MCP server through {env:...} or {file:...}, so the kit can't tell which")
    why = no_room(src) if gen == "v2" else None
    if why:
        raise Refused("FAIL local model %s: %s (#899)" % (spec, why))
    # managed config loads after the lane's own (v1), or its policies outrank it (v2)
    for path, doc in src.managed:
        why = None
        if any(doc.get(k) not in (None, mid) for k in ("model", "small_model")):
            why = "a model"
        elif any(isinstance(v, dict) and v.get("model") not in (None, mid)
                 for k in ("agent", "agents", "mode", "command", "commands") for v in obj(doc.get(k)).values()):
            why = "the model of an agent or command"
        elif any(k in doc for k in ("enabled_providers", "disabled_providers", "policies")) \
                or obj(doc.get("experimental")).get("policies"):
            why = "which providers may run"
        elif any(n not in keep and obj(v).get("enabled") is not False and obj(v).get("disabled") is not True
                 for n, v in fleet_opencode_sources.servers(doc).items()):
            why = "an MCP server that is on"
        if why:
            no(path, "is managed config that sets %s, and a lane's config can't override it" % why)
    if src.managed_markdown:
        no(src.managed_markdown[0], "is a managed agent or command with its own model; a lane's config can't override it")


def sizes(window):
    """What a lane tells OpenCode about a window of WINDOW tokens: the reply limit, the room kept free before OpenCode
    itself compacts, and how much recent text survives a compaction. All shares of the window, so OpenCode's own
    compaction point (v1: window - output, v2: window - reserved) stays above the compact plugin's cap (70%)."""
    output = min(window // 8, 32000)  # 32,000 is the most OpenCode asks for
    return {"output": output, "reserved": max(window * 15 // 100, output), "keep": min(window // 8, 8000)}


def instruction_files(src, gen):
    """The files OpenCode puts in the first request: AGENTS.md (v1: or CLAUDE.md) and what the config lists under
    `instructions`, where install/opencode.sh puts the fleet rules. A URL in that list is not counted."""
    def first(paths):
        return [p for p in paths if os.path.isfile(p)][:1]

    out = first([os.path.join(g, "AGENTS.md") for g in src.globals]
                + ([] if gen == "v2" else [os.path.join(src.home, ".claude", "CLAUDE.md")]))
    ups, d = [], src.cwd
    while True:
        ups.append(d)
        if d == src.home or os.path.exists(os.path.join(d, ".git")) or os.path.dirname(d) == d:
            break
        d = os.path.dirname(d)
    names = ("AGENTS.md",) if gen == "v2" else ("AGENTS.md", "CLAUDE.md")
    for n in names:  # v1 takes the first name found anywhere on the way up
        got = [p for p in (os.path.join(d, n) for d in ups) if os.path.isfile(p)]
        if got:
            out += got
            break
    bases = ups if src.project else src.globals
    for _, doc in src.docs + src.managed:
        listed = doc.get("instructions")
        for s in listed if isinstance(listed, list) else ():
            if not isinstance(s, str) or s.startswith(("http://", "https://")):
                continue
            s = os.path.join(src.home, s[2:]) if s.startswith("~/") else s
            for p in [s] if os.path.isabs(s) else [os.path.join(b, s) for b in bases]:
                out += [p] if os.path.isfile(p) else [f for f in glob.glob(p, recursive=True) if os.path.isfile(f)]
    return list({os.path.realpath(p): p for p in out}.values())


def check_first_request(spec, window, limit, src, gen, text_bytes):
    """Refuse a window the first request does not fit in: the lane would compact before it had read its goal."""
    files = sum(os.path.getsize(p) for p in instruction_files(src, gen))
    kit = FIRST_REQUEST.get(gen, max(FIRST_REQUEST.values()))
    need = kit + int((files + text_bytes) / BYTES_PER_TOKEN)
    if need < limit:
        return
    raise Refused(
        "FAIL local model %s: a window of %d is too small: the first request is about %d tokens (OpenCode and the kit "
        "%d, the lane's text %d, AGENTS.md and instructions files %d) and this lane compacts at %d, so it would compact before it read "
        "its goal. Serve the model with a window of %d or more and set [local_models] window (and context_cap, if "
        "lower), or shorten the text (#892)"
        % (spec, window, need, kit, int(text_bytes / BYTES_PER_TOKEN), int(files / BYTES_PER_TOKEN), limit,
           (int(need / WINDOW_SHARE) // 1000 + 2) * 1000))


def merge(occ, spec, t=None, gen="", cwd=None, env=None, text_bytes=0, provider=PROVIDER):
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
    mid = "%s/%s" % (provider, name)
    keep = set(KIT_MCP) | set(t.get("mcp") or [])
    try:
        src = fleet_opencode_sources.Sources(cwd, env, gen)
        check_sources(spec, src, gen, mid, keep)
        pins = user_agents(src, gen)
    except fleet_opencode_sources.SourceError as e:
        raise Refused("FAIL local model %s: %s, so the kit can't tell which agents and MCP servers to keep on the box; "
                      "fix or remove that file (#894)" % (spec, e))
    key = t.get("api_key_env")
    window = int(t.get("window") or 0)
    lane_cap = cap(t)
    if is_remote(t):  # issue #765: any key only in the lane's env; window and cap from the serving host
        secret = None
        if t.get("api_key_from"):
            key = KEY_ENV
            try:
                secret = read_key(t["api_key_from"])
            except NoKey as e:
                raise Refused("FAIL local model %s: %s (#765)" % (spec, e))
        info = host_info(t, name, secret)
        window = info.get("window") or window
        if not window:
            raise Refused("FAIL local model %s: the host at %s gave no window for %s (GET .../ferry/info) and "
                          "[local_models] has no window; set window to the server's context size (#765)"
                          % (spec, endpoint_host(t["endpoint"]), name))
        lane_cap = remote_cap(t, window, info.get("cap"))
    size = {"output": 0}
    if window:  # issue #892: the user's own reserve and OpenCode's 32,000 output fallback are sized for cloud windows
        size = sizes(window)
        compacts_at = min(lane_cap, fleet_opencode_compact.threshold(), window - size["reserved"])
        check_first_request(spec, window, compacts_at, src, gen, text_bytes)
        occ["compaction"] = dict(fleet_opencode_sources.obj(occ.get("compaction")), reserved=size["reserved"],
                                 preserve_recent_tokens=size["keep"])
    # issue #899: this entry loads last. The model names its id, package and address itself, since any file may give it
    # others and they beat the provider's. v2 also has variants, each with an address of its own: setting `reasoning`
    # builds them again from its own effort levels, without those of other files; only v2's own format has that field.
    # v1 has no random name, so a file can add a model to the kit's provider: the whitelist keeps only the lane's.
    model = {"name": name, "limit": {"context": window, "output": size["output"]}}
    options = {"baseURL": t["endpoint"], "apiKey": "{env:%s}" % key if key else "local"}
    own = {"name": "Fleet local model (#760)", "models": {name: model}}
    if gen == "v2":
        model.update(modelID=name, package="aisdk:" + PACKAGE, settings={"baseURL": t["endpoint"]},
                     capabilities={"reasoning": {"supported": True, "effort": ["low", "medium", "high"]}})
        own.update(package="aisdk:" + PACKAGE, settings=options)
    else:
        model.update(id=name, provider={"npm": PACKAGE, "api": t["endpoint"]})
        own.update(npm=PACKAGE, options=options, whitelist=[name])
    kind = "providers" if gen == "v2" else "provider"
    occ[kind] = dict(fleet_opencode_sources.obj(occ.get(kind)), **{provider: own})
    occ["model"] = mid
    occ["small_model"] = mid
    # issue #894: whatever still names another model (a command, a plugin, a config fetched at start) finds no provider
    occ["enabled_providers"] = [provider]
    occ["disabled_providers"] = []
    occ["share"] = "disabled"  # a shared session is uploaded
    for kind in ("agent", "mode"):
        cur = occ.get(kind) if isinstance(occ.get(kind), dict) else {}
        found = pins[kind]
        for a in sorted(set(cur) | set(found) | (set(HELPER_AGENTS) if kind == "agent" else set())):
            cur[a] = dict(fleet_opencode_sources.obj(cur.get(a)), model=mid)
            if found.get(a):  # v2 would bring an agent the user turned off back to life
                cur[a]["disable"] = True
        if cur:
            occ[kind] = cur
    # The opening request has to fit the local window: every tool schema and the skills listing ride in it. Only
    # the kit's own MCP server (plus [local_models] mcp) stays on; the skills listing is off unless skills = true.
    # Issue #893: a whole entry, since OpenCode 2 drops one with only `enabled`. It stands in for the user's, so none
    # of their command, url, env values or headers is copied; nothing ever runs `true`.
    mcp = occ.get("mcp") if isinstance(occ.get("mcp"), dict) else {}
    for m in sorted(set(mcp).union(*(fleet_opencode_sources.servers(doc) for _, doc in src.docs))):
        if m not in keep:
            mcp[m] = {"type": "local", "command": ["true"], "enabled": False}
    if mcp:
        occ["mcp"] = mcp
    perm = occ.get("permission")
    perm = perm if isinstance(perm, dict) else ({"*": perm} if isinstance(perm, str) else {})
    perm.update({"websearch": "deny", "codesearch": "deny"})  # issue #899: their queries go to a remote server
    if not t.get("skills"):
        perm["skill"] = "deny"
    occ["permission"] = perm
    gref, cref = "file://" + gdir, "file://" + cdir
    plugins = [p for p in (occ.get("plugin") or []) if (p[0] if isinstance(p, list) and p else p) not in (gref, cref)]
    occ["plugin"] = plugins + [[gref, {"compactAtTokens": 0}], [cref, {"limit": lane_cap}]]
    return occ


def main(argv):
    cmd = argv[1] if len(argv) > 1 else ""
    args = argv[2:]
    opts, lane_env = {}, None
    while len(args) >= 2 and args[-2].startswith("--"):
        if args[-2] == "--env":
            k, _, v = args[-1].partition("=")
            lane_env = dict(lane_env or {}, **{k: v})
        else:
            opts[args[-2][2:]] = args[-1]
        args = args[:-2]
    spec = args[0] if args else ""
    try:
        if cmd == "is-local":
            return 0 if is_local(spec) else 1
        if cmd == "key-source":
            t = table()
            if t.get("endpoint") and is_remote(t) and t.get("api_key_from"):
                print(t["api_key_from"])
            return 0
        if cmd == "key":
            try:
                sys.stdout.write(read_key(opts.get("from", "")) + "\n")
            except NoKey as e:
                print("FAIL local model key: %s (#765)" % e, file=sys.stderr)
                return 3
            return 0
        if cmd == "cap":
            print(cap())
            return 0
        if cmd == "lane-env":
            got = start_env(opts.get("gen", ""), opts["lane"], opts.get("dir"), opts.get("endpoint", ""),
                            [m for m in opts.get("mcp", "").split(",") if m], provider=opts.get("provider") or PROVIDER)
            for k in sorted(got):
                print("export %s=%s" % (k, shlex.quote(got[k])))
            return 0
        if cmd == "lane-args":  # for bin/fleet: lane-env's arguments that come from roles.toml, shell-quoted
            t = table()
            print(" ".join(map(shlex.quote, ["--endpoint", t.get("endpoint") or "", "--mcp", ",".join(t.get("mcp") or [])])))
            return 0
        if cmd == "model":
            name = name_of(spec, cli=opts.get("cli", "opencode"), role=opts.get("role", "worker"))
            print("%s/%s" % (provider_name(opts.get("gen", ""), dry=opts.get("dry") == "1"), name))
            return 0
        if cmd == "merge":
            try:
                occ = json.loads(sys.stdin.read() or "{}")
            except ValueError:
                occ = None
            if not isinstance(occ, dict):
                print("FAIL local model %s: OPENCODE_CONFIG_CONTENT is not a JSON object (#760)" % spec)
                return 2
            if lane_env is not None and os.environ.get("FLEET_OC_CONFIG_DIR"):
                lane_env.setdefault("FLEET_OC_CONFIG_DIR", os.environ["FLEET_OC_CONFIG_DIR"])
            print(json.dumps(merge(occ, spec, gen=opts.get("gen", ""), cwd=opts.get("dir"), env=lane_env,
                                   text_bytes=int(opts.get("text-bytes") or 0),
                                   provider=opts.get("provider") or PROVIDER), separators=(",", ":")))
            return 0
    except Refused as e:
        print(str(e))
        return 3
    print(__doc__, file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv))

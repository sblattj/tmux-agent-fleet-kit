"""Check browser tools in the selected profile without starting an MCP server or invoking a tool."""
from fnmatch import fnmatchcase
import json
import os
from pathlib import Path
import re
import sys

from fleet_mcp_catalog import find_tool

SERVER = "cdp-toolkit"
GATEWAY_TOOLS = {"cdp-toolkit_list_pages", "cdp_toolkit_list_pages"}
# Preserve strings (including URLs) while removing JSONC comments and trailing commas.
JSON_STRING = r'"(?:\\.|[^"\\])*"'
JSONC_COMMENTS = re.compile(JSON_STRING + r'|//[^\n]*|/\*[\s\S]*?\*/')
JSONC_COMMAS = re.compile(JSON_STRING + r'|,\s*(?=[}\]])')


class ConfigError(Exception):
    pass


def load_jsonc(text):
    def keep_strings(match):
        return match[0] if match[0].startswith('"') else " "

    return json.loads(JSONC_COMMAS.sub(keep_strings, JSONC_COMMENTS.sub(keep_strings, text)))


def object_value(value):
    return value if isinstance(value, dict) else {}


def read_config(path, jsonc=False):
    try:
        with path.open("rb") as handle:
            if path.suffix == ".toml":
                import tomllib

                return tomllib.load(handle)
            text = handle.read().decode("utf-8-sig")
            doc = load_jsonc(text) if jsonc else json.loads(text)
            if not isinstance(doc, dict):
                raise ValueError
            return doc
    except FileNotFoundError:
        return {}
    except ImportError:
        raise ConfigError("Python 3.11+ is required to read Codex TOML") from None
    except (OSError, ValueError):
        raise ConfigError(f"cannot read configuration at {path}") from None


def servers(config, key="mcpServers"):
    return object_value(config.get(key))


def merge_codex(current, config):
    for name, spec in servers(config, "mcp_servers").items():
        current[name] = {**object_value(current.get(name)), **object_value(spec)}
    return current


def codex(cwd, home, profile, direct, adapter):
    user = read_config(home / "config.toml")
    system = read_config(Path("/etc/codex/config.toml"))
    registration = merge_codex(merge_codex({}, system), user)
    if profile:
        registration = merge_codex(registration, read_config(home / f"{profile}.config.toml"))

    directories = (cwd, *cwd.parents)
    projects = {**object_value(system.get("projects")), **object_value(user.get("projects"))}
    for parent in directories:
        trust = object_value(projects.get(str(parent))).get("trust_level")
        if trust in ("trusted", "untrusted"):
            if trust == "trusted":
                project = next((d for d in directories if (d / ".git").exists()), cwd)
                for root in reversed([d for d in directories if d == project or project in d.parents]):
                    config = root / ".codex/config.toml"
                    if config != home / "config.toml":
                        registration = merge_codex(registration, read_config(config))
            break
    if adapter:
        registration = merge_codex(registration, json.loads(adapter))
    if direct:
        # Fleet's -c entries override the transport, keeping the native enabled/tool filters.
        registration.setdefault(SERVER, {})["command"] = "configured by fleet"
    return registration


def kiro(cwd, home, source, agent, kit_agent):
    settings = home / "settings"
    if not agent:
        agent = read_config(settings / "cli.json").get("chat.defaultAgent")
    profile = {}
    if agent and isinstance(agent, str) and "/" not in agent:
        workspace_agent = cwd / ".kiro/agents" / f"{agent}.json"
        path = workspace_agent if workspace_agent.is_file() else home / "agents" / f"{agent}.json"
        if kit_agent and path != workspace_agent:
            path = Path(kit_agent)
        if path.is_file():
            profile = read_config(path)
        elif agent not in ("kiro_default", "default"):
            raise ConfigError(f"cannot find the selected Kiro agent {agent}")
    tools = profile.get("tools", ["*"])
    excluded = profile.get("excludedTools", [])

    def allowed(name, tool):
        prefix = f"@{name}"
        if prefix in excluded or (tool and f"{prefix}/{tool}" in excluded):
            return False
        return "*" in tools or prefix in tools or any(
            rule == f"{prefix}/{tool}" or (tool is None and rule.startswith(prefix + "/"))
            for rule in tools if isinstance(rule, str)
        )

    registration = {}
    # For a new ACP lane, kiro-lane-home.sh seeds a missing lane mcp.json from the source.
    if not profile or profile.get("includeMcpJson") is True:
        settings_file = settings / "mcp.json"
        if source and not settings_file.is_file():
            settings_file = source / "settings/mcp.json"
        registration.update(servers(read_config(settings_file)))
        registration.update(servers(read_config(cwd / ".kiro/settings/mcp.json")))
    registration.update(servers(profile))
    return registration, allowed


def opencode(cwd, home, env, agent):
    config_home = cwd / (env.get("XDG_CONFIG_HOME") or home / ".config") / "opencode"
    files = [config_home / name for name in ("config.json", "opencode.json", "opencode.jsonc")]
    custom = env.get("OPENCODE_CONFIG")
    if custom:
        files.append(cwd / custom)
    dirs = list(reversed((cwd, *cwd.parents)))
    names = ("opencode.jsonc", "opencode.json")
    if env.get("OPENCODE_DISABLE_PROJECT_CONFIG") not in ("1", "true"):
        files.extend(d / name for d in dirs for name in names)
        files.extend(d / ".opencode" / name for d in dirs for name in names)
    custom_dir = env.get("OPENCODE_CONFIG_DIR")
    if custom_dir:
        files.extend(cwd / custom_dir / name for name in names)
    configs = [read_config(path, jsonc=True) for path in files]
    if env.get("OPENCODE_CONFIG_CONTENT"):
        configs.append(load_jsonc(env["OPENCODE_CONFIG_CONTENT"]))
    registration, tools, permissions = {}, {}, {}

    def apply_permissions(config):
        permission = config.get("permission")
        if isinstance(permission, str):
            permissions.clear()
            permissions["*"] = permission
        else:
            permissions.update(object_value(permission))

    for config in configs:
        registration.update(servers(config, "mcp"))
        tools.update(object_value(config.get("tools")))
        apply_permissions(config)
    default_agent = next((config["default_agent"] for config in reversed(configs) if "default_agent" in config), "build")
    for config in configs:
        selected = object_value(object_value(config.get("agent")).get(agent or default_agent))
        tools.update(object_value(selected.get("tools")))
        apply_permissions(selected)

    def allowed(name, tool):
        qualified = f"{name}_{tool or '*'}"
        enabled = next((value for pattern, value in reversed(list(tools.items()))
                        if fnmatchcase(qualified, pattern)), True)
        permission = next((value for pattern, value in reversed(list(permissions.items()))
                           if fnmatchcase(qualified, pattern)), None)
        return enabled is not False and permission != "deny"

    return registration, allowed


def agy(cwd, home, agent, direct=""):
    # issue #666: direct = fleet attaches cdp-toolkit itself, in the lane's launch agent (mcpServers list)
    extra = {SERVER: {"command": "configured by fleet"}} if direct else {}
    path = home / "config/agents" / f"{agent}.md" if agent else None
    if path:
        header = path.read_text(encoding="utf-8").split("---", 2)
        if len(header) == 3 and re.search(r"^inheritMcp:\s*false\b", header[1], re.M):
            return extra
    return {
        **servers(read_config(home / "config/mcp_config.json")),
        **servers(read_config(cwd / ".agents/mcp_config.json")),
        **extra,
    }


def usable(registration, cli):
    spec = object_value(registration)
    if spec.get("enabled") is False or spec.get("disabled") is True:
        return False
    if spec.get("enabled_tools") == [] or spec.get("enabledTools") == []:
        return False
    command = spec.get("command")
    if cli == "opencode":
        return ((spec.get("type") == "local" and isinstance(command, list) and bool(command)
                 and isinstance(command[0], str) and bool(command[0].strip()))
                or (spec.get("type") == "remote" and bool(spec.get("url"))))
    return any(isinstance(value, str) and bool(value.strip())
               for value in (command, spec.get("url"), spec.get("serverUrl")))


def has_browser(registrations, cli, allowed):
    if usable(registrations.get(SERVER), cli) and allowed(SERVER, None):
        return True
    endpoints = []
    gateway_tools = {}
    for name, registration in registrations.items():
        spec = object_value(registration)
        url = spec.get("url") or spec.get("serverUrl")
        if not isinstance(url, str) or not usable(spec, cli):
            continue
        # Do not substitute an anonymous request for a client-managed credential.
        if any(spec.get(key) for key in ("oauth", "authProviderType", "bearer_token_env_var", "env_http_headers")):
            continue
        headers = object_value(spec.get("headers") or spec.get("http_headers"))
        if any(not isinstance(value, str) or re.search(r"\{(?:env:|file:)|\$\{", value)
               for value in [url, *headers.values()]):
            continue
        enabled = spec.get("enabled_tools", spec.get("enabledTools"))
        disabled = spec.get("disabled_tools", spec.get("disabledTools", [])) or []
        available = {tool for tool in GATEWAY_TOOLS
                     if (enabled is None or tool in enabled) and tool not in disabled and allowed(name, tool)}
        if available:
            gateway_tools[name] = available
            endpoints.append((name, url, headers))

    return bool(endpoints) and find_tool(endpoints, lambda name, tool: isinstance(tool, str) and tool in gateway_tools[name])


def main():
    cli, workdir, profile, code_home, kiro_source, kit_agent, agy_home, direct = sys.argv[1:]
    cwd = Path(workdir)
    env = dict(item.split("=", 1) for item in os.fsdecode(sys.stdin.buffer.read()).split("\0") if item)
    home = cwd / (env.get("HOME") or str(Path.home()))
    try:
        def allowed(_name, _tool):
            return True

        if cli == "codex":
            registration = codex(cwd, cwd / (code_home or env.get("CODEX_HOME") or home / ".codex"), profile, direct, env.get("CODEX_CONFIG"))
            hint = "in the selected Codex home, profile, or trusted project configuration"
        elif cli == "kiro":
            kiro_home = cwd / (env.get("KIRO_HOME") or home / ".kiro")
            registration, allowed = kiro(cwd, kiro_home, Path(kiro_source) if kiro_source else None,
                                         profile, kit_agent)
            hint = "in the selected Kiro agent or an MCP file that it includes"
        elif cli == "opencode":
            registration, allowed = opencode(cwd, home, env, profile)
            hint = "in the selected OpenCode configuration"
        else:
            registration = agy(cwd, cwd / agy_home, profile, direct)
            hint = "in the selected Antigravity home or workspace MCP configuration"
        if not has_browser(registration, cli, allowed):
            raise ConfigError(f"configure an enabled {SERVER} MCP server or a gateway exposing its browser tools {hint}")
    except ConfigError as error:
        sys.exit(str(error))
    except (OSError, TypeError, ValueError):
        # Do not echo raw config or decoder contents, which can include credentials.
        sys.exit(f"cannot read the selected {SERVER} MCP configuration")


if __name__ == "__main__":
    main()

"""fleet_role_text (issue #172): the role text a non-claude CLI's role install holds, for ROLE-CURRENT.

  python3 lib/fleet_role_text.py CLI ROLE   -> line 1: where the text came from, then the text; exit 1 with why

Where each installer (install/common.sh) puts the role text, and so where this reads it:
  codex     ${CODEX_HOME:-~/.codex}/fleet-<role>.config.toml, developer_instructions (fc_install_codex_roles)
  kiro      ${KIRO_HOME:-~/.kiro}/agents/fleet-<role>.json, .prompt inline (fc_install_kiro_roles)
  agy       ${FLEET_AGY_HOME:-~/.gemini}/config/agents/fleet-<role>.md: roles/<role>.agy.md, a newline, then the
            text (fc_install_agy_roles); a frontmatter that is not the kit's current one is an error
  opencode  ${XDG_CONFIG_HOME:-~/.config}/opencode/opencode.json .agent["fleet-<role>"].prompt, inline or the file
            its {file:PATH} names (fc_install_opencode_roles)
In every case the text starts with the kit's roles/<role>.md (lanes rules scope appends the rules after it).
"""
import json
import os
import re
import sys
sys.path += {os.path.dirname(os.path.realpath(__file__))}.difference(sys.path)  # this file may be loaded on its own
import fleet_state_guard  # noqa: E402,F401  only the installed kit uses the real records

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
CLIS = ("codex", "kiro", "agy", "opencode")


class NoText(Exception):
    pass


def _read(p, what):
    if not os.path.isfile(p):
        raise NoText(f"no {what} {p}")
    with open(p, encoding="utf-8") as f:
        return f.read()


def _toml_dev_instructions(src, p):
    try:
        import tomllib
    except ImportError:  # python < 3.11: unescape the basic string by hand, as fc_codex_add_rules does
        m = re.search(r'^developer_instructions\s*=\s*("""(?:[^"\\]|\\.|"(?!""))*"""|"(?:[^"\\\n]|\\.)*")',
                      src, re.M | re.S)
        if not m:
            raise NoText(f"no developer_instructions in {p}")
        v = m.group(1)
        v = v[3:-3].removeprefix("\n") if v.startswith('"""') else v[1:-1]
        return re.sub(r'\\(.)', lambda x: {"n": "\n", "t": "\t"}.get(x.group(1), x.group(1)), v)
    try:
        v = tomllib.loads(src).get("developer_instructions")
    except tomllib.TOMLDecodeError as e:
        raise NoText(f"{p} is not valid TOML ({e})")
    if not isinstance(v, str):
        raise NoText(f"no developer_instructions in {p}")
    return v


def _json(p, what):
    try:
        return json.loads(_read(p, what))
    except ValueError:
        raise NoText(f"{p} is not valid JSON")


def role_text(cli, role, env=None, roles_dir=None):
    """-> (source, text) for the role install of cli; NoText when there is none."""
    env = os.environ if env is None else env
    home = env.get("HOME", os.path.expanduser("~"))
    rdir = roles_dir or os.path.join(ROOT, "roles")
    if cli == "codex":
        p = os.path.join(env.get("CODEX_HOME") or os.path.join(home, ".codex"), f"fleet-{role}.config.toml")
        return p, _toml_dev_instructions(_read(p, "codex role profile"), p)
    if cli == "kiro":
        p = os.path.join(env.get("KIRO_HOME") or os.path.join(home, ".kiro"), "agents", f"fleet-{role}.json")
        v = _json(p, "kiro agent").get("prompt")
        if not isinstance(v, str):
            raise NoText(f"no prompt in {p}")
        return p, v
    if cli == "agy":
        p = os.path.join(env.get("FLEET_AGY_HOME") or os.path.join(home, ".gemini"), "config", "agents",
                         f"fleet-{role}.md")
        v = _read(p, "agy agent")
        fm = os.path.join(rdir, f"{role}.agy.md")
        front = _read(fm, "kit agy frontmatter") + "\n"
        if not v.startswith(front):
            raise NoText(f"{p} does not start with the current {fm} frontmatter")
        return p, v[len(front):]
    if cli == "opencode":
        p = os.path.join(env.get("XDG_CONFIG_HOME") or os.path.join(home, ".config"), "opencode", "opencode.json")
        a = (_json(p, "opencode config").get("agent") or {}).get(f"fleet-{role}")
        if not isinstance(a, dict) or not isinstance(a.get("prompt"), str):
            raise NoText(f"no opencode agent fleet-{role} with a prompt in {p}")
        v = a["prompt"]
        m = re.fullmatch(r"\{file:([^}]+)\}", v.strip())
        if not m:
            return p, v
        f = m.group(1)
        if f.startswith("~/"):
            f = os.path.join(home, f[2:])
        elif not os.path.isabs(f):
            f = os.path.join(os.path.dirname(p), f)
        return f"{p} -> {f}", _read(f, "opencode prompt file")
    raise NoText(f"no known role install for cli {cli}")


def main(argv):
    if len(argv) != 2:
        print(__doc__.strip(), file=sys.stderr)
        return 2
    try:
        src, text = role_text(argv[0], argv[1])
    except NoText as e:
        print(e, file=sys.stderr)
        return 1
    sys.stdout.write(src + "\n" + text)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))

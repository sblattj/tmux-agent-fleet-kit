#!/usr/bin/env python3
"""What a Claude lane or desk gets by default (issue #1099): the background settings and the compaction window.

  fleet_claude_defaults.py lane --dir DIR [--no-background] [--env-name NAME]... [--config-dir DIR]
      prints JSON {"window": "233000", "env": {...}, "script": "..."}: the CLAUDE_CODE_AUTO_COMPACT_WINDOW of the lane,
      what goes in its settings file's env block, and the lines its start script runs. --env-name names a variable the
      launch sets with --env, so the kit leaves it alone. --config-dir: its --env CLAUDE_CONFIG_DIR. --no-background: no background settings (a lane over ACP).
  fleet_claude_defaults.py clean
      prints the script lines that take another lane's kit values out of an inherited environment (every CLI).

Background: Claude Code moves a shell command to the background after CLAUDE_CODE_AUTO_BACKGROUND_TIMEOUT_MS (2000 from
the kit) and a subagent with CLAUDE_AUTO_BACKGROUND_TASKS=1. Who wins, first to last: --env, roles.toml
claude_background_ms / claude_background_tasks, the person's Claude settings, their environment, the kit. The first two go
in the lane's settings file, which beats the person's settings. The kit's own value is only exported, and only when
nothing is set, because a settings file's env block beats an export. "off" in roles.toml means the kit sets nothing.

Compaction: roles.toml [compact.claude] or [compact], else the window the person set (project or user Claude settings,
or the shell a launch is typed in), else the kit's; never above the cap (#700). --env still beats it (bin/fleet).
"""
import json
import os
import shlex
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import fleet_roles  # noqa: E402
from fleet_compact_cap import CLAUDE_KEY, agy_tokens  # noqa: E402

ENV_FILE = os.path.join(HERE, "claude-env.sh")
# roles.toml key, Claude's variable, the marker that says the value is the kit's, what the person's environment had
BACKGROUND = (("claude_background_ms", "CLAUDE_CODE_AUTO_BACKGROUND_TIMEOUT_MS", "FLEET_KIT_BG_MS", "FLEET_USER_BG_MS"),
              ("claude_background_tasks", "CLAUDE_AUTO_BACKGROUND_TASKS", "FLEET_KIT_BG_TASKS", "FLEET_USER_BG_TASKS"))


def own_shell(env):
    """True when a person's shell launches: in a lane or a Claude session the environment is that session's."""
    return not env.get("FLEET_NAME") and not env.get("CLAUDECODE")


def settings_files(cwd, env):
    """The person's Claude settings, strongest first."""
    home = env.get("FLEET_CLAUDE_HOME") or env.get("CLAUDE_CONFIG_DIR") or os.path.join(env.get("HOME", ""), ".claude")
    return [os.path.join(cwd, ".claude", "settings.local.json"), os.path.join(cwd, ".claude", "settings.json"),
            os.path.join(home, "settings.json")]


def settings_docs(cwd, env):
    docs = []
    for f in settings_files(cwd, env):
        try:
            with open(f) as fh:
                doc = json.load(fh)
        except (OSError, ValueError):
            continue
        if isinstance(doc, dict):
            docs.append(doc)
    return docs


def own_window(cwd, env):
    """The compaction window the person set for Claude, or None. One the kit can't read counts as not set."""
    docs = settings_docs(cwd, env)
    found = [d["env"].get(CLAUDE_KEY) for d in docs if isinstance(d.get("env"), dict)]
    if own_shell(env):
        found.append(env.get(CLAUDE_KEY))
    found += [d.get("autoCompactWindow") for d in docs]  # Claude reads the variable before this setting
    for v in found:
        n = agy_tokens(str(v)) if v is not None else None
        if n:
            return n
    return None


def window(cwd, env, settings):
    kit = fleet_roles.claude_compact_window(settings)
    if fleet_roles.compact_threshold("claude", settings)[1] == "file":
        return kit
    own = own_window(cwd, env)
    return kit if own is None else min(own, fleet_roles.COMPACT_CAP + fleet_roles.CLAUDE_AUTOCOMPACT_BUFFER)


def clean():
    out = []
    for _, var, mark, _ in BACKGROUND:
        out.append('[ -z "${%s:-}" ] || [ "${%s:-}" != "$%s" ] || unset %s' % (mark, var, mark, var))
    out.append("unset %s" % " ".join(m for row in BACKGROUND for m in row[2:]))
    out.append('case ${CLAUDE_ENV_FILE:-} in */lib/claude-env.sh) unset CLAUDE_ENV_FILE; '
               '[ -z "${FLEET_USER_CLAUDE_ENV_FILE:-}" ] || export CLAUDE_ENV_FILE="$FLEET_USER_CLAUDE_ENV_FILE" ;; esac')
    out.append("unset FLEET_USER_CLAUDE_ENV_FILE")
    return out


def background(env, settings, taken, cwd):
    """(the settings file's env, the script lines)"""
    block, lines = {}, []
    for key, var, mark, kept in BACKGROUND:
        own = own_shell(env) and var in env and env.get(mark) != env[var]  # the kit's own value, leaked, is not theirs
        value, source = fleet_roles.resolve(key, settings=settings)
        if var in taken or value == "off":
            continue
        value = "1" if value == "on" else str(value)
        if source == "file":
            block[var] = value
            # what the environment says is still for a claude the lane runs (lib/claude-env.sh gives it back)
            lines.append("export %s=%s" % (kept, shlex.quote(env[var])) if own else
                         '[ -z "${%s+x}" ] || export %s="$%s"' % (var, kept, var))
            lines.append("export %s=%s %s=%s" % (var, value, mark, value))
            continue
        if own:
            lines.append("export %s=%s" % (var, shlex.quote(env[var])))
        lines.append('[ -n "${%s+x}" ] || export %s=%s %s=%s' % (var, var, value, mark, value))
    if lines:
        lines.append('[ -z "${CLAUDE_ENV_FILE:-}" ] || export FLEET_USER_CLAUDE_ENV_FILE="$CLAUDE_ENV_FILE"')
        # one in the person's Claude settings would beat this export, so there the kit's goes in the lane's settings file
        own = next((d["env"]["CLAUDE_ENV_FILE"] for d in settings_docs(cwd, env)
                    if isinstance(d.get("env"), dict) and d["env"].get("CLAUDE_ENV_FILE") is not None), None)
        if own is not None:  # an empty one too
            block["CLAUDE_ENV_FILE"] = ENV_FILE
            if "CLAUDE_ENV_FILE" not in taken:
                lines.append("export FLEET_USER_CLAUDE_ENV_FILE=%s" % shlex.quote(str(own)))
        lines.append("export CLAUDE_ENV_FILE=%s" % shlex.quote(ENV_FILE))
    return block, lines


def main(argv):
    a = argv[1:]
    if a == ["clean"]:
        print("\n".join(clean()))
        return 0
    if a[:1] != ["lane"]:
        sys.stderr.write(__doc__)
        return 2
    cwd, bg, taken, env = os.getcwd(), True, set(), dict(os.environ)
    i = 1
    while i < len(a):
        if a[i] == "--no-background":
            bg = False
        elif a[i] in ("--dir", "--env-name", "--config-dir") and i + 1 < len(a):
            i += 1
            if a[i - 1] == "--dir":
                cwd = a[i]
            elif a[i - 1] == "--config-dir":
                env.update(FLEET_CLAUDE_HOME=a[i], CLAUDE_CONFIG_DIR=a[i])
            else:
                taken.add(a[i])
        else:
            sys.stderr.write(__doc__)
            return 2
        i += 1
    settings = fleet_roles.load()[0]
    block, lines = background(env, settings, taken, cwd) if bg else ({}, [])
    print(json.dumps({"window": str(window(cwd, env, settings)), "env": block, "script": "\n".join(lines)}))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))

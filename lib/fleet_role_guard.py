#!/usr/bin/env python3
"""fleet role guard: a Claude lane's role fences, as a PreToolUse hook instead of permission rules.

Why (issue #88): Claude Code (2.1.332) asks before any Bash command its parser can't read the way the shell will
("can't rule out a dangerous removal"), even in bypass mode, and auto-blocks it after two minutes.
CLAUDE_CODE_EVEN_MORE_DANGEROUSLY_SKIP_PERMISSIONS=1 waives that ask in bypass mode, but only while no deny or ask
rule matches Bash, Edit or Read. One `Bash(fleet launch:*)` deny in a role's --settings file turned the waiver off
in every lane. So the role files keep only rules that match none of those tools (AskUserQuestion), and this hook
enforces the rest. It only ever answers "deny" or stays silent: a hook "ask" turns the waiver off too.

  fleet_role_guard.py hook <role>           PreToolUse hook: reads the tool call on stdin, prints a deny decision
                                            when roles/<role>.guard.json denies it, else prints nothing. Exit 0.
  fleet_role_guard.py match <role> <tool> [<command>]
                                            the same decision for one call, printed as "deny <rule>" or "allow"
  fleet_role_guard.py check <settings.json>...
                                            list the deny/ask rules in Claude settings files that turn the
                                            dangerous-rm waiver off; exit 1 when there is one

Guard file (roles/<role>.guard.json): {"deny": ["Edit", "Bash(fleet launch:*)", ...]} in Claude's rule syntax.
A bare name denies that tool. Bash(<prefix>:*) denies a command whose any simple command starts with <prefix>
(leading VAR=value words, `env [-u NAME]...`, `command`, `exec`, `builtin` and a path before the program name are
skipped; `git -C <dir>` and `git -c <k=v>` options are skipped before a git subcommand).

This is an accident guard, like the launcher's FLEET_ROLE check: it trusts the role it is given.
"""
import json
import os
import re
import shlex
import sys

from fleet_guard_heredoc import literal_commands

ROOT = os.path.dirname(os.path.dirname(os.path.realpath(__file__)))
# Claude's waiver check (k0s -> Nl in the 2.1.332 bundle) looks for rules matching these tools; Write,
# NotebookEdit and MultiEdit are checked too because Claude maps file-edit rules onto the Edit tool.
WAIVER_TOOLS = ("Bash", "Edit", "Read", "Write", "NotebookEdit", "MultiEdit")
RULE = re.compile(r"^([A-Za-z0-9_]+)(?:\((.*)\))?$", re.S)
SEPARATORS = ("||", "&&", ";", "|", "&", "\n", "(", ")", "{", "}")
UNREADABLE_BASH = "Bash(unrecognized shell syntax or executable input)"


def guard_file(role):
    return os.path.join(ROOT, "roles", "%s.guard.json" % role)


def load_rules(role):
    try:
        with open(guard_file(role)) as f:
            return [r for r in (json.load(f).get("deny") or []) if isinstance(r, str)]
    except (OSError, ValueError):
        return []


def words(segment):
    try:
        return shlex.split(segment, posix=True)
    except ValueError:
        return segment.split()


def program_words(ws):
    """Strip assignments and wrappers, return the words from the program name on."""
    i = 0
    while i < len(ws):
        w = ws[i]
        if re.match(r"^[A-Za-z_][A-Za-z0-9_]*=", w):
            i += 1
            continue
        if w in ("command", "exec", "builtin", "nohup", "time", "noglob"):
            i += 1
            continue
        if w == "env":
            i += 1
            while i < len(ws) and (ws[i].startswith("-") or re.match(r"^[A-Za-z_][A-Za-z0-9_]*=", ws[i])):
                if ws[i] in ("-u", "--unset") and i + 1 < len(ws):
                    i += 1
                i += 1
            continue
        break
    out = ws[i:]
    if out:
        out = [os.path.basename(out[0])] + out[1:]
    if out and out[0] == "git":
        j = 1
        while j < len(out) and out[j] in ("-C", "-c"):
            j += 2
        out = ["git"] + out[j:]
    return out


def _sub_end(s, i, closer):
    """The substitution body starting at s[i] and the index just past it: a backtick body ends at the next
    unescaped backtick, a $( body at its matching ) (single-quoted text inside it is skipped).
    -> (body, end), or (None, None) when the body never closes."""
    j, depth = i, 1
    while j < len(s):
        c = s[j]
        if c == "\\":
            j += 2
            continue
        if closer == "`":
            if c == "`":
                return s[i:j], j + 1
        elif c == "'":
            k = s.find("'", j + 1)
            if k < 0:
                return None, None
            j = k + 1
            continue
        elif c == "(":
            depth += 1
        elif c == ")":
            depth -= 1
            if not depth:
                return s[i:j], j + 1
        j += 1
    return None, None


def _ansi_c_end(s, i):
    """Index just past the $'...' string whose body starts at s[i] (a backslash escapes the next character,
    so \\' does not end it), or None when it never closes."""
    while i < len(s):
        if s[i] == "\\":
            i += 2
            continue
        if s[i] == "'":
            return i + 1
        i += 1
    return None


def _scan(s):
    """Return simple commands, or None when shell syntax cannot be verified."""
    out, buf, i, dq = [], [], 0, False
    while i < len(s):
        c = s[i]
        if c == "\\":
            buf.append(s[i:i + 2])
            i += 2
            continue
        if c == "'" and not dq:
            k = s.find("'", i + 1)
            if k < 0:
                return None
            buf.append(s[i:k + 1])
            i = k + 1
            continue
        if s.startswith("$'", i) and not dq:
            k = _ansi_c_end(s, i + 2)
            if k is None:
                return None
            buf.append(s[i:k])
            i = k
            continue
        if c == "`" or s.startswith("$(", i):
            body, end = _sub_end(s, i + (1 if c == "`" else 2), "`" if c == "`" else ")")
            if body is None:
                return None
            sub = _scan(body)
            if sub is None:
                return None
            out.extend(sub)
            i = end
            continue
        if c == '"':
            dq = not dq
            buf.append(c)
            i += 1
            continue
        if not dq and c == "#" and (i == 0 or s[i - 1] in " \t\n;|&()"):
            k = s.find("\n", i)
            i = len(s) if k < 0 else k
            continue
        if not dq and s.startswith("<<", i):
            # The whole call did not match a literal data form, so we cannot establish
            # where the input goes. This includes here-strings, pipes and trailing commands.
            return None
        if not dq:
            sep = next((x for x in SEPARATORS if s.startswith(x, i)), None)
            if sep:
                out.append("".join(buf))
                buf = []
                i += len(sep)
                continue
        buf.append(c)
        i += 1
    if dq:
        return None
    out.append("".join(buf))
    return out


def _inline_code(ws):
    """Recognize explicit source text arguments to common shell and language runtimes."""
    name, *args = ws
    if name == "eval":
        return bool(args)
    if name in ("ssh", "xargs"):
        # A compound argument can become a remote command or an argument to a child interpreter.
        return any(re.search(r"[\s;&|<>$`()]", arg) for arg in args)
    if name in ("sh", "bash", "zsh", "dash", "ksh", "fish"):
        for arg in args:
            if arg == "--" or not arg.startswith("-"):
                break
            if arg == "--command" or (not arg.startswith("--") and "c" in arg[1:]):
                return True
    if re.fullmatch(r"python(?:[23](?:\.\d+)?)?|pypy[23]?", name):
        return any(arg.startswith("-c") for arg in args)
    if name in ("perl", "ruby", "node", "bun", "php"):
        return any(arg in ("-e", "-E", "--eval", "-r") or arg.startswith("--eval=") for arg in args)
    return False


def simple_commands(command):
    """Return normalized commands, or None if the scanner cannot establish the input is safe."""
    source = command or ""
    try:
        segments = literal_commands(source) or _scan(source)
    except RecursionError:
        return None
    if segments is None:
        return None
    commands = []
    for segment in segments:
        ws = program_words(words(segment.strip()))
        if ws:
            if _inline_code(ws):
                return None
            commands.append(" ".join(ws))
    return commands


def prefix_hit(cmd, prefix):
    prefix = prefix.strip()
    return cmd == prefix or cmd.startswith(prefix + " ")


def decide(role, tool, command=None):
    """-> the matching deny rule, or None."""
    commands = None
    for rule in load_rules(role):
        m = RULE.match(rule.strip())
        if not m or m.group(1) != tool:
            continue
        content = m.group(2)
        if content is None or content in ("", "*"):
            return rule
        if tool == "Bash":
            if commands is None:
                commands = simple_commands(command)
                if commands is None:
                    return UNREADABLE_BASH
            prefix = content[:-2] if content.endswith(":*") else content
            if any(prefix_hit(c, prefix) for c in commands):
                return rule
    return None


def hook(role):
    try:
        call = json.load(sys.stdin)
    except ValueError:
        return 0
    tool = call.get("tool_name") or ""
    command = (call.get("tool_input") or {}).get("command") if tool == "Bash" else None
    rule = decide(role, tool, command)
    if rule:
        reason = (rule if rule == UNREADABLE_BASH else f"{rule} in roles/{role}.guard.json")
        print(json.dumps({"hookSpecificOutput": {
            "hookEventName": "PreToolUse", "permissionDecision": "deny",
            "permissionDecisionReason": f"fleet role {role} denies this ({reason})"}}))
    return 0


def waiver_breakers(path):
    """Rules in a Claude settings file that turn the dangerous-rm waiver off, plus hooks that do."""
    try:
        with open(path) as f:
            s = json.load(f)
    except (OSError, ValueError):
        return []
    out = []
    perms = s.get("permissions") or {}
    for kind in ("deny", "ask"):
        for rule in perms.get(kind) or []:
            m = RULE.match(str(rule).strip())
            if m and m.group(1) in WAIVER_TOOLS:
                out.append("permissions.%s %s" % (kind, rule))
    if perms.get("blockReadsOutsideWorkingDirectories") is True:
        out.append("permissions.blockReadsOutsideWorkingDirectories")
    if (s.get("hooks") or {}).get("PermissionRequest"):
        out.append("hooks.PermissionRequest")
    return out


def check(paths):
    bad = 0
    for p in paths:
        for b in waiver_breakers(p):
            print("%s: %s" % (p, b))
            bad += 1
    return 1 if bad else 0


def main(argv):
    a = argv[1:]
    if len(a) == 2 and a[0] == "hook":
        return hook(a[1])
    if len(a) in (3, 4) and a[0] == "match":
        rule = decide(a[1], a[2], a[3] if len(a) == 4 else None)
        print("deny %s" % rule if rule else "allow")
        return 0
    if len(a) >= 2 and a[0] == "check":
        return check(a[1:])
    sys.stderr.write(__doc__)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv))

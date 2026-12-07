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
  fleet_role_guard.py waiver <dir>          the same for every settings scope a Claude session started in <dir>
                                            loads: user ($FLEET_CLAUDE_HOME, $CLAUDE_CONFIG_DIR or ~/.claude), managed,
                                            and .claude/settings{,.local}.json in <dir> and its git root (#370)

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

ROOT = os.path.dirname(os.path.dirname(os.path.realpath(__file__)))
# Claude's waiver check (k0s -> Nl in the 2.1.332 bundle) looks for rules matching these tools; Write,
# NotebookEdit and MultiEdit are checked too because Claude maps file-edit rules onto the Edit tool.
WAIVER_TOOLS = ("Bash", "Edit", "Read", "Write", "NotebookEdit", "MultiEdit")
RULE = re.compile(r"^([A-Za-z0-9_]+)(?:\((.*)\))?$", re.S)
SEPARATORS = ("||", "&&", ";", "|", "&", "\n", "(", ")", "{", "}")
NAIVE_SPLIT = re.compile(r"\|\||&&|[;|&\n]|\$\(|`|\(|\)|\{|\}")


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


def _naive(s):
    """The pre-#132 split: every separator, backtick and $( splits, quoted or not. Used where the scanner cannot
    be sure how the shell reads the text (an unterminated quote, a heredoc body), so the guard fails closed."""
    return NAIVE_SPLIT.split(s)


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


def _heredoc_word(s, i):
    """After a << at s[i-2:i]: -> (delimiter, strip_tabs, end index), or None when no delimiter word follows."""
    strip = s.startswith("-", i)
    j = i + (1 if strip else 0)
    while j < len(s) and s[j] in " \t":
        j += 1
    k = j
    while k < len(s) and s[k] not in " \t\n;|&()<>":
        k += 1
    word = s[j:k].replace("'", "").replace('"', "").replace("\\", "")
    return (word, strip, k) if word else None


def _scan(s):
    """-> list of simple-command strings, or None when a quote, $'...' string or substitution never closes."""
    out, buf, i, dq, pending = [], [], 0, False, []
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
        if not dq and s.startswith("<<", i) and not s.startswith("<<<", i):
            hd = _heredoc_word(s, i + 2)
            if hd:
                pending.append(hd[:2])
                buf.append(s[i:hd[2]])
                i = hd[2]
                continue
        if not dq:
            sep = next((x for x in SEPARATORS if s.startswith(x, i)), None)
            if sep:
                out.append("".join(buf))
                buf = []
                i += len(sep)
                if sep == "\n" and pending:
                    for delim, strip in pending:
                        body = []
                        while i < len(s):
                            e = s.find("\n", i)
                            e = len(s) if e < 0 else e
                            line = s[i:e]
                            i = e + 1
                            if (line.lstrip("\t") if strip else line) == delim:
                                break
                            body.append(line)
                        out.extend(_naive("\n".join(body)))
                    pending = []
                continue
        buf.append(c)
        i += 1
    if dq:
        return None
    out.append("".join(buf))
    return out


def segments(command):
    """Split a shell command into simple-command strings, reading quotes the way the shell does (issue #132).

    Separators (; | & || && newline ( ) { }) split only outside quotes. Single-quoted and $'...' text is literal: a
    backtick or $( inside it is not substitution. A backtick or $( outside single quotes (unquoted or inside double
    quotes) is a command of its own: its body is split the same way. A # at the start of a word starts a comment.
    Heredoc bodies, and any command with a quote or substitution that never closes, get the strict pre-#132 split,
    so text the scanner cannot place is checked as commands (fail closed)."""
    s = command or ""
    out = _scan(s)
    return _naive(s) if out is None else out


def simple_commands(command):
    for seg in segments(command):
        ws = program_words(words(seg.strip()))
        if ws:
            yield " ".join(ws)


def prefix_hit(cmd, prefix):
    prefix = prefix.strip()
    return cmd == prefix or cmd.startswith(prefix + " ")


def decide(role, tool, command=None):
    """-> the matching deny rule, or None."""
    for rule in load_rules(role):
        m = RULE.match(rule.strip())
        if not m or m.group(1) != tool:
            continue
        content = m.group(2)
        if content is None or content in ("", "*"):
            return rule
        if tool == "Bash":
            prefix = content[:-2] if content.endswith(":*") else content
            if any(prefix_hit(c, prefix) for c in simple_commands(command)):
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
        print(json.dumps({"hookSpecificOutput": {
            "hookEventName": "PreToolUse", "permissionDecision": "deny",
            "permissionDecisionReason": "fleet role %s denies this (%s in roles/%s.guard.json)" % (role, rule, role)}}))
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


MANAGED = ("/Library/Application Support/ClaudeCode/managed-settings.json", "/etc/claude-code/managed-settings.json")


def git_root(d):
    p = os.path.abspath(d)
    while True:
        if os.path.exists(os.path.join(p, ".git")):
            return p
        up = os.path.dirname(p)
        if up == p:
            return None
        p = up


def scopes(d):
    """The settings files a Claude session started in d reads, most general first, deduped."""
    home = os.environ.get("FLEET_CLAUDE_HOME") or os.environ.get("CLAUDE_CONFIG_DIR") or os.path.expanduser("~/.claude")
    managed = os.environ.get("FLEET_CLAUDE_MANAGED_SETTINGS")
    out = [os.path.join(home, "settings.json")] + ([managed] if managed else list(MANAGED))
    for base in (git_root(d), os.path.abspath(d)):
        if base:
            out += [os.path.join(base, ".claude", n) for n in ("settings.json", "settings.local.json")]
    seen = []
    for p in out:
        if p not in seen:
            seen.append(p)
    return seen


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
    if len(a) == 2 and a[0] == "waiver":
        return check([p for p in scopes(a[1]) if os.path.isfile(p)])
    sys.stderr.write(__doc__)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv))

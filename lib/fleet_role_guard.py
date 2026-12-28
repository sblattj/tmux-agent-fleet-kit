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
  fleet_role_guard.py kiro-hook <role>      the same decision as a Kiro PreToolUse hook on its shell tools (#436). Exit 2,
                                            which Kiro reads as a refusal, when it can't decide
  fleet_role_guard.py kiro-entry <role> <kit>
                                            the hook entry install/kiro.sh puts in fleet-<role>.json; prints null for
                                            a role with no guard file
  fleet_role_guard.py kiro-home <role> <home>
                                            write that hook into a lane's own KIRO_HOME (hooks/fleet-role-guard.json),
                                            where Kiro runs it for every session of the lane: its goal and workflow
                                            steps and its helper agents too. A role with no guard file gets none
  fleet_role_guard.py kiro-version <kiro-cli>
                                            exit 1 and say why when that Kiro is too old to read hooks from a lane's
                                            home, so its lanes have the weaker guard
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

Built in for every role (#724): an Atlassian MCP addOrEditJiraIssueComment call (any server name) whose input names a
comment id is an edit of an existing comment, so it is denied; the kit only ever adds a Jira comment.

For a worker lane, lib/fleet_pr_merge_check.py looks at `gh` and `git push` too; roles.toml `pr_merge_check`, off by default.
"""
import json
import os
import re
import shlex
import signal
import sys
sys.path += {os.path.dirname(os.path.realpath(__file__))}.difference(sys.path)  # this file may be loaded on its own
import fleet_state_guard  # noqa: E402,F401  only the installed kit uses the real records

from fleet_guard_heredoc import literal_commands

ROOT = os.path.dirname(os.path.dirname(os.path.realpath(__file__)))
# Claude's waiver check (k0s -> Nl in the 2.1.332 bundle) looks for rules matching these tools; Write,
# NotebookEdit and MultiEdit are checked too because Claude maps file-edit rules onto the Edit tool.
WAIVER_TOOLS = ("Bash", "Edit", "Read", "Write", "NotebookEdit", "MultiEdit")
RULE = re.compile(r"^([A-Za-z0-9_]+)(?:\((.*)\))?$", re.S)
SEPARATORS = ("||", "&&", ";", "|", "&", "\n", "(", ")", "{", "}")
NAIVE_SPLIT = re.compile(r"\|\||&&|[;|&\n]|\$\(|`|\(|\)|\{|\}")


# The help and the plan of fleet restore and fleet prepare-restart, readable for every role. Only as the whole command:
# with nothing before, after or around it there is no other way for a shell to read it.
READS = re.compile(r"(?:fleet|tafk) (?:(?:restore|prepare-restart) (?:-h|--help|--dry-run)|restore --dry-run --json)")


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


RUNNERS = {"timeout": ("-s", "--signal", "-k", "--kill-after"), "gtimeout": ("-s", "--signal", "-k", "--kill-after"),
           "nice": ("-n", "--adjustment"), "sudo": ("-u", "-g", "-h", "-p", "-C", "-U", "-D", "-r", "-t"),
           "xargs": ("-I", "-n", "-P", "-L", "-d", "-s", "-E", "-a"), "stdbuf": ("-i", "-o", "-e"),
           "caffeinate": ("-t", "-w")}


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
        base = os.path.basename(w)
        if base in RUNNERS:
            # a runner that execs the rest (issue #672): skip its options, the ones that take a value, and a
            # timeout's duration, so `timeout 5 fleet park x` reads as `fleet park x`
            valued = RUNNERS[base]
            i += 1
            while i < len(ws) and ws[i].startswith("-") and ws[i] != "-":
                if ws[i] == "--":
                    i += 1
                    break
                i += 2 if ws[i] in valued else 1
            if base == "timeout" and i < len(ws):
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
        if s.startswith("${", i):
            # a parameter expansion, not a brace group (issue #672): `rm -rf ${D}` is one word, not `rm -rf $` + `D`
            k, depth = i + 2, 1
            while k < len(s) and depth:
                depth += {"{": 1, "}": -1}.get(s[k], 0)
                k += 1
            if depth:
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
    A standalone literal heredoc to a known data reader contributes just the reader command. Other heredoc bodies,
    and commands with an unclosed quote or substitution, retain the strict pre-#132 split."""
    s = command or ""
    literal = literal_commands(s)
    if literal is not None:
        return literal
    out = _scan(s)
    return _naive(s) if out is None else out


SHELLS = ("bash", "sh", "zsh", "dash", "ksh")
NESTED_DEPTH = 3


def nested_script(ws):
    """The script a `bash|sh|zsh [-l] -c '<script>'` or `eval <words>` runs, or None (issue #672). A quoted script
    is one word here, so without this the guard never looked inside it."""
    if ws[0] == "eval":
        return " ".join(ws[1:]) or None
    if ws[0] not in SHELLS:
        return None
    i = 1
    while i < len(ws) and ws[i][:1] in ("-", "+") and ws[i] != "--":
        if ws[i] in ("-o", "+o", "-O", "+O"):
            i += 2
            continue
        if re.match(r"^-[A-Za-z]*c[A-Za-z]*$", ws[i]):
            return ws[i + 1] if i + 1 < len(ws) else None
        i += 1
    return None


def word_lists(command, depth=0):
    """(raw words, program words) for each simple command, a nested shell's script included."""
    for seg in segments(command):
        raw = words(seg.strip())
        ws = program_words(raw)
        if not ws:
            continue
        yield raw, ws
        inner = nested_script(ws) if depth < NESTED_DEPTH else None
        if inner:
            for pair in word_lists(inner, depth + 1):
                yield pair


def simple_commands(command):
    for _raw, ws in word_lists(command):
        yield " ".join(ws)


def prefix_hit(cmd, prefix):
    prefix = prefix.strip()
    return cmd == prefix or cmd.startswith(prefix + " ")


# Every-lane guards (issue #672), for every role and both CLIs, on top of roles/<role>.guard.json. They are checks,
# not guard.json prefixes, because a prefix can't say "without -L/-S" or "a bare $VAR operand".
TMUX_KILL = re.compile(r"^kill-se[rs]")
TMUX_SOCKET_OPT = re.compile(r"^-[A-Za-z0-9]*[LS]")
BARE_VAR = re.compile(r"\$(?:[A-Za-z_][A-Za-z0-9_]*|[0-9]|\{[A-Za-z_][A-Za-z0-9_]*\})")
SIGN_INS = ("gh auth login", "gh auth refresh", "glab auth login", "az login", "aws sso login", "aws configure sso",
            "gcloud auth login", "gcloud auth application-default login", "codex login")
SIGN_IN_READS = ("codex login status", "gh auth login --with-token", "glab auth login --stdin")  # reads, or piped tokens
BUILTIN_TMUX = "built-in: a bare tmux kill-server or kill-session (name your own server with -L or -S)"
BUILTIN_RM = "built-in: rm -r on a bare $VAR path (write \"${VAR:?}\")"
BUILTIN_SIGN_IN = "built-in: an interactive sign-in outside AUTH (fleet auth ask --what ...)"
BUILTIN_JIRA_EDIT = "built-in: addOrEditJiraIssueComment with a comment id edits a comment (the kit only adds one)"
JIRA_COMMENT_TOOL = re.compile(r"(?:^|__)addOrEditJiraIssueComment$")
COMMENT_ID_KEY = re.compile(r"comment[^a-z0-9]*id", re.I)


def names_a_comment_id(value):
    """True when any key at any depth names a comment id and carries a value (None or "" means add)."""
    if isinstance(value, dict):
        return any((COMMENT_ID_KEY.search(str(k)) and v not in (None, "")) or names_a_comment_id(v)
                   for k, v in value.items())
    if isinstance(value, list):
        return any(names_a_comment_id(v) for v in value)
    return False


def builtin_hit(role, raw, ws):
    if ws[0] == "tmux":
        pre = raw[:len(raw) - len(ws)]
        unset = any(w in ("-uTMUX", "--unset=TMUX", "TMUX=") or (w in ("-u", "--unset") and pre[i + 1:i + 2] == ["TMUX"])
                    for i, w in enumerate(pre))
        if unset and any(w.startswith("TMUX_TMPDIR=") and w != "TMUX_TMPDIR=" for w in pre):
            return None  # `env -u TMUX TMUX_TMPDIR=<own dir>`: the documented safe form (TMUX alone wins over TMUX_TMPDIR)
        opts = []
        for a in ws[1:]:
            if TMUX_KILL.match(a):
                return None if any(TMUX_SOCKET_OPT.match(o) for o in opts) else BUILTIN_TMUX
            opts.append(a)
        return None
    if ws[0] == "rm":
        opts, ops, end = [], [], False
        for a in ws[1:]:
            if not end and a == "--":
                end = True
            elif not end and a.startswith("-") and a != "-":
                opts.append(a)
            else:
                ops.append(a)
        recursive = any(o == "--recursive" or (not o.startswith("--") and re.search(r"[rR]", o[1:])) for o in opts)
        return BUILTIN_RM if recursive and any(BARE_VAR.search(o) for o in ops) else None
    if role != "auth":
        cmd = " ".join(ws)
        if any(prefix_hit(cmd, p) for p in SIGN_INS) and not any(prefix_hit(cmd, p) for p in SIGN_IN_READS):
            return BUILTIN_SIGN_IN
    return None


def decide(role, tool, command=None, tool_input=None, cwd=None, notes=None):
    """-> the matching deny rule (or built-in check), or None. Codex's apply_patch is checked as Edit and Write.
    cwd: where the command runs; notes: a list that gets what to tell the human about a command that is let
    through; without one, fleet_pr_merge_check is not asked (the Kiro and agy hooks)."""
    if JIRA_COMMENT_TOOL.search(tool) and names_a_comment_id(tool_input):
        return BUILTIN_JIRA_EDIT
    if tool == "apply_patch":
        return decide(role, "Edit") or decide(role, "Write")
    if tool == "Bash" and isinstance(command, str) and READS.fullmatch(command):
        return None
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
    if tool == "Bash" and role != "probe":
        for raw, ws in word_lists(command):
            hit = builtin_hit(role, raw, ws)
            if hit:
                return hit
        if role == "worker" and notes is not None:  # hook() and `match`: for Claude and Codex lanes
            import fleet_pr_merge_check
            why, note = fleet_pr_merge_check.look(command or "", cwd)
            if note:
                notes.append(note)
            return why
    return None


def answer(role, rule):
    """Print the deny decision for a rule that hit; nothing when none did."""
    if rule:
        where = "lib/fleet_role_guard.py" if rule.startswith("built-in:") else "roles/%s.guard.json" % role
        print(json.dumps({"hookSpecificOutput": {
            "hookEventName": "PreToolUse", "permissionDecision": "deny",
            "permissionDecisionReason": "fleet role %s denies this (%s in %s)" % (role, rule, where)}}))
    return 0


def hook(role):
    try:
        call = json.load(sys.stdin)
    except ValueError:
        return 0
    tool = call.get("tool_name") or ""
    tool_input = call.get("tool_input") if isinstance(call.get("tool_input"), dict) else {}
    command = tool_input.get("command") if tool == "Bash" else None
    notes = []
    rule = decide(role, tool, command, tool_input, call.get("cwd") if isinstance(call.get("cwd"), str) else None, notes)
    if notes and not rule:
        print(json.dumps({"systemMessage": "fleet: " + "; ".join(notes)}))
    return answer(role, rule)


# Issue #436. Kiro (3.14.0) stops a tool on a deny decision or on exit 2. It lets the tool run on any other exit code
# and when the hook runs past its own timeout (60 s here), so this entry turns everything it can't decide into exit 2,
# and gives up by itself after 40 s, well before Kiro would.
KIRO_TIMEOUT = 60
KIRO_GIVE_UP = 40
KIRO_HOME_FILE = "fleet-role-guard.json"
KIRO_HOME_HOOKS = "2.13.0"  # the first Kiro that reads <home>/hooks
KIRO_NO_COMMAND = ("list_processes", "get_process_output")  # shell-tagged tools that only read


def kiro_command(call):
    """The shell command in a Kiro tool call, None for a call that runs none. ValueError when it can't tell."""
    given = call.get("tool_input") if isinstance(call, dict) else None
    if not isinstance(given, dict):
        raise ValueError("no tool input")
    if isinstance(given.get("command"), str):
        return given["command"]
    if given.get("command") is None and (call.get("tool_name") in KIRO_NO_COMMAND or given.get("action") == "stop"):
        return None
    raise ValueError("no command in a %s call" % call.get("tool_name"))


def kiro_hook(role):
    def give_up(*_):
        raise TimeoutError("no answer after %d seconds" % KIRO_GIVE_UP)
    try:
        signal.signal(signal.SIGALRM, give_up)
        signal.alarm(KIRO_GIVE_UP)
        with open(guard_file(role)) as f:  # load_rules reads a missing file as "no rules"
            json.load(f)
        command = kiro_command(json.load(sys.stdin))
        from fleet_guard_control import readings
        texts = readings(command) if command is not None else []
        return answer(role, next((r for r in (decide(role, "Bash", t) for t in texts) if r), None))
    except Exception as e:
        sys.stderr.write("fleet role %s: the role guard could not check this command, so it is refused (%s)\n"
                         % (role, e))
        return 2


def kiro_entry(role, kit):
    """The PreToolUse hook of an installed Kiro role file. Matcher "shell" is Kiro's tag for every shell tool."""
    script = os.path.join(kit, "lib", "fleet_role_guard.py")
    return {"name": "fleet role guard", "trigger": "PreToolUse", "matcher": "shell", "timeout": KIRO_TIMEOUT,
            "action": {"type": "command", "command":
                       "python3 %s kiro-hook %s || { echo 'fleet role guard did not run, so this command is refused; "
                       "check python3 and rerun install/kiro.sh' >&2; exit 2; }" % (shlex.quote(script), role)}}


def kiro_home(role, home, kit=ROOT):
    """Put the guard in a lane's KIRO_HOME, as a hook of the home. Kiro loads those for every session it opens there; the
    hooks of an agent file run only in a session of that agent, and a goal's steps are sessions of another one."""
    folder = os.path.join(home, "hooks")
    path = os.path.join(folder, KIRO_HOME_FILE)
    if not os.path.isfile(guard_file(role)):
        if os.path.lexists(path) and not os.path.islink(folder):
            os.unlink(path)
        return
    if os.path.islink(folder):  # a lane home from before the guard: the link leads into the human's own hooks
        os.unlink(folder)
    os.makedirs(folder, exist_ok=True)
    part = "%s.%d.part" % (path, os.getpid())
    with open(part, "w") as f:
        json.dump({"version": "v1", "hooks": [kiro_entry(role, kit)]}, f, indent=2)
    os.replace(part, path)


def kiro_weaker(kiro):
    """Why a lane on this Kiro has only part of the guard, or None. Kiro reads the hooks of its home since 2.13.0 (its
    changelog); before that only the role file's own hook runs."""
    import subprocess  # here only: the hook runs before every shell command and must start fast
    part = "its fleet lanes have the weaker role guard: a goal's steps and helper agents may not be covered"
    try:
        r = subprocess.run([kiro, "--version"], capture_output=True, text=True, errors="replace", timeout=20,
                           stdin=subprocess.DEVNULL)
        found = re.search(r"(\d+)\.(\d+)\.(\d+)", r.stdout)
    except (OSError, subprocess.SubprocessError):
        found = None
    if not found:
        return "can't read the version of %s; if it is older than %s, %s" % (kiro, KIRO_HOME_HOOKS, part)
    if tuple(map(int, found.groups())) < tuple(map(int, KIRO_HOME_HOOKS.split("."))):
        return "Kiro %s is older than %s, so %s" % (found.group(0), KIRO_HOME_HOOKS, part)
    return None


def kiro_home_problem(role, home):
    """Why a lane's KIRO_HOME does not carry this kit's guard, or None. A role with no guard file needs none."""
    if not os.path.isfile(guard_file(role)):
        return None
    path = os.path.join(home, "hooks", KIRO_HOME_FILE)
    try:
        with open(path) as f:
            hooks = json.load(f)["hooks"]
        script = shlex.split(hooks[0]["action"]["command"])[1]
    except FileNotFoundError:
        return "started without the role guard in its own home"
    except (OSError, ValueError, KeyError, IndexError, TypeError, AttributeError):
        return "the role guard in its own home is broken"
    if hooks != [kiro_entry(role, os.path.dirname(os.path.dirname(script)))] or not os.path.isfile(script):
        return "the role guard in its own home is not the one this kit writes"
    return None


def kiro_problem(path):
    """Why an installed fleet-<role>.json does not run this guard, or None. A role with no guard file needs none."""
    role = re.sub(r"^fleet-|\.json$", "", os.path.basename(path))
    if not os.path.isfile(guard_file(role)):
        return None
    try:
        with open(path) as f:
            hooks = json.load(f).get("hooks")
    except (OSError, ValueError, AttributeError) as e:
        return "can't read it (%s)" % e
    ours = [h for h in hooks if isinstance(h, dict) and h.get("name") == "fleet role guard"] \
        if isinstance(hooks, list) else []
    if not ours:
        return "no role block of its own: a session opened with it outside a lane runs a denied command inside sh -c"
    try:
        script = shlex.split(ours[0]["action"]["command"])[1]
    except (KeyError, IndexError, TypeError, ValueError, AttributeError):
        script = ""
    if ours != [kiro_entry(role, os.path.dirname(os.path.dirname(script)))]:
        return "its role block is not the one this kit installs"
    if not os.path.isfile(script):
        return "its role block runs %s, which is gone, so every shell command is refused" % script
    return None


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


def user_scopes(cfg=None):
    """The user and managed settings files every Claude session reads (shared with fleet_doctor's rm-waiver and
    rm-timeout checks, so the two lists can't drift). cfg: the Claude config dir, else $FLEET_CLAUDE_HOME,
    $CLAUDE_CONFIG_DIR or ~/.claude. $FLEET_CLAUDE_MANAGED_SETTINGS replaces the managed paths (tests)."""
    cfg = cfg or os.environ.get("FLEET_CLAUDE_HOME") or os.environ.get("CLAUDE_CONFIG_DIR") \
        or os.path.expanduser("~/.claude")
    managed = os.environ.get("FLEET_CLAUDE_MANAGED_SETTINGS")
    return [os.path.join(cfg, "settings.json"), os.path.join(cfg, "settings.local.json")] + \
        ([managed] if managed else list(MANAGED))


def scopes(d):
    """The settings files a Claude session started in d reads, most general first, deduped (#370)."""
    out = user_scopes()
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
    if len(a) == 2 and a[0] == "kiro-hook":
        return kiro_hook(a[1])
    if len(a) == 3 and a[0] == "kiro-entry":
        print(json.dumps(kiro_entry(a[1], a[2]) if os.path.isfile(guard_file(a[1])) else None))
        return 0
    if len(a) == 3 and a[0] == "kiro-home":
        kiro_home(a[1], a[2])
        return 0
    if len(a) == 2 and a[0] == "kiro-version":
        why = kiro_weaker(a[1])
        if why:
            print(why)
        return 1 if why else 0
    if len(a) in (3, 4) and a[0] == "match":
        rule = decide(a[1], a[2], a[3] if len(a) == 4 else None, notes=[])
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

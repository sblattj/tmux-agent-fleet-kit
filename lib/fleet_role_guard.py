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
  fleet_role_guard.py hook lane             the same with only the checks every lane has (lane_hit), for a session
                                            that has no role: one a lane or its helper started (#1127)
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

from fleet_guard_control import readings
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
           "nice": ("-n", "--adjustment"), "sudo": ("-u", "-g", "-h", "-p", "-C", "-U", "-D", "-r", "-t", "-T", "-R"),
           "xargs": ("-I", "-J", "-R", "-S", "-n", "-P", "-L", "-d", "-s", "-E", "-a"), "stdbuf": ("-i", "-o", "-e"),
           "caffeinate": ("-t", "-w")}


# shell words a command can follow in the same simple command: `do rm ...`, `then tmux ...`, `! fleet ...`
SHELL_WORDS = ("do", "then", "else", "elif", "if", "while", "until", "!", "coproc")


def takes_next(opt, valued):
    """Does this option take the next word as its value? In a cluster the first letter with a value takes what is left
    of the word (`-uroot`), and the next word only when nothing is left (`-0I {}`)."""
    if opt in valued:
        return True
    if not re.match(r"^-[A-Za-z0-9]+$", opt):
        return False
    first = next((n for n, c in enumerate(opt) if n and "-" + c in valued), None)
    return first is not None and first == len(opt) - 1


def program_words(ws, prose=False):
    """Strip shell words (not in prose), assignments and wrappers, return the words from the program name on."""
    i = 0
    while i < len(ws):
        w = ws[i]
        if re.match(r"^[A-Za-z_][A-Za-z0-9_]*=", w):
            i += 1
            continue
        if w == "{}" or (w in SHELL_WORDS and not prose) or w in ("command", "exec", "builtin", "nohup", "time", "noglob"):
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
                attached = base == "xargs" and re.match(r"^-[0oprtx]*[iel].", ws[i])  # GNU: these take only attached text
                i += 2 if takes_next(ws[i], valued) and not attached else 1
            if base in ("timeout", "gtimeout") and i < len(ws):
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


# {} (a word to find and xargs) or a brace list like {a,b} and {1..3}: part of a word, not a brace group
BRACES = re.compile(r"\{([^\s{};|&()<>'\"`$\\]*)\}")


def brace_word(s, i):
    """The match of a brace word that starts at s[i], or None."""
    m = BRACES.match(s, i)
    return m if m and (not m.group(1) or "," in m.group(1) or ".." in m.group(1)) else None


class Seg(str):
    """One simple command's text. sep: the separator before it. scope: the subshells it is in, outermost first.
    shell: the nested `sh -c` scripts it is in. prose: a line of a heredoc that no shell on its line
    reads, or text whose quotes never close. body: a line of a heredoc. subst: where substitutions were taken out of it.
    pieces: the text around its brace words, when it has any."""
    def __new__(cls, text, sep="", scope=(), shell=(), prose=False, body=False, subst=(), pieces=()):
        o = str.__new__(cls, text)
        o.sep, o.scope, o.shell, o.prose = sep, scope, shell, prose
        o.body, o.subst, o.pieces = body, subst, pieces
        return o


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


def _scan(s, scope=()):
    """-> list of simple commands (Seg), or None when a quote, $'...' string or substitution never closes."""
    out, buf, i, dq, pending = [], [], 0, False, []
    top, last, line = len(scope), "", 0  # line: where the current line's commands start in out
    subst, cuts = (), []  # of the command being read: where substitutions were, and which items of buf are brace words

    def seg():
        ends = [-1] + cuts + [len(buf)]
        pieces = ["".join(buf[a + 1:b]) for a, b in zip(ends, ends[1:])] if cuts else ()
        return Seg("".join(buf), last, scope, subst=subst, pieces=pieces)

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
            sub = _scan(body, scope + ("$%d" % i,))
            if sub is None:
                return None
            out.extend(sub)
            subst += (sum(map(len, buf)),)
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
        if not dq and s.startswith("<<<", i):  # a here-string has no body: the next line is a command
            buf.append("<<<")
            i += 3
            continue
        if not dq and s.startswith("<<", i):
            hd = _heredoc_word(s, i + 2)
            if hd:
                pending.append(hd[:2])
                buf.append(s[i:hd[2]])
                i = hd[2]
                continue
        braces = brace_word(s, i) if c == "{" and not dq else None
        if braces:
            cuts.append(len(buf))
            buf.append(braces.group(0))
            i = braces.end()
            continue
        if not dq:
            sep = next((x for x in SEPARATORS if s.startswith(x, i)), None)
            if sep:
                blank = not "".join(buf).strip()
                out.append(seg())
                buf, subst, cuts = [], (), []
                i += len(sep)
                last = last if blank and last == "|" else sep
                if sep == "(":
                    scope += ("(%d" % i,)
                elif sep == ")" and len(scope) > top:
                    scope = scope[:-1]
                if sep == "\n" and pending:
                    prose = not any(os.path.basename(w) in SHELLS for done in out[line:]
                                    for x in words(done) for w in x.split())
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
                        out.extend(Seg(x, "\n", scope, (), prose, body=True) for x in _naive("\n".join(body)))
                    pending = []
                if sep == "\n":
                    line = len(out)
                continue
        buf.append(c)
        i += 1
    if dq:
        return None
    out.append(seg())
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
    return [Seg(x, prose=True) for x in _naive(s)] if out is None else out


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


def seg_words(command, scope=(), shell=()):
    """(Seg, raw words, program words) for each simple command, a nested shell's script included. The program words
    are empty for a command that only sets variables. The text around a brace word comes once more by itself (its
    separator is "{}"): `parallel -I{} fleet stop x` runs a command after it."""
    for n, seg in enumerate(segments(command)):
        if not isinstance(seg, Seg):
            seg = Seg(seg)
        texts = [(seg, seg.sep)] + [(p, "{}") for p in seg.pieces]
        for k, (text, sep) in enumerate(texts):
            one = Seg(text, sep, scope + seg.scope, shell, seg.prose, seg.body, seg.subst)
            raw = words(one.strip())
            ws = program_words(raw, one.prose)
            if raw:
                yield one, raw, ws
            inner = nested_script(ws) if ws and len(shell) < NESTED_DEPTH else None
            if inner:
                asis = "'%s'" % inner in text  # in single quotes: no variable of it is expanded before that shell runs
                for item in seg_words(inner, one.scope + ("sh%d.%d" % (n, k),), shell + ((n, k, asis),)):
                    yield item


def word_lists(command):
    """(raw words, program words) for each simple command, a nested shell's script included."""
    for _seg, raw, ws in seg_words(command):
        if ws:
            yield raw, ws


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
BUILTIN_RM = "built-in: rm -r on a bare $VAR path (write ${VAR:?} there)"
BUILTIN_FIND = "built-in: find deleting under a bare $VAR path (write ${VAR:?} there)"
BUILTIN_CD_RM = "built-in: deleting everything here after cd to a bare $VAR (write ${VAR:?} in the cd)"
BUILTIN_XARGS_RM = "built-in: a bare $VAR path piped to rm -r (write ${VAR:?} there)"
ALL_HERE = ("*", "./*", ".", "./")
CHECKED_VAR = re.compile(r"\$\{[A-Za-z_][A-Za-z0-9_]*:\?[^}]*\}")
FIND_FILTER = re.compile(r"^-(?:i?(?:name|path|regex|wholename|lname)|[acm](?:time|min)|newer.*|size|empty|user|perm)$")
FIND_FLAG = re.compile(r"^-(?:[HLPEXdsx]+|O[0-9])$")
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


def rm_args(ws):
    """(recursive?, operands) of an rm's words."""
    opts, ops, end = [], [], False
    for a in ws[1:]:
        if not end and a == "--":
            end = True
        elif not end and a.startswith("-") and a != "-":
            opts.append(a)
        else:
            ops.append(a)
    return any(o == "--recursive" or (not o.startswith("--") and re.search(r"[rR]", o[1:])) for o in opts), ops


def find_args(ws):
    """(deletes?, start paths) of a find's words."""
    paths = []
    for a in ws[1:]:
        if not paths and FIND_FLAG.match(a):
            continue
        if a[:1] in ("-", "!", "\\"):
            break
        paths.append(a)
    return "-delete" in ws or any(a in ("-exec", "-execdir") and os.path.basename(b) == "rm"
                                  for a, b in zip(ws, ws[1:])), paths


def bare_hit(rule, ws, safe):
    """`rule` naming the bare variables in `ws` as they should be written, or None. `safe`: loop variables that can't be
    empty. Never a whole path: the words here have lost their quotes and substitutions, so one could name a parent."""
    names = [m.group(0).strip("${}") for w in ws for m in BARE_VAR.finditer(w)]
    names = [n for n in dict.fromkeys(names) if n not in safe]
    return rule.replace("${VAR:?}", " and ".join("${%s:?}" % n for n in names)) if names else None


# commands that set a variable their words name, and commands that run text or a file in this shell
SETTERS = {"read", "sysread", "mapfile", "readarray", "unset", "local", "declare", "typeset", "export", "readonly", "private",
           "integer", "float", "getopts", "vared", "zparseopts"}
RUNS_TEXT = {"eval", ".", "source", "trap"}
# programs, and builtins like them: whatever their words say, they set no variable of the shell
SETS_NOTHING = set("""[ [[ awk basename bun bunx cargo cat chmod chown cmp cp curl cut date dd df diff dirname docker du echo egrep fgrep file
    find gh git go grep gzip head jq kill kubectl ln ls make md5 mkdir mktemp mv node npm npx open pip pip3 pnpm printf ps pwd
    python python3 readlink realpath rg rm rmdir rsync sed seq sha256sum shasum sleep sort ssh stat tail tar tee test tmux touch tr uniq
    unzip uv uvx wc xargs yarn yq zip""".split())
# with one of these in the command, something before a loop can change its variable inside it
REACHES_IN = re.compile(r"\(\s*\)|(?<![\w./-])(?:function|trap|alias|declare|typeset|local)(?![\w./-])")
# a trap that waits for the end or a stop signal, over text that names no command which sets a variable
END_TRAP = {"EXIT", "0", "INT", "TERM", "HUP", "QUIT", "SIGINT", "SIGTERM", "SIGHUP", "SIGQUIT"}
SETS_WORD = re.compile(r"(?<![\w./-])(?:%s|printf|print|wait|set)(?![\w./-])|(?:^|[\s;&|(])\.\s|^\s*\$" % "|".join(
    sorted(SETTERS | {"eval", "source", "trap", "alias"})))
# names the shell itself sets
SHELL_VARS = re.compile(r"(?:_|BASH\w*|COMP_\w+|COMPREPLY|COMPSTATE|EPOCH(?:SECONDS|REALTIME)|HISTCMD|OPTARG|OPTIND|ZSH_\w+|RANDOM|SRANDOM|"
                        r"SECONDS|LINENO|REPLY|IFS|PWD|OLDPWD|PPID|UID|EUID|GROUPS|DIRSTACK|PIPESTATUS|FUNCNAME|MAPFILE|COPROC|"
                        r"TTYIDLE|ERRNO|status|pipestatus|argv|options|reply|signals|watch|aliases|functions|commands|"
                        r"parameters|dirstack|history)$")
PROMPT_VARS = re.compile(r"(?i:histchars|prompt\w*|ps[1-4])$")
MATCH_VARS = re.compile(r"(?i:match|mbegin|mend)$")  # and these only by a match
MATCHES = re.compile(r"=~|-(?:regex|pcre)-match|\(#")
TIED = re.compile(r"(?i:path|cdpath|fpath|manpath|mailpath|module_path|psvar|fignore)$")  # in zsh, PATH and path are one


class Loops:
    """The loop variables that can't be empty at each command. One counts only between the `do` and `done` of its own
    `for` over literal words, in the same shell, and only when nothing in that loop could change it: its name is
    nowhere else than in `$name`, in the words of a plain program (SETS_NOTHING) and in such a `for`, and no command
    there sets a variable whose name isn't written out or runs other text. `for` sets it again on every pass, so what
    came before doesn't matter, except with REACHES_IN: then the whole command has to be like that. In a heredoc body
    no loop variable counts."""

    def __init__(self, command, items):
        self.safe = [set() for _ in items]
        if any(seg.prose and not seg.body for seg, _raw, _ws in items):
            return
        self.command, self.items, self.open_, self.whole = command or "", items, {}, {}
        self.reaches_in = REACHES_IN.search(self.command)
        # a function or an alias can have the name of a program
        self.programs = SETS_NOTHING - {n for m in re.findall(r"((?<![\w.-])[\w.-]+|\[)\s*\(\s*\)|\bfunction\s+([\w.-]+)", self.command) for n in m}
        if re.search(r"\balias\b", self.command):
            self.programs = frozenset()
        self.heads = {n: ws[1] for n, (seg, _raw, ws) in enumerate(items) if ws and ws[0] == "for" and self.reads(seg)
                      and self.literal(seg) and self.then_do(n)}
        heads, loops = {}, []  # the `for` each scope has just read, and the loops open now: [scope, shell, variable, start]
        for n, (seg, raw, ws) in enumerate(items):
            if not self.reads(seg):
                continue
            head = heads.pop(seg.scope, None)
            for w in raw:
                if w == "do":
                    loops.append((seg.scope, seg.shell) + (head or (None, n)))
                elif w not in SHELL_WORDS and w != "time":
                    break
            if raw[0] == "done":
                if loops and loops[-1][0] == seg.scope:
                    self.close(loops.pop(), n)
                else:
                    loops = []
            if n in self.heads:
                heads[seg.scope] = (self.heads[n], n + 1)

    def close(self, loop, end):
        """Trust the variable of a loop that ends at item `end`. Its first items can be the substitutions of the command
        that holds the `do`, which are read before it."""
        scope, shell, var, start = loop
        if var is None or not re.fullmatch(r"[A-Za-z_]\w*", var):
            return
        if SHELL_VARS.match(var) or PROMPT_VARS.match(var) or MATCH_VARS.match(var) and MATCHES.search(self.command):
            return
        if self.reaches_in:
            if (var, shell) not in self.whole:
                self.whole[var, shell] = self.changed(var, shell, 0, len(self.items))
            changed = self.whole[var, shell]
        else:
            changed = self.changed(var, shell, start, end)
        for n in range(start, end) if not changed else ():
            seg = self.items[n][0]
            if seg.shell == shell and not seg.body and seg.scope[:len(scope)] == scope:
                self.safe[n].add(var)

    def changed(self, var, shell, start, end):
        """Could a command from item `start` to `end` change `var`?"""
        case = re.I if TIED.match(var) else 0
        inside = re.compile(r"\$\{%s:{0,2}=|\$%s(?:\[|:[A-Za-z])" % (var, var), case)
        named = re.compile(r"(?<![\w$/.{-])%s(?![\w/.-])|" % var + inside.pattern, case)
        for n in range(start, end):
            seg, raw, ws = self.items[n]
            if not self.reads(seg) or seg.shell != shell[:len(seg.shell)] or self.heads.get(n) == var:
                continue
            if seg.shell != shell:  # around a `bash -c` only an exported function counts, around an `eval` everything
                if any(w == "eval" or w in ("export", "declare", "typeset") and re.search(r"\s-\w*[fF]", seg) for w in raw):
                    return True
                continue
            if n not in self.open_:
                self.open_[n] = self.sets_any(seg, raw, ws)
            if self.open_[n]:
                return True
            if not case and var not in seg and "\\\n" not in seg and var not in "".join(raw):
                continue
            text = joined(seg)
            if self.no_setter(ws):
                if inside.search(text):
                    return True
                continue
            if any(os.path.basename(w) in SETTERS or w in ("printf", "print", "wait") for w in raw) and any(
                    w[:1] == "-" and len(w) > 2 and w.endswith(var) for w in raw):  # `printf -vd`
                return True
            if named.search(text) or named.search(" ".join(w for w in raw if "$" not in w)):
                return True
        return False

    @staticmethod
    def reads(seg):
        return not (seg.body or seg.prose or seg.sep == "{}") and all(asis for _n, _k, asis in seg.shell)

    def no_setter(self, ws):
        """A program, or a `printf` that starts with its text (`-v` sets a variable)."""
        return bool(ws) and ws[0] in self.programs and not (ws[0] == "printf" and (
            len(ws) < 2 or re.match(r"$|[-$`{]|\d*[<>]", ws[1])))

    def sets_any(self, seg, raw, ws):
        """Could this command set a variable that it doesn't name?"""
        if "${(" in seg or "::=" in seg:
            return True
        if self.no_setter(ws):
            return False
        raw = words(joined(marked(seg)))
        if ws and ws[0] == "trap" and len(ws) > 2 and END_TRAP.issuperset(ws[2:]) and not SETS_WORD.search(ws[1]):
            return False
        if ws and ws[0] in RUNS_TEXT or any(w in RUNS_TEXT and w != "." for w in raw):
            return True
        at = next((k for k, w in enumerate(raw) if os.path.basename(w) in SETTERS or w in ("printf", "print", "wait", "set")), None)
        if at is None:
            return False
        name, rest = os.path.basename(raw[at]), raw[at + 1:]
        if name not in SETTERS and not any(re.match(r"-\w*%s" % {"printf": "v", "print": "v", "wait": "p", "set": "A"}[name], w) for w in rest):
            return False
        if name in ("export", "declare", "typeset", "local") and any(re.match(r"-\w*f", w) for w in rest):
            return True  # a function that another shell gets
        skip = False
        for w in rest:
            if skip:
                skip = False
                continue
            skip = bool(re.match(r"[^\s<>]*[<>]+&?$", w)) or name == "read" and w[:1] == "-" and w[-1:] == "d"  # a file, a delimiter
            w = re.split("[<>]", w)[0].split("=")[0]
            if re.search(r"[$`{*?\\%s]" % TAKEN_OUT, w) and not re.search(r"\s", w):
                return True  # `read "$1"`, `export $(cat env)`
        return False

    def then_do(self, n):
        """Does the list end where the text says so, right before the `do`? A brace group or a substitution cuts it, and
        so does a `(`, but for zsh's `*(/N)`: such letters only choose among the files."""
        seg = self.items[n][0]
        same = len(seg.scope)
        after = next((x for x in self.items[n + 1:] if x[0].sep != "{}" and (
            x[0].scope == seg.scope or x[0].sep == "(" and not re.match(r"[/.@*DN]+$", x[0]) and x[0].scope[same:][:1] and x[0].scope[same][0] == "(")), None)
        return bool(after and after[0].sep in (";", "\n") and after[1][0] == "do")

    @staticmethod
    def literal(seg):
        """Is this a `for X in` over words that are never empty?"""
        ws = program_words(words(joined(seg)), False)
        return len(ws) > 3 and ws[2] == "in" and not seg.subst and all(
            "$" not in CHECKED_VAR.sub("x", w) and Loops.never_empty(w) for w in ws[3:])

    @staticmethod
    def never_empty(w):
        """`x{,.bak}` always has the x; `{,x}` can be empty."""
        if not re.search(r"\{,|,,|,\}", w):
            return bool(w) and w == w.strip()
        return bool(re.sub(r"\{.*\}", "", w))


TAKEN_OUT = "\x01"


def marked(seg):
    """The text with TAKEN_OUT in the place of each substitution."""
    ends = (0,) + seg.subst + (len(seg),)
    return TAKEN_OUT.join(seg[a:b] for a, b in zip(ends, ends[1:]))


def joined(seg):
    """The text with its continued lines joined, as the shell reads it."""
    return seg.replace("\\\n", "")


def shell_hit(role, command):
    """The first built-in check one shell command fails, or None. Two of them rest on an earlier command of the same
    shell: a cd to a bare $VAR (zsh stays where it is when the value is empty), and a pipe that carries one."""
    items = list(seg_words(command))
    cds, pipes, loops = {}, {}, Loops(command, items)
    for (seg, raw, ws), safe in zip(items, loops.safe):
        if not ws:
            continue
        hit = builtin_hit(role, raw, ws, safe)
        if hit:
            return hit
        around = [seg.scope[:n] for n in range(len(seg.scope), -1, -1)]
        piped = next((pipes[x] for x in around if x in pipes), None) if seg.sep == "|" else None
        loose = next((cds[x] for x in around if x in cds), None)
        if ws[0] == "rm" and rm_args(ws)[0]:
            if loose and any(o in ALL_HERE for o in rm_args(ws)[1]):
                return loose
            if piped and any(os.path.basename(w) == "xargs" for w in raw):
                return piped
        elif ws[0] == "find":
            deletes, paths = find_args(ws)
            if loose and deletes and all(p in ALL_HERE for p in paths) and not any(FIND_FILTER.match(w) for w in ws):
                return loose
            piped = bare_hit(BUILTIN_XARGS_RM, paths, safe)
        elif ws[0] in ("echo", "printf"):
            piped = bare_hit(BUILTIN_XARGS_RM, ws[1:], safe)
        elif ws[0] == "cd" and not seg.prose:
            loose = bare_hit(BUILTIN_CD_RM, ws[1:], safe)
            if loose or seg.sep != "{}":
                cds[seg.scope] = loose
        if piped or seg.sep != "{}":
            pipes[seg.scope] = piped
    return None


def lane_hit(command):
    """shell_hit for a session that has no role (`hook lane`, lib/fleet_rm_dialog_gate.py): the deletes and the tmux
    kill. The sign-in check belongs to the role guards."""
    return shell_hit("auth", command)


def builtin_hit(role, raw, ws, safe=frozenset()):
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
        recursive, ops = rm_args(ws)
        return bare_hit(BUILTIN_RM, ops, safe) if recursive else None
    if ws[0] == "find":
        deletes, paths = find_args(ws)
        return bare_hit(BUILTIN_FIND, paths, safe) if deletes else None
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
        hit = shell_hit(role, command)
        if hit:
            return hit
        if role == "worker" and notes is not None:  # hook() and `match`: for Claude and Codex lanes
            import fleet_pr_merge_check
            why, note = fleet_pr_merge_check.look(command or "", cwd)
            if note:
                notes.append(note)
            return why
    return None


def call_rule(role, tool, command, tool_input=None, cwd=None, notes=None):
    """decide() for one tool call, control characters in its shell command normalized before matching."""
    texts = readings(command) if isinstance(command, str) else [command]
    return next(filter(None, (decide(role, tool, t, tool_input, cwd, notes) for t in texts)), None)


def lane_refusal(command):
    """The text a lane's session without a role gets for a command lane_hit refuses, or None."""
    rule = next(filter(None, map(lane_hit, readings(command))), None)
    return rule and "every fleet lane denies this (%s in lib/fleet_role_guard.py)" % rule


def deny(why):
    """Print the deny decision with its reason; nothing without one."""
    if why:
        print(json.dumps({"hookSpecificOutput": {
            "hookEventName": "PreToolUse", "permissionDecision": "deny", "permissionDecisionReason": why}}))
    return 0


def answer(role, rule):
    """The deny decision for a role's rule that hit."""
    where = "lib/fleet_role_guard.py" if rule and rule.startswith("built-in:") else "roles/%s.guard.json" % role
    return deny(rule and "fleet role %s denies this (%s in %s)" % (role, rule, where))


def hook(role):
    if role != "lane":
        import fleet_bash_check
        if fleet_bash_check.joined():  # issue #1183: this process also answers for the plugin's rm-dialog gate
            return fleet_bash_check.hook(lambda: role_hook(role))
    return role_hook(role)


def role_hook(role):
    try:
        call = json.load(sys.stdin)
    except ValueError:
        return 0
    tool = call.get("tool_name") or ""
    tool_input = call.get("tool_input") if isinstance(call.get("tool_input"), dict) else {}
    command = tool_input.get("command") if tool == "Bash" else None
    if role == "lane":
        off = os.environ.get("FLEET_RM_DIALOG_GATE", "").lower() == "off"  # the switch a Claude session's check has
        return deny(lane_refusal(command) if isinstance(command, str) and not off else None)
    notes = []
    rule = call_rule(role, tool, command, tool_input, call.get("cwd") if isinstance(call.get("cwd"), str) else None, notes)
    if notes and not rule:
        print(json.dumps({"systemMessage": "fleet: " + "; ".join(dict.fromkeys(notes))}))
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
        return answer(role, call_rule(role, "Bash", command) if command is not None else None)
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
        rule = call_rule(a[1], a[2], a[3] if len(a) == 4 else None, notes=[])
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

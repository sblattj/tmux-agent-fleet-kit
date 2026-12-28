#!/usr/bin/env python3
"""fleet rm-dialog gate: a PreToolUse(Bash) hook that denies the command shapes that raise Claude Code's
dangerous-removal approval dialog, with a rewrite the dialog does not fire on.

Why: in bypass mode Claude Code still stops a Bash call on a removal it cannot resolve statically, and asks
"Do you want to proceed?". An unattended lane waits there: two minutes when the auto-block is on, forever when
CLAUDE_CODE_DISABLE_DANGEROUS_RM_TIMEOUT is set (Claude Code 2.1.337 sets the auto-block's `enabled` to false
then). A deny from this hook comes back to the model at once, with the rewrite, so the lane keeps going.

Shapes, each PROVEN live against Claude Code 2.1.337 (bypass mode, with and without
CLAUDE_CODE_EVEN_MORE_DANGEROUSLY_SKIP_PERMISSIONS, with and without a project deny rule: the dialog fired in all):
  D1 SUBST  rm/rmdir whose argument holds a command substitution, $(...) or `...`, quoted or not
            ("Dangerous rm operation on statically-unresolvable target: command substitution output").
            Rewrite: d=$(...); rm -rf "${d:?}"            (ran with no dialog)
  D2 EMPTY  rm/rmdir whose argument holds an unguarded $VAR or ${VAR} that the command never assigns and that is
            not set in the environment, where an empty value leaves the root, a top-level path, or a path ending
            in / ("Dangerous rm operation on possibly-empty variable path"; Claude Code's check "does not fire on a
            target that cannot expand to the filesystem root", so $UNSET/tmp/x/y passes).
            Rewrite: "${VAR:?}"                            (ran with no dialog)
  D3 ZSHFLAG a zsh parameter flag, ${(P)v} ${(f)x} ..., anywhere in the command, rm or not ("can't be sure it read
            this command the way the shell will, so it can't rule out a dangerous removal").
            Rewrite: plain POSIX expansion; printenv "$v" for an indirect env read (ran with no dialog)
Not denied (ran with no dialog): $D/a after D=..., for-loop variables, "${S:?}/${k:?}", d=$(...) then "${d:?}",
xargs rm, find -exec rm, zsh glob qualifiers, $=x, and anything inside single quotes, comments or heredoc bodies.

In a lane (FLEET_NAME set) it also answers fleet_role_guard's built-in checks: a delete on a bare variable and a bare
tmux kill-server or kill-session. The lane itself has them from the hook in its --settings, but a Claude session the
lane or a helper starts gets no --settings, only the plugin's hooks. Outside a lane only the shapes above are denied.

It only ever answers "deny" or stays silent: a hook "ask" would turn the dangerous-rm waiver off (#88). Issue #373.
Fails open: any error inside the hook prints nothing and exits 0. Kill switch: FLEET_RM_DIALOG_GATE=off.

  fleet_rm_dialog_gate.py hook          read the PreToolUse JSON on stdin, print a deny decision or nothing; exit 0
  fleet_rm_dialog_gate.py check CMD     print "deny D<n>: <reason>" or "allow" for one command (tests, debugging)
"""
import json
import os
import re
import sys
sys.path += {os.path.dirname(os.path.realpath(__file__))}.difference(sys.path)  # this file may be loaded on its own
import fleet_state_guard  # noqa: E402,F401  only the installed kit uses the real records

PREFIXES = {"sudo", "command", "builtin", "exec", "nice", "nohup", "time", "noglob", "doas"}
ASSIGN = re.compile(r"^([A-Za-z_][A-Za-z0-9_]*)\+?=")
ZSHFLAG = re.compile(r"\$\{\([^)]*\)")
VARREF = re.compile(r"\$(?:\{([A-Za-z_][A-Za-z0-9_]*)([^}]*)\}|([A-Za-z_][A-Za-z0-9_]*))")
EMPTY_TOP = re.compile(r"^/*[^/]*/*\**$")  # '', /, /*, /top, top: what an empty variable may leave behind
HEREDOC = re.compile(r"<<-?\s*(['\"]?)([A-Za-z_][A-Za-z0-9_]*)\1")


def strip_heredocs(cmd):
    """Drop heredoc bodies: their text is data, not shell the parser reads as commands."""
    out, lines, i = [], cmd.split("\n"), 0
    while i < len(lines):
        line = lines[i]
        out.append(line)
        tags = [m.group(2) for m in HEREDOC.finditer(line)]
        i += 1
        for tag in tags:
            while i < len(lines) and lines[i].strip() != tag:
                i += 1
            i += 1
    return "\n".join(out)


def scan(cmd):
    """Split into simple commands; each is a list of words, each word a list of (text, quote) pieces where quote is
    '' (bare), '"' or "'". Separators: ; & | && || newline ( ) { }. A $(...) or `...` stays inside its word."""
    cmds, words, word, piece, i, n = [], [], [], "", 0, len(cmd)

    def end_piece(q=""):
        nonlocal piece
        if piece:
            word.append((piece, q))
        piece = ""

    def end_word():
        nonlocal word
        end_piece()
        if word:
            words.append(word)
        word = []

    def end_cmd():
        nonlocal words
        end_word()
        if words:
            cmds.append(words)
        words = []

    while i < n:
        c = cmd[i]
        if c == "\\" and i + 1 < n:
            piece += cmd[i:i + 2]
            i += 2
        elif c == "'":
            end_piece()
            j = cmd.find("'", i + 1)
            j = n if j < 0 else j
            word.append((cmd[i + 1:j], "'"))
            i = j + 1
        elif c == '"':
            end_piece()
            j, buf = i + 1, ""
            while j < n and cmd[j] != '"':
                if cmd[j] == "\\" and j + 1 < n:
                    buf += cmd[j:j + 2]
                    j += 2
                    continue
                if cmd.startswith("$(", j):
                    k = match_paren(cmd, j + 1)
                    buf += cmd[j:k + 1]
                    j = k + 1
                    continue
                buf += cmd[j]
                j += 1
            word.append((buf, '"'))
            i = j + 1
        elif cmd.startswith("${", i):
            j = cmd.find("}", i + 2)
            j = n - 1 if j < 0 else j
            piece += cmd[i:j + 1]
            i = j + 1
        elif cmd.startswith("$(", i):
            k = match_paren(cmd, i + 1)
            piece += cmd[i:k + 1]
            i = k + 1
        elif c == "`":
            j = cmd.find("`", i + 1)
            j = n - 1 if j < 0 else j
            piece += cmd[i:j + 1]
            i = j + 1
        elif c == "#" and not piece and not word:
            j = cmd.find("\n", i)
            i = n if j < 0 else j
        elif c in " \t":
            end_word()
            i += 1
        elif c in ";&|\n()" or c in "{}" and not piece and not word and (i + 1 >= n or cmd[i + 1] in " \t\n;"):
            end_cmd()
            i += 1
        else:
            piece += c
            i += 1
    end_cmd()
    return cmds


def match_paren(s, i):
    """Index of the ) closing the ( at s[i], skipping quotes; len(s)-1 when unclosed."""
    depth, j = 0, i
    while j < len(s):
        c = s[j]
        if c == "'":
            k = s.find("'", j + 1)
            j = len(s) if k < 0 else k + 1
            continue
        if c == "\\":
            j += 2
            continue
        if c == "(":
            depth += 1
        elif c == ")":
            depth -= 1
            if depth == 0:
                return j
        j += 1
    return len(s) - 1


def text(word, live_only=False):
    return "".join(t for t, q in word if not (live_only and q == "'"))


def program(words):
    """(index of the program word, its basename), skipping VAR=value words, env and wrapper prefixes."""
    i = 0
    while i < len(words):
        w = text(words[i])
        if ASSIGN.match(w):
            i += 1
            continue
        base = w.rsplit("/", 1)[-1]
        if base in PREFIXES:
            i += 1
            continue
        if base == "env":
            i += 1
            while i < len(words) and (text(words[i]).startswith("-") or ASSIGN.match(text(words[i]))):
                i += 2 if text(words[i]) in ("-u", "--unset") else 1
            continue
        return i, base
    return None, ""


def assigned_names(words):
    names = set()
    idx, prog = program(words)
    for w in words[:idx if idx is not None else len(words)]:
        m = ASSIGN.match(text(w))
        if m:
            names.add(m.group(1))
    if prog in ("export", "local", "declare", "typeset", "readonly", "integer", "read", "for", "select", "getopts"):
        for w in words[idx + 1:]:
            t = text(w)
            m = ASSIGN.match(t)
            if m:
                names.add(m.group(1))
            elif re.match(r"^[A-Za-z_][A-Za-z0-9_]*$", t):
                names.add(t)
                if prog in ("for", "select"):
                    break
    return names


def verdict(cmd, env=None):
    """None, or (rule, reason) for the first shape that raises the dialog."""
    env = os.environ if env is None else env
    body = strip_heredocs(cmd)
    cmds = scan(body)
    for words in cmds:
        for w in words:
            live = text(w, live_only=True)
            m = ZSHFLAG.search(live)
            if m:
                return ("D3", "zsh parameter flag `%s...}` in `%s`. Claude Code can't parse zsh flags, so it can't rule "
                        "out a dangerous removal and stops on an approval dialog. Rewrite with plain POSIX expansion "
                        "(for an indirect env read: printenv \"$v\"; for split lines: a while read loop)."
                        % (m.group(0), live))
    seen = set()
    for words in cmds:
        idx, prog = program(words)
        if prog in ("rm", "rmdir", "unlink"):
            for w in words[idx + 1:]:
                live = text(w, live_only=True)
                if "$(" in live or "`" in live:
                    return ("D1", "`%s` removes the output of a command substitution (`%s`). Claude Code can't resolve "
                            "it statically and stops on an approval dialog. Rewrite: capture it first, then remove a "
                            "guarded variable: d=$(...); %s -rf \"${d:?}\"" % (prog, live, prog))
                unknown = []

                def sub(m):
                    name, tail = m.group(1) or m.group(3), m.group(2) or ""
                    if tail[:2] == ":?" or tail[:1] == "?" or name in seen or env.get(name):
                        return "X"
                    if tail[:2] in (":-", ":=") and len(tail) > 2 or tail[:1] in ("-", "=") and len(tail) > 1:
                        return "X"
                    unknown.append(name)
                    return ""
                target = VARREF.sub(sub, live)
                if unknown and (EMPTY_TOP.match(target) or target.endswith("/")):
                    shown = VARREF.sub(lambda m: "" if (m.group(1) or m.group(3)) in unknown else m.group(0), live)
                    return ("D2", "`%s %s` on a possibly-empty variable path: $%s is not assigned in this command and "
                            "not set in the environment, and empty it leaves `%s`, so Claude Code stops on an approval "
                            "dialog. Rewrite: \"${%s:?}\" for that variable (e.g. rm -rf \"${S:?}/${k:?}\"), or a "
                            "literal path." % (prog, live, unknown[0], shown or "''", unknown[0]))
        seen |= assigned_names(words)
    return None


def hook(stdin):
    if os.environ.get("FLEET_RM_DIALOG_GATE", "").lower() == "off":
        return ""
    ev = json.loads(stdin or "{}")
    if ev.get("tool_name") != "Bash":
        return ""
    cmd = (ev.get("tool_input") or {}).get("command")
    if not isinstance(cmd, str) or not cmd:
        return ""
    v = verdict(cmd)
    if v:
        why = ("fleet rm-dialog gate %s: %s Send the rewritten command instead; the approval dialog would stall this "
               "unattended session. Off switch: FLEET_RM_DIALOG_GATE=off at launch." % v)
    elif os.environ.get("FLEET_NAME"):
        sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))  # PYTHONSAFEPATH leaves it out
        import fleet_role_guard
        why = fleet_role_guard.lane_refusal(cmd)
        if not why:
            return ""
    else:
        return ""
    return json.dumps({"hookSpecificOutput": {
        "hookEventName": "PreToolUse", "permissionDecision": "deny", "permissionDecisionReason": why}})


def main(argv):
    if len(argv) >= 2 and argv[1] == "check":
        v = verdict(" ".join(argv[2:]) if len(argv) > 2 else sys.stdin.read())
        print("deny %s: %s" % v if v else "allow")
        return 0
    try:
        out = hook(sys.stdin.read())
    except Exception:  # fail open: a broken gate must never block a lane
        return 0
    if out:
        print(out)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))

#!/usr/bin/env python3
"""Was a lane's first prompt ever submitted, and is Claude Code signed in? (issues #1049, #1050)

A Claude Code that was never started shows its first-start screens (theme, then sign-in), and one that was signed out
can show the sign-in screen. A lane started there keeps a live pane, but it never got its first prompt: it is stuck,
not running. fleet ls, fleet desks up, fleet desks status, fleet desk-view and fleet doctor install all ask here.

A lane is stuck when all of this holds:
  - its CLI is claude, in a pane that is still its own;
  - its launch proof never passed (roster launchPending; a proof that passed, or --no-proof, clears it);
  - no fleet command is starting, stopping or reopening it now (its lane lock is free);
  - Claude left no sign of the prompt since: no transcript of a fresh session, no registration of a resumed one. So a
    desk whose prompt went through after the launch stopped waiting counts as running. The lane's own processes say
    which Claude config dir to look in; when they can't be read, the lane is not called stuck, since fleet desks up
    stops a stuck desk.
Other CLIs have their own launch proofs and are never called stuck here.

CLI:
  fleet_first_prompt.py stuck [NAME...]    prints each stuck lane (default: every roster row), one per line
  fleet_first_prompt.py signed-in [BIN]    exit 0 signed in, 1 not signed in, 2 can't tell. Asks `BIN auth status`
                                           (default $FLEET_CLAUDE_BIN, else claude), prints nothing, reads no
                                           token. The credentials a desk never gets are left out of its environment. With
                                           a FLEET_PRELAUNCH_HOOK, which can hand a lane another account, a no is a
                                           can't tell

Env: FLEET_STATE, FLEET_TMUX_SOCKET, FLEET_CLAUDE_HOME, CLAUDE_CONFIG_DIR, FLEET_SIGNED_IN_TIMEOUT (seconds, 20).
Python 3.9+, stdlib only."""
import fcntl
import json
import os
import subprocess
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)
import fleet_name_holder as procs  # noqa: E402
import fleet_pane_owner as panes  # noqa: E402

SIGNED_IN, SIGNED_OUT, CANT_TELL = 0, 1, 2
# what bin/fleet strips from a claude lane (CLAUDE_CRED_STRIP, SERVER_CRED_STRIP): a desk can't use them
NOT_FOR_DESKS = ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "CLAUDE_CODE_OAUTH_TOKEN")


def tree(top, table):
    """top and every process under it."""
    out, todo = set(), [top]
    while todo:
        pid = todo.pop()
        if pid not in out:
            out.add(pid)
            todo += [p for p, parent in table.items() if parent == pid]
    return out


def claude_homes(pids, cli_pid):
    """Every Claude config dir the lane's session can use: this process's, the default one, and those its own processes
    name. None if the recorded CLI cannot show its environment. A wrapper may use another account."""
    homes = {os.environ.get("FLEET_CLAUDE_HOME") or os.environ.get("CLAUDE_CONFIG_DIR"), os.path.expanduser("~/.claude")}
    known = False
    for pid in pids:
        env = dict(kv.split("=", 1) for kv in (procs.procargs(pid) or ((), ()))[1] if "=" in kv)
        if env.get("HOME"):
            if not cli_pid or pid == cli_pid:
                known = True
            homes |= {env.get("CLAUDE_CONFIG_DIR"), os.path.join(env["HOME"], ".claude")}
    return {h for h in homes if h} if known else None


def lifecycle_running(name):
    """A fleet command holds the lane's lock (lib/fleet_move.py lane_lock): a launch still waiting for its proof."""
    try:
        with open(os.path.join(panes.state_dir(), "move-locks", name + ".lock")) as lock:
            fcntl.flock(lock, fcntl.LOCK_SH | fcntl.LOCK_NB)
    except BlockingIOError:
        return True
    except OSError:
        return False
    return False


def prompt_seen(row, pids):
    """Claude's own files show that the session got past its start screens. True too when that can't be told."""
    homes = claude_homes(pids, row.get("pid"))
    if homes is None:
        return True
    for home in homes:
        if not os.path.isabs(home):
            # The launcher changes directory before the hook sets CLAUDE_CONFIG_DIR.
            base = row.get("dir")
            if not isinstance(base, str) or not os.path.isabs(base):
                return True
            home = os.path.join(base, home)
        if not row.get("resumedAt"):
            # glob hides permission and I/O errors. Only a confirmed absence can justify stopping a desk.
            try:
                with os.scandir(os.path.join(home, "projects")) as projects:
                    for project in projects:
                        if not project.is_dir():
                            continue
                        try:
                            os.stat(os.path.join(project.path, str(row["session_id"]) + ".jsonl"))
                        except FileNotFoundError:
                            continue
                        return True
            except FileNotFoundError:
                pass
            except OSError:
                return True
            continue
        # a resumed session has its transcript already, so that proves nothing (#8): Claude's registration does. By any
        # process in the pane, since the row holds the wrapper's pid until the launch has seen Claude's
        for pid in pids:
            try:
                with open(os.path.join(home, "sessions", "%d.json" % pid)) as f:
                    if json.load(f).get("pid") == pid:
                        return True
            except FileNotFoundError:
                continue
            except (OSError, ValueError, AttributeError):
                return True  # unreadable or still being written
    return False


def stuck(roster, snap, names):
    """Those of names whose lane never got its first prompt. The caller has checked that no command is at work on them."""
    out, table = [], None
    for name in names:
        row = roster.get(name)
        if not isinstance(row, dict) or row.get("launchPending") is not True or (row.get("cli") or "claude") != "claude":
            continue
        if row.get("transport") == "acp" or not row.get("pane") or not row.get("session_id"):
            continue
        if panes.state(name, row["pane"], snap, no_dead=True) != panes.OWN:
            continue
        if table is None:
            table = procs.ppid_table(timeout=10, require_success=True)
        # A failed ps or a vanished wrapper can hide a registered child. Never authorize a stop on that evidence.
        root = snap[row["pane"]].pid
        if root not in table:
            continue
        if not prompt_seen(row, tree(root, table)):
            out.append(name)
    return out


def stuck_now(names=None):
    roster = panes._roster()
    if not any(isinstance(r, dict) and r.get("launchPending") is True for r in roster.values()):
        return []  # the usual case: no tmux call
    # the lock first, then the row again: a launch that ends in between has cleared its row by the time it is read
    idle = [n for n in (sorted(roster) if names is None else names) if n in roster and not lifecycle_running(n)]
    try:
        return stuck(panes._roster(), panes.snapshot(), idle)
    except (OSError, subprocess.SubprocessError):  # ps can't answer: nothing is called stuck
        return []


def signed_in(binary=None):
    env = {k: v for k, v in os.environ.items() if k not in NOT_FOR_DESKS}
    try:
        limit = float(os.environ.get("FLEET_SIGNED_IN_TIMEOUT") or 20)
        got = subprocess.run([binary or os.environ.get("FLEET_CLAUDE_BIN") or "claude", "auth", "status"], env=env,
                             stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=limit)
    except (OSError, ValueError, subprocess.SubprocessError):
        return CANT_TELL
    if got.returncode == 0:
        return SIGNED_IN
    try:  # a claude too old for `auth status`, or a broken one, fails too: only its own "no" is a no
        answer = json.loads(got.stdout)
    except ValueError:
        return CANT_TELL
    if os.environ.get("FLEET_PRELAUNCH_HOOK"):
        return CANT_TELL
    return SIGNED_OUT if isinstance(answer, dict) and answer.get("loggedIn") is False else CANT_TELL


def main(argv):
    if argv[:1] == ["still-stuck"] and len(argv) == 4:
        # cmd_stop owns the lock. A different pane or session never inherits a stop.
        _, name, pane, sid = argv
        roster = panes._roster()
        row = roster.get(name) or {}
        if row.get("pane") != pane or row.get("session_id") != sid:
            return 3
        return 0 if name in stuck(roster, panes.snapshot(), [name]) else 3
    if argv[:1] == ["stuck"]:
        for name in stuck_now(argv[1:] or None):
            print(name)
        return 0
    if argv[:1] == ["signed-in"] and len(argv) <= 2:
        return signed_in(argv[1] if len(argv) == 2 else None)
    sys.stderr.write(__doc__ + "\n")
    return 64


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))

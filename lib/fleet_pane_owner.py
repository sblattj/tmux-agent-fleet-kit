#!/usr/bin/env python3
"""Does the tmux pane a roster row records still belong to that lane? (issue #388)

A pane id is unique only within one tmux server's life: after a server restart ids start over, so an old row can
record the id a newer lane (or a plain shell) now holds. Every place that trusts a recorded pane asks here first.

The evidence is the pane's start command. The launcher starts every pane lane, whatever its CLI, desk or split, as
`bash <state>/launch/<NAME>.sh`; tmux keeps that string (#{pane_start_command}) through window renames, splits and
moves. So rows from before this check need no migration.

state(name, pane, snap) is one of
  own      the pane runs this lane's launch script
  other    the pane exists and is something else's (another lane, another fleet, a shell): for this lane it is gone
  gone     tmux answered and has no such pane, or there is no tmux server, or the server has no session (#677), or
           the row has no pane
  unknown  it can't be told (tmux failed, or the start command can't be read)

Reading (ls, tick, the duplicate check, reopen): own and unknown count as alive, so nothing is relaunched on a guess.
Acting (closing a pane, typing into it, splitting it): own only.

CLI (the shell callers, through lib/fleet_pane_owner.sh):
  fleet_pane_owner.py state NAME [PANE]   prints the state; PANE defaults to NAME's roster pane
  fleet_pane_owner.py alive               prints the name of every roster lane whose pane is own or unknown
  fleet_pane_owner.py unknown [NAME...]   what can't be told (issue #677): `tmux` alone when tmux can't answer, else
                                          each NAME (default every roster row with a pane) whose state is unknown
  --no-dead                               a pane kept by remain-on-exit after its process ended counts as gone

Env: FLEET_STATE, FLEET_TMUX_SOCKET. Python 3.9+, stdlib only."""
import collections
import json
import os
import shlex
import subprocess
import sys

OWN, OTHER, GONE, UNKNOWN = "own", "other", "gone", "unknown"
ALIVE = (OWN, UNKNOWN)
FORMAT = "#{pane_id}\t#{pane_dead}\t#{pane_pid}\t#{window_activity}\t#{pane_start_command}"
# a socket that can't be opened for another reason (permission denied, a sandbox) is no answer, not "no server"
NO_SERVER = ("no server running", "no sessions", "(No such file or directory)", "(Connection refused)")

# start is None when tmux gave no start-command field at all; "" is a pane opened with no command (a shell)
Pane = collections.namedtuple("Pane", "dead pid activity start")


def state_dir():
    return os.environ.get("FLEET_STATE") or os.path.join(
        os.environ.get("XDG_STATE_HOME") or os.path.expanduser("~/.local/state"), "fleet")


def parse(out):
    """{pane id: Pane} from list-panes output in FORMAT."""
    snap = {}
    for ln in (out or "").splitlines():
        f = ln.split("\t", 4)
        if not f[0].startswith("%"):
            continue
        f += [None] * (5 - len(f))
        snap[f[0].strip()] = Pane(f[1] == "1", int(f[2]) if (f[2] or "").isdigit() else 0,
                                  int(f[3]) if (f[3] or "").isdigit() else 0, f[4])
    return snap


def tmux_argv(*args):
    """tmux on the fleet's socket. -u: outside tmux and without a UTF-8 locale, tmux prints "_" for each tab, and no pane
    can be read. No locale name exists on every system, so the flag and not LC_ALL."""
    sock = os.environ.get("FLEET_TMUX_SOCKET")
    return ["tmux"] + (["-uL", sock] if sock else ["-u"]) + list(args)


def list_argv():
    """list-panes in FORMAT."""
    return tmux_argv("list-panes", "-a", "-F", FORMAT)


def _tmux(*args):
    """(rc, stdout, stderr) of one tmux call on the fleet's socket; None when tmux can't be run."""
    try:
        # stdin off the caller's tty: tmux checks TERM on a tty stdin and fails under TERM=unknown (#833)
        p = subprocess.run(tmux_argv(*args), stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                           timeout=15)
    except (OSError, subprocess.SubprocessError):
        return None
    return p.returncode, p.stdout.decode("utf-8", "replace"), p.stderr.decode("utf-8", "replace")


def no_session():
    """Issue #677: the server runs and answers, and has no session, so no pane. tmux 3.6b answers list-panes -a there
    with `no current target` (rc 1); list-sessions answers rc 0 with nothing."""
    r = _tmux("list-sessions", "-F", "#{session_id}")
    return r is not None and r[0] == 0 and not r[1].strip()


def snapshot():
    """Every pane of the fleet's tmux server in one call: {} when there is no server or it has no session, None when
    tmux can't answer."""
    r = _tmux("list-panes", "-a", "-F", FORMAT)
    if r is None:
        return None
    rc, out, err = r
    if rc != 0:
        return {} if any(s in err for s in NO_SERVER) or no_session() else None
    # a server with a session always has a pane: no row read means the output can't be read, unless the sessions
    # ended between the two calls
    return parse(out) or ({} if no_session() else None)


def launch_script(start):
    """The <dir>/launch/<NAME>.sh a start command runs, "" when it runs something else, None when it can't be read.
    tmux prints the command quoted (`"bash /s/launch/a.sh"`); a bare one is read too."""
    if start is None:
        return None
    try:
        words = shlex.split(start)
        if len(words) == 1:
            words = shlex.split(words[0])
    except ValueError:
        return None
    if len(words) == 2 and os.path.basename(words[0]) == "bash" and words[1].endswith(".sh") \
            and os.path.basename(os.path.dirname(words[1])) == "launch":
        return words[1]
    return ""


def same_dir(a, b):
    """One directory under two spellings: a symlink, or other letter case on a disk that ignores it."""
    try:
        return os.path.samefile(a, b)
    except OSError:  # one of them doesn't exist
        return os.path.realpath(a) == os.path.realpath(b)


def state(name, pane, snap, state_path=None, no_dead=False):
    if not pane:
        return GONE
    if snap is None:
        return UNKNOWN
    p = snap.get(pane)
    if p is None or (no_dead and p.dead):
        return GONE
    script = launch_script(p.start)
    if script is None:
        return UNKNOWN
    if os.path.basename(script) != "%s.sh" % name:  # the whole file name: never a prefix (a, a-2)
        return OTHER
    theirs = os.path.dirname(script)
    if same_dir(theirs, os.path.join(state_path or state_dir(), "launch")):
        return OWN
    # the right lane name under another state dir: another fleet's, unless that dir can't be seen from here
    return OTHER if os.path.isdir(theirs) else UNKNOWN


def entry_state(name, entry, no_dead=False):
    """state() of a roster row against a fresh snapshot."""
    pane = entry.get("pane") if isinstance(entry, dict) else None
    return state(name, pane, snapshot(), no_dead=no_dead) if pane else GONE


def alive_names(roster, snap, no_dead=False):
    """The names of the rows whose pane reads as alive. snap None (tmux can't answer) is unknown for every pane."""
    return [n for n in sorted(roster) if isinstance(roster[n], dict) and roster[n].get("pane")
            and state(n, roster[n]["pane"], snap, no_dead=no_dead) in ALIVE]


def _roster():
    try:
        with open(os.path.join(state_dir(), "roster.json")) as f:
            r = json.load(f)
        return r if isinstance(r, dict) else {}
    except (OSError, ValueError):
        return {}


def main(argv):
    no_dead = "--no-dead" in argv
    a = [x for x in argv if x != "--no-dead"]
    if a[:1] == ["state"] and len(a) in (2, 3):
        pane = a[2] if len(a) == 3 else (_roster().get(a[1]) or {}).get("pane")
        print(state(a[1], pane, snapshot(), no_dead=no_dead) if pane else GONE)
        return 0
    if a[:1] == ["unknown"]:
        snap, roster = snapshot(), _roster()
        if snap is None:
            print("tmux")
            return 0
        for n in a[1:] or sorted(roster):
            e = roster.get(n)
            if isinstance(e, dict) and e.get("pane") and state(n, e["pane"], snap, no_dead=no_dead) == UNKNOWN:
                print(n)
        return 0
    if a == ["alive"]:
        for n in alive_names(_roster(), snapshot(), no_dead):
            print(n)
        return 0
    sys.stderr.write(__doc__ + "\n")
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))

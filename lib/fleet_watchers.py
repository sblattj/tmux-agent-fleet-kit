#!/usr/bin/env python3
"""fleet watchers (issue #923): status and restart of the kit's two background watchers.

  fleet watchers status                                         each watcher: running or not, its pid, its env
  fleet watchers restart [--dry-run] [account-dialog|desk-layout]   replace the running watcher (both by default)

The account-dialog watcher (lib/fleet_account_dialog.py run) runs in a loop in the `<fleet session>-bg` window
`account-dialog`; the desk-layout watcher (lib/fleet_desk_layout.py watch) runs under tmux run-shell. Both inherit
the env the tmux server had when they started, so one started before issue #875 cleared CLAUDE_CODE_OAUTH_TOKEN from
the server env still carries it. `status` names a static credential in a watcher's env (the name, never the value).

`restart` works like `fleet info-pane --restart`: the account-dialog window's pane is respawned (`respawn-pane -k`)
with a fresh loop, after checking that the pane is in `<session>-bg`, is named account-dialog, runs
fleet_account_dialog.py and is the lock holder's ancestor; with no such pane the holder's pid alone (and its own
until-loop shell) gets SIGTERM and `ensure` starts it again. The desk-layout watcher's pid alone gets SIGTERM; once its
lock is free (FLEET_WATCHER_RESTART_WAIT seconds, default 20) a new one starts. Each line says the old and new pid
holding the lock, and whether the new one's env is clean. Nothing else is touched: not the tmux server, a desk or a
lane. A watcher whose setting is off is left alone (it ends by itself). --dry-run prints the plan and changes nothing.
Any role may run it, like `fleet info-pane --restart`. Exit 1 when a watcher that should run is not running clean.
Python 3.9+ stdlib only.
"""
import argparse
import os
import re
import signal
import subprocess
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)
import fleet_tmux_socket  # noqa: E402

fleet_tmux_socket.ensure()  # before the modules below read FLEET_TMUX_SOCKET
import fleet_account_dialog as ad  # noqa: E402
import fleet_cred_env as cred_env  # noqa: E402
import fleet_desk_divider as divider  # noqa: E402
import fleet_desk_layout as dl  # noqa: E402
import fleet_mesh as mesh  # noqa: E402
import fleet_rows  # noqa: E402
import fleet_table  # noqa: E402

NAMES = ("account-dialog", "desk-layout")
ENV_WORD = re.compile(r"^([A-Z_][A-Z0-9_]*)=")


def wait_s():
    try:
        return max(1.0, float(os.environ.get("FLEET_WATCHER_RESTART_WAIT") or 20))
    except ValueError:
        return 20.0


def until(fn, bound):
    end = time.time() + bound
    while True:
        got = fn()
        if got or time.time() >= end:
            return got
        time.sleep(0.2)


def alive(pid):
    try:
        os.kill(pid, 0)
    except PermissionError:
        return True
    except (OSError, TypeError):
        return False
    return True


def ps_rows():
    """{pid: (ppid, command line)}, {} when ps does not answer."""
    try:
        out = fleet_rows.run(["ps", "-axww", "-o", "pid=,ppid=,command="], capture_output=True, timeout=10,
                             stdin=subprocess.DEVNULL).stdout
    except (OSError, subprocess.SubprocessError):
        return {}
    rows = {}
    for line in fleet_rows.split(out):
        r = line.split(None, 2)
        if len(r) == 3 and r[0].isdigit() and r[1].isdigit():
            rows[int(r[0])] = (int(r[1]), r[2])
    return rows


def env_names(pid):
    """The env var names ps shows for PID (no values kept), or None when ps shows none (macOS hides some)."""
    try:
        out = subprocess.run(["ps", "eww", "-o", "command=", "-p", str(pid)], capture_output=True, text=True,
                             errors="replace", timeout=10, stdin=subprocess.DEVNULL).stdout
    except (OSError, subprocess.SubprocessError):
        return None
    names = {m.group(1) for m in (ENV_WORD.match(w) for w in out.split()) if m}
    return names if "FLEET_STATE" in names else None  # both watchers get FLEET_STATE at start: the control


def env_word(pid):
    names = env_names(pid)
    if names is None:
        return "env not shown by ps"
    held = cred_env.carried(names)
    return ("env carries " + " ".join(held)) if held else "env clean"


def clean(pid):
    names = env_names(pid)
    return names is not None and not cred_env.carried(names)


# account-dialog

def ad_pid_file():
    """The live pid in run.pid that runs fleet_account_dialog.py run, or None. Reads no lock: a poll that takes
    run.lock for an instant could make a starting watcher give up ("another watcher already runs")."""
    try:
        with open(os.path.join(ad._dir(), "run.pid")) as f:
            pid = int(f.read().strip())
    except (OSError, ValueError):
        return None
    w = ps_rows().get(pid, (0, ""))[1].split()
    return pid if any(x.endswith("fleet_account_dialog.py") for x in w) and "run" in w else None


def ad_wanted():
    return bool(ad.watches_on() or fleet_table.pending())


def ad_pane(pid):
    """The `<session>-bg` window account-dialog pane whose process is PID's ancestor, or None."""
    if not pid:
        return None
    try:
        out = fleet_rows.run(mesh._tmux_argv("list-panes", "-a", "-F",
                                             "#{session_name}\t#{window_name}\t#{pane_id}\t#{pane_pid}\t"
                                             "#{pane_start_command}"), capture_output=True, timeout=15, stdin=subprocess.DEVNULL).stdout
    except (OSError, subprocess.SubprocessError):
        return None
    rows = ps_rows()
    up, p = set(), pid
    for _ in range(6):
        p = rows.get(p, (None,))[0]
        if not p or p <= 1:
            break
        up.add(p)
    for line in fleet_rows.split(out):
        f = line.split("\t", 4)
        if len(f) == 5 and f[0] == ad.bg_session() and f[1] == ad.FROM and "fleet_account_dialog.py" in f[4] \
                and f[3].isdigit() and int(f[3]) in up:
            return f[2]
    return None


def ad_loop_parent(pid):
    """PID's parent when it is the watcher's own until-loop shell, else None."""
    rows = ps_rows()
    pp = rows.get(pid, (None,))[0]
    cmd = rows.get(pp, (0, ""))[1]
    return pp if pp and pp > 1 and "until " in cmd and "fleet_account_dialog.py" in cmd else None


def restart_ad(dry, say):
    old = ad.holder()
    if not ad_wanted():
        say("account-dialog: the setting is off; nothing to restart" + (
            " (pid %d ends by itself)" % old if old else ""))
        return True
    pane = ad_pane(old) if old else None
    if dry:
        if not old:
            say("would start account-dialog (not running)")
        elif pane:
            say("would restart account-dialog pid %d: respawn pane %s in %s (%s)" % (old, pane, ad.bg_session(),
                                                                                    env_word(old)))
        else:
            say("would restart account-dialog pid %d: signal it, then start it (%s)" % (old, env_word(old)))
        return True
    if pane:
        ok, err = mesh._run(mesh._tmux_argv("respawn-pane", "-k", "-t", pane, ad.watcher_command()))
        if not ok:
            say("FAIL account-dialog: respawn pane %s: %s" % (pane, err))
            return False
    elif old:
        for p in (ad_loop_parent(old), old):  # the loop first, so it does not start the old env again
            if p:
                os.kill(p, signal.SIGTERM)
        if not until(lambda: not alive(old), wait_s()):
            say("FAIL account-dialog: pid %d still holds the lock after %ds" % (old, wait_s()))
            return False
        say(ad.ensure())
    else:
        say(ad.ensure())
    new = until(lambda: (lambda p: p if p and p != old else None)(ad_pid_file()), wait_s())
    if not new:
        say("FAIL account-dialog: no watcher holds the lock %ds after the restart" % wait_s())
        return False
    say(("account-dialog restarted: pid %d -> pid %d (%s%s)" % (
        old, new, env_word(new), "; pane %s respawned" % pane if pane else "")) if old else
        "account-dialog started: pid %d (%s)" % (new, env_word(new)))
    return clean(new)


# desk-layout

def dl_target():
    """(session id, adaptive layout on, server pid), or None with no fleet session."""
    session = os.environ.get("FLEET_TMUX_SESSION") or "fleet"
    try:
        target = dl.fmt("=" + session + ":", "#{session_id}")
        if not target.startswith("$"):
            return None
        return target, dl.option(target, dl.ENABLED) == "1", dl.fmt(target, "#{pid}")
    except (OSError, subprocess.SubprocessError):
        return None


def dl_holder(target, server, lock=True):
    """The desk-layout watcher of TARGET on this server: the pid file's when it runs that, else found by argv. LOCK
    False skips the lock check (a poll must not take the lock a starting watcher tries once)."""
    if lock and not dl.watcher_running():
        return None
    rows = ps_rows()

    def is_watcher(pid):
        w = rows.get(pid, (0, ""))[1].split()
        return any(x.endswith("fleet_desk_layout.py") for x in w) and "watch" in w and target in w and server in w \
            and not os.path.basename(w[0]).endswith("sh")
    try:
        with open(os.path.join(mesh.state_dir(), dl.WATCH_PID)) as f:
            pid = int(f.read().strip())
        if is_watcher(pid):
            return pid
    except (OSError, ValueError):
        pass
    found = [p for p in rows if is_watcher(p)]  # a watcher from before the pid file (#923)
    return found[0] if len(found) == 1 else None


def restart_dl(dry, say):
    t = dl_target()
    if not t:
        say("desk-layout: no tmux session %s; nothing to restart" % (os.environ.get("FLEET_TMUX_SESSION") or "fleet"))
        return True
    target, on, server = t
    old = dl_holder(target, server)
    if not on:
        say("desk-layout: the adaptive layout is off; nothing to restart" + (
            " (pid %d ends by itself)" % old if old else ""))
        if divider.load()[0]:  # its stand-in, which keeps the desks' divider over a resize (#1233)
            if dry:
                say("would restart the divider watcher")
            elif not divider.restart(target):
                say("FAIL desk-layout: the old divider watcher still runs")
                return False
            else:
                say("divider watcher restarted")
        return True
    if dl.watcher_running() and not old:
        say("FAIL desk-layout: the watcher lock is held, but not by a watcher of session %s found by ps" % target)
        return False
    if dry:
        say(("would restart desk-layout pid %d: signal it, then start it (%s)" % (old, env_word(old))) if old else
            "would start desk-layout (not running)")
        return True
    if old:
        os.kill(old, signal.SIGTERM)
        if not until(lambda: not alive(old), wait_s()):
            say("FAIL desk-layout: pid %d still holds the lock after %ds" % (old, wait_s()))
            return False
    dl.ensure_watcher(target)
    new = until(lambda: (lambda p: p if p and p != old else None)(dl_holder(target, server, lock=False)), wait_s())
    if not new:
        say("FAIL desk-layout: no watcher holds the lock %ds after the restart" % wait_s())
        return False
    say(("desk-layout restarted: pid %d -> pid %d (%s)" % (old, new, env_word(new))) if old else
        "desk-layout started: pid %d (%s)" % (new, env_word(new)))
    return clean(new)


def status(say):
    pid = ad.holder()
    say("account-dialog %s%s" % (("running pid %d, %s" % (pid, env_word(pid))) if pid else "not running",
                                 "" if ad_wanted() else " (setting off)"))
    t = dl_target()
    if not t:
        say("desk-layout no tmux session %s" % (os.environ.get("FLEET_TMUX_SESSION") or "fleet"))
        return
    pid = dl_holder(t[0], t[2])
    say("desk-layout %s%s" % (("running pid %d, %s" % (pid, env_word(pid))) if pid else "not running",
                              "" if t[1] else " (adaptive layout off)"))


def main(argv):
    ap = argparse.ArgumentParser(prog="fleet watchers", description=__doc__.split("\n")[0])
    sp = ap.add_subparsers(dest="cmd")
    sp.add_parser("status")
    r = sp.add_parser("restart")
    r.add_argument("--dry-run", action="store_true")
    r.add_argument("which", nargs="?", choices=NAMES)
    o = ap.parse_args(argv)
    say = lambda line: (print(line), sys.stdout.flush())  # noqa: E731
    if o.cmd == "status":
        status(say)
        return 0
    if o.cmd != "restart":
        ap.print_help()
        return 2
    ok = True
    for name, fn in (("account-dialog", restart_ad), ("desk-layout", restart_dl)):
        if o.which in (None, name):
            try:
                ok = fn(o.dry_run, say) and ok
            except (OSError, subprocess.SubprocessError) as e:
                say("FAIL %s: %s" % (name, e))
                ok = False
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))

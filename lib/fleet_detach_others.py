#!/usr/bin/env python3
"""fleet detach-others (issue #791): detach every tmux client from the fleet's server except yours.

    fleet detach-others [--dry-run] [--json] [--keep TTY|none]
    fleet attach [NAME] --only-me | --detach-others        (bin/fleet cmd_attach calls this first)

With `window-size latest` a second device on the fleet server (a phone over mosh, a laptop over ssh, a terminal left
open) makes every pane resize to whichever client typed last. This lists the clients and detaches all but one.

Which client is yours (the keeper):
- --keep TTY names it (/dev/ttys003, ttys003 or pts/3); --keep none keeps no client (bin/fleet's attach uses it from
  a terminal outside tmux, right before it attaches).
- Else, run from a shell in a fleet pane: the client that typed last on that pane's session (tmux's own rule for the
  current client), but only when this process's controlling tty is that pane's tty, so a TMUX_PANE carried in from
  another tmux server or another pane never picks one. Two clients with the same last-activity second: no keeper.
- No keeper: --dry-run still lists every client; a real run refuses (exit 2) and detaches nothing.

Detach only: `tmux detach-client -t TTY` per client, never -P (that would SIGHUP the client's parent shell) and never a
kill. A real run appends one row to $FLEET_STATE/detach-others.jsonl. A lane (FLEET_ROLE set) may only --dry-run:
detaching is the human's call, and a lane has no client of its own to keep.

Each client row: tty, size (WxH), last activity (epoch and age), session, attach kind (local, ssh or mosh) and remote
address. Kind and address come from `who` (sshd and mosh-server record the remote host on the client's tty) and from
the client process's ancestors (an sshd or mosh-server above it); "-" when unknown.
"""
import argparse
import datetime
import json
import os
import re
import subprocess
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import fleet_rows  # noqa: E402

SEP = "\t"
FIELDS = ["client_tty", "client_pid", "client_session", "client_width", "client_height", "client_activity",
          "client_created", "client_flags", "client_termname"]


def tmux_argv(*args):
    import fleet_tmux_socket  # issue #680: the fleet's own -L socket, or an old fleet's default one
    sock = fleet_tmux_socket.ensure()
    return ["tmux"] + (["-uL", sock] if sock else ["-u"]) + list(args)


def tmux(*args):
    return fleet_rows.run(tmux_argv(*args), capture_output=True)


def norm_tty(t):
    """/dev/ttys003, ttys003 -> ttys003; /dev/pts/3, pts/3 -> pts/3; ?, ?? and empty -> ''."""
    t = (t or "").strip()
    if t.startswith("/dev/"):
        t = t[5:]
    return "" if t in ("", "?", "??", "-") else t


def parse_who(text):
    """{tty: host} for every `who` line that names a host in parentheses."""
    out = {}
    for line in text.splitlines():
        m = re.match(r"^\S+\s+(\S+)\s.*\(([^)]*)\)\s*$", line)
        if m and m.group(2).strip():
            out[norm_tty(m.group(1))] = m.group(2).strip()
    return out


def classify(ancestors, who_host):
    """(kind, addr) for one client. ancestors: command basenames from the client process up; who_host: the host `who`
    shows for its tty ('' when none). mosh wins over ssh (mosh-server is started through ssh)."""
    host = (who_host or "").strip()
    local_host = host == "" or host.startswith(":") or host in ("localhost", "127.0.0.1", "::1")
    names = [os.path.basename(a or "").lower() for a in ancestors]
    addr = "-"
    if not local_host:
        addr = re.sub(r"\s+via mosh.*$", "", host).strip() or "-"
    if "via mosh" in host or any(n.startswith("mosh-server") for n in names):
        return "mosh", addr
    if (not local_host) or any(n == "sshd" or n.startswith("sshd-") or n.startswith("sshd:") for n in names):
        return "ssh", addr
    return "local", "-"


def process_table():
    """{pid: (ppid, command basename)} from ps; {} when ps fails."""
    r = fleet_rows.run(["ps", "-A", "-o", "pid=,ppid=,comm="], capture_output=True)
    table = {}
    for line in fleet_rows.split(r.stdout):
        parts = line.split(None, 2)
        if len(parts) == 3 and parts[0].isdigit() and parts[1].isdigit():
            table[int(parts[0])] = (int(parts[1]), os.path.basename(parts[2].strip()))
    return table


def ancestors(pid, table, limit=30):
    names, seen = [], set()
    while pid in table and pid not in seen and len(names) < limit and pid > 1:
        seen.add(pid)
        ppid, name = table[pid]
        names.append(name)
        pid = ppid
    return names


def who_hosts():
    try:
        r = subprocess.run(["who"], capture_output=True, text=True, timeout=10)
    except (OSError, subprocess.SubprocessError):
        return {}
    return parse_who(r.stdout)


def ago(secs):
    secs = max(0, int(secs))
    if secs < 60:
        return "%ds" % secs
    if secs < 3600:
        return "%dm" % (secs // 60)
    if secs < 86400:
        return "%dh%02dm" % (secs // 3600, secs % 3600 // 60)
    return "%dd%02dh" % (secs // 86400, secs % 86400 // 3600)


def list_clients():
    r = tmux("list-clients", "-F", SEP.join("#{%s}" % f for f in FIELDS))
    if r.returncode != 0:
        err = (r.stderr or "").strip()
        if "no server" in err or "error connecting" in err or "No such file" in err:
            return []
        raise SystemExit("fleet detach-others: tmux list-clients failed: %s" % (err or r.returncode))
    now = time.time()
    table, who = process_table(), who_hosts()
    rows = []
    for line in fleet_rows.split(r.stdout):
        v = line.split(SEP)
        if len(v) != len(FIELDS) or not v[0]:
            continue
        d = dict(zip(FIELDS, v))
        pid = int(d["client_pid"]) if d["client_pid"].isdigit() else 0
        act = int(d["client_activity"]) if d["client_activity"].isdigit() else 0
        kind, addr = classify(ancestors(pid, table), who.get(norm_tty(d["client_tty"]), ""))
        flags = d["client_flags"]
        if "control-mode" in flags:
            kind += "+control"
        if "read-only" in flags:
            kind += "+ro"
        rows.append({"tty": d["client_tty"], "pid": pid, "session": d["client_session"],
                     "size": "%sx%s" % (d["client_width"], d["client_height"]), "activity": act,
                     "activityAgo": ago(now - act) if act else "-", "kind": kind, "addr": addr,
                     "term": d["client_termname"]})
    return rows


def pick_last_typed(clients, session):
    """The tty of the client with the newest activity on SESSION (tmux's rule for the current client); None when no
    client is on it or the newest two share the same second."""
    on = sorted((c for c in clients if c["session"] == session), key=lambda c: c["activity"], reverse=True)
    if not on or (len(on) > 1 and on[0]["activity"] == on[1]["activity"]):
        return None
    return on[0]["tty"]


def my_ctty():
    r = subprocess.run(["ps", "-o", "tty=", "-p", str(os.getpid())], capture_output=True, text=True)
    return norm_tty(r.stdout)


def find_keeper(clients, keep):
    """(tty or None, how, why). how: keep | none | last-typed | ''."""
    if keep is not None:
        if keep == "none":
            return None, "none", "--keep none: every client is detached"
        want = norm_tty(keep)
        for c in clients:
            if norm_tty(c["tty"]) == want:
                return c["tty"], "keep", "--keep %s" % keep
        raise SystemExit("fleet detach-others: no tmux client on tty %s (see fleet detach-others --dry-run)" % keep)
    pane = os.environ.get("TMUX_PANE", "")
    if not pane:
        return None, "", "not run from a fleet pane, and no --keep"
    r = tmux("display-message", "-p", "-t", pane, "#{session_name}%s#{pane_tty}" % SEP)
    parts = r.stdout.rstrip("\n").split(SEP)
    if r.returncode != 0 or len(parts) != 2:
        return None, "", "TMUX_PANE %s is not a pane on the fleet's tmux server" % pane
    sess, ptty = parts
    me = my_ctty()
    if not me or norm_tty(ptty) != me:
        return None, "", "this shell's tty (%s) is not fleet pane %s's tty (%s)" % (me or "none", pane, ptty)
    tty = pick_last_typed(clients, sess)
    if not tty:
        return None, "", "no single client typed last on session %s (none attached, or a tie)" % sess
    return tty, "last-typed", "the client that typed last on session %s, where this pane is" % sess


def log_row(row):
    state = os.environ.get("FLEET_STATE") or os.path.join(
        os.environ.get("XDG_STATE_HOME") or os.path.join(os.path.expanduser("~"), ".local", "state"), "fleet")
    os.makedirs(state, exist_ok=True)
    with open(os.path.join(state, "detach-others.jsonl"), "a") as f:
        f.write(json.dumps(row, sort_keys=True) + "\n")


def server_label():
    sock = os.environ.get("FLEET_TMUX_SOCKET", "")
    return "tmux -L %s" % sock if sock else "tmux (default socket)"


def main(argv):
    ap = argparse.ArgumentParser(prog="fleet detach-others",
                                 description="Detach every tmux client from the fleet's server except yours (#791).")
    ap.add_argument("--dry-run", action="store_true", help="list the clients and the keeper; detach nothing")
    ap.add_argument("--json", action="store_true", help="print JSON")
    ap.add_argument("--keep", metavar="TTY|none", help="the client to keep (its tty), or none to detach every client")
    a = ap.parse_args(argv)

    role = os.environ.get("FLEET_ROLE", "")
    if not a.dry_run and role:
        print("fleet detach-others: role %s may only --dry-run; detaching clients is the human's call" % role,
              file=sys.stderr)
        return 1

    clients = list_clients()
    keeper, how, why = find_keeper(clients, a.keep)
    for c in clients:
        c["action"] = "keep" if c["tty"] == keeper else "detach"
    others = [c for c in clients if c["action"] == "detach"]
    refused = keeper is None and how != "none"
    if refused:
        for c in clients:
            c["action"] = "unknown"

    if a.dry_run:
        if a.json:
            print(json.dumps({"server": server_label(), "session": os.environ.get("FLEET_TMUX_SESSION", "fleet"),
                              "keeper": keeper, "keeperHow": how, "why": why, "clients": clients}, indent=2))
            return 0
        print("fleet detach-others --dry-run: %d client(s) on %s" % (len(clients), server_label()))
        for c in clients:
            mark = {"keep": "KEEP", "detach": "detach", "unknown": "?"}[c["action"]]
            print("  %-6s %-14s %-8s active %-7s ago  %-13s %-16s session %s" % (
                mark, c["tty"], c["size"], c["activityAgo"], c["kind"], c["addr"], c["session"]))
        if refused:
            print("keeper: none (%s). A real run refuses; pass --keep TTY, or --keep none to detach every client" % why)
        else:
            print("keeper: %s (%s)" % (keeper or "none", why))
            print("would detach %d client(s); run without --dry-run to detach" % len(others))
        return 0

    if refused:
        print("fleet detach-others: can't tell which client is yours (%s); nothing detached. Pass --keep TTY "
              "(fleet detach-others --dry-run lists the ttys), or --keep none to detach every client" % why,
              file=sys.stderr)
        return 2

    done, failed = [], []
    for c in others:
        r = tmux("detach-client", "-t", c["tty"])  # detach only: never -P (SIGHUP to its parent) and never a kill
        row = {k: c[k] for k in ("tty", "size", "kind", "addr", "session", "activity")}
        if r.returncode == 0:
            done.append(row)
        else:
            row["error"] = (r.stderr or "").strip()
            failed.append(row)
    log_row({"at": datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
             "by": os.environ.get("FLEET_NAME") or "human", "server": server_label(), "keeper": keeper,
             "keeperHow": how, "detached": done, "failed": failed})
    if a.json:
        print(json.dumps({"keeper": keeper, "keeperHow": how, "detached": done, "failed": failed}, indent=2))
    else:
        print("kept: %s (%s)" % (keeper or "none", why))
        for d in done:
            print("detached: %s %s %s %s" % (d["tty"], d["size"], d["kind"], d["addr"]))
        for d in failed:
            print("FAILED to detach %s: %s" % (d["tty"], d["error"]))
        if not done and not failed:
            print("no other client was attached")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))

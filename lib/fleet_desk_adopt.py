#!/usr/bin/env python3
"""Is a standing desk's live session the one the roster registers? And `fleet desks adopt DESK` (issue #824).

A desk session resumed or started outside `fleet desks up` (a hand-run resume in the desk pane, a lane env that was
lost) runs a CLI whose pid is not the roster's, and carries no FLEET_NAME. The outbox caller check
(lib/fleet_outbox.py resolve_caller_lane) then sees no desk above it, so previews are refused, and the mesh refuses
its peer_send (lib/fleet_mesh.py _sender). Drafts sit at `waiting` with no card number.

One detector, read by fleet outbox status, fleet doctor install, fleet tick and adopt itself:

  check(name, entry, panes, table) -> {"state": registered|unregistered|down|unknown, "detail", "candidates"}

  registered    the row's pid is alive, is a CLI process, and is tied to the row: launched (its registration `at` is
                within 300s of the process start, as fleet launch records it) or adopted (the adoption record's pid,
                start time and pane match). A row with a pane wants the pid inside that pane.
  unregistered  not registered, and a desk pane runs a CLI: a pane tagged `@fleet-desk <role>`, or a pane whose CLI's
                command line names the row's session id. Previews and peer_send from it fail until it is adopted.
  down          not registered, and no candidate pane.
  unknown       ps or tmux can't answer; callers stay quiet.

Adoption (`fleet desks adopt DESK [--pane %N] [--dry-run]`, ROUTE or the human's own shell only): with exactly one
candidate pane (or the one --pane names), the roster row gets that pane's CLI pid and pane, status live, and an
`adopted` record {pid, start, pane, at, by}. The outbox caller check and the mesh then trust that pid while its start
time and pane still match; a restarted process is a new pid and needs a new adoption. It refuses with two or more
candidates (pass --pane), with none, when the desk is registered already, and when the caller runs inside the session
it would adopt: a desk never adopts itself, since the adopted session can approve sends.

A desk run as a background job (`claude agents`, started by Claude Code's own daemon, no tmux pane) has no pane to
find, so `fleet desks adopt DESK --pid N` names its CLI process instead (#836). It asks ps only, never tmux, and
refuses a pid that is no fleet CLI, that runs under tmux (adopt its pane, so the pane stays bound), that is the parent
of another CLI process (a daemon or wrapper hosting sessions, never one desk), that another live lane holds, whose
command line resumes a session other than the row's, and any pid while the desk is registered already. The record is
{pid, start, pane: null, paneless: true, at, by}; the outbox caller check trusts it only while that pid keeps its start
time and still has no tmux above it.

CLI: fleet_desk_adopt.py adopt DESK [--pane %N | --pid N] [--dry-run] | warn | check DESK [--json]
Env: FLEET_STATE, FLEET_TMUX_SOCKET. Python 3.9+, stdlib only."""
import calendar
import json
import os
import re
import subprocess
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)

PS = "/bin/ps" if os.path.exists("/bin/ps") else "/usr/bin/ps"
PANE_ID = re.compile(r"^%\d+$")
GONE = ("parked", "stopped", "gone", "dead", "retired", "closed")
CLIS = ("claude", "codex", "opencode", "kiro-cli", "agy")
GATE_ROLES = ("decide", "outbox")  # the desks the outbox caller check trusts by pid
REGISTRATION_WINDOW = 300  # fleet_outbox._pid_matches_registration: ACP registers its host after ready (180s timeout)
REGISTERED, UNREGISTERED, DOWN, UNKNOWN = "registered", "unregistered", "down", "unknown"


class Refused(Exception):
    pass


def state_dir():
    return os.environ.get("FLEET_STATE") or os.path.join(
        os.environ.get("XDG_STATE_HOME") or os.path.expanduser("~/.local/state"), "fleet")


def load_roster():
    try:
        with open(os.path.join(state_dir(), "roster.json")) as f:
            r = json.load(f)
        return r if isinstance(r, dict) else {}
    except (OSError, ValueError, RecursionError):
        return {}


def _ps(args):
    p = subprocess.run([PS] + args, capture_output=True, text=True, timeout=15,
                       env={"LC_ALL": "C", "TZ": "UTC", "PATH": "/bin:/usr/bin"})
    if p.returncode != 0 and not p.stdout:
        raise OSError("ps exited %d" % p.returncode)
    return p.stdout


def proc_table():
    """{pid: (ppid, comm basename)} for every process; raises OSError when ps can't answer."""
    out = {}
    for ln in _ps(["-axo", "pid=,ppid=,comm="]).splitlines():
        f = ln.split(None, 2)
        if len(f) >= 2 and f[0].isdigit() and f[1].isdigit():
            out[int(f[0])] = (int(f[1]), os.path.basename(f[2].strip()) if len(f) > 2 else "")
    if not out:
        raise OSError("ps listed no processes")
    return out


def proc_start(pid):
    """A process's start time (epoch seconds, from ps lstart), or None."""
    try:
        raw = _ps(["-o", "lstart=", "-p", str(pid)]).strip()
        return calendar.timegm(time.strptime(raw, "%a %b %d %H:%M:%S %Y"))
    except (OSError, ValueError, subprocess.SubprocessError):
        return None


def proc_command(pid):
    try:
        return _ps(["-ww", "-o", "command=", "-p", str(pid)]).strip()
    except (OSError, subprocess.SubprocessError):
        return ""


def chain(pid, table):
    """[pid, parent, ...] up to pid 1 (or as far as ps shows)."""
    out, seen = [], set()
    while pid and pid not in seen:
        seen.add(pid)
        out.append(pid)
        if pid <= 1 or pid not in table:
            break
        pid = table[pid][0]
    return out


def under(pid, ancestor, table):
    return ancestor in chain(pid, table)


def tmux_above(pid, table):
    """The first tmux process above pid (as fleet_outbox._is_tmux reads a comm), or None."""
    for p in chain(pid, table)[1:]:
        if os.path.basename(table.get(p, (0, ""))[1] or "").startswith("tmux"):
            return p
    return None


SESSION_FLAG = re.compile(r"(?:^|\s)(?:--resume|--session-id|-r)(?:=|\s+)([0-9A-Fa-f][0-9A-Fa-f-]{7,})")


def argv_sessions(command):
    """The session ids a CLI command line resumes or names (--resume, -r, --session-id)."""
    return SESSION_FLAG.findall(command or "")


def pane_cli(pane_pid, table, cli=None):
    """The CLI process inside a pane: the shallowest descendant of the pane process (or the pane process itself) whose
    command name is a fleet CLI (the row's own cli first). None when the pane runs none."""
    names = ((cli,) if cli else ()) + CLIS
    kids = {}
    for pid, (ppid, _) in table.items():
        kids.setdefault(ppid, []).append(pid)
    level = [pane_pid]
    while level:
        hit = sorted(p for p in level if table.get(p, (0, ""))[1] in names)
        if hit:
            return hit[0]
        level = [k for p in level for k in kids.get(p, ())]
    return None


# why the last panes() or snapshot() read came back None, for the refusal line: {"tmux"|"ps": reason}
UNREAD = {}


def panes():
    """[(pane id, pane pid, @fleet-desk tag)] of the fleet's tmux server; [] with no server, None when tmux fails."""
    import fleet_pane_owner as po
    UNREAD.pop("tmux", None)
    try:
        # stdin off the caller's tty: a tmux client with a tty on stdin checks TERM and fails ("missing or unsuitable
        # terminal: unknown") under TERM=unknown, as a CI runner's shell has (#833)
        p = subprocess.run(po.tmux_argv("list-panes", "-a", "-F", "#{pane_id}\t#{pane_pid}\t#{@fleet-desk}"),
                           stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=15)
    except (OSError, subprocess.SubprocessError) as e:
        UNREAD["tmux"] = "tmux list-panes: %s" % type(e).__name__
        return None
    err = p.stderr.decode("utf-8", "replace")
    if p.returncode != 0:
        if any(s in err for s in po.NO_SERVER):
            return []
        UNREAD["tmux"] = "tmux list-panes exit %d: %s" % (p.returncode, " ".join(err.split())[:200] or "no message")
        return None
    out = []
    for ln in p.stdout.decode("utf-8", "replace").splitlines():
        f = ln.split("\t")
        if len(f) >= 2 and PANE_ID.match(f[0]) and f[1].isdigit():
            out.append((f[0], int(f[1]), (f[2] if len(f) > 2 else "").strip().lower()))
    return out


def adoption_ok(entry, pid, table=None):
    """The row's adoption record names this live pid, with the same start time."""
    a = entry.get("adopted") if isinstance(entry, dict) else None
    if not isinstance(a, dict) or a.get("pid") != pid or entry.get("pid") != pid:
        return False
    if table is not None and pid not in table:
        return False
    start = proc_start(pid)
    return start is not None and start == a.get("start")


def launched_ok(entry, pid, table=None):
    """fleet launch recorded this pid: its registration `at` falls within the window after the process start."""
    try:
        at = calendar.timegm(time.strptime(entry.get("at") or "", "%Y-%m-%dT%H:%M:%SZ"))
    except (TypeError, ValueError):
        return False
    if table is not None and pid not in table:
        return False
    start = proc_start(pid)
    return start is not None and 0 <= at - start <= REGISTRATION_WINDOW


def _role(name, entry):
    return ((entry.get("role") if isinstance(entry, dict) else None) or name).lower()


def _taken(name):
    """Pids other live roster rows hold: another lane's session is never a candidate for this desk."""
    out = set()
    for other, e in load_roster().items():
        if other != name and isinstance(e, dict) and e.get("status") not in GONE and isinstance(e.get("pid"), int):
            out.add(e["pid"])
    return out


def check(name, entry, pane_rows, table, taken=None):
    """The detector (see the module doc). taken: pids other lanes hold (default: read from the roster)."""
    if pane_rows is None or table is None:
        return {"state": UNKNOWN, "detail": "tmux or ps can't answer", "candidates": []}
    entry = entry if isinstance(entry, dict) else {}
    role, cli, sid = _role(name, entry), entry.get("cli"), entry.get("session_id") or ""
    pid = entry.get("pid")
    by_id = {p[0]: p for p in pane_rows}
    registered = False
    if isinstance(pid, int) and pid > 1 and pid in table and entry.get("status") not in GONE \
            and (adoption_ok(entry, pid, table) or launched_ok(entry, pid, table)):
        pane = by_id.get(entry.get("pane") or "")
        registered = pane is None if not entry.get("pane") else bool(pane and under(pid, pane[1], table))
    taken = _taken(name) if taken is None else taken
    cands = []
    for pane_id, pane_pid, tag in pane_rows:
        cpid = pane_cli(pane_pid, table, cli)
        if not cpid or (registered and cpid == pid) or cpid in taken:
            continue
        if tag == role or (len(sid) >= 8 and sid in proc_command(cpid)):
            cands.append({"pane": pane_id, "pid": cpid, "cli": table[cpid][1], "tag": tag or None})
    if registered:
        return {"state": REGISTERED, "detail": "%s lane %s (pid %d)" % (role.upper(), name, pid), "candidates": cands}
    if cands:
        where = ", ".join("pane %s (pid %d, %s)" % (c["pane"], c["pid"], c["cli"]) for c in cands)
        return {"state": UNREGISTERED, "candidates": cands,
                "detail": "%s desk runs in %s, which the roster does not register" % (name, where)}
    return {"state": DOWN, "detail": "no live %s session" % name, "candidates": []}


def desk_rows(roles=None):
    """[(name, entry)] of the roster's standing desks (mode desk), optionally only these roles."""
    out = []
    for name, e in sorted(load_roster().items()):
        if isinstance(e, dict) and e.get("mode") == "desk" and e.get("status") not in GONE \
                and (roles is None or _role(name, e) in roles):
            out.append((e.get("name") or name, e))
    return out


def snapshot():
    """(pane rows, proc table); either is None when it can't be read."""
    UNREAD.pop("ps", None)
    try:
        table = proc_table()
    except (OSError, subprocess.SubprocessError) as e:
        UNREAD["ps"] = "ps: %s" % (" ".join(str(e).split())[:200] or type(e).__name__)
        table = None
    return panes(), table


def repair_line(name):
    return "ROUTE or the human (in their own shell) runs `fleet desks adopt %s` to register it" % name


def warn_lines(roles=GATE_ROLES):
    """One WARN line per gate desk whose live session runs in a pane the roster does not register."""
    rows = desk_rows(roles)
    if not rows:
        return []
    pane_rows, table = snapshot()
    out = []
    for name, e in rows:
        c = check(name, e, pane_rows, table)
        if c["state"] == UNREGISTERED:
            out.append("WARN %s: previews and peer_send from it will fail; %s" % (c["detail"], repair_line(name)))
    return out


def decide_state():
    """(state, detail) of the DECIDE desk for fleet outbox status: unknown when it can't be told."""
    name = os.environ.get("FLEET_DECIDE") or "DECIDE"  # fleet_mesh.desk_name(), without the import
    entry = load_roster().get(name)
    if not isinstance(entry, dict):
        return DOWN, "no %s row in the roster" % name
    pane_rows, table = snapshot()
    c = check(name, entry, pane_rows, table)
    return c["state"], c["detail"]


def identity(pid=None):
    """(name, role) of the adopted desk whose CLI process is an ancestor of pid (default: this process), else None.
    The mesh uses it for a session started without FLEET_NAME (issue #824)."""
    try:
        table = proc_table()
    except (OSError, subprocess.SubprocessError):
        return None
    up = chain(pid or os.getpid(), table)
    for name, e in load_roster().items():
        if not isinstance(e, dict) or e.get("status") in GONE or not isinstance(e.get("adopted"), dict):
            continue
        p = e.get("pid")
        if isinstance(p, int) and p in up and adoption_ok(e, p, table):
            return e.get("name") or name, _role(name, e)
    return None


def _caller_gate(table, cand):
    """ROUTE or the human's own shell, never a session inside the one it would adopt."""
    role = os.environ.get("FLEET_ROLE", "")
    if role and role != "route":
        raise Refused("role %s can't adopt a desk: only ROUTE or the human does" % role)
    up = chain(os.getpid(), table)
    for c in cand:
        if c["pid"] in up:
            where = "pane %s's" % c["pane"] if c.get("pane") else "background session pid %d's" % c["pid"]
            raise Refused("this command runs inside %s own session (pid %d): a desk never adopts itself; ROUTE "
                          "or the human runs it from another pane or shell" % (where, c["pid"]))
    import fleet_outbox
    try:
        kind, why, lane = fleet_outbox.resolve_caller_lane()
    except (OSError, subprocess.SubprocessError):
        raise Refused("the calling process can't be traced, so nothing was adopted")
    if kind == "human":
        return "human"
    roster = load_roster()
    if lane and _role(lane, roster.get(lane)) == "route":
        return lane
    raise Refused("only ROUTE or the human adopts a desk (%s)" % why)


def desk_entry(name):
    entry = load_roster().get(name)
    if not isinstance(entry, dict):
        raise Refused("%s has no roster row: start it with fleet desks up" % name)
    if entry.get("mode") != "desk":
        raise Refused("%s is no standing desk (mode %s): adopt is for desks" % (name, entry.get("mode")))
    return entry


def adopt_pid(name, pid, dry_run=False):
    """`fleet desks adopt DESK --pid N`: a desk session with no tmux pane, such as a Claude Code background job (#836).
    ps only; see the module doc for what it refuses."""
    import fleet_roster
    entry = desk_entry(name)
    try:
        table = proc_table()
    except (OSError, subprocess.SubprocessError) as e:
        raise Refused("ps can't answer (%s), so pid %d can't be told; nothing was adopted"
                      % (" ".join(str(e).split())[:200] or type(e).__name__, pid))
    if pid <= 1 or pid not in table:
        raise Refused("no process %d" % pid)
    cli = table[pid][1]
    if cli not in ((entry.get("cli"),) if entry.get("cli") else ()) + CLIS:
        raise Refused("pid %d runs %s, no fleet CLI (%s)" % (pid, cli or "an unnamed command", ", ".join(CLIS)))
    server = tmux_above(pid, table)
    if server:
        raise Refused("pid %d runs under tmux (pid %d): adopt it by its pane with --pane %%N, so the pane stays bound"
                      % (pid, server))
    kids = sorted(p for p, (_, comm) in table.items() if p != pid and comm in CLIS and under(p, pid, table))
    if kids:
        raise Refused("pid %d is the parent of CLI process %s: a daemon or wrapper that hosts sessions is never one "
                      "desk; pass the session's own pid" % (pid, ", ".join(str(k) for k in kids[:5])))
    if pid in _taken(name):
        raise Refused("pid %d is another live lane's session" % pid)
    c = check(name, entry, [], table)
    if c["state"] == REGISTERED:
        if entry.get("pid") == pid:
            print("%s already registered: %s" % (name, c["detail"]))
            return 0
        raise Refused("%s is registered already (%s): adopt never replaces a live desk" % (name, c["detail"]))
    sid = entry.get("session_id") or ""
    named = argv_sessions(proc_command(pid))
    if sid and named and sid not in named:
        raise Refused("pid %d resumes session %s, not %s's session %s" % (pid, named[0], name, sid))
    by = _caller_gate(table, [{"pane": None, "pid": pid}])
    start = proc_start(pid)
    if start is None:
        raise Refused("pid %d's start time can't be read, so nothing was adopted" % pid)
    line = "%s: background pid %d (%s), no pane" % (name, pid, cli)
    if dry_run:
        print("would adopt " + line)
        return 0
    now = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    fleet_roster.merge(name, {"pid": pid, "pane": None, "status": "live",
                              "adopted": {"pid": pid, "start": start, "pane": None, "paneless": True, "at": now,
                                          "by": by}})
    print("adopted " + line + "; previews and peer_send from it now pass")
    return 0


def adopt(name, pane=None, dry_run=False):
    import fleet_roster
    entry = desk_entry(name)
    pane_rows, table = snapshot()
    if pane_rows is None or table is None:
        raise Refused("tmux or ps can't answer (%s), so the desk pane can't be told; nothing was adopted"
                      % ("; ".join(UNREAD[k] for k in sorted(UNREAD)) or "no reason given"))
    c = check(name, entry, pane_rows, table)
    if c["state"] == REGISTERED and not pane:
        print("%s already registered: %s" % (name, c["detail"]))
        return 0
    cands = c["candidates"]
    if pane:
        row = next((p for p in pane_rows if p[0] == pane), None)
        if not row:
            raise Refused("no pane %s on the fleet's tmux server" % pane)
        cpid = pane_cli(row[1], table, entry.get("cli"))
        if not cpid:
            raise Refused("pane %s runs no fleet CLI (%s)" % (pane, ", ".join(CLIS)))
        if c["state"] == REGISTERED and cpid == entry.get("pid"):
            print("%s already registered: %s" % (name, c["detail"]))
            return 0
        cands = [{"pane": pane, "pid": cpid, "cli": table[cpid][1], "tag": row[2] or None}]
    if not cands:
        raise Refused("no pane runs %s: no pane tagged @fleet-desk %s and none whose CLI names its session; pass "
                      "--pane %%N, or start it with fleet desks restart %s" % (name, _role(name, entry), name))
    if len(cands) > 1:
        raise Refused("%d panes could be %s: %s; pass --pane %%N to pick one" % (
            len(cands), name, ", ".join("%s (pid %d, %s)" % (x["pane"], x["pid"], x["cli"]) for x in cands)))
    by = _caller_gate(table, cands)
    cand = cands[0]
    start = proc_start(cand["pid"])
    if start is None:
        raise Refused("pid %d's start time can't be read, so nothing was adopted" % cand["pid"])
    line = "%s: pane %s, pid %d (%s)" % (name, cand["pane"], cand["pid"], cand["cli"])
    if dry_run:
        print("would adopt " + line)
        return 0
    now = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    fleet_roster.merge(name, {"pid": cand["pid"], "pane": cand["pane"], "status": "live",
                              "adopted": {"pid": cand["pid"], "start": start, "pane": cand["pane"], "at": now,
                                          "by": by}})
    import fleet_pane_owner as po
    try:  # the tag the next look finds it by; a refusal leaves the adoption in place
        subprocess.run(po.tmux_argv("set-option", "-p", "-t", cand["pane"], "@fleet-desk", _role(name, entry)),
                       stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=15)
    except (OSError, subprocess.SubprocessError):
        pass
    print("adopted " + line + "; previews and peer_send from it now pass")
    return 0


def main(argv):
    if argv[:1] == ["warn"]:
        for ln in warn_lines():
            print(ln)
        return 0
    if argv[:1] == ["check"] and len(argv) >= 2:
        name = argv[1].upper()
        pane_rows, table = snapshot()
        c = check(name, load_roster().get(name), pane_rows, table)
        print(json.dumps(c) if "--json" in argv else "%s %s: %s" % (name, c["state"], c["detail"]))
        return 0
    if argv[:1] == ["adopt"] and len(argv) >= 2 and not argv[1].startswith("-"):
        name, pane, pid, dry, rest = argv[1].upper(), None, None, False, argv[2:]
        while rest:
            a = rest.pop(0)
            if a == "--pane" and rest and PANE_ID.match(rest[0]):
                pane = rest.pop(0)
            elif a == "--pid" and rest and rest[0].isdigit():
                pid = int(rest.pop(0))
            elif a == "--dry-run":
                dry = True
            else:
                sys.stderr.write("fleet desks adopt: unknown argument %s\n" % a)
                return 2
        if pane and pid:
            sys.stderr.write("fleet desks adopt: --pane and --pid name the session two ways; pass one\n")
            return 2
        try:
            return adopt_pid(name, pid, dry) if pid else adopt(name, pane, dry)
        except Refused as e:
            sys.stderr.write("fleet desks adopt %s: refused: %s\n" % (name, e))
            return 1
    sys.stderr.write("usage: fleet desks adopt DESK [--pane %N | --pid N] [--dry-run]\n")
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))

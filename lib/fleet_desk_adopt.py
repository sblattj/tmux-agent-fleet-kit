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
find, so `fleet desks adopt DESK --pid N` names its CLI process instead (#836). It
refuses a pid that is no fleet CLI, that runs under tmux (adopt its pane, so the pane stays bound), that is the parent
of another CLI process (a daemon or wrapper hosting sessions, never one desk), that another live lane holds, whose
command line resumes a session other than the row's, and any pid while the desk is registered already. The record is
{pid, start, pane: null, paneless: true, at, by}; the outbox caller check trusts it only while that pid keeps its start
time and still has no tmux above it.

Taking over a desk that died (#895). Any mode of the row counts (a desk resumed by hand has mode resume), as long as it
is the desk's own row. A row is replaced only when plan() proves the old desk dead, process and pane both:
  process  the row's pid is in no process list (or is a zombie), and no other process resumes the row's session id,
           is recorded with it by Claude Code (in any config dir a running CLI names), runs under the desk's name, or
           was launched with its FLEET_NAME or role
  pane     the row's pane is not on the fleet's tmux server (or its process ended, or the session being adopted runs in
           it), and no process runs the desk's launch script, which also finds a pane on another tmux server
Whatever can't be told counts as alive: ps or tmux that don't answer, a pid or pane id something else holds now, a row
with no pid, a session record that can't be read (one older than its process is a crash's leftover and counts for
nothing). A second live row of the desk's role is a refusal too, and so is a session that another roster row (live or
parked) names, or one launched with that row's FLEET_NAME: a lane resumed by hand is still that lane. One lock lets one
takeover run at a time. Under the roster lock the proof is made again, and the row is written only if it is still the
row the first proof read. There, taking DECIDE over first voids every send card and unused approval
(fleet_outbox.void_for_takeover); a desk replaced while its preview runs shows no card, and approved Jira text not yet
handed out stays back. Each takeover and each refusal is a line in $FLEET_STATE/desk-adoptions.jsonl.

What this can't check, as in the outbox caller check: it is an accident guard, not a sandbox. A process of the same user
that detaches from its lane with a clean environment reads as the human, and one that edits roster.json or the outbox
files needs no adopt at all. A desk on another machine or in another pid namespace is not seen, nor is a live session
that no command line, launch environment or session record ties to the desk.

CLI: fleet_desk_adopt.py adopt DESK [--pane %N | --pid N] [--dry-run] | warn | check DESK [--json]
Env: FLEET_STATE, FLEET_TMUX_SOCKET. Python 3.9+, stdlib only."""
import calendar
import fcntl
import glob
import json
import os
import re
import shlex
import subprocess
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)
import fleet_rows  # noqa: E402

PS = "/bin/ps" if os.path.exists("/bin/ps") else "/usr/bin/ps"
PANE_ID = re.compile(r"^%\d+$")
GONE = ("parked", "stopped", "gone", "dead", "retired", "closed")
CLIS = ("claude", "codex", "opencode", "kiro-cli", "agy")
RECORD_SLACK = 60  # seconds a session record may look older than its process: ps start times can drift
GATE_ROLES = ("decide", "outbox")  # the desks the outbox caller check trusts by pid
REGISTRATION_WINDOW = 300  # fleet_outbox._pid_matches_registration: ACP registers its host after ready (180s timeout)
LOG = "desk-adoptions.jsonl"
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
    p = fleet_rows.run([PS] + args, capture_output=True, timeout=15,
                       env={"LC_ALL": "C", "TZ": "UTC", "PATH": "/bin:/usr/bin"})
    # a list of every process that ps cut short is no list: what is missing would read as dead
    if p.returncode != 0 and (not p.stdout or args[0].startswith("-ax")):
        raise OSError("ps exited %d" % p.returncode)
    return p.stdout


def proc_table():
    """{pid: (ppid, comm basename)} for every process; raises OSError when ps can't answer."""
    out = {}
    for ln in fleet_rows.split(_ps(["-axo", "pid=,ppid=,comm="])):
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


def proc_commands():
    """{pid: command line} of every process; raises OSError when ps can't answer."""
    out = {}
    for ln in fleet_rows.split(_ps(["-axww", "-o", "pid=,command="])):
        f = ln.split(None, 1)
        if f and f[0].isdigit():
            out[int(f[0])] = f[1].strip() if len(f) > 1 else ""
    if not out:
        raise OSError("ps listed no processes")
    return out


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
    for ln in fleet_rows.split(p.stdout.decode("utf-8", "replace")):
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
    return str((entry.get("role") if isinstance(entry, dict) else None)
               or ("decide" if name == decide_name() else name)).lower()


def _text(value):
    return value if isinstance(value, str) else ""


def _taken(name):
    """Pids other live roster rows hold: another lane's session is never a candidate for this desk."""
    out = set()
    for other, e in load_roster().items():
        if other != name and isinstance(e, dict) and e.get("status") not in GONE and isinstance(e.get("pid"), int):
            out.add(e["pid"])
    return out


def _held(pid, table, taken):
    """pid or a process above it is another live lane's: a launched lane's row holds its pane's shell, not the CLI."""
    return any(p in taken for p in chain(pid, table))


def check(name, entry, pane_rows, table, taken=None):
    """The detector (see the module doc). taken: pids other lanes hold (default: read from the roster)."""
    if pane_rows is None or table is None:
        return {"state": UNKNOWN, "detail": "tmux or ps can't answer", "candidates": []}
    entry = entry if isinstance(entry, dict) else {}
    role, cli, sid = _role(name, entry), entry.get("cli"), _text(entry.get("session_id"))
    pid = entry.get("pid")
    by_id = {p[0]: p for p in pane_rows}
    registered = False
    if isinstance(pid, int) and pid > 1 and pid in table and entry.get("status") not in GONE \
            and (adoption_ok(entry, pid, table) or launched_ok(entry, pid, table)):
        pane = by_id.get(_text(entry.get("pane")))
        registered = pane is None if not entry.get("pane") else bool(pane and under(pid, pane[1], table))
        registered = registered and not _ended(pid)
    taken = _taken(name) if taken is None else taken
    cands = []
    for pane_id, pane_pid, tag in pane_rows:
        cpid = pane_cli(pane_pid, table, cli)
        if not cpid or (registered and under(cpid, pid, table)) or _held(cpid, table, taken):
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


def _ended(pid):
    """ps still lists pid, but only as a zombie: the process has ended and its parent has not reaped it."""
    import fleet_pane_owner as po  # lazy: it imports this module
    return po._zombie(pid)


def decide_name():
    return os.environ.get("FLEET_DECIDE") or "DECIDE"  # fleet_mesh.desk_name(), without the import


def is_desk(name, entry):
    """A standing desk's row: mode desk, or the DECIDE or OUTBOX desk's own row in any mode (#895: a desk resumed by hand
    has mode resume). A lane with another name or role is none."""
    if entry.get("mode") == "desk":
        return True
    return {decide_name(): "decide", "OUTBOX": "outbox"}.get(name) == str(entry.get("role") or "").lower()


def desk_rows(roles=None):
    """[(name, entry)] of the roster's standing desks, optionally only these roles."""
    out = []
    for name, e in sorted(load_roster().items()):
        if isinstance(e, dict) and is_desk(name, e) and e.get("status") not in GONE \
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


def adopt_command(name, how=""):
    """The adopt command for this desk. A DECIDE desk under another name is one only where FLEET_DECIDE says so."""
    env = "FLEET_DECIDE=%s " % shlex.quote(name) if name == decide_name() != "DECIDE" else ""
    return "`%sfleet desks adopt %s%s`" % (env, shlex.quote(name), " " + how if how else "")


def repair_line(name, how=""):
    return "ROUTE or the human (in their own shell) runs %s to register it" % adopt_command(name, how)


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
    name = decide_name()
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


def _role_gate():
    """The rule of bin/fleet role_guard, kept here so that its refusals are logged too (#895)."""
    role = os.environ.get("FLEET_ROLE", "")
    if role and role != "route":
        raise Refused("role %s can't adopt a desk: only ROUTE or the human does" % role)


def _caller_gate(table, cand):
    """ROUTE or the human's own shell, never a session inside the one it would adopt."""
    _role_gate()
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
        raise Refused("%s has no roster row: start it with fleet desks up --only %s" % (name, name))
    if not is_desk(name, entry):
        raise Refused("%s is no standing desk (mode %s, role %s): adopt is for desks"
                      % (name, entry.get("mode"), entry.get("role")))
    for key in ("session_id", "pane"):
        if entry.get(key) is not None and not isinstance(entry[key], str):
            raise Refused("the %s of the %s row is no text, so it can't be told whether the desk is dead" % (key, name))
    return entry


# ---- is the old desk dead? (#895)

def _pid(value):
    return value if isinstance(value, int) and not isinstance(value, bool) and value > 1 else None


def _exists(pid):
    """The kernel has a process with this id, whoever owns it."""
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except OSError:
        pass
    return True


def _launch_lane(command):
    """The lane whose launch script (`bash <state>/launch/<NAME>.sh`, this fleet's) a command line runs, or None."""
    import fleet_pane_owner as po
    m = re.search(r"(?:^|\s)(/\S.*/launch)/([^/\s]+)\.sh['\"]?$", command or "")
    return m.group(2) if m and po.same_dir(m.group(1), os.path.join(state_dir(), "launch")) else None


def _claude_homes(table):
    """The Claude config dirs in use here: this process's own, the default one, and each one a running process names."""
    import fleet_name_holder as nh
    homes = {os.environ.get("FLEET_CLAUDE_HOME") or os.environ.get("CLAUDE_CONFIG_DIR"), os.path.expanduser("~/.claude")}
    for p in table:
        for kv in (nh.procargs(p) or ((), ()))[1]:
            key, _, value = kv.partition("=")
            if key in ("CLAUDE_CONFIG_DIR", "FLEET_CLAUDE_HOME"):
                homes.add(value)
            elif key == "HOME" and table[p][1] in CLIS:
                homes.add(os.path.join(value, ".claude"))
    return {os.path.realpath(h) for h in homes if h}


def _sessions(table):
    """([(pid, session id, name, file mtime)], [pid]): Claude Code's own records of its running sessions, and the
    processes whose record can't be read. A crash leaves a record behind, so one older than its process (the number was
    used again) counts for nothing."""
    out, unread = [], []

    def stale(pid, path):
        start = proc_start(pid) if pid in table else None
        return start is not None and os.stat(path).st_mtime < start - RECORD_SLACK
    for path in (p for h in _claude_homes(table) for p in glob.glob(os.path.join(glob.escape(h), "sessions", "*.json"))):
        try:
            with open(path) as f:
                d = json.load(f)
            if isinstance(d, dict) and _pid(d.get("pid")) and isinstance(d.get("sessionId"), str) \
                    and not stale(d["pid"], path):
                out.append((d["pid"], d["sessionId"], _text(d.get("name")), os.stat(path).st_mtime))
        except FileNotFoundError:
            continue
        except (OSError, ValueError, RecursionError):
            stem = os.path.basename(path)[:-5]
            try:
                if stem.isdigit() and int(stem) in table and not stale(int(stem), path):
                    unread.append(int(stem))
            except FileNotFoundError:
                continue
    return out, sorted(unread)


def session_of(pid, start, command, sessions):
    """The session id a CLI process runs: Claude Code's own record of it, else its command line. None when neither says."""
    for p, sid, _, mtime in sessions[0]:
        if p == pid and start is not None and mtime >= start:
            return sid
    named = argv_sessions(command)
    return named[-1] if named else None


def _word(sid):
    return re.compile(r"(?:^|[\s=])%s(?:\s|$)" % re.escape(sid))


def session_holders(sid, table, commands, sessions, but=None):
    """Processes that hold session sid, other than process `but` and its children: one Claude Code records with it, a fleet
    CLI whose command line has it, or any program that resumes it (ps can name a CLI `node` or by its version). A
    process that started after the table was read counts too."""
    if not sid:
        return []
    word = _word(sid)
    resumes = re.compile(r"(?:^|\s)(?:--resume|--session-id|--session|-r|resume)(?:=|\s+)%s(?:\s|$)" % re.escape(sid))
    # the shells above the session being adopted and above this command may quote the id
    quoting = set(chain(but, table) if but else ()) | set(chain(os.getpid(), table))
    pids = {p for p, s, _, _ in sessions[0] if s == sid and p in table}
    for p, c in commands.items():
        comm = table.get(p, (0, ""))[1]
        if word.search(c) if comm in CLIS else resumes.search(c) and p not in quoting and not comm.startswith("tmux"):
            pids.add(p)
    return sorted(p for p in pids if not (but and under(p, but, table)))


def name_holders(name, table, but=None, role=None, sessions=((), ())):
    """Processes of this fleet that run as the desk, other than process `but`, its children and the shells above it: a
    claude under its name (`-n DECIDE`, or Claude Code's own session list), or a CLI launched with its FLEET_NAME or its
    role. One whose fleet can't be told counts."""
    import fleet_name_holder as nh
    args, parents = {}, {p: v[0] for p, v in table.items()}

    def args_of(p):
        if p not in args:
            args[p] = nh.procargs(p)
        return args[p]

    def launched_as(p):
        argv, env = args_of(p) or ((), ())
        if tuple(argv[1:2]) == ("daemon",):  # Claude Code's job daemon keeps the env of the desk that started it
            return False
        env = dict(kv.partition("=")[::2] for kv in env)
        return env.get("FLEET_NAME") == name or (role and env.get("FLEET_ROLE", "").lower() == role)

    found = {p for p in table if nh.holds_name((args_of(p) or ([],))[0], name)
             or table[p][1] in CLIS and launched_as(p)}
    found |= {p for p, _, n, _ in sessions[0] if n == name and p in table}
    mine = {p for p in chain(but, table) if p == but or table.get(p, (0, ""))[1] not in CLIS} if but else set()
    return sorted(p for p in found if p not in mine and not (but and under(p, but, table))
                  and not nh.other_fleet(p, nh.canon(state_dir()), parents, args_of))


def other_desk(name, entry, pane_rows, table, commands, certain=False):
    """(name, where) of another live row with this desk's role: the outbox takes any registered desk of that role, one
    with no pid by its pane. certain: only a row whose desk is shown to run, not one that can't be told."""
    role = _role(name, entry)
    for other, e in sorted(load_roster().items()):
        if other == name or role not in GATE_ROLES or not isinstance(e, dict) or e.get("status") in GONE \
                or str(e.get("role") or "").lower() != role:
            continue
        pid, pane = _pid(e.get("pid")), _text(e.get("pane"))
        if pid:
            if pid in table and not _ended(pid) and (
                    not certain or check(other, e, pane_rows, table)["state"] == REGISTERED):
                return other, "pid %d" % pid
        elif pane and (any(_launch_lane(c) == other for c in commands.values())
                       or not certain and any(p[0] == pane for p in pane_rows)):
            return other, "pane %s" % pane
    return None


def lane_of_session(name, role, cand, command, sessions):
    """Another roster row, live or not, whose session or name this process runs: a lane resumed by hand is that lane. Its
    id counts anywhere in the command line, since each CLI resumes in its own words. A row of the desk's own role that is
    gone is no lane: the desk's earlier row can have its session."""
    import fleet_name_holder as nh
    records = [(s, n) for p, s, n, _ in sessions[0] if p == cand]
    argv, env = nh.procargs(cand) or ((), ())
    launched = [kv.partition("=")[2] for kv in env if kv.startswith("FLEET_NAME=")]
    for other, e in sorted(load_roster().items()):
        if other == name or not isinstance(e, dict) or (
                e.get("status") in GONE and str(e.get("role") or "").lower() == role):
            continue
        sid = _text(e.get("session_id"))
        if sid and (any(s == sid for s, _ in records) or _word(sid).search(command)):
            return other
        if other in launched or nh.holds_name(argv, other) or any(n == other for _, n in records):
            return other
    return None


def prove_dead(name, entry, cand, pane_rows, table, commands, sessions):
    """{"process", "pane", "session"}: why the desk this row registers is dead, so cand (a pid) may take the row.
    Refused when it is alive or that can't be told."""
    import fleet_pane_owner as po
    old, pane, sid = _pid(entry.get("pid")), entry.get("pane") or None, entry.get("session_id") or ""
    row = next((p for p in pane_rows if p[0] == pane), None) if pane else None
    inside = bool(row and under(cand, row[1], table))  # the desk's own pane, with a new CLI in it

    def alive(why):
        raise Refused("%s is not proven dead: %s. Nothing was adopted" % (name, why))

    if old is None:
        if not inside:
            alive("its row records no process id")
        process = "the row records no process; its own pane %s runs pid %d" % (pane, cand)
    elif old == cand or (inside and under(cand, old, table)):
        process = "pid %d is the process being adopted, or the shell of its pane" % old
    elif old in table:
        if not po._zombie(old):
            alive("pid %d, which its row records, runs now (%s); a process that took over the number looks the same"
                  % (old, table[old][1] or "unnamed"))
        process = "pid %d has ended (zombie)" % old
    elif _exists(old):
        alive("pid %d, which its row records, exists but ps does not list it" % old)
    else:
        process = "no process %d" % old

    if not pane:
        pane_says = "the row records no pane"
    elif inside:
        pane_says = "pane %s runs the process being adopted" % pane
    elif row is None:
        pane_says = "no pane %s on the fleet's tmux server" % pane
    elif row[1] not in table:
        pane_says = "the process of pane %s has ended" % pane
    else:
        alive("its pane %s is open and runs something else (pid %d, %s); a pane that took over the id looks the same"
              % (pane, row[1], table[row[1]][1] or "unnamed"))
    for p, command in sorted(commands.items()):
        if _launch_lane(command) == name and not under(cand, p, table):
            alive("pid %d runs its launch script, in a pane of some tmux server" % p)
    held = session_holders(sid, table, commands, sessions, but=cand)
    if held:
        alive("its session %s runs in pid %s" % (sid, ", ".join(str(p) for p in held[:5])))
    blind = [p for p in sessions[1] if sid and not under(p, cand, table)]
    if blind:
        alive("the session record of pid %d can't be read, so it may run session %s; look again" % (blind[0], sid))
    named = name_holders(name, table, but=cand, role=_role(name, entry), sessions=sessions)
    if named:
        alive("pid %s runs under the name %s or was launched as it; if that is a leftover and not the desk, end it and "
              "look again" % (", ".join(str(p) for p in named[:5]), name))
    return {"process": process, "pane": pane_says, "session": "no other process holds session %s" % sid if sid
            else "the row records no session"}


def plan(name, entry, pane_rows, table, commands, pane=None, pid=None):
    """The session that would take this desk's row: {pane, pid, cli, start, command, session, proof}. Refused when that
    session is not one to adopt, or when the desk the row registers is not proven dead. It asks nothing about the caller."""
    import fleet_outbox
    role = _role(name, entry)
    c = check(name, entry, pane_rows, table)
    if pid is not None:
        if pid <= 1 or pid not in table:
            raise Refused("no process %d" % pid)
        cli = table[pid][1]
        if cli not in ((entry.get("cli"),) if entry.get("cli") else ()) + CLIS:
            raise Refused("pid %d runs %s, no fleet CLI (%s)" % (pid, cli or "an unnamed command", ", ".join(CLIS)))
        server = tmux_above(pid, table)
        if server:
            raise Refused("pid %d runs under tmux (pid %d): adopt it by its pane with --pane %%N, so the pane stays "
                          "bound" % (pid, server))
        kids = sorted(p for p, (_, comm) in table.items() if p != pid and comm in CLIS and under(p, pid, table))
        if kids:
            raise Refused("pid %d is the parent of CLI process %s: a daemon or wrapper that hosts sessions is never one "
                          "desk; pass the session's own pid" % (pid, ", ".join(str(k) for k in kids[:5])))
        cand = {"pane": None, "pid": pid, "cli": cli}
    elif pane:
        row = next((p for p in pane_rows if p[0] == pane), None)
        if not row:
            raise Refused("no pane %s on the fleet's tmux server" % pane)
        cpid = pane_cli(row[1], table, entry.get("cli"))
        if not cpid:
            raise Refused("pane %s runs no fleet CLI (%s)" % (pane, ", ".join(CLIS)))
        cand = {"pane": pane, "pid": cpid, "cli": table[cpid][1]}
    else:
        cands = c["candidates"]
        if not cands:
            raise Refused("no pane runs %s: no pane tagged @fleet-desk %s and none whose CLI names its session; pass "
                          "--pane %%N, or --pid N for a session outside tmux, or start it with fleet desks up --only %s"
                          % (name, role, name))
        if len(cands) > 1:
            raise Refused("%d panes could be %s: %s; pass --pane %%N to pick one" % (
                len(cands), name, ", ".join("%s (pid %d, %s)" % (x["pane"], x["pid"], x["cli"]) for x in cands)))
        cand = {k: cands[0][k] for k in ("pane", "pid", "cli")}
    where = "pane %s's session (pid %d)" % (cand["pane"], cand["pid"]) if cand["pane"] else "pid %d" % cand["pid"]
    if _held(cand["pid"], table, _taken(name)) or any(
            other != name and isinstance(e, dict) and e.get("status") not in GONE and cand["pane"]
            and e.get("pane") == cand["pane"] for other, e in load_roster().items()):
        raise Refused("%s is another live lane's session" % where)
    if c["state"] == REGISTERED:
        raise Refused("%s is registered already (%s): adopt never replaces a live desk" % (name, c["detail"]))
    lane = next((x for x in map(_launch_lane, (commands.get(p) for p in chain(cand["pid"], table))) if x), None)
    if lane and lane != name:
        raise Refused("%s is another lane's session: it runs under the launch script of %s" % (where, lane))
    other = other_desk(name, entry, pane_rows, table, commands)
    if other:
        raise Refused("%s (%s) is a live %s desk too, or can't be told from one: there is never more than one"
                      % (other + (role.upper(),)))
    command, sessions = commands.get(cand["pid"], ""), _sessions(table)
    if cand["pid"] in sessions[1]:
        raise Refused("the session record of %s can't be read, so it may be another lane's session; look again" % where)
    lane = lane_of_session(name, role, cand["pid"], command, sessions)
    if lane:
        raise Refused("%s is another lane's session: it runs the session or the name of %s" % (where, lane))
    sid, named = entry.get("session_id") or "", argv_sessions(command)
    if pid and sid and named and sid not in named:
        raise Refused("pid %d resumes session %s, not %s's session %s" % (pid, named[0], name, sid))
    try:
        roles = fleet_outbox._env_roles([cand["pid"]]).get(cand["pid"], [])
    except (OSError, subprocess.SubprocessError):
        raise Refused("the launch environment of %s can't be read, so nothing was adopted" % where)
    bad = [r.strip("'\";") for r in roles if r.strip("'\";").lower() != role]
    if bad:
        raise Refused("%s was launched with FLEET_ROLE=%s: a lane's session never becomes the %s desk"
                      % (where, bad[0], name))
    cand["proof"] = prove_dead(name, entry, cand["pid"], pane_rows, table, commands, sessions)
    cand["start"], cand["command"] = proc_start(cand["pid"]), command
    if cand["start"] is None:
        raise Refused("pid %d's start time can't be read, so nothing was adopted" % cand["pid"])
    cand["session"] = session_of(cand["pid"], cand["start"], command, sessions)
    return cand


def _look():
    """(pane rows, process table, command lines), or Refused when any of them can't be read."""
    pane_rows, table = snapshot()
    commands = None
    if table is not None:
        try:
            commands = proc_commands()
        except (OSError, subprocess.SubprocessError) as e:
            UNREAD["ps"] = "ps: %s" % (" ".join(str(e).split())[:200] or type(e).__name__)
    if pane_rows is None or table is None or commands is None:
        raise Refused("tmux or ps can't answer (%s), so it can't be told whether the desk is dead; nothing was adopted"
                      % ("; ".join(UNREAD[k] for k in sorted(UNREAD)) or "no reason given"))
    return pane_rows, table, commands


# ---- which command works now? (#895)

def own_cli(table, pane_rows):
    """(pane or None, pid) of the CLI session this process runs in, or None."""
    up = chain(os.getpid(), table)
    pid = next((p for p in up[1:] if table.get(p, (0, ""))[1] in CLIS), None)
    if not pid:
        return None
    return next((p[0] for p in pane_rows if p[1] in up), None), pid


def way_in(name):
    """What to run when a command wants the live desk NAME and the caller is not it: one sentence naming a command that
    works in the state found now. Each adopt command it names has passed plan(), the check adopt itself makes."""
    import fleet_pane_owner as po
    show = "`fleet desks status` shows it"
    who = "ROUTE or the human (in their own shell) runs "
    start = who + "`fleet desks up --only %s` to start it" % name if name == "DECIDE" or name != decide_name() else \
        "fleet desks up starts no desk of that name, so start it the way it was started; " + show
    try:
        pane_rows, table, commands = _look()
    except Refused as e:
        return "It can't be told now whether %s runs (%s); `fleet desks status` shows what is known" % (name, e)
    entry = load_roster().get(name)
    other = other_desk(name, entry, pane_rows, table, commands, certain=True)
    if other:
        return "The live desk is %s (%s): run this there; %s" % (other + (show,))
    if not isinstance(entry, dict):
        return "The roster has no %s row: %s" % (name, start)
    c, why = check(name, entry, pane_rows, table), ""
    try:
        desk_entry(name)
    except Refused as e:  # adopt would refuse this row for any session
        return "%s%s: %s" % (str(e)[0].upper(), str(e)[1:], show if c["state"] == REGISTERED else start)
    if c["state"] == REGISTERED:
        return "The live %s desk is %s: run this there; %s" % (name, "pane %s (pid %d)" % (
            entry["pane"], entry["pid"]) if entry.get("pane") else "pid %d, with no pane" % entry["pid"], show)
    sessions = _sessions(table)
    mine, cands = own_cli(table, pane_rows), [x["pane"] for x in c["candidates"]]
    holders = name_holders(name, table, role=_role(name, entry), sessions=sessions)
    if mine and mine[0] in cands:
        cands = [mine[0]]
    # the desk's own panes, else the caller's session, else whatever still runs the desk's session or name
    for look in (lambda: cands, lambda: [mine[0] or mine[1]] if mine else [],
                 lambda: [p for p in session_holders(entry.get("session_id"), table, commands, sessions)
                          if table.get(p, (0, ""))[1] in CLIS] or holders):
        cands, why, hows = look(), why, []
        for x in cands:
            how = {"pane": x} if isinstance(x, str) else {"pid": x}
            try:
                plan(name, entry, pane_rows, table, commands, **how)
                hows.append("" if [x] == [k["pane"] for k in c["candidates"]] else "--pane %s" % x if "pane" in how
                            else "--pid %d" % x)
            except Refused as e:
                why = " (no session was found that can be adopted: %s)" % e
        if hows:
            break
    if hows:
        here = mine and (mine[0] in cands or mine[1] in cands)
        text = repair_line(name, hows[0]) + "".join(", or " + adopt_command(name, h) for h in hows[1:])
        if here:
            text = ("If this session is the %s desk (resumed or started outside fleet desks up), %s; from inside this "
                    "session (a `!` command too) adopt is refused" % (name, text))
        return text
    state = po.state(name, entry["pane"], po.snapshot()) if entry.get("pane") else po.GONE
    if state == po.UNKNOWN:
        return "It can't be told whether pane %s is still %s's%s; `fleet desks status` shows what is known" % (
            entry["pane"], name, why)
    if state == po.OWN:
        # its session ended (its transcript may be gone too, so a restart can't resume it); close the pane, then start
        return "The pane of %s (%s) is open and the registered session does not run in it%s: %s`fleet stop %s` to " \
               "close it%s" % (name, entry["pane"], why, who, name, ", then " + start[len(who):]
                               if start.startswith(who) else "; " + start)
    if holders:  # fleet launch refuses a name that a running claude has
        start = "pid %s runs under that name or was launched as it, so end it first if it is a leftover and not the desk; " \
                "then %s" % (", ".join(str(p) for p in holders[:5]), start)
    return "The roster registers no running %s desk%s: %s" % (name, why, start)


# ---- adopt

def log_event(event, name, **fields):
    """One line of the adoption log. Raises OSError when it can't be written."""
    line = json.dumps({"at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), "event": event, "desk": name, **fields})
    fd = os.open(os.path.join(state_dir(), LOG), os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
    try:
        os.write(fd, (line + "\n").encode("utf-8"))
        os.fsync(fd)
    finally:
        os.close(fd)


def _who():
    """The caller, for the log."""
    import fleet_outbox
    out = {"env": {k: os.environ[k] for k in ("FLEET_ROLE", "FLEET_NAME") if os.environ.get(k)}, "pid": os.getppid()}
    try:
        kind, why, lane = fleet_outbox.resolve_caller_lane()
        out.update(by=lane or kind, why=why)
    except Exception as e:  # a caller that can't be traced is logged as that
        out.update(by="unknown", why=type(e).__name__)
    return out


def _old(entry):
    return {k: entry.get(k) for k in ("pid", "pane", "session_id", "mode", "status", "at", "adopted")}


def _refused(name, why, pane, pid, dry_run):
    """Log one refusal. It stays a refusal when the log can't be written, and says so."""
    entry = load_roster().get(name)
    try:
        log_event("refused", name, reason=str(why), caller=_who(), old=_old(entry) if isinstance(entry, dict) else None,
                  new={"pane": pane, "pid": pid}, dryRun=dry_run)
    except OSError as e:
        sys.stderr.write("fleet desks adopt %s: this refusal could not be logged: %s\n" % (name, type(e).__name__))


class _OneAtATime:
    """One takeover at a time per state dir: the second waits, then reads the row the first one wrote."""

    def __enter__(self):
        self.f = open(os.path.join(state_dir(), ".desk-adopt.lock"), "a")
        due = time.monotonic() + 30
        while True:
            try:
                fcntl.flock(self.f, fcntl.LOCK_EX | fcntl.LOCK_NB)
                return self
            except BlockingIOError:
                if time.monotonic() >= due:
                    self.f.close()
                    raise Refused("another adopt is running; nothing was adopted")
                time.sleep(.05)

    def __exit__(self, *_):
        self.f.close()


def _void(name, entry):
    """DECIDE only: no card shown and no send typed before the takeover counts after it."""
    if _role(name, entry) != "decide":
        return 0
    import fleet_outbox
    try:
        return fleet_outbox.void_for_takeover(name)
    except (fleet_outbox.Fail, OSError) as e:
        raise Refused("the earlier send cards could not be voided (%s), so nothing was adopted" % e)


def _shown_again(voided):
    return "; %d send card(s) are void all the same, so each needs a new card" % voided if voided else ""


def adopt(name, pane=None, dry_run=False, pid=None):
    """`fleet desks adopt DESK [--pane %N | --pid N]`; see the module doc for what it refuses."""
    import fleet_roster
    _role_gate()
    desk_entry(name)
    with _OneAtATime():
        entry = desk_entry(name)
        pane_rows, table, commands = _look()
        c = check(name, entry, pane_rows, table)
        if c["state"] == REGISTERED:
            row = next((p for p in pane_rows if p[0] == pane), None) if pane else None
            same = pid if pid is not None else (pane_cli(row[1], table, entry.get("cli")) if row else None)
            if not (pane or pid is not None) or (same and (same == entry["pid"] or pane and under(same, entry["pid"], table))):
                print("%s already registered: %s" % (name, c["detail"]))
                return 0
        cand = plan(name, entry, pane_rows, table, commands, pane, pid)
        by = _caller_gate(table, [cand])
        line = "%s: pane %s, pid %d (%s)" % (name, cand["pane"], cand["pid"], cand["cli"]) if cand["pane"] \
            else "%s: background pid %d (%s), no pane" % (name, cand["pid"], cand["cli"])
        if dry_run:
            print("would adopt " + line)
            return 0
        session, voided = cand["session"], []
        now = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        adopted = {"pid": cand["pid"], "start": cand["start"], "pane": cand["pane"], "at": now, "by": by}
        if not cand["pane"]:
            adopted["paneless"] = True
        who, new = _who(), {"pid": cand["pid"], "pane": cand["pane"], "start": cand["start"], "session_id": session}

        def take(roster):
            """Under the roster lock: nothing is voided or logged for a row that can't be locked or has changed. The proof
            is made again here, since another desk or lane may have registered while this waited for the lock."""
            row = roster.get(name)
            if not isinstance(row, dict) or _old(row) != _old(entry) or row.get("role") != entry.get("role"):
                raise Refused("the %s row changed meanwhile; nothing was adopted, so look again" % name)
            again = plan(name, row, *_look(), pane=cand["pane"], pid=None if cand["pane"] else cand["pid"])
            if any(again[k] != cand[k] for k in ("pid", "start", "session")):
                raise Refused("the session to adopt changed meanwhile; nothing was adopted, so look again")
            voided.append(_void(name, entry))
            try:  # before the row: no takeover without its line
                log_event("adopted", name, caller=dict(who, by=by), old=_old(entry), proof=again["proof"],
                          voidedCards=voided[0], new=new)
            except OSError as e:
                raise Refused("the takeover could not be logged (%s), so nothing was adopted%s" % (
                    type(e).__name__, _shown_again(voided[0])))
            row.update({"pid": cand["pid"], "pane": cand["pane"], "status": "live", "mode": "desk",
                        "role": _role(name, entry), "adopted": adopted})
            if session:
                row["session_id"] = session
            return roster

        try:
            fleet_roster.update(take)
        except (OSError, fleet_roster.RosterLockTimeout, fleet_roster.RosterUnreadable) as e:
            if (load_roster().get(name) or {}).get("adopted") != adopted:
                why = "the roster could not be written (%s), so nothing was adopted%s" % (
                    type(e).__name__, _shown_again(voided[0]) if voided else "")
                if voided:  # the line above says adopted: take it back
                    try:
                        log_event("not-adopted", name, reason=why, new=new)
                    except OSError:
                        why += "; the log still says adopted"
                raise Refused(why)
    voided = voided[0]
    if cand["pane"]:
        import fleet_pane_owner as po
        try:  # the tag the next look finds it by; a refusal leaves the adoption in place
            subprocess.run(po.tmux_argv("set-option", "-p", "-t", cand["pane"], "@fleet-desk", _role(name, entry)),
                           stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=15)
        except (OSError, subprocess.SubprocessError):
            pass
    print("adopted " + line + "; %speer_send from it now pass%s" % (
        ("previews and ", "") if _role(name, entry) == "decide" else ("", "es")))
    if voided:
        print("%d send card(s) from before are void: each draft needs a new card and a new send" % voided)
    return 0


def adopt_pid(name, pid, dry_run=False):
    """`fleet desks adopt DESK --pid N`: a desk session with no tmux pane, such as a Claude Code background job (#836)."""
    return adopt(name, None, dry_run, pid)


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
        name = argv[1] if argv[1] in load_roster() or argv[1] == decide_name() else argv[1].upper()
        pane, pid, dry, rest = None, None, False, argv[2:]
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
        if pane and pid is not None:
            sys.stderr.write("fleet desks adopt: --pane and --pid name the session two ways; pass one\n")
            return 2
        try:
            return adopt_pid(name, pid, dry) if pid is not None else adopt(name, pane, dry)
        except Refused as e:
            _refused(name, e, pane, pid, dry)
            sys.stderr.write("fleet desks adopt %s: refused: %s\n" % (name, e))
            return 1
    sys.stderr.write("usage: fleet desks adopt DESK [--pane %N | --pid N] [--dry-run]\n")
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))

"""Who really started this command, read from its process ancestry (issues #165, #1034).

Two users, one resolver: `fleet outbox` (who may approve or send, lib/fleet_outbox.py require_sender) and every way to
record a decision answer (lib/fleet_mesh.py answer_fence). resolve_caller() is the outbox's rule, answer_caller() the
one for answers. Python 3.9+, stdlib only.
"""
import calendar
import json
import os
import re
import stat
import subprocess
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)
import fleet_name_holder as nh  # noqa: E402  a process's exact argv
import fleet_rows  # noqa: E402
import fleet_desk_adopt as adoption  # noqa: E402  a desk session the kit lost track of, and its repair (issue #824)

state_dir = adoption.state_dir


def parse_iso(s):
    try:
        return calendar.timegm(time.strptime(str(s)[:19], "%Y-%m-%dT%H:%M:%S"))
    except (ValueError, TypeError):
        return None


# ---- who may approve or send (issue #165) ----------------------------------------------------------------------
#
# The caller is read from what a child process can't rewrite, never from its own env alone:
#   1. its process ancestry (/bin/ps by absolute path, so a PATH stub can't empty it), walked to pid 1;
#   2. the nearest ancestor that is a live roster lane's CLI process (roster.json "pid") names the lane; a lane with no
#      recorded pid (codex, opencode, kiro, agy) is named by its roster "pane": the tmux pane id of the chain's pane
#      process, asked of the tmux server itself (/proc TMUX_PANE on Linux, lsof's socket + list-panes elsewhere; macOS
#      ps -E can't read a /bin/sh pane's env), and that process must be the lane's own launch script (a pane id can be
#      another lane's after a tmux restart, issue #388). A desk row with a PID must match its registration time
#      and its pane and launch script when it has one. The roster role decides which send operation it may perform;
#   3. every ancestor's launch env (ps -E): a FLEET_ROLE there is fleet evidence. It can only refuse, never grant, so
#      `env -u FLEET_ROLE` (the parent lane still has it) and `FLEET_ROLE=outbox` (no outbox lane above) both fail;
#   4. a pane of the fleet's tmux server (a server that also hosts a live roster lane) that is no lane is not the
#      human's shell either, whatever its env says.
# The human's shell is a caller with no fleet evidence at all. If ps fails, the answer is no (fail closed).
# Limits (an accident guard, not a sandbox): a process that re-parents itself to launchd/init with a clean env, or a
# same-user process that edits roster.json or the outbox files, is not caught here. Point 3 is best-effort on macOS,
# where ps -E shows no env for some binaries (/bin/sh, /bin/sleep); points 2 and 4 are the real gate.

PS = "/bin/ps" if os.path.exists("/bin/ps") else "/usr/bin/ps"
GONE = ("parked", "stopped", "gone", "dead", "retired", "closed")
ENV_ROLE = re.compile(r"(?:^|\s)FLEET_ROLE=(\S*)")
PANE_ID = re.compile(r"^%\d+$")


def _ps(args):
    p = fleet_rows.run([PS] + args, capture_output=True, timeout=15, env={"LC_ALL": "C", "TZ": "UTC", "PATH": "/bin:/usr/bin"})
    if p.returncode != 0 and not p.stdout:
        raise OSError("ps exited %d" % p.returncode)
    return p.stdout


def _proc_table():
    """{pid: (ppid, comm)} for every process."""
    out = {}
    for ln in fleet_rows.split(_ps(["-axo", "pid=,ppid=,comm="])):
        f = ln.split(None, 2)
        if len(f) >= 2 and f[0].isdigit() and f[1].isdigit():
            out[int(f[0])] = (int(f[1]), f[2].strip() if len(f) > 2 else "")
    if not out:
        raise OSError("ps listed no processes")
    return out


def _chain(pid, table):
    """[pid, parent, ..., 1]; raises when the chain can't be traced to pid 1."""
    out, seen = [], set()
    while pid not in seen:
        seen.add(pid)
        out.append(pid)
        if pid <= 1:
            return out
        if pid not in table:
            raise OSError("pid %d vanished from ps while tracing the caller" % pid)
        pid = table[pid][0]
    raise OSError("process ancestry loops at pid %d" % pid)


def _launch_envs(pids):
    """{pid: launch env text} for these pids: /proc/<pid>/environ on Linux (exact), else ps -E (command words, then
    the env). Command words that look like NAME=x can only add refusals, never a grant."""
    out, rest = {}, []
    procfs = os.path.isdir("/proc/self")
    for pid in pids:
        try:
            with open("/proc/%d/environ" % pid, "rb") as f:
                out[pid] = " ".join(kv.decode("utf-8", "replace").replace(" ", "_") for kv in f.read().split(b"\0"))
        except PermissionError:
            if procfs:  # another user's process (init, sshd): no lane, and no env we may read
                out[pid] = ""
            else:
                rest.append(pid)
        except OSError:
            if procfs:  # it vanished while we traced it: fail closed like _chain
                raise OSError("pid %d vanished while reading its environment" % pid)
            rest.append(pid)
    # Darwin ps -E can stall on a multi-PID query even when each PID responds on its own.
    for pid in rest:
        line = _ps(["-wwE", "-o", "pid=,command=", "-p", str(pid)]).strip()
        fields = line.split(None, 1)
        if fields and fields[0] == str(pid):
            out[pid] = fields[1] if len(fields) > 1 else ""
    return out


def _env_roles(pids):
    """{pid: [FLEET_ROLE values in its launch env]}."""
    return {p: ENV_ROLE.findall(t) for p, t in _launch_envs(pids).items()}


def _is_tmux(comm):
    return os.path.basename(comm.split()[0] if comm else "").startswith("tmux")


def _tmux_server(chain, table):
    """The pid of the tmux server this chain runs under (the parent of its pane process), or None."""
    for pid in chain[1:]:
        if _is_tmux(table.get(pid, (0, ""))[1]):
            return pid
    return None


def _pane_proc(chain, table):
    """The chain's pane process (the child of its tmux server), or None."""
    for i, pid in enumerate(chain[1:], 1):
        if _is_tmux(table.get(pid, (0, ""))[1]):
            return chain[i - 1]
    return None


LSOF = next((p for p in ("/usr/sbin/lsof", "/usr/bin/lsof", "/sbin/lsof") if os.path.exists(p)), None)


def _pane_id(pane_pid, server_pid):
    """The tmux pane id (%N) of a pane process: /proc/<pid>/environ TMUX_PANE where /proc exists (tmux sets it at spawn,
    after any -e), else asked of the server over the socket and binary lsof finds for it. None when unknown."""
    try:
        with open("/proc/%d/environ" % pane_pid, "rb") as f:
            for kv in f.read().split(b"\0"):
                if kv.startswith(b"TMUX_PANE="):
                    v = kv[10:].decode("ascii", "replace")
                    return v if PANE_ID.match(v) else None
            return None
    except OSError:
        pass
    if not LSOF or not server_pid:
        return None
    clean = {"LC_ALL": "C", "PATH": "/bin:/usr/bin:/usr/sbin"}
    try:
        socks = fleet_rows.run([LSOF, "-a", "-p", str(server_pid), "-U", "-F", "n"], capture_output=True,
                               timeout=10, env=clean).stdout
        exe = fleet_rows.run([LSOF, "-a", "-p", str(server_pid), "-d", "txt", "-F", "n"], capture_output=True,
                             timeout=10, env=clean).stdout
    except (OSError, subprocess.SubprocessError):
        return None
    binary = next((ln[1:] for ln in fleet_rows.split(exe) if ln.startswith("n/") and _is_tmux(os.path.basename(ln[1:]))),
                  None)
    if not binary:
        return None
    for sock in (ln[1:] for ln in fleet_rows.split(socks) if ln.startswith("n/")):
        try:
            if not stat.S_ISSOCK(os.stat(sock).st_mode):
                continue
            out = fleet_rows.run([binary, "-S", sock, "list-panes", "-a", "-F", "#{pane_pid} #{pane_id}"],
                                 capture_output=True, timeout=10, env=dict(clean, HOME="/")).stdout
        except (OSError, subprocess.SubprocessError):
            continue
        for ln in fleet_rows.split(out):
            f = ln.split()
            if len(f) == 2 and f[0] == str(pane_pid) and PANE_ID.match(f[1]):
                return f[1]
    return None


def _pid_matches_registration(pid, entry, table):
    at = parse_iso(entry.get("at"))
    if at is None or pid not in table:
        return False
    try:
        raw = _ps(["-o", "lstart=", "-p", str(pid)]).strip()
        started = calendar.timegm(time.strptime(raw, "%a %b %d %H:%M:%S %Y"))
    except (OSError, ValueError, subprocess.SubprocessError):
        return False
    # ACP registers its host after it reaches ready (default timeout 180s).
    return 0 <= at - started <= 300


def _live_lanes(table):
    """Live roster identities and the verified desk PIDs with their expected panes."""
    try:
        with open(os.path.join(state_dir(), "roster.json")) as f:
            roster = json.load(f)
    except (OSError, ValueError, RecursionError):
        return {}, {}, {}
    by_pid, by_pane, desk_pids = {}, {}, {}
    adopted = ADOPTED[0] = set()
    for name, e in (roster.items() if isinstance(roster, dict) else ()):
        if not isinstance(e, dict) or e.get("status") in GONE:
            continue
        who = (e.get("name") or name, (e.get("role") or "").lower())
        pid = e.get("pid")
        if isinstance(pid, int) and pid > 1 and pid in table:
            by_pid[pid] = who
            if who[1] in ("decide", "outbox") and _pid_matches_registration(pid, e, table):
                desk_pids[pid] = e.get("pane")
            elif who[1] in ("decide", "outbox") and adoption.adoption_ok(e, pid, table) \
                    and PANE_ID.match(e.get("pane") or "") and e["adopted"].get("pane") == e.get("pane"):
                # issue #824: `fleet desks adopt` registered this pid; it must still run in the pane adopted with it
                desk_pids[pid] = e["pane"]
                adopted.add(pid)
            elif who[1] in ("decide", "outbox") and e.get("pane") is None and adoption.adoption_ok(e, pid, table) \
                    and _no_tmux_above(pid, table) and _paneless_live(e, table):
                # #836: `fleet desks adopt --pid` registered a desk with no pane (a background job); it must still
                # have no tmux above it, so a pane-bound session can never pass as pane-less. The same rule
                # (lib/fleet_pane_owner.py paneless_state) makes desks up, tick, cleanup and the mesh count it live
                desk_pids[pid] = None
                adopted.add(pid)
        if (not pid and isinstance(e.get("pane"), str) and PANE_ID.fullmatch(e["pane"])):
            by_pane.setdefault(e["pane"], []).append(who)
    return by_pid, by_pane, desk_pids


def _paneless_live(entry, table):
    import fleet_pane_owner
    try:
        return fleet_pane_owner.paneless_state(entry, table) == fleet_pane_owner.PANELESS
    except Exception:
        return False


def _no_tmux_above(pid, table):
    """#836: no tmux process above pid; False when its ancestry can't be traced."""
    try:
        return _tmux_server(_chain(pid, table), table) is None
    except OSError:
        return False


ADOPTED = [set()]  # the desk pids the last _live_lanes() took on an adoption record (issue #824), not a launch


def _pane_lane(pane_pid, rows):
    """Issue #388: which of the rows recorded on one pane id this pane process belongs to: the one whose launch script
    (`bash <state>/launch/<NAME>.sh`) it runs. None when it runs none of them."""
    cmd = _ps(["-ww", "-o", "command=", "-p", str(pane_pid)]).strip().rstrip("'\"")
    for who in rows:
        script = os.path.join(state_dir(), "launch", "%s.sh" % who[0])
        if any(cmd.endswith(" " + p) for p in (script, os.path.realpath(script))):
            return who
    return None


def _fleet_servers(by_pid, table):
    """The fleet's tmux servers: the ones hosting a live roster lane's CLI pid."""
    servers = set()
    for pid in by_pid:
        try:
            servers.add(_tmux_server(_chain(pid, table), table))
        except OSError:
            continue
    servers.discard(None)
    return servers


def _in_desk_pane(who, top, chain, table, desk_pids):
    """A registered desk pid still runs in the pane and launch script the roster names (or has no pane to check)."""
    if not desk_pids[top]:
        return True
    pane = _pane_proc(chain, table)
    return bool(pane) and _pane_id(pane, _tmux_server(chain, table)) == desk_pids[top] \
        and (top in ADOPTED[0] or _pane_lane(pane, [who]) == who)


def resolve_caller():
    """Resolve a privileged desk from ancestry and the live roster."""
    kind, why, _ = resolve_caller_lane()
    return kind, why


def resolve_caller_lane():
    """resolve_caller, plus the roster lane's name when one is above the caller (issue #777), else None."""
    table = _proc_table()
    chain = _chain(os.getpid(), table)
    by_pid, by_pane, desk_pids = _live_lanes(table)
    server = _tmux_server(chain, table)
    fleet_servers = _fleet_servers(by_pid, table)
    lane = next((p for p in chain if p in by_pid), None)
    who, top = (by_pid[lane], lane) if lane else (None, None)
    if who and who[1] in ("decide", "outbox") and top in desk_pids and not _in_desk_pane(who, top, chain, table, desk_pids):
        return "lane", "the live desk pid is outside its registered launch pane", who[0]
    if not who or (who[1] in ("decide", "outbox") and top not in desk_pids):
        who, top = None, None
        # Lanes without a recorded CLI pid (codex, opencode, kiro, agy) are named by their roster pane: the tmux pane id
        # of the chain's pane process, asked of the server itself (never from the caller's TMUX/TMUX_PANE). Only
        # trusted on a fleet server, or when no fleet server is known.
        pane = _pane_proc(chain, table)
        if pane and (not fleet_servers or server in fleet_servers):
            pid_ = _pane_id(pane, server)
            if pid_ in by_pane:
                who, top = _pane_lane(pane, by_pane[pid_]), pane
                if not who:  # recorded for a lane, but not shown to be its pane: never the OUTBOX lane, nor the human
                    return "lane", "it runs in pane %s, which the roster gives to %s but which does not run its launch " \
                                   "script" % (pid_, ", ".join(sorted(w[0] for w in by_pane[pid_]))), None
    envs = _env_roles(chain[:chain.index(top) + 1] if top else chain)
    seen = sorted({r.strip("'\";") for rs in envs.values() for r in rs}, key=str.lower)
    if who:
        name, role = who
        if role not in ("decide", "outbox"):
            return "lane", "it runs under lane %s (roster role %s, pid %d)" % (name, role or "none", top), name
        bad = [r for r in seen if r.lower() != role]
        if bad:
            return "lane", "it runs under %s but an ancestor was launched as %s" % (name, bad[0]), name
        return role, "%s lane %s (pid %d)" % (role.upper(), name, top), name
    if seen:
        return "lane", "an ancestor process was launched with FLEET_ROLE=%s and no authorized desk is above it" % seen[0], None
    if server and server in fleet_servers:
        return "lane", "it runs in a pane of the fleet's tmux server (pid %d, which hosts live lanes) that is no " \
                       "lane" % server, None
    return "human", "no fleet lane, fleet launch env or fleet tmux pane above it", None


# ---- who may record a decision answer (issue #1034) ------------------------------------------------------------
#
# lib/fleet_mesh.py answer_fence checks the caller's own settings first; this reads the ancestry and can only refuse
# more. It differs from the outbox rule in what it lets through, because an answer has more honest ways in than a send:
#   refused   a live lane above that isn't DECIDE, a schedule job, a `fleet tick` (its hooks included), a side run, an
#             ancestor launched with another role, and an ancestry that can't be read;
#   accepted  everything else, under the label the answer keeps (CALLERS), so an odd one can be found later.

CALLERS = {
    "decide": "the DECIDE desk, its registered process and pane found above the command",
    "decide-unverified": "a DECIDE session the roster can't vouch for (resumed by hand, or not registered)",
    "info-pane": "the kit's info pane",
    "page": "the page: the Fleet UI hub or `fleet decisions serve`",
    "fleet-pane": "a pane or popup on the fleet's tmux server that is no lane",
    "terminal": "a terminal with no lane above it",
    "no-terminal": "no lane above it, but no terminal either (a script, an app)",
}
ENV_SIDE = re.compile(r"(?:^|\s)FLEET_SIDE=(\S+)")
SERVERS = ("fleet_ui.py", "fleet_app.py", "fleet_decisions.py", "fleet_learn.py", "fleet_learn_serve.py")


class NotAllowed(PermissionError):
    """Why this caller can't record an answer."""


def _commands(pids):
    """{pid: (has a terminal, its argv)}; the argv is exact for the user's own processes, else ps's text split."""
    out = {}
    for ln in fleet_rows.split(_ps(["-ww", "-o", "pid=,tty=,command=", "-p", ",".join(str(p) for p in pids)])):
        f = ln.split(None, 2)
        if len(f) >= 2 and f[0].isdigit():
            argv = (nh.procargs(int(f[0])) or ([], []))[0]
            out[int(f[0])] = (not f[1].startswith("?") and f[1] != "-", argv or (f[2].split() if len(f) > 2 else []))
    return out


def _script(argv):
    """(script name, its first argument) of a process: the script its interpreter runs, or the program itself. The text
    after `-c` is another command's, so it names nothing."""
    for i, word in enumerate(argv):
        if i and word in ("-c", "-m"):
            break
        if (i and not word.startswith("-")) or (not i and os.path.basename(word).startswith("fleet")):
            return os.path.basename(word), argv[i + 1] if len(argv) > i + 1 else ""
    return "", ""


def _unattended(scripts):
    for name, verb in scripts:
        if name == "fleet_schedule.py" and verb in ("run", "job"):
            return "it runs under the fleet's schedule"
        if name in ("fleet", "fleet-lifecycle") and verb == "tick":
            return "it runs under `fleet tick` or one of its hooks"
    return None


def answer_caller():
    """The CALLERS label of whoever started this command; NotAllowed when it may not record a decision answer."""
    try:
        return _answer_caller()
    except (OSError, subprocess.SubprocessError) as e:
        if isinstance(e, NotAllowed):
            raise
        raise NotAllowed("the processes above this command can't be read (%s), so it can't be told who is answering. "
                         "Try again, or answer in DECIDE" % (e or type(e).__name__))


def _answer_caller():
    table = _proc_table()
    chain = _chain(os.getpid(), table)
    commands = _commands(chain)
    scripts = [_script(commands[p][1]) for p in chain if p in commands]
    why = _unattended(scripts)
    if why:
        raise NotAllowed(why)
    by_pid, by_pane, desk_pids = _live_lanes(table)
    server = _tmux_server(chain, table)
    fleet_servers = _fleet_servers(by_pid, table)
    top = next((p for p in chain if p in by_pid), None)
    who = by_pid.get(top)
    verified = bool(who) and who[1] == "decide" and top in desk_pids \
        and _in_desk_pane(who, top, chain, table, desk_pids)
    pane = _pane_proc(chain, table)
    if not who and by_pane and pane and (not fleet_servers or server in fleet_servers):
        rows = by_pane.get(_pane_id(pane, server)) or []
        who = _pane_lane(pane, rows) if rows else None
        if who:
            top, verified = pane, who[1] == "decide"
        elif any(w[1] != "decide" for w in rows):
            raise NotAllowed("it runs in a pane the roster gives to lane %s" % ", ".join(sorted(w[0] for w in rows)))
    if who and who[1] != "decide":
        raise NotAllowed("it runs under lane %s (role %s)" % (who[0], who[1] or "none"))
    info_pane = any(name == "fleet_burn_pane.py" for name, _ in scripts)
    above = chain[:chain.index(top) + 1] if who else chain
    kit_pane = os.path.realpath(os.path.join(HERE, "fleet_burn_pane.py"))
    if not who and server and (server in fleet_servers or any(
            os.path.realpath(w) == kit_pane for p in chain if p in commands for w in commands[p][1][1:3])):
        # That server keeps the settings of whoever started it, often a lane. They say nothing about its panes.
        above = chain[:chain.index(server)]
    envs = _launch_envs(above)
    roles = {r.strip("'\";") for text in envs.values() for r in ENV_ROLE.findall(text)} - {""}
    other = sorted(r for r in roles if r.lower() != "decide")
    if other:
        raise NotAllowed("a process above it was launched as role %s" % other[0])
    if any(side.strip("'\";") for text in envs.values() for side in ENV_SIDE.findall(text)):
        raise NotAllowed("it runs under a side run")
    if who or roles:
        return "decide" if verified else "decide-unverified"
    if info_pane:
        return "info-pane"
    if any(name in SERVERS and verb in ("serve", "alias") for name, verb in scripts):
        return "page"
    if server and server in fleet_servers:
        return "fleet-pane"
    return "terminal" if any(commands[p][0] for p in chain if p in commands) else "no-terminal"

#!/usr/bin/env python3
"""fleet outbox: the OUTBOX desk's list of every outbound message to people (issue #151).

One list, one state per message: drafted, verified, staged, sent, dropped, stale. Lanes hand drafts to OUTBOX
(`fleet outbox add`), not to DECIDE. Nothing here sends unless the box turned sending on AND the human typed "send"
for that exact message: off by default, and a peer message or a stage request never counts.

  fleet outbox add ID --chat C [--topic T] [--text-file F|-] [--sha HEX] [--from LANE] [--join OLD|--separate]
        record a draft (state drafted). With text, the body is kept locally (mode 600) and only its sha256 goes in
        the ledger and log. Guard: a chat that already holds another open draft (drafted, verified or staged) is
        refused with an ASK line, exit 3, instead of overwriting it: --join OLD drops OLD into ID, --separate keeps
        both. Re-adding an open ID with new text records the new hash (staged -> stale)
  fleet outbox verify ID            drafted|stale -> verified (pins the hash)
  fleet outbox stage ID             runs the adapter's stage command when one is set (it fills a compose box; it never
                                    sends), then state staged with the staged hash
  fleet outbox drop ID [--reason R]
  fleet outbox mark-sent ID [--message MID] [--by WHO]
                                    the human sent it by hand (sync does this too when the adapter says so)
  fleet outbox ll [--all] [--json]  every unsent message: id, chat, state, age, flags, one line of text (local only)
  fleet outbox show ID [--json]
  fleet outbox sync [--json]        reconcile against the chat app through the adapter: states, sent message ids,
                                    duplicates in one chat, compose-box text no draft owns, replies since staging
  fleet outbox approve ID --words "<the human's words>" [--by WHO] [--decision DID]
                                    the human typed "send" for this message (OUTBOX or the human's shell only, read
                                    from the process ancestry and roster, not FLEET_ROLE: see require_sender). A
                                    single-use approval bound to the message's current hash; the words must contain
                                    "send". Logged with the words: who, when, which message
  fleet outbox send ID              refused unless outbox.json send.enabled is true, the caller is OUTBOX or the
                                    human's shell, and an unused approval matches the message's current hash. Runs
                                    send.command, marks the message sent with the message id it prints
  fleet outbox log [--json]         the append-only log: ids and hashes, never bodies
  fleet outbox config               the resolved config (send on or off, adapter commands)

Config: $FLEET_OUTBOX_CONFIG, else ${FLEET_CONFIG_DIR:-${XDG_CONFIG_HOME:-~/.config}/fleet}/outbox.json:
  {"adapter": {"format": "fleet"|"whosaid", "list": [argv], "stage": [argv, "{id}"], "reconcile": [argv]},
   "send": {"enabled": false, "command": [argv, "{id}", "{approval}", "{approval_file}"], "unconfirmed_exit": [3]}}
  The send command's last stdout line may be JSON with messageId|message_id|mid. An exit code in unconfirmed_exit means
  it pressed send but could not confirm: the message is marked sent with flag send-unconfirmed (never retried).
  {approval_file} is a JSON file {id, hash, words, by, decision_id, at, approval} written by approve.
  No file: no adapter (the ledger alone) and sending off. docs/outbox.example.json has a whosaid example.
State: $FLEET_STATE/outbox/ (ledger.json, log.jsonl, approvals.jsonl, bodies/<id>.md).
Env: FLEET_STATE, FLEET_ROLE (can refuse, never grants), FLEET_NAME, CODEX_THREAD_ID / CODEX_SESSION_ID (set: a codex
session, so an empty FLEET_ROLE is not the human's shell; issue #175), FLEET_NOW (a fixed clock, tests),
FLEET_OUTBOX_TIMEOUT (adapter, 120 s).
"""
import argparse
import fcntl
import hashlib
import json
import os
import re
import stat
import subprocess
import sys
import time
import uuid

STATE = os.environ.get("FLEET_STATE") or os.path.join(
    os.environ.get("XDG_STATE_HOME") or os.path.join(os.path.expanduser("~"), ".local", "state"), "fleet")
ODIR = os.path.join(STATE, "outbox")
LEDGER = os.path.join(ODIR, "ledger.json")
LOG = os.path.join(ODIR, "log.jsonl")
APPROVALS = os.path.join(ODIR, "approvals.jsonl")
BODIES = os.path.join(ODIR, "bodies")
LOCK = os.path.join(ODIR, ".lock")

STATES = ("drafted", "verified", "staged", "sent", "dropped", "stale")
OPEN = ("drafted", "verified", "staged", "stale")
ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:@-]{0,127}$")
SEND_WORD = re.compile(r"\bsend\b", re.I)
# FLEET_ROLE values that don't refuse at once. The env alone never grants: require_sender() also checks the
# process ancestry against the roster (issue #165)
SENDER_ROLES = ("outbox", "")
# env codex sets in every shell it spawns: an empty FLEET_ROLE with one of these is a codex agent, not the human
CODEX_SESSION_VARS = ("CODEX_THREAD_ID", "CODEX_SESSION_ID")


class Fail(Exception):
    pass


def now():
    v = os.environ.get("FLEET_NOW")
    return float(v) if v else time.time()


def iso(t=None):
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now() if t is None else t))


def parse_iso(s):
    try:
        import calendar
        return calendar.timegm(time.strptime(str(s)[:19], "%Y-%m-%dT%H:%M:%S"))
    except (ValueError, TypeError):
        return None


def age(s):
    t = parse_iso(s)
    if t is None:
        return "?"
    d = max(0, int(now() - t))
    if d < 3600:
        return "%dm" % (d // 60)
    if d < 86400:
        return "%dh" % (d // 3600)
    return "%dd" % (d // 86400)


def config_path():
    if os.environ.get("FLEET_OUTBOX_CONFIG"):
        return os.environ["FLEET_OUTBOX_CONFIG"]
    d = os.environ.get("FLEET_CONFIG_DIR") or os.path.join(
        os.environ.get("XDG_CONFIG_HOME") or os.path.join(os.path.expanduser("~"), ".config"), "fleet")
    return os.path.join(d, "outbox.json")


def load_config():
    p = config_path()
    cfg = {}
    if os.path.exists(p):
        try:
            with open(p) as f:
                cfg = json.load(f)
        except (OSError, ValueError) as e:
            raise Fail("outbox config %s: %s" % (p, e))
        if not isinstance(cfg, dict):
            raise Fail("outbox config %s: not a JSON object" % p)
    ad = cfg.get("adapter") or {}
    sd = cfg.get("send") or {}
    for k in ("list", "stage", "reconcile"):
        v = ad.get(k)
        if v is not None and not (isinstance(v, list) and v and all(isinstance(x, str) for x in v)):
            raise Fail("outbox config %s: adapter.%s must be a non-empty argv list of strings" % (p, k))
    if ad.get("format", "fleet") not in ("fleet", "whosaid"):
        raise Fail("outbox config %s: adapter.format must be fleet or whosaid" % p)
    # send is on only for a literal true: "true", 1 or "yes" leave it off
    enabled = sd.get("enabled") is True
    cmd = sd.get("command")
    if enabled and not (isinstance(cmd, list) and cmd and all(isinstance(x, str) for x in cmd)):
        raise Fail("outbox config %s: send.enabled is true but send.command is not an argv list" % p)
    unc = sd.get("unconfirmed_exit") or []
    if not (isinstance(unc, list) and all(isinstance(x, int) and not isinstance(x, bool) and x > 0 for x in unc)):
        raise Fail("outbox config %s: send.unconfirmed_exit must be a list of exit codes > 0" % p)
    return {"path": p, "exists": os.path.exists(p), "adapter": {"format": ad.get("format", "fleet"),
            "list": ad.get("list"), "stage": ad.get("stage"), "reconcile": ad.get("reconcile")},
            "send": {"enabled": enabled, "command": cmd if enabled else None, "unconfirmed_exit": unc}}


# ---- storage ------------------------------------------------------------------------------------------------

def _mkdirs():
    os.makedirs(BODIES, mode=0o700, exist_ok=True)
    try:
        os.chmod(ODIR, 0o700)
    except OSError:
        pass


class Locked:
    def __enter__(self):
        _mkdirs()
        self.f = open(LOCK, "a")
        fcntl.flock(self.f, fcntl.LOCK_EX)
        return self

    def __exit__(self, *a):
        fcntl.flock(self.f, fcntl.LOCK_UN)
        self.f.close()


def load_ledger():
    try:
        with open(LEDGER) as f:
            d = json.load(f)
        return d if isinstance(d, dict) else {}
    except (OSError, ValueError):
        return {}


def save_ledger(d):
    tmp = LEDGER + ".tmp.%d" % os.getpid()
    with open(tmp, "w") as f:
        json.dump(d, f, indent=1, sort_keys=True)
    os.replace(tmp, LEDGER)


def append(path, row):
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
    with os.fdopen(fd, "a") as f:
        f.write(json.dumps(row, sort_keys=True) + "\n")


def read_jsonl(path):
    out = []
    try:
        with open(path) as f:
            for line in f:
                line = line.strip()
                if line:
                    try:
                        out.append(json.loads(line))
                    except ValueError:
                        pass
    except OSError:
        pass
    return out


def who():
    return os.environ.get("FLEET_NAME") or "human"


def log(event, m, **kw):
    row = {"at": iso(), "event": event, "id": m.get("id"), "chat": m.get("chat"), "sha": m.get("sha"), "by": who()}
    row.update({k: v for k, v in kw.items() if v is not None})
    append(LOG, row)


def body_path(mid):
    return os.path.join(BODIES, mid.replace("/", "_").replace(":", "_") + ".md")


def first_line(mid, m):
    if m.get("line"):
        return m["line"]
    try:
        with open(body_path(mid)) as f:
            for line in f:
                if line.strip():
                    return line.strip()[:80]
    except OSError:
        pass
    return ""


def check_id(mid):
    if not ID_RE.match(mid or ""):
        raise Fail("bad message id %r (letters, digits, . _ : @ -, up to 128)" % mid)


def get(d, mid):
    if mid not in d:
        raise Fail("no message %s in the outbox (fleet outbox ll --all)" % mid)
    return d[mid]


def set_state(m, st):
    m["state"] = st
    m["updatedAt"] = iso()


# ---- who may approve or send (issue #165) ----------------------------------------------------------------------
#
# The caller is read from what a child process can't rewrite, never from its own env alone:
#   1. its process ancestry (/bin/ps by absolute path, so a PATH stub can't empty it), walked to pid 1;
#   2. the nearest ancestor that is a live roster lane's CLI process (roster.json "pid") names the lane; a lane with no
#      recorded pid (codex, opencode, kiro, agy) is named by its roster "pane": the tmux pane id of the chain's pane
#      process, asked of the tmux server itself (/proc TMUX_PANE on Linux, lsof's socket + list-panes elsewhere; macOS
#      ps -E can't read a /bin/sh pane's env), and that process must be the lane's own launch script (a pane id can be
#      another lane's after a tmux restart, issue #388). Only a lane whose roster role is outbox may approve or send;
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


def caller_role():
    return os.environ.get("FLEET_ROLE", "")


def codex_session():
    """The codex session id when this process runs inside a codex tool call, else "". Codex (0.166.0, PROVEN) sets
    CODEX_THREAD_ID and CODEX_SESSION_ID in every shell it spawns, bypass mode included."""
    for k in CODEX_SESSION_VARS:
        if os.environ.get(k):
            return os.environ[k]
    return ""


def _ps(args):
    p = subprocess.run([PS] + args, capture_output=True, text=True, timeout=15, env={"LC_ALL": "C", "PATH": "/bin:/usr/bin"})
    if p.returncode != 0 and not p.stdout:
        raise OSError("ps exited %d" % p.returncode)
    return p.stdout


def _proc_table():
    """{pid: (ppid, comm)} for every process."""
    out = {}
    for ln in _ps(["-axo", "pid=,ppid=,comm="]).splitlines():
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
    if rest:
        for ln in _ps(["-wwE", "-o", "pid=,command=", "-p", ",".join(str(p) for p in rest)]).splitlines():
            f = ln.strip().split(None, 1)
            if f and f[0].isdigit():
                out[int(f[0])] = f[1] if len(f) > 1 else ""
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
        socks = subprocess.run([LSOF, "-a", "-p", str(server_pid), "-U", "-F", "n"], capture_output=True, text=True,
                               timeout=10, env=clean).stdout
        exe = subprocess.run([LSOF, "-a", "-p", str(server_pid), "-d", "txt", "-F", "n"], capture_output=True,
                             text=True, timeout=10, env=clean).stdout
    except (OSError, subprocess.SubprocessError):
        return None
    binary = next((ln[1:] for ln in exe.splitlines() if ln.startswith("n/") and _is_tmux(os.path.basename(ln[1:]))),
                  None)
    if not binary:
        return None
    for sock in (ln[1:] for ln in socks.splitlines() if ln.startswith("n/")):
        try:
            if not stat.S_ISSOCK(os.stat(sock).st_mode):
                continue
            out = subprocess.run([binary, "-S", sock, "list-panes", "-a", "-F", "#{pane_pid} #{pane_id}"],
                                 capture_output=True, text=True, timeout=10, env=dict(clean, HOME="/")).stdout
        except (OSError, subprocess.SubprocessError):
            continue
        for ln in out.splitlines():
            f = ln.split()
            if len(f) == 2 and f[0] == str(pane_pid) and PANE_ID.match(f[1]):
                return f[1]
    return None


def _live_lanes(table):
    """({pid: (name, role)}, {pane: [(name, role)]}) for roster entries that are not parked: by CLI pid when that
    process is alive (claude lanes record it), and by tmux pane id (every lane records it)."""
    try:
        with open(os.path.join(STATE, "roster.json")) as f:
            roster = json.load(f)
    except (OSError, ValueError):
        return {}, {}
    by_pid, by_pane = {}, {}
    for name, e in (roster.items() if isinstance(roster, dict) else ()):
        if not isinstance(e, dict) or e.get("status") in GONE:
            continue
        who = (e.get("name") or name, (e.get("role") or "").lower())
        pid = e.get("pid")
        if isinstance(pid, int) and pid > 1 and pid in table:
            by_pid[pid] = who
        if isinstance(e.get("pane"), str) and PANE_ID.match(e["pane"]):
            by_pane.setdefault(e["pane"], []).append(who)
    return by_pid, by_pane


def _pane_lane(pane_pid, rows):
    """Issue #388: which of the rows recorded on one pane id this pane process belongs to: the one whose launch script
    (`bash <state>/launch/<NAME>.sh`) it runs. None when it runs none of them."""
    cmd = _ps(["-ww", "-o", "command=", "-p", str(pane_pid)]).strip().rstrip("'\"")
    for who in rows:
        script = os.path.join(STATE, "launch", "%s.sh" % who[0])
        if any(cmd.endswith(" " + p) for p in (script, os.path.realpath(script))):
            return who
    return None


def resolve_caller():
    """(kind, detail): kind is "outbox" (the OUTBOX lane), "human" (no fleet evidence) or "lane" (anything else)."""
    table = _proc_table()
    chain = _chain(os.getpid(), table)
    by_pid, by_pane = _live_lanes(table)
    server = _tmux_server(chain, table)
    # the fleet's tmux servers: the ones hosting a live roster lane's CLI pid
    fleet_servers = set()
    for pid in by_pid:
        try:
            fleet_servers.add(_tmux_server(_chain(pid, table), table))
        except OSError:
            continue
    fleet_servers.discard(None)
    lane = next((p for p in chain if p in by_pid), None)
    who, top = (by_pid[lane], lane) if lane else (None, None)
    if not who:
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
                                   "script" % (pid_, ", ".join(sorted(w[0] for w in by_pane[pid_])))
    envs = _env_roles(chain[:chain.index(top) + 1] if top else chain)
    seen = sorted({r.strip("'\";") for rs in envs.values() for r in rs}, key=lambda r: (r.lower() == "outbox", r))
    if who:
        name, role = who
        if role != "outbox":
            return "lane", "it runs under lane %s (roster role %s, pid %d)" % (name, role or "none", top)
        bad = [r for r in seen if r.lower() != "outbox"]
        if bad:
            return "lane", "it runs under OUTBOX lane %s but a process in between was launched as %s" % (name, bad[0])
        return "outbox", "OUTBOX lane %s (pid %d)" % (name, top)
    if seen:
        return "lane", "an ancestor process was launched with FLEET_ROLE=%s and no live OUTBOX lane is above it" % seen[0]
    if server and server in fleet_servers:
        return "lane", "it runs in a pane of the fleet's tmux server (pid %d, which hosts live lanes) that is no " \
                       "lane" % server
    return "human", "no fleet lane, fleet launch env or fleet tmux pane above it"


def require_sender(verb):
    r = caller_role()
    # issue #175: an empty role means the human's own shell, but not inside a codex session. A codex lane that drops
    # FLEET_ROLE (`env -u FLEET_ROLE ...`) would otherwise pass as the human; codex profiles have no deny list of their
    # own and the execpolicy rule only matches the plain command, so this check fails closed.
    if r == "" and codex_session():
        raise Fail("%s: FLEET_ROLE is empty inside a codex session (%s), so this is not the human's own shell; only "
                   "OUTBOX or the human's own shell may %s. Hand the draft to OUTBOX with fleet outbox add and "
                   "peer_send" % (verb, codex_session(), verb))
    if r not in SENDER_ROLES:
        raise Fail("%s: only OUTBOX or the human's own shell may %s (this lane's role is %s); hand the draft to "
                   "OUTBOX with fleet outbox add and peer_send" % (verb, verb, r))
    try:
        kind, why = resolve_caller()
    except (OSError, subprocess.SubprocessError) as e:
        raise Fail("%s: could not tell who is calling (%s), so no; run it from OUTBOX or the human's own shell"
                   % (verb, e))
    if kind == "lane" or (r == "outbox" and kind != "outbox"):
        raise Fail("%s: only OUTBOX or the human's own shell may %s, and %s (FLEET_ROLE in the env is not trusted); "
                   "hand the draft to OUTBOX with fleet outbox add and peer_send" % (verb, verb, why))
    return kind


# ---- adapter ------------------------------------------------------------------------------------------------

def run_adapter(argv, mid=None, approval=None, approval_file=None, ok=(0,), with_rc=False):
    argv = [a.replace("{id}", mid or "").replace("{approval_file}", approval_file or "")
            .replace("{approval}", approval or "") for a in argv]
    try:
        p = subprocess.run(argv, capture_output=True, text=True,
                           timeout=float(os.environ.get("FLEET_OUTBOX_TIMEOUT", "120")))
    except (OSError, subprocess.TimeoutExpired) as e:
        raise Fail("adapter command %s: %s" % (argv[0], e))
    if p.returncode not in ok:
        raise Fail("adapter command %s exited %d: %s" % (argv[0], p.returncode, (p.stderr or p.stdout).strip()[:300]))
    return (p.returncode, p.stdout) if with_rc else p.stdout


WHOSAID_STATE = {"drafting": "drafted", "verified": "verified", "staged": "staged",
                 "verified, changed since staged": "stale", "stale, edited after verify": "stale",
                 "dropped": "dropped", "merged": "dropped", "sent": "sent"}


def normalize(fmt, raw):
    """adapter list output -> (messages, compose). fleet format: a list of messages or {messages, compose}."""
    try:
        data = json.loads(raw or "[]")
    except ValueError as e:
        raise Fail("adapter list did not print JSON: %s" % e)
    compose = []
    if isinstance(data, dict):
        compose = data.get("compose") or []
        data = data.get("messages") or []
    if not isinstance(data, list):
        raise Fail("adapter list: expected a JSON list")
    out = []
    for r in data:
        if not isinstance(r, dict) or not r.get("id"):
            continue
        if fmt == "whosaid":
            st = str(r.get("state") or "")
            sm = r.get("sent_message")
            # whosaid's hashes are opaque strings (a sha256 prefix over the draft, claims, pages and mentions)
            m = {"id": str(r["id"]), "chat": r.get("to"), "topic": r.get("topic"), "sha": r.get("content_hash"),
                 "stagedSha": r.get("staged_hash"), "stagedAt": r.get("staged_at"), "threadId": r.get("thread_id"),
                 "state": "sent" if st.startswith("sent") or st.startswith("edit") else WHOSAID_STATE.get(st, "drafted"),
                 "messageId": (sm.get("mid") or sm.get("message_id")) if isinstance(sm, dict) else sm,
                 "from": (r.get("owner") or {}).get("lane") or (r.get("owner") or {}).get("sessionId"),
                 "updatedAt": r.get("updated_at"), "replied": r.get("replied_since_staged")}
            if st == "verified, changed since staged":
                m["flag"] = "changed-since-staged"
        else:
            m = {k: r.get(k) for k in ("id", "chat", "topic", "state", "sha", "line", "messageId", "from",
                                       "updatedAt", "replied")}
            if m["state"] not in STATES:
                m["state"] = "drafted"
        out.append(m)
    return out, [c for c in compose if isinstance(c, dict) and c.get("chat")]


# ---- verbs --------------------------------------------------------------------------------------------------

def open_in_chat(d, chat, but=None):
    return sorted((x for x in d.values() if x.get("chat") == chat and x.get("state") in OPEN and x["id"] != but
                   and not x.get("orphan")), key=lambda x: x.get("createdAt") or "")


def cmd_add(a):
    check_id(a.id)
    text = None
    if a.text_file:
        text = sys.stdin.read() if a.text_file == "-" else open(a.text_file).read()
    sha = hashlib.sha256(text.encode()).hexdigest() if text is not None else (a.sha or None)
    if a.sha and text is not None and a.sha != sha:
        raise Fail("--sha does not match the text's sha256")
    with Locked():
        d = load_ledger()
        cur = d.get(a.id)
        if cur and cur["state"] in ("sent", "dropped"):
            raise Fail("%s is already %s; use a new id" % (a.id, cur["state"]))
        others = open_in_chat(d, a.chat, but=a.id)
        if a.join:
            if a.join not in [o["id"] for o in others]:
                raise Fail("--join %s: not an open draft in chat %s" % (a.join, a.chat))
        elif others and not a.separate and not cur:
            o = others[0]
            print("ASK chat %s already holds open draft %s (%s, %s, %s): ask the human whether this one joins it "
                  "(--join %s) or stays separate (--separate); nothing was written"
                  % (a.chat, o["id"], o["state"], o.get("topic") or "no topic", age(o.get("createdAt")), o["id"]))
            return 3
        if text is not None:
            p = body_path(a.id)
            fd = os.open(p, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with os.fdopen(fd, "w") as f:
                f.write(text)
        if cur:
            changed = sha and sha != cur.get("sha")
            cur.update({"chat": a.chat, "topic": a.topic or cur.get("topic")})
            if changed:
                cur["sha"] = sha
                set_state(cur, "stale" if cur["state"] in ("staged", "verified") else "drafted")
            m, ev = cur, "update"
        else:
            m = {"id": a.id, "chat": a.chat, "topic": a.topic, "sha": sha, "from": a.from_ or who(),
                 "createdAt": iso(), "updatedAt": iso(), "state": "drafted"}
            d[a.id] = m
            ev = "add"
        if a.join:
            old = d[a.join]
            set_state(old, "dropped")
            old["droppedReason"] = "joined into %s" % a.id
            log("drop", old, reason=old["droppedReason"])
        save_ledger(d)
        log(ev, m)
    print("OK %s %s (chat %s, sha %s)" % (a.id, m["state"], m["chat"], (m.get("sha") or "-")[:12]))
    return 0


def _transition(a, to, allowed, **extra):
    with Locked():
        d = load_ledger()
        m = get(d, a.id)
        if m["state"] not in allowed:
            raise Fail("%s is %s; %s needs %s" % (a.id, m["state"], to, " or ".join(allowed)))
        set_state(m, to)
        m.update({k: v for k, v in extra.items() if v is not None})
        save_ledger(d)
        log(to, m, **{k: v for k, v in extra.items() if k in ("reason", "messageId")})
    print("OK %s %s" % (a.id, to))
    return 0


def cmd_verify(a):
    with Locked():
        m = get(load_ledger(), a.id)
    return _transition(a, "verified", ("drafted", "stale", "verified"), verifiedSha=m.get("sha"))


def cmd_stage(a):
    cfg = load_config()
    with Locked():
        m = get(load_ledger(), a.id)
    if m["state"] not in ("verified", "staged"):
        raise Fail("%s is %s; only a verified draft is staged (fleet outbox verify %s)" % (a.id, m["state"], a.id))
    if cfg["adapter"]["stage"]:
        run_adapter(cfg["adapter"]["stage"], mid=a.id)
    return _transition(a, "staged", ("verified", "staged"), stagedSha=m.get("sha"), stagedAt=iso())


def cmd_drop(a):
    return _transition(a, "dropped", OPEN, droppedReason=a.reason or "dropped", reason=a.reason or "dropped")


def cmd_mark_sent(a):
    return _transition(a, "sent", OPEN, messageId=a.message, sentAt=iso(), sentBy=a.by or "human")


def flags(m, d):
    out = []
    if m.get("orphan"):
        out.append("orphan-compose")
    if m.get("state") in OPEN and len(open_in_chat(d, m.get("chat"))) > 1:
        out.append("dup-chat")
    if m.get("state") == "staged" and m.get("stagedSha") and m.get("sha") and m["stagedSha"] != m["sha"]:
        out.append("changed-since-staged")
    if m.get("flag"):
        out.append(m["flag"])
    if m.get("replied") and m.get("state") in OPEN:
        out.append("replied-since-staged")
    return sorted(set(out))


def rows(d, everything=False):
    rs = [m for m in d.values() if everything or m.get("state") in OPEN]
    return sorted(rs, key=lambda m: (m.get("chat") or "", m.get("createdAt") or m.get("updatedAt") or ""))


def cmd_ll(a):
    with Locked():
        d = load_ledger()
    rs = rows(d, a.all)
    if a.json:
        print(json.dumps([dict(m, flags=flags(m, d), line=first_line(m["id"], m), age=age(m.get("createdAt")
                                                                                        or m.get("updatedAt")))
                          for m in rs], indent=1))
        return 0
    if not rs:
        print("outbox: nothing unsent" if not a.all else "outbox: empty")
        return 0
    print("%-22s %-20s %-9s %5s  %-24s %s" % ("ID", "CHAT", "STATE", "AGE", "FLAGS", "TEXT"))
    for m in rs:
        print("%-22s %-20s %-9s %5s  %-24s %s" % (m["id"][:22], (m.get("chat") or "?")[:20], m["state"],
                                                 age(m.get("createdAt") or m.get("updatedAt")),
                                                 ",".join(flags(m, d)) or "-", first_line(m["id"], m)[:60]))
    print("%d unsent; walk them one by one: send, drop or edit" % sum(1 for m in rs if m["state"] in OPEN))
    return 0


def cmd_show(a):
    with Locked():
        d = load_ledger()
    m = get(d, a.id)
    ap = [x for x in read_jsonl(APPROVALS) if x.get("id") == a.id]
    out = dict(m, flags=flags(m, d), line=first_line(a.id, m), approvals=ap)
    if a.json:
        print(json.dumps(out, indent=1))
    else:
        for k in sorted(out):
            print("%-14s %s" % (k, out[k]))
    return 0


def cmd_sync(a):
    cfg = load_config()
    ad = cfg["adapter"]
    if not ad["list"]:
        print("outbox sync: no adapter.list in %s; the ledger is the whole list" % cfg["path"])
        return 0
    if ad["reconcile"]:
        run_adapter(ad["reconcile"])
    msgs, compose = normalize(ad["format"], run_adapter(ad["list"]))
    changes = []
    with Locked():
        d = load_ledger()
        seen = set()
        for r in msgs:
            seen.add(r["id"])
            m = d.get(r["id"])
            if not m:
                m = {"id": r["id"], "createdAt": r.get("updatedAt") or iso(), "state": r["state"], "source": "adapter"}
                d[r["id"]] = m
                changes.append(("new", m["id"], r["state"]))
                log("sync-new", dict(m, chat=r.get("chat"), sha=r.get("sha")), state=r["state"])
            elif m["state"] != r["state"] and m["state"] != "sent":
                changes.append(("state", m["id"], "%s -> %s" % (m["state"], r["state"])))
                log("sync-" + r["state"], m, was=m["state"], messageId=r.get("messageId"))
                set_state(m, r["state"])
                if r["state"] == "sent":
                    m.setdefault("sentAt", iso())
                    m.setdefault("sentBy", "reconciled")
            for k in ("chat", "topic", "sha", "stagedSha", "stagedAt", "threadId", "line", "messageId", "from",
                      "replied", "flag"):
                if r.get(k) is not None:
                    m[k] = r[k]
            if not r.get("flag"):
                m.pop("flag", None)
        # compose-box text no draft owns: one orphan row per chat, cleared once nothing sits there
        owned = {(m.get("chat"), m.get("sha")) for m in d.values() if m.get("state") == "staged"}
        live = set()
        for c in compose:
            if (c.get("chat"), c.get("sha")) in owned or (not c.get("sha") and any(
                    m.get("chat") == c["chat"] and m.get("state") == "staged" for m in d.values())):
                continue
            oid = "compose:%s" % re.sub(r"[^A-Za-z0-9._@-]", "_", c["chat"])[:100]
            live.add(oid)
            if oid not in d or d[oid].get("state") not in OPEN:
                d[oid] = {"id": oid, "chat": c["chat"], "state": "staged", "orphan": True, "sha": c.get("sha"),
                          "line": (c.get("line") or "")[:80], "createdAt": iso(), "updatedAt": iso(),
                          "source": "compose"}
                changes.append(("orphan", oid, c["chat"]))
                log("sync-orphan", d[oid])
        for oid, m in d.items():
            if m.get("orphan") and m.get("state") in OPEN and oid not in live:
                set_state(m, "dropped")
                m["droppedReason"] = "compose box empty at sync"
                log("drop", m, reason=m["droppedReason"])
        save_ledger(d)
    if a.json:
        print(json.dumps({"changes": [{"kind": k, "id": i, "what": w} for k, i, w in changes]}, indent=1))
    else:
        for k, i, w in changes:
            print("%-6s %s %s" % (k, i, w))
        print("OK outbox sync: %d change(s), %d adapter message(s)" % (len(changes), len(msgs)))
    return 0


def cmd_approve(a):
    require_sender("approve")
    words = (a.words or "").strip()
    if not SEND_WORD.search(words):
        raise Fail("approve: the human's words must say send (got %r); a stage request or a peer message never "
                   "counts" % words)
    with Locked():
        d = load_ledger()
        m = get(d, a.id)
        if m["state"] not in ("verified", "staged"):
            raise Fail("approve: %s is %s; only a verified or staged message can be approved" % (a.id, m["state"]))
        if not m.get("sha"):
            raise Fail("approve: %s has no content hash, so an approval could not be bound to its text" % a.id)
        aid = "ap-" + uuid.uuid4().hex[:10]
        row = {"approval": aid, "id": a.id, "sha": m["sha"], "words": words, "by": a.by or "human",
               "decision": a.decision or aid, "recordedBy": who(), "at": iso(), "used": False}
        append(APPROVALS, row)
        # the approval file a send adapter reads ({approval_file}): whosaid's --approval-file field names
        os.makedirs(os.path.join(ODIR, "approvals"), mode=0o700, exist_ok=True)
        fd = os.open(approval_path(aid), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as f:
            json.dump({"id": a.id, "hash": m["sha"], "words": words, "by": row["by"], "decision_id": row["decision"],
                       "at": row["at"], "approval": aid}, f, indent=1)
        log("approve", m, approval=aid, words=words, approvedBy=row["by"])
    print("OK approval %s for %s (sha %s): %s" % (aid, a.id, m["sha"][:12], words))
    return 0


def approval_path(aid):
    return os.path.join(ODIR, "approvals", aid + ".json")


def live_approval(mid, sha):
    rows_ = read_jsonl(APPROVALS)
    used = {r.get("approval") for r in rows_ if r.get("used")}
    for r in reversed(rows_):
        if r.get("id") == mid and not r.get("used") and r.get("approval") not in used:
            return r if r.get("sha") == sha else {"stale": r}
    return None


def cmd_send(a):
    require_sender("send")
    cfg = load_config()
    if not cfg["send"]["enabled"]:
        raise Fail("send is off (%s send.enabled is not true): stage it and the human presses send in the chat app"
                   % cfg["path"])
    with Locked():
        d = load_ledger()
        m = get(d, a.id)
        if m["state"] not in ("verified", "staged"):
            raise Fail("send: %s is %s; only a verified or staged message is sent" % (a.id, m["state"]))
        ap = live_approval(a.id, m.get("sha"))
        if not ap:
            raise Fail("send: no approval for %s; the human types send for this message in OUTBOX first "
                       "(fleet outbox approve %s --words ...)" % (a.id, a.id))
        if "stale" in ap:
            raise Fail("send: the approval %s was for sha %s but %s is now %s; ask the human again"
                       % (ap["stale"]["approval"], ap["stale"]["sha"][:12], a.id, (m.get("sha") or "-")[:12]))
        # spend the approval before running the command, so a crash can never send twice on one approval
        append(APPROVALS, {"approval": ap["approval"], "id": a.id, "sha": m["sha"], "used": True, "at": iso()})
        log("send-start", m, approval=ap["approval"], words=ap["words"])
    unconfirmed = tuple(cfg["send"].get("unconfirmed_exit") or ())
    try:
        rc, out = run_adapter(cfg["send"]["command"], mid=a.id, approval=ap["approval"],
                              approval_file=approval_path(ap["approval"]), ok=(0,) + unconfirmed, with_rc=True)
    except Fail as e:
        # the approval stays spent: a failed send may still have reached the chat, so a retry needs a new "send"
        with Locked():
            log("send-failed", load_ledger().get(a.id, m), approval=ap["approval"])  # no adapter text: it may quote the body
        raise Fail("%s; approval %s is spent, so a retry needs the human's send again (check the chat first)"
                   % (e, ap["approval"]))
    # the message id: the last stdout line as JSON (whosaid prints {..., "mid": ...} last), else a bare id-shaped line
    mid_ = None
    last = (out.strip().splitlines() or [""])[-1].strip()
    try:
        j = json.loads(last)
        if isinstance(j, dict):
            mid_ = j.get("messageId") or j.get("message_id") or j.get("mid")
    except ValueError:
        if re.fullmatch(r"[\w:@.#/-]{1,200}", last):
            mid_ = last
    unconf = rc in unconfirmed and rc != 0
    with Locked():
        d = load_ledger()
        m = d[a.id]
        set_state(m, "sent")
        m.update({"messageId": mid_, "sentAt": iso(), "sentBy": "outbox", "approval": ap["approval"]})
        if unconf:  # the command pressed send but could not confirm it landed: sent, never retried, check the chat
            m["flag"] = "send-unconfirmed"
        save_ledger(d)
        log("sent", m, approval=ap["approval"], words=ap["words"], messageId=mid_, unconfirmed=unconf or None)
    print("%s sent %s (message %s) on approval %s: %s" % ("WARN unconfirmed:" if unconf else "OK", a.id, mid_ or "?",
                                                         ap["approval"], ap["words"]))
    return 0


def cmd_log(a):
    rs = read_jsonl(LOG)
    if a.json:
        print(json.dumps(rs, indent=1))
    else:
        for r in rs:
            extra = " ".join("%s=%s" % (k, r[k]) for k in ("reason", "approval", "words", "messageId") if r.get(k))
            print("%s %-12s %-22s %-16s %s %s" % (r.get("at"), r.get("event"), r.get("id"), r.get("chat") or "-",
                                                (r.get("sha") or "-")[:12], extra))
    return 0


def cmd_config(a):
    cfg = load_config()
    print(json.dumps(cfg, indent=1))
    return 0


def main(argv=None):
    p = argparse.ArgumentParser(prog="fleet outbox", description=__doc__.split("\n\n")[0])
    sp = p.add_subparsers(dest="verb")
    x = sp.add_parser("add")
    x.add_argument("id")
    x.add_argument("--chat", required=True)
    x.add_argument("--topic")
    x.add_argument("--text-file")
    x.add_argument("--sha")
    x.add_argument("--from", dest="from_")
    g = x.add_mutually_exclusive_group()
    g.add_argument("--join")
    g.add_argument("--separate", action="store_true")
    for v in ("verify", "stage"):
        sp.add_parser(v).add_argument("id")
    x = sp.add_parser("drop")
    x.add_argument("id")
    x.add_argument("--reason")
    x = sp.add_parser("mark-sent")
    x.add_argument("id")
    x.add_argument("--message")
    x.add_argument("--by")
    x = sp.add_parser("ll")
    x.add_argument("--all", action="store_true")
    x.add_argument("--json", action="store_true")
    x = sp.add_parser("show")
    x.add_argument("id")
    x.add_argument("--json", action="store_true")
    sp.add_parser("sync").add_argument("--json", action="store_true")
    x = sp.add_parser("approve")
    x.add_argument("id")
    x.add_argument("--words", required=True)
    x.add_argument("--by")
    x.add_argument("--decision", help="the DECIDE/OUTBOX call id the human answered (default: the approval id)")
    sp.add_parser("send").add_argument("id")
    sp.add_parser("log").add_argument("--json", action="store_true")
    sp.add_parser("config")
    a = p.parse_args(argv)
    if not a.verb:
        print(__doc__)
        return 2
    fn = {"add": cmd_add, "verify": cmd_verify, "stage": cmd_stage, "drop": cmd_drop, "mark-sent": cmd_mark_sent,
          "ll": cmd_ll, "show": cmd_show, "sync": cmd_sync, "approve": cmd_approve, "send": cmd_send,
          "log": cmd_log, "config": cmd_config}[a.verb]
    try:
        return fn(a)
    except Fail as e:
        print("FAIL %s" % e, file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())

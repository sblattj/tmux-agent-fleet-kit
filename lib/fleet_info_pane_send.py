"""The info pane's view 3 as a second place the human types `send N` (issue #683).

`fleet outbox preview|approve|mark-sent|mark-unsent ... --from-info-pane` run as children of the info pane. Each checks,
itself, that it was started by the kit's own info pane for the human's keys, so a lane can't get there by skipping the
pane's code:

1. the caller (caller()): the nearest non-shell ancestor is this kit's lib/fleet_burn_pane.py; no live lane pid or lane
   pane is in the ancestry and no ancestor was launched with FLEET_ROLE; the chain's pane is the one a desk window
   names in @fleet-desk-burn-pane on that tmux server.
2. the keys (require_keys()): tmux hooks on the server (after-send-keys, after-paste-buffer, after-pipe-pane, at array
   index HOOK_INDEX) bump the pane option @fleet-keys-in on the pane a command put keys into. The pane reads that
   counter while no key is waiting and keeps it in its turn row; the counter must not have moved by the time approve
   runs. Measured on tmux 3.4 and 3.6 (issue #683): send-keys, send-keys -K -c CLIENT, paste-buffer and pipe-pane -I
   each bump it; keys typed into an attached client don't. Commands a hook runs fire no hooks, so the mark (mark_now())
   also holds the server's tamper mark TAMPER and the prefix keys, and hooks_ok() refuses a foreign hook that can type.
3. the human's client: an attached, non-control client has that pane as its current pane, sent keys in the last
   FLEET_INFO_PANE_ACTIVE_SECS seconds (default 3), and its own process ancestry has no fleet lane, no FLEET_ROLE and
   no fleet pane (a lane that attaches its own client through a pty and types into it is refused here).
4. the turn: the pane writes one row of outbox/decide-turns.jsonl per Enter (id, at, text, human, frontend
   "info-pane", pane, keysMark) and passes its id as --turn; approve checks it as any typed turn, once.

Limits: the same as the outbox caller check (lib/fleet_outbox.py, "an accident guard, not a sandbox"). A same-user
process that writes the outbox files, re-parents itself to init with a clean env, removes the hooks, injects keys
and puts both the hooks and the counter back between two checks, or sets a window hook or the prefix with
set-window-option (it fires no hook) and back, is not caught (decision Q989).
"""
import json
import os
import re
import shlex
import subprocess
import sys
import time
import uuid

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)
import fleet_rows  # noqa: E402
HOOKS = ("after-send-keys", "after-paste-buffer", "after-pipe-pane")
HOOK_INDEX = 683
COUNTER = "@fleet-keys-in"
# No -t: inside an after-* hook the target is the command's own target pane (#{hook_pane} expands empty on tmux 3.6)
HOOK_COMMAND = "set-option -p -F %s '#{e|+:#{?%s,#{%s},0},1}'" % (COUNTER, COUNTER, COUNTER)
# The tamper mark (issue #683), a server option the pane keeps in its mark: a set-option of the kit's own @fleet-keys-*
# options appends "o" (approve refuses until the info pane is reopened), one of prefix, prefix2 or a hook name appends
# "h", and every set-hook appends "h". Other options (the fleet sets @fleet_unread and the desk options all the time)
# leave it alone. Measured on tmux 3.4: #{hook_argument_0} is the option or hook name.
TAMPER = "@fleet-keys-tamper"
WATCHED = r"^(prefix2?|(after|alert|client|pane|session|window)-.*)$"
OPTION_COMMAND = ("if-shell -F '#{m/r:^@fleet-keys-,#{hook_argument_0}}' 'set-option -ga %s o' "
                  "\"if-shell -F '#{m/r:%s,#{hook_argument_0}}' 'set-option -ga %s h'\"" % (TAMPER, WATCHED, TAMPER))
WATCH_HOOKS = (("after-set-option", OPTION_COMMAND), ("after-set-hook", "set-option -ga %s h" % TAMPER))
# a foreign hook whose command can put keys into a pane or touch the kit's own options (aliases included)
INJECTING = re.compile(r"(?<![\w-])(send-keys|send|send-prefix|paste-buffer|pasteb|pipe-pane|pipep|source-file|source)"
                       r"(?![\w-])|@fleet-keys-")
# a prefix key that types into the prompt: one letter, digit or ":", Space or an Enter
TYPEABLE = re.compile(r"[0-9A-Za-z:]|Space|Enter|KPEnter|C-m|C-j|KP[0-9]")
BURN_PANE_OPTION = "@fleet-desk-burn-pane"
SHELLS = ("sh", "bash", "zsh", "dash", "ksh", "fish", "env", "login")
FRONTEND = "info-pane"


class Refused(Exception):
    """Why a command run --from-info-pane was refused. `code` (one of ALERT_REASONS) marks a refusal of keys or a
    caller that is not the human typing in the pane (Q989: each one raises the info pane's red alert and a line to
    DECIDE); None marks a plain one (a turn typed too long ago, a prefix key that types)."""
    def __init__(self, why, code=None):
        Exception.__init__(self, why)
        self.code = code


# Q989: the alert's fixed reasons. The pane and the DECIDE line show only these words and a draft id, never the
# refusal's own text (it can quote a foreign hook's command or the typed words).
ALERT_REASONS = {
    "keys": "keys a tmux command put into the info pane, not typed by a person",
    "hooks": "a tmux hook that can type, or the kit's key hooks missing",
    "tamper": "a tmux command set the info pane's key counters",
    "client": "keys from a terminal that is no person's",
    "turn": "a send with no turn the info pane recorded",
    "caller": "a send run --from-info-pane by something other than the info pane",
    "read": "a key check it could not finish (a tmux read failed or timed out)",
}
# issue #811: the cause an alert row keeps (`why`), a fixed token, never text from a hook's command
WHY = re.compile(r"[a-z][a-z-]{0,39}")
ALERT_QUIET = 60  # seconds: one DECIDE line per reason in this long; every alert still gets its row
DRAFT_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:@-]{0,127}")


TURN_TTL = 120  # seconds from the Enter to approve: the pane runs it at once


def active_secs():
    try:
        v = float(os.environ.get("FLEET_INFO_PANE_ACTIVE_SECS", "3"))
        return v if 0 < v <= 30 else 3.0
    except ValueError:
        return 3.0


# ---- tmux, as the pane itself (its own $TMUX) --------------------------------------------------------------------

def own_tmux(*args, timeout=5):
    """tmux on the pane's own server (the pane's $TMUX), or None when it fails."""
    try:
        p = fleet_rows.run(["tmux", *args], capture_output=True, timeout=timeout, stdin=subprocess.DEVNULL)
    except (OSError, subprocess.SubprocessError):
        return None
    return p.stdout if p.returncode == 0 else None


def install_hooks(tm=own_tmux):
    """Put the kit's key-injection and tamper hooks on the server, at their own array index so the human's hooks
    stay. A tamper mark left by an earlier tmux command that set the kit's own options is cleared first, with the
    option watcher off for that one step, so reopening the info pane is the way back."""
    # Issue #811: one tmux command list. The server runs it with no other client's command in between, so an info
    # pane already open never reads the option watcher missing while this one clears the tamper mark.
    args = ["set-hook", "-gu", "after-set-option[%d]" % HOOK_INDEX, ";", "set-option", "-gu", TAMPER]
    for h in HOOKS:
        args += [";", "set-hook", "-g", "%s[%d]" % (h, HOOK_INDEX), HOOK_COMMAND]
    for h, cmd in WATCH_HOOKS:
        args += [";", "set-hook", "-g", "%s[%d]" % (h, HOOK_INDEX), cmd]
    if tm(*args) is not None:
        return True
    # a tmux that refuses the list: the separate calls, as before #811 (a live pane can then see a short gap)
    ok = True
    tm("set-hook", "-gu", "after-set-option[%d]" % HOOK_INDEX)
    tm("set-option", "-gu", TAMPER)
    for h in HOOKS:
        ok = tm("set-hook", "-g", "%s[%d]" % (h, HOOK_INDEX), HOOK_COMMAND) is not None and ok
    for h, cmd in WATCH_HOOKS:
        ok = tm("set-hook", "-g", "%s[%d]" % (h, HOOK_INDEX), cmd) is not None and ok
    return ok


def counter(tm, pane):
    out = tm("show-options", "-p", "-q", "-v", "-t", pane, COUNTER)
    if out is None:
        return None
    v = out.strip()
    return v if v.isdigit() else "0" if not v else None


def _hook_lines(out):
    """(name, index, command) per show-hooks line that has a command."""
    for ln in fleet_rows.split(out):
        head, _, cmd = ln.partition(" ")
        name, _, idx = head.partition("[")
        if cmd:
            yield name, idx.rstrip("]"), cmd


def hooks_ok(tm, pane):
    """(ok, why): see hooks_state."""
    kind, why = hooks_state(tm, pane)
    return kind is None, why


def hooks_state(tm, pane):
    """(kind, why), kind None when all is well, else 'read' (show-hooks -g failed or timed out), 'missing', 'hidden'
    or 'foreign' (issue #811). The checks: the kit's hooks are on globally, no session, window or pane hook of the same name hides them, and
    no other hook on any scope runs a command that can put keys into a pane or touch the kit's own options (issue
    #683: commands a hook runs fire no hooks, so the counter can't see them)."""
    scopes = [("-g",), ("-t", pane), ("-w", "-t", pane), ("-p", "-t", pane), ("-gw",)]
    kit = HOOKS + tuple(h for h, _ in WATCH_HOOKS)
    for i, scope in enumerate(scopes):
        out = tm("show-hooks", *scope)
        if out is None:
            if i == 0:
                return "read", "the tmux hooks can't be read"
            continue
        lines = list(_hook_lines(out))
        for h in kit:
            mine = [(n, x, c) for n, x, c in lines if n == h]
            if i == 0 and not any(x == str(HOOK_INDEX) and (COUNTER in c or TAMPER in c) for n, x, c in mine):
                return "missing", "the kit's %s hook is not on the tmux server" % h
            if i and mine and not any(COUNTER in c or TAMPER in c for n, x, c in mine):
                return "hidden", "a %s hook set on a session, window or pane hides the kit's" % h
        for n, x, c in lines:
            if x == str(HOOK_INDEX) and n in kit:
                continue
            if INJECTING.search(c):
                return "foreign", "the tmux hook %s[%s] runs a command that can put keys into a pane" % (n, x)
    return None, ""


def typeable_prefix(tm):
    """The prefix or prefix2 key when it is one that types into the prompt (send-prefix then injects it), else ''."""
    for opt in ("prefix", "prefix2"):
        v = (tm("show-options", "-g", "-q", "-v", opt) or "").strip()
        if TYPEABLE.fullmatch(v):
            return v
    return ""


def mark_now(tm, pane):
    """The pane's key mark: its key counter, the server's tamper mark and the two prefix keys, or None when the
    kit's hooks are off, a foreign hook can inject keys, a tmux command set the kit's own options, or a read failed."""
    return mark_state(tm, pane)[0]


def mark_state(tm, pane):
    """(mark, code, why) from one set of reads (issue #811). With a mark, code and why are None. Without one, code is
    'read' when a tmux read failed or timed out (the pane re-reads before it alerts), 'tamper' or 'hooks' for a real
    problem, and why is a fixed cause token for the alert row."""
    out = tm("show-options", "-p", "-q", "-v", "-t", pane, COUNTER)
    t = tm("show-options", "-g", "-q", "-v", TAMPER)
    if t is not None and "o" in t.strip():  # a real problem wins over a failed read in the same sample
        return None, "tamper", "tamper-set"
    if t is None:  # the server didn't answer: no more reads this sample (each can take the 5 s timeout)
        return None, "read", "read-tamper"
    c = None if out is None else out.strip() or "0"
    if c is not None and not c.isdigit():
        return None, "tamper", "counter-not-a-number"
    kind, _ = hooks_state(tm, pane)
    if kind and kind != "read":
        return None, "hooks", "hook-" + kind
    if c is None:
        return None, "read", "read-counter"
    if kind == "read":
        return None, "read", "read-hooks"
    prefixes = [(tm("show-options", "-g", "-q", "-v", o) or "").strip() for o in ("prefix", "prefix2")]
    return "|".join([c, t.strip()] + prefixes), None, None


def no_mark_why(tm, pane):
    """Why mark_now has no mark right now, in require_keys' words (issue #696: the pane names it when it refuses a
    prompt), or "" when it can't tell (the state that took the mark is gone already)."""
    ok, why = hooks_ok(tm, pane)
    if not ok:
        return why
    t = tm("show-options", "-g", "-q", "-v", TAMPER)
    if t is None:
        return "the info pane's tamper mark can't be read"
    if "o" in t:
        return "a tmux command set the info pane's key counters"
    if counter(tm, pane) is None:
        return "the info pane's key counter can't be read"
    return ""


# ---- process facts (fleet_outbox's own helpers, bound by bind()) ---------------------------------------------------

class Core:
    pass


ob = Core()


def bind(names):
    ob.__dict__ = names


def _command(pid):
    try:
        with open("/proc/%d/cmdline" % pid, "rb") as f:
            return [w.decode("utf-8", "replace") for w in f.read().split(b"\0") if w]
    except OSError:
        pass
    raw = ob._ps(["-ww", "-o", "command=", "-p", str(pid)]).strip()
    try:
        return shlex.split(raw)
    except ValueError:
        return raw.split()


def _is_burn_pane(words):
    """The kit's own info pane process: a python running this kit's lib/fleet_burn_pane.py."""
    mine = os.path.realpath(os.path.join(HERE, "fleet_burn_pane.py"))
    return bool(words) and "python" in os.path.basename(words[0]).lower() and any(
        w.endswith("fleet_burn_pane.py") and os.path.realpath(w) == mine for w in words[1:3])


def _is_passthrough(words):
    """A hop between the pane and this command: a shell, env, or bin/fleet itself."""
    if not words:
        return False
    base = os.path.basename(words[0]).lstrip("-")
    if base in SHELLS:
        return True
    return "python" in base.lower() and any(w.endswith("/fleet_outbox.py") for w in words[1:3])


def server_tmux(pane_pid, server_pid):
    """[binary, -S, socket] of the tmux server a pane process runs on, read from the processes, not the caller's env."""
    sock = None
    try:
        with open("/proc/%d/environ" % pane_pid, "rb") as f:
            for kv in f.read().split(b"\0"):
                if kv.startswith(b"TMUX="):
                    sock = kv[5:].decode("utf-8", "replace").split(",", 1)[0]
        binary = os.readlink("/proc/%d/exe" % server_pid)
        if sock and binary:
            return [binary, "-S", sock]
    except OSError:
        pass
    if not ob.LSOF:
        return None
    clean = {"LC_ALL": "C", "PATH": "/bin:/usr/bin:/usr/sbin"}
    try:
        socks = fleet_rows.run([ob.LSOF, "-a", "-p", str(server_pid), "-U", "-F", "n"], capture_output=True,
                               timeout=10, env=clean).stdout
        exe = fleet_rows.run([ob.LSOF, "-a", "-p", str(server_pid), "-d", "txt", "-F", "n"], capture_output=True,
                             timeout=10, env=clean).stdout
    except (OSError, subprocess.SubprocessError):
        return None
    binary = next((ln[1:] for ln in fleet_rows.split(exe) if ln.startswith("n/") and ob._is_tmux(os.path.basename(ln[1:]))),
                  None)
    for s in (ln[1:] for ln in fleet_rows.split(socks) if ln.startswith("n/")):
        argv = [binary, "-S", s]
        out = _run(argv, "list-panes", "-a", "-F", "#{pane_pid}")
        if out is not None and str(pane_pid) in out.split():
            return argv
    return None


def _run(argv, *args):
    try:
        p = fleet_rows.run(argv + list(args), capture_output=True, timeout=10, stdin=subprocess.DEVNULL,
                           env={"LC_ALL": "C", "PATH": "/bin:/usr/bin", "HOME": "/"})
    except (OSError, subprocess.SubprocessError, TypeError):
        return None
    return p.stdout if p.returncode == 0 else None


def _stdin_of(pid):
    """The file a process reads its keys from (fd 0), or None."""
    try:
        return os.readlink("/proc/%d/fd/0" % pid)
    except OSError:
        pass
    if not ob.LSOF:
        return None
    try:
        out = fleet_rows.run([ob.LSOF, "-a", "-p", str(pid), "-d", "0", "-F", "n"], capture_output=True,
                             timeout=10, env={"LC_ALL": "C", "PATH": "/bin:/usr/bin:/usr/sbin"}).stdout
    except (OSError, subprocess.SubprocessError):
        return None
    return next((ln[1:] for ln in fleet_rows.split(out) if ln.startswith("n/")), None)


def caller():
    """(tm, pane_id) for a command the kit's own info pane started; raises Refused with the reason otherwise."""
    try:
        table = ob._proc_table()
        chain = ob._chain(os.getpid(), table)
        by_pid, by_pane, _ = ob._live_lanes(table)
    except (OSError, subprocess.SubprocessError) as e:
        raise Refused("the caller can't be traced (%s)" % e)
    lane = next((p for p in chain if p in by_pid), None)
    if lane:
        raise Refused("it runs under lane %s (pid %d), not the info pane" % (by_pid[lane][0], lane), "caller")
    pane_pid = ob._pane_proc(chain, table)
    server = ob._tmux_server(chain, table)
    if not pane_pid or not server:
        raise Refused("it doesn't run in a tmux pane", "caller")
    top = chain.index(pane_pid)
    hop = 1
    while hop <= top and _is_passthrough(_command(chain[hop])) and not _is_burn_pane(_command(chain[hop])):
        hop += 1
    if hop > top or not _is_burn_pane(_command(chain[hop])):
        raise Refused("it wasn't started by the kit's own info pane", "caller")
    burn = chain[hop]
    if any(not _is_passthrough(_command(p)) for p in chain[hop + 1:top + 1]):
        raise Refused("something other than a shell sits between the info pane and its tmux pane", "caller")
    roles = [r for rs in ob._env_roles(chain[:top + 1]).values() for r in rs if r.strip("'\";")]
    if roles:
        raise Refused("an ancestor was launched with FLEET_ROLE=%s" % roles[0].strip("'\";"), "caller")
    tm_argv = server_tmux(pane_pid, server)
    if not tm_argv:
        raise Refused("the info pane's tmux server can't be found")
    out = _run(tm_argv, "list-panes", "-a", "-F", "#{pane_pid} #{pane_id} #{pane_tty}")
    pane, tty = next((f[1:] for f in (ln.split() for ln in fleet_rows.split(out))
                      if len(f) == 3 and f[0] == str(pane_pid)), (None, None))
    if not pane:
        raise Refused("the info pane's tmux pane can't be found")
    if _stdin_of(burn) != tty:
        raise Refused("the info pane doesn't read its keys from its own tmux pane", "caller")
    if pane in by_pane:
        raise Refused("pane %s is a lane's pane" % pane, "caller")
    named = _run(tm_argv, "list-windows", "-a", "-F", "#{%s}" % BURN_PANE_OPTION) or ""
    if pane not in named.split():
        raise Refused("pane %s is not the info pane a desk window names" % pane, "caller")

    def tm(*args):
        return _run(tm_argv, *args)
    return tm, pane


def _client_is_human(pid, table):
    try:
        chain = ob._chain(pid, table)
        by_pid, by_pane, _ = ob._live_lanes(table)
    except (OSError, subprocess.SubprocessError):
        return False, "its ancestry can't be traced"
    lane = next((p for p in chain if p in by_pid), None)
    if lane:
        return False, "it runs under lane %s" % by_pid[lane][0]
    if ob._tmux_server(chain, table):
        return False, "it runs inside a tmux pane"
    roles = [r for rs in ob._env_roles(chain).values() for r in rs]
    if roles:
        return False, "it was launched with FLEET_ROLE=%s" % roles[0].strip("'\";")
    return True, ""


def require_keys(tm, pane, mark, typed_at):
    """Refused unless the human's own attached client typed into `pane` when the turn was entered (typed_at) and no
    tmux command put keys there since `mark` was read."""
    kind, why = hooks_state(tm, pane)
    if kind == "read":  # issue #811: still refused, but a failed read is not a missing or foreign hook
        raise Refused(why + "; type it again in a second", "read")
    if kind:
        raise Refused(why + ("; remove that hook" if "runs a command" in why else "; reopen the info pane (it puts "
                                                                                     "them back)"), "hooks")
    t = (tm("show-options", "-g", "-q", "-v", TAMPER) or "").strip()
    if "o" in t:
        raise Refused("a tmux command set the info pane's key counters; reopen the info pane, then type it again",
                      "tamper")
    # the mark first (Q989): a prefix changed since the prompt opened is a send-prefix attack and raises the alert;
    # a prefix that types, set before it opened, is the human's own setting and a plain refusal
    now, cause, _ = mark_state(tm, pane)
    if now is None and cause == "read":  # issue #811: still refused, coded as the read it is
        raise Refused("a tmux read the key check needs failed or timed out; type it again in a second", "read")
    if now is None or not isinstance(mark, str) or now != mark:
        raise Refused("keys were put into the info pane by a tmux command (send-keys, paste-buffer, pipe-pane, "
                      "set-hook or a prefix change), not typed; type it again yourself", "keys")
    key = typeable_prefix(tm)
    if key:
        raise Refused("the tmux prefix key %s types text, so send-prefix could type into the prompt; set another "
                      "prefix" % key)
    # "|", not a tab: tmux prints a tab as "_" under LC_ALL=C
    out = tm("list-clients", "-F", "#{pane_id}|#{client_activity}|#{client_control_mode}|#{client_pid}") or ""
    t = time.time()
    if not isinstance(typed_at, (int, float)) or not 0 <= t - typed_at < TURN_TTL:
        raise Refused("the typed turn is too old; type it again")
    seen = []
    try:
        table = ob._proc_table()
    except (OSError, subprocess.SubprocessError):
        raise Refused("the attached clients can't be traced")
    for ln in fleet_rows.split(out):
        f = ln.split("|")
        if len(f) != 4 or f[0] != pane or f[2] not in ("", "0") or not f[1].isdigit() or not f[3].isdigit():
            continue
        if not typed_at - active_secs() <= int(f[1]) <= max(t, typed_at) + 1:
            seen.append("a client on it sent no keys when the words were entered")
            continue
        human, why = _client_is_human(int(f[3]), table)
        if human:
            return
        seen.append("its active client is no person's terminal: " + why)
    raise Refused((seen[0] if seen else "no attached terminal shows the info pane (%d client%s)" % (
        len(out.splitlines()), "" if len(out.splitlines()) == 1 else "s")) + "; nothing was recorded", "client")


# ---- the turn row the pane writes --------------------------------------------------------------------------------

def write_turn(path, text, pane, mark, typed_at=None):
    """Append one typed turn and return its id. The pane writes it for each Enter on its prompt."""
    tid = "ip-" + uuid.uuid4().hex
    row = {"id": tid, "at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), "text": text, "human": True,
           "frontend": FRONTEND, "pane": pane, "keysMark": mark,
           "typedAt": time.time() if typed_at is None else typed_at}
    os.makedirs(os.path.dirname(path), exist_ok=True)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
    with os.fdopen(fd, "ab") as f:
        f.write((json.dumps(row) + "\n").encode("utf-8"))
        f.flush()
        os.fsync(f.fileno())
    return tid


def read_turn(path, tid):
    """The one row with this id, or None."""
    found = []
    try:
        with open(path, encoding="utf-8") as f:
            for line in f:
                try:
                    row = json.loads(line)
                except ValueError:
                    continue
                if isinstance(row, dict) and row.get("id") == tid:
                    found.append(row)
    except OSError:
        return None
    return found[0] if len(found) == 1 else None


def check(turn_id, words, verb, journal):
    """The whole check for a command run --from-info-pane: the caller, the turn (frontend, pane, words) and the keys.
    Returns the pane id. Raises Refused."""
    tm, pane = caller()
    if verb == "preview":
        return pane
    if not turn_id:
        raise Refused("--turn is required from the info pane", "turn")
    row = read_turn(journal, turn_id)
    if not row or row.get("frontend") != FRONTEND or row.get("pane") != pane or row.get("human") is not True:
        raise Refused("the turn %s is not one this info pane recorded" % turn_id, "turn")
    if words is not None and row.get("text") != words:
        raise Refused("the typed words were %r, not %r" % (row.get("text"), words), "turn")
    require_keys(tm, pane, row.get("keysMark"), row.get("typedAt"))
    return pane


# ---- the red alert (decision Q989) ---------------------------------------------------------------------------------

def alerts_path(outbox_dir):
    return os.path.join(outbox_dir, "info-pane-alerts.jsonl")


def alert_text(code, draft=None):
    """The one line DECIDE gets: a fixed reason and the draft id, nothing from the draft or the refusal text."""
    draft = draft if isinstance(draft, str) and DRAFT_ID.fullmatch(draft) else None
    return "INFO ALERT: the info pane refused %s%s; nothing was approved. Check what drives tmux here." % (
        ALERT_REASONS.get(code, ALERT_REASONS["keys"]), " (draft %s)" % draft if draft else "")


def notify_decide(text, key):
    """The line to DECIDE through the mesh, from INFO (a fixed sender: the pane runs with FLEET_NAME empty, and
    `fleet send` would sign it by the pane's environment). Any failure is swallowed: an alert never blocks the pane or a refusal."""
    try:
        import fleet_mesh as mesh
        mesh.deliver("INFO", "DECIDE", text)
        return True
    except Exception:
        return False


def alert(path, code, draft=None, source="pane", notify=None, now=None, why=None):
    """Append one alert row (the pane shows its red banner for each new row) and send DECIDE one line, at most one
    per reason in ALERT_QUIET seconds. `why` is a fixed cause token kept in the row (issue #811); anything else is
    dropped. Returns the row. Never raises."""
    if code not in ALERT_REASONS:
        code = "keys"
    draft = draft if isinstance(draft, str) and DRAFT_ID.fullmatch(draft) else None
    now = time.time() if now is None else now
    rows = read_alerts(path)
    quiet = any(r.get("code") == code and r.get("told") and
                isinstance(r.get("t"), (int, float)) and 0 <= now - r["t"] < ALERT_QUIET for r in rows[-50:])
    row = {"id": "ia-" + uuid.uuid4().hex[:16], "at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now)),
           "t": now, "code": code, "draft": draft, "source": source, "told": False,
           "why": why if isinstance(why, str) and WHY.fullmatch(why) else None}
    if not quiet:
        try:
            row["told"] = bool((notify or notify_decide)(alert_text(code, draft), row["id"]))
        except Exception:
            row["told"] = False
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
        with os.fdopen(fd, "ab") as f:
            f.write((json.dumps(row) + "\n").encode("utf-8"))
    except OSError:
        pass
    return row


def read_alerts(path, start=0):
    """Alert rows from byte offset `start` on (a partial last line is left for the next read)."""
    out = []
    try:
        with open(path, "rb") as f:
            f.seek(start)
            data = f.read()
    except OSError:
        return out
    for line in data.split(b"\n")[:-1]:
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if isinstance(row, dict):
            out.append(row)
    return out

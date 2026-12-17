"""The info pane picks up a new kit (issue #813).

`fleet info-pane --watch` imports lib/ once and loops, so before this it drew with the code it started on until someone
restarted it, whatever `fleet update` installed meanwhile. Now:

  Watcher    both watch loops (lib/fleet_burn_pane.py watch, watch_keys) note the kit at start: VERSION, plus HEAD in a
             git checkout. On each data tick they ask tick(): a kit read the same way on two ticks in a row, and other
             than the one the pane started on, is ready. The loop then checks that nothing is half done (no key bytes
             pending, no read thread or other thread running, no prompt or card open: a deferral is not a try) and
             calls attempt(): a child python imports the new tree's pane modules and builds its UI first; only then
             the pane execs itself, the same python and argv, with the view and selection in FLEET_INFO_PANE_CARRY
             (read and dropped at start, so no child inherits it). A failed check keeps the pane running with one line,
             "kit updated to X, pane still on Y (restart failed: <reason>)". One try per kit, carried across an exec.
             A VERSION or HEAD that can't be read (a copied tree mid swap) is unknown, never a change.
  state      the pane writes $FLEET_STATE/info-pane.json {pid, version, head, startedAt, pane, reexec} at start (and
             again after an exec, same pid) and removes it on a clean exit; fleet doctor install reads it (item
             info-pane: stale when the pane runs an older version than VERSION).
  panes      `fleet info-pane --after-update` (bin/fleet-update after a swap, and the new tree's migration hook when an
             older updater runs it) looks at every pane tagged @fleet-desk-burn-pane: one this file names as live and
             self restarting is left to restart itself; an older one is respawned with its own command (respawn-pane
             -k, the env the layout gives it); when that fails it prints "info pane %N runs vX, restart it".
             `fleet info-pane --restart` respawns every tagged pane, whatever it runs.
"""
import json
import os
import signal
import subprocess
import sys
import threading
import time

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)

ROOT = os.path.dirname(HERE)
SCRIPT = os.path.join(HERE, "fleet_burn_pane.py")
CARRY = "FLEET_INFO_PANE_CARRY"
STATE_FILE = "info-pane.json"
BURN_PANE = "@fleet-desk-burn-pane"
PROBE_TIMEOUT = 30
# the import check the new tree passes before the pane execs into it: the modules the pane draws with, and its UI
PROBE = ("import sys; sys.path.insert(0, sys.argv[1]); import fleet_burn_pane as bp, fleet_info_views as v, "
         "fleet_usage_subs, fleet_info_pieces, fleet_info_pane_reexec; v.UI(bp.ASCII)")


# ---------------------------------------------------------------- the kit on disk

def kit_id(root=ROOT):
    """(version, head) of the kit at ROOT; head is None outside a git checkout. None when it can't be read (no VERSION,
    an empty one, a git checkout whose HEAD git can't name): unknown, which is never a change."""
    try:
        with open(os.path.join(root, "VERSION")) as f:
            version = f.read().strip()
    except OSError:
        return None
    if not version:
        return None
    if not os.path.exists(os.path.join(root, ".git")):
        return (version, None)
    try:
        p = subprocess.run(["git", "-C", root, "rev-parse", "HEAD"], stdin=subprocess.DEVNULL,
                           stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, universal_newlines=True, timeout=5,
                           env=dict(os.environ, GIT_OPTIONAL_LOCKS="0"))
    except (OSError, subprocess.SubprocessError):
        return None
    head = p.stdout.strip()
    return (version, head) if p.returncode == 0 and head else None


def label(kid):
    """v1.0.27, or v1.0.27 (abc1234) in a git checkout; ? when unknown."""
    if not kid:
        return "?"
    return "v%s" % kid[0] + (" (%s)" % kid[1][:7] if kid[1] else "")


def key_of(kid):
    return "%s@%s" % (kid[0], kid[1] or "")


def version_tuple(text):
    """(1, 0, 27) from '1.0.27', 'v1.0.27' or '1.0.27-rc.1'; None when it isn't one."""
    t = str(text or "").strip().lstrip("v").split("-")[0]
    try:
        parts = tuple(int(x) for x in t.split("."))
    except ValueError:
        return None
    return parts if len(parts) == 3 else None


# ---------------------------------------------------------------- carried across an exec

def take_carry():
    """The carry the pane that exec'd this one left in the env: {tried: [...], state: {...}}; {} when none. Dropped from
    the env either way, so no child the pane runs inherits it."""
    raw = os.environ.pop(CARRY, None)
    if not raw:
        return {}
    try:
        got = json.loads(raw)
    except ValueError:
        return {}
    return got if isinstance(got, dict) else {}


def carry_of(st):
    """What of the key loop's state crosses an exec: the view, each view's selection and scroll, the lanes sort, and
    (#856) the simple or dev mode and the tokens screen."""
    if not isinstance(st, dict):
        return None
    out = {k: st[k] for k in ("view", "sel", "auto", "top", "mode", "tokens") if k in st}
    try:
        json.dumps(out)
    except (TypeError, ValueError):
        out = {"view": st.get("view")} if isinstance(st.get("view"), str) else {}
    return out


def apply_carry(st, carried):
    """Put a carried view and selection into a fresh state ST (only keys and views it already has)."""
    if not isinstance(st, dict) or not isinstance(carried, dict):
        return st
    if isinstance(carried.get("view"), str) and carried["view"] in (st.get("sel") or {}):
        st["view"] = carried["view"]
    if "mode" in st and carried.get("mode") in ("simple", "dev"):  # #856: an old pane carries none; keep the default
        st["mode"] = carried["mode"]
    if "tokens" in st and carried.get("tokens") in (None, "7d", "24h"):
        st["tokens"] = carried.get("tokens")
    if "auto" not in carried and isinstance(carried.get("sel"), dict):
        # issue #886: an older pane didn't say who picked the row, so the list opens at its top
        carried = dict(carried, auto=carried["sel"])
    for k in ("sel", "auto", "top"):
        mine, theirs = st.get(k), carried.get(k)
        if isinstance(mine, dict) and isinstance(theirs, dict):
            for name, value in theirs.items():
                if name in mine:
                    mine[name] = value
    return st


# ---------------------------------------------------------------- the pane's own state file

def state_path():
    import fleet_mesh as mesh
    return os.path.join(mesh.state_dir(), STATE_FILE)


def read_state(path=None):
    try:
        with open(path or state_path()) as f:
            got = json.load(f)
    except (OSError, ValueError):
        return None
    return got if isinstance(got, dict) else None


def pid_alive(pid):
    if not isinstance(pid, int) or isinstance(pid, bool) or pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False
    return True


# ---------------------------------------------------------------- the watcher

def probe(root):
    """None when the tree at ROOT imports the pane and builds its UI in a child python; else the reason."""
    try:
        p = subprocess.run([sys.executable, "-B", "-c", PROBE, os.path.join(root, "lib")], stdin=subprocess.DEVNULL,
                           stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, universal_newlines=True,
                           timeout=PROBE_TIMEOUT, cwd=root)
    except subprocess.TimeoutExpired:
        return "the import check timed out after %ds" % PROBE_TIMEOUT
    except (OSError, subprocess.SubprocessError) as e:
        return "the import check did not run: %s" % e
    if p.returncode == 0:
        return None
    lines = [ln.strip() for ln in (p.stderr or "").splitlines() if ln.strip()]
    return lines[-1] if lines else "the import check exited %d" % p.returncode


class Watcher:
    """One per watch loop: tick() on each data tick, busy() before a try, attempt() to check and plan the exec."""

    def __init__(self, argv, root=ROOT, script=SCRIPT, check=probe, carry=None):
        got = take_carry() if carry is None else carry
        self.argv, self.root, self.script, self.check = list(argv), root, script, check
        self.start = kit_id(root)
        self.seen = None  # the kit the last tick read, when it differs from start
        self.ready = None  # a kit read the same on two ticks in a row
        self.tried = set(t for t in got.get("tried") or [] if isinstance(t, str))
        self.carried = got.get("state") if isinstance(got.get("state"), dict) else None
        self.note = None
        self.plan = None  # (executable, argv, env) once attempt() passed
        self.startedAt = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())

    def tick(self):
        """True when a new kit is ready for a try: read the same on this tick and the last, other than the start one,
        not tried yet. An unreadable kit is unknown: no change, and the last sighting stands."""
        cur = kit_id(self.root)
        if cur is None:
            return False
        if self.start is None:  # the pane started while the kit could not be read: this is its kit
            self.start = cur
            self.record()
            return False
        if cur == self.start:
            self.seen = self.ready = None
            return False
        if cur != self.seen:
            self.seen, self.ready = cur, None
            return False
        if key_of(cur) in self.tried:
            return False
        self.ready = cur
        return True

    def attempt(self, state=None):
        """One try at the ready kit: the import check, then the exec plan. True when the pane should exec now."""
        kid = self.ready
        if kid is None:
            return False
        self.tried.add(key_of(kid))
        self.ready = None
        why = self.check(self.root)
        if why:
            self.note = "kit updated to %s, pane still on %s (restart failed: %s)" % (label(kid), label(self.start),
                                                                                     why)
            return False
        env = dict(os.environ)
        env[CARRY] = json.dumps({"tried": sorted(self.tried), "state": carry_of(state)})
        self.plan = (sys.executable, [sys.executable, self.script] + self.argv, env)
        return True

    def exec_now(self):
        """Replace this process with the planned one. The caller has put the terminal back."""
        exe, argv, env = self.plan
        try:
            signal.signal(signal.SIGINT, signal.SIG_DFL)  # an ignored signal stays ignored across exec
        except (ValueError, OSError):
            pass
        sys.stdout.flush()
        os.execve(exe, argv, env)

    def record(self):
        """$FLEET_STATE/info-pane.json for fleet doctor and fleet update. Best effort."""
        kid = self.start
        d = {"pid": os.getpid(), "version": kid[0] if kid else None, "head": kid[1] if kid else None,
             "startedAt": self.startedAt, "pane": os.environ.get("TMUX_PANE") or None, "reexec": True}
        try:
            path = state_path()
            tmp = "%s.%d.tmp" % (path, os.getpid())
            with open(tmp, "w") as f:
                json.dump(d, f)
                f.write("\n")
            os.replace(tmp, path)
        except OSError:
            pass

    def forget(self):
        """On a clean exit: drop the state file when it is still this pane's."""
        try:
            path = state_path()
            if (read_state(path) or {}).get("pid") == os.getpid():
                os.unlink(path)
        except OSError:
            pass


def busy(st=None, pending=b"", job=None, ui=None):
    """Why the pane can't exec right now, or None: a key half read, a read or any other thread running (an approve's
    notify, say), a quit prompt, an outbox prompt or card, a calls pick."""
    if pending:
        return "a key is half read"
    if job is not None:
        return "a read is running"
    if threading.active_count() > 1:
        return "a thread is running"
    if isinstance(st, dict):
        if st.get("prompt"):
            return "a prompt is open"
        ob = st.get("ob")
        if isinstance(ob, dict) and (ob.get("prompt") is not None or ob.get("refused") is not None or ob.get("card")):
            return "an outbox card or prompt is open"
    views = getattr(ui, "views", None) or []
    for v in views:
        try:
            if hasattr(v, "prompting") and v.prompting(st):
                return "a prompt is open"
        except Exception:
            return "a view can't tell"
    return None


# ---------------------------------------------------------------- the panes on the tmux server (fleet update)

def tm(*args):
    sock = os.environ.get("FLEET_TMUX_SOCKET")
    argv = ["tmux", *(["-uL", sock] if sock else ["-u"]), *args]
    p = subprocess.run(argv, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                       universal_newlines=True, timeout=10)
    if p.returncode != 0:
        raise RuntimeError((p.stderr or "").strip() or "tmux %s exited %d" % (args[0], p.returncode))
    return p.stdout.rstrip("\n")


def start_command(raw):
    """The shell command a pane was started with, from #{pane_start_command}. tmux shows a command given as one
    argument (the layout's new-window, burn_command()) wrapped in double quotes with its own quotes escaped
    ("/kit/bin/fleet info-pane --watch 30"); one given as words, bare. Either way: the string to run again."""
    import shlex
    raw = (raw or "").strip()
    try:
        words = shlex.split(raw)
    except ValueError:
        return raw
    if len(words) == 1 and raw[:1] in "\"'" and any(c.isspace() for c in words[0]):
        return words[0]
    return raw


def tagged_panes():
    """[{pane, dead, pid, command}] for every live pane tagged @fleet-desk-burn-pane; [] without a server."""
    try:
        sessions = tm("list-sessions", "-F", "#{session_name}").splitlines()
    except (RuntimeError, OSError, subprocess.SubprocessError):
        return []
    out, seen = [], set()
    for s in sessions:
        try:
            pane = tm("show-options", "-qv", "-t", s, BURN_PANE).strip()  # tmux 3.6 refuses an =name here
        except (RuntimeError, OSError, subprocess.SubprocessError):
            continue
        if not pane.startswith("%") or pane in seen:
            continue
        try:
            f = tm("display-message", "-p", "-t", pane, "#{pane_id}\t#{pane_dead}\t#{pane_pid}\t#{pane_start_command}")
        except (RuntimeError, OSError, subprocess.SubprocessError):
            continue
        parts = f.split("\t", 3)
        if len(parts) < 4 or parts[0] != pane:
            continue
        seen.add(pane)
        out.append({"pane": pane, "dead": parts[1] == "1", "pid": parts[2],
                    "command": start_command(parts[3])})
    return out


def runs_this_kit(command, root=ROOT):
    """True when a pane's start command runs this kit's bin/fleet or lib/fleet_burn_pane.py. A pane of another kit
    install (a scratch kit a test updates, a second checkout) is not this update's to restart."""
    import shlex
    try:
        words = shlex.split(command or "")
    except ValueError:
        words = (command or "").split()
    mine = {os.path.realpath(os.path.join(root, "bin", "fleet")), os.path.realpath(os.path.join(root, "bin", "tafk")),
            os.path.realpath(os.path.join(root, "lib", "fleet_burn_pane.py"))}
    for w in words:
        if os.path.isabs(w) and (os.path.realpath(w) in mine or os.path.normpath(w) in {
                os.path.join(root, "bin", "fleet"), os.path.join(root, "bin", "tafk"),
                os.path.join(root, "lib", "fleet_burn_pane.py")}):
            return True
    return False


def respawn(p):
    """respawn-pane -k with the pane's own command and the env the layout gives the info pane (#683, #757)."""
    import fleet_desk_layout as layout
    command = p["command"].strip()
    flags = [a for k, v in layout.burn_env().items() for a in ("-e", "%s=%s" % (k, v))]
    tm("respawn-pane", "-k", "-t", p["pane"], *flags, command)


def after_update(force=False, root=ROOT, say=print):
    """After fleet update (or `fleet info-pane --restart` with FORCE): every tagged info pane runs this kit or will.
    Returns how many panes still run an older kit."""
    kid = kit_id(root)
    now = label(kid)
    st = read_state() or {}
    left = 0
    for p in tagged_panes():
        if p["dead"] or not runs_this_kit(p["command"], root):
            continue
        mine = st.get("pane") == p["pane"] and st.get("reexec") and pid_alive(st.get("pid"))
        if mine and not force:
            if kid and st.get("version") != kid[0]:
                say("info pane %s runs v%s; it restarts itself on %s at its next quiet tick" % (
                    p["pane"], st.get("version"), now))
            continue
        ran = ("v%s" % st["version"]) if mine and st.get("version") else "a kit from before #813"
        try:
            respawn(p)
        except (RuntimeError, OSError, subprocess.SubprocessError, ImportError) as e:
            left += 1
            say("info pane %s runs %s, restart it: fleet info-pane --restart (respawn failed: %s)" % (p["pane"], ran,
                                                                                                    e))
            continue
        say("info pane %s restarted on %s (it ran %s)" % (p["pane"], now, ran))
    return left

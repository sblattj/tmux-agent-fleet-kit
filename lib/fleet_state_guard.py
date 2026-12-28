#!/usr/bin/env python3
"""Only the installed kit uses the fleet's real records.

A test or a lane that runs kit code from a work copy (a git worktree, a second checkout) can inherit the live FLEET_STATE,
or leave it unset and get the default folder. This module stops such code before its first read or write of a record.
Python 3.9+ stdlib only.

Which folder is real (after links and relative paths are resolved):
- <login home>/.local/state/fleet, where the login home comes from the passwd entry, never from HOME;
- a folder with a marker file (.fleet-install.json), which an installed kit leaves in any other state folder it uses.
  Folders under the temp dirs get no marker.
Which code is installed (the root is this file's own ../, never the cwd or a variable), first match wins:
1. the root `<login home>/.local/bin/fleet` points to, or one listed in the folder's marker: installed;
2. an update's staging copy (.fleet-update.XXXXXX, no .git), or the tree an update put aside (ROOT.prev-v...): installed;
3. a copy in Claude's plugin folder: installed;
4. a linked git worktree: a work copy, refused;
5. another install is known: a work copy, refused;
6. otherwise this check can't tell: it says so once and the kit goes on.
Every copy may use test-slots/ in the folder: the locks that keep test runs apart (test/run_all.py) are no records.
No environment variable gives a git worktree write access. FLEET_PREFIX names the folder of another installed `fleet` link,
which counts like the login home's, but never for a worktree. FLEET_LOGIN_HOME (tests) adds a second login home to protect; it never
takes the real one away.

How it is used:
- Python: `import fleet_state_guard` in every file that can be run or picks the state folder,
  its own or that of a kit module it imports at the top. In code that is not
  installed it adds an audit hook, so every open, rename, delete, listing and bind on a real folder is checked by its
  path, wherever the path came from (a variable, --state, a goal file argument). An installed kit gets no hook.
- Shell: `. lib/fleet_state_guard.sh; fleet_state_guard ROOT PATH`.

FLEET_REAL_RECORDS=read lets a work copy's Python programs read the real records, never write them. They say so each time.
Its shell commands (bin/fleet) stay refused, since those can write.

The live tmux server is guarded the same way, since a test folder alone does not keep a work copy off it: a lookup, a new
window or a kill on `tmux -L fleet` in the user's own socket folder is refused before tmux starts (the shell asks in
lib/fleet_tmux_socket.sh, Python in the hook). Only the kit's standard socket is known here. FLEET_LIVE_TMUX_SOCKET (tests) is the socket path of the made-up fleet FLEET_LOGIN_HOME names; it adds one.
"""
import json
import os
import re
import sys
import tempfile
import threading

try:
    import pwd
except ImportError:  # not a POSIX Python
    pwd = None

ROOT = os.path.dirname(os.path.dirname(os.path.realpath(__file__)))
MARKER = ".fleet-install.json"
NOTE = ".fleet-install-unsure"
READ_VAR = "FLEET_REAL_RECORDS"
SHARED = "test-slots"  # bin/fleet-test-slot: locks that keep test runs of every copy apart, not records
REFUSED = 3
# fleet_caller._pane_id: which pane does this process run in? It asks the server it is a child of, live or not, and
# changes nothing. The one tmux call a work copy may make there.
WHO_AM_I = ["-S", "list-panes", "-a", "-F", "#{pane_pid} #{pane_id}"]
TEST_SETUP = "export FLEET_STATE=$(mktemp -d) FLEET_TMUX_SOCKET=fleet-test-$$"
INSTALLED, UNSURE, WORK_COPY = "installed", "unsure", "work-copy"
KIT_PROGRAM = re.compile(r"(^|/)(fleet|tafk|fleet-(?!test-slot$)[a-z-]+)$|(^|/)lib/(fleet_|watch_sources/|listen_sources/)[^/]*\.(py|sh)$")
WRITE_FLAGS = os.O_WRONLY | os.O_RDWR | os.O_CREAT | os.O_TRUNC | os.O_APPEND
# audit event -> positions of (path, dir fd) in its arguments; every one of these changes something
WRITES = {
    "os.rename": ((0, 2), (1, 3)), "os.link": ((0, 2), (1, 3)), "os.symlink": ((1, 2),), "os.mkdir": ((0, 2),),
    "os.rmdir": ((0, 1),), "os.remove": ((0, 1),), "os.truncate": ((0, None),), "os.chmod": ((0, 2),),
    "os.chown": ((0, 3),), "os.utime": ((0, 3),), "os.setxattr": ((0, None),), "os.removexattr": ((0, None),),
    "os.chflags": ((0, None),), "os.lchflags": ((0, None),),
}
READS = {"os.listdir": 0, "os.scandir": 0, "os.walk": 0, "os.fwalk": 0}
SPAWNS = ("subprocess.Popen", "os.exec", "os.posix_spawn")

_local = threading.local()
_said = set()


# ---- where things are ---------------------------------------------------------------------------------------

def login_homes():
    homes = []
    if pwd is not None:
        try:
            homes.append(pwd.getpwuid(os.getuid()).pw_dir)
        except KeyError:  # a uid with no passwd entry (some containers)
            pass
    if os.environ.get("FLEET_LOGIN_HOME"):
        homes.append(os.environ["FLEET_LOGIN_HOME"])
    return [h for h in homes if h and os.path.isabs(h)]


def default_state(home):
    return os.path.join(home, ".local", "state", "fleet")


def env_state(env=None):
    """The state folder a kit program with this environment picks."""
    env = os.environ if env is None else env
    if env.get("FLEET_STATE"):
        return env["FLEET_STATE"]
    base = env.get("XDG_STATE_HOME") or os.path.join(env.get("HOME") or os.path.expanduser("~"), ".local", "state")
    return os.path.join(base, "fleet")


def _same(a, b):
    """The same place, also when a file system ignores case or one of the two isn't there yet."""
    if a == b:
        return True
    try:
        return os.path.samestat(os.stat(a), os.stat(b))
    except (OSError, ValueError):
        return False


def _parents(path):
    while True:
        yield path
        up = os.path.dirname(path)
        if up == path:
            return
        path = up


def _marker_home(folder):
    """The home of the installer that wrote the marker, or None."""
    try:
        with open(os.path.join(folder, MARKER), encoding="utf-8") as f:
            home = json.load(f).get("home")
        return home if isinstance(home, str) and os.path.isabs(home) else None
    except (OSError, ValueError, AttributeError, RecursionError):
        return None


def _marker_roots(folder):
    """The roots a marker lists, or None without a marker. A damaged one still marks the folder; it lists nothing."""
    path = os.path.join(folder, MARKER)
    if not os.path.lexists(path):
        return None
    try:
        with open(path, encoding="utf-8") as f:
            roots = json.load(f).get("roots")
        return [r for r in roots if isinstance(r, str) and os.path.isabs(r)]
    except (OSError, ValueError, TypeError, AttributeError, RecursionError):
        return []


def real_folder(path):
    """(folder, login home or None, marker roots) of the real folder that holds path, else None."""
    real = os.path.realpath(path)
    homes = [(h, os.path.realpath(default_state(h))) for h in login_homes()]
    for folder in _parents(real):
        roots = _marker_roots(folder)
        home = next((h for h, state in homes if _same(folder, state)), None)
        if home or roots is not None:
            return folder, home, roots or []
    return None


def _linked_root(home, prefix=None):
    """The kit root <home>/.local/bin/fleet points to, or None. The kit may be away for a moment (an update's swap)."""
    link = os.path.join(prefix or os.path.join(home, ".local"), "bin", "fleet")
    if not os.path.islink(link):
        return None
    target = os.path.realpath(link)
    return os.path.dirname(os.path.dirname(target)) if os.path.basename(os.path.dirname(target)) == "bin" else None


def linked_worktree(root):
    try:
        with open(os.path.join(root, ".git"), encoding="utf-8") as f:
            text = f.read(4096)
    except (OSError, ValueError):  # a main checkout has a folder there, a copied tree has nothing
        return False
    return "/worktrees/" in text.replace("\\", "/")  # a submodule's .git file names /modules/ instead


def _staging(root):
    return any(os.path.basename(p).startswith(".fleet-update.") for p in _parents(root)) \
        and not os.path.lexists(os.path.join(root, ".git"))


def _plugin_copy(root, homes):
    places = [os.path.join(h, d) for h in homes for d in (".claude",)]
    if os.environ.get("CLAUDE_CONFIG_DIR"):
        places.append(os.environ["CLAUDE_CONFIG_DIR"])
    for h in homes:  # another Claude home (~/.claude-work), also when a timer or a tmux server lost CLAUDE_CONFIG_DIR
        try:
            places += [os.path.join(h, n) for n in os.listdir(h) if n.startswith(".claude-")]
        except OSError:
            pass
    places = [os.path.realpath(os.path.join(p, "plugins", sub)) for p in places for sub in ("cache", "marketplaces")]
    return any(_same(up, p) for up in _parents(root) for p in places)


def _prefix_root(homes):
    """The kit root the `fleet` link under FLEET_PREFIX points to, or None. A git worktree there is still a work copy."""
    prefix = os.environ.get("FLEET_PREFIX")
    if prefix and not os.path.isabs(prefix):
        try:
            prefix = os.path.join(os.getcwd(), prefix)  # not abspath: it reads link/.. as text, the installer follows the link
        except OSError:  # that folder is gone
            return None
    # A prefix in a temp folder is a test's, unless the login home is made up too
    if not prefix or (_temp(prefix) and not all(_temp(h) for h in homes)):
        return None
    root = _linked_root(None, prefix)
    return None if root and linked_worktree(root) else root


def _known(found):
    """The installed roots for a real folder: what its login home's `fleet` link points to, and what its marker lists."""
    _folder, home, marked = found
    homes = [home] if home else login_homes()
    linked = [_linked_root(h) for h in homes] + [_prefix_root(homes)]
    return [r for r in linked if r] + marked


def _on_disk(root):
    return os.path.isfile(os.path.join(root, "lib", "fleet_mesh.py"))


def _others(found):
    """Is an installed kit known, and still on disk?"""
    return any(_on_disk(r) for r in _known(found))


def verdict(root, found):
    """INSTALLED, UNSURE or WORK_COPY for the code under root and the real folder `found` (real_folder)."""
    root, homes = os.path.realpath(root), login_homes()
    known = _known(found)
    for r in known:
        if _same(root, os.path.realpath(r)) or root.startswith(os.path.realpath(r) + ".prev-v"):
            return INSTALLED
    if _staging(root):
        return INSTALLED
    if _plugin_copy(root, homes):
        return INSTALLED
    if linked_worktree(root):
        return WORK_COPY
    if _others(found):
        return WORK_COPY
    return UNSURE


# ---- what it says -------------------------------------------------------------------------------------------

def refusal(root, path):
    return ("fleet: this copy of the kit (%s) is not the installed one, so it does not use the fleet's real records (%s).\n"
            "Give it a test folder and tmux server first: %s   Its Python programs may read the real ones with %s=read%s"
            % (root, path, TEST_SETUP, READ_VAR,
               "" if linked_worktree(root) else "   If this is the copy you use, run its installer once."))


def home_refusal(root, home, prefix=False):
    return ("fleet: this copy of the kit (%s) is not the installed one, so its installers do not touch your real home (%s).\n"
            "Give it a test home, folder and tmux server first: %s HOME=$(mktemp -d)%s"
            % (root, home, TEST_SETUP, "; unset FLEET_PREFIX, and no --prefix to a real install" if prefix else ""))


def server_refusal(root, path):
    return ("fleet: this copy of the kit (%s) is not the installed one, so it does not use the fleet's live tmux server (%s).\n"
            "Give it a test folder and tmux server first: %s" % (root, path, TEST_SETUP))


def _say(text):
    if text not in _said:
        _said.add(text)
        try:
            print(text, file=sys.stderr, flush=True)
        except (OSError, ValueError, AttributeError):
            pass


def _unsure(root, folder, write):
    """Say once per copy of the kit that the check can't tell. The note is only a memory; without it, it says it again.
    A read leaves none: a command that only looks changes nothing."""
    note = os.path.join(folder, NOTE)
    try:
        with open(note, encoding="utf-8") as f:
            if root in f.read().splitlines():
                return
    except (OSError, ValueError):
        pass
    _say("fleet: can't tell whether this copy of the kit (%s) is the installed one; going on with %s. Run its installer "
         "once to settle it." % (root, folder))
    if write and os.path.isdir(folder):
        try:
            with os.fdopen(os.open(note, os.O_WRONLY | os.O_CREAT | os.O_APPEND | getattr(os, "O_NOFOLLOW", 0), 0o600), "a") as f:
                f.write(root + "\n")
        except OSError:
            pass


def _shared(path, folder):
    """Is path in the one place of the folder that every copy of the kit uses?"""
    shared = os.path.join(os.path.realpath(folder), SHARED)
    return any(_same(up, shared) for up in _parents(os.path.realpath(path)))


def check(path, write=True, root=None):
    """True when code under root may use path. Else it says why and returns False."""
    root = root or ROOT
    found = real_folder(path)
    if found is None or _shared(path, found[0]):
        return True
    is_ = verdict(root, found)
    if is_ == INSTALLED:
        return True
    if is_ == UNSURE:
        _unsure(root, found[0], write)
        return True
    if os.environ.get(READ_VAR) == "read" and not write:
        _say("fleet: %s=read: this copy of the kit (%s) reads the fleet's real records (%s) and writes nothing there."
             % (READ_VAR, root, found[0]))
        return True
    _say(refusal(root, found[0]))
    return False


def live_servers():
    """[(login home, socket path)] of the live tmux servers this check knows."""
    homes = login_homes()
    if not homes:
        return []
    out = [(homes[0], os.path.join("/tmp", "tmux-%d" % os.getuid(), "fleet"))]
    if os.environ.get("FLEET_LIVE_TMUX_SOCKET") and len(homes) > 1:
        out.append((homes[1], os.environ["FLEET_LIVE_TMUX_SOCKET"]))
    return out


def tmux_socket(argv, env):
    """The socket path a tmux command line reaches: -S, else -L, else the server of $TMUX, else the default one."""
    base = env.get("TMUX_TMPDIR") or "/tmp"
    if not os.path.isdir(base):  # tmux falls back to /tmp when that folder isn't there
        base = "/tmp"
    folder = os.path.join(base, "tmux-%d" % os.getuid())
    name, i = None, 1
    while i < len(argv) and argv[i].startswith("-") and argv[i] != "-":
        for at, c in enumerate(argv[i][1:], 2):
            if c in "SLfcT":  # tmux's own options with a value: the rest of this word, or the next one
                value = argv[i][at:]
                if not value:
                    i += 1
                    value = argv[i] if i < len(argv) else ""
                if c == "S":
                    return value
                if c == "L":
                    name = value
                break
        i += 1
    if name:
        return os.path.join(folder, name)
    return (env.get("TMUX") or "").split(",")[0] or os.path.join(folder, "default")


def check_server(path, root=None, old=False):
    """True when code under root may talk to the tmux server on this socket path. old: it is about to stop tmux's default
    server, where a fleet from before the kit had its own socket still runs."""
    root = root or ROOT
    for home, live in live_servers():
        live = os.path.join(os.path.dirname(live), "default") if old else live
        if _same(os.path.realpath(path), os.path.realpath(live)) \
                and verdict(root, (default_state(home), home, _marker_roots(default_state(home)) or [])) == WORK_COPY:
            _say(server_refusal(root, path))
            return False
    return True


# ---- the hook -----------------------------------------------------------------------------------------------

def _path(value, dir_fd=None):
    if isinstance(value, int):
        return None  # an open file: its open was checked
    try:
        value = os.fsdecode(value)
    except TypeError:
        return None
    if not os.path.isabs(value) and isinstance(dir_fd, int) and dir_fd >= 0:
        base = _fd_path(dir_fd)
        return os.path.join(base, value) if base else None
    return value


def _fd_path(fd):
    try:
        if sys.platform == "darwin":
            import fcntl
            return os.fsdecode(fcntl.fcntl(fd, 50, b"\0" * 1024).split(b"\0", 1)[0])  # 50: F_GETPATH
        return os.readlink("/proc/self/fd/%d" % fd)
    except (OSError, ValueError):
        return None


def _stop(path, write=True):
    if path and not check(path, write):
        raise SystemExit(REFUSED)


def _opened(args):
    path, flags = _path(args[0]), args[2] if len(args) > 2 and isinstance(args[2], int) else 0
    if path is None:
        return
    write = bool(flags & WRITE_FLAGS)
    # os.open's event has no dir_fd, so a bare name may belong to a folder that was opened to read
    if write and not os.path.isabs(path) and getattr(_opened, "folder", None):
        _stop(_opened.folder)
    _stop(path, write)
    if not write and os.environ.get(READ_VAR) == "read" and real_folder(path) and os.path.isdir(path):
        _opened.folder = path


def _spawned(event, args):
    """A program of the installed kit would write for this code, so it counts as this code's own write."""
    if event == "subprocess.Popen":
        argv, env = args[1], args[3]
        cwd = args[2]
    else:
        argv, env, cwd = args[1], args[2], None
    if isinstance(argv, (str, bytes, os.PathLike)):
        argv = os.fsdecode(argv).split()
    words = []
    for a in list(argv or [])[:12]:
        try:
            words.append(os.fsdecode(a))
        except TypeError:
            return
    at = next((i for i, w in enumerate(words) if os.path.basename(w) == "tmux"), None)
    kit = any(KIT_PROGRAM.search(w) for w in words[:6])
    if at is None and not kit:
        return
    try:
        env = os.environ if env is None else {os.fsdecode(k): os.fsdecode(v) for k, v in dict(env).items()}
    except (TypeError, ValueError):
        env = os.environ
    if at is not None:
        if at and "TMUX" in words[:at]:  # env -u TMUX tmux ...
            env = {k: v for k, v in env.items() if k != "TMUX"}
        if words[at + 1:at + 2] + words[at + 3:] != WHO_AM_I and not check_server(tmux_socket(words[at:], env)):
            raise SystemExit(REFUSED)
    if not kit:
        return
    state = env_state(env)
    _stop(os.path.join(os.fsdecode(cwd), state) if cwd else state)


def _hook(event, args):
    if event != "open" and event not in WRITES and event not in READS and event not in SPAWNS \
            and event not in ("sqlite3.connect", "socket.bind", "socket.connect"):
        return
    if getattr(_local, "busy", False):
        return
    _local.busy = True
    try:
        if event == "open":
            _opened(args)
        elif event in WRITES:
            for at, fd in WRITES[event]:
                if at < len(args):
                    _stop(_path(args[at], args[fd] if fd is not None and fd < len(args) else None))
        elif event in READS:
            _stop(_path(args[0]) if args and args[0] is not None else os.getcwd(), write=False)
        elif event in SPAWNS:
            _spawned(event, args)
        elif event == "sqlite3.connect":
            name = os.fsdecode(args[0]) if isinstance(args[0], (str, bytes, os.PathLike)) else ""
            readonly = name.startswith("file:") and "mode=ro" in name
            name = name[5:].split("?")[0] if name.startswith("file:") else name
            if name and not name.startswith(":memory:"):
                _stop(name, write=not readonly)
        elif len(args) > 1 and isinstance(args[1], (str, bytes)) and args[1] and args[1][:1] not in ("\0", b"\0"):
            _stop(_path(args[1]))
    finally:
        _local.busy = False


# ---- the marker ---------------------------------------------------------------------------------------------

def _temp(path):
    places = {"/tmp", "/private/tmp", "/var/tmp", "/private/var/folders"}
    try:
        places.add(tempfile.gettempdir())
    except OSError:  # no temp folder can be written (a full disk, a read-only sandbox); a read must still work
        pass
    places = [os.path.realpath(p) for p in places]
    return any(_same(up, p) for up in _parents(os.path.realpath(path)) for p in places)


def _write_marker(folder, roots, home=None):
    path, tmp = os.path.join(folder, MARKER), None
    body = {"note": "The fleet's real records. Only these copies of the kit use them.", "roots": roots}
    home = home or _marker_home(folder)
    if home:
        body["home"] = home
    try:
        fd, tmp = tempfile.mkstemp(dir=folder, prefix=MARKER + ".")
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(body, f, indent=1)
            f.write("\n")
        os.replace(tmp, path)
        return True
    except OSError:
        if tmp and os.path.lexists(tmp):
            os.unlink(tmp)
        return False


def mark(folder, root=None):
    """An installed kit marks a state folder that is not the default one. Never fails, never marks a temp folder."""
    root = os.path.realpath(root or ROOT)
    folder = os.path.realpath(folder)
    home = next((h for h in login_homes() if _linked_root(h) == root), None)
    if not home or not os.path.isdir(folder):
        return False
    if any(_same(folder, default_state(h)) for h in login_homes()):
        return False
    found = real_folder(folder)
    if found and not _same(found[0], folder):  # a folder inside the records; the marker is up there
        return False
    roots = _marker_roots(folder)
    if root in (roots or []) or (roots is None and _temp(folder)):
        return False
    return _write_marker(folder, [r for r in roots or [] if os.path.isdir(r)] + [root], _marker_home(folder) or os.path.realpath(home))


def check_home(home, root=None, every=False):
    """May an installer of root change this home (its commands, rules and CLI settings)? Not from a git worktree while
    another kit is installed in that login home, whatever state folder it was given. every: from no work copy at all."""
    root = os.path.realpath(root or ROOT)
    worktree = linked_worktree(root)
    state = os.path.realpath(env_state())
    for h in login_homes():
        # An install with its own state folder is named in the marker there. One a test home's installer wrote says nothing
        # about this home.
        wrote = None if worktree else _marker_home(state)
        own = _marker_roots(state) or [] if wrote and _same(os.path.realpath(wrote), os.path.realpath(h)) else []
        found = (default_state(h), h, (_marker_roots(default_state(h)) or []) + own)
        if (home and _same(os.path.realpath(home), os.path.realpath(h)) and (every or worktree)
                and verdict(root, found) == WORK_COPY and _others(found)):
            _say(home_refusal(root, h))
            return False
    others = [r for r in (_prefix_root([h]) for h in login_homes()) if r] if worktree else []
    if any(map(_on_disk, others)):  # that `fleet` link is another install's, whatever HOME says
        _say(home_refusal(root, os.environ["FLEET_PREFIX"], True))
        return False
    return True


def adopt(folder, root=None, dry=False):
    """An installer names its own copy as the installed one. A git worktree is refused while another install is there."""
    root = os.path.realpath(root or ROOT)
    if not check_home(os.environ.get("HOME"), root):
        return False
    found = real_folder(folder)
    if found and linked_worktree(root) and verdict(root, found) == WORK_COPY and _others(found):
        _say(refusal(root, found[0]))
        return False
    folder = os.path.realpath(folder)
    if dry or _staging(root):
        return True
    home = os.path.realpath(os.environ.get("HOME") or os.path.expanduser("~"))
    if found and not os.path.isdir(folder) and verdict(root, found) != INSTALLED:  # without the mark this copy stays refused
        try:
            os.makedirs(folder, 0o700)
        except OSError as e:
            _say("fleet: can't make %s (%s), so this copy of the kit is not marked as the installed one." % (folder, e.strerror))
            return False
    if os.path.isdir(folder) and (found or not _temp(folder)) and (_marker_roots(folder), _marker_home(folder)) != ([root], home):
        _write_marker(folder, [root], home)
    return True


def updated(folder, root=None):
    """`fleet update` refreshed root. It names root next to the other installs in the marker when only FLEET_PREFIX, or
    nothing yet, says root is installed. It never makes a work copy an installed one: only an installer does."""
    root = os.path.realpath(root or ROOT)
    if not check_home(os.environ.get("HOME"), root) or not check(folder, root=root):
        return False
    found = real_folder(folder)
    folder = found[0] if found else os.path.realpath(folder)
    roots = _marker_roots(folder) or []
    linked = [r for r in map(_linked_root, login_homes()) if r]
    if not _staging(root) and os.path.isdir(folder) and (found or not _temp(folder)) \
            and not any(_same(root, os.path.realpath(r)) for r in linked + roots):
        home = _marker_home(folder) or os.path.realpath(os.environ.get("HOME") or os.path.expanduser("~"))
        _write_marker(folder, [r for r in roots if os.path.isdir(r)] + [root], home)
    return True


# ---- start --------------------------------------------------------------------------------------------------

def arm():
    """Once per process: nothing for the installed kit (it marks its folder), the hook for any other copy."""
    if getattr(sys, "_fleet_state_guard", None):
        return
    sys._fleet_state_guard = ROOT
    homes = login_homes()
    if homes and all(verdict(ROOT, (default_state(h), h, _marker_roots(default_state(h)) or [])) == INSTALLED for h in homes):
        if os.environ.get("FLEET_STATE") or os.environ.get("XDG_STATE_HOME"):
            mark(env_state())
        return
    sys.addaudithook(_hook)


def main(argv):
    if len(argv) != 3 or argv[0] not in ("check", "may", "adopt", "adopt-dry", "updated", "server", "old-server", "home",
                                          "uninstall"):
        print("usage: fleet_state_guard.py check|may|adopt|adopt-dry|updated|server|old-server|home|uninstall ROOT PATH", file=sys.stderr)
        return 2
    verb, root, path = argv
    if verb.startswith("adopt"):
        return 0 if adopt(path, root, dry=verb == "adopt-dry") else REFUSED
    if verb in ("home", "uninstall"):
        return 0 if check_home(path, root, every=verb == "uninstall") else REFUSED
    if verb == "updated":
        return 0 if updated(path, root) else REFUSED
    if verb in ("server", "old-server"):
        return 0 if check_server(path, root, old=verb == "old-server") else REFUSED
    if verb == "may":
        found = real_folder(path)
        return REFUSED if found and verdict(root, found) == WORK_COPY else 0
    if not check(path, write=True, root=root):
        return REFUSED
    mark(path, root)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
arm()

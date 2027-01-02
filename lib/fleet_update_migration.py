"""Destination hook for the 0.x to 1.x migration. Python 3.9+."""

import argparse
import base64
from contextlib import contextmanager, suppress
from dataclasses import dataclass
import fcntl
import glob
import hashlib
import importlib
import inspect
import json
import os
from pathlib import Path
import pwd
import re
import shlex
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import time
sys.path += {os.path.dirname(os.path.realpath(__file__))}.difference(sys.path)  # this file may be loaded on its own
import fleet_state_guard  # noqa: E402,F401  only the installed kit uses the real records


# The updater runs this file as a script. Unit modules import it by name and must get these same classes,
# or a Refusal they raise would not be the Refusal main() catches.
sys.modules.setdefault("fleet_update_migration", sys.modules[__name__])

MODULE = Path(__file__).resolve()
RETIRED_DESKS = {"WATCH", "LEARN", "LISTEN", "BROWSE"}
DESKS = {"ROUTE", "DECIDE", "AUTH", "OUTBOX", "INBOX"} | RETIRED_DESKS
LAST_0X = "v0.74.1"  # where a fleet that cannot move yet should stay
# The last release that still moves a 0.x fleet to 1.x (#645). The release lane checks it against the last tag before
# this ships.
LAST_MOVE = "v1.0.6"
# A release that can still move 0.x sets True. This one has no units for that move, so it refuses one; tests set True,
# with their own fixture units, to reach the journal, lock and backup through a first plan.
FIRST_MOVE = False
MOVE_GONE = (f"this release can't move a 0.x fleet; go back to {LAST_0X} and run fleet update --to {LAST_MOVE}. "
             f"The fleet's state is unchanged; a fleet on a release before {LAST_0X} updates to {LAST_0X} first")
PENDING = "migration pending: run fleet update"
SCHEMA = 2  # of backup and journal; 1 was never released, so there is no way up from it
SPARE = 64 * 1024 * 1024  # bytes that must stay free next to the backup


class Refusal(Exception):
    pass


class Busy(Refusal):
    """Another writer has the lock."""


class Interrupted(Exception):
    pass


STOPS = {signal.SIGALRM, signal.SIGTERM, signal.SIGINT, signal.SIGHUP}  # what ends a run that has a command going


def version(root):
    text = (root / "VERSION").read_text(encoding="utf-8").strip()
    match = re.fullmatch(r"v?(\d+)\.(\d+)\.(\d+)", text)
    if not match:
        raise Refusal(f"cannot read a release version from {root / 'VERSION'}")
    return tuple(map(int, match.groups()))


def pending_line(root):
    """A fleet on a prerelease finishes on that one. A plain update would move it to a later release."""
    try:
        number = ".".join(map(str, version(root)))
        tags = subprocess.run(["git", "-C", str(root), "tag", "--no-column", "--points-at", "HEAD", "--list", f"v{number}*"],
                              capture_output=True, text=True, timeout=10, check=False,
                              stdin=subprocess.DEVNULL).stdout.split() if (root / ".git").exists() else []
    except (Refusal, OSError, ValueError, subprocess.SubprocessError):  # a check never fails
        return PENDING
    found = [int(tag.rpartition(".")[2]) for tag in tags if re.fullmatch(rf"v{re.escape(number)}-rc\.\d+", tag)]
    return PENDING + (f" --to v{number}-rc.{max(found)}" if found and f"v{number}" not in tags else "")


# Issue #616, the rule of #615 (install/common.sh fc_guard_inherited) for the migration's own writes. A fleet lane exports
# FLEET_STATE, FLEET_CONFIG_DIR, CODEX_HOME and the rest pointing into the login home, and Roots resolves those before
# HOME. So an update run in a lane with a scratch HOME (a sandbox check) wrote the live backup, journal and state, and
# stopped half way when an installer it ran refused. When HOME is not the login home but one of these still points into
# it (and not into HOME), refuse before any write and name each one. The same list as FC_INHERIT_VARS: an installer the
# migration runs checks all of them, so the migration refuses up front for any of them.
INHERIT_VARS = ("FLEET_CONFIG_DIR", "CODEX_HOME", "CLAUDE_CONFIG_DIR", "KIRO_HOME", "FLEET_AGY_HOME", "FLEET_OC_CONFIG_DIR",
                "XDG_CONFIG_HOME", "XDG_DATA_HOME", "XDG_STATE_HOME", "FLEET_STATE", "FLEET_PREFIX")


def inherited(env=None):
    """The (name, value) pairs that point into the login home while HOME is elsewhere. FLEET_LOGIN_HOME stands in for the
    passwd home (tests). HOME equal to the login home (an update in your own shell) is never checked."""
    env = os.environ if env is None else env

    def real(path):
        return os.path.realpath(os.path.expanduser(path))

    def inside(path, folder):
        return path == folder or path.startswith(folder.rstrip("/") + "/")
    home, login = env.get("HOME", ""), env.get("FLEET_LOGIN_HOME")
    if not login:
        try:
            login = pwd.getpwuid(os.getuid()).pw_dir
        except KeyError:  # a uid with no passwd entry (some containers): no login home to protect
            return []
    if not home or not login or real(home) == real(login):
        return []
    mine, theirs = real(home), real(login)
    return [(name, env[name]) for name in INHERIT_VARS
            if env.get(name) and inside(real(env[name]), theirs) and not inside(real(env[name]), mine)]


def guard_inherited(preview):
    """Refuse when inherited overrides would send this run's writes into the login home. A preview refuses too: the
    updater runs it before it moves the tree, so a warning there would let the tree move and the apply then refuse."""
    if os.environ.get("FLEET_INSTALL_ALLOW_INHERITED") == "1":
        return
    hits = inherited()
    if not hits:
        return
    raise Refusal(f"HOME is {os.environ.get('HOME')}, not your login home, but these still point into the login home, so "
                  f"{'a real run would' if preview else 'this run would'} write the live fleet state and config there:\n"
                  + "".join(f"  {name}={value}\n" for name, value in hits)
                  + "They are usually inherited from a fleet lane. Unset them to write under HOME (env"
                  + "".join(f" -u {name}" for name, _ in hits) + " fleet update), or set FLEET_INSTALL_ALLOW_INHERITED=1 "
                  f"to write there on purpose. Nothing was written (issue #616).")


def data_root(override, xdg, default):
    path = os.environ.get(override)
    return (Path(path) if path else Path(os.environ.get(xdg) or Path.home() / default) / "fleet").resolve()


class Roots:
    def __init__(self):
        self.state = data_root("FLEET_STATE", "XDG_STATE_HOME", ".local/state")
        self.config = data_root("FLEET_CONFIG_DIR", "XDG_CONFIG_HOME", ".config")
        self.work = self.state / "migration-1.0"

    def target(self, root, name):
        if root not in ("state", "config"):
            raise Refusal("unknown path root in migration backup")
        base = getattr(self, root)
        path = base / name
        if (Path(name).is_absolute() or ".." in Path(name).parts or
                path == base or path.parent.resolve() != path.parent):
            raise Refusal(f"unsafe migration path: {path}")
        return path

    def binding(self):
        return {"state": str(self.state), "config": str(self.config)}


def snapshot(path):
    try:
        with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as file:
            mode = os.fstat(file.fileno()).st_mode
            if not stat.S_ISREG(mode):
                raise Refusal(f"expected a regular file: {path}")
            return {"mode": stat.S_IMODE(mode), "data": base64.b64encode(file.read()).decode("ascii")}
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise Refusal(f"cannot read {path}: {exc.strerror}") from exc


def json_bytes(value):
    return (json.dumps(value, indent=2, sort_keys=True) + "\n").encode("utf-8")


def json_snapshot(value):
    return {"mode": 0o600, "data": base64.b64encode(json_bytes(value)).decode("ascii")}


def json_object(path, image, *, comments=False):
    if image is None:
        return {}
    try:
        raw = base64.b64decode(image["data"], validate=True).decode("utf-8")
        if comments:
            raw = "\n".join(line for line in raw.split("\n") if not line.lstrip().startswith("//"))
        result = json.loads(raw)
    except (ValueError, KeyError) as exc:
        raise Refusal(f"invalid JSON object in {path}") from exc
    if not isinstance(result, dict):
        raise Refusal(f"expected a JSON object in {path}")
    return result


def read_object(path, *, comments=False):
    image = snapshot(path)
    return json_object(path, image, comments=comments), image


def fsync_dir(path):
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def mkdir_durable(path):
    if not path.exists():
        mkdir_durable(path.parent)
        try:
            path.mkdir(mode=0o700)
        except FileExistsError:
            pass
        fsync_dir(path.parent)
    if not path.is_dir():
        raise Refusal(f"expected a directory: {path}")


def atomic_file(path, data, mode):
    mkdir_durable(path.parent)
    fd, temp = tempfile.mkstemp(prefix=".migration-", dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as out:
            out.write(data)
            os.fchmod(out.fileno(), mode)
            out.flush()
            os.fsync(out.fileno())
        os.replace(temp, path)
        fsync_dir(path.parent)
    finally:
        with suppress(FileNotFoundError):
            os.unlink(temp)


def put_image(path, image):
    if image is None:
        path.unlink()
        fsync_dir(path.parent)
    else:
        atomic_file(path, base64.b64decode(image["data"], validate=True), image["mode"])


def check_workspace(roots):
    if roots.work.is_symlink():
        raise Refusal(f"unsafe migration workspace: {roots.work}")
    if roots.work.exists():
        info = roots.work.stat()
        if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
            raise Refusal(f"migration workspace must be a private directory: {roots.work}; "
                          f"if it is yours, run chmod 700 {shlex.quote(str(roots.work))}")


@contextmanager
def migration_lock(roots):
    check_workspace(roots)
    mkdir_durable(roots.work)
    check_workspace(roots)
    fd = os.open(roots.work / "lock", os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
    with os.fdopen(fd, "r+b"):
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise Refusal("expected a regular migration lock file")
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise Busy("another migration is running; retry after it finishes") from exc
        yield


@dataclass(frozen=True)
class Step:
    key: str
    label: str
    root: str = ""
    name: str = ""
    before: dict = None
    after: dict = None
    preserve: bool = False

    def changed(self):
        return bool(self.name and not self.preserve and self.before != self.after)

    def verify(self, roots, allowed):
        path = roots.target(self.root, self.name)
        current = snapshot(path)
        if current not in allowed:
            raise Refusal(f"{path} changed outside migration; restore the recorded contents or reconcile it before retrying")
        return path, current

    def apply(self, roots, rollback=False):
        if self.changed():
            path, current = self.verify(roots, (self.before, self.after))
            wanted = self.before if rollback else self.after
            if current != wanted:
                put_image(path, wanted)


# The unit contract. An entry is MODULE or MODULE:FUNCTION; the function (default units) takes ctx and returns its units
# in order. Core runs them in that order, and in reverse for a rollback. An entry that cannot be loaded refuses the
# migration. The 1.0 move itself (save, install, desk restarts, settings, closing the old desks, read-back) ran on
# releases up to LAST_MOVE and is gone from this one (#645): its finished rows load as Gone. What stays is what a fleet
# that finished the move on an earlier 1.x still needs. fleet_migration_settings:inbox_units (INBOX's accepted sources,
# #574) came after rc.4 and fleet_migration_settings:roles_units (the retired desks out of roles.toml's desks line,
# #620) after 1.0.0, fleet_migration_settings:burn_units (roles.toml deska_burn_pane = "on", #644) after 1.0.5 and
# fleet_migration_settings:prefix2_units (roles.toml tmux_prefix2 on the live fleet tmux server, #647) after 1.0.6:
# each runs once on a fleet whose backup lacks it, before late_units, which may close the pane the update was typed in.
# fleet_migration_desks:late_units holds the queued restart of the desk an update ran in (RestartLast), which a later
# update does again when it was lost.
# The backup names the entries it was made from. An entry that a later release adds runs once on a fleet that already
# finished, so a correction to a released unit is a new entry, for example fleet_migration_settings:second_units.
UNIT_MODULES = ("fleet_migration_settings:inbox_units", "fleet_migration_settings:roles_units",
                "fleet_migration_settings:burn_units", "fleet_migration_settings:prefix2_units",
                "fleet_migration_desks:late_units")

# CLIs whose desks a passed migration rehearsal covers. Only such a rehearsal adds a name here. codex came after the 0.x
# move was gone (#645, #668): the later units (fleet_migration_settings) write files and the tmux server and touch no desk,
# and RestartLast restarts a desk with fleet desks restart, which test_desks_restart_clis.sh runs on codex desks;
# test_migration_engine.py CodexDesks runs those later updates with live codex desks.
TESTED_DESK_CLIS = ("claude", "agy", "opencode", "kiro", "codex")

# Who typed the update must not decide what a fleet command started by the migration may do.
LANE_IDENTITY = ("FLEET_ROLE", "FLEET_NAME", "FLEET_DESK", "FLEET_GOAL_FILE", "FLEET_MESH", "TMUX_PANE")


def require_tested_cli(desk, cli, old=None):
    """For the preflight of every unit that starts or restarts a desk. Core checks the desks that are live."""
    if cli not in TESTED_DESK_CLIS:
        newer = "; for a newer 0.x release run fleet update --to TAG" if old and (0, 74, 1) <= old < (1, 0, 0) else ""
        raise Refusal(f"desk {desk} runs on {cli}, and the move to 1.0 is not tested for {cli} desks yet; "
                      f"keep the installed version and run the update again after a later release{newer}")


class Ctx:
    """What a unit may know and use. mode is preview, apply or rollback."""

    def __init__(self, roots, install_root, mode, old=None, env=None):
        env = os.environ if env is None else env
        self.roots = roots
        self.mode = mode
        self.old = old  # (major, minor, patch), or None when a legacy updater did not say
        self.tree = MODULE.parent.parent  # the 1.0 tree: staged in a preview, installed otherwise
        self.new = version(self.tree)
        self.install_root = Path(install_root).resolve()
        self.socket = env.get("FLEET_TMUX_SOCKET") or None
        self.session = env.get("FLEET_TMUX_SESSION") or "fleet"
        # issue #680: lanes carry a decoy $TMUX on a fleet with its own socket; the real path is FLEET_TMUX_SOCKET_PATH
        server = os.path.basename(env.get("FLEET_TMUX_SOCKET_PATH") or (env.get("TMUX") or "").split(",")[0])
        same_server = server and (self.socket is None or self.socket == server)
        self.pane = env.get("TMUX_PANE") if same_server else None  # where the update was typed, if in this fleet
        self.env = {key: value for key, value in env.items() if key not in LANE_IDENTITY}
        self.env.update(FLEET_STATE=str(roots.state), FLEET_CONFIG_DIR=str(roots.config), PYTHONDONTWRITEBYTECODE="1",
                        FLEET_UPDATE_MIGRATION_HANDLED="1")  # an installer a unit runs must not start us again

    def private(self, unit):
        """A private directory for one unit's own before-images, kept with the backup."""
        if self.mode == "preview":
            raise RuntimeError("a migration preview must not write")
        path = self.roots.work / "units" / unit.key
        if path.resolve().parent != (self.roots.work / "units").resolve():
            raise RuntimeError(f"unit key {unit.key} is not a plain name")
        mkdir_durable(path)
        return path

    def roster(self):
        """The roster as it is now."""
        return read_object(self.roots.target("state", "roster.json"))[0]

    def roles(self):
        """The validated roles.toml settings ({} without a file), for fleet_roles.resolve(settings=...)."""
        settings, path, error = importlib.import_module("fleet_roles").load(warn=False)
        if error:
            raise Refusal(f"{path}: {error}; correct it (fleet roles check) and run the update again")
        return settings

    def run(self, argv, timeout, fds=()):
        """Run one command with its own process group. Returns (exit code, stdout, stderr). It inherits FDS: a lock among
        them stays held until the command ends, also when this process is killed."""
        # Files, not pipes: a service the command leaves running would hold a pipe open.
        with tempfile.TemporaryFile() as out, tempfile.TemporaryFile() as err:
            # A stop that comes while the command starts waits until it is ours to kill. The command itself gets
            # the signals again before it runs.
            signal.pthread_sigmask(signal.SIG_BLOCK, STOPS)
            try:
                child = subprocess.Popen(list(map(str, argv)), env=self.env, stdin=subprocess.DEVNULL, stdout=out,
                                         stderr=err, start_new_session=True, pass_fds=fds,
                                         preexec_fn=lambda: signal.pthread_sigmask(signal.SIG_UNBLOCK, STOPS))
            except BaseException:
                signal.pthread_sigmask(signal.SIG_UNBLOCK, STOPS)
                raise
            try:
                signal.pthread_sigmask(signal.SIG_UNBLOCK, STOPS)
                code = child.wait(timeout)
            except BaseException as exc:
                with suppress(ProcessLookupError, PermissionError):
                    os.killpg(child.pid, signal.SIGKILL)
                child.wait()
                if isinstance(exc, subprocess.TimeoutExpired):
                    raise Refusal(f"{Path(argv[0]).name} {argv[1]} did not finish in {timeout} seconds; "
                                  "run the update again") from exc
                raise
            texts = []
            for file in (out, err):
                file.seek(0)
                texts.append(file.read().decode("utf-8", "replace"))
            return (code, *texts)

    def fleet(self, *args, timeout=60, reads=False):
        """Run the 1.0 fleet command as the human's own shell would. Returns (exit code, stdout, stderr).

        A preview may only run commands that change nothing. The caller says so with reads=True.
        """
        if self.mode == "preview" and not reads:
            raise RuntimeError("a migration preview must not run a fleet command that changes something")
        root = self.tree if self.mode == "preview" else self.install_root
        return self.run([root / "bin/fleet", *args], timeout)

    def tmux(self, *args, timeout=10):
        """One tmux command. Returns its stdout, or None when the fleet has no tmux server.

        Ask for one field per call. Without UTF-8, tmux replaces a tab between two fields.
        """
        base = ["tmux", "-u"] + (["-L", self.socket] if self.socket else [])
        try:
            code, out, err = self.run([*base, *args], timeout)
        except FileNotFoundError:
            return None
        if code == 0:
            return out.rstrip("\n")
        if any(text in err for text in ("no server running", "No such file or directory")):
            return None
        raise Refusal(f"tmux {args[0]} failed: {err.strip()}")


class Unit:
    """One step of the migration. Nothing in it prints: core shows the label in a preview, and after a run that applied
    it the line from note(), when the unit has one.

    plan holds everything the unit decided while it was made, as plain JSON. Core saves it before the first change
    and, after a kill, makes the unit again from it with the same constructor. units(ctx) is not called again then,
    because the state it looked at has changed. A subclass therefore keeps this constructor's arguments.
    """

    def __init__(self, ctx, key, label, plan=None):
        self.ctx = ctx
        self.key = key
        self.label = label
        self.plan = {} if plan is None else plan
        self.record = {}  # facts learned while applying; change it only through remember()
        self.started = False  # True once core has recorded that apply() is about to run
        self.save = None

    def remember(self, **facts):
        """Save facts for a later retry or undo() (a session id, what was moved). Durable when this returns."""
        self.record = {**self.record, **facts}
        if self.save:
            self.save()

    def preflight(self):
        """Read only. Raise Refusal with the path and the next step if this unit can't be done safely.

        Core calls it for all units before the first change, from the staged tree while the old kit is still
        installed, within the updater's 20 second limit for the whole preview. Core calls it again on a retry for
        each unit that isn't finished, so it has to accept this unit's own half-done work (see started).
        """

    def apply(self):
        """Safe to run again after a kill at any point. Ends in the same state, with the effect only once."""

    def done(self):
        """Look at the real state. Core refuses to go on when this is False after apply()."""
        return True

    def unfinished(self):
        """Read only. True when this unit's work was lost after the migration had finished, so that an update has to apply
        it again. Core asks a finished migration's units in every update and `fleet ls`, so it has to be quick."""
        return False

    def preflight_undo(self):
        """Read only. Core calls it for all units before the first undo(). Refuse if undo() would lose newer work."""

    def undo(self):
        """The same rules as apply(). Core calls it only for units that started, last one first."""

    def undone(self):
        """Look at the real state after undo()."""
        return True


class FileUnit(Unit):
    """One file under the state or config root, with the images from before and after. Make it with change()."""

    @classmethod
    def change(cls, ctx, key, label, root, name, after, before=None):
        """after is an image from json_snapshot() or snapshot(), or None to remove the file.

        Pass the image that the decision was based on as before. It is read here when the caller has none.
        """
        if before is None:
            before = snapshot(ctx.roots.target(root, name))
        return cls(ctx, key, label, {"root": root, "name": name, "before": before, "after": after})

    def step(self):
        return Step(self.key, self.label, **self.plan)

    def check(self, *allowed):
        step = self.step()
        if step.changed():
            step.verify(self.ctx.roots, allowed)

    def holds(self, image):
        step = self.step()
        return not step.changed() or snapshot(self.ctx.roots.target(step.root, step.name)) == image

    def preflight(self):
        self.check(self.plan["before"], *([self.plan["after"]] if self.started else []))

    def apply(self):
        self.step().apply(self.ctx.roots)

    def done(self):
        return self.holds(self.plan["after"])

    def preflight_undo(self):
        self.check(self.plan["before"], self.plan["after"])

    def undo(self):
        self.step().apply(self.ctx.roots, rollback=True)

    def undone(self):
        return self.holds(self.plan["before"])


class NoOp(Unit):
    """The smallest unit."""


def unit_module(name):
    if name == "fleet_update_migration":
        return sys.modules[name]
    if name not in {entry.partition(":")[0] for entry in UNIT_MODULES}:
        raise Refusal(f"migration backup names an unknown unit module {name}")
    try:
        return importlib.import_module(name)
    except Interrupted:  # the caller's time limit, not a broken file
        raise
    except Exception as exc:
        raise Refusal(f"cannot load {MODULE.parent / (name + '.py')} ({type(exc).__name__}); "
                      "restore the released file and run the update again") from exc


def unit_call(unit, action):
    """Run one method of a unit. A fault in it refuses with the unit's name, never with a traceback."""
    try:
        return getattr(unit, action)()
    except (Refusal, Interrupted):
        raise
    except Exception as exc:
        raise Refusal(f"{unit.key}: {action} failed ({type(exc).__name__}); run the update again") from exc


def planned_units(ctx, entries=None):
    """All units of a fresh migration, in order, or those of some entries."""
    result = []
    for entry in UNIT_MODULES if entries is None else entries:
        name, _, function = entry.partition(":")
        try:
            result.extend(getattr(unit_module(name), function or "units")(ctx))
        except (Refusal, Interrupted):
            raise
        except Exception as exc:
            raise Refusal(f"cannot plan {entry} ({type(exc).__name__}); run the update again") from exc
    unique_keys([unit.key for unit in result])
    return result


def unique_keys(keys):
    if len(set(keys)) != len(keys):
        raise Refusal("two migration units have the same key")


def unit_row(unit):
    """What the backup keeps of a unit."""
    kind = type(unit)
    module = "fleet_update_migration" if kind.__module__ == "__main__" else kind.__module__
    return {"module": module, "kind": kind.__name__, "key": unit.key, "label": unit.label, "plan": unit.plan}


class Gone(Unit):
    """A finished unit that this release renamed, made differently or dropped. Its work is done; only the release that
    made it can undo it."""

    def apply(self):
        raise Refusal(f"{self.key}: this release no longer has this step; run the update with the release that made it")

    def done(self):
        return True

    def preflight_undo(self):
        raise Refusal(f"{self.key}: this release can't undo this step; roll back with the release that made it")


def unit_from_row(ctx, row, finished=False):
    """The unit a backup row names. A finished one this release no longer makes the same way comes back as Gone;
    a module that is still listed but can't be loaded refuses, because its file is broken."""
    args = (ctx, row["key"], row["label"], row["plan"])
    if finished and row["module"] != "fleet_update_migration" and \
            row["module"] not in {entry.partition(":")[0] for entry in UNIT_MODULES}:
        return Gone(*args)
    kind = getattr(unit_module(row["module"]), row["kind"], None)
    if not (isinstance(kind, type) and issubclass(kind, Unit)):
        if finished:
            return Gone(*args)
        raise Refusal(f"migration backup names an unknown unit {row['module']}.{row['kind']}")
    try:
        inspect.signature(kind).bind(*args)
    except TypeError:
        if finished:
            return Gone(*args)
        raise Refusal(f"this release makes {row['module']}.{row['kind']} differently from the one that planned it; "
                      "run the update with that release") from None
    except ValueError:  # no signature to read: let the constructor tell
        pass
    return kind(*args)


def preflight_all(units, action="preflight"):
    """Run every preflight and refuse with all the reasons at once."""
    reasons = []
    for unit in units:
        try:
            unit_call(unit, action)
        except Refusal as exc:
            if str(exc) not in reasons:
                reasons.append(str(exc))
    if reasons:
        raise Refusal("\n".join(reasons))


def watch_configs(roots):
    """Every feed settings file there is. WATCH reads the first one, LEARN reads sources.json when it exists."""
    found = []
    for name in ("watch.json", "sources.json"):
        path = roots.target("state", name)
        cfg, image = read_object(path, comments=True)
        if image is not None:
            sources = cfg.get("sources", [])
            if not isinstance(sources, list) or any(not isinstance(row, dict) for row in sources):
                raise Refusal(f"invalid sources list in {path}")
            found.append((path, cfg))
    return found


def command_sources(cfg):
    return [repr(row.get("name") or "(unnamed)") for row in cfg.get("sources", []) if row.get("kind") == "command"]


def require_layout_off():
    if os.environ.get("FLEET_DESK_LAYOUT") == "1":
        raise Refusal("adaptive desk layout is enabled; run fleet desks layout disable and unset FLEET_DESK_LAYOUT")
    socket = os.environ.get("FLEET_TMUX_SOCKET")
    base = ["tmux", "-L", socket] if socket else ["tmux"]
    session = os.environ.get("FLEET_TMUX_SESSION") or "fleet"

    def read(*args, absent=()):
        try:
            result = subprocess.run([*base, *args], capture_output=True, encoding="utf-8", errors="replace",
                                    timeout=4, check=False)
        except FileNotFoundError:
            return None
        except subprocess.TimeoutExpired as exc:
            raise Refusal("cannot verify the existing desk layout: tmux did not answer; run the update again") from exc
        if result.returncode == 0:
            return result.stdout.strip()
        if any(text in result.stderr for text in ("no server running", "No such file or directory", *absent)):
            return None
        raise Refusal("cannot verify the existing desk layout: " + (result.stderr.strip() or "tmux failed"))

    if read("has-session", "-t", f"={session}", absent=("can't find session",)) is None:
        return
    # One option per call. Without UTF-8, tmux prints _ for a tab between two values.
    for option in ("@fleet-desk-layout", "@fleet-desk-layout-saved-status"):
        if read("show-options", "-qv", "-t", f"={session}:", option) not in (None, "", "0"):
            raise Refusal(f"adaptive desk layout is active in {session}; run fleet desks layout disable before updating")


def started_path(roots):
    return roots.target("state", "started-on-1.json")


def started_on_1(roots):
    """Has this fleet's first lane been started by 1.x? record_start() wrote that down before the roster was there."""
    path, why = started_path(roots), ""
    try:
        record, image = read_object(path)
    except Refusal as exc:
        record, image, why = {}, {}, f" ({exc})"
    if image is not None and not re.fullmatch(r"[1-9]\d*\.\d+\.\d+", str(record.get("version"))):
        raise Refusal(f"cannot tell from {path} whether this fleet started on 1.x{why}; if it did, put "
                      '{"version": "1.0.0"} in it, and if it ran 0.x before, delete it')
    return image is not None


def old_desks_ran(roots):
    """Did the old desks leave PR work or messages here?"""
    path = roots.target("state", "pr-loops.json")
    registry, image = read_object(path)
    loops = registry.get("loops", {}) if image is None else registry.get("loops")
    if not isinstance(loops, dict):
        raise Refusal(f"invalid PR loop registry in {path}")
    return (any(isinstance(row, dict) and row.get("lane") == "WATCH" for row in loops.values())
            or roots.target("state", "watch/pr-sweep.json").exists()
            or any((roots.state / f"inbox/{desk}.jsonl").exists() for desk in RETIRED_DESKS))


def record_start(roots, root):
    """Called under the roster lock by the first roster write, and by a watch run before it, since that leaves PR work
    too. Without a record a roster is from 0.x, so a record that can't be written stops that write. Settings don't count
    here: they may be older than the first lane on 1.x too."""
    if (version(root)[0] < 1 or os.path.lexists(roots.target("state", "roster.json")) or started_on_1(roots)
            or Journal(roots).phase is not None or old_desks_ran(roots)
            or any(roots.state.glob("archive/roster-*.json"))):
        return
    atomic_file(started_path(roots), json_bytes({"version": ".".join(map(str, version(root)))}), 0o600)


def migration_needed(roots):
    """For a fleet with no journal. A finished migration is known from its journal. --from doesn't count: an old updater
    may have installed 1.x and not finished the migration, and a fleet updated by hand has none."""
    roster, image = read_object(roots.target("state", "roster.json"))
    if started_on_1(roots):
        return bool(RETIRED_DESKS.intersection(roster))  # it went back to 0.x and ran there; 1.x starts none of them
    configs = [cfg for _, cfg in watch_configs(roots)]
    settings = "prSweep" in (configs or [{}])[0] or any(map(command_sources, configs))
    return bool(roster or old_desks_ran(roots) or image is not None and settings)


def is_desk(name, row):
    """ROUTE and DECIDE may have another name, so the role counts too."""
    return name in DESKS or name in ("ORCHESTRATOR", "DECISIONS") or str(row.get("role") or "").upper() in DESKS


def check_live_desks(ctx):
    """A desk that is off or parked doesn't count. The desks module checks those it starts."""
    reasons = {}
    for name, row in ctx.roster().items():
        row = row if isinstance(row, dict) else {}
        if is_desk(name, row):
            try:
                if not row.get("cli"):  # every release writes it
                    raise Refusal(f"can't tell which CLI desk {name} runs on: its row in {ctx.roots.state / 'roster.json'} is "
                                  "damaged; correct its \"cli\", then run the update again")
                require_tested_cli(name, row["cli"], ctx.old)
            except Refusal as exc:
                reasons[name] = str(exc)
    if not reasons:
        return  # desk_states can take seconds, and a preview has 20
    panes = importlib.import_module("fleet_migration_panes")
    states = panes.desk_states(ctx, list(reasons))
    unclear = [name for name in reasons if states[name] == panes.CANT_TELL]
    lines = [f"{', '.join(unclear)} may be running ({panes.UNCLEAR})"] if unclear else []
    lines += [reason for name, reason in reasons.items() if states[name] != panes.STOPPED]
    if lines:
        raise Refusal("\n".join(lines))


def is_first_move(journal):
    """Is this run the 1.0 move: a first plan, its retry, or a plan again after a rollback (roll_back keeps `settled`)?
    A later release's units are added to a plan that already finished, so `settled` is above 0 then (#446)."""
    return journal.phase == "rolled-back" or (journal.settled == 0 and journal.phase != "complete")


LAYOUT_SAFE = {"RestartLast"}  # a desk restart again: `fleet desks restart` keeps the adaptive layout (#446)


def first_move(journal, units=()):
    """Does this run need the adaptive layout off: the 1.0 move, or a run with desk steps that close, park and start desks
    (tested with the layout off only)? A queued restart done again, and a later release's other units, don't (#446)."""
    return is_first_move(journal) or any(unit_row(unit)["module"] == "fleet_migration_desks" and
                                         unit_row(unit)["kind"] not in LAYOUT_SAFE for unit in units)


def validate_environment(ctx, moved):
    check_live_desks(ctx)
    if moved:
        require_layout_off()


# Issue #446: every applied update ends with the adaptive desk layout on. It moves live desk panes only (break-pane,
# join-pane) and starts or stops no desk. It runs after the migration has finished, so it can only warn.
LAYOUT_WAIT = 60  # seconds for the desks layout lock; the command itself gets 30 more
# A later update leaves a layout the human turned off (`fleet desks layout disable`: option 0, or "disabling" when it
# was cut off) off. The 1.0 move turns it on in any case: it refuses unless the layout is off first, so its 0 is the
# update's, not the human's. Until the 1.0 move's layout step has worked, LAYOUT_PENDING in the backup directory keeps
# that so for the next update, which tries again (a later run with desk steps does not count, Q788).
LAYOUT_PENDING = "layout-pending"  # fleet_desk_layout.install() removes it too, whoever turns the layout on


def own_session(ctx):
    """The fleet's tmux session target when a ROUTE pane started from this state's launch script runs there; None with no
    such session, False when the session is someone else's (same name, another state). Reads tmux only."""
    session = f"={ctx.session}"
    try:
        if ctx.tmux("has-session", "-t", session) is None:
            return None  # no tmux server
    except Refusal as exc:
        if "can't find session" in str(exc):
            return None
        raise
    owner = importlib.import_module("fleet_pane_owner")
    snap = owner.parse(ctx.tmux("list-panes", "-s", "-t", session, "-F", owner.FORMAT))
    if any(owner.state("ROUTE", pane, snap, str(ctx.roots.state), no_dead=True) == owner.OWN for pane in snap):
        return session
    return False


def layout_off(ctx):
    """A rollback puts the layout back as it was before the move, which needed it off. Never raises."""
    with suppress(OSError):
        (ctx.roots.work / LAYOUT_PENDING).unlink()
    try:
        session = own_session(ctx)
        if not session or ctx.tmux("show-options", "-qv", "-t", session + ":", "@fleet-desk-layout") in ("", "0"):
            return
        ctx.env["FLEET_DESKS_LOCK_WAIT"] = str(LAYOUT_WAIT)
        code, out, err = ctx.fleet("desks", "layout", "disable", timeout=LAYOUT_WAIT + 30)
        if code == 0:
            say("migration: adaptive desk layout off again, as before the update")
            return
        why = (err.strip() or out.strip() or f"exit {code}").splitlines()[-1]
    except Interrupted as exc:
        why = f"stopped by signal {exc}"
    except Exception as exc:
        why = str(exc) or type(exc).__name__
    say(f"WARN migration: the adaptive desk layout is still on ({why}); the rollback is done. "
        "Run fleet desks layout disable before you update again", sys.stderr)


LAYOUT_ON_LINE = "migration: adaptive desk layout on (fleet desks layout disable turns it off)"


def layout_plan(ctx, first):
    """What layout_on() does with FIRST, read only (#626): (False, None) for nothing to say, (False, line) when it leaves
    the layout as it is, (True, line) when it turns it on. layout_on() acts on it and the dry run prints it."""
    first = first or (ctx.roots.work / LAYOUT_PENDING).exists()
    session = own_session(ctx)
    if session is None:
        return False, None
    if session is False:
        return False, ("migration: adaptive desk layout not turned on: no live ROUTE of this fleet in tmux session "
                       f"{ctx.session}; fleet desks layout enable turns it on")
    if not first and ctx.tmux("show-options", "-qv", "-t", session + ":", "@fleet-desk-layout") in ("0", "disabling"):
        return False, "migration: adaptive desk layout left off (it was turned off); fleet desks layout enable turns it on"
    return True, LAYOUT_ON_LINE


def preview_layout(ctx, first):
    """The dry run's line for the layout step at the end of the update. Never raises: the real update runs this preview
    first, and a layout it can't read only warns there too."""
    try:
        turn_on, line = layout_plan(ctx, first)
    except Interrupted:
        raise
    except Exception as exc:
        return f"migration: at the end: the adaptive desk layout step, which can't tell now what it will do " \
               f"({str(exc) or type(exc).__name__})"
    if turn_on:
        return "migration: at the end: turn on the adaptive desk layout (fleet desks layout disable turns it off)"
    return line and "migration: at the end: " + line.removeprefix("migration: ")


# Issue #684: roles.toml tmux_prefix2 (lib/fleet_tmux_prefix2.py) on the live fleet tmux server again at the end of
# every applied update, from the installed tree, as fleet desks up does on every run. The once-per-fleet unit
# (fleet_migration_settings:prefix2_units) never runs again after its first update, so a fleet whose server was down
# then, or a prefix2 fix in a later release (grouped sessions, #684), would need a separate desks up. Never raises,
# never fails the update; no live server: no line.
def prefix2_server(ctx):
    p2 = importlib.import_module("fleet_tmux_prefix2")

    def run(argv):
        try:
            return ctx.run(argv, 10)
        except FileNotFoundError as exc:
            return 127, "", str(exc)
    return p2, p2.Server(ctx.socket, ctx.session, run=run)


def preview_prefix2(ctx):
    """The dry run's line for the prefix2 step at the end, when a fleet tmux server is live. Reads only."""
    try:
        p2, server = prefix2_server(ctx)
        if not server.live():
            return None
        want = importlib.import_module("fleet_roles").resolve("tmux_prefix2", settings=ctx.roles())[0] or p2.KEY
        return "migration: at the end: " + p2.apply(server, want, dry=True)[1]
    except Interrupted:
        raise
    except Exception as exc:
        return f"migration: at the end: the tmux prefix2 step, which can't tell now what it will do " \
               f"({str(exc) or type(exc).__name__})"


def prefix2_on(ctx):
    """Apply roles.toml tmux_prefix2 to the live fleet tmux server. Says one line, or nothing without a server."""
    try:
        p2, server = prefix2_server(ctx)
        want = importlib.import_module("fleet_roles").resolve("tmux_prefix2", settings=ctx.roles())[0] or p2.KEY
        status, line = p2.apply(server, want)
        if status != "nolive":
            say("migration: " + line)
    except Interrupted as exc:
        say(f"migration: WARN tmux prefix2 not applied (stopped by signal {exc}); fleet desks up sets it again")
    except Exception as exc:  # a convenience key never stops an update
        say(f"migration: WARN tmux prefix2 not applied ({str(exc) or type(exc).__name__}); fleet desks up sets it "
            "again")


# Issue #796: roles.toml tmux_ctrl_z (lib/fleet_tmux_ctrl_z.py) on the live fleet tmux server at the end of every
# applied update, as fleet desks up does on every run: Ctrl+Z off in fleet panes, prefix + Ctrl+Z sends it. Never
# raises, never fails the update; no live server: no line.
def ctrl_z_server(ctx):
    cz = importlib.import_module("fleet_tmux_ctrl_z")

    def run(argv):
        try:
            return ctx.run(argv, 10)
        except FileNotFoundError as exc:
            return 127, "", str(exc)
    return cz, cz.Server(ctx.socket, ctx.session, run=run)


def preview_ctrl_z(ctx):
    """The dry run's line for the Ctrl+Z step at the end, when a fleet tmux server is live. Reads only."""
    try:
        cz, server = ctrl_z_server(ctx)
        if not server.live():
            return None
        want = importlib.import_module("fleet_roles").resolve("tmux_ctrl_z", settings=ctx.roles())[0] or cz.BLOCK
        return "migration: at the end: " + cz.apply(server, want, dry=True)[1]
    except Interrupted:
        raise
    except Exception as exc:
        return f"migration: at the end: the tmux Ctrl+Z step, which can't tell now what it will do " \
               f"({str(exc) or type(exc).__name__})"


def ctrl_z_on(ctx):
    """Apply roles.toml tmux_ctrl_z to the live fleet tmux server. Says one line, or nothing without a server."""
    try:
        cz, server = ctrl_z_server(ctx)
        want = importlib.import_module("fleet_roles").resolve("tmux_ctrl_z", settings=ctx.roles())[0] or cz.BLOCK
        status, line = cz.apply(server, want)
        if status != "nolive":
            say("migration: " + line)
    except Interrupted as exc:
        say(f"migration: WARN tmux Ctrl+Z block not applied (stopped by signal {exc}); fleet desks up sets it again")
    except Exception as exc:  # a convenience key never stops an update
        say(f"migration: WARN tmux Ctrl+Z block not applied ({str(exc) or type(exc).__name__}); fleet desks up sets "
            "it again")


def keep_divider(ctx):
    """With the adaptive layout off a watcher of its own keeps the desks' divider over a resize (#1233); this starts it, or
    the new code of it. The turned-on layout does that itself. Only warns."""
    if not own_session(ctx):
        return
    code, out, err = ctx.fleet("desks", "layout", "divider", "ensure", timeout=60)
    if code:
        why = (err.strip() or out.strip() or f"exit {code}").splitlines()[-1]
        say(f"WARN migration: the divider between desks is not kept over a resize ({why}); the update is done. "
            "Run fleet desks up to try again", sys.stderr)


def layout_on(ctx, first):
    """Turn the adaptive desk layout on at the end of an applied update; FIRST says this run was the 1.0 move.
    Never raises, never fails the update."""
    pending = ctx.roots.work / LAYOUT_PENDING
    why = None
    try:
        if first:
            with suppress(OSError):
                pending.touch()
        turn_on, line = layout_plan(ctx, first)
        if not turn_on:
            if line:
                say(line)
                keep_divider(ctx)
            return
        ctx.env["FLEET_DESKS_LOCK_WAIT"] = str(LAYOUT_WAIT)
        code, out, err = ctx.fleet("desks", "layout", "enable", timeout=LAYOUT_WAIT + 30)
        if code == 0:
            with suppress(OSError):
                pending.unlink()
            say(LAYOUT_ON_LINE)
            return
        why = (err.strip() or out.strip() or f"exit {code}").splitlines()[-1]
    except Interrupted as exc:
        why = f"stopped by signal {exc}"
    except Refusal as exc:
        why = "fleet desks layout enable did not finish in time" if "did not finish in" in str(exc) else str(exc)
    except Exception as exc:  # a tmux that can't be asked, anything else: all only warn
        why = str(exc) or type(exc).__name__
    say(f"WARN migration: the adaptive desk layout is not on ({why}); the update is done. "
        "Run fleet desks layout enable to try again", sys.stderr)


def require_space(roots, size):
    place = roots.state
    while not place.exists():
        place = place.parent
    needed, free = 3 * size + SPARE, shutil.disk_usage(place).free
    if free < needed:
        raise Refusal(f"the migration backup needs {needed // 2**20 + 1} MB free in {place}, and there are "
                      f"{free // 2**20} MB; free some space and run the update again")


class Journal:
    """What was planned (backup.json, written once per plan) and how far it got (journal.json).

    A unit's state is absent, started, finished or undone. Units before `settled` belong to a plan that was already
    complete when a later release added more, so the last check leaves them alone.
    """

    def __init__(self, roots):
        self.roots = roots
        self.backup_path = roots.work / "backup.json"
        self.path = roots.work / "journal.json"
        self.entries, self.rows, self.units = [], [], {}
        self.applied = []  # the units this run applied, for their notes
        self.phase = self.digest = None
        self.settled = 0
        check_workspace(roots)
        backup, image = read_object(self.backup_path)
        progress, progress_image = read_object(self.path)
        if image is None:
            if progress_image is not None:
                raise Refusal(f"{self.path} has no backup next to it; restore {self.backup_path}")
            return
        self.known_schema(self.backup_path, backup)
        if backup.get("roots") != roots.binding():
            raise Refusal(f"{self.backup_path} belongs to another state or config directory; "
                          "run the update again with the FLEET_STATE and FLEET_CONFIG_DIR it names")
        self.entries, self.rows = self.part(self.backup_path, backup, "entries", list), \
            self.part(self.backup_path, backup, "units", list)
        self.digest = hashlib.sha256(base64.b64decode(image["data"], validate=True)).hexdigest()
        self.phase = "applying"
        if progress_image is None:
            return
        self.known_schema(self.path, progress)
        phase, digest = progress.get("phase"), progress.get("backupSha256")
        if phase not in ("applying", "complete", "rolling-back", "rolled-back"):
            raise Refusal(f"unknown phase in {self.path}; restore it")
        if digest == self.digest:
            self.phase = phase
        elif digest != backup.get("previous") or phase not in ("complete", "rolled-back"):
            raise Refusal(f"{self.path} does not match {self.backup_path}; restore the two files together")
        elif phase == "rolled-back":
            return  # killed after the new backup was written: nothing of the new plan has started
        self.units, self.settled = self.part(self.path, progress, "units", dict), self.part(self.path, progress, "settled", int)

    @staticmethod
    def part(path, doc, key, kind):
        if not isinstance(doc.get(key), kind):
            raise Refusal(f"{path} is damaged (no {key}); restore it")
        return doc[key]

    @staticmethod
    def known_schema(path, doc):
        if doc.get("schema") != SCHEMA:
            raise Refusal(f"{path} has schema {doc.get('schema')}, and this release reads only {SCHEMA}; "
                          "use the release that wrote it")

    def missing(self):
        """Entries of this release that the finished plan didn't have."""
        return [entry for entry in UNIT_MODULES if entry not in self.entries]

    def state(self, key):
        return self.units.get(key, {}).get("state")

    def begin(self, units, entries):
        """Save a new plan. After a finished one the new units are added to it, otherwise it replaces the old plan."""
        more = self.phase == "complete"
        rows = [unit_row(unit) for unit in units]
        try:
            doc = {"schema": SCHEMA, "roots": self.roots.binding(), "previous": self.digest,
                   "entries": self.entries + entries if more else entries, "units": self.rows + rows if more else rows}
            data = json_bytes(doc)
        except TypeError as exc:
            raise Refusal("a migration unit has a plan that is not plain JSON") from exc
        unique_keys([row["key"] for row in doc["units"]])
        require_space(self.roots, len(data))
        if self.phase == "rolled-back":
            self.set_aside()
        if not more:
            self.units, self.settled = {}, 0
        atomic_file(self.backup_path, data, 0o600)
        self.entries, self.rows = doc["entries"], json.loads(data)["units"]
        self.digest = hashlib.sha256(data).hexdigest()
        self.phase = "applying"
        self.write()

    def set_aside(self):
        """Keep the files of a rolled-back plan."""
        number = 1
        while (self.roots.work / f"earlier-{number}").exists():
            number += 1
        place = self.roots.work / f"earlier-{number}"
        mkdir_durable(place)
        for path in (self.backup_path, self.path):
            atomic_file(place / path.name, path.read_bytes(), 0o600)
        with suppress(FileNotFoundError):
            os.rename(self.roots.work / "units", place / "units")
            fsync_dir(self.roots.work)

    def write(self):
        atomic_file(self.path, json_bytes({"schema": SCHEMA, "backupSha256": self.digest, "phase": self.phase,
                                           "settled": self.settled, "units": self.units}), 0o600)

    def mark(self, unit, state):
        self.units[unit.key] = {"state": state, "record": unit.record}
        self.write()

    def load_units(self, ctx, rows=None):
        """The planned units, made from their rows, also in the run that planned them."""
        result = []
        for row in self.rows if rows is None else rows:
            unit = unit_from_row(ctx, row, self.state(row["key"]) == "finished")
            unit.record = self.units.get(unit.key, {}).get("record", {})
            unit.started = self.state(unit.key) is not None
            unit.save = lambda unit=unit: self.mark(unit, self.state(unit.key))
            result.append(unit)
        return result

    def unfinished(self, ctx):
        """The units of a finished migration that have to be applied again. A module this release no longer has isn't asked."""
        units = self.load_units(ctx) if self.phase == "complete" else []  # one this release no longer has is Gone
        return [unit for unit in units if unit_call(unit, "unfinished")]

    def reopen(self, units):
        """Go back to applying for these units, in one write. The others stay finished."""
        for unit in units:
            self.units[unit.key] = {"state": "started", "record": unit.record}
        self.phase = "applying"
        self.write()

    def left(self, units):
        return [unit for unit in units if self.state(unit.key) != "finished"]

    def apply(self, ctx):
        """Apply the units not finished yet. Returns how many it applied."""
        units, ran = self.load_units(ctx), 0
        preflight_all(self.left(units))
        for unit in self.left(units):
            unit.started = True
            self.mark(unit, "started")
            unit_call(unit, "apply")
            if not unit_call(unit, "done"):
                raise Refusal(f"{unit.key}: the result is not there after this step; run the update again")
            self.mark(unit, "finished")
            ran += 1
            self.applied.append(unit)
        lost = [unit for unit in units[self.settled:] if not unit_call(unit, "done")]
        for unit in lost:
            self.mark(unit, "started")
        if lost:
            raise Refusal(f"{', '.join(unit.key for unit in lost)}: changed during the migration; run the update again")
        self.phase, self.settled = "complete", len(units)
        self.write()
        return ran

    def roll_back(self, ctx):
        units = [unit for unit in reversed(self.load_units(ctx)) if self.state(unit.key) in ("started", "finished")]
        preflight_all(units, "preflight_undo")
        self.phase = "rolling-back"
        self.write()
        for unit in units:
            unit_call(unit, "undo")
            if not unit_call(unit, "undone"):
                raise Refusal(f"{unit.key}: the earlier state is not back after this step; run the rollback again")
            self.mark(unit, "undone")
        self.phase = "rolled-back"
        self.write()


def say(text, stream=None):
    """Print, and go on when nobody can read it: a detached writer outlives its terminal."""
    stream = sys.stdout if stream is None else stream
    try:
        print(text, file=stream, flush=True)
    except (OSError, ValueError):
        with suppress(OSError, ValueError):  # or Python fails again in its own last flush
            os.dup2(os.open(os.devnull, os.O_WRONLY), stream.fileno())


def rollback_command(args):
    return shlex.join(["python3", "-B", str(args.install_root.resolve() / "lib" / MODULE.name), "--from", args.source,
                       "--to", args.to, "--install-root", str(args.install_root.resolve()), "--rollback"])


def refuse_half_rollback(journal, args):
    if journal.phase == "rolling-back":
        raise Refusal(f"the rollback is not finished; run it again first: {rollback_command(args)}")


def release_number(text):
    match = re.fullmatch(r"v?(\d+)\.(\d+)\.(\d+)", text or "")
    return tuple(map(int, match.groups())) if match else None


def cannot_move(roots, journal):
    """Is this the move from 0.x, which this release no longer makes (#645)? From the state, never from --from: a fleet
    with no journal that needs it, or a journal of the move that is not finished (half applied, rolling back or rolled
    back). A finished move, and a later release's units added to it, go on."""
    if FIRST_MOVE:
        return False
    return migration_needed(roots) if journal.phase is None else is_first_move(journal)


def operate(roots, args):
    old = release_number(args.source)
    journal = Journal(roots)
    # Before any write and before the lock. A rollback of an unfinished move needs that move's units too; with no backup,
    # or after a finished rollback, it says what it always said.
    if (not args.rollback or journal.phase in ("applying", "rolling-back")) and cannot_move(roots, journal):
        if args.check:
            say(MOVE_GONE)
            return
        raise Refusal(MOVE_GONE)
    if journal.phase is None:
        pending = migration_needed(roots)
    else:
        pending = journal.phase != "complete" or bool(journal.missing())
        if not (pending or args.rollback):  # a unit that can't tell must not stop a rollback
            pending = bool(journal.unfinished(Ctx(roots, args.install_root, "preview", old)))
    if args.check:
        if pending:
            say(pending_line(args.install_root))
        return
    if args.rollback:
        if journal.phase is None:
            raise Refusal(f"no migration backup to roll back in {roots.work}")
        if journal.phase != "rolled-back":
            with migration_lock(roots):
                Journal(roots).roll_back(Ctx(roots, args.install_root, "rollback", old))
            say("migration: rolled back")
        layout_off(Ctx(roots, args.install_root, "apply", old))  # again too: a stop can come before it
        for line in way_back(roots, args.install_root.resolve(), True, restarted_desks(roots, args, old)):
            say(line)
        return
    refuse_half_rollback(journal, args)
    if args.dry_run:  # the real update installs this tree before its run, so the version check below holds there
        preview(journal, Ctx(roots, args.install_root, "preview", old), pending)
        return
    if not pending:
        if version(args.install_root)[0] >= 1:
            prefix2_on(Ctx(roots, args.install_root, "apply", old))
            ctrl_z_on(Ctx(roots, args.install_root, "apply", old))
            layout_on(Ctx(roots, args.install_root, "apply", old), False)
        return
    with migration_lock(roots):
        journal = Journal(roots)
        refuse_half_rollback(journal, args)
        ctx = Ctx(roots, args.install_root, "apply", old)
        again = journal.unfinished(ctx)
        first = is_first_move(journal)  # before apply() changes the journal
        moved = first_move(journal, again)
        ran = 0
        if again:
            validate_environment(ctx, moved)
            preflight_all(again)
            journal.reopen(again)
        if journal.phase == "applying":
            moved |= first_move(journal, journal.left(journal.load_units(ctx)))
            validate_environment(ctx, moved)
            ran += journal.apply(ctx)
        entries = new_entries(journal)
        if entries:
            units = planned_units(ctx, entries)
            moved |= first_move(journal, units)
            validate_environment(ctx, moved)
            preflight_all(units)
            journal.begin(units, entries)
            ran += journal.apply(ctx)
    # #626: the steps this run applied, the count of the lines the dry run lists; the backup also keeps earlier ones
    earlier = f", {len(journal.rows) - ran} earlier ones in the backup" if len(journal.rows) > ran else ""
    say(f"migration: finished, {ran} {'step' if ran == 1 else 'steps'}{earlier}; the backup is in {roots.work}")
    for unit in journal.applied:
        if callable(getattr(unit, "note", None)):
            say(f"migration: {unit.note()}")
    prefix2_on(ctx)
    ctrl_z_on(ctx)
    layout_on(ctx, first)


def new_entries(journal):
    """The entries a run plans after the saved plan's own units are done: all of them for a first plan or one after a
    rollback, else those this release added. Apply asks once its journal is complete again; the dry run asks first."""
    return list(UNIT_MODULES) if journal.phase in (None, "rolled-back") else journal.missing()


def saved_units(journal, ctx):
    """The units of the saved plan that a run applies (again): those not finished yet, or those whose work was lost."""
    units = journal.left(journal.load_units(ctx)) if journal.phase == "applying" else []
    return units + journal.unfinished(ctx)


def preview(journal, ctx, pending):
    """Print what operate() would do, from the same choices (#626): every unit it applies, then the layout step.
    A real update runs this first, so it refuses where apply would."""
    first = False
    if pending:
        units, fresh = saved_units(journal, ctx), planned_units(ctx, new_entries(journal))
        validate_environment(ctx, first_move(journal, [*units, *fresh]))
        preflight_all([*units, *fresh])
        require_space(ctx.roots, len(json_bytes([unit_row(unit) for unit in fresh])))
        say("migration: save a private backup before changing fleet settings or state")
        for unit in [*units, *fresh]:
            say(f"migration: {unit.label}")
        first = is_first_move(journal)
    for line in (preview_prefix2(ctx), preview_ctrl_z(ctx), preview_layout(ctx, first)):
        if line:
            say(line)


class Expired(BaseException):
    """Not an Exception: code that expects a failure must not take it for one and go on."""


def within(seconds, work):
    """Run WORK in the main thread and stop it after SECONDS. Raises Expired then."""
    def expired(_number, _frame):
        raise Expired
    previous = signal.signal(signal.SIGALRM, expired)
    try:
        signal.setitimer(signal.ITIMER_REAL, max(seconds, 0.01), 1)  # again each second, in case something caught the first
        work()
    finally:
        signal.signal(signal.SIGALRM, signal.SIG_IGN)
        signal.setitimer(signal.ITIMER_REAL, 0)
        signal.signal(signal.SIGALRM, previous)


LOOK = "look at the browser tabs it opened first, because the restart can close them"
DESK_CHECK = 20  # seconds, for all desks together


def restarted_desks(roots, args, old):
    """The desks that were started with the 1.0 role texts, each with what to know before its restart, if anything.

    The rollback is finished by now, so nothing here may fail or hang. A desk is left out only when it is known to be
    stopped. DESK stands for all of them when the roster can't be read.
    """
    try:
        if not any(entry.startswith("fleet_migration_desks") for entry in Journal(roots).entries):
            return {}
        panes, tabs, owner = map(importlib.import_module, ("fleet_migration_panes", "fleet_desk_tabs", "fleet_pane_owner"))
        ctx = Ctx(roots, args.install_root, "rollback", old)
        rows = [name for name in ctx.roster() if name in DESKS]
        names = rows + sorted(DESKS.difference(rows))  # a desk can run without its row
    except Interrupted:
        raise
    except Exception as exc:
        return {"DESK": f"the desks can't be read ({exc}). Solve that, then restart ROUTE, DECIDE and every other desk that runs, "
                        f"each with its own name instead of DESK. For each one, {LOOK}"}
    end = time.monotonic() + DESK_CHECK

    def leave_out_stopped():  # most desks without a row don't run: drop them first, so the others keep their time
        states = panes.desk_states(ctx, names[len(rows):])
        names[len(rows):] = [name for name in names[len(rows):] if states.get(name) != panes.STOPPED]
    try:
        within(DESK_CHECK / 5, leave_out_stopped)
    except Interrupted:
        raise
    except (Exception, Expired):
        pass
    found = dict.fromkeys(names, f"can't tell whether it runs. If it does, {LOOK}; if not, leave its restart out")

    def check(name):
        state = panes.desk_states(ctx, [name])[name]
        if state == panes.STOPPED:
            del found[name]
        elif state == panes.CANT_TELL:
            found[name] = f"it may be running ({panes.UNCLEAR}); {LOOK}"
        else:
            found[name] = f"can't tell whether it has open browser tabs; {LOOK}"
            snap = owner.parse(ctx.tmux("list-panes", "-a", "-F", owner.FORMAT))  # the row can name a wrong pane
            pids = [pane.pid for key, pane in snap.items()
                    if owner.state(name, key, snap, str(roots.state), no_dead=True) == owner.OWN]
            reasons = [tabs.refusal(name, pid) for pid in pids or [None]]
            found[name] = "; ".join(filter(None, reasons)) or None

    for number, name in enumerate(names):
        try:  # what one desk doesn't use of its share is there for the next ones
            within((end - time.monotonic()) / (len(names) - number), lambda: check(name))
        except Interrupted:
            raise
        except (Exception, Expired):
            pass  # found has the text for a desk that can't be checked
    return found


def way_back(roots, root, rolled_back=False, desks={}):
    """How to go back to the earlier files. After a refusal only when the new ones are already installed, as updaters
    before 0.74.0 do it, and nothing has been migrated."""
    if not rolled_back and (version(root)[0] < 1 or (roots.work / "backup.json").exists()):
        return []

    def git(*argv):
        try:
            result = subprocess.run(["git", "-C", str(root), *argv], capture_output=True, text=True, timeout=10, check=False,
                                    stdin=subprocess.DEVNULL, env={**os.environ, "GIT_TERMINAL_PROMPT": "0"})
        except (OSError, subprocess.SubprocessError):  # for example an origin that doesn't answer
            return ""
        return result.stdout.strip() if result.returncode == 0 else ""

    commands = []
    here = shlex.quote(str(root))
    if (root / ".git").exists():
        for number in range(1, 20):
            commit = git("rev-parse", "--verify", "-q", f"HEAD@{{{number}}}")
            if not commit:
                break
            if (release_number(git("show", f"{commit}:VERSION")) or (1,))[0] == 0:
                # A commit of the user's own after the tag is kept: go back to exactly that one.
                released = git("describe", "--tags", "--exact-match", "--match", "v0.*", commit)
                if released and git("ls-remote", "--tags", "origin", f"refs/tags/{LAST_0X}"):
                    commands.append(f"git -C {here} fetch --no-tags origin refs/tags/{LAST_0X}:refs/tags/{LAST_0X}")
                    commit = LAST_0X
                move = "reset --keep" if git("symbolic-ref", "-q", "HEAD") else "checkout --detach"
                commands.append(f"git -C {here} {move} {commit}")
                break
    else:
        old = [path for path in root.parent.glob(glob.escape(root.name) + ".prev-v0.*") if (path / "VERSION").is_file()]
        if old:
            last = max(old, key=lambda path: path.stat().st_ctime)
            aside = shlex.quote(f"{root}.unused-{os.getpid()}")
            commands = [f"mv {here} {aside} && mv {shlex.quote(str(last))} {here}"]
    start = f"The {'.'.join(map(str, version(root)))} files are installed in {root}, but the fleet's state is " \
            f"{'the earlier one again' if rolled_back else 'unchanged'}."
    fleet = shlex.quote(str(root / "bin/fleet"))
    after = [f"  {fleet} rules refresh", *(f"  {fleet} desks restart {name}" for name in desks)]
    before = [f"Before you restart {name}: {why}" for name, why in desks.items() if why]  # 0.x restarts it without asking
    if not commands:
        missing = f"{start} The earlier version was not found there; install it again to go back."
        return [*before, missing, "After that, run:", *after] if rolled_back else [missing]
    return [*before, f"{start} To go back to the earlier version, run:", *(f"  {line}" for line in commands), *after,
            *([] if rolled_back else ["Run the update again only after solving the reason above."])]


SOCKET_NOTE = ("note: this fleet still runs on tmux's default socket. Move it to its own (tmux -L {own}) with one "
               "command, from a terminal outside tmux: fleet tmux-socket move --apply   (the steps first: fleet "
               "tmux-socket move --dry-run)")


def socket_note(install_root):
    """Issue #697: after an update, a fleet still on tmux's default socket hears the one command that moves it.

    Printed here, not by bin/fleet-update: the updater that runs is the old tree's, and this hook is the only code of
    the new tree it runs. Read-only (the new tree's `fleet tmux-socket`, a fresh pick: an inherited empty or legacy
    pick from an older updater does not decide it), bounded, and quiet when it can't tell; it never fails the update.
    """
    env = {k: v for k, v in os.environ.items()
           if k not in ("FLEET_TMUX_SOCKET_LEGACY", "FLEET_TMUX_SOCKET_SPLIT")
           and not (k == "FLEET_TMUX_SOCKET" and not v)}
    try:
        out = subprocess.run([str(Path(install_root) / "bin" / "fleet"), "tmux-socket"], env=env,
                             stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                             text=True, timeout=15).stdout
    except (OSError, ValueError, subprocess.SubprocessError):
        return False
    if not out.startswith("tmux socket: the default socket"):
        return False
    say(SOCKET_NOTE.format(own=os.environ.get("FLEET_TMUX_SOCKET_NAME") or "fleet"))
    return True


def info_panes(install_root):
    """Issue #813: the info pane keeps drawing with the kit it started on. An updater that knows (bin/fleet-update from
    #813 on) runs `fleet info-pane --after-update` itself and says so with FLEET_UPDATE_PANES=1; an older one, which runs
    the update that ships #813, doesn't, so this hook of the new tree does. Bounded, and it never fails the update."""
    if os.environ.get("FLEET_UPDATE_PANES") == "1":
        return False
    try:
        p = subprocess.run([str(Path(install_root) / "bin" / "fleet"), "info-pane", "--after-update"],
                           stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
                           timeout=60)
    except (OSError, ValueError, subprocess.SubprocessError):
        return False
    for line in (p.stdout or "").splitlines():
        if line.strip():
            say(line)
    return True


def detached(argv):
    # The waiting front end relays TERM/INT, even though the writer has its own
    # session. A pane hangup, or a killed updater, leaves the writer and its
    # kernel lock alone.
    child = None
    requested = None

    def forward(number, _frame):
        nonlocal requested
        requested = number
        if child is not None:
            child.send_signal(number)

    previous = {sig: signal.signal(sig, forward) for sig in (signal.SIGTERM, signal.SIGINT)}
    previous[signal.SIGHUP] = signal.signal(signal.SIGHUP, signal.SIG_IGN)
    try:
        child = subprocess.Popen(
            [sys.executable, "-B", str(MODULE), *argv, "--worker"],
            stdin=subprocess.DEVNULL, start_new_session=True,
        )
        if requested is not None:
            child.send_signal(requested)
        status = child.wait()
        return 128 - status if status < 0 else status
    finally:
        for sig, handler in previous.items():
            signal.signal(sig, handler)


def main(argv=None):
    argv = sys.argv[1:] if argv is None else argv
    if argv == ["--record-start"]:  # lib/fleet_roster.sh
        try:
            record_start(Roots(), MODULE.parent.parent)
        except (Refusal, OSError, ValueError) as exc:
            say(f"fleet: cannot record that this fleet starts on 1.x: {exc}", sys.stderr)
            return 1
        return 0
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--from", dest="source", required=True)
    parser.add_argument("--to", required=True)
    parser.add_argument("--install-root", required=True, type=Path)
    parser.add_argument("--worker", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("--limit", type=float, default=0, help="stop after this many seconds (for --check)")
    modes = parser.add_mutually_exclusive_group()
    modes.add_argument("--dry-run", action="store_true")
    modes.add_argument("--check", action="store_true")
    modes.add_argument("--rollback", action="store_true")
    args = parser.parse_args(argv)
    if args.limit and not args.check:
        parser.error("--limit only goes with --check")

    def expired(number, _frame):
        raise Interrupted(number)
    try:
        if args.limit:
            signal.signal(signal.SIGALRM, expired)
            signal.setitimer(signal.ITIMER_REAL, args.limit, 1)  # again each second, in case something caught the first
        candidate = version(MODULE.parent.parent)
        if candidate[0] < 1:
            return 0
        installed = version(args.install_root)
        if not args.dry_run and installed != candidate:
            raise Refusal("migration module does not match the installed VERSION")
        if not args.check:  # a check only reads
            try:
                guard_inherited(args.dry_run)
            except Refusal as exc:
                say(f"fleet migration: {exc}", sys.stderr)
                return 1  # before any write, so there is no way back to print
        if args.dry_run or args.check or args.worker:
            # also a check or preview: the updater's limit stops it with TERM, a closed terminal with HUP
            stops = (signal.SIGTERM, signal.SIGINT) + (() if args.worker else (signal.SIGHUP,))

            def terminate(number, _frame):
                for sig in stops:  # Ctrl-C arrives twice, from the terminal and the updater
                    signal.signal(sig, signal.SIG_IGN)
                raise Interrupted(number)
            for sig in stops:
                signal.signal(sig, terminate)
            operate(Roots(), args)
            return 0
        status = detached(argv)
        if status == 0 and not args.rollback:  # a rollback leaves this release; its command is not there to run
            socket_note(args.install_root)
            info_panes(args.install_root)
        return status
    except Interrupted as exc:
        return 128 + exc.args[0]
    except (Refusal, OSError, ValueError, TypeError, LookupError, AttributeError, RecursionError, subprocess.SubprocessError) as exc:
        say(f"fleet migration: {exc}", sys.stderr)
        if args.check:  # a check reports, it doesn't refuse
            say(pending_line(args.install_root))
            return 0
        if not args.rollback and not isinstance(exc, Busy):
            with suppress(Refusal, OSError, subprocess.SubprocessError):
                for line in way_back(Roots(), args.install_root.resolve()):
                    say(line, sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())

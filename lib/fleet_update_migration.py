"""Destination hook for the 0.x to 1.x migration. Python 3.9+."""

import argparse
import base64
from contextlib import contextmanager, suppress
from dataclasses import asdict, dataclass
import fcntl
import hashlib
import importlib
import json
import os
from pathlib import Path
import re
import signal
import stat
import subprocess
import sys
import tempfile


# The updater runs this file as a script. Unit modules import it by name and must get these same classes,
# or a Refusal they raise would not be the Refusal main() catches.
sys.modules.setdefault("fleet_update_migration", sys.modules[__name__])

MODULE = Path(__file__).resolve()
RETIRED_DESKS = {"WATCH", "LEARN", "LISTEN", "BROWSE"}
PENDING = "migration pending: run fleet update"
SCHEMA = 1


class Refusal(Exception):
    pass


class Interrupted(Exception):
    pass


def version(root):
    text = (root / "VERSION").read_text(encoding="utf-8").strip()
    match = re.fullmatch(r"v?(\d+)\.(\d+)\.(\d+)", text)
    if not match:
        raise Refusal(f"cannot read a release version from {root / 'VERSION'}")
    return tuple(map(int, match.groups()))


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
            raise Refusal(f"migration workspace must be a private directory: {roots.work}")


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
            raise Refusal("another migration is running; retry after it finishes") from exc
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


# The unit contract. Each module in UNIT_MODULES exports units(ctx) and returns its units in order. Core runs them
# in that order, and in reverse for a rollback. A module on the list that cannot be loaded refuses the migration.
# The order, each name added with its module: fleet_migration_settings, fleet_migration_install (names, links, rules
# and role texts), fleet_migration_feeds, fleet_migration_desks (carry work over, restart the kept desks, new services
# on, retire the old desks with the invoking pane last).
UNIT_MODULES = ()

# CLIs whose desks a passed migration rehearsal covers. Only such a rehearsal adds a name here.
TESTED_DESK_CLIS = ("claude",)

# Who typed the update must not decide what a fleet command started by the migration may do.
LANE_IDENTITY = ("FLEET_ROLE", "FLEET_NAME", "FLEET_DESK", "FLEET_GOAL_FILE", "FLEET_MESH", "TMUX_PANE")


def require_tested_cli(desk, cli):
    """For the preflight of every unit that restarts or retires a running desk."""
    if cli not in TESTED_DESK_CLIS:
        raise Refusal(f"desk {desk} runs on {cli}, and the move to 1.0 is not tested for {cli} desks yet; "
                      "keep the installed version and run fleet update again after a later release")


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
        server = os.path.basename((env.get("TMUX") or "").split(",")[0])
        same_server = server and (self.socket is None or self.socket == server)
        self.pane = env.get("TMUX_PANE") if same_server else None  # where the update was typed, if in this fleet
        self.env = {key: value for key, value in env.items() if key not in LANE_IDENTITY}
        self.env.update(FLEET_STATE=str(roots.state), FLEET_CONFIG_DIR=str(roots.config), PYTHONDONTWRITEBYTECODE="1")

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
            raise Refusal(f"{path}: {error}; correct it (fleet roles check) and run fleet update again")
        return settings

    def run(self, argv, timeout):
        """Run one command with its own process group. Returns (exit code, stdout, stderr)."""
        # Files, not pipes: a service the command leaves running would hold a pipe open.
        with tempfile.TemporaryFile() as out, tempfile.TemporaryFile() as err:
            child = subprocess.Popen(list(map(str, argv)), env=self.env, stdin=subprocess.DEVNULL,
                                     stdout=out, stderr=err, start_new_session=True)
            try:
                code = child.wait(timeout)
            except BaseException as exc:
                with suppress(ProcessLookupError, PermissionError):
                    os.killpg(child.pid, signal.SIGKILL)
                child.wait()
                if isinstance(exc, subprocess.TimeoutExpired):
                    raise Refusal(f"{Path(argv[0]).name} {argv[1]} did not finish in {timeout} seconds; "
                                  "run fleet update again") from exc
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
    """One step of the migration. Nothing in it prints: the label is the only text core shows.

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
    if name not in UNIT_MODULES:
        raise Refusal(f"migration backup names an unknown unit module {name}")
    try:
        return importlib.import_module(name)
    except Exception as exc:
        raise Refusal(f"cannot load {MODULE.parent / (name + '.py')} ({type(exc).__name__}); "
                      "restore the released file and run fleet update again") from exc


def unit_call(unit, action):
    """Run one method of a unit. A fault in it refuses with the unit's name, never with a traceback."""
    try:
        return getattr(unit, action)()
    except (Refusal, Interrupted):
        raise
    except Exception as exc:
        raise Refusal(f"{unit.key}: {action} failed ({type(exc).__name__}); run fleet update again") from exc


def planned_units(ctx):
    """All units of a fresh migration, in order."""
    result = []
    for name in UNIT_MODULES:
        try:
            result.extend(unit_module(name).units(ctx))
        except (Refusal, Interrupted):
            raise
        except Exception as exc:
            raise Refusal(f"cannot plan {name} ({type(exc).__name__}); run fleet update again") from exc
    keys = [unit.key for unit in result]
    if len(set(keys)) != len(keys):
        raise Refusal("two migration units have the same key")
    return result


def unit_row(unit):
    """What the backup keeps of a unit."""
    kind = type(unit)
    module = "fleet_update_migration" if kind.__module__ == "__main__" else kind.__module__
    return {"module": module, "kind": kind.__name__, "key": unit.key, "label": unit.label, "plan": unit.plan}


def unit_from_row(ctx, row):
    kind = getattr(unit_module(row["module"]), row["kind"], None)
    if not (isinstance(kind, type) and issubclass(kind, Unit)):
        raise Refusal(f"migration backup names an unknown unit {row['module']}.{row['kind']}")
    return kind(ctx, row["key"], row["label"], row["plan"])


def preflight_all(units, action="preflight"):
    """Run every preflight and refuse with all the reasons at once."""
    reasons = []
    for unit in units:
        try:
            unit_call(unit, action)
        except Refusal as exc:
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


def refuse_command_sources(roots):
    for path, cfg in watch_configs(roots):
        commands = command_sources(cfg)
        if commands:
            raise Refusal(f"WATCH command source {', '.join(commands)} in {path} needs a verified INBOX adapter; "
                          "leave the feed on WATCH and retry after arranging the handoff")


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
            raise Refusal("cannot verify the existing desk layout: tmux did not answer; run fleet update again") from exc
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


def browser_jobs(roots):
    name = "browser-jobs.json"
    cfg, before = read_object(roots.target("config", name))
    if before is not None and "enabled" in cfg and not isinstance(cfg["enabled"], bool):
        raise Refusal(f"invalid browser-jobs enabled value in {roots.config / name}")
    label = "prepare on-demand browser jobs" if before is None else "preserve browser jobs settings"
    return Step("browser-jobs", label, "config", name, before,
                json_snapshot({"enabled": True}) if before is None else before)


def pr_schedule(roots):
    name = "pr-poller/schedule.json"
    cfg, before = read_object(roots.target("state", name))
    if before is not None and (type(cfg.get("intervalSec")) is not int or cfg["intervalSec"] <= 0):
        raise Refusal(f"invalid PR poller interval in {roots.state / name}")
    return Step("pr-schedule", "prepare the registered-PR poller schedule without starting it",
                "state", name, before, json_snapshot({"intervalSec": 180}) if before is None else before)


def legacy_state(roots):
    roster, _ = read_object(roots.target("state", "roster.json"))
    configs = [cfg for _, cfg in watch_configs(roots)]
    loops_path = roots.target("state", "pr-loops.json")
    registry, image = read_object(loops_path)
    loops = registry.get("loops", {}) if image is None else registry.get("loops")
    if not isinstance(loops, dict):
        raise Refusal(f"invalid PR loop registry in {loops_path}")
    old_owners = any(isinstance(row, dict) and row.get("lane") == "WATCH" for row in loops.values())
    return bool(RETIRED_DESKS.intersection(roster) or "prSweep" in (configs or [{}])[0] or old_owners
                or roots.target("state", "watch/pr-sweep.json").exists()
                or any(map(command_sources, configs)))


def preserve_file(roots, key, label, name):
    path = roots.target("state", name)
    _, before = read_object(path)
    return Step(key, label, "state", name, before, preserve=True)


def validate_environment(roots):
    refuse_command_sources(roots)
    require_layout_off()


def fresh_plan(roots):
    if not legacy_state(roots):
        return []
    validate_environment(roots)
    return [
        Step("watch-command-source", "verify WATCH feeds can be carried forward without executing them"),
        browser_jobs(roots),
        pr_schedule(roots),
        preserve_file(roots, "old-sweep", "back up the old sweep checkpoint and leave it in place",
                      "watch/pr-sweep.json"),
        preserve_file(roots, "pr-loops", "back up existing PR loops and preserve their owners and pending work",
                      "pr-loops.json"),
        Step("desk-layout", "leave the adaptive desk layout off"),
    ]


class Journal:
    def __init__(self, roots):
        self.roots = roots
        self.backup_path = roots.work / "backup.json"
        self.path = roots.work / "journal.json"
        self.steps = []
        self.digest = None
        self.phase = "applying"
        self.done = []
        check_workspace(roots)
        backup, image = read_object(self.backup_path)
        progress, progress_image = read_object(self.path)
        if image is not None:
            self.load_backup(backup, image)
        if progress_image is not None:
            self.load_progress(progress)

    def load_backup(self, backup, image):
        if backup.get("schema") != SCHEMA or backup.get("roots") != self.roots.binding():
            raise Refusal("migration backup uses a different schema, state directory or config directory")
        rows = backup.get("steps")
        if not isinstance(rows, list) or not rows:
            raise Refusal("migration backup has no steps")
        self.steps = [Step(**row) for row in rows]
        keys = [step.key for step in self.steps]
        if len(set(keys)) != len(keys):
            raise Refusal("migration backup contains duplicate steps")
        for step in self.steps:
            if step.name:
                self.roots.target(step.root, step.name)
        self.digest = hashlib.sha256(base64.b64decode(image["data"], validate=True)).hexdigest()

    def load_progress(self, progress):
        if (not self.digest or progress.get("schema") != SCHEMA or
                progress.get("backupSha256") != self.digest):
            raise Refusal("migration journal does not match its backup")
        phase, done = progress.get("phase"), progress.get("done")
        if phase not in ("applying", "complete", "rolling-back", "rolled-back") or not isinstance(done, list):
            raise Refusal("invalid migration journal progress")
        ordered = [step.key for step in self.steps]
        if phase in ("rolling-back", "rolled-back"):
            ordered.reverse()
        if done != ordered[:len(done)] or (phase in ("complete", "rolled-back") and done != ordered):
            raise Refusal("invalid completed steps in migration journal")
        self.phase, self.done = phase, done

    def begin(self, steps):
        data = json_bytes({"schema": SCHEMA, "roots": self.roots.binding(),
                           "steps": [asdict(step) for step in steps]})
        atomic_file(self.backup_path, data, 0o600)
        self.digest = hashlib.sha256(data).hexdigest()
        self.steps = steps

    def record(self):
        atomic_file(self.path, json_bytes({"schema": SCHEMA, "backupSha256": self.digest,
                                           "phase": self.phase, "done": self.done}), 0o600)

    def validate_targets(self, rollback):
        for step in self.steps:
            if not step.changed():
                continue
            if rollback:
                if self.phase == "rolling-back" and step.key in self.done:
                    allowed = (step.before,)
                elif self.phase == "complete":
                    allowed = (step.after,)
                else:
                    allowed = (step.before, step.after)
            elif self.phase == "rolled-back":
                allowed = (step.before,)
            elif step.key in self.done:
                allowed = (step.after,)
            else:
                allowed = (step.before, step.after)
            step.verify(self.roots, allowed)

    def run(self, rollback):
        if rollback and self.phase == "rolled-back":
            return
        if not rollback and self.phase == "complete":
            return
        if not rollback and self.phase == "rolling-back":
            raise Refusal("rollback is incomplete; rerun the migration module with --rollback first")
        self.validate_targets(rollback)
        direction = "rolling-back" if rollback else "applying"
        if self.phase != direction:
            self.phase, self.done = direction, []
        self.record()
        for step in reversed(self.steps) if rollback else self.steps:
            if step.key not in self.done:
                step.apply(self.roots, rollback)
                self.done.append(step.key)
                self.record()
        self.phase = "rolled-back" if rollback else "complete"
        self.record()


def operate(roots, args):
    journal = Journal(roots)
    if args.check:
        if journal.phase != "complete" and (journal.steps or legacy_state(roots)):
            print(PENDING)
        return
    if args.dry_run:
        if journal.phase == "complete":
            return
        if journal.phase == "rolling-back":
            raise Refusal("rollback is incomplete; rerun the migration module with --rollback first")
        if journal.steps:
            validate_environment(roots)
            journal.validate_targets(False)
        steps = journal.steps or fresh_plan(roots)
        if steps:
            print("migration: save a private backup before changing fleet settings or state")
            for step in steps:
                if journal.phase == "rolled-back" or step.key not in journal.done:
                    print(f"migration: {step.label}")
        return
    if not args.rollback and journal.phase == "complete":
        return
    if args.rollback and not journal.steps:
        raise Refusal("no migration backup to roll back")
    if not args.rollback and not journal.steps and not legacy_state(roots):
        return
    with migration_lock(roots):
        journal = Journal(roots)
        if not journal.steps:
            steps = fresh_plan(roots)
            if not steps:
                return
            journal.begin(steps)
        elif not args.rollback and journal.phase != "complete":
            validate_environment(roots)
        journal.run(args.rollback)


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
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--from", dest="source", required=True)
    parser.add_argument("--to", required=True)
    parser.add_argument("--install-root", required=True, type=Path)
    parser.add_argument("--worker", action="store_true", help=argparse.SUPPRESS)
    modes = parser.add_mutually_exclusive_group()
    modes.add_argument("--dry-run", action="store_true")
    modes.add_argument("--check", action="store_true")
    modes.add_argument("--rollback", action="store_true")
    args = parser.parse_args(argv)
    try:
        candidate = version(MODULE.parent.parent)
        if candidate[0] != 1:
            return 0
        installed = version(args.install_root)
        if not args.dry_run and installed != candidate:
            raise Refusal("migration module does not match the installed VERSION")
        if args.dry_run or args.check or args.worker:
            if args.worker:
                def terminate(number, _frame):
                    raise Interrupted(number)
                signal.signal(signal.SIGTERM, terminate)
                signal.signal(signal.SIGINT, terminate)
            operate(Roots(), args)
            return 0
        return detached(argv)
    except Interrupted as exc:
        return 128 + exc.args[0]
    except (Refusal, OSError, ValueError, TypeError, subprocess.SubprocessError) as exc:
        # A detached writer can outlive the pane and its inherited descriptors.
        with suppress(OSError):
            print(f"fleet migration: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())

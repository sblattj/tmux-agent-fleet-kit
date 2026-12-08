"""Destination hook for the 0.x to 1.x migration. Python 3.9+."""

import argparse
import base64
from contextlib import contextmanager, suppress
from dataclasses import asdict, dataclass
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import signal
import stat
import subprocess
import sys
import tempfile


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


def watch_config(roots):
    for name in ("watch.json", "sources.json"):
        path = roots.target("state", name)
        cfg, image = read_object(path, comments=True)
        if image is not None:
            return cfg, path
    return {}, None


def watch_commands(cfg, path):
    sources = cfg.get("sources", [])
    if not isinstance(sources, list) or any(not isinstance(row, dict) for row in sources):
        raise Refusal(f"invalid sources list in {path}")
    commands = [repr(row.get("name") or "(unnamed)") for row in sources if row.get("kind") == "command"]
    if commands:
        raise Refusal(f"WATCH command source {', '.join(commands)} in {path} needs a verified INBOX adapter; "
                      "leave the feed on WATCH and retry after arranging the handoff")


def require_layout_off():
    if os.environ.get("FLEET_DESK_LAYOUT") == "1":
        raise Refusal("adaptive desk layout is enabled; run fleet desks layout disable and unset FLEET_DESK_LAYOUT")
    socket = os.environ.get("FLEET_TMUX_SOCKET")
    tmux = ["tmux", "-L", socket] if socket else ["tmux"]
    target = os.environ.get("FLEET_TMUX_SESSION") or "fleet"
    try:
        result = subprocess.run(
            [*tmux, "list-sessions", "-F",
             "#{session_name}\t#{@fleet-desk-layout}\t#{@fleet-desk-layout-saved-status}"],
            capture_output=True, text=True, timeout=4, check=False,
        )
    except FileNotFoundError:
        return
    if result.returncode != 0:
        if any(word in result.stderr for word in ("no server running", "No such file or directory")):
            return
        raise Refusal("cannot verify the existing desk layout: " + result.stderr.strip())
    for line in result.stdout.splitlines():
        name, _, options = line.partition("\t")
        if name == target and any(value and value != "0" for value in options.split("\t")):
            raise Refusal(f"adaptive desk layout is active in {target}; run fleet desks layout disable before updating")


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
    cfg, path = watch_config(roots)
    sources = cfg.get("sources", [])
    if not isinstance(sources, list) or any(not isinstance(row, dict) for row in sources):
        raise Refusal(f"invalid sources list in {path}")
    loops_path = roots.target("state", "pr-loops.json")
    registry, image = read_object(loops_path)
    loops = registry.get("loops", {}) if image is None else registry.get("loops")
    if not isinstance(loops, dict):
        raise Refusal(f"invalid PR loop registry in {loops_path}")
    old_owners = any(isinstance(row, dict) and row.get("lane") == "WATCH" for row in loops.values())
    return bool(RETIRED_DESKS.intersection(roster) or "prSweep" in cfg or old_owners
                or roots.target("state", "watch/pr-sweep.json").exists()
                or any(row.get("kind") == "command" for row in sources))


def preserve_file(roots, key, label, name):
    path = roots.target("state", name)
    _, before = read_object(path)
    return Step(key, label, "state", name, before, preserve=True)


def validate_environment(roots):
    cfg, path = watch_config(roots)
    watch_commands(cfg, path)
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

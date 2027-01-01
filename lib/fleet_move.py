"""Move a parked worker while its lane identity stays in the fleet's main roster."""

import argparse
import contextlib
import fcntl
import json
import os
from pathlib import Path
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import uuid

import fleet_pane_owner as panes
import fleet_roster as roster

BIN = Path(__file__).resolve().parents[1] / "bin"
CLIS = ("claude", "codex", "opencode", "kiro", "agy")


class Refused(RuntimeError):
    pass


def state():
    return Path(panes.state_dir())


def pending(name):
    return (state() / "moves" / name / "transaction.json").is_file()


def read(path, default=None):
    try:
        return json.loads(path.read_text())
    except FileNotFoundError:
        return default


@contextlib.contextmanager
def lane_lock(name):
    if not re.fullmatch(r"[A-Za-z0-9._-]+", name) or name in (".", ".."):
        raise Refused("invalid lane name")
    locks = state() / "move-locks"
    locks.mkdir(mode=0o700, parents=True, exist_ok=True)
    with (locks / (name + ".lock")).open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise Refused(f"{name} has a lifecycle command in progress; retry after it exits")
        yield lock.fileno()


def locked_env(name, fd):
    return dict(os.environ, FLEET_LIFECYCLE_LOCK=f"{name}:{fd}")


def guard(name, argv):
    with lane_lock(name) as fd:
        if pending(name):
            raise Refused(f"{name} has an unfinished CLI move; run fleet move {name} --recover")
        return subprocess.run(argv, env=locked_env(name, fd), pass_fds=(fd,)).returncode


def owned_panes(name, snap=None):
    snap = panes.snapshot() if snap is None else snap
    if snap is None:
        raise Refused("could not verify pane ownership on this fleet's tmux server")
    return [pane for pane in snap if panes.state(name, pane, snap, no_dead=True) == panes.OWN]


def launch_files(name):
    return [state() / "launch" / (name + suffix) for suffix in
            (".sh", ".txt", ".launch.json", ".agy-settings.json", ".mcp.json", ".compact.json",
             ".tools.md")] + [
                state() / "handoff" / (name + suffix) for suffix in (".md", ".goal.txt")
            ]


def recover(name, path, fd):
    meta = read(path / "transaction.json")
    if meta is None:
        # The transaction marker is written after the complete backup, before any live file can change.
        if path.exists():
            shutil.rmtree(path)
        return False
    current = read(state() / "roster.json", {}).get(name, {})
    committed = current.get("lastCliMove") == meta["id"]
    if not committed:
        stage = path / "roster.json"
        env = dict(locked_env(name, fd), FLEET_MOVE_STAGE=str(stage))
        for pane in owned_panes(name):
            subprocess.run([BIN / "fleet", "move-stop", name, pane], env=env, pass_fds=(fd,), check=True,
                           stdout=subprocess.DEVNULL)
        if owned_panes(name):
            raise Refused(f"the provisional pane still belongs to {name}; retry fleet move {name} --recover")
        for i, file in enumerate(launch_files(name)):
            backup = path / str(i)
            if backup.is_file():
                file.parent.mkdir(parents=True, exist_ok=True)
                with tempfile.NamedTemporaryFile(dir=file.parent, delete=False) as temp:
                    shutil.copy2(backup, temp.name)
                os.replace(temp.name, file)
            else:
                file.unlink(missing_ok=True)
    (path / "transaction.json").unlink()
    shutil.rmtree(path)
    if committed:
        mesh_wake(name, meta.get("resuming", False))
    return True


def mesh_wake(name, resuming):
    import fleet_mesh as mesh

    entry = mesh.load_roster().get(name, {})
    mesh.forget_woken(name)
    need, _, sender = mesh._wake_needed(name)
    returning_codex = resuming and entry.get("cli") == "codex"
    if entry.get("status") == "live" and (need or returning_codex):
        note = "Read your lane inbox with peer_inbox."
        if returning_codex:
            handoff = f"Read the updated CLI handoff at {state() / 'handoff' / (name + '.md')}."
            note += " " + handoff
            # issue #705: a Codex wake carries only the inbox pointer (#698), so the handoff line goes in the inbox,
            # with no wake of its own; the pointer wake below leads the lane to it
            mesh.deliver(sender or "ROUTE", name, handoff, record_only=True)
        how, ok, detail = mesh.wake(sender or "ROUTE", name, note, entry, "" if need else None)
        mesh.log(f"CLI move {name} wake={how} ok={ok} {detail}")
        if not ok:
            print(f"WARN {name} wake failed; messages remain in the inbox ({how})", file=sys.stderr)


def move_plan(name, args):
    rows = read(state() / "roster.json", {})
    row = rows.get(name)
    if not row:
        raise Refused(f"no lane named {name}")
    if row.get("role") != "worker" or row.get("status") != "parked":
        raise Refused(f"{name} must be a parked worker; see fleet ls and fleet park {name}")
    if row.get("transport", "tmux") != "tmux":
        raise Refused("CLI moves require a parked tmux worker; an ACP lane can reopen on its current CLI")
    if "desktop" in (row.get("needs") or "").split(","):
        # issue #935: every path (--cli claude, --back to claude, --cli X) would relaunch the session; a desktop lane
        # runs on Claude only and never reopens, so it never moves either
        raise Refused(f"{name} has --needs desktop: a desktop lane does not move or reopen; launch a fresh one through ROUTE")
    snap = panes.snapshot()
    if snap is None or panes.state(name, row.get("pane"), snap, no_dead=True) == panes.UNKNOWN:
        raise Refused(f"could not verify whether the parked pane still belongs to {name}")
    if owned_panes(name, snap):
        raise Refused(f"{name} still has a live pane; close it with fleet stop {name}, then retry")
    import fleet_acp_host
    if fleet_acp_host.alive(name):
        raise Refused(f"{name} still has a live ACP host; stop it before moving")
    # A parked row can retain its last PID. Only a process whose command still names the lane or session blocks.
    pid = row.get("pid")
    sid = row.get("session_id")
    if pid:
        cmd = subprocess.run(["ps", "-p", str(pid), "-o", "args="], capture_output=True, text=True, errors="replace", check=False).stdout
        if str(sid or name) in cmd or str(state() / "launch" / (name + ".sh")) in cmd:
            raise Refused(f"{name} still has a process (PID {pid}); end its session before moving")
    history = row.get("cliMoves") or []
    if args.back and not history:
        raise Refused(f"{name} has no previous CLI move; use fleet move {name} --cli CLI")
    saved = history[-1] if args.back else {}
    cli = saved.get("cli") if args.back else args.cli
    if cli == "opencode-v2" or row.get("cli") == "opencode-v2":
        raise Refused("OpenCode v2 CLI moves require the launcher and goal proof from PR #398; use opencode (v1)")
    if cli not in CLIS or row.get("cli") not in CLIS:
        raise Refused(f"unsupported CLI for {name}")
    if cli == row.get("cli"):
        raise Refused(f"{name} is already on {cli}; use fleet reopen {name}")
    sessions = {(row.get("cli"), sid), (saved.get("cli"), saved.get("session_id"))}
    for other, entry in rows.items():
        if other == name or not entry.get("session_id") or (entry.get("cli"), entry["session_id"]) not in sessions:
            continue
        if panes.state(other, entry.get("pane"), snap, no_dead=True) in panes.ALIVE or (
                entry.get("transport") == "acp" and fleet_acp_host.alive(other)):
            raise Refused(f"{other} holds a session needed for this move; park it and retry")
    needs = row.get("needs") or ""
    if cli != "claude" and needs:
        raise Refused(f"{name} needs {needs}, supported on Claude Code; reopen it on Claude with fleet reopen {name}")
    import fleet_tools_watch
    if cli != "claude" and fleet_tools_watch.wants_browser(row):
        why = no_browser(name, cli, row)
        if why:
            raise Refused(f"{name} was given the browser, and {cli} can't give it here: {why}. Nothing was closed or changed; "
                          f"reopen it on {row.get('cli')} with fleet reopen {name}, or set the browser up for {cli} first")
    goal = row.get("goalFile")
    if not goal or not sid or not Path(row.get("dir") or "/dev/null").is_dir():
        raise Refused(f"{name} needs a goal file, saved session ID and existing working directory; see fleet ls")
    condition = subprocess.check_output([BIN / "fleet-goal", "condition", goal], text=True).strip()
    return_path = state() / "handoff" / (name + ".md")
    condition += (
        f" Read the CLI handoff at {return_path} before continuing, and read the lane inbox for messages."
    )
    if len(condition) > (3980 if cli == "kiro" else 4000):
        raise Refused("the goal condition and handoff path are too long; shorten the goal file path or its gate IDs")
    return rows, row, history, saved, cli, condition


def no_browser(name, cli, row):
    """Why a launch of the lane on CLI could not give it the browser, or None. The launcher's own dry run says so, since a
    real start only drops a saved browser with a note."""
    mcp = read(state() / "launch" / (name + ".launch.json"), {}).get("mcp") or {}  # the move takes these and the env along
    flags = [x for flag, key in (("--mcp", "add"), ("--mcp-only", "only")) if mcp.get(key) for x in (flag, mcp[key])]
    p = subprocess.run([BIN / "fleet", "launch", "--dry-run", "--cli", cli, "--dir", row.get("dir") or ".", "--needs", "browser",
                        "--saved-env", "--tools-unanswered", *flags, name, "prompt", "x"], capture_output=True, text=True, errors="replace", stdin=subprocess.DEVNULL)
    m = re.search(r"--needs browser for [^:]*: (.*)", p.stderr)
    return m[1].strip().rstrip(".") if p.returncode and m else None


def settings(row):
    keys = ("cli", "session_id", "model", "modelSource", "effort", "effortSource", "keepTools")
    return {key: row[key] for key in keys if key in row}


def perform(name, path, args, fd):
    rows, old, history, saved, cli, condition = move_plan(name, args)
    prev = old["cli"]
    return_cmd = shlex.join(["fleet", "move", name, "--back"])
    if args.dry_run:
        subprocess.run([BIN / "fleet", "handoff", name, "--check"], check=True, stdout=subprocess.DEVNULL)
        print(f"DRY RUN {name} from={prev} to={cli} goal={old['goalFile']} "
              f"session={saved.get('session_id', 'new')} handoff=regenerate return={return_cmd}")
        return
    path.mkdir(mode=0o700, parents=True)
    for i, file in enumerate(launch_files(name)):
        if file.is_file():
            shutil.copy2(file, path / str(i))
    move_id = uuid.uuid4().hex
    marker = path / "transaction.json"
    (path / "prepare.json").write_text(json.dumps({"id": move_id, "resuming": bool(saved)}))
    os.replace(path / "prepare.json", marker)
    stage = path / "roster.json"
    rows[name] = {**old, "pane": None, "pid": None, "port": None}
    # toolsHalt says why the kit stopped the goal of the session that is left behind (#1172)
    for key in ("resume", "goalState", "goalStoppedAt", "lastActive", "kiroHome", "toolsHalt", "toolsTyped"):
        rows[name].pop(key, None)
    if saved:
        rows[name].update(saved)
    stage.write_text(json.dumps(rows))
    try:
        subprocess.run([BIN / "fleet", "handoff", name], env=locked_env(name, fd), pass_fds=(fd,),
                       check=True, stdout=subprocess.DEVNULL)
        handoff, goal_condition = launch_files(name)[-2:]
        goal_condition.write_text(condition + "\n")
        launch = read(state() / "launch" / (name + ".launch.json"), {})
        flags = ["--cli", cli, "--dir", old["dir"]]
        # issue #976: only a Claude launch records keepTools, so a row from another CLI takes the lane's last Claude one
        keep = next((r.get("keepTools") for r in [old, *reversed(history)] if r.get("cli") == "claude"), None)
        for flag, value in (("--needs", old.get("needs")), ("--keep-tools", keep),
                            ("--cost-tag", old.get("costTag")), ("--mcp", (launch.get("mcp") or {}).get("add")),
                            ("--mcp-only", (launch.get("mcp") or {}).get("only"))):
            if value:
                flags.extend([flag, value])
        env = dict(locked_env(name, fd), FLEET_MOVE_STAGE=str(stage), FLEET_MOVE_RESUME=saved.get("session_id", ""))
        subprocess.run([BIN / "fleet", "launch", *flags, name, "goal", goal_condition], env=env, pass_fds=(fd,),
                       check=True, stdout=subprocess.DEVNULL)
        new = read(stage)[name]
        if new.get("pane") not in owned_panes(name) or not new.get("session_id"):
            raise Refused("the verified destination session is no longer live")
        launch_env = launch.get("env") or {}
        home_keys = ("CLAUDE_CONFIG_DIR", "FLEET_CLAUDE_HOME", "CODEX_HOME", "KIRO_HOME", "FLEET_AGY_HOME")
        proof_env = dict(env, **{key: launch_env[key] for key in home_keys if key in launch_env})
        active = subprocess.check_output([BIN / "fleet-lifecycle", "move-goal-state", name], env=proof_env,
                                         pass_fds=(fd,), text=True)
        if active.strip() != "active":
            raise Refused(f"the destination goal state is {active.strip() or 'unknown'}; the parked lane was kept")
        if saved and saved["session_id"] != new["session_id"]:
            raise Refused("the destination returned a different session ID")
        new.update(cliMoves=history + [settings(old)], lastCliMove=move_id)

        def publish(current):
            if current.get(name) != old:
                raise Refused("the parked roster row changed during the move; retry after recovery")
            current[name] = new
            return current

        roster.update(publish)
    finally:
        recover(name, path, fd)
    print(f"OK moved {name} from={prev} to={cli} session={new['session_id']} goal=active handoff={handoff}")
    print(f"RETURN after parking: {return_cmd}")


def main():
    if sys.argv[1:2] == ["guard"]:
        name, *command = sys.argv[2:]
        return guard(name, command)
    parser = argparse.ArgumentParser(prog="fleet move", description="Continue a parked worker on another CLI.")
    parser.add_argument("name")
    target = parser.add_mutually_exclusive_group(required=True)
    target.add_argument("--cli", choices=(*CLIS, "opencode-v2"), help="start a new session on this CLI")
    target.add_argument("--back", action="store_true", help="return to the previous CLI session with a new handoff")
    target.add_argument("--recover", action="store_true", help="roll back an interrupted move or finish its cleanup")
    parser.add_argument("--dry-run", action="store_true", help="show the plan without writing fleet state")
    args = parser.parse_args()
    if not re.fullmatch(r"[A-Za-z0-9._-]+", args.name) or args.name in (".", ".."):
        raise Refused("invalid lane name")
    if not args.dry_run and os.environ.get("FLEET_ROLE", "") not in ("", "route"):
        raise Refused(f"role {os.environ['FLEET_ROLE']} can't move")
    path = state() / "moves" / args.name
    if args.dry_run:
        if args.recover:
            raise Refused("--dry-run requires --cli or --back")
        if pending(args.name):
            raise Refused(f"interrupted CLI move; run fleet move {args.name} --recover")
        perform(args.name, path, args, None)
        return 0
    with lane_lock(args.name) as fd:
        if args.recover:
            found = recover(args.name, path, fd)
            print(f"OK {args.name}: {'recovered CLI move' if found else 'no interrupted CLI move'}")
        else:
            if pending(args.name):
                raise Refused(f"interrupted CLI move; run fleet move {args.name} --recover")
            recover(args.name, path, fd)
            perform(args.name, path, args, fd)
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except subprocess.CalledProcessError as error:
        print(f"FAIL {Path(error.cmd[0]).name} exited {error.returncode}; see the preceding diagnostic", file=sys.stderr)
        sys.exit(1)
    except (Refused, OSError, ValueError, roster.RosterLockTimeout,
            roster.RosterUnreadable) as error:
        print(f"FAIL {error}", file=sys.stderr)
        sys.exit(1)

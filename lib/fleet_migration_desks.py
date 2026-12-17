"""The desks in the move to 1.0 (part of issue #505). Python 3.9+.

The move itself (the kept desks restarted on their own session, the old desks closed, the schedule and INBOX started)
ran on releases up to fleet_update_migration.LAST_MOVE and is gone from this one (#645). What stays is late_units():
the restart of the desk whose pane the update ran in, queued until the update has ended. A later update does it again
when it was lost.
"""
import glob
import json
import os
import re
import subprocess
import time
from contextlib import suppress
from pathlib import Path

import fleet_desk_tabs
import fleet_live_nudge
import fleet_migration_panes as panes
import fleet_pane_owner as owner
import fleet_side
import fleet_side_lifecycle
import fleet_update_migration as core
from fleet_desks_retired import RETIRED

KEPT = ("DECIDE", "OUTBOX", "INBOX", "AUTH", "ROUTE")  # in this order
AGAIN = "then run the update again"
DOWN = ("parked", "archived", "done")


def idle_limit():
    """Seconds to wait for a desk that is in the middle of something. Tests shorten it."""
    return float(os.environ.get("FLEET_MIGRATION_IDLE_WAIT") or 900)


def lane_limit():
    """Seconds to wait for another lifecycle command of a desk."""
    return float(os.environ.get("FLEET_MIGRATION_LANE_WAIT") or 240)


def again(ctx):
    return "then run the rollback again" if ctx.mode == "rollback" else AGAIN


def row(ctx, desk):
    found = ctx.roster().get(desk, {})
    if not isinstance(found, dict):
        raise core.Refusal(f"{desk}'s row in {ctx.roots.state / 'roster.json'} is damaged; correct it, {again(ctx)}")
    return found


def pane_state(ctx, desk, strays=True):
    """own: DESK runs in the pane its row names. gone: it doesn't run, on any tmux server. unknown: it runs somewhere else.
    With STRAYS an INBOX in another pane of this server is gone too, as the 1.0 move's INBOX start counted it. Without
    STRAYS it is unknown, like any other desk: before a restart, which would open a second one."""
    for wait in panes.WAITS:  # a restart writes the row a moment after it opened the pane
        pane = row(ctx, desk).get("pane")
        state = panes.desk_states(ctx, {desk, *KEPT, *RETIRED})[desk]  # all of them, so that they share one wait
        if state != panes.RUNNING:
            return owner.GONE if state == panes.STOPPED else owner.UNKNOWN
        if pane and owner.state(desk, pane, owner.snapshot(), str(ctx.roots.state), no_dead=True) == owner.OWN:
            return owner.OWN
        if desk == "INBOX" and strays:
            return owner.GONE
        time.sleep(wait)
    return owner.UNKNOWN


def off_entries(ctx):
    return core.read_object(ctx.roots.target("state", "desks-off.json"))


def side_run(desk, state):
    """A running side run of DESK, which a stop would end. Not a relay agent: `fleet desks restart` starts them again."""
    files = [state / "relay/agent/side.json", *state.glob("relays/*/relay/agent/side.json")]
    relay = {core.read_object(path)[0].get("id") for path in files} if desk not in RETIRED else ()
    return any(run.get("status") in fleet_side_lifecycle.LIVE and fleet_side.whose(run) is not False
               and (run.get("id") is None or run["id"] not in relay)
               for run in fleet_side.rows(desk))


def running_work(ctx, desk):
    """Why DESK must not be stopped now although its prompt may be idle, or None."""
    if side_run(desk, ctx.roots.state):
        return f"{desk} has a side run that is still running (fleet side ls); let it finish"
    if desk == "BROWSE":
        with suppress(FileNotFoundError):  # fleet_browse.Lock("fg")
            held = re.search(r" pid (\d+) on ", (ctx.roots.state / "browse/fg.lock/owner").read_text())
            job = held and subprocess.run(["ps", "-p", held.group(1), "-o", "command="], stdout=subprocess.PIPE, text=True,
                                          errors="replace", timeout=20).stdout
            if job and re.search(r"fleet_browse\S* fg\b", job):  # not another process that got the pid of an old lock
                return "a foreground browser job is running; let it finish"
    if desk == "LISTEN" and any(not fleet_live_nudge.meta(path).get("ended") for _, path in fleet_live_nudge.fresh_files()):
        return (f"a call is live, or its transcript changed less than {fleet_live_nudge.fresh_secs() / 60:.0f} minutes ago; "
                "wait until it is over")
    if is_live(ctx, desk):
        return fleet_desk_tabs.refusal(desk, (ctx.tmux("display-message", "-p", "-t", row(ctx, desk)["pane"], "#{pane_pid}")
                                              or "").strip())
    return None


def is_live(ctx, desk, strays=True):
    """True when DESK runs in its own pane, False when it doesn't run. Refuses when it runs and this can't reach it."""
    state = pane_state(ctx, desk, strays)
    if state == owner.UNKNOWN:
        reach(ctx, [desk])
        snap = owner.snapshot() or {}
        found = [pane for pane in snap if owner.state(desk, pane, snap, str(ctx.roots.state), no_dead=True) == owner.OWN]
        raise core.Refusal(f"{desk} runs, but not in the pane its roster row names; close "
                           f"{'pane ' + ', '.join(found) if found else 'it'}, {again(ctx)}")
    return state == owner.OWN


def reach(ctx, desks):
    """Refuse when one of DESKS runs and the tmux server that answers here doesn't show it, whatever the roster says."""
    lost = [desk for desk, state in panes.desk_states(ctx, desks).items() if state == panes.CANT_TELL]
    if lost:
        raise core.Refusal(f"can't reach {', '.join(lost)}: {panes.UNCLEAR}; {again(ctx)}")


def no_proof():
    return ["--no-proof"] if os.environ.get("FLEET_MIGRATION_NO_PROOF") == "1" else []  # stub CLIs in tests


def restart(ctx, desk, *args, env=()):
    """`fleet desks restart`: it waits until DESK is idle, looks for open tabs once more, stops it and checks that the same
    session is back. A desk that is down is only started."""
    limit = int(idle_limit())
    # no --poll: its two idle reads 3 s apart are the only idle check before a live desk is stopped here (issue #614)
    # a restart that has to start the tmux server would leave these in that server's environment
    keep = [] if not is_live(ctx, desk, strays=False) else ["FLEET_BROWSE_KEEP_TABS=1", "FLEET_RESTART_CHECK_TABS=1"]
    code, out, err = ctx.run(["env", "-u", "FLEET_UPDATE_MIGRATION_HANDLED", *keep, *env, ctx.install_root / "bin/fleet", "desks",
                              "restart", desk, "--timeout", max(1, limit), *no_proof(), *args], limit + 600)
    return code, (err.strip() or out.strip()).split("\n")[-1]


def restarting(ctx, desk):
    """(pid, command) of the running restart of DESK, or None."""
    pid = None
    with suppress(OSError, ValueError):
        pid = int((ctx.roots.state / f"locks/desk-restart-{desk}/pid").read_text())
    command = processes().get(pid, (0, ""))[1]
    return (pid, command) if re.search("desks?-restart", command) else None


def wait_restart(ctx, desk, pending=False):
    """Wait for a restart of DESK that something else left running: it may stop the desk at any moment. One that still waits
    for the desk to go idle (_run) only with PENDING."""
    end = time.monotonic() + lane_limit()
    while True:
        found = restarting(ctx, desk)
        if not found or (" _run " in found[1] and not pending and is_live(ctx, desk)):
            return
        if time.monotonic() >= end:
            raise core.Refusal(f"a restart of {desk} is still running (pid {found[0]}); wait for it, {again(ctx)}")
        time.sleep(0.5)


def processes():
    """{pid: (parent, command)}"""
    out = subprocess.run(["ps", "-axo", "pid=,ppid=,command="], stdout=subprocess.PIPE, text=True, errors="replace", timeout=20,
                         check=True).stdout
    return {int(pid): (int(up), command) for pid, up, command in
            ((ln.split(None, 2) + [""])[:3] for ln in out.splitlines() if ln.strip())}


def above():
    """[(pid, command)] of the processes this one runs under, nearest first."""
    table = processes()
    found, pid = [], table.get(os.getpid(), (0, ""))[0]
    while pid > 1 and pid in table:
        found.append((pid, table[pid][1]))
        pid = table[pid][0]
    return found


def claude_home(ctx):
    return Path(ctx.env.get("FLEET_CLAUDE_HOME") or ctx.env.get("CLAUDE_CONFIG_DIR") or Path.home() / ".claude")


def pane_sessions(ctx, desk, home):
    """The session ids that Claude's own files name for the processes in DESK's pane."""
    top = (ctx.tmux("display-message", "-p", "-t", row(ctx, desk)["pane"], "#{pane_pid}") or "").strip()
    table, new, found = processes(), {int(top)} if top.isdigit() else set(), set()
    while new:
        for pid in new:
            with suppress(OSError, ValueError, AttributeError):
                found.add(json.loads((home / "sessions" / f"{pid}.json").read_text()).get("sessionId"))
        new = {pid for pid, (up, _) in table.items() if up in new}
    return found - {None}


def has_transcript(ctx, session):
    return any(claude_home(ctx).glob(f"projects/*/{glob.escape(session)}.jsonl"))


def check_session(ctx, desk):
    """Refuse to stop a live DESK that could not come back on the session it runs now."""
    found = row(ctx, desk)
    session = found.get("session_id")
    anew = f"run fleet stop {desk} and fleet desks up --only {desk}, which starts it on a new session, {AGAIN}"
    if not session:
        raise core.Refusal(f"{desk} has no session id in the roster, so it could not come back; {anew}")
    if (found.get("cli") or "claude") != "claude":
        return
    home = claude_home(ctx)
    if not has_transcript(ctx, session):
        raise core.Refusal(f"{desk}'s transcript {session}.jsonl is gone, so it could not come back; {anew}")
    runs = pane_sessions(ctx, desk, home)
    if session not in runs:
        what = f"runs session {', '.join(sorted(runs))}" if runs else "has no session file that shows what it runs"
        raise core.Refusal(f"{desk} {what}, and the roster has {session}; let it write down what it still needs, run "
                           f"fleet desks restart {desk}, which goes back to the roster's session, {AGAIN}")


def started_here(ctx, desk):
    """True when the update runs in DESK's pane: ending the pane would end the update."""
    pane = row(ctx, desk).get("pane")
    if not pane or not is_live(ctx, desk):
        return False
    pid = ctx.tmux("display-message", "-p", "-t", pane, "#{pane_pid}")
    return pane == ctx.pane or (pid or "").strip() in [str(up) for up, _ in above()]


def stays_down(ctx, desk):
    """The human turned DESK off or parked it, maybe since the update began. It stays that way."""
    return desk in off_entries(ctx)[0] or row(ctx, desk).get("status") in DOWN


def queued(ctx, desk):
    return ctx.roots.work / f"restart-queued-{desk}"


def restart_now(ctx, desk):
    wait_restart(ctx, desk, pending=True)
    if is_live(ctx, desk, strays=False):
        check_session(ctx, desk)
    why = running_work(ctx, desk)
    if why:
        raise core.Refusal(f"{why}, {AGAIN}")
    code, why = restart(ctx, desk, "--wait")
    if code:
        raise core.Refusal(f"{desk} was not restarted: {why}; {AGAIN}")


class RestartLast(core.Unit):
    """Restart the kept desks that are still in the pane they had when the update was planned. Stopping the pane the update
    runs in ends the update, so that restart is queued: a process outside the pane does it once the update has ended and the
    desk is idle. The desk and ROUTE get its outcome as a message. The file queued() names is there from then until a restart has
    brought the desk back, so that the next update sees one that failed or was killed."""

    def waiting(self):
        return [plan["desk"] for plan in self.plan["desks"] if not stays_down(self.ctx, plan["desk"]) and
                (row(self.ctx, plan["desk"]).get("pane") == plan["pane"] or self.lost(plan["desk"]))]

    def lost(self, desk):
        """A queued restart has stopped DESK and not brought it back."""
        return queued(self.ctx, desk).exists() and not is_live(self.ctx, desk)

    def unfinished(self):
        """Not with is_live(), which can take seconds. A desk in a new pane was brought back by hand."""
        for plan in self.plan["desks"]:
            desk = plan["desk"]
            if not queued(self.ctx, desk).exists() or stays_down(self.ctx, desk) or restarting(self.ctx, desk):
                continue
            pane = row(self.ctx, desk).get("pane")
            if pane == plan["pane"] or pane not in (self.ctx.tmux("list-panes", "-a", "-F", "#{pane_id}") or "").split():
                return True
        return False

    def preflight(self):
        """Nothing else looks at these desks before this restarts them."""
        for plan in self.plan["desks"]:
            if is_live(self.ctx, plan["desk"]) and plan["desk"] in self.waiting():
                why = running_work(self.ctx, plan["desk"])
                if why:
                    raise core.Refusal(f"{why}, {AGAIN}")

    def apply(self):
        here = [desk for desk in self.waiting() if started_here(self.ctx, desk)]
        for desk in self.waiting():
            if desk not in here:
                restart_now(self.ctx, desk)
        for desk in here:
            # fleet-update still has steps of its own after the migration
            core.atomic_file(queued(self.ctx, desk), b"", 0o600)
            pids = [os.getpid()] + [pid for pid, command in above() if "fleet-update" in command or "fleet_update" in command]
            code, why = restart(self.ctx, desk, "--timeout", "3600",
                                env=["FLEET_RESTART_AFTER_PIDS=" + " ".join(map(str, pids))])
            if code and "already pending" not in why:
                raise core.Refusal(f"the restart of {desk} could not be queued: {why}; {AGAIN}")
        self.remember(back=True)

    def done(self):
        return bool(self.record.get("back"))


def kept(ctx):
    """The kept desks that are running. One that is off, parked or down stays as it is. Asks about all desks at once first:
    on the wrong tmux server each one would take its time."""
    reach(ctx, [*KEPT, *RETIRED])
    roster = ctx.roster()
    return [{"desk": desk, "session": row(ctx, desk).get("session_id"), "pane": row(ctx, desk).get("pane")}
            for desk in KEPT if desk in roster and is_live(ctx, desk)]


def late_units(ctx):
    """Planned only with a first plan, which this release refuses (#645); kept so that a finished restart-last row loads
    as RestartLast and a lost queued restart is done again."""
    return [RestartLast(ctx, "restart-last", "restart the desk this update runs in, if it is one, after everything else",
                        {"desks": kept(ctx)})]

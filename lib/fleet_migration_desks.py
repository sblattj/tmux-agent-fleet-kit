"""The desks in the move to 1.0 (part of issue #505). Python 3.9+.

units(): the kept desks restart on the new code, each on its own session. late_units(): the four old desks are closed,
the schedule (lib/fleet_schedule.py) and INBOX start, and last the desk whose pane the update runs in gets its restart.

A closed desk keeps its roster row, its session and its files. What makes it retired is its entry in desks-off.json
(lib/fleet_desks_retired.py), which also keeps the entry from before, so going back knows whether the human had already
turned the desk off.
"""
import glob
import json
import os
import re
import shlex
import subprocess
import time
from contextlib import ExitStack, contextmanager, suppress
from pathlib import Path

import fleet_desk_tabs
import fleet_desks_off
import fleet_live_nudge
import fleet_migration_panes as panes
import fleet_migration_save as save
import fleet_move
import fleet_pane_owner as owner
import fleet_roles
import fleet_roster
import fleet_side
import fleet_side_lifecycle
import fleet_update_migration as core
from fleet_desks_retired import RETIRED, inbox_runs

KEPT = ("DECIDE", "OUTBOX", "INBOX", "AUTH", "ROUTE")  # in this order
AGAIN = "then run the update again"
DOWN = ("parked", "archived", "done")
# the gap between wait_idle's two idle reads; unset: min(3, idle_limit() / 10). tests shorten it: FLEET_MIGRATION_IDLE_GAP (issue #611)
IDLE_GAP = float(os.environ["FLEET_MIGRATION_IDLE_GAP"]) if os.environ.get("FLEET_MIGRATION_IDLE_GAP") else None


def idle_limit():
    """Seconds to wait for a desk that is in the middle of something. Tests shorten it."""
    return float(os.environ.get("FLEET_MIGRATION_IDLE_WAIT") or 900)


def lane_limit():
    """Seconds to wait for another lifecycle command of a desk. end_pane() gives a park or stop 180."""
    return float(os.environ.get("FLEET_MIGRATION_LANE_WAIT") or 240)


@contextmanager
def lane(desk, again=AGAIN):
    """Hold DESK's lane lock, which park, stop, launch and reopen also take. Yields its descriptor for end_pane().

    An update that was killed can leave its park running. That park still has the lock, so this waits for it, and the
    caller reads the desk's state only after that. Leave this before restart(), which takes the lock itself.
    """
    end = time.monotonic() + lane_limit()
    with ExitStack() as held:
        while True:
            try:
                fd = held.enter_context(fleet_move.lane_lock(desk))
                break
            except fleet_move.Refused as exc:
                if time.monotonic() >= end:
                    raise core.Refusal(f"another fleet command is still closing, starting or moving {desk}; "
                                       f"wait for it, {again}") from exc
            time.sleep(0.2)
        if fleet_move.pending(desk):
            raise core.Refusal(f"{desk} has an unfinished CLI move; run fleet move {desk} --recover, {again}")
        yield fd


def again(ctx):
    return "then run the rollback again" if ctx.mode == "rollback" else AGAIN


def row(ctx, desk):
    found = ctx.roster().get(desk, {})
    if not isinstance(found, dict):
        raise core.Refusal(f"{desk}'s row in {ctx.roots.state / 'roster.json'} is damaged; correct it, {again(ctx)}")
    return found


def pane_state(ctx, desk, strays=True):
    """own: DESK runs in the pane its row names. gone: it doesn't run, on any tmux server. unknown: it runs somewhere else.
    An INBOX in another pane of this server is gone too, for StartInbox.strays(), which refuses or closes it. Without STRAYS it
    is unknown, like any other desk: before a restart, which would open a second one."""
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


def put_entry(ctx, desk, entry):
    """Set DESK's entry in desks-off.json, or remove it with None. The other desks' entries stay as they are."""
    entries, image = off_entries(ctx)
    if entries.get(desk) == entry:
        return
    entries.pop(desk, None)
    if entry is not None:
        entries[desk] = entry
    core.atomic_file(ctx.roots.target("state", "desks-off.json"), core.json_bytes(entries), image["mode"] if image else 0o600)


def side_run(desk, state):
    """A running side run of DESK, which a stop would end. Not the relay agent: `fleet desks restart` starts it again."""
    relay = core.read_object(state / "relay/agent/side.json")[0].get("id") if desk not in RETIRED else None
    return any(run.get("status") in fleet_side_lifecycle.LIVE and fleet_side.whose(run) is not False and run.get("id") != relay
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


class Busy(core.Refusal):
    """The desk is in the middle of something. It was left alone."""


def read_idle(ctx, desk, again=AGAIN):
    """One idle read, with the check `fleet desks restart` uses. Raises Busy."""
    code, out, _ = ctx.run([ctx.install_root / "bin/fleet-desks-restart", "_idle", desk], 60)
    if code:
        raise Busy(f"{desk} is still busy ({out.strip() or 'no reason given'}) and was not closed; let it finish, {again}")


def wait_idle(ctx, desk, again=AGAIN, end=None):
    """Two idle reads in a row. Nothing is stopped while the desk is busy. There is nothing to wait for once its pane is
    closed."""
    end, idle = end or time.monotonic() + idle_limit(), 0
    while idle < 2 and is_live(ctx, desk):
        try:
            read_idle(ctx, desk, again)
            idle += 1
        except Busy:
            idle = 0
            if time.monotonic() >= end:
                raise
        if idle < 2:
            time.sleep(min(3, idle_limit() / 10) if IDLE_GAP is None else IDLE_GAP)


def end_pane(ctx, desk, fd, *command, again=AGAIN):
    """Run a park or stop under the lock from lane(). The command keeps the lock when the update is killed."""
    code, out, err = ctx.run(["env", "FLEET_BROWSE_KEEP_TABS=1", "FLEET_PARK_IF_IDLE=1", f"FLEET_LIFECYCLE_LOCK={desk}:{fd}",
                              ctx.install_root / "bin/fleet", *command], 180, fds=(fd,))
    if code:
        kind = Busy if code == 75 else core.Refusal
        raise kind(f"{desk} could not be closed: {(err or out).strip()}; {again}")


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


def same_session(ctx, desk, session):
    return pane_state(ctx, desk) == owner.OWN and row(ctx, desk).get("session_id") == session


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


class Restart(core.Unit):
    """Restart one kept desk. The one the update runs in is left for RestartLast, also when an earlier try ran elsewhere."""

    def preflight(self):
        desk, found = self.plan["desk"], row(self.ctx, self.plan["desk"])
        live = is_live(self.ctx, desk, strays=False)  # first: a row can say parked while the desk runs on another tmux server
        if stays_down(self.ctx, desk):
            return
        core.require_tested_cli(desk, found.get("cli") or "claude", self.ctx.old)
        if found.get("session_id") != self.plan["session"]:
            raise core.Refusal(f"{desk} is on another session than when the update began; run fleet update --rollback, "
                               "then the update again")
        if live:
            check_session(self.ctx, desk)
        why = running_work(self.ctx, desk)
        if why:
            raise core.Refusal(f"{why}, {AGAIN}")

    def apply(self):
        desk = self.plan["desk"]
        if not stays_down(self.ctx, desk) and not started_here(self.ctx, desk):
            restart_now(self.ctx, desk)
        self.remember(back=True)

    def done(self):
        """`fleet desks restart` has checked the pane and the session. Later the human may turn the desk off."""
        return bool(self.record.get("back"))

    def other_session(self):
        """Why the desk is not on its own session, or None. Once its restart was finished, the human may have moved it to a new
        one. A session whose transcript is gone can't come back, so then any session will do."""
        desk, session = self.plan["desk"], self.plan["session"]
        if self.record.get("back") and not queued(self.ctx, desk).exists():
            session = self.record.get("undo_session")
        found = row(self.ctx, desk)
        if not session or (found.get("cli") or "claude") == "claude" and not has_transcript(self.ctx, session):
            return None
        runs = pane_sessions(self.ctx, desk, claude_home(self.ctx)) if is_live(self.ctx, desk, strays=False) else set()
        if found.get("session_id") == session and (not runs or session in runs):
            return None
        return (f"{desk} is on another session than its own, {session}; run fleet stop {desk}, put that session_id in its row "
                f"in {self.ctx.roots.state / 'roster.json'}, then run the rollback again")

    def preflight_undo(self):
        desk = self.plan["desk"]
        down = stays_down(self.ctx, desk)  # first: it reads desks-off.json, and refuses when that can't be read
        is_live(self.ctx, desk, strays=False)
        why = not down and self.other_session()
        if why:
            raise core.Refusal(why)

    def undo(self):
        """A live desk stays as it is. One that is down, maybe from a restart that was cut off, comes back."""
        desk = self.plan["desk"]
        wait_restart(self.ctx, desk)
        with lane(desk, "then run the rollback again"):
            if stays_down(self.ctx, desk):
                return
            why = self.other_session()
            if why:
                raise core.Refusal(why)
            if is_live(self.ctx, desk, strays=False):
                return
            self.remember(undo_session=self.record.get("undo_session") or row(self.ctx, desk).get("session_id"))
        code, why = restart(self.ctx, desk, "--wait")
        if code and is_live(self.ctx, desk, strays=False):
            raise core.Refusal(f"{desk} has a pane again, but its restart failed: {why}; look at the pane (fleet attach {desk}), "
                               "then run the rollback again")
        if code and not stays_down(self.ctx, desk):
            raise core.Refusal(f"{desk} is down and did not come back: {why}; run fleet desks up --only {desk} --resume, or "
                               f"fleet desks off {desk} if it should stay down, then run the rollback again")

    def undone(self):
        desk = self.plan["desk"]
        return stays_down(self.ctx, desk) or (is_live(self.ctx, desk, strays=False) and not self.other_session())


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
        """On a resume Restart may be finished, and then nothing else has looked at these desks."""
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


class Close(core.Unit):
    """Retire one old desk: the record first, so new messages go to its successor, then its pane."""

    @property
    def desk(self):
        return self.plan["desk"]

    def check(self):
        """True when there is a pane to close. Refuses when it must not be closed now."""
        desk = self.desk
        if not is_live(self.ctx, desk):
            return False
        found = row(self.ctx, desk)
        if found.get("status") in DOWN:
            raise core.Refusal(f"{desk} is marked {found['status']} but its pane is still open; close that pane, {AGAIN}")
        if started_here(self.ctx, desk):
            raise core.Refusal(f"the update closes {desk} and was started in its pane; start it in a plain shell or in ROUTE")
        check_session(self.ctx, desk)
        why = running_work(self.ctx, desk)
        if why:
            raise core.Refusal(f"{why}, {AGAIN}")
        return True

    def preflight(self):
        off_entries(self.ctx)
        self.check()

    def mark(self):
        """Record the desk as retired. An entry the human made, also one made since the last try, is kept in it."""
        now = off_entries(self.ctx)[0].get(self.desk)
        if not self.record.get("mark") or now != self.record["mark"]:
            prior = now.get("prior") if isinstance(now, dict) and now.get("retired") is True else now
            self.remember(mark={"since": fleet_desks_off.now_iso(), "by": "fleet update", "retired": True,
                                "why": "retired by the move to 1.0", "prior": prior})
        put_entry(self.ctx, self.desk, self.record["mark"])

    def apply(self):
        with lane(self.desk) as fd:
            self.close(fd)

    def close(self, fd):
        desk, end = self.desk, time.monotonic() + idle_limit()
        while self.check():
            wait_idle(self.ctx, desk, end=end)
            # what the desk had read by now is done. A message it takes from here on may be cut off, so it counts as open
            self.remember(live=True, session=row(self.ctx, desk).get("session_id"),
                          since=save.snapshot(self.ctx.roots.state, desk))
            self.mark()
            try:
                save.check_desk(self.ctx, desk)
                self.check()
                read_idle(self.ctx, desk)  # a turn may have started since
                self.park(fd)
            except core.Refusal as why:
                self.stays_open()
                if not isinstance(why, Busy) or time.monotonic() >= end:
                    raise
        self.mark()
        if self.record.get("live") and row(self.ctx, desk).get("status") not in DOWN:
            self.park(fd)  # its pane closed some other way
        save.check_desk(self.ctx, desk, since=self.record.get("since"))

    def park(self, fd):
        # --force: its Monitors and background commands end with it, and its PR loops are in the save file
        end_pane(self.ctx, self.desk, fd, "park", self.desk, "--no-compact", "--force")

    def stays_open(self):
        """The desk has to get its own messages again. If it's down on the next try, the update didn't close it."""
        state = pane_state(self.ctx, self.desk)
        if state in (owner.OWN, owner.UNKNOWN):
            put_entry(self.ctx, self.desk, self.record["mark"]["prior"])
        if state == owner.OWN:
            self.remember(live=False, since=None)

    def done(self):
        found, mark = row(self.ctx, self.desk), self.record.get("mark")
        return (bool(mark) and off_entries(self.ctx)[0].get(self.desk) == mark and not is_live(self.ctx, self.desk)
                and (not self.record.get("live")
                     or (found.get("status") == "parked" and found.get("session_id") == self.record["session"])))

    def comes_back(self):
        """Only a desk that the update closed, and not one the human had turned off or has turned off since."""
        mark = self.record.get("mark")
        return bool(self.record.get("live") and mark and mark["prior"] is None
                    and off_entries(self.ctx)[0].get(self.desk) in (None, mark))

    def preflight_undo(self):
        off_entries(self.ctx)
        is_live(self.ctx, self.desk)
        if self.comes_back() and row(self.ctx, self.desk).get("session_id") != self.record["session"]:
            raise core.Refusal(f"{self.desk}'s roster row has another session than the one the update closed; "
                               f"correct it, then run the rollback again")

    def undo(self):
        mark = self.record.get("mark")
        with lane(self.desk, "then run the rollback again"):
            if mark and off_entries(self.ctx)[0].get(self.desk) == mark:
                put_entry(self.ctx, self.desk, mark["prior"])
            down = self.comes_back() and not is_live(self.ctx, self.desk)
        if down:
            code, why = restart(self.ctx, self.desk, "--wait")
            if code:
                raise core.Refusal(f"{self.desk} did not come back: {why}; run the rollback again")

    def undone(self):
        mark = self.record.get("mark")
        return ((not mark or off_entries(self.ctx)[0].get(self.desk) != mark)
                and (not self.comes_back() or same_session(self.ctx, self.desk, self.record["session"])))


def fleet_is_down(ctx):
    """No lane runs, on any tmux server. Refuses when lanes run and the server that answers here shows none of them."""
    roster = ctx.roster()
    states = panes.desk_states(ctx, roster)
    # a lane without a pane says nothing about the tmux server
    shown = any(state == panes.RUNNING and not (isinstance(roster[name], dict) and roster[name].get("transport") == "acp")
                for name, state in states.items())
    if panes.CANT_TELL in states.values() and not shown:
        raise core.Refusal(f"can't tell whether the fleet is up: a lane can't be reached; {panes.UNCLEAR}; {again(ctx)}")
    return panes.RUNNING not in states.values()


class Schedule(core.Unit):
    """Start the schedule. When no lane runs the fleet is down, and its first `fleet tick` or `desks up` starts it."""

    def up(self):
        out = self.ctx.fleet("schedule", "status", "--json", reads=True)[1]
        try:
            return json.loads(out)["running"]
        except (ValueError, KeyError) as exc:
            raise core.Refusal(f"fleet schedule status gave no answer; {AGAIN}") from exc

    def preflight(self):
        fleet_is_down(self.ctx)

    def apply(self):
        if fleet_is_down(self.ctx):
            with suppress(FileNotFoundError):
                (self.ctx.roots.state / "schedule/hold").unlink()  # left by an earlier rollback
            return
        code, out, err = self.ctx.fleet("schedule", "start")
        if code:
            raise core.Refusal(f"the schedule did not start: {(err or out).strip()}; {AGAIN}")

    def done(self):
        return fleet_is_down(self.ctx) or self.up()

    def undo(self):
        code, out, err = self.ctx.fleet("schedule", "stop", timeout=90)
        if code:
            raise core.Refusal(f"the schedule did not stop: {(err or out).strip()}; run the rollback again")

    def undone(self):
        return not self.up()


class StartInbox(core.Unit):
    """Start INBOX, which 1.0 runs by default, before the read-back writes to it. It comes after the schedule, because
    `fleet desks up` would start that one too. No source is accepted or turned on. A live INBOX stays as it is; `desks up`
    then only sees to the call watcher, which the settings may just have given to it."""
    BACK = "then run the rollback again"

    def wanted(self):
        """Not on a fleet that is down: there the next `fleet desks up` starts it."""
        return inbox_runs(self.ctx.roles().get("desks"), off_entries(self.ctx)[0]) and not fleet_is_down(self.ctx)

    def marked(self):
        """INBOX's row names a stray: clear() is closing it or was killed there. With the pid, because pane ids come again."""
        found = row(self.ctx, "INBOX")
        return bool(self.record.get("stray")) and self.record["stray"] == [found.get("pane"), found.get("pid")]

    def strays(self, again):
        """{pane: pid} of the panes that run INBOX without its roster row. A launch that is killed after tmux opened the pane
        and before it wrote the row leaves one. No fleet command sees it, and the next start would open a second or refuse.
        Refuses when INBOX also runs in the pane of its row: somebody started that one, and only they know which to keep."""
        snap = owner.snapshot()
        if snap is None:
            raise core.Refusal(f"tmux can't show whether INBOX runs; look at it, {again}")
        found = {pane: snap[pane].pid for pane in snap
                 if owner.state("INBOX", pane, snap, str(self.ctx.roots.state), no_dead=True) == owner.OWN}
        mine = None if self.marked() else row(self.ctx, "INBOX").get("pane")
        others = {pane: pid for pane, pid in found.items() if pane != mine}
        if others and mine in found and "started" in self.record:
            raise core.Refusal(f"INBOX runs twice: in pane {mine}, which the roster has, and in {', '.join(others)}, left by a "
                               f"start that was cut off. Nothing was closed. {self.by_hand(others)}, {again}")
        return others

    def by_hand(self, strays):
        tmux = f"tmux -L {shlex.quote(self.ctx.socket)}" if self.ctx.socket else "tmux"
        return "Once nothing in it is needed, run " + " and ".join(f"{tmux} kill-pane -t {pane}" for pane in strays)

    def put_row_back(self, before):
        def change(roster):
            roster.pop("INBOX", None)
            if before is not None:
                roster["INBOX"] = before
            return roster
        fleet_roster.update(change, str(self.ctx.roots.state))

    def clear(self, fd, again):
        """Close what a killed start left, as carefully as undo() closes INBOX. Only once this unit has begun to start INBOX,
        and under its lane lock. The checks and the stop command read the roster, so the stray has INBOX's row for that time."""
        self.unmark()  # what a kill in here left
        for pane, pid in self.strays(again).items():
            # The mark comes first: after a kill, this row must not pass for a started INBOX.
            self.remember(stray=[pane, pid], under=self.ctx.roster().get("INBOX"))
            # with its CLI: a kill leaves this row, and the next run's checks refuse a desk row without one
            fleet_roster.merge("INBOX", {"pane": pane, "pid": pid, "session_id": None, "cli": self.cli()},
                               str(self.ctx.roots.state))
            try:
                self.close_stray(fd, again)
            except core.Refusal as exc:
                raise core.Refusal(f"INBOX runs in pane {pane}, left by a start that was cut off, and was not closed: {exc}. "
                                   f"Or close it yourself. {self.by_hand([pane])}, {again}") from exc
            finally:
                self.unmark()

    def close_stray(self, fd, again):
        if started_here(self.ctx, "INBOX"):
            raise core.Refusal("this command runs in it; use a plain shell or ROUTE")
        sessions = pane_sessions(self.ctx, "INBOX", claude_home(self.ctx))
        if len(sessions) != 1:
            raise core.Refusal("can't tell whether it is busy, because Claude's files don't name one session for it")
        fleet_roster.merge("INBOX", {"session_id": sessions.pop()}, str(self.ctx.roots.state))
        self.close(fd, again)

    def unmark(self):
        if self.marked():
            self.put_row_back(self.record["under"])
        if self.record.get("stray"):
            self.remember(stray=None, under=None)

    def close(self, fd, again):
        if not is_live(self.ctx, "INBOX"):
            return
        wait_idle(self.ctx, "INBOX", again)
        self.check_work(again)  # also after preflight_undo(): it may have begun something since
        end_pane(self.ctx, "INBOX", fd, "stop", "INBOX", again=again)  # park refuses a standing desk

    def after_a_kill(self, again):
        """The same tmux server as before, and no `fleet desks up` still at work that a killed update left running."""
        if self.record["socket"] != self.ctx.socket:
            was = self.record["socket"] or "(unset)"
            raise core.Refusal(f"INBOX was started with FLEET_TMUX_SOCKET={was}; set it like that, {again}")
        end = time.monotonic() + lane_limit()
        while True:
            try:
                holder = os.readlink(self.ctx.roots.state / "locks/desks-layout")  # lib/fleet_desks_lock.sh
            except FileNotFoundError:
                return
            if not holder.isdigit() or not fleet_side.pid_alive(int(holder)):
                return
            if time.monotonic() >= end:
                raise core.Refusal(f"a fleet desks command is still running (pid {holder}); wait for it, {again}")
            time.sleep(0.2)

    def preflight(self):
        if self.wanted():
            found = self.strays(AGAIN)
            if found and "started" not in self.record:
                raise core.Refusal(f"INBOX runs in pane {next(iter(found))}, which the roster doesn't have; close it, {AGAIN}")
            core.require_tested_cli("INBOX", self.cli(), self.ctx.old)

    def cli(self):
        return row(self.ctx, "INBOX").get("cli") or fleet_roles.resolve("cli", "desks", settings=self.ctx.roles())[0]

    def apply(self):
        if self.record.get("started"):
            self.after_a_kill(AGAIN)
            with lane("INBOX") as fd:
                self.clear(fd, AGAIN)
        if self.wanted():
            if "started" not in self.record:
                self.remember(started=not is_live(self.ctx, "INBOX"), row=self.ctx.roster().get("INBOX"),
                              socket=self.ctx.socket)
            where = row(self.ctx, "ROUTE").get("dir")
            code, out, err = self.ctx.fleet("desks", "up", "--only", "INBOX", "--resume", *no_proof(),
                                            *(["--dir", where] if where and os.path.isdir(where) else []), timeout=1200)
            # parked: roles.toml idle_park did that, and a message reopens it
            if code or not (is_live(self.ctx, "INBOX") or stays_down(self.ctx, "INBOX")):
                raise core.Refusal(f"INBOX did not start: {(err.strip() or out.strip()).split(chr(10))[-1]}; {AGAIN}")
        self.remember(up=True)

    def done(self):
        return bool(self.record.get("up"))

    def preflight_undo(self):
        if not self.record.get("started"):
            return
        self.strays(self.BACK)
        if not is_live(self.ctx, "INBOX"):
            return
        if started_here(self.ctx, "INBOX"):
            raise core.Refusal("the rollback closes INBOX and was started in its pane; start it in a plain shell or in ROUTE")
        self.check_work(self.BACK)

    def check_work(self, again):
        why = running_work(self.ctx, "INBOX")
        if why:
            raise core.Refusal(f"{why}, {again}")

    def undo(self):
        """Close it and put its row back as it was. Without a row before, it goes: `fleet desks up` of 0.x would start INBOX
        for it. Its messages stay on disk."""
        if not self.record.get("started"):
            return
        self.after_a_kill(self.BACK)
        with lane("INBOX", self.BACK) as fd:
            self.clear(fd, self.BACK)
            self.close(fd, self.BACK)
            self.put_row_back(self.record["row"])

    def undone(self):
        return not self.record.get("started") or (not is_live(self.ctx, "INBOX") and not self.strays(self.BACK)
                                                  and ("INBOX" in self.ctx.roster()) == (self.record["row"] is not None))


def kept(ctx):
    """The kept desks that are running. One that is off, parked or down stays as it is. Asks about all desks at once first:
    on the wrong tmux server each one would take its time."""
    reach(ctx, [*KEPT, *RETIRED])
    roster = ctx.roster()
    return [{"desk": desk, "session": row(ctx, desk).get("session_id"), "pane": row(ctx, desk).get("pane")}
            for desk in KEPT if desk in roster and is_live(ctx, desk)]


def units(ctx):
    return [Restart(ctx, f"restart-{plan['desk']}", f"restart {plan['desk']} on its own session", plan) for plan in kept(ctx)]


def late_units(ctx):
    return [*(Close(ctx, f"close-{desk}", f"close {desk}", {"desk": desk}) for desk in RETIRED),
            Schedule(ctx, "schedule", "start the schedule"),
            StartInbox(ctx, "start-INBOX", "start INBOX, unless it is turned off or left out"),
            RestartLast(ctx, "restart-last", "restart the desk this update runs in, if it is one, after everything else",
                        {"desks": kept(ctx)})]

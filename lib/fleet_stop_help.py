#!/usr/bin/env python3
"""`fleet help stopping`: one page that compares every way to stop or quiet the fleet (#1074).

The words here are the only copy: `fleet help stopping` prints them and the README table is written from them
(`python3 lib/fleet_stop_help.py --readme`). test/test_stop_help.py fails when a listed command is gone from the kit, or
when the kit gains a command or a stop-like verb that is neither a row here nor on a list below with its reason.
Keep a cell true to the code, not to older docs. Read-only: this file opens nothing but the README it rewrites.
"""
import os
import sys
import textwrap
sys.path += {os.path.dirname(os.path.realpath(__file__))}.difference(sys.path)  # this file may be loaded on its own
import fleet_state_guard  # noqa: E402,F401  only the installed kit uses the real records

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

README_START = "<!-- fleet help stopping: start (written by python3 lib/fleet_stop_help.py --readme) -->"
README_END = "<!-- fleet help stopping: end -->"

TITLE = "Stopping or quieting the fleet"
INTRO = ("A lane is one agent session doing a piece of work; a desk is a standing session with a fixed job (ROUTE, "
         "DECIDE, OUTBOX and others). \"You\" means a shell of your own; ROUTE is the desk that starts and stops lanes. "
         "To compact is to shrink a conversation to a summary. Side runs are helper sessions a lane started. A held "
         "message waits in the lane's inbox. NAME stands for a lane, such as fix-login.")

# (what you want, the commands that have a row below, how)
WANTS = [
    ("close the laptop for a while", ["fleet pause"],
     "Run `fleet pause`, close the lid once it says SAFE, run `fleet resume` when you are back. Nothing is closed. "
     "NOT SAFE names what still runs, and the fleet stays paused."),
    ("leave everything open overnight at the lowest cost", ["fleet sleep"],
     "Run `fleet sleep`, and `fleet wake` in the morning. Each session is compacted first, so its next turn is a small "
     "one. `--until 7am` wakes the fleet by itself. NOT SAFE names what still runs; the fleet stays asleep."),
    ("put every lane and desk on the new version or new settings", ["fleet restart --all"],
     "Run `fleet restart --all`. Each one restarts in its own conversation once it is idle. What stays busy is left "
     "alone and named; run it again later."),
    ("restart the computer, or shut it down for the night", ["fleet prepare-restart"],
     "Run `fleet prepare-restart`, restart once it says READY, then `fleet restore`. On NOT SAFE: if nothing was closed, `fleet resume` goes back to work; if some was, run it "
     "again, or `fleet restore`."),
    ("close the idle desks overnight while my lanes work on", ["fleet night on"],
     "Run `fleet night on`, and `fleet night off` in the morning. Your own working lanes keep running."),
    ("stop the fleet from waking anyone, without closing anything", ["fleet pause"],
     "Run `fleet pause`. `fleet resume` ends it. A session's own timer, background command or goal may still start a turn."),
    ("stop one lane now", ["fleet stop NAME"],
     "Run `fleet stop fix-login`. `fleet reopen fix-login` brings it back. A message to it brings it back too."),
    ("put one finished lane away and keep its conversation small", ["fleet park NAME"],
     "Run `fleet park fix-login`. It compacts first."),
    ("turn one desk off until I say otherwise", ["fleet desks off DESK"],
     "Run `fleet desks off OUTBOX`, later `fleet desks on OUTBOX`. Messages wait; nothing brings it back by itself."),
    ("remove a lane for good", ["fleet forget NAME"],
     "Run `fleet forget fix-login`. If it is still running, `fleet stop fix-login` first."),
]

COLUMNS = [("closes", "Closes"), ("compacts", "Compacts first?"), ("kept", "Conversations kept?"),
           ("wakes", "What still wakes a session"), ("undo", "How to undo it"), ("who", "Who may run it")]

_YOU = "you or ROUTE"
_ANY = "any session, or you"


def _row(command, code, closes, compacts, kept, wakes, undo, who=_YOU):
    """code is (fleet word, stop-like verb or None, file that takes the verb or None)."""
    return {"command": command, "code": code, "closes": closes, "compacts": compacts, "kept": kept, "wakes": wakes,
            "undo": undo, "who": who}


ROWS = [
    _row("fleet stop NAME", ("stop", None, None),
         'that lane or desk: its pane, what it started, and its side runs (`--keep-sides` keeps those)',
         'no',
         'yes, with the exceptions at the end. Plain `fleet desks up` starts a stopped desk on a new conversation',
         'a message to it; `fleet restore` for a desk, or for a worker whose goal is still active. If ROUTE or DECIDE is down, starting a new lane brings the desks up, on new conversations',
         '`fleet reopen NAME`'),
    _row("fleet park NAME", ("park", None, None),
         'that lane or desk, and its side runs (`--keep-sides` keeps those). ROUTE, DECIDE and LISTEN are never parked unless turned off; other desks only when idle parking is set. Refused while a background command runs or its PR waits on you (`--force` parks anyway)',
         'yes (`--no-compact` skips it; an ACP lane has none). If the compact fails, the lane stays up',
         'yes, with the exceptions at the end',
         'a message to it; a desk parked for being idle also wakes on its own scheduled wake-ups',
         '`fleet reopen NAME`'),
    _row("fleet desks off DESK", ("desks", "off", "bin/fleet-desks"),
         "one desk (`--yes` for ROUTE or DECIDE)",
         "yes; if the compact fails it is closed without it",
         "yes, but an OpenCode desk with no known session, or a large Claude desk under cost mode, comes back fresh",
         "nothing: messages are held, and restore and `desks up` leave it down",
         "`fleet desks on DESK`"),
    _row("fleet night on", ("night", None, None),
         'the night desks (OUTBOX unless `night_desks` says otherwise) and idle PR-loop lanes; stops the automatic checks of WATCH, LEARN and LISTEN',
         'yes. If that fails, a lane stays up and a desk is closed without it',
         'yes (a large Claude one may come back fresh under cost mode)',
         'every other lane and desk as before, and the timer jobs. Messages to what night closed are held',
         '`fleet night off`'),
    _row("fleet pause", ("pause", "pause", "lib/fleet_pause.py"),
         'nothing. It waits for running work, then says SAFE or NOT SAFE',
         'no',
         'yes',
         "messages are held, timers and the start at sign-in start nothing. A session's own scheduled wake, its background command finishing, or a goal it is working on may still start a turn",
         '`fleet resume`. Until then `reopen`, `desks on` and `night off` are refused'),
    _row("fleet sleep", ("sleep", "sleep", "lib/fleet_sleep.py"),
         'nothing: it pauses the fleet and waits for running turns, then says SAFE or NOT SAFE. `--stop-wakers` also ends background commands and Monitors in Claude sessions, never one that pushes, sends or deploys',
         'yes, each live session with a large enough context that worked since its last compact. Not an ACP lane, nor a session with typed text in its box, an open question or a background command',
         'yes',
         "`--until TIME` wakes the fleet by itself. Else as for `fleet pause`: a session's own scheduled wake, its background command finishing, or a message sent from outside the kit may still start a turn",
         '`fleet wake` (`fleet resume` does the same). After a computer restart it brings the lanes back first'),
    _row("fleet restart --all", ("restart", "restart", "bin/fleet"),
         'every live desk and lane, a few at a time, each once it is idle, and starts it again at once. One that stays busy is left alone and named; `--cut NAME` restarts that busy lane anyway, never a desk. Parked and stopped ones stay down',
         'no',
         'yes: each comes back in its own session, on the version installed now. One with no saved conversation is left alone',
         'they are running again. Messages to one that is down wait, and wake it when it is back',
         'nothing to undo. One that does not come back is named with the command to run; `fleet restart --status` shows it'),
    _row("fleet prepare-restart", ("prepare-restart", None, None),
         'every running lane and desk, the timer jobs and the relay agent. The tmux server stays. NOT SAFE after the first wait closes nothing; if work starts again part way, what is closed stays closed (run it again, or `fleet restore`)',
         'no (it writes a handoff for each)',
         'yes',
         'nothing, also after a restart, until `fleet restore`. With `fleet login-start on`, signing in runs that',
         '`fleet restore`. If NOT SAFE closed nothing, the fleet is still paused and restore is refused: run `fleet resume`'),
    _row("fleet schedule stop", ("schedule", "stop", "lib/fleet_schedule.py"),
         "the timer jobs. Lanes and desks stay up",
         "no", "yes",
         "messages, and a `fleet tick` run by ROUTE. The jobs stay off until started",
         "`fleet schedule start`"),
    _row("fleet auto off", ("auto", "off", "lib/fleet_auto.py"),
         "nothing. Stops the automatic checks of WATCH, LEARN and LISTEN (`off kiro-usage` for that job)",
         "no", "yes",
         "messages and timer wake-ups; the desks stay up",
         "`fleet auto on`",
         _ANY),
    _row("fleet cost-mode on", ("cost-mode", None, None),
         'nothing at once. Some desks are then parked after 10 to 15 idle minutes, and automatic checks stop',
         'yes, when a desk is parked',
         'mostly: a Claude lane over 120k tokens reopens fresh from its handoff, unless it works on an active goal',
         "messages, INBOX's scheduled checks, and AUTH before a sign-in expires",
         '`fleet cost-mode off` (parked desks stay parked until a message)',
         _ANY),
    _row("fleet cleanup --apply", ("cleanup", None, None),
         'quiet workers with no goal, idle desks and stalled probes; marks lanes whose pane is gone (stopped ones too) as parked; removes from the list workers parked or done for over a day, unless their goal is still active. `--kill-orphans` also ends windows and processes no lane owns',
         'yes, except probes',
         'yes for parked lanes. A removed lane leaves the list; its records are archived',
         'a message to a parked lane; nothing for a removed one',
         '`fleet reopen NAME` for a parked lane; no command brings back a removed one'),
    _row("fleet retire NAME", ("retire", "retire", "bin/fleet"),
         'nothing: marks a parked or stopped worker as done (`--why TEXT` is required)',
         'no',
         'yes, with the exceptions at the end',
         'a message to it; restore leaves it down',
         '`fleet reopen NAME`'),
    _row("fleet forget NAME", ("forget", "forget", "bin/fleet"),
         'nothing: takes the lane off the list and archives its records. Stop it first: `--force` leaves it running',
         'no',
         'not by the kit: the lane leaves the list. The conversation file stays on disk and its id is in the archived record',
         'no message reaches it',
         'no command'),
    _row("fleet acp NAME stop", ("acp", "stop", "lib/fleet_acp_host.py"),
         'the agent of an ACP lane only (no tmux pane); its side runs stay',
         'no',
         'yes, with the exceptions at the end',
         'a message to it; `fleet restore` if its goal is still active',
         '`fleet reopen NAME`'),
    _row("fleet desks restart DESK", ("desks", "restart", "bin/fleet-desks"),
         "one desk, once it is idle, and starts it again",
         "no", "yes",
         "it is running again",
         "nothing to undo; if it fails: `fleet desks up --only DESK --resume`",
         "that desk itself, ROUTE or you"),
    _row("fleet tmux-socket restart --apply", ("tmux-socket", "restart", "bin/fleet:cmd_tmux_socket"),
         'the whole tmux server, with every lane and desk on it, then brings them back',
         'no',
         'mostly: under cost mode, or a PR list lane, one may start fresh',
         'messages wait while it runs',
         'if it stops half way: run the `fleet restore` line in the rollback note it names. Plain `fleet restore` brings back only desks and workers with an active goal; for others use `fleet reopen NAME`',
         'only you, from a terminal outside tmux'),
    _row("fleet tmux-socket move --apply", ("tmux-socket", "move", "bin/fleet:cmd_tmux_socket"),
         "an older fleet's whole tmux server (tmux's default one), with every pane on it, then starts the fleet on its "
         "own server",
         "no", "yes for the desks and workers it brings back, with the exceptions at the end",
         "the desks and workers it starts again are running",
         "if it stops half way: `fleet restore`, safe to run again. `fleet reopen NAME` for a lane left down: only desks "
         "and workers with an active goal come back",
         "only you, from a terminal outside tmux"),
    _row("fleet relay stop", ("relay", "stop", "lib/fleet_relay_agent.py"),
         "the link to other fleets. Your lanes are not touched",
         "no", "yes",
         "everything on this computer",
         "`fleet relay start`",
         _ANY),
    _row("fleet login-start off", ("login-start", "off", "lib/fleet_login_start.py"),
         'nothing: the fleet no longer starts when you sign in. macOS only; on Windows it still starts',
         'no',
         'yes',
         'what already runs',
         '`fleet login-start on`'),
]

NOTES = [
    "Conversations kept, the exceptions: with cost mode on, a Claude lane over 120k tokens reopens fresh from its "
    "handoff, unless it is a worker with an active goal. A shared PR list lane (prs-authored, prs-reviewed) may start "
    "fresh even with cost mode off. A desktop lane never reopens. A lane with no session id needs "
    "`fleet reopen NAME --fresh`. Over the daily spend cap, reopen needs `--yes`.",
    "A setting can park idle desks by itself: `[idle_park]` in roles.toml. It compacts first and a message wakes the "
    "desk again.",
    "While idle compaction (`[idle_compact]` in roles.toml, off by default) is compacting a session, `stop`, `park`, "
    "`reopen`, `forget` and `retire` of it are refused, and `night on`, `desks off` and `cleanup --apply` may leave it "
    "up. This can last ten minutes or more. Then run the command again; for `night on`, run `night off` first.",
    "Keep warm (`[keep_warm]` in roles.toml, off by default) stops and closes nothing: a throwaway copy of a quiet Claude "
    "session reads its prompt cache. It sends nothing while the fleet is paused, asleep or in `fleet restart --all`.",
]

# `fleet` words that stop and quiet nothing. A new word that does belongs in ROWS.
NOT_STOPPING = (
    "account-dialog account-rollover app approval-decline artifact-tool attach auth bootstrap browse browser-job burn "
    "burn-pane calendar cost decisions desk-view desktop detach-others doctor export feed goal-rearm help idle-compact import inbox "
    "info-pane install keep-warm keys lane-decisions lane-view launch layout learn listen ls mcp move move-stop opencode-sid outbox "
    "overnight pr-grant pr-ledger pr-lanes pr-loop pr-policy probe reground release-gate remote reopen restore resume "
    "resume-dialog roles rules saved-work send show side signin-view skills start start-cost status-label table "
    "test-slot tick tools ui uninstall update version wake watch watchers who-opened handoff").split()

# Stop-like verbs that are no row of their own: (file, verb) -> why. A new one must be added here or to ROWS.
NOT_LISTED_VERBS = {pair: why for why, pairs in (
    ("the dispatcher's way into the `fleet sleep` row, and the words DECIDE knows it by",
     [("bin/fleet", "sleep"), ("lib/fleet_sleep_words.py", "sleep")]),
    ("moves a lane or desk to another CLI or folder, where it goes on",
     [("bin/fleet", "move"), ("bin/fleet", "move-stop"), ("bin/fleet-desks", "move"),
      ("bin/fleet-lifecycle", "move-goal-state")]),
    ("detaches other terminals from the screen; every session keeps running", [("bin/fleet", "detach-others")]),
    ("takes the kit's rules text out of your agent files; no session is touched",
     [("bin/fleet", "uninstall"), ("lib/fleet_state_guard.py", "uninstall")]),
    ("part of `restore`: clears its own marker for a lane that is up again",
     [("bin/fleet-lifecycle:cmd_restore", "clear")]),
    ("part of `tick`: removes the file a killed writer of the lane list left; no session is touched",
     [("lib/fleet_roster_lock.py", "clear")]),
    ("closes one side run, probe target, sign-in step or ACP client, not a lane or the fleet",
     [("lib/fleet_side.py", "end"), ("lib/fleet_probe.py", "nuke"), ("lib/fleet_auth.py", "end"),
      ("lib/fleet_acp_host.py", "end"), ("lib/fleet_acp_attach.py", "detach"), ("lib/fleet_acp_attach.py", "quit")]),
    ("takes back another fleet's right to join, or one item of a desk's own list",
     [("lib/fleet_relay_agent.py", "revoke"), ("lib/fleet_learn.py", "remove"),
      ("lib/fleet_outbox_hand.py", "hold-answer")]),
    ("`restart` and `off` of the relay agent: the other half of `relay stop` and a join setting",
     [("lib/fleet_relay_agent.py", "restart"), ("lib/fleet_relay_agent.py", "off")]),
    ("stops copying one remote call transcript", [("lib/fleet_feed.py", "stop")]),
    ("reports a finished goal; its lane stays up until ROUTE parks it", [("bin/fleet-goal", "close")]),
    ("the commands above, as bin/fleet and bin/fleet-lifecycle dispatch them",
     [('bin/fleet', 'cleanup'), ('bin/fleet', 'night'), ('bin/fleet', 'off'), ('bin/fleet', 'park'), ('bin/fleet', 'pause'), ('bin/fleet', 'stop'), ('bin/fleet-lifecycle', 'cleanup'), ('bin/fleet-lifecycle', 'forget'), ('bin/fleet-lifecycle', 'park'), ('bin/fleet-lifecycle', 'retire')]),
    ("lists what `desks off` turned off; changes nothing",
     [('bin/fleet', 'off-list'), ('bin/fleet-desks', 'off-list'), ('lib/fleet_desks_off.py', 'off-list')]),
    ("the other half of the `desks off` row",
     [('lib/fleet_desks_off.py', 'off')]),
    ("the other half of the `night` row",
     [('lib/fleet_night.py', 'off')]),
    ("the undo of `cost-mode on`",
     [('lib/fleet_cost_mode.py', 'off')]),
    ("cancels one turn of an ACP lane; the lane stays up",
     [('bin/fleet', 'cancel'), ('lib/fleet_acp_host.py', 'cancel'), ('lib/fleet_acp_attach.py', 'cancel')]),
    ("ends the link between this computer and a phone or tablet",
     [('bin/fleet-remote', 'off')]),
    ("a timer job's or lane's own housekeeping, not a way to quiet the fleet",
     [('lib/fleet_mesh.py', 'restart-follow'), ('lib/fleet_mesh.py', 'restart-idle'), ('lib/fleet_mesh.py', 'restart-idle-screen'), ('lib/fleet_mesh.py', 'restart-pending'), ('lib/fleet_desk_move.py', 'drop'), ('lib/fleet_decide_queue.py', 'off'), ('lib/fleet_decide_queue.py', 'quiet')]),
    ("hides or drops one item of the desks' own lists (a call, draft, lesson, source, repo or saved task)",
     [('lib/fleet_decisions.py', 'snooze'), ('lib/fleet_outbox_snooze.py', 'snooze'), ('lib/fleet_outbox.py', 'drop'), ('lib/fleet_outbox_dispatch.py', 'drop-ask'), ('lib/fleet_learn.py', 'drop'), ('lib/fleet_inbox_sources.py', 'drop'), ('lib/fleet_pr_repos.py', 'drop'), ('lib/fleet_watch_repos.py', 'drop'), ('lib/fleet_table.py', 'drop')]),
    ("stops one side run, sign-in step, PR grant or browser job, not the fleet",
     [('lib/fleet_side.py', 'stop-parent'), ('lib/fleet_auth.py', 'freeze'), ('lib/fleet_pr_grant.py', 'stop'), ('lib/fleet_browser_job.py', 'stop')]),
    ("stops polling one source; nothing is closed",
     [('lib/fleet_watch.py', 'pause')]),
    ("turns off the adaptive window layout; no session is touched",
     [('lib/fleet_desk_layout.py', 'disable')]),
    ("lets the divider between desks move with the window again; no session is touched",
     [('lib/fleet_desk_layout.py', 'off')]),
    ("restarts the kit's two small background watchers; no session is closed",
     [('lib/fleet_watchers.py', 'restart')]),
) for pair in pairs}


def _wrap(label, text):
    return textwrap.fill(text, width=100, initial_indent="  %-28s" % (label + ":"), subsequent_indent=" " * 30,
                         break_long_words=False, break_on_hyphens=False)


def render_text():
    out = [TITLE, "", textwrap.fill(INTRO, width=100), "", "I want to ...", ""]
    for want, _, how in WANTS:
        out += [want, textwrap.fill(how, width=100, initial_indent="    ", subsequent_indent="    ",
                                    break_long_words=False, break_on_hyphens=False)]
    out += ["", "Every command", ""]
    for row in ROWS:
        out.append(row["command"])
        out += [_wrap(label, row[key]) for key, label in COLUMNS]
        out.append("")
    out += [textwrap.fill(note, width=100) for note in NOTES]
    return "\n".join(out) + "\n"


def _cell(text):
    return text.replace("|", "\\|")


def render_markdown():
    out = [README_START, "", INTRO, "", "| I want to ... | Do this |", "|---|---|"]
    out += ["| %s | %s |" % (_cell(want), _cell(how)) for want, _, how in WANTS]
    out += ["", "| Command | %s |" % " | ".join(label for _, label in COLUMNS),
            "|---|%s" % ("---|" * len(COLUMNS))]
    out += ["| `%s` | %s |" % (row["command"], " | ".join(_cell(row[key]) for key, _ in COLUMNS)) for row in ROWS]
    out += [""] + NOTES + ["", README_END]
    return "\n".join(out) + "\n"


def write_readme():
    path = os.path.join(ROOT, "README.md")
    with open(path, encoding="utf-8") as f:
        text = f.read()
    head, rest = text.split(README_START, 1)
    tail = rest.split(README_END + "\n", 1)[1]
    with open(path, "w", encoding="utf-8") as f:
        f.write(head + render_markdown() + tail)


def main(argv):
    if argv == ["--readme"]:
        write_readme()
    else:
        sys.stdout.write(render_text())
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))

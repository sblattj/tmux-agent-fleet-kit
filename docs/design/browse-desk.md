# BROWSE desk (issue #84)

BROWSE is the sixth standing desk. It owns the shared browser: its tabs, the advisory tab leases, foreground jobs
and the debug port. Role files: `roles/browse.*`. Verbs: `fleet browse` (lib/fleet_browse.py, INTERFACES.md).

## Decided

- D1 BROWSE owns tabs, leases, foreground jobs and the port.
- D2 Lanes use cdp-toolkit directly. The coordination desks (ROUTE, DECIDE, LEARN, WATCH) hand browser tasks to
  BROWSE with `peer_send` and get the result back the same way. AUTH signs in itself.
- D3 `fleet browse claim|release` is advisory and never a gate: a lane that never claims is never blocked, and a
  claim of a tab another lane recorded is a WARN.
- D4 A parked or stopped lane loses its lease, at the next `fleet tick` or on `fleet park`/`fleet stop`. BROWSE
  closes only agent-origin tabs (cdp-toolkit's origin records), by target id, never by URL or title.
- D5 The cdp-toolkit pin and its install are #79 (`deps/cdp-toolkit.json`, `bin/fleet-cdp-toolkit`); `fleet browse`
  calls `fleet-cdp-toolkit cli` and never names a version.
- D6/D7 No site recipes in the kit: they stay local to the human.
- D8 Any lane may relaunch the browser. A lock with a TTL lets one relaunch while the others wait for the port; a
  stale lock is taken over.

## Layout

Note (#208): since #208 BROWSE sits under LISTEN in window deskC, not under LEARN in deskB. The layout below is the original one.

BROWSE sits under LEARN in window deskB, 40% of the right column:

```
deskB:  WATCH        | LEARN
        WATCH-status | BROWSE
```

A third desk window would move the first lane off window index 2. BROWSE is read less than AUTH, so it shares a
column instead. `fleet desks up` adds BROWSE under a live LEARN on a fleet from before #84 without touching the other
panes. After any deskB launch, `fleet desks up` re-tidies the window (WATCH left, LEARN over BROWSE
right) by pane id, so a relaunched LEARN or BROWSE lands back in its cell; a deskB with extra panes is left alone.

## Lease cleanup

The sweep (`fleet browse sweep`, run by tick, park and stop) drops Fleet claims for ended lanes and queues
their tabs in `reap.jsonl`. For unreserved tabs it releases recorded toolkit tokens whose holder is alive.
The toolkit's default lease release can close an agent-created tab. An active or previously released
reservation makes Fleet pass `close:false`, which releases the lease and leaves the target open. Label-only
leases without a recorded token follow the toolkit's stale rules. `fleet browse reap`, BROWSE's job, closes
proven unreserved leftovers and refuses a damaged queue or reservation ledger.

Since cdp-toolkit 3.12.0 `CDP_HIDDEN_TABS=1` opens ordinary background tabs, the same as unset (#387): type `page`, in
the tab strip, and counted by `fleet tick`. They outlive a server that is killed (a normal exit closes them).
An origin record alone can't tell such a leftover from a tab opened for the human, so reap needs proof (#391): the record
says a server opened it (a CLI call's pid is always dead) and that it was not kept, and the tab is still in the group
cdp-toolkit put it in (`CDP_TAB_GROUPS=1`). Moving a tab out of its group is how the human keeps it. The opener is the lane
when the label is a roster lane, because one shared server outlives its lanes; otherwise it is the recorded process. A tab on
screen is kept too. Anything missing or unreadable means keep. The close itself is cdp-toolkit's `close_page` with
`ifUntouched` (#451): it checks again inside the call and leaves the tab open when something in the page could be lost. Reap
first asks the toolkit for its version and refuses anything before 3.15.0: 3.13.0 ignores that argument and closes the tab,
and 3.15.0 is the first release that keeps a tab showing the result of a form. So with grouping off reap closes nothing, and after a browser
restart the ids are new, so restored tabs stay.

Another process's hidden tab (`CDP_HIDDEN_TABS=always`, or `1` before 3.12.0) is listed as type `other`, so reap
looks a queued id up among all targets before it calls the tab closed (#377). It never picks a tab by type: browsers have `other` targets of their own.
A lease is stale when its pid is dead, it sat idle past its `ttlMs`, or its target is gone. A live pid is not enough,
since one shared server holds every lane's leases. The kit works this out from the lease files instead of asking
`list_leases`, which before cdp-toolkit 3.11.2 called another process's hidden tab `target-gone`. Reap skips a live
lease, and also a lane that is live (reopened, or it claimed the tab since), because a working lane's lease expires while it is busy elsewhere.

Reap lists over HTTP and closes through cdp-toolkit, so both must mean the same browser (#379). The kit resolves one
endpoint and refuses when cdp-toolkit's settings name another: the queued tabs may live there, and reap would call them
closed and forget them. Fleet clears `CDP_REQUIRE_LEASE` in child toolkit calls so that inspection cannot take
a lease and leave it behind. Strict mode can close abandoned tabs from `list_pages` or `list_leases`. Fleet
also sets `CDP_CLOSE_ON_EXIT=0` in these calls. A separate toolkit server can still close tabs it opened under
its own exit or strict-lease settings.

## Topic sort

`fleet browse topics` (#392) groups the human's own tabs, so it is the one browse command no desk, tick or park runs by
itself. Grouping a pinned tab unpins it, and `list_tab_groups` does not say which tabs are pinned before cdp-toolkit 3.13.0, so
the command asks the helper extension and groups nothing without an answer. An origin record or a live lease marks an
agent's tab. After a browser restart the target ids are new and old records match nothing, so a restored agent tab can be
sorted too; it is moved into a group, never closed.

## Relaunch lock

`$FLEET_STATE/browse/relaunch.lock/` is built aside with its owner file and renamed into place, so a reader never
sees a lock without an owner and only one taker wins. The holder re-probes the port first (another lane may have
just brought it back), runs `FLEET_BROWSER_RELAUNCH`, waits for the port and removes the lock. A lock older than
its TTL is renamed aside and taken over.

## Foreground jobs

`fleet browse fg -- CMD` takes `fg.lock`, finds the front tab, runs CMD and activates that tab again. `/json/list`
lists a tab an agent just opened in the background first, so the first entry is not the front tab (#111). fg asks
every page (16 at a time, none after 10 s; `FLEET_BROWSE_FRONT_PROBE=N` asks only the first N) for
`document.visibilityState` and `document.hasFocus()` over its page socket. It used to ask the first 20 and missed the
front tab behind more agent tabs than that (#387). In list order the first visible and focused page wins, else the first
visible one (the browser is not frontmost, or several windows), else the first page listed. Measured on a Chromium-based browser
with 172 tabs: the front tab answered visible and focused, every background tab hidden. The tests prove the restore
against a stub that lists a new background tab first.

## A hidden tab of the caller's own

`fleet browse wake-tab --target ID -- CMD` makes a hidden tab work without a click from the human. It takes only a tab
an agent opened that this lane holds: a cdp-toolkit lease or label with the lane's name, or the lane's reservation.
First the quiet way: focus emulation, held on one connection while CMD runs and turned off after. Only when the page
still says hidden is the tab activated, under `fg.lock`, for at most 5 s. A second process then puts the human's tab
and the front app back, so a crash or a kill can't skip that. It leaves things as they are only on proof that the human
went to another tab or app, and it looks for that proof inside the 5 s; a page that does not answer, a tab an agent
drives or a tab the work itself opened is no proof. When it can't be told yet (a busy Mac, a page that is busy just
then), it asks again until the 5 s are over, and only then puts the tab back. If the human opens the tab during the wait, CMD just runs. Keys typed while
the tab is in front would land in it, so it waits, outside the lock, for 2 s without keyboard or mouse input (`ioreg`,
macOS only; elsewhere it says so and does not wait), for at most 30 s, and looks once more right before it activates. When no way works CMD does not run and
the line names the failed step (exit 75; 77 for a tab that isn't the lane's). CMD never runs twice.
`--hold SECS` is the quiet way alone. The front way refuses what it could not undo:
no visible tab of the human's, a minimized or covered window, or no way to tell which tab the human sees (another agent's
focus emulation, or a page that does not answer). So it also refuses when the only visible tab in a window is one an agent
opened and the window has other tabs, and when every visible tab is an agent's: with covered windows that looks the same.
A human who goes to another window while the tab is in front finds it still selected in the window they left.
The lines of wake-tab itself start with `wake-tab: `, since CMD writes to stderr too.

## Lane tab reservations

Reserve a background, agent-created Chromium tab with `fleet browse tabs reserve TARGET`. Use the printed
ID with `fleet browse tabs reopen ID`. Reopen returns the existing target or creates a background tab at the
saved address with the same toolkit label. If a response is lost, reopening looks for the specific tab it
created. It can recover a lost navigation reply when that tab is already at the exact saved address.
A successful reopen that follows a redirect keeps the original saved address and leaves the tab open.
After independently confirming an unconfirmed creation left no tab, run
`fleet browse tabs reset ID --confirmed-absent` to retry with the saved address.
`fleet browse tabs release ID` discards the reservation and saved address and leaves the tab open.
`fleet browse tabs list` shows the lane's reservations and the last reason each open tab was kept.

A reservation outlasts a cdp-toolkit lease and prevents another lane from claiming the target through Fleet.
Claim, lease release and reap protect the target ID across browser endpoint spellings.
Use a background toolkit tab labelled with the lane name, or one for which the lane can prove a current lease.
Human-opened or explicitly kept tabs cannot be reserved. An existing reservation stays reusable after Fleet
releases its lease with the tab left open and records the toolkit's kept stamp.
Direct cdp-toolkit calls enforce their own leases. Reserve, reopen and release use the caller's `FLEET_NAME`
and the fleet roster.

`fleet tick` and `fleet browse tabs sweep` reconcile reservations. The idle timeout is
`FLEET_BROWSE_IDLE_SECS` (1800 seconds by default). Toolkit lease activity and an owner's repeated reserve or
reopen refresh the timer. Fleet never replaces the saved address with an unexpected navigation, and a
reserved tab seen at another address stays open.

**At the idle deadline Fleet closes a reserved tab only if nothing in it can be lost (#451).** It passes the
inspected document to `close_page` as `ifUntouched`. cdp-toolkit checks again inside that call and closes the tab only
if it opened it in the background, no tool that may change a page has run on it, and nobody has looked at it or
typed in it. The lane gets it back with `reopen`. Any other tab stays open, with the reason in `tabs list`,
until the lane closes it, and Fleet asks again after another idle period. That includes a tab that was
navigated or ran a script, a tab whose lease was released with `close:false`, and a reopened tab, because reopening
navigates it. A tab that shows the result of a form stays open too, because its address alone can't bring that
back. Fleet runs no script in the page, because that would count as use. It parks only with cdp-toolkit 3.15.0 or
later. If the toolkit is older, missing, failing or slow, the tab stays open and `tabs list` says which.

A lease release for a reserved tab waits up to 30 seconds for a running sweep. If the browse state is still busy
then, the lease is kept and the command fails, so the lane can run it again.

Use that the toolkit doesn't see can't protect a tab: an older cdp-toolkit process, one with another
`CDP_ARTIFACT_DIR`, another debugger client, or another tab of the same site that changes this one. An older
process that drives a tab doesn't delete the proof that the tab is unused, so restart the desks and lanes
after the toolkit is updated.

A reservation belongs to a stable lane ID in the fleet roster. Reopening, resuming, restoring,
moving to another CLI and restarting a desk keep the ID even when they start a new session.
Stopping a lane keeps the target reserved and the address saved so the lane can continue with the
same tab. If the toolkit server that opened the tab ends with the lane, it closes the tab by default
(`CDP_CLOSE_ON_EXIT=0` turns that off, and it must be in the environment of the toolkit server that opens the tab),
and `reopen` opens the saved address once the tab counts as gone: two `fleet tick` sweeps at least 60 seconds apart
both omitted it, or the browser restarted. Until then `reopen` refuses and says it is waiting.
A parked or stopped lane keeps its reservations while its goal can resume or its state is unknown.
Forgetting the lane, launching a different job under its name, or confirming the lane or goal has
ended releases the reservation on sweep. The tab stays open. The reap queue protects targets that
were previously reserved, including when a listing omits them.
A reservation from before lane IDs follows the first continuation only if it matches the old
roster session. Lease release and reap also protect exact matches to a pending tab reopen's marker
across endpoint spellings.

A tab that the on-demand browser session opened for another lane's job (`fleet browser-job`, #483) can go to that
lane. While the job runs, the session runs `fleet browser-job tab ID LEASE`. Fleet checks that the session opened the
tab and holds it, writes a reservation for the lane that asked, and then gives the lease back with the tab left open.
The lane gets the reservation ID with its result and uses `fleet browse tabs reopen ID`. A parked lane keeps it. If
the lane is gone or its name was reused, the command is refused and the tab stays with the session. `fleet stop` and
`fleet park` of the session are refused while the command runs, and they finish a handover that was killed halfway. If
the session's toolkit server exits some other way between the two steps, for example because its pane was closed by
hand, it can close the tab. The lane still has the reservation, and reopen loads the saved address again.

With browser jobs on, `fleet tick` prints one line with the number of agent tabs that nobody uses any more. It reads
records and the tab list, and closes nothing. With browser jobs
off and no BROWSE desk, nothing counts or reaps leftover agent tabs. The session's prompt tells it to run the handover
command; no code forces it to. A job requested before the command existed has no lane ID saved, so its tab cannot be handed over.

Fleet keeps a target reserved until two `fleet tick` sweeps at least 60 seconds apart omit it from
healthy listings of the same browser instance, or the browser is verified to have restarted.
Manual sweeps and reopen listings do not count toward the two ticks.
The private reservation ledger under `$FLEET_STATE/browse/` is mode `0600` and stores the full address,
including query parameters and fragments. Fleet sends addresses to the pinned toolkit over stdio.
The tab listing omits the address.

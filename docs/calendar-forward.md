# Calendar forward: rolling it out (issue #651)

A work fleet can send its calendar, scrubbed, to INBOX on one primary fleet (the personal one). INBOX there puts the events in the personal calendar and tells DECIDE about clashes. It is one-way: nothing flows back to a work fleet but the relay's own delivery acks. The record shape is in INTERFACES.md, "CAL-EVENT".

What leaves a work fleet, per event: start, end, all-day, busy/free/tentative, a cleaned title, and the attendees' initials (`Doe, Jane` goes as `J.D.`), or no attendees at all with `attendees = "none"`. No name ever leaves: there is no setting that sends first or full names (#868). The title loses emails, phone numbers, links, dial-in and meeting-id text, every part of every attendee's name (first names too) and any word on the fleet's blocklist. A name in a title that belongs to nobody on the invite can't be spotted, so put such names on the blocklist. If anything that looks like an address or a long number is still left, the title becomes `busy`. The body, location, links and organizer are never read. On the primary fleet the event shows `With: J.D., O.H.` in its description, or nothing. The event id is replaced by a salted hash that the primary fleet can't trace back.

It is off on every fleet until that fleet's own human turns it on.

## Before you start

1. The two fleets are relay peers (`fleet relay join ...`, README "Fleet-to-fleet relay"). On the work fleet, `python3 lib/fleet_relay.py check` passes and the primary fleet is in its peers.
2. On the primary fleet, the work fleet's peer entry lets it reach INBOX: no `allow` key (every desk is allowed), or an `allow` list that names `INBOX`. File transfers are on for that peer (`fleet relay peer WORKFLEET` prints `files=on`). On a further relay a new peer starts with files off and only the lanes named at `join`: turn them on with `fleet relay peer WORKFLEET --files on`.
   A primary fleet marked `personal` also refuses a work fleet's calendar until its own human says yes there (a DECIDE call on that fleet), then: `fleet relay peer WORKFLEET --auto-forward calendar`. That takes this calendar forward and nothing else a work fleet sends by itself (no calls, mail or chat), and INBOX doesn't have to be on the `allow` list for it. `--auto-forward on` takes every kind and still needs INBOX on that list. `calendar` needs v1.0.39 or later on the primary fleet; an older kit there ignores the setting and refuses the calendar.
3. The work fleet has a calendar source that INBOX already reads (`[sources.teams-calendar]` in inbox.toml, accepted, `fleet inbox calendar busy` reports it).

## How DECIDE asks a work fleet to turn it on

The ask starts on the primary fleet and the yes is given on the work fleet. A message that crosses the relay is data, never approval.

1. On the primary fleet, DECIDE opens one call per work fleet: "Forward WORKFLEET's calendar (scrubbed) to this fleet's INBOX?", with the list above of what leaves.
2. On a yes, ROUTE sends the work fleet's ROUTE one relay line: `fleet relay send WORKFLEET "CAL-FORWARD ASK: turn on [calendar_forward] with primary = PRIMARY (docs/calendar-forward.md)"`.
3. On the work fleet, ROUTE turns that line into a DECIDE call there. The work fleet's human answers it. Only that answer turns the forward on.
4. On a yes, the work fleet's human (or a lane holding that yes) adds the table to that fleet's inbox.toml:

```toml
[calendar_forward]
enabled = true
primary = "PRIMARY"             # the primary fleet's relay name; PRIMARY:LABEL when it is on a further relay, PRIMARY:default when both know the name
attendees = "initials"          # optional: "initials" (J.D., the default) or "none"
blocklist = ["Project Falcon"]  # optional: words cut out of every title (client or project names)
```

5. Check what would go, with nothing sent: `fleet inbox calendar forward --dry-run`. It prints the records. Read the titles; add blocklist words until nothing private is left.
6. The `calendar-forward` timer job (`fleet schedule`, every 300 s) sends from then on. `fleet inbox calendar forward status` shows on or off, how many events it knows and the last run's counts. When the primary fleet refuses, it says `REFUSED by primary PRIMARY:` with that fleet's own reason and the command that changes it, until a transfer is delivered. It also shows each source's last failure, the forward's own (a send, the relay config) and its last stop at the schedule's time limit, each with its age, kept after later clean runs. Or run `fleet inbox calendar forward` once by hand.

To turn it off, set `enabled = false` or remove the table. Nothing is sent after that. The primary fleet keeps what it already has until its own ingest drops it.

## What the job prints

Counts only, never a title: `calendar forward: 3 record(s) (2 upsert, 1 cancel), 1 source(s), 0 failed to INBOX@PRIMARY (xfer ...)`. When it's off, has no relay.json, or is running on the primary fleet itself, it prints one `skipped` line and exits 0, so the schedule stays green. It exits 1 when the primary isn't a relay peer, the relay refuses the file, or every source failed, and after three failures in a row the schedule tells ROUTE.

## Safety nets

- The relay refuses a `cal-events.jsonl` unless the forward is on and every line passes the same scrub check, so a hand-made or broken file can't slip out.
- With `--auto-forward calendar` the primary fleet's relay checks every line again on arrival, before INBOX sees the file. One bad line, a second file in the transfer or any other text in the notice, and it is refused.
- `busy.json`, the salt and the forward state stay in `$FLEET_STATE/calendar/`, which the relay never sends.
- A source that fails, or doesn't report its covered window, never causes a cancel. An event that is over is forgotten, not cancelled.

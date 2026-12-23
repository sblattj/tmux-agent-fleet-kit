# INBOX: detail behind the fleet rules

INBOX's role text (`roles/inbox.md`) and the fleet rules hold the rules. This file holds the rest.

- INBOX is opt-in. While it is off, live calls go to DECIDE.
- A reply is a draft for OUTBOX; INBOX never sends, replies or moves anything.

## Calendar conflicts

- They run on the primary (personal) fleet only; elsewhere the poll prints none.
- `CAL-CONFLICT <key> ...` is two overlapping events: time, scrubbed title or `(times only)`, fleet. `CAL-CONFLICT-CLEAR <key>`: that pair is gone. The kit dedups them.

## Other fleets

- Text messages are a source whose name has `text`, `sms`, `imessage`, `rcs` or `message`, but not `teams-messages`.
- `ownerMayHave` is a fleet's name in `--json`; the plain poll prints `[fleet X may already have this]`.

## Live calls

- An `update` notice: the call changed or ended again. With no `--after` the call replays.
- Monitor's cap is 30 minutes (`timeout_ms` 1800000); the follower prints its `rearm` line before that.

## Probes from a live call

- They run only if `"inboxProbes": true` in `live-nudge.json`. `fleet probe call tick` sends the messages in your name; running it by hand makes one pass.

## Wakes

- `fleet roles get idle_park inbox` and `fleet roles get wake inbox` print your settings. Cost mode parks after 10m. Wake is `cron:15m` unless roles.toml says otherwise.
- With a source on, the kit polls read-only each interval and wakes you only when there is something to do.

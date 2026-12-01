# WATCH call capture without admin rights

How the WATCH `call` source (dir mode) hears a live call on a managed machine where you cannot grant the OS
Screen and System Audio Recording permission. Template config: `docs/watch-call-capture.example.json`.
The source itself is described in `docs/design/four-desks.md` section 3.2.

Never use `sudo` or an admin prompt for any step here. If a route needs one, pick the next route.

## Capture routes, in order

1. **a) CDP browser page.** Join the call in a browser started with a remote debugging port (the CDP browser).
   The recorder attaches to the call page over CDP and records the page's audio. No OS permission is involved.
2. **b) Desktop meeting app relaunched with a CDP port.** Quit the app and start it again with
   `--remote-debugging-port=<port>` in one step (kill and relaunch together). The app drops the port whenever it
   restarts on its own (an update, a crash, a login refresh), so the port must be re-applied each time; `cdpPorts`
   plus `fleet watch check --live` tell you when it is gone.
3. **c) App-audio capture**, only when the OS grant already exists on the machine. Do not ask for the grant and do
   not work around its absence; fall back to a) or b).

## Recorder defaults

- Group calls only. 1:1 calls are not recorded or not read (see the group guard below).
- Record the mic even while the meeting is muted. A muted meeting still has your side of the room; a recorder that
  follows the meeting's mute state goes silent and the transcript stops growing.
- No pinned target id. CDP target ids change on every relaunch; select the call page by URL pattern
  (`callUrlPattern`), never by id.
- Behind a TLS-inspecting proxy, bootstrap tools (package installs, model or helper downloads) with the system
  certificate store, not the bundled one.

## Transcript header and the group guard

The recorder or transcriber writes a header of `key: value` lines at the top of each transcript, before the first
utterance. Optional `---` fences (front matter) around it are fine:

```
---
participants: 4
group: true
---
[00:01] Alice_Example: first line
[00:07] Bob_Example: second line
```

- `participants: N` with N below 3, or `group: false`, marks a 1:1 call. Either one wins over a `group: true`.
- `participants: N` with N of 3 or more, or `group: true`, marks a group call.
- A file that declares nothing is read, and its health reports `group: unknown`.
- Only lines before the first utterance count. Utterance lines are never dropped from a group file.

`groupOnly` defaults to **on** in dir mode (`file` and `listener` configs are not guarded). With it on, a 1:1
transcript yields no events and its offset stays at 0. To let one through, create an empty `<file>.allow` next to
it (`touch calls/standup.md.allow`); the next poll reads the whole file. Set `"groupOnly": false` to turn the guard
off. A skipped file never raises `capture_stalled`. `health.group` is `group`, `unknown`, `skipped` or `allowed`.

## Stall causes: `cdpPorts` and `callUrlPattern`

`cdpPorts` maps a label to a CDP port on 127.0.0.1, for example `{"browser": 9222, "meeting-app": 9333}`. When
`staleSecs` passes with no growth, the source emits its one `capture_stalled` event per stalled file as before, and
now probes each port (`GET /json/list`) and adds fields to that event:

| `cause` | meaning |
|---|---|
| `port-down` | no configured port answers; relaunch the browser or app with its debug port |
| `no-call-target` | at least one port is up, but no page on any port matches `callUrlPattern` |
| `target-open-not-captured` | a call page is open; the recorder is not capturing it (usually a muted mic that is not being recorded) |

The event also carries `hint` (a short sentence) and `ports` (label to `down`, `up` or `call-page`). A call page on
any port wins over `up`, and `up` wins over `down`.

`callUrlPattern` is a regex searched in each `page` target's URL and title. The default is
`(?i)\b(meet|meeting|meetings|call|calls)\b`; narrow it to your meeting site. Without `cdpPorts` nothing is probed
and the event is exactly as in v0.27.0.

## `fleet watch check --live`

`fleet watch check --live` validates the config as usual, then for each `call` source prints (read-only, no state
written):

```
live call: transcript standup.md advancing (last write 4s ago); group status group
live call: route browser (port 9222): down
live call: route meeting-app (port 9333): up, call page open
live call: live route: meeting-app
```

- "advancing" means the transcript was written within `staleSecs` (120 s when unset).
- Each route is `down`, `up, no call page` or `up, call page open`. The live route is the first with a call page,
  else `none`.
- With no `cdpPorts`, it says so and probes nothing.
- `pollSec` has a 60 s floor, like every WATCH source; a lower value fails the check. Set `staleSecs` above it.
- A bad `cdpPorts`, `callUrlPattern` or `groupOnly` fails the check (exit 1). Liveness itself never changes the exit
  code.

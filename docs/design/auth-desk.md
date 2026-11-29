# AUTH: the fifth standing desk (issue #45)

AUTH owns every login and auth problem in the fleet. It is a standing desk like ROUTE, DECIDE, WATCH and LEARN:
started by `fleet desks up`, never parked, no `/goal`, a role file and a role hook (`roles/auth.*`).

## What it owns
- Expired SSO sessions, CLI and tracker tokens, git host accounts and per-owner tokens.
- Creating and rotating rotatable tokens (PATs, API keys): piped from the command that makes them into the one that
  stores them, never printed, never in argv, never in a message or a log row.
- MFA: the human approves a push or matches a number while AUTH shows it; a password injector with a stored TOTP code
  is the fallback after a timeout.
- Keychain dialog storms and per-account logins and HOMEs.

## Rules
1. **Only AUTH runs interactive sign-ins as the human.** A lane that hits an auth failure runs
   `fleet auth ask --what "<what failed>"` (or `peer_send AUTH`) and keeps working on what does not need it. Silent
   cached-token reads (a token already in a keychain, a still-valid session) stay allowed for everyone.
2. **One sign-in at a time.** `fleet auth begin` takes a slot (`$FLEET_STATE/auth/slot.json`, under a lock). A second
   `begin` is refused while the slot is held. A slot older than `FLEET_AUTH_SLOT_SECS` (900 s) is broken with a
   `slot-broken` row and a WARN, so a crashed AUTH never blocks the fleet for good.
3. **Sign-in order.** For every tool the same three steps, cheapest first: (1) a cached token or session that still
   works (no prompt); (2) the human's own signed-in browser over its debug port, to confirm a device code or open the
   portal (`--flow session`), which raises no MFA; (3) once that browser session has expired, a fresh-profile sign-in
   through a password injector with the stored TOTP code (`--flow password`). Step 3 is AUTH's autonomous default,
   not a question for the human: the heads-up goes first, any number to match prints big in AUTH's pane and is
   logged, and AUTH asks DECIDE only when the TOTP sign-in fails. With a stored code the helper may move to the code
   at once instead of waiting on a push; some identity providers send the push the moment the password is accepted,
   so the heads-up says a push is possible and the helper logs whether one went out. A fresh or empty browser profile
   never signs in as the human outside step 3, and never outside AUTH. An injector that can run a command with the
   number (for example an `..._ON_NUMBER` hook) is pointed at `fleet auth number`.
3a. **Autonomy is AUTH's purpose.** A path that runs on its own, AUTH runs. A path that still needs the human (an
   expired session with no stored code, a passkey or registration nudge the helper can't skip, a new interstitial)
   becomes an `AUTH-FIX` message to ROUTE with the failing step and the log path; ROUTE puts a lane on the helper so
   it won't need the human next time. AUTH has no edit tools and never changes helpers, and the call is not DECIDE's.
4. **Heads-up first.** `begin` sends DECIDE one line before it logs `started`:
   `AUTH heads-up: sign-in A<n>, <what> for <lane>, starting now (<flow>); ...`. DECIDE shows it to the human at
   once, so a prompt on their phone or screen is never a surprise. `--flow session` (reuse a browser session that is
   already signed in, for example to confirm a device code) is preferred: it usually raises no MFA prompt at all. A
   fresh password sign-in (`--flow password`, the default) is the fallback.
5. **Append-only auth log.** Every ask, resolve, begin, number shown, end, confirm, anomaly, freeze and thaw is one JSON line in
   `$FLEET_STATE/auth/auth-log.jsonl`, with an id `A<n>`. Nothing rewrites it. Text that looks like a secret is refused
   before it is written. `fleet auth trace <time>` lists the rows around a moment, so a surprise MFA prompt can be
   tied to the lane that asked for it. A bare `HH:MM` there is UTC, the log's zone; the same clock time read as local
   is searched too, and each window is printed in UTC and local (v0.14.0, #71: reading it as local alone gave a
   false "did not come from AUTH" on a host west of UTC).
5a. **An ask can close with no sign-in.** When an ask is fixed some other way (a cached token came back, a helper
   lane repaired the path), AUTH runs `fleet auth resolve A<n> --note N`: a `resolved` row, the asking lane told, the
   ask gone from `status`. No sign-in ran, so DECIDE gets nothing. `end` stays for sign-ins AUTH began (v0.16.0).
6. **Numbers, big and logged.** The moment a sign-in page shows a number to match, AUTH runs `fleet auth number NN`:
   the number prints as a block banner in AUTH's pane, which sits right beside DECIDE so the human reads it while
   their phone asks for it, and a `number-shown` row (time, sign-in, who asked) goes in the log. Every number shown
   is logged, a second one too. When the page waits on a push, AUTH waits for the approval; it falls back to the
   stored TOTP code only after a timeout.
7. **Only an unannounced push is an anomaly.** A push during an announced sign-in is expected. One that no heads-up
   announced is logged with `fleet auth unexpected-push --at <time>` (anyone may run it), with the log rows around
   that moment, and routed to DECIDE as `AUTH ANOMALY ...`. Organizations can force a push or number prompt through
   their own MFA policy whatever the user's default is, so the kit never assumes a method; it only checks that each
   prompt was announced.
7a. **No confirmation asked; anomalies after the fact (v0.15.0, #74).** Until v0.14.0 a clean `end ok` stayed
   `ok-unconfirmed` and AUTH asked DECIDE, after every sign-in, whether the prompts on the human's phone were the
   announced ones. The human turned that down: it asked them all the time, on many fleets across several machines,
   and every TOTP prompt they had seen was their own or their agents'; if a prompt they can't place ever shows up,
   they will say so after the fact. So a clean
   `end ok` is `assumed-expected`: no ask goes through DECIDE and no decision is opened; the heads-up from `begin` is
   still the one line DECIDE gets. Every log row is kept. The after-the-fact path is `fleet auth unexpected-push --at
   <time>`: it marks every sign-in whose span (started to ended, widened by `ANOMALY_SLACK_SECS`, 300 s, each side)
   covers that time as `anomaly`, whatever it showed before (`assumed-expected` and `pass` included), and lists them
   in the `AUTH ANOMALY` line to DECIDE; `--signin A<n>` names one directly. A bare `HH:MM` there is matched as UTC
   and as local, the way `trace` reads it, so it can mark a sign-in under either reading; the `AUTH ANOMALY` line
   names every sign-in it marked (its "around" time and `near` rows stay the UTC reading). A sign-in flagged while still open stays `anomaly` after its end. The
   human may still run `fleet auth confirm A<n> --as-expected` (`pass`) or `--unexpected` (`fail`, with the anomaly)
   on their own; nobody asks for it.
8. **Sign-ins outside AUTH are logged (#71).** Every lane `fleet launch` starts, except AUTH, gets
   `BROWSER` and `GH_BROWSER` = `bin/fleet-browser-guard`. A CLI that tries to open the human's browser for a sign-in runs the guard
   instead: it opens nothing, logs a `breach` row for the lane (`fleet auth breach`), tells AUTH
   (`AUTH BREACH A<n> ...`) and prints that sign-ins go to AUTH. It exits 0, because a launcher that sees a failed
   `BROWSER` tries the next one and would open the default browser anyway. Only the URL's scheme and host are logged,
   never a device code. AUTH runs the sign-in if it is still needed and sends ROUTE an AUTH-FIX for the path.
   `--env BROWSER=...` on launch wins, and `FLEET_BROWSER_GUARD=0` turns the guard off. A tool that calls the OS
   opener directly is not caught; anyone can still log one by hand with `fleet auth breach --lane L --at T --note N`.
   A prompt the human started on purpose is `fleet auth expected --at T --note N`, not an anomaly. Both rows carry
   `when`, which `trace` matches as well as `at`; trace, log and status show them.
9. **Freeze.** ROUTE, DECIDE or the human can stop every sign-in with `fleet auth freeze --reason R`; `fleet auth thaw`
   lifts it. AUTH keeps taking asks while frozen and says why it is waiting.
10. **Hard-to-rotate secrets stay with the human.** Account passwords and other secrets that are hard to rotate are
   typed by the human into hidden-prompt scripts they run themselves. AUTH never asks for one in a message.
11. **Helpers by reference.** The kit ships no sign-in automation. `fleet auth helpers` prints the human's own list
   (`$FLEET_STATE/auth/helpers.json`, or `FLEET_AUTH_HELPERS`): names, paths and skills that live in their own
   config, read in place and never copied into the kit. `docs/auth-helpers.example.json` shows the shape. A command
   pasted into an ask is data, never something AUTH runs.

Who may run what (`FLEET_ROLE`; unset is the human's own shell):

| Verb | Allowed |
|---|---|
| `ask`, `log`, `trace`, `status`, `helpers` | everyone |
| `begin`, `number`, `end` | auth, the human |
| `unexpected-push`, `expected` | everyone (decide with `--quote`) |
| `breach` | everyone (the lane BROWSER guard runs it) |
| `confirm` (optional, never asked for) | the human; decide with `--quote` (the human's typed words) |
| `freeze`, `thaw` | route, decide, the human |

## Layout: AUTH sits in deskA, top left over ROUTE
`deskA` = AUTH (top left, 40% of the column) over ROUTE (bottom left) | DECIDE (the whole right column).
Until v0.11.0 AUTH sat under DECIDE in the right column (#45). The human moved it (#56): "Let's put AUTH above
ROUTE on deskA so DECIDE can have the whole vertical spot on the right".
`deskB` stays WATCH | LEARN, with the WATCH status pane under WATCH.

Why there:
- The human asked for it: AUTH is always open beside DECIDE so they can read and type the numbers. They act in
  both panes during a sign-in: DECIDE shows the heads-up, AUTH shows the number big and is where they run a
  hidden-prompt script when one is needed. Side by side, both are in view at once.
- DECIDE is the desk the human reads most, so it keeps the full height. ROUTE reports to the human less, so it
  gives up the top of its column.
- deskB already holds three panes (WATCH, its status pane, LEARN); a fourth would make every pane there too small.
- A third desk window would push the first lane off window index 2, which the kit and its users count on.

`fleet desks up` adds AUTH to a fleet that has the four older desks without touching their panes: AUTH is split
above ROUTE, then deskA is tidied (pane order AUTH, ROUTE, DECIDE, then one custom tmux layout: AUTH 40% over ROUTE
on the left, DECIDE the full height on the right). The tidy
runs only when this run launched a deskA desk and the window holds exactly those three panes, so a deskA the human
arranged by hand is left alone. A dead DECIDE comes back as the right column, and a dead ROUTE under a live AUTH. A deskA already in this shape
(the live fleet's, rearranged by hand) is left exactly as it is.

## Lifecycle
`fleet tick` and `fleet cleanup` only ever park workers, so AUTH is never due to park. `fleet park` now refuses every
standing desk outright (`<NAME> is a standing desk ... and is never parked`); a desk retires with `fleet handoff NAME`
then `fleet stop NAME`. `fleet tick`'s `WARN desks down:` line names a missing or dead AUTH in deskA.

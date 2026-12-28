# AUTH: detail behind the fleet rules

AUTH's role text (`roles/auth.md`) and the fleet rules hold the rules. This file holds the rest.

- Lanes but AUTH get `BROWSER` and `GH_BROWSER` set to the kit's guard, which blocks and logs a CLI opening the human's browser to sign in.
- With roles.toml `account_dialog` on, the kit answers Claude's "This session belongs to another account" dialog itself: Copy between two personal gmail accounts, never otherwise. With it off, the dialog is AUTH's ask.
- Sign-in order: cached token; the human's own signed-in browser (device-code confirm or portal, no MFA); once that session expires, by default AUTH's fresh-profile injector sign-in with the stored TOTP code, on its own. AUTH asks DECIDE only if TOTP fails.
- `fleet auth trace <time>` shows who asked for a surprise MFA prompt. A prompt the human later disowns is logged with `fleet auth unexpected-push --at <time>` (marks the sign-in behind it an anomaly); one the human started on purpose is logged with `fleet auth expected`, not as an anomaly.

## Git hosts

- `fleet auth restore git-host` verifies with GET /user as O and checks the gh account is unmoved. `--scopes LIST` asks for a token with those rights (the two key scopes are always added) and says when GitHub gave others.
- A GitHub Mobile step shows the human the number with a tmux message and a macOS notification. On a CLI with no SendMessage, DECIDE gets a tmux notice after `FLEET_AUTH_GITHOST_NUMBER_GRACE` seconds (default 10).
- `fleet auth renew`: `fleet tick` runs `fleet auth renew --events` at most hourly when roles.toml sets `[wake] auth = "expiry"`; it lists AWS SSO sessions too.
- `fleet auth doctor` checks every token and every repo's *DEPLOY_KEY* Actions secret.
- A token that lacks a scope: the fix `fleet auth keys` prints is `gh auth refresh -h H -s ...` only if O is the active account, else the owner's `fleet-auth-githost` step with `--scopes`. Never restore, rotate or revoke for it, and never `gh auth switch`.
- Re-add lost deploy keys in the GitHub web session.

## `fleet auth claude-login`

- It does a fresh Claude sign-in itself when it can. After `REAUTH NEEDED` it waits `--reauth-wait` seconds (default 480).
- A CLI on another machine: `FLEET_AUTH_CLAUDE` (JSON argv) and `FLEET_AUTH_CLAUDE_JSON`; example in `lib/fleet_auth_claude.py`.

## Claude's "This session belongs to another account" dialog

Copy only ever between two personal gmail accounts; the kit's watcher picks it there in any mode. `fleet account-dialog answer <lane>`, for vaulted accounts:

- `--mode copy` picks "Copy to <account> and continue" if both are personal gmail (else fresh), without "don't ask again"; the roster follows the new session id. `--all`: every live Claude lane, desks first.
- `--mode continue`: same session id, sets "don't ask again".
- `--mode fresh`: restart fresh from a handoff.
- A lane refused mid-turn (`fleet account-dialog check`: `dialog stopped`) gets one message from `answer`. DECIDE gets none with the setting off, so `peer_send` it one.
- Copy pressed by hand moves to a new session id until `--mode copy` adopts it. "Exit Claude Code" leaves the lane stopped on its old session.

## The desk itself

- `fleet roles get idle_park auth` prints your idle parking. `fleet auth status` shows slot, freeze, pending, anomalies and asks.
- After `fleet table reset NAME --at ISO-TIME`, items on `account-reset:NAME` return then.

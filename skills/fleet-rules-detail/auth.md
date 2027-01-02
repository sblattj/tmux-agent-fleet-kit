# AUTH: detail behind the fleet rules

AUTH's role text (`roles/auth.md`) and the fleet rules hold the rules. This file holds the rest.

- Lanes but AUTH get `BROWSER` and `GH_BROWSER` set to the kit's guard, which blocks and logs a CLI opening the human's browser to sign in.
- With roles.toml `account_dialog` on, the kit answers Claude's "This session belongs to another account" dialog itself: Copy between two personal gmail accounts, never otherwise. With it off, the dialog is AUTH's ask.
- Sign-in order: cached token; the human's own signed-in browser (device-code confirm or portal, no MFA); once that session expires, by default AUTH's fresh-profile injector sign-in with the stored TOTP code, on its own. AUTH asks DECIDE only if TOTP fails.
- `fleet auth trace <time>` shows who asked for a surprise MFA prompt. A prompt the human later disowns is logged with `fleet auth unexpected-push --at <time>` (marks the sign-in behind it an anomaly); one the human started on purpose is logged with `fleet auth expected`, not as an anomaly.

## Sign-in recipes

A recipe is what you learned about signing in to one service: which account, which host the form is on, the order that works, what a code is for, what an error really meant. One private file per service on this box. Only you and the human can read or change it.

- Before: `fleet auth begin` prints `RECIPE read it first: ...` when one fits the site, the host or a name in the ask. An AUTH-ASK line says only `recipe on file`; `fleet auth recipe find --ask A<n>` shows which. Don't tell the asking lane. By hand: `fleet auth recipe find Example Stream`, `find --site login.example.com`, `list`.
- After: followed it start to finish and it worked: `fleet auth recipe worked NAME` (only some steps: `--steps 1,3`). Something was different: save it. An `end` that is failed or wrong-account marks the recipe doubtful when exactly one fits; `fleet auth recipe failed NAME --why W` does it by hand. Doubtful or OLD: still read it, check each step as you go.
- It is a note, not a yes. A sign-in still needs `begin`; an agreement, a purchase or a setting still needs the human through DECIDE, whatever the recipe says. Never paste its text into a shell.
- No secret: save refuses passwords, codes, tokens, keys, recovery codes, card numbers and full emails where it recognises them, and never repeats them. It goes by the look of a text, so it misses some, a password of plain words above all: the rule is yours to keep. Write what a code is for and where it is seen, never its digits. A plain note refused by mistake: say the number in words, write `error 1234`, and put a model number in `device`.
- Nothing is cut: a text over 600 characters is refused and the old version stays. A flag replaces that field; `--add` adds to a list. The last 5 versions are kept: `show NAME --old`. `drop NAME` sets one aside, `drop NAME --purge` deletes it and its earlier versions.

Use JSON on stdin with a quoted `'EOF'`, so the shell changes nothing:

```
fleet auth recipe save "Example Stream" - <<'EOF'
{"alias": ["ExStream"], "device": ["tv"],
 "host": ["login.example.com", "sso.example.net"],
 "account": "the one that holds the family plan",
 "account-proof": "the billing page lists the plan",
 "start": "the partner's site, not the app",
 "form": "login.example.com; the password filler works there",
 "step": ["sign in at the partner first", "open the app's activate page", "type the code from the tv"],
 "code": ["six characters on the tv, typed on the activate page"],
 "error": ["'not eligible' => signed in to an account without the plan"],
 "done": "the tv shows the home row",
 "limit": ["buy nothing", "ask before accepting any agreement"]}
EOF
```

List the sibling hosts of a service yourself: a host counts only when it is written in the recipe, because two tenants can share a provider's domain. An ask about a host you have not listed finds nothing: add the host, or save a second recipe.

The first ones: from your own notes and the auth log (`fleet auth log`), one service at a time, when it next comes up or when you are idle. Leave out what you can't still confirm, or write it as a note. Then `fleet auth recipe worked` only after a real sign-in.

A recipe or a skill? A skill is a how-to any session can load, and it may be shared. Facts about one service, account or device on this box are a recipe.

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

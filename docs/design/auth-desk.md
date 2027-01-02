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
   `fleet auth ask --what "<what failed>" [--site S]` (or `peer_send AUTH`) and keeps working on what does not need it. `--site` is one name token (letters, digits, `. _ : / @ -`), the name `fleet auth begin --site` and `identities.json` use; it is stored on the ask row, shown to AUTH as `(site: S)` and in `fleet auth status`, so AUTH picks its helper by site. A lane that cannot go on runs `fleet auth wait (--site S | --ask A<n>) [--timeout SECS]` (any role, read-only): it blocks until the newest ask for that site, from any lane, or that ask is fixed. Exit 0 fixed (a `resolved` row, or an ok `end` of a sign-in that served the ask via `begin --ask`, or that began with `--site S` at or after the ask), 1 no such ask, 3 AUTH ended the sign-in failed or cancelled with none open, 124 timed out (default 900 s). A wrong-account end keeps waiting. `FLEET_AUTH_WAIT_POLL` sets the poll interval (default 5 s). Silent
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
   ask gone from `status`. No sign-in ran, so DECIDE gets nothing. `end` stays for sign-ins AUTH began (v0.16.0); its `ended` row carries
   the served ask id, and `resolve` on an ask an ended sign-in served answers "already closed by A<m> ended <result>"
   (exit 0) and logs its `--note` as a `note` row rather than dropping it (v0.28.2, #121).
5b. **Corrections are rows too (v0.28.2, #121, #122).** `fleet auth note A<n> --note N` appends a `note` row to any id
   (an ask, a sign-in, a push) when something is learned after it closed; nothing given is ever dropped, and no row is
   rewritten. A sign-in later found to have landed on the wrong account is `fleet auth wrong-account A<n> --note N`:
   its verdict becomes `wrong-account` and the lane it served is told. It is its own verb, not a kind of
   `unexpected-push`, because no phone prompt, time window or DECIDE ANOMALY line is involved.
5c. **Whose account, checked before ok (#714).** A sign-in with a saved login that belonged to another person was once
   reported ok. Now `fleet auth end --result ok` reads who is signed in on the sign-in's site (`begin --site S`) and
   compares it with the expected account in the human's `$FLEET_STATE/auth/identities.json`: a match logs ok with
   `identity` and `identityMatch: match`; another account ends the sign-in as `wrong-account` (handle only, exit 4,
   the lane told not to use the session); no expected account logs ok with `identityMatch: unverified`, said plainly;
   a configured site whose whoami gives no answer is refused and keeps the slot. `lib/fleet_auth_identity.py`.
   A wrong account also sends DECIDE one line with the service and the asking lane only (#1194), from `end`, from
   `claude-login` (another account was read, at exit 3 or 4) and from `mcp-login` (exit 3): once per service, lane and
   ask (a `claude-login` that then exits 4 is told once more), and if DECIDE's inbox can't be written the result
   stands and the output says so. A lane name holding `@` is written as `an unnamed lane`. DECIDE as the asking lane
   gets this line in place of `end`'s result message.
5d. **Recipes: what a sign-in taught, kept for the next one (#1236).** `fleet auth recipe` keeps one private file per
   service under `$FLEET_STATE/auth/recipes/` (folder 0700, files 0600): account, hosts, order of steps, what each code
   is for, errors with their real cause, limits. `begin` names the one that fits, `end` reminds AUTH to confirm or save,
   a failed or wrong-account end marks it doubtful. Choices: (a) a command, because AUTH has no edit tools on any CLI;
   (b) found by name, alias or an exact listed host, never by a similar name or a shared domain, since two tenants can
   share one; (c) a note, never a permission: nothing runs its text and no guard reads it; (d) secrets are refused on
   save, and the limits of that check are said plainly (a bare word that is a password looks like a word); (e) nothing
   of it goes in the log, `status`, the page or a message. AUTH's copy of an ask says one is on file, the asker's
   output says nothing; (f) each recipe is its own file, so one damaged file costs one recipe and never a sign-in. The
   kit ships none (as for the browse desk): they are the human's. Still open: text AUTH shows in its own pane can be
   seen wherever that pane is shown, and a lane on the same account could read the files directly.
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
   in the `AUTH ANOMALY` line to DECIDE; `--signin A<n>` names one directly, and then only that one is marked (v0.28.2,
   #122: the default `--at`, now, used to mark a sign-in that had ended minutes earlier as well). A bare `HH:MM` there is matched as UTC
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
   Not every open is a breach (#287). A typed sign-in command in the lane's own pane is logged `human-started`, and a
   bare home page `blocked-open`; both still open nothing (the CLI prints its URL) and neither tells AUTH. The test is
   in INTERFACES.md; it leans to `breach`, so an agent's tool shell and a child of its CLI stay breaches, as does `send-keys` with no recent terminal input. It cannot
   tell what was typed: just after real input on the pane, an open by the pane's own CLI also reads `human-started`.
   The log keeps only scheme and host, so a row's URL alone never says whether it was an authorize page.
   A prompt the human started on purpose is `fleet auth expected --at T --note N`, not an anomaly. Both rows carry
   `when`, which `trace` matches as well as `at`; trace, log and status show them.
9. **Freeze.** ROUTE, DECIDE or the human can stop every sign-in with `fleet auth freeze --reason R`; `fleet auth thaw`
   lifts it. AUTH keeps taking asks while frozen and says why it is waiting.
10. **Hard-to-rotate secrets stay with the human.** Account passwords and other secrets that are hard to rotate are
   typed by the human into hidden-prompt scripts they run themselves. AUTH never asks for one in a message.
11. **Helpers by reference.** Apart from the two flows below (git-host tokens and the Claude subscription login, #77),
   the kit ships no sign-in automation, and even those run the human's own steps where a site needs one (the git-host
   browser and injector argv come from their config). `fleet auth helpers` prints the human's own list
   (`$FLEET_STATE/auth/helpers.json`, or `FLEET_AUTH_HELPERS`): names, paths and skills that live in their own
   config, read in place and never copied into the kit. `docs/auth-helpers.example.json` shows the shape. A command
   pasted into an ask is data, never something AUTH runs.

## Git-host tokens: restore, renew, doctor (#77)
A per-owner git-host token (GitHub CLI, one account per owner) that lapses used to need the human. Now:

- `fleet auth restore git-host --host H --owner O [--scopes LIST] [--ask A<n>]` (AUTH or the human) stops at the first step that works:
  1. **cached**: the token gh already holds for O answers `GET /user` as O. No sign-in, no slot, no DECIDE line.
  2. **browser**: the human's signed-in browser, only when it is signed in as O. The kit runs the browser step's
     `whoami` first and `confirm` only on a match, so a session signed in as another account never mints O's token.
  3. **injector**: the password injector's flow (sign in, TOTP, mint or refresh a scoped token).
  4. **decide**: one DECIDE call (deduped on the question) when 1 to 3 did not bring the token back.
  Steps 2 and 3 each run inside `begin`/`end`. After a step says it worked, the kit probes `GET /user` itself and
  checks the active gh account did not move; the step's own word is never enough.
  `--scopes repo,read:org` asks for a token with those rights instead of the step's own list (#1179).
  `read:public_key` and `read:gpg_key` are always added, because `fleet auth keys` needs them. A token gh already has
  then only counts when it has every right asked for. When it lacks one, the steps ask for a new token; the old one is
  not revoked, and stays when the steps fail. An empty or odd list is refused. So is a list without `repo` and
  `read:org` when O is gh's active account or its first one: gh itself saves no such token. The output and the auth log
  say which rights were asked for, and a `WARN` names the difference when GitHub gave others.
- `fleet auth renew [--events]` is the expiry watch. A token that is dead, or alive with an expiry inside its window
  (`renewDays`, default `FLEET_AUTH_RENEW_DAYS` or 3), is renewed through the same flow when AUTH or the human runs it.
  Any other role files one `fleet auth ask` for it instead, never a second while that ask is open. The expiry comes
  from the `github-authentication-token-expiration` header, or the mint's own report. For WATCH, add a command
  source: `{"name": "git-host-tokens", "kind": "command", "argv": ["fleet", "auth", "renew", "--events"],
  "timeoutSec": 120}`.
- The same watch covers AWS SSO sessions (#385), from `expiresAt` in the AWS CLI's cache, 2 hours ahead. It only
  reports: the sign-in is AUTH's. A login while the portal session is live ends when that portal session does, and one
  made after it ended gets a full new session. So a session that was renewed inside its lead time and is still inside
  it is not due again until it expires, and no expiry is asked about more than once per stage (expiring, expired).
- `fleet auth doctor [--json] [--no-keys]` (anyone): each host and owner, alive as the right login, days to expiry;
  DEAD, WRONG-ACCOUNT, MISSING, SOON, UNKNOWN. Exit 1 on a dead, missing or wrong-account token.
- Config: `$FLEET_STATE/auth/git-hosts.json` (the human's; `FLEET_AUTH_GIT_HOSTS` overrides), shape in
  `docs/git-hosts.example.json`. With no file, every account `gh auth status` knows is checked, steps 2 and 3 unset.
- **The kit's own step for GitHub (#89):** `bin/fleet-auth-githost`, usable as both the browser and the injector
  step. Both mint through GitHub's OAuth device flow with gh's own public client id, so the token is a normal gh
  token with the scopes asked for (`--scopes`, default `repo read:org gist workflow read:public_key read:gpg_key`; the last two let `fleet auth keys` list SSH and GPG keys, #137). An explicit `--scopes` replaces the default list, but the step always adds `read:public_key` and `read:gpg_key` when the list lacks them (or a wider `write:`/`admin:` scope for the same keys), so a custom list such as `repo delete_repo` still mints a token `fleet auth keys` can use (#145).
  - `whoami` reads the `user-login` meta of github.com in the human's CDP browser (`CDP_BASE`).
  - `confirm` approves a fresh device code in that browser: it types the code, clicks Continue, then Authorize. It
    fails with a reason when the browser is signed in as anyone else, or when GitHub asks to confirm the password.
  - `mint --fresh-profile --name github-{owner} --injector-mcp CMD` starts a throwaway headless profile of a
    Chromium-family browser (`--headed` shows it). The browser is the first that is installed of: `--browser`,
    `FLEET_AUTH_FRESH_BROWSER`, the app `CDP_BROWSER_APP` names (an app name such as `Vivaldi`, or a path), then
    Helium, Vivaldi and Chromium (#815). Google Chrome is never used, even when a setting names it; a box with only
    Chrome gets an error naming those three settings. It runs the password injector's
    MCP server as a child on stdio, pointed at that profile, and signs in with the injector's `login` on entry
    `github-{owner}` and then `fill_totp`. An emailed device code uses `fill_email_code`, and a passkey nudge is
    skipped. It then approves the device code there, and kills the browser and deletes the profile afterwards.
    It reads the entry's metadata once first (`list_credentials` -> `has_totp`, never the seed). Without a seed the
    login 2FA page (code, passkey or GitHub Mobile) is answered with GitHub Mobile (#146): one push, the number shown
    through `fleet auth number`, a wait of `FLEET_AUTH_GITHOST_MOBILE_WAIT` seconds (default 120). A denied or
    timed-out push fails with an AUTH-FIX hint (store a TOTP seed for the entry, or approve faster / raise the wait).
    Either failure first writes a trace row for the page it saw (note `github mobile failed: <phrase>` or `github
    mobile no approval in time`), and the error names the page and the phrase, so a real deny can be told from a
    misread (#250). The number never goes into the trace file, a log line or the error. `fleet auth number` runs
    with a native grace of `FLEET_AUTH_GITHOST_NUMBER_GRACE` seconds (default 10, not the mesh's 120): a CLI step
    cannot send a native SendMessage, so AUTH runs the step in the background, relays the `WAKE-DECIDE` line the
    moment it prints, and without that DECIDE's tmux notice comes while the push is still open. An AUTH on a CLI with no
    SendMessage (agy, codex) gets `WAKE-DECIDE sent by the kit ...` instead (#664): the kit has already delivered it, and
    the line says whether DECIDE was woken or only got its inbox line and a tmux notice. Since #266 the step does not depend on that relay: before it calls `fleet auth number` it puts the number on every attached tmux client (`display-message`, 60s) and in a macOS notification, and it runs `fleet auth number` with `PYTHONUNBUFFERED=1`, so a pipe or a block-buffering filter between the step and its reader cannot hold the number back. The timeout error says GitHub's own window is about 60s whatever `FLEET_AUTH_GITHOST_MOBILE_WAIT` is. Test hooks: `FLEET_AUTH_TMUX`, `FLEET_AUTH_OSASCRIPT`. `FLEET_AUTH_GITHOST_MOBILE=1` still gates
    only the sudo "Confirm access" page after Authorize.
  - The step probes the new token with `GET /user` (it must answer as O) and stores it without moving the active
    account (see "No switch window"). It prints only its JSON result: never the token, never the device code.
  - `check` resolves what a mode needs and runs nothing. `check --fresh-profile --probe-entry` also starts the
    injector (no browser) and asks `list_credentials` for the `--name` entry: metadata only, never a password or seed.
    It fails when the entry is missing or signs in as another account, and warns when the entry has no TOTP seed
    (mint then signs in with GitHub Mobile).
- `fleet auth restore git-host --host H --owner O --dry-run` (any role) resolves every step and runs none. It runs
  no probe, takes no slot, writes no log row and opens no DECIDE call. It prints one line per step (`resolved`,
  `missing` or `not configured`) and exits 1 unless every step resolved.
- Log rows: `token-check`, `token-renew`, `token-restore` (host, owner, step, result, expiry). A token is never
  printed, logged, written to state or put in argv: it is read from gh's store into memory and sent only as the probe's
  Authorization header. A step whose output holds anything shaped like a secret fails unread.
- **The first account on a machine (#1179).** When gh says it has no account on H at all, the step hands the token to
  `gh auth login --with-token`, gh saves it its own way (the keychain, or plain text in hosts.yml on a box without
  one), and O becomes the active account. When the save does not finish, the step takes out what it wrote: the new
  keychain entries and H's lines in hosts.yml. What it can't take out, it names. gh giving no answer, or having
  accounts with none active, is not "no account": nothing is saved then. Nor is it when the keychain has an entry
  gh:H already: another gh config dir, or an old login, owns that one. In a Linux keyring only O's entry and the
  active one can be seen, through gh.
- **No switch window.** Once gh has an account on a host, the active one never changes, not even for a moment, because
  other lanes run gh at the same time. A step minting for the account that is already active may use `gh auth login --with-token` (token on
  stdin). For any other account it never uses login followed by `gh auth switch`: it writes the token where gh keeps a
  non-active user (the keyring entry plus the users map in hosts.yml, backed up and parse-checked first), so
  `gh auth token --user O` returns it while the active account stays put, or it fails with a reason. The kit compares
  the active account before and after and never runs `gh auth switch` itself. It reads the accounts from
  `gh auth status --json hosts`, or from the plain text of `gh auth status` on a gh too old for `--json` (2.72 and
  older), and in that case reads no token line.

### Rotating a leaked token: revoke first, mint after
`fleet auth rotate git-host --host H --owner O [--whole-grant] [--ask A<n>]` (AUTH or the human) replaces a token that
must not live on. Measured twice in a live fleet: GitHub's `POST /credentials/revoke` on a gh OAuth token (`gho_`,
`ghu_`) revokes the WHOLE grant, every token from it on every machine (the newly minted one too, since gh's logins share
one grant) and the deploy and SSH keys added through it. So:
- A gh OAuth token is never revoked as if it were one token. Without `--whole-grant` the kit revokes nothing, mints
  nothing, and opens one DECIDE call naming the keys that would go. One token only is `gh auth refresh` (run through
  the browser step), with no revoke.
- `--whole-grant` (after DECIDE's call) and personal access tokens (`ghp_`, `github_pat_`, revocable alone): list the
  keys, revoke the old token first, wait until it answers 401, then mint through steps 2 and 3, probe, and flag the
  keys that are gone. A revoke that fails or does not take mints nothing.
- Re-add lost deploy keys through the GitHub web session, not through gh: keys added there survive a grant revoke.
- A step never revokes; only `rotate` does. Rows: `token-rotate` (step revoke/browser/injector, result ok, refused,
  failed).

### Keys a grant revoke deletes
Revoking a GitHub CLI OAuth grant also deletes the SSH, GPG and deploy keys created through it. So:
- `fleet auth keys git-host --host H --owner O [--json]` lists the SSH, GPG and deploy keys at risk (ids and titles
  only, never key material). Listing SSH keys needs `read:public_key` (or `write:`/`admin:public_key`), GPG keys
  `read:gpg_key`. A token that answers `GET /user` but not a key list is alive and short of a scope: the command names
  it (from `X-OAuth-Scopes`) and the fix AUTH runs: `gh auth refresh -h H -s read:public_key,read:gpg_key` when O is
  the active gh account; otherwise the owner's browser or injector step (`fleet-auth-githost confirm|mint`) with the
  scopes in `--scopes`, which stores the new token without moving the active account (gh refreshes only the active
  account, and AUTH never runs `gh auth switch`). Only a 401 reads as "the token does not answer". A missing scope is never a reason to
  restore, rotate or revoke (#137).
- A key kind the token can't list keeps the last listing's ids in the baseline and is never reported `lost`.
- `restore` and `renew` list the keys before a step runs (or use the last listing when the token is dead) and again
  after; any that are gone get a `token-keys` row (`lost`), a `WARN keys gone since the last listing: ...` line and one
  DECIDE call.
- `doctor` flags every repo whose `*DEPLOY_KEY*` Actions secret has no matching deploy key (`NO-DEPLOY-KEY`, exit 1):
  the secret's stem (`HOMEBREW_DEPLOY_KEY` -> `homebrew`) must appear in a deploy key's title, on that repo or another
  repo of the owner (a tap). Secret names and key ids only; secret values are never read. `--no-keys` skips it.

## Claude subscription login (#77)
`fleet auth claude-login [--expect-account EMAIL [--expect-org UUID]] [--reauth-wait SECS] [--ask A<n>] [--json]` (AUTH or the human)
signs the Claude CLI back in to the subscription with no human step, and never as the wrong account:
1. The expected account is fixed before anything starts: `--expect-account` (the caller picks it, for example the
   account a subscription switcher made active), else the Claude config's current `oauthAccount.emailAddress`. Its
   organization is `--expect-org`, else the config's current `organizationUuid` when the expected email is the
   config's own. No expected email or organization: refused, there is no "any account" login.
2. `claude auth login --claudeai` runs on a pty the kit holds, with `ANTHROPIC_API_KEY` (and friends) unset and
   `BROWSER` a no-op, so it prints its authorize URL. The URL's host must be on the allowlist (claude.ai, claude.com,
   `*.claude.com`, `*.anthropic.com`; `FLEET_AUTH_CLAUDE_HOSTS` overrides); it reaches the browser step in env only.
3. Browser step `whoami` opens the URL in the signed-in browser and reports its "Logged in as" text. The kit compares
   it, masked (first 3 characters and the domain), with the expected email, and aborts (exit 3) before Authorize on a
   mismatch or anything unreadable.
4. Step `authorize`: focus emulation, a mouse move and a trusted click on Authorize; the callback code goes into a
   0600 file in a 0700 temp dir, which the kit reads, types into the CLI's pty with a CR, and wipes. The code never
   reaches stdout, argv or the log.
5. After the CLI exits, the config must hold the expected email and organization, else exit 4 for the human to put
   right. Every exit closes the consent tab, ends the CLI and removes the temp dir.
The default step is `bin/fleet-auth-claude-cdp` (the CDP browser at `CDP_BASE`); `FLEET_AUTH_CLAUDE_DRIVER` (a JSON
argv) or `auth/claude-login.json` `{"driver": [...]}` replaces it. It waits for a new tab's first
`Target.targetInfoChanged` before attaching, because Vivaldi wedges a tab attached in its first milliseconds. Log
rows: `claude-login` (step whoami/reauth/verify/login, result ok/mismatch/reauth-needed/account-changed/failed). The wrong-account abort is
tested only against fixture pages (`test/fixtures/claude/`), never a live wrong-account login.

**When Claude asks for a fresh sign-in** (#897). A signed-in browser is not always enough. A look-only trace showed the
approval page naming the account for about 0.3 s, then its own script sending the tab to `claude.ai/login` with a
`reauth` key. Claude wants a fresh sign-in before it approves the CLI: in a real login with this fix, AUTH
signed in there and the login then approved itself. Claude does not document it, so when it asks is not known. The old
step read the account in that short moment and then looked for Authorize on the sign-in page. Now:
- the account counts only after 2 s on the approval page;
- that exact page (host, path, and both the `reauth` and `returnTo` keys) is named: `REAUTH NEEDED`, the account to use
  and the tab id on stderr, and a `reauth-needed` row. Any other page stops the login with its state named;
- the step does that sign-in itself when it can (next paragraph); when it can't,
  AUTH signs in again in that tab, inside the same sign-in slot, while the login waits (`--reauth-wait`, default 480 s,
  at most 600, less when the slot has less left, 0 = fail at once; one fresh sign-in per login). Run the command in the background to see the line;
- a freeze, `fleet auth end`, a slot past `FLEET_AUTH_SLOT_SECS`, the CLI exiting, SIGTERM or SIGHUP stops the login
  at any point before the code is typed, the wait included; a step whose kit was killed closes its tab, never clicks;
- the account check then starts over. The step that clicks reads host, path, request, account and button in one go, twice, the
  second time with the mouse already there, and presses only when nothing changed.

**The fresh sign-in without a hand** (#901). In that real login "Continue with Google" opened no window and the page
stopped taking presses. The likely cause is the browser's own account picker (FedCM), which is no part of the page;
nobody saw the picker itself. The step drives it with the browser's FedCm commands:
- they list the whole address of every account before one is picked. It picks only when all entries are Google's and the
  whole expected email is there exactly once. None, two, or only a similar one: the picker is dismissed, nothing is
  picked, and the login ends with the reason (addresses only as counts). An account that is not in the browser's
  Google list therefore needs to be added there first;
- before the press it calls `navigator.credentials.preventSilentAccess()`. Without it Vivaldi signed a returning account
  in with no picker at all, so there was nothing to check. It is a standard call that lasts until the next sign-in;
- nothing on the page is replaced. The other way, making `navigator.credentials.get` fail so that Claude opens a Google
  window, worked by hand, but it stays on the page until a reload and moves the pick to Google's own page;
- no button, no picker, a page or picker that changed before the pick, an error from Google, or an approval page that
  does not come back and stay for 2 s: `REAUTH NEEDED` with the reason, and AUTH signs in by hand as before. A picker
  still open is dismissed first;
- the sign-in page is reloaded before the step turns the FedCm commands on. With Google signed out, the press opens
  Google's own sign-in window, and turning the commands on again while that is pending crashed the whole browser in
  both test browsers. So only a page the step has just loaded itself gets them, and `reauth` never uses them. The one
  press waits until 2 s after the page has loaded, since its button can be drawn before its script is ready;
- the login tab and every window it opened are closed at the end. A Google window the browser opened on its own is
  only counted in the reason and left open, since it can't be told from someone's own tab;
- the account check then starts over, whoever did the sign-in. A whole address on the approval page must be the whole
  expected one; a masked one is still compared by its first 3 characters and the domain.

Tested on a fake sign-in page and a fake identity provider in throwaway browsers. The organization is still checked
only after the login: where the approval page shows it is not known yet.

**A Claude CLI on another machine** (a VM, a container; #897). Aim the same login at it with two settings, and name the
account, since a fresh machine's config has none:

    FLEET_AUTH_CLAUDE='["orb","-m","VM","-u","USER","env","-u","ANTHROPIC_API_KEY","BROWSER=true","/home/USER/.local/bin/claude"]' \
    FLEET_AUTH_CLAUDE_JSON=<that machine's .claude.json, at a path this machine can read> \
    fleet auth claude-login --expect-account EMAIL --expect-org UUID

`FLEET_AUTH_CLAUDE` is a path or a JSON argv list. The argv must give the CLI a terminal (ssh needs `-tt`) and, as
above, unset the API key and set `BROWSER=true` itself, since the environment set here does not cross. The account and organization checks are the same.

### A sign-in page that draws only once visible (#576)
Some identity-provider login pages build their form only once their tab is visible (`document.visibilityState`).
Read in a background tab, such a page is empty, so a step would give up on it. The claude-login step reads its consent
page in a background tab, so it checks every page it polls (lib/fleet_cdp_front.py), with one generic rule for any
identity provider:
- only an http(s) page that is fully loaded, hidden and still empty after a 1 s grace is fronted, once per page
  (origin and path) per step, never in a loop. Empty means no visible input and either no text at all or an empty
  sign-in container (an element whose id or class says sign-in or login, holding no text and no form): a
  device-trust provider's page can draw its header and footer at once and fill its sign-in widget only when visible;
- under the browser's one foreground lock (`fleet browse fg`'s); a lock held by another job past the cap means no
  front (`busy`);
- for at most 5 s (`FLEET_AUTH_FRONT_SECS`, 0.5 to 5), counted from the moment the human's tab loses the front:
  `/json/activate` on the step's tab, a poll (on its own socket, with a timeout inside the cap) until the page draws,
  then the tab the human had in front is activated again, in a `finally`. No tab to give the front back to, or no tab
  list: no front at all;
- each front is an `idp-front` row in the auth log: `idp` (scheme://host[:port] only, never a path, query or page
  text), `result` (rendered, still-empty, busy, failed), `secs`, `restored` (the human's tab is visible again), `step`.
The git-host step needs none of it: its hidden target turns on focus emulation, which makes its page visible, and its
fallback tab (a browser that refuses hidden targets) opens in front. A box's own sign-in helper that opens an
identity-provider page in a background tab can call the same `fleet_cdp_front.Fronter`. Tested against a fake page that draws only once visible and one that fills only its
sign-in container once visible, in a headless test browser (`test/test_auth_idp_front.py`).

## MCP server login (#108)
`fleet auth mcp-login SERVER [--cli claude|codex|opencode] [--ask A<n>] [--json]` (AUTH or the human) renews an HTTP MCP
server's OAuth grant with no human step, where the only built-in fix was the CLI's interactive MCP menu. The kit owns
the generic half; the browser half is a per-provider hook the human writes, because every consent page differs.
1. The hook comes from `auth/helpers.json`: the entry whose `"mcp"` is SERVER, with a `"hook"` argv. No entry, no
   login; it is refused before the slot is taken. The kit ships no provider hook.
2. The CLI's own login verb runs on a pty the kit holds: `claude mcp login SERVER` (default),
   `codex mcp login --no-browser SERVER` (`"cli": "codex"` or `--cli codex`), or
   `opencode mcp auth SERVER` (`"cli": "opencode"` or `--cli`), or the entry's `"login"` argv. `BROWSER` is a no-op
   and `open`/`xdg-open` are shadowed on PATH, so it prints the authorize URL (the first non-localhost URL with
   `client_id=` or `response_type=`) instead of opening the human's browser. The URL must be https, and on the
   entry's `"hosts"` list when it has one.
3. The URL goes into a 0600 file in a 0700 temp dir; `hook consent` gets its path in `FLEET_AUTH_MCP_URL_FILE`, never
   the URL itself, and drives the consent page (check the account, provider quirks, Accept), so the browser lands on
   the CLI's localhost callback. A CLI that asks for the redirect URL instead (`claude mcp login --no-browser`): the
   hook writes it to `FLEET_AUTH_MCP_REDIRECT_FILE` and the kit types it into the pty, then wipes the file. A hook
   that finds the browser on another account returns `{"ok": false, "mismatch": true}` (exit 3, nothing consented).
4. The CLI must exit 0 within `FLEET_AUTH_MCP_SECS` (default 180), with its success text when it has one: opencode
   prints "Authentication successful" and exits 0 on its errors too. Prompts are answered from the entry's
   `"answers"` (`[[regex, text]]`); opencode's "Re-authenticate?" gets `y` by default.
5. The entry's optional `"verify"` argv (one read call through the server) must exit 0, else exit 4.
Every exit runs `hook close` once consent started, kills the CLI's whole process group (a `script(1)` wrapper
outlives a TERM to its child and the pty closing; never `pkill -f`), wipes the URL and redirect files and removes the
temp dir. The URL never reaches argv, env, stdout or the log; hook output holding it is discarded. Log rows:
`mcp-login` (server, step url/consent/cli/verify, result ok/mismatch/verify-failed/failed). Tests:
`test/test_auth_mcp.py` with a fake CLI and hook (`test/fixtures/mcp/`).

Who may run what (`FLEET_ROLE`; unset is the human's own shell):

| Verb | Allowed |
|---|---|
| `ask`, `log`, `trace`, `status`, `helpers` | everyone |
| `begin`, `number`, `end` | auth, the human |
| `unexpected-push`, `expected`, `note` | everyone (decide with `--quote`) |
| `wrong-account` | auth, the human |
| `breach` | everyone (the lane BROWSER guard runs it) |
| `confirm` (optional, never asked for) | the human; decide with `--quote` (the human's typed words) |
| `freeze`, `thaw` | route, decide, the human |
| `restore git-host`, `rotate git-host`, `claude-login`, `mcp-login` | auth, the human |
| `renew` | everyone (only auth and the human renew; others file one ask) |
| `doctor`, `keys` | everyone |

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
  (BROWSE later took that fourth pane under LEARN, #84: it is read less than AUTH, and a third window would
  still move lanes off index 2. See docs/design/browse-desk.md.)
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

# AUTH: detail behind the fleet rules

AUTH's role text (`roles/auth.md`) and the fleet rules hold the rules. This file holds the rest.

- Lanes but AUTH get `BROWSER` and `GH_BROWSER` set to the kit's guard, which blocks and logs a CLI opening the human's browser to sign in.
- With roles.toml `account_dialog` on, the kit answers Claude's "This session belongs to another account" dialog itself: Copy between two personal gmail accounts, never otherwise. With it off, the dialog is AUTH's ask.
- Sign-in order: cached token; the human's own signed-in browser (device-code confirm or portal, no MFA); once that session expires, by default AUTH's fresh-profile injector sign-in with the stored TOTP code, on its own. AUTH asks DECIDE only if TOTP fails.
- `fleet auth trace <time>` shows who asked for a surprise MFA prompt. A prompt the human later disowns is logged with `fleet auth unexpected-push --at <time>` (marks the sign-in behind it an anomaly); one the human started on purpose is logged with `fleet auth expected`, not as an anomaly.

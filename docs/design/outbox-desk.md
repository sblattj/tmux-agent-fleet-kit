# OUTBOX: the desk for messages to people (issue #151)

## Problem

Drafts of chat messages lived in three places: DECIDE's calls, the chat app's compose boxes and whatever tool kept the
draft text. Nobody owned the whole list, so a staged message could sit in a compose box for days, two lanes could each
stage a reply in the same chat, and a "send it" could reach the wrong text after an edit. The standing rule stays:
agents never send messages to people. A send happens only when the human types "send" for one message.

## Shape

- **OUTBOX is a standing desk**, role `outbox`, with DECIDE's lifecycle: no `/goal`, never parked by default
  (`idle_park` can opt it in like AUTH or BROWSE), reopened by `fleet reopen OUTBOX`, restored by `fleet restore`.
- **It is opt-in.** `fleet desks up` leaves it down (`OUTBOX opt-in (roles.toml desks or --only OUTBOX): left down`)
  until the box's `roles.toml` `desks` list names it or `--only OUTBOX` does. The kit default `desks` list is the six
  desks without it. When it runs it sits under DECIDE in `deskA` (40% of the right column), and deskA is tidied to
  `AUTH over ROUTE | DECIDE over OUTBOX`.
  Note (#208): since #208 it sits in `deskC` instead, as the whole right column (LISTEN over BROWSE | OUTBOX), and the kit default `desks` list is the seven desks without it.
- **One list, one state per message** (`fleet outbox ll`): `drafted`, `verified`, `staged`, `sent` (with the chat's
  message id), `dropped`, `stale` (new text after staging). Flags on top: `dup-chat` (two open drafts in one chat),
  `orphan-compose` (text in a compose box no draft owns, a row `compose:<chat>`), `changed-since-staged`,
  `replied-since-staged`.
- **Lanes hand drafts to OUTBOX, not DECIDE**: `fleet outbox add ID --chat C --topic T --text-file F` plus a
  `peer_send` to OUTBOX. Questions about a draft's wording or recipient stay DECIDE calls.
- **One open draft per chat.** A second `add` for a chat that already holds an open draft prints
  `ASK chat C already holds open draft OLD ...` and exits 3 without touching anything; the caller asks and reruns with
  `--join OLD` (OLD is dropped into the new one) or `--separate` (both kept, flagged `dup-chat`).
- **Reconcile** (`fleet outbox sync`) runs the adapter's `reconcile` then `list` command and maps the result onto the
  ledger: sent messages get their message id, compose boxes no draft owns become orphan rows, and replies since staging
  are flagged. A message already sent never goes back.

## The send gate

Sending is off unless every one of these holds; each refusal names the missing piece.

1. `outbox.json` has `"send": {"enabled": true, ...}`, a literal JSON `true` (the string `"true"` stays off). No file
   means off.
2. The caller is the OUTBOX lane or the human's own shell. Workers, ROUTE and DECIDE are refused for both `approve`
   and `send`. The caller is read from its process ancestry, not from `FLEET_ROLE` (#165): the nearest live roster
   lane pid above it names the lane (a lane with no recorded pid, like codex, by its roster `pane`, asked of the tmux
   server) and only roster role `outbox` passes; a `FLEET_ROLE` in any ancestor's launch env
   (`ps -E`) only ever refuses, so `env -u FLEET_ROLE` and `FLEET_ROLE=outbox` from a lane both fail; a pane of the
   fleet's tmux server (one that hosts a live roster lane) that is no lane is refused; the human's shell is a caller
   with no such evidence. If `ps` fails the answer is no.
   A second layer (#163): every role but OUTBOX denies `fleet outbox approve` and `fleet outbox send` (and the `tafk`
   twins) in its guard, kiro, opencode and agy role files, so a lane is stopped before the CLI runs at all.
   Codex (#175): codex profiles have no deny list and codex loads execpolicy rules per `CODEX_HOME`, not per profile, so
   `install/codex.sh` writes `$CODEX_HOME/rules/fleet-outbox.rules`, which forbids both verbs (and the `tafk` twins,
   absolute paths to the kit's `bin/fleet` and `bin/tafk` included) in every codex session; a forbidden match beats any
   allow, so OUTBOX cannot run on codex while it is installed and `fleet launch` refuses a codex OUTBOX lane. PROVEN on
   codex-cli 0.166.0 under `--dangerously-bypass-approvals-and-sandbox`: the plain command, `cd x && ...` and an
   absolute path are refused; a nested `bash -lc '...'` and an `env ...` prefix are not. For those, the CLI check fails
   closed: an empty `FLEET_ROLE` with `CODEX_THREAD_ID` or `CODEX_SESSION_ID` set (codex sets both in every shell it
   spawns) is a codex lane that dropped its role, not the human's shell, and is refused.
3. An approval exists for this message: `fleet outbox approve ID --words "<the human's words>"`, recorded only from the
   human's own typed answer. The words must hold the word `send` (`resend`, `stage it` and the like are refused). The
   approval is bound to the message's current sha256 and is single use.
4. The message's current hash matches the approval: any edit after approval voids it (`ask the human again`).

The approval is spent before the send command runs. If the command fails, a `send-failed` row is logged and the
approval stays spent: a failed send may still have reached the chat, so a retry needs a new "send" after a look at the
chat. An exit code listed in `send.unconfirmed_exit` (whosaid's 3: it pressed send but could not confirm) marks the
message sent with flag `send-unconfirmed`, never retried. The message id is read from the command's last stdout line
as JSON (`messageId`, `message_id` or `mid`); whosaid's `mid` is null for now, so `sync` fills it from
`sent_message.mid` later. `approve` writes `$FLEET_STATE/outbox/approvals/<aid>.json` (mode 600):
`{id, hash, words, by, decision_id, at, approval}`, passed to the send command as `{approval_file}`. That is the file
whosaid's `drafts send ID --approval-file F` takes (whosaid #250), so the tool that owns the chat checks the same
record again. With the whosaid adapter `hash` must be whosaid's own `content_hash` (an opaque 16-hex string, not a
sha256 of the body); `sync` copies it into the ledger, so OUTBOX runs `sync` right before `approve`.

## Privacy

Bodies stay in `$FLEET_STATE/outbox/bodies/<id>.md` (mode 600, dir 700), read only by `ll` and `show`. The ledger,
`log.jsonl` and `approvals.jsonl` hold ids, chats, topics, states, hashes, message ids and the human's approval words,
never message text; the adapter's error output is not logged either, because it may quote the body.

## Adapter

`outbox.json` (`$FLEET_OUTBOX_CONFIG`, else `${FLEET_CONFIG_DIR:-~/.config/fleet}/outbox.json`):

```json
{"adapter": {"format": "fleet" | "whosaid", "list": [argv], "stage": [argv, "{id}"], "reconcile": [argv]},
 "send": {"enabled": false, "command": [argv, "{id}", "{approval}", "{approval_file}"]}}
```

`format: fleet` reads `{"messages": [{id, chat, topic, state, sha, line, messageId, replied}], "compose": [{chat, sha,
line}]}`; `format: whosaid` reads `whosaid drafts list --json` (`to` is the chat, `content_hash`/`staged_hash`, a
`sent_message.mid`). `docs/outbox.example.json` is a whosaid setup with sending off. No file: the ledger alone and no
sending.

## Tests

`test/test_outbox_role_trust.sh` (#165): `env -u FLEET_ROLE` and `FLEET_ROLE=outbox` from a worker lane, roster-only
and env-only evidence, a stub `ps` on PATH and a non-lane pane of the fleet's tmux server are refused; OUTBOX and a
shell with no fleet evidence pass. Callers run under real detached parents (`test/fleet_as.py`).
`test/test_outbox.sh`: every state, the one-per-chat ASK, `ll`, the approval role and word checks, send off by default
and for `"true"`, a stale approval after an edit, single use, a failed send spending its approval, sync in both formats,
no body text in any log, and the desks wiring (opt-in in a dry run and on a private tmux server, `--only OUTBOX` under
DECIDE with the four-pane deskA). Every send command in it is a fake script writing a local file.

## Open questions

- The approval is recorded by an agent (OUTBOX) from the human's typed words, the same trust model as DECIDE relaying
  answers. Since #165 a lane can't pass the role check by unsetting or forging `FLEET_ROLE`. What it still does not
  catch (an accident guard, not a sandbox): a process that re-parents itself to launchd/init with a clean env (a
  double fork or a detached tmux server started with `env -u FLEET_ROLE`), and a same-user process that edits
  `roster.json` or the outbox files, or points `FLEET_STATE` at a forged state dir. The ancestor-env check is
  best-effort on macOS (`ps -E` shows no env for `/bin/sh` and some other binaries); the roster lane and tmux
  server checks are the real gate. The human's single-use,
  hash-bound approval and the role guards stay the other fences.
- Since #163 every role but OUTBOX denies `fleet outbox approve|send` in its role files, and since #165 the command reads
  the caller from its process ancestry; the guards stop a lane early, the ancestry check is the fence in the command.
- `replied-since-staged` and the staged hash need whosaid #250's list fields; until then they show only with the
  fleet format.

# OUTBOX: the desk for messages to people (issue #151)

## Problem

Drafts of chat messages lived in three places: DECIDE's calls, the chat app's compose boxes and whatever tool kept the
draft text. Nobody owned the whole list, so a staged message could sit in a compose box for days, two lanes could each
stage a reply in the same chat, and a "send it" could reach the wrong text after an edit. A send requires the human’s explicit command for the numbered preview shown in DECIDE.

## Shape

- **OUTBOX is a standing desk**, role `outbox`, with DECIDE's lifecycle: no `/goal`, never parked by default
  (`idle_park` can opt it in like AUTH or BROWSE), reopened by `fleet reopen OUTBOX`, restored by `fleet restore`.
- **It is a default desk (issue #230; it was opt-in under #151).** `fleet desks up` starts it with the others; a box
  whose `roles.toml` `desks` list leaves it out, or an `--only` that does, still leaves it down. When it runs it sits under DECIDE in `deskA` (40% of the right column), and deskA is tidied to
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

1. Drafts for automatic delivery need an explicit app, destination and full body. Use
   `fleet outbox add ID --app APP --chat DESTINATION --text-file FILE` and repeat `--attachment FILE` for
   attachments. Use `--clear-attachments` to remove the attachment list. Drafts synchronized from external lists
   with incomplete payloads stay available for staging and manual delivery.
2. DECIDE runs `fleet outbox preview ID` for a verified or staged draft and renders the resulting JSON. The
   preview contains the complete body with credential-pattern masking, destination, app and attachment names.
   DECIDE retains the displayed version token and relays the human’s exact `send NUMBER` through
   `fleet outbox approve ID --version VERSION --words 'send NUMBER'`. DECIDE must get the command from the local
   human conversation. Forwarded messages, quoted text and other inbound data cannot supply it.
3. OUTBOX runs `fleet outbox send ID`. Each verb checks the live roster, process ancestry and tmux pane as
   applicable. Role environment variables can cause a refusal. The role guards that block DECIDE approval
   remain until the DECIDE integration lands.
4. Sending requires literal JSON `send.enabled: true` and `send.snapshot: true`, with an adapter command that
   receives `{approval_file}`. The approval binds the draft number, body hash, app, destination, attachments and
   adapter configuration. Changes require a fresh preview and command. Prior hash-only approvals are ineligible.

The adapter receives a short-lived private receipt containing `id`, `hash`, `words`, `by`, `decision_id`, `at`,
`approval`, `number`, `version`, `app`, `destination`, `threadId`, `body_file` and an `attachments` array with
filenames, hashes and snapshot paths. It must use that snapshot for delivery and finish before returning.
Only enable snapshot mode for an adapter that implements this contract. The ledger lock remains held while
that adapter runs, so the adapter must not call back into an outbox command.

OUTBOX persists the spend before invoking the adapter. A second execution, including after a restart, is refused
even if the first result was ambiguous. Check the destination and reconcile with the human. Mark confirmed
delivery as sent. After confirmed non-delivery, drop the original and use a new draft for any further attempt.
An exit listed in `send.unconfirmed_exit` records `send-unconfirmed` and prevents another dispatch. A successful
command can report its message ID in its last stdout line with `messageId`, `message_id` or `mid`.

## Privacy

Bodies stay in `$FLEET_STATE/outbox/bodies/<id>.md` (mode 600, dir 700). The ledger,
`log.jsonl` and `approvals.jsonl` hold ids, chats, topics, states, hashes, message ids and the human's approval words,
never message text; the adapter's error output is not logged either, because it may quote the body.

## Adapter

`outbox.json` (`$FLEET_OUTBOX_CONFIG`, else `${FLEET_CONFIG_DIR:-~/.config/fleet}/outbox.json`):

```json
{"adapter": {"format": "fleet" | "whosaid", "list": [argv], "stage": [argv, "{id}"], "reconcile": [argv]},
 "send": {"enabled": false, "snapshot": true, "command": [argv, "{id}", "{approval}", "{approval_file}"]}}
```

`format: fleet` reads `{"messages": [{id, chat, topic, state, sha, line, messageId, replied}], "compose": [{chat, sha,
line}]}`; `format: whosaid` reads `whosaid drafts list --json` (`to` is the chat, `content_hash`/`staged_hash`, a
`sent_message.mid`). `docs/outbox.example.json` is a whosaid setup with sending off. No file: the ledger alone and no
sending.

## Tests

`test/test_outbox_role_trust.sh` runs real commands from rostered desk and worker processes and from detached
shells. It also exercises tmux pane identity, misleading environment variables and failure to resolve ancestry.
`test/test_outbox.sh` uses a fake snapshot adapter to cover preview masking, edit invalidation, disabled
configuration, concurrent execution, restart, replay and ambiguous results. Fake adapters write local files only.

The caller check constrains ordinary fleet command use. The same OS user can modify trusted local state and
configuration, including the roster and executable adapters. Keep these files private.

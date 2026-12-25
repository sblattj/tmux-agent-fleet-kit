# OUTBOX: detail behind the fleet rules

OUTBOX's role text (`roles/outbox.md`) and the fleet rules hold the rules. This file holds the rest.

- The human types `send NUMBER` in DECIDE or in the info pane's outbox view (view 3, which refuses keys a tmux command put in). DECIDE records it (`fleet outbox approve`).
- OUTBOX sends that exact version once, only where the box's `outbox.json` turns sending on (off by default).

## Joined drafts

- `add --join OLD` prints `MERGE NEW into OLD`. An add without it prints `NOTE ... stays apart`.
- Store the one merged message via stdin: `fleet outbox merge OLD --token TOKEN --text-file -`, then verify it: a new version to the human. Token refused: another text arrived, reread all.

## Staging in Teams

- Teams stages in the desktop app. It falls back to your agent tab only if that chat's app compose box holds text or the app is down, saying why (`--in-app` refuses instead). `fleet outbox switches` names where the next stage goes.
- In a browser, stage only into a tab you opened, never one the human may type in; `--replace` and the send reuse that page.
- @mentions: `add --mention "Full Name"` each, in order, for the stager and the read-back.
- Links in a chat draft: write `[label](https://...)`; `add` warns and `verify` refuses a bare link inside parentheses.

## Waking a hidden tab

- `fleet outbox send` asks whosaid to wake your own Teams tab, quietly first, then in front for at most 5 seconds.

## Jira

outbox.json `jira.sender` says how a comment goes out: `rest` (the kit posts), a box command (the kit runs it, reads the comment back) or `mcp`, where `fleet outbox send ID` posts nothing and prints `POST-MCP ID issue=KEY attempt=A`. Then, once:

1. `fleet outbox jira-body ID --attempt A` prints the approved text. Refused (hash mismatch, second run, too late): post nothing, tell DECIDE.
2. Call the Atlassian MCP `addOrEditJiraIssueComment` with that issue key, exactly that text and no comment id (one edits: never pass one; never edit or delete a comment). The guard denies the tool if its input names a comment id.
3. `fleet outbox jira-posted ID --attempt A --comment-id CID`. With `replies.jira` the kit reads the comment back itself. If it says it can't, read the new comment back, save it as it came (ADF, HTML or text) to your own file (never into the command line or a heredoc: the guard reads them) and run it again with `--readback-file FILE` (or `-`, piped).

MCP call failed or unsure: `fleet outbox jira-posted ID --attempt A --no-comment`, never call the tool again for that draft; DECIDE asks the human.

This needs the Atlassian MCP in your session. A Codex OUTBOX has none, so on Codex use a command `jira.sender`; with `mcp` set, tell DECIDE it can't go by MCP.

## Refresh asks

- `fleet tick` asks the owner first, then sends DECIDE one line after 4 hours and once a day after. The ask comes to your own inbox when the owner lane is gone or could not be reopened.

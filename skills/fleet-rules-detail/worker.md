# Worker: detail behind the role and the fleet rules

A worker's role text (`roles/worker.md`) and the fleet rules hold the rules. This file holds the rest.

- `fleet tick` lists a `--on outside` hold but never rechecks it with ROUTE. To move an open ROUTE hold to outside, run `fleet-goal wait <goal.json> --on outside --reason "<the hold's reason>"`: the hold keeps its id, blocks and time.
- A Codex tmux lane that registers a `GOAL WAIT` uses the same session when an answer re-arms it. Fleet verifies the objective in that session's goal database before clearing its wait marker.

## A tool you were started without
- `fleet tools` prints what you have, lack and asked for. One name per ask; ROUTE answers it, and a no comes with its reason.
- The reopen keeps your session and goal, and ends background commands and monitors. Without your wait on `tools T7` it comes only once none runs, and on Codex or OpenCode only when ROUTE says `--now`.
- `Added:` counts over the `Left out here` line you read first. Still not there after a try: tell ROUTE.
- A skill listed without a description is there: load it by name. One a rule names that isn't listed: read its SKILL.md.

## Many test commands side by side

- `fleet test-slot run-many -j 4 --out DIR LIST` runs the commands in LIST, one per line, inside one test slot: no more at once than the box has room for, a log, a time limit and a verdict each. No shell reads the list; for a pipe or a variable write `sh -c '...'`.
- The same command again skips what is finished. After a change to the code take a new DIR.
- `run_all.py` and `fleet release-gate` take their slot themselves. A script that starts tests on its own is not seen by other runs.
- A `BUSY: the box is full` or a long wait says what is short; `fleet test-slot status` shows it. Wait, or do other work.

## Waking a hidden tab

- `fleet browse wake-tab` wakes the page quietly; only if the page still says hidden does it come to the front, for at most 5 seconds, once nobody has typed for 2 seconds, and then the human's tab and app come back.
- For cdp-toolkit MCP calls, keep `fleet browse wake-tab --target ID --hold SECS` running in the background while you make them, once it printed `wake-tab: OK` (the quiet way only).
- Go by the `wake-tab:` line: the exit code can be CMD's own.

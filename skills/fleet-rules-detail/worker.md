# Worker: detail behind the role and the fleet rules

A worker's role text (`roles/worker.md`) and the fleet rules hold the rules. This file holds the rest.

- `fleet tick` lists a `--on outside` hold but never rechecks it with ROUTE. To move an open ROUTE hold to outside, run `fleet-goal wait <goal.json> --on outside --reason "<the hold's reason>"`: the hold keeps its id, blocks and time.
- A Codex tmux lane that registers a `GOAL WAIT` uses the same session when an answer re-arms it. Fleet verifies the objective in that session's goal database before clearing its wait marker.

## Waking a hidden tab

- `fleet browse wake-tab` wakes the page quietly; only if the page still says hidden does it come to the front, for at most 5 seconds, once nobody has typed for 2 seconds, and then the human's tab and app come back.
- For cdp-toolkit MCP calls, keep `fleet browse wake-tab --target ID --hold SECS` running in the background while you make them, once it printed `wake-tab: OK` (the quiet way only).
- Go by the `wake-tab:` line: the exit code can be CMD's own.

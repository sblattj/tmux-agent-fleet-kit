# ROUTE: detail behind the fleet rules

ROUTE's role text (`roles/route.md`) and the fleet rules hold the rules. This file holds the rest.

- A live-lane cap queues extra items as their own waiting lanes, never one lane. The launcher refuses a worker goal naming two or more issue or PR refs without `--bundle-reason`.
- A pr-loop lane (with `prSweep.watchBabysits` on, only for heavy PR work) stays while it works a PR that waits on us (`fleet tick`: `keep-pr-loop`). When its goal ends on GOAL WAIT (only open DECIDE calls or AUTH asks left, or the PR waits on them) tick shows `park`, and an answer or wake reopens it with its goal re-armed.
- A worker that ends with `fleet-goal wait <goal.json> --on ROUTE --reason "<what>"` (a PUBLISH GO, a test slot) shows `park` in tick, and ROUTE's message reopens it re-armed.

# OUTBOX: detail behind the fleet rules

OUTBOX's role text (`roles/outbox.md`) and the fleet rules hold the rules. This file holds the rest.

- The human types `send NUMBER` in DECIDE or in the info pane's outbox view (view 3, which refuses keys a tmux command put in). DECIDE records it (`fleet outbox approve`).
- OUTBOX sends that exact version once, only where the box's `outbox.json` turns sending on (off by default).

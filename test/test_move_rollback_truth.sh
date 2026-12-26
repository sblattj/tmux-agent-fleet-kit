#!/usr/bin/env bash
# Issue #1068: `fleet desks move`, its rollback and --recover say a desk is back, finished or down only when that is so. The cases
# are in test_restart_lone_pane.sh, which has the set-up they need; a file of their own keeps each under CI's limit.
exec env LONE_PANE_PART=truth bash "$(cd "$(dirname "$0")" && pwd -P)/test_restart_lone_pane.sh" "$@"

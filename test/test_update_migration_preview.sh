#!/usr/bin/env bash
# Part of test_update_migration (split to run side by side): legacy parent, retries, signals, and preview/archive failure scenarios.
. "$(dirname "$0")/update_migration_common.sh"

if [ "$#" = 0 ]; then
  set -- legacy_parent missing_ps missing_python preview_timeout timeout_ignores_signals migration_stdin retry_housekeeping offline_retry check_release signal_retry terminal_signals preview_refusal_messages scratch_failure_plan preview_tree_warning preview_shallow_warning archive_padding archive_deadline copied_scratch_unavailable empty_config_values preview_disables_lazy_fetch preview_skips_global_hooks preview_deadline_after_group_kill
fi
for scenario in "$@"; do
  case $scenario in
    real_*) real_git_setting "${scenario#real_}" ;;
    *) "$scenario" ;;
  esac
done

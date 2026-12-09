#!/usr/bin/env bash
# Part of test_update_migration (split to run side by side): the real-installer git setting runs and the Git/origin fixtures.
. "$(dirname "$0")/update_migration_common.sh"

if [ "$#" = 0 ]; then
  set -- older_git_no_hook tag_clash tag_movement shared_store no_origin preview_config_after_kill preview_git_paths real_partial_clone real_shallow_clone real_safe_bare real_file_never real_ssh_only real_env_protocol real_include_gitdir real_filemode_false real_unusual_order real_warning_legacy_fsync real_warning_fsync real_warning_trace
fi
for scenario in "$@"; do
  case $scenario in
    real_*) real_git_setting "${scenario#real_}" ;;
    *) "$scenario" ;;
  esac
done

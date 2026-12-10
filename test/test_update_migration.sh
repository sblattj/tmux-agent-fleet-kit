#!/usr/bin/env bash
# Part of test_update_migration (split to run side by side): matrix, the git-settings conditionals.
. "$(dirname "$0")/update_migration_common.sh"

if [ "$#" = 0 ]; then
  set -- matrix git_settings global_gitdir global_onbranch
fi
for scenario in "$@"; do
  case $scenario in
    real_*) real_git_setting "${scenario#real_}" ;;
    *) "$scenario" ;;
  esac
done

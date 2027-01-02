# The kit's CLAUDE_ENV_FILE (issue #1099): Claude Code runs this before each Bash command of a lane, in bash or zsh.
# The two background settings the kit gave the lane are for the lane's own Claude. A `claude -p` a lane runs would take
# them over, move its own command and print two answers, so they stop here. A value the person set stays: it differs
# from the kit's, FLEET_USER_BG_* holds it, or their Claude settings give it to the inner claude again. Prints nothing.
if [ -n "${FLEET_KIT_BG_MS:-}" ] && [ "${CLAUDE_CODE_AUTO_BACKGROUND_TIMEOUT_MS:-}" = "$FLEET_KIT_BG_MS" ]; then
  unset CLAUDE_CODE_AUTO_BACKGROUND_TIMEOUT_MS
  [ -z "${FLEET_USER_BG_MS+x}" ] || export CLAUDE_CODE_AUTO_BACKGROUND_TIMEOUT_MS="$FLEET_USER_BG_MS"
fi
if [ -n "${FLEET_KIT_BG_TASKS:-}" ] && [ "${CLAUDE_AUTO_BACKGROUND_TASKS:-}" = "$FLEET_KIT_BG_TASKS" ]; then
  unset CLAUDE_AUTO_BACKGROUND_TASKS
  [ -z "${FLEET_USER_BG_TASKS+x}" ] || export CLAUDE_AUTO_BACKGROUND_TASKS="$FLEET_USER_BG_TASKS"
fi
# issue #1230: a desk's own compaction limit is the desk's alone: a claude it starts keeps the 200000 cap (#700)
case ${CLAUDE_CODE_AUTO_COMPACT_WINDOW:-} in
  ''|*[!0-9]*) ;;
  *) [ "$CLAUDE_CODE_AUTO_COMPACT_WINDOW" -le 233000 ] 2>/dev/null || export CLAUDE_CODE_AUTO_COMPACT_WINDOW=233000 ;;
esac
unset FLEET_KIT_BG_MS FLEET_KIT_BG_TASKS FLEET_USER_BG_MS FLEET_USER_BG_TASKS
# the person's own CLAUDE_ENV_FILE, kept by the lane's script; never a kit copy, which would run itself forever (#687)
if [ -n "${FLEET_USER_CLAUDE_ENV_FILE:-}" ] && [ -r "$FLEET_USER_CLAUDE_ENV_FILE" ]; then
  # issue #1209: a file that loads the keys this lane is not given has them taken out again
  if [ -n "${FLEET_SECRET_DROP:-}" ] && [ -r "${FLEET_SECRET_DROP_SH:-}" ]; then . "$FLEET_SECRET_DROP_SH"; _fleet_secret_mark; fi
  case $FLEET_USER_CLAUDE_ENV_FILE in */lib/claude-env.sh) ;; *) . "$FLEET_USER_CLAUDE_ENV_FILE" ;; esac
  if [ -n "${FLEET_SECRET_DROP:-}" ] && [ -r "${FLEET_SECRET_DROP_SH:-}" ]; then _fleet_secret_drop; fi
fi

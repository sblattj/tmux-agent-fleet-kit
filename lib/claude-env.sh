# The kit's CLAUDE_ENV_FILE (issue #1099): Claude Code runs this before each Bash command of a lane, in bash or zsh.
# The two background settings the kit gave the lane are for the lane's own Claude. A `claude -p` a lane runs would take
# them over, move its own command and print two answers, so they stop here. A value the person set stays: it differs
# from the kit's, or their Claude settings give it to the inner claude again. Prints nothing.
[ -z "${FLEET_KIT_BG_MS:-}" ] || [ "${CLAUDE_CODE_AUTO_BACKGROUND_TIMEOUT_MS:-}" != "$FLEET_KIT_BG_MS" ] ||
  unset CLAUDE_CODE_AUTO_BACKGROUND_TIMEOUT_MS
[ -z "${FLEET_KIT_BG_TASKS:-}" ] || [ "${CLAUDE_AUTO_BACKGROUND_TASKS:-}" != "$FLEET_KIT_BG_TASKS" ] ||
  unset CLAUDE_AUTO_BACKGROUND_TASKS
unset FLEET_KIT_BG_MS FLEET_KIT_BG_TASKS
# the person's own CLAUDE_ENV_FILE, kept by the lane's script; never a kit copy, which would run itself forever (#687)
if [ -n "${FLEET_USER_CLAUDE_ENV_FILE:-}" ] && [ -r "$FLEET_USER_CLAUDE_ENV_FILE" ]; then
  case $FLEET_USER_CLAUDE_ENV_FILE in */lib/claude-env.sh) ;; *) . "$FLEET_USER_CLAUDE_ENV_FILE" ;; esac
fi

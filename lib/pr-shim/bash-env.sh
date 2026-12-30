# fleet lane BASH_ENV (issue #673): every lane exports BASH_ENV=<kit>/lib/pr-shim/bash-env.sh. bash reads BASH_ENV in
# every non-interactive shell, and in a login shell (bash -lc, bash -l script) only after /etc/profile and the user's
# ~/.bash_profile have run. Those put dirs ahead of the shim (macOS path_helper, a Homebrew line), so the real gh and
# tmux would come before the PR shim and the tmux guard. Here:
# - the user's own BASH_ENV runs first (FLEET_USER_BASH_ENV, kept by fleet launch when the lane had one);
# - a login shell gets lib/pr-shim (this file's dir) back in front of PATH; nothing else moves. A non-login shell keeps
#   the PATH it got, so a test's `PATH="$stub:$PATH" bash -c ...` stub still wins there.
# - issue #755: in a login shell the box's own lane-bin dir (FLEET_LANE_BIN, set by fleet launch from
#   $FLEET_CONFIG_DIR/lane-bin) goes back right behind the shim too, ahead of path_helper's and the profile's dirs.
# Not covered: a dir that was ahead of the shim before a bash login shell started (a test's stub) ends up behind the
# profile's dirs, since bash has no hook before the profile (zsh has one: zdotdir/.zshenv). /bin/sh -l (bash in POSIX
# mode) never reads BASH_ENV; the lane's private TMUX_TMPDIR covers a tmux it finds with TMUX unset.
# FLEET_PR_SHIM=0 and FLEET_TMUX_GUARD=0 together leave PATH alone. This file prints nothing and sets no options.
# Never a fleet shim (issue #687): another kit's copy (a lane started by an older launcher from that kit's lane) would
# source itself forever and crash every bash.
# issue #1209: the keys this lane is not given. A login shell's profile has run by now and may have loaded them, so all
# go; any other shell keeps one it was given on purpose, whatever the user's own BASH_ENV sets.
if [ -n "${FLEET_SECRET_DROP:-}" ]; then
  _fleet_s=${BASH_SOURCE[0]:-${BASH_ENV:-}}
  if [ -r "${_fleet_s%/*}/secret-drop.sh" ]; then
    . "${_fleet_s%/*}/secret-drop.sh"
    if ! shopt -q login_shell 2>/dev/null; then _fleet_secret_mark; fi
  fi
  unset _fleet_s
fi
case ${FLEET_USER_BASH_ENV:-} in *[\$\`]*)  # bash expands a BASH_ENV itself ('$HOME/x.sh'); in a subshell, since ${x:?} would exit
  FLEET_USER_BASH_ENV=$(eval "printf %s \"$FLEET_USER_BASH_ENV\"" 2>/dev/null) || FLEET_USER_BASH_ENV= ;;
  "~/"*) FLEET_USER_BASH_ENV=${HOME:-}/${FLEET_USER_BASH_ENV#??} ;;
esac
if [ -n "${FLEET_USER_BASH_ENV:-}" ] && [ "$FLEET_USER_BASH_ENV" != "${BASH_ENV:-}" ] && [ -r "$FLEET_USER_BASH_ENV" ] &&
   case $FLEET_USER_BASH_ENV in */lib/pr-shim/bash-env.sh) false ;; *) true ;; esac; then
  . "$FLEET_USER_BASH_ENV"
fi
if [ -n "${FLEET_SECRET_DROP:-}" ] && declare -F _fleet_secret_drop >/dev/null; then _fleet_secret_drop; fi
# issue #680: tmux uses /tmp when TMUX_TMPDIR is not a directory; a lane's private one may be gone since lane start
if [ -n "${FLEET_LANE_TMUX_TMPDIR:-}" ] && [ "${TMUX_TMPDIR:-}" = "$FLEET_LANE_TMUX_TMPDIR" ] && [ ! -d "$TMUX_TMPDIR" ]; then
  (umask 077; mkdir -p "$TMUX_TMPDIR") 2>/dev/null
fi
if shopt -q login_shell 2>/dev/null && { [ "${FLEET_PR_SHIM:-1}" != 0 ] || [ "${FLEET_TMUX_GUARD:-1}" != 0 ]; }; then
  _fleet_s=${BASH_SOURCE[0]:-${BASH_ENV:-}}
  _fleet_s=${_fleet_s%/*}
  if [ -n "$_fleet_s" ] && [ -x "$_fleet_s/tmux" ]; then
    _fleet_p=":$PATH:"
    while case $_fleet_p in *":$_fleet_s:"*) true ;; *) false ;; esac; do _fleet_p=${_fleet_p//":$_fleet_s:"/:}; done
    _fleet_lb=
    if [ -n "${FLEET_LANE_BIN:-}" ] && [ "$FLEET_LANE_BIN" != "$_fleet_s" ] && [ -d "$FLEET_LANE_BIN" ] &&
       case $FLEET_LANE_BIN in /*) true ;; *) false ;; esac; then
      _fleet_lb=$FLEET_LANE_BIN
      while case $_fleet_p in *":$_fleet_lb:"*) true ;; *) false ;; esac; do _fleet_p=${_fleet_p//":$_fleet_lb:"/:}; done
    fi
    _fleet_p=${_fleet_p#:}; _fleet_p=${_fleet_p%:}
    PATH=$_fleet_s${_fleet_lb:+:$_fleet_lb}${_fleet_p:+:$_fleet_p}
  fi
  unset _fleet_s _fleet_p _fleet_lb
fi

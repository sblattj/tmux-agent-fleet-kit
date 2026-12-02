# Sourced by this dir's startup files after the user's own (issue #238); $1 is the startup file just run.
# - A user's file may set ZDOTDIR (a common .zshenv line): remember it, so their next startup file is read from there,
#   and point ZDOTDIR back here so zsh reads this dir's next wrapper.
# - Put lib/pr-shim (this dir's parent) back in front of PATH: on macOS /etc/zprofile's path_helper and the user's own
#   files prepend dirs, which would put the real gh ahead of the shim. Nothing else on PATH moves.
# - ZDOTDIR stays on this dir after startup: codex's shell snapshot sources "${ZDOTDIR:-$HOME}/.zshrc" itself once
#   the login startup is done, so that source has to come through this dir's .zshrc too. Every file here hands on to
#   the user's own, so a shell started later from a lane command gets the same setup plus the shim.
[[ $ZDOTDIR == $_fleet_zd ]] || _fleet_user_zd=$ZDOTDIR
ZDOTDIR=$_fleet_zd
if [[ ${FLEET_PR_SHIM:-1} != 0 || ${FLEET_TMUX_GUARD:-1} != 0 ]]; then  # string edit, not path=(...): under a user's `typeset -U path` an array
  _fleet_p=":$PATH:"                     # assignment would also drop their duplicate entries, which a scalar keeps
  while [[ $_fleet_p == *":${_fleet_zd:h}:"* ]]; do _fleet_p=${_fleet_p//":${_fleet_zd:h}:"/:}; done
  _fleet_p=${_fleet_p#:}; _fleet_p=${_fleet_p%:}
  PATH=${_fleet_zd:h}${_fleet_p:+:$_fleet_p}
  unset _fleet_p
fi

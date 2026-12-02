# Sourced by this dir's startup files after the user's own (issue #238); $1 is the startup file just run.
# - A user's file may set ZDOTDIR (a common .zshenv line): remember it, so their next startup file is read from there,
#   and point ZDOTDIR back here so zsh reads this dir's next wrapper.
# - Put lib/pr-shim (this dir's parent) back in front of PATH: on macOS /etc/zprofile's path_helper and the user's own
#   files prepend dirs, which would put the real gh ahead of the shim. Nothing else on PATH moves.
# - The shell's last startup file (zlogin for a login shell, zshrc for an interactive one, else zshenv) hands
#   ZDOTDIR back to the user's value, so anything the command starts sees the user's normal setup.
[[ $ZDOTDIR == $_fleet_zd ]] || _fleet_user_zd=$ZDOTDIR
ZDOTDIR=$_fleet_zd
if [[ ${FLEET_PR_SHIM:-1} != 0 ]]; then  # string edit, not path=(...): under a user's `typeset -U path` an array
  _fleet_p=":$PATH:"                     # assignment would also drop their duplicate entries, which a scalar keeps
  while [[ $_fleet_p == *":${_fleet_zd:h}:"* ]]; do _fleet_p=${_fleet_p//":${_fleet_zd:h}:"/:}; done
  _fleet_p=${_fleet_p#:}; _fleet_p=${_fleet_p%:}
  PATH=${_fleet_zd:h}${_fleet_p:+:$_fleet_p}
  unset _fleet_p
fi
_fleet_last=zshenv
[[ -o interactive ]] && _fleet_last=zshrc
[[ -o login ]] && _fleet_last=zlogin
if [[ $1 == $_fleet_last ]]; then
  if [[ -n ${FLEET_USER_ZDOTDIR+x} || $_fleet_user_zd != $HOME ]]; then
    ZDOTDIR=$_fleet_user_zd
  else
    unset ZDOTDIR
  fi
  unset FLEET_USER_ZDOTDIR _fleet_zd _fleet_user_zd
fi
unset _fleet_last

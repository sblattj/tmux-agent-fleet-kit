# Sourced by this dir's startup files after the user's own (issue #238); $1 is the startup file just run.
# - A user's file may set ZDOTDIR (a common .zshenv line): remember it, so their next startup file is read from there,
#   and point ZDOTDIR back here so zsh reads this dir's next wrapper.
# - Put lib/pr-shim (this dir's parent) back in front of PATH: on macOS /etc/zprofile's path_helper and the user's own
#   files prepend dirs, which would put the real gh and tmux ahead of the shim and its tmux guard (issue #673).
#   Dirs that were ahead of the shim when this shell started (_fleet_entry_path, from .zshenv: a test's `tmux` or
#   `fleet` stub, PATH="$stub:$PATH" zsh -lc ...) go back ahead of it, in their order, as in a non-login shell. When
#   the shim was not on PATH at start, it goes first. Nothing else on PATH moves.
# - issue #755: the box's own lane-bin dir (FLEET_LANE_BIN, set by fleet launch from $FLEET_CONFIG_DIR/lane-bin) goes
#   right behind the shim, so path_helper's and the profile's dirs don't shadow a box-local wrapper either. Not when
#   it was ahead of the shim at start (it keeps that place then).
# - ZDOTDIR stays on this dir after startup: codex's shell snapshot sources "${ZDOTDIR:-$HOME}/.zshrc" itself once
#   the login startup is done, so that source has to come through this dir's .zshrc too. Every file here hands on to
#   the user's own, so a shell started later from a lane command gets the same setup plus the shim.
# issue #680: tmux uses /tmp when TMUX_TMPDIR is not a directory; a lane's private one may be gone since lane start
if [[ -n ${FLEET_LANE_TMUX_TMPDIR-} && ${TMUX_TMPDIR-} == $FLEET_LANE_TMUX_TMPDIR && ! -d $TMUX_TMPDIR ]]; then
  (umask 077; mkdir -p -- "$TMUX_TMPDIR") 2>/dev/null
fi
# issue #1209: the user's file may have loaded the keys this lane is not given; take them out again
if [[ -n ${FLEET_SECRET_DROP-} ]]; then
  (( ${+functions[_fleet_secret_drop]} )) || builtin source ${_fleet_zd:h}/secret-drop.sh
  _fleet_secret_drop
  # a BASH_ENV the user's file set runs from the fleet's own, or every bash script would load the keys again
  if [[ -n ${BASH_ENV-} && $BASH_ENV != */lib/pr-shim/bash-env.sh && -r ${_fleet_zd:h}/bash-env.sh ]]; then
    export FLEET_USER_BASH_ENV=${(e)BASH_ENV} BASH_ENV=${_fleet_zd:h}/bash-env.sh
  fi
fi
[[ $ZDOTDIR == $_fleet_zd ]] || _fleet_user_zd=$ZDOTDIR
ZDOTDIR=$_fleet_zd
if [[ ${FLEET_PR_SHIM:-1} != 0 || ${FLEET_TMUX_GUARD:-1} != 0 ]]; then  # string edit, not path=(...): under a user's `typeset -U path` an array
  _fleet_p=":$PATH:"                     # assignment would also drop their duplicate entries, which a scalar keeps
  _fleet_a=":${_fleet_entry_path-}:"
  if [[ $_fleet_a == *":${_fleet_zd:h}:"* ]]; then _fleet_a=${_fleet_a%%":${_fleet_zd:h}:"*}; _fleet_a=${_fleet_a#:}
  else _fleet_a=; fi
  _fleet_lb=
  if [[ -n ${FLEET_LANE_BIN-} && $FLEET_LANE_BIN == /* && -d $FLEET_LANE_BIN && $FLEET_LANE_BIN != ${_fleet_zd:h} &&
        ":$_fleet_a:" != *":$FLEET_LANE_BIN:"* ]]; then _fleet_lb=$FLEET_LANE_BIN; fi
  for _fleet_d in ${_fleet_zd:h} $_fleet_lb ${(s.:.)_fleet_a}; do
    while [[ $_fleet_p == *":$_fleet_d:"* ]]; do _fleet_p=${_fleet_p//":$_fleet_d:"/:}; done
  done
  _fleet_p=${_fleet_p#:}; _fleet_p=${_fleet_p%:}
  PATH=${_fleet_a:+$_fleet_a:}${_fleet_zd:h}${_fleet_lb:+:$_fleet_lb}${_fleet_p:+:$_fleet_p}
  unset _fleet_p _fleet_a _fleet_d _fleet_lb
fi
# Issue #690: stock compinit dumps to ${ZDOTDIR:-$HOME}/.zcompdump, and ZDOTDIR is this dir outside the user's own
# startup files: a compinit after startup, or a harness that sources $HOME/.zshrc by path (likely Claude Code's
# shell snapshot), would write the dump into the kit checkout, and `fleet update` then refuses the untracked file. So
# compinit runs with the user's ZDOTDIR, as it would with no shim; an explicit -d still wins. Stock compinit unloads
# itself at the end, so the wrapper puts itself back. A compinit of the user's own (defined before this) is left alone.
if (( ! ${+functions[_fleet_compinit]} )); then
  _fleet_compinit() {
    builtin unfunction compinit 2>/dev/null
    builtin autoload -Uz compinit
    {
      local ZDOTDIR=${_fleet_user_zd:-${FLEET_USER_ZDOTDIR:-$HOME}}
      compinit "$@"
    } always {
      compinit() { _fleet_compinit "$@"; }
    }
  }
  (( ${+functions[compinit]} )) || compinit() { _fleet_compinit "$@"; }
fi

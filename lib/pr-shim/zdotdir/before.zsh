# Sourced by this dir's startup files before the user's own (issue #238). The system files zsh ran just before
# (macOS /etc/zshrc: HISTFILE=${ZDOTDIR:-$HOME}/.zsh_history; Apple Terminal's session dir) saw this dir as ZDOTDIR:
# point anything they set inside it at the user's ZDOTDIR instead, so history and sessions land where they always do.
# Issue #687: the user's ZDOTDIR is never a fleet shim dir. Another kit's copy (a lane an older launcher started from
# that kit's lane) would source its own startup file again and again, up to zsh's recursion limit. $HOME instead.
[[ $_fleet_user_zd == */lib/pr-shim/zdotdir ]] && typeset -g _fleet_user_zd=$HOME
for _fleet_v in HISTFILE SHELL_SESSION_DIR SHELL_SESSION_FILE; do
  [[ ${(P)_fleet_v-} == $_fleet_zd/* ]] && typeset -g $_fleet_v="$_fleet_user_zd/${${(P)_fleet_v}#$_fleet_zd/}"
done
unset _fleet_v

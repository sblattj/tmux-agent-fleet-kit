# fleet pr-shim ZDOTDIR wrapper (issue #238); see .zshenv
typeset -g _fleet_zd=${${(%):-%x}:A:h}
typeset -g _fleet_user_zd=${_fleet_user_zd:-${FLEET_USER_ZDOTDIR:-$HOME}}
builtin source $_fleet_zd/before.zsh
ZDOTDIR=$_fleet_user_zd
[[ -r $ZDOTDIR/.zprofile ]] && builtin source $ZDOTDIR/.zprofile
builtin source $_fleet_zd/after.zsh zprofile

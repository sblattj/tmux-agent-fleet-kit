# fleet pr-shim ZDOTDIR wrapper (issue #238); see .zshenv
ZDOTDIR=$_fleet_user_zd
[[ -r $ZDOTDIR/.zlogin ]] && builtin source $ZDOTDIR/.zlogin
builtin source $_fleet_zd/after.zsh zlogin

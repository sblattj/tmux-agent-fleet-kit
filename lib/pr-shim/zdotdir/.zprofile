# fleet pr-shim ZDOTDIR wrapper (issue #238); see .zshenv
ZDOTDIR=$_fleet_user_zd
[[ -r $ZDOTDIR/.zprofile ]] && builtin source $ZDOTDIR/.zprofile
builtin source $_fleet_zd/after.zsh zprofile

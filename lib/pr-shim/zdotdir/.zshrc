# fleet pr-shim ZDOTDIR wrapper (issue #238); see .zshenv
ZDOTDIR=$_fleet_user_zd
[[ -r $ZDOTDIR/.zshrc ]] && builtin source $ZDOTDIR/.zshrc
builtin source $_fleet_zd/after.zsh zshrc

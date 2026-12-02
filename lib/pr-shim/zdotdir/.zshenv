# fleet pr-shim ZDOTDIR wrapper (issue #238): a codex lane exports ZDOTDIR=<kit>/lib/pr-shim/zdotdir, so its
# commands keep their login shell setup and the PR shim stays first on PATH. Each wrapper runs the user's own startup
# file of the same name, from their real ZDOTDIR (FLEET_USER_ZDOTDIR at launch, else $HOME, else the one their
# .zshenv sets), with before.zsh ahead of it and after.zsh behind it.
typeset -g _fleet_zd=${${(%):-%x}:A:h}
typeset -g _fleet_user_zd=${_fleet_user_zd:-${FLEET_USER_ZDOTDIR:-$HOME}}
builtin source $_fleet_zd/before.zsh
ZDOTDIR=$_fleet_user_zd
[[ -r $ZDOTDIR/.zshenv ]] && builtin source $ZDOTDIR/.zshenv
builtin source $_fleet_zd/after.zsh zshenv

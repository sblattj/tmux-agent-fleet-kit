# fleet pr-shim ZDOTDIR wrapper (issue #238): a codex lane exports ZDOTDIR=<kit>/lib/pr-shim/zdotdir, so its
# commands keep their login shell setup and the PR shim stays first on PATH. Each wrapper runs the user's own startup
# file of the same name, from their real ZDOTDIR (FLEET_USER_ZDOTDIR at launch, else $HOME, else the one their
# .zshenv sets), with before.zsh ahead of it and after.zsh behind it.
typeset -g _fleet_zd=${${(%):-%x}:A:h}
typeset -g _fleet_user_zd=${_fleet_user_zd:-${FLEET_USER_ZDOTDIR:-$HOME}}
# issue #673: PATH as this shell got it, before any startup file runs; after.zsh keeps the dirs that were ahead of the
# shim (a test's tmux or fleet stub) ahead of whatever the profile prepends.
typeset -g _fleet_entry_path=${_fleet_entry_path-$PATH}
# issue #1209: which keys this shell was given on purpose, before a startup file can load them
if [[ -n ${FLEET_SECRET_DROP-} ]]; then builtin source ${_fleet_zd:h}/secret-drop.sh; _fleet_secret_mark; fi
builtin source $_fleet_zd/before.zsh
ZDOTDIR=$_fleet_user_zd
[[ -r $ZDOTDIR/.zshenv ]] && builtin source $ZDOTDIR/.zshenv
builtin source $_fleet_zd/after.zsh zshenv

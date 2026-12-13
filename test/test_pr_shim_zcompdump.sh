#!/usr/bin/env bash
# test_pr_shim_zcompdump.sh: issue #690, a zsh started with the PR shim's ZDOTDIR leaves no zsh cache in the kit
# checkout, so `fleet update`'s clean check (git status --porcelain) is not refused for it.
# A copy of lib/pr-shim/zdotdir in a scratch kit dir, a scratch HOME whose .zshrc runs compinit; no tmux, nothing live.
# (1) each way a shell can run compinit while ZDOTDIR is the shim dir (a harness sourcing $HOME/.zshrc by path, as
#     Claude Code's shell snapshot does; a compinit after startup; a second compinit) writes no .zcompdump into the
#     shim dir, and the dump lands in HOME as it would with no shim; a normal interactive start still does too
# (2) compinit still works (completions loaded), an explicit -d still wins, a user's own compinit is left alone
# Issue #693: plain compinit with no tty aborts when compaudit flags an fpath dir (the GitHub ubuntu runner has one), so
# only then do the scratch compinit calls get -u; on a failure the test prints compaudit and zsh's stderr.
# (3) the .gitignore backstop: zsh cache files in the shim dir stay out of porcelain, a real new file there does not
set -u
. "$(dirname "$0")/scrub_secret_env.sh"  # issue #321: no secret-shaped caller vars, umask 077
unset ZDOTDIR FLEET_USER_ZDOTDIR
command -v zsh >/dev/null 2>&1 || { echo "SKIP no zsh on this host"; exit 0; }
SRC=$(cd "$(dirname "$0")/.." && pwd -P)
T=$(mktemp -d "${TMPDIR:-/tmp}/fleet-test-690.XXXXXX"); T=$(cd "$T" && pwd -P)
trap 'rm -rf "${T:?}"' EXIT
fails=0
pass() { printf 'PASS %s\n' "$1"; }
fail() { printf 'FAIL %s\n' "$1"; fails=$((fails + 1)); }
eq() { if [ "$2" = "$3" ]; then pass "$1"; else fail "$1 (want '$3' got '$2')"; fi; }

KIT=$T/kit ZD=$T/kit/lib/pr-shim/zdotdir
mkdir -p "$KIT/lib/pr-shim"
cp -R "$SRC/lib/pr-shim/zdotdir" "$KIT/lib/pr-shim/"
export HOME=$T/home
mkdir -p "$HOME"
AUDIT=$(zsh -fc 'autoload -Uz compaudit; compaudit' </dev/null 2>&1)
CU=
if [ -n "$AUDIT" ]; then
  CU=" -u"
  printf 'NOTE compaudit flags insecure dirs on this host, so the scratch compinit runs with -u (#693): %s\n' \
    "$(printf '%s' "$AUDIT" | tr '\n' ' ')"
fi
printf 'autoload -Uz compinit\ncompinit%s\n' "$CU" > "$HOME/.zshrc"

dumps() { (cd "$1" && ls -A) | grep -c '^\.zcompdump' ; }
clean() { rm -f "${ZD:?}"/.zcompdump* "${HOME:?}"/.zcompdump* "${HOME:?}"/custom-dump*; }
ERR=$T/zsh-stderr
run() { ZDOTDIR=$ZD zsh "$@" </dev/null 2>>"$ERR"; }

# (1) every compinit path; the shim dir must end with no dump and HOME with one
check() {  # name, zsh args...
  local name=$1; shift
  clean
  run "$@" >/dev/null
  eq "$name: no .zcompdump in the shim dir" "$(dumps "$ZD")" 0
  eq "$name: the dump is in HOME" "$(dumps "$HOME")" 1
}
check "harness sources \$HOME/.zshrc by path (zsh -c)" -c 'source $HOME/.zshrc'
check "harness sources \$HOME/.zshrc by path (zsh -lc)" -lc 'source $HOME/.zshrc'
check "compinit after an interactive start" -ic "autoload -Uz compinit; compinit$CU"
check "a second compinit in the same shell" -ic "compinit$CU; compinit$CU"
check "a normal interactive login start" -lic exit

# (2) compinit still loads completions, the wrapper is back after the call, ZDOTDIR is the shim dir again
clean
out=$(run -c 'source $HOME/.zshrc; print -r -- "${#_comps} ${functions[compinit]} $ZDOTDIR"')
case $out in [1-9]*) pass "compinit loaded completions" ;; *) fail "compinit loaded completions (got '$out')" ;; esac
case $out in *_fleet_compinit*) pass "the compinit wrapper is back after the call" ;; *) fail "the compinit wrapper is back after the call (got '$out')" ;; esac
eq "ZDOTDIR is the shim dir after compinit" "${out##* }" "$ZD"
eq "ZDOTDIR is still exported to a child after compinit" "$(run -c 'source $HOME/.zshrc; zsh -c '"'"'print -r -- $ZDOTDIR'"'"'' 2>/dev/null | tail -1)" "$ZD"
clean
mkdir -p "$HOME/zd"; printf 'ZDOTDIR=$HOME/zd\n' > "$HOME/.zshenv"; cp "$HOME/.zshrc" "$HOME/zd/.zshrc"
run -c 'source $HOME/.zshrc' >/dev/null
eq "a user whose .zshenv sets ZDOTDIR: the dump is in their dir" "$(dumps "$HOME/zd")" 1
eq "a user whose .zshenv sets ZDOTDIR: no dump in the shim dir" "$(dumps "$ZD")" 0
rm -rf "${HOME:?}/zd" "${HOME:?}/.zshenv"
clean
run -ic 'compinit -d $HOME/custom-dump'"$CU" >/dev/null
eq "an explicit -d still wins" "$( [ -f "$HOME/custom-dump" ] && echo yes)" yes
eq "an explicit -d leaves no dump in the shim dir" "$(dumps "$ZD")" 0
clean
printf 'compinit() { print USER-COMPINIT; }\n' > "$HOME/.zshenv"
eq "a user's own compinit is left alone" "$(run -c 'source $HOME/.zshrc')" USER-COMPINIT
rm -f "$HOME/.zshenv"

# (3) the .gitignore backstop, in a scratch repo with the kit's .gitignore and the shim dir tracked
cp "$SRC/.gitignore" "$KIT/.gitignore"
git -C "$KIT" init -q
git -C "$KIT" add .gitignore lib
git -C "$KIT" -c user.name=t -c user.email=t@example.invalid commit -qm base
: > "$ZD/.zcompdump"; : > "$ZD/.zcompdump-host-5.9"; : > "$ZD/.zcompdump-host-5.9.zwc"; : > "$ZD/.zsh_history"
mkdir -p "$ZD/.zcompcache" "$ZD/.zsh_sessions"; : > "$ZD/.zcompcache/x"; : > "$ZD/.zsh_sessions/x"
eq "zsh caches in the shim dir stay out of git status --porcelain" "$(git -C "$KIT" status --porcelain)" ""
: > "$ZD/stray.zsh"
eq "a real new file in the shim dir still shows" "$(git -C "$KIT" status --porcelain)" "?? lib/pr-shim/zdotdir/stray.zsh"

[ "$fails" = 0 ] && { echo "ALL PASS"; exit 0; }
echo "compaudit: ${AUDIT:-(nothing flagged)}"
echo "zsh stderr:"; cat "$ERR" 2>/dev/null
echo "$fails FAILED"; exit 1

#!/usr/bin/env bash
# fleet start (bin/fleet-start, issue #917): the first start for a person. Claude's sign-in and its Bypass Permissions
# question are explained and left to them, only the kit's own ~/fleet is marked trusted, and no desk starts before both.
set -u
HERE=$(cd "$(dirname "$0")" && pwd -P); ROOT=$(cd "$HERE/.." && pwd -P)
T=$(mktemp -d); T=$(cd "$T" && pwd -P); trap 'rm -rf "${T:?}"' EXIT
pass=0 fail=0
t() { local l=$1; shift; if "$@"; then echo "PASS $l"; pass=$((pass+1)); else echo "FAIL $l"; fail=$((fail+1)); fi; }
has() { case $1 in *"$2"*) return 0 ;; esac; return 1; }
no() { ! "$@"; }

# a kit whose `fleet` only records its arguments; everything else is the real one
K=$T/kit; mkdir -p "$K/bin" "$T/bin"
cp "$ROOT/bin/fleet-start" "$K/bin/" 2>/dev/null
ln -s "$ROOT/install" "$K/install"; ln -s "$ROOT/lib" "$K/lib"; ln -s "$ROOT/bootstrap.sh" "$K/bootstrap.sh"
printf '#!/usr/bin/env bash\necho "fleet $*" >> "$LOG"\nexit "${DESKS_RC:-0}"\n' > "$K/bin/fleet"
# a claude that is signed in when $HOME/signed exists; opening it does what $PERSON says the person did
cat > "$T/bin/claude" <<'S'
#!/usr/bin/env bash
case "$1 ${2:-}" in "auth status") [ -e "$HOME/signed" ]; exit ;; esac
echo "claude $* in $PWD" >> "$LOG"
case ${PERSON:-} in *signs*) touch "$HOME/signed" ;; esac
case ${PERSON:-} in *accepts*) mkdir -p "$HOME/.claude"; echo '{"skipDangerousModePermissionPrompt": true}' > "$HOME/.claude/settings.json" ;; esac
S
chmod +x "$K/bin/fleet" "$T/bin/claude"
start() { # HOMEDIR PERSON ARGS...: $out, $rc, $LOG
  local h=$1 who=$2; shift 2; mkdir -p "$h"; LOG=$h/log; : > "$LOG"
  out=$(cd "$h" && env -u CLAUDE_CONFIG_DIR -u FLEET_CLAUDE_JSON -u FLEET_DIR -u FLEET_ROLE -u FLEET_CLAUDE_BIN -u FLEET_CONFIG_DIR -u CODEX_HOME HOME="$h" PATH="$T/bin:$PATH" LOG="$LOG" PERSON="$who" \
    DESKS_RC="${DESKS_RC:-0}" FLEET_START_NO_TTY="${NOTTY:-1}" FLEET_STATE="$h/state" bash "$K/bin/fleet-start" "$@" 2>&1 < /dev/null); rc=$?
}
trusted() { jq -e --arg d "$2" '.projects[$d].hasTrustDialogAccepted == true' "$1/.claude.json" >/dev/null 2>&1; }

H=$T/new; start "$H" "signs accepts"
t "a first start exits 0" test "$rc" = 0
t "Claude opens once, in ~/fleet, in the mode the desks use" grep -qx "claude --permission-mode bypassPermissions in $H/fleet" "$H/log"
t "then the desks start in ~/fleet" test "$(tail -1 "$H/log")" = "fleet desks up --dir $H/fleet"
t "~/fleet is marked trusted" trusted "$H" "$H/fleet"
t "the home folder is not" no trusted "$H" "$H"
for w in "Sign in with your own Claude account" "Bypass Permissions mode" "Down arrow" "Yes, I accept" "/exit"; do t "it explains: $w" has "$out" "$w"; done

start "$H" "" --cli claude
t "a later start opens no Claude" test "$(cat "$H/log")" = "fleet desks up --dir $H/fleet --cli claude"
t "and explains nothing again" no has "$out" "Down arrow"

H=$T/nosign; start "$H" ""
t "not signed in: exit 1 and says what to run" bash -c '[ "$1" = 1 ] && case $2 in *"not signed in yet"*"fleet start"*) ;; *) exit 1 ;; esac' _ "$rc" "$out"
t "not signed in: no desk" no grep -q "desks up" "$H/log"
H=$T/noaccept; start "$H" signs
t "mode not accepted: exit 1, no desk" bash -c '[ "$1" = 1 ] && ! grep -q "desks up" "$2"' _ "$rc" "$H/log"
t "the kit never writes the acceptance itself" no grep -rqs skipDangerousModePermissionPrompt "$H/.claude" "$H/.claude.json"

H=$T/notty; NOTTY=0 start "$H" "signs accepts"
t "no terminal: Claude is not opened" bash -c '[ "$1" = 1 ] && [ ! -s "$2" ]' _ "$rc" "$H/log"

H=$T/named; mkdir -p "$H/mine"; start "$H" "signs accepts" --dir "$H/mine"
t "a folder the person names is not trusted for them" no trusted "$H" "$H/mine"
t "and the desks use it" test "$(tail -1 "$H/log")" = "fleet desks up --dir $H/mine"

H=$T/new; DESKS_RC=3 start "$H" ""
t "a failed desk start keeps its exit code and says what to run" bash -c '[ "$1" = 3 ] && case $2 in *"fleet start"*) ;; *) exit 1 ;; esac' _ "$rc" "$out"

out=$(env -u FLEET_ROLE FLEET_STATE="$T/state" bash "$ROOT/bin/fleet" start --help 2>&1); rc=$?
t "fleet start is a fleet command" bash -c '[ "$1" = 0 ] && case $2 in *"~/fleet"*) ;; *) exit 1 ;; esac' _ "$rc" "$out"
out=$(FLEET_ROLE=worker FLEET_STATE="$T/state" HOME="$T/role" PATH="$T/bin:$PATH" LOG="$T/rolelog" bash "$ROOT/bin/fleet" start 2>&1 < /dev/null); rc=$?
t "a worker lane can't run it" bash -c '[ "$1" != 0 ] && case $2 in *"can'\''t start"*) ;; *) exit 1 ;; esac' _ "$rc" "$out"

echo "$pass PASS, $fail FAIL"; [ "$fail" = 0 ]

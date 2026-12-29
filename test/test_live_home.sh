#!/usr/bin/env bash
# Issue #309: the live-test home guard (test/live_home.sh, test/live_home.py) against a fake home (LIVE_HOME_REAL), so
# it is seen failing on each kind of change and passing when nothing changed. No real CLI runs; the real HOME is not
# read. Exit 1 on any FAIL.
set -u
HERE=$(cd "$(dirname "$0")" && pwd -P)
T=$(mktemp -d "${TMPDIR:-/tmp}/fleetlivehome.XXXXXX"); T=$(cd "$T" && pwd -P)
trap 'rm -rf "${T:?}"' EXIT
export LIVE_HOME_REAL=$T/home
. "$HERE/live_home.sh"
FAILS=0
t() { local label=$1; shift; if "$@" >/dev/null 2>&1; then echo "PASS $label"; else echo "FAIL $label"; FAILS=$((FAILS+1)); fi; }
not() { ! "$@"; }
exp_in() { python3 -c 'import time, sys; print(int((time.time() + int(sys.argv[1]) * 60) * 1000))' "$1"; }
# a fresh fake home and a scratch dir S (the live test's T) per case
fresh() {
  rm -rf "${T:?}/home" "${T:?}/s"; mkdir -p "$T/home/.claude/projects/-other" "$T/home/.claude/sessions" \
    "$T/home/.codex/rules" "$T/home/.kiro/agents" "$T/home/.config/opencode" "$T/s"
  printf '{"hasCompletedOnboarding":true,"lastOnboardingVersion":"9.9.9","oauthAccount":{"a":1},"projects":{"/x":{}}}' \
    > "$T/home/.claude.json"
  printf '{"claudeAiOauth":{"accessToken":"fake","expiresAt":%s}}' "$(exp_in 120)" > "$T/home/.claude/.credentials.json"
  echo '{}' > "$T/home/.claude/settings.json"; echo 'model = "x"' > "$T/home/.codex/config.toml"
  echo 'r' > "$T/home/.codex/rules/default.rules"; echo '{}' > "$T/home/.kiro/agents/a.json"
  echo '{}' > "$T/home/.config/opencode/opencode.json"
  printf '{"tokens":{},"last_refresh":"%s"}' "$(date -u +%Y-%m-%dT%H:%M:%S.000000Z)" > "$T/home/.codex/auth.json"
  S=$T/s; live_home_begin "$S"
}
addkey() { python3 -c 'import json, sys; p = sys.argv[1]; d = json.load(open(p)); d["projects"][sys.argv[2]] = {}
json.dump(d, open(p, "w"))' "$T/home/.claude.json" "$1"; }
bump() { sleep 0.01; touch "$1"; }

fresh
t "no change: the check passes" live_home_end
out=$(live_home_end); t "  one PASS line per check, no FAIL" bash -c '! printf "%s" "$1" | grep -q FAIL && [ "$(printf "%s\n" "$1" | grep -c "^PASS")" = 4 ]' _ "$out"

fresh; addkey "$S/work"
t "a projects key under the scratch dir (a trust prompt answered in the real home): FAIL" not live_home_end
out=$(live_home_end); t "  it names the key" bash -c 'printf "%s" "$1" | grep -q "FAIL.*added: $2/work"' _ "$out" "$S"

fresh; addkey /elsewhere/lane
t "a projects key another session added: not this test's change, PASS" live_home_end
out=$(live_home_end); t "  listed as a note" bash -c 'printf "%s" "$1" | grep -q "note: 1 projects key"' _ "$out"

fresh; t "~/.claude.json rewritten by live sessions (mtime only): PASS" bash -c 'sleep 0.01; touch "$1"; . "$2"; live_home_end' _ "$T/home/.claude.json" "$HERE/live_home.sh"

for f in .claude/settings.json .claude/.credentials.json .codex/config.toml .codex/auth.json .codex/rules/default.rules \
         .kiro/agents/a.json .config/opencode/opencode.json; do
  fresh; bump "$T/home/$f"
  t "mtime of $f changed: FAIL" not live_home_end
done
fresh; mkdir -p "$T/home/.local/share/opencode"; echo '{}' > "$T/home/.local/share/opencode/state.json"
t "file added under .local/share/opencode: FAIL" not live_home_end
# #779: OpenCode runtime state (the SQLite db and journals, logs, the TUI state dir) is written by every OpenCode
# session on the box, so a change alone is not this test's; one that names the scratch dir is a leak and FAILs
oc_runtime() {  # oc_runtime: a fake home with an auth file, a db and its journals, a log, and the TUI state dir
  rm -rf "${T:?}/home" "${T:?}/s"; mkdir -p "$T/home/.local/share/opencode/log" "$T/home/.local/state/opencode" "$T/s"
  echo '{"p":{"type":"api","key":"fake"}}' > "$T/home/.local/share/opencode/auth.json"
  printf 'SQLite format 3\0/other/lane/work' > "$T/home/.local/share/opencode/opencode.db"
  : > "$T/home/.local/share/opencode/opencode.db-wal"; printf 'shm' > "$T/home/.local/share/opencode/opencode.db-shm"
  echo 'old' > "$T/home/.local/share/opencode/log/a.log"; echo '{}' > "$T/home/.local/state/opencode/kv.json"
  S=$T/s; live_home_begin "$S"
}
oc_runtime; printf 'shm2' > "$T/home/.local/share/opencode/opencode.db-shm"
printf '/other/lane/work' >> "$T/home/.local/share/opencode/opencode.db-wal"
echo '{"x":1}' > "$T/home/.local/state/opencode/kv.json"; echo 'new' > "$T/home/.local/share/opencode/log/b.log"
t "another OpenCode session writes the db-shm, db-wal, a log and the TUI state: PASS" live_home_end
out=$(live_home_end); t "  listed as a note naming the db-shm" bash -c 'printf "%s" "$1" | grep -q "note: 4 OpenCode runtime file.*opencode.db-shm"' _ "$out"
for f in .local/share/opencode/opencode.db-wal .local/share/opencode/opencode.db .local/share/opencode/log/a.log \
         .local/state/opencode/kv.json .local/state/opencode/new.json; do
  oc_runtime; printf '{"directory":"%s/live/work"}' "$S" >> "$T/home/$f"
  t "the test's own session leaks into $f (it names the scratch dir): FAIL" not live_home_end
  out=$(live_home_end); t "  it names $f" bash -c 'printf "%s" "$1" | grep -q "FAIL.*runtime file.*found in: $2"' _ "$out" "$f"
done
oc_runtime; bump "$T/home/.local/share/opencode/auth.json"
t "OpenCode auth.json changed (credentials stay compared by hash and mtime): FAIL" not live_home_end
fresh; echo '{"x":1}' > "$T/home/.kiro/agents/new.json"
t "a file added under a watched dir (.kiro/agents): FAIL" not live_home_end
fresh; ln -s "$T/target.json" "$T/home/.claude/settings.local.json"; echo '{}' > "$T/target.json"
live_home_begin "$S"; bump "$T/target.json"
t "a watched file that is a link: the target's change is seen (links followed): FAIL" not live_home_end

fresh; mkdir -p "$T/home/.claude/projects/$(printf '%s' "$S/work" | sed 's#[^A-Za-z0-9]#-#g')"
t "a transcript dir for the scratch dir under the real ~/.claude/projects: FAIL" not live_home_end
fresh; printf '{"cwd":"%s/work"}' "$S" > "$T/home/.claude/sessions/123.json"
t "a real ~/.claude/sessions file naming the scratch dir: FAIL" not live_home_end

# ---- the scratch claude home
fresh; ( live_home_claude "$S/cfg" "$S/work" >/dev/null; echo "$CLAUDE_CONFIG_DIR $FLEET_CLAUDE_HOME" > "$S/env" )
t "claude-home: exports CLAUDE_CONFIG_DIR and FLEET_CLAUDE_HOME" test "$(cat "$S/env")" = "$S/cfg $S/cfg"
t "  the credentials are a copy, not a link" bash -c '[ -f "$1" ] && [ ! -L "$1" ] && cmp -s "$1" "$2"' _ "$S/cfg/.credentials.json" "$T/home/.claude/.credentials.json"
t "  the copy is read-only (mode 400)" test "$(stat -c %a "$S/cfg/.credentials.json" 2>/dev/null || stat -f %Lp "$S/cfg/.credentials.json")" = 400
t "  the work dir is pre-trusted and onboarding is done" jq -e --arg w "$S/work" '.projects[$w].hasTrustDialogAccepted and .hasCompletedOnboarding and .lastOnboardingVersion == "9.9.9"' "$S/cfg/.claude.json"
t "  the bypass prompt is pre-accepted" jq -e '.skipDangerousModePermissionPrompt' "$S/cfg/settings.json"
t "  nothing was written to the real home: PASS" live_home_end
t "  and the check removed the login copy" test ! -e "$S/cfg/.credentials.json"
t "  a second check is a no-op: PASS" live_home_end
fresh; live_home_claude "$S/cfg" "$S/work" >/dev/null
chmod 600 "$S/cfg/.credentials.json"; echo '{"claudeAiOauth":{"accessToken":"refreshed"}}' > "$S/cfg/.credentials.json"
t "a token refresh in the scratch copy: FAIL" not live_home_end
t "  the refreshed copy is removed too" test ! -e "$S/cfg/.credentials.json"
fresh; ln -s "$T/home/.claude/.credentials.json" "$S/cfg-link" 2>/dev/null; mkdir -p "$S/cfg2"; ln -s "$T/elsewhere" "$S/cfg2/.credentials.json"
t "claude-home refuses to write through a link at the copy's path" not live_home_claude "$S/cfg2" "$S/work"
t "  and nothing was written through it" test ! -e "$T/elsewhere"
fresh; printf '{"claudeAiOauth":{"accessToken":"fake","expiresAt":%s}}' "$(exp_in 10)" > "$T/home/.claude/.credentials.json"
live_home_begin "$S"
out=$(live_home_claude "$S/cfg" "$S/work"); rc=$?
t "claude-home: a token expiring within 45 min skips (rc 2) with the reason" bash -c '[ "$2" = 2 ] && printf "%s" "$1" | grep -q "expires within 45 min"' _ "$out" "$rc"
t "  and leaves no scratch copy behind" test ! -e "$S/cfg/.credentials.json"
fresh; rm "$T/home/.claude/.credentials.json"; live_home_begin "$S"
out=$(live_home_claude "$S/cfg" "$S/work"); rc=$?
t "claude-home: no credentials file and no keychain item skips (rc 2) with the reason" bash -c '[ "$2" = 2 ] && printf "%s" "$1" | grep -q "no claude login"' _ "$out" "$rc"

# ---- #311: the login from the macOS keychain when the file is stale or missing. A stand-in for security
# (LIVE_HOME_SECURITY) prints $T/kc.json, the keychain item, and logs its argv; the real keychain is never read.
cat > "$T/security" <<'SEC'
#!/bin/sh
printf '%s\n' "$*" >> "$(dirname "$0")/kc.args"
[ -f "$(dirname "$0")/kc.json" ] || exit 44
cat "$(dirname "$0")/kc.json"
SEC
chmod +x "$T/security"
kc() { printf '{"claudeAiOauth":{"accessToken":"%s","refreshToken":"r","expiresAt":%s}}' "$1" "$(exp_in "$2")" > "$T/kc.json"; }
stale() { printf '{"claudeAiOauth":{"accessToken":"old","expiresAt":%s}}' "$(exp_in -60)" > "$T/home/.claude/.credentials.json"; }
fresh; stale; kc kc-secret-tok 300; rm -f "$T/kc.args"; live_home_begin "$S"
out=$(LIVE_HOME_SECURITY=$T/security python3 "$HERE/live_home.py" claude-home "$S/cfg" "$S/work" 2>&1); rc=$?
t "claude-home: a stale file and a fresh keychain login: rc 0, the copy holds the keychain's login" bash -c '[ "$2" = 0 ] && jq -e ".claudeAiOauth.accessToken == \"kc-secret-tok\"" "$1"' _ "$S/cfg/.credentials.json" "$rc"
t "  the copy is read-only (mode 400)" test "$(stat -c %a "$S/cfg/.credentials.json" 2>/dev/null || stat -f %Lp "$S/cfg/.credentials.json")" = 400
t "  it asked for the Claude Code-credentials item with -w" grep -qx 'find-generic-password -s Claude Code-credentials -w' "$T/kc.args"
t "  the secret is never printed" bash -c '! printf "%s" "$1" | grep -q kc-secret-tok' _ "$out"
t "  the real credentials file is unchanged" jq -e '.claudeAiOauth.accessToken == "old"' "$T/home/.claude/.credentials.json"
t "  nothing was written to the real home: PASS, and the copy is removed" bash -c '. "$1"; live_home_end && [ ! -e "$2" ]' _ "$HERE/live_home.sh" "$S/cfg/.credentials.json"
fresh; rm "$T/home/.claude/.credentials.json"; kc kc-tok2 300; live_home_begin "$S"
LIVE_HOME_SECURITY=$T/security python3 "$HERE/live_home.py" claude-home "$S/cfg" "$S/work" >/dev/null 2>&1; rc=$?
t "claude-home: no credentials file and a fresh keychain login: rc 0 from the keychain" bash -c '[ "$2" = 0 ] && jq -e ".claudeAiOauth.accessToken == \"kc-tok2\"" "$1"' _ "$S/cfg/.credentials.json" "$rc"
t "  and the real home gained no credentials file" test ! -e "$T/home/.claude/.credentials.json"
live_home_end >/dev/null
fresh; kc kc-other 300; rm -f "$T/kc.args"; live_home_begin "$S"
LIVE_HOME_SECURITY=$T/security python3 "$HERE/live_home.py" claude-home "$S/cfg" "$S/work" >/dev/null 2>&1
t "claude-home: a fresh file wins and the keychain is not read" bash -c 'cmp -s "$1" "$2" && [ ! -e "$3" ]' _ "$S/cfg/.credentials.json" "$T/home/.claude/.credentials.json" "$T/kc.args"
live_home_end >/dev/null
fresh; stale; kc kc-soon 10; live_home_begin "$S"
out=$(LIVE_HOME_SECURITY=$T/security python3 "$HERE/live_home.py" claude-home "$S/cfg" "$S/work"); rc=$?
t "claude-home: stale file and a keychain login expiring within 45 min skips (rc 2), no copy" bash -c '[ "$2" = 2 ] && printf "%s" "$1" | grep -q "expires within 45 min" && [ ! -e "$3" ]' _ "$out" "$rc" "$S/cfg/.credentials.json"
fresh; stale; kc kc-off 300; live_home_begin "$S"
out=$(LIVE_HOME_KEYCHAIN=off LIVE_HOME_SECURITY=$T/security python3 "$HERE/live_home.py" claude-home "$S/cfg" "$S/work"); rc=$?
t "claude-home: LIVE_HOME_KEYCHAIN=off never reads the keychain (rc 2)" test "$rc" = 2
fresh; stale; live_home_begin "$S"
out=$(env -u LIVE_HOME_SECURITY python3 "$HERE/live_home.py" claude-home "$S/cfg" "$S/work"); rc=$?
t "claude-home: a fake LIVE_HOME_REAL without a stand-in never reads the real keychain (rc 2)" test "$rc" = 2
# --dead-refresh (#1170): from the file and from the keychain, and there is no way back to a full copy
fresh; printf '{"claudeAiOauth":{"accessToken":"fake-a","refreshToken":"fake-r","expiresAt":%s}}' "$(exp_in 90)" > "$T/home/.claude/.credentials.json"; live_home_begin "$S"
out=$( live_home_claude "$S/cfg" --dead-refresh "$S/work" ); rc=$?
t "claude-home --dead-refresh: makes the copy, says nothing" bash -c '[ "$1" = 0 ] && [ -z "$2" ]' _ "$rc" "$out"
t "  only the refresh token differs from the real login" python3 -c 'import json, sys
a, b = (json.load(open(p))["claudeAiOauth"] for p in sys.argv[1:])
assert a.pop("refreshToken") == "fake-r" and b.pop("refreshToken") == "not-a-real-refresh-token" and a == b' "$T/home/.claude/.credentials.json" "$S/cfg/.credentials.json"
t "  the work dir is trusted, and the flag is no dir" jq -e --arg w "$S/work" '.projects | keys == [$w]' "$S/cfg/.claude.json"
t "  the check passes and takes the copy away" bash -c '. "$1"; live_home_end && [ ! -e "$2" ]' _ "$HERE/live_home.sh" "$S/cfg/.credentials.json"
fresh; printf '{"claudeAiOauth":{"accessToken":"fake-a","expiresAt":%s}}' "$(exp_in 90)" > "$T/home/.claude/.credentials.json"; live_home_begin "$S"
out=$( live_home_claude "$S/cfg" --dead-refresh "$S/work" ); rc=$?
t "claude-home --dead-refresh: a login it can't change is not copied (rc 2)" bash -c '[ "$1" = 2 ] && [ ! -e "$2" ] && printf "%s" "$3" | grep -q "no refresh token to take out"' _ "$rc" "$S/cfg/.credentials.json" "$out"
# --no-login (#395): the caller has a token of its own, so no login is read or copied
fresh; printf '{"hasCompletedOnboarding":true,"lastOnboardingVersion":"9.9.9","oauthAccount":{"emailAddress":"x"},"userID":"u"}' > "$T/home/.claude.json"; live_home_begin "$S"
printf '#!/bin/sh\ntouch "%s"\n' "$S/asked" > "$S/security"; chmod +x "$S/security"
LIVE_HOME_SECURITY=$S/security python3 "$HERE/live_home.py" claude-home "$S/cfg" --no-login "$S/work"; rc=$?
t "claude-home --no-login: no credentials file, and the keychain is not asked" bash -c '[ "$1" = 0 ] && [ ! -e "$2/.credentials.json" ] && [ ! -e "$3" ]' _ "$rc" "$S/cfg" "$S/asked"
t "  the work dir is trusted, onboarding is done and no account is named" jq -e --arg w "$S/work" '(.projects | keys == [$w]) and .lastOnboardingVersion == "9.9.9" and (has("oauthAccount") or has("userID") | not)' "$S/cfg/.claude.json"

# ---- the scratch codex home
fresh; ( live_home_codex "$S/cx" >/dev/null; echo "$CODEX_HOME" > "$S/env" )
t "codex-home: exports CODEX_HOME, auth.json a copy not a link" bash -c '[ "$(cat "$1")" = "$2" ] && [ ! -L "$2/auth.json" ] && cmp -s "$2/auth.json" "$3"' _ "$S/env" "$S/cx" "$T/home/.codex/auth.json"
t "  nothing was written to the real home: PASS" live_home_end
t "  and the check removed the auth.json copy" test ! -e "$S/cx/auth.json"
# --dead-refresh (#1170): everything but the refresh token is the real login's, and there is no way back to a full copy
fresh; printf '{"tokens":{"access_token":"fake-a","refresh_token":"fake-r","account_id":"i"},"last_refresh":"%s"}' "$(date -u +%Y-%m-%dT%H:%M:%S.000000Z)" > "$T/home/.codex/auth.json"; live_home_begin "$S"
out=$(live_home_codex "$S/cx" --dead-refresh); rc=$?
t "codex-home --dead-refresh: makes the copy, says nothing" bash -c '[ "$1" = 0 ] && [ -z "$2" ]' _ "$rc" "$out"
t "  only the refresh token differs from the real login" python3 -c 'import json, sys
a, b = (json.load(open(p)) for p in sys.argv[1:])
assert a["tokens"].pop("refresh_token") == "fake-r" and b["tokens"].pop("refresh_token") == "not-a-real-refresh-token" and a == b' "$T/home/.codex/auth.json" "$S/cx/auth.json"
t "  its owner alone can read it" python3 -c 'import os, sys; assert os.stat(sys.argv[1]).st_mode & 0o777 == 0o600' "$S/cx/auth.json"
t "  the check passes and takes the copy away" bash -c '. "$1"; live_home_end && [ ! -e "$2" ]' _ "$HERE/live_home.sh" "$S/cx/auth.json"
fresh; out=$(live_home_codex "$S/cx" --dead-refresh); rc=$?  # this fake login has no refresh token
t "codex-home --dead-refresh: a login it can't change is not copied (rc 2)" bash -c '[ "$1" = 2 ] && [ ! -e "$2" ] && printf "%s" "$3" | grep -q "no refresh token to take out"' _ "$rc" "$S/cx/auth.json" "$out"

fresh; live_home_codex "$S/cx" >/dev/null
echo '{"tokens":{"x":1}}' > "$S/cx/auth.json"
t "a codex refresh in the scratch copy: FAIL" not live_home_end
fresh; echo secret > "$S/own.json"; python3 "$HERE/live_home.py" record "$S/own.json"
t "record: a caller's own copy is hashed (PASS) and removed" bash -c '. "$1"; live_home_end && [ ! -e "$2" ]' _ "$HERE/live_home.sh" "$S/own.json"
fresh; printf '{"last_refresh":"2020-01-01T00:00:00.000000Z"}' > "$T/home/.codex/auth.json"; live_home_begin "$S"
out=$(live_home_codex "$S/cx"); rc=$?
t "codex-home: a login due for refresh skips (rc 2) with the reason" bash -c '[ "$2" = 2 ] && printf "%s" "$1" | grep -q "last_refresh over 7 days"' _ "$out" "$rc"

echo "FAILS=$FAILS"
[ "$FAILS" = 0 ]

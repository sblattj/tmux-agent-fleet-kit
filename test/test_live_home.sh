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
out=$(live_home_end); t "  one PASS line per check, no FAIL" bash -c '! printf "%s" "$1" | grep -q FAIL && [ "$(printf "%s\n" "$1" | grep -c "^PASS")" = 3 ]' _ "$out"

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
t "  the copy is read-only (mode 400)" test "$(stat -f %Lp "$S/cfg/.credentials.json" 2>/dev/null || stat -c %a "$S/cfg/.credentials.json")" = 400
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
t "claude-home: no credentials file skips (rc 2) with the reason" bash -c '[ "$2" = 2 ] && printf "%s" "$1" | grep -q "keychain-only"' _ "$out" "$rc"

# ---- the scratch codex home
fresh; ( live_home_codex "$S/cx" >/dev/null; echo "$CODEX_HOME" > "$S/env" )
t "codex-home: exports CODEX_HOME, auth.json a copy not a link" bash -c '[ "$(cat "$1")" = "$2" ] && [ ! -L "$2/auth.json" ] && cmp -s "$2/auth.json" "$3"' _ "$S/env" "$S/cx" "$T/home/.codex/auth.json"
t "  nothing was written to the real home: PASS" live_home_end
t "  and the check removed the auth.json copy" test ! -e "$S/cx/auth.json"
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

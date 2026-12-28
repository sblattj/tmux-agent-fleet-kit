# live_home.sh: sourced by every live test (#309). The real CLI homes (~/.claude.json, ~/.claude, ~/.codex, ~/.kiro,
# ~/.config) are only read: live_home_begin fingerprints them, live_home_end fails the test when they changed, and
# live_home_claude / live_home_codex give the real CLIs a scratch home with a read-only copy of the login.
#   live_home_begin T             call right after T (the test's scratch dir) exists
#   live_home_claude DIR [--dead-refresh] TRUST..  scratch CLAUDE_CONFIG_DIR (and FLEET_CLAUDE_HOME) at DIR, TRUST dirs pre-trusted;
#                                 the login comes from ~/.claude/.credentials.json, or the macOS keychain when that
#                                 file is stale or missing (#311); returns 2 and prints the reason when claude cannot be
#                                 isolated (the caller skips)
#   live_home_codex DIR [--dead-refresh]
#                                 scratch CODEX_HOME at DIR with a copy of auth.json; returns 2 with the reason. With
#                                 --dead-refresh the copy can't renew itself (#1170)
#   live_home_end                 in the EXIT cleanup, before T is removed: PASS/FAIL lines, returns 1 on a change
# Self-test: test/test_live_home.sh.
LIVE_HOME_PY=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd -P)/live_home.py
live_home_begin() {
  export LIVE_HOME_SNAPDIR=$1
  python3 "$LIVE_HOME_PY" snapshot "$1/live-home.snap.json" "$1"
}
live_home_claude() {
  local d=$1; shift
  python3 "$LIVE_HOME_PY" claude-home "$d" "$@" || return $?
  export CLAUDE_CONFIG_DIR=$d FLEET_CLAUDE_HOME=$d
}
live_home_codex() {
  python3 "$LIVE_HOME_PY" codex-home "$@" || return $?
  export CODEX_HOME=$1
}
live_home_end() {
  [ -n "${LIVE_HOME_SNAPDIR:-}" ] && [ -f "$LIVE_HOME_SNAPDIR/live-home.snap.json" ] || return 0
  python3 "$LIVE_HOME_PY" check "$LIVE_HOME_SNAPDIR/live-home.snap.json"
}

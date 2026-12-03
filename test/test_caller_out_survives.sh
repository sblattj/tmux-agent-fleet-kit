#!/usr/bin/env bash
# Issue #325: a test's cleanup removes only dirs the test created, never one named by a variable it inherited.
# CI hands run_all its log dir as $OUT (tests.yml: OUT=$RUNNER_TEMP/tafk-tests), and test_acp_codex.sh used to
# rm -rf "$OUT" at exit whenever it was set, deleting run_all's logs mid-run (results.tsv missing, the step red).
# Runs test_acp_codex.sh (stub part, about 10 s) with OUT pointing at a canary dir, then checks the dir survived.
# Exit 1 on any FAIL.
set -u
HERE=$(cd "$(dirname "$0")" && pwd -P)
T=$(mktemp -d "${TMPDIR:-/tmp}/fleetcallerout.XXXXXX")
trap 'rm -rf "${T:?}"' EXIT
FAILS=0
t() { # label cmd...
  local label=$1; shift
  if "$@" >/dev/null 2>&1; then echo "PASS $label"; else echo "FAIL $label"; FAILS=$((FAILS+1)); fi
}

mkdir -p "$T/caller-out"; printf 'keep\n' > "$T/caller-out/canary"
OUT=$T/caller-out bash "$HERE/test_acp_codex.sh" > "$T/acp_codex.log" 2>&1; rc=$?
t "test_acp_codex.sh with an inherited OUT: it ran green (exit $rc)" test "$rc" = 0 || sed 's/^/    /' "$T/acp_codex.log" | grep -E 'FAIL|==' >&2
t "test_acp_codex.sh with an inherited OUT: it ran its checks (control, not vacuous)" grep -q '^PASS ' "$T/acp_codex.log"
t "test_acp_codex.sh with an inherited OUT: the caller's dir survived its cleanup" test -f "$T/caller-out/canary"

echo "== $FAILS failure(s)"
[ "$FAILS" = 0 ]

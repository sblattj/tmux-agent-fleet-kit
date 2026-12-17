#!/usr/bin/env bash
# test/release_gate_linux_leg.sh (refs #646): argument and exit handling against a fake orb/orbctl
# (test/stubs/orb-gate-fake.py), so it runs anywhere, OrbStack or not. Every case checks the contract: exit 0 only
# with the last line "GATE-LEG linux PASS <sha> <secs>s", else exit 1 with "GATE-LEG linux FAIL ...".
# TAFK_GATE_REAL=1 adds one real run of two small test files in the OrbStack machine (a Mac with OrbStack only).
set -uo pipefail
# the caller's gate knobs never reach a leg run here (a gate started with TAFK_GATE_MACHINE pinned runs this file in its Mac leg, #828);
# TAFK_GATE_REAL stays, it turns on the real run at the end
unset TAFK_GATE_TESTS TAFK_GATE_MACHINE TAFK_GATE_ARCH TAFK_GATE_PARTS TAFK_GATE_JOBS TAFK_GATE_CONCURRENCY TAFK_GATE_TIMEOUT \
  TAFK_GATE_KEEP_RUN TAFK_GATE_REAP FLEET_TEST_LOCK_ANY
HERE=$(cd "$(dirname "$0")" && pwd)
LEG="$HERE/release_gate_linux_leg.sh"
T=$(mktemp -d "${TMPDIR:-/tmp}/tafk-test-gate-linux.XXXXXX")
trap 'rm -rf "${T:?}"' EXIT
fails=0
ok() { echo "ok   $1"; }
bad() { echo "FAIL $1"; fails=$((fails + 1)); }
# a failed check says what the leg did, so a red under load explains itself
check() {
  if eval "$2"; then ok "$1"; else
    bad "$1"
    printf '     rc=%s last=%s\n' "${RC:-}" "${LAST:-}"
    printf '%s\n' "${CALLS:-}" | head -n 3 | sed 's/^/     call: /'
  fi
}

# a small repo with two commits and a tag, so the bundle must carry the commit and the tags
REPO="$T/repo"
git init -q "$REPO"
git -C "$REPO" -c user.name=t -c user.email=t@example.invalid commit -q --allow-empty -m one
git -C "$REPO" tag v0.0.1
git -C "$REPO" -c user.name=t -c user.email=t@example.invalid commit -q --allow-empty -m two
SHA=$(git -C "$REPO" rev-parse HEAD)

# PATH without any real orb/orbctl, then the fake in front
CLEAN=
IFS=: read -r -a dirs <<< "$PATH"
for d in "${dirs[@]}"; do
  [ -n "$d" ] && [ ! -e "$d/orb" ] && [ ! -e "$d/orbctl" ] && CLEAN="${CLEAN:+$CLEAN:}$d"
done
mkdir -p "$T/fakebin"
ln -s "$HERE/stubs/orb-gate-fake.py" "$T/fakebin/orb"
ln -s "$HERE/stubs/orb-gate-fake.py" "$T/fakebin/orbctl"

n=0
# run_leg NAME [VAR=VAL ...] -- ARGS...: one fresh fake box per run; sets OUT, RC, LAST, CALLS, LOGDIR
run_leg() {
  if [ "${SAME_BOX:-}" != 1 ]; then
    n=$((n + 1))
    export FAKE_ORB_DIR="$T/box$n"
    mkdir -p "$FAKE_ORB_DIR/home"
  fi
  : > "$FAKE_ORB_DIR/calls.log"
  LOGDIR="$T/logs$n"
  local envs=()
  while [ "$#" -gt 0 ] && [ "$1" != -- ]; do envs+=("$1"); shift; done
  shift
  OUT=$(env -u TAFK_GATE_TESTS -u TAFK_GATE_MACHINE -u TAFK_GATE_ARCH -u TAFK_GATE_PARTS -u TAFK_GATE_JOBS \
    -u TAFK_GATE_CONCURRENCY -u TAFK_GATE_TIMEOUT -u TAFK_GATE_KEEP_RUN -u TAFK_GATE_REAP -u FLEET_TEST_LOCK_ANY \
    PATH="$T/fakebin:$CLEAN" TAFK_GATE_REPO="$REPO" ${envs[@]+"${envs[@]}"} bash "$LEG" "$@" 2>&1)
  RC=$?
  LAST=$(printf '%s\n' "$OUT" | grep -v '^$' | tail -n 1)
  CALLS=$(cat "$FAKE_ORB_DIR/calls.log" 2>/dev/null)
}
pass_line() { [[ "$LAST" =~ ^GATE-LEG\ linux\ PASS\ $SHA\ [0-9]+s$ ]]; }
fail_line() { [[ "$LAST" =~ ^GATE-LEG\ linux\ FAIL\ $1\ [0-9]+s$ ]]; }
has() { grep -qF -- "$1" <<< "$CALLS"; }

# 1. a green suite on a box with no machine: create it isolated, provision, upload, run 26 parts, fetch, clean up
run_leg -- "$SHA" "$T/logs-first"
LOGDIR="$T/logs-first"
check "pass: exit 0" '[ "$RC" -eq 0 ]'
check "pass: last line PASS with the full sha" pass_line
check "pass: machine created isolated, network too, as ubuntu 26.04, user tafk" 'has "orb create --isolated --isolate-network -u tafk ubuntu:26.04 tafk-gate-ubuntu2604"'
check "pass: provisioned as root with the CI node and bun, and Playwright's chromium" 'has "provision m=tafk-gate-ubuntu2604 bash -s -- 24.22.3 1.4.5 1.65.2"'
check "pass: the bundle holds the commit and the tag" 'has "refs/heads/gate,refs/tags/v0.0.1"'
check "pass: inner run under env -i in its own session, with 26 parts at -j 4, two at a time" 'has "inner m=tafk-gate-ubuntu2604 envi=True setsid=True args=$SHA 26 4 2 6600"'
check "pass: logs fetched into LOGDIR/out" '[ "$(cat "$LOGDIR/out/rc")" = 0 ] && [ -s "$LOGDIR/leg.log" ]'
check "pass: leg.log ends with the same GATE-LEG line" '[ -n "$LAST" ] && [ "$(tail -n 1 "$LOGDIR/leg.log")" = "$LAST" ]'
check "pass: the log says the leg is not the amd64 confirmation" 'grep -q "GitHub Actions on the tag stays the amd64 confirmation" "$LOGDIR/leg.log"'
check "pass: run dir removed inside the machine" 'has "stop m=tafk-gate-ubuntu2604" && [ -z "$(ls "$FAKE_ORB_DIR/home/tafk-gate" 2>/dev/null)" ]'
check "pass: the source repo got no new ref" '[ "$(git -C "$REPO" for-each-ref | wc -l | tr -d " ")" = 2 ]'

# 1b. issue #675: fleet release-gate's machine pool lock (FLEET_TEST_LOCK_ANY) names the machine; TAFK_GATE_MACHINE wins
run_leg FLEET_TEST_LOCK_ANY=orbstack:tafk-gate-ubuntu2604-2 -- "$SHA" "$T/logs-pool"
check "pool: the machine the gate's lock names is created and used" 'pass_line && has "orb create --isolated --isolate-network -u tafk ubuntu:26.04 tafk-gate-ubuntu2604-2" && has "inner m=tafk-gate-ubuntu2604-2 "'
run_leg FLEET_TEST_LOCK_ANY=orbstack:tafk-gate-ubuntu2604-2 TAFK_GATE_MACHINE=tafk-gate-pinned -- "$SHA" "$T/logs-pinned"
check "pool: TAFK_GATE_MACHINE still wins over the pool lock" 'pass_line && has "inner m=tafk-gate-pinned " && ! has "tafk-gate-ubuntu2604-2"'
run_leg FLEET_TEST_LOCK_ANY=browser -- "$SHA" "$T/logs-otherlock"
check "pool: a lock that is not orbstack:<machine> leaves the default machine" 'pass_line && has "inner m=tafk-gate-ubuntu2604 "'

# 2. an existing running machine is reused; a stopped one is started
run_leg -- "$SHA" "$T/logs-reuse-pre"
SAME_BOX=1 run_leg -- "$SHA" "$T/logs-reuse"
check "reuse: exit 0 and PASS" '[ "$RC" -eq 0 ] && pass_line'
check "reuse: no orb create" '! has "orb create"'
python3 -c 'import json,sys; p=sys.argv[1]; m=json.load(open(p)); m[0]["state"]="stopped"; json.dump(m,open(p,"w"))' "$FAKE_ORB_DIR/machines.json"
SAME_BOX=1 run_leg -- "$SHA" "$T/logs-stopped"
check "stopped: started, then PASS" '[ "$RC" -eq 0 ] && pass_line && has "orbctl start tafk-gate-ubuntu2604" && ! has "orb create"'

# 3. a red suite is FAIL, exit 1
run_leg FAKE_SUITE_RC=1 -- "$SHA" "$T/logs-red"
check "red suite: exit 1 and FAIL" '[ "$RC" -eq 1 ] && fail_line "$SHA"'
check "red suite: its logs still come back" '[ "$(cat "$T/logs-red/out/rc")" = 1 ]'

# 4. provisioning fails: FAIL, nothing uploaded or run
run_leg FAKE_PROVISION_RC=3 -- "$SHA" "$T/logs-prov"
check "provision fails: exit 1 and FAIL" '[ "$RC" -eq 1 ] && fail_line "$SHA"'
check "provision fails: no upload, no inner run" '! has "upload" && ! has "inner"'

# 5. orb create or orbctl list fails
run_leg FAKE_CREATE_RC=1 -- "$SHA" "$T/logs-create"
check "create fails: exit 1 and FAIL" '[ "$RC" -eq 1 ] && fail_line "$SHA" && ! has provision'
run_leg FAKE_LIST_RC=1 -- "$SHA" "$T/logs-list"
check "orbctl list fails: exit 1 and FAIL" '[ "$RC" -eq 1 ] && fail_line "$SHA"'

# 6. bad arguments: FAIL with the given text, and no orb call at all
run_leg --
check "no args: exit 1, FAIL none" '[ "$RC" -eq 1 ] && fail_line none && [ -z "$CALLS" ]'
run_leg -- "${SHA:0:12}" "$T/logs-short"
check "short sha: exit 1 and FAIL" '[ "$RC" -eq 1 ] && fail_line "${SHA:0:12}" && [ -z "$CALLS" ]'
run_leg -- "$(printf '%s' "$SHA" | tr 'a-f' 'A-F')" "$T/logs-upper"
check "upper-case sha: exit 1" '[ "$RC" -eq 1 ] && [[ "$LAST" == "GATE-LEG linux FAIL "* ]] && [ -z "$CALLS" ]'
# an upper-case sha with no F: under en_US.UTF-8 collation the range a-f takes in A to E, so the check must spell the
# letters out; it is refused as not lowercase, before the commit lookup
run_leg -- "$(printf '%s' "$SHA" | tr 'a-f' 'A-F' | tr F E)" "$T/logs-upper-nof"
check "upper-case sha with no F: refused as not lowercase, even under en_US.UTF-8" '[ "$RC" -eq 1 ] && [[ "$LAST" == "GATE-LEG linux FAIL "* ]] && [ -z "$CALLS" ] && [[ "$OUT" == *"lowercase commit id"* ]]'
run_leg -- 0123456789012345678901234567890123456789 "$T/logs-unknown"
check "sha not in the repo: exit 1 and FAIL" '[ "$RC" -eq 1 ] && fail_line 0123456789012345678901234567890123456789 && [ -z "$CALLS" ]'

# 7. no OrbStack on PATH: FAIL, says it never uses Docker
OUT=$(PATH="$CLEAN" TAFK_GATE_REPO="$REPO" bash "$LEG" "$SHA" "$T/logs-noorb" 2>&1); RC=$?
LAST=$(printf '%s\n' "$OUT" | tail -n 1)
check "no orb: exit 1 and FAIL" '[ "$RC" -eq 1 ] && fail_line "$SHA"'
check "no orb: says OrbStack, never Docker" 'grep -q "never uses Docker" <<< "$OUT"'

# 8. the log fetch: one cut-off fetch is retried, three are FAIL
run_leg FAKE_TRUNCATE_FETCHES=1 -- "$SHA" "$T/logs-trunc1"
check "one cut-off fetch: retried, PASS" '[ "$RC" -eq 0 ] && pass_line && grep -q retrying <<< "$OUT"'
run_leg FAKE_TRUNCATE_FETCHES=3 -- "$SHA" "$T/logs-trunc3"
check "three cut-off fetches: exit 1 and FAIL" '[ "$RC" -eq 1 ] && fail_line "$SHA"'

# 9. an inner run with no OUT_SHA line is FAIL
run_leg FAKE_NO_OUTSHA=1 -- "$SHA" "$T/logs-nosha"
check "no OUT_SHA: exit 1 and FAIL" '[ "$RC" -eq 1 ] && fail_line "$SHA"'

# 10. knobs reach the inner run: a subset, parts, jobs, concurrency, machine name, arch
run_leg TAFK_GATE_TESTS="test_a.py test_b.sh" TAFK_GATE_JOBS=2 -- "$SHA" "$T/logs-subset"
check "subset: names passed to the inner run" '[ "$RC" -eq 0 ] && has "args=$SHA 26 2 2 6600 test_a.py test_b.sh"'
run_leg TAFK_GATE_PARTS=8 TAFK_GATE_CONCURRENCY=3 TAFK_GATE_ARCH=amd64 -- "$SHA" "$T/logs-knobs"
check "knobs: amd64 machine under its own name, 8 parts, 3 at a time" \
  'has "orb create --isolated --isolate-network -u tafk -a amd64 ubuntu:26.04 tafk-gate-ubuntu2604-amd64" && has "args=$SHA 8 4 3 6600"'

# 11. a TERM (the gate runner's timeout) still ends with the FAIL line
FAKE_ORB_DIR="$T/box-term"; export FAKE_ORB_DIR; mkdir -p "$FAKE_ORB_DIR/home"
cat > "$T/fakebin-slow-orbctl" <<'EOF'
#!/usr/bin/env bash
sleep 30
EOF
mkdir -p "$T/slowbin"; cp "$T/fakebin-slow-orbctl" "$T/slowbin/orbctl"; chmod +x "$T/slowbin/orbctl"
ln -s "$HERE/stubs/orb-gate-fake.py" "$T/slowbin/orb"
set -m  # the leg gets its own process group, as under the gate runner
PATH="$T/slowbin:$CLEAN" TAFK_GATE_REPO="$REPO" bash "$LEG" "$SHA" "$T/logs-term" > "$T/term.out" 2>&1 &
pid=$!
set +m
for _ in $(seq 1 100); do grep -q "linux leg for" "$T/term.out" 2>/dev/null && break; sleep 0.1; done
kill -TERM -- "-$pid"; wait "$pid"; RC=$?
LAST=$(grep -v '^$' "$T/term.out" | tail -n 1)
check "TERM to the group: exit 1 and FAIL" '[ "$RC" -ne 0 ] && fail_line "$SHA"'

# 12. a TERM while the suite runs stops the run inside the machine too (killing orb does not)
FAKE_ORB_DIR="$T/box-term2"; export FAKE_ORB_DIR; mkdir -p "$FAKE_ORB_DIR/home"
set -m
PATH="$T/fakebin:$CLEAN" TAFK_GATE_REPO="$REPO" FAKE_INNER_SLEEP=30 bash "$LEG" "$SHA" "$T/logs-term2" > "$T/term2.out" 2>&1 &
pid=$!
set +m
for _ in $(seq 1 150); do grep -q "^inner " "$FAKE_ORB_DIR/calls.log" 2>/dev/null && break; sleep 0.1; done
kill -TERM -- "-$pid"; wait "$pid"; RC=$?
LAST=$(grep -v '^$' "$T/term2.out" | tail -n 1); CALLS=$(cat "$FAKE_ORB_DIR/calls.log")
check "TERM mid-suite: FAIL, the run's session stopped and its dir removed" \
  '[ "$RC" -ne 0 ] && fail_line "$SHA" && has "stop m=tafk-gate-ubuntu2604" && [ -z "$(ls "$FAKE_ORB_DIR/home/tafk-gate" 2>/dev/null)" ]'

# 12b. issue #874: the signal comes again while the cleanup is still talking to a slow machine (a TERM to the group a gate
# runs in reaches the gate twice, so the leg's group gets two). orb dies on it even under `trap ''`, so the cleanup
# must run outside the leg's process group. Once per signal the gate passes on.
for sig in TERM INT HUP; do
  FAKE_ORB_DIR="$T/box-again-$sig"; export FAKE_ORB_DIR; mkdir -p "$FAKE_ORB_DIR/home"
  set -m
  PATH="$T/fakebin:$CLEAN" TAFK_GATE_REPO="$REPO" FAKE_INNER_SLEEP=30 FAKE_STOP_SLEEP=2 \
    bash "$LEG" "$SHA" "$T/logs-again-$sig" > "$T/again-$sig.out" 2>&1 &
  pid=$!
  set +m
  for _ in $(seq 1 300); do grep -q "^inner " "$FAKE_ORB_DIR/calls.log" 2>/dev/null && break; sleep 0.1; done
  kill "-$sig" -- "-$pid"
  for _ in $(seq 1 300); do grep -q "^stopping " "$FAKE_ORB_DIR/calls.log" 2>/dev/null && break; sleep 0.1; done
  kill "-$sig" -- "-$pid" 2>/dev/null; wait "$pid"; RC=$?
  LAST=$(grep -v '^$' "$T/again-$sig.out" | tail -n 1); CALLS=$(cat "$FAKE_ORB_DIR/calls.log")
  check "$sig twice, slow machine: FAIL, and the run is stopped and removed before the leg ends" \
    '[ "$RC" -ne 0 ] && fail_line "$SHA" && has "stop m=tafk-gate-ubuntu2604" && [ -z "$(ls "$FAKE_ORB_DIR/home/tafk-gate" 2>/dev/null)" ]'
done

# 13. a failure after the upload stops and removes the run as well
run_leg FAKE_NO_OUTSHA=1 -- "$SHA" "$T/logs-nosha2"
check "failed run: stopped and removed inside the machine" \
  'has "stop m=tafk-gate-ubuntu2604" && [ -z "$(ls "$FAKE_ORB_DIR/home/tafk-gate" 2>/dev/null)" ]'
run_leg FAKE_NO_OUTSHA=1 TAFK_GATE_KEEP_RUN=1 -- "$SHA" "$T/logs-keep"
check "TAFK_GATE_KEEP_RUN=1: the failed run dir stays" \
  '[ "$RC" -eq 1 ] && ! has "stop m=" && [ -n "$(ls "$FAKE_ORB_DIR/home/tafk-gate" 2>/dev/null)" ]'
SAME_BOX=1 run_leg -- "$SHA" "$T/logs-after-keep"
check "next leg: removes the leftover run dir and passes" '[ "$RC" -eq 0 ] && has "leftover removed run-" && pass_line'

# 14. a machine made without --isolate-network is refused, never deleted
FAKE_ORB_DIR="$T/box-open"; export FAKE_ORB_DIR; mkdir -p "$FAKE_ORB_DIR/home"
echo '[{"name": "tafk-gate-ubuntu2604", "state": "running", "isolated": true, "isolate_network": false}]' > "$FAKE_ORB_DIR/machines.json"
SAME_BOX=1 run_leg -- "$SHA" "$T/logs-open"
check "open network: FAIL, says orb delete, no create, no provision" \
  '[ "$RC" -eq 1 ] && fail_line "$SHA" && grep -q "orb delete tafk-gate-ubuntu2604" "$T/logs-open/leg.log" && ! has "orb create" && ! has "provision m=" && ! has "orb delete"'

# 15. one run per machine: a live run FAILs a second leg, unless TAFK_GATE_REAP=1
run_leg FAKE_BUSY=1 -- "$SHA" "$T/logs-busy"
check "busy machine: FAIL before the upload" '[ "$RC" -eq 1 ] && fail_line "$SHA" && grep -q "another run is live" "$T/logs-busy/leg.log" && ! has "upload "'
SAME_BOX=1 run_leg FAKE_BUSY=1 TAFK_GATE_REAP=1 -- "$SHA" "$T/logs-reap"
check "busy machine, TAFK_GATE_REAP=1: stops it, then PASS" '[ "$RC" -eq 0 ] && pass_line && has "lock m=tafk-gate-ubuntu2604 reap -> REAPED"'

# opt-in: one real run in the OrbStack machine, two small files
if [ "${TAFK_GATE_REAL:-}" = 1 ]; then
  real=$(git -C "$HERE/.." rev-parse HEAD)
  OUT=$(TAFK_GATE_TESTS="test_ci_parts.py test_auth_idp_front.py" TAFK_GATE_JOBS=2 bash "$LEG" "$real" "$T/logs-real" 2>&1); RC=$?
  LAST=$(printf '%s\n' "$OUT" | tail -n 1)
  check "real: PASS in the machine" '[ "$RC" -eq 0 ] && [[ "$LAST" =~ ^GATE-LEG\ linux\ PASS\ $real\ [0-9]+s$ ]]'
  check "real: CI tool versions" 'grep -q "^Python 3.14.4" "$T/logs-real/out/tools.txt" && grep -q "^tmux 3.6" "$T/logs-real/out/tools.txt" && grep -q "^v24.22.3" "$T/logs-real/out/tools.txt" && grep -q "^gh version" "$T/logs-real/out/tools.txt" && grep -qE "Chromium|Chrome for Testing" "$T/logs-real/out/tools.txt"'
else
  echo "SKIP real run in the OrbStack machine: set TAFK_GATE_REAL=1"
fi

if [ "$fails" -gt 0 ]; then echo "$fails check(s) failed"; exit 1; fi
echo "all checks passed"

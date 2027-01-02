#!/usr/bin/env bash
# test/release_gate_linux_leg.sh (refs #646): argument and exit handling against a fake orb/orbctl
# (test/stubs/orb-gate-fake.py), so it runs anywhere, OrbStack or not. Every case checks the contract: exit 0 only
# with the last line "GATE-LEG linux PASS <sha> <secs>s", else exit 1 with "GATE-LEG linux FAIL ...".
# TAFK_GATE_REAL=1 adds one real run of two small test files in the OrbStack machine (a Mac with OrbStack only), and a
# real run stopped by a TERM; TAFK_GATE_REAL_MACHINE names the machine (default the leg's own default).
set -uo pipefail
# the caller's gate knobs never reach a leg run here (a gate started with TAFK_GATE_MACHINE pinned runs this file in its Mac leg, #828);
# TAFK_GATE_REAL stays, it turns on the real run at the end
unset TAFK_GATE_TESTS TAFK_GATE_MACHINE TAFK_GATE_ARCH TAFK_GATE_PARTS TAFK_GATE_JOBS TAFK_GATE_CONCURRENCY TAFK_GATE_TIMEOUT \
  TAFK_GATE_KEEP_RUN TAFK_GATE_REAP FLEET_TEST_LOCK_ANY TAFK_GATE_SUITE_LOCKS TAFK_GATE_SUITE_LOCK_WAIT
HERE=$(cd "$(dirname "$0")" && pwd)
LEG="$HERE/release_gate_linux_leg.sh"
SLOTCMD="$HERE/../bin/fleet-test-slot"
T=$(mktemp -d "${TMPDIR:-/tmp}/tafk-test-gate-linux.XXXXXX")
trap 'rm -rf "${T:?}"' EXIT
# issue #942: a full-suite leg takes one of the box's Linux suite locks under $FLEET_STATE; never the host's own
export FLEET_STATE="$T/state"
mkdir -p "$FLEET_STATE"
LOCKS="$FLEET_STATE/test-slots"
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
    -u TAFK_GATE_SUITE_LOCKS -u TAFK_GATE_SUITE_LOCK_WAIT \
    PATH="$T/fakebin:$CLEAN" TAFK_GATE_REPO="$REPO" FLEET_STATE="$FLEET_STATE" ${envs[@]+"${envs[@]}"} bash "$LEG" "$@" 2>&1)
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
check "pass: provisioned as root with the CI node and bun, and Playwright's chromium" 'grep -q "^provision m=tafk-gate-ubuntu2604 cg=run-[^ ]* bash -s -- 24.22.3 1.4.5 1.65.2" <<< "$CALLS"'
check "pass: the bundle holds the commit and the tag" 'has "refs/heads/gate,refs/tags/v0.0.1"'
check "pass: inner run under env -i, in the session enter makes and no second one, with 26 parts at -j 4, two at a time" 'has "inner m=tafk-gate-ubuntu2604 cgroup=True envi=True setsid=False args=$SHA 26 4 2 6600"'
check "pass: the suite in the machine waits for no room there, a gate that runs is not held up (#1232)" 'has "inner-box-check-off True"'
check "pass: logs fetched into LOGDIR/out" '[ "$(cat "$LOGDIR/out/rc")" = 0 ] && [ -s "$LOGDIR/leg.log" ]'
check "pass: leg.log ends with the same GATE-LEG line" '[ -n "$LAST" ] && [ "$(tail -n 1 "$LOGDIR/leg.log")" = "$LAST" ]'
check "pass: the log says the leg is not the amd64 confirmation" 'grep -q "GitHub Actions on the tag stays the amd64 confirmation" "$LOGDIR/leg.log"'
check "pass: run dir removed inside the machine" 'has "stop m=tafk-gate-ubuntu2604" && [ -z "$(ls "$FAKE_ORB_DIR/home/tafk-gate" 2>/dev/null)" ]'
check "pass: provisioning, the suite and the stop all name the one cgroup the leg opened" \
  'cg=$(sed -n "s/^open m=tafk-gate-ubuntu2604 cg=//p" <<< "$CALLS"); [ -n "$cg" ] && has "provision m=tafk-gate-ubuntu2604 cg=$cg " && has "enter m=tafk-gate-ubuntu2604 cg=$cg setpriv --reuid tafk" && has "stop m=tafk-gate-ubuntu2604 cg=$cg dir=$FAKE_ORB_DIR/home/tafk-gate/$cg"'
check "pass: nothing said about a fallback or a busy machine" '! grep -qE "WARNING|STILL BUSY" "$LOGDIR/leg.log"'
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

# 10b. issue #941: every flaky file a part's run_all retried into a pass is named with a "leg: FLAKY" line, and the leg still passes
run_leg FAKE_FLAKY="test_a.py test_b.sh" -- "$SHA" "$T/logs-flaky"
check "flaky: the leg passes and names each flaky file" 'pass_line && grep -qx "leg: FLAKY test_a.py" <<< "$OUT" && grep -qx "leg: FLAKY test_b.sh" <<< "$OUT" && grep -qx "leg: FLAKY test_a.py" "$T/logs-flaky/leg.log"'
run_leg -- "$SHA" "$T/logs-noflaky"
check "flaky: none, no FLAKY line" 'pass_line && ! grep -q FLAKY <<< "$OUT"'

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
  check "$sig twice, slow machine: the first cleanup client outlives the second signal, no retry" \
    '[ "$(grep -c "^stopping " <<< "$CALLS")" = 1 ]'
  check "$sig twice, slow machine: FAIL, and the run is stopped and removed before the leg ends" \
    '[ "$RC" -ne 0 ] && fail_line "$SHA" && has "stop m=tafk-gate-ubuntu2604" && [ -z "$(ls "$FAKE_ORB_DIR/home/tafk-gate" 2>/dev/null)" ]'
done

# 13. a failure after the upload stops and removes the run as well
run_leg FAKE_NO_OUTSHA=1 -- "$SHA" "$T/logs-nosha2"
check "failed run: stopped and removed inside the machine" \
  'has "stop m=tafk-gate-ubuntu2604" && [ -z "$(ls "$FAKE_ORB_DIR/home/tafk-gate" 2>/dev/null)" ]'
run_leg FAKE_NO_OUTSHA=1 TAFK_GATE_KEEP_RUN=1 -- "$SHA" "$T/logs-keep"
check "TAFK_GATE_KEEP_RUN=1: the failed run dir stays, its processes still end" \
  '[ "$RC" -eq 1 ] && grep -q "^stop m=.* dir=$" <<< "$CALLS" && [ -n "$(ls "$FAKE_ORB_DIR/home/tafk-gate" 2>/dev/null)" ]'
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
check "busy machine, TAFK_GATE_REAP=1: stops it, then PASS" '[ "$RC" -eq 0 ] && pass_line && has "reap m=tafk-gate-ubuntu2604 base=$FAKE_ORB_DIR/home/tafk-gate"'

# 15b. #874: a run whose processes closed the lock's fd (Python children do) is still live, by its cgroup
run_leg FAKE_LIVE=1 -- "$SHA" "$T/logs-live"
check "live cgroup, free flock: FAIL before the upload, its run dir left alone" \
  '[ "$RC" -eq 1 ] && fail_line "$SHA" && grep -q "another run is live.*run-y" "$T/logs-live/leg.log" && ! has "upload " && ! has "lock m="'
SAME_BOX=1 run_leg FAKE_LIVE=1 TAFK_GATE_REAP=1 -- "$SHA" "$T/logs-live-reap"
check "live cgroup, TAFK_GATE_REAP=1: stops it, then PASS" '[ "$RC" -eq 0 ] && pass_line && has "reap m="'

# 16. #874: no writable cgroup v2 in the machine: the leg says so, runs anyway, and still stops the run
run_leg FAKE_NO_CGROUP=1 -- "$SHA" "$T/logs-nocg"
check "no cgroup: says it falls back to the session kill, PASS, still stopped" \
  '[ "$RC" -eq 0 ] && pass_line && grep -q "WARNING: machine tafk-gate-ubuntu2604 has no writable cgroup v2" "$T/logs-nocg/leg.log" && has "stop m="'

# 17. #874: a cleanup that cannot finish FAILs the leg and names the machine as still busy
run_leg FAKE_STOP_RC=1 -- "$SHA" "$T/logs-stuck"
check "stuck cleanup: FAIL even with a green suite, names the busy machine" \
  '[ "$RC" -eq 1 ] && fail_line "$SHA" && grep -q "^leg: STILL BUSY: machine tafk-gate-ubuntu2604 may still run run-" <<< "$OUT"'

# 17b. #874: the same for a run stopped by a signal: the line must reach the leg's own output, which the gate reads
FAKE_ORB_DIR="$T/box-stuck-term"; export FAKE_ORB_DIR; mkdir -p "$FAKE_ORB_DIR/home"
set -m
PATH="$T/fakebin:$CLEAN" TAFK_GATE_REPO="$REPO" FAKE_INNER_SLEEP=30 FAKE_STOP_RC=1 bash "$LEG" "$SHA" "$T/logs-stuck-term" > "$T/stuck.out" 2>&1 &
pid=$!
set +m
for _ in $(seq 1 600); do grep -q '^inner ' "$FAKE_ORB_DIR/calls.log" 2>/dev/null && break; sleep 0.1; done
kill -TERM -- "-$pid"; wait "$pid"; RC=$?
OUT=$(cat "$T/stuck.out"); LAST=$(grep -v '^$' "$T/stuck.out" | tail -n 1); CALLS=$(cat "$FAKE_ORB_DIR/calls.log")
check "stuck cleanup after a TERM: FAIL line last, names the busy machine" \
  '[ "$RC" -eq 1 ] && fail_line "$SHA" && grep -q "^leg: STILL BUSY: machine tafk-gate-ubuntu2604" <<< "$OUT"'

# 18. #874: the guest helper itself, in the session fallback, which needs no root (Linux only: it runs in the machine,
# and macOS has no setsid command). The cgroup way needs root: the opt-in real run below covers it.
if [ "$(uname -s)" = Linux ]; then
  G="$HERE/release_gate_linux_guest.sh"
  export TAFK_GUEST_CG="$T/no-cgroup" TAFK_GUEST_RUN="$T/guest-run"
  mkdir -p "$TAFK_GUEST_RUN" "$T/gbase/run-g1"
  up() { [ -s "$1" ] && kill -0 "$(cat "$1")" 2>/dev/null; }
  check "guest, no cgroup: open says SESSION" '[ "$(bash "$G" open run-g1)" = SESSION ]'
  # in the run's session: its leader, a child, and a child of that which left the session and ignores TERM. The leader
  # dies first, as it does when the orb client is killed. And a bystander the leg did not start.
  setsid -f bash -c 'echo $$ > "$0"; exec sleep 300' "$T/g.other"
  bash "$G" enter run-g1 bash -c 'echo $$ > "$0.lead"
    bash -c '"'"'echo $$ > "$0.in"; setsid bash -c "trap : TERM; echo \$\$ > $0.out; while :; do sleep 1; done" & wait'"'"' "$0" & wait' "$T/g" &
  disown
  for _ in $(seq 1 100); do [ -s "$T/g.in" ] && [ -s "$T/g.out" ] && [ -s "$T/g.other" ] && break; sleep 0.1; done
  check "guest, no cgroup: both children run, and live names the run" 'up "$T/g.in" && up "$T/g.out" && [ "$(bash "$G" live "$T/gbase")" = run-g1 ]'
  kill -KILL "$(cat "$T/g.lead")"
  check "guest, no cgroup: stop ends both and says STOPPED" '[ "$(bash "$G" stop run-g1 "$T/gbase/run-g1")" = STOPPED ] && ! up "$T/g.in" && ! up "$T/g.out"'
  check "guest: what the leg did not start still runs" 'up "$T/g.other"'
  check "guest: the run dir is gone, and nothing can enter a stopped run" '[ ! -e "$T/gbase/run-g1" ] && ! bash "$G" enter run-g1 true 2>/dev/null'
  kill "$(cat "$T/g.other")"
  unset TAFK_GUEST_CG TAFK_GUEST_RUN
else
  echo "SKIP the guest helper's own processes: Linux only"
fi

# 19. issue #942: at most TAFK_GATE_SUITE_LOCKS (default 2) full suites at once on the box, by the leg itself
locks_left() { ls "$LOCKS"/lock-linux-suite_* 2>/dev/null; }
hold() {  # hold NAME HOLDER: lock NAME for a live stand-in process; sets HELD_PID
  sleep 300 & HELD_PID=$!
  python3 "$SLOTCMD" lock "$1" --holder "$2" --pid "$HELD_PID" --ttl 900 > /dev/null || bad "could not set up lock $1"
}
# bg_leg NAME ENV...: a full leg in the background in its own fake box; sets BGPID, its output in $T/NAME.out
bg_leg() {
  local name=$1; shift
  mkdir -p "$T/box-$name/home"
  env FAKE_ORB_DIR="$T/box-$name" PATH="$T/fakebin:$CLEAN" TAFK_GATE_REPO="$REPO" "$@" bash "$LEG" "$SHA" "$T/logs-$name" > "$T/$name.out" 2>&1 &
  BGPID=$!
}
waitfor() {  # waitfor FILE PATTERN SECS: poll until FILE has a line matching PATTERN
  local _
  for _ in $(seq 1 $(( $3 * 10 ))); do grep -qE -- "$2" "$1" 2>/dev/null && return 0; sleep 0.1; done
  return 1
}

# 19a. two full legs run; a third waits, names a holder, and runs only once one of them is done
bg_leg two-1 FAKE_INNER_SLEEP=8; p1=$BGPID
bg_leg two-2 FAKE_INNER_SLEEP=8; p2=$BGPID
up1=; waitfor "$T/box-two-1/calls.log" '^inner ' 30 && waitfor "$T/box-two-2/calls.log" '^inner ' 30 && up1=1
check "two suites: both run at once" '[ -n "$up1" ]'
lockrec=$(cat "$LOCKS"/lock-linux-suite_1.json 2>/dev/null)
check "two suites: each holds a Linux suite lock with its pid, and a ttl past the suite's own bound" \
  '[ "$(locks_left | wc -l | tr -d " ")" = 2 ] && grep -qE "\"pid\": ($p1|$p2)" <<< "$lockrec" && python3 -c "import json,sys; sys.exit(0 if json.loads(sys.argv[1])[\"ttl\"] > 6600 else 1)" "$lockrec"'
bg_leg two-3 TAFK_GATE_SUITE_LOCK_WAIT=60; p3=$BGPID
waited=; waitfor "$T/two-3.out" '^leg: waiting for a Linux suite lock' 20 && waited=1
check "third suite: says it waits, naming a holder" \
  '[ -n "$waited" ] && grep -E "^leg: waiting for a Linux suite lock" "$T/two-3.out" | grep -qE "holder=.*linux leg ${SHA:0:12} pid ($p1|$p2)"'
check "third suite: no inner run while it waits" '! grep -q "^inner " "$T/box-two-3/calls.log" 2>/dev/null'
wait "$p1"; r1=$?; wait "$p2"; r2=$?; wait "$p3"; r3=$?
check "third suite: runs once a lock is free; all three PASS" \
  '[ "$r1$r2$r3" = 000 ] && grep -q "^inner " "$T/box-two-3/calls.log" && [ "$(grep -c "GATE-LEG linux PASS" "$T"/two-[123].out | grep -c ":1$")" = 3 ]'
check "three suites done: no Linux suite lock left" '[ -z "$(locks_left)" ]'

# 19b. both locks held and the wait runs out: FAIL with the contract's line, before the machine is touched
hold linux-suite:1 "lane-one linux leg"; h1=$HELD_PID
hold linux-suite:2 "lane-two linux leg"; h2=$HELD_PID
run_leg TAFK_GATE_SUITE_LOCK_WAIT=1 -- "$SHA" "$T/logs-lockbusy"
check "both locks held, wait over: exit 1 and FAIL, names both holders, no orb call" \
  '[ "$RC" -eq 1 ] && fail_line "$SHA" && grep -q "holder=lane-one linux leg" <<< "$OUT" && grep -q "holder=lane-two linux leg" <<< "$OUT" && [ -z "$CALLS" ]'

# 19c. a subset run (TAFK_GATE_TESTS) skips the lock
run_leg TAFK_GATE_TESTS=test_a.py TAFK_GATE_SUITE_LOCK_WAIT=1 -- "$SHA" "$T/logs-sublock"
check "subset with both locks held: PASS, never waits" '[ "$RC" -eq 0 ] && pass_line && ! grep -q "waiting for a Linux suite lock" <<< "$OUT"'

# 19d. a holder whose process is gone is stale: the leg takes its lock over and says so
kill "$h2"; wait "$h2" 2>/dev/null
run_leg TAFK_GATE_SUITE_LOCK_WAIT=5 -- "$SHA" "$T/logs-stale"
check "stale holder: its lock is taken over, PASS" \
  '[ "$RC" -eq 0 ] && pass_line && grep -qE "^leg: took Linux suite lock linux-suite:2 .*stale holder=lane-two linux leg" "$T/logs-stale/leg.log"'
check "stale holder: the live holder's lock is left alone, and the leg's own is freed" \
  '[ "$(locks_left)" = "$LOCKS/lock-linux-suite_1.json" ] && grep -q "lane-one" "$LOCKS/lock-linux-suite_1.json"'

# 19e. a TERM while waiting: FAIL line, and nothing is held
set -m
FAKE_ORB_DIR="$T/box-lockterm" PATH="$T/fakebin:$CLEAN" TAFK_GATE_REPO="$REPO" TAFK_GATE_SUITE_LOCKS=1 TAFK_GATE_SUITE_LOCK_WAIT=60 \
  bash "$LEG" "$SHA" "$T/logs-lockterm" > "$T/lockterm.out" 2>&1 &
pid=$!
set +m
waited=; waitfor "$T/lockterm.out" '^leg: waiting for a Linux suite lock' 20 && waited=1
kill -TERM -- "-$pid"; wait "$pid"; RC=$?
LAST=$(grep -v '^$' "$T/lockterm.out" | tail -n 1)
check "TERM while waiting (TAFK_GATE_SUITE_LOCKS=1): FAIL, only the live holder's lock left" \
  '[ -n "$waited" ] && [ "$RC" -ne 0 ] && fail_line "$SHA" && [ "$(locks_left)" = "$LOCKS/lock-linux-suite_1.json" ] && grep -q "lane-one" "$LOCKS/lock-linux-suite_1.json"'
kill "$h1" 2>/dev/null; wait "$h1" 2>/dev/null

# 19f. a failed full run frees its lock too
rm -f "$LOCKS/lock-linux-suite_1.json" "$LOCKS/lock-linux-suite_2.json"  # 19b's stand-ins, gone now
run_leg FAKE_NO_OUTSHA=1 -- "$SHA" "$T/logs-lockfail"
check "failed full run: FAIL, no Linux suite lock left" '[ "$RC" -eq 1 ] && fail_line "$SHA" && [ -z "$(locks_left)" ]'

# opt-in: one real run in the OrbStack machine, two small files
if [ "${TAFK_GATE_REAL:-}" = 1 ]; then
  real=$(git -C "$HERE/.." rev-parse HEAD)
  OUT=$(TAFK_GATE_TESTS="test_ci_parts.py test_auth_idp_front.py" TAFK_GATE_JOBS=2 TAFK_GATE_MACHINE="${TAFK_GATE_REAL_MACHINE:-}" bash "$LEG" "$real" "$T/logs-real" 2>&1); RC=$?
  LAST=$(printf '%s\n' "$OUT" | tail -n 1)
  check "real: PASS in the machine" '[ "$RC" -eq 0 ] && [[ "$LAST" =~ ^GATE-LEG\ linux\ PASS\ $real\ [0-9]+s$ ]]'
  check "real: CI tool versions" 'grep -q "^Python 3.14.4" "$T/logs-real/out/tools.txt" && grep -q "^tmux 3.6" "$T/logs-real/out/tools.txt" && grep -q "^v24.22.3" "$T/logs-real/out/tools.txt" && grep -q "^gh version" "$T/logs-real/out/tools.txt" && grep -qE "Chromium|Chrome for Testing" "$T/logs-real/out/tools.txt"'
  # #874: a TERM, then another during the cleanup: nothing of the run is left in the machine, a process with its own
  # session and a cleared environment included, and a process the leg did not start still runs
  RM=${TAFK_GATE_REAL_MACHINE:-tafk-gate-ubuntu2604}
  in_vm() { orb -m "$RM" bash -c "$1; sleep 0.5" < /dev/null; }
  git clone -q --shared "$HERE/.." "$T/linger"
  cat > "$T/linger/test/test_linger.py" <<'EOF2'
import subprocess, time
subprocess.Popen(["sleep", "98741"])
subprocess.Popen(["env", "-i", "/usr/bin/sleep", "98742"], start_new_session=True, cwd="/")
subprocess.run(["setsid", "-f", "sh", "-c", "trap '' TERM; while :; do sleep 98743; done"])
time.sleep(600)
EOF2
  git -C "$T/linger" add test/test_linger.py
  git -C "$T/linger" -c core.hooksPath=/dev/null -c user.name=t -c user.email=t@example.invalid commit -q -m linger
  in_vm 'setsid -f sh -c "echo \$\$ > /tmp/tafk-bystander.pid; exec sleep 98749" > /dev/null 2>&1'
  set -m
  TAFK_GATE_MACHINE="$RM" TAFK_GATE_REPO="$T/linger" TAFK_GATE_TESTS=test_linger.py bash "$LEG" "$(git -C "$T/linger" rev-parse HEAD)" "$T/logs-real-term" > "$T/real-term.out" 2>&1 &
  pid=$!
  set +m
  up=; for _ in $(seq 1 300); do in_vm 'ps -C sleep -o args=' 2>/dev/null | grep -q 98743 && { up=1; break; }; kill -0 "$pid" 2>/dev/null || break; sleep 1; done
  kill -TERM -- "-$pid"; sleep 0.1; kill -TERM -- "-$pid" 2>/dev/null; wait "$pid"
  OUT=$(in_vm 'ps -C sleep -o args=; ls -d /sys/fs/cgroup/tafk-gate-* "$HOME"/tafk-gate/run-* 2>/dev/null; kill "$(cat /tmp/tafk-bystander.pid)"; rm -f /tmp/tafk-bystander.pid')
  check "real TERM: only the process the leg did not start is left" '[ -n "$up" ] && [ "$(grep -c "sleep 98749" <<< "$OUT")" = 1 ] && ! grep -qE "9874[123]|tafk-gate" <<< "$OUT"'
else
  echo "SKIP real run in the OrbStack machine: set TAFK_GATE_REAL=1"
fi

if [ "$fails" -gt 0 ]; then echo "$fails check(s) failed"; exit 1; fi
echo "all checks passed"

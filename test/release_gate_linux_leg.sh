#!/usr/bin/env bash
# The local release gate's Linux leg (refs #646): run the kit's Linux suite for one exact commit inside an OrbStack
# Linux machine on this Mac (orb / orbctl, never Docker), with the tools the Linux CI job installs.
#
#   test/release_gate_linux_leg.sh SHA LOGDIR
#
# SHA is a full 40-character commit id of this repo. Exit 0 and the last line "GATE-LEG linux PASS SHA <secs>s" only
# when the suite passed; anything else exits 1 with "GATE-LEG linux FAIL SHA <secs>s" last, on every failure path.
#
# What it does:
# 1. Creates (or reuses) the machine $TAFK_GATE_MACHINE (default: the one fleet release-gate's machine pool lock
#    names in FLEET_TEST_LOCK_ANY, else tafk-gate-ubuntu2604) as
#    `orb create --isolated --isolate-network`: no file sharing with the Mac and no route to the Mac's or other
#    machines' addresses, so nothing in the suite can reach the Mac's tmux servers, browser or fleet state. The
#    internet stays open for provisioning. A machine made without both flags is refused (--isolated alone still
#    reaches the Mac's loopback ports through host.internal). Its user is "tafk". One run per machine: a live run
#    holds a lock there, and a second leg FAILs (TAFK_GATE_REAP=1 stops the live run first).
# 2. Provisions it as root through `orb -u root` (test/release_gate_linux_provision.sh, idempotent): the CI job's apt
#    packages, gh, lsof, node and bun pinned to the versions the CI job printed, and Playwright's Chromium as
#    `chromium` in place of the runner image's Google Chrome, which has no linux-arm64 build.
# 3. Sends the commit in as a git bundle over stdin (built from a throwaway bare repo that borrows this repo's objects,
#    so no ref is written here), with every tag, since some tests compare against old tags. A fresh clone inside.
# 4. Runs test/release_gate_linux_leg_inner.sh there: $TAFK_GATE_PARTS parts (default 26, CI's Linux matrix) of
#    `run_all.py -j $TAFK_GATE_JOBS --part I/N` by the committed Linux ci_times split, $TAFK_GATE_CONCURRENCY at a
#    time (default 4), verdict from `check_parts.py --expect Linux=N`, CI's "suite complete" check. CI=true, so the
#    same tests skip as on a runner. $TAFK_GATE_TESTS (space-separated test file names) runs just those instead.
#    The run is its own session inside the machine (setsid); every exit of the leg, a TERM included, ends that session
#    and removes the run dir, since killing the orb client does not stop what it started.
# 5. Copies out/ back into LOGDIR as a tarball checked against its sha256 (orb's stdout can drop its tail when the
#    command exits at once, so the fetch waits a second and retries on a mismatch), and writes LOGDIR/leg.log.
#
# The machine is arm64 on an Apple silicon Mac while the CI job runs on x86_64, so this leg is not the amd64
# confirmation: the GitHub Actions run on the tag stays that. TAFK_GATE_ARCH=amd64 makes an amd64 machine (Rosetta,
# slower) under another name.
#
# Knobs: TAFK_GATE_MACHINE, TAFK_GATE_DISTRO (ubuntu:26.04), TAFK_GATE_ARCH, TAFK_GATE_PARTS (26), TAFK_GATE_JOBS (4),
# TAFK_GATE_CONCURRENCY (4: 4 x -j 4 fits the machine's 17 CPUs; 5 overloads it, #675), TAFK_GATE_TIMEOUT (seconds for the suite, 6600), TAFK_GATE_TESTS, TAFK_GATE_REPO (the
# repo holding SHA, default this checkout), TAFK_GATE_KEEP_RUN=1 keeps the run dir inside the machine,
# TAFK_GATE_REAP=1 stops a live run in the machine instead of failing.
set -uo pipefail

HERE=$(cd "$(dirname "$0")" && pwd)
NODE_VERSION=24.22.3   # CI "Check tools": node v24.22.3 (runner image ubuntu-26.04)
BUN_VERSION=1.4.5      # CI "Check tools": bun 1.4.5 (oven-sh/setup-bun@v2)
PLAYWRIGHT_VERSION=1.65.2  # its Chromium stands in for the runner image's Google Chrome (none for linux-arm64)
ARCH=${TAFK_GATE_ARCH:-}
# issue #675: fleet release-gate runs this leg under `fleet test-slot run --lock-any orbstack:<m1>,orbstack:<m2>,...`,
# which names the machine whose lock it got in FLEET_TEST_LOCK_ANY; TAFK_GATE_MACHINE still wins.
POOLED=${FLEET_TEST_LOCK_ANY:-}
case $POOLED in orbstack:?*) POOLED=${POOLED#orbstack:} ;; *) POOLED= ;; esac
MACHINE=${TAFK_GATE_MACHINE:-${POOLED:-tafk-gate-ubuntu2604${ARCH:+-$ARCH}}}
DISTRO=${TAFK_GATE_DISTRO:-ubuntu:26.04}
PARTS=${TAFK_GATE_PARTS:-26}
JOBS=${TAFK_GATE_JOBS:-4}
CONC=${TAFK_GATE_CONCURRENCY:-4}
TIMEOUT=${TAFK_GATE_TIMEOUT:-6600}  # under the gate runner's 7200 s for the whole leg, leaving time to provision and fetch
TESTS=${TAFK_GATE_TESTS:-}
REPO=${TAFK_GATE_REPO:-$(cd "$HERE/.." && pwd)}

SHA=${1:-}
LOGDIR=${2:-}
T0=$(date +%s)
VERDICT=FAIL
TMP=
RUNREL=
STOPPED=

say() { echo "leg: $*"; if [ -n "${LOG:-}" ]; then echo "leg: $*" >> "$LOG"; fi; }
end() {  # the contract's last line, on every path
  rc=$?
  trap '' TERM INT HUP
  [ -n "$RUNREL" ] && [ -z "$STOPPED" ] && stop_run
  if [ -n "$TMP" ] && [ -d "$TMP" ]; then rm -rf "${TMP:?}"; fi
  [ "$VERDICT" = PASS ] && [ "$rc" -eq 0 ] || { VERDICT=FAIL; rc=1; }
  line="GATE-LEG linux $VERDICT ${SHA:-none} $(( $(date +%s) - T0 ))s"
  if [ -n "${LOG:-}" ]; then echo "$line" >> "$LOG"; fi
  echo "$line"
  exit "$rc"
}
trap end EXIT
trap 'exit 1' TERM INT HUP  # a kill (the gate runner's timeout) still prints the FAIL line
fail() { say "FAIL: $*"; exit 1; }
# stop_run: end the run's session inside the machine (the inner run and every test it started; killing the orb
# client does not reach them) and remove its run dir, unless TAFK_GATE_KEEP_RUN=1. A KILL and the removal follow
# 3 s later inside the machine, so the gate runner's TERM-then-KILL never waits on them.
stop_run() {
  STOPPED=1
  [ "${TAFK_GATE_KEEP_RUN:-}" = 1 ] && { say "kept ~/$RUNREL in the machine"; return 0; }
  orb -m "$MACHINE" bash -c 'd="${HOME:?}/${1:?}"; s=$(cat "$d/sid" 2>/dev/null)
    if [ -n "$s" ]; then pkill -TERM -s "$s" 2>/dev/null; fi
    setsid sh -c '"'"'sleep 3; [ -n "$1" ] && pkill -KILL -s "$1" 2>/dev/null; rm -rf "${0:?}"'"'"' "$d" "$s" </dev/null >/dev/null 2>&1 &' \
    _ "$RUNREL" < /dev/null >> "$LOG" 2>&1 || say "could not stop or remove ~/$RUNREL in the machine"
}
sha256() { if command -v shasum >/dev/null; then shasum -a 256 "$1"; else sha256sum "$1"; fi | cut -d' ' -f1; }

[ "$#" -eq 2 ] || { echo "usage: $0 SHA LOGDIR" >&2; exit 1; }
case "$SHA" in
  # the letters spelled out: in a locale like en_US.UTF-8 the range a-f collates as aAbBcCdDeEf, so A to E got in
  *[!0123456789abcdef]*|"") fail "SHA must be a full 40-character lowercase commit id, got '$SHA'" ;;
esac
[ "${#SHA}" -eq 40 ] || fail "SHA must be a full 40-character commit id, got '$SHA'"
mkdir -p "$LOGDIR" || fail "cannot make LOGDIR $LOGDIR"
LOGDIR=$(cd "$LOGDIR" && pwd)
LOG="$LOGDIR/leg.log"
: > "$LOG"
say "linux leg for $SHA, machine $MACHINE ($DISTRO), log $LOG"
say "note: the leg runs on this Mac's arch ($(uname -m)); the Linux CI job is x86_64, so GitHub Actions on the tag stays the amd64 confirmation"
git -C "$REPO" cat-file -e "$SHA^{commit}" 2>/dev/null || fail "$SHA is not a commit in $REPO"

command -v orb >/dev/null || fail "orb not found: install OrbStack (this leg never uses Docker)"
command -v orbctl >/dev/null || fail "orbctl not found: install OrbStack (this leg never uses Docker)"

# 1. the machine
list=$(orbctl list -f json 2>>"$LOG") || fail "orbctl list failed (is OrbStack running?)"
state=$(printf '%s' "$list" | python3 -c '
import json, sys
name = sys.argv[1]
for m in json.load(sys.stdin) or []:
    if m.get("name") == name:
        print(m.get("state") or "unknown"); break
else:
    print("absent")' "$MACHINE") || fail "cannot read orbctl list output"
say "machine $MACHINE: $state"
if [ "$state" = absent ]; then
  say "creating $MACHINE: orb create --isolated --isolate-network -u tafk ${ARCH:+-a $ARCH }$DISTRO"
  orb create --isolated --isolate-network -u tafk ${ARCH:+-a "$ARCH"} "$DISTRO" "$MACHINE" >> "$LOG" 2>&1 || fail "orb create failed"
else
  # --isolated alone still lets the machine reach the Mac's loopback ports (host.internal); refuse such a machine
  iso=$(orbctl info "$MACHINE" -f json 2>>"$LOG" | python3 -c '
import json, sys
c = (json.load(sys.stdin).get("record") or {}).get("config") or {}
print("yes" if c.get("isolated") and c.get("isolate_network") else "no")') || iso=unknown
  [ "$iso" = yes ] || fail "machine $MACHINE is not created with --isolated --isolate-network (it could reach the Mac's ports); delete it with: orb delete $MACHINE, and run the leg again to make it"
fi
if [ "$state" != absent ] && [ "$state" != running ]; then
  orbctl start "$MACHINE" >> "$LOG" 2>&1 || fail "orbctl start $MACHINE failed"
fi

# 2. provision as root inside the machine (never sudo on the Mac)
say "provisioning (node $NODE_VERSION, bun $BUN_VERSION, playwright chromium $PLAYWRIGHT_VERSION)"
orb -m "$MACHINE" -u root bash -s -- "$NODE_VERSION" "$BUN_VERSION" "$PLAYWRIGHT_VERSION" < "$HERE/release_gate_linux_provision.sh" >> "$LOG" 2>&1 \
  || fail "provisioning failed (see $LOG)"

# one run per machine: a live run holds ~/tafk-gate/lock (the inner run takes it with flock, and every test it starts
# inherits it). Free: earlier run dirs are leftovers and go. Held: FAIL, or with TAFK_GATE_REAP=1 stop those runs first.
lock_step() {
  orb -m "$MACHINE" bash -c 'mkdir -p "$HOME/tafk-gate"; exec 9> "$HOME/tafk-gate/lock"
    if flock -n 9; then
      for d in "$HOME"/tafk-gate/run-*; do [ -d "$d" ] && rm -rf "${d:?}" && echo "removed leftover ${d##*/}"; done; echo FREE
    elif [ "$1" = reap ]; then
      for f in "$HOME"/tafk-gate/run-*/sid; do [ -s "$f" ] && pkill -KILL -s "$(cat "$f")" && echo "stopped ${f%/sid}"; done; echo REAPED
    else
      echo "BUSY: $(cd "$HOME/tafk-gate" && ls -d run-* 2>/dev/null | tr "\n" " ")"
    fi; sleep 1' _ "$1" < /dev/null 2>>"$LOG"
}
lk=$(lock_step check); printf '%s\n' "$lk" >> "$LOG"
if [ "${lk##*$'\n'}" != FREE ] && [ "${TAFK_GATE_REAP:-}" = 1 ]; then
  say "another run holds the machine; TAFK_GATE_REAP=1, stopping it"
  lock_step reap >> "$LOG"; sleep 1
  lk=$(lock_step check); printf '%s\n' "$lk" >> "$LOG"
fi
[ "${lk##*$'\n'}" = FREE ] || fail "another run is live in $MACHINE (${lk##*BUSY: }); wait for it, or rerun with TAFK_GATE_REAP=1 to stop it"

# 3. the commit, as a bundle with every tag, plus the inner runner, in one tar over stdin
TMP=$(mktemp -d "${TMPDIR:-/tmp}/tafk-gate-linux.XXXXXX") || fail "mktemp failed"
mkdir -p "$TMP/up"
git init -q --bare "$TMP/borrow.git" || fail "git init failed"
echo "$(git -C "$REPO" rev-parse --path-format=absolute --git-common-dir)/objects" > "$TMP/borrow.git/objects/info/alternates"
{ echo "update refs/heads/gate $SHA"; git -C "$REPO" for-each-ref --format='update %(refname) %(objectname)' refs/tags; } \
  | git -C "$TMP/borrow.git" update-ref --stdin || fail "cannot set refs in the throwaway repo"
git -C "$TMP/borrow.git" bundle create "$TMP/up/kit.bundle" --all >> "$LOG" 2>&1 || fail "git bundle failed"
cp "$HERE/release_gate_linux_leg_inner.sh" "$TMP/up/inner.sh"
run_rel="tafk-gate/run-$(printf '%s' "$SHA" | cut -c1-12)-$T0"
tar -C "$TMP/up" -cf "$TMP/up.tar" kit.bundle inner.sh || fail "tar failed"
want=$(sha256 "$TMP/up.tar")
got=$(orb -m "$MACHINE" bash -c 'mkdir -p "$HOME/$1" && cd "$HOME/$1" && cat > up.tar && sha256sum up.tar | cut -d" " -f1 && tar -xf up.tar && rm -f up.tar; rc=$?; sleep 1; exit $rc' _ "$run_rel" < "$TMP/up.tar" 2>>"$LOG")
RUNREL=$run_rel  # from here on, every exit stops and removes the run
[ -n "$want" ] && [ "$got" = "$want" ] || fail "upload of the bundle did not arrive intact (want $want, got '$got')"
say "uploaded $(wc -c < "$TMP/up.tar" | tr -d ' ') bytes into ~/$RUNREL"

# 4. the suite, under env -i so no Mac variable (BROWSER, TERM_PROGRAM, ...) leaks in
if [ -n "$TESTS" ]; then say "running the subset: $TESTS"; else say "running $PARTS part(s) at -j $JOBS, $CONC at a time"; fi
# shellcheck disable=SC2086  # TESTS is a space-separated list of test file names
orb -m "$MACHINE" bash -c 'env -i HOME="$HOME" USER="$(id -un)" LOGNAME="$(id -un)" PATH=/usr/local/bin:/usr/bin:/bin LANG=C.UTF-8 TERM=dumb \
    setsid -w bash "$HOME/$1/inner.sh" "$@"; rc=$?; sleep 1; exit $rc' _ "$RUNREL" "$SHA" "$PARTS" "$JOBS" "$CONC" "$TIMEOUT" $TESTS < /dev/null > "$TMP/inner.out" 2>&1
inner_rc=$?
cat "$TMP/inner.out" >> "$LOG"
outsha=$(grep '^OUT_SHA ' "$TMP/inner.out" | tail -n 1 | cut -d' ' -f2)
[ "$inner_rc" -eq 0 ] && [ -n "$outsha" ] || fail "the inner run did not finish (exit $inner_rc, no OUT_SHA line)"

# 5. fetch out/ back, checked against the sha256 the machine printed
ok=
for try in 1 2 3; do
  orb -m "$MACHINE" bash -c 'cat "$HOME/$1/out.tgz"; sleep 1' _ "$RUNREL" < /dev/null > "$TMP/out.tgz" 2>>"$LOG"
  have=$(sha256 "$TMP/out.tgz")
  if [ "$have" = "$outsha" ]; then ok=1; break; fi
  say "fetch $try of out.tgz did not match its sha256, retrying"
done
[ -n "$ok" ] || fail "could not fetch the run's logs intact"
tar -C "$LOGDIR" -xzf "$TMP/out.tgz" || fail "cannot unpack the run's logs"
say "logs in $LOGDIR/out"
stop_run

rc=$(cat "$LOGDIR/out/rc" 2>/dev/null)
[ "$rc" = 0 ] || fail "the suite failed (verdict exit ${rc:-missing}); see $LOGDIR/out"
VERDICT=PASS
say "suite passed"
exit 0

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
#    Everything the leg starts in the machine runs in one cgroup of its own (test/release_gate_linux_guest.sh), or as
#    sessions it can end where the machine has no writable cgroup v2, which the leg says. Every exit of the
#    leg, a TERM, INT, HUP or the gate's time bound included, ends what is in that cgroup, and nothing else in the
#    machine, and removes the run dir, since killing the orb client does not stop what it started. The
#    cleanup's own orb client runs in its own session: orb dies on a signal even when started with it ignored, and the
#    leg's group can get the signal more than once (#874). A cleanup that fails says "STILL BUSY: machine ...", which
#    the gate copies into its record, and the next leg in that machine FAILs on the live run.
# 5. Copies out/ back into LOGDIR as a tarball checked against its sha256 (orb's stdout can drop its tail when the
#    command exits at once, so the fetch waits a second and retries on a mismatch), and writes LOGDIR/leg.log. Every
#    run_all there runs with --retry-failed (#941); each file a retry passed gets a "leg: FLAKY <file>" line.
#
# The machine is arm64 on an Apple silicon Mac while the CI job runs on x86_64, so this leg is not the amd64
# confirmation: the GitHub Actions run on the tag stays that. TAFK_GATE_ARCH=amd64 makes an amd64 machine (Rosetta,
# slower) under another name.
#
# Before step 1 a full-suite run (no TAFK_GATE_TESTS) takes one of the box's $TAFK_GATE_SUITE_LOCKS (default 2) Linux
# suite locks, linux-suite:1 .. linux-suite:N, with bin/fleet-test-slot's lock records ($FLEET_STATE/test-slots), so
# at most that many full Linux suites share the OrbStack VM's CPUs however the leg is started (issue #942; five at once
# timed tests out under load, as in #867). With every lock held it says once "leg: waiting for a Linux suite lock"
# with each holder, and FAILs after $TAFK_GATE_SUITE_LOCK_WAIT seconds (default 7200; a gate's leg waits inside its
# own --timeout). A lock whose leg is gone (its pid) is taken over, and the leg says whose it was. Every exit frees
# it, after the run in the machine is stopped. Subset runs skip it.
#
# Knobs: TAFK_GATE_MACHINE, TAFK_GATE_DISTRO (ubuntu:26.04), TAFK_GATE_ARCH, TAFK_GATE_PARTS (26), TAFK_GATE_JOBS (4),
# TAFK_GATE_CONCURRENCY (2, reduced for small shared slots by the gate, #867), TAFK_GATE_TIMEOUT (seconds for the suite, 6600), TAFK_GATE_TESTS, TAFK_GATE_REPO (the
# repo holding SHA, default this checkout), TAFK_GATE_KEEP_RUN=1 keeps the run dir inside the machine (its processes still end),
# TAFK_GATE_REAP=1 stops a live run in the machine instead of failing, TAFK_GATE_SUITE_LOCKS (2), TAFK_GATE_SUITE_LOCK_WAIT (7200).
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
CONC=${TAFK_GATE_CONCURRENCY:-2}
TIMEOUT=${TAFK_GATE_TIMEOUT:-6600}  # under the gate runner's 7200 s for the whole leg, leaving time to provision and fetch
TESTS=${TAFK_GATE_TESTS:-}
REPO=${TAFK_GATE_REPO:-$(cd "$HERE/.." && pwd)}
SUITE_LOCKS=${TAFK_GATE_SUITE_LOCKS:-2}
SUITE_WAIT=${TAFK_GATE_SUITE_LOCK_WAIT:-7200}
SLOTCMD="$HERE/../bin/fleet-test-slot"
SUITE_LOCK=   # the Linux suite lock this leg holds, once it has one
SUITE_HOLDER=

SHA=${1:-}
LOGDIR=${2:-}
T0=$(date +%s)
VERDICT=FAIL
TMP=
RUNREL=
RUN=      # the run's name, and its cgroup's in the machine; set once the leg starts things there

say() { echo "leg: $*"; if [ -n "${LOG:-}" ]; then echo "leg: $*" >> "$LOG"; fi; }
end() {  # the contract's last line, on every path
  rc=$?
  trap '' TERM INT HUP
  [ -n "$RUN" ] && stop_run
  [ -n "$SUITE_LOCK" ] && python3 "$SLOTCMD" unlock "$SUITE_LOCK" --holder "$SUITE_HOLDER" > /dev/null 2>&1
  if [ -n "$TMP" ] && [ -d "$TMP" ]; then rm -rf "${TMP:?}"; fi
  [ "$VERDICT" = PASS ] && [ "$rc" -eq 0 ] || { VERDICT=FAIL; rc=1; }
  line="GATE-LEG linux $VERDICT ${SHA:-none} $(( $(date +%s) - T0 ))s"
  if [ -n "${LOG:-}" ]; then echo "$line" >> "$LOG"; fi
  echo "$line"
  exit "$rc"
}
trap end EXIT
trap 'trap "" TERM INT HUP; exit 1' TERM INT HUP  # a kill (the gate runner's timeout) still prints the FAIL line
fail() { say "FAIL: $*"; exit 1; }
GUEST=$(cat "$HERE/release_gate_linux_guest.sh") || GUEST=
guest() { orb -m "$MACHINE" -u root bash -c "$GUEST" guest "$@"; }  # COMMAND ARGS, as root inside the machine
# waited OUT CMD...: run a long guest step, output appended to OUT, so that a signal to the leg alone is acted on at
# once, not when the step ends. Never redirect a call of it: the exit trap would print its lines there too.
waited() { local out=$1; shift; "$@" <&0 >> "$out" 2>&1 & wait "$!"; }
# stop_run: end everything the leg started in the machine and remove its run dir (TAFK_GATE_KEEP_RUN=1 keeps the dir).
# The client gets its own session (macOS has no setsid command), so no signal to the leg's group reaches it, not even
# the gate's KILL: past 20 s (the gate allows 30) the leg stops waiting, and the client goes on.
stop_run() {
  local run=$RUN dir="$GHOME/$RUNREL" out="$LOGDIR/stop.out" pid try until=$((SECONDS + 20))
  if [ -z "$RUNREL" ]; then dir=; elif [ "${TAFK_GATE_KEEP_RUN:-}" = 1 ]; then say "keeping ~/$RUNREL in the machine"; dir=; fi
  for try in 1 2 3; do
    python3 -c 'import os, sys; os.setsid(); os.execvp(sys.argv[1], sys.argv[1:])' \
      orb -m "$MACHINE" -u root bash -c "$GUEST" guest stop "$run" "$dir" < /dev/null > "$out" 2>&1 &
    pid=$!
    while kill -0 "$pid" 2>/dev/null && [ "$SECONDS" -lt "$until" ]; do sleep 0.1; done
    if kill -0 "$pid" 2>/dev/null; then break; fi
    wait "$pid"
    cat "$out" >> "$LOG"
    if grep -qx STOPPED "$out"; then rm -f "$out"; RUN=; return 0; fi
    sleep 0.5
  done
  say "STILL BUSY: machine $MACHINE may still run $run (its cleanup did not finish, try $try)"
  RUN=
  return 1
}
# suite_lock: take one of the box's Linux suite locks (issue #942), waiting up to SUITE_WAIT seconds. One poll is one
# python run under fleet-test-slot's mutex: the first free or stale lock is taken (LOCK NAME, plus STALE <holder> when
# it took a gone leg's), else BUSY with every holder.
SUITE_PY='
import importlib.machinery, importlib.util, sys
slot, holder, pid, ttl, note, names = sys.argv[1], sys.argv[2], int(sys.argv[3]), float(sys.argv[4]), sys.argv[5], sys.argv[6:]
loader = importlib.machinery.SourceFileLoader("fleet_test_slot", slot)
lib = importlib.util.module_from_spec(importlib.util.spec_from_loader("fleet_test_slot", loader))
loader.exec_module(lib)
d, busy = lib.state_dir(), []
for name in names:
    before = lib.read(lib.lock_path(d, name))
    ok, rec = lib.try_lock(d, name, holder, pid, ttl, note)
    if ok:
        print("LOCK " + name + (" STALE " + lib.describe(before) if before and before.get("pid") != pid else ""))
        sys.exit(0)
    busy.append(name + " held by " + lib.describe(rec))
print("BUSY " + "; ".join(busy))
'
suite_lock() {
  local names=() i out said="" until=$((SECONDS + SUITE_WAIT)) ttl=$((SUITE_WAIT + TIMEOUT + 1800))
  case $SUITE_LOCKS in ''|*[!0-9]*|0) fail "TAFK_GATE_SUITE_LOCKS must be a whole number of at least 1, got '$SUITE_LOCKS'" ;; esac
  for ((i = 1; i <= SUITE_LOCKS; i++)); do names+=("linux-suite:$i"); done
  SUITE_HOLDER="${FLEET_NAME:-leg} linux leg $(printf '%s' "$SHA" | cut -c1-12) pid $$"
  while :; do
    out=$(python3 -c "$SUITE_PY" "$SLOTCMD" "$SUITE_HOLDER" "$$" "$ttl" "release_gate_linux_leg.sh full suite" "${names[@]}" 2>>"$LOG")
    case $out in
      LOCK\ *)
        out=${out#LOCK }; SUITE_LOCK=${out%% *}
        case $out in *" STALE "*) say "took Linux suite lock $SUITE_LOCK from a stale holder=${out#* STALE holder=}" ;;
          *) say "took Linux suite lock $SUITE_LOCK" ;; esac
        return 0 ;;
      BUSY\ *) ;;
      *) fail "cannot read the Linux suite locks (got '$out')" ;;
    esac
    [ "$SECONDS" -lt "$until" ] || fail "no Linux suite lock after ${SUITE_WAIT}s: ${out#BUSY }"
    [ -n "$said" ] || say "waiting for a Linux suite lock (at most $SUITE_LOCKS full suites at once on this box, up to ${SUITE_WAIT}s): ${out#BUSY }"
    said=1
    sleep 2 & wait "$!"
  done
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
if [ -z "$TESTS" ]; then suite_lock; fi  # issue #942: at most SUITE_LOCKS full suites at once on this box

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

# from here on, every exit ends what the leg started in the machine
[ -n "$GUEST" ] || fail "cannot read $HERE/release_gate_linux_guest.sh"
who=$(orb -m "$MACHINE" bash -c 'echo "$(id -un):$(id -g):$HOME"; sleep 0.5' _ who < /dev/null 2>>"$LOG")
GUSER=${who%%:*}; GHOME=${who##*:}; GGROUP=${who%:*}; GGROUP=${GGROUP#*:}
case $who in ?*:?*:/?*) ;; *) fail "cannot read the user of machine $MACHINE (got '$who')" ;; esac
RUN="run-$(printf '%s' "$SHA" | cut -c1-12)-$T0"
how=$(guest open "$RUN" < /dev/null 2>>"$LOG")
case $how in
  CGROUP) ;;
  SESSION) say "WARNING: machine $MACHINE has no writable cgroup v2; a stop falls back to ending the run's sessions, and a test process that left them may outlive it" ;;
  *) fail "cannot set up the run in machine $MACHINE (got '$how')" ;;
esac

# 2. provision as root inside the machine (never sudo on the Mac)
say "provisioning (node $NODE_VERSION, bun $BUN_VERSION, playwright chromium $PLAYWRIGHT_VERSION)"
waited "$LOG" guest enter "$RUN" bash -s -- "$NODE_VERSION" "$BUN_VERSION" "$PLAYWRIGHT_VERSION" < "$HERE/release_gate_linux_provision.sh" \
  || fail "provisioning failed (see $LOG)"

# one run per machine: a live run has processes in its cgroup and its run dir, and holds ~/tafk-gate/lock (the inner run takes
# it with flock). Free: earlier run dirs are leftovers and go. Live: FAIL, or with TAFK_GATE_REAP=1 stop those runs first.
lock_step() {
  local live
  live=$(guest live "$GHOME/tafk-gate" < /dev/null 2>>"$LOG") || { echo "BUSY: unknown"; return; }
  if [ -n "$live" ]; then echo "BUSY: $(printf '%s' "$live" | tr '\n' ' ')"; return; fi
  orb -m "$MACHINE" bash -c 'mkdir -p "$HOME/tafk-gate"; exec 9> "$HOME/tafk-gate/lock"
    if flock -n 9; then
      for d in "$HOME"/tafk-gate/run-*; do [ -d "$d" ] && rm -rf "${d:?}" && echo "removed leftover ${d##*/}"; done; echo FREE
    else
      echo "BUSY: $(cd "$HOME/tafk-gate" && ls -d run-* 2>/dev/null | tr "\n" " ")"
    fi; sleep 1' _ check < /dev/null 2>>"$LOG"
}
lk=$(lock_step); printf '%s\n' "$lk" >> "$LOG"
if [ "${lk##*$'\n'}" != FREE ] && [ "${TAFK_GATE_REAP:-}" = 1 ]; then
  say "another run holds the machine; TAFK_GATE_REAP=1, stopping it"
  guest reap "$GHOME/tafk-gate" < /dev/null >> "$LOG" 2>&1; sleep 1
  lk=$(lock_step); printf '%s\n' "$lk" >> "$LOG"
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
RUNREL="tafk-gate/$RUN"
tar -C "$TMP/up" -cf "$TMP/up.tar" kit.bundle inner.sh || fail "tar failed"
want=$(sha256 "$TMP/up.tar")
got=$(orb -m "$MACHINE" bash -c 'mkdir -p "$HOME/$1" && cd "$HOME/$1" && cat > up.tar && sha256sum up.tar | cut -d" " -f1 && tar -xf up.tar && rm -f up.tar; rc=$?; sleep 1; exit $rc' _ "$RUNREL" < "$TMP/up.tar" 2>>"$LOG")
[ -n "$want" ] && [ "$got" = "$want" ] || fail "upload of the bundle did not arrive intact (want $want, got '$got')"
say "uploaded $(wc -c < "$TMP/up.tar" | tr -d ' ') bytes into ~/$RUNREL"

# 4. the suite, under env -i so no Mac variable (BROWSER, TERM_PROGRAM, ...) leaks in; its run_all takes slots in the
#    machine, and a gate that runs waits for no room there (#1232)
if [ -n "$TESTS" ]; then say "running the subset: $TESTS"; else say "running $PARTS part(s) at -j $JOBS, $CONC at a time"; fi
# shellcheck disable=SC2086  # TESTS is a space-separated list of test file names
waited "$TMP/inner.out" guest enter "$RUN" setpriv --reuid "$GUSER" --regid "$GGROUP" --init-groups \
  env -i HOME="$GHOME" USER="$GUSER" LOGNAME="$GUSER" PATH=/usr/local/bin:/usr/bin:/bin LANG=C.UTF-8 TERM=dumb \
  FLEET_TEST_BOX_CHECK=off \
  bash -c 'cd "$HOME" && bash "$HOME/$1/inner.sh" "$@"; rc=$?; sleep 1; exit $rc' _ "$RUNREL" "$SHA" "$PARTS" "$JOBS" "$CONC" "$TIMEOUT" $TESTS < /dev/null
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
# issue #941: name every file a run_all retried into a pass (FLAKY), one line each, for the gate's record
for f in $(cat "$LOGDIR"/out/*/flaky.txt 2>/dev/null | sort -u); do say "FLAKY $f"; done
stop_run || fail "the run's processes are still going in the machine"

rc=$(cat "$LOGDIR/out/rc" 2>/dev/null)
[ "$rc" = 0 ] || fail "the suite failed (verdict exit ${rc:-missing}); see $LOGDIR/out"
VERDICT=PASS
say "suite passed"
exit 0

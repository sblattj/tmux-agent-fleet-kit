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
# 1. Creates (or reuses) the machine $TAFK_GATE_MACHINE (default tafk-gate-ubuntu2604) as `orb create --isolated`: no
#    file sharing with the Mac, so nothing in the suite can reach the Mac's tmux servers, browser or fleet state. Its
#    user is "tafk".
# 2. Provisions it as root through `orb -u root` (test/release_gate_linux_provision.sh, idempotent): the CI job's apt
#    packages plus node and bun pinned to the versions the CI job printed.
# 3. Sends the commit in as a git bundle over stdin (built from a throwaway bare repo that borrows this repo's objects,
#    so no ref is written here), with every tag, since some tests compare against old tags. A fresh clone inside.
# 4. Runs test/release_gate_linux_leg_inner.sh there: $TAFK_GATE_PARTS parts (default 26, CI's Linux matrix) of
#    `run_all.py -j $TAFK_GATE_JOBS --part I/N` by the committed Linux ci_times split, $TAFK_GATE_CONCURRENCY at a
#    time (default 1), verdict from `check_parts.py --expect Linux=N`, CI's "suite complete" check. CI=true, so the
#    same tests skip as on a runner. $TAFK_GATE_TESTS (space-separated test file names) runs just those instead.
# 5. Copies out/ back into LOGDIR as a tarball checked against its sha256 (orb's stdout can drop its tail when the
#    command exits at once, so the fetch waits a second and retries on a mismatch), and writes LOGDIR/leg.log.
#
# The machine is arm64 on an Apple silicon Mac while the CI job runs on x86_64, so this leg is not the amd64
# confirmation: the GitHub Actions run on the tag stays that. TAFK_GATE_ARCH=amd64 makes an amd64 machine (Rosetta,
# slower) under another name.
#
# Knobs: TAFK_GATE_MACHINE, TAFK_GATE_DISTRO (ubuntu:26.04), TAFK_GATE_ARCH, TAFK_GATE_PARTS (26), TAFK_GATE_JOBS (4),
# TAFK_GATE_CONCURRENCY (1), TAFK_GATE_TIMEOUT (seconds for the suite, 6600), TAFK_GATE_TESTS, TAFK_GATE_REPO (the
# repo holding SHA, default this checkout), TAFK_GATE_KEEP_RUN=1 keeps the run dir inside the machine.
set -uo pipefail

HERE=$(cd "$(dirname "$0")" && pwd)
NODE_VERSION=24.22.3   # CI "Check tools": node v24.22.3 (runner image ubuntu-26.04)
BUN_VERSION=1.4.5      # CI "Check tools": bun 1.4.5 (oven-sh/setup-bun@v2)
ARCH=${TAFK_GATE_ARCH:-}
MACHINE=${TAFK_GATE_MACHINE:-tafk-gate-ubuntu2604${ARCH:+-$ARCH}}
DISTRO=${TAFK_GATE_DISTRO:-ubuntu:26.04}
PARTS=${TAFK_GATE_PARTS:-26}
JOBS=${TAFK_GATE_JOBS:-4}
CONC=${TAFK_GATE_CONCURRENCY:-1}
TIMEOUT=${TAFK_GATE_TIMEOUT:-6600}  # under the gate runner's 7200 s for the whole leg, leaving time to provision and fetch
TESTS=${TAFK_GATE_TESTS:-}
REPO=${TAFK_GATE_REPO:-$(cd "$HERE/.." && pwd)}

SHA=${1:-}
LOGDIR=${2:-}
T0=$(date +%s)
VERDICT=FAIL
TMP=

say() { echo "leg: $*"; if [ -n "${LOG:-}" ]; then echo "leg: $*" >> "$LOG"; fi; }
end() {  # the contract's last line, on every path
  rc=$?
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
sha256() { if command -v shasum >/dev/null; then shasum -a 256 "$1"; else sha256sum "$1"; fi | cut -d' ' -f1; }

[ "$#" -eq 2 ] || { echo "usage: $0 SHA LOGDIR" >&2; exit 1; }
case "$SHA" in
  *[!0-9a-f]*|"") fail "SHA must be a full 40-character lowercase commit id, got '$SHA'" ;;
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
  say "creating $MACHINE: orb create --isolated -u tafk ${ARCH:+-a $ARCH }$DISTRO"
  orb create --isolated -u tafk ${ARCH:+-a "$ARCH"} "$DISTRO" "$MACHINE" >> "$LOG" 2>&1 || fail "orb create failed"
elif [ "$state" != running ]; then
  orbctl start "$MACHINE" >> "$LOG" 2>&1 || fail "orbctl start $MACHINE failed"
fi

# 2. provision as root inside the machine (never sudo on the Mac)
say "provisioning (node $NODE_VERSION, bun $BUN_VERSION)"
orb -m "$MACHINE" -u root bash -s -- "$NODE_VERSION" "$BUN_VERSION" < "$HERE/release_gate_linux_provision.sh" >> "$LOG" 2>&1 \
  || fail "provisioning failed (see $LOG)"

# 3. the commit, as a bundle with every tag, plus the inner runner, in one tar over stdin
TMP=$(mktemp -d "${TMPDIR:-/tmp}/tafk-gate-linux.XXXXXX") || fail "mktemp failed"
mkdir -p "$TMP/up"
git init -q --bare "$TMP/borrow.git" || fail "git init failed"
echo "$(git -C "$REPO" rev-parse --path-format=absolute --git-common-dir)/objects" > "$TMP/borrow.git/objects/info/alternates"
{ echo "update refs/heads/gate $SHA"; git -C "$REPO" for-each-ref --format='update %(refname) %(objectname)' refs/tags; } \
  | git -C "$TMP/borrow.git" update-ref --stdin || fail "cannot set refs in the throwaway repo"
git -C "$TMP/borrow.git" bundle create "$TMP/up/kit.bundle" --all >> "$LOG" 2>&1 || fail "git bundle failed"
cp "$HERE/release_gate_linux_leg_inner.sh" "$TMP/up/inner.sh"
RUNREL="tafk-gate/run-$(printf '%s' "$SHA" | cut -c1-12)-$T0"
tar -C "$TMP/up" -cf "$TMP/up.tar" kit.bundle inner.sh || fail "tar failed"
want=$(sha256 "$TMP/up.tar")
got=$(orb -m "$MACHINE" bash -c 'mkdir -p "$HOME/$1" && cd "$HOME/$1" && cat > up.tar && sha256sum up.tar | cut -d" " -f1 && tar -xf up.tar && rm -f up.tar; rc=$?; sleep 1; exit $rc' _ "$RUNREL" < "$TMP/up.tar" 2>>"$LOG")
[ -n "$want" ] && [ "$got" = "$want" ] || fail "upload of the bundle did not arrive intact (want $want, got '$got')"
say "uploaded $(wc -c < "$TMP/up.tar" | tr -d ' ') bytes into ~/$RUNREL"

# 4. the suite, under env -i so no Mac variable (BROWSER, TERM_PROGRAM, ...) leaks in
if [ -n "$TESTS" ]; then say "running the subset: $TESTS"; else say "running $PARTS part(s) at -j $JOBS, $CONC at a time"; fi
# shellcheck disable=SC2086  # TESTS is a space-separated list of test file names
orb -m "$MACHINE" bash -c 'env -i HOME="$HOME" USER="$(id -un)" LOGNAME="$(id -un)" PATH=/usr/local/bin:/usr/bin:/bin LANG=C.UTF-8 TERM=dumb \
    bash "$HOME/$1/inner.sh" "$@"; rc=$?; sleep 1; exit $rc' _ "$RUNREL" "$SHA" "$PARTS" "$JOBS" "$CONC" "$TIMEOUT" $TESTS < /dev/null > "$TMP/inner.out" 2>&1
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
if [ "${TAFK_GATE_KEEP_RUN:-}" != 1 ]; then
  orb -m "$MACHINE" bash -c 'rm -rf "${HOME:?}/${1:?}"' _ "$RUNREL" < /dev/null >> "$LOG" 2>&1 || say "could not remove ~/$RUNREL in the machine"
fi

rc=$(cat "$LOGDIR/out/rc" 2>/dev/null)
[ "$rc" = 0 ] || fail "the suite failed (verdict exit ${rc:-missing}); see $LOGDIR/out"
VERDICT=PASS
say "suite passed"
exit 0

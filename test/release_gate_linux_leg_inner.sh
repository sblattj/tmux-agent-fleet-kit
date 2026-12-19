#!/usr/bin/env bash
# The part of the release gate's Linux leg that runs inside the OrbStack machine, as the machine's own user, under
# `env -i` (test/release_gate_linux_leg.sh uploads it with the commit's bundle and starts it). Never run it on the Mac.
#
#   release_gate_linux_leg_inner.sh RUNREL SHA PARTS JOBS CONCURRENCY TIMEOUT [TEST ...]
#
# RUNREL is the run dir relative to $HOME, holding kit.bundle. It clones the bundle, checks out SHA (detached), prints
# the tools the way CI's "Check tools" step does, then runs the suite like the Linux CI job: PARTS parts of
# `run_all.py -j JOBS --part I/PARTS` (the committed Linux ci_times split), CONCURRENCY parts at a time, and decides the
# verdict with `check_parts.py --expect Linux=PARTS`, CI's "suite complete" check. With TEST names it runs only those
# (`run_all.py -j JOBS TEST ...`, verdict = its exit code). Every run_all runs with --retry-failed (#941): a file that
# passes its one retry is FLAKY and listed in that run's flaky.txt, which the leg names on the Mac. TIMEOUT bounds the suite in seconds. It packs out/ into
# out.tgz and prints "OUT_SHA <sha256> <bytes>" last; out/rc holds the verdict's exit code.
set -uo pipefail
RUNREL=${1:?run dir}; SHA=${2:?sha}; PARTS=${3:?parts}; JOBS=${4:?jobs}; CONC=${5:?concurrency}; TIMEOUT=${6:?timeout}
shift 6
RUN="$HOME/$RUNREL"
OUT="$RUN/out"
mkdir -p "$OUT"
cd "$RUN" || exit 1
export CI=true
# the leg runs this in a cgroup it can end (test/release_gate_linux_guest.sh, #874); the sid lets an older kit's
# TAFK_GATE_REAP=1 stop it, and the lock says a run is live
ps -o sid= -p "$$" | tr -d " " > "$RUN/sid"
exec 9> "$HOME/tafk-gate/lock"
flock -n 9 || { echo "inner: another run holds $HOME/tafk-gate/lock"; echo 1 > "$OUT/rc"; exit 1; }

finish() {  # $1 = verdict exit code
  echo "$1" > "$OUT/rc"
  tar -C "$RUN" -czf "$RUN/out.tgz" out
  printf 'OUT_SHA %s %s\n' "$(sha256sum "$RUN/out.tgz" | cut -d' ' -f1)" "$(wc -c < "$RUN/out.tgz" | tr -d ' ')"
  exit 0
}

{
  echo "machine: $(uname -m), $(nproc) CPUs, $(. /etc/os-release && echo "$PRETTY_NAME")"
  echo "note: the Linux CI job runs on x86_64; a leg on aarch64 is not the amd64 confirmation (GitHub Actions on the tag is)"
  bash --version | head -1; python3 --version; tmux -V; jq --version; zsh --version
  node --version; bun --version; git --version
  gh --version | head -1; lsof -v 2>&1 | grep -m1 revision; chromium --version 2>&1 | head -1
} > "$OUT/tools.txt" 2>&1
cat "$OUT/tools.txt"

git config --global user.name "tafk ci"
git config --global user.email "ci@example.invalid"
git config --global init.defaultBranch main
git config --global advice.detachedHead false

if ! git clone -q kit.bundle kit > "$OUT/clone.log" 2>&1 || ! git -C kit checkout -q --detach "$SHA" >> "$OUT/clone.log" 2>&1; then
  echo "inner: clone or checkout of $SHA failed"; cat "$OUT/clone.log"; finish 1
fi
rm -f kit.bundle
got=$(git -C kit rev-parse HEAD)
[ "$got" = "$SHA" ] || { echo "inner: HEAD is $got, not $SHA"; finish 1; }
echo "inner: checked out $SHA"
cd kit || finish 1

start=$(date +%s)
if [ "$#" -gt 0 ]; then
  echo "inner: subset of $# test file(s) at -j $JOBS: $*"
  timeout --kill-after=30 "$TIMEOUT" python3 test/run_all.py -j "$JOBS" --retry-failed -o "$OUT/subset" "$@" > "$OUT/subset.console" 2>&1
  rc=$?
  tail -n 5 "$OUT/subset.console"
else
  echo "inner: $PARTS part(s) at -j $JOBS, $CONC at a time"
  deadline=$((start + TIMEOUT))
  run_part() {
    local i=$1 left=$((deadline - $(date +%s)))
    [ "$left" -gt 0 ] || { echo "part $i/$PARTS: no time left" > "$OUT/part-$i.console"; return 1; }
    timeout --kill-after=30 "$left" python3 test/run_all.py -j "$JOBS" --retry-failed --part "$i/$PARTS" -o "$OUT/part-$i" > "$OUT/part-$i.console" 2>&1
    echo "inner: part $i/$PARTS exit $? at $(( $(date +%s) - start ))s"
  }
  running=0
  for i in $(seq 1 "$PARTS"); do
    if [ "$running" -ge "$CONC" ]; then wait -n; running=$((running - 1)); fi
    run_part "$i" &
    running=$((running + 1))
  done
  wait
  python3 test/check_parts.py "$OUT" --expect "Linux=$PARTS" > "$OUT/check_parts.txt" 2>&1
  rc=$?
  cat "$OUT/check_parts.txt"
fi
echo "inner: suite exit $rc after $(( $(date +%s) - start ))s"
finish "$rc"

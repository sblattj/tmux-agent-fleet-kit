#!/usr/bin/env bash
# own-tmux: a lint, starts no tmux server (names kill-server only as text)
# Issue #110: every test (and every *_common.sh its parts source) that kills a private tmux server in its EXIT cleanup must also reap the run's processes
# (lane wrappers outlive the server's SIGHUP and the stub CLI under each sleeps 300 s). Static check over test/*.sh,
# with controls that a suite missing the reap, or missing the source line, is caught. Exit 1 on any FAIL.
set -u
HERE=$(cd "$(dirname "$0")" && pwd -P)
T=$(mktemp -d "${TMPDIR:-/tmp}/reaplint.XXXXXX")
trap 'rm -rf "$T"' EXIT
FAILS=0
t() { local label=$1; shift
  if "$@" >/dev/null 2>&1; then echo "PASS $label"; else echo "FAIL $label"; FAILS=$((FAILS+1)); fi; }

# the EXIT cleanup of a suite: its cleanup() function (one line or a block), else its `trap '...' EXIT` line
cat > "$T/lint.py" <<'PY'
import re, sys
bad = []
for f in sys.argv[1:]:
    s = open(f).read()
    m = (re.search(r'^cleanup\(\) \{ .*\}$', s, re.M) or re.search(r'^cleanup\(\) \{\n.*?^\}\n', s, re.M | re.S)
         or re.search(r"^trap '.*' EXIT$", s, re.M))
    blk = m.group(0) if m else ""
    if "kill-server" not in blk and "kill_own_tmux" not in blk:  # #305: kill_own_tmux is the kill now
        continue
    why = []
    if not re.search(r'reap_run_procs "\$[A-Za-z_]+"', blk):
        why.append("cleanup kills a tmux server but never calls reap_run_procs DIR")
    if not re.search(r'^\. "(\$\(dirname "\$0"\)|\$HERE)/reap_run_procs\.sh"', s, re.M):
        why.append("does not source reap_run_procs.sh")
    if why:
        bad.append("%s: %s" % (f.rsplit("/", 1)[-1], "; ".join(why)))
print("\n".join(bad))
sys.exit(1 if bad else 0)
PY

suites=$(grep -lE 'kill-server|kill_own_tmux' "$HERE"/test_*.sh "$HERE"/*_common.sh | grep -v '/test_reap_lint\.sh$')
n=$(printf '%s\n' $suites | grep -c .)
t "found the suites that kill a tmux server (at least 20)" test "$n" -ge 20
out=$(python3 -I "$T/lint.py" $suites); rc=$?
[ "$rc" -eq 0 ] || printf '%s\n' "$out" | sed 's/^/    /'
t "every suite that kills a tmux server in its EXIT cleanup also reaps its run's processes ($n suites)" test "$rc" -eq 0

# controls: the lint must catch a suite whose cleanup lost the reap, and one that lost the source line
sed 's/reap_run_procs "\$T"; //' "$HERE/roles_common.sh" > "$T/test_noreap.sh"
t "control: a cleanup without reap_run_procs fails the lint" bash -c '! python3 -I "$1" "$2"' _ "$T/lint.py" "$T/test_noreap.sh"
grep -v '^\. "\$(dirname "\$0")/reap_run_procs\.sh"' "$HERE/test_show.sh" > "$T/test_nosource.sh"
t "control: a suite that does not source the helper fails the lint" bash -c '! python3 -I "$1" "$2"' _ "$T/lint.py" "$T/test_nosource.sh"
sed "s/^trap '\(.*\)reap_run_procs \"\$tmp\"; \(.*\)' EXIT$/trap '\1\2' EXIT/" "$HERE/test_installs.sh" > "$T/test_trap.sh"
t "control: an EXIT trap line without the reap fails the lint" bash -c '! python3 -I "$1" "$2"' _ "$T/lint.py" "$T/test_trap.sh"

# the helper itself: it finds a process naming the dir plus its child, and leaves nothing after the reap
. "$HERE/reap_run_procs.sh"
mkdir -p "$T/run"
printf '#!/usr/bin/env bash\ntrap "" HUP\nsleep 300 &\nwait\n' > "$T/run/wrapper.sh"
bash "$T/run/wrapper.sh" &
disown $!  # no "Terminated" job notice when the reap ends it
sleep 0.5
t "helper: run_procs lists the wrapper naming the dir and its sleep child" test "$(run_procs "$T/run" | grep -c .)" -ge 2
reap_run_procs "$T/run"
t "helper: nothing is left after reap_run_procs" test -z "$(run_procs "$T/run")"
t "helper: run_procs with no dir lists nothing" test -z "$(run_procs "")"

# issue #823: a pid that exits between the snapshot and the kill must not end a set -e cleanup (silent rc 1)
printf '%s\n' 'set -eu' 'GONE=$2 DIR=$3' '. "$1/reap_run_procs.sh"' 'run_procs() { echo "$GONE"; }' \
  'cleanup() { local rc=$?; reap_run_procs "$DIR"; echo cleanup-done; exit "$rc"; }' 'trap cleanup EXIT' 'exit 0' > "$T/gone.sh"
bash -c 'exit 0' & gone=$!; wait "$gone"  # a pid that has surely exited
t "helper: a set -e cleanup goes on past a pid that is gone" test "$(bash "$T/gone.sh" "$HERE" "$gone" "$T/run")" = cleanup-done
t "helper: and exits 0" bash "$T/gone.sh" "$HERE" "$gone" "$T/run"

echo
if [ "$FAILS" -eq 0 ]; then echo "ALL PASS"; else echo "$FAILS FAILED"; exit 1; fi

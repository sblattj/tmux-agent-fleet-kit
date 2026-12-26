#!/usr/bin/env bash
# Issue #1095: a stopped shell test says where it was. step_watch.sh stops a stuck step early, names it and shows the
# test's own panes, processes and logs; fleet_as.py passes output on as it comes.
set -u
HERE=$(cd "$(dirname "$0")" && pwd -P)
T=$(mktemp -d "${TMPDIR:-/tmp}/stepwatch.XXXXXX") && T=$(cd "$T" && pwd -P) && [ -n "$T" ] || exit 1
NEAR=$(sleep 302 > /dev/null 2>&1 & echo $!)  # not the watched test's, but in its process group and without a parent
trap 'kill "$NEAR" 2>/dev/null; rm -rf "${T:?}"' EXIT
FAILS=0
ok() { local l=$1; shift; if "$@"; then echo "PASS $l"; else echo "FAIL $l"; FAILS=$((FAILS + 1)); fi; }
has() { grep -q -- "$2" "$1"; }
hasnt() { ! grep -q -- "$2" "$1"; }

cat > "$T/watched.sh" <<'W'
set -u
HERE=$1 SOCK=$2 PLANT=$3
. "$HERE/reap_run_procs.sh"; . "$HERE/step_watch.sh"
D=$(mktemp -d "${TMPDIR:-/tmp}/watched.XXXXXX") && D=$(cd "$D" && pwd -P) || exit 1
cleanup() { local rc=$?; step cleanup; [ "$PLANT" != hang ] || bash -c "sleep 8; echo slow cleanup done"; kill_own_tmux "$SOCK" || rc=1; STEP_FILE=; reap_run_procs "$D"; rm -rf "${D:?}"; step_watch_end; exit "$rc"; }
trap cleanup EXIT
mkdir "$D/log"; echo "a line of the log" > "$D/log/kit.log"; echo "$D" > "$4"
step_watch "$D" "$SOCK" "$D/log"
tmux -L "$SOCK" -f /dev/null new-session -d -s w -n mypane "echo text in the pane; exec sleep 300" || exit 1
step "a quick step"; x=$(echo hi); step_took "a quick step"
step "the planted step"
case $PLANT in
  none) x=$(sleep 1) ;;
  hang) x=$(sleep 300) ;;
  pipe) x=$(bash -c '(trap "" TERM HUP; exec sleep 301) & echo done') ;;  # its command ended; an orphan holds the pipe
  long) for i in 1 2 3 4 5 6 7 8 9 10 11 12 13 14 15 16 17 18 19 20 21 22 23 24 25 26 27 28 29 30; do step "round $i"; sleep 1; done ;;
esac
echo "went on"
W
for plant in none hang pipe long; do
  sock=stepw-$$-$plant total=100 max=10 rc=0 as=
  case $plant in none) max=60 ;; long) total=10 ;; hang) as="python3 $HERE/fleet_as.py human --" ;; esac  # hang: as in a lane
  s=$SECONDS
  STEP_MAX=$max STEP_TOTAL=$total $as bash "$T/watched.sh" "$HERE" "$sock" "$plant" "$T/$plant.dir" > "$T/$plant.log" 2>&1 || rc=$?
  took=$((SECONDS - s)) L=$T/$plant.log
  if [ "$plant" = none ]; then
    ok "control: nothing stuck, so nothing stopped" test "$rc" = 0; ok "control: it went on" has "$L" "^went on"
    ok "control: no report" hasnt "$L" STOPPED
    ok "a step prints its name and time" has "$L" '^TIME [0-9.]*s watched.sh a quick step'
    ok "the total is the last line" has "$L" '^TIME [0-9.]*s watched.sh total'
  else
    ok "$plant: it fails with 1, not killed from outside" test "$rc" = 1; ok "$plant: it did not go on" hasnt "$L" "^went on"
    ok "$plant: it stops early ($took s)" test "$took" -lt 60
    if [ "$plant" = long ]; then ok "long: no step is stuck, the whole is over" has "$L" "FAIL STOPPED in step 'round .*the whole test is over its 10 s"
    else ok "$plant: it names the step" has "$L" "FAIL STOPPED in step 'the planted step'"; fi
    ok "$plant: it shows the pane" has "$L" "text in the pane"; ok "$plant: and the log" has "$L" "a line of the log"
    [ "$plant" = long ] || ok "$plant: and what it waits on" has "$L" "sleep 30[01]"
    ok "$plant: the cleanup ran" has "$L" "^TIME .* total"
    ok "$plant: its temp dir is gone" test ! -e "$(cat "$T/$plant.dir")"
    ok "$plant: its tmux server is gone" bash -c '! tmux -L "$1" list-sessions 2>/dev/null' _ "$sock"
  fi
  [ "$plant" != hang ] || ok "hang: a slow cleanup is left to finish" has "$L" "^slow cleanup done"
  ok "$plant: a process from before is left alone" kill -0 "$NEAR"; ok "$plant: and not printed" hasnt "$L" "sleep 302"
  [ "$FAILS" = 0 ] || sed "s/^/    $plant| /" "$L"
done

# fleet_as.py: output comes through before the command ends; exit codes and odd endings stay
as() { python3 "$HERE/fleet_as.py" human -- "$@"; }
as bash -c 'echo early; until [ -e "$1" ]; do sleep 0.1; done; echo late' _ "$T/go" > "$T/as.log" 2>&1 & p=$!
i=0; while [ "$i" -lt 300 ] && ! has "$T/as.log" early; do sleep 0.1; i=$((i + 1)); done
ok "fleet_as.py passes a line on while the command still runs" has "$T/as.log" early
ok "control: the command had not ended" hasnt "$T/as.log" late
touch "$T/go"; wait "$p"; ok "it exits 0 with the rest" has "$T/as.log" late
rc=0; out=$(as bash -c 'printf "a\n__FLEET_AS_RC__=x\nb\n\n"; printf end; exit 7') || rc=$?
ok "its exit code and text come through whole" test "$rc:$out" = "7:$(printf 'a\n__FLEET_AS_RC__=x\nb\n\nend')"
rc=0; as bash -c '(sleep 1; echo) & exit 0' > /dev/null || rc=$?; ok "a blank line after the command ended changes nothing" test "$rc" = 0

[ "$FAILS" = 0 ] && echo "OK all" || echo "$FAILS FAILED"
[ "$FAILS" = 0 ]

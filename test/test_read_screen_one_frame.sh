#!/usr/bin/env bash
# Issue #637: _read_screen (lib/fleet_mesh.py) returns the cursor and the screen of one frame.
# A pane redraws without pause between two frames, each with its own text and cursor: FRAME-A at row 0, FRAME-B at
# row 4. Every read must pair the cursor with the frame its text shows. Controls: both frames were read (the pane did
# redraw during the reads), and a reader that takes the cursor and the screen from two tmux calls, as before the fix,
# tears on this same pane (the check can fail).
set -eu
HERE=$(cd "$(dirname "$0")" && pwd -P)
ROOT=$(cd "$HERE/.." && pwd -P)
unset TMUX TMUX_PANE
for v in $(env | sed -n 's/^\(FLEET_[A-Za-z0-9_]*\)=.*/\1/p'); do unset "$v"; done
. "$HERE/no_host_roles.sh"

T=$(mktemp -d "${TMPDIR:-/tmp}/read-screen-frame.XXXXXX")
. "$HERE/reap_run_procs.sh"
export FLEET_TMUX_SOCKET=read-screen-frame-$$ FLEET_STATE=$T/state
mkdir -p "$FLEET_STATE"
cleanup() {
  local rc=$?
  kill_own_tmux "$FLEET_TMUX_SOCKET" || rc=1
  reap_run_procs "$T"
  rm -rf "${T:?}"
  exit "$rc"
}
trap cleanup EXIT

fails=0
verdict() {
  local label=$1
  shift
  if "$@"; then printf 'PASS %s\n' "$label"
  else printf 'FAIL %s\n' "$label"; fails=$((fails + 1)); fi
}

cat > "$T/flip.py" <<'PY'
import sys, time
frames = ("\x1b[2J\x1b[HFRAME-A", "\x1b[2J\x1b[H\r\n\r\n\r\n\r\nFRAME-B")
while True:
    for f in frames:
        sys.stdout.write(f)
        sys.stdout.flush()
        time.sleep(0.003)
PY
tmux -L "$FLEET_TMUX_SOCKET" -f /dev/null new-session -d -s rsf -x 80 -y 24 "python3 $T/flip.py"
PANE=$(tmux -L "$FLEET_TMUX_SOCKET" display-message -p -t rsf '#{pane_id}')
for ((i = 0; i < 100; i++)); do
  tmux -L "$FLEET_TMUX_SOCKET" capture-pane -p -t "$PANE" | grep -q FRAME- && break
  sleep 0.05
done

PYTHONPATH="$ROOT/lib" python3 - "$PANE" > "$T/reads.txt" <<'PY'
import sys
import fleet_mesh as m

pane = sys.argv[1]
WANT = {"A": (7, 0), "B": (7, 4)}


def frame(screen):
    rows = screen.split("\n")
    a = rows[0].startswith("FRAME-A")
    b = len(rows) > 4 and rows[4].startswith("FRAME-B")
    return "A" if a and not b else "B" if b and not a else None


def two_calls():
    info = m._tmux_out("display-message", "-p", "-t", pane, "#{cursor_x}\t#{cursor_y}\t#{pane_in_mode}")
    screen = m._tmux_out("capture-pane", "-p", "-e", "-t", pane)
    cx, cy, _ = info.strip("\n").split("\t")
    return screen, int(cx), int(cy), False


seen, torn, unread = {"A": 0, "B": 0}, 0, 0
for _ in range(300):
    got = m._read_screen(pane)
    if not got or got[0] is None:
        unread += 1
        continue
    f = frame(got[0])
    if f is None or (got[1], got[2]) != WANT[f]:
        torn += 1
    else:
        seen[f] += 1
old_torn = 0
for _ in range(500):
    s, x, y, _ = two_calls()
    f = frame(s)
    if f is None or (x, y) != WANT[f]:
        old_torn += 1
        break
print("seen_a=%d seen_b=%d torn=%d unread=%d old_torn=%d" % (seen["A"], seen["B"], torn, unread, old_torn))
PY
cat "$T/reads.txt"
read -r reads < "$T/reads.txt"
val() { tr ' ' '\n' <<< "$reads" | sed -n "s/^$1=//p"; }

verdict 'control: the pane redrew during the reads (both frames read)' \
  bash -c '[ "$1" -gt 0 ] && [ "$2" -gt 0 ]' _ "$(val seen_a)" "$(val seen_b)"
verdict 'every _read_screen pairs the cursor with the frame its text shows' test "$(val torn)" -eq 0
verdict 'every _read_screen read the pane' test "$(val unread)" -eq 0
verdict 'control: a cursor read and a screen read in two tmux calls tear on this pane' test "$(val old_torn)" -ge 1

[ "$fails" -eq 0 ]

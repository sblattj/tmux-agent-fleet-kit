#!/usr/bin/env bash
# Issue #423: inspect the actual CLI process on a private tmux server.
set -eu
HERE=$(cd "$(dirname "$0")" && pwd -P)
. "$HERE/scrub_secret_env.sh"
for key in $(env | sed -n 's/^\(FLEET_[A-Za-z0-9_]*\)=.*/\1/p'); do unset "$key"; done
unset TMUX TMUX_PANE
FLEET=$HERE/../bin/fleet
GOAL=$HERE/../bin/fleet-goal
T=$(mktemp -d "/tmp/fleet-goal-file.XXXXXX")
T=$(cd "$T" && pwd -P)
export HOME=$T/home FLEET_STATE=$T/state FLEET_CONFIG_DIR=$T/config
export FLEET_TMUX_SOCKET=goalfile-$$ FLEET_TMUX_SESSION=goalfile FLEET_NO_DESKS=1 FLEET_STOP_WAIT=0
export FLEET_GOAL_FILE=$T/parent.json
mkdir -p "$HOME" "$FLEET_STATE" "$T/work"
. "$(dirname "$0")/reap_run_procs.sh"
cleanup() {
  local rc=$?
  kill_own_tmux "$FLEET_TMUX_SOCKET" || rc=1
  reap_run_procs "$T"
  rm -rf "${T:?}"
  exit "$rc"
}
trap cleanup EXIT
tm() { tmux -L "$FLEET_TMUX_SOCKET" "$@"; }
tm -f /dev/null new-session -d -s "$FLEET_TMUX_SESSION" -c "$T/work"
cat > "$T/stub" <<'PY'
#!/usr/bin/env python3
import json
import os
from pathlib import Path
import sys
import termios

state = Path(os.environ['FLEET_STATE'])
record = state / (os.environ['FLEET_NAME'] + '.seen')
data = {'argv': sys.argv[1:], 'goal': os.environ.get('FLEET_GOAL_FILE')}
record.with_suffix('.tmp').write_text(json.dumps(data))
record.with_suffix('.tmp').replace(record)
# Read the typed goal like a TUI, without the terminal's canonical line limit.
mode = termios.tcgetattr(sys.stdin)
mode[3] &= ~termios.ICANON
termios.tcsetattr(sys.stdin, termios.TCSANOW, mode)
print('? for shortcuts', flush=True)
for line in sys.stdin:
    record.with_suffix('.input').write_text(line)
PY
chmod +x "$T/stub"
export FLEET_CLAUDE_BIN=$T/stub FLEET_CODEX_BIN=$T/stub FLEET_OPENCODE_BIN=$T/stub
export FLEET_KIRO_BIN=$T/stub FLEET_AGY_BIN=$T/stub
goal="$T/goal with spaces.json"
"$GOAL" new "$goal" --goal 'Verify lane input.' >/dev/null
"$GOAL" condition "$goal" > "$T/condition.txt"
sid=11111111-2222-4333-8444-555555555555
fails=0

observe() {
  local label=$1 lane=$2 want=$3 marker=${4:-FLEET_GOAL_FILE names } input=${5:-argv} tries=100
  [ "$input" != tty ] || tries=160
  if python3 - "$FLEET_STATE/$lane" "$want" "$marker" "$input" "$tries" <<'PY'
import json
from pathlib import Path
import sys
import time

stem, want, marker, source, tries = sys.argv[1:]
record = Path(stem + '.seen')
terminal = Path(stem + '.input')
for _ in range(int(tries)):
    if record.is_file() and (source != 'tty' or terminal.is_file()):
        break
    time.sleep(.05)
row = json.loads(record.read_text()) if record.is_file() else {}
prompt = terminal.read_text() if source == 'tty' and terminal.is_file() else ' '.join(row.get('argv', []))
expected = marker + want
if not row or row['goal'] != (want or None) or ((expected in prompt) != bool(want)):
    print(f'  env={row.get("goal")!r}, prompt marker={expected!r}, observed={expected in prompt}')
    sys.exit(1)
PY
  then echo "PASS $label"; else echo "FAIL $label"; fails=$((fails + 1)); fi
}

end_lane() {
  "$FLEET" stop "$1" >/dev/null
  rm -f "$FLEET_STATE/$1.seen" "$FLEET_STATE/$1.input"
}

for cli in claude codex opencode kiro agy; do
  lane=gf-$cli
  target=$sid
  [ "$cli" != kiro ] || target=sess_$sid
  first=argv
  [ "$cli" != agy ] || first=tty
  "$FLEET" launch --no-proof --cli "$cli" --dir "$T/work" "$lane" goal "$T/condition.txt" >/dev/null
  observe "$cli goal launch carries path in environment and first prompt" \
    "$lane" "$goal" 'Work the living goal file ' "$first"
  end_lane "$lane"
  patch="{\"session_id\":\"$target\"}"
  if [ "$cli" = kiro ]; then
    # A pre-fix Kiro goal left a condition with --max on disk and no roster path.
    patch="{\"session_id\":\"$target\",\"goalFile\":null}"
  fi
  python3 "$HERE/../lib/fleet_roster.py" merge "$lane" "$patch" >/dev/null
  jq '.env.FLEET_GOAL_FILE = "/old/override.json"' "$FLEET_STATE/launch/$lane.launch.json" > "$T/launch.json"
  mv "$T/launch.json" "$FLEET_STATE/launch/$lane.launch.json"

  if "$FLEET" reopen "$lane" --no-proof >/dev/null; then
    observe "$cli reopen carries the path and ignores the obsolete saved override" "$lane" "$goal"
    end_lane "$lane"
  else
    echo "FAIL $cli reopen accepts an old saved FLEET_GOAL_FILE"
    fails=$((fails + 1))
    jq 'del(.env.FLEET_GOAL_FILE)' "$FLEET_STATE/launch/$lane.launch.json" > "$T/launch.json"
    mv "$T/launch.json" "$FLEET_STATE/launch/$lane.launch.json"
  fi
  "$FLEET" launch --no-proof --cli "$cli" --dir "$T/work" "$lane" resume "$target" >/dev/null
  observe "$cli direct resume carries path in environment and first prompt" "$lane" "$goal"
  end_lane "$lane"

  mkdir -p "$FLEET_STATE/handoff"
  printf 'Continue this scratch test.\n' > "$FLEET_STATE/handoff/$lane.md"
  "$FLEET" reopen "$lane" --fresh --no-proof >/dev/null
  observe "$cli fresh reopen carries path in environment and first prompt" "$lane" "$goal"
  end_lane "$lane"

  other=99999999-2222-4333-8444-555555555555
  [ "$cli" != kiro ] || other=sess_$other
  "$FLEET" launch --no-proof --cli "$cli" --dir "$T/work" "$lane" resume "$other" >/dev/null
  observe "$cli different session never receives the previous session's goal" "$lane" ''
  end_lane "$lane"

  "$FLEET" launch --no-proof --cli "$cli" --dir "$T/work" "$lane" prompt 'A new task.' >/dev/null
  observe "$cli new prompt strips parent goal even on a reused lane name" "$lane" ''
  end_lane "$lane"
  "$FLEET" launch --no-proof --cli "$cli" --dir "$T/work" "$lane" resume "$target" >/dev/null
  observe "$cli goalless resume strips parent goal" "$lane" ''
  end_lane "$lane"
done
hand="$T/handwritten.json"
"$GOAL" new "$hand" --goal 'Verify a handwritten condition.' >/dev/null
printf '/goal Work from %s. The file wins, or stop after 5 turns.\n' "$hand" > "$T/handwritten.txt"
"$FLEET" launch --no-proof --cli kiro --dir "$T/work" gf-hand goal "$T/handwritten.txt" >/dev/null
observe 'handwritten goal carries the same path in its prompt and environment' gf-hand "$hand" 'Work from '
end_lane gf-hand
[ "$fails" -eq 0 ]

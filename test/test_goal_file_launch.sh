#!/usr/bin/env bash
# Issue #423: inspect the actual CLI process on a private tmux server.
set -eu
HERE=$(cd "$(dirname "$0")" && pwd -P)
. "$HERE/scrub_secret_env.sh"
for key in $(env | sed -n 's/^\(FLEET_[A-Za-z0-9_]*\)=.*/\1/p'); do unset "$key"; done
export FLEET_OC_COMPACT_PLUGIN_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd -P)/stubs/opencode-compact-plugin"  # #704: no compact plugin refuses an opencode launch
unset TMUX TMUX_PANE
FLEET=$HERE/../bin/fleet
GOAL=$HERE/../bin/fleet-goal
T=$(mktemp -d "/tmp/fleet-goal-file.XXXXXX")
T=$(cd "$T" && pwd -P)
export HOME=$T/home FLEET_STATE=$T/state FLEET_CONFIG_DIR=$T/config
export CODEX_HOME=$T/codex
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
if sys.argv[1:] == ["--help"]: print("--port --agent --model"); sys.exit(0)  # OpenCode v1's flags: fleet reads them (#389)

state = Path(os.environ['FLEET_STATE'])
record = state / (os.environ['FLEET_NAME'] + '.seen')
data = {'argv': sys.argv[1:], 'goal': os.environ.get('FLEET_GOAL_FILE'), 'costTag': os.environ.get('FLEET_COST_TAG')}
record.with_suffix('.tmp').write_text(json.dumps(data))
record.with_suffix('.tmp').replace(record)
if os.environ['FLEET_NAME'] == 'gf-codex' and 'goals' in sys.argv[1:] and 'resume' not in sys.argv[1:]:
    stub = str(Path(sys.argv[0]).with_name('codex-goal'))
    os.execv(stub, [stub, *sys.argv[1:]])
# Read the typed goal like a TUI, without the terminal's canonical line limit.
mode = termios.tcgetattr(sys.stdin)
mode[3] &= ~termios.ICANON
termios.tcsetattr(sys.stdin, termios.TCSANOW, mode)
if os.environ["FLEET_NAME"] == "gf-agy":
    rule = "\u2500" * 40
    print(f"{rule}\n> \n{rule}\n? for shortcuts\x1b[2A\r\x1b[2C", end="", flush=True)
else:
    print("? for shortcuts", flush=True)
for line in sys.stdin:
    record.with_suffix('.input').write_text(line)
PY
chmod +x "$T/stub"
cp "$HERE/stubs/codex-goal" "$T/codex-goal"
export FLEET_CLAUDE_BIN=$T/stub FLEET_CODEX_BIN=$T/stub FLEET_OPENCODE_BIN=$T/stub
export FLEET_KIRO_BIN=$T/stub FLEET_AGY_BIN=$T/stub
goal="$T/goal with spaces.json"
"$GOAL" new "$goal" --goal 'Verify lane input.' >/dev/null
jq '.costTag = "fixture-only"' "$goal" > "$T/tagged.json"
mv "$T/tagged.json" "$goal"
"$GOAL" condition "$goal" > "$T/condition.txt"
sid=11111111-2222-4333-8444-555555555555
fails=0

observe() {
  local label=$1 lane=$2 want=$3 marker=${4:-FLEET_GOAL_FILE names } input=${5:-argv} resume_sid=${6:-} tries=100
  [ "$input" != tty ] || tries=160
  if python3 - "$FLEET_STATE/$lane" "$cli" "$want" "$marker" "$input" "$tries" "$resume_sid" <<'PY'
import json
import os
from pathlib import Path
import sqlite3
import sys
import time

stem, cli, want, marker, source, tries, resume_sid = sys.argv[1:]
record = Path(stem + '.seen')
terminal = Path(stem + '.input')
for _ in range(int(tries)):
    if record.is_file() and (source != 'tty' or terminal.is_file()):
        break
    time.sleep(.05)
row = json.loads(record.read_text()) if record.is_file() else {}
argv = iter(row.get('argv', []))
valued = {'-n', '-p', '-m', '-C', '-c', '-s', '-i', '--model', '--settings', '--append-system-prompt-file', '--plugin-dir',
          '--effort', '--enable', '--mcp-config', '--session-id', '--resume', '--port', '--prompt', '--agent',
          '--agent-engine', '--resume-id', '--conversation', '--log-file', '--add-dir'}
options, positional = {}, []
for arg in argv:
    if arg == '--':
        positional.extend(argv)
        break
    if arg in valued:
        options[arg] = next(argv)
    elif not arg.startswith('-'):
        positional.append(arg)
sid = options.get({'claude': '--resume', 'opencode': '-s', 'kiro': '--resume-id', 'agy': '--conversation'}.get(cli), '')
if cli == 'codex' and positional[:1] == ['resume']:
    sid = positional[1]
    positional = positional[2:]
if cli == 'kiro':
    assert positional.pop(0) == 'chat', positional
if cli == 'opencode':
    assert len(positional) == 1, positional  # project directory is the only positional
    positional = [options['--prompt']] if '--prompt' in options else []
if cli == 'agy':
    assert not positional, positional
    positional = [options['-i']] if '-i' in options else []
assert sid == resume_sid, (sid, resume_sid)
assert len(positional) <= 1, positional
prompt = positional[0] if positional else ''
if source == 'tty':
    assert not prompt, prompt
    prompt = terminal.read_text()
elif source == 'codex-tty':
    assert not prompt, prompt
    with sqlite3.connect(Path(os.environ['CODEX_HOME']) / 'goals_1.sqlite') as db:
        prompt, = db.execute('select objective from thread_goals').fetchone()
expected = marker + want
roster = json.loads((record.parent / 'roster.json').read_text())
if (not row or row['goal'] != (want or None) or roster[record.stem].get('goalFile') != (want or None)
        or row['costTag'] is not None or ((expected in prompt) != bool(want))):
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
  [ "$cli" != codex ] || first=codex-tty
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
    observe "$cli reopen carries the path and ignores the obsolete saved override" "$lane" "$goal" "" argv "$target"
    end_lane "$lane"
  else
    echo "FAIL $cli reopen accepts an old saved FLEET_GOAL_FILE"
    fails=$((fails + 1))
    jq 'del(.env.FLEET_GOAL_FILE)' "$FLEET_STATE/launch/$lane.launch.json" > "$T/launch.json"
    mv "$T/launch.json" "$FLEET_STATE/launch/$lane.launch.json"
  fi
  jq '.env.FLEET_GOAL_FILE = "/old/override.json"' "$FLEET_STATE/launch/$lane.launch.json" > "$T/launch.json"
  mv "$T/launch.json" "$FLEET_STATE/launch/$lane.launch.json"
  "$FLEET" launch --no-proof --cli "$cli" --dir "$T/work" "$lane" resume "$target" >/dev/null
  observe "$cli direct resume carries path in environment and first prompt" "$lane" "$goal" "" argv "$target"
  end_lane "$lane"

  mkdir -p "$FLEET_STATE/handoff"
  printf 'Continue this scratch test.\n' > "$FLEET_STATE/handoff/$lane.md"
  "$FLEET" reopen "$lane" --fresh --no-proof >/dev/null
  observe "$cli fresh reopen carries path in environment and first prompt" "$lane" "$goal"
  end_lane "$lane"

  python3 "$HERE/../lib/fleet_roster.py" merge "$lane" "{\"session_id\":\"$target\"}" >/dev/null
  other=99999999-2222-4333-8444-555555555555
  [ "$cli" != kiro ] || other=sess_$other
  "$FLEET" launch --no-proof --cli "$cli" --dir "$T/work" "$lane" resume "$other" >/dev/null
  observe "$cli different session never receives the previous session's goal" "$lane" '' "" argv "$other"
  end_lane "$lane"

  "$FLEET" launch --no-proof --cli "$cli" --dir "$T/work" "$lane" prompt 'A new task.' >/dev/null
  observe "$cli new prompt strips parent goal even on a reused lane name" "$lane" ''
  end_lane "$lane"
  "$FLEET" launch --no-proof --cli "$cli" --dir "$T/work" "$lane" resume "$target" >/dev/null
  observe "$cli goalless resume strips parent goal" "$lane" '' "" argv "$target"
  end_lane "$lane"
done
python3 "$HERE/../lib/fleet_roster.py" merge gf-cross \
  "$(jq -cn --arg sid "$sid" --arg path "$goal" '{cli:"claude",session_id:$sid,mode:"goal",goalFile:$path}')" >/dev/null
cli=agy
"$FLEET" launch --no-proof --cli agy --dir "$T/work" gf-cross resume "$sid" >/dev/null
observe 'a matching session ID under a different CLI never supplies its goal' gf-cross '' "" argv "$sid"
end_lane gf-cross

hand="$T/handwritten.json"
"$GOAL" new "$hand" --goal 'Verify a handwritten condition.' >/dev/null
jq '.costTag = "fixture-only"' "$hand" > "$T/tagged.json"
mv "$T/tagged.json" "$hand"
printf '/goal Work from %s. The file wins, or stop after 5 turns.\n' "$hand" > "$T/handwritten.txt"
"$FLEET" launch --no-proof --cli kiro --dir "$T/work" gf-hand goal "$T/handwritten.txt" >/dev/null
cli=kiro
observe 'handwritten goal carries the same path in its prompt and environment' gf-hand "$hand" 'Work from '
end_lane gf-hand
[ "$fails" -eq 0 ]

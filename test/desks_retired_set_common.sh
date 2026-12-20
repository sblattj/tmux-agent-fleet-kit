#!/usr/bin/env bash
# Part of issue #505: the desks of a 1.x fleet. Every case runs the real `fleet desks` from a copy of the kit with its own
# VERSION (0.74.0 or 1.0.0), on a private tmux server with temp state and a stub claude; never the live fleet.
# WATCH, LEARN, LISTEN and BROWSE are gone on 1.x when they are marked retired or have no roster row; one with a row and
# no mark works as on 0.x. INBOX is a default desk. `desks up` starts the timer process on 1.x only.
# DESKS_SET_TEST_ROOT: run against an older tree for a red run. Exit 1 on any FAIL.
set -u
for v in $(env | sed -n 's/^\(FLEET_[A-Za-z0-9_]*\)=.*/\1/p'); do unset "$v"; done
export FLEET_UI_PAGES=off  # never fetch the Fleet UI page from GitHub (#1021)
export FLEET_OC_COMPACT_PLUGIN_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd -P)/stubs/opencode-compact-plugin"  # #704: no compact plugin refuses an opencode launch
HERE=$(cd "$(dirname "$0")" && pwd -P)
ROOT=${DESKS_SET_TEST_ROOT:-$(cd "$HERE/.." && pwd -P)}
T=$(mktemp -d "${TMPDIR:-/tmp}/dskset.XXXXXX")
T=$(cd "$T" && pwd -P)
. "$HERE/no_host_tick.sh"
no_host_tick "$T"
export FLEET_TMUX_SOCKET=dskset-$$ FLEET_TMUX_SESSION=dks FLEET_CONFIG_DIR=$T/config FLEET_CLAUDE_HOME=$T/claude
export FLEET_SIDE_WATCH_SPAWN=0 FLEET_STOP_WAIT=1 FLEET_COST_MODE=off FLEET_TICK_NO_MESH_SCAN=1
export FLEET_LIVE_GLOB=$T/live/*.jsonl FLEET_STATE=$T/state-none
unset TMUX FLEET_ROLES_FILE
W=$T/work RF=$FLEET_CONFIG_DIR/roles.toml
mkdir -p "$FLEET_CONFIG_DIR" "$FLEET_CLAUDE_HOME/projects/slug" "$W" "$T/bin"
. "$(dirname "$0")/reap_run_procs.sh"
cleanup() {
  local rc=$?
  kill_own_tmux "$FLEET_TMUX_SOCKET" || rc=1
  reap_run_procs "$T"; rm -rf "${T:?}"
  exit "$rc"
}
trap cleanup EXIT
tm() { tmux -L "$FLEET_TMUX_SOCKET" "$@"; }

FAILS=0
t() { local label=$1; shift; if "$@" >/dev/null 2>&1; then echo "PASS $label"; else echo "FAIL $label"; FAILS=$((FAILS+1)); return 1; fi; }
eq() { if [ "$2" = "$3" ]; then echo "PASS $1"; else echo "FAIL $1 (expected '$2', got '$3')"; FAILS=$((FAILS+1)); fi; }
has() { printf '%s' "$1" | grep -qF -- "$2"; }
hasnot() { ! has "$1" "$2"; }
old_names() { printf '%s\n' "$1" | grep -E 'WATCH|LEARN|LISTEN|BROWSE'; }

cat > "$T/bin/claude" <<'EOS'
#!/usr/bin/env bash
printf '> '
sleep 600
EOS
# the timer process runs its jobs through this one: it only writes down which were started
cat > "$T/bin/jobs" <<EOS
#!/usr/bin/env bash
echo "\$*" >> "$T/jobs.log"
EOS
for c in codex kiro-cli agy; do
  printf '#!/usr/bin/env bash\n[ "${1:-}" != queue ] || exit 0\nprintf "> "\nwhile IFS= read -r _; do clear; printf "> "; done\nsleep 600\n' > "$T/bin/$c"
done
export XDG_CONFIG_HOME=$T/xdg/config XDG_DATA_HOME=$T/xdg/data; mkdir -p "$XDG_CONFIG_HOME/opencode" "$XDG_DATA_HOME"
printf '#!/usr/bin/env bash\nexport FLEET_STATE=%q XDG_DATA_HOME=%q\nexec python3 %q "$@"\n' \
  "$T/state-cli-opencode" "$XDG_DATA_HOME" "$HERE/stubs/opencode-desk" > "$T/bin/opencode"
chmod +x "$T/bin/"*
export FLEET_CLAUDE_BIN=$T/bin/claude FLEET_CODEX_BIN=$T/bin/codex FLEET_KIRO_BIN=$T/bin/kiro-cli
export FLEET_AGY_BIN=$T/bin/agy FLEET_OPENCODE_BIN=$T/bin/opencode

for v in 0.74.0 1.0.0; do
  mkdir -p "$T/kit-$v"
  (cd "$ROOT" && tar cf - --exclude ./.git --exclude ./test --exclude __pycache__ .) | tar xf - -C "$T/kit-$v"
  echo "$v" > "$T/kit-$v/VERSION"
done
kit() { FLEET=$T/kit-$1/bin/fleet; }
fresh() { # case name: new state and a new tmux server
  kill_own_tmux "$FLEET_TMUX_SOCKET" >/dev/null 2>&1 || true
  reap_run_procs "$T/state-"
  export FLEET_STATE=$T/state-$1
  mkdir -p "$FLEET_STATE"; rm -f "$RF"
}
up() { "$FLEET" desks up --no-proof --dir "$W" "$@" 2>&1; }
status() { "$FLEET" desks status 2>&1; }
rows() { jq -r 'keys | join(" ")' "$FLEET_STATE/roster.json" 2>/dev/null; }
wins() { tm list-windows -t "=$FLEET_TMUX_SESSION" -F '#{window_name}' 2>/dev/null | LC_ALL=C sort | tr '\n' ' '; }
panes() { tm list-panes -s -t "=$FLEET_TMUX_SESSION" -F '#{window_name} #{pane_id} #{pane_left} #{pane_top}' | LC_ALL=C sort; }
down() { FLEET_TICK_NO_UNREAD=1 "$FLEET" tick --no-hooks 2>/dev/null | grep '^WARN desks down' || true; }
plan() { "$FLEET" restore --dry-run --no-proof 2>&1; }
drop() { tm kill-pane -t "$(jq -r --arg d "$1" '.[$d].pane' "$FLEET_STATE/roster.json")"; }
retire() { # desks: the mark `fleet update` writes
  local d f=$FLEET_STATE/desks-off.json
  [ -s "$f" ] || echo '{}' > "$f"
  for d in "$@"; do
    jq --arg d "$d" '.[$d] = {since: 1, by: "update", retired: true, prior: null}' "$f" > "$f.n" && mv "$f.n" "$f"
  done
}


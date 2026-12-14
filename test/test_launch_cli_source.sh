#!/usr/bin/env bash
# Issue #754: fleet launch says where a worker's CLI came from. A dry run prints `## cli CLI source=SRC` (flag,
# roles.toml, kit, fallback, roster), a fallback adds reason=... and one `fleet: CLI fallback:` line on stderr, and a bad
# [cli] worker value is never swallowed. pr-loop hands launch its own source. fleet ls marks a worker whose CLI differs
# from the configured default. No tmux: dry runs only, a hand-made roster for fleet ls, and a tmux stub that knows no
# panes. Exit 1 on any FAIL.
set -u
for v in $(env | sed -n 's/^\(FLEET_[A-Za-z0-9_]*\)=.*/\1/p'); do unset "$v"; done
unset OTEL_RESOURCE_ATTRIBUTES TMUX XDG_CONFIG_HOME
HERE=$(cd "$(dirname "$0")" && pwd -P)
FLEET=$HERE/../bin/fleet
T=$(mktemp -d "${TMPDIR:-/tmp}/fleetclisrc.XXXXXX")
trap 'rm -rf "${T:?}"' EXIT
export HOME=$T/home
export FLEET_TMUX_SOCKET=fleetclisrc-$$ FLEET_TMUX_SESSION=clisrcsess TMUX_TMPDIR=$T/tmux
export FLEET_STATE=$T/state
export FLEET_CLAUDE_BIN=$HERE/stubs/claude FLEET_CODEX_BIN=$HERE/stubs/codex FLEET_OPENCODE_BIN=$HERE/stubs/opencode
export FLEET_KIRO_BIN=$HERE/stubs/kiro FLEET_AGY_BIN=$HERE/stubs/agy
export KIRO_HOME=$T/kiro CODEX_HOME=$T/codex FLEET_AGY_HOME=$T/agy
export FLEET_DIR=$T FLEET_NO_DESKS=1
export FLEET_CONFIG_DIR=$T/config
export FLEET_CLAUDE_HOME=$T/claude-home
mkdir -p "$HOME" "$TMUX_TMPDIR" "$FLEET_STATE" "$FLEET_CONFIG_DIR" "$KIRO_HOME" "$CODEX_HOME" "$FLEET_AGY_HOME" "$T/bin"
printf '#!/bin/sh\nexit 1\n' > "$T/bin/tmux"; chmod +x "$T/bin/tmux"  # no tmux server is ever reached
export PATH=$T/bin:$PATH
printf '%s\n' '{"prSweep": {"hosts": [{"kind": "github"}], "repos": ["acme/widget"]}}' > "$FLEET_STATE/watch.json"

FAILS=0
t() { # label cmd...
  local label=$1; shift
  if "$@" >/dev/null 2>&1; then echo "PASS $label"; else echo "FAIL $label"; FAILS=$((FAILS+1)); return 1; fi
}
has() { printf '%s' "$1" | grep -qF -- "$2"; }
hasnt() { ! printf '%s' "$1" | grep -qF -- "$2"; }
printf '%s\n' 'Do the thing.' > "$T/prompt.txt"
FILE=$FLEET_CONFIG_DIR/roles.toml
dry() { # NAME [flags]: stdout in $OUT, stderr in $ERR, exit in $RC
  local name=$1; shift
  RC=0; OUT=$("$FLEET" launch --dry-run --dir "$T" "$@" "$name" prompt "$T/prompt.txt" 2>"$T/err") || RC=$?; ERR=$(cat "$T/err")
}
cliline() { printf '%s\n' "$OUT" | grep -m1 '^## cli ' || true; }
show() { # one evidence line per dry run; a failed run adds its last stderr line
  echo "  $1: rc=$RC [$(cliline)] err=[$(printf '%s\n' "$ERR" | grep -m1 'CLI fallback' || true)]"
  [ "$RC" = 0 ] || echo "  $1 stderr: $(printf '%s\n' "$ERR" | tail -1)"
}

# ---- no file: the kit default, not a fallback
dry K1; show K1
t "no file: source=kit" has "$(cliline)" "## cli claude source=kit"
t "no file: no fallback line" hasnt "$ERR" "CLI fallback"

# ---- [cli] worker = "kiro"
printf '[cli]\nworker = "kiro"\n' > "$FILE"
dry F1; show F1
t "file kiro: source=roles.toml" has "$(cliline)" "## cli kiro source=roles.toml"
t "file kiro: no fallback line" hasnt "$ERR" "CLI fallback"
dry F2 --cli codex; show F2
t "--cli codex: source=flag" has "$(cliline)" "## cli codex source=flag"
dry F3 --needs monitor; show F3
t "file kiro, --needs monitor: claude, source=fallback" has "$(cliline)" "## cli claude source=fallback"
t "the fallback reason names monitor and kiro" bash -c 'printf "%s" "$1" | grep -q "reason=.*monitor.*kiro"' _ "$(cliline)"
t "--needs monitor prints one CLI fallback line" test "$(printf '%s\n' "$ERR" | grep -c 'fleet: CLI fallback: claude instead of kiro')" = 1
printf '[cli]\nworker = "claude"\n' > "$FILE"
dry F4 --needs monitor; show F4
t "file claude, --needs monitor: no fallback" has "$(cliline)" "## cli claude source=roles.toml"
t "file claude, --needs monitor: no fallback line" hasnt "$ERR" "CLI fallback"

# ---- a bad [cli] worker value is a fallback with a line, never silent
printf '[cli]\nworker = "Kiro"\n' > "$FILE"
dry B1; show B1
t "bad value Kiro: claude, source=fallback" has "$(cliline)" "## cli claude source=fallback"
t "bad value Kiro: the CLI fallback line names cli.worker" bash -c 'printf "%s" "$1" | grep "fleet: CLI fallback" | grep -q "cli.worker"' _ "$ERR"
printf '[cli]\ndesks = "kiro-cli"\n' > "$FILE"
dry B2; show B2
t "bad [cli] desks value: a worker falls back with a line" has "$ERR" "fleet: CLI fallback"

# ---- a roles.toml the launch does not read: XDG has one, FLEET_CONFIG_DIR points elsewhere
rm -f "$FILE"; mkdir -p "$T/xdg/fleet"; printf '[cli]\nworker = "kiro"\n' > "$T/xdg/fleet/roles.toml"
RC=0; OUT=$(XDG_CONFIG_HOME=$T/xdg "$FLEET" launch --dry-run --dir "$T" X1 prompt "$T/prompt.txt" 2>"$T/err") || RC=$?; ERR=$(cat "$T/err"); show X1
t "XDG file unread: claude source=kit" has "$(cliline)" "## cli claude source=kit"
t "XDG file unread: a line names the file it did not read" bash -c 'printf "%s" "$1" | grep -q "xdg/fleet/roles.toml"' _ "$ERR"
rm -rf "${T:?}/xdg"

# ---- the resolver fails outright: fallback, one line
mkdir -p "$T/shim"; REALPY=$(command -v python3)
printf '#!/usr/bin/env bash\ncase " $* " in *fleet_roles.py\\ get\\ cli\\ *) exit 3 ;; esac\nexec %q "$@"\n' "$REALPY" > "$T/shim/python3"
chmod +x "$T/shim/python3"
printf '[cli]\nworker = "kiro"\n' > "$FILE"
RC=0; OUT=$(PATH="$T/shim:$PATH" "$FLEET" launch --dry-run --dir "$T" S1 prompt "$T/prompt.txt" 2>"$T/err") || RC=$?; ERR=$(cat "$T/err"); show S1
t "resolver failure: source=fallback" has "$(cliline)" "## cli claude source=fallback"
t "resolver failure: one CLI fallback line" test "$(printf '%s\n' "$ERR" | grep -c 'fleet: CLI fallback')" = 1

# ---- callers pass their own source (pr-loop)
dry C1 --cli claude --cli-source fallback --cli-reason "pr-loop does not run kiro"; show C1
t "--cli-source fallback: recorded with the reason" has "$(cliline)" "## cli claude source=fallback reason=pr-loop does not run kiro"
t "--cli-source fallback prints the line" has "$ERR" "fleet: CLI fallback: claude instead of kiro: pr-loop does not run kiro"
dry C2 --cli kiro --cli-source roles.toml; show C2
t "--cli-source roles.toml: recorded" has "$(cliline)" "## cli kiro source=roles.toml"
dry C3 --cli-source roles.toml
t "--cli-source without --cli is refused" test "$RC" != 0
dry C4 --cli kiro --cli-source sideways
t "--cli-source with an unknown source is refused" test "$RC" != 0
dry C5 --cli claude --cli-source fallback
t "--cli-source fallback without --cli-reason is refused" test "$RC" != 0

# ---- pr-loop hands its source to launch
printf '[cli]\nworker = "kiro"\n' > "$FILE"
POUT=$("$FLEET" pr-loop start acme/widget#7 --as reviewer --dry-run 2>&1)
echo "  pr-loop kiro: $(printf '%s\n' "$POUT" | grep -m1 'would run: fleet launch' || true)"
t "pr-loop under kiro: launch --cli claude --cli-source fallback" has "$POUT" "launch --cli claude --cli-source fallback --cli-reason"
printf '[cli]\nworker = "codex"\n' > "$FILE"
POUT=$("$FLEET" pr-loop start acme/widget#7 --as reviewer --dry-run 2>&1)
t "pr-loop under codex: launch --cli codex --cli-source roles.toml" has "$POUT" "launch --cli codex --cli-source roles.toml"
POUT=$("$FLEET" pr-loop start acme/widget#7 --as reviewer --cli opencode --dry-run 2>&1)
t "pr-loop --cli opencode: a flag, no --cli-source" hasnt "$POUT" "--cli-source"

# ---- fleet ls marks a worker whose CLI differs from the configured default
printf '[cli]\nworker = "kiro"\n' > "$FILE"
cat > "$FLEET_STATE/roster.json" <<'JSON'
{"W1": {"cli": "claude", "mode": "goal", "role": "worker", "status": "parked", "cliSource": "fallback", "fallbackReason": "--needs monitor runs on claude only"},
 "W2": {"cli": "kiro", "mode": "goal", "role": "worker", "status": "parked", "cliSource": "roles.toml"},
 "W3": {"cli": "claude", "mode": "goal", "role": "worker", "status": "parked"},
 "DECIDE": {"cli": "claude", "mode": "desk", "role": "decide", "status": "live"}}
JSON
LOUT=$("$FLEET" ls 2>&1)
printf '%s\n' "$LOUT" | grep -E '^(W1|W2|W3|DECIDE) ' | sed 's/^/  ls: /'
line() { printf '%s\n' "$LOUT" | grep "^$1 " || true; }
t "ls: W1 marked with the default and its source and reason" bash -c 'printf "%s" "$1" | grep -q "cli-default=kiro source=fallback reason=\"--needs monitor runs on claude only\""' _ "$(line W1)"
t "ls: W2 on the default is not marked" hasnt "$(line W2)" "cli-default="
t "ls: W3 with no recorded source says source=unknown" has "$(line W3)" "cli-default=kiro source=unknown"
t "ls: a desk is not marked" hasnt "$(line DECIDE)" "cli-default="

[ "$FAILS" = 0 ] || { echo "$FAILS FAILED"; exit 1; }
echo "ALL PASS"

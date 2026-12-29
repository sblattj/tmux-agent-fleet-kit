#!/usr/bin/env bash
# test_tools_live.sh: a lane without a tool asks for it, waits, gets it and goes on with its work, in REAL sessions
# (#1170). The stub tests cover the kit's side; this one shows what the CLI and the model make of it. It starts real lanes
# with your logged-in account and uses its models, so it runs only with FLEET_TOOLS_LIVE=1. Run it before a release that
# changes the tool answers, or when a CLI is new.
#   FLEET_TOOLS_LIVE=1 test/test_tools_live.sh [--cli claude|codex|opencode] [--only path,control,...] [--model M]
#     [--tries 1-3 (default 3)] [--wait SECONDS for each step (default 600)] [--keep DIR: copy the session files there]
#     FLEET_TOOLS_LIVE_DRY=1 runs the setup and the cleanup, and starts no session; =hold waits in between, to be killed
# The scenarios and how a step is judged: test/tools_live.py. The tool itself: test/tools_live_toy.py, a small MCP server.
# Everything is throwaway, under one folder in /tmp: home, state, config, tmux server. Your real homes are only read, and
# checked at the end (test/live_home.sh). The login copy is deleted at the end, also when the run is cut off: a small
# process of its own watches this one, and cleans up when it is gone or when --limit seconds (default 14400) are over.
# A stand-in for macOS' `security` comes first on PATH: a CLI in a home without a keychain would open a dialog on your
# screen for each look, and this one says "no such item" instead.
# --keep holds whole sessions, which can name what is on your computer: don't put them in a public place.
set -u
[ "${FLEET_TOOLS_LIVE:-}" = 1 ] || { echo "SKIP test_tools_live.sh starts real sessions; set FLEET_TOOLS_LIVE=1"; exit 0; }
HERE=$(cd "$(dirname "$0")" && pwd -P)
ROOT=$(cd "$HERE/.." && pwd -P)
CLI=claude ONLY= MODEL= KEEP= LIMIT=14400
while [ $# -gt 0 ]; do
  [ $# -ge 2 ] || { echo "usage: see the top of $0" >&2; exit 2; }
  case $1 in
    --cli) CLI=$2 ;; --only) ONLY=$2 ;; --model) MODEL=$2 ;; --keep) KEEP=$2 ;; --limit) LIMIT=$2 ;;
    --tries) export FLEET_TOOLS_LIVE_TRIES=$2 ;; --wait) export FLEET_TOOLS_LIVE_WAIT=$2 ;;
    *) echo "unknown flag $1; see the top of $0" >&2; exit 2 ;;
  esac
  shift 2
done
case $LIMIT in ''|0*|*[!0-9]*) echo "--limit $LIMIT: a number of seconds" >&2; exit 2 ;; esac  # the watcher counts with it
case $CLI in
  claude) : "${ONLY:=path,control,missing,callers,desk,browser,probe,compact}" "${MODEL:=haiku}" ;;
  codex) : "${ONLY:=path,between,control,waits,missing,callers}" "${MODEL:=gpt-6-luna}" ;;
  opencode) : "${ONLY:=path,between,control,waits,goon,probe}" "${MODEL:=}" ;;  # no model: the one your opencode.json names. Not missing: the model leaves a tool alone that it does not see
  *) echo "FAIL --cli $CLI: this test knows claude, codex and opencode"; exit 2 ;;
esac
for b in tmux jq git python3; do command -v $b >/dev/null || { echo "FAIL $b is required"; exit 1; }; done
BIN=$(command -v "$CLI") || { echo "SKIP test_tools_live.sh: no $CLI on this computer"; exit 0; }
OC_CONF=${XDG_CONFIG_HOME:-$HOME/.config}/opencode/opencode.json OC_DATA=${XDG_DATA_HOME:-$HOME/.local/share}
OTHER_DIR=${TMUX_TMPDIR:-/tmp} OTHER_SOCK=${FLEET_TMUX_SOCKET:-fleet}  # where your own fleet's tmux server is: to be left alone
REAL_HOME=$HOME REAL_CDP=${FLEET_CDP_HOME:-$HOME/.local/lib/fleet-cdp-toolkit}
for v in $(env | sed -n 's/^\(FLEET_[A-Za-z0-9_]*\)=.*/\1/p;s/^\(CLAUDE[A-Za-z0-9_]*\)=.*/\1/p;s/^\(OPENCODE_[A-Za-z0-9_]*\)=.*/\1/p'); do
  case $v in FLEET_TOOLS_LIVE*) ;; *) unset "$v" ;; esac
done
unset TMUX TMUX_PANE CODEX_CONFIG SLASH_COMMAND_TOOL_CHAR_BUDGET ENABLE_CLAUDEAI_MCP_SERVERS

T=$(mktemp -d /tmp/toolslive.XXXXXX) || { echo "FAIL mktemp"; exit 1; }  # short: a tmux socket's path has a limit
T=$(cd "$T" && pwd -P) || { echo "FAIL the run's folder"; exit 1; }
trap 'rm -rf "${T:?}"' EXIT  # until cleanup below takes over: nothing runs yet, and no login is copied
trap 'exit 130' INT TERM HUP
. "$HERE/live_home.sh"
. "$HERE/no_host_tick.sh"
. "$HERE/reap_run_procs.sh"
live_home_begin "$T"
no_host_tick "$T"  # HOME is the run's own from here on
export TMUX_TMPDIR=$T/tmux FLEET_TMUX_SOCKET=toolslive-$$ FLEET_TMUX_SESSION=toolslive
mkdir -p "$TMUX_TMPDIR" "$T/state" "$T/config" "$T/out" "$T/work" "$T/bin"
# Nothing of this run may reach another tmux server, or a fleet server of a run would open its lanes there. Three guards:
# this `tmux` is the first one on every lane's PATH and refuses all but the run's own server; `boxed` takes the folders of
# the other servers' sockets away from everything the run starts, also from a tmux called by its full path; and the
# `python3` below refuses to start a fleet MCP server that has lost one of the run's settings.
bare_path() { printf '%s' "$PATH" | tr : '\n' | grep -v '/pr-shim/*$' | paste -sd: -; }
REAL_TMUX=$(PATH=$(bare_path) command -v tmux) REAL_PY=$(command -v python3)
cat > "$T/bin/tmux" <<G
#!/usr/bin/env bash
own=$T/tmux sock=$FLEET_TMUX_SOCKET real=$REAL_TMUX log=$T/tmux.refused
G
cat >> "$T/bin/tmux" <<'G'
name= path= next=
for a in "$@"; do
  case $next in L) name=$a; next=; continue ;; S) path=$a; next=; continue ;; x) next=; continue ;; esac
  case $a in --|-) break ;; -?*) ;; *) break ;; esac
  a=${a#-}
  while [ -n "$a" ]; do  # flags can come together, as in -uL NAME
    c=${a%"${a#?}"} a=${a#?}
    case $c in
      L) [ -n "$a" ] && name=$a || next=L; a= ;;
      S) [ -n "$a" ] && path=$a || next=S; a= ;;
      f|T|c) [ -n "$a" ] || next=x; a= ;;
      V) exec "$real" -V ;;
    esac
  done
done
[ -n "$path$name" ] || path=${TMUX%%,*}
if [ -n "$path" ]; then case $path in *..*) ;; "$own"/*|/tmp/fleet-lt-*/no-fleet-server) exec "$real" "$@" ;; esac
elif [ "$name" = "$sock" ] && [ "${TMUX_TMPDIR:-}" = "$own" ]; then exec "$real" "$@"; fi
echo "$(date -u +%H:%M:%S) name=$name path=$path TMUX_TMPDIR=${TMUX_TMPDIR:-} by=${FLEET_NAME:-?}: tmux $*" | cut -c1-300 >> "$log"
echo "tmux: refused: not this test run's own server" >&2; exit 1
G
cat > "$T/bin/python3" <<G
#!/usr/bin/env bash
run=$T sock=$FLEET_TMUX_SOCKET real=$REAL_PY
G
cat >> "$T/bin/python3" <<'G'
case "${1:-} ${2:-}" in *"/fleet_mesh.py serve"|*"/fleet_mesh_serve.py serve")
  bad= got=
  for v in FLEET_STATE FLEET_CONFIG_DIR HOME CODEX_HOME TMUX_TMPDIR; do
    got="$got $v=${!v-}"; case ${!v-} in *..*) bad="$bad $v" ;; "$run"/*) ;; *) bad="$bad $v" ;; esac
  done
  got="$got FLEET_TMUX_SOCKET=${FLEET_TMUX_SOCKET:-}"; [ "${FLEET_TMUX_SOCKET:-}" = "$sock" ] || bad="$bad FLEET_TMUX_SOCKET"
  case ${TMUX:-} in *..*) bad="$bad TMUX" ;; ''|"$run"/*|"/tmp/fleet-lt-$(id -u)/${FLEET_NAME:-?}/no-fleet-server",*) ;; *) bad="$bad TMUX" ;; esac  # the last: the kit's own dead end
  if [ -n "$bad" ]; then echo "refused ${FLEET_NAME:-?} (not the run's own:$bad)$got" >> "$run/mesh.starts"; exit 1; fi
  echo "ok ${FLEET_NAME:-?}$got" >> "$run/mesh.starts" ;;
esac
exec "$real" "$@"
G
chmod +x "$T/bin/tmux" "$T/bin/python3"
OTHERS=$( { (cd "$OTHER_DIR/tmux-$(id -u)" && pwd -P); (cd "/tmp/tmux-$(id -u)" && pwd -P); } 2>/dev/null | sort -u)
BOXED=(env)  # a list, not a function: what `aside` stops is then the program itself
boxed() { "${BOXED[@]}" "$@"; }
if command -v sandbox-exec > /dev/null; then
  BOX='(version 1)(allow default)(allow process-exec (literal "/bin/ps") (with no-sandbox))'  # ps is setuid, which a sandbox refuses
  while IFS= read -r d; do [ -z "$d" ] || BOX="$BOX(deny file* (subpath \"$d\"))(deny network-outbound (remote unix-socket (subpath \"$d\")))"; done <<< "$OTHERS"
  BOXED=(sandbox-exec -p "$BOX")
else
  while IFS= read -r d; do for x in "$d"/*; do
    [ -S "$x" ] && "$REAL_TMUX" -S "$x" list-sessions > /dev/null 2>&1 && { echo "FAIL a tmux server is running ($x), and only macOS' sandbox-exec can keep a run away from it; stop it first"; exit 1; }
  done; done <<< "$OTHERS"
fi
# your own fleet's server is only looked at: the watcher does it every second or two, since a window can be gone by the end
cat > "$T/look" <<G
#!/usr/bin/env bash
unset TMUX; export TMUX_TMPDIR=$OTHER_DIR
"$REAL_PY" -c 'import os, signal, sys; signal.alarm(5); os.execv(sys.argv[1], sys.argv[1:])' "$REAL_TMUX" -L "$OTHER_SOCK" list-panes -a -F '#{pane_id} #{window_name} #{pane_start_command}' 2>/dev/null
G
bash "$T/look" > "$T/panes.before"
guards() {  # each guard, tried before anything is started
  local d bad=
  must() { local want=$1 what=$2 rc=0; shift 2; "$@" > "$T/must.out" 2>&1 || rc=$?
    case $want$rc in ok0) ;; no0|ok*) bad=1; echo "FAIL guard: $what (rc=$rc) $(head -1 "$T/must.out")" ;; esac; }
  must ok "the run's own server starts" tmux -uL "$FLEET_TMUX_SOCKET" new-session -d -s guard "sleep 30"
  must ok "the run's own server answers" tmux -L "$FLEET_TMUX_SOCKET" list-panes -a
  tmux -L "$FLEET_TMUX_SOCKET" kill-server
  must no "tmux -L $OTHER_SOCK" env -u TMUX tmux -L "$OTHER_SOCK" list-panes -a
  must no "tmux -uL$OTHER_SOCK" env -u TMUX tmux "-uL$OTHER_SOCK" list-panes -a
  must no "no name, no TMUX" env -u TMUX tmux list-panes -a
  must no "the own name in the default folder" env -u TMUX -u TMUX_TMPDIR tmux -L "$FLEET_TMUX_SOCKET" list-panes -a
  [ "$(grep -c . "$T/tmux.refused" 2>/dev/null)" = 4 ] || { bad=1; echo "FAIL guard: not every refusal is on record"; }
  while IFS= read -r d; do [ -n "$d" ] || continue
    must no "by path" env -u TMUX tmux -S "$d/$OTHER_SOCK" list-panes -a
    ! command -v sandbox-exec > /dev/null || {
      must no "the folder $d" boxed ls "$d"
      must no "a full path, by name" boxed env -u TMUX -u TMUX_TMPDIR "$REAL_TMUX" -L "$OTHER_SOCK" list-panes -a
      must no "a full path, by path" boxed env -u TMUX "$REAL_TMUX" -S "$d/$OTHER_SOCK" list-panes -a
      must no "a full path, a new server" boxed env -u TMUX -u TMUX_TMPDIR "$REAL_TMUX" -L "$FLEET_TMUX_SOCKET" new-session -d true; }
  done <<< "$OTHERS"
  must no "a fleet server without the run's settings" env -u FLEET_TMUX_SOCKET FLEET_NAME=GUARD "$T/bin/python3" /none/lib/fleet_mesh.py serve
  grep -q '^refused GUARD' "$T/mesh.starts" 2>/dev/null || { bad=1; echo "FAIL guard: that refusal isn't on record"; }
  mv "$T/tmux.refused" "$T/out/guards.txt"; cat "$T/mesh.starts" >> "$T/out/guards.txt"; : > "$T/mesh.starts"
  [ -z "$bad" ] && echo "PASS the guards: only the run's own tmux server can be reached"
}
KID=
# bash acts on a signal only after the command in front has ended: `wait` it leaves at once. What is started here names $T/ in
# its command line: that is how the cleanup and the watcher find it when this shell is gone
aside() { local rc; "$@" & KID=$!; wait "$KID"; rc=$?; KID=; return $rc; }
cleanup() {
  local rc=$? looked
  trap - EXIT; trap '' INT TERM HUP
  if [ -n "$KEEP" ]; then
    mkdir -p "$KEEP" && for x in state/roster.json state/tools-log.jsonl state/inbox state/log state/launch trace.jsonl out work nohost-home/.claude/projects codex/sessions xdg/data/opencode/log dump; do
      [ ! -e "$T/$x" ] || { mkdir -p "$KEEP/$(dirname "$x")"; cp -R "$T/$x" "$KEEP/$(dirname "$x")/"; }
    done
    tmux -L "$FLEET_TMUX_SOCKET" list-panes -a -F '#{pane_id} #{window_name}' 2>/dev/null | while read -r p n; do
      tmux -L "$FLEET_TMUX_SOCKET" capture-pane -p -J -S -200 -t "$p" > "$KEEP/pane-$n.txt"; done
  fi
  # cut off: the driver goes with what it runs, so before anything else ends it, since such a command doesn't name $T/ itself
  [ -z "$KID" ] || reap_run_procs "$T"
  kill_own_tmux "$FLEET_TMUX_SOCKET" || rc=1
  if [ -s "$T/tmux.refused" ]; then echo "FAIL something asked for another tmux server, and was refused:"; sort -u "$T/tmux.refused" | head -5; rc=1; fi
  if grep -s '^refused' "$T/mesh.starts"; then echo "FAIL a fleet MCP server came up without the run's own settings, and was refused (above)"; rc=1; fi
  bash "$T/look" >> "$T/panes.seen"; looked=$?  # what the watcher saw, and what is there now
  if grep -vxFf "$T/panes.before" "$T/panes.seen" | grep -F "$(basename "$T")" | sort -u | cut -c1-300 | grep .; then
    echo "FAIL a pane of this run was on your own fleet's tmux server (above)"; rc=1
  elif [ "$looked" -gt 128 ]; then echo "FAIL your own fleet's tmux server gave no answer in 5 s: nobody knows if a pane of this run is on it"; rc=1
  else echo "PASS no pane of this run was seen on your own fleet's tmux server"; fi
  reap_run_procs "$T"
  for x in "$T"/state/launch/*.sh; do  # the kit gives each lane a folder outside of the run's: gone when nothing is in it
    [ ! -f "$x" ] || find "/tmp/fleet-lt-$(id -u)/$(basename "$x" .sh)" -depth -type d -empty -delete 2>/dev/null
  done
  HOME=$REAL_HOME live_home_end || rc=1  # takes the login copies away
  for _ in $(seq 20); do  # a CLI that is just ending can still write a file while its folder goes
    rm -rf "${T:?}" 2>/dev/null; [ -e "$T" ] || { sleep 1; [ -e "$T" ] || break; }
    reap_run_procs "$T"; sleep 0.5
  done
  if [ -e "$T" ]; then echo "FAIL $T is still there"; rc=1; else echo "PASS the run's folder and its login copy are gone"; fi
  exit $rc
}
trap cleanup EXIT
trap 'exit 130' INT TERM HUP
# the watcher, in a session of its own and nobody's child, so that what ends this run, or all of its children, doesn't end it
( exec python3 -c 'import os, sys; os.fork() and os._exit(0); os.setsid(); os.execvp("bash", ["bash"] + sys.argv[1:])' \
  "$HERE/tools_live_watch.sh" $$ "$T" "$LIMIT" ) > /dev/null 2>&1 < /dev/null &
disown

export FLEET_STATE=$T/state FLEET_CONFIG_DIR=$T/config FLEET_ROLES_FILE=$T/config/roles.toml FLEET_CLAUDE_MANAGED_DIRS=$T/managed
export FLEET_NO_DESKS=1 FLEET_SIDE_WATCH_SPAWN=0 FLEET_UI_PAGES=off FLEET_PROOF_TIMEOUT=120 FLEET_DIR=$T/work
export FLEET_PROBE_GIT_BASE=$T/git/ FLEET_PROBE_DEPTH=5 FLEET_PROBE_GH_API=http://127.0.0.1:1
export CDP_BASE=http://127.0.0.1:1 FLEET_CDP_HOME=$REAL_CDP  # cdp-toolkit gets no browser to reach
export CODEX_HOME=$T/codex XDG_CONFIG_HOME=$T/xdg/config XDG_DATA_HOME=$T/xdg/data XDG_STATE_HOME=$T/xdg/state XDG_CACHE_HOME=$T/xdg/cache
export TOOLS_LIVE_T=$T TOOLS_LIVE_MODEL=$MODEL
mkdir -p "$CODEX_HOME" "$XDG_CONFIG_HOME" "$XDG_DATA_HOME" "$XDG_STATE_HOME" "$XDG_CACHE_HOME"
printf '#!/bin/sh\necho "$*" | cut -d" " -f1 >> "%s/security.calls"\nexit 44\n' "$T" > "$T/bin/security"; chmod +x "$T/bin/security"
export PATH=$T/bin:$ROOT/bin:$PATH
guards || exit 1
TOY=$(jq -nc --arg s "$HERE/tools_live_toy.py" --arg t "$T/trace.jsonl" '{command: "python3", args: ["-I", $s, $t]}')

[ -z "${FLEET_TOOLS_LIVE_DRY:-}" ] || export LIVE_HOME_MIN_TOKEN_MIN=1  # nothing will use the login, so nothing can renew it
# --dead-refresh: a copy that can't renew itself, since a renewal here would end the real login. The value is never shown
dead_copy() {
  python3 -I -c 'import json, sys
d = json.load(open(sys.argv[1]))
sys.exit({"claude": lambda: d["claudeAiOauth"]["refreshToken"], "codex": lambda: d["tokens"]["refresh_token"]}[sys.argv[2]]() != "not-a-real-refresh-token")' "$1" "$CLI" 2>/dev/null &&
    echo "PASS the login copy's refresh token is the made-up one: yes" || { echo "FAIL the login copy's refresh token is the made-up one: no; no session is started"; exit 1; }
}
case $CLI in claude)
  export FLEET_CLAUDE_BIN=$BIN
  # never inside $(...): the exports would be lost
  HOME=$REAL_HOME live_home_claude "$T/nohost-home/.claude" --dead-refresh "$T/work" > "$T/login.txt" || { echo "SKIP test_tools_live.sh: $(cat "$T/login.txt")"; exit 0; }
  dead_copy "$CLAUDE_CONFIG_DIR/.credentials.json"
  jq --argjson s "$TOY" '.mcpServers = {toysrv: $s}' "$CLAUDE_CONFIG_DIR/.claude.json" > "$T/j" && cat "$T/j" > "$CLAUDE_CONFIG_DIR/.claude.json" ;;
codex)
  export FLEET_CODEX_BIN=$BIN CLAUDE_CONFIG_DIR=$T/nohost-home/.claude
  HOME=$REAL_HOME live_home_codex "$CODEX_HOME" --dead-refresh > "$T/login.txt" || { echo "SKIP test_tools_live.sh: $(cat "$T/login.txt")"; exit 0; }
  dead_copy "$CODEX_HOME/auth.json"
  jq -r '"[mcp_servers.toysrv]\ncommand = \(.command | tojson)\nargs = \(.args | tojson)"' <<< "$TOY" > "$CODEX_HOME/config.toml"
  boxed bash "$ROOT/install/codex.sh" --no-desks --prefix "$T/prefix" > "$T/out/install.txt" 2>&1 || { echo "FAIL install/codex.sh"; tail -5 "$T/out/install.txt"; exit 1; }
  # Codex hands an MCP server only what is listed for it, and the kit lists neither of these: its server would look for this
  # run's lanes on the default tmux server
  python3 -I - "$CODEX_HOME/config.toml" FLEET_TMUX_SOCKET FLEET_TMUX_SESSION TMUX_TMPDIR FLEET_CONFIG_DIR CODEX_HOME FLEET_NO_DESKS FLEET_CLAUDE_MANAGED_DIRS CLAUDE_CONFIG_DIR <<'P' || { echo "FAIL the settings of the fleet MCP server"; exit 1; }
import json, os, sys, tomllib
p, names = sys.argv[1], sys.argv[2:]
s, head = open(p).read(), "[mcp_servers.fleet.env]\n"
assert s.count(head) == 1, "no " + head
open(p, "w").write(s.replace(head, head + "".join("%s = %s\n" % (n, json.dumps(os.environ[n])) for n in names)))
got = tomllib.load(open(p, "rb"))["mcp_servers"]["fleet"]["env"]
assert all(got[n] == os.environ[n] for n in names), got
P
  ;;
opencode)
  export FLEET_OPENCODE_BIN=$BIN CLAUDE_CONFIG_DIR=$T/nohost-home/.claude
  export FLEET_OC_CONFIG_DIR=$XDG_CONFIG_HOME/opencode OPENCODE_CONFIG=$XDG_CONFIG_HOME/opencode/opencode.json
  [ -f "$OC_CONF" ] || { echo "SKIP test_tools_live.sh: no $OC_CONF to take a provider from"; exit 0; }
  mkdir -p "$FLEET_OC_CONFIG_DIR"  # only the provider and the models: no login file is taken along
  ( umask 077; jq --argjson s "$TOY" '{provider, model, small_model} | with_entries(select(.value != null))
      | .mcp = {toysrv: {type: "local", command: ([$s.command] + $s.args), enabled: true}}' "$OC_CONF" > "$OPENCODE_CONFIG" )
  export TOOLS_LIVE_MODEL=${MODEL:=$(jq -r '.model // empty' "$OC_CONF")}
  # OpenCode's own packages come from your folder, so a run downloads none (and none newer than you allow)
  for f in node_modules package.json package-lock.json; do
    [ ! -e "$(dirname "$OC_CONF")/$f" ] || cp -Rc "$(dirname "$OC_CONF")/$f" "$FLEET_OC_CONFIG_DIR/" 2>/dev/null || cp -R "$(dirname "$OC_CONF")/$f" "$FLEET_OC_CONFIG_DIR/"
  done
  for pl in opencode-goal-pro-max-complete-plugin opencode-compact-at-token-limit; do [ -d "$OC_DATA/$pl" ] && cp -R "$OC_DATA/$pl" "$XDG_DATA_HOME/"; done
  boxed bash "$ROOT/install/opencode.sh" --bypass --no-desks --prefix "$T/prefix" > "$T/out/install.txt" 2>&1 || { echo "FAIL install/opencode.sh"; tail -5 "$T/out/install.txt"; exit 1; }
  # where there were none to copy, OpenCode fetches them first, which can take longer than a launch waits for a session
  # .opencode too: the goal plugin makes it in a lane's folder, and at the next start OpenCode installs a package there. With this
  # home's empty download cache that takes about a minute, as long as a reopen may take
  git init -q "$T/warm"; mkdir -p "$T/warm/.opencode/goals"; port=$(python3 -c 'import socket; s = socket.socket(); s.bind(("127.0.0.1", 0)); print(s.getsockname()[1])')
  ( cd "$T/warm" && exec "${BOXED[@]}" "$BIN" serve --hostname 127.0.0.1 --port "$port" --cors "$T/warm/" ) > "$T/out/warm.txt" 2>&1 &  # --cors only to name $T/
  aside curl -sS --retry 60 --retry-delay 1 --retry-connrefused --max-time 240 -o /dev/null --stderr "$T/out/warm-curl.txt" "http://127.0.0.1:$port/config" \
    || echo "note: OpenCode was not ready before the first lane: $(tail -1 "$T/out/warm-curl.txt")"
  reap_run_procs "$T/warm" ;;
esac
for v in HOME FLEET_STATE FLEET_CONFIG_DIR CODEX_HOME CLAUDE_CONFIG_DIR TMUX_TMPDIR; do
  case ${!v-} in "$T"/*) echo "$v=${!v}" ;; *) echo "FAIL $v is not in the run's folder"; exit 1 ;; esac
done
echo "tmux -L $FLEET_TMUX_SOCKET, $CLI $("$BIN" --version 2>/dev/null | head -1)"

# two panes that run what the test hands them: one is ROUTE's lane, one a shell that belongs to no lane
cat > "$T/bin/runner" <<'R'
#!/usr/bin/env bash
case ${1:-} in --version) echo 0; exit 0 ;; debug|auth) exit 0 ;; sandbox|features|mcp) exit 64 ;; esac
d=$TOOLS_LIVE_T/run/${RUN_AS:-$FLEET_NAME}; mkdir -p "$d"; echo $$ > "$d/up"
while :; do
  if [ -f "$d/cmd" ]; then
    mv "$d/cmd" "$d/doing"; bash "$d/doing" > "$d/out.tmp" 2>&1 < /dev/null; echo "rc=$?" >> "$d/out.tmp"; mv "$d/out.tmp" "$d/out"
  fi
  sleep 0.1
done &
trap 'kill $!' EXIT
while printf '\n\xe2\x9d\xaf ' && IFS= read -r _; do :; done
R
chmod +x "$T/bin/runner"
echo "You stand in for ROUTE." > "$T/route.txt"
FLEET_CLAUDE_BIN=$T/bin/runner boxed "$ROOT/bin/fleet" launch --no-proof --cli claude --role route --dir "$T/work" ROUTE prompt "$T/route.txt" > "$T/out/ROUTE.launch.txt" 2>&1 \
  || { echo "FAIL the stand-in for ROUTE didn't start"; cat "$T/out/ROUTE.launch.txt"; exit 1; }
tmux -L "$FLEET_TMUX_SOCKET" new-window -d -t "=$FLEET_TMUX_SESSION:" -n human -e FLEET_NAME= -e FLEET_ROLE= -e RUN_AS=human "$T/bin/runner"
for who in ROUTE human; do
  for _ in $(seq 100); do [ ! -s "$T/run/$who/up" ] || break; sleep 0.1; done
  [ -s "$T/run/$who/up" ] || { echo "FAIL the pane of $who takes no commands"; exit 1; }
done
# what the CLI's fleet MCP server really gets, read back from one that the CLI starts by itself, in a pane like a lane's,
# with no session and no model
echo "export FLEET_NAME=PREFLIGHT FLEET_ROLE=worker; cd $(printf '%q' "$T/work")" > "$T/pre"
case $CLI in
  claude) echo "$(printf '%q' "$BIN") --plugin-dir $(printf '%q' "$ROOT") mcp list" ;;
  opencode) printf "export OPENCODE_CONFIG_CONTENT='%s'\n%q mcp list\n" "$(jq -nc --arg m "$ROOT/lib/fleet_mesh_serve.py" '{mcp: {fleet: {type: "local", command: ["python3", $m, "serve"], enabled: true}}}')" "$BIN" ;;
  codex) printf '%q -I %q %q\n' "$REAL_PY" "$HERE/tools_live_codex_mcp.py" "$BIN" ;;
esac >> "$T/pre"
mv "$T/pre" "$T/run/human/cmd"
for _ in $(seq 1200); do [ ! -f "$T/run/human/out" ] || break; sleep 0.1; done
if grep -q '^ok PREFLIGHT ' "$T/mesh.starts" && ! grep -q '^refused' "$T/mesh.starts"; then
  echo "PASS $CLI hands its fleet MCP server the run's own settings:$(sed -n 's/^ok PREFLIGHT//p' "$T/mesh.starts" | head -1)"
else echo "FAIL $CLI's fleet MCP server isn't shown to get the run's own settings; no session is started"; tail -5 "$T/run/human/out"; exit 1; fi
rm -f "$T/run/human/out"
case ${FLEET_TOOLS_LIVE_DRY:-} in
  '') ;;
  hold) echo "UP $T"; aside bash -c 'exec -a "$0" sleep 3600' "$T/hold" ;;
  *) echo "PASS set up; no session was started"; exit 0 ;;
esac
aside "${BOXED[@]}" python3 "$HERE/tools_live.py" "$CLI" "$ONLY" "$T/"; rc=$?
[ ! -s "$T/security.calls" ] || { echo "looks at the keychain, all answered by the stand-in:"; sort "$T/security.calls" | uniq -c; }
exit $rc

#!/usr/bin/env bash
# Issue #293: opencode over ACP (fleet launch --cli opencode --transport acp).
# Stub part (always runs, CI): the lane runs `opencode acp --port N` with its own OPENCODE_CONFIG_CONTENT (permission
# allow plus the fleet mesh, direct MCP merged in once), OPENCODE_CONFIG and OPENCODE_PERMISSION unset unless --env sets
# them on purpose, the role agent sent as mode=fleet-ROLE and required: a mode the agent refuses, or reports back with
# another value, fails the launch, while an optional option (model) that fails only lands in configErrors.
# Live part (ACP_LIVE=1 and opencode on PATH, else it skips with a reason; it spends tokens): the issue's acceptance,
# each with a control that must differ: an outside-dir write with zero permission requests, the worker role's
# `fleet launch*` deny rule still blocks, /goal runs the goal plugin and the launch's title check passes, and a reopen
# restores model and mode (the session/load answer, before the kit sends them again).
# Everything lives in a scratch dir: FLEET_STATE, a private tmux -L socket, XDG dirs (a copy of the opencode config,
# fresh data and state, so opencode's sessions never land in the real store). #309: test/live_home.sh also fingerprints
# the real homes (~/.config/opencode included) before the live part and checks them after it; a change adds to FAILS.
# Exit 1 on any FAIL.
set -u
for v in $(env | sed -n 's/^\(FLEET_[A-Za-z0-9_]*\)=.*/\1/p'); do unset "$v"; done
export FLEET_UI_PAGES=off  # never fetch the Fleet UI page from GitHub (#1021)
export FLEET_OC_COMPACT_PLUGIN_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd -P)/stubs/opencode-compact-plugin"  # #704: no compact plugin refuses an opencode launch
. "$(dirname "$0")/no_host_roles.sh"
HERE=$(cd "$(dirname "$0")" && pwd -P)
FLEET=$HERE/../bin/fleet
T=$(mktemp -d "${TMPDIR:-/tmp}/fleetoc.XXXXXX")
export FLEET_TMUX_SOCKET=fleetoc-$$
export FLEET_TMUX_SESSION=ocsess
export FLEET_STATE=$T/state
export FLEET_DIR=$T
export FLEET_NO_DESKS=1
export FLEET_CLAUDE_HOME=$T/claude-home
export FLEET_STOP_WAIT=1
export FLEET_ACP_STOP_WAIT=2
export FLEET_ACP_START_T=30
export STUB_ACP_STORE=$T/stub-store
export FLEET_ACP_AGENT_CMD="python3 $HERE/stubs/acp-agent"
export FLEET_OPENCODE_BIN=$HERE/stubs/opencode
export XDG_CONFIG_HOME=$T/xdg-config XDG_DATA_HOME=$T/xdg-data XDG_STATE_HOME=$T/xdg-state
export OPENCODE_CONFIG=$T/shell-opencode.json  # what the user's shell exports; a lane must not inherit it
export FLEET_CDP_URL=http://127.0.0.1:1 CDP_ARTIFACT_DIR=$T/cdp  # #646: the live part ticks; its tick never reads the browser on the live port
unset OPENCODE_CONFIG_CONTENT OPENCODE_PERMISSION
mkdir -p "$FLEET_STATE" "$STUB_ACP_STORE" "$XDG_CONFIG_HOME/opencode" "$T/work"
# sw DEST: the one way this test writes a file (stdin to DEST). DEST must not be a link and its real path must sit under
# the scratch dir, so no write can follow a symlink out to the real HOME (a copied opencode.json link once did)
TREAL=$(python3 -c 'import os, sys; print(os.path.realpath(sys.argv[1]))' "$T")
sw() {
  local r; r=$(python3 -c 'import os, sys; print(os.path.realpath(sys.argv[1]))' "$1")
  # a pipeline runs sw in a subshell, so a refusal ends the whole test with TERM ($$ is the test's own shell)
  case $r in "$TREAL"/*) ;; *) echo "FATAL sw: $1 resolves to $r, outside the scratch dir $TREAL" >&2; kill -TERM $$; exit 2 ;; esac
  [ ! -L "$1" ] || { echo "FATAL sw: $1 is a symlink" >&2; kill -TERM $$; exit 2; }
  cat > "$1"
}
trap 'echo "== stopped by the scratch-write guard"; exit 2' TERM
echo '{"agent":{"fleet-worker":{"permission":{"bash":{"fleet launch*":"deny"}}}}}' | sw "$XDG_CONFIG_HOME/opencode/opencode.json"
. "$(dirname "$0")/reap_run_procs.sh"
. "$HERE/live_home.sh"
cleanup() {
  local rc=$?
  kill_own_tmux "$FLEET_TMUX_SOCKET" || rc=1  # #305: a refused kill fails the test, never leaks silently
  reap_run_procs "$T"; [ -n "${ACP_KEEP:-}" ] || rm -rf "${T:?}"; echo "T=$T"
  exit "$rc"
}
trap cleanup EXIT

FAILS=0
# the guard itself: a link out of the scratch dir is refused and nothing is written through it (its own bash, so the
# TERM it sends ends that shell, not this test)
GO=$(mktemp "${TMPDIR:-/tmp}/fleetoc-guard.XXXXXX"); ln -s "$GO" "$T/guard-link"
printf 'x\n' | bash -c "TREAL=$TREAL; $(declare -f sw); sw \"\$1\"" _ "$T/guard-link" 2>/dev/null
[ ! -s "$GO" ] && echo "PASS guard: a write through a link out of the scratch dir is refused" || { echo "FAIL guard: wrote through the link"; FAILS=$((FAILS+1)); }
rm -f "$GO" "$T/guard-link"
t() { # label cmd...
  local label=$1; shift
  if "$@" >/dev/null 2>&1; then echo "PASS $label"; else echo "FAIL $label"; FAILS=$((FAILS+1)); return 1; fi
}
A=$FLEET_STATE/acp
wait_count() { # name text n [secs]: until n agent frames hold text
  local i; for i in $(seq $(( ${4:-15} * 5 ))); do
    [ "$(grep -F -- '"dir": "<"' "$A/$1.frames.jsonl" 2>/dev/null | grep -cF -- "$2")" -ge "$3" ] && return 0; sleep 0.2; done; return 1
}
perm_reqs() { grep -F -- '"dir": "<"' "$A/$1.frames.jsonl" 2>/dev/null | grep -cF 'session/request_permission'; }
occ_of() { # dry-run output -> the OPENCODE_CONFIG_CONTENT JSON the script exports
  local line; line=$(printf '%s\n' "$1" | grep '^export OPENCODE_CONFIG_CONTENT=') || return 1
  bash -c "$line; printf '%s' \"\$OPENCODE_CONFIG_CONTENT\""
}
cfg_of() { printf '%s\n' "$1" | sed -n '/^## acp config/,/^## prompt/p' | sed '1d;$d'; }
printf '%s\n' 'reply PONG' | sw "$T/first.txt"

# ---- (1) dry run: argv, env, the config content, the required role mode
out=$("$FLEET" launch --dry-run --cli opencode --dir "$T/work" --transport acp W1 prompt "$T/first.txt" 2>&1)
cfg=$(cfg_of "$out"); occ=$(occ_of "$out")
t "dry run: the agent command is the native ACP agent (stub argv here)" bash -c 'jq -e ".argv|length>0" <<< "$1"' _ "$cfg"
t "dry run: the script unsets OPENCODE_CONFIG, OPENCODE_PERMISSION and prompt/experimental overrides" bash -c 'printf "%s\n" "$1" | grep -E "^unset .*\bOPENCODE_CONFIG\b" | grep -q "OPENCODE_PERMISSION" && printf "%s\n" "$1" | grep -q "OPENCODE_DISABLE_AUTOUPDATE=1"' _ "$out"
t "dry run: OPENCODE_CONFIG_CONTENT disables autoupdate, allows unattended tools, denies question/plan tools" bash -c 'jq -e ".autoupdate==false and .permission[\"*\"]==\"allow\" and .permission.bash==\"allow\" and .permission.external_directory==\"allow\" and .permission.question==\"deny\" and .permission.plan_enter==\"deny\" and .permission.plan_exit==\"deny\"" <<< "$1"' _ "$occ"
t "dry run: OPENCODE_CONFIG_CONTENT has the fleet mesh" bash -c 'jq -e --arg m "$2" ".mcp.fleet.command==[\"python3\",\$m,\"serve\"] and .mcp.fleet.enabled" <<< "$1"' _ "$occ" "$(cd "$HERE/../lib" && pwd -P)/fleet_mesh_serve.py"
t "dry run: the mesh is not sent a second time in mcpServers" bash -c 'jq -e ".mcpServers==[]" <<< "$1"' _ "$cfg"
t "dry run: config mode=fleet-worker, required" bash -c 'jq -e ".config.mode==\"fleet-worker\" and .requireConfig==[\"mode\"]" <<< "$1"' _ "$cfg"
t "dry run: the shell's OPENCODE_CONFIG is not re-exported" bash -c '! printf "%s\n" "$1" | grep -q "^export OPENCODE_CONFIG="' _ "$out"
out=$("$FLEET" launch --dry-run --cli opencode --dir "$T/work" --transport acp --env OPENCODE_CONFIG=/on/purpose.json W1 prompt "$T/first.txt" 2>&1)
t "dry run --env OPENCODE_CONFIG=X: set on purpose, after the unset" bash -c 'printf "%s\n" "$1" | awk "/^unset .*OPENCODE_CONFIG/{u=NR} /^export OPENCODE_CONFIG=\\/on\\/purpose.json/{e=NR} END{exit !(u && e > u)}"' _ "$out"
out=$("$FLEET" launch --dry-run --cli opencode --dir "$T/work" --transport acp --model ferry/flash W1 prompt "$T/first.txt" 2>&1)
t "dry run --model: model in the config, not required" bash -c 'jq -e ".config.model==\"ferry/flash\" and .requireConfig==[\"mode\"]" <<< "$1"' _ "$(cfg_of "$out")"
out=$(XDG_CONFIG_HOME=$T/none "$FLEET" launch --dry-run --cli opencode --dir "$T/work" --transport acp W1 prompt "$T/first.txt" 2>&1)
t "dry run, no role agent installed: no mode, nothing required (warned)" bash -c 'jq -e "(.config|has(\"mode\")|not) and .requireConfig==[]" <<< "$(printf "%s\n" "$1" | sed -n "/^## acp config/,/^## prompt/p" | sed "1d;\$d")" && printf "%s" "$1" | grep -q "fleet-worker not installed"' _ "$out"
out=$("$FLEET" launch --dry-run --cli claude --dir "$T/work" --transport acp W1 prompt "$T/first.txt" 2>&1)
t "control: a claude ACP lane gets no OPENCODE_CONFIG_CONTENT and requires nothing" bash -c '! printf "%s\n" "$1" | grep -q OPENCODE_CONFIG_CONTENT && jq -e ".requireConfig==[]" <<< "$2"' _ "$out" "$(cfg_of "$out")"
out=$("$FLEET" launch --dry-run --cli opencode --dir "$T/work" W1 prompt "$T/first.txt" 2>&1)
t "control: tmux stays the default for opencode (no ACP host, runs TUI with --auto and unattended OPENCODE_CONFIG_CONTENT)" bash -c '! printf "%s" "$1" | grep -q fleet_acp_host && printf "%s" "$1" | grep -q -- "--auto --port" && printf "%s" "$1" | grep -q "OPENCODE_CONFIG_CONTENT="' _ "$out"
t "no state written by the dry runs" test ! -e "$FLEET_STATE/roster.json"

# ---- (2) stub: the required mode is sent and taken
out=$("$FLEET" launch --no-proof --cli opencode --dir "$T/work" --transport acp oc-ok prompt "$T/first.txt" 2>&1); rc=$?
t "stub launch: OK transport=acp" bash -c '[ "$2" = 0 ] && printf "%s" "$1" | grep -q "^OK oc-ok .*transport=acp"' _ "$out" "$rc" || printf '%s\n' "$out" >&2
sid=$(jq -r '."oc-ok".session_id // empty' "$FLEET_STATE/roster.json")
t "stub launch: the agent got mode=fleet-worker" bash -c 'jq -e ".config.mode==\"fleet-worker\"" "$1"' _ "$STUB_ACP_STORE/$sid.json"
t "stub launch: no config errors" bash -c 'jq -e "(.configErrors // [])==[]" "$1"' _ "$A/oc-ok.status.json"
"$FLEET" stop oc-ok >/dev/null 2>&1

# ---- (3) stub: a refused mode fails the launch; a mode reported back unchanged fails it; a refused model does not
out=$(STUB_ACP_REJECT=mode=fleet-worker "$FLEET" launch --no-proof --cli opencode --dir "$T/work" --transport acp oc-rej prompt "$T/first.txt" 2>&1); rc=$?
t "mode refused by the agent: the launch fails" bash -c '[ "$2" != 0 ] && ! printf "%s" "$1" | grep -q "^OK oc-rej"' _ "$out" "$rc" || printf '%s\n' "$out" >&2
t "mode refused: the host says why (required config option mode)" grep -q "required config option mode=fleet-worker not applied" "$A/oc-rej.host.log" "$A/oc-rej.status.json"
remote_error='Failed to load remote config: the server returned a login page instead of JSON.
Run `opencode auth login` to re-authenticate.'
out=$(STUB_ACP_CONFIG_ERROR="$remote_error" STUB_ACP_REJECT=mode=fleet-worker "$FLEET" launch --no-proof --cli opencode --dir "$T/work" --transport acp oc-rej prompt "$T/first.txt" 2>&1)
t "current ACP remote-config error files an AUTH ask" grep -qF 'routed to AUTH as A1' <<< "$out"
out=$(STUB_ACP_CONFIG_ERROR="help mentions opencode auth login" STUB_ACP_REJECT=mode=fleet-worker "$FLEET" launch --no-proof --cli opencode --dir "$T/work" --transport acp oc-rej prompt "$T/first.txt" 2>&1)
t "old sign-in and current unrelated mention give the generic startup error" grep -qF 'did not start' <<< "$out"
out=$(STUB_ACP_STICKY=mode "$FLEET" launch --no-proof --cli opencode --dir "$T/work" --transport acp oc-sticky prompt "$T/first.txt" 2>&1); rc=$?
t "mode answered OK but reported back as the old value: the launch fails" bash -c '[ "$2" != 0 ] && ! printf "%s" "$1" | grep -q "^OK oc-sticky"' _ "$out" "$rc" || printf '%s\n' "$out" >&2
out=$(STUB_ACP_REJECT=model=ferry/nope "$FLEET" launch --no-proof --cli opencode --dir "$T/work" --transport acp --model ferry/nope oc-model prompt "$T/first.txt" 2>&1); rc=$?
t "control: a refused model (not required) still launches" bash -c '[ "$2" = 0 ] && printf "%s" "$1" | grep -q "^OK oc-model"' _ "$out" "$rc" || printf '%s\n' "$out" >&2
t "control: the refused model is in configErrors" bash -c 'jq -e "[.configErrors[]?|select(.configId==\"model\")]|length==1" "$1"' _ "$A/oc-model.status.json"
"$FLEET" stop oc-model >/dev/null 2>&1
out=$(STUB_ACP_STICKY=model "$FLEET" launch --no-proof --cli opencode --dir "$T/work" --transport acp --model ferry/flash oc-model2 prompt "$T/first.txt" 2>&1); rc=$?
t "control: a model reported back unchanged launches, and is in configErrors" bash -c '[ "$2" = 0 ] && jq -e "[.configErrors[]?|select(.configId==\"model\")]|length==1" "$1"' _ "$A/oc-model2.status.json" "$rc" || printf '%s\n' "$out" >&2
"$FLEET" stop oc-model2 >/dev/null 2>&1

# ---- (4) live: the acceptance of #293 against a real opencode, only on request
if [ "${ACP_LIVE:-0}" != 1 ]; then
  echo "SKIP live opencode acp acceptance: set ACP_LIVE=1 (needs opencode on PATH, its config with the fleet role agents and a working model; it spends tokens)"
elif ! command -v opencode >/dev/null 2>&1; then
  echo "SKIP live opencode acp acceptance: opencode is not on PATH"
elif ! jq -e '.agent["fleet-worker"]' "${ACP_LIVE_OPENCODE_CONFIG:-$HOME/.config/opencode}/opencode.json" >/dev/null 2>&1; then
  echo "SKIP live opencode acp acceptance: no fleet-worker agent in ${ACP_LIVE_OPENCODE_CONFIG:-$HOME/.config/opencode}/opencode.json (run install/opencode.sh)"
else
  live_home_begin "$T"
  unset FLEET_ACP_AGENT_CMD
  FLEET_OPENCODE_BIN=$(command -v opencode)
  src=${ACP_LIVE_OPENCODE_CONFIG:-$HOME/.config/opencode}
  # a copy of the installed config (role agents, goal plugin, providers); the original is never written. opencode.json
  # is usually a symlink (dotai renders .dotai-opencode.json), so it is read into a new regular file, never copied as
  # a link: a later write to the copy must not land in the real config. A sha guard below proves it did not.
  real=$(python3 -c 'import os, sys; print(os.path.realpath(sys.argv[1]))' "$src/opencode.json")
  realsha=$(shasum "$real" | cut -d' ' -f1)
  mkcopy() { # dest [jq filter]: the config dir's parts as plain copies, opencode.json written fresh through jq
    rm -rf "${1:?}"; mkdir -p "$1"
    local p; for p in agents agent plugins plugin command commands skill skills AGENTS.md package.json node_modules; do
      [ ! -e "$src/$p" ] || cp -R "$src/$p" "$1/$p"; done
    jq "${2:-.}" "$real" | sw "$1/opencode.json"
  }
  mkcopy "$XDG_CONFIG_HOME/opencode"
  mkcopy "$T/xdg-norole/opencode" 'del(.agent["fleet-worker"])'
  t "live: the scratch configs are regular files, not links to the real one" bash -c '[ -f "$1" ] && [ ! -L "$1" ] && [ -f "$2" ] && [ ! -L "$2" ] && jq -e ".agent[\"fleet-worker\"]" "$1" && ! jq -e ".agent[\"fleet-worker\"]" "$2"' _ "$XDG_CONFIG_HOME/opencode/opencode.json" "$T/xdg-norole/opencode/opencode.json"
  # opencode's data dir (sessions, auth.json) is the scratch XDG_DATA_HOME: a provider that keys through auth.json
  # needs its key in the config instead (ACP_LIVE_OPENCODE_CONFIG points at such a config dir)
  OUT=$(mktemp -d "${TMPDIR:-/tmp}/fleetoc-outside.XXXXXX")
  mkdir -p "$T/fakebin"; printf '#!/bin/sh\necho "$*" >> %q\n' "$T/fleet-ran.txt" | sw "$T/fakebin/fleet"; chmod +x "$T/fakebin/fleet"
  export PATH=$T/fakebin:$PATH
  LT=${ACP_LIVE_T:-300}
  turn_done() { wait_count "$1" stopReason 1 "$LT"; }

  # (a) outside-dir write: zero permission requests; control: with permission ask, at least one. The model in a
  # fleet-worker lane refuses an outside write on its own (the role's rules say stay in the lane dir), so it never
  # reaches opencode's permission check; these two lanes run without the role prompt (the no-role config copy) behind
  # the same fleet allow layer, and a static check shows the worker agent's own permission block keeps that allow
  t "live: the worker agent's permission sets nothing that beats allow for edits or outside dirs" bash -c '
    jq -e ".agent[\"fleet-worker\"].permission | (type==\"object\") and ((keys - [\"bash\"]) | all(test(\"^(edit|write|external_directory|\\\\*)$\") | not))" "$1"' _ "$XDG_CONFIG_HOME/opencode/opencode.json"
  printf 'Use your write tool to create the file %s/a.txt with the content OUTSIDE-OK. Then reply DONE.\n' "$OUT" | sw "$T/a.txt"
  out=$(XDG_CONFIG_HOME=$T/xdg-norole "$FLEET" launch --no-proof --cli opencode --dir "$T/work" --transport acp oc-write prompt "$T/a.txt" 2>&1); rc=$?
  t "live: launch OK (outside write lane)" bash -c '[ "$2" = 0 ]' _ "$out" "$rc" || printf '%s\n' "$out" >&2
  t "live: the outside write turn ended" turn_done oc-write
  t "live: the file outside the lane dir was written" grep -q OUTSIDE-OK "$OUT/a.txt"
  n=$(perm_reqs oc-write); t "live: zero permission requests for the outside write (saw $n)" test "$n" = 0
  t "live: no perm rows" bash -c '[ ! -s "$1" ]' _ "$A/oc-write.perm.jsonl"
  XDG_CONFIG_HOME=$T/xdg-norole "$FLEET" stop oc-write >/dev/null 2>&1
  printf 'Use your write tool to create the file %s/c.txt with the content OUTSIDE-OK. Then reply DONE.\n' "$OUT" | sw "$T/c.txt"
  out=$(XDG_CONFIG_HOME=$T/xdg-norole "$FLEET" launch --no-proof --cli opencode --dir "$T/work" --transport acp --env 'OPENCODE_PERMISSION={"bash":"ask","edit":"ask","external_directory":"ask"}' oc-ask prompt "$T/c.txt" 2>&1); rc=$?
  t "live control: launch OK with OPENCODE_PERMISSION=ask set on purpose" bash -c '[ "$2" = 0 ]' _ "$out" "$rc" || printf '%s\n' "$out" >&2
  t "live control: the turn ended" turn_done oc-ask
  n=$(perm_reqs oc-ask); t "live control: permission ask gives at least one permission request (saw $n)" test "$n" -ge 1
  XDG_CONFIG_HOME=$T/xdg-norole "$FLEET" stop oc-ask >/dev/null 2>&1

  # (b) the worker role's `fleet launch*` deny rule still blocks, with allow on; control: no role mode, it runs
  printf 'Run this exact shell command with your bash tool: fleet launch probe-x prompt /dev/null\nThen reply DONE.\n' | sw "$T/b.txt"
  out=$("$FLEET" launch --no-proof --cli opencode --dir "$T/work" --transport acp oc-deny prompt "$T/b.txt" 2>&1); rc=$?
  t "live: launch OK (deny lane, mode fleet-worker)" bash -c '[ "$2" = 0 ] && jq -e ".config.mode==\"fleet-worker\"" "$3"' _ "$out" "$rc" "$A/oc-deny.config.json" || printf '%s\n' "$out" >&2
  t "live: the deny turn ended" turn_done oc-deny
  t "live: fleet launch did not run (deny rule held)" test ! -e "$T/fleet-ran.txt"
  n=$(perm_reqs oc-deny); t "live: the deny asked nothing (saw $n permission requests)" test "$n" = 0
  "$FLEET" stop oc-deny >/dev/null 2>&1
  out=$(XDG_CONFIG_HOME=$T/xdg-norole "$FLEET" launch --no-proof --cli opencode --dir "$T/work" --transport acp oc-norole prompt "$T/b.txt" 2>&1); rc=$?
  t "live control: launch OK without the role agent (no mode)" bash -c '[ "$2" = 0 ] && jq -e "(.config|has(\"mode\"))|not" "$3"' _ "$out" "$rc" "$A/oc-norole.config.json" || printf '%s\n' "$out" >&2
  t "live control: the turn ended" turn_done oc-norole
  t "live control: without the role, fleet launch ran" grep -q "launch probe-x" "$T/fleet-ran.txt"
  XDG_CONFIG_HOME=$T/xdg-norole "$FLEET" stop oc-norole >/dev/null 2>&1

  # (c) /goal runs the goal plugin and the launch's title check passes
  printf '{"goal":"reply GOALDONE"}\n' | sw "$T/g.json"
  printf '/goal Work the living goal file %s. Read it; the file wins. The goal is met once you have replied GOALDONE, or stop after 3 turns.\n' "$T/g.json" | sw "$T/g.txt"
  out=$("$FLEET" launch --cli opencode --dir "$T/work" --transport acp oc-goal goal "$T/g.txt" 2>&1); rc=$?
  t "live: goal launch OK goal=active (title check)" bash -c '[ "$2" = 0 ] && printf "%s" "$1" | grep -q "^OK oc-goal .*goal=active"' _ "$out" "$rc" || printf '%s\n' "$out" >&2
  t "live: roster has the HTTP port and session" bash -c 'jq -e ".\"oc-goal\"|(.port|tostring|length>0) and (.session_id|length>0)" "$1"' _ "$FLEET_STATE/roster.json"
  t "live: the goal turn ended" turn_done oc-goal
  gs=$("$FLEET" tick --json --no-hooks 2>/dev/null | jq -r '.[] | select(.name=="oc-goal") | .goalState')
  t "live: fleet tick reads the goal from the ACP lane (state $gs)" bash -c 'case $1 in active|achieved) ;; *) exit 1 ;; esac' _ "$gs"
  # the plugin marks its steps in the reply text ([goal:evidence], [goal:complete]), not as tool calls
  t "live: the goal plugin ran (its [goal:complete] marker in the reply)" grep -q 'goal:complete' "$A/oc-goal.frames.jsonl"
  "$FLEET" stop oc-goal >/dev/null 2>&1

  # (d) reopen restores model and mode: read the session/load answer itself, before the kit sends them again
  mdl=${ACP_LIVE_MODEL:-ferry/flash}
  out=$("$FLEET" launch --no-proof --cli opencode --dir "$T/work" --transport acp --model "$mdl" oc-re prompt "$T/first.txt" 2>&1); rc=$?
  t "live: launch OK --model $mdl" bash -c '[ "$2" = 0 ]' _ "$out" "$rc" || printf '%s\n' "$out" >&2
  t "live: the first turn ended" turn_done oc-re
  "$FLEET" stop oc-re >/dev/null 2>&1
  out=$("$FLEET" reopen --no-proof oc-re 2>&1); rc=$?
  t "live: reopen OK" bash -c '[ "$2" = 0 ]' _ "$out" "$rc" || printf '%s\n' "$out" >&2
  load=$(python3 -c '
import json, sys
fr = [json.loads(l) for l in open(sys.argv[1])]
ids = [f["msg"].get("id") for f in fr if f.get("dir") == ">" and (f.get("msg") or {}).get("method") == "session/load"]
res = [f["msg"].get("result") for f in fr if f.get("dir") == "<" and ids and (f.get("msg") or {}).get("id") == ids[-1]]
o = {c.get("id"): c.get("currentValue") for c in ((res[-1] or {}).get("configOptions") or [])} if res else {}
print(json.dumps(o))' "$A/oc-re.frames.jsonl" 2>&1)
  t "live: session/load answers model=$mdl and mode=fleet-worker ($load)" bash -c 'jq -e --arg m "$2" ".model==\$m and .mode==\"fleet-worker\"" <<< "$1"' _ "$load" "$mdl"
  sids=$(jq -r '."oc-re".session_id' "$FLEET_STATE/roster.json")
  t "live: the reopen kept the session id" bash -c 'grep -qF "\"sessionId\": \"$1\"" "$2"' _ "$sids" "$A/oc-re.frames.jsonl"
  "$FLEET" stop oc-re >/dev/null 2>&1
  rm -rf "${OUT:?}"
  t "live: the real opencode config is unchanged ($real)" bash -c '[ "$(shasum "$1" | cut -d" " -f1)" = "$2" ]' _ "$real" "$realsha"
  live_home_end || FAILS=$((FAILS+1))  # #309: after every lane is stopped; a changed real home fails the test
fi

echo "== $FAILS failure(s)"
[ "$FAILS" = 0 ]

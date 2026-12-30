#!/usr/bin/env bash
# Issue #571 (Q844, Kiro part): every kiro lane and desk fleet launches compacts at the roles.toml [compact]
# threshold (tokens, default 175000, capped at 200000; [compact.kiro] overrides). Kiro takes a percent of the model's window
# (compaction.autoCompactionThreshold, 0..80) from ${KIRO_HOME}/settings/cli.json, so fleet turns tokens into
# floor(tokens*100/window) clamped to 1..80 and writes it into the lane's own home: a tmux lane's overlay home
# ($FLEET_STATE/kiro-home/<name>, sessions linked to the source home) or an ACP lane's home. Never the human's ~/.kiro.
# Offline: stub kiro (test/stubs/kiro, --list-models answers STUB_KIRO_WINDOW), stub ACP agent, scratch state,
# HOME, tmux -L socket. The fallback window, the user's own percent and the cap are checked on scratch homes. Exit 1 on any FAIL.
set -u
for v in $(env | sed -n 's/^\(FLEET_[A-Za-z0-9_]*\)=.*/\1/p'); do unset "$v"; done
export FLEET_UI_PAGES=off  # never fetch the Fleet UI page from GitHub (#1021)
. "$(dirname "$0")/no_host_roles.sh"
HERE=$(cd "$(dirname "$0")" && pwd -P)
FLEET=$HERE/../bin/fleet
KC=$HERE/../lib/fleet_kiro_compact.py
T=$(mktemp -d "${TMPDIR:-/tmp}/fleetkc.XXXXXX"); T=$(cd "$T" && pwd)  # no "//": the lane home path is normalized
. "$(dirname "$0")/no_host_tick.sh"
no_host_tick "$T"
export HOME=$T/home XDG_CONFIG_HOME=$T/home/.config
export KIRO_HOME=$T/kh  # the "human's" home every tmux lane is seeded from
export KIRO_API_KEY=stub-not-a-key
export FLEET_KIRO_BIN=$HERE/stubs/kiro
export FLEET_TMUX_SOCKET=fleetkc-$$
export FLEET_TMUX_SESSION=kcsess
export FLEET_STATE=$T/state
export FLEET_DIR=$T
export FLEET_NO_DESKS=1
export FLEET_CLAUDE_HOME=$T/claude-home
export FLEET_STOP_WAIT=1
export FLEET_ACP_STOP_WAIT=2
export FLEET_ACP_START_T=30
export FLEET_PROOF_TIMEOUT=20
export STUB_ACP_STORE=$T/stub-store
export STUB_ACP_SID_PREFIX=sess_
export FLEET_ROLES_FILE=$T/roles.toml
unset STUB_KIRO_WINDOW STUB_KIRO_LIST_FAIL
W=$T/work
mkdir -p "$FLEET_STATE" "$STUB_ACP_STORE" "$KIRO_HOME/settings" "$KIRO_HOME/agents" "$KIRO_HOME/sessions" "$W"
printf '%s\n' KIRO_HOME > "$FLEET_STATE/stub-env-names"  # what the stub CLIs write down of their environment (#1209)
. "$(dirname "$0")/reap_run_procs.sh"
cleanup() {
  local rc=$?
  kill_own_tmux "$FLEET_TMUX_SOCKET" || rc=1
  reap_run_procs "$T"; [ -n "${KC_KEEP:-}" ] || rm -rf "${T:?}"; echo "T=$T"
  exit "$rc"
}
trap cleanup EXIT

FAILS=0
t() { # label cmd...
  local label=$1; shift
  if "$@" >/dev/null 2>&1; then echo "PASS $label"; else echo "FAIL $label"; FAILS=$((FAILS+1)); return 1; fi
}
eq() { if [ "$2" = "$3" ]; then echo "PASS $1"; else echo "FAIL $1 (want '$2', got '$3')"; FAILS=$((FAILS+1)); fi; }
has() { printf '%s' "$1" | grep -qF -- "$2"; }
rj() { jq -r --arg n "$1" ".[\$n].$2 // empty" "$FLEET_STATE/roster.json"; }
pct() { jq -r '."compaction.autoCompactionThreshold" // "unset"' "$1/settings/cli.json" 2>/dev/null || echo missing; }
srcsum() { (cd "$KIRO_HOME" && find settings agents -type f -exec shasum {} + | sort | shasum | cut -d' ' -f1); }

printf '{"chat.defaultModel":"some-model","chat.disableAutoCompaction":true}\n' > "$KIRO_HOME/settings/cli.json"
printf '{"mcpServers":{"theirs":{"command":"true","args":[]}}}\n' > "$KIRO_HOME/settings/mcp.json"
printf '{"name":"main","prompt":"mine"}\n' > "$KIRO_HOME/agents/main.json"
# the human's fleet-worker as install/kiro.sh wrote it, then customized (a browser server of their own)
printf '{"name":"fleet-worker","tools":["*"],"mcpServers":{"mine-cdp":{"command":"true"}}}\n' > "$KIRO_HOME/agents/fleet-worker.json"
mkdir -p "$KIRO_HOME/steering"; printf 'my steering\n' > "$KIRO_HOME/steering/mine.md"
SRC_BEFORE=$(srcsum)
printf 'reply hi\n' > "$T/p.txt"

# ---- (1) the threshold rule: [compact.kiro] over [compact] over 175000, capped at 200000
rm -f "$FLEET_ROLES_FILE"
eq "no roles.toml: threshold 175000" 175000 "$(python3 "$KC" threshold 2>/dev/null | cut -f1)"
printf '[compact]\nthreshold = 150000\n' > "$FLEET_ROLES_FILE"
eq "[compact] threshold read" 150000 "$(python3 "$KC" threshold 2>/dev/null | cut -f1)"
printf '[compact]\nthreshold = 150000\n\n[compact.kiro]\nthreshold = 100000  # kiro only\n\n[compact.codex]\nthreshold = 120000\n' > "$FLEET_ROLES_FILE"
eq "[compact.kiro] wins over [compact]" 100000 "$(python3 "$KC" threshold 2>/dev/null | cut -f1)"
eq "control: [compact.codex] is codex's" 120000 "$(python3 "$KC" threshold --cli codex 2>/dev/null | cut -f1)"
printf '[compact]\nthreshold = 150000\n\n[compact.kiro]\nthreshold = 9\n' > "$FLEET_ROLES_FILE"
eq "an invalid [compact.kiro] value (under 10000) is dropped alone, so [compact] applies, like the core reader (#676)" 150000 "$(python3 "$KC" threshold 2>/dev/null | cut -f1)"
t "the core reader's warning about the rejected file reaches the launch log" bash -c 'python3 "$1" threshold 2>&1 >/dev/null | grep -q "whole number of tokens"' _ "$KC"
printf '[compact.kiro]\nthreshold = 150_000\n' > "$FLEET_ROLES_FILE"
eq "a TOML digit separator is read, as the core reader reads it" 150000 "$(python3 "$KC" threshold 2>/dev/null | cut -f1)"
rm -f "$FLEET_ROLES_FILE"

# ---- (2) a tmux kiro lane: overlay home with the percent, the human's home untouched
out=$("$FLEET" launch --cli kiro --dir "$W" kc1 prompt "$T/p.txt" 2>&1); rc=$?
echo "$out" | sed 's/^/  | /'
eq "tmux kiro launch exits 0" 0 "$rc"
LH=$FLEET_STATE/kiro-home/kc1
eq "tmux lane home: 175k of a 1M window is 17%" 17 "$(pct "$LH")"
t "tmux lane home: auto-compaction turned back on" jq -e '."chat.disableAutoCompaction" == false' "$LH/settings/cli.json"
t "launch logs threshold, window, model and percent" bash -c 'printf "%s" "$1" | grep -q "kiro compact: threshold=175000 (.*) window=1000000 model=some-model percent=17 file=$2/settings/cli.json"' _ "$out" "$LH"
t "the kiro process got the lane home as KIRO_HOME" grep -qx "KIRO_HOME=$LH" "$FLEET_STATE/stub-kiro.env"
t "the kiro process runs the role agent" grep -qx -- "fleet-worker" "$FLEET_STATE/stub-kiro.argv"
eq "lane home: agents are the human's own (a link)" "$KIRO_HOME/agents" "$(readlink "$LH/agents")"
t "lane home: the human's customized fleet-worker is what the lane sees" jq -e '.mcpServers."mine-cdp"' "$LH/agents/fleet-worker.json"
eq "lane home: steering is the human's own (a link)" "$KIRO_HOME/steering" "$(readlink "$LH/steering")"
t "lane home: mcp.json is a copy of the human's" cmp -s "$KIRO_HOME/settings/mcp.json" "$LH/settings/mcp.json"
t "lane home: settings are copies, not links" bash -c '[ -f "$1/settings/cli.json" ] && [ ! -L "$1/settings/cli.json" ] && [ ! -L "$1/settings" ]' _ "$LH"
t "lane home: hooks/ is the lane's own, with the role guard (#436)" bash -c '[ ! -L "$1/hooks" ] && jq -e ".hooks[0].action.command|contains(\" kiro-hook worker \")" "$1/hooks/fleet-role-guard.json"' _ "$LH"
t "launch says nothing about the role guard on this Kiro (#436)" bash -c '! printf "%s" "$1" | grep -q "weaker role guard"' _ "$out"
old=$(STUB_KIRO_VERSION=2.12.9 "$FLEET" launch --cli kiro --dir "$W" kc-old prompt "$T/p.txt" 2>&1)
t "launch says a Kiro older than 2.13.0 has the weaker role guard (#436)" bash -c 'printf "%s" "$1" | grep -q "warn: kc-old: Kiro 2.12.9 is older than 2.13.0, so its fleet lanes have the weaker role guard"' _ "$old"
"$FLEET" stop kc-old >/dev/null 2>&1
t "control: the human's home gets no guard hook" test ! -e "$KIRO_HOME/hooks/fleet-role-guard.json"
t "lane home: no permission preset the human's home lacks" test ! -e "$LH/settings/permissions.yaml"
eq "lane home: sessions link to the source home" "$KIRO_HOME/sessions" "$(readlink "$LH/sessions")"
SID=$(rj kc1 session_id)
t "the lane's session landed in the source home's sessions" bash -c 'ls -d "$1"/sessions/*/"$2"' _ "$KIRO_HOME" "$SID"
eq "roster kiroHome is the lane home" "$LH" "$(rj kc1 kiroHome)"
eq "the human's settings and agents are unchanged" "$SRC_BEFORE" "$(srcsum)"
t "control: the human's cli.json has no compaction key" bash -c '! grep -q autoCompaction "$1/settings/cli.json"' _ "$KIRO_HOME"

# ---- (3) the percent follows the window and the per-CLI threshold
printf '[compact.kiro]\nthreshold = 100000\n' > "$FLEET_ROLES_FILE"
out=$(STUB_KIRO_WINDOW=200000 "$FLEET" launch --cli kiro --dir "$W" --model claude-opus-5.5 kc2 prompt "$T/p.txt" 2>&1); rc=$?
eq "kc2 launch exits 0" 0 "$rc"
eq "100k of a 200k window is 50%" 50 "$(pct "$FLEET_STATE/kiro-home/kc2")"
t "kc2 log names the threshold and the --model" bash -c 'printf "%s" "$1" | grep -q "threshold=100000 (.*) window=200000 model=claude-opus-5.5 percent=50"' _ "$out"
rm -f "$FLEET_ROLES_FILE"
out=$(STUB_KIRO_WINDOW=200000 "$FLEET" launch --cli kiro --dir "$W" kc3 prompt "$T/p.txt" 2>&1); rc=$?
eq "kc3 launch exits 0" 0 "$rc"
eq "175k of a 200k window (87%) is capped at kiro's 80%" 80 "$(pct "$FLEET_STATE/kiro-home/kc3")"
t "the cap is warned" has "$out" "capped at kiro's max 80%"
out=$(STUB_KIRO_LIST_FAIL=1 "$FLEET" launch --cli kiro --dir "$W" kc4 prompt "$T/p.txt" 2>&1); rc=$?
eq "a failed model list does not stop the launch" 0 "$rc"
t "a failed model list is warned loudly, with the assumed window" has "$out" "assumes a 1000000 window"
t "a failed model list says the window is assumed" has "$out" "window=1000000 (assumed)"
eq "a failed model list writes the percent of a 1M window, never kiro's 80%" 17 "$(pct "$FLEET_STATE/kiro-home/kc4")"

# ---- (4) a reopen of a lane that ran in the source home (no kiroHome yet) finds its session through the overlay
LSID=sess_aaaaaaaa-bbbb-4ccc-8ddd-eeeeeeeeeeee
mkdir -p "$KIRO_HOME/sessions/legacy/$LSID"
jq -n --arg s "$LSID" --arg d "$(cd "$W" && pwd -P)" '{id:$s,agentMode:"main",workspacePaths:[$d]}' > "$KIRO_HOME/sessions/legacy/$LSID/session.json"
out=$("$FLEET" launch --cli kiro --dir "$W" kc5 resume "$LSID" 2>&1); rc=$?
eq "legacy resume exits 0" 0 "$rc"
t "legacy resume passes --resume-id" bash -c 'grep -qx -- --resume-id "$1" && grep -qx "$2" "$1"' _ "$FLEET_STATE/stub-kiro.argv" "$LSID"
t "legacy resume runs in its overlay home" grep -qx "KIRO_HOME=$FLEET_STATE/kiro-home/kc5" "$FLEET_STATE/stub-kiro.env"
t "legacy resume sees the source session through the overlay" test -f "$FLEET_STATE/kiro-home/kc5/sessions/legacy/$LSID/session.json"
eq "legacy resume gets the percent" 17 "$(pct "$FLEET_STATE/kiro-home/kc5")"

# ---- (6) park + reopen through fleet's own lifecycle, run from inside the lane's pane env (KIRO_HOME = its overlay:
# a desk restarting itself): the same overlay, the same session, the percent re-applied; never an overlay of itself
out=$("$FLEET" park kc1 --no-compact --force 2>&1); rc=$?
echo "$out" | sed 's/^/  | /'
eq "kc1 park exits 0" 0 "$rc"
eq "kc1 parked" parked "$(rj kc1 status)"
t "the parked resume command carries the overlay home" has "$(rj kc1 resume)" "KIRO_HOME=$LH "
jq '."compaction.autoCompactionThreshold" = 77' "$LH/settings/cli.json" > "$T/c.json" && mv "$T/c.json" "$LH/settings/cli.json"
out=$(KIRO_HOME=$LH "$FLEET" reopen kc1 --no-proof 2>&1); rc=$?
echo "$out" | sed 's/^/  | /'
eq "kc1 reopen from its own overlay env exits 0" 0 "$rc"
t "reopen resumes the same session" bash -c 'grep -qx -- --resume-id "$1" && grep -qx "$2" "$1"' _ "$FLEET_STATE/stub-kiro.argv" "$SID"
t "reopen runs in the same overlay home" grep -qx "KIRO_HOME=$LH" "$FLEET_STATE/stub-kiro.env"
eq "reopen re-applies the percent" 17 "$(pct "$LH")"
eq "the overlay still records the human's home as its source" "$KIRO_HOME" "$(cat "$LH/.fleet-kiro-source")"
eq "after the reopen the sessions still link to the human's home" "$KIRO_HOME/sessions" "$(readlink "$LH/sessions")"
eq "roster kiroHome unchanged by the reopen" "$LH" "$(rj kc1 kiroHome)"

# ---- (7) a new lane launched from a kiro lane's pane (a kiro ROUTE): built over the human's home, not the overlay
out=$(KIRO_HOME=$LH "$FLEET" launch --cli kiro --dir "$W" kc6 prompt "$T/p.txt" 2>&1); rc=$?
eq "kc6 launch from an overlay env exits 0" 0 "$rc"
eq "kc6 overlay's source is the human's home" "$KIRO_HOME" "$(cat "$FLEET_STATE/kiro-home/kc6/.fleet-kiro-source")"
eq "kc6 sessions link straight to the human's home" "$KIRO_HOME/sessions" "$(readlink "$FLEET_STATE/kiro-home/kc6/sessions")"
t "kc6 settings come from the human's home (their MCP server)" jq -e '.mcpServers.theirs' "$FLEET_STATE/kiro-home/kc6/settings/mcp.json"
eq "kc6 gets the percent" 17 "$(pct "$FLEET_STATE/kiro-home/kc6")"
eq "the human's settings and agents are unchanged after (6) and (7)" "$SRC_BEFORE" "$(srcsum)"

# ---- (5) an ACP kiro lane gets the percent in its own home
export FLEET_ACP_AGENT_CMD="python3 $HERE/stubs/acp-agent"
out=$("$FLEET" launch --no-proof --cli kiro --dir "$W" --transport acp ka1 prompt "$T/p.txt" 2>&1); rc=$?
echo "$out" | sed 's/^/  | /'
eq "acp kiro launch exits 0" 0 "$rc"
eq "acp lane home: 17%" 17 "$(pct "$FLEET_STATE/acp/kiro/ka1")"
eq "the human's settings and agents are still unchanged" "$SRC_BEFORE" "$(srcsum)"

# ---- (8) fallback window, the user's own percent, the 200000 cap: apply on scratch homes (no lane, no tmux)
kapply() { python3 "$KC" apply --home "$1" --bin "$FLEET_KIRO_BIN" 2>&1; }
mkhome() { rm -rf "${T:?}/kc-$1"; mkdir -p "$T/kc-$1/settings"; [ -z "${2:-}" ] || printf '{"compaction.autoCompactionThreshold":%s}\n' "$2" > "$T/kc-$1/settings/cli.json"; }
rm -f "$FLEET_ROLES_FILE"
mkhome a
out=$(STUB_KIRO_LIST_FAIL=1 kapply "$T/kc-a"); rc=$?
eq "(a) list-models fails: apply exits 0" 0 "$rc"
eq "(a) list-models fails: the percent of a 1000000 window (175000 is 17%)" 17 "$(pct "$T/kc-a")"
t "(a) list-models fails: warn names the reason and the assumed window" bash -c 'printf "%s" "$1" | grep -q "^warn: kiro compact: window unknown (.*list-models.*); the percent assumes a 1000000 window"' _ "$out"
t "(a) list-models fails: the log line says window=1000000 (assumed)" has "$out" "window=1000000 (assumed)"
mkhome b 10
out=$(kapply "$T/kc-b"); rc=$?
eq "(b) user 10% is lower than the kit's 17%: kept" 10 "$(pct "$T/kc-b")"
t "(b) the log line says the user percent was kept" has "$out" "percent=10 (user percent kept, kit would be 17)"
mkhome c 50
out=$(kapply "$T/kc-c")
eq "(c) user 50% is higher than the kit's 17%: the kit percent is written" 17 "$(pct "$T/kc-c")"
t "(c) no user-percent note" bash -c '! printf "%s" "$1" | grep -q "user percent kept"' _ "$out"
out=$(STUB_KIRO_WINDOW=200000 kapply "$T/kc-c")
eq "(c2) a rerun over the kit's own 17% follows a new window: 175000 of 200000 is 80 (capped), not the stale 17" 80 "$(pct "$T/kc-c")"
printf '[compact]\nthreshold = 300000\n' > "$FLEET_ROLES_FILE"
eq "(d) roles.toml 300000 is read as 200000" 200000 "$(python3 "$KC" threshold 2>/dev/null | cut -f1)"
mkhome d
out=$(kapply "$T/kc-d")
eq "(d) roles.toml 300000: 200000 of a 1M window is 20%" 20 "$(pct "$T/kc-d")"
t "(d) the cap is warned" has "$out" "above the 200000 cap"
rm -f "$FLEET_ROLES_FILE"
# the tmux lane: the human's own cli.json percent reaches the overlay, and apply keeps it when lower
cp "$KIRO_HOME/settings/cli.json" "$T/cli.json.orig"
jq '."compaction.autoCompactionThreshold" = 5' "$T/cli.json.orig" > "$KIRO_HOME/settings/cli.json"
python3 "$KC" overlay --lane-home "$T/kc-lh" --source "$KIRO_HOME" >/dev/null 2>&1
out=$(kapply "$T/kc-lh")
eq "(b2) overlay: the human's own 5% is kept in the lane home" 5 "$(pct "$T/kc-lh")"
eq "(b2) the human's cli.json still says 5" 5 "$(pct "$KIRO_HOME")"
mv "$T/cli.json.orig" "$KIRO_HOME/settings/cli.json"

echo "FAILS=$FAILS"
[ "$FAILS" = 0 ]

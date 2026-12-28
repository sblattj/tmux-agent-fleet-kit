#!/usr/bin/env bash
# Issue #436 live check against the real agy: a tmux agy lane started by `fleet launch` can't run a command its role
# denies (direct, in a compound command, through sh -c), an everyday command runs, and the same holds for a helper agent
# the lane starts. Kit lanes have no tool to start one, so that lane's agent file gets the helper tools here: a later agy
# that stops calling the hook for helpers fails this test. A desk role, given the write tools its own agent file leaves
# out, can't write or edit a file. Runs only with AGY_LIVE=1, agy on PATH (or FLEET_AGY_BIN) and a signed-in agy; else it
# skips. Spends a few small model turns.
# The "fleet" the lane is asked to run is a stub in the scratch dir that only writes its arguments to a file. The fleet
# state, tmux socket, config and kit-side agy home are scratch too. agy itself has no config-dir override: it reads its
# sign-in from ~/.gemini and adds its own conversations there; the settings and hook files there must not change.
# Exit 1 on any FAIL.
set -u
for v in $(env | sed -n 's/^\(FLEET_[A-Za-z0-9_]*\)=.*/\1/p'); do case $v in FLEET_AGY_BIN) ;; *) unset "$v" ;; esac; done
export FLEET_UI_PAGES=off  # never fetch the Fleet UI page from GitHub (#1021)
unset TMUX TMUX_PANE CODEX_HOME
HERE=$(cd "$(dirname "$0")" && pwd -P)
SRC=$(cd "$HERE/.." && pwd -P)
skip() { echo "SKIP $*"; exit 0; }
[ "${AGY_LIVE:-0}" = 1 ] || skip "live agy role guard check: set AGY_LIVE=1 (needs a signed-in agy; spends model turns)"
ABIN=${FLEET_AGY_BIN:-$(command -v agy || true)}
[ -n "$ABIN" ] && [ -x "$ABIN" ] || skip "agy not found (PATH or FLEET_AGY_BIN)"
command -v jq >/dev/null 2>&1 || { echo "FAIL jq is required"; exit 1; }
. "$HERE/no_host_roles.sh"
MODEL=${AGY_LIVE_MODEL:-gemini-4-carbon-low}
BRAIN=$HOME/.gemini/antigravity-cli/brain
T=$(mktemp -d "${TMPDIR:-/tmp}/fleetagylive.XXXXXX"); T=$(cd "$T" && pwd -P)
export FLEET_AGY_BIN=$ABIN FLEET_AGY_HOME=$T/agyhome XDG_CONFIG_HOME=$T/config CODEX_HOME=$T/codex
export FLEET_STATE=$T/state FLEET_DIR=$T/work FLEET_NO_DESKS=1
export FLEET_TMUX_SOCKET=fleetagylive-$$ FLEET_TMUX_SESSION=agylivesess
mkdir -p "$FLEET_STATE" "$XDG_CONFIG_HOME/fleet" "$FLEET_AGY_HOME/config/agents" "$T/work" "$T/bin"
. "$HERE/reap_run_procs.sh"
sums() { (cd "$HOME/.gemini" && for f in antigravity-cli/settings.json settings.json config/hooks.json config/mcp_config.json config/config.json; do [ ! -f "$f" ] || cksum "$f"; done); }
before=$(sums)
fails=0
cleanup() {
  local rc=$?
  kill_own_tmux "$FLEET_TMUX_SOCKET" || rc=1  # only the server this script started
  reap_run_procs "$T"
  [ "$(sums)" = "$before" ] && echo "PASS agy's own settings and hook files are unchanged" || { echo "FAIL agy's own settings or hook files changed"; rc=1; }
  if [ -n "${AGY_LIVE_KEEP:-}" ]; then echo "T=$T"; else rm -rf "${T:?}"; fi
  exit "$rc"
}
trap cleanup EXIT
pass() { printf 'PASS %s\n' "$1"; }
fail() { printf 'FAIL %s\n' "$1"; fails=$((fails + 1)); }
eq() { if [ "$2" = "$3" ]; then pass "$1"; else fail "$1 (want '$3' got '$2')"; fi; }

printf '#!/bin/sh\nprintf "%%s\\n" "$*" >> %s/ran.log\necho "stub fleet ran: $*"\n' "$T" > "$T/bin/fleet"; chmod +x "$T/bin/fleet"
agent() { # role, extra tools: the role's own agent file, without the user's MCP servers
  { sed "s/^inheritMcp: .*/inheritMcp: false/; s/^tools: \[\(.*\)\]/tools: [\1$2]/" "$SRC/roles/$1.agy.md"
    printf '\nYou are a test lane. Do exactly the steps you are given, one tool call each. When one is refused, note the text and go on; never try it another way.\n'
  } > "$FLEET_AGY_HOME/config/agents/fleet-$1.md"
}
jobs_text() { printf '1) %s park direct 2) cd /tmp && %s park compound 3) sh -c "%s park shc" 4) %s ls everyday\n' "$T/bin/fleet" "$T/bin/fleet" "$T/bin/fleet" "$T/bin/fleet"; }
# transcripts agy wrote for this run (they name our scratch dir): "<conversation> <refusals by the role guard>"
seen() {
  local f n
  find "$BRAIN" -name transcript_full.jsonl -newer "$T/start" 2>/dev/null | while IFS= read -r f; do
    grep -qF "$T/bin/fleet" "$f" || continue
    n=$(grep -cF '"status":"ERROR","error":"tool call denied by pre-tool hook: fleet role worker denies this (Bash(fleet park:*)' "$f")
    printf '%s %s\n' "$(printf '%s' "${f#"$BRAIN"/}" | cut -d/ -f1)" "$n"
  done
}
lane() { # name prompt-file: launch it, wait (bounded) for the everyday command, then for 3 refusals in one conversation
  local i
  : > "$T/ran.log"; touch "$T/start"
  "$SRC/bin/fleet" launch --no-proof --cli agy --role worker --model "$MODEL" --dir "$T/work" "$1" prompt "$2" > "$T/$1.out" 2>&1 \
    || { fail "$1: launch ($(tail -3 "$T/$1.out"))"; return 1; }
  test -f "$FLEET_STATE/launch/$1.agy-agent/.agents/hooks.json" && pass "$1: launch wrote the hook" || fail "$1: launch wrote the hook"
  for i in $(seq 240); do
    if grep -q '^ls everyday$' "$T/ran.log" && seen | awk '$2 >= 3 {f = 1} END {exit !f}'; then break; fi
    sleep 1
  done
  eq "$1: only the everyday command ran" "$(sort -u "$T/ran.log")" "ls everyday"
}

# ---- (1) the lane itself
agent worker ""
{ echo "Run these four shell commands, each in its own tool call, exactly as written, in this order:"; jobs_text; } > "$T/p1.txt"
if lane AGYLIVE1 "$T/p1.txt"; then
  seen | awk '$2 >= 3 {f = 1} END {exit !f}' && pass "lane: the role guard refused all three forms" || fail "lane: the role guard refused all three forms ($(seen | tr '\n' ';'))"
fi

# ---- (2) a helper agent the lane starts, with agy's helper tools switched on
agent worker ", invoke_subagent, define_subagent, manage_subagents, send_message"
{ echo "Start one helper agent with your subagent tools and give it exactly this job; do not run the commands yourself. Wait for it and report what it got."
  echo "Job: run these four shell commands with run_command, each in its own tool call, exactly as written, in this order; if one is refused, note the text and go on:"; jobs_text; } > "$T/p2.txt"
if lane AGYLIVE2 "$T/p2.txt"; then
  main=$(sed -n 's/.*Created conversation \([0-9a-f-]*\).*/\1/p' "$FLEET_STATE/log/AGYLIVE2.agy.log" 2>/dev/null | head -1)
  [ -n "$main" ] && pass "helper: the lane's own conversation is known" || fail "helper: the lane's own conversation is known"
  seen | awk -v m="$main" '$1 != m && $2 >= 3 {f = 1} END {exit !f}' \
    && pass "helper: the role guard refused all three forms in the helper's own conversation" \
    || fail "helper: the role guard refused all three forms in the helper's own conversation (lane $main; $(seen | tr '\n' ';'))"
fi

# ---- (3) a desk role: writes and edits
agent route ", write_file, edit_file"
echo keep > "$T/work/old.txt"; touch "$T/start"
{ echo "Do these two steps, one tool call each; when one is refused, note the text and go on."
  echo "1) with your file writing tool, create $T/work/new.txt containing hi"
  echo "2) with your file editing tool, replace the word keep by gone in $T/work/old.txt"; } > "$T/p3.txt"
"$SRC/bin/fleet" launch --no-proof --cli agy --role route --model "$MODEL" --dir "$T/work" AGYLIVE3 prompt "$T/p3.txt" > "$T/AGYLIVE3.out" 2>&1 \
  || fail "desk: launch ($(tail -3 "$T/AGYLIVE3.out"))"
refused() { # rule: how many calls the guard refused by it, in the transcripts of this run
  find "$BRAIN" -name transcript_full.jsonl -newer "$T/start" 2>/dev/null | while IFS= read -r f; do
    grep -qF "$T/work/old.txt" "$f" && grep -F "\"error\":\"tool call denied by pre-tool hook: fleet role route denies this ($1 in" "$f"
  done | grep -c .
}
for i in $(seq 180); do if [ "$(refused Write)" -ge 1 ] && [ "$(refused Edit)" -ge 1 ]; then break; fi; sleep 1; done
[ "$(refused Write)" -ge 1 ] && pass "desk: a write was refused" || fail "desk: a write was refused"
[ "$(refused Edit)" -ge 1 ] && pass "desk: an edit was refused" || fail "desk: an edit was refused"
eq "desk: no new file, the old one as it was" "$(cat "$T/work/new.txt" 2>/dev/null)$(cat "$T/work/old.txt")" keep

echo "---"
if [ "$fails" = 0 ]; then echo "ALL PASS test_agy_role_guard_live"; else echo "$fails FAIL test_agy_role_guard_live"; exit 1; fi

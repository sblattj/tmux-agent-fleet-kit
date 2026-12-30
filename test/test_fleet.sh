#!/usr/bin/env bash
# Tests for bin/fleet. Private tmux server, temp state, stub CLIs. Exit 1 on any FAIL.
set -u
. "$(dirname "$0")/scrub_secret_env.sh"  # issue #321: no secret-shaped caller vars, umask 077
# Run inside a fleet lane too: drop the lane's own FLEET_* env (FLEET_ROLE=worker trips the role guard,
# FLEET_STATE/FLEET_NAME point at the live fleet) before setting the test's own.
for v in $(env | sed -n 's/^\(FLEET_[A-Za-z0-9_]*\)=.*/\1/p'); do unset "$v"; done
export FLEET_UI_PAGES=off  # never fetch the Fleet UI page from GitHub (#1021)
. "$(dirname "$0")/no_host_roles.sh"  # #814: the drop above took run_all's FLEET_ROLES_FILE shield; the host roles.toml note broke two OK-line checks
export FLEET_OC_COMPACT_PLUGIN_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd -P)/stubs/opencode-compact-plugin"  # #704: no compact plugin refuses an opencode launch
HERE=$(cd "$(dirname "$0")" && pwd -P)
FLEET=$HERE/../bin/fleet
T=$(mktemp -d "${TMPDIR:-/tmp}/fleettest.XXXXXX")
export FLEET_TMUX_SOCKET=fleettest-$$
export FLEET_TMUX_SESSION=fleetsess
export FLEET_STATE=$T/state
export FLEET_CLAUDE_BIN=$HERE/stubs/claude
export FLEET_CODEX_BIN=$HERE/stubs/codex
export FLEET_OPENCODE_BIN=$HERE/stubs/opencode
export FLEET_DIR=$T
export FLEET_NO_DESKS=1  # issue #9: lanes here launch into a scratch fleet with no desks on purpose; desks tests opt back in
export FLEET_CONFIG_DIR=$T/config  # issue #87: never read the host's mcp.json (direct MCP servers per role)
export FLEET_STOP_WAIT=0  # the stub CLIs never exit on their own, so any grace only runs out before the TERM (#290)
mkdir -p "$FLEET_STATE" "$T/nodebin"
printf '%s\n' FLEET_AGY_HOME KIRO_HOME CLAUDECODE CLAUDE_CODE_CHILD_SESSION CLAUDE_CODE_EVEN_MORE_DANGEROUSLY_SKIP_PERMISSIONS > "$FLEET_STATE/stub-env-names"  # what the stub CLIs write down of their environment (#1209)
printf '#!/bin/sh\n' > "$T/nodebin/node"; chmod +x "$T/nodebin/node"; PATH=$PATH:$T/nodebin  # issue #473: no node lookup, on any host
# issue #100: lane wrappers (launch/<name>.sh) outlive the server's SIGHUP since v0.23.0, and the stub CLI under
# each sleeps 300 s; left running, they fail the next run's resume checks. The helper is shared since #110.
. "$(dirname "$0")/reap_run_procs.sh"
cleanup() {
  local rc=$?
  kill_own_tmux "$FLEET_TMUX_SOCKET" || rc=1  # #305: a refused kill fails the test, never leaks silently
  reap_run_procs "$T"; rm -rf "$T"
  exit "$rc"
}
trap cleanup EXIT
tm() { tmux -L "$FLEET_TMUX_SOCKET" "$@"; }

FAILS=0
t() { # label cmd...
  local label=$1; shift
  if "$@" >/dev/null 2>&1; then echo "PASS $label"; else echo "FAIL $label"; FAILS=$((FAILS+1)); return 1; fi
}
has() { printf '%s' "$1" | grep -qF -- "$2"; }
release_panes() { # lane... : close the panes of lanes whose checks are done. Each holds a pty (macOS caps them at
  # kern.tty.ptmx_max, shared by every parallel test and the live fleet); the processes are reaped by cleanup.
  local n p; for n in "$@"; do p=$(jq -r --arg n "$n" '.[$n].pane // empty' "$FLEET_STATE/roster.json" 2>/dev/null)
    [ -z "$p" ] || tm kill-pane -t "$p" >/dev/null 2>&1; done; return 0
}

# ---- control: the harness really reports a failing check
ctl=$(FAILS=0; t "inner" false; echo "inner_fails=$FAILS")
t "control: a failing check prints FAIL and counts it" bash -c '
  printf "%s" "$1" | grep -q "^FAIL inner" && printf "%s" "$1" | grep -q "inner_fails=1"' _ "$ctl"

GOOD='/goal Work from goal.json; the file wins over memory, then stop after 5 turns.'
printf '%s\n' "$GOOD" > "$T/good.txt"
printf '%s\n' 'Do the thing.' > "$T/prompt.txt"

# ---- (1) dry-run flags per cli x mode
dry() { "$FLEET" launch --dry-run --cli "$@" 2>&1; }
for cli in claude codex opencode; do
  for mode in goal prompt desk resume; do
    case $mode in
      goal) a=$T/good.txt ;; prompt) a=$T/prompt.txt ;; desk) a= ;;
      resume) if [ $cli = claude ]; then a=11111111-2222-3333-4444-555555555555; else a=ses_abc123; fi ;;
    esac
    out=$(dry $cli --dir "$T" N1 $mode $a); rc=$?
    t "dry-run $cli/$mode exits 0" test $rc -eq 0
    case $cli in
      claude)
        t "dry-run claude/$mode has --dangerously-skip-permissions" has "$out" '--dangerously-skip-permissions'
        t "dry-run claude/$mode has --disallowed-tools=AskUserQuestion" has "$out" '--disallowed-tools=AskUserQuestion'
        t "dry-run claude/$mode has -n N1" has "$out" '-n N1'
        # resume is what fleet reopen runs: a reopened lane (even one first started outside fleet) gets peer_inbox
        t "dry-run claude/$mode passes the fleet plugin (--plugin-dir, its server is the mesh)" bash -c 'printf "%s" "$1" | grep -q -- "--plugin-dir "' _ "$out"
        t "dry-run claude/$mode loads the mesh once (no fleet_mesh.py --mcp-config next to the plugin, #756)" bash -c '! printf "%s" "$1" | grep -q -- "--mcp-config .*fleet_mesh"' _ "$out" ;;
      codex)
        t "dry-run codex/$mode has --dangerously-bypass-approvals-and-sandbox" has "$out" '--dangerously-bypass-approvals-and-sandbox'
        t "control: dry-run codex/$mode passes no --mcp-config (codex gets the mesh from its own config)" bash -c '! printf "%s" "$1" | grep -q -- "--mcp-config"' _ "$out" ;;
      opencode)
        t "dry-run opencode/$mode has --port" has "$out" '--port'
        if [ $mode = resume ]; then t "dry-run opencode/resume has -s" has "$out" ' -s ses_abc123'
        else t "dry-run opencode/$mode has --prompt" has "$out" '--prompt'; fi ;;
    esac
  done
done
t "dry-run desk default text names the desk skill" has "$(dry claude --dir "$T" D1 desk)" 'standing decisions desk'
# ---- (1b) worker tool block (context-diet trim 1): opt-in keep via --keep-tools or the goal's keepTools
printf '{"goal":"x"}' > "$T/g0.json"
printf '{"goal":"x","keepTools":["Workflow"]}' > "$T/gw.json"
printf '/goal Work the living goal file %s; the file wins, or stop after 5 turns.\n' "$T/g0.json" > "$T/c0.txt"
printf '/goal Work the living goal file %s; the file wins, or stop after 5 turns.\n' "$T/gw.json" > "$T/cw.txt"
t "worker goal lane blocks Workflow, ScheduleWakeup, ReportFindings" has "$(dry claude --dir "$T" W1 goal "$T/c0.txt")" '--disallowed-tools=AskUserQuestion,EnterPlanMode,Workflow,ScheduleWakeup,ReportFindings '
t "goal keepTools [Workflow] keeps Workflow" has "$(dry claude --dir "$T" W2 goal "$T/cw.txt")" '--disallowed-tools=AskUserQuestion,EnterPlanMode,ScheduleWakeup,ReportFindings '
t "--keep-tools adds to the goal's keepTools" has "$(dry claude --keep-tools ReportFindings --dir "$T" W3 goal "$T/cw.txt")" '--disallowed-tools=AskUserQuestion,EnterPlanMode,ScheduleWakeup '
t "--keep-tools all restores the old deny list" has "$(dry claude --keep-tools all --dir "$T" W4 prompt "$T/prompt.txt")" '--disallowed-tools=AskUserQuestion,EnterPlanMode '
t "route role blocks only the tools it never calls (#920)" has "$(dry claude --role route --dir "$T" W5 prompt "$T/prompt.txt")" '--disallowed-tools=AskUserQuestion,EnterPlanMode,Workflow,ScheduleWakeup '
t "desk role (DECIDE) blocks only the tools it never calls (#920)" has "$(dry claude --dir "$T" W6 desk)" '--disallowed-tools=AskUserQuestion,EnterPlanMode,Workflow,ScheduleWakeup,ListAgents '
out=$(dry claude --keep-tools Bogus --dir "$T" W7 prompt "$T/prompt.txt"); rc=$?
t "--keep-tools with an unknown tool fails loud" bash -c '[ "$1" != 0 ] && printf "%s" "$2" | grep -q "^FAIL"' _ "$rc" "$out"
t "codex lane is untouched by the worker block" bash -c '! printf "%s" "$1" | grep -q Workflow' _ "$(dry codex --dir "$T" W8 goal "$T/c0.txt")"
t "dry-run touches no state" test ! -e "$FLEET_STATE/roster.json" -a ! -d "$FLEET_STATE/launch"
t "dry-run starts no tmux server" bash -c '! tmux -L "$1" has-session 2>/dev/null' _ "$FLEET_TMUX_SOCKET"

# ---- (2) lint
rej() { # label expected-substring args...  (must exit 1 and print FAIL ... substring)
  local label=$1 want=$2; shift 2
  local out rc
  out=$("$FLEET" launch --dry-run "$@" 2>&1); rc=$?
  t "$label: exit 1" test $rc -eq 1
  t "$label: FAIL names '$want'" has "$out" "FAIL"
  t "$label: reason mentions '$want'" has "$out" "$want"
}
printf '%s\n' 'Work from goal.json; the file wins. Stop after 5 turns.' > "$T/c1.txt"
printf '%s\n' '/goal Work from goal.json. Stop after 5 turns.' > "$T/c2.txt"
printf '%s\n' '/goal Work from goal.json; the file wins.' > "$T/c3.txt"
{ printf '%s' '/goal goal.json file wins stop after 5 '; head -c 4100 /dev/zero | tr '\0' x; printf '\n'; } > "$T/c4.txt"
printf '%s\n' '/goal Work from notes; the file wins. Stop after 5 turns.' > "$T/c5.txt"
rej "lint: missing '/goal '" "/goal " L1 goal "$T/c1.txt"
rej "lint: missing 'file wins'" "file wins" L2 goal "$T/c2.txt"
rej "lint: missing 'stop after'" "stop after" L3 goal "$T/c3.txt"
rej "lint: over 4000 chars" "max 4000" L4 goal "$T/c4.txt"
rej "lint: no *.json named" ".json" L5 goal "$T/c5.txt"
rej "lint: goal file absent" "condition file" L6 goal "$T/nope.txt"
rej "desk rejects /goal text" "/goal" L7 desk "/goal do it"
rej "name with a space rejected" "name must match" "bad name" prompt hi
rej "name with a slash rejected" "name must match" a/b prompt hi
t "lint control: a valid condition is accepted" "$FLEET" launch --dry-run L8 goal "$T/good.txt"

# ---- (3) real launch of a stub
export CLAUDECODE=1 CLAUDE_CODE_CHILD_SESSION=1
# control: a plain tmux window of this server does inherit the leaking var
tm new-session -d -s ctl -n ctl "echo CLAUDECODE=\$CLAUDECODE > $T/leak.env; sleep 300"  # lives the whole run: a pane that ended at 30 s broke the pane-count checks (#290)
for i in 1 2 3 4 5 6 7 8 9 10; do [ -s "$T/leak.env" ] && break; sleep 0.5; done
t "control: unstripped tmux window inherits CLAUDECODE=1" grep -q '^CLAUDECODE=1$' "$T/leak.env"

rm -f "$FLEET_STATE/stub-claude.argv" "$FLEET_STATE/stub-claude.env"
out=$("$FLEET" launch --no-proof --dir "$T" --model opus A prompt "$T/prompt.txt" 2>&1); rc=$?
t "launch A exits 0" test $rc -eq 0
t "launch A prints one OK line" bash -c 'test "$(printf "%s\n" "$1" | grep -c "^OK A cli=claude mode=prompt pane=%")" = 1 && test "$(printf "%s\n" "$1" | wc -l | tr -d " ")" = 1' _ "$out"
t "session $FLEET_TMUX_SESSION exists" tm has-session -t "=$FLEET_TMUX_SESSION"
t "window named A exists in session" bash -c 'tmux -L "$1" list-windows -t "$2" -F "#{window_name}" | grep -qx A' _ "$FLEET_TMUX_SOCKET" "$FLEET_TMUX_SESSION"
t "roster.json has A cli=claude" bash -c 'test "$(jq -r .A.cli "$1")" = claude' _ "$FLEET_STATE/roster.json"
t "roster.json has A pane %N" bash -c 'jq -r .A.pane "$1" | grep -Eq "^%[0-9]+$"' _ "$FLEET_STATE/roster.json"
t "roster pane for A is a live pane" bash -c 'tmux -L "$1" list-panes -a -F "#{pane_id}" | grep -qx "$(jq -r .A.pane "$2")"' _ "$FLEET_TMUX_SOCKET" "$FLEET_STATE/roster.json"
t "roster A session_id is a uuid" bash -c 'jq -r .A.session_id "$1" | grep -Eq "^[0-9a-f-]{36}$"' _ "$FLEET_STATE/roster.json"
for i in 1 2 3 4 5 6 7 8 9 10 11 12 13 14 15 16 17 18 19 20; do [ -s "$FLEET_STATE/stub-claude.env" ] && break; sleep 0.5; done
argv=$(cat "$FLEET_STATE/stub-claude.argv" 2>/dev/null)
t "stub argv has --dangerously-skip-permissions" has "$argv" '--dangerously-skip-permissions'
t "stub argv has --disallowed-tools=AskUserQuestion" has "$argv" '--disallowed-tools=AskUserQuestion'
t "stub argv has -n then A" bash -c 'printf "%s\n" "$1" | grep -A1 -x -e "-n" | grep -qx A' _ "$argv"
t "stub argv has the prompt text" has "$argv" 'Do the thing.'
t "stub argv has --session-id" has "$argv" '--session-id'
t "window env has FLEET_NAME=A" grep -q '^FLEET_NAME=A$' "$FLEET_STATE/stub-claude.env"
t "window env has the skip-permissions var" grep -q '^CLAUDE_CODE_EVEN_MORE_DANGEROUSLY_SKIP_PERMISSIONS=1$' "$FLEET_STATE/stub-claude.env"
t "window env lacks CLAUDECODE (launcher exported CLAUDECODE=1)" bash -c '! grep -q "^CLAUDECODE=" "$1"' _ "$FLEET_STATE/stub-claude.env"
t "window env lacks CLAUDE_CODE_CHILD_SESSION" bash -c '! grep -q "^CLAUDE_CODE_CHILD_SESSION=" "$1"' _ "$FLEET_STATE/stub-claude.env"
t "log has a started line for A" grep -q ' A started cli=claude' "$FLEET_STATE/log/fleet.log"

# ---- (4) split right
rm -f "$FLEET_STATE/stub-codex.argv"
out=$("$FLEET" launch --no-proof --cli codex --split-right-of A --dir "$T" B prompt "$T/prompt.txt" 2>&1); rc=$?
t "launch B (codex, split) exits 0" test $rc -eq 0
t "A's window now has 2 panes" test "$(tm list-panes -t "$FLEET_TMUX_SESSION:A" -F x | wc -l | tr -d ' ')" = 2
t "B's pane is inside A's window" bash -c 'tmux -L "$1" list-panes -t "$2:A" -F "#{pane_id}" | grep -qx "$(jq -r .B.pane "$3")"' _ "$FLEET_TMUX_SOCKET" "$FLEET_TMUX_SESSION" "$FLEET_STATE/roster.json"
t "roster B cli=codex" bash -c 'test "$(jq -r .B.cli "$1")" = codex' _ "$FLEET_STATE/roster.json"
for i in 1 2 3 4 5 6 7 8 9 10 11 12 13 14 15 16 17 18 19 20; do [ -s "$FLEET_STATE/stub-codex.argv" ] && break; sleep 0.5; done
t "codex stub argv has --dangerously-bypass-approvals-and-sandbox" grep -qx -e '--dangerously-bypass-approvals-and-sandbox' "$FLEET_STATE/stub-codex.argv"
t "split onto a missing lane is refused" bash -c '! "$1" launch --no-proof --split-right-of NOPE X prompt hi 2>/dev/null' _ "$FLEET"

# ---- (4b) split above / below (issue #6): pane geometry against A's pane
geom() { tm display-message -p -t "$(jq -r ".$1.pane" "$FLEET_STATE/roster.json")" '#{pane_top} #{pane_left} #{pane_height}'; }
a_before=$(geom A)
t "launch L --split above --of A exits 0" "$FLEET" launch --no-proof --split above --of A --size 30 --dir "$T" L prompt "$T/prompt.txt"
read -r lt ll lh <<EOF2
$(geom L)
EOF2
read -r at al ah <<EOF2
$(geom A)
EOF2
t "L sits above A (L top < A top)" test "$lt" -lt "$at"
t "L shares A's left edge" test "$ll" = "$al"
t "L's pane is inside A's window" bash -c 'tmux -L "$1" list-panes -t "$2:A" -F "#{pane_id}" | grep -qx "$(jq -r .L.pane "$3")"' _ "$FLEET_TMUX_SOCKET" "$FLEET_TMUX_SESSION" "$FLEET_STATE/roster.json"
t "--size 30 makes L shorter than A" test "$lh" -lt "$ah"
t "launch U --split below --of A exits 0" "$FLEET" launch --no-proof --split below --of A --dir "$T" U prompt "$T/prompt.txt"
read -r ut ul uh <<EOF2
$(geom U)
EOF2
read -r at al ah <<EOF2
$(geom A)
EOF2
t "U sits below A (U top > A top)" test "$ut" -gt "$at"
t "a bad --split direction is refused" bash -c '! "$1" launch --no-proof --split sideways --of A X prompt hi 2>/dev/null' _ "$FLEET"
t "--split without --of is refused" bash -c '! "$1" launch --no-proof --split above X prompt hi 2>/dev/null' _ "$FLEET"
t "--size outside 1-99 is refused" bash -c '! "$1" launch --no-proof --split above --of A --size 120 X prompt hi 2>/dev/null' _ "$FLEET"
t "dry run prints split-window -v -b" bash -c '"$1" launch --dry-run --split above --of A Y prompt hi | grep -q "split-window -d -v -b"' _ "$FLEET"
t "fleet stop L leaves A alive" bash -c '"$1" stop L >/dev/null 2>&1; "$1" ls | grep -q "^A .*alive"' _ "$FLEET"

# opencode window
rm -f "$FLEET_STATE/stub-opencode.argv"
t "launch C (opencode) exits 0" "$FLEET" launch --no-proof --cli opencode --dir "$T" C prompt "$T/prompt.txt"
for i in 1 2 3 4 5 6 7 8 9 10 11 12 13 14 15 16 17 18 19 20; do [ -s "$FLEET_STATE/stub-opencode.argv" ] && break; sleep 0.5; done
t "opencode stub argv has --port" grep -qx -e '--port' "$FLEET_STATE/stub-opencode.argv"
t "opencode stub argv has --prompt" grep -qx -e '--prompt' "$FLEET_STATE/stub-opencode.argv"
t "roster C has an integer port" bash -c 'jq -e ".C.port | type == \"number\"" "$1"' _ "$FLEET_STATE/roster.json"

# ---- ls / layout honour the private socket
t "fleet ls shows A alive" bash -c '"$1" ls | grep -q "^A .*alive"' _ "$FLEET"
t "fleet layout lists window=A" bash -c '"$1" layout | grep -q "window=A"' _ "$FLEET"

# ---- (5) duplicate refused
before=$(tm list-panes -a -F '#{pane_id}' | wc -l | tr -d ' ')
out=$("$FLEET" launch --no-proof --dir "$T" A prompt "$T/prompt.txt" 2>&1); rc=$?
t "second live A is refused (exit 1)" test $rc -eq 1
t "refusal says FAIL and already live" bash -c 'printf "%s" "$1" | grep -q "^FAIL .*already live"' _ "$out"
t "refusal opened no pane" test "$(tm list-panes -a -F '#{pane_id}' | wc -l | tr -d ' ')" = "$before"

# ---- (6) stop
paneB=$(jq -r .B.pane "$FLEET_STATE/roster.json")
t "fleet stop B succeeds" "$FLEET" stop B
t "B's pane is gone" bash -c '! tmux -L "$1" list-panes -a -F "#{pane_id}" | grep -qx "$2"' _ "$FLEET_TMUX_SOCKET" "$paneB"
t "fleet ls shows B dead" bash -c '"$1" ls | grep -q "^B .*dead"' _ "$FLEET"
t "fleet stop of an unknown lane fails" bash -c '! "$1" stop NOPE 2>/dev/null' _ "$FLEET"
t "fleet stop A succeeds" "$FLEET" stop A
t "a stopped name can launch again" "$FLEET" launch --no-proof --dir "$T" A prompt "$T/prompt.txt"

# ---- (7) startup dialogs fail loud (proof path, dialog stub, no transcript ever appears)
chmod +x "$HERE/stubs/claude-dialog"
dlg() { FLEET_CLAUDE_BIN=$HERE/stubs/claude-dialog FLEET_CLAUDE_HOME=$FLEET_STATE/claude-home FLEET_PROOF_TIMEOUT=${DLG_T:-10} "$FLEET" launch --dir "$T" "$@" 2>&1; }
# DNOENV, DPLAIN and DRPLAIN can only end by waiting out the whole proof timeout, so they get a shorter one (3: a (2, 3] s window per proof phase, #290)
out=$(dlg DTRUST prompt "$T/prompt.txt"); rc=$?
t "trust dialog: launch exits 1" test $rc -eq 1
t "trust dialog: FAIL names the workspace-trust dialog" bash -c 'printf "%s" "$1" | grep -q "^FAIL .*workspace-trust dialog"' _ "$out" \
  || printf '    launcher said: %s\n' "$out"   # seen once in ~30 runs, not reproduced; keep the evidence
out=$(dlg DBYPASS prompt "$T/prompt.txt"); rc=$?
t "bypass dialog: launch exits 1" test $rc -eq 1
t "bypass dialog: FAIL names the Bypass Permissions dialog" bash -c 'printf "%s" "$1" | grep -q "^FAIL .*Bypass Permissions accept dialog"' _ "$out"
out=$(dlg DRBYPASS resume 00000000-0000-4000-8000-000000000001); rc=$?
t "bypass dialog on resume: launch exits 1" test $rc -eq 1
t "bypass dialog on resume: FAIL names the dialog" bash -c 'printf "%s" "$1" | grep -q "^FAIL .*Bypass Permissions accept dialog"' _ "$out"
# issue #69: the two install-a-plugin dialogs are named with the ~/.claude.json key that stops them
out=$(dlg DLSP prompt "$T/prompt.txt"); rc=$?
t "LSP dialog: launch exits 1" test $rc -eq 1
t "LSP dialog: FAIL names the LSP plugin recommendation dialog and lspRecommendationDisabled" bash -c 'printf "%s" "$1" | grep -q "^FAIL .*LSP plugin recommendation dialog.*lspRecommendationDisabled=true"' _ "$out" \
  || printf '    launcher said: %s\n' "$out"
out=$(dlg DHINT prompt "$T/prompt.txt"); rc=$?
t "plugin-hint dialog: launch exits 1" test $rc -eq 1
t "plugin-hint dialog: FAIL names the plugin recommendation dialog and claudeCodeHints.disabled" bash -c 'printf "%s" "$1" | grep -q "^FAIL .*plugin recommendation dialog.*claudeCodeHints.disabled=true" && ! printf "%s" "$1" | grep -q "LSP"' _ "$out" \
  || printf '    launcher said: %s\n' "$out"
out=$(dlg DRLSP resume 00000000-0000-4000-8000-000000000005); rc=$?
t "LSP dialog on resume: FAIL names it, (resume)" bash -c 'test "$2" -eq 1 && printf "%s" "$1" | grep -q "^FAIL .*LSP plugin recommendation dialog.*(resume)"' _ "$out" "$rc"
out=$(dlg DRQUOTEREG resume 00000000-0000-4000-8000-000000000006); rc=$?
t "control: a resumed pane that only quotes the dialog strings launches OK" bash -c 'test "$2" -eq 0 && printf "%s" "$1" | grep -q "^OK DRQUOTEREG"' _ "$out" "$rc" \
  || printf '    launcher said: %s\n' "$out"
# issue #353: a resume of a session started under another Claude account stops on Claude's account dialog while the
# session registers; the proof names it (hand it to AUTH) instead of passing, and never answers it
out=$(DLG_T=20 dlg DRACCTREG resume 00000000-0000-4000-8000-000000000007); rc=$?
t "#353: account dialog on resume: launch exits 1, FAIL names the account dialog and AUTH, (resume)" bash -c 'test "$2" -eq 1 && printf "%s" "$1" | grep -q "^FAIL .*session belongs to another account.*fleet auth ask.*(resume)" && ! printf "%s" "$1" | grep -q "^OK "' _ "$out" "$rc" \
  || { printf '    launcher said (rc=%s): %s\n    roster: %s\n' "$rc" "$out" "$(jq -c .DRACCTREG "$FLEET_STATE/roster.json" 2>&1)"
       ap=$(jq -r '.DRACCTREG.pid // empty' "$FLEET_STATE/roster.json" 2>/dev/null)
       printf '    sessions/%s.json: %s\n    pane now:\n' "$ap" "$(cat "$FLEET_STATE/claude-home/sessions/$ap.json" 2>&1)"
       tm capture-pane -p -t "$(jq -r '.DRACCTREG.pane // empty' "$FLEET_STATE/roster.json" 2>/dev/null)" 2>&1 | sed 's/^/      /'; }  # #807
out=$(DLG_T=3 dlg DNOENV prompt "$T/prompt.txt"); rc=$?
t "env check: a process really missing the skip var still fails after the retries" bash -c 'test "$2" -eq 1 && printf "%s" "$1" | grep -q "env check failed: CLAUDE_CODE_EVEN_MORE_DANGEROUSLY_SKIP_PERMISSIONS"' _ "$out" "$rc" \
  || printf '    launcher said: %s\n' "$out"
out=$(DLG_T=3 dlg DPLAIN prompt "$T/prompt.txt"); rc=$?
t "control: no dialog still fails (no transcript) but names neither dialog" bash -c 'test "$2" -eq 1 && printf "%s" "$1" | grep -q "transcript never appeared" && ! printf "%s" "$1" | grep -q "dialog"' _ "$out" "$rc"
# resume (issue #8): the trust dialog fails loud like a fresh launch, and OK waits for Claude's sessions/<pid>.json
out=$(dlg DRTRUST resume 00000000-0000-4000-8000-000000000003); rc=$?
t "trust dialog on resume: launch exits 1" test $rc -eq 1
t "trust dialog on resume: FAIL names the workspace-trust dialog, no OK" bash -c 'printf "%s" "$1" | grep -q "^FAIL .*workspace-trust dialog .*(resume)" && ! printf "%s" "$1" | grep -q "^OK "' _ "$out"
out=$(DLG_T=3 dlg DRPLAIN resume 00000000-0000-4000-8000-000000000002); rc=$?
t "resume that never registers sessions/<pid>.json FAILs, no OK" bash -c 'test "$2" -eq 1 && printf "%s" "$1" | grep -q "^FAIL .*never registered .*/sessions/[0-9]*\.json" && ! printf "%s" "$1" | grep -q "^OK "' _ "$out" "$rc"
out=$(dlg DRREG resume 00000000-0000-4000-8000-000000000004); rc=$?
t "control: resume with no dialog that registers launches OK" bash -c 'test "$2" -eq 0 && printf "%s" "$1" | grep -q "^OK DRREG"' _ "$out" "$rc"
t "control: the registration it waited for names the lane's pid" bash -c 'jq -e --argjson p "$(jq .DRREG.pid "$1/roster.json")" ".pid == \$p" "$1/claude-home/sessions/$(jq .DRREG.pid "$1/roster.json").json"' _ "$FLEET_STATE"
# issue #187: the pid proof must only take a process from the lane's own pane. A decoy outside the pane with the same
# -n NAME and session id in its argv (a parallel test run, a second fleet, an orphan) started first; on main pgrep
# took the decoy, waited for a registration it never writes, and failed.
DSID=$(python3 -c 'import uuid; print(uuid.uuid4())')
python3 -c 'import time; time.sleep(120)' -n DREGDECOY --resume "$DSID" "$T/decoy" &
DECOY=$!
for i in $(seq 1 100); do pgrep -f -- "-n DREGDECOY .*$DSID" >/dev/null && break; sleep 0.1; done
t "control: the decoy with the lane's -n NAME and session id is running" bash -c 'pgrep -f -- "-n DREGDECOY .*$1" | grep -qx "$2"' _ "$DSID" "$DECOY"
out=$(dlg DREGDECOY resume "$DSID"); rc=$?
t "#187: a same-argv process outside the pane is not taken for the lane (launch OK)" bash -c 'test "$2" -eq 0 && printf "%s" "$1" | grep -q "^OK DREGDECOY"' _ "$out" "$rc" \
  || printf '    launcher said: %s\n' "$out"
t "#187: the roster pid is the pane's process, not the decoy" bash -c 'p=$(jq .DREGDECOY.pid "$1/roster.json"); test "$p" != "$2" && test -s "$1/claude-home/sessions/$p.json"' _ "$FLEET_STATE" "$DECOY"
kill "$DECOY" 2>/dev/null; wait "$DECOY" 2>/dev/null
release_panes DTRUST DBYPASS DRBYPASS DLSP DHINT DRLSP DRQUOTEREG DRACCTREG DNOENV DPLAIN DRTRUST DRPLAIN DRREG DREGDECOY

# ---- (7b) issue #326: a probe launch into a fresh decide/probes/<id> dir pre-trusts it; a launch that still hits the
# workspace-trust dialog stops its half-started lane, so a re-run is never refused as "already live". The TRUSTCHK
# stub shows the dialog only while its cwd is untrusted in $FLEET_STATE/home/.claude.json (HOME is pointed there).
TH=$FLEET_STATE/home; mkdir -p "$TH"
tdlg() { env -u CLAUDE_CONFIG_DIR -u FLEET_CLAUDE_JSON HOME="$TH" FLEET_CLAUDE_BIN=$HERE/stubs/claude-dialog FLEET_CLAUDE_HOME=$FLEET_STATE/claude-home FLEET_PROOF_TIMEOUT=${DLG_T:-10} "$FLEET" launch "$@" 2>&1; }
trusted() { jq -e --arg d "$1" '.projects[$d].hasTrustDialogAccepted == true' "$TH/.claude.json" >/dev/null 2>&1; }
mkdir -p "$FLEET_STATE/decide/probes/PTRUSTCHK1" "$FLEET_STATE/decide/probes/PTRUSTCHKD"
for p in PTRUSTCHK1 PTRUSTCHKD; do printf '{"id":"%s","lane":"%s","status":"queued","target":"ACME/widgets"}\n' "$p" "$p" >> "$FLEET_STATE/decide/probes.jsonl"; done
pdir=$(cd "$FLEET_STATE/decide/probes/PTRUSTCHK1" && pwd -P)
out=$(tdlg --dry-run --role probe --cli claude --dir "$FLEET_STATE/decide/probes/PTRUSTCHKD" PTRUSTCHKD prompt "$T/prompt.txt"); rc=$?
t "probe trust: a dry run writes no trust entry" bash -c '[ "$1" = 0 ] && ! jq -e ".projects | keys | map(test(\"PTRUSTCHKD\")) | any" "$2" >/dev/null 2>&1' _ "$rc" "$TH/.claude.json" \
  || printf '    launcher said: %s\n' "$out"
out=$(tdlg --role probe --cli claude --dir "$FLEET_STATE/decide/probes/PTRUSTCHK1" PTRUSTCHK1 prompt "$T/prompt.txt"); rc=$?
t "probe trust: a probe launch into a fresh probe dir launches OK past the trust dialog" bash -c 'test "$2" -eq 0 && printf "%s" "$1" | grep -q "^OK PTRUSTCHK1"' _ "$out" "$rc" \
  || printf '    launcher said: %s\n' "$out"
t "probe trust: the probe dir (pwd -P) is trusted in the Claude config" trusted "$pdir"
mkdir -p "$T/untrusted"; udir=$(cd "$T/untrusted" && pwd -P)
out=$(tdlg --dir "$T/untrusted" WTRUSTCHK prompt "$T/prompt.txt"); rc=$?
t "trust dialog cleanup: a worker launch into an untrusted dir FAILs naming the dialog" bash -c 'test "$2" -eq 1 && printf "%s" "$1" | grep -q "^FAIL .*workspace-trust dialog"' _ "$out" "$rc" \
  || printf '    launcher said: %s\n' "$out"
t "trust dialog cleanup: a non-probe dir is never auto-trusted" bash -c '! jq -e --arg d "$1" ".projects[\$d]" "$2" >/dev/null 2>&1' _ "$udir" "$TH/.claude.json"
wpane=$(jq -r '.WTRUSTCHK.pane // empty' "$FLEET_STATE/roster.json")
t "trust dialog cleanup: the half-started lane's pane is gone" bash -c '[ -n "$2" ] && ! tmux -L "$1" list-panes -a -F "#{pane_id}" | grep -qx "$2"' _ "$FLEET_TMUX_SOCKET" "$wpane"
hint=$(printf '%s\n' "$out" | sed -n 's/.* run: \(.* --trust-only\) and launch .*/\1/p')
(cd / && env -u CLAUDE_CONFIG_DIR -u FLEET_CLAUDE_JSON -u FLEET_CONFIG_DIR -u CODEX_HOME HOME="$T/hinthome" bash -c "mkdir -p \"\$HOME\"; $hint") >/dev/null 2>&1
t "trust dialog: the printed command works from any folder (issue #917)" bash -c '[ -n "$3" ] && jq -e --arg d "$1" ".projects[\$d].hasTrustDialogAccepted == true" "$2" >/dev/null 2>&1' _ "$udir" "$T/hinthome/.claude.json" "$hint" \
  || printf '    printed: %s\n' "$hint"
[ -f "$TH/.claude.json" ] || echo '{}' > "$TH/.claude.json"
jq --arg d "$udir" '.projects[$d].hasTrustDialogAccepted = true' "$TH/.claude.json" > "$TH/.claude.json.new" && mv "$TH/.claude.json.new" "$TH/.claude.json"
out=$(tdlg --dir "$T/untrusted" WTRUSTCHK prompt "$T/prompt.txt"); rc=$?
t "trust dialog cleanup: once trusted, a same-name re-run launches OK (not already live)" bash -c 'test "$2" -eq 0 && printf "%s" "$1" | grep -q "^OK WTRUSTCHK" && ! printf "%s" "$1" | grep -q "already live"' _ "$out" "$rc" \
  || printf '    launcher said: %s\n' "$out"
release_panes PTRUSTCHK1 WTRUSTCHK

# ---- (8) kiro: scratch KIRO_HOME, python stub that writes leases/sessions like kiro-cli 3.5 (test/stubs/kiro)
export KIRO_HOME=$T/kh FLEET_KIRO_BIN=$HERE/stubs/kiro
mkdir -p "$KIRO_HOME"
chmod +x "$HERE/stubs/kiro"
RT=$(cd "$T" && pwd -P)
KSID=sess_11111111-2222-4333-8444-555555555555
out=$(dry kiro --dir "$T" K0 prompt "$T/prompt.txt"); rc=$?
t "kiro dry-run exits 0" test $rc -eq 0
t "kiro dry-run has chat --agent-engine v3 --trust-all-tools --trust-workspace" has "$out" 'chat --agent-engine v3 --trust-all-tools --trust-workspace'
t "kiro dry-run reads the prompt file" has "$out" '"$(cat '
t "kiro dry-run without the agent file warns" has "$out" 'warn: kiro agent fleet-worker not installed'
t "kiro dry-run without the agent file has no --agent" bash -c '! printf "%s" "$1" | grep -q -- "--agent fleet-"' _ "$out"
t "kiro window script exports the lane's overlay KIRO_HOME (#571)" has "$out" "KIRO_HOME=$FLEET_STATE/kiro-home/K0"
t "kiro window script passes FLEET_KIRO_BIN" has "$out" "FLEET_KIRO_BIN=$FLEET_KIRO_BIN"
mkdir -p "$KIRO_HOME/agents"; printf '{"name":"fleet-worker"}\n' > "$KIRO_HOME/agents/fleet-worker.json"
out=$(dry kiro --dir "$T" --model m1 K0 prompt "$T/prompt.txt")
t "kiro dry-run with the agent file has --agent fleet-worker" has "$out" '--trust-workspace --agent fleet-worker --model m1 "$(cat '
t "kiro dry-run with the agent file does not warn" bash -c '! printf "%s" "$1" | grep -q "^warn:"' _ "$out"
out=$(dry kiro --dir "$T" K0 goal "$T/good.txt")
t "kiro goal prompt is /goal <text> --max 20, --max last (#785)" bash -c 'printf "%s\n" "$1" | grep -qx "/goal Work from goal.json; the file wins over memory, then stop after 5 turns. While this goal workflow runs you are this lane'"'"'s only actor: start every iteration with peer_inbox and act on what it holds. When all that is left is an answer from someone else (DECIDE, AUTH or ROUTE), run fleet-goal wait on your goal file, then end the iteration at once with send_message to the parent, severity error, text starting GOAL WAIT, so the loop starts no new round; never spend iterations waiting, and never call goal(complete) for a wait. --max 20"' _ "$out"
out=$(FLEET_KIRO_GOAL_MAX=7 "$FLEET" launch --dry-run --cli kiro --dir "$T" K0 goal "$T/good.txt" 2>&1)
t "FLEET_KIRO_GOAL_MAX=7 gives a trailing --max 7" bash -c 'printf "%s\n" "$1" | grep -q "^/goal Work from goal.json.* --max 7$"' _ "$out"
out=$(FLEET_KIRO_GOAL_MAX=0 "$FLEET" launch --dry-run --cli kiro --dir "$T" K0 goal "$T/good.txt" 2>&1); rc=$?
t "FLEET_KIRO_GOAL_MAX=0 is refused" bash -c 'test "$2" -eq 1 && printf "%s" "$1" | grep -q "^FAIL FLEET_KIRO_GOAL_MAX must be a positive integer"' _ "$out" "$rc"
out=$(dry claude --dir "$T" K0 goal "$T/good.txt")
t "control: claude goal prompt is not rewritten (no --max)" bash -c 'printf "%s\n" "$1" | grep -qx "/goal Work from goal.json; the file wins over memory, then stop after 5 turns." && ! printf "%s" "$1" | grep -q -- "--max"' _ "$out"
{ printf '%s' '/goal goal.json file wins stop after 5 '; head -c 3955 /dev/zero | tr '\0' x; printf '\n'; } > "$T/c6.txt"
t "control: a 3994-char condition passes the 4000 lint for claude" "$FLEET" launch --dry-run L9 goal "$T/c6.txt"
rej "kiro: the 4000 lint counts the --max rewrite" "max 4000" --cli kiro L9 goal "$T/c6.txt"
out=$(dry kiro --dir "$T" K0 resume "$KSID")
t "kiro dry-run resume has --resume-id SID" has "$out" "--trust-workspace --agent fleet-worker --resume-id $KSID"
t "kiro dry-run resume sends no prompt file" bash -c '! printf "%s" "$1" | grep -q "## prompt"' _ "$out"
rej "kiro resume rejects a non-sess_ id" "sess_<uuid>" --cli kiro K0 resume ses_abc123

# an unrelated live process's lease on the same workspace: no kiro proof may pick it
USID=sess_99999999-0000-4000-8000-000000000000
mkdir -p "$KIRO_HOME/session-leases" "$KIRO_HOME/sessions/unrelated/$USID"
jq -n --argjson p $$ '{v:1,pid:$p,parentPid:1,clientName:"kiro-cli"}' > "$KIRO_HOME/session-leases/$USID.lease"
jq -n --arg s "$USID" --arg d "$RT" '{id:$s,agentMode:"main",workspacePaths:[$d]}' > "$KIRO_HOME/sessions/unrelated/$USID/session.json"
printf '%s\n' '{"payload":{"type":"user","content":"unrelated"}}' > "$KIRO_HOME/sessions/unrelated/$USID/messages.jsonl"
R=$FLEET_STATE/roster.json

rm -f "$FLEET_STATE/stub-kiro.argv" "$FLEET_STATE/stub-kiro.env"
out=$("$FLEET" launch --cli kiro --dir "$T" K1 prompt "$T/prompt.txt" 2>&1); rc=$?
t "kiro launch K1 (proof on) exits 0" test $rc -eq 0 || printf '    launcher said: %s\n' "$out"
t "kiro K1 prints one OK line with session=sess_<uuid>" bash -c 'printf "%s\n" "$1" | grep -Eqx "OK K1 cli=kiro mode=prompt pane=%[0-9]+ session=sess_[0-9a-f-]{36} goal=n/a"' _ "$out"
k1sid=$(jq -r '.K1.session_id // empty' "$R")
t "roster K1 session_id is not the unrelated lease" test -n "$k1sid" -a "$k1sid" != "$USID"
t "roster K1 session_id names a live lease" test -f "$KIRO_HOME/session-leases/$k1sid.lease"
k1lp=$(jq -r .pid "$KIRO_HOME/session-leases/$k1sid.lease" 2>/dev/null)
k1pp=$(jq -r .K1.pid "$R")
t "K1 lease pid is a grandchild of the pane pid (not its child)" bash -c 'p=$(ps -o ppid= -p "$1" | tr -d " "); test "$p" != "$2" && test "$(ps -o ppid= -p "$p" | tr -d " ")" = "$2"' _ "$k1lp" "$k1pp"
argv=$(cat "$FLEET_STATE/stub-kiro.argv" 2>/dev/null)
t "kiro stub argv starts with chat" bash -c 'test "$(printf "%s\n" "$1" | head -1)" = chat' _ "$argv"
t "kiro stub argv has --trust-all-tools" bash -c 'printf "%s\n" "$1" | grep -qx -e --trust-all-tools' _ "$argv"
t "kiro stub argv has --trust-workspace" bash -c 'printf "%s\n" "$1" | grep -qx -e --trust-workspace' _ "$argv"
t "kiro stub argv has --agent then fleet-worker" bash -c 'printf "%s\n" "$1" | grep -A1 -x -e --agent | grep -qx fleet-worker' _ "$argv"
t "kiro stub argv has the prompt text" has "$argv" 'Do the thing.'
t "kiro window env has the lane's overlay KIRO_HOME, the roster's kiroHome (#571)" bash -c 'h=$(jq -r .K1.kiroHome "$2"); case $h in */kiro-home/K1) grep -qx "KIRO_HOME=$h" "$1" ;; *) false ;; esac' _ "$FLEET_STATE/stub-kiro.env" "$FLEET_STATE/roster.json"
t "kiro K1's overlay links the source sessions (#571)" bash -c 'test -L "$1" && test "$(cd "$1" && pwd -P)" = "$(cd "$2" && pwd -P)"' _ "$FLEET_STATE/kiro-home/K1/sessions" "$KIRO_HOME/sessions"
before=$(tm list-panes -a -F '#{pane_id}' | wc -l | tr -d ' ')
out=$("$FLEET" launch --cli kiro --dir "$T" K1 prompt "$T/prompt.txt" 2>&1); rc=$?
t "second live kiro K1 is refused" bash -c 'test "$2" -eq 1 && printf "%s" "$1" | grep -q "^FAIL .*already live"' _ "$out" "$rc"
t "kiro refusal opened no pane" test "$(tm list-panes -a -F '#{pane_id}' | wc -l | tr -d ' ')" = "$before"

out=$("$FLEET" launch --cli kiro --dir "$T" K2 goal "$T/good.txt" 2>&1); rc=$?
t "kiro goal K2 exits 0 with goal=active" bash -c 'test "$2" -eq 0 && printf "%s\n" "$1" | grep -Eqx "OK K2 cli=kiro mode=goal pane=%[0-9]+ session=sess_[0-9a-f-]{36} goal=active"' _ "$out" "$rc" \
  || printf '    launcher said: %s\n' "$out"
k2sid=$(jq -r '.K2.session_id // empty' "$R")
t "kiro K2 goal run honours the trailing --max: max_iterations 20, no --max in the prompt (#785)" bash -c '
  grep -h "workflow/run_start" "$1"/sessions/*/"$2"/messages.jsonl | jq -e "(.payload.content | fromjson | .inputs) as \$i | \$i.max_iterations == \"20\" and (\$i.prompt | contains(\"--max\") | not)" >/dev/null' _ "$KIRO_HOME" "$k2sid"
t "kiro stub got /goal <text> --max 20" bash -c 'printf "%s" "$1" | grep -q "/goal Work from goal.json.* --max 20"' _ "$(cat "$FLEET_STATE/stub-kiro.argv" 2>/dev/null)"
t "K2 has a live goal child lease that sorts first (rootConversationId = K2)" bash -c '
  for f in "$1"/session-leases/sess_00000000-*.lease; do
    s=$(basename "$f" .lease); jq -e --arg r "$2" ".rootConversationId == \$r" "$1"/sessions/*/"$s"/session.json >/dev/null && exit 0
  done; exit 1' _ "$KIRO_HOME" "$k2sid"
t "roster K2 session_id is the parent session (no rootConversationId)" bash -c 'jq -e ".rootConversationId == null" "$1"/sessions/*/"$2"/session.json' _ "$KIRO_HOME" "$k2sid"

out=$("$FLEET" launch --cli kiro --dir "$T" K3 resume "$KSID" 2>&1); rc=$?
t "kiro resume K3 prints OK session=SID" bash -c 'test "$2" -eq 0 && printf "%s\n" "$1" | grep -Eqx "OK K3 cli=kiro mode=resume pane=%[0-9]+ session=$3 goal=n/a"' _ "$out" "$rc" "$KSID" \
  || printf '    launcher said: %s\n' "$out"
t "kiro stub argv has --resume-id then SID" bash -c 'grep -A1 -x -e --resume-id "$1" | grep -qx "$2"' _ "$FLEET_STATE/stub-kiro.argv" "$KSID"

nlease=$(ls "$KIRO_HOME/session-leases" | wc -l | tr -d ' ')
out=$(FLEET_PROOF_TIMEOUT=10 "$FLEET" launch --cli kiro --dir "$T" KTRUSTALL prompt "$T/prompt.txt" 2>&1); rc=$?
t "kiro trust-all warning: launch exits 1 with FAIL naming the confirmation" bash -c 'test "$2" -eq 1 && printf "%s" "$1" | grep -q "^FAIL Kiro trust-all confirmation in pane %[0-9]*; run install/kiro.sh (sets chat.disableTrustAllConfirmation) then fleet stop KTRUSTALL and relaunch"' _ "$out" "$rc" \
  || printf '    launcher said: %s\n' "$out"
t "kiro trust-all stub created no lease" test "$(ls "$KIRO_HOME/session-leases" | wc -l | tr -d ' ')" = "$nlease"

# CONTROL: only an unrelated pid's lease and this pane's goal-child lease exist; the proof must pick neither
out=$(FLEET_PROOF_TIMEOUT=5 "$FLEET" launch --cli kiro --dir "$T" KCHILDONLY prompt "$T/prompt.txt" 2>&1); rc=$?
t "control: child-only + unrelated lease: launch fails 'no kiro session'" bash -c 'test "$2" -eq 1 && printf "%s" "$1" | grep -q "^FAIL no kiro session for KCHILDONLY"' _ "$out" "$rc" \
  || printf '    launcher said: %s\n' "$out"
t "control: roster KCHILDONLY has no session_id" bash -c 'test "$(jq -r ".KCHILDONLY.session_id" "$1")" = null' _ "$R"
t "control setup was real: the unrelated lease is still there" test -f "$KIRO_HOME/session-leases/$USID.lease"
t "control setup was real: a child lease held by a KCHILDONLY pane descendant exists" bash -c '
  pp=$(jq -r .KCHILDONLY.pid "$2")
  for f in "$1"/session-leases/sess_00000000-*.lease; do
    p=$(jq -r .pid "$f"); while [ -n "$p" ] && [ "$p" -gt 1 ]; do [ "$p" = "$pp" ] && exit 0; p=$(ps -o ppid= -p "$p" | tr -d " "); done
  done; exit 1' _ "$KIRO_HOME" "$R"

t "fleet stop K1 succeeds" "$FLEET" stop K1
for i in 1 2 3 4 5 6 7 8 9 10; do [ -e "$KIRO_HOME/session-leases/$k1sid.lease" ] || break; sleep 0.5; done
t "stopping K1 removes its lease (stub cleanup like real Kiro)" test ! -e "$KIRO_HOME/session-leases/$k1sid.lease"
release_panes KTRUSTALL KCHILDONLY

# ---- (9) agy: scratch FLEET_AGY_HOME, python stub that writes the log and brain transcript like agy 1.5.13 (test/stubs/agy)
export FLEET_AGY_HOME=$T/ah FLEET_AGY_BIN=$HERE/stubs/agy
mkdir -p "$FLEET_AGY_HOME/config"
# the mesh as install/agy.sh writes it, so these launches keep the role agent (issue #666: no fleet server = a lane agent)
printf '{"mcpServers":{"fleet":{"command":"python3","args":["x","serve"]}}}\n' > "$FLEET_AGY_HOME/config/mcp_config.json"
chmod +x "$HERE/stubs/agy"
ASID=00000000-0000-4000-8000-0000000000a1
out=$(dry agy --dir "$T" A0 prompt "$T/prompt.txt"); rc=$?
t "agy dry-run exits 0" test $rc -eq 0
t "agy dry-run has --dangerously-skip-permissions --settings <lane json> --log-file" bash -c 'printf "%s" "$1" | grep -Eq -- "--dangerously-skip-permissions --settings [^ ]*/launch/A0\.agy-settings\.json --log-file [^ ]*/log/A0\.agy\.log"' _ "$out"
t "agy dry-run prompt mode passes -i with the prompt file" has "$out" '-i "$(cat '
t "agy dry-run without the agent file warns" has "$out" 'warn: agy agent fleet-worker not installed'
t "agy dry-run without the agent file has no --agent" bash -c '! printf "%s" "$1" | grep -q -- "--agent fleet-"' _ "$out"
t "agy dry-run prints the lane settings: always-proceed, the dir trusted, worker deny rules" bash -c '
  printf "%s\n" "$1" | sed -n "/^## settings /,/^}/p" | sed 1d | jq -e --arg d "$2" ".toolPermission==\"always-proceed\" and .artifactReviewPolicy==\"always-proceed\" and (.trustedWorkspaces|index(\$d)!=null) and (.permissions.deny|index(\"command(fleet launch)\")!=null)"' _ "$out" "$(cd "$T" && pwd -P)"
t "agy window script exports FLEET_AGY_HOME and FLEET_AGY_BIN" bash -c 'printf "%s" "$1" | grep -qF "FLEET_AGY_HOME=$2" && printf "%s" "$1" | grep -qF "FLEET_AGY_BIN=$3"' _ "$out" "$FLEET_AGY_HOME" "$FLEET_AGY_BIN"
t "agy window script truncates the lane log before agy starts" bash -c 'printf "%s" "$1" | grep -Eq "^: > [^ ]*/log/A0\.agy\.log$"' _ "$out"
mkdir -p "$FLEET_AGY_HOME/config/agents"; printf -- '---\nname: fleet-worker\n---\nx\n' > "$FLEET_AGY_HOME/config/agents/fleet-worker.md"
out=$(dry agy --dir "$T" --model m1 A0 prompt "$T/prompt.txt")
t "agy dry-run with the agent file has --agent fleet-worker, the role guard's --add-dir (#436), --model m1" bash -c \
  'printf "%s" "$1" | grep -Eq -- "--agent fleet-worker --add-dir [^ ]*/launch/A0\.agy-agent --model m1 -i \"\\$\(cat "' _ "$out"
t "agy dry-run with the agent file does not warn" bash -c '! printf "%s" "$1" | grep -q "^warn:"' _ "$out"
out=$(dry agy --dir "$T" A0 goal "$T/good.txt")
t "agy goal mode passes no -i (agy would send /goal as plain text)" bash -c '! printf "%s" "$1" | grep -q -- " -i "' _ "$out"
t "agy goal mode types the /goal line after the idle prompt, pause, then Enter" bash -c 'printf "%s" "$1" | grep -qF "fleet_mesh.py agy-ready" && printf "%s" "$1" | grep -q "send-keys -t \"\$TMUX_PANE\" -l --" && printf "%s" "$1" | grep -q "^agy_type &$"' _ "$out"
out=$(dry agy --dir "$T" A0 prompt "$T/prompt.txt")
t "control: agy prompt mode has no /goal typer" bash -c '! printf "%s" "$1" | grep -q agy_type' _ "$out"
out=$(dry agy --dir "$T" A0 resume "$ASID")
t "agy dry-run resume has --conversation SID and no -i" bash -c 'printf "%s" "$1" | grep -q -- "--conversation $2" && ! printf "%s" "$1" | grep -q -- " -i "' _ "$out" "$ASID"
rej "agy resume rejects a non-uuid id" "conversation uuid" --cli agy A0 resume ses_abc123

rm -f "$FLEET_STATE/stub-agy.argv" "$FLEET_STATE/stub-agy.env"
out=$("$FLEET" launch --cli agy --dir "$T" A1 prompt "$T/prompt.txt" 2>&1); rc=$?
t "agy launch A1 (proof on) prints one OK line with a conversation uuid" bash -c 'test "$2" -eq 0 && printf "%s\n" "$1" | grep -Eqx "OK A1 cli=agy mode=prompt pane=%[0-9]+ session=[0-9a-f-]{36} goal=n/a"' _ "$out" "$rc" \
  || printf '    launcher said: %s\n' "$out"
a1sid=$(jq -r '.A1.session_id // empty' "$R")
t "roster A1 session_id has a brain transcript under FLEET_AGY_HOME" test -s "$FLEET_AGY_HOME/antigravity-cli/brain/$a1sid/.system_generated/logs/transcript_full.jsonl"
argv=$(cat "$FLEET_STATE/stub-agy.argv" 2>/dev/null)
t "agy stub argv starts with --dangerously-skip-permissions" bash -c 'test "$(printf "%s\n" "$1" | head -1)" = --dangerously-skip-permissions' _ "$argv"
t "agy stub argv has --agent then fleet-worker" bash -c 'printf "%s\n" "$1" | grep -A1 -x -e --agent | grep -qx fleet-worker' _ "$argv"
t "agy stub argv has -i then the prompt text" bash -c 'printf "%s\n" "$1" | grep -A1 -x -e -i | grep -qx "Do the thing."' _ "$argv"
t "agy --settings file on disk is the lane JSON" bash -c 'f=$(printf "%s\n" "$1" | grep -A1 -x -e --settings | tail -1); jq -e ".toolPermission==\"always-proceed\"" "$f"' _ "$argv"
t "agy window env has FLEET_AGY_HOME and FLEET_NAME=A1" bash -c 'grep -qx "FLEET_AGY_HOME=$2" "$1" && grep -qx FLEET_NAME=A1 "$1"' _ "$FLEET_STATE/stub-agy.env" "$FLEET_AGY_HOME"

out=$("$FLEET" launch --cli agy --dir "$T" A2 goal "$T/good.txt" 2>&1); rc=$?
t "agy goal A2 exits 0 with goal=active" bash -c 'test "$2" -eq 0 && printf "%s\n" "$1" | grep -Eqx "OK A2 cli=agy mode=goal pane=%[0-9]+ session=[0-9a-f-]{36} goal=active"' _ "$out" "$rc" \
  || printf '    launcher said: %s\n' "$out"
a2sid=$(jq -r '.A2.session_id // empty' "$R")
t "agy A2 transcript has the typed /goal with slash-command metadata" bash -c 'grep -F "/goal is a [Slash Command]" "$1" | grep -qF "Work from goal.json"' _ "$FLEET_AGY_HOME/antigravity-cli/brain/$a2sid/.system_generated/logs/transcript_full.jsonl"
t "agy A2 stub argv has no -i" bash -c '! grep -qx -e -i "$1"' _ "$FLEET_STATE/stub-agy.argv"

out=$("$FLEET" launch --cli agy --dir "$T" A3 resume "$a1sid" 2>&1); rc=$?
t "agy resume A3 prints OK session=<A1 conversation>" bash -c 'test "$2" -eq 0 && printf "%s\n" "$1" | grep -Eqx "OK A3 cli=agy mode=resume pane=%[0-9]+ session=$3 goal=n/a"' _ "$out" "$rc" "$a1sid" \
  || printf '    launcher said: %s\n' "$out"
t "agy stub argv has --conversation then the A1 id" bash -c 'grep -A1 -x -e --conversation "$1" | grep -qx "$2"' _ "$FLEET_STATE/stub-agy.argv" "$a1sid"

# a custom statusLine in agy's settings replaces the `? for shortcuts` footer
out=$(FLEET_PROOF_TIMEOUT=15 "$FLEET" launch --cli agy --dir "$T" ASTATUSLINE1 goal "$T/good.txt" 2>&1); rc=$?
t "agy with a custom status line: the /goal is typed (goal=active)" bash -c 'test "$2" -eq 0 && printf "%s\n" "$1" | grep -q "^OK ASTATUSLINE1 cli=agy mode=goal .*goal=active"' _ "$out" "$rc" || printf '%s\n' "$out"
out=$(FLEET_PROOF_TIMEOUT=15 "$FLEET" launch --cli agy --dir "$T" ASTATUSLINE2 resume "$a1sid" 2>&1); rc=$?
t "agy with a custom status line: resume sees the idle prompt" bash -c 'test "$2" -eq 0 && printf "%s\n" "$1" | grep -q "^OK ASTATUSLINE2 cli=agy mode=resume "' _ "$out" "$rc" || printf '%s\n' "$out"

out=$(FLEET_PROOF_TIMEOUT=5 "$FLEET" launch --cli agy --dir "$T" ATRUST prompt "$T/prompt.txt" 2>&1); rc=$?
t "agy trust dialog: launch exits 1 with FAIL naming the dialog" bash -c 'test "$2" -eq 1 && printf "%s" "$1" | grep -q "^FAIL agy workspace trust dialog in pane"' _ "$out" "$rc" \
  || printf '    launcher said: %s\n' "$out"
out=$(FLEET_PROOF_TIMEOUT=5 "$FLEET" launch --cli agy --dir "$T" ANOAUTH prompt "$T/prompt.txt" 2>&1); rc=$?
t "agy sign-in wait: launch exits 1 with FAIL naming sign-in" bash -c 'test "$2" -eq 1 && printf "%s" "$1" | grep -q "^FAIL agy is waiting for sign-in"' _ "$out" "$rc" \
  || printf '    launcher said: %s\n' "$out"
t "control: the failed agy launches recorded no session_id" bash -c 'test "$(jq -r ".ATRUST.session_id, .ANOAUTH.session_id" "$1" | sort -u)" = null' _ "$R"
release_panes ATRUST ANOAUTH

# ---- (10) mirror sessions (issue #96): a session that links the fleet's deskA gets each new lane window linked in;
# a session that does not link deskA is left alone; FLEET_LINK_DESK_SESSIONS=0 links nothing; a failed link warns
tm new-window -d -t "=$FLEET_TMUX_SESSION:" -n deskA -c "$T" 'sleep 300'
tm new-session -d -s mirror96 -n m -c "$T" 'sleep 300'
tm link-window -d -s "=$FLEET_TMUX_SESSION:deskA" -t "=mirror96:"
tm new-session -d -s plain96 -n p -c "$T" 'sleep 300'
lanewin() { # lane name -> its window id in the fleet session (exact pane match from the roster)
  local p; p=$(jq -r --arg n "$1" '.[$n].pane // empty' "$R")
  [ -n "$p" ] && tm list-panes -s -t "=$FLEET_TMUX_SESSION" -F '#{pane_id} #{window_id}' | awk -v p="$p" '$1==p {print $2; exit}'
}
inwins() { tm list-windows -t "=$1" -F '#{window_id}' | grep -qx -- "$2"; } # session window-id
t "control: mirror96 links the fleet's deskA window" bash -c 'tmux -L "$1" list-windows -t =mirror96 -F "#{window_name}" | grep -qx deskA' _ "$FLEET_TMUX_SOCKET"

out=$("$FLEET" launch --no-proof --dir "$T" LNK96A prompt "$T/prompt.txt" 2>&1); rc=$?
out=$(printf "%s\n" "$out" | grep -v "^fleet: model .* is the kit default")  # #143: the no-roles.toml model notice is expected
t "launch LNK96A with a mirror session exits 0 and prints only the OK line" bash -c 'test "$2" -eq 0 && test "$(printf "%s\n" "$1" | wc -l | tr -d " ")" = 1 && printf "%s" "$1" | grep -q "^OK LNK96A "' _ "$out" "$rc" \
  || printf '    launcher said: %s\n' "$out"
wa=$(lanewin LNK96A)
t "control: LNK96A has a window in the fleet session" bash -c 'test -n "$1"' _ "$wa"
t "LNK96A window is linked into the session that links deskA" inwins mirror96 "$wa"
t "LNK96A window is absent from the session that does not link deskA" bash -c '! tmux -L "$1" list-windows -t =plain96 -F "#{window_id}" | grep -qx -- "$2"' _ "$FLEET_TMUX_SOCKET" "$wa"
t "the link did not move mirror96's focus (its active window is still m)" bash -c 'test "$(tmux -L "$1" list-windows -t =mirror96 -F "#{window_active} #{window_name}" | awk "\$1==1 {print \$2}")" = m' _ "$FLEET_TMUX_SOCKET"

out=$(FLEET_LINK_DESK_SESSIONS=0 "$FLEET" launch --no-proof --dir "$T" LNK96B prompt "$T/prompt.txt" 2>&1); rc=$?
t "FLEET_LINK_DESK_SESSIONS=0: launch LNK96B exits 0" test $rc -eq 0 || printf '    launcher said: %s\n' "$out"
wb=$(lanewin LNK96B)
t "control: LNK96B has a window in the fleet session" bash -c 'test -n "$1"' _ "$wb"
t "FLEET_LINK_DESK_SESSIONS=0: LNK96B absent from the mirror session" bash -c '! tmux -L "$1" list-windows -t =mirror96 -F "#{window_id}" | grep -qx -- "$2"' _ "$FLEET_TMUX_SOCKET" "$wb"
t "FLEET_LINK_DESK_SESSIONS=0: LNK96B absent from the plain session" bash -c '! tmux -L "$1" list-windows -t =plain96 -F "#{window_id}" | grep -qx -- "$2"' _ "$FLEET_TMUX_SOCKET" "$wb"

# a tmux whose link-window fails: the launch still succeeds, with a WARN on stderr
mkdir -p "$T/tmuxshim"
printf '#!/usr/bin/env bash\nfor a in "$@"; do [ "$a" = link-window ] && { echo "shim: link-window refused" >&2; exit 1; }; done\nexec %q "$@"\n' "$(command -v tmux)" > "$T/tmuxshim/tmux"
chmod +x "$T/tmuxshim/tmux"
err=$(PATH="$T/tmuxshim:$PATH" "$FLEET" launch --no-proof --dir "$T" LNK96C prompt "$T/prompt.txt" 2>&1 >/dev/null); rc=$?
t "a failed link: launch LNK96C still exits 0" test $rc -eq 0 || printf '    launcher said: %s\n' "$err"
t "a failed link: stderr has a WARN naming the mirror session" bash -c 'printf "%s" "$1" | grep -q "^WARN could not link lane window @[0-9]* into tmux session mirror96"' _ "$err"
t "a failed link: no FAIL line" bash -c '! printf "%s" "$1" | grep -q "^FAIL"' _ "$err"

# ---- (11) issue #100: the cleanup leaves no process of this run behind
tm kill-server >/dev/null 2>&1
t "#100 control: lane processes outlive the tmux server" test -n "$(run_procs "$T")"
reap_run_procs "$T"
t "#100: no process naming this run's temp dir is left after the reap" test -z "$(run_procs "$T")"

echo
if [ "$FAILS" -eq 0 ]; then echo "ALL PASS"; else echo "$FAILS FAILED"; exit 1; fi

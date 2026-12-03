#!/usr/bin/env bash
# Issue #297 live acceptance: `fleet acp attach` on the real CLIs. For each of claude, kiro, codex and opencode: an
# ACP lane in a scratch mktemp -d (its own FLEET_STATE, tmux -L socket, homes), a mirror pane attached to it, a line
# typed into the pane with tmux send-keys; the line must run as a session/prompt (from the pane's label) and the
# agent's reply must show in the pane and in the frame log. On opencode it also attaches a second pane and checks
# both see the stream and the two typed prompts never interleave.
# Opt-in: runs only with ACP_LIVE=1 (real model turns). Each CLI skips with its reason when its binary, its adapter
# (claude: FLEET_CLAUDE_ACP_BIN or claude-agent-acp; codex: FLEET_CODEX_ACP_BIN or codex-acp), its login, or the kit's
# --transport acp launch for it (kiro #294, codex #295) is missing. ATTACH_LIVE_CLIS limits the list.
# Writes (#309): scratch homes only. claude gets a scratch CLAUDE_CONFIG_DIR under the scratch dir (test/live_home.sh: a
# read-only copy of the login, the work dir pre-trusted), so no transcript, session file or trust entry reaches the real
# ~/.claude or ~/.claude.json; codex gets a scratch CODEX_HOME with a COPY of auth.json (live_home_codex; never a link,
# and it skips when codex would refresh the token during the run); kiro gets a scratch KIRO_HOME source; opencode
# scratch XDG dirs. live_home.sh fingerprints the real homes before and checks them at exit (a change fails the test),
# and the human's config files (~/.codex config.toml and rules, ~/.kiro settings and agents, ~/.config/opencode) are
# also hashed before and after; history, sqlite and sessions are left out, since other live lanes on the box write
# them. Exit 1 on any FAIL.
set -u
for v in $(env | sed -n 's/^\(FLEET_[A-Za-z0-9_]*\)=.*/\1/p'); do
  case $v in FLEET_CLAUDE_BIN|FLEET_CLAUDE_ACP_BIN|FLEET_CODEX_ACP_BIN|FLEET_KIRO_BIN|FLEET_OPENCODE_BIN) ;; *) unset "$v" ;; esac; done
. "$(dirname "$0")/no_host_roles.sh"
[ "${ACP_LIVE:-}" = 1 ] || { echo "SKIP test_acp_attach_live: set ACP_LIVE=1 to run (real model turns)"; exit 0; }
HERE=$(cd "$(dirname "$0")" && pwd -P)
ROOT=$(cd "$HERE/.." && pwd -P)
FLEET=$ROOT/bin/fleet
T=$(mktemp -d "${TMPDIR:-/tmp}/fleetattlive.XXXXXX"); T=$(cd "$T" && pwd -P)
W=$T/work; mkdir -p "$W"
. "$HERE/live_home.sh"
live_home_begin "$T"
export FLEET_STATE=$T/state FLEET_TMUX_SOCKET=fleetattlive-$$ FLEET_TMUX_SESSION=attlive FLEET_NO_DESKS=1 FLEET_DIR=$W
export FLEET_ACP_START_T=180 FLEET_ACP_STOP_WAIT=5 FLEET_STOP_WAIT=1 FLEET_PROOF_TIMEOUT=180
A=$FLEET_STATE/acp
. "$(dirname "$0")/reap_run_procs.sh"
# the human's config files only: other live lanes on the machine legitimately write history, sqlite and sessions
CONF_FILES="$HOME/.codex/config.toml $HOME/.codex/rules $HOME/.kiro/settings $HOME/.kiro/agents $HOME/.config/opencode"
manifest() { local f; for f in $CONF_FILES; do [ -e "$f" ] && find "$f" -type f -print0 | sort -z | xargs -0 shasum; done > "$1" 2>/dev/null; }
manifest "$T/conf-before.txt"
cleanup() { local rc=$?
  for n in att-claude att-kiro att-codex att-opencode; do "$FLEET" stop "$n" >/dev/null 2>&1; done
  kill_own_tmux "$FLEET_TMUX_SOCKET" || rc=1  # #305: a refused kill fails the test, never leaks silently
  reap_run_procs "$T"
  live_home_end || rc=1  # #309: the real homes are unchanged, else the test fails
  [ -n "${ACP_KEEP:-}" ] || rm -rf "${T:?}"; echo "T=$T"; exit "$rc"
}
trap cleanup EXIT
FAILS=0
t() { local label=$1; shift; if "$@" >/dev/null 2>&1; then echo "PASS $label"; else echo "FAIL $label"; FAILS=$((FAILS+1)); return 1; fi; }
tmx() { tmux -L "$FLEET_TMUX_SOCKET" "$@"; }
pane_has() { local i; for i in $(seq $(( ${3:-15} * 2 ))); do
    tmx capture-pane -p -J -S - -t "$1" 2>/dev/null | grep -qF -- "$2" && return 0; sleep 0.5; done; return 1; }
type_in() { tmx send-keys -t "$1" -l -- "$2"; tmx send-keys -t "$1" Enter; }
agent_said() { # name text secs: the agent's joined reply text (agent_message_chunk) holds text
  local i; for i in $(seq $(( $3 * 2 ))); do
    python3 -c '
import json, sys
t = ""
for l in open(sys.argv[1]):
    r = json.loads(l)
    if r.get("dir") != "<": continue
    u = ((r.get("msg") or {}).get("params") or {}).get("update") or {}
    if u.get("sessionUpdate") == "agent_message_chunk":
        t += (u.get("content") or {}).get("text") or ""
sys.exit(0 if sys.argv[2] in t else 1)' "$A/$1.frames.jsonl" "$2" 2>/dev/null && return 0; sleep 0.5; done; return 1; }
prompt_from() { python3 - "$A/$1.frames.jsonl" "$2" "$3" <<'EOF'
import json, sys
for l in open(sys.argv[1]):
    r = json.loads(l); m = r.get("msg") or {}
    if r.get("dir") == ">" and m.get("method") == "session/prompt" and r.get("from") == sys.argv[3] \
            and any(sys.argv[2] in (b.get("text") or "") for b in m["params"]["prompt"]):
        sys.exit(0)
sys.exit(1)
EOF
}
interleaved() { python3 - "$A/$1.frames.jsonl" <<'EOF'
import json, sys
open_, bad = None, 0
for l in open(sys.argv[1]):
    r = json.loads(l); m = r.get("msg") or {}
    if r.get("dir") == ">" and m.get("method") == "session/prompt":
        bad += open_ is not None; open_ = m["id"]
    elif r.get("dir") == "<" and open_ is not None and m.get("id") == open_ and "method" not in m:
        open_ = None
sys.exit(1 if bad else 0)
EOF
}
retry() { local n=$1 i; shift; for i in $(seq $(( n * 2 ))); do "$@" && return 0; sleep 0.5; done; return 1; }  # secs cmd...
tmx new-session -d -s attlive -n keep
printf '%s\n' 'Reply with exactly the word READY and nothing else.' > "$T/first.txt"

live_cli() { # cli: launch, attach, type, check pane + frame log
  local c=$1 n=att-$1 out rc P word
  out=$("$FLEET" launch --no-proof --cli "$c" --dir "$W" --transport acp "$n" prompt "$T/first.txt" 2>&1); rc=$?
  if [ "$rc" != 0 ]; then
    if printf '%s' "$out" | grep -qE "no ACP agent|not found|has no ACP"; then echo "SKIP $c: the kit cannot launch it over ACP here: $(printf '%s' "$out" | tail -1)"; return; fi
    echo "FAIL $c: launch --transport acp"; printf '%s\n' "$out" | tail -5 >&2; FAILS=$((FAILS+1)); return
  fi
  echo "PASS $c: launch --transport acp $n"
  t "$c: the launch prompt answered READY" agent_said "$n" READY 240
  out=$("$FLEET" acp attach "$n" 2>&1)
  P=$(printf '%s' "$out" | sed -n 's/.*pane=\(%[0-9]*\).*/\1/p')
  t "$c: fleet acp attach $n opened a pane ($P)" pane_has "$P" "attached to $n as mirror:$P" 20 || { printf '%s\n' "$out" >&2; return; }
  word=ATTACH-$(printf '%s' "$c" | tr a-z A-Z)-$$
  type_in "$P" "Reply with exactly the word $word and nothing else."
  t "$c: the typed line ran as session/prompt from mirror:$P (frame log)" retry 20 prompt_from "$n" "$word" "mirror:$P"
  t "$c: the reply $word is in the frame log (agent_message_chunk)" agent_said "$n" "$word" 240
  t "$c: the reply shows in the pane after the typed prompt" pane_has "$P" "$word" 30
  t "$c: the turn end shows in the pane" pane_has "$P" "· turn ended [mirror:$P]:" 60
  if [ "$c" = opencode ]; then
    out=$("$FLEET" acp attach "$n" --from pane-two 2>&1); local P2; P2=$(printf '%s' "$out" | sed -n 's/.*pane=\(%[0-9]*\).*/\1/p')
    pane_has "$P2" "attached to $n as pane-two" 20 >/dev/null
    type_in "$P" "Reply with exactly the word FIRST-$$ and nothing else."
    type_in "$P2" "Reply with exactly the word SECOND-$$ and nothing else."
    t "$c: two panes: both replies in the frame log" agent_said "$n" "SECOND-$$" 240
    agent_said "$n" "FIRST-$$" 60 >/dev/null
    t "$c: two panes: both panes saw both replies" bash -c 'for p in "$2" "$3"; do s=$(tmux -L "$1" capture-pane -p -J -S - -t "$p"); for w in "FIRST-$4" "SECOND-$4"; do printf "%s" "$s" | grep -qF "» [" || exit 1; printf "%s" "$s" | grep -c -- "$w" | grep -qv "^[01]$" || exit 1; done; done' _ "$FLEET_TMUX_SOCKET" "$P" "$P2" "$$"
    t "$c: two panes: no prompt sent while another was out" interleaved "$n"
  fi
  "$FLEET" stop "$n" >/dev/null 2>&1
  t "$c: stopping the lane ends the mirror" pane_has "$P" "host closed the stream" 20
}

for c in ${ATTACH_LIVE_CLIS:-claude kiro codex opencode}; do
  case $c in
    claude) CB=${FLEET_CLAUDE_BIN:-$(command -v claude || true)}; AB=${FLEET_CLAUDE_ACP_BIN:-$(command -v claude-agent-acp || true)}
      [ -n "$CB" ] && [ -n "$AB" ] || { echo "SKIP claude: needs claude and claude-agent-acp (FLEET_CLAUDE_ACP_BIN)"; continue; }
      # #309: scratch claude home (never inside $(...): its exports would be lost); skip with the printed reason
      if ! live_home_claude "$T/claude-home" "$W" > "$T/live-home.out"; then echo "SKIP claude: $(cat "$T/live-home.out")"; continue; fi
      FLEET_CLAUDE_BIN=$CB FLEET_CLAUDE_ACP_BIN=$AB live_cli claude ;;
    kiro) KB=${FLEET_KIRO_BIN:-$(command -v kiro-cli || true)}
      [ -n "$KB" ] || { echo "SKIP kiro: no kiro-cli"; continue; }
      env -u KIRO_API_KEY "$KB" whoami >/dev/null 2>&1 || { echo "SKIP kiro: kiro-cli is not logged in"; continue; }
      mkdir -p "$T/src-kiro"; KIRO_HOME=$T/src-kiro FLEET_KIRO_BIN=$KB live_cli kiro ;;
    codex) XB=$(command -v codex || true); AB=${FLEET_CODEX_ACP_BIN:-$(command -v codex-acp || true)}
      [ -n "$XB" ] && [ -n "$AB" ] && [ -f "$HOME/.codex/auth.json" ] || { echo "SKIP codex: needs codex, codex-acp (FLEET_CODEX_ACP_BIN) and a codex login"; continue; }
      # #309: a COPY of auth.json in the scratch CODEX_HOME (live_home_codex exports CODEX_HOME)
      if ! live_home_codex "$T/cxhome" > "$T/live-home.out"; then echo "SKIP codex: $(cat "$T/live-home.out")"; continue; fi
      FLEET_CODEX_ACP_BIN=$AB live_cli codex ;;
    opencode) OB=${FLEET_OPENCODE_BIN:-$(command -v opencode || true)}
      [ -n "$OB" ] || { echo "SKIP opencode: no opencode"; continue; }
      FLEET_OPENCODE_BIN=$OB XDG_DATA_HOME=$T/xdg-data XDG_STATE_HOME=$T/xdg-state live_cli opencode ;;
  esac
done
manifest "$T/conf-after.txt"; t "the human's codex, kiro and opencode config files unchanged" cmp -s "$T/conf-before.txt" "$T/conf-after.txt"
echo "== $FAILS failure(s)"
[ "$FAILS" = 0 ]

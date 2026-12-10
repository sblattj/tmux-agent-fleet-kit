#!/usr/bin/env bash
# Tests for issue #590: OUTBOX never asks for send, drop or an edit in its own pane, points a send or a drop typed
# there to DECIDE in one line, stops after a guard deny, and says who records a sent result. Checked on the role text
# each CLI actually runs on: claude (roles/outbox.md, passed per launch), codex (the profile's developer_instructions),
# and kiro, agy and opencode as their real installer functions write them (read back by lib/fleet_role_text.py).
# Also: `fleet outbox ll` no longer ends with a "send, drop or edit" prompt, `fleet outbox drop-ask --pane` opens a
# DECIDE call that says the human typed the drop in OUTBOX's pane, and `fleet doctor install` flags a live desk that
# runs on role text older than the kit's roles/<role>.md (fix: fleet desks restart DESK).
# Temp HOME, FLEET_STATE, config and tmux socket. OUTBOX_PANE_KIT: run against an older tree for a red run. Exit 1 on any FAIL.
set -u
HERE=$(cd "$(dirname "$0")" && pwd -P)
KIT=${OUTBOX_PANE_KIT:-$(cd "$HERE/.." && pwd -P)}
T=$(mktemp -d "${TMPDIR:-/tmp}/obpane.XXXXXX"); T=$(cd "$T" && pwd -P)
SOCK=obpane-$$
export FLEET_TMUX_SOCKET=$SOCK FLEET_TMUX_SESSION=obpane TMUX_TMPDIR=$T/tmux
export HOME=$T/home FLEET_STATE=$T/state XDG_CONFIG_HOME=$T/config XDG_DATA_HOME=$T/data FLEET_CONFIG_DIR=$T/config/fleet
export CODEX_HOME=$T/codex KIRO_HOME=$T/kiro FLEET_AGY_HOME=$T/agy FLEET_SIDE_WATCH_SPAWN=0 FLEET_OUTBOX_CONFIG=$T/none.json
unset FLEET_ROLE FLEET_NAME TMUX TMUX_PANE FLEET_BIN FLEET_ROLES_FILE FLEET_COST_MODE FLEET_DECIDE FLEET_ROUTE XDG_STATE_HOME
mkdir -p "$HOME" "$FLEET_STATE/launch" "$FLEET_CONFIG_DIR" "$TMUX_TMPDIR" "$CODEX_HOME" "$KIRO_HOME/agents" \
  "$FLEET_AGY_HOME/config/agents" "$XDG_CONFIG_HOME/opencode"
. "$HERE/reap_run_procs.sh"
cleanup() {
  local rc=$?
  kill_own_tmux "$SOCK" || rc=1
  reap_run_procs "$T"; rm -rf "${T:?}"
  exit "$rc"
}
trap cleanup EXIT

FAILS=0
t() { local label=$1; shift; if "$@" >/dev/null 2>&1; then echo "PASS $label"; else echo "FAIL $label"; FAILS=$((FAILS+1)); return 1; fi; }
has() { printf '%s' "$1" | grep -qF -- "$2"; }
hasnt() { ! printf '%s' "$1" | grep -qiE -- "$2"; }
asks() { printf '%s\n' "$1" | grep -iE -- "$ASKS" | grep -viqE "never|n't|not "; }  # a rule line that asks (a never-rule doesn't)

ctl=$(FAILS=0; t "inner" false; echo "inner_fails=$FAILS")
t "control: a failing check prints FAIL and counts it" bash -c 'printf "%s" "$1" | grep -q "^FAIL inner" && printf "%s" "$1" | grep -q "inner_fails=1"' _ "$ctl"

# ---- the role text each CLI runs on
( . "$KIT/install/common.sh"
  fc_install_codex_roles; fc_install_kiro_roles "$KIRO_HOME/agents"; fc_install_agy_roles "$FLEET_AGY_HOME/config/agents"
  fc_install_opencode_roles "$XDG_CONFIG_HOME/opencode/opencode.json" ) > "$T/install.log" 2>&1
cp "$KIT/roles/outbox.md" "$T/text.claude"
for cli in codex kiro agy opencode; do
  python3 "$KIT/lib/fleet_role_text.py" "$cli" outbox > "$T/raw.$cli" 2> "$T/err.$cli"
  t "$cli: its role install holds OUTBOX's role text" test -s "$T/raw.$cli"
  tail -n +2 "$T/raw.$cli" > "$T/text.$cli"
done

# A rule line that asks the human to type send, drop or an edit in OUTBOX's own pane (the bug), in any wording seen.
ASKS='(type|answer|reply|say) .{0,20}(send|drop|edit)[^.]{0,40}(here|in (this|your|my|the outbox|outbox.s) pane)|walk them one by one'
t "control: the pane-ask check catches 'type send N here to approve'" asks "- Show the draft, then type send 3 here to approve it."
t "control: the pane-ask check catches the old ll footer" asks "1 unsent; walk them one by one: send, drop or edit"
t "control: the pane-ask check passes the never-ask rule" bash -c "$(declare -f asks); ASKS='$ASKS'; ! asks \"\$1\"" _ "- Never ask the human to type \`send\`, \`drop\` or an edit in your pane."

for cli in claude codex kiro agy opencode; do
  x=$(cat "$T/text.$cli")
  # (a) never asks in its own pane, and hands DECIDE the id
  t "$cli (a): no rule asks the human to type send, drop or an edit in OUTBOX's pane" bash -c "$(declare -f asks); ASKS='$ASKS'; ! asks \"\$1\"" _ "$x"
  t "$cli (a): never ask the human to type send, drop or an edit in your pane" has "$x" 'Never ask the human to type `send`, `drop` or an edit in your pane'
  t "$cli (a): hand DECIDE the draft id; the card shows in DECIDE" has "$x" "the card shows in DECIDE, never in your pane"
  # (b) an approval typed in the pane: one line, nothing run
  t "$cli (b): a send typed in the pane gets one line: approve in DECIDE: send N on the card" has "$x" '`approve in DECIDE: send N on the card`'
  t "$cli (b): and nothing is run for it" has "$x" "and run nothing for it"
  # (f) a drop typed in the pane goes to DECIDE too
  t "$cli (f): a drop typed in the pane becomes a DECIDE call (drop-ask --pane)" has "$x" 'fleet outbox drop-ask ID --pane --reason'
  t "$cli (f): the drop runs only on the human's answer relayed from DECIDE" has "$x" 'on the human'"'"'s `a` there, run `fleet outbox drop ID'
  t "$cli (f): never fleet outbox drop on a word typed in your pane" has "$x" 'never run `fleet outbox drop` on a word typed in your pane'
  # (c) after a guard deny: stop, no hunting for a way around
  t "$cli (c): after a guard deny, stop and report" has "$x" "When the guard denies a command, stop"
  t "$cli (c): never read guard or config files for another route" has "$x" "never read the guard, role or config files looking for another route"
  # (e) who records the sent result
  t "$cli (e): fleet outbox send records the sent result itself" has "$x" '`fleet outbox send` records the sent result itself'
  t "$cli (e): DECIDE records sent NUMBER for a copied or unclear draft" has "$x" 'DECIDE records the human'"'"'s `sent NUMBER`'
done

# ---- fleet outbox ll ends with no "send, drop or edit" prompt for OUTBOX's pane
printf 'note for the chat\n' > "$T/m1.txt"
"$KIT/bin/fleet" outbox add m1 --app teams --chat chat-m1 --text-file "$T/m1.txt" > "$T/add.out" 2>&1
ll=$("$KIT/bin/fleet" outbox ll 2>&1)
t "ll: lists the draft (the check reads real output)" has "$ll" "m1"
t "ll: no 'walk them one by one: send, drop or edit' prompt" hasnt "$ll" "send, drop or edit"
t "ll: the footer points to DECIDE" has "$ll" "approved or dropped in DECIDE"

# ---- drop-ask --pane is OUTBOX's own: another lane (or --from) can't tell the human they typed a drop
n0=$(wc -l < "$FLEET_STATE/decisions.jsonl" 2>/dev/null || echo 0)
out=$(FLEET_NAME=worker1 "$KIT/bin/fleet" outbox drop-ask m1 --pane --reason x 2>&1); rc=$?
t "drop-ask --pane from another lane: refused" test "$rc" != 0
t "drop-ask --pane from another lane: says it is OUTBOX's own" has "$out" "only the OUTBOX desk"
out=$(FLEET_NAME=worker1 "$KIT/bin/fleet" outbox drop-ask m1 --pane --from OUTBOX --reason x 2>&1); rc=$?
t "drop-ask --pane --from OUTBOX by another lane: refused" test "$rc" != 0
n1=$(wc -l < "$FLEET_STATE/decisions.jsonl" 2>/dev/null || echo 0)
t "drop-ask --pane refused: no call opened" test "$n0" = "$n1"

# ---- drop-ask --pane: the call says the human typed it in OUTBOX's pane, not an owner re-check
out=$(FLEET_NAME=OUTBOX "$KIT/bin/fleet" outbox drop-ask m1 --pane --reason "the human typed drop 1 in the OUTBOX pane" 2>&1); rc=$?
t "drop-ask --pane: accepted (exit 0)" test "$rc" = 0
q=$(jq -r 'select(.question|startswith("Drop OUTBOX draft m1")) | .question' "$FLEET_STATE/decisions.jsonl" 2>/dev/null | tail -1)
t "drop-ask --pane: DECIDE has the drop call for m1" test -n "$q"
t "drop-ask --pane: the call says the human typed drop in OUTBOX's pane" has "$q" "The human typed drop in OUTBOX's pane"
t "drop-ask --pane: it does not claim an owner re-check" hasnt "$q" "re-checked it after"
state=$("$KIT/bin/fleet" outbox show m1 2>&1)
t "drop-ask --pane: the draft is not dropped by the ask itself" hasnt "$state" "state: *dropped"

# ---- fleet doctor install flags a live desk on role text older than the kit's
desk_row() { # name role cli -> roster row
  jq -n --arg n "$1" --arg r "$2" --arg c "$3" '{name:$n,role:$r,cli:$c,mode:"desk",status:"live",pid:1,at:"2026-01-01T00:00:00Z"}'
}
jq -n --argjson a "$(desk_row OUTBOX outbox claude)" --argjson b "$(desk_row DECIDE decide claude)" \
  --argjson c "$(desk_row INBOX inbox claude)" --argjson d "$(desk_row XCODEX outbox codex)" \
  --argjson e "$(desk_row XKIRO auth kiro)" '{OUTBOX:$a, DECIDE:$b, INBOX:$c, XCODEX:$d, XKIRO:$e}' > "$FLEET_STATE/roster.json"
# non-claude desks: codex's role install is current; kiro's auth agent holds an older kit's text
printf 'exec codex -p fleet-outbox\n' > "$FLEET_STATE/launch/XCODEX.sh"
printf 'exec kiro-cli chat --agent fleet-auth\n' > "$FLEET_STATE/launch/XKIRO.sh"
jq '.prompt = "# Role: auth (an older kit)\n"' "$KIRO_HOME/agents/fleet-auth.json" > "$T/k.json" && mv "$T/k.json" "$KIRO_HOME/agents/fleet-auth.json"
for d in OUTBOX:outbox DECIDE:decide; do
  printf 'exec claude --settings x --append-system-prompt-file %q\n' "$KIT/roles/${d#*:}.md" > "$FLEET_STATE/launch/${d%%:*}.sh"
done
touch -t 200001010000 "$FLEET_STATE/launch/OUTBOX.sh"  # launched before the kit's roles/outbox.md changed
touch "$FLEET_STATE/launch/DECIDE.sh"                  # launched after
# INBOX: rules scope lanes, a role prompt snapshot from an older kit
printf '# Role: inbox (an older kit)\n' > "$FLEET_STATE/launch/INBOX.role.md"
printf 'exec claude --append-system-prompt-file %q\n' "$FLEET_STATE/launch/INBOX.role.md" > "$FLEET_STATE/launch/INBOX.sh"
perl -e 'alarm 60; exec @ARGV' "$KIT/bin/fleet" doctor install --json > "$T/doc.json" 2> "$T/doc.err"
dv() { jq -r --arg n "$1" '[.items[] | select(.kind == "desk-role" and .name == $n) | .verdict] | join(",")' "$T/doc.json"; }
df() { jq -r --arg n "$1" '[.items[] | select(.kind == "desk-role" and .name == $n) | .fix // ""] | join(",")' "$T/doc.json"; }
t "doctor: the output is JSON" jq -e '.items|type=="array"' "$T/doc.json"
t "doctor: OUTBOX launched before roles/outbox.md changed is stale" test "$(dv OUTBOX)" = stale
t "doctor: its fix is fleet desks restart OUTBOX" test "$(df OUTBOX)" = "fleet desks restart OUTBOX"
t "doctor: INBOX on an older role prompt snapshot is stale" test "$(dv INBOX)" = stale
t "control: DECIDE launched after its role text is ok" test "$(dv DECIDE)" = ok
t "control: a codex desk whose role install is current is ok" test "$(dv XCODEX)" = ok
t "doctor: a kiro desk whose role install holds older text is stale" test "$(dv XKIRO)" = stale
t "doctor: its fix reruns the kiro installer, then restarts the desk" test "$(df XKIRO)" = "install/kiro.sh, then fleet desks restart XKIRO"
t "doctor: each stale desk is a finding (ok is false)" jq -e '.ok == false and ([.items[] | select(.kind == "desk-role" and .finding)] | length == 3)' "$T/doc.json"

echo "outbox pane approve: $FAILS failure(s)"
[ "$FAILS" = 0 ]

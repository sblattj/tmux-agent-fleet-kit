#!/usr/bin/env bash
# Issue #599: `fleet doctor install` and `fleet outbox switches` read `whosaid --version` once and compare it with the
# minimum the box's outbox.json needs: 1.64.0 for send --approval-file, 1.65.0 for drafts stage-file or send
# --snapshot, 1.66.0 for adapter.posted, 1.68.0 for adapter.arrived (#634), 1.77.0 for replies.teams.find (#948). A stub whosaid (first on PATH) prints STUB_VERSION and counts its calls.
# Scratch HOME, config dir, state and tmux socket name; never reads the host's outbox.json or whosaid.
# WHOSAID_TEST_KIT runs it against an older tree for a red run. One PASS/FAIL line per assertion; exit 1 on any FAIL.
set -u
HERE=$(cd "$(dirname "$0")" && pwd -P)
KIT=${WHOSAID_TEST_KIT:-$HERE/..}
FLEET=$KIT/bin/fleet
T=$(mktemp -d "${TMPDIR:-/tmp}/whosaid-ver.XXXXXX")
trap 'rm -rf "${T:?}"' EXIT
command -v jq >/dev/null 2>&1 || { echo "FAIL jq is required for this test"; exit 1; }
FAILS=0
eq() { if [ "$2" = "$3" ]; then echo "PASS $1"; else echo "FAIL $1 (expected '$2', got '$3')"; FAILS=$((FAILS+1)); fi; }
has() { if printf '%s' "$2" | grep -qF -- "$3"; then echo "PASS $1"; else echo "FAIL $1 (no '$3' in: $2)"; FAILS=$((FAILS+1)); fi; }
hasnot() { if printf '%s' "$2" | grep -qF -- "$3"; then echo "FAIL $1 ('$3' in: $2)"; FAILS=$((FAILS+1)); else echo "PASS $1"; fi; }

export HOME=$T/home XDG_CONFIG_HOME=$T/home/.config FLEET_CONFIG_DIR=$T/config FLEET_STATE=$T/state
export FLEET_PREFIX=$T/home/.local FLEET_AGY_HOME=$T/home/.gemini FLEET_AGY_BIN=/nonexistent FLEET_CLAUDE_HOME=$T/claude
export FLEET_TMUX_SOCKET=whosaid-ver-test-none-$$ FLEET_CLIS=claude
unset FLEET_OUTBOX_CONFIG FLEET_DESK_GOAL FLEET_ROLE FLEET_NAME TMUX FLEET_WHOSAID_VERSION_TIMEOUT FLEET_ROLES_FILE
mkdir -p "$HOME/.claude" "$FLEET_CONFIG_DIR" "$FLEET_STATE" "$T/stub"
CFG=$FLEET_CONFIG_DIR/outbox.json
CALLS=$T/calls

cat > "$T/stub/whosaid" <<'EOS'
#!/usr/bin/env bash
# stub whosaid: --version prints STUB_VERSION (garbage: no version; sleep: hangs); anything else exits 2
[ "${1:-}" = --version ] || exit 2
echo x >> "$STUB_CALLS"
case "$STUB_VERSION" in
  garbage) echo "whosaid dev build"; exit 0 ;;
  sleep) sleep 20; exit 0 ;;
esac
echo "whosaid $STUB_VERSION (git v$STUB_VERSION)"
EOS
chmod +x "$T/stub/whosaid"
export PATH="$T/stub:$PATH" STUB_CALLS=$CALLS
eq "the only whosaid on PATH is the stub" "$T/stub/whosaid" "$(command -v whosaid)"

doc() { : > "$CALLS"; perl -e 'alarm 90; exec @ARGV' "$FLEET" doctor install --json > "$T/doc.json" 2> "$T/doc.err"; }
W() { jq -r --arg f "$1" '[.items[] | select(.kind == "whosaid") | (.[$f] | if . == null then "" else tostring end)] | join(",")' "$T/doc.json" 2>/dev/null; }
sw() { : > "$CALLS"; "$FLEET" outbox switches "$@" 2>&1; }
calls() { wc -l < "$CALLS" | tr -d ' '; }

EX=$KIT/docs/outbox.example.json
LEDGER=$KIT/docs/outbox.whosaid-ledger.example.json
[ -f "$EX" ] || EX=$HERE/../docs/outbox.example.json
[ -f "$LEDGER" ] || LEDGER=$HERE/../docs/outbox.whosaid-ledger.example.json
# name | the config | the version it needs
jq '.send.enabled=true | .switches.teams=true' "$EX" > "$T/whosaid.json"
jq '.send.enabled=true | .switches.teams=true' "$LEDGER" > "$T/ledger.json"
jq '.send.enabled=true | .switches.teams=true | del(.adapter.arrived)' "$EX" > "$T/whosaid-noarrived.json"
jq '.send.enabled=true | .switches.teams=true | del(.adapter.arrived)' "$LEDGER" > "$T/ledger-noarrived.json"
jq '.send.enabled=true | .switches.teams=true | del(.adapter.posted, .adapter.arrived)' "$EX" > "$T/whosaid-noposted.json"
jq '.send.enabled=true | .switches.teams=true | del(.adapter.posted, .adapter.arrived)' "$LEDGER" > "$T/ledger-noposted.json"
for row in "whosaid 1.68.0" "ledger 1.68.0" "whosaid-noarrived 1.66.0" "ledger-noarrived 1.66.0" "whosaid-noposted 1.64.0" \
           "ledger-noposted 1.65.0"; do
  set -- $row; name=$1; need=$2
  cp "$T/$name.json" "$CFG"
  for have in 1.63.0 1.64.0 1.65.0 1.66.0 1.67.0 1.68.0; do
    export STUB_VERSION=$have
    want=ok; finding=false
    if [ "$(printf '%s\n%s\n' "$have" "$need" | sort -t. -k1,1n -k2,2n -k3,3n | head -1)" != "$need" ]; then
      want=stale; finding=true
    fi
    doc
    eq "doctor, $name config, whosaid $have: verdict $want" "$want" "$(W verdict)"
    eq "doctor, $name config, whosaid $have: finding $finding" "$finding" "$(W finding)"
    eq "doctor, $name config, whosaid $have: whosaid --version ran once" 1 "$(calls)"
    out=$(sw)
    eq "switches, $name config, whosaid $have: teams way stays send" send \
      "$(printf '%s\n' "$out" | awk '$1 == "teams" {print $5}')"
    eq "switches, $name config, whosaid $have: whosaid --version ran once" 1 "$(calls)"
    if [ "$want" = stale ]; then
      has "doctor, $name config, whosaid $have: the fix names $need" "$(W fix)" "upgrade whosaid to $need or later"
      has "doctor, $name config, whosaid $have: the detail names both versions" "$(W detail)" "whosaid $have is older than $need"
      has "switches, $name config, whosaid $have: a not-ready line names $need" "$out" "whosaid   not ready: whosaid $have is older than $need"
      eq "switches --json, $name config, whosaid $have: teams.whosaid.need" "$need" \
        "$(sw --json | jq -r '.[] | select(.app == "teams") | .whosaid.need' 2>/dev/null)"
    else
      hasnot "switches, $name config, whosaid $have: no not-ready line" "$out" "not ready"
      eq "switches --json, $name config, whosaid $have: teams.whosaid.status ok" ok \
        "$(sw --json | jq -r '.[] | select(.app == "teams") | .whosaid.status' 2>/dev/null)"
    fi
  done
done
has "doctor names the setting behind 1.68.0" "$(cp "$T/whosaid.json" "$CFG"; STUB_VERSION=1.67.0 doc; W detail)" "adapter.arrived (drafts arrived)"
has "doctor names the setting behind 1.66.0" "$(cp "$T/whosaid-noarrived.json" "$CFG"; STUB_VERSION=1.65.0 doc; W detail)" "adapter.posted (drafts posted)"
has "doctor names the settings behind 1.65.0" "$(cp "$T/ledger-noposted.json" "$CFG"; STUB_VERSION=1.64.0 doc; W detail)" "send.command (drafts send --snapshot)"

# ---- issue #948: replies.teams.find runs whosaid's teams find, which came in 1.77.0
jq '.replies.teams.find=["whosaid","teams","find","--members-file","{members_file}","--json"]' "$T/whosaid.json" > "$T/find.json"
cp "$T/find.json" "$CFG"
STUB_VERSION=1.76.0 doc
eq "doctor, find config, whosaid 1.76.0: verdict stale" stale "$(W verdict)"
has "doctor, find config, whosaid 1.76.0: the detail names replies.teams.find" "$(W detail)" "replies.teams.find (teams find)"
has "doctor, find config, whosaid 1.76.0: the fix names 1.77.0" "$(W fix)" "upgrade whosaid to 1.77.0 or later"
STUB_VERSION=1.77.0 doc
eq "doctor, find config, whosaid 1.77.0: verdict ok" ok "$(W verdict)"
unset STUB_VERSION

# ---- optional, never a finding: no outbox.json, no whosaid in it, no whosaid on PATH
export STUB_VERSION=1.0.0
rm -f "$CFG"
doc
eq "no outbox.json: optional" optional "$(W verdict)"
eq "no outbox.json: whosaid --version never ran" 0 "$(calls)"
out=$(sw); hasnot "no outbox.json: switches prints no whosaid line" "$out" "whosaid  "
jq '.adapter={"format":"fleet"} | .send.command=["my-sender","{id}","{approval_file}"]' "$T/whosaid.json" > "$CFG"
doc
eq "no whosaid command in outbox.json: optional" optional "$(W verdict)"
eq "no whosaid command in outbox.json: whosaid --version never ran" 0 "$(calls)"
eq "no whosaid command: switches --json has no whosaid key" null "$(sw --json | jq -r '.[] | select(.app == "teams") | .whosaid' 2>/dev/null)"
jq '.send.command |= map(if . == "whosaid" then "/nonexistent/bin/whosaid" else . end)
    | .adapter |= with_entries(.value |= (if type == "array" then map(if . == "whosaid" then "/nonexistent/bin/whosaid" else . end) else . end))' \
  "$T/whosaid.json" > "$CFG"
doc
eq "whosaid not installed: optional" optional "$(W verdict)"
eq "whosaid not installed: not a finding" false "$(W finding)"
has "whosaid not installed: says so" "$(W detail)" "is not on PATH"

# ---- a version that can't be read is a note, never a finding
cp "$T/whosaid.json" "$CFG"
STUB_VERSION=garbage doc
eq "no version printed: hint" hint "$(W verdict)"
eq "no version printed: not a finding" false "$(W finding)"
has "no version printed: switches says it was not checked" "$(STUB_VERSION=garbage sw)" "whosaid   version not checked"
start=$(date +%s)
STUB_VERSION=sleep FLEET_WHOSAID_VERSION_TIMEOUT=1 doc
took=$(( $(date +%s) - start ))
eq "a hung whosaid: hint" hint "$(W verdict)"
has "a hung whosaid: the detail names the timeout" "$(W detail)" "did not answer within 1s"
if [ "$took" -lt 15 ]; then echo "PASS a hung whosaid does not hold doctor up (${took}s)"; else echo "FAIL a hung whosaid held doctor ${took}s"; FAILS=$((FAILS+1)); fi
printf '{"adapter": ' > "$CFG"
doc
eq "a malformed outbox.json: hint, not a finding" "hint false" "$(W verdict) $(W finding)"

# ---- FLEET_OUTBOX_CONFIG wins over the config dir, as for fleet outbox itself
rm -f "$CFG"
cp "$T/whosaid.json" "$T/elsewhere.json"
FLEET_OUTBOX_CONFIG=$T/elsewhere.json STUB_VERSION=1.63.0 doc
eq "FLEET_OUTBOX_CONFIG: doctor reads that file" stale "$(W verdict)"

# ---- a bad FLEET_WHOSAID_VERSION_TIMEOUT falls back to 5 seconds and never breaks an outbox command
cp "$T/whosaid.json" "$CFG"
out=$(FLEET_WHOSAID_VERSION_TIMEOUT=abc STUB_VERSION=1.63.0 sw)
has "a bad timeout value: switches still checks the version" "$out" "whosaid   not ready: whosaid 1.63.0 is older than 1.68.0"
hasnot "a bad timeout value: no traceback" "$out" "Traceback"

echo "whosaid version: $FAILS failure(s)"
[ "$FAILS" -eq 0 ]

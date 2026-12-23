#!/usr/bin/env bash
# Issues #1049 and #1050: a desk whose Claude Code sits on its first-start or sign-in screen never got its first prompt.
# The launch says so at once instead of waiting out its proof time, fleet ls, desks status and the doctor call such a
# desk stuck, and `fleet desks up` names it, then starts it again once Claude Code is signed in. Private tmux server,
# throwaway HOME and FLEET_STATE, one fake claude whose screen and sign-in state come from two files.
# FIRST_START_TEST_KIT: run against another checkout (v1.0.45 for the red run). Exit 1 on any FAIL.
set -u
HERE=$(cd "$(dirname "$0")" && pwd -P)
for v in $(env | sed -n 's/^\(FLEET_[A-Za-z0-9_]*\)=.*/\1/p'); do unset "$v"; done
. "$HERE/no_host_roles.sh"
unset TMUX CLAUDE_CONFIG_DIR CODEX_HOME KIRO_HOME XDG_CONFIG_HOME XDG_DATA_HOME XDG_STATE_HOME
KIT=${FIRST_START_TEST_KIT:-$HERE/..}; KIT=$(cd "$KIT" && pwd -P)
FLEET=$KIT/bin/fleet
T=$(mktemp -d "${TMPDIR:-/tmp}/fsstest.XXXXXX"); T=$(cd "$T" && pwd -P)
export HOME=$T/home FLEET_STATE=$T/state FLEET_CONFIG_DIR=$T/config
export FLEET_TMUX_SOCKET=fsstest-$$ FLEET_TMUX_SESSION=fss
export FLEET_SIDE_WATCH_SPAWN=0 FLEET_CDP_URL=http://127.0.0.1:1 CDP_ARTIFACT_DIR=$T/cdp FLEET_STOP_WAIT=1 FLEET_UI_PAGES=off
export FLEET_CLAUDE_BIN=$T/bin/claude
W=$T/work
mkdir -p "$HOME/.claude/projects" "$FLEET_STATE" "$FLEET_CONFIG_DIR" "$W" "$T/bin"
. "$HERE/reap_run_procs.sh"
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
not() { ! "$@"; }
eq() { if [ "$2" = "$3" ]; then echo "PASS $1"; else echo "FAIL $1 (expected '$2', got '$3')"; FAILS=$((FAILS+1)); fi; }
has() { printf '%s' "$1" | grep -qF -- "$2"; }
hasi() { printf '%s' "$1" | grep -qiE -- "$2"; }
show() { printf '%s\n' "$1" | sed 's/^/    /'; }

# The fake claude. $T/screen picks what a session shows: firststart, signin, quote (a sentence that only mentions the
# screens), blank, or work, which submits the first prompt (the transcript appears). $T/auth-rc is what
# `claude auth status` exits with; `hang` makes it hang. Python, since macOS hides the environment of /bin/bash.
cat > "$T/bin/claude" <<EOS
#!/usr/bin/env python3
import os, sys, time
T, a = "$T", sys.argv[1:]
EOS
cat >> "$T/bin/claude" <<'EOS'
if a[:2] == ["auth", "status"]:
    with open(T + "/auth.log", "a") as f:
        f.write("auth status\n")
    rc = open(T + "/auth-rc").read().strip()
    if rc == "late":
        os.rename(T + "/delayed", open(T + "/destination").read().strip())
        rc = "0"
    if rc == "hang":
        time.sleep(300)
    if rc == "old":  # a claude with no `auth status`
        sys.exit("error: SECRET-ACCOUNT-LINE")
    print('{"loggedIn": %s, "email": "SECRET-ACCOUNT-LINE"}' % ("true" if rc == "0" else "false"))
    sys.exit(int(rc))
if "-n" not in a:
    sys.exit(0)
name, screen = a[a.index("-n") + 1], open(T + "/screen").read().strip()
if screen == "firststart":  # as 2.1.354 draws it in a 60 column pane
    print("Welcome to Claude Code v2.1.354\n\n Let's get started.\n\n Choose the text style that looks best with your terminal\n"
          " To change this later, run /theme\n\n \u276f \u2714 Auto (match terminal)\n     Dark mode\n     Light mode\n")
elif screen in ("signin", "history"):  # history: a working resumed session whose old lines hold that screen
    print(" Claude Code can be used with your Claude subscription or\n billed based on API usage through your Console account.\n\n"
          " Select login method:\n\n \u276f 1. Claude account with subscription \u00b7 Individual, Team,\n      or Enterprise\n\n"
          "   2. Anthropic Console account \u00b7 API usage billing\n\n   3. 3rd-party platform \u00b7 Bedrock, Microsoft Foundry,\n      Google Vertex AI\n")
elif screen == "quote":
    print("the docs say Choose the text style that looks best, then Select login method: and Claude account with subscription")
if screen in ("work", "history") and "--resume" in a:  # a resumed session registers itself
    d = os.path.join(os.environ["HOME"], ".claude", "sessions")
    os.makedirs(d, exist_ok=True)
    with open(os.path.join(d, "%d.json" % os.getpid()), "w") as f:
        f.write('{"pid": %d}' % os.getpid())
elif screen in ("work", "history"):
    sid = a[a.index("--session-id") + 1]
    d = os.path.join(os.environ.get("CLAUDE_CONFIG_DIR") or os.path.join(os.environ["HOME"], ".claude"), "projects", "stub")
    os.makedirs(d, exist_ok=True)
    with open(os.path.join(d, sid + ".jsonl"), "w") as f:
        f.write('{"type":"user"}\n')
    print("> ")
sys.stdout.flush()
time.sleep(600)
EOS
chmod +x "$T/bin/claude"
screen() { echo "$1" > "$T/screen"; }
auth() { echo "$1" > "$T/auth-rc"; : > "$T/auth.log"; }
R=$FLEET_STATE/roster.json
row() { jq -r --arg n "$1" --arg f "$2" '.[$n][$f] // ""' "$R" 2>/dev/null; }
pane() { row "$1" pane; }
live() { local p; p=$(pane "$1"); [ -n "$p" ] && tm list-panes -a -F '#{pane_id} #{pane_dead}' 2>/dev/null | grep -qx "$p 0"; }
up() { local pt=$1; shift; out=$(FLEET_PROOF_TIMEOUT=$pt "$FLEET" desks up --cli claude --dir "$W" "$@" 2>&1); rc=$?; }
ls_line() { "$FLEET" ls 2>/dev/null | grep "^$1 "; }
status_line() { "$FLEET" desks status 2>/dev/null | grep "^$1 "; }
doctor() { "$FLEET" doctor install --json 2>/dev/null; }
desk_start() { jq -r --arg n "$1" '[.items[]? | select(.kind == "desk-start" and .name == $n) | .verdict] | join(",")' <<< "$2"; }
drop() { "$FLEET" stop "$1" >/dev/null 2>&1; }

# ---- #1049: a launch on either screen ends at once, names it, and leaves nothing half started
cat > "$FLEET_CONFIG_DIR/mcp.json" <<'EOF'
{"servers":{"stub":{"command":"python3","env":{"FAKE_TAG":"fixture"}}},"roles":{"route":["stub"]}}
EOF
for s in firststart signin; do
  screen "$s"; auth 1
  a=$(date +%s); up 40 --only ROUTE; took=$(( $(date +%s) - a ))
  t "1049 $s: desks up fails" test "$rc" -ne 0
  t "1049 $s: it ends long before the 40 s proof time" test "$took" -lt 25 || echo "    took ${took}s"
  t "1049 $s: it names the screen" hasi "$out" "first-start|sign-in" || show "$out"
  t "1049 $s: it says to run claude and sign in" has "$out" "run claude, sign in" || show "$out"
  t "1049 $s: no half-started desk is left" not live ROUTE
  t "1049 $s: the stopped desk leaves no direct server file" test ! -e "$FLEET_STATE/launch/ROUTE.mcp.json"
  live ROUTE && drop ROUTE
done
screen quote
up 3 --only ROUTE
t "1049 control: a pane that only mentions the screens is not taken for one" has "$out" "its transcript never appeared" || show "$out"
t "1049 control: that start fails" test "$rc" -ne 0

# ---- #1050: that pane is still up, its first prompt never sent
p1=$(pane ROUTE)
t "1050 control: a pending desk has its direct server file" test -s "$FLEET_STATE/launch/ROUTE.mcp.json"
rm -f "$FLEET_CONFIG_DIR/mcp.json"
t "1050 setup: the failed start left its pane up" live ROUTE
t "1050: fleet ls says stuck" hasi "$(ls_line ROUTE)" " stuck( |$)" || show "$(ls_line ROUTE)"
t "1050: fleet ls does not say alive" not hasi "$(ls_line ROUTE)" " alive( |$)"
t "1050: desks status says stuck" has "$(status_line ROUTE)" "stuck (pane $p1)" || show "$(status_line ROUTE)"
d=$(doctor)
eq "1050: the doctor has a finding for the desk" stale "$(desk_start ROUTE "$d")"
view=$("$FLEET" desk-view --json 2>/dev/null)
t "1050: desk-view says stuck" bash -c 'printf "%s" "$1" | jq -e "[.. | objects | select(.name? == \"ROUTE\" and .state? == \"stuck\")] | length > 0"' _ "$view"

auth 1
up 40 --only ROUTE
t "1050 signed out: desks up on a rerun fails" test "$rc" -ne 0 || show "$out"
t "1050 signed out: it names the desk and its pane" has "$out" "ROUTE is stuck (pane $p1)" || show "$out"
t "1050 signed out: it does not say already live" not has "$out" "ROUTE already live"
t "1050 signed out: it gives the command to run after the sign-in" has "$out" "then: fleet desks up --cli claude --dir $W --only ROUTE" || show "$out"
t "1050 signed out: the pane is left as it is" test "$(pane ROUTE)" = "$p1"
t "1050 signed out: nothing claude printed about the account is shown" not has "$out" SECRET-ACCOUNT-LINE

auth hang
a=$(date +%s); out=$(FLEET_SIGNED_IN_TIMEOUT=2 FLEET_PROOF_TIMEOUT=40 "$FLEET" desks up --cli claude --dir "$W" --only ROUTE 2>&1); rc=$?; took=$(( $(date +%s) - a ))
t "1050 can't tell: desks up fails and leaves the pane" test "$rc:$(pane ROUTE)" = "1:$p1" || show "$out"
t "1050 can't tell: a claude that hangs is not waited for" test "$took" -lt 30

auth old; up 40 --only ROUTE
t "1050 can't tell: an error from claude is not read as signed in or out" has "$out" "can't be told" || show "$out"

auth 0; screen work
before=$(row ROUTE session_id)
out=$("$FLEET" desks up --cli claude --dir "$W" --only ROUTE --dry-run 2>&1)
t "1050 signed in: a dry run changes nothing" test "$(pane ROUTE)" = "$p1"
t "1050 signed in: a dry run says the desk would start again" has "$out" "ROUTE is stuck (pane $p1)" || show "$out"
up 40 --only ROUTE
t "1050 signed in: desks up exits 0" test "$rc" -eq 0 || show "$out"
t "1050 signed in: it says the stuck desk starts again" has "$out" "ROUTE is stuck (pane $p1)" || show "$out"
t "1050 signed in: the desk runs a new session" test "$(row ROUTE session_id)" != "$before"
t "1050 signed in: its first prompt was submitted" test -s "$HOME/.claude/projects/stub/$(row ROUTE session_id).jsonl"
eq "1050 signed in: one ROUTE pane, no second copy" 1 "$(tm list-panes -a -F '#{pane_dead} #{pane_start_command}' | grep -c '^0 .*/launch/ROUTE[.]sh')"
t "1050 signed in: fleet ls says alive" hasi "$(ls_line ROUTE)" " alive( |$)"
t "1050 signed in: desks status says live" has "$(status_line ROUTE)" "live (pane $(pane ROUTE))"
d=$(doctor)
t "1050 signed in: the doctor ran and has no finding for the desk" bash -c 'printf "%s" "$1" | jq -e ".items | length > 0" && [ "$2" != stale ]' _ "$d" "$(desk_start ROUTE "$d")"

# ---- unchanged: a running desk, a start in progress, a desk that got its prompt late, and other CLIs
auth 1
p2=$(pane ROUTE)
up 40 --only ROUTE
t "same: a rerun on a working desk exits 0" test "$rc" -eq 0 || show "$out"
t "same: it says already live" has "$out" "ROUTE already live (pane $p2)" || show "$out"
t "same: the pane is untouched" test "$(pane ROUTE)" = "$p2"
eq "same: a working desk never needs the sign-in question" 0 "$(grep -c . "$T/auth.log")"

edit() { jq --arg n ROUTE "$1" "$R" > "$T/r.json" && cat "$T/r.json" > "$R"; }  # this test's own roster
edit '.[$n].launchPending = true'
t "late: a desk whose prompt went through after the wait is alive" hasi "$(ls_line ROUTE)" " alive( |$)" || show "$(ls_line ROUTE)"
up 40 --only ROUTE
t "late: desks up leaves it alone" test "$rc:$(pane ROUTE)" = "0:$p2" || show "$out"

sid=$(row ROUTE session_id)
edit '.[$n].session_id = "00000000-0000-4000-8000-000000000000"'
t "control: with no transcript the same row is stuck in the kit under test (red on v1.0.45)" hasi "$(ls_line ROUTE)" " stuck( |$)"
edit '.[$n].cli = "codex"'
t "same: another CLI's desk with an unfinished start reads alive, as before" hasi "$(ls_line ROUTE)" " alive( |$)" || show "$(ls_line ROUTE)"
t "same: desks status calls it live" has "$(status_line ROUTE)" "live (pane $p2)"
edit '.[$n].cli = "claude"'
mkdir -p "$FLEET_STATE/move-locks"
python3 - "$FLEET_STATE/move-locks/ROUTE.lock" "$T/locked" <<'E' &
import fcntl, sys, time
f = open(sys.argv[1], "a"); fcntl.flock(f, fcntl.LOCK_EX); open(sys.argv[2], "w").close(); time.sleep(120)
E
lp=$!
for _ in $(seq 100); do [ -e "$T/locked" ] && break; sleep 0.1; done
t "starting: a desk whose launch still runs is not called stuck" hasi "$(ls_line ROUTE)" " alive( |$)" || show "$(ls_line ROUTE)"
kill "$lp" 2>/dev/null; wait "$lp" 2>/dev/null
edit ".[\$n].session_id = \"$sid\" | .[\$n].launchPending = false"

# The prompt arrives while the sign-in check is running. The stop must recheck under the lock.
transcript="$HOME/.claude/projects/stub/$sid.jsonl"
echo "$transcript" > "$T/destination"
mv "$transcript" "$T/delayed"
edit '.[$n].launchPending = true'
auth late
up 40 --only ROUTE
t "late during auth: the original desk survives" test "$rc:$(pane ROUTE)" = "0:$p2" || show "$out"
t "late during auth: the check delivered its transcript" test -f "$transcript"

# ---- a desk resumed on its own session (a new working desk first, so these cases stand alone)
drop ROUTE; auth 0; screen work; up 40 --only ROUTE; sid=$(row ROUTE session_id)
t "resume setup: a working desk has a session" test "$rc" = 0 -a -n "$sid"
drop ROUTE; auth 1; screen signin
a=$(date +%s); up 40 --resume --only ROUTE; took=$(( $(date +%s) - a ))
t "resume, signed out: desks up fails before the proof time" test "$rc" -ne 0 -a "$took" -lt 25 || echo "    rc $rc, ${took}s"
t "resume, signed out: it names the screen and leaves no pane" bash -c 'printf "%s" "$1" | grep -qF "sign-in screen in pane" && [ "$2" = no ]' _ "$out" "$(live ROUTE && echo yes || echo no)" || show "$out"
t "resume, signed out: the next command resumes the same desk" has "$out" "fleet desks up --resume --only ROUTE --cli claude --dir $(printf '%q' "$W")" || show "$out"
live ROUTE && drop ROUTE
auth 0; screen history
up 40 --resume --only ROUTE
t "resume, signed in: a session whose history quotes the sign-in screen starts as before" test "$rc" -eq 0 || show "$out"
t "resume, signed in: it is alive on its own session" bash -c '[ "$1" = "$2" ] && printf "%s" "$3" | grep -q " alive "' _ "$sid" "$(row ROUTE session_id)" "$(ls_line ROUTE)"
drop ROUTE; auth 1; screen history
up 40 --resume --only ROUTE
t "resume: the registered desk survives a quoted login screen even with the launcher signed out" test "$rc:$(row ROUTE session_id)" = "0:$sid" || show "$out"
drop ROUTE; auth 0; screen blank
up 3 --resume --only ROUTE
t "resume, stuck: fleet ls says stuck" hasi "$(ls_line ROUTE)" " stuck( |$)" || show "$(ls_line ROUTE)"
screen work; p3=$(pane ROUTE)
out=$("$FLEET" desks up --cli codex --resume --dir "$W" --only ROUTE 2>&1); rc=$?
t "resume conflict: refuses before stopping the original pane" bash -c '[ "$1" != 0 ] && [ "$2" = yes ] && printf "%s" "$3" | grep -qF "keeps its saved CLI claude"' _ "$rc" "$(live ROUTE && echo yes || echo no)" "$out" || show "$out"
up 40 --only ROUTE
t "resume, stuck: desks up starts it again on its own session" test "$rc:$(row ROUTE session_id)" = "0:$sid" || show "$out"
t "resume, stuck: in a new pane" bash -c '[ "$1" != "$2" ]' _ "$(pane ROUTE)" "$p3"

# ---- a healthy desk is never stopped: these two were called stuck by a first version of the check
edit '.[$n].launchPending = true | .[$n].pid = 1'  # a resume cut short: the row never got Claude's own pid
p4=$(pane ROUTE)
t "cut short: a working resumed desk whose row has another pid is alive" hasi "$(ls_line ROUTE)" " alive( |$)" || show "$(ls_line ROUTE)"
up 40 --only ROUTE
t "cut short: desks up leaves it alone" test "$rc:$(pane ROUTE)" = "0:$p4" || show "$out"
# A fresh prompt can quote the entire sign-in screen in a non-default config directory.
drop ROUTE; screen history
export FLEET_PRELAUNCH_HOOK="echo CLAUDE_CONFIG_DIR=$T/cfg"; up 3 --only ROUTE; unset FLEET_PRELAUNCH_HOOK
p5=$(pane ROUTE)
t "own config dir, setup: the transcript is there and the row still says pending" bash -c 'ls "$1"/cfg/projects/stub/*.jsonl && [ "$2" = true ]' _ "$T" "$(row ROUTE launchPending)"
t "own config dir: a working desk is alive" hasi "$(ls_line ROUTE)" " alive( |$)" || show "$(ls_line ROUTE)"
up 40 --only ROUTE
t "own config dir: desks up leaves it alone" test "$rc:$(pane ROUTE)" = "0:$p5" || show "$out"

# ---- a stuck Claude desk that this run puts on another CLI needs no Claude sign-in
drop ROUTE; screen blank; auth 1; up 3 --only ROUTE
out=$("$FLEET" desks up --cli codex --dir "$W" --only ROUTE --dry-run 2>&1); rc=$?
t "another CLI: the plan starts the stuck desk again on codex, no sign-in asked for" bash -c '[ "$1" = 0 ] && printf "%s" "$2" | grep -qF "It starts again on codex" && ! printf "%s" "$2" | grep -q "sign in"' _ "$rc" "$out" || show "$out"
out=$("$FLEET" desks up --cli claude --dir "$W" --only ROUTE --dry-run 2>&1); rc=$?
t "signed out, dry run: the command to run next has no --dry-run" bash -c 'printf "%s" "$1" | grep "Next: run claude" | grep -vq -- "--dry-run"' _ "$out" || show "$out"

echo
# A CLI name outside PATH resolves in the same per-user directory as a launch.
mkdir -p "$HOME/.local/bin"
ln -s "$T/bin/claude" "$HOME/.local/bin/fss-test-claude"
auth 0
FLEET_CLAUDE_BIN=fss-test-claude up 40 --dry-run --only ROUTE
t "CLI resolver: the per-user binary answers the sign-in check" has "$out" "Claude Code is signed in, so it starts again" || show "$out"

if [ "$FAILS" = 0 ]; then echo "ALL PASS"; else echo "$FAILS FAILED"; exit 1; fi

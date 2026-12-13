#!/usr/bin/env bash
# Issue #679: a desk moved to codex comes back reliably.
#   (1) a codex start whose screen still shows startup progress ("Waiting for startup") past the UI wait keeps waiting,
#       up to FLEET_CODEX_UI_MAX, and passes once it draws (red on a kit that stops at the fixed wait);
#       control: a blank screen with no progress still fails at the short wait, not at the hard bound
#   (2) a codex start that never draws fails at the hard bound, names it, and leaves its last screen on disk, scrubbed
#   (3) a desk (ROUTE, on claude) started fresh on codex with a handoff that never draws keeps its roster session id
#       (a kit without the fix leaves session_id null: nothing to resume)
#   (4) a desk on codex whose pane died and whose codex start then fails on a message's automatic reopen is retried
#       once, then comes back on its last working CLI and session (claude), and ROUTE and DECIDE each get one line
# Private tmux server, temp FLEET_STATE, FLEET_CONFIG_DIR, CODEX_HOME, FLEET_CLAUDE_HOME and HOME; stub CLIs only.
# CODEX_DESK_START_TEST_FLEET: run against an older tree for a red run. Exit 1 on any FAIL.
set -u
HERE=$(cd "$(dirname "$0")" && pwd -P)
ROOT=$(cd "$HERE/.." && pwd -P)
KIT=${CODEX_DESK_START_TEST_FLEET:-$ROOT}
FLEET=$KIT/bin/fleet
MESH=$KIT/lib/fleet_mesh.py
. "$HERE/scrub_secret_env.sh"
unset TMUX TMUX_PANE
for v in $(env | sed -n 's/^\(FLEET_[A-Za-z0-9_]*\)=.*/\1/p'); do unset "$v"; done
. "$HERE/no_host_roles.sh"

T=$(mktemp -d "${TMPDIR:-/tmp}/cxdesk.XXXXXX")
. "$HERE/reap_run_procs.sh"
export FLEET_TMUX_SOCKET=cxdesk-$$ FLEET_TMUX_SESSION=cxd
cleanup() {
  local rc=$?
  kill_own_tmux "$FLEET_TMUX_SOCKET" || rc=1
  reap_run_procs "$T"
  [ -n "${CODEX_DESK_START_KEEP:-}" ] && echo "kept $T" || rm -rf "${T:?}"
  exit "$rc"
}
trap cleanup EXIT

export HOME=$T/home FLEET_STATE=$T/state FLEET_CONFIG_DIR=$T/config CODEX_HOME=$T/codex FLEET_CLAUDE_HOME=$T/claude
export FLEET_ROLES_FILE=$T/roles.toml FLEET_SIDE_WATCH_SPAWN=0 FLEET_CDP_URL=http://127.0.0.1:1 CDP_ARTIFACT_DIR=$T/cdp
export FLEET_STOP_WAIT=0 FLEET_ACP_STOP_WAIT=1 FLEET_WAKE_QUIET=0 FLEET_BG_SESSION=cxdbg
# the proof bound (and so the old fixed UI wait, min 30 FLEET_PROOF_TIMEOUT) is 4 s; the hard bound for a start that
# still shows progress is 20 s
export FLEET_PROOF_TIMEOUT=4 FLEET_CODEX_UI_MAX=20 FLEET_REOPEN_WAIT=400
W=$T/work
mkdir -p "$HOME" "$FLEET_STATE" "$FLEET_CONFIG_DIR" "$CODEX_HOME" "$FLEET_CLAUDE_HOME/projects/slug" \
  "$FLEET_CLAUDE_HOME/sessions" "$W" "$T/bin" "$T/hand"
git -C "$W" init -q
tm() { tmux -L "$FLEET_TMUX_SOCKET" "$@"; }

FAILS=0
t() { local label=$1; shift; if "$@" >/dev/null 2>&1; then echo "PASS $label"; else echo "FAIL $label"; FAILS=$((FAILS+1)); return 1; fi; }
eq() { if [ "$2" = "$3" ]; then echo "PASS $1"; else echo "FAIL $1 (expected '$2', got '$3')"; FAILS=$((FAILS+1)); fi; }
has() { printf '%s' "$1" | grep -qF -- "$2"; }
until_ok() { local n=$1; shift; while [ "$n" -gt 0 ]; do "$@" >/dev/null 2>&1 && return 0; sleep 0.25; n=$((n-1)); done; return 1; }
R=$FLEET_STATE/roster.json
rget() { jq -r --arg n "$1" --arg f "$2" '.[$n][$f] // ""' "$R" 2>/dev/null; }
live() { local p; p=$(rget "$1" pane); [ -n "$p" ] && tm list-panes -a -F '#{pane_id} #{pane_dead}' 2>/dev/null | grep -qx "$p 0"; }
# killdesk NAME: the desk dies the way a crash leaves it: every process under its pane ends, then the pane goes
killdesk() {
  local p root all n
  p=$(rget "$1" pane); root=$(tm display -p -t "$p" '#{pane_pid}' 2>/dev/null)
  all=$root
  for n in 1 2 3 4 5; do all=$(ps -axo pid=,ppid= | awk -v s=" $all " 'index(s, " " $2 " ") || index(s, " " $1 " ") {printf "%s ", $1}'); done
  [ -z "$all" ] || kill $all 2>/dev/null
  tm kill-pane -t "$p" 2>/dev/null || true
}

ctl=$(FAILS=0; eq "inner" a b; echo "inner_fails=$FAILS")
t "control: a failing check prints FAIL and counts it" bash -c 'printf "%s" "$1" | grep -q "^FAIL inner" && printf "%s" "$1" | grep -q "inner_fails=1"' _ "$ctl"

# ---- stubs
# claude: register this pid the way Claude does once a resume is up (so a reopen WITH its proof passes), then idle
cat > "$T/bin/claude" <<EOS
#!/usr/bin/env bash
rs=; prev=; for a in "\$@"; do [ "\$prev" = --resume ] && rs=\$a; prev=\$a; done
[ -z "\$rs" ] || printf '{"pid":%s,"sessionId":"%s","status":"idle"}\n' \$\$ "\$rs" > "$FLEET_CLAUDE_HOME/sessions/\$\$.json"
printf '> '
while :; do sleep 1; done  # no exec: the launch proof finds this process by its claude argv
EOS
chmod +x "$T/bin/claude"
# codex: what it draws comes from $FLEET_STATE/cx-mode at start:
#   late N   "Waiting for startup" for N s, then the composer
#   silent N a blank screen for N s, then the composer
#   never    "Waiting for startup" (plus a home path and an email, for the scrub check) forever
#   ok       the composer at once
cat > "$T/bin/codex" <<'PY'
#!/usr/bin/env python3
import json, os, pathlib, sys, time, tty, uuid
state = pathlib.Path(os.environ["FLEET_STATE"])
home = pathlib.Path(os.environ["CODEX_HOME"])
argv = sys.argv[1:]
if argv[:1] in (["queue"], ["unarchive"]):
    sys.exit(0)
name = os.environ.get("FLEET_NAME", "?")
mode = (state / "cx-mode").read_text().split() if (state / "cx-mode").exists() else ["ok"]
with (state / "cx-starts.log").open("a") as f:
    f.write("%s %s\n" % (name, " ".join(mode)))
is_resume = len(argv) >= 2 and argv[-2] == "resume"
sid = argv[-1] if is_resume else str(uuid.uuid4())
(state / ("%s.cx.sid" % name)).write_text(sid)
p = home / "sessions" / ("rollout-2026-12-09T00-00-00-%s.jsonl" % sid)
p.parent.mkdir(parents=True, exist_ok=True)
rollout = p.open("a")
rollout.write(json.dumps({"type": "session_meta", "payload": {"id": sid, "cwd": os.getcwd()}}) + "\n")
rollout.flush()
tty.setraw(sys.stdin.fileno())
def splash():
    print("\x1b[2J\x1b[H  OpenAI Codex (v0.177.0)\r\n\r\n  Waiting for startup", end="", flush=True)
if mode[0] == "never":
    print("\x1b[2J\x1b[H  OpenAI Codex (v0.177.0)\r\n\r\n  Waiting for startup\r\n  cwd %s/secret-dir\r\n  signed in as someone@example.com"
          % os.environ.get("HOME", ""), end="", flush=True)
    while True:
        time.sleep(1)
if mode[0] in ("late", "silent"):
    end = time.monotonic() + float(mode[1])
    print("\x1b[2J\x1b[H", end="", flush=True)
    while time.monotonic() < end:
        if mode[0] == "late":
            splash()
        time.sleep(0.5)
print("\x1b[2J\x1b[H  >_ OpenAI Codex\r\n› \x1b[2mAsk Codex to do anything\x1b[0m\r\n  ? for shortcuts\x1b[2;3H", end="", flush=True)
while os.read(sys.stdin.fileno(), 4096):
    pass
PY
chmod +x "$T/bin/codex"
export FLEET_CLAUDE_BIN=$T/bin/claude FLEET_CODEX_BIN=$T/bin/codex
cxmode() { printf '%s\n' "$*" > "$FLEET_STATE/cx-mode"; }
printf 'acme widget prompt\n' > "$T/prompt.txt"

# ---- (1) a late draw that shows progress passes; a silent screen still fails at the short wait
cxmode late 8
s=$SECONDS; out=$(FLEET_NO_DESKS=1 "$FLEET" launch --cli codex --dir "$W" CXLATE prompt "$T/prompt.txt" 2>&1); rc=$?
eq "late draw (Waiting for startup for 8 s, wait 4 s): the launch exits 0" 0 "$rc"
[ "$rc" = 0 ] || printf '    %s\n' "$out"
t "late draw: the lane is live" live CXLATE
sock=$(tm display -p '#{socket_path}' 2>/dev/null)
t "setup: the lanes run on this test's own tmux socket ($sock)" bash -c 'case $1 in */"$2") true ;; *) false ;; esac' _ "$sock" "cxdesk-$$"
t "late draw: the row has the codex session" test -n "$(rget CXLATE session_id)"
cxmode silent 8
s=$SECONDS; out=$(FLEET_NO_DESKS=1 "$FLEET" launch --cli codex --dir "$W" CXSILENT prompt "$T/prompt.txt" 2>&1); rc=$?; el=$((SECONDS - s))
t "control: a blank screen for 8 s fails" test "$rc" -ne 0
t "control: it fails at the short wait, not the 20 s hard bound (took ${el}s)" test "$el" -lt 15
t "control: the failure names the startup deadline" has "$out" "did not draw before the startup deadline"

# ---- (2) never draws: fails at the hard bound, last screen on disk, scrubbed
cxmode never
s=$SECONDS; out=$(FLEET_NO_DESKS=1 "$FLEET" launch --cli codex --dir "$W" CXNEVER prompt "$T/prompt.txt" 2>&1); rc=$?; el=$((SECONDS - s))
t "never draws: the launch fails" test "$rc" -ne 0
t "never draws: it waited past the short wait for the hard bound (took ${el}s)" test "$el" -ge 18
t "never draws: the failure names the hard bound" has "$out" "hard bound (FLEET_CODEX_UI_MAX)"
scr=$(ls "$FLEET_STATE"/log/codex-start/CXNEVER.*.screen.txt 2>/dev/null | head -1)
t "never draws: the last screen is on disk" test -s "$scr"
t "never draws: the failure points at the screen file" bash -c 'printf "%s" "$1" | grep -qF "last screen in " && printf "%s" "$1" | grep -qF "/log/codex-start/$2"' _ "$out" "$(basename "$scr")"
t "never draws: the screen file shows the stuck screen" grep -q "Waiting for startup" "$scr"
t "never draws: the screen file has no home path" bash -c '! grep -qF "$1" "$2"' _ "$HOME" "$scr"
t "never draws: the screen file has no email" bash -c '! grep -q "someone@example.com" "$2"' _ x "$scr"

# ---- (3) ROUTE on claude, started fresh on codex with a handoff that never draws, keeps its session id
out=$("$FLEET" desks up --no-proof --dir "$W" --only route,decide 2>&1); rc=$?
t "setup: desks up --only route,decide on claude exits 0" test $rc -eq 0 || printf '    %s\n' "$out"
S0=$(rget ROUTE session_id)
t "setup: ROUTE has a claude session" test -n "$S0"
printf '{"type":"user","timestamp":"2026-12-01T10:00:00Z","message":{"role":"user","content":"desk work"}}\n' > "$FLEET_CLAUDE_HOME/projects/slug/$S0.jsonl"
killdesk ROUTE
t "setup: ROUTE's pane is gone" until_ok 20 bash -c '! tmux -L "$1" list-panes -a -F "#{pane_id}" | grep -qx "$2"' _ "$FLEET_TMUX_SOCKET" "$(rget ROUTE pane)"
printf '# ROUTE handoff\nacme widget state\n' > "$T/hand/ROUTE.md"
cxmode never
out=$("$FLEET" desks up --dir "$W" --only route --cli codex --handoff "$T/hand" 2>&1); rc=$?
t "fresh codex start that never draws: desks up fails" test "$rc" -ne 0
eq "fresh codex start that never draws: ROUTE keeps its session id" "$S0" "$(rget ROUTE session_id)"
eq "fresh codex start that never draws: ROUTE keeps its CLI" claude "$(rget ROUTE cli)"

# ---- (4) ROUTE on codex dies; the message reopen's codex start fails twice; it comes back on claude
cxmode ok
out=$("$FLEET" desks up --dir "$W" --only route --cli codex --handoff "$T/hand" 2>&1); rc=$?
t "setup: ROUTE starts on codex" test "$rc" -eq 0 || printf '    %s\n' "$out"
S1=$(rget ROUTE session_id)
t "setup: ROUTE has a codex session" bash -c 'test -n "$1" && test "$1" != "$2"' _ "$S1" "$S0"
eq "setup: ROUTE's row says codex" codex "$(rget ROUTE cli)"
eq "setup: ROUTE's last working claude session is on record" "$S0" "$(jq -r '.ROUTE.lastWorking.claude.session_id // ""' "$R")"
killdesk ROUTE
t "setup: ROUTE's codex pane is gone" until_ok 20 bash -c '! tmux -L "$1" list-panes -a -F "#{pane_id}" | grep -qx "$2"' _ "$FLEET_TMUX_SOCKET" "$(rget ROUTE pane)"
cxmode never
: > "$FLEET_STATE/cx-starts.log"
out=$(python3 "$MESH" send TESTER ROUTE "acme widget message 679" 2>&1); rc=$?
t "the message is in ROUTE's inbox" grep -q "acme widget message 679" "$FLEET_STATE/inbox/ROUTE.jsonl"
eq "the reopen tried codex twice (a start, then one retry)" 2 "$(grep -c '^ROUTE never' "$FLEET_STATE/cx-starts.log")"
t "ROUTE is live again" live ROUTE
eq "ROUTE is back on its last working CLI" claude "$(rget ROUTE cli)"
eq "ROUTE is back on its last working session" "$S0" "$(rget ROUTE session_id)"
eq "ROUTE's codex session stays on record" "$S1" "$(jq -r '.ROUTE.lastWorking.codex.session_id // ""' "$R")"
eq "ROUTE's row is live" live "$(rget ROUTE status)"
for d in ROUTE DECIDE; do
  eq "$d got one line saying ROUTE is back on claude" 1 "$(grep -c "back on its last working CLI claude, session $S0" "$FLEET_STATE/inbox/$d.jsonl" 2>/dev/null)"
done
t "the failed starts left their screens on disk" bash -c 'ls "$1"/log/codex-start/ROUTE.*.screen.txt' _ "$FLEET_STATE"

echo "---"
if [ "$FAILS" = 0 ]; then echo "ALL PASS"; else echo "$FAILS FAIL"; exit 1; fi

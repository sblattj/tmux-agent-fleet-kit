#!/usr/bin/env bash
# Tests for non-blocking agy launches and AUTH routing on sign-in-only screens:
#   1. AGY_CLI_DISABLE_AUTO_UPDATE=true exported on tmux (start + resume) and ACP; explicit --env override wins
#   2. Per-lane --settings and install/agy.sh set showFeedbackSurvey=false; symlinked --dir resolved in trustedWorkspaces
#   3. Every roles/*.agy.md excludes ask_question and invoke_subagent; missing fleet-<role>.md warns (run install/agy.sh)
#      and writes nothing on launch, while AskQuestionModel fails fast (pointing to install/agy.sh) and blocks wakes
#   4. Accessing workspace:, GCP Terms and Privacy:, and Settings Error (even when -i finishes a background turn) fail
#      fast with session_id=null; fleet doctor install flags malformed antigravity-cli/settings.json as blocks
#   5. Silent startup OAuth refresh ("You are currently not signed in." + "Signing in...") succeeds once it clears,
#      while interactive sign-in/account/GCP/MCP-OAuth screens (tmux start, tmux resume, ACP Authentication required)
#      are never answered and route one deduplicated ask to AUTH (fleet auth ask); role auth never self-asks
#   6. Conversation scrollback quoting dialog phrases above an idle composer box does not block agy_ready or wake()
# Private tmux server, temp HOME and FLEET_STATE. Never touches ~/.gemini or the default tmux server.
set -u

HERE=$(cd "$(dirname "$0")" && pwd -P)
ROOT=$(cd "$HERE/.." && pwd -P)
FLEET=$ROOT/bin/fleet

T=$(mktemp -d "${TMPDIR:-/tmp}/agynb.XXXXXX")
T=$(cd "$T" && pwd -P)
for v in $(env | sed -n 's/^\(FLEET_[A-Z0-9_]*\)=.*/\1/p'); do unset "$v"; done
unset TMUX TMUX_PANE

export HOME=$T/home
export FLEET_AGY_HOME=$HOME/.gemini
export FLEET_STATE=$T/state
export FLEET_CONFIG_DIR=$HOME/.config/fleet
export FLEET_TMUX_SOCKET=agynb-$$
export FLEET_TMUX_SESSION=agynb
export FLEET_NO_DESKS=1
export FLEET_DESK_PASSTHROUGH=0
export FLEET_LINK_DESK_SESSIONS=0
export FLEET_PROOF_TIMEOUT=10
export FLEET_CDP_URL=http://127.0.0.1:1
export CDP_ARTIFACT_DIR=$T/cdp
export FLEET_SIDE_WATCH_SPAWN=0

STUB=$T/stub-agy
export FLEET_AGY_BIN=$STUB

. "$(dirname "$0")/reap_run_procs.sh"
cleanup() {
  local rc=$?
  kill_own_tmux "$FLEET_TMUX_SOCKET" || rc=1
  reap_run_procs "$T"
  rm -rf "${T:?}"
  exit "$rc"
}
trap cleanup EXIT

mkdir -p "$HOME" "$FLEET_AGY_HOME" "$FLEET_STATE" "$T/work"

cat > "$STUB" <<'PY'
#!/usr/bin/env python3
import json, os, signal, sys, time, uuid

argv = sys.argv[1:]
state = os.environ["FLEET_STATE"]
home = os.environ["FLEET_AGY_HOME"]
name = os.environ.get("FLEET_NAME", "lane")
mode = os.environ.get("AGY_STUB_MODE", "")

if argv[:2] == ["mcp", "add"]:
    name_m, cmd_m, args_m = argv[2], argv[3], argv[4:]
    p_m = os.path.join(home, "config", "mcp_config.json")
    os.makedirs(os.path.dirname(p_m), exist_ok=True)
    d_m = json.load(open(p_m)) if os.path.exists(p_m) else {}
    d_m.setdefault("mcpServers", {})[name_m] = {"command": cmd_m, "args": args_m, "disabled": False}
    json.dump(d_m, open(p_m, "w"))
    sys.exit(0)

if argv[:1] == ["acp"]:
    # ACP server stub: supports normal start or Authentication required failure
    for raw in sys.stdin:
        raw = raw.strip()
        if not raw:
            continue
        m = json.loads(raw)
        mid, meth = m.get("id"), m.get("method")
        if meth == "initialize":
            sys.stdout.write(json.dumps({"jsonrpc": "2.0", "id": mid, "result": {
                "protocolVersion": 1, "agentInfo": {"name": "agy", "version": "1.5.27"}}}) + "\n")
            sys.stdout.flush()
        elif meth == "session/new":
            if mode == "acp-noauth":
                sys.stdout.write(json.dumps({"jsonrpc": "2.0", "id": mid, "error": {
                    "code": -32000, "message": "Authentication required"}}) + "\n")
                sys.stdout.flush()
                sys.exit(1)
            if mode == "acp-crash":
                sys.stdout.write(json.dumps({"jsonrpc": "2.0", "id": mid, "error": {
                    "code": -32603, "message": "Internal backend failure"}}) + "\n")
                sys.stdout.flush()
                sys.exit(1)
            sid = str(uuid.uuid4())
            sys.stdout.write(json.dumps({"jsonrpc": "2.0", "id": mid, "result": {
                "sessionId": sid, "modes": {"currentModeId": "default"}}}) + "\n")
            sys.stdout.flush()
        elif mid is not None:
            sys.stdout.write(json.dumps({"jsonrpc": "2.0", "id": mid, "result": {"stopReason": "end_turn"}}) + "\n")
            sys.stdout.flush()
    sys.exit(0)

with open(os.path.join(state, f"{name}.argv"), "w") as fh:
    fh.write("\n".join(argv) + "\n")
fd = os.open(os.path.join(state, f"{name}.env"), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
with os.fdopen(fd, "w") as fh:
    for k, v in sorted(os.environ.items()):
        fh.write(f"{k}={v}\n")

opts, i = {}, 0
valued = {"--agent", "--model", "--conversation", "--log-file", "--settings", "-i", "--prompt-interactive", "--effort", "--add-dir"}
while i < len(argv):
    a = argv[i]
    if a in valued:
        opts[a] = argv[i + 1]; i += 2
    elif a == "--dangerously-skip-permissions":
        opts[a] = True; i += 1
    else:
        sys.exit("unknown arg: " + a)

cid = opts.get("--conversation") or str(uuid.uuid4())
logf = opts.get("--log-file")

def log(msg):
    if logf:
        with open(logf, "a") as fh:
            fh.write("I1209 00:00:00.000000 1 " + msg + "\n")

def write_turn(text):
    ldir = os.path.join(home, "antigravity-cli", "brain", cid, ".system_generated", "logs")
    os.makedirs(ldir, exist_ok=True)
    rows = [
        {"step_index": "0", "source": "USER_EXPLICIT", "type": "USER_INPUT", "status": "DONE",
         "created_at": "2026-12-09T00:00:00Z", "content": text},
        {"step_index": "1", "source": "MODEL", "type": "PLANNER_RESPONSE", "status": "DONE",
         "created_at": "2026-12-09T00:00:01Z", "content": "ok", "model": "stub"},
    ]
    for fn in ("transcript_full.jsonl", "transcript.jsonl"):
        with open(os.path.join(ldir, fn), "a") as fh:
            for r in rows:
                fh.write(json.dumps(r) + "\n")

def record_keys():
    kp = os.path.join(state, f"{name}.keys")
    while True:
        ch = sys.stdin.read(1)
        if not ch:
            break
        with open(kp, "a") as fh:
            fh.write(ch)

signal.signal(signal.SIGINT, lambda *_: os._exit(0))

if mode == "login-menu":
    print(" Welcome to the Antigravity CLI. You are currently not signed in.\n Select login method:\n > 1. Google OAuth\n   2. Use a Google Cloud project", flush=True)
    record_keys(); time.sleep(300); sys.exit(0)
if mode == "adc-fail":
    print(" Welcome to the Antigravity CLI. You are currently not signed in.\n No authentication methods available.\n ADC authentication failed. Please verify your Application Default Credentials:", flush=True)
    record_keys(); time.sleep(300); sys.exit(0)
if mode == "gcp-project":
    print(" Provide Google Cloud project:\n > ", flush=True)
    record_keys(); time.sleep(300); sys.exit(0)
if mode == "mcp-oauth":
    print(" Authenticate MCP Server\n Open the following URL in your browser:\n Paste the authorization code below:", flush=True)
    record_keys(); time.sleep(300); sys.exit(0)
if mode == "gcp-terms":
    print(" Terms and Privacy:\n AI coding agents are known to have certain security risks", flush=True)
    record_keys(); time.sleep(300); sys.exit(0)
if mode == "access-ws":
    print(" Accessing workspace:\n   /tmp/work", flush=True)
    record_keys(); time.sleep(300); sys.exit(0)
if mode == "settings-error-bg-turn":
    # Reproduces real agy 1.5.27: -i completes its background turn while BubbleTea freezes on Settings Error
    log(f"server.go:1] Created conversation {cid} (backend=local)")
    write_turn(opts.get("-i") or "hi")
    print("\u26a0 Settings Error\n  settings.json\n  \u2514 settings file is malformed\n> Exit and fix manually\n  Continue with defaults this session", flush=True)
    record_keys(); time.sleep(300); sys.exit(0)
if mode == "ask-question":
    log(f"server.go:1] Created conversation {cid} (backend=local)")
    print("Question 1/1: Pick one\n> 1. A\n  2. B\n  \u2191/\u2193 Navigate \u00b7 enter Select \u00b7 esc Skip", flush=True)
    record_keys(); time.sleep(300); sys.exit(0)
if mode == "resume-login":
    log(f"server.go:1] GetConversationDetail: found conversation {cid}")
    print(" Welcome back! You are currently not signed in.\n Select login method:\n > 1. Google OAuth", flush=True)
    record_keys(); time.sleep(300); sys.exit(0)
if mode == "silent-refresh":
    # Reproduces real agy 1.5.27: brief "You are currently not signed in." + "Signing in..." while refreshing token
    print(" Welcome to the Antigravity CLI. You are currently not signed in.\n \u28fe  Signing in...", flush=True)
    time.sleep(1.2)
    sys.stdout.write("\x1b[2J\x1b[H")

if opts.get("--conversation"):
    log(f"server.go:1] GetConversationDetail: found conversation {cid}")
    log(f"server.go:2] Streaming conversation {cid}")
else:
    log(f"server.go:1] Created conversation {cid} (backend=local)")
if "-i" in opts:
    write_turn(opts["-i"])

rule = "\u2500" * 40
print(f"stub agy: {cid}\n{rule}\n> \n{rule}\n? for shortcuts\x1b[2A\r\x1b[2C", end="", flush=True)
time.sleep(300)
PY
chmod +x "$STUB"

FAILS=0
pass() { echo "PASS $1"; }
fail() { echo "FAIL $1"; FAILS=$((FAILS + 1)); }
t() { local lbl=$1; shift; if "$@"; then pass "$lbl"; else fail "$lbl"; return 1; fi; }
eq() { if [ "$2" = "$3" ]; then pass "$1"; else fail "$1 (got '$2', expected '$3')"; fi; }
has() { printf '%s' "$1" | grep -qF -- "$2"; }
# issue #601: a failed ACP case prints what the launcher said and the host's own record, so a CI failure says why
acp_said() { # name fails-before: when this case added a FAIL, print $out, the lane's host.log and status.json
  [ "$FAILS" -gt "$2" ] || return 0
  printf '  launcher output: %s\n' "$out"
  sed 's/^/  host.log: /' "$FLEET_STATE/acp/$1.host.log" 2>/dev/null
  printf '  status.json: %s\n' "$(cat "$FLEET_STATE/acp/$1.status.json" 2>/dev/null)"
  # issue #568: the ask rows these cases count, so a missing or shifted A<n> shows which lane filed what
  sed 's/^/  auth-log.jsonl: /' "$FLEET_STATE/auth/auth-log.jsonl" 2>/dev/null
  sed 's/^/  inbox AUTH.jsonl: /' "$FLEET_STATE/inbox/AUTH.jsonl" 2>/dev/null
}

kill_lane_pane() {
  local p
  p=$(jq -r --arg n "$1" '.[$n].pane // empty' "$FLEET_STATE/roster.json" 2>/dev/null || true)
  [ -z "$p" ] || tmux -L "$FLEET_TMUX_SOCKET" kill-pane -t "$p" 2>/dev/null || true
}

# ================================================================ 1. Role files, install/agy.sh agent wiring, autoupdate & settings
t "every roles/*.agy.md excludes ask_question and invoke_subagent" python3 - "$ROOT/roles" <<'PY'
import glob, os, sys
files = sorted(glob.glob(os.path.join(sys.argv[1], "*.agy.md")))
assert files, "no *.agy.md files"
for p in files:
    front = open(p).read().split("---\n")[1]
    assert "tools:" in front, p
    assert "ask_question" not in front and "invoke_subagent" not in front, p
PY

ln -s "$T/work" "$T/work-link"
printf 'Say hi.\n' > "$T/prompt.txt"

# --dry-run touches nothing and keeps warning when fleet-worker.md is absent
out=$("$FLEET" launch --dry-run --cli agy --dir "$T/work-link" nb-dry prompt "$T/prompt.txt" 2>&1)
t "dry-run without installed agent warns and writes no agent file" bash -c 'test ! -e "$2" && printf "%s" "$1" | grep -qF "warn: agy agent fleet-worker not installed"' _ "$out" "$FLEET_AGY_HOME/config/agents/fleet-worker.md"
t "dry-run exports AGY_CLI_DISABLE_AUTO_UPDATE=true" has "$out" "export AGY_CLI_DISABLE_AUTO_UPDATE=true"

# Real launch without install/agy.sh warns with "run install/agy.sh" and writes no fleet-worker.md
mkdir -p "$FLEET_CONFIG_DIR"
printf 'FLEET_RULES_SCOPE=lanes\nFLEET_HUMAN="Canary Human 42"\n' > "$FLEET_CONFIG_DIR/rules.env"
out=$("$FLEET" launch --cli agy --dir "$T/work-link" nb-ok prompt "$T/prompt.txt" 2>&1); rc=$?
eq "real launch without preinstalled agent exits 0" "$rc" 0
t "real launch without install/agy.sh warns and writes no fleet-worker.md" \
  bash -c 'test ! -e "$2" && printf "%s" "$1" | grep -qF "run install/agy.sh"' _ "$out" "$FLEET_AGY_HOME/config/agents/fleet-worker.md"
t "real launch without install/agy.sh omits the installed --agent fleet-worker" bash -c '! grep -qx -- "fleet-worker" "$1"' _ "$FLEET_STATE/nb-ok.argv"
# issue #666: no fleet server in the agy home, so the lane gets the mesh from its own launch agent (built from roles/)
t "real launch without install/agy.sh: --agent fleet-worker-direct from the lane's --add-dir, mesh in it" bash -c '
  grep -qx -- "fleet-worker-direct" "$1" && grep -qx -- "$2" "$1" && grep -q "\"name\": \"fleet\"" "$2/.agents/agents/fleet-worker-direct.md"' \
  _ "$FLEET_STATE/nb-ok.argv" "$FLEET_STATE/launch/nb-ok.agy-agent"
t "real launch exported AGY_CLI_DISABLE_AUTO_UPDATE=true into agy process" grep -qx "AGY_CLI_DISABLE_AUTO_UPDATE=true" "$FLEET_STATE/nb-ok.env"
t "per-lane settings sets showFeedbackSurvey=false and resolves symlinked --dir" \
  jq -e --arg d "$T/work" '.showFeedbackSurvey == false and .toolPermission == "always-proceed" and .artifactReviewPolicy == "always-proceed" and .allowNonWorkspaceAccess == true and (.trustedWorkspaces | index($d) != null)' \
  "$FLEET_STATE/launch/nb-ok.agy-settings.json" >/dev/null
sid_ok=$(jq -r '."nb-ok".session_id' "$FLEET_STATE/roster.json")
kill_lane_pane nb-ok

# Explicit --env AGY_CLI_DISABLE_AUTO_UPDATE=false overrides the default, and resume keeps AGY_CLI_DISABLE_AUTO_UPDATE=true by default
out=$("$FLEET" launch --cli agy --dir "$T/work" nb-res resume "$sid_ok" 2>&1); rc=$?
eq "resume exits 0" "$rc" 0
t "resume exports AGY_CLI_DISABLE_AUTO_UPDATE=true" grep -qx "AGY_CLI_DISABLE_AUTO_UPDATE=true" "$FLEET_STATE/nb-res.env"
kill_lane_pane nb-res

out=$("$FLEET" launch --cli agy --dir "$T/work" --env AGY_CLI_DISABLE_AUTO_UPDATE=false nb-ovr prompt "$T/prompt.txt" 2>&1); rc=$?
eq "override launch exits 0" "$rc" 0
t "--env AGY_CLI_DISABLE_AUTO_UPDATE=false overrides default" grep -qx "AGY_CLI_DISABLE_AUTO_UPDATE=false" "$FLEET_STATE/nb-ovr.env"
kill_lane_pane nb-ovr

# install/agy.sh installs fleet-worker.md + sets showFeedbackSurvey=false idempotently, and ACP config sets AGY_CLI_DISABLE_AUTO_UPDATE=true
bash "$ROOT/install/agy.sh" --no-desks --prefix "$T/prefix" >/dev/null 2>&1
t "install/agy.sh writes fleet-worker.md with lanes-scope rules" grep -qF "Canary Human 42" "$FLEET_AGY_HOME/config/agents/fleet-worker.md"
t "install/agy.sh writes showFeedbackSurvey=false in antigravity-cli/settings.json" \
  jq -e '.showFeedbackSurvey == false' "$FLEET_AGY_HOME/antigravity-cli/settings.json" >/dev/null
acp_dry=$("$FLEET" launch --dry-run --transport acp --cli agy --dir "$T/work" nb-acp-dry prompt "$T/prompt.txt" 2>&1)
t "ACP config sets AGY_CLI_DISABLE_AUTO_UPDATE=true" bash -c '
  printf "%s\n" "$1" | sed -n "/^## acp config/{n;p;}" | jq -e ".env.AGY_CLI_DISABLE_AUTO_UPDATE == \"true\"" >/dev/null' _ "$acp_dry"

# ================================================================ 2. Silent token refresh passes; blocking non-auth screens fail fast
out=$("$FLEET" launch --cli agy --dir "$T/work" --env AGY_STUB_MODE=silent-refresh nb-refresh prompt "$T/prompt.txt" 2>&1); rc=$?
t "launch after install/agy.sh passes --agent fleet-worker" grep -qx "fleet-worker" "$FLEET_STATE/nb-refresh.argv"
eq "silent OAuth refresh ('Signing in...') is not mistaken for a sign-in prompt" "$rc" 0
t "silent OAuth refresh filed no AUTH ask" test ! -e "$FLEET_STATE/auth/auth-log.jsonl"
kill_lane_pane nb-refresh

out=$(FLEET_PROOF_TIMEOUT=6 "$FLEET" launch --cli agy --dir "$T/work" --env AGY_STUB_MODE=settings-error-bg-turn nb-seterr prompt "$T/prompt.txt" 2>&1); rc=$?
eq "Settings Error fails even when -i finished a background turn (no false-green OK)" "$rc" 1
t "Settings Error message names settings error dialog" has "$out" "agy settings error dialog"
eq "Settings Error records null session_id" "$(jq -r '."nb-seterr".session_id' "$FLEET_STATE/roster.json")" "null"
t "Settings Error received no typed keys" test ! -e "$FLEET_STATE/nb-seterr.keys"
kill_lane_pane nb-seterr

for pair in "gcp-terms:nb-terms:agy first-run screens" "access-ws:nb-ws:agy workspace trust dialog" "ask-question:nb-askq:agy interactive ask_question prompt"; do
  m=${pair%%:*}; rest=${pair#*:}; ln_=${rest%%:*}; msg=${rest#*:}
  out=$(FLEET_PROOF_TIMEOUT=5 "$FLEET" launch --cli agy --dir "$T/work" --env "AGY_STUB_MODE=$m" "$ln_" prompt "$T/prompt.txt" 2>&1); rc=$?
  eq "$m fails fast with rc=1" "$rc" 1
  t "$m output names '$msg'" has "$out" "$msg"
  t "$m received no typed keys" test ! -e "$FLEET_STATE/$ln_.keys"
  kill_lane_pane "$ln_"
done
t "non-auth blocking screens filed no AUTH ask" test ! -e "$FLEET_STATE/auth/auth-log.jsonl"

# ================================================================ 3. Sign-in screens route to AUTH (tmux start, resume, ACP) and never answer
for pair in "login-menu:nb-auth1" "adc-fail:nb-auth2" "gcp-project:nb-auth3" "mcp-oauth:nb-auth4"; do
  m=${pair%%:*}; ln_=${pair#*:}
  out=$(FLEET_PROOF_TIMEOUT=6 "$FLEET" launch --cli agy --dir "$T/work" --env "AGY_STUB_MODE=$m" "$ln_" prompt "$T/prompt.txt" 2>&1); rc=$?
  eq "sign-in screen ($m) exits 1" "$rc" 1
  t "sign-in screen ($m) keeps FAIL prefix and names routed to AUTH (fleet auth ask)" \
    bash -c 'printf "%s" "$1" | grep -Eq "^FAIL agy is waiting for sign-in.*routed to AUTH \(fleet auth ask A[0-9]+\)"' _ "$out"
  t "sign-in screen ($m) never answered the prompt" test ! -e "$FLEET_STATE/$ln_.keys"
  kill_lane_pane "$ln_"
done
eq "four distinct lanes filed A1..A4 in auth-log.jsonl" \
  "$(jq -r '.id' "$FLEET_STATE/auth/auth-log.jsonl" | tr '\n' ' ')" "A1 A2 A3 A4 "
eq "AUTH inbox received 4 AUTH-ASK messages" "$(wc -l < "$FLEET_STATE/inbox/AUTH.jsonl" | tr -d ' ')" "4"

# Deduplication: relaunching nb-auth1 while A1 is still open reuses A1
out=$(FLEET_PROOF_TIMEOUT=6 "$FLEET" launch --cli agy --dir "$T/work" --env AGY_STUB_MODE=login-menu nb-auth1 prompt "$T/prompt.txt" 2>&1); rc=$?
t "relaunch of nb-auth1 reuses open ask A1" has "$out" "fleet auth ask A1"
eq "auth-log.jsonl still has 4 rows (no duplicate ask)" "$(wc -l < "$FLEET_STATE/auth/auth-log.jsonl" | tr -d ' ')" "4"
kill_lane_pane nb-auth1

# Resume hitting a sign-in screen routes to AUTH too
out=$(FLEET_PROOF_TIMEOUT=6 "$FLEET" launch --cli agy --dir "$T/work" --env AGY_STUB_MODE=resume-login nb-res-auth resume "$sid_ok" 2>&1); rc=$?
eq "resume at sign-in screen exits 1" "$rc" 1
t "resume at sign-in screen routes A5 to AUTH" has "$out" "routed to AUTH (fleet auth ask A5)"
kill_lane_pane nb-res-auth

# Role auth (AUTH desk itself) does not file an AUTH ask to itself
out=$(FLEET_PROOF_TIMEOUT=6 "$FLEET" launch --cli agy --role auth --dir "$T/work" --env AGY_STUB_MODE=login-menu AUTH desk "run auth" 2>&1); rc=$?
eq "AUTH desk at sign-in screen exits 1" "$rc" 1
eq "AUTH desk did not self-ask in auth-log.jsonl" "$(wc -l < "$FLEET_STATE/auth/auth-log.jsonl" | tr -d ' ')" "5"
kill_lane_pane AUTH

# ACP unsigned-in ("Authentication required") routes to AUTH
f0=$FAILS
out=$(FLEET_ACP_START_T=8 "$FLEET" launch --transport acp --cli agy --dir "$T/work" --env AGY_STUB_MODE=acp-noauth nb-acp-auth prompt "$T/prompt.txt" 2>&1); rc=$?
eq "ACP unsigned-in exits 1" "$rc" 1
t "ACP unsigned-in routes A6 to AUTH" has "$out" "routed to AUTH (fleet auth ask A6)"
eq "auth-log.jsonl recorded A6 for nb-acp-auth" "$(tail -1 "$FLEET_STATE/auth/auth-log.jsonl" | jq -r '"\(.id):\(.by)"')" "A6:nb-acp-auth"
acp_said nb-acp-auth "$f0"

# Stale "Authentication required" in append-only acp/<name>.host.log followed by an unrelated failure must NOT file an AUTH ask
mkdir -p "$FLEET_STATE/acp"
printf '2026-12-09T00:00:00 FAIL session/new: -32000 Authentication required (from an earlier resolved start)\n' > "$FLEET_STATE/acp/nb-acp-stale.host.log"
before_asks=$(wc -l < "$FLEET_STATE/auth/auth-log.jsonl" | tr -d ' ')
before_inbox=$(wc -l < "$FLEET_STATE/inbox/AUTH.jsonl" | tr -d ' ')
f0=$FAILS
out=$(FLEET_ACP_START_T=8 "$FLEET" launch --transport acp --cli agy --dir "$T/work" --env AGY_STUB_MODE=acp-crash nb-acp-stale prompt "$T/prompt.txt" 2>&1); rc=$?
eq "ACP unrelated failure after stale auth log line exits 1" "$rc" 1
t "ACP unrelated failure reports generic ACP start failure, not sign-in" bash -c '
  printf "%s" "$1" | grep -qF "the ACP host for nb-acp-stale did not start" && ! printf "%s" "$1" | grep -qF "routed to AUTH"' _ "$out"
eq "ACP unrelated failure after stale auth log line filed no new AUTH ask" "$(wc -l < "$FLEET_STATE/auth/auth-log.jsonl" | tr -d ' ')" "$before_asks"
eq "ACP unrelated failure after stale auth log line sent no AUTH-ASK to AUTH inbox" "$(wc -l < "$FLEET_STATE/inbox/AUTH.jsonl" | tr -d ' ')" "$before_inbox"
acp_said nb-acp-stale "$f0"

# Control: a fresh "Authentication required" appended after prior log lines on the same lane DOES route to AUTH
f0=$FAILS
out=$(FLEET_ACP_START_T=8 "$FLEET" launch --transport acp --cli agy --dir "$T/work" --env AGY_STUB_MODE=acp-noauth nb-acp-stale prompt "$T/prompt.txt" 2>&1); rc=$?
eq "ACP fresh auth failure on existing host.log exits 1" "$rc" 1
t "ACP fresh auth failure on existing host.log routes A7 to AUTH" has "$out" "routed to AUTH (fleet auth ask A7)"
eq "ACP fresh auth failure appended one new ask row" "$(wc -l < "$FLEET_STATE/auth/auth-log.jsonl" | tr -d ' ')" "$((before_asks + 1))"
eq "auth-log.jsonl recorded A7 for nb-acp-stale" "$(tail -1 "$FLEET_STATE/auth/auth-log.jsonl" | jq -r '"\(.id):\(.by)"')" "A7:nb-acp-stale"
acp_said nb-acp-stale "$f0"

# ================================================================ 4. fleet_mesh blocking screens vs conversation quotes + doctor check
t "fleet_mesh.agy_blocking_screen blocks every dialog header and ignores quoted prose above an idle input box" python3 - "$ROOT/lib" "$ROOT/test/fixtures/wake_screens.json" <<'PY'
import json, sys
from unittest import mock
sys.path.insert(0, sys.argv[1])
import fleet_mesh as m

screens = json.load(open(sys.argv[2]))
empty = screens["agy_empty"]

for bad in [
    " Welcome to the Antigravity CLI. You are currently not signed in.\n Select login method:\n > 1. Google OAuth",
    " ADC authentication failed. Please verify your Application Default Credentials:",
    " Terms and Privacy:\n AI coding agents...",
    " Accessing workspace:\n  /tmp/x",
    " Authenticate MCP Server\n Paste the authorization code below:",
    "\u26a0 Settings Error\n> Exit and fix manually",
    "\u26a0 Overwrite settings.json?\n> Cancel",
    "Question 1/2: Pick\n> 1. A\n  enter Select \u00b7 esc Skip",
]:
    assert m.agy_blocking_screen(bad), f"missed blocking screen: {bad!r}"

# Quoted dialog words in conversation scrollback above an idle composer box must stay ready!
quoted_rows = [
    "\u25cf Fixed handling of 'Terms of Service', 'Settings Error', and 'Select login method:' in bin/fleet.",
    "  Earlier text mentioned Do you trust the contents and Waiting for authentication in a sentence.",
] + empty["screen"].splitlines()
quoted = "\n".join(quoted_rows)
assert m.agy_blocking_screen(quoted) is None, f"false positive on quoted prose: {m.agy_blocking_screen(quoted)!r}"
with mock.patch.object(m, "_read_screen", return_value=(quoted, empty["cx"], empty["cy"] + 2, False)):
    ok, why = m.agy_ready("%0")
assert ok, f"agy_ready false-blocked quoted prose: {why}"
PY

t "bash agy_screen_text and Python fleet_mesh.agy_blocking_screen match across every positive and negative screen" \
  python3 - "$FLEET" "$ROOT/lib" "$ROOT/test/fixtures/wake_screens.json" <<'PY'
import json, subprocess, sys
sys.path.insert(0, sys.argv[2])
import fleet_mesh as m

fleet_path = sys.argv[1]
empty = json.load(open(sys.argv[3]))["agy_empty"]["screen"]
body = open(fleet_path).read()
start = body.index("agy_screen_text() {")
end = body.index("\n}\n", start) + 3
fn_src = body[start:end]

def bash_blocks(screen):
    r = subprocess.run(
        ["bash", "-c", fn_src + '\nagy_screen_text "$1"', "_", screen],
        capture_output=True, text=True,
    )
    assert r.returncode in (1, 2, 3, 4, 5, 6), f"unexpected rc={r.returncode}: {r.stderr}"
    return r.returncode != 1

expected_prefixes = {
    "Do you trust the contents",
    "Accessing workspace:",
    "Choose your color scheme",
    "Terms of Service",
    "Terms and Privacy:",
    "Waiting for authentication",
    "Select login method:",
    "No authentication methods available.",
    "ADC authentication failed.",
    "Select Google Cloud sign-in method:",
    "Provide Google Cloud project:",
    "Select subscription:",
    "Select available subscription:",
    "Select billing model:",
    "SSO Endpoint:",
    "Authenticate MCP Server",
    "Paste the authorization code below:",
    "If you aren't automatically redirected, paste the authorization code below:",
    "\u26a0 Settings Error",
    "\u26a0 Overwrite settings.json?",
}
assert set(m.AGY_BLOCKING_SCREENS) == expected_prefixes, (
    f"AGY_BLOCKING_SCREENS drift: diff={set(m.AGY_BLOCKING_SCREENS) ^ expected_prefixes!r}"
)

positives = [f"  {p} extra" for p in sorted(expected_prefixes)] + [
    " Welcome to the Antigravity CLI. You are currently not signed in.\n Got an error: oauth failed",
    " You are currently not signed in.\n Got an error: token revoked",
    " Question 1/2: Pick one\n > 1. Option A\n   enter Select \u00b7 esc Skip",
    " Question 1/1: Confirm\n   enter Submit",
]
negatives = [
    " Welcome to the Antigravity CLI. You are currently not signed in.\n \u28fe  Signing in...",
    " You are currently not signed in.\n \u28fe  Signing in...",
    " You are currently not signed in.",
    " Got an error: transient network warning",
    " Question 1/2: quoted without footer",
    "  Earlier output quoted Select login method: and No authentication methods available. mid-line\n" + empty,
    empty,
]
for s in positives:
    b, p = bash_blocks(s), bool(m.agy_blocking_screen(s))
    assert b and p, f"positive mismatch (bash={b}, py={p}) on {s!r}"
for s in negatives:
    b, p = bash_blocks(s), bool(m.agy_blocking_screen(s))
    assert not b and not p, f"negative mismatch (bash={b}, py={p}) on {s!r}"
PY

# fleet doctor install flags malformed antigravity-cli/settings.json when agy is in use, and passes clean JSON
printf '{broken\n' > "$FLEET_AGY_HOME/antigravity-cli/settings.json"
doc_bad=$(FLEET_CLIS=agy python3 "$ROOT/lib/fleet_doctor.py" install --json)
t "doctor flags malformed agy settings.json as blocks" bash -c '
  printf "%s" "$1" | jq -e "[.items[] | select(.kind == \"agy-settings\" and .verdict == \"blocks\" and .finding)] | length == 1" >/dev/null' _ "$doc_bad"
printf '{"showFeedbackSurvey":false}\n' > "$FLEET_AGY_HOME/antigravity-cli/settings.json"
doc_ok=$(FLEET_CLIS=agy python3 "$ROOT/lib/fleet_doctor.py" install --json)
t "doctor passes valid agy settings.json" bash -c '
  printf "%s" "$1" | jq -e "[.items[] | select(.kind == \"agy-settings\")] | map(.verdict) == [\"ok\"]" >/dev/null' _ "$doc_ok"

echo "---"
if [ "$FAILS" -eq 0 ]; then echo "ALL PASS"; exit 0; fi
echo "$FAILS FAIL(S)"; exit 1

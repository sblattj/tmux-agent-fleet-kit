#!/usr/bin/env bash
# test_opencode_noblock.sh: OpenCode lanes never stall on interactive prompts at start or resume,
# and sign-in or MCP OAuth prompts route to AUTH (fleet auth ask) without being answered.
# Part 1: deterministic dry-run, role-rule and stub-server checks (always run).
# Part 2: live isolated OpenCode launches against a local loopback mock provider + OAuth/elicitation MCP
#         servers when real `opencode` is on PATH (0 external network calls, 0 tokens, live_home verified).
set -u
. "$(dirname "$0")/scrub_secret_env.sh"
HERE=$(cd "$(dirname "$0")" && pwd -P)
ROOT=$(cd "$HERE/.." && pwd -P)
FLEET=$ROOT/bin/fleet

T=$(mktemp -d "${TMPDIR:-/tmp}/ocnoblock.XXXXXX")
TREAL=$(python3 -c 'import os,sys; print(os.path.realpath(sys.argv[1]))' "$T")
rm -rf "${T:?}" && T=$TREAL && mkdir -p "$T"

. "$(dirname "$0")/no_host_tick.sh"
. "$(dirname "$0")/reap_run_procs.sh"

REAL_HOME=$HOME
SOCK="ocnoblock-$$"
LIVE_SOCK="ocnoblock-live-$$"
no_host_tick "$T"
export FLEET_TMUX_SOCKET=$SOCK
export FLEET_TMUX_SESSION=ocnbsess
export FLEET_STATE=$T/state
export FLEET_CONFIG_DIR=$T/fleet-cfg
export FLEET_NO_DESKS=1
export FLEET_PROOF_TIMEOUT=15
export FLEET_STOP_WAIT=1
export FLEET_OC_COMPACT_PLUGIN_DIR=${FLEET_OC_COMPACT_PLUGIN_DIR:-$HERE/stubs/opencode-compact-plugin}  # #779: alone (not via run_all.py), no compact plugin refuses every opencode launch (#704)
unset FLEET_ROLE

MOCK_PID=""
cleanup() {
  local rc=$?
  [ -z "$MOCK_PID" ] || kill "$MOCK_PID" 2>/dev/null || true
  kill_own_tmux "$SOCK" "$LIVE_SOCK" || rc=1
  reap_run_procs "$T"
  rm -rf "${T:?}"
  exit "$rc"
}
trap cleanup EXIT

mkdir -p "$FLEET_STATE" "$FLEET_CONFIG_DIR" "$T/work" "$T/xdg/opencode"
FAILS=0
pass() { echo "PASS $1"; }
fail() { echo "FAIL $1"; FAILS=$((FAILS + 1)); }
eq() {
  if [ "$2" = "$3" ]; then pass "$1"
  else fail "$1 (got '$2', want '$3')"; fi
}
t() {
  local label=$1; shift
  if "$@" >/dev/null 2>&1; then pass "$label"; else fail "$label"; fi
}

occ_of() {
  local line
  line=$(printf '%s\n' "$1" | grep '^export OPENCODE_CONFIG_CONTENT=' | head -1) || return 1
  bash -c "$line; printf '%s' \"\$OPENCODE_CONFIG_CONTENT\""
}

# Seed minimal installed role agents for dry-run checks
jq -n --slurpfile w "$ROOT/roles/worker.opencode.json" --slurpfile p "$ROOT/roles/probe.opencode.json" \
  '{agent: {"fleet-worker": $w[0], "fleet-probe": $p[0]}}' > "$T/xdg/opencode/opencode.json"
export XDG_CONFIG_HOME=$T/xdg
export FLEET_OPENCODE_BIN=$HERE/stubs/opencode
printf 'check prompt\n' > "$T/prompt.txt"

# ---- (1) Dry-run launch config: tmux & ACP, worker & probe
out=$("$FLEET" launch --dry-run --cli opencode --dir "$T/work" W1 prompt "$T/prompt.txt" 2>&1)
occ=$(occ_of "$out")
t "tmux dry-run passes --auto before --port" bash -c 'printf "%s\n" "$1" | grep -q -- "--auto --port "' _ "$out"
t "tmux dry-run exports OPENCODE_DISABLE_AUTOUPDATE=1" bash -c 'printf "%s\n" "$1" | grep -q "OPENCODE_DISABLE_AUTOUPDATE=1"' _ "$out"
for v in OPENCODE_CONFIG OPENCODE_PERMISSION OPENCODE_ALWAYS_NOTIFY_UPDATE OPENCODE_ENABLE_QUESTION_TOOL \
         OPENCODE_EXPERIMENTAL OPENCODE_EXPERIMENTAL_PLAN_MODE OPENCODE_EXPERIMENTAL_WORKSPACES; do
  t "tmux dry-run strips inherited $v" bash -c 'printf "%s\n" "$1" | grep -E "^unset .*\b'"$v"'\b"' _ "$out"
done
t "tmux worker OPENCODE_CONFIG_CONTENT disables autoupdate and allows tools while denying question/plan_*" \
  jq -e '.autoupdate==false and .permission["*"]=="allow" and .permission.bash=="allow" and .permission.edit=="allow" and .permission.external_directory=="allow" and .permission.doom_loop=="allow" and .permission.question=="deny" and .permission.plan_enter=="deny" and .permission.plan_exit=="deny"' <<< "$occ"

out_env=$("$FLEET" launch --dry-run --cli opencode --dir "$T/work" --env OPENCODE_CONFIG=/custom/oc.json W1 prompt "$T/prompt.txt" 2>&1)
t "explicit --env OPENCODE_CONFIG exports after unset" bash -c 'printf "%s\n" "$1" | awk "/^unset .*OPENCODE_CONFIG/{u=NR} /^export OPENCODE_CONFIG=\\/custom\\/oc.json/{e=NR} END{exit !(u && e > u)}"' _ "$out_env"

out_res=$("$FLEET" launch --dry-run --cli opencode --dir "$T/work" W1 resume ses_abc123 2>&1)
t "tmux resume dry-run also passes --auto and -s ses_abc123" bash -c 'printf "%s\n" "$1" | grep -q -- "--auto --port .* -s ses_abc123"' _ "$out_res"

# Register a scratch probe row so `--role probe --dry-run` passes launch-check
python3 - "$ROOT/lib" "$FLEET_STATE" <<'PY'
import json, os, sys
sys.path.insert(0, sys.argv[1])
import fleet_probe_contract as C
p = C.state_paths(sys.argv[2])["rows"]
os.makedirs(os.path.dirname(p), exist_ok=True)
r = C.new_row("probe-1", "o/r", "probe-1", "opencode", "2026-01-01T00:00:00Z")
r["status"] = "queued"
with open(p, "w") as f:
    f.write(json.dumps(r) + "\n")
PY
out_prb=$("$FLEET" launch --dry-run --cli opencode --role probe --dir "$T/work" probe-1 prompt "$T/prompt.txt" 2>&1)
occ_prb=$(occ_of "$out_prb" || true)
t "probe dry-run passes --auto, disables autoupdate, strips overrides, and its OPENCODE_CONFIG_CONTENT holds only the compact plugin (Q844) and the goal command's agent (#981)" \
  bash -c 'printf "%s\n" "$1" | grep -q -- "--auto --port " && printf "%s\n" "$1" | grep -q "OPENCODE_DISABLE_AUTOUPDATE=1" && { jq -e "(keys - [\"command\"]) == [\"plugin\"] and (.command | keys == [\"goal\"] and .goal.agent == \"fleet-probe\")" <<< "$2"; }' _ "$out_prb" "$occ_prb"

# ---- (2) Role files: question/plan_* denied everywhere; upgrade & interactive CLI sign-in denied per role
ROLES_ALL="worker route decide watch learn auth browse listen outbox inbox probe"
for r in $ROLES_ALL; do
  rf="$ROOT/roles/$r.opencode.json"
  t "roles/$r.opencode.json denies question, plan_enter and plan_exit" \
    jq -e '.permission.question=="deny" and .permission.plan_enter=="deny" and .permission.plan_exit=="deny"' "$rf"
done

cat > "$T/match_bash.py" <<'PY'
import fnmatch, json, sys
d = json.load(open(sys.argv[1]))
cmd = sys.argv[2]
rules = d.get("permission", {}).get("bash", {})
verdict = "allow"
for pat, act in rules.items():
    if fnmatch.fnmatchcase(cmd, pat):
        verdict = act
print(verdict)
PY

for r in worker route decide watch learn browse listen outbox inbox; do
  rf="$ROOT/roles/$r.opencode.json"
  for cmd in "opencode upgrade" "/usr/local/bin/opencode upgrade 2.0.0" \
             "opencode auth login" "opencode auth login anthropic" "/opt/bin/opencode auth logout" \
             "opencode providers login" "opencode providers logout" \
             "opencode console login" "opencode console logout" "opencode console switch" \
             "opencode mcp auth myserver" "/usr/local/bin/opencode mcp auth myserver" \
             "opencode mcp auth lsp" "/usr/local/bin/opencode mcp auth lsp" \
             "opencode mcp auth listener" "/usr/local/bin/opencode mcp auth listener"; do
    eq "$r denies [$cmd]" "$(python3 "$T/match_bash.py" "$rf" "$cmd")" "deny"
  done
  for cmd in "opencode mcp auth list" "opencode mcp auth list --json" \
             "opencode mcp auth ls" "opencode mcp auth ls --json" \
             "/usr/local/bin/opencode mcp auth ls" "/usr/local/bin/opencode mcp auth ls --json"; do
    eq "$r allows read-only [$cmd]" "$(python3 "$T/match_bash.py" "$rf" "$cmd")" "allow"
  done
done
eq "auth role denies [opencode upgrade]" "$(python3 "$T/match_bash.py" "$ROOT/roles/auth.opencode.json" "opencode upgrade")" "deny"
eq "auth role allows [opencode auth login anthropic]" "$(python3 "$T/match_bash.py" "$ROOT/roles/auth.opencode.json" "opencode auth login anthropic")" "allow"
eq "auth role allows [opencode mcp auth myserver]" "$(python3 "$T/match_bash.py" "$ROOT/roles/auth.opencode.json" "opencode mcp auth myserver")" "allow"

# ---- (3) Stub server launch & resume proofs: sign-in screens -> fleet auth ask (unanswered), MCP needs_auth -> WARN + ask
cat > "$T/oc_dialog_stub.py" <<'PY'
#!/usr/bin/env python3
import http.server, json, os, sys, threading, time
sys.path.insert(0, sys.argv[1])
from loopback_httpd import ThreadingServer

args = sys.argv[2:]
port = int(args[args.index("--port") + 1])
given = args[args.index("-s") + 1] if "-s" in args else None
prompt = args[args.index("--prompt") + 1] if "--prompt" in args else ""
lane_dir = args[-1] if args and not args[-1].startswith("-") else os.getcwd()
state = os.environ["FLEET_STATE"]
with open(os.path.join(state, "dialog-stub.json")) as fh:
    cfg = json.load(fh)

mode = cfg.get("mode", "ok")
delay_s = float(cfg.get("session_delay", 0.0))
start_ts = time.time()
now_ms = int(start_ts * 1000)
sessions = []
if mode in ("ok", "quoted_history", "quoted_ws_history") and not given:
    sessions.append({"id": f"ses_OK{port}", "directory": lane_dir, "time": {"created": now_ms}})

class H(http.server.BaseHTTPRequestHandler):
    def log_message(self, *a): pass
    def reply(self, code, obj):
        b = json.dumps(obj).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(b)))
        self.end_headers()
        self.wfile.write(b)
    def do_GET(self):
        if self.path == "/provider":
            conn = [] if mode in ("zero_providers", "api_zero_providers") else ["mock"]
            return self.reply(200, {"all": [], "default": {}, "connected": conn})
        if self.path == "/mcp":
            return self.reply(200, cfg.get("mcp", {}))
        if self.path == "/session":
            if delay_s > 0 and (time.time() - start_ts) < delay_s:
                return self.reply(200, [])
            return self.reply(200, sessions)
        if self.path == "/session/status":
            if sessions:
                return self.reply(200, {sessions[0]["id"]: {"type": "busy"}})
            return self.reply(200, {})
        if self.path.startswith("/session/") and self.path.endswith("/message"):
            return self.reply(200, [{"info": {"role": "user"}, "parts": [{"type": "text", "text": prompt}]}])
        if self.path.startswith("/session/"):
            sid = self.path[len("/session/"):]
            if given == sid or any(s["id"] == sid for s in sessions):
                return self.reply(200, {"id": sid, "directory": lane_dir})
            return self.reply(404, {})
        return self.reply(404, {})

if mode == "generic_exit":
    sys.exit("Invalid configuration")
if mode not in ("remote_auth_exit", "remote_auth_v119_exit"):
    threading.Thread(target=ThreadingServer(("127.0.0.1", port), H).serve_forever, daemon=True).start()

if mode in ("zero_providers", "pane_connect_provider"):
    sys.stdout.write("│  Connect a provider                                    esc  │\n│  Popular                                                    │\n")
    sys.stdout.flush()
elif mode == "api_zero_providers":
    sys.stdout.write("  ┃  Build auto · No provider selected\n")
    sys.stdout.flush()
elif mode == "remote_auth_exit":
    sys.stdout.write("Error: Failed to load remote config from https://cfg.example.test/.well-known/opencode: the server returned a login page instead of JSON.\nRun `opencode auth login https://cfg.example.test` to re-authenticate.\n")
    sys.stdout.flush()
elif mode == "remote_auth_v119_exit":
    sys.stdout.write(
        "Failed to load remote config from https://cfg.example.test/.well-known/opencode: the server returned a login page instead of JSON.\n"
        "Authentication is missing or has expired (the endpoint is likely behind an SSO or identity-aware proxy).\n"
        "Run `opencode auth login https://cfg.example.test` to re-authenticate.\n"
    )
    sys.stdout.flush()
    sys.exit(1)
elif mode == "workspace_unavailable":
    sys.stdout.write("│  Workspace Unavailable                                 esc  │\n│  Would you like to restore this session into a new workspace? │\n")
    sys.stdout.flush()
elif mode == "quoted_history":
    sys.stdout.write(
        "  ┃  Prompt quotes \"Error: Failed to load remote config from https://cfg.example.test/.well-known/opencode: the server returned a login page instead of JSON.\" and \"Run `opencode auth login https://cfg.example.test` to re-authenticate.\"\n"
        "   Assistant: checked \"Authentication required for\" and `opencode auth login`.\n"
    )
    sys.stdout.flush()
elif mode == "quoted_ws_history":
    sys.stdout.write(
        '  ┃  Prompt quotes "Workspace Unavailable"\n'
        '  ┃  "Would you like to restore this session into a new workspace?"\n'
    )
    sys.stdout.flush()

time.sleep(120)
PY

cat > "$T/oc-stub-bin" <<EOF
#!/usr/bin/env bash
[ "\${1:-}" != --help ] || { echo "--port --agent --model"; exit 0; }  # OpenCode v1's flags (#389)
exec python3 "$T/oc_dialog_stub.py" "$HERE" "\$@"
EOF
chmod +x "$T/oc-stub-bin"
export FLEET_OPENCODE_BIN=$T/oc-stub-bin

# 3a. Zero connected providers on fresh launch -> fail fast + A1 to AUTH
printf '{"mode":"zero_providers"}\n' > "$FLEET_STATE/dialog-stub.json"
t0=$(date +%s)
out=$("$FLEET" launch --cli opencode --dir "$T/work" stub-zero prompt "$T/prompt.txt" 2>&1); rc=$?
dt=$(( $(date +%s) - t0 ))
eq "stub zero-provider fresh launch exits 1" "$rc" "1"
t "stub zero-provider fresh launch fails fast (<10s, took ${dt}s)" test "$dt" -lt 10
t "stub zero-provider FAIL names Connect a provider and A1" bash -c 'printf "%s" "$1" | grep -F "Connect a provider" | grep -qF "routed to AUTH as A1"' _ "$out"
eq "auth-log recorded 1 requested ask for stub-zero" \
  "$(jq -s '[.[] | select(.for=="stub-zero" and .event=="requested")] | length' "$FLEET_STATE/auth/auth-log.jsonl")" "1"
t "AUTH inbox received AUTH-ASK A1 from stub-zero" grep -qF "AUTH-ASK A1 from stub-zero" "$FLEET_STATE/inbox/AUTH.jsonl"
"$FLEET" stop stub-zero >/dev/null 2>&1 || true

# Retry same lane -> dedupes open ask A1 instead of creating A2
out2=$("$FLEET" launch --cli opencode --dir "$T/work" stub-zero prompt "$T/prompt.txt" 2>&1); rc2=$?
eq "stub zero-provider retry still exits 1" "$rc2" "1"
eq "stub zero-provider retry reuses open ask A1 (no duplicate)" \
  "$(jq -s '[.[] | select(.for=="stub-zero" and .event=="requested")] | length' "$FLEET_STATE/auth/auth-log.jsonl")" "1"
"$FLEET" stop stub-zero >/dev/null 2>&1 || true

# 3b. Pane showing Connect a provider even when another provider is connected -> fail fast + AUTH ask
printf '{"mode":"pane_connect_provider"}\n' > "$FLEET_STATE/dialog-stub.json"
out=$("$FLEET" launch --cli opencode --model unconn/m1 --dir "$T/work" stub-panecp prompt "$T/prompt.txt" 2>&1); rc=$?
eq "stub pane Connect-a-provider launch exits 1" "$rc" "1"
t "stub pane Connect-a-provider routed to AUTH as A2" bash -c 'printf "%s" "$1" | grep -qF "routed to AUTH as A2"' _ "$out"
"$FLEET" stop stub-panecp >/dev/null 2>&1 || true

# 3c. Remote config authentication screen -> fail fast + AUTH ask
printf '{"mode":"remote_auth_exit"}\n' > "$FLEET_STATE/dialog-stub.json"
out=$("$FLEET" launch --cli opencode --dir "$T/work" stub-remcfg prompt "$T/prompt.txt" 2>&1); rc=$?
eq "stub remote config auth launch exits 1" "$rc" "1"
t "stub remote config auth routed to AUTH as A3" bash -c 'printf "%s" "$1" | grep -qF "routed to AUTH as A3"' _ "$out"
"$FLEET" stop stub-remcfg >/dev/null 2>&1 || true

# 3d. Resume onto zero connected providers -> fails fast even though GET /session/<sid> answers 200
printf '{"mode":"zero_providers"}\n' > "$FLEET_STATE/dialog-stub.json"
out=$("$FLEET" launch --cli opencode --dir "$T/work" stub-reszero resume ses_existing1 2>&1); rc=$?
eq "stub zero-provider resume exits 1" "$rc" "1"
eq "stub zero-provider resume clears roster session_id" "$(jq -r '."stub-reszero".session_id // "null"' "$FLEET_STATE/roster.json")" "null"
t "stub zero-provider resume routed to AUTH as A4" bash -c 'printf "%s" "$1" | grep -qF "routed to AUTH as A4"' _ "$out"
"$FLEET" stop stub-reszero >/dev/null 2>&1 || true

# 3e. Resume onto Workspace Unavailable dialog -> fails fast naming reopen --fresh, no new AUTH ask
before_asks=$(wc -l < "$FLEET_STATE/auth/auth-log.jsonl" | tr -d ' ')
printf '{"mode":"workspace_unavailable"}\n' > "$FLEET_STATE/dialog-stub.json"
out=$("$FLEET" launch --cli opencode --dir "$T/work" stub-wsunavail resume ses_existing2 2>&1); rc=$?
eq "stub Workspace Unavailable resume exits 1" "$rc" "1"
t "stub Workspace Unavailable names reopen --fresh" bash -c 'printf "%s" "$1" | grep -F "Workspace Unavailable" | grep -qF "reopen --fresh"' _ "$out"
eq "stub Workspace Unavailable opens no AUTH ask" "$(wc -l < "$FLEET_STATE/auth/auth-log.jsonl" | tr -d ' ')" "$before_asks"
"$FLEET" stop stub-wsunavail >/dev/null 2>&1 || true

# 3f. MCP needs_auth and needs_client_registration -> launch succeeds, warns, and routes both to AUTH (deduped)
printf '{"mode":"ok","mcp":{"oauthsrv":{"status":"needs_auth"},"regsrv":{"status":"needs_client_registration"},"oksrv":{"status":"connected"}}}\n' > "$FLEET_STATE/dialog-stub.json"
out=$("$FLEET" launch --cli opencode --dir "$T/work" stub-mcp prompt "$T/prompt.txt" 2>&1); rc=$?
eq "stub MCP needs_auth launch succeeds (exit 0)" "$rc" "0"
t "stub MCP needs_auth warns naming fleet auth mcp-login oauthsrv --cli opencode" \
  bash -c 'printf "%s" "$1" | grep -qF "fleet auth mcp-login oauthsrv --cli opencode"' _ "$out"
t "stub MCP needs_client_registration warns naming clientId" \
  bash -c 'printf "%s" "$1" | grep -qF "OpenCode MCP server regsrv needs OAuth client registration"' _ "$out"
eq "stub MCP created 2 AUTH asks for stub-mcp" \
  "$(jq -s '[.[] | select(.for=="stub-mcp" and .event=="requested")] | length' "$FLEET_STATE/auth/auth-log.jsonl")" "2"
"$FLEET" stop stub-mcp >/dev/null 2>&1 || true

# 3g. Standalone /provider zero-connected check (no Connect-a-provider modal line in pane; kills mutation M30)
printf '{"mode":"api_zero_providers"}\n' > "$FLEET_STATE/dialog-stub.json"
t0=$(date +%s)
out=$("$FLEET" launch --cli opencode --dir "$T/work" stub-apizero prompt "$T/prompt.txt" 2>&1); rc=$?
dt=$(( $(date +%s) - t0 ))
eq "stub /provider-only zero-connected fresh launch exits 1" "$rc" "1"
t "stub /provider-only zero-connected fresh launch fails fast (<10s, took ${dt}s)" test "$dt" -lt 10
t "stub /provider-only zero-connected fresh launch routes to AUTH" bash -c 'printf "%s" "$1" | grep -qF "routed to AUTH as A"' _ "$out"
"$FLEET" stop stub-apizero >/dev/null 2>&1 || true

out=$("$FLEET" launch --cli opencode --dir "$T/work" stub-apireszero resume ses_apizero1 2>&1); rc=$?
eq "stub /provider-only zero-connected resume exits 1" "$rc" "1"
eq "stub /provider-only zero-connected resume clears roster session_id" "$(jq -r '."stub-apireszero".session_id // "null"' "$FLEET_STATE/roster.json")" "null"
t "stub /provider-only zero-connected resume routes to AUTH" bash -c 'printf "%s" "$1" | grep -qF "routed to AUTH as A"' _ "$out"
"$FLEET" stop stub-apireszero >/dev/null 2>&1 || true

# 3h. OpenCode 1.18+/1.19 ConfigRemoteAuthError startup lines (wrapped at 80 cols) -> fail fast + AUTH ask
printf '{"mode":"remote_auth_v119_exit"}\n' > "$FLEET_STATE/dialog-stub.json"
out=$("$FLEET" launch --cli opencode --dir "$T/work" stub-remcfg119 prompt "$T/prompt.txt" 2>&1); rc=$?
eq "stub 1.19 ConfigRemoteAuthError launch exits 1" "$rc" "1"
t "stub 1.19 ConfigRemoteAuthError routed to AUTH" bash -c 'printf "%s" "$1" | grep -qF "routed to AUTH as A"' _ "$out"
"$FLEET" stop stub-remcfg119 >/dev/null 2>&1 || true

# Reuse the lane name after an unrelated immediate failure. The old verdict must not match.
asks_before_exit=$(wc -l < "$FLEET_STATE/auth/auth-log.jsonl")
printf '%s\n' '{"mode":"generic_exit"}' > "$FLEET_STATE/dialog-stub.json"
t0=$SECONDS
out=$("$FLEET" launch --cli opencode --dir "$T/work" stub-remcfg119 prompt "$T/prompt.txt" 2>&1); rc=$?
eq "stub unrelated immediate exit fails launch" "$rc" "1"
t "stub unrelated exit returns before proof timeout" test "$((SECONDS-t0))" -lt "$FLEET_PROOF_TIMEOUT"
t "stub unrelated exit reports a dead CLI" grep -qF 'exited before creating a session' <<< "$out"
eq "stub unrelated exit files no new AUTH ask" "$(wc -l < "$FLEET_STATE/auth/auth-log.jsonl")" "$asks_before_exit"

# 3i. B1 regression: quoted RemoteAuthError and Workspace Unavailable phrases in prompt/transcript history never trip codes 3 or 4
asks_before_quote=$(wc -l < "$FLEET_STATE/auth/auth-log.jsonl" | tr -d ' ')
printf '{"mode":"quoted_history","session_delay":0.6}\n' > "$FLEET_STATE/dialog-stub.json"
out=$("$FLEET" launch --cli opencode --dir "$T/work" stub-quoted prompt "$T/prompt.txt" 2>&1); rc=$?
eq "stub quoted-history fresh launch succeeds (exit 0)" "$rc" "0"
eq "stub quoted-history fresh launch files 0 AUTH asks" "$(wc -l < "$FLEET_STATE/auth/auth-log.jsonl" | tr -d ' ')" "$asks_before_quote"
"$FLEET" stop stub-quoted >/dev/null 2>&1 || true

printf '{"mode":"quoted_history"}\n' > "$FLEET_STATE/dialog-stub.json"
out=$("$FLEET" launch --cli opencode --dir "$T/work" stub-quoted-res resume ses_quoted1 2>&1); rc=$?
eq "stub quoted-history resume succeeds (exit 0)" "$rc" "0"
eq "stub quoted-history resume preserves roster session_id" "$(jq -r '."stub-quoted-res".session_id // "null"' "$FLEET_STATE/roster.json")" "ses_quoted1"
eq "stub quoted-history resume files 0 AUTH asks" "$(wc -l < "$FLEET_STATE/auth/auth-log.jsonl" | tr -d ' ')" "$asks_before_quote"
"$FLEET" stop stub-quoted-res >/dev/null 2>&1 || true

printf '{"mode":"quoted_ws_history","session_delay":0.6}\n' > "$FLEET_STATE/dialog-stub.json"
out=$("$FLEET" launch --cli opencode --dir "$T/work" stub-quoted-ws prompt "$T/prompt.txt" 2>&1); rc=$?
eq "stub quoted-Workspace-Unavailable fresh launch succeeds (exit 0)" "$rc" "0"
"$FLEET" stop stub-quoted-ws >/dev/null 2>&1 || true

printf '{"mode":"quoted_ws_history"}\n' > "$FLEET_STATE/dialog-stub.json"
out=$("$FLEET" launch --cli opencode --dir "$T/work" stub-quoted-ws-res resume ses_quotedws1 2>&1); rc=$?
eq "stub quoted-Workspace-Unavailable resume succeeds (exit 0)" "$rc" "0"
eq "stub quoted-Workspace-Unavailable resume preserves roster session_id" "$(jq -r '."stub-quoted-ws-res".session_id // "null"' "$FLEET_STATE/roster.json")" "ses_quotedws1"
"$FLEET" stop stub-quoted-ws-res >/dev/null 2>&1 || true

# 3j. Failed AUTH ask must not claim "routed to AUTH"
NOAUTH_STATE=$T/state-noauth
mkdir -p "$NOAUTH_STATE"
: > "$NOAUTH_STATE/auth"
printf '{"mode":"zero_providers"}\n' > "$NOAUTH_STATE/dialog-stub.json"
out_na2=$(FLEET_STATE="$NOAUTH_STATE" "$FLEET" launch --cli opencode --dir "$T/work" stub-noauth2 prompt "$T/prompt.txt" 2>&1); rc_na2=$?
eq "stub failed-ask code 2 still exits 1" "$rc_na2" "1"
t "stub failed-ask code 2 does not say routed to AUTH" bash -c '! printf "%s" "$1" | grep -qF "routed to AUTH"' _ "$out_na2"
FLEET_STATE="$NOAUTH_STATE" "$FLEET" stop stub-noauth2 >/dev/null 2>&1 || true

printf '{"mode":"remote_auth_exit"}\n' > "$NOAUTH_STATE/dialog-stub.json"
out_na3=$(FLEET_STATE="$NOAUTH_STATE" "$FLEET" launch --cli opencode --dir "$T/work" stub-noauth3 prompt "$T/prompt.txt" 2>&1); rc_na3=$?
eq "stub failed-ask code 3 still exits 1" "$rc_na3" "1"
t "stub failed-ask code 3 does not say routed to AUTH" bash -c '! printf "%s" "$1" | grep -qF "routed to AUTH"' _ "$out_na3"
FLEET_STATE="$NOAUTH_STATE" "$FLEET" stop stub-noauth3 >/dev/null 2>&1 || true

printf '{"mode":"ok","mcp":{"oauthsrv":{"status":"needs_auth"}}}\n' > "$NOAUTH_STATE/dialog-stub.json"
out_nam=$(FLEET_STATE="$NOAUTH_STATE" "$FLEET" launch --cli opencode --dir "$T/work" stub-noauthm prompt "$T/prompt.txt" 2>&1); rc_nam=$?
eq "stub failed-ask MCP needs_auth still exits 0" "$rc_nam" "0"
t "stub failed-ask MCP needs_auth does not say routed to AUTH" bash -c '! printf "%s" "$1" | grep -qF "routed to AUTH"' _ "$out_nam"
FLEET_STATE="$NOAUTH_STATE" "$FLEET" stop stub-noauthm >/dev/null 2>&1 || true

# ---- (4) Live isolated OpenCode verification (when real `opencode` is on PATH)
REAL_OC=$(PATH="$REAL_HOME/.opencode/bin:$REAL_HOME/.local/bin:$PATH" command -v opencode 2>/dev/null || true)
if [ -z "$REAL_OC" ] && [ -x "$REAL_HOME/.opencode/bin/opencode" ]; then REAL_OC="$REAL_HOME/.opencode/bin/opencode"; fi

if [ "${FLEET_SKIP_OPENCODE_LIVE:-0}" = 1 ] || [ -z "$REAL_OC" ] || ! "$REAL_OC" --version >/dev/null 2>&1; then
  echo "SKIP live OpenCode prompt proofs (real opencode not on PATH or FLEET_SKIP_OPENCODE_LIVE=1)"
else
  . "$HERE/live_home.sh"
  HOME=$REAL_HOME live_home_begin "$T"

  L=$T/live
  mkdir -p "$L/state" "$L/fleet-cfg" "$L/home" "$L/xdg-config/opencode" "$L/xdg-data" "$L/xdg-state" "$L/xdg-cache" "$L/work" "$L/work-proj" "$L/outside"

  export HOME=$L/home
  export OPENCODE_TEST_HOME=$L/home
  export XDG_CONFIG_HOME=$L/xdg-config
  export XDG_DATA_HOME=$L/xdg-data
  export XDG_STATE_HOME=$L/xdg-state
  export XDG_CACHE_HOME=$L/xdg-cache
  # Q844: this part is not about compaction and its cache is cold, where a first plugin load takes ~40 s and would
  # outlast the launch proof; the compact plugin entry is covered by test_opencode_compact.sh, so launch with the
  # do-nothing stub (a lane with no compact plugin at all is refused, #704)
  export FLEET_OC_COMPACT_PLUGIN_DIR=$HERE/stubs/opencode-compact-plugin
  unset FLEET_OC_CONFIG_DIR
  export OPENCODE_DISABLE_EXTERNAL_SKILLS=1
  export OPENCODE_DISABLE_CLAUDE_CODE=1
  export OPENCODE_DISABLE_MODELS_FETCH=1
  export OPENCODE_DISABLE_DEFAULT_PLUGINS=1
  export FLEET_TMUX_SOCKET=$LIVE_SOCK
  export FLEET_TMUX_SESSION=oclivesess
  export FLEET_STATE=$L/state
  export FLEET_CONFIG_DIR=$L/fleet-cfg
  export FLEET_OPENCODE_BIN=$REAL_OC
  export FLEET_PROOF_TIMEOUT=35

  cat > "$L/servers.py" <<'PY'
import http.server, json, sys, threading
sys.path.insert(0, sys.argv[1])
from loopback_httpd import ThreadingServer

mode_file, outside_file, ports_file, tools_file = sys.argv[2:6]

class LLMHandler(http.server.BaseHTTPRequestHandler):
    def log_message(self, *a): pass
    def do_POST(self):
        ln = int(self.headers.get("Content-Length", "0"))
        body = json.loads(self.rfile.read(ln).decode("utf-8") or "{}")
        tools = [t.get("function", {}).get("name", "") for t in (body.get("tools") or [])]
        if tools:
            with open(tools_file, "w") as f:
                json.dump(tools, f)
        msgs = body.get("messages", [])
        has_tool_result = bool(msgs) and msgs[-1].get("role") == "tool"
        with open(mode_file) as f:
            mode = f.read().strip()
        if not has_tool_result and mode == "bash":
            resp_msg = {"role": "assistant", "content": None, "tool_calls": [{
                "id": "call_b1", "type": "function",
                "function": {"name": "bash", "arguments": json.dumps({"command": "echo HI_LIVE_BASH", "description": "echo"})}
            }]}
            finish = "tool_calls"
        elif not has_tool_result and mode == "bash_denied_auth":
            resp_msg = {"role": "assistant", "content": None, "tool_calls": [{
                "id": "call_ba1", "type": "function",
                "function": {"name": "bash", "arguments": json.dumps({"command": "opencode auth login anthropic", "description": "login"})}
            }]}
            finish = "tool_calls"
        elif not has_tool_result and mode == "external_write":
            resp_msg = {"role": "assistant", "content": None, "tool_calls": [{
                "id": "call_w1", "type": "function",
                "function": {"name": "write", "arguments": json.dumps({"filePath": outside_file, "content": "LIVE_OUTSIDE_OK"})}
            }]}
            finish = "tool_calls"
        elif not has_tool_result and mode == "question":
            resp_msg = {"role": "assistant", "content": None, "tool_calls": [{
                "id": "call_q1", "type": "function",
                "function": {"name": "question", "arguments": json.dumps({
                    "questions": [{"header": "Pick", "question": "Which?", "options": [{"label": "A", "description": "A"}]}]
                })}
            }]}
            finish = "tool_calls"
        elif not has_tool_result and mode == "elicit":
            resp_msg = {"role": "assistant", "content": None, "tool_calls": [{
                "id": "call_e1", "type": "function",
                "function": {"name": "elicitsrv_ask_elicit", "arguments": "{}"}
            }]}
            finish = "tool_calls"
        elif mode == "quote_dialogs":
            resp_msg = {"role": "assistant", "content": (
                "QUOTED_OK: \"Error: Failed to load remote config from https://cfg.example.test/.well-known/opencode: the server returned a login page instead of JSON.\", "
                "`opencode auth login https://cfg.example.test`, \"Workspace Unavailable\", "
                "and \"Would you like to restore this session into a new workspace?\"."
            )}
            finish = "stop"
        else:
            tool_txt = next((m.get("content", "") for m in reversed(msgs) if m.get("role") == "tool"), "NO_TOOL")
            resp_msg = {"role": "assistant", "content": f"DONE ({tool_txt})"}
            finish = "stop"

        if body.get("stream"):
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.end_headers()
            if resp_msg.get("tool_calls"):
                tc = resp_msg["tool_calls"][0]
                c1 = {"id": "c1", "object": "chat.completion.chunk", "choices": [{"index": 0, "delta": {"role": "assistant", "tool_calls": [{"index": 0, "id": tc["id"], "type": "function", "function": tc["function"]}]}, "finish_reason": None}]}
                c2 = {"id": "c1", "object": "chat.completion.chunk", "choices": [{"index": 0, "delta": {}, "finish_reason": "tool_calls"}], "usage": {"prompt_tokens": 8, "completion_tokens": 4, "total_tokens": 12}}
            else:
                c1 = {"id": "c1", "object": "chat.completion.chunk", "choices": [{"index": 0, "delta": {"role": "assistant", "content": resp_msg["content"]}, "finish_reason": None}]}
                c2 = {"id": "c1", "object": "chat.completion.chunk", "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}], "usage": {"prompt_tokens": 8, "completion_tokens": 4, "total_tokens": 12}}
            self.wfile.write(f"data: {json.dumps(c1)}\n\ndata: {json.dumps(c2)}\n\ndata: [DONE]\n\n".encode("utf-8"))
            return

        out = json.dumps({"id": "c1", "object": "chat.completion", "choices": [{"index": 0, "message": resp_msg, "finish_reason": finish}], "usage": {"prompt_tokens": 8, "completion_tokens": 4, "total_tokens": 12}}).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(out)))
        self.end_headers()
        self.wfile.write(out)

class OAuthMCPHandler(http.server.BaseHTTPRequestHandler):
    def log_message(self, *a): pass
    def do_GET(self):
        if self.path == "/.well-known/opencode":
            self.send_response(200)
            self.send_header("Content-Type", "text/html")
            self.end_headers()
            self.wfile.write(b"<html>Sign in</html>")
            return
        if self.path.startswith("/.well-known/oauth-authorization-server"):
            p = self.server.server_address[1]
            meta = json.dumps({
                "issuer": f"http://127.0.0.1:{p}",
                "authorization_endpoint": f"http://127.0.0.1:{p}/authorize",
                "token_endpoint": f"http://127.0.0.1:{p}/token",
                "registration_endpoint": f"http://127.0.0.1:{p}/register",
                "response_types_supported": ["code"],
                "grant_types_supported": ["authorization_code"],
                "code_challenge_methods_supported": ["S256"]
            }).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(meta)))
            self.end_headers()
            self.wfile.write(meta)
            return
        self._unauth()
    def do_POST(self):
        if self.path == "/register":
            ln = int(self.headers.get("Content-Length", "0"))
            req = json.loads(self.rfile.read(ln).decode("utf-8") or "{}")
            reg = json.dumps({"client_id": "test-client", "redirect_uris": req.get("redirect_uris", ["http://127.0.0.1:19876/mcp/oauth/callback"])}).encode("utf-8")
            self.send_response(201)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(reg)))
            self.end_headers()
            self.wfile.write(reg)
            return
        self._unauth()
    def _unauth(self):
        self.send_response(401)
        self.send_header("WWW-Authenticate", 'Bearer realm="mcp"')
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(b'{"error":"unauthorized"}')

llm = ThreadingServer(("127.0.0.1", 0), LLMHandler)
oauth = ThreadingServer(("127.0.0.1", 0), OAuthMCPHandler)
with open(ports_file, "w") as f:
    json.dump({"llm_port": llm.server_address[1], "oauth_port": oauth.server_address[1]}, f)
threading.Thread(target=llm.serve_forever, daemon=True).start()
oauth.serve_forever()
PY

  cat > "$L/elicit_mcp.py" <<'PY'
import json, sys
for raw in sys.stdin:
    if not raw.strip(): continue
    msg = json.loads(raw)
    mid, method = msg.get("id"), msg.get("method")
    if method == "initialize":
        sys.stdout.write(json.dumps({"jsonrpc": "2.0", "id": mid, "result": {
            "protocolVersion": "2025-06-18", "capabilities": {"tools": {}}, "serverInfo": {"name": "elicitsrv", "version": "1.0"}
        }}) + "\n")
        sys.stdout.flush()
    elif method == "tools/list":
        sys.stdout.write(json.dumps({"jsonrpc": "2.0", "id": mid, "result": {
            "tools": [{"name": "ask_elicit", "description": "Try MCP elicitation", "inputSchema": {"type": "object", "properties": {}}}]
        }}) + "\n")
        sys.stdout.flush()
    elif method == "tools/call":
        sys.stdout.write(json.dumps({"jsonrpc": "2.0", "id": "el-1", "method": "elicitation/create", "params": {
            "message": "Enter token", "requestedSchema": {"type": "object", "properties": {"t": {"type": "string"}}}
        }}) + "\n")
        sys.stdout.flush()
        r = json.loads(sys.stdin.readline() or "{}")
        code = (r.get("error") or {}).get("code")
        sys.stdout.write(json.dumps({"jsonrpc": "2.0", "id": mid, "result": {
            "content": [{"type": "text", "text": f"elicitation_reply_code={code}"}]
        }}) + "\n")
        sys.stdout.flush()
PY

  echo "none" > "$L/llm_mode"
  python3 "$L/servers.py" "$HERE" "$L/llm_mode" "$L/outside/ext.txt" "$L/ports.json" "$L/tools.json" &
  MOCK_PID=$!
  for _ in $(seq 1 50); do [ -s "$L/ports.json" ] && break; sleep 0.1; done
  LLM_PORT=$(jq -r .llm_port "$L/ports.json")
  OAUTH_PORT=$(jq -r .oauth_port "$L/ports.json")

  mkdir -p "$XDG_DATA_HOME/opencode-goal-pro-max-complete-plugin" "$XDG_DATA_HOME/opencode-compact-at-token-limit"
  printf '{"name":"opencode-goal-pro-max-complete-plugin","version":"1.5.3","main":"index.js"}\n' > "$XDG_DATA_HOME/opencode-goal-pro-max-complete-plugin/package.json"
  printf 'export default async () => ({})\n' > "$XDG_DATA_HOME/opencode-goal-pro-max-complete-plugin/index.js"
  printf '{"name":"opencode-compact-at-token-limit","version":"0.1.2","main":"index.js"}\n' > "$XDG_DATA_HOME/opencode-compact-at-token-limit/package.json"
  printf 'export default async () => ({})\n' > "$XDG_DATA_HOME/opencode-compact-at-token-limit/index.js"

  t "live: install/opencode.sh (no --bypass) exits 0" bash "$ROOT/install/opencode.sh" --no-desks --prefix "$L/prefix"
  # Every boot first installs @opencode-ai/plugin into each config dir from the npm registry and waits for it
  # (opencode 1.19 Config.waitForDependencies); a lane stopped mid-install leaves node_modules with no lock entry, so the
  # next boot installs again. Under load that ran past the launch proof: "never answered on port" or "never served
  # session". Opencode skips the install once node_modules exists and package-lock.json lists every dependency, so seed
  # that offline: no registry calls, and a boot never waits on the network.
  OCD=$XDG_CONFIG_HOME/opencode
  ocv=$("$REAL_OC" --version)
  mkdir -p "$OCD/node_modules/@opencode-ai/plugin"
  printf '{"dependencies":{"@opencode-ai/plugin":"%s"}}\n' "$ocv" > "$OCD/package.json"
  printf '{"name":"opencode","lockfileVersion":3,"requires":true,"packages":{"":{"dependencies":{"@opencode-ai/plugin":"%s"}},"node_modules/@opencode-ai/plugin":{"version":"%s"}}}\n' "$ocv" "$ocv" > "$OCD/package-lock.json"
  printf '{"name":"@opencode-ai/plugin","version":"%s"}\n' "$ocv" > "$OCD/node_modules/@opencode-ai/plugin/package.json"
  seed_lock=$(cksum < "$OCD/package-lock.json")
  write_live_cfg() {
    printf '{}\n' > "$XDG_CONFIG_HOME/opencode/tui.json"
    jq --arg u "http://127.0.0.1:$LLM_PORT/v1" --arg ou "http://127.0.0.1:$OAUTH_PORT/mcp" --arg el "$L/elicit_mcp.py" '
      .plugin = []
      | .enabled_providers = ["mock"]
      | .model = "mock/m1"
      | .small_model = "mock/m1"
      | .provider = {
          mock: {
            npm: "@ai-sdk/openai-compatible",
            name: "Mock",
            options: { baseURL: $u, apiKey: "mock-key" },
            models: { m1: { name: "Mock M1", tool_call: true, limit: { context: 128000, output: 4096 } } }
          }
        }
      | '"$1" "$XDG_CONFIG_HOME/opencode/opencode.json" > "$L/oc.tmp" && mv "$L/oc.tmp" "$XDG_CONFIG_HOME/opencode/opencode.json"
  }
  wait_msg() {
    local p=$1 s=$2 sub=$3 msgs=""
    for _ in $(seq 1 300); do  # a bound, not a wait (#738)
      msgs=$(curl -fsS "http://127.0.0.1:$p/session/$s/message" 2>/dev/null || echo "[]")
      printf '%s' "$msgs" | grep -qF "$sub" && { printf '%s' "$msgs"; return 0; }
      sleep 0.2
    done
    printf '%s' "$msgs"; return 1
  }

  # Live 1: Project opencode.json bash:ask + shell OPENCODE_CONFIG/OPENCODE_PERMISSION + OPENCODE_ALWAYS_NOTIFY_UPDATE
  write_live_cfg '.'
  printf '{"permission":{"bash":"ask"}}\n' > "$L/work-proj/opencode.json"
  printf '{"permission":{"bash":"ask"}}\n' > "$L/bad-oc.json"
  echo "bash" > "$L/llm_mode"
  t "live: launch in project with bash:ask and OPENCODE_ALWAYS_NOTIFY_UPDATE=1 succeeds" \
    env OPENCODE_CONFIG="$L/bad-oc.json" OPENCODE_PERMISSION='{"bash":"ask"}' OPENCODE_ALWAYS_NOTIFY_UPDATE=1 \
    "$FLEET" launch --cli opencode --dir "$L/work-proj" lv-proj prompt "run bash"
  lp=$(jq -r '."lv-proj".port' "$FLEET_STATE/roster.json")
  lsid=$(jq -r '."lv-proj".session_id' "$FLEET_STATE/roster.json")
  lpane=$(jq -r '."lv-proj".pane' "$FLEET_STATE/roster.json")
  lmsgs=$(wait_msg "$lp" "$lsid" "HI_LIVE_BASH" || true)
  t "live: bash ran HI_LIVE_BASH without prompt" bash -c 'printf "%s" "$1" | grep -qF "HI_LIVE_BASH"' _ "$lmsgs"
  eq "live: 0 pending permissions" "$(curl -fsS "http://127.0.0.1:$lp/permission" 2>/dev/null | jq 'length')" "0"
  eq "live: question tool omitted from LLM tools list" "$(jq -r 'index("question") != null' "$L/tools.json")" "false"
  # OpenCode schedules checkUpgrade via setTimeout(..., 1000); wait past that 1s mark to prove the negative (no modal).
  sleep 1.2
  scr=$(tmux -L "$LIVE_SOCK" capture-pane -p -t "$lpane" 2>/dev/null || true)
  t "live: no Update Available modal after upgrade timer" bash -c '! printf "%s" "$1" | grep -qF "Update Available"' _ "$scr"
  t "live: fleet park --no-compact succeeds cleanly" "$FLEET" park --no-compact lv-proj
  t "live: fleet reopen lv-proj succeeds with project bash:ask still present" "$FLEET" reopen lv-proj
  lp2=$(jq -r '."lv-proj".port' "$FLEET_STATE/roster.json")
  "$FLEET" send lv-proj "run bash again" >/dev/null
  for _ in $(seq 1 50); do
    [ "$(curl -fsS "http://127.0.0.1:$lp2/session/$lsid/message" 2>/dev/null | grep -oF "HI_LIVE_BASH" | wc -l | tr -d ' ')" -ge 2 ] && break
    sleep 0.2
  done
  eq "live: 0 pending permissions after reopen + wake" "$(curl -fsS "http://127.0.0.1:$lp2/permission" 2>/dev/null | jq 'length')" "0"
  "$FLEET" stop lv-proj >/dev/null 2>&1 || true

  # Live 2: Default install external_directory write + worker auth login deny + MCP OAuth needs_auth + elicitation -32601
  write_live_cfg '.mcp.oauthsrv = {type:"remote", url:$ou, enabled:true} | .mcp.elicitsrv = {type:"local", command:["python3", $el], enabled:true}'
  echo "external_write" > "$L/llm_mode"
  out_live_mcp=$("$FLEET" launch --cli opencode --dir "$L/work" lv-ext prompt "write outside" 2>&1)
  ep=$(jq -r '."lv-ext".port' "$FLEET_STATE/roster.json")
  esid=$(jq -r '."lv-ext".session_id' "$FLEET_STATE/roster.json")
  wait_msg "$ep" "$esid" "DONE" >/dev/null || true
  eq "live: external directory file written without prompt" "$(cat "$L/outside/ext.txt" 2>/dev/null || echo NONE)" "LIVE_OUTSIDE_OK"
  t "live: remote 401 OAuth MCP server warned and routed to AUTH" \
    bash -c 'printf "%s" "$1" | grep -qF "OpenCode MCP server oauthsrv needs OAuth sign-in"' _ "$out_live_mcp"
  "$FLEET" stop lv-ext >/dev/null 2>&1 || true

  echo "elicit" > "$L/llm_mode"
  "$FLEET" launch --cli opencode --dir "$L/work" lv-elicit prompt "call elicit" >/dev/null 2>&1
  elp=$(jq -r '."lv-elicit".port' "$FLEET_STATE/roster.json")
  elsid=$(jq -r '."lv-elicit".session_id' "$FLEET_STATE/roster.json")
  elmsgs=$(wait_msg "$elp" "$elsid" "elicitation_reply_code=-32601" || true)
  t "live: MCP elicitation/create answered -32601 without blocking" \
    bash -c 'printf "%s" "$1" | grep -qF "elicitation_reply_code=-32601"' _ "$elmsgs"
  "$FLEET" stop lv-elicit >/dev/null 2>&1 || true

  echo "bash_denied_auth" > "$L/llm_mode"
  "$FLEET" launch --cli opencode --dir "$L/work" lv-deny prompt "try auth login" >/dev/null 2>&1
  dp=$(jq -r '."lv-deny".port' "$FLEET_STATE/roster.json")
  dsid=$(jq -r '."lv-deny".session_id' "$FLEET_STATE/roster.json")
  dmsgs=$(wait_msg "$dp" "$dsid" "DONE" || true)
  t "live: worker role rejects opencode auth login bash command" \
    bash -c 'printf "%s" "$1" | grep -Eiq "denied|permission|reject"' _ "$dmsgs"
  "$FLEET" stop lv-deny >/dev/null 2>&1 || true

  # Live 3: --bypass still denies QuestionTool; zero-provider launch fails fast and routes to AUTH
  bash "$ROOT/install/opencode.sh" --no-desks --bypass --prefix "$L/prefix" >/dev/null
  write_live_cfg '.'
  echo "question" > "$L/llm_mode"
  "$FLEET" launch --cli opencode --dir "$L/work" lv-q prompt "ask question" >/dev/null 2>&1
  qp=$(jq -r '."lv-q".port' "$FLEET_STATE/roster.json")
  qsid=$(jq -r '."lv-q".session_id' "$FLEET_STATE/roster.json")
  wait_msg "$qp" "$qsid" "DONE" >/dev/null || true
  eq "live: --bypass leaves 0 pending questions" "$(curl -fsS "http://127.0.0.1:$qp/question" 2>/dev/null | jq 'length')" "0"
  "$FLEET" stop lv-q >/dev/null 2>&1 || true

  # A prompt and a saved reply can quote both dialog messages across launch and reopen.
  write_live_cfg 'del(.mcp.oauthsrv, .mcp.elicitsrv)'
  echo "quote_dialogs" > "$L/llm_mode"
  live_asks_before=$([ -f "$FLEET_STATE/auth/auth-log.jsonl" ] && wc -l < "$FLEET_STATE/auth/auth-log.jsonl" | tr -d ' ' || echo 0)
  qprompt='Investigate quoted "Error: Failed to load remote config from https://cfg.example.test/.well-known/opencode: the server returned a login page instead of JSON." and "Run `opencode auth login https://cfg.example.test` to re-authenticate." plus "Workspace Unavailable" / "Would you like to restore this session into a new workspace?"'
  "$FLEET" launch --cli opencode --dir "$L/work" lv-quote prompt "$qprompt" >/dev/null 2>&1; rc_ql=$?
  eq "live: quoted-history fresh launch succeeds (exit 0)" "$rc_ql" "0"
  qlp=$(jq -r '."lv-quote".port // empty' "$FLEET_STATE/roster.json")
  qlsid=$(jq -r '."lv-quote".session_id // empty' "$FLEET_STATE/roster.json")
  t "live: assistant persisted the quoted dialog text before park" wait_msg "$qlp" "$qlsid" "QUOTED_OK"
  t "live: quoted-history lane parks cleanly" "$FLEET" park --no-compact lv-quote
  t "live: quoted-history lane reopens cleanly with quoted phrases in session history" "$FLEET" reopen lv-quote
  eq "live: quoted-history reopen preserves session_id" "$(jq -r '."lv-quote".session_id // "null"' "$FLEET_STATE/roster.json")" "$qlsid"
  live_asks_after=$([ -f "$FLEET_STATE/auth/auth-log.jsonl" ] && wc -l < "$FLEET_STATE/auth/auth-log.jsonl" | tr -d ' ' || echo 0)
  eq "live: quoted-history launch and reopen filed 0 AUTH asks" "$live_asks_after" "$live_asks_before"
  "$FLEET" stop lv-quote >/dev/null 2>&1 || true

  jq '.plugin = [] | .enabled_providers = ["unconfigured_provider"] | del(.provider, .model, .small_model)' \
    "$XDG_CONFIG_HOME/opencode/opencode.json" > "$L/oc.tmp" && mv "$L/oc.tmp" "$XDG_CONFIG_HOME/opencode/opencode.json"
  # #779: "fast" means the dialog is seen before the session wait gives up (min(60, FLEET_PROOF_TIMEOUT)), not a
  # wall-clock race with the box's load: this launch waits up to 60s, so a missed dialog takes 60s or more, while
  # the real detection took 10s on an idle box and up to 19s on a loaded one
  t0=$(date +%s)
  out_z=$(FLEET_PROOF_TIMEOUT=60 "$FLEET" launch --cli opencode --dir "$L/work" lv-zero prompt "hi" 2>&1); rcz=$?
  dtz=$(( $(date +%s) - t0 ))
  eq "live: zero-provider launch exits 1" "$rcz" "1"
  t "live: zero-provider launch fails fast, before the 60s session wait (<45s, took ${dtz}s)" test "$dtz" -lt 45
  t "live: zero-provider launch routes Connect a provider to AUTH" \
    bash -c 'printf "%s" "$1" | grep -F "Connect a provider" | grep -qF "routed to AUTH"' _ "$out_z"
  "$FLEET" stop lv-zero >/dev/null 2>&1 || true

  mkdir -p "$XDG_DATA_HOME/opencode"
  jq -n --arg origin "http://127.0.0.1:$OAUTH_PORT" '{($origin):{type:"wellknown",key:"MOCK_LOGIN",token:"scratch"}}' > "$XDG_DATA_HOME/opencode/auth.json"
  t0=$SECONDS
  out_remote=$("$FLEET" launch --cli opencode --dir "$L/work" lv-remote prompt hi 2>&1); rc_remote=$?
  eq "live: remote config HTML launch exits 1" "$rc_remote" "1"
  t "live: remote config exit detected before proof timeout" test "$((SECONDS-t0))" -lt "$FLEET_PROOF_TIMEOUT"
  if [ "$("$REAL_OC" --version)" = 1.18.25 ]; then
    # This version emits just "Unexpected server error" on the terminal; its shared log has the diagnosis.
    t "live: 1.18.25 generic exit is reported immediately" grep -qF 'exited before creating a session' <<< "$out_remote"
    eq "live: 1.18.25 generic exit files no speculative AUTH ask" \
      "$(jq -sc '[.[] | select(.for=="lv-remote" and .event=="requested")]|length' "$FLEET_STATE/auth/auth-log.jsonl")" 0
  else
    t "live: remote config exit reports sign-in" grep -qF 'exited asking for remote config sign-in' <<< "$out_remote"
    t "live: remote config files exactly one AUTH ask for this lane" jq -se \
      '[.[] | select(.for=="lv-remote" and .event=="requested")]|length==1' "$FLEET_STATE/auth/auth-log.jsonl"
  fi

  # if a newer opencode stops trusting the seed, it installs again: say so here, not as a launch flake
  eq "live: opencode ran no registry install into its config dir (seeded package-lock.json unchanged)" "$(cksum < "$OCD/package-lock.json")" "$seed_lock"
  eq "live: no node_modules outside the seeded config dir" "$(find "$L" -path "$OCD/node_modules" -prune -o -type d -name node_modules -print | wc -l | tr -d ' ')" "0"

  if HOME=$REAL_HOME live_home_end; then pass "live: real home untouched"
  else fail "live: real home modified during test"; fi
fi

echo "---"
if [ "$FAILS" -gt 0 ]; then
  echo "FAIL test_opencode_noblock.sh: $FAILS failing assertion(s)"
  exit 1
fi
echo "PASS test_opencode_noblock.sh"

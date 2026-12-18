#!/usr/bin/env bash
# test_local_model_remote.sh (#765): a local-model OpenCode lane (#760) whose model is served by another machine on
# the LAN. [local_models] endpoint may name a host other than loopback only when its URL host is on [local_models] lan
# (exact names, or private CIDRs an IP literal falls in), on any fleet type. A gateway with keys takes api_key_from
# ("ferry-client" or "keychain:SERVICE"): the lane config holds only {env:FLEET_LOCAL_MODEL_KEY} and the lane's wrapper
# reads the key into its env when it starts, so the key value is in no argv, no lane script and no dry-run output. A
# keyless gateway (no api_key_from) keeps the placeholder key "local" and gets no key line. Window and cap come from the host's GET <endpoint>/ferry/info (bearer key
# in a header), else the configured window; a remote lane with neither is refused. A loopback endpoint is unchanged.
# Dry runs plus one loopback HTTP server standing in for the host's info route: no opencode, no tmux, no tokens.
set -u
. "$(dirname "$0")/scrub_secret_env.sh"
HERE=$(cd "$(dirname "$0")" && pwd -P)
ROOT=$(cd "$HERE/.." && pwd -P)
FLEET=$ROOT/bin/fleet
LM=$ROOT/lib/fleet_local_model.py

T=$(mktemp -d "${TMPDIR:-/tmp}/ocremote.XXXXXX")
TREAL=$(python3 -c 'import os,sys; print(os.path.realpath(sys.argv[1]))' "$T")
rm -rf "${T:?}" && T=$TREAL && mkdir -p "$T"
. "$(dirname "$0")/no_host_tick.sh"
no_host_tick "$T"
SRV_PID=
cleanup() { [ -z "$SRV_PID" ] || { kill "$SRV_PID"; wait "$SRV_PID"; } 2>/dev/null; rm -rf "${T:?}"; }
trap cleanup EXIT

export FLEET_TMUX_SOCKET="ocremote-$$"
export FLEET_TMUX_SESSION=ocremotesess
export FLEET_STATE=$T/state
export FLEET_CONFIG_DIR=$T/fleet-cfg
export FLEET_NO_DESKS=1
export HOME=$T/home
export XDG_CONFIG_HOME=$T/xdg
export XDG_DATA_HOME=$T/data
export FLEET_OPENCODE_BIN=$HERE/stubs/opencode
export FLEET_LOCAL_RAM_GIB=512
unset FLEET_ROLE FLEET_ROLES_FILE FLEET_OC_COMPACT_PLUGIN_DIR FLEET_OC_GOAL_PLUGIN_DIR OPENCODE_CONFIG_CONTENT \
  FLEET_RELAY_CONFIG FLEET_LOCAL_INFO_URL FLEET_LOCAL_MODEL_KEY \
  FLEET_OC_CONFIG_DIR OPENCODE_CONFIG OPENCODE_CONFIG_DIR OPENCODE_DISABLE_PROJECT_CONFIG OPENCODE_TEST_HOME
export OPENCODE_TEST_MANAGED_CONFIG_DIR=$T/managed
PLUG=$XDG_DATA_HOME/opencode-compact-at-token-limit
GOALP=$XDG_DATA_HOME/opencode-goal-pro-max-complete-plugin
mkdir -p "$FLEET_STATE" "$FLEET_CONFIG_DIR" "$T/work" "$XDG_CONFIG_HOME/opencode" "$PLUG" "$GOALP" \
  "$HOME/.config/ferry" "$T/bin"
printf '{"name":"opencode-compact-at-token-limit"}\n' > "$PLUG/package.json"
printf '{"name":"opencode-goal-pro-max-complete-plugin"}\n' > "$GOALP/package.json"
printf '{}\n' > "$XDG_CONFIG_HOME/opencode/opencode.json"
printf 'check prompt\n' > "$T/prompt.txt"

# a ferry client profile with a per-device key; the key is a sentinel the dry runs must never print
KEY=fk-test-$$-SENTINEL
( umask 077; printf '{"host":"gw.lan.example","port":8090,"api_key":"%s","key_name":"test-box"}\n' "$KEY" \
  > "$HOME/.config/ferry/client.json" )
# a keychain stand-in: `security find-generic-password -s SERVICE -w` prints the key for one service only
KC_KEY=kc-test-$$-SENTINEL
cat > "$T/bin/security" <<EOF
#!/usr/bin/env bash
[ "\$1" = find-generic-password ] && [ "\$2" = -s ] && [ "\$3" = test-ferry-key ] && [ "\$4" = -w ] && { echo $KC_KEY; exit 0; }
echo "security: The specified item could not be found in the keychain." >&2; exit 44
EOF
chmod +x "$T/bin/security"
# Linux reads the same item with `secret-tool lookup service SERVICE`
cat > "$T/bin/secret-tool" <<EOF
#!/usr/bin/env bash
[ "\$1" = lookup ] && [ "\$2" = service ] && [ "\$3" = test-ferry-key ] && [ \$# = 3 ] && { echo $KC_KEY; exit 0; }
exit 1
EOF
chmod +x "$T/bin/secret-tool"

relay_type() { # personal | company | none: this fleet's relay.json self.type
  if [ "$1" = none ]; then rm -f "$FLEET_STATE/relay.json"; return; fi
  printf '{"self":{"name":"test-fleet","key_file":"/nonexistent","type":"%s"},"relay":{"kind":"none"},"peers":{}}\n' "$1" \
    > "$FLEET_STATE/relay.json"
}

# the host's info route: GET /v1/ferry/info answers the right bearer key or no key (a keyless gateway), 401 a wrong one
PORT=$(python3 -c 'import socket; s=socket.socket(); s.bind(("127.0.0.1",0)); print(s.getsockname()[1])')
cp "$HERE/loopback_httpd.py" "$T/"
cat > "$T/info_server.py" <<'EOF'
import http.server, json, sys
from loopback_httpd import Server  # copied next to this file: no reverse DNS lookup at bind (#367)
port, key, log = int(sys.argv[1]), sys.argv[2], sys.argv[3]
class H(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        auth = self.headers.get("Authorization")
        ok = auth is None or auth == "Bearer " + key
        with open(log, "a") as f:
            f.write("%s %s\n" % (self.path, "noauth" if auth is None else "auth-ok" if ok else "auth-bad"))
        if self.path != "/v1/ferry/info" or not ok:
            self.send_response(401 if not ok else 404); self.end_headers(); return
        body = json.dumps({"models": {"local-a": {"window": 40000, "cap": 26000}, "local-b": {"window": 100000}}}).encode()
        self.send_response(200); self.send_header("Content-Type", "application/json"); self.end_headers()
        self.wfile.write(body)
    def log_message(self, *a): pass
Server(("127.0.0.1", port), H).serve_forever()
EOF
python3 "$T/info_server.py" "$PORT" "$KEY" "$T/info.log" &
SRV_PID=$!
for _ in $(seq 1 50); do curl -s -o /dev/null "http://127.0.0.1:$PORT/" && break; sleep 0.1; done
INFO=http://127.0.0.1:$PORT/v1/ferry/info

FAILS=0
pass() { echo "PASS $1"; }
fail() { echo "FAIL $1"; FAILS=$((FAILS + 1)); }
occ_of() {
  local line
  line=$(printf '%s\n' "$1" | grep '^export OPENCODE_CONFIG_CONTENT=' | head -1)
  [ -n "$line" ] || return 0
  bash -c "$line; printf '%s' \"\$OPENCODE_CONFIG_CONTENT\""
}
check() { if jq -e "$2" <<< "$3" >/dev/null 2>&1; then pass "$1"; else fail "$1 (got: ${3:-none})"; fi; }
cap_of() { jq -r --arg r "file://$PLUG" '[.plugin[]? | select(type=="array" and .[0]==$r) | .[1].limit] | if length==1 then .[0] else "n=\(length)" end' <<< "$1"; }
roles() { printf '%s\n' "$@" > "$FLEET_CONFIG_DIR/roles.toml"; }
launch() { "$FLEET" launch --dry-run --cli opencode --dir "$T/work" "$@" 2>&1; }
refused() { # LABEL OUT RC PATTERN
  if [ "$3" != 0 ] && printf '%s\n' "$2" | grep -E -q "$4" && ! printf '%s\n' "$2" | grep -q '^## script'; then pass "$1"
  else fail "$1 (rc $3): $2"; fi
}
nokey() { # LABEL TEXT: neither sentinel key appears
  if printf '%s' "$2" | grep -q -e "$KEY" -e "$KC_KEY"; then fail "$1"; else pass "$1"; fi
}
REMOTE=('[local_models]' 'enabled = true' 'endpoint = "http://192.0.2.10:8090/v1"' 'default = "local-a"'
        'models = ["local-a", "local-b"]' 'lan = ["192.0.2.0/24", "gw.lan.example"]' 'api_key_from = "ferry-client"')

# ---- the main path: a LAN endpoint on the allowlist, a personal fleet, the key from the ferry client profile
relay_type personal
roles "${REMOTE[@]}"
out=$(FLEET_LOCAL_INFO_URL=$INFO launch --model local R1 prompt "$T/prompt.txt"); rc=$?; occ=$(occ_of "$out")
[ "$rc" = 0 ] && pass "remote LAN endpoint on the allowlist launches (dry run)" || fail "remote LAN endpoint launches (rc $rc): $out"
check "the provider points at the remote endpoint" '.provider["fleet-local"].options.baseURL == "http://192.0.2.10:8090/v1"' "$occ"
check "the lane config holds only an {env:...} reference to the key" \
  '.provider["fleet-local"].options.apiKey == "{env:FLEET_LOCAL_MODEL_KEY}"' "$occ"
nokey "the key value is nowhere in the dry run (argv, lane script, config)" "$out"
# run the wrapper's own key lines, as the lane does when it starts: the key lands in its env and nowhere else
klines=$(printf '%s\n' "$out" | grep -A1 '^FLEET_LOCAL_MODEL_KEY=\$(python3 .*fleet_local_model.py key --from ferry-client)')
got=$(bash -c "$klines"$'\n''printf %s "$FLEET_LOCAL_MODEL_KEY"' 2>/dev/null)
[ -n "$klines" ] && [ "$got" = "$KEY" ] && pass "the lane script's own lines read the key into its env at start" \
  || fail "the lane script's own lines read the key into its env at start (lines: $klines)"
got=$(FERRY_CLIENT_JSON=$T/none.json bash -c "$klines"$'\n''echo REACHED' 2>&1); rc=$?
[ "$rc" = 3 ] && ! printf '%s' "$got" | grep -q REACHED && pass "  ...and a lane with no key stops before its CLI starts" \
  || fail "  ...and a lane with no key stops before its CLI starts (rc $rc): $got"
if grep -q '^/v1/ferry/info auth-ok$' "$T/info.log" 2>/dev/null; then pass "the launch asked the host's info route with the bearer key"
else fail "the launch asked the host's info route with the bearer key (log: $(cat "$T/info.log" 2>/dev/null))"; fi
check "the window comes from the host info" '.provider["fleet-local"].models["local-a"].limit.context == 40000' "$occ"
[ "$(cap_of "$occ")" = 26000 ] && pass "the host's cap (26000, below 70% of 40000) wins" \
  || fail "the host's cap (26000, below 70% of 40000) wins (got $(cap_of "$occ"))"
out=$(FLEET_LOCAL_INFO_URL=$INFO launch --model local:local-b R2 prompt "$T/prompt.txt"); occ=$(occ_of "$out")
[ "$(cap_of "$occ")" = 70000 ] && pass "no host cap: 70% of the host window (100000 -> 70000)" \
  || fail "no host cap: 70% of the host window (100000 -> 70000) (got $(cap_of "$occ"))"
nokey "no state file holds the key after the dry runs" "$(grep -rl -e "$KEY" -e "$KC_KEY" "$FLEET_STATE" "$FLEET_CONFIG_DIR" 2>/dev/null)"

# ---- the key helper the lane script runs: it prints the key, from the profile or the keychain
got=$(python3 "$LM" key --from ferry-client 2>/dev/null)
[ "$got" = "$KEY" ] && pass "key --from ferry-client prints the client.json api_key" || fail "key --from ferry-client (got '${got:0:8}...')"
got=$(PATH=$T/bin:$PATH python3 "$LM" key --from keychain:test-ferry-key 2>/dev/null)
[ "$got" = "$KC_KEY" ] && pass "key --from keychain:SERVICE prints the keychain item" || fail "key --from keychain:SERVICE (got '${got:0:8}...')"
out=$(PATH=$T/bin:$PATH python3 "$LM" key --from keychain:other 2>&1); rc=$?
[ "$rc" != 0 ] && [ -z "$(python3 "$LM" key --from keychain:other 2>/dev/null)" ] && pass "a missing keychain item fails with nothing on stdout" \
  || fail "a missing keychain item fails with nothing on stdout (rc $rc)"
printf '{"host":"gw.lan.example","master_key":"mk-shared"}\n' > "$T/master.json"
out=$(FERRY_CLIENT_JSON=$T/master.json python3 "$LM" key --from ferry-client 2>&1); rc=$?
if [ "$rc" != 0 ] && ! printf '%s' "$out" | grep -q mk-shared; then pass "a client profile with only the shared master key is refused, not used"
else fail "a client profile with only the shared master key is refused (rc $rc): $out"; fi

# ---- the keychain source in a launch
roles "${REMOTE[@]/api_key_from = \"ferry-client\"/api_key_from = \"keychain:test-ferry-key\"}" 'window = 32000'
out=$(PATH=$T/bin:$PATH FLEET_LOCAL_INFO_URL=http://127.0.0.1:1/v1/ferry/info launch --model local R3 prompt "$T/prompt.txt"); rc=$?
occ=$(occ_of "$out")
[ "$rc" = 0 ] && pass "keychain key source launches" || fail "keychain key source launches (rc $rc): $out"
nokey "the keychain key is nowhere in the dry run" "$out"
check "the host info unreachable: the configured window is used" '.provider["fleet-local"].models["local-a"].limit.context == 32000' "$occ"
[ "$(cap_of "$occ")" = 22000 ] && pass "  ...and the cap is 70% of it" || fail "  ...and the cap is 70% of it (got $(cap_of "$occ"))"

# ---- refusals
roles "${REMOTE[@]}" 'context_cap = "auto"'
out=$(FLEET_LOCAL_INFO_URL=http://127.0.0.1:1/v1/ferry/info launch --model local R4 prompt "$T/prompt.txt"); rc=$?
refused "remote with no host info and no window is refused (never sized from this box's RAM)" "$out" "$rc" 'FAIL.*local model.*window'
for ep in 'http://198.51.100.7:8090/v1' 'http://203.0.113.9/v1' 'http://127.0.0.1@evil.example/v1' \
          'http://127.0.0.1.example/v1' 'http://gw.lan.example.evil.example/v1' 'http://192.0.2.10.example/v1'; do
  roles "${REMOTE[@]/endpoint = \"http:\/\/192.0.2.10:8090\/v1\"/endpoint = \"$ep\"}"
  out=$(FLEET_LOCAL_INFO_URL=$INFO launch --model local R5 prompt "$T/prompt.txt"); rc=$?
  refused "endpoint $ep off the lan allowlist is refused" "$out" "$rc" 'FAIL.*local model.*lan'
done
roles "${REMOTE[@]/endpoint = \"http:\/\/192.0.2.10:8090\/v1\"/endpoint = \"http://gw.lan.example:8090/v1\"}"
out=$(FLEET_LOCAL_INFO_URL=$INFO launch --model local R6 prompt "$T/prompt.txt"); rc=$?
[ "$rc" = 0 ] && pass "an exact host name on the allowlist launches" || fail "an exact host name on the allowlist launches (rc $rc): $out"
roles "${REMOTE[@]}"
for ty in company none; do
  relay_type "$ty"
  out=$(FLEET_LOCAL_INFO_URL=$INFO launch --model local R7 prompt "$T/prompt.txt"); rc=$?
  [ "$rc" = 0 ] && pass "relay type $ty: a remote endpoint on the allowlist launches too (any fleet, Q1097)" \
    || fail "relay type $ty: a remote endpoint on the allowlist launches too (rc $rc): $out"
done
relay_type none

# ---- a keyless gateway: no api_key_from
roles "${REMOTE[@]/api_key_from = \"ferry-client\"/}"
: > "$T/info.log"
out=$(FLEET_LOCAL_INFO_URL=$INFO launch --model local R8 prompt "$T/prompt.txt"); rc=$?; occ=$(occ_of "$out")
[ "$rc" = 0 ] && pass "keyless: a remote endpoint with no key source launches" || fail "keyless: no key source launches (rc $rc): $out"
check "keyless: the lane config keeps the placeholder key" '.provider["fleet-local"].options.apiKey == "local"' "$occ"
if printf '%s\n' "$out" | grep -q 'FLEET_LOCAL_MODEL_KEY'; then fail "keyless: the lane script reads no key"; else pass "keyless: the lane script reads no key"; fi
if grep -q '^/v1/ferry/info noauth$' "$T/info.log" 2>/dev/null; then pass "keyless: the info route is asked with no Authorization header"
else fail "keyless: the info route is asked with no Authorization header (log: $(cat "$T/info.log" 2>/dev/null))"; fi
check "keyless: the window still comes from the host info" '.provider["fleet-local"].models["local-a"].limit.context == 40000' "$occ"
# a peer pilot shape: keyless, no info route on the host, window 65536 from roles.toml
roles "${REMOTE[@]/api_key_from = \"ferry-client\"/}" 'window = 65536'
out=$(FLEET_LOCAL_INFO_URL=http://127.0.0.1:1/v1/ferry/info launch --model local R10 prompt "$T/prompt.txt"); rc=$?; occ=$(occ_of "$out")
[ "$rc" = 0 ] && [ "$(cap_of "$occ")" = 45000 ] \
  && pass "keyless with no info route: window 65536 from roles.toml, cap 45000" \
  || fail "keyless with no info route: window 65536, cap 45000 (rc $rc, cap $(cap_of "$occ")): $out"

# ---- fleet roles check
roles '[local_models]' 'lan = ["8.8.8.0/24"]' 'api_key_from = "env:X"'
out=$(python3 "$ROOT/lib/fleet_roles.py" check 2>&1); rc=$?
n=$(printf '%s\n' "$out" | grep -c 'local_models\.')
if [ "$rc" = 1 ] && [ "$n" = 2 ] && printf '%s\n' "$out" | grep -q 'local_models.lan.*private' \
   && printf '%s\n' "$out" | grep -q 'local_models.api_key_from.*ferry-client'; then pass "fleet roles check refuses a public lan range and an unknown key source"
else fail "fleet roles check refuses a public lan range and an unknown key source (rc $rc, $n lines): $out"; fi
roles "${REMOTE[@]}" 'window = 65536'
out=$(python3 "$ROOT/lib/fleet_roles.py" check 2>&1); rc=$?
[ "$rc" = 0 ] && pass "fleet roles check passes a remote [local_models] table" || fail "fleet roles check passes a remote table (rc $rc): $out"

# ---- control: a loopback endpoint is unchanged (no relay type, no lan, no key, no info fetch)
: > "$T/info.log"
roles '[local_models]' 'enabled = true' 'endpoint = "http://127.0.0.1:18090/v1"' 'default = "local-a"'
out=$(FLEET_LOCAL_INFO_URL=$INFO launch --model local R9 prompt "$T/prompt.txt"); rc=$?; occ=$(occ_of "$out")
[ "$rc" = 0 ] && pass "control: loopback endpoint launches with no relay type, lan or key" || fail "control: loopback launches (rc $rc): $out"
check "control: loopback keeps the placeholder key" '.provider["fleet-local"].options.apiKey == "local"' "$occ"
[ "$(cap_of "$occ")" = 75000 ] && pass "control: loopback keeps the 75000 default cap" || fail "control: loopback cap (got $(cap_of "$occ"))"
if printf '%s\n' "$out" | grep -q 'FLEET_LOCAL_MODEL_KEY'; then fail "control: loopback lane script reads no key"; else pass "control: loopback lane script reads no key"; fi
[ ! -s "$T/info.log" ] && pass "control: loopback asks no info route" || fail "control: loopback asks no info route: $(cat "$T/info.log")"

echo "ocremote: $FAILS failure(s)"
[ "$FAILS" = 0 ]

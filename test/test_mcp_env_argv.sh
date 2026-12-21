#!/usr/bin/env bash
# test_mcp_env_argv.sh: issue #1024. A direct MCP server's env values from mcp.json never go on a command line.
# A made-up canary goes in a server's "env" in mcp.json. Claude and codex lanes start on a private tmux server with a
# stub CLI that starts the servers it was given the way the real CLI does (claude: --mcp-config, inline JSON or a file;
# codex: -c mcp_servers.<name>.* overrides, env and env_vars). The stub server records whether it got the canary.
# Then no process's `ps -ww` args may hold the canary, as it is or in base64 at any offset, no file under the lane's
# launch dir that holds it may be readable by others, stop and park remove it, and a resume and a reopen get the value again.
# --env values are held to the same rule, except on the command line the caller typed.
# Nothing here prints the canary or a ps row: matches are counted and named by pid only. Exit 1 on any FAIL.
set -u
for v in $(env | sed -n 's/^\(FLEET_[A-Za-z0-9_]*\)=.*/\1/p'); do unset "$v"; done
. "$(dirname "$0")/no_host_roles.sh"
HERE=$(cd "$(dirname "$0")" && pwd -P)
SRC=$(cd "$HERE/.." && pwd -P)
F=$SRC/bin/fleet
T=$(mktemp -d "${TMPDIR:-/tmp}/fleetmcpenv.XXXXXX"); T=$(cd "$T" && pwd -P)
export HOME=$T/home XDG_CONFIG_HOME=$T/home/.config CODEX_HOME=$T/codex
export FLEET_STATE=$T/state FLEET_DIR=$T FLEET_NO_DESKS=1 FLEET_STOP_WAIT=1
export FLEET_TMUX_SOCKET=fleetmcpenv-$$ FLEET_TMUX_SESSION=mcpenvsess
export FLEET_CLAUDE_HOME=$T/claude-home FLEET_CODEX_SYSTEM_CONFIG=$T/etc-codex-config.toml
mkdir -p "$HOME/bin" "$FLEET_STATE" "$XDG_CONFIG_HOME/fleet" "$CODEX_HOME" "$T/work" "$T/out"
. "$HERE/reap_run_procs.sh"
cleanup() {
  local rc=$?
  kill_own_tmux "$FLEET_TMUX_SOCKET" || rc=1
  reap_run_procs "$T"; rm -rf "${T:?}"
  exit "$rc"
}
trap cleanup EXIT
fails=0
pass() { printf 'PASS %s\n' "$1"; }
fail() { printf 'FAIL %s\n' "$1"; fails=$((fails + 1)); }
t() { local d=$1; shift; if "$@"; then pass "$d"; else fail "$d"; fi; }
command -v jq >/dev/null 2>&1 || { echo "FAIL jq is required"; exit 1; }
python3 -c 'import tomllib' 2>/dev/null || { echo "FAIL python3 with tomllib (3.11+) is required"; exit 1; }
printf 'Do the thing.\n' > "$T/prompt.txt"

# The canary: made up per run, kept in a 600 file and in mcp.json only; never echoed.
( umask 077; python3 -c 'import secrets; print("cnry" + secrets.token_hex(16))' > "$T/canary" )
CANARY_SHA=$(python3 -c 'import hashlib,sys; print(hashlib.sha256(open(sys.argv[1]).read().strip().encode()).hexdigest())' "$T/canary")

# The fake MCP server: writes whether its CNRY_KEY env matches the canary (by sha256), then idles like a stdio server.
cat > "$HOME/bin/fake-srv" <<'PY'
#!/usr/bin/env python3
import hashlib, json, os, sys, time
out, want = sys.argv[1], sys.argv[2]
got = hashlib.sha256(os.environ.get("CNRY_KEY", "").encode()).hexdigest()
with open(out + ".tmp", "w") as f:
    json.dump({"pid": os.getpid(), "ok": got == want}, f)
os.replace(out + ".tmp", out)
end = time.time() + 120
while time.time() < end:
    time.sleep(0.2)
PY
chmod +x "$HOME/bin/fake-srv"

# The stub CLI (claude and codex): records nothing secret; starts each server it was handed, as the real CLI would.
cat > "$HOME/bin/stub-cli" <<'PY'
#!/usr/bin/env python3
import json, os, subprocess, sys, time, tomllib
argv = sys.argv[1:]
if argv[:1] and argv[0] in ("sandbox", "features", "mcp"):
    sys.exit(64)
if argv[:1] and argv[0] in ("--version", "debug"):
    sys.exit(0)
servers = {}
i = 0
while i < len(argv):
    a = argv[i]
    if a == "--mcp-config" and i + 1 < len(argv):
        v = argv[i + 1]
        doc = json.loads(v) if v.lstrip().startswith("{") else json.load(open(v))
        for n, s in (doc.get("mcpServers") or {}).items():
            servers[n] = {"command": s["command"], "args": s.get("args", []), "env": s.get("env", {})}
        i += 2
        continue
    if a == "-c" and i + 1 < len(argv) and argv[i + 1].startswith("mcp_servers."):
        key, _, val = argv[i + 1].partition("=")
        _, n, field = key.split(".", 2)
        servers.setdefault(n, {"command": None, "args": [], "env": {}})[field] = tomllib.loads("v = " + val)["v"]
        i += 2
        continue
    i += 1
kids = []
for n, s in servers.items():
    if n == "fleet" or not s.get("command"):
        continue
    env = dict(os.environ)
    env.update(s.get("env") or {})
    for e in s.get("env_vars") or []:  # codex: pass these names through from the CLI's own environment
        name = e if isinstance(e, str) else e.get("name")
        if name in os.environ:
            env[name] = os.environ[name]
    kids.append(subprocess.Popen([s["command"]] + list(s.get("args") or []), env=env,
                                 stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL))
end = time.time() + 120
while time.time() < end:
    time.sleep(0.2)
PY
chmod +x "$HOME/bin/stub-cli"
export FLEET_CLAUDE_BIN=$HOME/bin/stub-cli FLEET_CODEX_BIN=$HOME/bin/stub-cli

# mcp.json: one server with the canary in env, one without env (the CLI still starts it)
python3 - "$XDG_CONFIG_HOME/fleet/mcp.json" "$T/canary" "$HOME/bin/fake-srv" "$T/out" "$CANARY_SHA" <<'PY'
import json, os, sys
path, canary, srv, out, sha = sys.argv[1:]
c = open(canary).read().strip()
cfg = {"servers": {"cnry": {"command": srv, "args": [out + "/srv.json", sha], "env": {"CNRY_KEY": c}},
                   "plain": {"command": srv, "args": [out + "/plain.json", "x"]}},
       "roles": {"worker": ["cnry", "plain"]}}
fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
with os.fdopen(fd, "w") as f:
    json.dump(cfg, f)
PY

# scan: counts processes whose args hold the canary (plain or base64 at any offset), and launch-dir files holding it
# that others can read. Prints "args=<n> pids=<list> files=<n> names=<basenames>", never a value or a ps row.
# A short-lived helper is gone before ps looks, so shims in front of PATH check their own args (argseen) and exec the
# real tool. They note only the tool's name in $T/argleak, never the args.
cat > "$HOME/bin/argseen" <<'SH'
#!/bin/bash
c=$(< "$ARGSEEN_CANARY"); tool=${0##*/}
case "$*" in
  *"/bin/fleet launch "*"$c"*) printf . >> "$ARGSEEN_LOG.typed" ;;  # the lane lock re-running the caller's own command
  *"$c"*) printf '%s\n' "$tool" >> "$ARGSEEN_LOG" ;;
esac
printf . >> "$ARGSEEN_LOG.calls"
IFS=: read -r -a dirs <<< "$PATH"
for d in "${dirs[@]}"; do [ "$d" = "$ARGSEEN_DIR" ] || [ ! -x "$d/$tool" ] || exec "$d/$tool" "$@"; done
exit 127
SH
chmod +x "$HOME/bin/argseen"
mkdir -p "$T/shims"
for tool in jq python3 env sed grep awk cat tmux ps bash; do cp "$HOME/bin/argseen" "$T/shims/$tool"; done
printf '#!/bin/bash\ncase "$*" in *"$(< "$ARGSEEN_CANARY")"*) echo fleet >> "$ARGSEEN_LOG" ;; esac\nexec "%s" "$@"\n' "$F" > "$T/shims/fleet-bin"
chmod +x "$T/shims/fleet-bin"
export ARGSEEN_CANARY=$T/canary ARGSEEN_LOG=$T/argleak ARGSEEN_DIR=$T/shims
leaks() { [ ! -s "$T/argleak" ] || sort "$T/argleak" | uniq -c | tr -s ' \n' ' '; }

scan() {
  python3 - "$T/canary" "$FLEET_STATE" <<'PY'
import base64, os, stat, subprocess, sys
c = open(sys.argv[1]).read().strip()
raw = c.encode()
forms = [c] + [base64.b64encode(b" " * n + raw).decode()[4 if n else 0:-4] for n in range(3)]
p = subprocess.run(["ps", "-A", "-ww", "-o", "pid=,args="], capture_output=True, text=True, timeout=30)
me = os.getpid()
pids = []
for line in p.stdout.splitlines():
    pid, _, args = line.strip().partition(" ")
    if pid.isdigit() and int(pid) != me and any(f in args for f in forms):
        pids.append(pid)
files = []
for root, _, names in os.walk(sys.argv[2]):
    for n in names:
        fp = os.path.join(root, n)
        try:
            with open(fp, "rb") as f:
                data = f.read()
        except OSError:
            continue
        if any(f.encode() in data for f in forms) and stat.S_IMODE(os.stat(fp).st_mode) & 0o077:
            files.append(n)
print("args=%d pids=%s files=%d names=%s" % (len(pids), ",".join(pids) or "-", len(files), ",".join(sorted(files)) or "-"))
PY
}
srv_ok() { [ -s "$T/out/srv.json" ] && [ "$(jq -r .ok "$T/out/srv.json")" = true ]; }
wait_srv() { # bounded poll for both servers' result files
  local i=0
  while [ $i -lt 200 ]; do
    [ -s "$T/out/srv.json" ] && [ -s "$T/out/plain.json" ] && return 0
    sleep 0.1; i=$((i + 1))
  done
  return 1
}

lane() { # cli name: launch, check the server got the value and nothing shows it, stop, check the file is gone, resume
  local cli=$1 n=$2 out sid s
  rm -f "$T/out/srv.json" "$T/out/plain.json"
  out=$("$F" launch --no-proof --cli "$cli" --dir "$T/work" "$n" prompt "$T/prompt.txt" 2>&1) || { fail "$cli: launch exits 0"; printf '%s\n' "$out" | grep -v -F -f "$T/canary" | tail -5; return; }
  pass "$cli: launch exits 0"
  t "$cli: both stub servers started" wait_srv
  t "$cli: the server got the env value" srv_ok
  s=$(scan)
  case $s in "args=0 "*) pass "$cli: no process's args show the value ($s)" ;; *) fail "$cli: a process's args show the value ($s)" ;; esac
  case $s in *" files=0 "*) pass "$cli: no launch file others can read holds the value" ;; *) fail "$cli: a launch file others can read holds the value ($s)" ;; esac
  sid=$(jq -r --arg n "$n" '.[$n].session_id // empty' "$FLEET_STATE/roster.json" 2>/dev/null)
  "$F" stop "$n" >/dev/null 2>&1 || true
  t "$cli: stop leaves no launch file holding the value" sh -c "! grep -rlF -f '$T/canary' '$FLEET_STATE/launch' >/dev/null 2>&1"
  [ "$cli" = claude ] || sid=$CODEX_SID  # the stub writes no rollout; the test made one
  rm -f "$T/out/srv.json" "$T/out/plain.json"
  out=$("$F" launch --no-proof --cli "$cli" --dir "$T/work" "$n" resume "$sid" 2>&1) || { fail "$cli: resume exits 0"; return; }
  pass "$cli: resume exits 0"
  wait_srv; t "$cli resume: the server got the env value" srv_ok
  s=$(scan)
  case $s in "args=0 "*) pass "$cli resume: no process's args show the value ($s)" ;; *) fail "$cli resume: a process's args show the value ($s)" ;; esac
  out=$("$F" park "$n" --no-compact 2>&1) && pass "$cli: park exits 0" || { fail "$cli: park exits 0"; return; }
  t "$cli: park leaves no launch file holding the value" sh -c "! grep -rlF -f '$T/canary' '$FLEET_STATE/launch' >/dev/null 2>&1"
  rm -f "$T/out/srv.json" "$T/out/plain.json"
  out=$("$F" reopen "$n" --no-proof 2>&1) && pass "$cli: reopen exits 0" || { fail "$cli: reopen exits 0"; return; }
  wait_srv; t "$cli reopen: the server got the env value" srv_ok
  s=$(scan)
  case $s in "args=0 "*" files=0 "*) pass "$cli reopen: nothing shows the value ($s)" ;; *) fail "$cli reopen: something shows the value ($s)" ;; esac
  "$F" stop "$n" >/dev/null 2>&1 || true
}
CODEX_SID=01900000-1024-7000-8000-000000001024
mkdir -p "$CODEX_HOME/sessions/2026/12/20"
printf '{"timestamp":"2026-12-20T00:00:00.000Z","type":"session_meta","payload":{"id":"%s","timestamp":"2026-12-20T00:00:00.000Z","cwd":"%s","originator":"codex_cli_rs","cli_version":"0.177.4","source":"cli"}}\n' \
  "$CODEX_SID" "$T/work" > "$CODEX_HOME/sessions/2026/12/20/rollout-2026-12-20T00-00-00-$CODEX_SID.jsonl"

# Dry runs print the launch; they must not print the value either. ACP: the claude SDK gets the servers through its
# initialize request (stdin), not --mcp-config JSON on the claude child's argv; the host config is written 0600.
for c in claude codex; do
  for tr in tmux acp; do
    out=$("$F" launch --dry-run --cli "$c" --transport "$tr" --dir "$T/work" DryM prompt "$T/prompt.txt" 2>&1)
    [ "$tr" = tmux ] || case $out in *"## mcp config"*) fail "$c acp dry run: names no launch file (the host config carries the servers)" ;; *) pass "$c acp dry run: names no launch file (the host config carries the servers)" ;; esac
    if printf '%s' "$out" | grep -qF -f "$T/canary"; then fail "$c $tr dry run: the value is not printed"; else pass "$c $tr dry run: the value is not printed"; fi
  done
done
out=$("$F" launch --dry-run --cli claude --transport acp --dir "$T/work" DryM prompt "$T/prompt.txt" 2>/dev/null)
cfg=$(printf '%s\n' "$out" | awk '/^## acp config /{f=1; next} f && /^## /{exit} f')
t "claude acp: the SDK delivers the servers in initialize, not on argv" \
  test "$(printf '%s' "$cfg" | jq -r '.meta.claudeCode.options.mcpServersDelivery')" = initialize
grep -q 'private_write "$adir/$name.config.json"' "$SRC/bin/fleet" && pass "acp: the host config is written 0600" || fail "acp: the host config is written 0600"

# The codex env wrapper: it hands the server its values and keeps its args, and refuses a file others can read, a
# missing file and an unknown server, never showing a value.
W=$SRC/lib/fleet_mcp_env.py
wf=$T/wrap.json
( umask 077; python3 -c 'import json,sys; print(json.dumps({"mcpServers": {"s": {"env": {"CNRY_KEY": open(sys.argv[1]).read().strip()}}}}))' "$T/canary" > "$wf" )
wrap() { python3 "$W" --file "$wf" --server "$1" -- python3 -c 'import hashlib,os,sys; print(hashlib.sha256(os.environ["CNRY_KEY"].encode()).hexdigest(), sys.argv[1:])' "a b" -- c 2>&1; }
t "wrapper: the server gets the value and its own args" test "$(wrap s)" = "$CANARY_SHA ['a b', '--', 'c']"
refused() { # what out rc
  case $3:$2 in "2:FAIL fleet_mcp_env: "*) ;; *) fail "wrapper: $1 is refused"; return ;; esac
  if printf '%s' "$2" | grep -qF -f "$T/canary"; then fail "wrapper: $1 is refused without the value"; else pass "wrapper: $1 is refused without the value"; fi
}
out=$(wrap other); refused "an unknown server" "$out" $?
chmod 644 "$wf"; out=$(wrap s); refused "a file others can read" "$out" $?
rm -f "$wf"; out=$(wrap s); refused "a missing file" "$out" $?

lane claude EnvC1
lane codex EnvX1

# --env values (issue #1024): the launch hands them to its helpers on stdin and a reopen reads them from the lane's
# launch record. The canary has to be on the first launch's own command line, so only its helpers are checked there.
# (the lane lock runs that same command again, counted apart in argleak.typed: none may be there on a reopen).
envlane() { # cli name key
  local cli=$1 n=$2 key=$3 out c s; c=$(< "$T/canary")
  local val=$c; [ "$key" != CODEX_CONFIG ] || val="{\"x\":\"$c\"}"
  rm -f "$T/argleak" "$T/argleak.calls"
  out=$(PATH=$T/shims:$PATH /bin/bash "$F" launch --no-proof --cli "$cli" --dir "$T/work" --env "$key=$val" "$n" prompt "$T/prompt.txt" 2>&1) \
    && pass "$cli --env $key: launch exits 0" || { fail "$cli --env $key: launch exits 0"; printf '%s\n' "$out" | grep -v -F -f "$T/canary" | tail -5; return; }
  t "$cli --env $key: control, the shims saw the launch's helpers" test -s "$T/argleak.calls"
  t "$cli --env $key: no helper of the launch has the value in its args ($(leaks))" test ! -s "$T/argleak"
  t "$cli --env $key: the launch record holds the value" sh -c "jq -e --arg k '$key' --rawfile c '$T/canary' '.env[\$k] | contains(\$c | rtrimstr(\"\\n\"))' '$FLEET_STATE/launch/$n.launch.json' >/dev/null"
  s=$(scan); case $s in *" files=0 "*) pass "$cli --env $key: no file others can read holds the value" ;; *) fail "$cli --env $key: a file others can read holds the value ($s)" ;; esac
  "$F" park "$n" --no-compact >/dev/null 2>&1 || { fail "$cli --env $key: park"; return; }
  [ "$cli" = claude ] || python3 "$SRC/lib/fleet_roster.py" merge "$n" "{\"session_id\":\"$CODEX_SID\"}"  # as in lane
  rm -f "$T/argleak" "$T/argleak.typed"
  out=$(PATH=$T/shims:$PATH FLEET_BIN=$T/shims/fleet-bin /bin/bash "$F" reopen "$n" --no-proof 2>&1) \
    && pass "$cli --env $key: reopen exits 0" || { fail "$cli --env $key: reopen exits 0"; printf '%s\n' "$out" | grep -v -F -f "$T/canary" | tail -5; return; }
  t "$cli --env $key: nor any command of the reopen, fleet launch included ($(leaks))" test ! -s "$T/argleak" -a ! -s "$T/argleak.typed"
  t "$cli --env $key: the reopened lane still has the value" sh -c "grep -F -f '$T/canary' '$FLEET_STATE/launch/$n.sh' | grep -q '^export $key='"
  "$F" stop "$n" >/dev/null 2>&1 || true
  # a fresh start (reopen --fresh) takes the stored set only through --saved-env
  out=$("$F" launch --dry-run --cli "$cli" --dir "$T/work" --saved-env "$n" prompt "$T/prompt.txt" 2>/dev/null)
  if grep -F -f "$T/canary" <<< "$out" | grep -q "^export $key="; then pass "$cli --env $key: a fresh start with --saved-env has it"; else fail "$cli --env $key: a fresh start with --saved-env has it"; fi
  out=$("$F" launch --dry-run --cli "$cli" --dir "$T/work" "$n" prompt "$T/prompt.txt" 2>/dev/null)
  if grep -qF -f "$T/canary" <<< "$out"; then fail "control: without the flag a fresh start has no stored value"; else pass "control: without the flag a fresh start has no stored value"; fi
}
# control: a shim does see a value in args (the canary is on this one command line of the test only)
rm -f "$T/argleak"; PATH=$T/shims:$PATH jq -n --arg x "$(< "$T/canary")" '1' >/dev/null
t "control: a shim notes a helper with the value in its args" test "$(cat "$T/argleak" 2>/dev/null)" = jq
envlane claude EnvE1 CNRY_LANE
envlane codex EnvE2 CNRY_LANE
# dry runs reach the other places a value passed through: ACP meta, a merged CODEX_CONFIG and the compaction check
for spec in "claude acp CNRY_LANE" "codex acp CODEX_CONFIG" "claude tmux CLAUDE_CODE_AUTO_COMPACT_WINDOW"; do
  read -r c tr key <<< "$spec"
  val=$(< "$T/canary"); [ "$key" != CODEX_CONFIG ] || val="{\"x\":\"$val\"}"
  rm -f "$T/argleak"
  PATH=$T/shims:$PATH /bin/bash "$F" launch --dry-run --cli "$c" --transport "$tr" --dir "$T/work" --env "$key=$val" DryE prompt "$T/prompt.txt" >/dev/null 2>&1
  t "$c $tr --env $key dry run exits 0" test $? = 0
  t "$c $tr --env $key: no helper has the value in its args ($(leaks))" test ! -s "$T/argleak"
done
# a value from FLEET_PRELAUNCH_HOOK, the way the docs give for a key, is on no command line at all
printf '#!/bin/bash\nread -r v < %q\nprintf "CNRY_HOOK=%%s\\n" "$v"\n' "$T/canary" > "$T/hook"; chmod 700 "$T/hook"
for c in claude codex; do
  rm -f "$T/argleak" "$T/argleak.typed" "$T/argleak.calls"
  out=$(PATH=$T/shims:$PATH FLEET_PRELAUNCH_HOOK=$T/hook /bin/bash "$F" launch --no-proof --cli "$c" --dir "$T/work" "Hook$c" prompt "$T/prompt.txt" 2>&1) \
    && pass "$c hook value: launch exits 0" || { fail "$c hook value: launch exits 0"; printf '%s\n' "$out" | grep -v -F -f "$T/canary" | tail -5; }
  t "$c hook value: control, the shims saw the launch's helpers" test -s "$T/argleak.calls"
  t "$c hook value: the lane has it" sh -c "grep -F -f '$T/canary' '$FLEET_STATE/launch/Hook$c.sh' | grep -q '^export CNRY_HOOK='"
  t "$c hook value: no command has it in its args ($(leaks))" test ! -s "$T/argleak" -a ! -s "$T/argleak.typed"
  s=$(scan); case $s in "args=0 "*" files=0 "*) pass "$c hook value: no process and no file others can read shows it" ;; *) fail "$c hook value: a process or a file others can read shows it ($s)" ;; esac
  "$F" stop "Hook$c" >/dev/null 2>&1 || true
done

printf '%s\n' "---"
if [ "$fails" = 0 ]; then echo "ALL PASS test_mcp_env_argv"; else echo "$fails FAIL test_mcp_env_argv"; exit 1; fi

#!/usr/bin/env bash
# #305: a test that starts its own private tmux server (`tmux -L SOCK`) must kill it on exit and FAIL when that kill
# does not take. Before #305 every teardown ran `tmux -L S kill-server >/dev/null 2>&1` and ignored the result; while
# the fleet's tmux guard refused those kills (#285), hundreds of test servers piled up and every run still passed.
#   1. kill_own_tmux (shell): a fixture that starts a server and tears down through it leaves nothing behind, and with
#      a stub tmux that refuses kill-server it exits non-zero with a LEAK line (check_tmux_leak.sh, both modes).
#   2. control: the pre-#305 teardown under the same refusing stub exits 0 and leaks, and check_tmux_leak.sh says FAIL
#      (so the check can fail).
#   3. kill_own_tmux (python, test/own_tmux.py): raises a LEAK AssertionError when the kill is refused, kills when not.
#   4. lint: every test file that starts a tmux server or kills one tears down through kill_own_tmux.
#   5. (#640) both twins kill a new server that a process of the test starts on the socket right after the kill, and
#      say LEAK (a new server) when one keeps coming back.
set -u
ROOT=$(cd "$(dirname "$0")/.." && pwd)
T=$(mktemp -d /tmp/own305.XXXXXX)
SOCK=own305py-$$ SOCK5=own640-$$
. "$(dirname "$0")/reap_run_procs.sh"
cleanup() {
  local rc=$?
  kill_own_tmux "$SOCK" "$SOCK5" || rc=1  # parts 3 and 5 already killed them; this only matters if one failed half way
  reap_run_procs "$T"; rm -rf "${T:?}"
  exit "$rc"
}
trap cleanup EXIT
FAILS=0
ok() { echo "PASS $1"; }
no() { echo "FAIL $1"; FAILS=$((FAILS + 1)); }

# 1 + 2: fixtures. new.sh tears down the #305 way, old.sh the pre-#305 way.
for kind in new old; do
  {
    echo '#!/usr/bin/env bash'
    echo ". \"$ROOT/test/reap_run_procs.sh\""
    echo 'S=own305-$$'
    if [ "$kind" = new ]; then
      echo 'cleanup() { local rc=$?; kill_own_tmux "$S" || rc=1; exit "$rc"; }'
    else
      echo 'cleanup() { tmux -L "$S" kill-server >/dev/null 2>&1; }'
    fi
    echo 'trap cleanup EXIT'
    echo 'tmux -L "$S" -f /dev/null new-session -d -s own305 "sleep 300" || { echo "FAIL fixture could not start tmux"; exit 1; }'
    echo 'tmux -L "$S" has-session -t own305 || exit 1'
    echo 'exit 0'
  } > "$T/$kind.sh"
done
out=$(OWN_TMUX_WAIT=1 "$ROOT/test/check_tmux_leak.sh" "$T/new.sh" 2>&1)
case $out in "PASS "*) ok "kill_own_tmux teardown leaves no server";; *) no "kill_own_tmux teardown leaves no server: $out";; esac
out=$(OWN_TMUX_WAIT=1 "$ROOT/test/check_tmux_leak.sh" --refuse "$T/new.sh" 2>&1)
case $out in "PASS "*) ok "a refused kill fails the kill_own_tmux fixture loudly";; *) no "a refused kill fails the kill_own_tmux fixture loudly: $out";; esac
out=$(OWN_TMUX_WAIT=1 "$ROOT/test/check_tmux_leak.sh" --refuse "$T/old.sh" 2>&1); rc=$?
case $out in "FAIL "*"passed silently"*) ok "control: the pre-#305 teardown leaks silently and the check says so (rc=$rc)";;
  *) no "control: the pre-#305 teardown leaks silently and the check says so: $out";; esac

# 3: the python twin, against a refusing stub and then the real tmux.
mkdir -p "$T/stub"
printf '#!/usr/bin/env bash\nfor a in "$@"; do [ "$a" = kill-server ] && { echo refused >&2; exit 1; }; done\nexec %q "$@"\n' \
  "$(command -v tmux)" > "$T/stub/tmux"
chmod +x "$T/stub/tmux"
tmux -L "$SOCK" -f /dev/null new-session -d -s own305 "sleep 300"
py=$(cd "$ROOT" && python3 - "$SOCK" "$T/stub/tmux" <<'EOF' 2>&1
import sys
sys.path.insert(0, "test")
from own_tmux import kill_own_tmux
sock, stub = sys.argv[1], sys.argv[2]
try:
    kill_own_tmux(sock, wait=1, tmux=stub)
    print("refused: no error")
except AssertionError as e:
    print("refused: " + str(e))
try:
    kill_own_tmux(sock, wait=5)
    print("real: ok")
except AssertionError as e:
    print("real: " + str(e))
EOF
)
case $py in *"refused: LEAK tmux -L $SOCK "*"refused"*) ok "python kill_own_tmux raises LEAK when the kill is refused";;
  *) no "python kill_own_tmux raises LEAK when the kill is refused: $py";; esac
case $py in *"real: ok"*) ok "python kill_own_tmux kills the server";; *) no "python kill_own_tmux kills the server: $py";; esac
if tmux -L "$SOCK" list-sessions >/dev/null 2>&1; then no "python kill_own_tmux: server $SOCK is gone"; else ok "python kill_own_tmux: server $SOCK is gone"; fi

# 4: lint. A test file that starts a real tmux server (new-session on its own -L socket) or kills one must tear down
# through kill_own_tmux. A file that starts no real server (a stub tmux on PATH) or proves its kill another way says
# why on a `# own-tmux: <reason>` line. A split test reads with the files it sources from its own directory
# (`. "$(dirname "$0")/x_common.sh"`), where its teardown lives.
own_tmux_lint() { # dir -> the files that start or kill a server without kill_own_tmux, space-led
  local f s d=$1 bad="" texts
  for f in "$d"/test_*.sh "$d"/test_*.py "$d"/eval_*.py "$d"/*_common.sh; do
    [ -f "$f" ] || continue
    case ${f##*/} in test_own_tmux_cleanup.sh) continue;; esac
    texts=("$f")
    while IFS= read -r s; do [ -f "$d/$s" ] && texts+=("$d/$s"); done < <(sed -n 's|^\. "\$(dirname "\$0")/\([A-Za-z0-9_.-]*\.sh\)".*|\1|p' "$f")
    cat "${texts[@]}" | grep -q '^# own-tmux: ' && continue
    if grep -qE 'kill-server|new-session' "$f" && ! cat "${texts[@]}" | grep -q 'kill_own_tmux'; then bad="$bad ${f##*/}"; fi
  done
  printf '%s' "$bad"
}
L=$T/lint; mkdir -p "$L"
printf 'tmux -L x new-session -d\n' > "$L/test_bare.sh"
printf '. "$(dirname "$0")/p_common.sh"\ntmux -L x new-session -d\n' > "$L/test_part.sh"
printf 'cleanup() { kill_own_tmux x; }\n' > "$L/p_common.sh"
printf '. "$(dirname "$0")/q_common.sh"\ntmux -L x new-session -d\n' > "$L/test_partless.sh"
printf 'cleanup() { tmux -L x kill-server; }\n' > "$L/q_common.sh"
out=$(own_tmux_lint "$L")
if [ "$out" = " test_bare.sh test_partless.sh q_common.sh" ]; then ok "lint fixture: a part counts its common file's kill_own_tmux, and only that"
else no "lint fixture: a part counts its common file's kill_own_tmux, and only that: got '$out'"; fi
bad=$(own_tmux_lint "$ROOT/test")
if [ -z "$bad" ]; then ok "lint: every test that starts or kills a tmux server tears down through kill_own_tmux"
else no "lint: these start or kill a tmux server without kill_own_tmux:$bad"; fi

# 5 (#640): a process of the test that outlives the kill can start a new server on the same private socket (anything
# that runs new-session there). Before #640 both twins saw "a server answers", never killed it, and printed the old
# pid's LEAK line after OWN_TMUX_WAIT. Now a new server on our own socket is killed the same way, by socket. The stub
# makes the race certain: right after each kill-server it starts a new server on that socket itself, once (the
# replacement case) or after every kill (the control: one that keeps coming back is still a LEAK, inside the bound).
# The real tmux is resolved before PATH changes, and the stub refuses to exec itself.
# #694: kill-server returns while the old server is still exiting (tmux 3.6a: cmd-kill-server.c SIGTERMs the server,
# server_signal sets server_exit, and server_accept then closes every new connection), so a new-session sent right
# away can land on the dying server and fail with "server exited unexpectedly", leaving no server at all. On a busy
# runner that broke the chain and both twins rightly said clean (rc=0). So the stub retries its respawn, within a
# bound, until its own server answers, and logs each respawn to respawn.log (ok, or FAIL when the bound ran out); the
# checks below read that log, so a stub that could not respawn fails as itself, never as a twin's result.
REAL_TMUX=$(command -v tmux)
mkdir -p "$T/respawn"
{
  echo '#!/usr/bin/env bash'
  printf 'real=%q; mode=%q; log=%q\n' "$REAL_TMUX" "$T/respawn.mode" "$T/respawn.log"
  echo '[ "$real" -ef "$0" ] && { echo "respawn stub: refusing to exec itself" >&2; exit 97; }'
  echo 'kill=; for a in "$@"; do [ "$a" = kill-server ] && kill=1; done'
  echo '[ -n "$kill" ] || exec "$real" "$@"'
  echo '"$real" "$@"; rc=$?'
  echo 'm=$(cat "$mode" 2>/dev/null)'
  echo 'if [ "$m" = once ] || [ "$m" = forever ]; then [ "$m" = once ] && : > "$mode"'
  echo '  e=; for t in $(seq 50); do'
  echo '    e=$("$real" -L "$2" -f /dev/null new-session -d -s again "sleep 300" 2>&1) && "$real" -L "$2" has-session -t again 2>/dev/null && break'
  echo '    e=${e:-no server answers after new-session}; sleep 0.1; done'
  echo '  if [ "$t" = 50 ] && ! "$real" -L "$2" has-session -t again 2>/dev/null; then echo "FAIL $e" >> "$log"'
  echo '  else echo "ok $("$real" -L "$2" list-sessions -F "#{pid}" 2>/dev/null | head -n 1) after $t try(s)" >> "$log"; fi; fi'
  echo 'exit "$rc"'
} > "$T/respawn/tmux"
chmod +x "$T/respawn/tmux"
py_kill() { (cd "$ROOT" && python3 -c 'import sys; sys.path.insert(0, "test"); from own_tmux import kill_own_tmux
kill_own_tmux(sys.argv[1], tmux=sys.argv[2])' "$1" "$T/respawn/tmux" 2>&1); }
sh_kill() { (PATH="$T/respawn:$PATH"; kill_own_tmux "$1" 2>&1); }
# start5: a fresh server on SOCK5, after the last one is gone (kill_own_tmux, on the real tmux, waits for its pid),
# so the start cannot land on a dying server either.
start5() {
  kill_own_tmux "$SOCK5" || return 1
  tmux -L "$SOCK5" -f /dev/null new-session -d -s own640 "sleep 300" && tmux -L "$SOCK5" has-session -t own640
}
for twin in sh py; do
  start5 || no "$twin: could not start the server on $SOCK5"
  echo once > "$T/respawn.mode"; : > "$T/respawn.log"
  out=$("${twin}_kill" "$SOCK5"); rc=$?
  left=no; tmux -L "$SOCK5" list-sessions >/dev/null 2>&1 && left=yes
  resp=$(grep -c '^ok ' "$T/respawn.log"); bad=$(grep '^FAIL' "$T/respawn.log")
  if [ -n "$bad" ]; then no "$twin replacement case: the stub could not start a new server on its socket: $bad"
  elif [ "$rc" = 0 ] && [ "$left" = no ] && [ ! -s "$T/respawn.mode" ] && [ "$resp" = 1 ]; then ok "$twin kill_own_tmux kills a new server started on its socket after the kill"
  else no "$twin kill_own_tmux kills a new server started on its socket after the kill (rc=$rc, left=$left, respawns=$resp): $out"; fi
  : > "$T/respawn.mode"
  start5 || no "$twin: could not start the server on $SOCK5"
  echo forever > "$T/respawn.mode"; : > "$T/respawn.log"
  t0=$SECONDS
  out=$(OWN_TMUX_WAIT=1 "${twin}_kill" "$SOCK5"); rc=$?
  took=$((SECONDS - t0))
  : > "$T/respawn.mode"
  resp=$(grep -c '^ok ' "$T/respawn.log"); bad=$(grep '^FAIL' "$T/respawn.log")
  if [ -n "$bad" ]; then no "control: $twin: the stub could not start a new server on its socket, so the control proves nothing: $bad"
  else case $rc:$out in [1-9]*"LEAK tmux -L $SOCK5: a new server (pid "*)
      if [ "$took" -le 10 ]; then ok "control: $twin says LEAK, a new server, when one keeps coming back (${took}s, $resp respawns)"
      else no "control: $twin says LEAK, but only after ${took}s"; fi;;
    *) no "control: $twin says LEAK, a new server, when one keeps coming back (rc=$rc, $resp respawns): $out";; esac; fi
  kill_own_tmux "$SOCK5" || no "$twin: the server the control left on $SOCK5 did not go away"
done

echo "---"
if [ "$FAILS" = 0 ]; then echo "ALL PASS"; else echo "$FAILS FAIL"; exit 1; fi

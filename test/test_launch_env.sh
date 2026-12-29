#!/usr/bin/env bash
# Issue #4: fleet launch --env KEY=VALUE (repeatable), FLEET_STRIP_EXTRA, FLEET_PRELAUNCH_HOOK and the env proof.
# Private tmux server, scratch state, stub CLIs. Exit 1 on any FAIL.
set -u
. "$(dirname "$0")/scrub_secret_env.sh"  # issue #321: no secret-shaped caller vars, umask 077
for v in $(env | sed -n 's/^\(FLEET_[A-Za-z0-9_]*\)=.*/\1/p'); do unset "$v"; done
. "$(dirname "$0")/no_host_roles.sh"  # issue #255: the drop above also drops run_all.py's host roles.toml shield
HERE=$(cd "$(dirname "$0")" && pwd -P)
FLEET=$HERE/../bin/fleet
T=$(mktemp -d "${TMPDIR:-/tmp}/fleetenv.XXXXXX")
export FLEET_TMUX_SOCKET=fleetenv-$$
export FLEET_TMUX_SESSION=envsess
export FLEET_STATE=$T/state
export FLEET_CLAUDE_BIN=$HERE/stubs/claude
export FLEET_DIR=$T
export FLEET_NO_DESKS=1
export FLEET_CLAUDE_HOME=$T/claude-home
export FLEET_STOP_WAIT=0  # the stub CLIs never exit on their own, so any grace only runs out before the TERM (#290)
# a parent-shell-only var: the tmux server started by the first launch inherits it, so a lane gets it unless stripped
export HELPER_MARK_X=1
# section (9) sets the CA variables itself. Unset them before the first launch starts the private tmux server, so the
# server's global env never holds the calling shell's values
CAVARS="SSL_CERT_FILE SSL_CERT_DIR REQUESTS_CA_BUNDLE CURL_CA_BUNDLE NODE_EXTRA_CA_CERTS UV_NATIVE_TLS UV_SYSTEM_CERTS"
for v in $CAVARS; do unset "$v"; done
CARE='^export \(SSL_CERT_FILE\|SSL_CERT_DIR\|REQUESTS_CA_BUNDLE\|CURL_CA_BUNDLE\|NODE_EXTRA_CA_CERTS\|UV_NATIVE_TLS\|UV_SYSTEM_CERTS\)='
mkdir -p "$FLEET_STATE"
printf '%s\n' HELPER_MARK_X A B BROWSER GH_BROWSER NOT_A_CA_KEY SSL_CERT_FILE SSL_CERT_DIR REQUESTS_CA_BUNDLE CURL_CA_BUNDLE \
  NODE_EXTRA_CA_CERTS UV_NATIVE_TLS UV_SYSTEM_CERTS > "$FLEET_STATE/stub-env-names"  # what the stub CLIs write down of their environment (#1209)
. "$(dirname "$0")/reap_run_procs.sh"  # issue #110: reap lane wrappers and stub CLIs that outlive the tmux server
cleanup() {
  local rc=$?
  kill_own_tmux "$FLEET_TMUX_SOCKET" || rc=1  # #305: a refused kill fails the test, never leaks silently
  reap_run_procs "$T"; rm -rf "$T"
  exit "$rc"
}
trap cleanup EXIT

FAILS=0
t() { # label cmd...
  local label=$1; shift
  if "$@" >/dev/null 2>&1; then echo "PASS $label"; else echo "FAIL $label"; FAILS=$((FAILS+1)); return 1; fi
}
has() { printf '%s' "$1" | grep -qF -- "$2"; }
hasnt() { ! printf '%s' "$1" | grep -qF -- "$2"; }
printf '%s\n' 'Do the thing.' > "$T/prompt.txt"
dry() { "$FLEET" launch --dry-run --cli claude --dir "$T" "$@" 2>&1; }
SENV=$FLEET_STATE/stub-claude.env
stubenv() { # wait for the claude stub's env dump of the latest launch
  local i; for i in $(seq 40); do [ -s "$SENV" ] && return 0; sleep 0.25; done; return 1
}
launch() { rm -f "$SENV"; "$FLEET" launch --no-proof --cli claude --dir "$T" "$@" >/dev/null 2>&1 && stubenv; }

# ---- (1) --dry-run shows the export lines; VALUE is shell-quoted
out=$(dry --env A=1 W1 prompt "$T/prompt.txt")
t "dry-run --env A=1 shows export A=1" bash -c 'printf "%s\n" "$1" | grep -qx "export A=1"' _ "$out"
NASTY='two words; $(touch /tmp/never-$$) `x` "q" '\''s'\'''
out=$(dry --env A=1 --env "B=$NASTY" W1 prompt "$T/prompt.txt")
line=$(printf '%s\n' "$out" | grep '^export B=')
t "dry-run: a VALUE with spaces, quotes and \$( ) is quoted (eval gives it back verbatim)" \
  bash -c 'eval "$1"; [ "$B" = "$2" ]' _ "$line" "$NASTY"
t "dry-run: two --env give two export lines in order" bash -c 'printf "%s\n" "$1" | grep "^export [AB]=" | head -1 | grep -qx "export A=1"' _ "$out"
out=$(dry --env A=1 --env A=2 W1 prompt "$T/prompt.txt")
t "dry-run: a repeated KEY keeps the last value, once" bash -c 'test "$(printf "%s\n" "$1" | grep -c "^export A=")" = 1 && printf "%s\n" "$1" | grep -qx "export A=2"' _ "$out"
out=$(dry --env 'E=' W1 prompt "$T/prompt.txt")
t "dry-run: an empty VALUE is allowed" bash -c 'printf "%s\n" "$1" | grep -qx "export E='"''"'"' _ "$out"
out=$(dry W1 prompt "$T/prompt.txt")
t "control: no --env, no extra export line" bash -c '! printf "%s\n" "$1" | grep -q "^export [A-Z]=" ' _ "$out"

# ---- (2) FLEET_STRIP_EXTRA is appended to the unset line, shown in --dry-run
out=$(FLEET_STRIP_EXTRA="HELPER_MARK_X OTHER_Y" dry W1 prompt "$T/prompt.txt")
t "dry-run: FLEET_STRIP_EXTRA vars end the unset line" bash -c 'printf "%s\n" "$1" | grep -q "^unset CLAUDE_CODE_CHILD_SESSION .* HELPER_MARK_X OTHER_Y$"' _ "$out"
out=$(dry W1 prompt "$T/prompt.txt")
t "control: without it the unset line has neither" bash -c '! printf "%s\n" "$1" | grep "^unset " | grep -q "HELPER_MARK_X"' _ "$out"

# ---- (2b) issue #370: the lane drops CLAUDE_CODE_DISABLE_DANGEROUS_RM_TIMEOUT, so a dangerous-rm / parse approval
# dialog auto-blocks after two minutes instead of waiting forever; it holds when the launching env exports it
out=$(CLAUDE_CODE_DISABLE_DANGEROUS_RM_TIMEOUT=1 dry W1 prompt "$T/prompt.txt")
t "dry-run: the unset line drops CLAUDE_CODE_DISABLE_DANGEROUS_RM_TIMEOUT" bash -c 'printf "%s\n" "$1" | grep "^unset " | grep -qw CLAUDE_CODE_DISABLE_DANGEROUS_RM_TIMEOUT' _ "$out"
t "the unset line clears it from an env that exports it" bash -c 'eval "$(printf "%s\n" "$1" | grep "^unset ")"; [ -z "${CLAUDE_CODE_DISABLE_DANGEROUS_RM_TIMEOUT+x}" ]' _ "$out"

# ---- (3) validation
for bad in '1A=x' 'A-B=x' ' A=x' '=x'; do
  out=$(dry --env "$bad" W1 prompt "$T/prompt.txt"); rc=$?
  t "--env '$bad': FAIL not an env var name" bash -c 'test "$2" = 1 && printf "%s" "$1" | grep -q "^FAIL --env: not an env var name"' _ "$out" "$rc"
done
out=$(dry --env NOEQ W1 prompt "$T/prompt.txt"); rc=$?
t "--env without = : FAIL want KEY=VALUE" bash -c 'test "$2" = 1 && printf "%s" "$1" | grep -q "^FAIL --env: want KEY=VALUE"' _ "$out" "$rc"
out=$(dry --env FLEET_NAME=x W1 prompt "$T/prompt.txt"); rc=$?
t "--env FLEET_NAME=x: FAIL set by fleet launch itself" bash -c 'test "$2" = 1 && printf "%s" "$1" | grep -q "^FAIL --env: FLEET_NAME is set by fleet launch itself"' _ "$out" "$rc"
out=$(FLEET_STRIP_EXTRA='OK_1 bad-name' dry W1 prompt "$T/prompt.txt"); rc=$?
t "FLEET_STRIP_EXTRA with a bad name: FAIL" bash -c 'test "$2" = 1 && printf "%s" "$1" | grep -q "^FAIL FLEET_STRIP_EXTRA: not an env var name: bad-name"' _ "$out" "$rc"
t "no state written by the dry runs" test ! -e "$FLEET_STATE/roster.json"

# ---- (4) a real launch: the CLI gets the exports, the stripped var is gone, launch.json stores the set
launch E0 prompt "$T/prompt.txt"
t "control: lane E0 (no strip) sees HELPER_MARK_X=1" grep -qx 'HELPER_MARK_X=1' "$SENV"
FLEET_STRIP_EXTRA=HELPER_MARK_X launch --env A=1 --env "B=x y" E1 prompt "$T/prompt.txt"
t "E1's CLI got A=1" grep -qx 'A=1' "$SENV"
t "E1's CLI got B=x y" grep -qx 'B=x y' "$SENV"
t "E1's CLI did not get the stripped HELPER_MARK_X" bash -c '! grep -q "^HELPER_MARK_X=" "$1"' _ "$SENV"
t "launch/E1.launch.json stores env {A:1, B:x y}" jq -e '.env == {"A":"1","B":"x y"}' "$FLEET_STATE/launch/E1.launch.json"

# ---- (5) resume reapplies the stored set; an explicit --env replaces it
"$FLEET" stop E1 >/dev/null 2>&1
launch E1 resume 00000000-0000-4000-8000-0000000000e1
t "resume with no --env reapplies A=1" grep -qx 'A=1' "$SENV"
t "resume with no --env reapplies B=x y" grep -qx 'B=x y' "$SENV"
t "resume keeps the stored set in launch.json" jq -e '.env == {"A":"1","B":"x y"}' "$FLEET_STATE/launch/E1.launch.json"
"$FLEET" stop E1 >/dev/null 2>&1
launch --env A=2 E1 resume 00000000-0000-4000-8000-0000000000e1
t "resume with --env A=2 uses it" grep -qx 'A=2' "$SENV"
t "resume with an explicit --env set replaces the stored one" bash -c '! grep -q "^B=" "$1"' _ "$SENV"
"$FLEET" stop E1 >/dev/null 2>&1

# ---- (6) FLEET_PRELAUNCH_HOOK: prints KEY=VALUE lines; nonzero refuses; --env wins on a clash
out=$(FLEET_PRELAUNCH_HOOK='printf "# c\n\nH_NAME=%s\nH_MODE=%s\nA=hook\n" "$1" "$2"' dry --env A=cli W1 prompt "$T/prompt.txt")
t "hook: its KEY=VALUE lines are exported (args name, mode)" bash -c 'printf "%s\n" "$1" | grep -qx "export H_NAME=W1" && printf "%s\n" "$1" | grep -qx "export H_MODE=prompt"' _ "$out"
t "hook: --env wins over the hook on the same KEY" bash -c 'printf "%s\n" "$1" | grep -qx "export A=cli" && ! printf "%s\n" "$1" | grep -q "^export A=hook"' _ "$out"
out=$(FLEET_PRELAUNCH_HOOK='echo no >&2; exit 3' dry W1 prompt "$T/prompt.txt"); rc=$?
t "hook exit 3: launch refused with FAIL" bash -c 'test "$2" = 1 && printf "%s" "$1" | grep -q "^FAIL FLEET_PRELAUNCH_HOOK refused the launch of W1 (exit 3)"' _ "$out" "$rc"
out=$(FLEET_PRELAUNCH_HOOK='echo "bad line"' dry W1 prompt "$T/prompt.txt"); rc=$?
t "hook printing a non KEY=VALUE line: FAIL" bash -c 'test "$2" = 1 && printf "%s" "$1" | grep -q "^FAIL FLEET_PRELAUNCH_HOOK: want KEY=VALUE"' _ "$out" "$rc"

printf '#!/usr/bin/env bash\nprintf "HP_ARGS=%%s|%%s|%%s\\n" "$1" "$2" "$3"\n' > "$T/hook.sh"; chmod +x "$T/hook.sh"
out=$(FLEET_PRELAUNCH_HOOK=$T/hook.sh dry W1 prompt "$T/prompt.txt")
t "hook as an executable path gets NAME MODE ARG" bash -c 'printf "%s\n" "$1" | grep -qxF "export HP_ARGS=W1\\|prompt\\|$2"' _ "$out" "$T/prompt.txt" \
  || printf '    launcher said: %s\n' "$(printf '%s\n' "$out" | grep HP_)"

# ---- (7) env proof: a key that never reaches the CLI process fails the launch, naming it
pr() { FLEET_CLAUDE_BIN=$HERE/stubs/claude-dialog FLEET_PROOF_TIMEOUT=3 "$FLEET" launch --cli claude --dir "$T" "$@" 2>&1; }
out=$(pr --env DROPME_X=1 DENVDROP prompt "$T/prompt.txt"); rc=$?
t "env proof: a dropped --env key FAILs naming env:DROPME_X" bash -c 'test "$2" = 1 && printf "%s" "$1" | grep -q "^FAIL .*env check failed:.* env:DROPME_X"' _ "$out" "$rc" \
  || printf '    launcher said: %s\n' "$out"
out=$(pr --env KEEP_X=1 EPLAIN prompt "$T/prompt.txt")
t "control: a key that arrives passes the env proof (fails later, on the transcript)" bash -c 'printf "%s" "$1" | grep -q "transcript never appeared" && ! printf "%s" "$1" | grep -q "env:KEEP_X"' _ "$out" \
  || printf '    launcher said: %s\n' "$out"

# ---- (7b) env proof on a process whose env macOS hides: a shell-script stub is a SKIP with the reason, not a FAIL;
# any other such process still FAILs (env-unreadable). A readable wrong env still FAILs: (7) above and DNOENV in
# test_fleet.sh run the Python stub, whose env ps shows. On Linux /proc/<pid>/environ is always readable: no skip.
# Issue #254: whether macOS hides an env depends on the binary (an Apple platform binary such as /bin/bash or
# /usr/bin/perl: hidden; a Homebrew or other non-platform bash: shown), so each case pins its own interpreter and
# PATH and probes that exact interpreter, never one probe for all and never whichever bash is first on PATH.
env_shown() { # CMD... -> 0 if `ps e` shows the env of CMD, started with HIDEPROBE_X=1 (polled, bounded)
  HIDEPROBE_X=1 "$@" & local p=$! e= a= i rc=1
  for i in $(seq 50); do  # wait until the process is the probe command, not the fork before its exec
    a=$(ps ww -o command= -p "$p" 2>/dev/null); case $a in *"sleep 30"*) break ;; esac; sleep 0.1
  done
  e=$(ps eww -o command= -p "$p" 2>/dev/null); case $e in *HIDEPROBE_X=1*) rc=0 ;; esac
  kill "$p" 2>/dev/null; wait "$p" 2>/dev/null; return "$rc"
}
if [ "$(uname)" = Darwin ]; then
  mkdir -p "$T/stubs" "$T/rbash"
  # the stub with its interpreter pinned to the platform bash, whatever bash is first on PATH
  sed '1s|.*|#!/bin/bash|' "$HERE/stubs/claude" > "$T/stubs/claude-binbash"; chmod +x "$T/stubs/claude-binbash"
  # a non-platform bash (what a Homebrew bash is): an ad-hoc signed copy of /bin/bash, whose env ps shows
  RBASH=
  if cp /bin/bash "$T/rbash/bash" && codesign --remove-signature "$T/rbash/bash" >/dev/null 2>&1 \
     && codesign -f -s - "$T/rbash/bash" >/dev/null 2>&1 && env_shown "$T/rbash/bash" -c 'sleep 30; :'; then
    RBASH=$T/rbash
  fi
  # pinned /bin/bash stub, launched with the readable bash first on PATH when there is one (the #254 machine)
  out=$(FLEET_CLAUDE_BIN=$T/stubs/claude-binbash FLEET_PROOF_TIMEOUT=3 "$FLEET" launch --cli claude --dir "$T" \
    --env KEEP_Y=1 ${RBASH:+--env "PATH=$RBASH:$PATH"} ESCRIPT prompt "$T/prompt.txt" 2>&1)
  if env_shown /bin/bash -c 'sleep 30; :'; then
    echo "SKIP env proof hidden-env script case: this macOS shows /bin/bash's env to ps e (SIP off?); checking it passes instead"
    t "readable env, script stub (/bin/bash): env check passes, no SKIP, on to the transcript proof" bash -c 'printf "%s" "$1" | grep -q "transcript never appeared" && ! printf "%s" "$1" | grep -qE "^SKIP|env check failed"' _ "$out" \
      || printf '    launcher said: %s\n' "$out"
  else
    t "script stub (/bin/bash): env check is a SKIP naming the reason, not a FAIL" bash -c 'printf "%s" "$1" | grep -q "^SKIP env check of ESCRIPT: env not readable for script process (bash, pid [0-9]*); the argv checks passed" && ! printf "%s" "$1" | grep -q "env check failed"' _ "$out" \
      || printf '    launcher said: %s\n' "$out"
    t "script stub (/bin/bash): the launch goes on to the transcript proof" bash -c 'printf "%s" "$1" | grep -q "transcript never appeared"' _ "$out"
    t "script stub (/bin/bash): the skip is in fleet.log" grep -q "ESCRIPT env check skipped: env not readable for script process" "$FLEET_STATE/log/fleet.log"
  fi
  "$FLEET" stop ESCRIPT >/dev/null 2>&1
  # issue #254 itself: the `#!/usr/bin/env bash` stub with a non-platform bash first on PATH has a readable env, so the
  # launcher runs the full env proof (every --env key checked) instead of skipping it
  if [ -n "$RBASH" ]; then
    out=$(FLEET_CLAUDE_BIN=$HERE/stubs/claude FLEET_PROOF_TIMEOUT=3 "$FLEET" launch --cli claude --dir "$T" \
      --env KEEP_Z=1 --env "PATH=$RBASH:$PATH" ERBASH prompt "$T/prompt.txt" 2>&1)
    t "#254: script stub under a non-platform bash: env check passes, no SKIP, on to the transcript proof" bash -c 'printf "%s" "$1" | grep -q "transcript never appeared" && ! printf "%s" "$1" | grep -qE "^SKIP|env check failed"' _ "$out" \
      || printf '    launcher said: %s\n' "$out"
    t "#254: no env-check skip for ERBASH in fleet.log" bash -c '! grep -q "ERBASH env check skipped" "$1"' _ "$FLEET_STATE/log/fleet.log"
    "$FLEET" stop ERBASH >/dev/null 2>&1
  else
    echo "SKIP #254 non-platform bash case: could not make an ad-hoc signed bash whose env ps shows (codesign missing?)"
  fi
  out=$(FLEET_CLAUDE_BIN=$HERE/stubs/claude-platform FLEET_PROOF_TIMEOUT=3 "$FLEET" launch --cli claude --dir "$T" EPLATFORM prompt "$T/prompt.txt" 2>&1); rc=$?
  if env_shown /usr/bin/perl -e 'sleep 30'; then
    echo "SKIP env proof hidden-env platform case: this macOS shows /usr/bin/perl's env to ps e (SIP off?); checking it passes instead"
    t "readable env, platform binary (perl): no env-unreadable" bash -c '! printf "%s" "$1" | grep -qE "env-unreadable|^SKIP"' _ "$out" \
      || printf '    launcher said: %s\n' "$out"
  else
    t "non-script process with a hidden env: FAIL env-unreadable, no SKIP" bash -c 'test "$2" = 1 && printf "%s" "$1" | grep -q "^FAIL .*env check failed: env-unreadable" && ! printf "%s" "$1" | grep -q "^SKIP"' _ "$out" "$rc" \
      || printf '    launcher said: %s\n' "$out"
  fi
  "$FLEET" stop EPLATFORM >/dev/null 2>&1
  out=$(pr --env DROPME_X=1 DENVDROP2 prompt "$T/prompt.txt"); rc=$?
  t "readable env (Python stub) with a dropped key still FAILs, no SKIP" bash -c 'test "$2" = 1 && printf "%s" "$1" | grep -q "^FAIL .*env check failed:.* env:DROPME_X" && ! printf "%s" "$1" | grep -q "^SKIP"' _ "$out" "$rc" \
    || printf '    launcher said: %s\n' "$out"
else
  echo "PASS env proof script-stub skip: not macOS, /proc env is readable (nothing to skip)"
fi

# ---- (8) issue #71: every lane but AUTH gets BROWSER and GH_BROWSER = bin/fleet-browser-guard; --env wins; opt-out
NB=$(cd "$HERE/../bin" && pwd -P)/fleet-browser-guard
NBQ=$(printf '%q' "$NB")
out=$(dry W1 prompt "$T/prompt.txt")
t "worker (default role): BROWSER and GH_BROWSER are the guard" bash -c 'printf "%s
" "$1" | grep -qxF "export BROWSER=$2" && printf "%s
" "$1" | grep -qxF "export GH_BROWSER=$2"' _ "$out" "$NBQ" \
  || printf '    launcher said: %s
' "$(printf '%s
' "$out" | grep BROWSER)"
out=$("$FLEET" launch --dry-run --cli codex --dir "$T" W1 prompt "$T/prompt.txt" 2>&1)
t "a codex worker gets it too (CLI-agnostic export)" bash -c 'printf "%s
" "$1" | grep -qxF "export BROWSER=$2"' _ "$out" "$NBQ"
# issue #86: a probe lane launches only under a registered probe id
PID86=$(FLEET_ROLE=decide "$HERE/../bin/fleet-probe" start acme/widget --what "launch env test" 2>/dev/null | awk '/PROBE-REQUEST/ {print $2; exit}')
for r in probe route decide watch learn; do
  nm=W1; [ "$r" = probe ] && nm=$PID86
  out=$(dry --role $r "$nm" prompt "$T/prompt.txt")
  t "role $r gets the guard" bash -c 'printf "%s
" "$1" | grep -qxF "export BROWSER=$2"' _ "$out" "$NBQ"
done
out=$(dry --role auth W1 prompt "$T/prompt.txt")
t "the AUTH role keeps the real browser (no BROWSER or GH_BROWSER export)" bash -c '! printf "%s
" "$1" | grep -q "^export \(GH_\)\?BROWSER="' _ "$out"
out=$(dry --role auth W1 desk)
t "the AUTH desk keeps the real browser" bash -c '! printf "%s
" "$1" | grep -q "^export \(GH_\)\?BROWSER="' _ "$out"
out=$(dry --env BROWSER=/bin/echo W1 prompt "$T/prompt.txt")
t "an explicit --env BROWSER is exported after the guard, so it wins" \
  bash -c 'printf "%s
" "$1" | grep "^export BROWSER=" | tail -1 | grep -qx "export BROWSER=/bin/echo"' _ "$out"
out=$(FLEET_BROWSER_GUARD=0 dry W1 prompt "$T/prompt.txt")
t "FLEET_BROWSER_GUARD=0 turns it off" bash -c '! printf "%s
" "$1" | grep -q "^export \(GH_\)\?BROWSER="' _ "$out"
launch E8 prompt "$T/prompt.txt"
t "a real worker launch: the CLI process sees BROWSER=guard" grep -qxF "BROWSER=$NB" "$SENV"
"$FLEET" stop E8 >/dev/null 2>&1
launch E8 resume 00000000-0000-4000-8000-0000000000e8
t "resume: still the guard" grep -qxF "GH_BROWSER=$NB" "$SENV"
"$FLEET" stop E8 >/dev/null 2>&1
# the guard itself: opens nothing, logs a breach (host only), tells AUTH, exits 0 even with no writable state
err=$(env -u TMUX -u TMUX_PANE FLEET_NAME=W8 FLEET_ROLE=worker "$NB" 'https://user:tok@login.example.com:8443/device?user_code=QQQQ-ZZZZ' 2>&1 >/dev/null); rc=$?
t "guard exits 0 and points the lane at fleet auth ask" bash -c 'test "$2" = 0 && printf "%s" "$1" | grep -qF "fleet auth ask"' _ "$err" "$rc"
t "guard logged a breach row for W8 with scheme, host and port only" jq -se 'map(select(.event=="breach" and .for=="W8" and .lane=="W8" and .url=="https://login.example.com:8443")) | length == 1' "$FLEET_STATE/auth/auth-log.jsonl"
t "the URL's userinfo and query never reach the auth log" bash -c '! grep -q "QQQQ\|tok@" "$1"' _ "$FLEET_STATE/auth/auth-log.jsonl"
t "AUTH got the breach in its inbox" grep -q "AUTH BREACH" "$FLEET_STATE/inbox/AUTH.jsonl"
env -u TMUX -u TMUX_PANE FLEET_STATE=/dev/null/nope FLEET_NAME=W8 "$NB" https://x.example.com >/dev/null 2>&1; rc=$?
t "guard exits 0 even when the breach can't be written" test "$rc" = 0
# python webbrowser with BROWSER=guard: reports opened (no fallback to the OS browser) and logs a second breach
# (webbrowser.get(), never webbrowser.open(): a regression must not open a real browser)
env -u TMUX -u TMUX_PANE FLEET_NAME=W8 BROWSER=$NB python3 -I -c 'import sys,webbrowser; sys.exit(0 if webbrowser.get().open("https://y.example.com/a") else 1)' 2>/dev/null; rc=$?
t "webbrowser.get() with BROWSER=guard returns True" test "$rc" = 0
for i in $(seq 40); do [ "$(grep -c '"breach"' "$FLEET_STATE/auth/auth-log.jsonl")" -ge 2 ] && break; sleep 0.25; done
t "webbrowser's call reached the guard (second breach row, y.example.com)" grep -q 'https://y.example.com"' "$FLEET_STATE/auth/auth-log.jsonl"

# ---- (9) issue #99: CA bundle variables from the shell, else FLEET_ENV_FILE; --env and the hook win; never stored
# The lane can still get a CA variable fleet never exported: tmux runs the window script through its default-shell,
# whose startup files (a zsh ~/.zshenv, say) may export one. So the checks below look at what fleet writes into the
# window script and at the values this test set, not at whether the lane has any CA variable at all.
cat > "$T/fleet-env" <<'EOF9'
# a comment

SSL_CERT_FILE=/tmp/x/file-ca.pem
REQUESTS_CA_BUNDLE="/tmp/x/quoted ca.pem"
CURL_CA_BUNDLE='/tmp/x/single.pem'
NODE_EXTRA_CA_CERTS=/tmp/x/node.pem
NOT_A_CA_KEY=leak
export_me=nope
EOF9
export FLEET_ENV_FILE=$T/fleet-env
launch C1 prompt "$T/prompt.txt"
t "CA file value: SSL_CERT_FILE reaches the lane" grep -qx 'SSL_CERT_FILE=/tmp/x/file-ca.pem' "$SENV"
t "CA file value: double quotes stripped, space kept" grep -qx 'REQUESTS_CA_BUNDLE=/tmp/x/quoted ca.pem' "$SENV"
t "CA file value: single quotes stripped" grep -qx 'CURL_CA_BUNDLE=/tmp/x/single.pem' "$SENV"
t "CA file: a non-CA key (NOT_A_CA_KEY) is ignored" bash -c '! grep -q "^NOT_A_CA_KEY=" "$1"' _ "$SENV"
t "CA file: a CA key absent from the file is not exported" bash -c '! grep -q "^export SSL_CERT_DIR=" "$1"' _ "$FLEET_STATE/launch/C1.sh"
t "CA values are not in launch/C1.launch.json" jq -e '(.env // {}) == {}' "$FLEET_STATE/launch/C1.launch.json"
"$FLEET" stop C1 >/dev/null 2>&1
SSL_CERT_FILE=/tmp/x/shell-ca.pem launch C2 prompt "$T/prompt.txt"
t "shell value wins over the file" grep -qx 'SSL_CERT_FILE=/tmp/x/shell-ca.pem' "$SENV"
t "shell-set key does not hide the file's other keys" grep -qx 'NODE_EXTRA_CA_CERTS=/tmp/x/node.pem' "$SENV"
"$FLEET" stop C2 >/dev/null 2>&1
SSL_CERT_FILE=/tmp/x/shell-ca.pem launch --env SSL_CERT_FILE=/tmp/x/env-ca.pem C3 prompt "$T/prompt.txt"
t "--env wins over shell and file" grep -qx 'SSL_CERT_FILE=/tmp/x/env-ca.pem' "$SENV"
t "--env CA key is stored, the file's keys are not" jq -e '.env == {"SSL_CERT_FILE":"/tmp/x/env-ca.pem"}' "$FLEET_STATE/launch/C3.launch.json"
"$FLEET" stop C3 >/dev/null 2>&1
FLEET_PRELAUNCH_HOOK='echo NODE_EXTRA_CA_CERTS=/tmp/x/hook.pem' launch C4 prompt "$T/prompt.txt"
t "FLEET_PRELAUNCH_HOOK wins over the file" grep -qx 'NODE_EXTRA_CA_CERTS=/tmp/x/hook.pem' "$SENV"
"$FLEET" stop C4 >/dev/null 2>&1
FLEET_NO_CA_ENV=1 SSL_CERT_DIR=/tmp/x/dir launch C5 prompt "$T/prompt.txt"
t "FLEET_NO_CA_ENV=1: the window script exports no CA variable" bash -c '! grep -q "$2" "$1"' _ "$FLEET_STATE/launch/C5.sh" "$CARE"
t "FLEET_NO_CA_ENV=1: neither the shell's nor the file's CA value reaches the lane" bash -c '! grep -q "=/tmp/x/" "$1"' _ "$SENV"
t "control: without it the same launch exports the CA variables" bash -c 'grep -q "$2" "$1"' _ "$FLEET_STATE/launch/C1.sh" "$CARE"
"$FLEET" stop C5 >/dev/null 2>&1
out=$(FLEET_ENV_FILE=$T/none dry W1 prompt "$T/prompt.txt")
t "no env file and no shell value: no CA export line" bash -c '! printf "%s\n" "$1" | grep -q "^export \(SSL_\|REQUESTS_\|CURL_\|NODE_EXTRA\|UV_\)"' _ "$out"
unset FLEET_ENV_FILE

[ "$FAILS" = 0 ] && echo "ALL PASS" || { echo "$FAILS FAILED"; exit 1; }

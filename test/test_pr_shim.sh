#!/usr/bin/env bash
# test_pr_shim.sh: issue #232, every CLI lane records the PR its session opens, with no manual step.
# Scratch FLEET_STATE, made-up repos, lanes and session ids; stub CLIs and a stub gh; no tmux, nothing live.
# (1) per launch path (claude, codex, opencode, kiro, agy): the lane script a dry-run launch prints is run with a stub
#     CLI whose "shell tool" runs `gh pr create` (codex's as a login shell unless the launch turned that off; claude's
#     then runs the role PostToolUse hook, as Claude Code does). Each lane ends with exactly one ledger row, its own lane
#     name and session id (claude: the hook's row; the others: the shim's)
# (2) the shim itself: output and exit code pass through unchanged on success and on failure, a failure records
#     nothing, every other gh command and a non-lane shell are untouched, a user's own gh wrapper ahead on PATH still
#     runs with the same args and GH_TOKEN, the real gh never sees the shim dir on PATH, no token lands in the state dir
set -u
for v in $(env | sed -n 's/^\(FLEET_[A-Za-z0-9_]*\)=.*/\1/p'); do unset "$v"; done
unset GH_TOKEN GITHUB_TOKEN CLAUDE_CONFIG_DIR
SRC=$(cd "$(dirname "$0")/.." && pwd -P)
F=$SRC/bin/fleet
T=$(mktemp -d "${TMPDIR:-/tmp}/fleet-test-232.XXXXXX"); T=$(cd "$T" && pwd -P)
trap 'rm -rf "${T:?}"' EXIT
fails=0
pass() { printf 'PASS %s\n' "$1"; }
fail() { printf 'FAIL %s\n' "$1"; fails=$((fails + 1)); }
eq() { if [ "$2" = "$3" ]; then pass "$1"; else fail "$1 (want '$3' got '$2')"; fi; }
has() { case $2 in *"$3"*) pass "$1" ;; *) fail "$1 (no '$3' in: $(printf '%s' "$2" | head -5))" ;; esac; }
hasnt() { case $2 in *"$3"*) fail "$1 (found '$3')" ;; *) pass "$1" ;; esac; }
command -v jq >/dev/null 2>&1 || { echo "FAIL jq is required"; exit 1; }
PY=$(command -v python3) JQ=$(command -v jq)

export HOME=$T/home FLEET_STATE=$T/state FLEET_DIR=$T FLEET_NO_DESKS=1 FLEET_TMUX_SOCKET=prshim-$$ FLEET_TMUX_SESSION=prshim
export FLEET_AGY_HOME=$T/agy-home FLEET_BROWSER_GUARD=0 STUB_LOG=$T/log
mkdir -p "$HOME" "$FLEET_STATE" "$T/realbin" "$T/userbin" "$T/clis" "$STUB_LOG" "$FLEET_AGY_HOME"
L=$FLEET_STATE/pr-ledger.jsonl
printf 'Open the PR.\n' > "$T/prompt.txt"

# ---- stubs: the real gh (and glab), a user's own gh wrapper ahead of it on PATH, and one agent CLI per kind
cat > "$T/realbin/gh" <<'EOF'
#!/usr/bin/env bash
printf '%s\n' "$PATH" > "$STUB_LOG/realgh.path"
case "$1 $2" in
  "pr create")
    if [ -n "${STUB_GH_FAIL:-}" ]; then
      printf 'partial stdout line\n'
      printf 'a pull request for branch "feat" into branch "main" already exists:\nhttps://github.com/acme/widgets/pull/3\n' >&2
      exit 1
    fi
    printf '\nCreating pull request for feat into main in acme/widgets\n\n' >&2
    printf 'https://github.com/acme/widgets/pull/%s\n' "${STUB_PR:-7}" ;;
  *) printf 'other: %s\n' "$*"; printf 'other-err\n' >&2; exit "${STUB_RC:-0}" ;;
esac
EOF
cat > "$T/realbin/glab" <<'EOF'
#!/usr/bin/env bash
printf 'https://gitlab.example.com/grp/sub/proj/-/merge_requests/%s\n' "${STUB_PR:-5}"
EOF
# like a user's own gh wrapper: logs that it ran (args, whether GH_TOKEN is set), then execs the real gh by path
cat > "$T/userbin/gh" <<EOF
#!/usr/bin/env bash
printf 'wrapper args=%s token=%s\n' "\$*" "\${GH_TOKEN:+set}" >> "\$STUB_LOG/wrapper.log"
exec "$T/realbin/gh" "\$@"
EOF
# an agent CLI's shell tool: runs one command in a shell. codex uses a login shell unless -c allow_login_shell=false;
# on macOS a login shell rebuilds PATH (path_helper, rc files), modelled here as the pr-shim dir moving to the end
cat > "$T/clis/agent" <<'EOF'
#!/usr/bin/env bash
kind=${0##*/}
cmd=${STUB_CMD:-gh pr create --title t --body b}
p=$PATH
if [ "$kind" = codex ]; then
  case " $* " in *" allow_login_shell=false "*) ;; *)
    p=$(printf '%s' "$PATH" | tr ':' '\n' | grep -v '/pr-shim$' | tr '\n' ':'); p=${p%:}
    printf '%s' "$PATH" | tr ':' '\n' | grep -q '/pr-shim$' && p=$p:$(printf '%s' "$PATH" | tr ':' '\n' | grep '/pr-shim$' | head -1) ;;
  esac
fi
o=$(PATH=$p bash -c "$cmd" 2>"$STUB_LOG/$kind.err"); rc=$?
printf '%s\n' "$o" > "$STUB_LOG/$kind.out"
if [ "$kind" = claude ]; then  # Claude Code runs the role's PostToolUse Bash hook with the tool call as JSON
  sid=; prev=
  for a in "$@"; do case $prev in --session-id|--resume) sid=$a ;; esac; prev=$a; done
  hook=$(jq -r '.hooks.PostToolUse[] | select(.matcher=="Bash") | .hooks[].command' "$STUB_HOOK_FILE" | grep fleet_pr_ledger)
  jq -cn --arg c "$cmd" --arg o "$o" --arg s "$sid" --arg t "$STUB_LOG/$sid.jsonl" \
    '{tool_name:"Bash",tool_input:{command:$c},tool_response:{stdout:$o,stderr:""},session_id:$s,transcript_path:$t}' \
    | bash -c "$hook"
fi
exit $rc
EOF
chmod +x "$T/realbin/gh" "$T/realbin/glab" "$T/userbin/gh" "$T/clis/agent"
for k in claude codex opencode kiro agy; do ln -s agent "$T/clis/$k"; done
export STUB_HOOK_FILE=$SRC/roles/worker.claude.json
export FLEET_CLAUDE_BIN=$T/clis/claude FLEET_CODEX_BIN=$T/clis/codex FLEET_OPENCODE_BIN=$T/clis/opencode
export FLEET_KIRO_BIN=$T/clis/kiro FLEET_AGY_BIN=$T/clis/agy
# the lanes' PATH: the user's wrapper first, then the real gh, then only what the stubs need
BASEPATH=$T/userbin:$T/realbin:$(dirname "$PY"):$(dirname "$JQ"):/usr/bin:/bin
sid() { printf '%08d-0000-4000-8000-%012d' "$1" "$1"; }
roster() { # name cli sid ... -> roster.json
  local j='{}'
  while [ $# -gt 0 ]; do
    j=$(jq -c --arg n "$1" --arg c "$2" --arg s "$3" '. + {($n): {name:$n, cli:$c, role:"worker", session_id:$s}}' <<< "$j")
    shift 3
  done
  printf '%s\n' "$j" > "$FLEET_STATE/roster.json"
}
script_of() { # dry-run output -> the lane script body
  printf '%s\n' "$1" | awk '/^## script /{on=1; next} /^## /{on=0} on'
}
rows_for() { [ -f "$L" ] && jq -c --arg n "$1" 'select(.lane==$n)' "$L" || true; }

# ---- (1) one lane per launch path
KINDS="claude codex opencode kiro agy"
args=()
i=0
for k in $KINDS; do i=$((i + 1)); args+=("pr-$k" "$k" "$(sid $i)"); done
roster "${args[@]}"
i=0
for k in $KINDS; do
  i=$((i + 1)); n=pr-$k
  if [ "$k" = claude ]; then  # a claude launch resumes nothing; its session id is the one it passes --session-id
    out=$("$F" launch --dry-run --cli "$k" --dir "$T" "$n" resume "$(sid $i)" 2>&1)
  else
    out=$("$F" launch --dry-run --cli "$k" --dir "$T" "$n" prompt "$T/prompt.txt" 2>&1)
  fi
  body=$(script_of "$out")
  [ -n "$body" ] || { fail "$k: dry-run printed a lane script (got: $(printf '%s' "$out" | head -3))"; continue; }
  printf '%s\n' "$body" > "$T/lane-$k.sh"
  STUB_PR=$((100 + i)) PATH=$BASEPATH bash "$T/lane-$k.sh" > /dev/null 2>&1
  eq "$k: the stub CLI's gh pr create printed the PR URL" "$(cat "$STUB_LOG/$k.out" 2>/dev/null)" "https://github.com/acme/widgets/pull/$((100 + i))"
  r=$(rows_for "$n")
  eq "$k: exactly one ledger row for lane $n" "$(printf '%s' "$r" | grep -c .)" 1
  eq "$k: the row is PR #$((100 + i))" "$(printf '%s' "$r" | jq -r .number 2>/dev/null | head -1)" "$((100 + i))"
  eq "$k: the row has the lane's session id" "$(printf '%s' "$r" | jq -r .session_id 2>/dev/null | head -1)" "$(sid $i)"
  eq "$k: the row's cli" "$(printf '%s' "$r" | jq -r .cli 2>/dev/null | head -1)" "$k"
  if [ "$k" = claude ]; then want=hook; else want=shim; fi
  eq "$k: the row's source" "$(printf '%s' "$r" | jq -r .source 2>/dev/null | head -1)" "$want"
done
eq "five lanes, five rows: nothing recorded twice" "$(wc -l < "$L" 2>/dev/null | tr -d ' ')" 5
out=$("$F" who-opened acme/widgets#102 2>&1)
has "who-opened names the codex lane and its session" "$out" "opened by: lane pr-codex (codex)  session $(sid 2)"

# codex: the launch turns its login shell off (fresh and resume); with FLEET_CODEX_LOGIN_SHELL=1 it stays a login shell
out=$("$F" launch --dry-run --cli codex --dir "$T" pr-codex prompt "$T/prompt.txt" 2>&1)
has "codex fresh launch: -c allow_login_shell=false" "$(script_of "$out")" "-c allow_login_shell=false"
out=$("$F" launch --dry-run --cli codex --dir "$T" pr-codex resume "$(sid 2)" 2>&1)
has "codex resume: -c allow_login_shell=false before resume" "$(script_of "$out")" "-c allow_login_shell=false -C"
out=$("$F" launch --dry-run --cli opencode --dir "$T" pr-opencode prompt "$T/prompt.txt" 2>&1)
hasnt "control: opencode gets no codex flag" "$(script_of "$out")" "allow_login_shell"
roster pr-cx-login codex "$(sid 20)"
out=$(FLEET_CODEX_LOGIN_SHELL=1 "$F" launch --dry-run --cli codex --dir "$T" pr-cx-login prompt "$T/prompt.txt" 2>&1)
body=$(script_of "$out")
hasnt "FLEET_CODEX_LOGIN_SHELL=1: no allow_login_shell flag" "$body" "allow_login_shell"
printf '%s\n' "$body" > "$T/lane-cx-login.sh"
STUB_PR=120 PATH=$BASEPATH bash "$T/lane-cx-login.sh" > /dev/null 2>&1
eq "control: a codex login shell (PATH rebuilt, shim last) records nothing" "$(rows_for pr-cx-login | grep -c .)" 0
out=$(FLEET_PR_SHIM=0 "$F" launch --dry-run --cli kiro --dir "$T" pr-kiro prompt "$T/prompt.txt" 2>&1)
hasnt "FLEET_PR_SHIM=0: no pr-shim on the lane's PATH" "$(script_of "$out")" "pr-shim"
out=$("$F" launch --dry-run --cli kiro --dir "$T" pr-kiro prompt "$T/prompt.txt" 2>&1)
has "the lane script puts pr-shim first on PATH" "$(script_of "$out")" "export PATH=$SRC/lib/pr-shim:\$PATH"

# ---- (2) the shim, called the way a lane's shell finds it
SHIM=$SRC/lib/pr-shim
roster cx codex "$(sid 30)" cl claude "$(sid 31)"
: > "$STUB_LOG/wrapper.log"
lane() { FLEET_NAME=cx PATH=$SHIM:$BASEPATH "$@"; }
direct() { PATH=$BASEPATH "$@"; }
n0=$(wc -l < "$L" | tr -d ' ')

# success: same stdout, stderr and exit code as the gh the shim stands in for
lane gh pr create --title t > "$T/s.out" 2> "$T/s.err"; rs=$?
cp "$STUB_LOG/realgh.path" "$T/shim-run.path"
direct gh pr create --title t > "$T/d.out" 2> "$T/d.err"; rd=$?
eq "success: exit code passes through" "$rs" "$rd"
eq "success: stdout byte for byte" "$(cmp -s "$T/s.out" "$T/d.out" && echo same)" same
eq "success: stderr byte for byte" "$(cmp -s "$T/s.err" "$T/d.err" && echo same)" same
eq "success: one shim row for lane cx" "$(rows_for cx | jq -r '"\(.number) \(.session_id) \(.source)"')" "7 $(sid 30) shim"
has "the user's gh wrapper ran (chained, not bypassed), same args" "$(cat "$STUB_LOG/wrapper.log")" "wrapper args=pr create --title t"
hasnt "the real gh never sees the shim dir on PATH (no loop back)" "$(cat "$T/shim-run.path")" "$SHIM"

# failure: output and exit code unchanged, nothing recorded
lane env STUB_GH_FAIL=1 gh pr create --title t > "$T/s.out" 2> "$T/s.err"; rs=$?
direct env STUB_GH_FAIL=1 gh pr create --title t > "$T/d.out" 2> "$T/d.err"; rd=$?
eq "failure: exit code 1 passes through" "$rs" 1
eq "failure: same exit code as without the shim" "$rs" "$rd"
eq "failure: stdout byte for byte" "$(cmp -s "$T/s.out" "$T/d.out" && echo same)" same
eq "failure: stderr byte for byte" "$(cmp -s "$T/s.err" "$T/d.err" && echo same)" same
eq "failure: no row (the URL on stderr is the old PR, not a new one)" "$(wc -l < "$L" | tr -d ' ')" "$((n0 + 1))"

# every other command: exec'd untouched (exit code, output), nothing recorded
lane env STUB_RC=3 gh api repos/acme/widgets > "$T/s.out" 2> "$T/s.err"; rs=$?
eq "gh api: exit code 3 passes through" "$rs" 3
eq "gh api: stdout unchanged" "$(cat "$T/s.out")" "other: api repos/acme/widgets"
eq "gh api: stderr unchanged" "$(cat "$T/s.err")" "other-err"
eq "gh api: no row" "$(wc -l < "$L" | tr -d ' ')" "$((n0 + 1))"

# outside a fleet lane: a no-op
out=$(PATH=$SHIM:$BASEPATH STUB_PR=40 gh pr create --title t 2>/dev/null); rs=$?
eq "no FLEET_NAME: output unchanged" "$out" "https://github.com/acme/widgets/pull/40"
eq "no FLEET_NAME: exit 0" "$rs" 0
eq "no FLEET_NAME: no row" "$(grep -c '"number": 40' "$L")" 0

# a claude lane: the hook is the one writer, so the shim records nothing
FLEET_NAME=cl PATH=$SHIM:$BASEPATH STUB_PR=41 gh pr create > /dev/null 2>&1
eq "claude lane: the shim adds no row (hook's job)" "$(rows_for cl | grep -c .)" 0

# FLEET_PR_SHIM=0 in the lane's env: recording off
FLEET_PR_SHIM=0 FLEET_NAME=cx PATH=$SHIM:$BASEPATH STUB_PR=42 gh pr create > /dev/null 2>&1
eq "FLEET_PR_SHIM=0: no row" "$(grep -c '"number": 42' "$L")" 0

# GH_TOKEN reaches the wrapper and gh, and never the state dir
TOK=ghp_fakeTOKENvalue0123456789abcdefABCDEF
GH_TOKEN=$TOK FLEET_NAME=cx PATH=$SHIM:$BASEPATH STUB_PR=43 gh pr create -R acme/widgets > /dev/null 2>&1
has "GH_TOKEN passes through to the user's wrapper" "$(tail -1 "$STUB_LOG/wrapper.log")" "args=pr create -R acme/widgets token=set"
eq "GH_TOKEN: the row was recorded" "$(grep -c '"number": 43' "$L")" 1
eq "no token anywhere in the state dir" "$(grep -rl "$TOK" "$FLEET_STATE" | wc -l | tr -d ' ')" 0
eq "ledger is mode 600" "$(stat -f %Lp "$L" 2>/dev/null || stat -c %a "$L")" 600

# glab mr create through the same shim (a symlink named glab)
FLEET_NAME=cx PATH=$SHIM:$BASEPATH glab mr create --fill > /dev/null 2>&1
eq "glab mr create: a gitlab row" "$(jq -r 'select(.lane=="cx" and .host=="gitlab.example.com") | "\(.repo)#\(.number)"' "$L")" "grp/sub/proj#5"

# no gh after the shim on PATH: gh's usual not-found exit
out=$(FLEET_NAME=cx PATH=$SHIM:/usr/bin:/bin gh pr create 2>&1); rs=$?
eq "no real gh: exit 127" "$rs" 127

if [ "$fails" -gt 0 ]; then echo "test_pr_shim: $fails FAIL"; exit 1; fi
echo "test_pr_shim: all PASS"

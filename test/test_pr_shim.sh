#!/usr/bin/env bash
# test_pr_shim.sh: issues #232 and #238, every CLI lane records the PR its session opens, with no manual step.
# Scratch FLEET_STATE, made-up repos, lanes and session ids; stub CLIs and a stub gh; no tmux, nothing live.
# (1) per launch path (claude, codex, opencode, kiro, agy): the lane script a dry-run launch prints is run with a stub
#     CLI whose "shell tool" runs `gh pr create` (codex's in a real `zsh -lc`, with a made-up HOME whose startup files
#     prepend the user's gh dirs the way brew shellenv and path_helper do; claude's then runs the role PostToolUse
#     hook, as Claude Code does). Each lane ends with exactly one ledger row, its own lane
#     name and session id (the shim's; claude's hook, which runs after it, adds no second one, #1094)
# (2) the shim itself: output and exit code pass through unchanged on success and on failure, a failure records
#     nothing, every other gh command and a non-lane shell are untouched, a user's own gh wrapper ahead on PATH still
#     runs with the same args and GH_TOKEN, the real gh never sees the shim dir on PATH, no token lands in the state dir
# (3) issue #238: a codex lane keeps its login shell; in it PATH minus the shim dir is the user's own login PATH,
#     `command -v gh` is the shim, a stubbed gh pr create writes a row, and the user's ZDOTDIR is honoured
# (4) issue #238: `gh pr create` from a terminal (stdin, stdout, stderr a tty) runs gh on a tty and is recorded
set -u
. "$(dirname "$0")/scrub_secret_env.sh"  # issue #321: no secret-shaped caller vars, umask 077
for v in $(env | sed -n 's/^\(FLEET_[A-Za-z0-9_]*\)=.*/\1/p'); do unset "$v"; done
export FLEET_OC_COMPACT_PLUGIN_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd -P)/stubs/opencode-compact-plugin"  # #704: no compact plugin refuses an opencode launch
. "$(dirname "$0")/no_host_roles.sh"  # issue #255: the drop above also drops run_all.py's host roles.toml shield
unset GH_TOKEN GITHUB_TOKEN CLAUDE_CONFIG_DIR CLAUDE_CODE_SESSION_ID ZDOTDIR
ZSH=zsh; command -v zsh >/dev/null 2>&1 || ZSH=  # no zsh (a bare Linux box): the codex stub uses bash, (3) is skipped
export STUB_SH=${ZSH:-bash}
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
mkdir -p "$T/nodebin"; printf '#!/bin/sh\n' > "$T/nodebin/node"; chmod +x "$T/nodebin/node"
PATH=$PATH:$T/nodebin  # issue #473: the launcher looks for no node and adds no dir to the lane's PATH, on any host
L=$FLEET_STATE/pr-ledger.jsonl
printf 'Open the PR.\n' > "$T/prompt.txt"

# ---- stubs: the real gh (and glab), a user's own gh wrapper ahead of it on PATH, and one agent CLI per kind
cat > "$T/realbin/gh" <<'EOF'
#!/usr/bin/env bash
printf '%s\n' "$PATH" > "$STUB_LOG/realgh.path"
t=notty; [ -t 1 ] && t=tty; printf '%s\n' "$t" > "$STUB_LOG/realgh.tty"
case "$1 $2" in
  "pr create")
    if [ -n "${STUB_GH_FAIL:-}" ]; then
      printf 'partial stdout line\n'
      printf 'a pull request for branch "feat" into branch "main" already exists:\nhttps://github.com/acme/widgets/pull/3\n' >&2
      exit 1
    fi
    [ -z "${STUB_GH_NOISE:-}" ] || printf 'body mentions https://github.com/acme/widgets/pull/9\n' >&2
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
# an agent CLI's shell tool: runs one command in a shell. codex, like the real one (0.166 shell snapshot), runs the
# login startup and then sources "${ZDOTDIR:-$HOME}/.zshrc" itself, unless -c allow_login_shell=false; the others
# run bash -c
cat > "$T/clis/agent" <<'EOF'
#!/usr/bin/env bash
[ "${1:-}" != --help ] || { echo "--port --agent --model"; exit 0; }  # OpenCode v1's flags: fleet reads them (#389)
kind=${0##*/}
cmd=${STUB_CMD:-gh pr create --title t --body b}
sh=(bash -c)
if [ "$kind" = codex ]; then
  case " $* " in *" allow_login_shell=false "*) sh=("$STUB_SH" -c) ;; *) sh=("$STUB_SH" -lc) ;; esac
fi
if [ "${sh[0]}" = zsh ]; then
  o=$(zsh "${sh[1]}" 'rc=${ZDOTDIR:-$HOME}/.zshrc; [[ -r $rc ]] && . "$rc"; eval "$1"' zsh "$cmd" 2>"$STUB_LOG/$kind.err"); rc=$?
else
  o=$("${sh[@]}" "$cmd" 2>"$STUB_LOG/$kind.err"); rc=$?
fi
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
# the user's zsh startup files: .zshenv moves ZDOTDIR (a common setup), and that dir's .zprofile prepends the user's gh
# dirs, as brew shellenv or an installer line does; after macOS /etc/zprofile's path_helper, which also reorders PATH
mkdir -p "$HOME/zd" "$HOME/zalt"
printf 'ZDOTDIR=$HOME/zd\n' > "$HOME/.zshenv"
printf 'export PATH=%s:%s:$PATH FAKE_ZPROFILE=zd\n' "$T/userbin" "$T/realbin" > "$HOME/zd/.zprofile"
printf 'export PATH=%s:%s:$PATH FAKE_ZPROFILE=zalt\n' "$T/userbin" "$T/realbin" > "$HOME/zalt/.zprofile"
# and their .zshrc prepends again (an installer line), which codex's snapshot sources after the login startup
printf 'export PATH=%s:$PATH FAKE_ZSHRC=zd\n' "$T/userbin" > "$HOME/zd/.zshrc"
printf 'export PATH=%s:$PATH FAKE_ZSHRC=zalt\n' "$T/userbin" > "$HOME/zalt/.zshrc"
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
mode_of() { "$PY" -c 'import os, sys; print(format(os.stat(sys.argv[1]).st_mode & 0o777, "o"))' "$1"; }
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
  eq "$k: the row's source" "$(printf '%s' "$r" | jq -r .source 2>/dev/null | head -1)" shim
done
eq "five lanes, five rows: nothing recorded twice" "$(wc -l < "$L" 2>/dev/null | tr -d ' ')" 5
out=$("$F" who-opened acme/widgets#102 2>&1)
has "who-opened names the codex lane and its session" "$out" "opened by: lane pr-codex (codex)  session $(sid 2)"

# codex keeps its login shell (#238): no allow_login_shell flag, ZDOTDIR set to the kit's wrapper dir instead
ZD=$SRC/lib/pr-shim/zdotdir
out=$("$F" launch --dry-run --cli codex --dir "$T" pr-codex prompt "$T/prompt.txt" 2>&1)
hasnt "codex fresh launch: login shell kept (no allow_login_shell flag)" "$(script_of "$out")" "allow_login_shell"
has "codex lane script points ZDOTDIR at the wrapper dir" "$(script_of "$out")" "export ZDOTDIR=$ZD"
out=$("$F" launch --dry-run --cli codex --dir "$T" pr-codex resume "$(sid 2)" 2>&1)
hasnt "codex resume: login shell kept" "$(script_of "$out")" "allow_login_shell"
has "codex resume: ZDOTDIR wrapper too" "$(script_of "$out")" "export ZDOTDIR=$ZD"
out=$("$F" launch --dry-run --cli opencode --dir "$T" pr-opencode prompt "$T/prompt.txt" 2>&1)
has "opencode lane script points ZDOTDIR at the wrapper dir too (#673: every CLI)" "$(script_of "$out")" "export ZDOTDIR=$ZD"
has "opencode lane script sets the BASH_ENV hook (#673)" "$(script_of "$out")" "export BASH_ENV=$SRC/lib/pr-shim/bash-env.sh"
out=$(FLEET_PR_SHIM=0 FLEET_TMUX_GUARD=0 "$F" launch --dry-run --cli codex --dir "$T" pr-codex prompt "$T/prompt.txt" 2>&1)
hasnt "FLEET_PR_SHIM=0 and FLEET_TMUX_GUARD=0: codex gets no ZDOTDIR" "$(script_of "$out")" "ZDOTDIR"
out=$(FLEET_PR_SHIM=0 FLEET_TMUX_GUARD=0 "$F" launch --dry-run --cli kiro --dir "$T" pr-kiro prompt "$T/prompt.txt" 2>&1)
hasnt "FLEET_PR_SHIM=0 and FLEET_TMUX_GUARD=0: no pr-shim on the lane's PATH" "$(script_of "$out")" "pr-shim"
# issue #285: the dir also holds the tmux guard, so FLEET_PR_SHIM=0 alone keeps it on PATH and turns recording off
out=$(FLEET_PR_SHIM=0 "$F" launch --dry-run --cli kiro --dir "$T" pr-kiro prompt "$T/prompt.txt" 2>&1)
has "FLEET_PR_SHIM=0 alone: pr-shim (tmux guard) still first on PATH" "$(script_of "$out")" "export PATH=$SRC/lib/pr-shim:\$PATH"
has "FLEET_PR_SHIM=0 alone: the lane gets FLEET_PR_SHIM=0, so gh records nothing" "$(script_of "$out")" "export FLEET_PR_SHIM=0"
out=$(FLEET_PR_SHIM=0 "$F" launch --dry-run --cli codex --dir "$T" pr-codex prompt "$T/prompt.txt" 2>&1)
has "FLEET_PR_SHIM=0 alone: codex still gets the ZDOTDIR wrapper (keeps the guard first)" "$(script_of "$out")" "export ZDOTDIR=$ZD"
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

# a claude lane (issue #1094): Claude can move the command to the background, and its hook then runs before gh printed
# anything. So the shim records there too, with the session id Claude gives its commands and that session's transcript
CSID=$(sid 32); mkdir -p "$HOME/.claude/projects/-tmp-w"; : > "$HOME/.claude/projects/-tmp-w/$CSID.jsonl"
clane() { CLAUDE_CODE_SESSION_ID=$CSID FLEET_NAME=cl PATH=$SHIM:$BASEPATH "$@"; }
clhook() { # STDOUT COMMAND [BACKGROUND TASK ID]: the role's hook, as Claude runs it
  jq -cn --arg c "$2" --arg o "$1" --arg s "$CSID" --arg b "${3:-}" '{tool_name:"Bash",tool_input:{command:$c},session_id:$s,
    transcript_path:"/x.jsonl",tool_response:({stdout:$o,stderr:""} + (if $b == "" then {} else {backgroundTaskId:$b} end))}' \
    | FLEET_NAME=cl "$PY" "$SRC/lib/fleet_pr_ledger.py" hook; }
clhook "" "gh pr create" b1a2   # moved: the hook has nothing to read yet
eq "claude lane, moved command: no row while it runs" "$(rows_for cl | grep -c .)" 0
clane env STUB_PR=41 gh pr create > /dev/null 2>&1
eq "claude lane, moved command: one row when gh ends, with the session of the command, not the roster's" \
  "$(rows_for cl | jq -r '"\(.number) \(.session_id) \(.source) \(.cli)"')" "41 $CSID shim claude"
eq "claude lane: the row has the transcript" "$(rows_for cl | jq -r .transcript)" "$HOME/.claude/projects/-tmp-w/$CSID.jsonl"
clhook "https://github.com/acme/widgets/pull/41" "gh pr create"
eq "claude lane, not moved: the hook after the shim adds no second row" "$(rows_for cl | grep -c .)" 1
clane env STUB_PR=44 STUB_GH_FAIL=1 gh pr create > /dev/null 2>&1
eq "claude lane, failed create: the shim adds no row" "$(rows_for cl | grep -c .)" 1
clhook "$(printf 'a pull request for branch "feat" into branch "main" already exists:\nhttps://github.com/acme/widgets/pull/3')" "gh pr create 2>&1 || true"
eq "claude lane, failed create behind || true: the address of the old PR is no row" "$(rows_for cl | grep -c .)" 1
FLEET_NAME=cl PATH=$SHIM:$BASEPATH STUB_PR=45 gh pr create > /dev/null 2>&1
eq "claude lane, no session id in the environment: the roster's" "$(rows_for cl | jq -r 'select(.number==45) | .session_id')" "$(sid 31)"
CLAUDE_CODE_SESSION_ID=$CSID FLEET_NAME=cx PATH=$SHIM:$BASEPATH STUB_PR=46 gh pr create > /dev/null 2>&1
eq "codex lane: a Claude session id it inherited is not used" "$(rows_for cx | jq -r 'select(.number==46) | .session_id')" "$(sid 30)"
CLAUDE_CODE_SESSION_ID=$CSID FLEET_NAME=gone PATH=$SHIM:$BASEPATH STUB_PR=48 gh pr create > /dev/null 2>&1
eq "a lane the roster lost: Claude's own session id" "$(rows_for gone | jq -r '"\(.cli) \(.session_id)"')" "claude $CSID"
# Claude stops the commands of a session that ends (TERM to the whole group): a create that was already through is recorded
cat > "$T/slowpy" <<'EOF'
#!/usr/bin/env bash
: > "$STUB_LOG/recording"; sleep 1; exec "$REALPY" "$@"
EOF
mkdir -p "$T/slowbin"; mv "$T/slowpy" "$T/slowbin/python3"; chmod +x "$T/slowbin/python3"
rm -f "$STUB_LOG/recording"
REALPY=$PY CLAUDE_CODE_SESSION_ID=$CSID FLEET_NAME=cl PATH=$SHIM:$T/slowbin:$BASEPATH STUB_PR=47 "$PY" -c '
import os, signal, subprocess, sys, time
p = subprocess.Popen(["gh", "pr", "create"], start_new_session=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
end = time.time() + 20
while not os.path.exists(sys.argv[1]) and time.time() < end:
    time.sleep(0.02)
os.killpg(p.pid, signal.SIGTERM)
p.wait(20)' "$STUB_LOG/recording"
eq "claude lane, the session ends while the row is being written: the row is there" "$(rows_for cl | jq -r 'select(.number==47) | .source')" shim

# FLEET_PR_SHIM=0 in the lane's env: recording off
FLEET_NAME=cx PATH=$SHIM:$BASEPATH STUB_PR=49 gh pr create --dry-run > /dev/null 2>&1
FLEET_NAME=cx PATH=$SHIM:$BASEPATH STUB_PR=49 gh pr create --dry-run=true > /dev/null 2>&1
eq "a dry run opens nothing: no row, whatever address it prints" "$(jq -r 'select(.number == 49) | .number' "$L")" ""
FLEET_PR_SHIM=0 FLEET_NAME=cx PATH=$SHIM:$BASEPATH STUB_PR=42 gh pr create > /dev/null 2>&1
eq "FLEET_PR_SHIM=0: no row" "$(grep -c '"number": 42' "$L")" 0

# GH_TOKEN reaches the wrapper and gh, and never the state dir
TOK=ghp_fakeTOKENvalue0123456789abcdefABCDEF
GH_TOKEN=$TOK FLEET_NAME=cx PATH=$SHIM:$BASEPATH STUB_PR=43 gh pr create -R acme/widgets > /dev/null 2>&1
has "GH_TOKEN passes through to the user's wrapper" "$(tail -1 "$STUB_LOG/wrapper.log")" "args=pr create -R acme/widgets token=set"
eq "GH_TOKEN: the row was recorded" "$(grep -c '"number": 43' "$L")" 1
eq "no token anywhere in the state dir" "$(grep -rl "$TOK" "$FLEET_STATE" | wc -l | tr -d ' ')" 0
eq "ledger is mode 600" "$(mode_of "$L")" 600

# glab mr create through the same shim (a symlink named glab)
FLEET_NAME=cx PATH=$SHIM:$BASEPATH glab mr create --fill > /dev/null 2>&1
eq "glab mr create: a gitlab row" "$(jq -r 'select(.lane=="cx" and .host=="gitlab.example.com") | "\(.repo)#\(.number)"' "$L")" "grp/sub/proj#5"

# no gh after the shim on PATH: gh's usual not-found exit
# /usr/bin and /bin minus gh: a runner image (GitHub's ubuntu) ships a real gh there
NOGH=$T/nogh; mkdir -p "$NOGH"
for d in /usr/bin /bin; do for f in "$d"/*; do b=${f##*/}; [ "$b" = gh ] || [ -e "$NOGH/$b" ] || ln -s "$f" "$NOGH/$b"; done; done
out=$(FLEET_NAME=cx PATH=$SHIM:$NOGH gh pr create 2>&1); rs=$?
eq "no real gh: exit 127" "$rs" 127

# issue #617: a gh (or glab) linked to the shim from a dir PATH spells another way (macOS /var is a link to
# /private/var) is the shim's own dir: it is dropped, so the shim never finds and execs itself forever
mkdir -p "$T/linked-real"; ln -s linked-real "$T/linked"
ln -s "$SHIM/gh" "$T/linked-real/gh"; ln -s "$SHIM/glab" "$T/linked-real/glab"
for n in gh:"other: api x" glab:"merge_requests/5"; do
  want=${n#*:} n=${n%%:*}
  # bounded by a parent that kills the child: an alarm set before exec does not stop the shim's loop
  out=$(PATH=$T/linked:$BASEPATH perl -e '$p = fork; if (!$p) { exec @ARGV; exit 127 }
    $SIG{ALRM} = sub { kill 9, $p; waitpid $p, 0; exit 124 }; alarm 20; waitpid $p, 0; exit($? >> 8)' \
    "$T/linked/$n" api x 2>/dev/null); rs=$?
  eq "$n linked to the shim via another spelling of its dir: exit 0, no self-exec loop" "$rs" 0
  has "$n linked to the shim via another spelling of its dir: the real $n ran" "$out" "$want"
done

# ---- (3) issue #238: a codex lane's login shell, against the user's own login PATH
if [ -z "$ZSH" ]; then echo "SKIP (3) codex zsh login shell: no zsh on this box"; else
roster pr-cx-probe codex "$(sid 50)" pr-cx-alt codex "$(sid 51)" pr-cx-nowrap codex "$(sid 52)"
PROBE='print -r -- "$PATH" > "$STUB_LOG/probe.path"; command -v gh > "$STUB_LOG/probe.gh"; print -r -- "${FAKE_ZPROFILE-none} ${FAKE_ZSHRC-none}" > "$STUB_LOG/probe.env"; gh pr create --title t --body b'
out=$("$F" launch --dry-run --cli codex --dir "$T" pr-cx-probe prompt "$T/prompt.txt" 2>&1)
script_of "$out" > "$T/lane-cx-probe.sh"
STUB_CMD=$PROBE STUB_PR=150 PATH=$BASEPATH bash "$T/lane-cx-probe.sh" > /dev/null 2>&1
ref=$(cd "$T" && env -u ZDOTDIR -u FLEET_USER_ZDOTDIR HOME="$HOME" PATH="$BASEPATH" zsh -lc 'rc=${ZDOTDIR:-$HOME}/.zshrc; [[ -r $rc ]] && . "$rc"; print -r -- "$PATH"')
got=$(tr ':' '\n' < "$STUB_LOG/probe.path" | grep -vx "$SRC/lib/pr-shim" | paste -sd: -)
eq "codex login shell: PATH minus the shim dir is the user's own login PATH" "$got" "$ref"
eq "codex login shell: the shim dir is first on PATH" "$(cut -d: -f1 < "$STUB_LOG/probe.path")" "$SRC/lib/pr-shim"
eq "codex login shell: command -v gh is the shim" "$(cat "$STUB_LOG/probe.gh")" "$SRC/lib/pr-shim/gh"
eq "codex login shell: the user's .zprofile and .zshrc ran, from the ZDOTDIR their .zshenv set" \
  "$(cat "$STUB_LOG/probe.env")" "zd zd"
eq "codex login shell: the stubbed gh pr create wrote one row" "$(rows_for pr-cx-probe | jq -r '"\(.number) \(.session_id) \(.source)"')" "150 $(sid 50) shim"
# a ZDOTDIR the user already had at launch is the one their startup files are read from, and is handed back
out=$("$F" launch --dry-run --cli codex --dir "$T" pr-cx-alt prompt "$T/prompt.txt" 2>&1)
script_of "$out" > "$T/lane-cx-alt.sh"
ZDOTDIR=$HOME/zalt STUB_CMD=$PROBE STUB_PR=151 PATH=$BASEPATH bash "$T/lane-cx-alt.sh" > /dev/null 2>&1
eq "user ZDOTDIR at launch: their files ran from it" "$(cat "$STUB_LOG/probe.env")" "zalt zalt"
eq "user ZDOTDIR at launch: gh is the shim" "$(cat "$STUB_LOG/probe.gh")" "$SRC/lib/pr-shim/gh"
eq "user ZDOTDIR at launch: one row" "$(rows_for pr-cx-alt | jq -r .number)" 151
# control: the same login shell without the wrapper (ZDOTDIR line dropped) loses the shim and records nothing
out=$("$F" launch --dry-run --cli codex --dir "$T" pr-cx-nowrap prompt "$T/prompt.txt" 2>&1)
script_of "$out" | grep -v 'ZDOTDIR' > "$T/lane-cx-nowrap.sh"
STUB_CMD=$PROBE STUB_PR=152 PATH=$BASEPATH bash "$T/lane-cx-nowrap.sh" > /dev/null 2>&1
eq "control: login shell without the wrapper finds the user's gh first" "$(cat "$STUB_LOG/probe.gh")" "$T/userbin/gh"
eq "control: login shell without the wrapper records nothing" "$(rows_for pr-cx-nowrap | grep -c .)" 0
# an interactive shell's history file is the user's, not the wrapper dir's (macOS /etc/zshrc sets HISTFILE from
# ZDOTDIR before the wrapper .zshrc runs)
want=$(cd "$T" && env -u ZDOTDIR HOME="$HOME" PATH="$BASEPATH" zsh -ic 'print -r -- ${HISTFILE-unset}' 2>/dev/null </dev/null | tail -1)
got=$(cd "$T" && env HOME="$HOME" ZDOTDIR="$ZD" PATH="$SHIM:$BASEPATH" zsh -ic 'print -r -- ${HISTFILE-unset}' 2>/dev/null </dev/null | tail -1)
eq "interactive zsh: HISTFILE is the user's own" "$got" "$want"
hasnt "interactive zsh: HISTFILE is not in the wrapper dir" "$got" "$ZD"
fi

# ---- (4) issue #238: gh pr create from a terminal (a codex PTY command, a person in a lane's shell)
onpty() { # run a command on a fresh pty (stdin, stdout, stderr all the tty); print what it wrote, exit with its code
  "$PY" -c '
import os, pty, sys
pid, fd = pty.fork()
if pid == 0:
    os.execvp(sys.argv[1], sys.argv[1:])
out = b""
while True:
    try:
        d = os.read(fd, 4096)
    except OSError:
        break
    if not d:
        break
    out += d
_, st = os.waitpid(pid, 0)
sys.stdout.buffer.write(out)
sys.exit(os.waitstatus_to_exitcode(st))' "$@"
}
out=$(onpty env FLEET_NAME=cx PATH="$SHIM:$BASEPATH" STUB_PR=60 gh pr create --title t); rs=$?
eq "tty: exit 0" "$rs" 0
has "tty: the PR URL reached the terminal" "$out" "https://github.com/acme/widgets/pull/60"
eq "tty: the real gh still had a terminal on stdout" "$(cat "$STUB_LOG/realgh.tty")" tty
eq "tty: one row" "$(rows_for cx | jq -r 'select(.number==60) | .source')" shim
out=$(onpty env FLEET_NAME=cx PATH="$SHIM:$BASEPATH" STUB_PR=61 STUB_GH_FAIL=1 gh pr create --title t); rs=$?
eq "tty failure: exit code 1 passes through" "$rs" 1
has "tty failure: gh's output reached the terminal" "$out" "partial stdout line"
eq "tty failure: no row" "$(grep -c '"number": 61' "$L")" 0
out=$(onpty env FLEET_NAME=cx PATH="$SHIM:$BASEPATH" STUB_PR=63 STUB_GH_NOISE=1 gh pr create --title t); rs=$?
eq "tty, another PR URL on stderr first: exit 0" "$rs" 0
eq "tty, another PR URL on stderr first: only the created PR is recorded" "$(rows_for cx | jq -r 'select(.number==63 or .number==9) | .number' | paste -sd, -)" 63
out=$(onpty env FLEET_NAME=cx PATH="$SHIM:$BASEPATH" STUB_RC=4 gh api x); rs=$?
eq "tty: other commands untouched (exit 4)" "$rs" 4
# a terminal stdout with stderr redirected: gh runs untouched (no pty in between), nothing recorded
out=$(onpty bash -c 'FLEET_NAME=cx PATH="$0" STUB_PR=62 gh pr create 2>/dev/null' "$SHIM:$BASEPATH"); rs=$?
eq "tty stdout, stderr redirected: exit 0" "$rs" 0
eq "tty stdout, stderr redirected: gh had the terminal itself" "$(cat "$STUB_LOG/realgh.tty")" tty
eq "tty stdout, stderr redirected: no row" "$(grep -c '"number": 62' "$L")" 0
eq "tty: the ledger is still mode 600" "$(mode_of "$L")" 600

if [ "$fails" -gt 0 ]; then echo "test_pr_shim: $fails FAIL"; exit 1; fi
echo "test_pr_shim: all PASS"

#!/usr/bin/env bash
# Issue #1209: with [secret_env] in roles.toml a lane, and every shell it opens, starts without the person's secret keys;
# a job gets the ones it names (--key, a role, a folder), again after a reopen; no value is in a file, log or command line
# of the kit; mode = "off", or no table, is as before. Private tmux server, throwaway home, a stub as every CLI, made-up
# keys only. Exit 1 on any FAIL.
set -u
. "$(dirname "$0")/scrub_secret_env.sh"
for v in $(env | sed -n 's/^\(FLEET_[A-Za-z0-9_]*\)=.*/\1/p'); do unset "$v"; done
unset ZDOTDIR BASH_ENV TMUX TMUX_TMPDIR
. "$(dirname "$0")/no_host_roles.sh"
unset FLEET_ROLES_FILE  # this test writes its own roles.toml, under its own FLEET_CONFIG_DIR
HERE=$(cd "$(dirname "$0")" && pwd -P)
ROOT=$(cd "$HERE/.." && pwd -P)
FLEET=$ROOT/bin/fleet
T=$(cd "$(mktemp -d "${TMPDIR:-/tmp}/fleetsec.XXXXXX")" && pwd -P)
export HOME=$T/home FLEET_STATE=$T/state FLEET_CONFIG_DIR=$T/config FLEET_DIR=$T
export FLEET_TMUX_SOCKET=fleetsec-$$ FLEET_TMUX_SESSION=secsess FLEET_NO_DESKS=1 FLEET_LOGIN_ENV=off FLEET_STOP_WAIT=0
export FLEET_CLAUDE_HOME=$T/claude-home FLEET_AGY_HOME=$T/gemini KIRO_HOME=$T/kiro CODEX_HOME=$T/codex SECTEST_CTL=1
export FLEET_OC_COMPACT_PLUGIN_DIR=$HERE/stubs/opencode-compact-plugin  # without one an OpenCode launch is refused (#704)
mkdir -p "$FLEET_CLAUDE_HOME/projects/slug" "$HOME" "$FLEET_STATE/handoff" "$FLEET_CONFIG_DIR" "$T/shop/sub" "$T/plain" "$KIRO_HOME" "$CODEX_HOME" "$FLEET_CLAUDE_HOME"
ZSH=$(command -v zsh || true)
export SHELL=${ZSH:-$(command -v bash)}
export FLEET_ACCOUNT_SHELL=$SHELL
. "$(dirname "$0")/reap_run_procs.sh"
cleanup() {
  local rc=$?
  kill_own_tmux "$FLEET_TMUX_SOCKET" || rc=1
  reap_run_procs "$T"; rm -rf "${T:?}"
  exit "$rc"
}
trap cleanup EXIT

FAILS=0
t() { # label cmd...
  local label=$1; shift
  if "$@" >/dev/null 2>"$T/err"; then echo "PASS $label"; else echo "FAIL $label"; sed 's/^/  | /' "$T/err" | tail -5; FAILS=$((FAILS+1)); return 1; fi
}
no() { ! "$@"; }
VA="fake-1209-a' \"\$(x)"$'\n'"second line-$$"   # quotes, a command and a line break must arrive as they are
VAONE=fake-1209-a VB=fake-1209-b-$$ VC=fake-1209-c-$$
q() { printf "'%s'" "$(printf '%s' "$1" | sed "s/'/'\\\\''/g")"; }
{ printf 'export SECTEST_A=%s\n' "$(q "$VA")"; printf 'export SECTEST_B=%s SECTEST_C=%s\nexport SECTEST_KEEP=words\n' "$VB" "$VC"; } > "$T/keys.sh"
for f in .zshrc .zprofile .bash_profile .bashrc userenv.sh; do printf '. %s\n' "$T/keys.sh" > "$HOME/$f"; done
export CLAUDE_ENV_FILE=$HOME/userenv.sh
# Ubuntu's /etc/zsh/zshrc runs compinit, which asks on the terminal when a zsh folder is writable by all (GitHub's runner)
echo 'skip_global_compinit=1' > "$HOME/.zshenv"

# the stub every CLI is: which of the names each kind of shell holds, one line each: WHERE NAME VALUE-MD5
cat > "$T/cli" <<'S'
#!/usr/bin/env bash
[ "$*" != --help ] || { printf '  --port\n  -m, --model\n  -s, --session\n  --prompt\n  --agent\n'; exit 0; }  # OpenCode v1
case " $* " in *" --version "*|*" debug "*|*" sandbox "*|*" features "*|*" mcp "*|*" --list-models "*) exit 0 ;; esac
o=$FLEET_STATE/got.$FLEET_NAME
export show='for k in SECTEST_A SECTEST_B SECTEST_C SECTEST_KEEP SECTEST_CTL; do eval "[ -z \"\${$k+x}\" ] || printf \"%s %s %s\n\" $w $k \"\$(printf %s \"\$$k\" | cksum | tr \" \" -)\""; done'
{
  w=self; eval "$show"
  w=bash-c bash -c "$show"; w=bash-lc bash -lc "$show"
  w=claude-env bash -c '. "$CLAUDE_ENV_FILE"; '"$show"
  w=bash-given SECTEST_B=given bash -c "$show"
  if command -v zsh >/dev/null; then
    w=zsh-c zsh -c "$show"; w=zsh-lc zsh -lc "$show"; w=zsh-ic zsh -ic "$show"
    w=snapshot zsh -lc '. "${ZDOTDIR:-$HOME}/.zshrc"; '"$show"
    w=nested zsh -lc 'bash -lc "$show"'; w=zsh-given SECTEST_B=given zsh -lc "$show"
  fi
  w=script-c sh -c "$show"
} > "$o.tmp" 2>"$o.err"
export o; tmux -L "secpane-$$" new-session -d "${SHELL:-bash} -lc 'w=pane; $show' >> '$o.tmp'; : > '$o.pane'" 2>/dev/null
for _ in $(seq 200); do [ ! -e "$o.pane" ] || break; sleep 0.1; done
rm -f "${TMUX_TMPDIR:-/tmp}/tmux-$(id -u)/secpane-$$"
ps -A -o command= > "$o.ps"
printf 'end\n' >> "$o.tmp"; mv "$o.tmp" "$o"
[ -z "${SECTEST_ACP:-}" ] || exec python3 "$SECTEST_ACP"
sleep 300
S
chmod +x "$T/cli"
for c in CLAUDE CODEX OPENCODE KIRO AGY; do export "FLEET_${c}_BIN=$T/cli"; done
printf '%s\n' 'Do the thing.' > "$T/p.txt"
toml() { printf '%s\n' "$@" > "$FLEET_CONFIG_DIR/roles.toml"; }
on() { toml '[secret_env]' "files = [\"$T/keys.sh\"]" 'keep = ["SECTEST_KEEP"]' "$@"; }
G= OUT=
run() { # lane args...: launch, wait for the stub's answer (bounded)
  local n=$1 i; shift; G=$FLEET_STATE/got.$n; rm -f "$G"
  OUT=$("$FLEET" launch --no-proof --dir "${D:-$T/plain}" "$@" "$n" prompt "$T/p.txt" 2>&1) || { echo "$OUT" | tail -5 >&2; return 1; }
  waitgot
}
waitgot() { local i; for i in $(seq 240); do [ ! -s "$G" ] || return 0; sleep 0.25; done; return 1; }
has() { grep -q "^$1 $2 " "$G"; }
hasany() { grep -q "^[a-z-]* $1 " "$G"; }
val() { [ "$(sed -n "s/^$1 $2 //p" "$G")" = "$(printf %s "$3" | cksum | tr ' ' -)" ]; }
looked() { local w; for w in self bash-c bash-lc pane claude-env ${ZSH:+zsh-c zsh-lc zsh-ic snapshot nested}; do has "$w" SECTEST_CTL || return 1; done; }
places() { cut -d' ' -f1 "$G" | grep -v '^end' | sort -u | tr '\n' ' '; }
leaks() { grep -rlF -e "$VAONE" -e "$VB" -e "$VC" "$FLEET_STATE" "$FLEET_CONFIG_DIR" 2>/dev/null; }
end() { env -u TMUX tmux -L "$FLEET_TMUX_SOCKET" kill-window -t "=$FLEET_TMUX_SESSION:$1" 2>/dev/null; "$FLEET" stop "$1" >/dev/null 2>&1; }

# ---- (1) no table: as before
rm -f "$FLEET_CONFIG_DIR/roles.toml"
base=$("$FLEET" launch --dry-run --cli codex --dir "$T/plain" SECDRY prompt "$T/p.txt" 2>&1)
up=${T%/*}; said=${base//$up/}  # run_all.py puts this file's name in the temp dir's
t "no table: the lane script says nothing of secrets" no grep -qi secret <<< "$said"
run SECOLD --cli codex
t "no table: the lane's shells load the keys, as before" eval 'has bash-lc SECTEST_B'
end SECOLD

# ---- (2) held back on each CLI, in each shell; the server was started from a shell that holds the keys
env -u TMUX tmux -L "$FLEET_TMUX_SOCKET" kill-server 2>/dev/null
( . "$T/keys.sh"; env -u TMUX tmux -L "$FLEET_TMUX_SOCKET" new-session -d -s "$FLEET_TMUX_SESSION" -n home "sleep 900" )
on
for c in claude codex opencode kiro agy; do
  t "$c: starts" run "SEC-$c" --cli "$c"
  t "$c: the stub looked in every kind of shell ($(places))" looked
  t "$c: SECTEST_A and SECTEST_C are in none" eval '[ -s "$G" ] && ! hasany SECTEST_A && ! hasany SECTEST_C'
  t "$c: SECTEST_B is only where a command was given it" eval '[ -s "$G" ] && [ "$(grep " SECTEST_B " "$G" | grep -vc -- "-given ")" = 0 ]'
  t "$c: a key given to one command stays as given" eval 'val bash-given SECTEST_B given && { [ -z "$ZSH" ] || val zsh-given SECTEST_B given; }'
  t "$c: a name on the keep list stays" val bash-lc SECTEST_KEEP words
  end "SEC-$c"
done
for s in FLEET_PR_SHIM FLEET_TMUX_GUARD; do export $s=0; done
run SECSHIM --cli codex; unset FLEET_PR_SHIM FLEET_TMUX_GUARD
t "both shim switches off: still held back" eval 'has bash-lc SECTEST_CTL && ! has bash-lc SECTEST_B && ! has zsh-lc SECTEST_B'
end SECSHIM
t "the server's own env keeps the person's keys (a pane of theirs)" eval 'env -u TMUX tmux -L "$FLEET_TMUX_SOCKET" show-environment -g SECTEST_B | grep -q "^SECTEST_B="'
t "the server holds no FLEET_SECRET_DROP" no eval 'env -u TMUX tmux -L "$FLEET_TMUX_SOCKET" show-environment -g FLEET_SECRET_DROP 2>/dev/null | grep -q ='
t "the person's own login shell keeps every key" eval '[ "$("$SHELL" -lic "printf %s \"\$SECTEST_B\"" 2>/dev/null)" = "$VB" ]'

# ---- (3) a named key, from a launcher and a server that hold none
env -u TMUX tmux -L "$FLEET_TMUX_SOCKET" kill-server 2>/dev/null
t "--key: starts" run SECKEY --cli claude --key SECTEST_A
t "--key: the lane has it, quotes and line break intact" val self SECTEST_A "$VA"
t "--key: its shells have it too" eval 'has bash-lc SECTEST_A && has bash-c SECTEST_A && { [ -z "$ZSH" ] || has zsh-lc SECTEST_A; }'
t "--key: no other key came along" no eval 'has self SECTEST_B || has bash-lc SECTEST_B || has self SECTEST_C'
t "--key: the launch line and fleet ls name it" eval 'grep -q "^OK SECKEY .* keys=SECTEST_A" <<< "$OUT" && "$FLEET" ls | grep "^SECKEY " | grep -q "keys=SECTEST_A"'
t "--key: no value on any command line" no grep -qF -e "$VAONE" -e "$VB" "$G.ps"
"$FLEET" stop SECKEY >/dev/null 2>&1; rm -f "$G"
# the transcript a resume starts from, and the handoff a --fresh one does
seed() {
  printf '{"type":"user","timestamp":"2026-11-30T10:00:00Z","message":{"role":"user","content":"work"}}\n' \
    > "$FLEET_CLAUDE_HOME/projects/slug/$(jq -r --arg n "$1" '.[$n].session_id' "$FLEET_STATE/roster.json").jsonl"
}
seed SECKEY
OUT=$("$FLEET" reopen SECKEY --no-proof 2>&1)
if ! waitgot; then echo "$OUT" | tail -5; fi
t "reopen: the named key is there again" val self SECTEST_A "$VA"
t "reopen: and no other" no has self SECTEST_B
"$FLEET" stop SECKEY >/dev/null 2>&1; rm -f "$G"; printf 'Carry on with the work.\n' > "$FLEET_STATE/handoff/SECKEY.md"
OUT=$("$FLEET" reopen SECKEY --no-proof --fresh --key SECTEST_B 2>&1); waitgot || echo "$OUT" | tail -5
t "reopen --key adds one" eval 'val self SECTEST_B "$VB" && has self SECTEST_A && ! has self SECTEST_C'
end SECKEY
t "a saved record moves to another CLI with its names" eval 'run SECKEY --cli codex --saved-env && val self SECTEST_A "$VA" && has self SECTEST_B'
end SECKEY
t "--key none forgets them" eval 'run SECKEY --cli codex --saved-env --key none && ! has self SECTEST_A && ! "$FLEET" ls | grep "^SECKEY " | grep -q keys='
end SECKEY

# ---- (4) by role and by folder
on '[secret_env_give]' "\"$T/shop\" = [\"SECTEST_C\"]" 'worker = ["SECTEST_A"]'
D=$T/shop/sub run SECDIR --cli codex --key SECTEST_B
t "a folder, a role and --key add up" eval 'has self SECTEST_A && has self SECTEST_B && has self SECTEST_C'
end SECDIR
run SECOUT --cli codex
t "outside the folder only the role's" eval 'has self SECTEST_A && ! has self SECTEST_C'
end SECOUT

# ---- (4b) a desk that starts over, a lane with no terminal, and a secret an older start saved with --env
on
t "a desk: starts with its key" eval 'G=$FLEET_STATE/got.OUTBOX; "$FLEET" launch --no-proof --dir "$T/plain" --key SECTEST_A --role outbox OUTBOX desk "You are OUTBOX." && waitgot && val self SECTEST_A "$VA"'
printf 'Carry on with the work.\n' > "$FLEET_STATE/handoff/OUTBOX.md"
"$FLEET" stop OUTBOX >/dev/null 2>&1; rm -f "$G"
t "a desk: starts over" eval '"$FLEET" reopen OUTBOX --no-proof --fresh && waitgot'
t "a desk: the same key again and no other" eval 'val self SECTEST_A "$VA" && has bash-lc SECTEST_A && ! hasany SECTEST_C'
end OUTBOX
export SECTEST_ACP=$HERE/stubs/acp-agent FLEET_ACP_AGENT_CMD=$T/cli STUB_ACP_STORE=$T/acp-store FLEET_ACP_STOP_WAIT=1; mkdir -p "$STUB_ACP_STORE"
t "ACP: starts" run SECACP --cli claude --transport acp --key SECTEST_A
t "ACP: the named key, in its shells too, and no other" eval 'val self SECTEST_A "$VA" && has bash-lc SECTEST_A && ! has bash-lc SECTEST_B && ! hasany SECTEST_C'
end SECACP; unset SECTEST_ACP FLEET_ACP_AGENT_CMD
rm -f "$FLEET_CONFIG_DIR/roles.toml"
run SECSAVED --cli claude --env SECTEST_B=saved-1209 --env SECTEST_PLAIN=x
seed SECSAVED; "$FLEET" stop SECSAVED >/dev/null 2>&1; rm -f "$G"; on
OUT=$("$FLEET" reopen SECSAVED --no-proof 2>&1)
t "a secret saved with --env: comes back by name, from the person's shell" eval 'waitgot && val self SECTEST_B "$VB" && grep -q "SECTEST_B was saved with --env" <<< "$OUT"'
t "a secret saved with --env: its value is out of the record and the script" eval '! grep -qF saved-1209 "$FLEET_STATE/launch/SECSAVED.launch.json" "$FLEET_STATE/launch/SECSAVED.sh" && grep -q SECTEST_PLAIN "$FLEET_STATE/launch/SECSAVED.sh"'
end SECSAVED

# a desk that moves to another CLI (the step fleet desks move takes)
on
t "a desk to move: starts" eval 'G=$FLEET_STATE/got.DECIDE; rm -f "$G"; "$FLEET" launch --no-proof --dir "$T/plain" --key SECTEST_A --role decide DECIDE desk "You are DECIDE." && waitgot'
"$FLEET" stop DECIDE >/dev/null 2>&1; rm -f "$G"
OUT=$(FLEET_NO_DESKS=0 "$FLEET" desks up --moving DECIDE --only DECIDE --cli codex --no-proof --dir "$T/plain" 2>&1); waitgot || echo "$OUT" | tail -5
t "a desk on another CLI: the same key and no other" eval 'val self SECTEST_A "$VA" && ! hasany SECTEST_C && [ "$(jq -r .DECIDE.cli "$FLEET_STATE/roster.json")" = codex ]'
end DECIDE

# ---- (4c) a server in mcp.json that uses a key: no value in a launch file, also from a launcher that holds them all
cat > "$T/server" <<'S'
#!/usr/bin/env bash
printf '%s|%s|%s' "$(printf %s "${ACME-unset}" | cksum)" "${PLAIN-}" "$*" > "$SRVOUT"
printf '%s|%s' "${DSN-unset}" "$(compgen -e | grep -c FLEET_MCP_FILL_)" > "$SRVOUT.dsn"
S
chmod +x "$T/server"
printf '{"servers":{"acme":{"command":"%s","args":["go"],"env":{"ACME":"${SECTEST_B}","PLAIN":"$SECTEST_CTL","DSN":"db://literal-1209:${SECTEST_B}@h"}}},"roles":{"worker":["acme"]}}' "$T/server" > "$FLEET_CONFIG_DIR/mcp.json"
srv() { # env args...: start the claude lane's server as its CLI would; what it saw
  rm -f "$T/srv"; local a=(); while IFS= read -r -d '' x; do a+=("$x"); done < <(jq -j '.mcpServers.acme | [.command] + .args | map(. + "\u0000") | add' "$FLEET_STATE/launch/SECMCP.mcp.json")
  local e=(); while IFS= read -r x; do e+=("$x"); done < <(jq -r '.mcpServers.acme.env | to_entries[] | "\(.key)=\(.value)"' "$FLEET_STATE/launch/SECMCP.mcp.json")
  env SRVOUT="$T/srv" "${e[@]}" "$@" "${a[@]}" 2>"$T/srv.err"; cat "$T/srv"
}
sum() { printf %s "$1" | cksum; }
t "mcp.json: a lane given the key starts, its launcher holding every key" eval '( . "$T/keys.sh"; run SECMCP --cli claude --key SECTEST_B )'
t "mcp.json: the server gets the value from the lane" eval '[ "$(srv SECTEST_B="$VB")" = "$(sum "$VB")|1|go" ]'
t "mcp.json: a key inside a longer text is filled in, nothing of the kit's is left" eval '[ "$(cat "$T/srv.dsn")" = "db://literal-1209:$VB@h|0" ]'
t "mcp.json: that text is in env, not in the server's arguments" eval 'f=$FLEET_STATE/launch/SECMCP.mcp.json; jq -e ".mcpServers.acme.env | tostring | contains(\"literal-1209\")" "$f" && ! jq -c .mcpServers.acme.args "$f" | grep -q literal-1209'
t "mcp.json: and from the person's shell when its CLI passes none on" eval '[ "$(srv)" = "$(sum "$VB")|1|go" ]'
end SECMCP
t "mcp.json: a lane not given it is told" eval '( . "$T/keys.sh"; run SECMCP --cli claude; grep -q "MCP server acme uses key SECTEST_B" <<< "$OUT" )'
t "mcp.json: then the server starts without" eval '[ "$(srv)" = "$(sum unset)|1|go" ] && grep -q "without key SECTEST_B" "$T/srv.err"'
end SECMCP
for c in codex opencode agy; do
  t "mcp.json: no value in the $c lane's script" eval 'o=$( . "$T/keys.sh"; "$FLEET" launch --dry-run --cli $c --key SECTEST_B --dir "$T/plain" SECDRY prompt "$T/p.txt" 2>&1 ) && ! grep -qF "$VB" <<< "$o" && { [ $c != codex ] || { grep -q "env_vars=" <<< "$o" && ! grep -q literal-1209 <<< "$o"; }; }'
  t "mcp.json: no value in a file of the $c lane" eval '( . "$T/keys.sh"; run SECMCP --cli $c --key SECTEST_B ) && [ -z "$(leaks)" ]'
  end SECMCP
done
t "mcp.json: fleet mcp resolve shows the key's name, not its value" eval 'o=$( . "$T/keys.sh"; "$FLEET" mcp resolve --role worker ) && grep -q "@@SECTEST_B@@" <<< "$o" && ! grep -qF "$VB" <<< "$o"'
t "mcp.json: and refuses when roles.toml has a mistake in the table" eval '( . "$T/keys.sh"; cp "$FLEET_CONFIG_DIR/roles.toml" "$T/roles.was"; toml "[secret_env]" "moode = \"on\""; ! o=$("$FLEET" mcp resolve --role worker 2>&1); r=$?; cp "$T/roles.was" "$FLEET_CONFIG_DIR/roles.toml"; [ $r = 0 ] && grep -q "which values are secret" <<< "$o" && ! grep -qF "$VB" <<< "$o" )'
mcp1() { printf '{"servers":{"acme":{"command":"%s","args":["%s"]}},"roles":{"worker":["acme"]}}' "$1" "$2" > "$FLEET_CONFIG_DIR/mcp.json"; "$FLEET" launch --dry-run --cli codex --key SECTEST_B --dir "$T/plain" SECDRY prompt "$T/p.txt" 2>&1; }
t "mcp.json: a server's own --given argument is left alone" eval 'o=$(mcp1 "$T/server" --given) && grep -q "mcp_servers.acme" <<< "$o" && ! grep -q env_vars <<< "$o"'
t "mcp.json: a key in command is refused in plain words" eval 'o=$(mcp1 "/x/\${SECTEST_B}/server" go); grep -q "command can.t use SECTEST_B, one of your secret keys" <<< "$o"'
rm -f "$FLEET_CONFIG_DIR/mcp.json"

# ---- (4d) startup files that get in the way; the shells as a lane has them
K=(env FLEET_SECRET_DROP="SECTEST_A SECTEST_B" "ZDOTDIR=$ROOT/lib/pr-shim/zdotdir" "BASH_ENV=$ROOT/lib/pr-shim/bash-env.sh")
names='for k in SECTEST_A SECTEST_B SECTEST_KEEP; do eval "[ -z \"\${$k+x}\" ] || printf \"%s \" $k"; done'
for f in .zshrc .bash_profile; do cp "$HOME/$f" "$T/$f.was"; printf 'IFS=$'"'\\n'"'\n' >> "$HOME/$f"; done
t "a startup file that sets IFS: bash" eval '[ "$("${K[@]}" bash -lc "$names")" = "SECTEST_KEEP " ]'
[ -z "$ZSH" ] || t "a startup file that sets IFS: zsh" eval '[ "$("${K[@]}" zsh -ic "$names" 2>/dev/null)" = "SECTEST_KEEP " ]'
for f in .zshrc .bash_profile; do cp "$T/$f.was" "$HOME/$f"; done
if [ -n "$ZSH" ]; then
  printf 'export BASH_ENV=%s\n' "$HOME/.bashrc" >> "$HOME/.zshenv"
  t "a .zshenv that sets BASH_ENV: a bash below it, and that file still runs" eval '[ "$("${K[@]}" names="$names" zsh -c '"'"'bash -c "$names"'"'"')" = "SECTEST_KEEP " ]'
  echo 'skip_global_compinit=1' > "$HOME/.zshenv"
fi
if [ -n "$ZSH" ]; then
  printf 'typeset -r SECTEST_A\nsetopt warn_create_global\n' >> "$HOME/.zshrc"
  t "a read-only key in zsh: it goes, and so do the ones after it" eval '[ "$("${K[@]}" zsh -ic "$names" 2>"$T/zerr")" = "SECTEST_KEEP " ]'
  t "warn_create_global: nothing said of the fleet's names" no grep -q _fleet "$T/zerr"
  cp "$T/.zshrc.was" "$HOME/.zshrc"
  printf 'export BASH_ENV='"'"'$HOME/ub.sh'"'"'\n' >> "$HOME/.zshenv"; echo 'UB=ran' > "$HOME/ub.sh"
  t "a BASH_ENV written with \$HOME still runs" eval '[ "$("${K[@]}" zsh -c '"'"'bash -c "echo \$UB"'"'"')" = ran ]'
  { echo skip_global_compinit=1; echo "export BASH_ENV='~/ub.sh'"; } > "$HOME/.zshenv"
  t "a BASH_ENV written with ~ still runs" eval '[ "$("${K[@]}" zsh -c '"'"'bash -c "echo \$UB"'"'"')" = ran ]'
  for v in '${HOME@P}/ub.sh' '${NOPE:?x}'; do
    { echo skip_global_compinit=1; printf "export BASH_ENV='%s'\n" "$v"; } > "$HOME/.zshenv"
    t "a BASH_ENV zsh can't expand ($v): the keys still go, in zsh and the bash below it" eval '[ "$("${K[@]}" names="$names" zsh -lc '"'"'eval "$names"; bash -c "$names"'"'"')" = "SECTEST_KEEP SECTEST_KEEP " ]'
  done
  echo 'skip_global_compinit=1' > "$HOME/.zshenv"
fi
for s in bash ${ZSH:+zsh}; do
  t "$s -x: runs, and prints no given value" eval 'o=$("${K[@]}" SECTEST_B=traced-1209 $s -xc "echo ran; : after" 2>&1); grep -q "^ran" <<< "$o" && grep -q "after" <<< "$o" && ! grep -q traced-1209 <<< "$o"'
done

# ---- (5) said in one plain line
on
dry() { "$FLEET" launch --dry-run --cli codex --dir "$T/plain" "$@" SECDRY prompt "$T/p.txt" 2>&1; }
t "a misspelled name is said, with the near one" eval 'dry --key SECTEST_KEEPS --key SECTEST_AA | grep -q "SECTEST_AA is not one of your secret names: did you mean SECTEST_A"'
toml '[secret_env]' 'names = ["SECTEST_UNSET", "SECTEST_B"]'
t "a named key your shell does not set is said" eval 'dry --key SECTEST_UNSET | grep -q "key SECTEST_UNSET: your shell does not set it"'
t "--env with a secret name is refused, value not shown" eval 'o=$(dry --env SECTEST_B=zzz-typed); [ $? != 0 ] && grep -q "Use --key SECTEST_B" <<< "$o" && ! grep -q zzz-typed <<< "$o"'
t "a hook that prints one is refused" eval 'o=$(FLEET_PRELAUNCH_HOOK="echo SECTEST_B=zzz-hook" dry); [ $? != 0 ] && grep -q "Use --key SECTEST_B" <<< "$o"'
t "FLEET_LOGIN_ENV never writes one into the script" eval 'o=$(FLEET_LOGIN_ENV=SECTEST_B dry); grep -q "name it with --key" <<< "$o" && ! grep -qF "$VB" <<< "$o"'
t "a value given to --key is refused and not repeated" eval 'o=$(dry --key SECTEST_B=zzz-val); [ $? != 0 ] && ! grep -q zzz-val <<< "$o"'
t "Codex: no shell snapshot file in a lane given a key, as ever in one without" eval 'dry --key SECTEST_B | grep -q "features.shell_snapshot=false" && ! dry | grep -q shell_snapshot'
toml '[secret_env]' 'file = ["~/x"]'
t "a mistake in the table stops the start" eval 'o=$(dry); [ $? != 0 ] && grep -q "secret_env.file: unknown key" <<< "$o"'
k() { env FLEET_NAME=SECX FLEET_SECRET_DROP="SECTEST_B" FLEET_SECRET_GIVEN="SECTEST_A" SECTEST_A=1 "$FLEET" keys "$@" 2>&1; }
t "fleet keys need: one line that names the key and how to ask" eval 'o=$(k need SECTEST_A SECTEST_B); [ $? = 1 ] && [ "$(wc -l <<< "$o" | tr -d " ")" = 1 ] && grep -q "fleet keys ask SECTEST_B" <<< "$o"'
t "fleet keys lists names" eval 'k | grep -q "^held back: SECTEST_B$"'
h() { printf '{"tool_name":"Bash","tool_response":{"stderr":"%s"}}' "$1" | env FLEET_SECRET_DROP="SECTEST_B" python3 "$ROOT/lib/fleet_secret_env.py" hook; }
t "the hook says so when a command's output names a held-back key" eval 'h "KeyError: SECTEST_B" | grep -q "fleet keys ask SECTEST_B"'
t "and is silent otherwise" eval '[ -z "$(h "KeyError: SECTEST_BB")" ]'

# ---- (6) no value in anything the kit wrote; a planted one is found
t "no made-up value in the state or config" eval '[ -z "$(leaks)" ]' || leaks
printf '%s\n' "$VB" > "$FLEET_STATE/planted"
t "control: the same search finds a planted value" eval '[ "$(leaks)" = "$FLEET_STATE/planted" ]'
rm -f "$FLEET_STATE/planted"

# ---- (7) the way back
toml '[secret_env]' "files = [\"$T/keys.sh\"]" 'mode = "off"'
off=$("$FLEET" launch --dry-run --cli codex --dir "$T/plain" SECDRY prompt "$T/p.txt" 2>&1)
norm() { sed -E 's/[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9:]+Z/NOW/g'; }
t "mode off: the same lane script as with no table" eval '[ "$(norm <<< "$off")" = "$(norm <<< "$base")" ]'
run SECOFF --cli codex
t "mode off: the lane's shells load the keys again" has bash-lc SECTEST_B
end SECOFF

echo "FAILS=$FAILS"
[ "$FAILS" = 0 ]

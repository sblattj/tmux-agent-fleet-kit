#!/usr/bin/env bash
# Issue #498: a first prompt of any length reaches the agent whole and unchanged. Linux takes at most 131072 bytes in one
# argument, macOS about 1 MB for all arguments together, so the biggest texts here are 1.2 MB: without the fix they fail
# on both. Above 120000 bytes a CLI in a pane gets a short prompt that names a private file with the whole text (opencode
# only where the system does not take the text as an argument); over ACP the prompt is in the host's config. Scratch state, a private tmux server, stubs only. Exit 1 on any FAIL.
# Shared setup of every part: env, stubs, helpers, cleanup trap.
set -u
for v in $(env | sed -n 's/^\(FLEET_[A-Za-z0-9_]*\)=.*/\1/p'); do unset "$v"; done
export FLEET_OC_COMPACT_PLUGIN_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd -P)/stubs/opencode-compact-plugin"  # #704: no compact plugin refuses an opencode launch
. "$(dirname "$0")/no_host_roles.sh"
HERE=$(cd "$(dirname "$0")" && pwd -P)
FLEET=$HERE/../bin/fleet
T=$(cd "$(mktemp -d "${TMPDIR:-/tmp}/fleetlong.XXXXXX")" && pwd -P)
export FLEET_TMUX_SOCKET=fleetlong-$$
export FLEET_TMUX_SESSION=longtext
export FLEET_STATE=$T/state
export FLEET_DIR=$T
export FLEET_NO_DESKS=1
export FLEET_CLAUDE_HOME=$T/claude-home CODEX_HOME=$T/codex-home KIRO_HOME=$T/kiro-home FLEET_AGY_HOME=$T/agy-home
export FLEET_ACP_START_T=30 FLEET_ACP_AGENT_CMD="python3 $HERE/stubs/acp-agent" STUB_ACP_STORE=$T/store
for c in CLAUDE CODEX OPENCODE KIRO AGY; do export "FLEET_${c}_BIN=$T/cli"; done
mkdir -p "$FLEET_STATE" "$T/argv" "$STUB_ACP_STORE" "$CODEX_HOME" "$KIRO_HOME" "$FLEET_AGY_HOME"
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
  if "$@" >/dev/null 2>&1; then echo "PASS $label"; else echo "FAIL $label"; FAILS=$((FAILS+1)); return 1; fi
}
# the stand-in for every CLI: each argument as it arrived, with a NUL after it
cat > "$T/cli" <<EOF
#!/usr/bin/env python3
import os, sys, time
if sys.argv[1:2] in (["mcp"], ["--version"]): sys.exit(0)
if sys.argv[1:] == ["--help"]: print("--port --agent --model"); sys.exit(0)  # OpenCode v1's flags: fleet reads them (#389)
p = "$T/argv/" + os.environ.get("FLEET_NAME", "none")
with open(p + ".new", "wb") as f: f.write(b"".join(os.fsencode(a) + b"\0" for a in sys.argv[1:]))
os.rename(p + ".new", p)
time.sleep(300)
EOF
chmod +x "$T/cli"
cat > "$T/check.py" <<'EOF'
import hashlib, json, os, re, stat, sys
what, state, textfile, arrived, name = sys.argv[1:6]
want = open(textfile, "rb").read()
def bad(m): print(m); sys.exit(1)
if what == "acp":
    for line in open(os.path.join(state, "acp", name + ".frames.jsonl"), encoding="utf-8"):
        m = json.loads(line).get("msg")
        if isinstance(m, dict) and m.get("method") == "session/prompt":
            got = "".join(b.get("text", "") for b in m["params"]["prompt"]).encode()
            sys.exit(0 if got == want else bad("the agent got %d bytes, not the same %d" % (len(got), len(want))))
    bad("no prompt was sent")
args = open(arrived, "rb").read().split(b"\0")[:-1]
if what == "whole":
    sys.exit(0 if args.count(want) == 1 else bad("no argument is the whole text"))
if max(map(len, args)) > 120000: bad("an argument is too long")
named = [p for a in args for p in re.findall(rb"/\S*/prompts/\S+?\.txt", a)]
if len(named) != 1: bad("%d prompt files named" % len(named))
f = os.fsdecode(named[0])
if not f.startswith(os.path.join(state, "prompts", name) + "/"): bad("not in the lane's state: " + f)
got = open(f, "rb").read()
if got != want: bad("the file has %d bytes, not the same %d" % (len(got), len(want)))
for p, mode in ((f, 0o600), (os.path.dirname(f), 0o700)):
    if stat.S_IMODE(os.stat(p).st_mode) != mode: bad("mode of " + p)
print(f)
EOF
text() { # file bytes [lead]: exactly that many bytes of lines with 2, 3 and 4 byte characters; lead shifts them
  python3 - "$@" <<'EOF'
import sys
path, size, lead = sys.argv[1], int(sys.argv[2]), int((sys.argv[3:] or ["0"])[0])
end = b" the last words"
unit = "\u20ac\U0001f600\u00e9 'quote' \"two\" $HOME `x` \\n\n".encode()
room = size - lead - len(end)
open(path, "wb").write(b"a" * lead + unit * (room // len(unit)) + b"z" * (room % len(unit)) + end)
EOF
}
arrived() { local i; for i in $(seq 100); do [ -s "$T/argv/$1" ] && return 0; sleep 0.1; done; return 1; }
go() { # name cli transport mode arg [flags...]
  local name=$1 cli=$2 tr=$3 mode=$4 arg=$5; shift 5
  rm -f "$T/argv/$name"
  "$FLEET" launch --cli "$cli" --no-proof --dir "$T" --transport "$tr" "$@" "$name" "$mode" "$arg" > "$T/$name.out" 2>&1
}
check() { python3 "$T/check.py" "$1" "$FLEET_STATE" "$2" "$T/argv/$3" "$3"; }
tmux_lane() { # label name cli whole|file bytes
  text "$T/$2.txt" "$5" 1
  t "$1: launch OK" go "$2" "$3" tmux prompt "$T/$2.txt"
  t "$1: the CLI started" arrived "$2"
  t "$1: the text is whole" check "$4" "$T/$2.txt" "$2"
}
mode_of() { python3 -c 'import os,sys; print("%o" % (os.stat(sys.argv[1]).st_mode & 0o777))' "$1"; }

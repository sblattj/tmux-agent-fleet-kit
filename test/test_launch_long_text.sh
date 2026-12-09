#!/usr/bin/env bash
# Issue #498: a first prompt of any length reaches the agent whole and unchanged. Linux takes at most 131072 bytes in one
# argument, macOS about 1 MB for all arguments together, so the biggest texts here are 1.2 MB: without the fix they fail
# on both. Above 120000 bytes a CLI in a pane gets a short prompt that names a private file with the whole text (opencode
# only where the system does not take the text as an argument); over ACP the prompt is in the host's config. Scratch state, a private tmux server, stubs only. Exit 1 on any FAIL.
set -u
for v in $(env | sed -n 's/^\(FLEET_[A-Za-z0-9_]*\)=.*/\1/p'); do unset "$v"; done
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

# ---- (1) the limit counts bytes: at it the prompt is the argument, as before; one byte more and it is a file
tmux_lane "claude, 1000 bytes" a1 claude whole 1000
tmux_lane "claude, 120000 bytes" a2 claude whole 120000
tmux_lane "claude, 120001 bytes" a3 claude file 120001

# opencode asks before it reads a file outside its project, so it gets the text itself wherever the system takes it:
# what one program start here says, not the name of the system
OC=file; ! env true "$(head -c 131100 /dev/zero | tr '\0' x)" 2>/dev/null || OC=whole
echo "INFO 131100 bytes in one argument here: $OC"
[ "$(uname)" != Darwin ] || t "macOS takes 131100 bytes in one argument" [ "$OC" = whole ]
tmux_lane "opencode, 120001 bytes" o1 opencode whole 120001

# ---- (2) every CLI, over the limit of one Linux argument and over the limit of all macOS arguments
for c in claude codex opencode kiro agy; do
  tmux_lane "$c, 1000 bytes" "s-$c" "$c" whole 1000
  m=file; [ "$c" != opencode ] || m=$OC
  tmux_lane "$c, 131100 bytes" "m-$c" "$c" "$m" 131100
  tmux_lane "$c, 1200000 bytes" "b-$c" "$c" file 1200000
done
t "the launch record of a long prompt is private too" [ "$(mode_of "$FLEET_STATE/launch/b-claude.txt")" = 600 ]

# ---- (3) ACP: the same text in the prompt the agent gets. The shifts put a character across any buffer's edge
for n in 1000 131100 300000 1200000; do for lead in 0 1 2 3; do
  text "$T/p$n-$lead.txt" "$n" "$lead"
  t "acp, $n bytes, shift $lead: launch OK" go "p$n-$lead" claude acp prompt "$T/p$n-$lead.txt"
  for i in $(seq 50); do grep -q '"session/prompt"' "$FLEET_STATE/acp/p$n-$lead.frames.jsonl" 2>/dev/null && break; sleep 0.1; done
  t "acp, $n bytes, shift $lead: the text is whole" check acp "$T/p$n-$lead.txt" "p$n-$lead"
  "$FLEET" stop "p$n-$lead" >/dev/null 2>&1
done; done

# ---- (4) a long prompt for a resumed session
SID=11111111-2222-4333-8444-555555555555
mkdir -p "$FLEET_CLAUDE_HOME/projects/x"; echo '{}' > "$FLEET_CLAUDE_HOME/projects/x/$SID.jsonl"
text "$T/r1.txt" 1200000
t "resume prompt: launch OK" go r1 claude tmux resume "$SID" --resume-prompt "$T/r1.txt"
t "resume prompt: the CLI started" arrived r1
t "resume prompt: the text is whole" check file "$T/r1.txt" r1
text "$T/r2.txt" 1200000
t "resume prompt, dry run: OK" go r2 claude tmux resume "$SID" --resume-prompt "$T/r2.txt" --dry-run
t "a dry run writes no prompt file" [ ! -e "$FLEET_STATE/prompts/r2" ]

# opencode: no resume prompt at all; a fresh reopen; a direct MCP server, whose config variable stays what it is without
# a long prompt; and a lane whose own environment leaves no room for a text that fits without it
go ro opencode tmux resume ses_made_up --resume-prompt "$T/r1.txt"; rc=$?
t "opencode has no resume prompt" bash -c '[ "$1" != 0 ] && grep -q "resume-prompt is for claude only" "$2"' _ "$rc" "$T/ro.out"
"$FLEET" stop o1 >/dev/null 2>&1
mkdir -p "$FLEET_STATE/handoff"; text "$FLEET_STATE/handoff/o1.md" 125000 2; rm -f "$T/argv/o1"
t "opencode reopen --fresh, 125000 bytes: OK" "$FLEET" reopen o1 --fresh --no-proof
t "opencode reopen --fresh, 125000 bytes: the CLI started" arrived o1
t "opencode reopen --fresh, 125000 bytes: the text is whole" check whole "$FLEET_STATE/handoff/o1.md" o1
t "a long prompt adds no extra opencode config over a short prompt" bash -c '[ "$(grep "^export OPENCODE_" "$1")" = "$(grep "^export OPENCODE_" "$2")" ] && [ -n "$(grep "^export OPENCODE_" "$1")" ]' _ "$FLEET_STATE/launch/o1.sh" "$FLEET_STATE/launch/s-opencode.sh"
text "$T/room.txt" 980000
t "opencode, 980000 bytes: launch OK" go room opencode tmux prompt "$T/room.txt"
t "opencode, 980000 bytes: the CLI started" arrived room
t "opencode, 980000 bytes: the text is whole" check "$OC" "$T/room.txt" room
big=$(head -c 40000 /dev/zero | tr '\0' x)
t "opencode, 980000 bytes, full environment: launch OK" go full opencode tmux prompt "$T/room.txt" --env "A1=$big" --env "A2=$big"
t "opencode, 980000 bytes, full environment: the CLI started" arrived full
t "opencode, 980000 bytes, full environment: the text is whole" check file "$T/room.txt" full
# the edge itself: the longest text a CLI that is a script takes here, and a little more. The #! line takes room too, so a
# try without spare room says yes to a text the CLI can't start with
printf '#!/usr/bin/env python3\n' > "$T/edge"; chmod +x "$T/edge"
xs() { head -c "$1" /dev/zero | tr '\0' x; }
lo=100000 hi=1200000
while [ $((hi-lo)) -gt 1 ]; do
  mid=$(((lo+hi)/2)); if "$T/edge" --prompt "$(xs "$mid")" 2>/dev/null; then lo=$mid; else hi=$mid; fi
done
eval "$(sed -n '/^long_text_try()/,/^}/p' "$FLEET")"
for more in -8000 1 100 300 500; do
  xs $((lo+more)) > "$T/edge.txt"
  { long_text_try "$T/edge.txt" short "$T/edge --prompt \"\$fleet_prompt\""
    printf '\n%s --prompt "$fleet_prompt" && echo "${#fleet_prompt}"\n' "$T/edge"; } > "$T/edge.sh"
  want=5; [ "$more" -gt 0 ] || want=$((lo+more))  # "short", or the whole text
  t "a CLI that is a script, $more bytes from its longest text: it starts" [ "$(bash "$T/edge.sh" 2>/dev/null)" = "$want" ]
done
mkdir -p "$T/conf"; echo '{"servers": {"extra": {"command": "'"$T/cli"'"}}, "roles": {"worker": ["extra"]}}' > "$T/conf/mcp.json"
text "$T/mcp.txt" 125000; text "$T/mcps.txt" 1000
for n in mcp mcps; do
  t "opencode with a direct server, $n: launch OK" env FLEET_CONFIG_DIR="$T/conf" "$FLEET" launch --cli opencode --no-proof --dir "$T" "$n" prompt "$T/$n.txt"
  t "opencode with a direct server, $n: the CLI started" arrived "$n"
  t "opencode with a direct server, $n: the text is whole" check whole "$T/$n.txt" "$n"
  grep '^export OPENCODE_CONFIG_CONTENT=.*extra' "$FLEET_STATE/launch/$n.sh" > "$T/$n.occ"
done
t "opencode: the config variable is the same with a long prompt" bash -c '[ -s "$1" ] && cmp "$1" "$2"' _ "$T/mcp.occ" "$T/mcps.occ"

sid=$(jq -r .sessionId "$FLEET_STATE/acp/p1000-0.status.json")
text "$T/r3.txt" 1200000 3
t "resume prompt over acp: launch OK" go r3 claude acp resume "$sid" --resume-prompt "$T/r3.txt"
for i in $(seq 50); do grep -q '"session/prompt"' "$FLEET_STATE/acp/r3.frames.jsonl" 2>/dev/null && break; sleep 0.1; done
t "resume prompt over acp: the text is whole" check acp "$T/r3.txt" r3

# ---- (5) a lane name used again, a fresh reopen from a long handoff, and forget
old=$(check file "$T/b-claude.txt" b-claude); cp "$T/b-claude.txt" "$T/old.txt"
"$FLEET" stop b-claude >/dev/null 2>&1
mkdir -p "$FLEET_STATE/handoff"; text "$FLEET_STATE/handoff/b-claude.md" 200000 2
rm -f "$T/argv/b-claude"
t "reopen --fresh, long handoff: OK" "$FLEET" reopen b-claude --fresh --no-proof
t "reopen --fresh, long handoff: the CLI started" arrived b-claude
t "reopen --fresh, long handoff: the text is whole" check file "$FLEET_STATE/handoff/b-claude.md" b-claude
t "the first launch's file is still there, unchanged" cmp "$old" "$T/old.txt"
"$FLEET" stop b-claude >/dev/null 2>&1
t "forget: OK" "$FLEET" forget b-claude
t "forget: no prompt file is left in the state" [ ! -e "$FLEET_STATE/prompts/b-claude" ]
t "forget: both are in the archive" bash -c '[ "$(ls "$1"/archive/forgotten/b-claude-*/prompts/*.txt | wc -l)" -eq 2 ]' _ "$FLEET_STATE"
t "forget: another lane keeps its file" check file "$T/b-codex.txt" b-codex

# ---- (6) goals: a condition from a file has at most 4000 characters, so at most 16000 bytes. A goal file's
# bundleReason has no limit
goal() { # file characters: a condition of exactly that many characters, mostly 4 byte ones
  python3 - "$T/g.json" "$@" <<'EOF'
import sys
goal, path, n = sys.argv[1], sys.argv[2], int(sys.argv[3])
s = "/goal Work %s; the file wins; or stop after 5 turns. " % goal
open(path, "w", encoding="utf-8").write(s + "\U0001f600" * (n - len(s)))
EOF
}
python3 -c 'import json,sys; json.dump({"goal": "Fix #1 and #2", "bundleReason": "shared files " * 100000}, open(sys.argv[1], "w"))' "$T/g.json"
export LC_ALL="$(locale -a 2>/dev/null | grep -iE '^(C|en_US)\.utf-?8$' | head -1)"  # its own, whatever the caller has
for c in claude opencode kiro; do
  goal "$T/g-$c.txt" 3900
  t "goal, $c, 3900 characters: launch OK" go "g-$c" "$c" tmux goal "$T/g-$c.txt"
  t "goal, $c: the CLI started" arrived "g-$c"
  goal "$T/h-$c.txt" 4001
  go "h-$c" "$c" tmux goal "$T/h-$c.txt"; rc=$?
  t "goal, $c, 4001 characters: refused for its length" bash -c '[ "$1" != 0 ] && grep -q "chars, max 4000" "$2"' _ "$rc" "$T/h-$c.out"
done
goal "$T/g-acp.txt" 3900
t "goal over acp, long bundle reason: launch OK" go g-acp claude acp goal "$T/g-acp.txt"
for n in g-claude g-acp; do
  t "$n: the whole bundle reason is in the roster" bash -c '[ "$(jq -r --arg n "$2" ".[\$n].bundleReason|length" "$1/roster.json")" -ge 1299999 ]' _ "$FLEET_STATE" "$n"
  t "$n: and in the routing log" bash -c 'jq -e --arg n "$2" "select(.name==\$n and (.bundleReason|length) >= 1299999)" "$1/routing-log.jsonl"' _ "$FLEET_STATE" "$n"
done

# ---- (7) a CLI that can't start at all, with --no-proof: the launch does not wait for it, so this counts
printf '#!/no/such/interpreter\n' > "$T/nocli"; chmod +x "$T/nocli"; said=0
for i in 1 2 3 4 5 6 7 8 9 10 11 12 13 14 15 16 17 18 19 20; do
  FLEET_CLAUDE_BIN=$T/nocli go "n$i" claude tmux prompt hello || { grep -q 'could not be started' "$T/n$i.out" && said=$((said+1)); }
done
echo "INFO a CLI that can't start: $said of 20 launches said so"
t "a CLI that can't start: not every launch says OK" [ "$said" -ge 1 ]

echo "FAILS=$FAILS"; [ "$FAILS" = 0 ]

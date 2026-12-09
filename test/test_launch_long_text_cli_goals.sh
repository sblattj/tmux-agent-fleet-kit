#!/usr/bin/env bash
# Issue #498, part 2: every CLI at three sizes (2), a lane name used again and forget (5), goals (6), a CLI that can't start (7). Exit 1 on any FAIL.
. "$(dirname "$0")/launch_long_text_common.sh"

# part 1 sets OC (section 1); section 2 below needs it
OC=file; ! env true "$(head -c 131100 /dev/zero | tr '\0' x)" 2>/dev/null || OC=whole

# ---- (2) every CLI, over the limit of one Linux argument and over the limit of all macOS arguments
for c in claude codex opencode kiro agy; do
  tmux_lane "$c, 1000 bytes" "s-$c" "$c" whole 1000
  m=file; [ "$c" != opencode ] || m=$OC
  tmux_lane "$c, 131100 bytes" "m-$c" "$c" "$m" 131100
  tmux_lane "$c, 1200000 bytes" "b-$c" "$c" file 1200000
done
t "the launch record of a long prompt is private too" [ "$(mode_of "$FLEET_STATE/launch/b-claude.txt")" = 600 ]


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

#!/usr/bin/env bash
# Issue #498, part 1: the limit counts bytes (1), ACP prompts (3), resumed sessions, opencode, edge of a script CLI (4). Exit 1 on any FAIL.
. "$(dirname "$0")/launch_long_text_common.sh"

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
# the short-prompt lane it compares with: launched here, since part (2) and its s-opencode lane run in another file
tmux_lane "opencode, 1000 bytes" s-opencode opencode whole 1000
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

echo "FAILS=$FAILS"; [ "$FAILS" = 0 ]

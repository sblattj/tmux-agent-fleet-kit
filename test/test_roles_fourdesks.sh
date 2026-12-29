#!/usr/bin/env bash
# test_roles_fourdesks.sh part 2: phase 1 four desks (role names, probe, park, mesh names, fleet desks up layouts,
# slots, beside old lanes) and the installers.
. "$(dirname "$0")/roles_common.sh"
# state part 1 made that the sections below rely on, re-stated with the original's own lines:
PROBE_ID=$(FLEET_ROLE=decide "$ROOT/bin/fleet-probe" start acme/widget --what "roles test" 2>/dev/null | awk '/^PROBE-REQUEST/{print $2}')
mkdir -p "$T/xdg-empty/opencode" "$T/xdg-full/opencode"
printf '{}\n' > "$T/xdg-empty/opencode/opencode.json"
export CLAUDECODE=1 CLAUDE_CODE_CHILD_SESSION=1

# ================================================================ phase 1: four desks (docs/design/four-desks.md 5, 7)
# ---- role files for all four desks on every CLI; old spellings keep their own files
for r in route decide watch learn auth browse listen outbox inbox; do
  for ext in md claude.json codex.toml kiro.json opencode.json; do
    t "role file roles/$r.$ext exists" test -f "$ROOT/roles/$r.$ext"
  done
done
for r in $OLD_ROLES; do t "retired: no roles/$r.* files" bash -c '! ls "$1"/roles/"$2".* >/dev/null 2>&1' _ "$ROOT" "$r"; done
t "control: the retired-file check sees an existing role" bash -c 'ls "$1"/roles/route.* >/dev/null 2>&1' _ "$ROOT"
t "route deny list is the old list plus its outbox denies (claude guard, literal, #503)" jq -e --argjson w "$want_orch" '.deny == ($w - ["AskUserQuestion"] + ["Bash(fleet outbox preview:*)","Bash(tafk outbox preview:*)","Bash(fleet outbox cards:*)","Bash(tafk outbox cards:*)","Bash(fleet outbox approve:*)","Bash(tafk outbox approve:*)","Bash(fleet outbox mark-sent:*)","Bash(tafk outbox mark-sent:*)","Bash(fleet outbox send:*)","Bash(tafk outbox send:*)"])' "$ROOT/roles/route.guard.json"
t "decide deny list is the old list plus its outbox denies (claude guard, literal, #503) and the tools denies (#1135)" jq -e --argjson w "$want_desk" '(($w | index("Bash(tafk park:*)")) + 1) as $i | .deny == (($w[:$i] + ["Bash(fleet tools add:*)","Bash(tafk tools add:*)","Bash(fleet tools deny:*)","Bash(tafk tools deny:*)"] + $w[$i:]) - ["AskUserQuestion"] + ["Bash(fleet outbox send:*)","Bash(tafk outbox send:*)"])' "$ROOT/roles/decide.guard.json"
t "learn deny list present (claude guard): Edit, Write, fleet launch, git push" jq -e '.deny as $d | ["Edit","Write","Bash(fleet launch:*)","Bash(git push:*)"] | all(. as $x | $d | index($x))' "$ROOT/roles/learn.guard.json"
t "learn deny list present (kiro): fs_write ** and fleet launch*" jq -e '([.permissions.rules[]|select(.capability=="fs_write" and .effect=="deny")]|length==1) and ([.permissions.rules[].match[]]|index("fleet launch*")!=null)' "$ROOT/roles/learn.kiro.json"
t "learn deny list present (opencode): no write/edit, bash denies fleet launch and git push" jq -e '.tools.write==false and .tools.edit==false and .permission.bash["fleet launch*"]=="deny" and .permission.bash["git push*"]=="deny"' "$ROOT/roles/learn.opencode.json"
for r in route decide watch learn auth browse listen outbox inbox; do
  t "kiro $r.kiro.json name is fleet-$r" jq -e --arg n "fleet-$r" '.name==$n' "$ROOT/roles/$r.kiro.json"
done
t "watch role text sends to DECIDE, never ROUTE" bash -c 'grep -q DECIDE "$1" && grep -qi "never message ROUTE" "$1"' _ "$ROOT/roles/watch.md"

# ---- role names: the old names are refused at launch (Q110: no backwards compatibility); probe fails closed
for r in route decide watch learn auth browse listen outbox inbox; do
  out=$(dry --cli claude --role $r --dir "$T" N1 prompt "$T/prompt.txt"); rc=$?
  t "--role $r accepted (exit 0, no warn)" bash -c 'test "$1" = 0 && ! printf "%s" "$2" | grep -q "^warn: role"' _ "$rc" "$out"
done
for p in orchestrator:route desk:decide listener:watch; do
  o=${p%%:*} n=${p#*:}
  out=$(dry --cli claude --role $o --dir "$T" N1 prompt "$T/prompt.txt"); rc=$?
  t "--role $o refused: 'role $o is renamed $n' (exit 1)" bash -c 'test "$1" = 1 && printf "%s" "$2" | grep -q "^FAIL role $3 is renamed $4"' _ "$rc" "$out" "$o" "$n"
done
for p in orchestrator:route desk:decide listener:watch; do
  o=${p%%:*} n=${p#*:}
  out=$(dry --cli claude --role $o --dir "$T" N1 resume 11111111-2222-3333-4444-555555555555); rc=$?
  t "resume mode refuses --role $o too: 'role $o is renamed $n' (exit 1)" bash -c 'test "$1" = 1 && printf "%s" "$2" | grep -q "^FAIL role $3 is renamed $4"' _ "$rc" "$out" "$o" "$n"
done
out=$(dry --cli claude --role route --dir "$T" N1 resume 11111111-2222-3333-4444-555555555555); rc=$?
t "control: resume mode takes --role route" bash -c 'test "$1" = 0 && printf "%s" "$2" | grep -q "FLEET_ROLE=route "' _ "$rc" "$out"
out=$(dry --cli claude --role probe --dir "$T" "$PROBE_ID" prompt hi); rc=$?
t "--role probe on claude: read tools only, strict MCP with fleet-probe, its own lane settings (#704)" bash -c 'test "$1" = 0 && printf "%s" "$2" | grep -qF -- "--tools Read,Grep,Glob,WebFetch --strict-mcp-config" && printf "%s" "$2" | grep -qF fleet_probe.py && printf "%s" "$2" | grep -q "^## settings .*/launch/.*\.settings\.json" && printf "%s" "$2" | grep -q "FLEET_ROLE=probe "' _ "$rc" "$out"
DONE_ID=$(FLEET_ROLE=decide "$ROOT/bin/fleet-probe" start acme/gadget --what "roles test" 2>/dev/null | awk '/^PROBE-REQUEST/{print $2}')
FLEET_ROLE=decide "$ROOT/bin/fleet-probe" report --id "$DONE_ID" --nothing --summary "nothing to do" >/dev/null 2>&1
out=$(dry --cli claude --role probe --dir "$T" "$DONE_ID" prompt hi); rc=$?
t "#86: a probe that already reported ($DONE_ID, done) is refused at launch (exit 1)" bash -c 'test "$1" = 1 && printf "%s" "$2" | grep -q "^FAIL role probe needs a registered probe: probe $3 is done"' _ "$rc" "$out" "$DONE_ID"
out=$(dry --cli claude --role worker --dir "$T" N1 prompt hi)
t "control: a claude worker keeps its tools (no --tools cut, no strict MCP, no fleet-probe)" bash -c '! printf "%s" "$1" | grep -qF -- "--strict-mcp-config" && ! printf "%s" "$1" | grep -qF fleet_probe.py' _ "$out"
for c in codex agy; do
  out=$(dry --cli $c --role probe --dir "$T" N1 prompt hi); rc=$?
  t "--role probe refused on --cli $c (exit 1, fails closed)" bash -c 'test "$1" = 1 && printf "%s" "$2" | grep -q "^FAIL role probe refused on --cli $3"' _ "$rc" "$out" "$c"
done
out=$(XDG_CONFIG_HOME=$T/xdg-empty dry --cli opencode --role probe --dir "$T" "$PROBE_ID" prompt hi); rc=$?
t "--role probe on opencode with no fleet-probe agent fails closed (exit 1, no warn-and-launch)" bash -c 'test "$1" = 1 && printf "%s" "$2" | grep -q "^FAIL opencode agent fleet-probe not installed"' _ "$rc" "$out"
out=$(XDG_CONFIG_HOME=$T/xdg-empty dry --cli opencode --role watch --dir "$T" N1 prompt hi); rc=$?
t "control: --role watch on opencode with no agent still warns and launches" bash -c 'test "$1" = 0 && printf "%s" "$2" | grep -q "warn: opencode agent fleet-watch not installed"' _ "$rc" "$out"
t "roles/probe.* exist for every CLI" bash -c 'for f in md claude.json codex.toml kiro.json opencode.json agy.json agy.md; do test -f "$1/roles/probe.$f" || exit 1; done' _ "$ROOT"
out=$(FLEET_ROLE=route "$FLEET" stop NOPE 2>&1)
t "FLEET_ROLE=route passes the role guard (fails later on the missing lane)" bash -c 'printf "%s" "$1" | grep -q "no lane named NOPE" && ! printf "%s" "$1" | grep -q "can.t stop"' _ "$out"
out=$(FLEET_ROLE=route "$ROOT/bin/fleet-lifecycle" park NOPE 2>&1)
t "FLEET_ROLE=route passes the fleet-lifecycle role guard" hasnot "$out" "can't park"
out=$(FLEET_ROLE=orchestrator "$ROOT/bin/fleet-lifecycle" park NOPE 2>&1)
t "FLEET_ROLE=orchestrator (retired) is refused by the fleet-lifecycle park guard" has "$out" "FAIL role orchestrator can't park"
out=$(FLEET_ROLE=orchestrator "$FLEET" desks up --dry-run --no-proof 2>&1)
t "FLEET_ROLE=orchestrator (retired) is refused by fleet desks" has "$out" "FAIL role orchestrator can't desks"
out=$(FLEET_ROLE=decide "$FLEET" park NOPE 2>&1)
t "control: FLEET_ROLE=decide park refused" has "$out" "FAIL role decide can't park"
# ---- fleet park refuses a standing desk, whoever asks (control: a worker parks)
PK=$T/parkdesk; mkdir -p "$PK"
jq -n '{AUTH:{cli:"claude",role:"auth",mode:"desk",pane:"%nope",status:"live"},ROUTE:{cli:"claude",role:"route",mode:"desk",pane:"%nope",status:"live"},WK:{cli:"claude",role:"worker",mode:"goal",pane:"%nope",status:"live"}}' > "$PK/roster.json"
for d in AUTH ROUTE; do
  out=$(env -u FLEET_ROLE FLEET_STATE=$PK FLEET_TMUX_SOCKET=park-$$ "$FLEET" park "$d" 2>&1); rc=$?
  t "park $d refused: standing desk, exit != 0, roster status unchanged" bash -c 'test "$1" != 0 && printf "%s" "$2" | grep -q "is a standing desk" && test "$(jq -r ".$3.status" "$4")" = live' _ "$rc" "$out" "$d" "$PK/roster.json"
done
out=$(env -u FLEET_ROLE FLEET_STATE=$PK FLEET_TMUX_SOCKET=park-$$ "$FLEET" park WK 2>&1)
t "control: park of a worker is not refused as a standing desk" hasnot "$out" "standing desk"
t "human_only accepts DECIDE and the human, refuses desk (retired DECISIONS) and watch" env -u FLEET_NAME -u FLEET_SIDE python3 -c '
import os, sys; sys.path.insert(0, sys.argv[1]); import fleet_decisions as d
os.environ.pop("FLEET_ROLE", None)
d.human_only("pick")
os.environ.update(FLEET_NAME=d.mesh.desk_name(), FLEET_ROLE="decide")
d.human_only("pick")
for r in ("desk", "watch"):
    os.environ["FLEET_ROLE"] = r
    try:
        d.human_only("pick")
    except PermissionError:
        continue
    sys.exit(1)
sys.exit(0)' "$ROOT/lib"

# ---- mesh names: DECIDE and ROUTE, no aliasing, old env names ignored
MS=$T/mesh; mkdir -p "$MS"
FLEET_STATE=$MS python3 "$ROOT/lib/fleet_mesh.py" send X ROUTE hi >/dev/null 2>&1
FLEET_STATE=$MS python3 "$ROOT/lib/fleet_mesh.py" send X ORCHESTRATOR hi >/dev/null 2>&1
t "send X ROUTE lands in inbox/ROUTE.jsonl" test "$(wc -l < "$MS/inbox/ROUTE.jsonl" 2>/dev/null)" -eq 1
t "send X ORCHESTRATOR still lands in inbox/ORCHESTRATOR.jsonl (no reroute)" test "$(wc -l < "$MS/inbox/ORCHESTRATOR.jsonl" 2>/dev/null)" -eq 1
dn() { env -u FLEET_DESK -u FLEET_ORCHESTRATOR -u FLEET_DECIDE -u FLEET_ROUTE FLEET_STATE=$1 "${@:2}" python3 -c 'import sys; sys.path.insert(0, sys.argv[1]); import fleet_mesh as m; print(m.desk_name(), m.orch_name())' "$ROOT/lib"; }
t "desk/orch names default to DECIDE ROUTE" test "$(dn "$MS")" = "DECIDE ROUTE"
t "FLEET_DECIDE/FLEET_ROUTE override them" test "$(dn "$MS" FLEET_DECIDE=D1 FLEET_ROUTE=R1)" = "D1 R1"
t "control: old FLEET_DESK/FLEET_ORCHESTRATOR are ignored" test "$(dn "$MS" FLEET_DESK=D0 FLEET_ORCHESTRATOR=O0)" = "DECIDE ROUTE"
t "fleet_mesh has no alias layer" bash -c '! grep -qE "aliases\.json|def resolve|FLEET_DESK([^[:alnum:]_]|$)|FLEET_ORCHESTRATOR([^[:alnum:]_]|$)" "$1/lib/fleet_mesh.py"' _ "$ROOT"

# ---- fleet tick never parks watch/learn (control: worker with the same goal state parks)
TK=$T/tick; mkdir -p "$TK"
jq -n '{w1:{cli:"claude",role:"watch",pane:"%nope",goalState:"achieved"},l1:{cli:"claude",role:"learn",pane:"%nope",goalState:"achieved"},k1:{cli:"claude",role:"worker",pane:"%nope",goalState:"achieved"}}' > "$TK/roster.json"
tk=$(FLEET_STATE=$TK FLEET_TMUX_SOCKET=tick-$$ "$FLEET" tick 2>/dev/null)
t "tick: watch lane never shows park" bash -c 'printf "%s\n" "$1" | grep "^w1 " | grep -vq "park$"' _ "$tk"
t "tick: learn lane never shows park" bash -c 'printf "%s\n" "$1" | grep "^l1 " | grep -vq "park$"' _ "$tk"
t "control: tick: worker with the same goal shows park" bash -c 'printf "%s\n" "$1" | grep "^k1 " | grep -q "park$"' _ "$tk"

. "$HERE/kit_0x.sh"  # the old desks: a 0.x kit, also when this tree is 1.x
FLEET1=$FLEET; FLEET=$(kit_0x "$FLEET" "$T")
# ---- fleet desks up: 3 split windows deskA (AUTH over ROUTE | DECIDE), deskB (WATCH | LEARN) and deskC (LISTEN over BROWSE | OUTBOX, #230), idempotent, private socket
DS=$T/desks; mkdir -p "$DS"
dsk() { env FLEET_STATE=$DS FLEET_TMUX_SOCKET=desks-$$ FLEET_TMUX_SESSION=dsess "$FLEET" desks "$@"; }
# layout as "window:left-desk|right-desk" per window, from roster pane ids and #{pane_left}
dlayout() { # socket session state
  local s=$1 sess=$2 st=$3
  tmux -L "$s" list-panes -s -t "=$sess" -F '#{window_index} #{window_name} #{pane_left} #{pane_top} #{pane_id}' 2>/dev/null | LC_ALL=C sort -k1,1n -k3,3n -k4,4n |
    while read -r _ w _ _ p; do [ "$(tmux -L "$s" display -p -t "$p" '#{@fleet-watch-status}')" = 1 ] && continue; n=$(jq -r --arg p "$p" 'to_entries[]|select(.value.pane==$p)|.key' "$st/roster.json" | head -1); printf '%s %s\n' "$w" "${n:-?}"; done |
    awk '{ if ($1!=last) { if (NR>1) printf " "; printf "%s:%s", $1, $2; last=$1 } else printf "|%s", $2 } END { print "" }'
}
# deskA geometry: AUTH and ROUTE share the left column with AUTH on top at ~40% of the height, DECIDE spans the full height on the right
dgeom() { # socket route-pane decide-pane auth-pane
  local s=$1 R D A H
  R=$(tmux -L "$s" display -p -t "$2" '#{pane_left} #{pane_top} #{pane_height}'); D=$(tmux -L "$s" display -p -t "$3" '#{pane_left} #{pane_top} #{pane_height}')
  A=$(tmux -L "$s" display -p -t "$4" '#{pane_left} #{pane_top} #{pane_height}'); H=$(tmux -L "$s" display -p -t "$2" '#{window_height}')
  set -- $R $D $A
  # issue #687: a missing pane leaves fewer than 9 words; under set -u reading $9 aborted the whole file with no FAIL
  [ "$#" = 9 ] && [ -n "$H" ] || return 1
  [ "$1" = 0 ] && [ "$7" = 0 ] && [ "$8" = 0 ] && [ "$2" -gt 0 ] && [ "$4" -gt 0 ] && [ "$5" = 0 ] && [ "$6" = "$H" ] &&
    [ $(( $9 - (H - 1) * 40 / 100 )) -le 1 ] && [ $(( (H - 1) * 40 / 100 - $9 )) -le 1 ]
}
notdgeom() { ! dgeom "$@"; }
dpanes() { tmux -L "$1" list-panes -s -t "=$2" -F '#{window_id}.#{pane_id}' 2>/dev/null | LC_ALL=C sort | tr '\n' ' '; }
o1=$(dsk up --no-proof --dir "$T" 2>&1); rc1=$?
lay1=$(dlayout desks-$$ dsess "$DS"); ids1=$(dpanes desks-$$ dsess)
o2=$(dsk up --no-proof --dir "$T" 2>&1); rc2=$?
lay2=$(dlayout desks-$$ dsess "$DS"); ids2=$(dpanes desks-$$ dsess)
t "desks up: deskA geometry AUTH 40% over ROUTE on the left, DECIDE full height right" dgeom desks-$$ "$(jq -r .ROUTE.pane "$DS/roster.json")" "$(jq -r .DECIDE.pane "$DS/roster.json")" "$(jq -r .AUTH.pane "$DS/roster.json")"
t "desks up exits 0 twice" bash -c 'test "$1" = 0 && test "$2" = 0' _ "$rc1" "$rc2"
t "desks up: exactly windows deskA (AUTH top left over ROUTE | DECIDE right) then deskB (WATCH left | LEARN right) then deskC (LISTEN over BROWSE)" test "$lay1" = "deskA:AUTH|ROUTE|DECIDE deskB:WATCH|LEARN deskC:LISTEN|BROWSE|OUTBOX"
t "desks up: no separate WATCH, LEARN or desks window" bash -c '! tmux -L "$1" list-windows -t =dsess -F "#{window_name}" | grep -qxE "WATCH|LEARN|desks|DECIDE|ROUTE|home"' _ "desks-$$"
t "desks up second run: same layout" test "$lay2" = "$lay1"
t "desks up second run: same window and pane ids" test "$ids2" = "$ids1"
t "desks up second run: all seven already live" bash -c 'for d in ROUTE DECIDE AUTH WATCH LEARN BROWSE LISTEN; do printf "%s" "$1" | grep -q "^$d already live" || exit 1; done' _ "$o2"
t "desks up second run launches nothing" hasnot "$o2" "OK launched"
widx() { tmux -L "$1" list-windows -t "=$2" -F '#{window_index}:#{window_name}' 2>/dev/null | tr '\n' ' '; }
t "desks up: fresh fleet puts deskA at index 0, deskB at 1 and deskC at 2 (got: $(widx desks-$$ dsess))" test "$(widx desks-$$ dsess)" = "0:deskA 1:deskB 2:deskC "
t "desks up second run: deskA and deskB already at their index" bash -c 'printf "%s" "$1" | grep -q "^window deskA already at index 0" && printf "%s" "$1" | grep -q "^window deskB already at index 1"' _ "$o2"
t "desks up: roster DECIDE role decide, ROUTE role route" bash -c 'test "$(jq -r .DECIDE.role "$1")" = decide && test "$(jq -r .ROUTE.role "$1")" = route' _ "$DS/roster.json"
t "desks up writes no alias map" test ! -e "$DS/aliases.json"
t "desks up: roster WATCH role watch, LEARN role learn, AUTH role auth, BROWSE role browse, all six mode desk" jq -e '.WATCH.role=="watch" and .LEARN.role=="learn" and .AUTH.role=="auth" and .BROWSE.role=="browse" and ([.DECIDE,.ROUTE,.WATCH,.LEARN,.AUTH,.BROWSE]|all(.mode=="desk"))' "$DS/roster.json"
t "desks up: WATCH and LEARN got a read-only look-for-work brief" bash -c 'grep -q "Look for work, read-only" "$1/launch/WATCH.txt" && grep -q "Look for work, read-only" "$1/launch/LEARN.txt"' _ "$DS"
t "desks up: all eight desk panes tagged (OUTBOX a default desk, #230) @fleet-desk with their role" bash -c 'test "$(tmux -L "$1" list-panes -s -t =dsess -F "#{@fleet-watch-status}#{pane_title}=#{@fleet-desk}" | grep -v "^1" | LC_ALL=C sort | tr "\n" " ")" = "AUTH=auth BROWSE=browse DECIDE=decide LEARN=learn LISTEN=listen OUTBOX=outbox ROUTE=route WATCH=watch "' _ "desks-$$"
wsp() { tmux -L "$1" list-panes -s -t "=$2" -F '#{window_name} #{pane_dead} #{@fleet-watch-status} #{pane_start_command}' 2>/dev/null | awk '$3==1'; }
ws1=$(wsp desks-$$ dsess)
t "desks up: exactly one WATCH status pane, live, in window deskB" bash -c 'test "$(printf "%s\n" "$1" | grep -c .)" = 1 && printf "%s" "$1" | grep -q "^deskB 0 1 "' _ "$ws1"
t "desks up: the WATCH status pane runs fleet watch status" bash -c 'printf "%s" "$1" | grep -q "watch status"' _ "$ws1"
t "control: window deskA has no WATCH status pane" bash -c '! printf "%s" "$1" | grep -q "^deskA "' _ "$ws1"
t "desks up second run: WATCH status pane left alone, still exactly one" bash -c 'printf "%s" "$1" | grep -q "no WATCH status pane" && test "$(printf "%s\n" "$2" | grep -c .)" = 1' _ "$o2" "$(wsp desks-$$ dsess)"
cl=$(FLEET_STATE=$DS FLEET_TMUX_SOCKET=desks-$$ FLEET_TMUX_SESSION=dsess "$FLEET" cleanup 2>&1)
t "cleanup does not call deskA or deskB an orphan" bash -c '! printf "%s" "$1" | grep -q ORPHAN-WINDOW' _ "$cl"
# half-dead pair: left desk gone, right desk live -> relaunch the left desk as the left pane of the same window
kp=$(jq -r .WATCH.pane "$DS/roster.json"); lp=$(jq -r .LEARN.pane "$DS/roster.json")
tmux -L desks-$$ kill-pane -t "$kp"
o3=$(dsk up --no-proof --dir "$T" 2>&1); rc3=$?
t "half-dead deskB: desks up exits 0" test "$rc3" = 0
t "half-dead deskB: LEARN already live, WATCH relaunched" bash -c 'printf "%s" "$1" | grep -q "^LEARN already live" && ! printf "%s" "$1" | grep -q "^WATCH already live"' _ "$o3"
t "half-dead deskB: back to deskA AUTH|ROUTE|DECIDE, deskB WATCH|LEARN, deskC LISTEN|BROWSE (got: $(dlayout desks-$$ dsess "$DS"); $(tmux -L desks-$$ list-panes -t =dsess:deskB -F "#{pane_id}:#{pane_left},#{pane_top}" | tr "\n" " "))" test "$(dlayout desks-$$ dsess "$DS")" = "deskA:AUTH|ROUTE|DECIDE deskB:WATCH|LEARN deskC:LISTEN|BROWSE|OUTBOX"
t "half-dead deskB: LEARN kept its pane id" test "$(jq -r .LEARN.pane "$DS/roster.json")" = "$lp"
t "half-dead deskB: WATCH relaunched, its status pane reused (still exactly one)" bash -c 'printf "%s" "$1" | grep -q "^WATCH status pane already live" && test "$(printf "%s\n" "$2" | grep -c .)" = 1' _ "$o3" "$(wsp desks-$$ dsess)"
t "half-dead deskB: WATCH has a new live pane" bash -c 'p=$(jq -r .WATCH.pane "$1"); test "$p" != "$2" && tmux -L "$3" list-panes -a -F "#{pane_id} #{pane_dead}" | grep -qx "$p 0"' _ "$DS/roster.json" "$kp" "desks-$$"
out=$(FLEET_ROLE=decide env FLEET_STATE=$DS "$FLEET" desks up --no-proof 2>&1)
t "desks up is role-guarded (FLEET_ROLE=decide refused)" has "$out" "FAIL role decide can't desks"
tmux -L desks-$$ kill-server >/dev/null 2>&1

# ---- desks up on a fleet whose deskA/deskB were built by hand (the live fleet): says already live, changes nothing
HB=$T/byhand; mkdir -p "$HB"
hb() { env FLEET_STATE=$HB FLEET_TMUX_SOCKET=byhand-$$ FLEET_TMUX_SESSION=hsess "$@"; }
tmux -L byhand-$$ new-session -d -s hsess -n deskA "$(lane_cmd "$HB" ROUTE)"
hR=$(tmux -L byhand-$$ display -p -t =hsess:deskA '#{pane_id}')
hD=$(tmux -L byhand-$$ split-window -d -h -P -F '#{pane_id}' -t "$hR" "$(lane_cmd "$HB" DECIDE)")
hA=$(tmux -L byhand-$$ split-window -d -v -b -l 40% -P -F '#{pane_id}' -t "$hR" "$(lane_cmd "$HB" AUTH)")   # the live shape: AUTH over ROUTE | DECIDE
hlay=$(tmux -L byhand-$$ display -p -t "$hR" '#{window_layout}')
hW=$(tmux -L byhand-$$ new-window -d -P -F '#{pane_id}' -t =hsess: -n deskB "$(lane_cmd "$HB" WATCH)")
hL=$(tmux -L byhand-$$ split-window -d -h -P -F '#{pane_id}' -t "$hW" "$(lane_cmd "$HB" LEARN)")
hN=$(tmux -L byhand-$$ new-window -d -P -F '#{pane_id}' -t =hsess: -n deskC "$(lane_cmd "$HB" LISTEN)")   # issue #208: LISTEN over BROWSE
hB=$(tmux -L byhand-$$ split-window -d -v -l 40% -P -F '#{pane_id}' -t "$hN" "$(lane_cmd "$HB" BROWSE)")
hO=$(tmux -L byhand-$$ split-window -d -h -f -P -F '#{pane_id}' -t "$hN" "$(lane_cmd "$HB" OUTBOX)")   # issue #230: OUTBOX, a default desk
jq -n --arg r "$hR" --arg d "$hD" --arg a "$hA" --arg w "$hW" --arg l "$hL" --arg b "$hB" --arg n "$hN" --arg o "$hO" '{OUTBOX:{name:"OUTBOX",cli:"claude",mode:"desk",role:"outbox",pane:$o},LISTEN:{name:"LISTEN",cli:"claude",mode:"desk",role:"listen",pane:$n},BROWSE:{name:"BROWSE",cli:"claude",mode:"desk",role:"browse",pane:$b},ROUTE:{name:"ROUTE",cli:"claude",mode:"desk",role:"route",pane:$r},DECIDE:{name:"DECIDE",cli:"claude",mode:"desk",role:"decide",pane:$d},AUTH:{name:"AUTH",cli:"claude",mode:"desk",role:"auth",pane:$a},WATCH:{name:"WATCH",cli:"claude",mode:"desk",role:"watch",pane:$w},LEARN:{name:"LEARN",cli:"claude",mode:"desk",role:"learn",pane:$l}}' > "$HB/roster.json"
hids=$(dpanes byhand-$$ hsess); hros=$(jq -cS . "$HB/roster.json")
hopts=$(tmux -L byhand-$$ list-panes -s -t =hsess -F '#{pane_id}=#{@fleet-desk}' | tr '\n' ' ')
ho=$(hb "$FLEET" desks up --no-proof --dir "$T" 2>&1); hrc=$?
t "by hand: desks up exits 0" test "$hrc" = 0
t "by hand: all eight already live" bash -c 'for d in ROUTE DECIDE AUTH WATCH LEARN BROWSE LISTEN OUTBOX; do printf "%s" "$1" | grep -q "^$d already live" || exit 1; done' _ "$ho"
t "by hand: window and pane ids unchanged" test "$(dpanes byhand-$$ hsess)" = "$hids"
t "by hand: the live AUTH over ROUTE | DECIDE layout is left exactly as it was" test "$(tmux -L byhand-$$ display -p -t "$hR" "#{window_layout}")" = "$hlay"
t "by hand: roster unchanged" test "$(jq -cS . "$HB/roster.json")" = "$hros"
t "by hand: pane tags unchanged" test "$(tmux -L byhand-$$ list-panes -s -t =hsess -F '#{pane_id}=#{@fleet-desk}' | tr '\n' ' ')" = "$hopts"
t "control: by hand (WATCH already live, not launched): no WATCH status pane" bash -c '! tmux -L "$1" list-panes -s -t =hsess -F "#{@fleet-watch-status}" | grep -qx 1 && printf "%s" "$2" | grep -q "no WATCH status pane"' _ "byhand-$$" "$ho"
t "by hand: window names still deskA deskB deskC" test "$(tmux -L byhand-$$ list-windows -t =hsess -F '#{window_name}' | tr '\n' ' ')" = "deskA deskB deskC "
tmux -L byhand-$$ swap-pane -d -s "$hR" -t "$hD"
sw=$(dlayout byhand-$$ hsess "$HB")
t "control: dlayout reports a swapped deskA as AUTH|DECIDE|ROUTE" test "$sw" = "deskA:AUTH|DECIDE|ROUTE deskB:WATCH|LEARN deskC:LISTEN|BROWSE|OUTBOX"
t "control: dgeom fails on the swapped deskA" notdgeom byhand-$$ "$hR" "$hD" "$hA"
tmux -L byhand-$$ kill-server >/dev/null 2>&1

# ---- a four-desk fleet from before AUTH: desks up adds only AUTH, above ROUTE, tidies deskA, and every other pane keeps its id
UA=$T/upauth; mkdir -p "$UA"
ua() { env FLEET_STATE=$UA FLEET_TMUX_SOCKET=upauth-$$ FLEET_TMUX_SESSION=usess "$@"; }
utm() { tmux -L upauth-$$ "$@"; }
utm new-session -d -s usess -n deskA "$(lane_cmd "$UA" ROUTE)"
uR=$(utm display -p -t =usess:deskA '#{pane_id}')
uD=$(utm split-window -d -h -P -F '#{pane_id}' -t "$uR" "$(lane_cmd "$UA" DECIDE)")
uW=$(utm new-window -d -P -F '#{pane_id}' -t =usess: -n deskB "$(lane_cmd "$UA" WATCH)")
uL=$(utm split-window -d -h -P -F '#{pane_id}' -t "$uW" "$(lane_cmd "$UA" LEARN)")
jq -n --arg r "$uR" --arg d "$uD" --arg w "$uW" --arg l "$uL" '{ROUTE:{name:"ROUTE",cli:"claude",mode:"desk",role:"route",pane:$r},DECIDE:{name:"DECIDE",cli:"claude",mode:"desk",role:"decide",pane:$d},WATCH:{name:"WATCH",cli:"claude",mode:"desk",role:"watch",pane:$w},LEARN:{name:"LEARN",cli:"claude",mode:"desk",role:"learn",pane:$l}}' > "$UA/roster.json"
uo=$(ua "$FLEET" desks up --no-proof --dir "$T" 2>&1); urc=$?
t "four-desk fleet: desks up exits 0" test "$urc" = 0
t "four-desk fleet: ROUTE DECIDE WATCH LEARN already live, AUTH and BROWSE launched" bash -c 'for d in ROUTE DECIDE WATCH LEARN; do printf "%s" "$1" | grep -q "^$d already live" || exit 1; done; ! printf "%s" "$1" | grep -q "^AUTH already live\|^BROWSE already live"' _ "$uo"
t "four-desk fleet: the four desks keep their panes" bash -c 'test "$(jq -r "[.ROUTE.pane,.DECIDE.pane,.WATCH.pane,.LEARN.pane]|join(\" \")" "$1")" = "$2"' _ "$UA/roster.json" "$uR $uD $uW $uL"
t "four-desk fleet: layout now deskA AUTH|ROUTE|DECIDE (got: $(dlayout upauth-$$ usess "$UA"))" test "$(dlayout upauth-$$ usess "$UA")" = "deskA:AUTH|ROUTE|DECIDE deskB:WATCH|LEARN deskC:LISTEN|BROWSE|OUTBOX"
uap=$(jq -r .AUTH.pane "$UA/roster.json")
t "four-desk fleet: AUTH 40% over ROUTE on the left, DECIDE full height right" dgeom "upauth-$$" "$uR" "$uD" "$uap"
t "four-desk fleet: AUTH pane tagged @fleet-desk auth, roster role auth mode desk" bash -c 'test "$(tmux -L "$1" display -p -t "$2" "#{@fleet-desk}")" = auth && jq -e ".AUTH.role==\"auth\" and .AUTH.mode==\"desk\"" "$3"' _ "upauth-$$" "$uap" "$UA/roster.json"
t "four-desk fleet: said it tidied deskA" has "$uo" "OK deskA layout: AUTH over ROUTE | DECIDE"
uo2=$(ua "$FLEET" desks up --no-proof --dir "$T" 2>&1)
t "four-desk fleet rerun: all six live, nothing launched, layout not touched again" bash -c 'printf "%s" "$1" | grep -q "^AUTH already live" && ! printf "%s" "$1" | grep -q "OK launched\|OK deskA layout"' _ "$uo2"
# DECIDE dies with AUTH live: DECIDE comes back as the whole right column
utm kill-pane -t "$uD"
uo3=$(ua "$FLEET" desks up --no-proof --dir "$T" 2>&1)
t "dead DECIDE beside a live AUTH: relaunched as the right column (got: $(dlayout upauth-$$ usess "$UA"))" test "$(dlayout upauth-$$ usess "$UA")" = "deskA:AUTH|ROUTE|DECIDE deskB:WATCH|LEARN deskC:LISTEN|BROWSE|OUTBOX"
t "dead DECIDE: AUTH kept its pane" test "$(jq -r .AUTH.pane "$UA/roster.json")" = "$uap"
t "dead DECIDE: geometry restored" dgeom "upauth-$$" "$uR" "$(jq -r .DECIDE.pane "$UA/roster.json")" "$uap"
# ROUTE dies too: ROUTE comes back under AUTH
utm kill-pane -t "$uR"
ua "$FLEET" desks up --no-proof --dir "$T" >/dev/null 2>&1
t "dead ROUTE: geometry restored" dgeom "upauth-$$" "$(jq -r .ROUTE.pane "$UA/roster.json")" "$(jq -r .DECIDE.pane "$UA/roster.json")" "$uap"
t "dead ROUTE: relaunched under AUTH (got: $(dlayout upauth-$$ usess "$UA"))" test "$(dlayout upauth-$$ usess "$UA")" = "deskA:AUTH|ROUTE|DECIDE deskB:WATCH|LEARN deskC:LISTEN|BROWSE|OUTBOX"
utm kill-server >/dev/null 2>&1

# ---- a five-desk fleet from before BROWSE (#84): desks up adds BROWSE and LISTEN (deskC, #208), and every other pane keeps its id
UB=$T/upbrowse; mkdir -p "$UB"
ub() { env FLEET_STATE=$UB FLEET_TMUX_SOCKET=upbrowse-$$ FLEET_TMUX_SESSION=bsess "$@"; }
btm() { tmux -L upbrowse-$$ "$@"; }
btm new-session -d -s bsess -n deskA "$(lane_cmd "$UB" ROUTE)"
bR=$(btm display -p -t =bsess:deskA '#{pane_id}')
bD=$(btm split-window -d -h -P -F '#{pane_id}' -t "$bR" "$(lane_cmd "$UB" DECIDE)")
bA=$(btm split-window -d -v -b -l 40% -P -F '#{pane_id}' -t "$bR" "$(lane_cmd "$UB" AUTH)")
bW=$(btm new-window -d -P -F '#{pane_id}' -t =bsess: -n deskB "$(lane_cmd "$UB" WATCH)")
bL=$(btm split-window -d -h -P -F '#{pane_id}' -t "$bW" "$(lane_cmd "$UB" LEARN)")
jq -n --arg r "$bR" --arg d "$bD" --arg a "$bA" --arg w "$bW" --arg l "$bL" '{ROUTE:{name:"ROUTE",cli:"claude",mode:"desk",role:"route",pane:$r},DECIDE:{name:"DECIDE",cli:"claude",mode:"desk",role:"decide",pane:$d},AUTH:{name:"AUTH",cli:"claude",mode:"desk",role:"auth",pane:$a},WATCH:{name:"WATCH",cli:"claude",mode:"desk",role:"watch",pane:$w},LEARN:{name:"LEARN",cli:"claude",mode:"desk",role:"learn",pane:$l}}' > "$UB/roster.json"
bids=$(dpanes upbrowse-$$ bsess); blay=$(btm display -p -t "$bR" '#{window_layout}')
bo=$(ub "$FLEET" desks up --no-proof --dir "$T" 2>&1); brc=$?
t "five-desk fleet: desks up exits 0" test "$brc" = 0
t "five-desk fleet: the five desks already live, BROWSE launched" bash -c 'for d in ROUTE DECIDE AUTH WATCH LEARN; do printf "%s" "$1" | grep -q "^$d already live" || exit 1; done; ! printf "%s" "$1" | grep -q "^BROWSE already live"' _ "$bo"
t "five-desk fleet: the five desks keep their panes" bash -c 'test "$(jq -r "[.ROUTE.pane,.DECIDE.pane,.AUTH.pane,.WATCH.pane,.LEARN.pane]|join(\" \")" "$1")" = "$2"' _ "$UB/roster.json" "$bR $bD $bA $bW $bL"
t "five-desk fleet: every old pane id still there" bash -c 'now=$(tmux -L "$1" list-panes -s -t =bsess -F "#{window_id}.#{pane_id}" | LC_ALL=C sort | tr "\n" " "); for x in $2; do case " $now " in *" $x "*) ;; *) exit 1 ;; esac; done' _ "upbrowse-$$" "$bids"
t "five-desk fleet: layout now deskB WATCH|LEARN, deskC LISTEN|BROWSE (got: $(dlayout upbrowse-$$ bsess "$UB"))" test "$(dlayout upbrowse-$$ bsess "$UB")" = "deskA:AUTH|ROUTE|DECIDE deskB:WATCH|LEARN deskC:LISTEN|BROWSE|OUTBOX"
bbp=$(jq -r .BROWSE.pane "$UB/roster.json")
bnp=$(jq -r .LISTEN.pane "$UB/roster.json")
t "five-desk fleet: BROWSE sits under LISTEN in LISTEN's column, in deskC" bash -c 'set -- $(tmux -L "$1" display -p -t "$2" "#{pane_left} #{pane_top} #{window_id}") $(tmux -L "$1" display -p -t "$3" "#{pane_left} #{pane_top} #{window_id} #{window_name}"); [ "$1" = "$4" ] && [ "$5" -gt "$2" ] && [ "$3" = "$6" ] && [ "$7" = deskC ]' _ "upbrowse-$$" "$bnp" "$bbp"
t "control: BROWSE is not in deskB" test "$(btm display -p -t "$bbp" '#{window_id}')" != "$(btm display -p -t "$bW" '#{window_id}')"
t "five-desk fleet: BROWSE tagged @fleet-desk browse, roster role browse mode desk" bash -c 'test "$(tmux -L "$1" display -p -t "$2" "#{@fleet-desk}")" = browse && jq -e ".BROWSE.role==\"browse\" and .BROWSE.mode==\"desk\"" "$3"' _ "upbrowse-$$" "$bbp" "$UB/roster.json"
t "five-desk fleet: deskA layout untouched" test "$(btm display -p -t "$bR" '#{window_layout}')" = "$blay"
t "five-desk fleet: BROWSE got its browser-desk brief" grep -q "standing browser desk" "$UB/launch/BROWSE.txt"
bo2=$(ub "$FLEET" desks up --no-proof --dir "$T" 2>&1)
t "five-desk fleet rerun: BROWSE already live, nothing launched" bash -c 'printf "%s" "$1" | grep -q "^BROWSE already live" && ! printf "%s" "$1" | grep -q "OK launched"' _ "$bo2"
btm kill-pane -t "$bbp"
ub "$FLEET" desks up --no-proof --dir "$T" >/dev/null 2>&1
t "dead BROWSE: relaunched under LISTEN (got: $(dlayout upbrowse-$$ bsess "$UB"))" bash -c 'test "$1" = "deskA:AUTH|ROUTE|DECIDE deskB:WATCH|LEARN deskC:LISTEN|BROWSE|OUTBOX" && test "$(jq -r .BROWSE.pane "$2")" != "$3"' _ "$(dlayout upbrowse-$$ bsess "$UB")" "$UB/roster.json" "$bbp"
btm kill-server >/dev/null 2>&1

# ---- desk slots (issue #9; deskC since #208): deskA at index 0, deskB at 1, deskC at 2, lanes at 3+, no pane or window id changes, focus kept
SL=$T/slots; mkdir -p "$SL"
sl() { env FLEET_STATE=$SL FLEET_TMUX_SOCKET=slots-$$ FLEET_TMUX_SESSION=ssess "$@"; }
stm() { tmux -L slots-$$ "$@"; }
# a fleet whose lanes took 0 and 1 and whose desks (live, built by hand) sit at 3, 5 and 7
stm new-session -d -s ssess -n L0 "sleep 300"
sL0=$(stm display -p -t =ssess:L0 '#{window_id}')
sL1=$(stm new-window -d -P -F '#{window_id}' -t =ssess:1 -n L1 "sleep 300")
sR=$(stm new-window -d -P -F '#{pane_id}' -t =ssess:3 -n deskA "$(lane_cmd "$SL" ROUTE)")
sD=$(stm split-window -d -h -P -F '#{pane_id}' -t "$sR" "$(lane_cmd "$SL" DECIDE)")
sA=$(stm split-window -d -v -P -F '#{pane_id}' -t "$sD" "$(lane_cmd "$SL" AUTH)")
sW=$(stm new-window -d -P -F '#{pane_id}' -t =ssess:5 -n deskB "$(lane_cmd "$SL" WATCH)")
sLn=$(stm split-window -d -h -P -F '#{pane_id}' -t "$sW" "$(lane_cmd "$SL" LEARN)")
sN=$(stm new-window -d -P -F '#{pane_id}' -t =ssess:7 -n deskC "$(lane_cmd "$SL" LISTEN)")
sB=$(stm split-window -d -v -P -F '#{pane_id}' -t "$sN" "$(lane_cmd "$SL" BROWSE)")
sO=$(stm split-window -d -h -f -P -F '#{pane_id}' -t "$sN" "$(lane_cmd "$SL" OUTBOX)")   # issue #230: OUTBOX, a default desk
jq -n --arg r "$sR" --arg d "$sD" --arg a "$sA" --arg w "$sW" --arg l "$sLn" --arg b "$sB" --arg n "$sN" --arg o "$sO" '{OUTBOX:{name:"OUTBOX",cli:"claude",mode:"desk",role:"outbox",pane:$o},LISTEN:{name:"LISTEN",cli:"claude",mode:"desk",role:"listen",pane:$n},BROWSE:{name:"BROWSE",cli:"claude",mode:"desk",role:"browse",pane:$b},ROUTE:{name:"ROUTE",cli:"claude",mode:"desk",role:"route",pane:$r},DECIDE:{name:"DECIDE",cli:"claude",mode:"desk",role:"decide",pane:$d},AUTH:{name:"AUTH",cli:"claude",mode:"desk",role:"auth",pane:$a},WATCH:{name:"WATCH",cli:"claude",mode:"desk",role:"watch",pane:$w},LEARN:{name:"LEARN",cli:"claude",mode:"desk",role:"learn",pane:$l}}' > "$SL/roster.json"
stm select-window -t "$sL1"
sids=$(dpanes slots-$$ ssess); sros=$(jq -cS . "$SL/roster.json")
t "control: before desks up, lanes sit at 0 and 1 and the desks at 3, 5 and 7" test "$(widx slots-$$ ssess)" = "0:L0 1:L1 3:deskA 5:deskB 7:deskC "
so=$(sl "$FLEET" desks up --no-proof --dir "$T" 2>&1); src=$?
t "slots: desks up exits 0" test "$src" = 0
t "slots: deskA moved to index 0, deskB to 1, deskC to 2 (got: $(widx slots-$$ ssess))" bash -c 'printf "%s" "$1" | grep -q "^0:deskA 1:deskB 2:deskC "' _ "$(widx slots-$$ ssess)"
t "slots: the lanes moved to index 3 or more (got: $(widx slots-$$ ssess))" bash -c 'for w in L0 L1; do i=$(printf "%s" "$1" | tr " " "\n" | grep ":$w$" | cut -d: -f1); [ -n "$i" ] && [ "$i" -ge 3 ] || exit 1; done' _ "$(widx slots-$$ ssess)"
t "slots: every window and pane id unchanged" test "$(dpanes slots-$$ ssess)" = "$sids"
t "slots: roster unchanged" test "$(jq -cS . "$SL/roster.json")" = "$sros"
t "slots: the current window is still L1" test "$(stm display -p -t =ssess: '#{window_id}')" = "$sL1"
t "slots: launched nothing, said it moved all three" bash -c '! printf "%s" "$1" | grep -q "OK launched" && printf "%s" "$1" | grep -q "^OK window deskA moved to index 0" && printf "%s" "$1" | grep -q "^OK window deskB moved to index 1" && printf "%s" "$1" | grep -q "^OK window deskC moved to index 2"' _ "$so"
sids2=$(dpanes slots-$$ ssess); swin2=$(widx slots-$$ ssess)
so2=$(sl "$FLEET" desks up --no-proof --dir "$T" 2>&1)
t "slots rerun: no-op (same indexes, same ids, nothing moved)" bash -c 'test "$1" = "$2" && test "$3" = "$4" && ! printf "%s" "$5" | grep -q "moved to index"' _ "$(widx slots-$$ ssess)" "$swin2" "$(dpanes slots-$$ ssess)" "$sids2" "$so2"
# deskB at 0, deskA at 1: both swap into place
stm swap-window -d -s "$(stm display -p -t "$sR" '#{window_id}')" -t "$(stm display -p -t "$sW" '#{window_id}')"
t "control: deskA and deskB swapped" bash -c 'printf "%s" "$1" | grep -q "^0:deskB 1:deskA "' _ "$(widx slots-$$ ssess)"
sl "$FLEET" desks up --no-proof --dir "$T" >/dev/null 2>&1
t "slots: swapped desks put back to 0:deskA 1:deskB 2:deskC" bash -c 'printf "%s" "$1" | grep -q "^0:deskA 1:deskB 2:deskC "' _ "$(widx slots-$$ ssess)"
# a lane launched on this fleet opens at the first free index from 3, even with 3 free below a busy 4
stm kill-window -t "$sL0"; stm kill-window -t "$sL1"; stm new-window -d -t =ssess:4 -n L4 "sleep 300"
sl "$FLEET" launch --no-proof --dir "$T" LN1 prompt "$T/prompt.txt" >/dev/null 2>&1
t "slots: a lane launch lands at index 3 (got: $(widx slots-$$ ssess))" bash -c 'printf "%s" "$1" | grep -q " 3:LN1 "' _ "$(widx slots-$$ ssess)"
sl "$FLEET" launch --no-proof --dir "$T" LN2 prompt "$T/prompt.txt" >/dev/null 2>&1
t "slots: the next lane skips the busy 4 and lands at 5 (got: $(widx slots-$$ ssess))" bash -c 'printf "%s" "$1" | grep -q " 5:LN2 "' _ "$(widx slots-$$ ssess)"
stm kill-server >/dev/null 2>&1
# no desks at all: a lane launch on a new session still leaves 1 and 2 free
NL=$T/nodesks; mkdir -p "$NL"
env FLEET_STATE=$NL FLEET_TMUX_SOCKET=nodesks-$$ FLEET_TMUX_SESSION=nsess "$FLEET" launch --no-proof --dir "$T" LZ prompt "$T/prompt.txt" >/dev/null 2>&1
t "no desks: the first lane opens at index 3, beside home at 0 (got: $(widx nodesks-$$ nsess))" test "$(widx nodesks-$$ nsess)" = "0:home 3:LZ "
tmux -L nodesks-$$ kill-server >/dev/null 2>&1

# ---- desks up --dry-run shows the three split windows and touches nothing
DR=$T/dry; mkdir -p "$DR"
dro=$(env FLEET_STATE=$DR FLEET_TMUX_SOCKET=dry-$$ FLEET_TMUX_SESSION=drsess "$FLEET" desks up --dry-run --no-proof --dir "$T" 2>&1); drc=$?
t "dry run: exits 0" test "$drc" = 0
t "dry run: names window deskA ROUTE left | DECIDE right" has "$dro" "window deskA: ROUTE (left) | DECIDE (right)"
t "dry run: names window deskB WATCH left | LEARN right" has "$dro" "window deskB: WATCH (left) | LEARN (right)"
t "dry run: AUTH split above ROUTE at 40%" bash -c 'printf "%s" "$1" | grep -q "window deskA: AUTH (above ROUTE)" && printf "%s" "$1" | grep -q "would run:.*--role auth --split above --of ROUTE --size 40 AUTH desk"' _ "$dro"
t "dry run: DECIDE splits right of ROUTE, LEARN right of WATCH" bash -c 'printf "%s" "$1" | grep -q "would run:.*--split-right-of ROUTE DECIDE desk" && printf "%s" "$1" | grep -q "would run:.*--split-right-of WATCH LEARN desk"' _ "$dro"
t "dry run: shows the WATCH status pane under WATCH running fleet watch status" bash -c 'printf "%s" "$1" | grep -q "WATCH status pane under WATCH" && printf "%s" "$1" | grep -q "would run: tmux split-window.*watch\\\\ status"' _ "$dro"
t "dry run: names window deskC LISTEN over BROWSE" has "$dro" "window deskC: LISTEN over BROWSE (left)"
t "dry run: BROWSE split below LISTEN at 40%" bash -c 'printf "%s" "$1" | grep -q "would run:.*--role browse --split below --of LISTEN --size 40 BROWSE desk"' _ "$dro"
t "dry run: shows deskA placed at index 0, deskB at 1, deskC at 2" bash -c 'printf "%s" "$1" | grep -q "^window deskA: placed at index 0" && printf "%s" "$1" | grep -q "^window deskB: placed at index 1" && printf "%s" "$1" | grep -q "^window deskC: placed at index 2"' _ "$dro"
t "dry run: no tmux server started, no roster" bash -c '! tmux -L "$1" has-session 2>/dev/null && test ! -e "$2/roster.json"' _ "dry-$$" "$DR"

# ---- desks up beside old-named ORCHESTRATOR and DECISIONS lanes (Q110 c): they keep their windows, panes, roster and mail
AD=$T/beside; mkdir -p "$AD"
ad() { env FLEET_STATE=$AD FLEET_TMUX_SOCKET=beside-$$ FLEET_TMUX_SESSION=asess "$@"; }
ad tmux -L beside-$$ new-session -d -s asess -n home "sleep 300"
pO=$(ad tmux -L beside-$$ new-window -d -P -F '#{pane_id}' -t =asess: -n ORCHESTRATOR "$(lane_cmd "$AD" ORCHESTRATOR "printf \"> \"; exec cat > $AD/o.keys")")
pD=$(ad tmux -L beside-$$ new-window -d -P -F '#{pane_id}' -t =asess: -n DECISIONS "$(lane_cmd "$AD" DECISIONS "printf \"> \"; exec cat > $AD/d.keys")")
jq -n --arg o "$pO" --arg d "$pD" '{ORCHESTRATOR:{name:"ORCHESTRATOR",cli:"claude",mode:"prompt",role:"orchestrator",pane:$o},DECISIONS:{name:"DECISIONS",cli:"claude",mode:"desk",role:"desk",pane:$d}}' > "$AD/roster.json"
old=$(jq -cS '{ORCHESTRATOR,DECISIONS}' "$AD/roster.json")
ad "$FLEET" desks up --no-proof --dir "$T" > "$AD/up.out" 2>&1; rc=$?  # as the human runs it (FLEET_ROLE unset)
t "beside: desks up exits 0" test "$rc" = 0
t "beside: roster entries ORCHESTRATOR and DECISIONS unchanged" test "$(jq -cS '{ORCHESTRATOR,DECISIONS}' "$AD/roster.json")" = "$old"
t "beside: roster now also has DECIDE ROUTE WATCH LEARN AUTH BROWSE LISTEN OUTBOX" jq -e 'keys==["AUTH","BROWSE","DECIDE","DECISIONS","LEARN","LISTEN","ORCHESTRATOR","OUTBOX","ROUTE","WATCH"]' "$AD/roster.json"
# deskA has 3 panes: AUTH over ROUTE | DECIDE. deskC has 3: LISTEN over BROWSE | OUTBOX (#230). deskB has 3 panes: WATCH | LEARN, plus the `fleet watch status` pane desks up splits under a WATCH it launched
bw=$(tmux -L "beside-$$" list-windows -t =asess -F "#{window_name}:#{window_panes}" | LC_ALL=C sort | tr "\n" " ")
t "beside: windows ORCHESTRATOR DECISIONS kept, deskA deskB deskC added (got: $bw)" test "$bw" = "DECISIONS:1 ORCHESTRATOR:1 deskA:3 deskB:3 deskC:3 home:1 "
t "beside: one of deskB's panes is the WATCH status pane" bash -c 'test "$(tmux -L "$1" list-panes -t =asess:deskB -F "#{@fleet-watch-status}" | grep -cx 1)" = 1' _ "beside-$$"
t "beside: control: the ORCHESTRATOR and DECISIONS windows hold only their own panes" bash -c 'test "$(tmux -L "$1" list-panes -t =asess:ORCHESTRATOR -F "#{pane_id}")" = "$2" && test "$(tmux -L "$1" list-panes -t =asess:DECISIONS -F "#{pane_id}")" = "$3"' _ "beside-$$" "$pO" "$pD"
t "beside: ORCHESTRATOR and DECISIONS panes still alive on the same ids" bash -c 'tmux -L "$1" list-panes -a -F "#{pane_id} #{pane_dead}" | grep -qx "$2 0" && tmux -L "$1" list-panes -a -F "#{pane_id} #{pane_dead}" | grep -qx "$3 0"' _ "beside-$$" "$pO" "$pD"
sleep 1
t "beside: nothing typed into the ORCHESTRATOR or DECISIONS pane" bash -c 'test ! -s "$1/o.keys" && test ! -s "$1/d.keys"' _ "$AD"
ad python3 "$ROOT/lib/fleet_mesh.py" send X ORCHESTRATOR hi >/dev/null 2>&1
ad python3 "$ROOT/lib/fleet_mesh.py" send X DECISIONS hi2 >/dev/null 2>&1
ad python3 "$ROOT/lib/fleet_mesh.py" send X ROUTE hi3 >/dev/null 2>&1
t "beside: send to ORCHESTRATOR lands in inbox/ORCHESTRATOR.jsonl" test "$(wc -l < "$AD/inbox/ORCHESTRATOR.jsonl")" -eq 1
t "beside: send to DECISIONS lands in inbox/DECISIONS.jsonl" test "$(wc -l < "$AD/inbox/DECISIONS.jsonl")" -eq 1
t "beside: send to ROUTE lands in inbox/ROUTE.jsonl" test "$(wc -l < "$AD/inbox/ROUTE.jsonl")" -eq 1
until_ok 10 grep -q "message from X" "$AD/o.keys"  # #290: wait for the typed pointer, not a fixed second
t "beside: the live ORCHESTRATOR pane was still woken (typed pointer)" grep -q "message from X" "$AD/o.keys"
t "beside: no alias map" test ! -e "$AD/aliases.json"
ad FLEET_NAME=ORCHESTRATOR "$FLEET" send ROUTE "ping route" >/dev/null 2>&1
ad FLEET_NAME=ORCHESTRATOR "$FLEET" send DECIDE "ping decide" >/dev/null 2>&1
t "beside: fleet send ROUTE lands (second line in inbox/ROUTE.jsonl)" test "$(wc -l < "$AD/inbox/ROUTE.jsonl")" -eq 2
t "beside: fleet send DECIDE lands in inbox/DECIDE.jsonl" test "$(wc -l < "$AD/inbox/DECIDE.jsonl")" -eq 1
# issue #34: the decision desk pane never gets typed keys; a tmux notice (@fleet_unread) replaces the pointer
pDd=$(jq -r '.DECIDE.pane' "$AD/roster.json")
# #290: wait for both sends to finish instead of a fixed second: ROUTE shows its typed pointer and DECIDE has its
# notice. In lib/fleet_mesh.py wake() the notice is the no_type() branch, which returns without typing, so once
# @fleet_unread is set no keys for this send can still be on their way to the DECIDE pane
until_ok 10 bash -c 'tmux -L "$1" capture-pane -p -t "$2" | grep -q "message from ORCHESTRATOR" && test -n "$(tmux -L "$1" show-options -p -v -t "$3" @fleet_unread 2>/dev/null)"' _ "beside-$$" "$(jq -r '.ROUTE.pane' "$AD/roster.json")" "$pDd"
t "beside: the ROUTE pane was woken by fleet send" bash -c 'tmux -L "$1" capture-pane -p -t "$2" | grep -q "message from ORCHESTRATOR"' _ "beside-$$" "$(jq -r '.ROUTE.pane' "$AD/roster.json")"
t "beside: nothing typed into the DECIDE pane by fleet send" bash -c '! tmux -L "$1" capture-pane -p -t "$2" | grep -q "message from ORCHESTRATOR"' _ "beside-$$" "$pDd"
t "beside: the DECIDE pane got the @fleet_unread notice instead" bash -c 'test -n "$(tmux -L "$1" show-options -p -v -t "$2" @fleet_unread 2>/dev/null)"' _ "beside-$$" "$pDd"
tk=$(ad FLEET_ROLE=route "$FLEET" tick 2>/dev/null)
t "beside: tick shows no park for the old-role ORCHESTRATOR/DECISIONS or any desk" bash -c '! printf "%s\n" "$1" | grep -E "^(ORCHESTRATOR|DECISIONS|DECIDE|ROUTE|WATCH|LEARN|AUTH|BROWSE) " | grep -q "park$"' _ "$tk"
t "control: tick lists the old-role entries" bash -c 'printf "%s\n" "$1" | grep -q "^ORCHESTRATOR .*orchestrator" && printf "%s\n" "$1" | grep -q "^DECISIONS .*desk"' _ "$tk"
cl=$(ad "$FLEET" cleanup 2>&1)
t "beside: cleanup calls no window an orphan" bash -c '! printf "%s" "$1" | grep -q ORPHAN' _ "$cl"
tmux -L beside-$$ kill-server >/dev/null 2>&1

FLEET=$FLEET1
# ---- installers write fleet-<role> for the new roles and no profile for the retired ones (throwaway HOME, no network)
IH=$T/insthome
for pl in opencode-goal-pro-max-complete-plugin opencode-compact-at-token-limit; do  # #964: both plugins, or it clones
  mkdir -p "$IH/.local/share/$pl" && printf '{"name":"fixture"}\n' > "$IH/.local/share/$pl/package.json"
done
mkdir -p "$T/inststubs"  # test/stubs/codex is a lane stub that never exits; the installer only needs `codex mcp list|add`
printf '#!/bin/sh\nexit 0\n' > "$T/inststubs/codex"; chmod +x "$T/inststubs/codex"
for s in codex kiro opencode; do
  ( unset CODEX_HOME KIRO_HOME XDG_CONFIG_HOME XDG_DATA_HOME XDG_STATE_HOME FLEET_PREFIX
    export HOME=$IH PATH="$T/inststubs:$HERE/stubs:$PATH" FLEET_STATE=$IH/state FLEET_CODEX_BIN=codex
    bash "$ROOT/install/$s.sh" --prefix "$IH/.local" ) > "$T/inst-$s.out" 2>&1
done
for r in $OLD_ROLES; do
  t "installers wrote no fleet-$r profile (codex, kiro, opencode)" bash -c 'test ! -e "$1/.codex/fleet-$2.config.toml" && test ! -e "$1/.kiro/agents/fleet-$2.json" && ! jq -e --arg r "fleet-$2" ".agent|has(\$r)" "$1/.config/opencode/opencode.json" >/dev/null' _ "$IH" "$r"
done
# issue #653: a retired 1.0 desk that is gone (a fresh state counts) gets no profile from the installers (#728)
for r in watch learn; do
  t "installers wrote no fleet-$r profile, a desk retired in 1.0 (codex, kiro, opencode)" bash -c 'test ! -e "$1/.codex/fleet-$2.config.toml" && test ! -e "$1/.kiro/agents/fleet-$2.json" && ! jq -e --arg r "fleet-$2" ".agent|has(\$r)" "$1/.config/opencode/opencode.json" >/dev/null' _ "$IH" "$r"
done
for r in route decide worker; do
  t "install/codex.sh wrote fleet-$r.config.toml" bash -c 'cmp -s <(sed "s|@FLEET_ROOT@|$1|g" "$2") "$3"' _ "$ROOT" "$ROOT/roles/$r.codex.toml" "$IH/.codex/fleet-$r.config.toml"
  t "install/kiro.sh wrote agents/fleet-$r.json (name fleet-$r)" jq -e --arg n "fleet-$r" '.name==$n' "$IH/.kiro/agents/fleet-$r.json"
  t "install/opencode.sh merged agent fleet-$r" jq -e --arg r "fleet-$r" '.agent[$r].prompt | endswith("/roles/" + ($r|ltrimstr("fleet-")) + ".md}")' "$IH/.config/opencode/opencode.json"
done

# ---- issue #110: the cleanup leaves no lane wrapper, stub CLI or its sleep behind
t "#305: the tmux servers this run started are all gone" kill_own_tmux "$FLEET_TMUX_SOCKET" desks-$$ byhand-$$ nodesks-$$ beside-$$
rp=$(run_procs "$T")  # #290: one process-tree walk (seconds with this many lanes) feeds both controls
t "#110 control: this run's lane wrappers and stub CLIs outlive the tmux servers" test -n "$rp"
t "#110 control: a stub's sleep is among them" bash -c 'for p in $1; do [ "$(ps -o comm= -p "$p" 2>/dev/null)" = sleep ] && exit 0; done; exit 1' _ "$rp"
reap_run_procs "$T"
t "#110: no process of this run (wrapper, stub or sleep) is left after the reap" test -z "$(run_procs "$T")"

echo
if [ "$FAILS" -eq 0 ]; then echo "ALL PASS"; else echo "$FAILS FAILED"; exit 1; fi

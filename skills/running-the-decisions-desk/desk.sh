#!/usr/bin/env bash
# desk.sh: record decisions-desk changes in the desk's living goal file, then validate with `fleet-goal check`.
# Usage:
#   desk.sh open                                       list open items (id, from, question, age): the age column
#                                                      says 'asked 3h ago, refreshed 1h ago', or 'STALE: ...' past
#                                                      the call's TTL (issue #140)
#   desk.sh check <id> <answer>                        before relaying a pick from the pane: re-checks a pinned
#                                                      subject / the TTL (exit 0 ok, 4 refused + asker told)
#   desk.sh take <id> [relayTo...]                     take a decisions.jsonl call verbatim (same id, question, options)
#   desk.sh add  <id|-> <from> <question> [relayTo...] goal-only call: also appends a decisions.jsonl row (- = next id)
#   desk.sh answer <id> <answer> [relayTo...]          close item + append decision D<n> + a line in $FLEET_STATE/decisions-log.jsonl
#   desk.sh elsewhere <id> <answer> [--where <text>] [--given | --derived-from <id>]
#                                                      answered outside DECIDE: close, no decision, one decisions-log.jsonl
#                                                      line that never counts as typed. --given: the human said it about
#                                                      this call; --derived-from: worked out from the answer to another
#   desk.sh amend <id> <addendum> [relayTo...]         the human added to an answer already given (refuses an open call);
#                                                      also appends a decisions-log.jsonl line with amend:true, the whole
#                                                      amended answer as verbatim and the addendum as amended (issue #207)
#   desk.sh revise <id> <new question> [why] [summary] facts changed the call: a new rev, old text kept (issue #60);
#                                                      runs `fleet decisions revise`, so decisions.jsonl and this file
#                                                      get the same revisions[] entry. A different topic is refused.
#                                                      Without a summary the old one is dropped (issue #996).
#   desk.sh overtaken <id> <reason>                    events overtook the call: close it without an answer (issue #384);
#                                                      runs `fleet decisions overtaken`. No decision, no log line, no
#                                                      lane woken; works on a stale call or one whose subject moved.
#   desk.sh join <id> <id>... | join --undo <id>      same call from two lanes: one answer to any answers all, each
#                                                      asker under its own id; runs `fleet decisions join` (issue #925)
#   desk.sh relayto <id> add|set <session...>          second asker of a goal-only call (add), or asker stopped (set ROUTE)
# Ids: one id per call across decisions.jsonl and the goal file (issue #58); an old desk id (an alias) also works.
# Env: FLEET_DESK_GOAL  the desk goal file (default: $FLEET_STATE/desk.goal.json)
#      FLEET_MESH_PY    lib/fleet_mesh.py of the kit (default: next to this repo, else next to `fleet` on PATH)
#      FLEET_BIN        the fleet CLI for revise when not in a kit checkout (../../bin/fleet wins), else fleet on PATH
#      FLEET_DECISION_EXTRA  JSON object merged into the answer's decisions-log line (default none)
#      FLEET_GOAL_BIN   the validator (default: fleet-goal on PATH, else ../../bin/fleet-goal next to this repo)
#      FLEET_STATE      default ${XDG_STATE_HOME:-$HOME/.local/state}/fleet
set -euo pipefail
state=${FLEET_STATE:-${XDG_STATE_HOME:-$HOME/.local/state}/fleet}
f=${FLEET_DESK_GOAL:-$state/desk.goal.json}
here=$(cd "$(dirname "$0")" && pwd)
kit=$(cd "$(cd "$here" && pwd -P)/../.." && pwd -P)  # the kit, or no kit when an installer copied this skill
if [ -f "$kit/lib/fleet_state_guard.sh" ]; then  # only the installed kit uses the real records
  . "$kit/lib/fleet_state_guard.sh"; fleet_state_guard "$kit" "$state"; fleet_state_guard "$kit" "$f"
fi
if [ -n "${FLEET_GOAL_BIN:-}" ]; then v=$FLEET_GOAL_BIN
elif command -v fleet-goal >/dev/null 2>&1; then v=fleet-goal
elif [ -x "$here/../../bin/fleet-goal" ]; then v=$here/../../bin/fleet-goal
else echo "fleet-goal not found: install the kit (install/claude.sh) or set FLEET_GOAL_BIN" >&2; exit 2; fi
command -v jq >/dev/null 2>&1 || { echo "jq is required" >&2; exit 2; }
# the one store (issue #58): fleet_mesh.py decision get|mark|append
mesh_py=${FLEET_MESH_PY:-}
if [ -z "$mesh_py" ] && [ -f "$here/../../lib/fleet_mesh.py" ]; then mesh_py=$here/../../lib/fleet_mesh.py; fi
if [ -z "$mesh_py" ] && command -v fleet >/dev/null 2>&1; then
  fb=$(command -v fleet); while [ -L "$fb" ]; do l=$(readlink "$fb"); case $l in /*) fb=$l;; *) fb=$(dirname "$fb")/$l;; esac; done
  [ -f "$(dirname "$fb")/../lib/fleet_mesh.py" ] && mesh_py=$(dirname "$fb")/../lib/fleet_mesh.py
fi
mesh() { [ -n "$mesh_py" ] || { echo "fleet_mesh.py not found: set FLEET_MESH_PY" >&2; return 2; }; FLEET_STATE=$state FLEET_DESK_GOAL=$f python3 "$mesh_py" decision "$@"; }
now=$(date -u +%Y-%m-%dT%H:%M:%SZ)
cmd=${1:-open}; shift || true

if [ ! -f "$f" ]; then
  case $cmd in
    open|check|-h|--help|help) ;;
    *) # the second command puts the store's open calls back on the desk (issue #472)
       echo "no desk goal file at $f: create it with  fleet-goal new $(printf %q "$f") --goal \"Run the decisions desk\" && fleet decisions doctor --apply" >&2; exit 2 ;;
  esac
fi

# The open-calls key: openCalls, else the legacy openForHuman this file already uses. Never migrated in place, so
# readers that know only the legacy name keep seeing the items.
k=openCalls
[ ! -f "$f" ] || k=$(jq -r 'if has("openCalls") then "openCalls" elif has("openForHuman") then "openForHuman" else "openCalls" end' "$f")

to_json() { if [ $# -eq 0 ]; then echo '[]'; else printf '%s\n' "$@" | jq -R . | jq -s .; fi; }

apply() {
  local tmp out
  tmp=$(mktemp "$f.XXXXXX")
  if ! jq --arg now "$now" --arg k "$k" "$@" "$f" > "$tmp"; then rm -f "$tmp"; echo "jq edit failed" >&2; return 1; fi
  mv "$tmp" "$f"
  # capture then take the first line: `check | head -1` under pipefail dies with SIGPIPE (141)
  out=$("$v" check "$f") || { echo "$out"; return 1; }
  echo "${out%%$'\n'*}"
}

log='| .changelog += [{at:$now,change:$chg,why:$why}] | .lastReconciled=$now'
# the goal item for an id or one of its aliases -> its id (empty when none)
gid() { jq -r --arg id "$1" --arg k "$k" '[(.[$k] // [])[]|select(.id==$id or ((.aliases // [])|index($id)))][0].id // empty' "$f"; }
need_gid() { local g; g=$(gid "$1"); [ -n "$g" ] || { echo "no desk item $1" >&2; exit 1; }; echo "$g"; }
# issue #384: a call closed as overtaken (on the desk or in the store) never takes an answer
not_overtaken() {
  local w
  w=$(jq -r --arg id "$1" --arg k "$k" '[(.[$k] // [])[]|select(.id==$id and .status=="overtaken")][0]|select(.!=null)|.overtakenReason // "no reason kept"' "$f")
  [ -n "$w" ] || w=$(mesh get "$1" 2>/dev/null | jq -r 'select(.status=="overtaken")|.overtakenReason // "no reason kept"') || true
  [ -z "$w" ] || { echo "refused: $1 was closed as overtaken, not answered: $w" >&2; exit 3; }
}
not_tabled() {
  local row st
  row=$(mesh get "$1" 2>/dev/null) || return 0
  st=$(jq -r .status <<<"$row")
  case $st in
    tabled) echo "refused: $1 is tabled; use fleet table resume $1" >&2; exit 3 ;;
    table-dropped) echo "refused: $1 was dropped from the table without an answer" >&2; exit 3 ;;
  esac
}
kit_fleet() {  # sets fb
  if [ -x "$here/../../bin/fleet" ]; then fb=$here/../../bin/fleet  # a kit checkout: its own CLI
  elif [ -n "${FLEET_BIN:-}" ]; then fb=$FLEET_BIN
  elif command -v fleet >/dev/null 2>&1; then fb=fleet
  else echo "fleet not found: install the kit or set FLEET_BIN" >&2; exit 2; fi
}

record_elsewhere() {
  local id=$1 a=$2 line=${3:-null}  # line: the log line of a call with no store row, kept here until it is in the log
  apply --arg id "$id" --arg a "$a" --argjson line "$line" --arg chg "$id closed: answered in another session" --arg why "not re-asked" \
          "(.[\$k][]|select(.id==\$id)) |= (.status=\"answered-elsewhere\"|.answer=\$a|.answeredAt=(\$line.at // \$now)|(if \$line then .elsewhereLine=\$line else del(.elsewhereLine) end)) $log" || exit $?
}
case $cmd in
  open) lines=$(jq -r --arg k "$k" '(.[$k] // [])[]|select(.status=="open")|"\(.id)\t\(.from // "?")\t\(.question)"' "$f")
        [ -n "$lines" ] || exit 0
        # issue #140: a 4th column with the call's age and last refresh; without the store, the 3 columns as before
        if [ -n "$mesh_py" ]; then mesh ages <<<"$lines" || printf '%s\n' "$lines"; else printf '%s\n' "$lines"; fi ;;
  check) id=$1 a=$2; shift 2
        mesh check-store "$id" || exit $?
        if [ -n "$mesh_py" ] && closed=$(FLEET_STATE=$state python3 "$(dirname "$mesh_py")/fleet_calls_table.py" --desk-closed "$id" "$f"); then
          echo "refused: $id $closed" >&2
          exit 4
        fi
        mesh check "$id" "$a" "$@" ;;
  take) id=$1; shift; rt=$(to_json "$@")
        row=$(mesh get "$id" --desk-copy) || { echo "refused: $id is not a decisions.jsonl call; a goal-only call uses  desk.sh add" >&2; exit 1; }
        rid=$(jq -r .id <<<"$row")
        [ -z "$(gid "$rid")" ] || { echo "already on the desk: $rid" >&2; exit 1; }
        not_overtaken "$rid"; not_tabled "$rid"
        apply --argjson row "$row" --argjson rt "$rt" --arg chg "Took $rid" --arg why "verbatim from decisions.jsonl" \
          ".[\$k] += [{id:\$row.id,at:(\$row.at // \$now),from:\$row.from,status:\$row.status,question:\$row.question,options:(\$row.options // []),relayTo:(([\$row.from]+\$rt)|map(select(.!=null))|unique)} + (\$row | {answer,answeredAt} | with_entries(select(.value != null))) + (if (\$row.aliases // [])|length>0 then {aliases:\$row.aliases} else {} end)] $log" ;;
  add)  id=$1 from=$2 q=$3; shift 3; rt=$(to_json "$@"); given=$id
        if [ "$id" != "-" ] && mesh get "$id" >/dev/null 2>&1; then
          # the same call under its own id is fine (prefer take); another question under a row id is a mislabel
          rc=0; mesh same "$id" "$q" || rc=$?
          [ "$rc" -eq 0 ] || { echo "refused: $id is a different decisions.jsonl call; take it with  desk.sh take $id, or add a new call with  desk.sh add -" >&2; exit 1; }
          [ -z "$(gid "$id")" ] || { echo "already on the desk: $id" >&2; exit 1; }
        else
          req=$(jq -cn --arg id "$id" --arg from "$from" --arg q "$q" '{from:$from,question:$q,origin:"desk"} + (if $id=="-" then {} else {id:$id} end)')
          id=$(mesh append <<<"$req") || exit 1
        fi
        apply --arg id "$id" --arg from "$from" --arg q "$q" --argjson rt "$rt" --arg chg "Added $id" --arg why "call from $from" \
          ".[\$k] += [{id:\$id,at:\$now,from:\$from,status:\"open\",question:\$q,relayTo:\$rt}] $log" >/dev/null
        if [ "$given" = "-" ]; then echo "$id"; else echo OK; fi ;;  # add - prints the id it got
  answer|_record-answer)
        # a _record- verb only copies the store's own answer to the desk (issue #1034)
        if [ "$cmd" = _record-answer ]; then mesh may-mirror || exit $?; else mesh may-answer || exit $?; fi
        # The page and the TUI set FLEET_DECISION_EXTRA. Their answers aren't typed at a quiz (issue #502).
        [ "$cmd" = _record-answer ] || [ -n "${FLEET_DECISION_EXTRA:-}" ] || mesh no-quiz || exit $?
        id=$(need_gid "$1") a=$2; shift 2; proof=()
        while [[ "${1:-}" == --rev || "${1:-}" == --version ]]; do
          proof+=("$1" "${2:?missing shown revision or version}"); shift 2
        done
        rt=$(to_json "$@"); mesh check-store "$id" || exit $?; not_overtaken "$id"; not_tabled "$id"
        asker=$(jq -r --arg id "$id" --arg k "$k" '(.[$k] // [])[]|select(.id==$id)|.from // empty' "$f" | head -1)
        have_row=0
        if row=$(mesh get "$id" 2>/dev/null); then
          have_row=1
          if [ "$cmd" = _record-answer ]; then
            jq -e --arg a "$a" '.status=="answered" and .answer==$a' <<<"$row" >/dev/null || exit 4
          else
            FLEET_DECISION_RELAYED_TO=$rt FLEET_DECISION_DESK_SCRIPT=$here/desk.sh \
              mesh mark "$id" "$a" ${proof[@]+"${proof[@]}"} >/dev/null || exit $?
            echo OK; exit 0
          fi
        elif [ "$cmd" = _record-answer ]; then
          exit 4
        else
          FLEET_DESK_GOAL=$f mesh check "$id" "$a" ${proof[@]+"${proof[@]}"} >/dev/null || exit $?
        fi
        apply --arg id "$id" --arg a "$a" --argjson rt "$rt" --arg chg "Recorded and relayed $id" --arg why "human typed answer" \
          "(.[\$k][]|select(.id==\$id)) |= (.status=\"answered\"|.answer=\$a|.answeredAt=\$now) | .decisions += [{id:\"D\(.decisions|length+1)\",at:\$now,item:\$id,decision:\$a,answer:\$a,relayedTo:\$rt}] $log" || exit $?
        if [ "$have_row" -eq 1 ]; then exit 0; fi
        # shared append-only log ROUTE reads (same line shape as fleet_mesh decision_answer)
        mkdir -p "$state"
        # FLEET_DECISION_EXTRA: optional JSON object merged into the log line (the DECISIONS UI adds via, kind, delivery)
        extra=${FLEET_DECISION_EXTRA:-}; [ -n "$extra" ] || extra='{}'
        jq -cn --arg id "$id" --arg at "$now" --arg asker "$asker" --arg a "$a" --argjson rt "$rt" --argjson x "$extra" \
          '{id:$id,at:$at,asker:$asker,verbatim:$a,relayedTo:$rt} + $x' | mesh append-log
        ;;
  elsewhere) mesh may-answer || exit $?
        mesh no-quiz || exit $?
        id=$(need_gid "$1") a=$2; shift 2; mesh check-store "$id" || exit $?; not_overtaken "$id"; not_tabled "$id"
        if mesh get "$id" >/dev/null 2>&1; then
          FLEET_DECISION_DESK_SCRIPT=$here/desk.sh mesh mark "$id" "$a" answered-elsewhere "$@" >/dev/null || exit $?
          echo OK; exit 0
        fi
        line=$(mesh elsewhere-line "$id" "$a" "$@") || exit $?
        record_elsewhere "$id" "$a" "$line"
        mesh log-elsewhere "$id" || echo "WARN $id is closed; its decisions-log line is pending" >&2  # upkeep writes it
        mesh tell-elsewhere "$id" "$a" || true ;;  # the item is recorded; asking "was this you?" never fails it
  _record-elsewhere) mesh may-mirror || exit $?
        id=$1 a=$2
        row=$(mesh get "$id") || exit $?
        jq -e --arg a "$a" '.status=="answered-elsewhere" and .answer==$a' <<<"$row" >/dev/null || exit 4
        record_elsewhere "$id" "$a" ;;
  amend) mesh may-answer || exit $?
        # a call answered over the mesh (decision_answer, pick) never went through  desk.sh take, so it has no desk
        # item: the store resolves it (and refuses an id it doesn't hold), like the desk's own items (issue #594)
        id=$(gid "$1") a=$2
        if [ -z "$id" ]; then
          err=$(mesh get "$1" --desk-copy 2>&1 >/dev/null) || {
            case $err in "no such decision"*) echo "no desk item or decisions.jsonl call $1" >&2 ;; *) echo "$err" >&2 ;; esac
            exit 1; }
          id=$1
        fi
        shift 2
        mesh amend "$id" "$a" "$(to_json "$@")" "$here/desk.sh" ;;
  _record-amend) mesh may-mirror || exit $?
        id=$1 a=$2 st=$3 at=$4
        row=$(mesh get "$id") || exit $?
        jq -e --arg a "$a" '.answerAmendment.verbatim==$a' <<<"$row" >/dev/null || exit 4
        apply --arg id "$id" --arg a "$a" --arg st "$st" --arg at "$at" --arg chg "Amended $id" --arg why "human added to an earlier answer" \
          "(.[\$k][]|select(.id==\$id)) |= (.status=\$st|.answer=\$a|.answeredAt=\$at) | (.decisions[]|select(.item==\$id)) |= (.decision=\$a) $log" || exit $? ;;
  revise) id=$(need_gid "$1") q=$2 w=${3:-desk revise: new facts or the call moved the pick}
        kit_fleet
        out=$(FLEET_DESK_GOAL=$f FLEET_GOAL_BIN=$v "$fb" decisions revise "$id" --question "$q" --why "$w" ${4:+--summary "$4"} 2>&1) || { echo "$out" >&2; exit 1; }
        echo OK; jq -rR 'fromjson? | objects | (.subjectUnread, .summaryDropped) // empty | "NOTE " + .' <<<"$out" ;;  # issues #471, #996
  _revised) id=$1 fields=$2  # internal: `fleet decisions revise` mirrors its committed result here
        mesh check-store "$id" || exit $?
        row=$(mesh get "$id") || exit $?
        filter='{question,options,claims,rev,revisions,factsRefreshedAt} | with_entries(select(.value != null))'
        [ "$(jq -cS "$filter" <<<"$row")" = "$(jq -cS "$filter" <<<"$fields")" ] || exit 4
        fields=$(jq -c '(if .laneCall then {relayTo: ([.from] + (.askers // []) | map(select(. != null)) | unique)}
                         else {} end) + ({question,options,claims,rev,revisions,factsRefreshedAt}
                         | with_entries(select(.value != null)))' <<<"$row")
        apply --arg id "$id" --argjson x "$fields" --arg chg "Revised $id" --arg why "rev $(jq -r '.rev' <<<"$fields"): $(jq -r '.revisions[-1].why // "?"' <<<"$fields")" \
          "(.[\$k][]|select(.id==\$id)) |= (. + \$x) $log" ;;
  overtaken) kit_fleet  # any open call, on the desk or not; the role check and both stores are in the CLI
        FLEET_DESK_GOAL=$f FLEET_GOAL_BIN=$v "$fb" decisions overtaken "${1:-}" --reason "${2:-}" ;;
  _overtaken) id=$1 fields=$2  # internal: `fleet decisions overtaken` mirrors its result here; never call it by hand
        mesh may-overtake || exit $?
        mesh check-store "$id" || exit $?
        apply --arg id "$id" --argjson x "$fields" --arg chg "$id closed as overtaken, not answered" --arg why "$(jq -r '.overtakenReason' <<<"$fields")" \
          "(.[\$k][]|select(.id==\$id)) |= (. + (\$x|{status:\"overtaken\",overtakenReason,overtakenBy,overtakenAt})) $log" ;;
  join) kit_fleet  # issue #925: the join lives in decisions.jsonl; the role check is in the CLI
        FLEET_DESK_GOAL=$f FLEET_GOAL_BIN=$v "$fb" decisions join "$@" ;;
  relayto) id=$(need_gid "$1") mode=$2; shift 2; rt=$(to_json "$@")
        mesh check-store "$id" || exit $?
        if row=$(mesh get "$id" 2>/dev/null) && jq -e '.laneCall' <<<"$row" >/dev/null; then
          echo "refused: $id uses the store's asker list. Same call from another lane: \`fleet decisions join $id <other id>\`; else ask ROUTE to route the existing call." >&2
          exit 4
        fi
        case $mode in add) expr='.relayTo=((.relayTo//[])+$rt|unique)';; set) expr='.relayTo=$rt';; *) echo "mode must be add|set"; exit 2;; esac
        apply --arg id "$id" --argjson rt "$rt" --arg chg "Relay targets for $id: $mode $*" --arg why "duplicate asker or stopped session" \
          "(.[\$k][]|select(.id==\$id)) |= ($expr) $log" ;;
  *) sed -n '2,35p' "$0"; exit 2 ;;
esac

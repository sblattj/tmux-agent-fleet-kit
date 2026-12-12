"""LIST_PANES: the list-panes branch of the tests' sh fakes of tmux, in lib/fleet_pane_owner.py's format (issue #388).

The pane of a live row is listed with the start command the launcher gives it (`bash <state>/launch/<NAME>.sh`); a
parked, done or archived row's pane is closed. With a "$0.panes" file exactly the ids in it are listed: as the pane of the row that records
it (a live row first, else a parked one), or as a plain shell (no start command) when none does; an empty file is a tmux that lists nothing."""

LIST_PANES = r"""
    pid=0; if [ -f "$0.panepid" ]; then pid=$(cat "$0.panepid"); fi
    all=0; if [ -f "$0.panes" ]; then all=1; fi
    own=$(jq -r --arg all "$all" --arg s "$FLEET_STATE" --arg p "$pid" '[to_entries[] | select(.value.pane)]
      | sort_by((.value.status // "live") == "live")[]
      | select($all == "1" or (.value.status // "live") == "live")
      | "\(.value.pane)\t0\t\($p)\t0\t\"bash \($s)/launch/\(.key).sh\""' \
      "$FLEET_STATE/roster.json" 2>/dev/null)
    if [ -f "$0.panes" ]; then
      while read -r id; do
        row=$(printf '%s\n' "$own" | awk -F '\t' -v id="$id" '$1 == id { r = $0 } END { print r }')
        if [ -n "$row" ]; then printf '%s\n' "$row"; else printf '%s\t0\t0\t0\t\n' "$id"; fi
      done < "$0.panes"
    elif [ -n "$own" ]; then printf '%s\n' "$own"; fi ;;"""

# SPLIT_JOINED: the head of a sh fake of tmux, right after its #! line. tmux runs commands joined by a lone ";"
# argument in order, and _read_screen (lib/fleet_mesh.py) reads the cursor and the screen that way, in one call
# (issue #637). This runs each joined command as its own call of the fake, with the same socket flags (-uL SOCK or -u),
# so each is logged and answered just as when they came in two calls; the first one that fails ends the run.
SPLIT_JOINED = r"""
for a in "$@"; do [ "$a" = ";" ] && sj=1; done
if [ -n "${sj:-}" ]; then
  if [ "$1" = "-uL" ]; then sp1=$1; sp2=$2; sp='"$sp1" "$sp2"'; shift 2; else sp1=$1; sp='"$sp1"'; shift; fi
  si=0
  while [ $# -gt 0 ]; do
    sc=""
    while [ $# -gt 0 ] && [ "$1" != ";" ]; do si=$((si + 1)); eval "sa$si=\$1"; sc="$sc \"\$sa$si\""; shift; done
    [ $# -gt 0 ] && shift
    eval "\"\$0\" $sp $sc" || exit $?
  done
  exit 0
fi
"""

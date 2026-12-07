# Per-lane lifecycle serialization for CLI moves. The guard passes its flock descriptor to the command;
# a reopen's nested launch shares it, and an interrupted manager cannot race an unfinished launch.
lane_lock_inherited() {
  case ${FLEET_LIFECYCLE_LOCK:-} in
    "$1":*) local fd=${FLEET_LIFECYCLE_LOCK##*:}
      python3 -c 'import os,sys; sys.exit(not os.path.samestat(os.fstat(int(sys.argv[1])), os.stat(sys.argv[2])))' \
        "$fd" "$STATE/move-locks/$1.lock" 2>/dev/null ;;
    *) return 1 ;;
  esac
}

lock_lane_command() {
  local lane=$1
  shift
  lane_lock_inherited "$lane" && return 0
  exec env FLEET_STATE="$STATE" python3 "$FLEET_MOVE_LIB/fleet_move.py" guard "$lane" "$@"
}

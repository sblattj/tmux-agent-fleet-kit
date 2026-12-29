# Issue #1209: a lane starts without the person's secret keys, but their startup files would load them again in every shell
# the lane opens. FLEET_SECRET_DROP holds the names (never values) this lane is not given; the fleet's startup files source
# this one and take those names out again. bash and zsh both read it, inside any script, so it prints nothing, sets no
# option and leaves no failing command behind.
# A variable that was in the environment before the first startup file ran was put there on purpose (KEY=x bash run.sh),
# since the lane itself has none: _fleet_secret_mark notes it, and it keeps the value it had.
_fleet_secret_mark() {
  if [ -n "${FLEET_SECRET_DROP:-}" ] && [ -z "${_fleet_secret_had:-}" ]; then
    _fleet_secret_had=" "
    for _fleet_k in $(printf '%s' "$FLEET_SECRET_DROP"); do
      case $_fleet_k in ''|[0-9]*|*[!A-Za-z0-9_]*) continue ;; esac
      if eval "[ -n \"\${$_fleet_k+x}\" ]"; then
        _fleet_secret_had="$_fleet_secret_had$_fleet_k "
        eval "_fleet_secret_v_$_fleet_k=\$$_fleet_k"
      fi
    done
    unset _fleet_k
  fi
}
_fleet_secret_drop() {
  if [ -n "${FLEET_SECRET_DROP:-}" ]; then
    for _fleet_k in $(printf '%s' "$FLEET_SECRET_DROP"); do
      case $_fleet_k in ''|[0-9]*|*[!A-Za-z0-9_]*) continue ;; esac
      case ${_fleet_secret_had:-} in
        *" $_fleet_k "*) eval "export $_fleet_k=\"\$_fleet_secret_v_$_fleet_k\"" 2>/dev/null || : ;;
        *) unset "$_fleet_k" 2>/dev/null || : ;;
      esac
    done
    unset _fleet_k
  fi
}

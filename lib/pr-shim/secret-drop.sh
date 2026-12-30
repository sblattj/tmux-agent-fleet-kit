# Issue #1209: a lane starts without the person's secret keys, but their startup files would load them again in every shell
# the lane opens. FLEET_SECRET_DROP holds the names (never values) this lane is not given; the fleet's startup files source
# this one and take those names out again. bash and zsh both read it, inside any script, so it prints nothing, leaves the
# options as they were and no failing command behind.
# A variable that was in the environment before the first startup file ran was put there on purpose (KEY=x bash run.sh),
# since the lane itself has none: _fleet_secret_mark notes it, and it keeps the value it had.
# The list is cut by hand, not by word splitting: a startup file may have changed IFS. A trace (bash -x) is off in here,
# since it would print the value of a key that was put there on purpose.
_fleet_secret_mark() {
  if [ -n "${FLEET_SECRET_DROP:-}" ] && [ -z "${_fleet_secret_had:-}" ]; then
    local _fleet_x= _fleet_k= _fleet_l=
    case $- in *x*) { set +x; } 2>/dev/null; _fleet_x=1 ;; *) _fleet_x= ;; esac
    _fleet_secret_had=" "
    _fleet_l="$FLEET_SECRET_DROP "
    while [ -n "$_fleet_l" ]; do
      _fleet_k=${_fleet_l%% *}; _fleet_l=${_fleet_l#* }
      case $_fleet_k in ''|[0-9]*|*[!A-Za-z0-9_]*) continue ;; esac
      if eval "[ -n \"\${$_fleet_k+x}\" ]"; then
        _fleet_secret_had="$_fleet_secret_had$_fleet_k "
        eval "_fleet_secret_v_$_fleet_k=\$$_fleet_k"
      fi
    done
    if [ -n "$_fleet_x" ]; then set -x; fi
  fi
}
_fleet_secret_drop() {
  if [ -n "${FLEET_SECRET_DROP:-}" ]; then
    local _fleet_x= _fleet_k= _fleet_l=
    case $- in *x*) { set +x; } 2>/dev/null; _fleet_x=1 ;; *) _fleet_x= ;; esac
    _fleet_l="$FLEET_SECRET_DROP "
    while [ -n "$_fleet_l" ]; do
      _fleet_k=${_fleet_l%% *}; _fleet_l=${_fleet_l#* }
      case $_fleet_k in ''|[0-9]*|*[!A-Za-z0-9_]*) continue ;; esac
      # zsh stops the whole function at a read-only variable; there it can be made writable again, in bash it can't
      if [ -n "${ZSH_VERSION:-}" ] && eval "[ -n \"\${$_fleet_k+x}\" ]"; then typeset -g +r "$_fleet_k" 2>/dev/null || :; fi
      case ${_fleet_secret_had:-} in
        *" $_fleet_k "*) eval "export $_fleet_k=\"\$_fleet_secret_v_$_fleet_k\"" 2>/dev/null || : ;;
        *) unset "$_fleet_k" 2>/dev/null || : ;;
      esac
    done
    if [ -n "$_fleet_x" ]; then set -x; fi
  fi
}

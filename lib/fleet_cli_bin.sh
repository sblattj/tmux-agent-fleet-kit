# lib/fleet_cli_bin.sh: resolve a lane CLI's binary (sourced by bin/fleet and bin/fleet-lifecycle; issue #125).
# fleet_cli_bin CLI -> prints the binary's path, exit 1 when none resolves. Order: FLEET_<CLI>_BIN (a name or a path),
# then PATH, then the standard per-user install dirs, so a shell without them on PATH (a non-interactive `ssh -T`)
# still finds the CLI: ~/.<cli>/bin (the official OpenCode installer's dir) and ~/.local/bin. A FLEET_<CLI>_BIN that
# names a path is used as given, never replaced by a fallback. A kit's lib/pr-shim is skipped: a desk has it first on PATH,
# and its codex and opencode are for sessions a lane starts by hand, not for the lane itself (issue #1127).
fleet_cli_bin() {
  local cli=$1 var name d hit path
  case $cli in
    claude) var=FLEET_CLAUDE_BIN; name=claude ;;
    codex) var=FLEET_CODEX_BIN; name=codex ;;
    opencode) var=FLEET_OPENCODE_BIN; name=opencode ;;
    kiro) var=FLEET_KIRO_BIN; name=kiro-cli ;;
    agy) var=FLEET_AGY_BIN; name=agy ;;
    *) return 1 ;;
  esac
  name=${!var:-$name}
  hit=$(command -v "$name" 2>/dev/null) && case $hit in
    */lib/pr-shim/*) ;;
    *) printf '%s\n' "$hit"; return 0 ;;
  esac
  case $name in */*) return 1 ;; esac
  if [ -n "$hit" ]; then
    local IFS=:
    path=
    for d in $PATH; do case ${d%/} in */lib/pr-shim) ;; *) path=${path:+$path:}$d ;; esac; done
    PATH=$path type -P "$name" 2>/dev/null && return 0
  fi
  for d in "$HOME/.$cli/bin" "$HOME/.local/bin"; do
    if [ -f "$d/$name" ] && [ -x "$d/$name" ]; then printf '%s\n' "$d/$name"; return 0; fi
  done
  return 1
}

# fleet_cli_binvar CLI -> the name a missing binary is reported under (FLEET_<CLI>_BIN, else the default name)
fleet_cli_binvar() {
  case $1 in
    claude) printf '%s' "${FLEET_CLAUDE_BIN:-claude}" ;;
    codex) printf '%s' "${FLEET_CODEX_BIN:-codex}" ;;
    opencode) printf '%s' "${FLEET_OPENCODE_BIN:-opencode}" ;;
    kiro) printf '%s' "${FLEET_KIRO_BIN:-kiro-cli}" ;;
    agy) printf '%s' "${FLEET_AGY_BIN:-agy}" ;;
  esac
}

# lib/fleet_cli_bin.sh: resolve a lane CLI's binary (sourced by bin/fleet and bin/fleet-lifecycle; issue #125).
# fleet_cli_bin CLI -> prints the binary's path, exit 1 when none resolves. Order: FLEET_<CLI>_BIN (a name or a path),
# then PATH, then the standard per-user install dirs, so a shell without them on PATH (a non-interactive `ssh -T`)
# still finds the CLI: ~/.<cli>/bin (the official OpenCode installer's dir) and ~/.local/bin. A FLEET_<CLI>_BIN that
# names a path is used as given, never replaced by a fallback.
fleet_cli_bin() {
  local cli=$1 var name d
  case $cli in
    claude) var=FLEET_CLAUDE_BIN; name=claude ;;
    codex) var=FLEET_CODEX_BIN; name=codex ;;
    opencode) var=FLEET_OPENCODE_BIN; name=opencode ;;
    kiro) var=FLEET_KIRO_BIN; name=kiro-cli ;;
    agy) var=FLEET_AGY_BIN; name=agy ;;
    *) return 1 ;;
  esac
  name=${!var:-$name}
  command -v "$name" 2>/dev/null && return 0
  case $name in */*) return 1 ;; esac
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

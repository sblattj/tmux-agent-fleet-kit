# lib/fleet_node_candidates.sh: where a node can be installed (sourced by bin/fleet-cdp-toolkit, issue #127, and
# bin/fleet and bin/fleet-desks, issue #473). FLEET_CDP_BREW_PREFIXES overrides the Homebrew prefixes (tests).
# newest-first version dirs (vX.Y.Z) under $1
newest() { [ -d "$1" ] && ls "$1" 2>/dev/null | grep -E '^v[0-9]+\.[0-9]+\.[0-9]+$' | sed 's/^v//' | sort -t. -k1,1nr -k2,2nr -k3,3nr | sed 's/^/v/'; }
# every node to try, in order, one path per line (may repeat; the picker skips repeats)
node_list() {
  local IFS=: d r v p
  for d in $PATH; do [ -x "${d:-.}/node" ] && echo "${d:-.}/node"; done
  IFS=$'\n'
  for r in ${FNM_DIR:-} "${XDG_DATA_HOME:-$HOME/.local/share}/fnm" "$HOME/Library/Application Support/fnm" "$HOME/.fnm"; do
    [ -n "$r" ] && [ -d "$r" ] || continue
    [ -x "$r/aliases/default/bin/node" ] && echo "$(cd -P "$r/aliases/default" && pwd -P)/bin/node"
    for v in $(newest "$r/node-versions"); do [ -x "$r/node-versions/$v/installation/bin/node" ] && echo "$r/node-versions/$v/installation/bin/node"; done
  done
  r=${NVM_DIR:-$HOME/.nvm}
  for v in $(newest "$r/versions/node"); do [ -x "$r/versions/node/$v/bin/node" ] && echo "$r/versions/node/$v/bin/node"; done
  IFS=' '
  for p in ${FLEET_CDP_BREW_PREFIXES:-/opt/homebrew /usr/local}; do
    [ -x "$p/bin/node" ] && echo "$p/bin/node"
    IFS=$'\n'
    for v in $(ls "$p/opt" 2>/dev/null | grep -E '^node@[0-9]+$' | sort -t@ -k2,2nr); do [ -x "$p/opt/$v/bin/node" ] && echo "$p/opt/$v/bin/node"; done
    IFS=' '
  done
}
# the same list without directories named node
node_candidates() {
  local c
  node_list | while IFS= read -r c; do
    [ ! -f "$c" ] || printf '%s\n' "$c"
  done
}
# fleet_node_find LIBDIR -> "login DIR" (the node the login shell finds), else "list DIR" (the first candidate), else "none".
# DIR goes on a PATH, which would split it at a colon; fleet-cdp-toolkit runs its pick by absolute path and can use one
fleet_node_find() {
  local d
  if d=$(python3 "$1/fleet_login_node.py" 2>/dev/null); then printf 'login %s\n' "$d"; return 0; fi
  d=$(node_candidates | grep -v : | head -1 || true)
  if [ -n "$d" ]; then printf 'list %s\n' "${d%/node}"; else echo none; fi
}

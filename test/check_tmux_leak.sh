#!/usr/bin/env bash
# check_tmux_leak.sh [--refuse] FILE...   (#305) run each test FILE (bash, or python3 -m unittest for .py) on its own private TMUX_TMPDIR, then prove that no
# tmux server it started is still alive. Every socket left in that dir with a live server is a leak: the check prints
#   FAIL FILE leaked tmux server SOCKET
# and then kills that server itself, by its exact socket path, so a red run never leaves anything behind.
#
# --refuse puts a stub `tmux` first on PATH that refuses every kill-server (as the fleet's tmux guard did to these
# tests before #285) and passes everything else through. A file then passes only if the refusal FAILS it loudly:
# a non-zero exit and a `LEAK tmux -L` line (from kill_own_tmux). A file that exits 0 there would leak silently.
#
# Exit 0 when every FILE passes. Not a test_* file on purpose: run_all.py does not pick it up; test_own_tmux_cleanup.sh
# drives it.
set -u
refuse=0
[ "${1:-}" = --refuse ] && { refuse=1; shift; }
[ $# -gt 0 ] || { echo "usage: $0 [--refuse] FILE..." >&2; exit 2; }
real=$(command -v tmux) || { echo "FAIL no tmux on PATH" >&2; exit 2; }
fails=0
for f in "$@"; do
  # Short dir: a unix socket path must stay under ~104 bytes on macOS.
  d=$(mktemp -d /tmp/otl.XXXXXX) || exit 2
  mkdir -p "$d/stub"
  if [ "$refuse" = 1 ]; then
    cat > "$d/stub/tmux" <<EOF
#!/usr/bin/env bash
for a in "\$@"; do
  if [ "\$a" = kill-server ]; then echo "check_tmux_leak stub: kill-server refused" >&2; exit 1; fi
done
exec "$real" "\$@"
EOF
    chmod +x "$d/stub/tmux"
    path="$d/stub:$PATH"
  else
    path=$PATH
  fi
  case $f in
    *.py) out=$(cd "$(dirname "$f")/.." && env TMUX_TMPDIR="$d" PATH="$path" python3 -m unittest "test/${f##*/}" 2>&1); rc=$? ;;
    *) out=$(env TMUX_TMPDIR="$d" PATH="$path" bash "$f" 2>&1); rc=$? ;;
  esac
  leaked=""
  for sock in "$d"/tmux-*/*; do
    [ -S "$sock" ] || continue
    if "$real" -S "$sock" list-sessions >/dev/null 2>&1; then
      leaked="$leaked ${sock##*/}"
      "$real" -S "$sock" kill-server >/dev/null 2>&1
      i=0
      while "$real" -S "$sock" list-sessions >/dev/null 2>&1 && [ "$i" -lt 50 ]; do sleep 0.1; i=$((i + 1)); done
      "$real" -S "$sock" list-sessions >/dev/null 2>&1 && echo "FAIL $f could not kill leaked $sock" >&2
    fi
  done
  if [ "$refuse" = 0 ]; then
    if [ -n "$leaked" ]; then echo "FAIL $f leaked tmux server(s):$leaked (rc=$rc)"; fails=$((fails + 1))
    elif [ "$rc" != 0 ]; then echo "FAIL $f exited $rc"; printf '%s\n' "$out" | grep -E '^(FAIL|LEAK)' | sed 's/^/    /'; fails=$((fails + 1))
    else echo "PASS $f left no tmux server"; fi
  else
    if [ "$rc" != 0 ] && printf '%s\n' "$out" | grep -q 'LEAK tmux -L '; then
      echo "PASS $f fails loudly when its kill-server is refused (rc=$rc)"
    else
      echo "FAIL $f passed silently with its kill-server refused (rc=$rc, leaked:${leaked:- none})"; fails=$((fails + 1))
    fi
  fi
  rm -rf "${d:?}"
done
exit $(( fails > 0 ))

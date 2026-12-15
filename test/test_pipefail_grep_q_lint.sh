#!/usr/bin/env bash
# Issue #568: under `set -o pipefail`, `printf '%s\n' "$x" | grep -q PAT` is false now and then even when $x matches.
# bash's printf writes one line per write(); grep -q exits at the first match, the next write gets SIGPIPE, printf
# exits 141 and pipefail makes the pipeline fail. The launcher then missed `Authentication required` in an agy ACP
# host.log and filed no AUTH ask. Feed grep -q a here-string instead. Static check over every pipefail script in
# bin/, lib/ and install/, with controls that the pattern is caught and the here-string form is not. Exit 1 on any FAIL.
set -u
HERE=$(cd "$(dirname "$0")" && pwd -P)
ROOT=$(cd "$HERE/.." && pwd -P)
T=$(mktemp -d "${TMPDIR:-/tmp}/pfgrepq.XXXXXX")
trap 'rm -rf "${T:?}"' EXIT
FAILS=0
t() { local label=$1; shift
  if "$@" >/dev/null 2>&1; then echo "PASS $label"; else echo "FAIL $label"; FAILS=$((FAILS+1)); fi; }

cat > "$T/lint.py" <<'PY'
import re, sys
pat = re.compile(r"printf\s+'%s(\\n)?'[^|\n]*\|\s*grep\s+-[A-Za-z]*q")
bad = []
for f in sys.argv[1:]:
    try:
        s = open(f, encoding="utf-8", errors="replace").read()
    except (IsADirectoryError, FileNotFoundError):
        continue
    if not re.search(r"^\s*set -[a-z]*o pipefail|^\s*set -o pipefail|^\s*set -euo pipefail", s, re.M):
        continue
    for n, line in enumerate(s.splitlines(), 1):
        if line.lstrip().startswith("#"):
            continue
        if pat.search(line):
            bad.append("%s:%d: %s" % (f, n, line.strip()[:120]))
print("\n".join(bad))
sys.exit(1 if bad else 0)
PY

# controls: the pattern under pipefail is caught; the here-string form and a script without pipefail are not
printf '%s\n' '#!/usr/bin/env bash' 'set -euo pipefail' 'if printf '"'"'%s\n'"'"' "$x" | grep -qi foo; then :; fi' > "$T/bad.sh"
printf '%s\n' '#!/usr/bin/env bash' 'set -euo pipefail' 'if grep -qi foo <<< "$x"; then :; fi' > "$T/good.sh"
printf '%s\n' '#!/usr/bin/env bash' 'set -eu' 'if printf '"'"'%s\n'"'"' "$x" | grep -qi foo; then :; fi' > "$T/nopf.sh"
t "control: printf | grep -q under pipefail is caught" bash -c '! python3 -I "$1" "$2"' _ "$T/lint.py" "$T/bad.sh"
t "control: the here-string form passes" python3 -I "$T/lint.py" "$T/good.sh"
t "control: a script without pipefail is not flagged" python3 -I "$T/lint.py" "$T/nopf.sh"

# the race itself: the pipe form can miss, the here-string form never does (the pipe side is shown, not asserted)
x=$(printf 'line one\nAuthentication required\nline three\nline four')
miss=0
for _ in $(seq 1 200); do
  bash -c 'set -o pipefail; grep -qi "Authentication required" <<< "$1"' _ "$x" || miss=$((miss+1))
done
t "here-string grep -q never misses a match under pipefail (0/200 misses, got $miss)" test "$miss" -eq 0

files=$(grep -rlE 'pipefail' "$ROOT/bin" "$ROOT/lib" "$ROOT/install" 2>/dev/null)
n=$(printf '%s\n' $files | grep -c .)
t "found the pipefail scripts (at least 5)" test "$n" -ge 5
out=$(python3 -I "$T/lint.py" $files); rc=$?
[ "$rc" -eq 0 ] || printf '%s\n' "$out" | sed 's/^/    /'
t "no printf | grep -q under pipefail in bin/, lib/, install/" test "$rc" -eq 0

[ "$FAILS" -eq 0 ] && echo "ALL PASS" || { echo "$FAILS FAIL"; exit 1; }

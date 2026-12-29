#!/usr/bin/env bash
# test_privacy.sh: the repo must carry no personal data. Any hit = FAIL, exit 1.
# In a git checkout it scans what can be committed: tracked files plus untracked files git does not
# ignore (git ls-files -co --exclude-standard), so a gitignored local cache never fails it (#795).
# With no .git at ROOT (an exported tree) it walks every file but .git, node_modules, dist and target.
# FLEET_PRIVACY_TERMS: pipe-separated extra terms (person names, account handles, hostnames, private
# tool names, machine-specific ports), default empty. Keep that list outside the repo. A term under 3 chars
# fails as FLEET_PRIVACY_TERMS term #N and is never scanned (#829).
# Local term list file (#769): FLEET_PRIVACY_LIST, else SCRUB_BLOCKLIST, else ~/.config/scrub/blocklist.txt
# when it exists. One entry per line: '# comment', 're:<regex>' (case-insensitive), a bare literal
# (word-bounded at a word char), 'allow:<regex>' (a hit inside an allow match is not a hit).
# An entry that can match fewer than 3 chars fails the test as 'SHORT list line N' and is never scanned with (#829).
# A hit prints file:line and the list's line number, never the term, so a log never quotes the list.
set -u
ROOT=$(cd "$(dirname "$0")/.." && pwd -P)
self=test/test_privacy.sh
fails=0
emdash=$(printf '\342\200\224')

# the files to scan, NUL-separated, './'-prefixed, regular files only (no symlinks), this test left out
flist=$(mktemp)
trap 'rm -f "$flist"' EXIT
python3 -I - "$ROOT" "$self" > "$flist" <<'FILELIST'
import os, subprocess, sys
root, self_rel = sys.argv[1], sys.argv[2]
try:
    top = subprocess.run(["git", "-C", root, "rev-parse", "--show-toplevel"], capture_output=True, text=True).stdout.strip()
except OSError:
    top = ""
if top and os.path.realpath(top) == os.path.realpath(root):
    out = subprocess.run(["git", "-C", root, "ls-files", "-co", "--exclude-standard", "-z"], capture_output=True, check=True).stdout
    rels = sorted(set(x.decode("utf-8", "surrogateescape") for x in out.split(b"\0") if x))
else:
    skip = {".git", "node_modules", "dist", "target"}
    rels = []
    for d, dirs, files in os.walk(root):
        dirs[:] = sorted(x for x in dirs if x not in skip)
        rels += [os.path.relpath(os.path.join(d, f), root) for f in sorted(files) if f != ".git"]
for rel in rels:
    full = os.path.join(root, rel)
    if rel == self_rel or os.path.islink(full) or not os.path.isfile(full):
        continue
    sys.stdout.buffer.write(b"./" + rel.encode("utf-8", "surrogateescape") + b"\0")
FILELIST

scan() { # label, fixed-string pattern (case-insensitive when $3 = i or q; q prints file:line only, never the line)
  local label=$1 pat=$2 ci=${3:-} hits flags=-HInF
  [ "$ci" = i ] || [ "$ci" = q ] && flags=-HInFi
  hits=$( [ -s "$flist" ] && cd "$ROOT" && xargs -0 grep $flags -e "$pat" -- < "$flist" 2>/dev/null || true)
  [ "$ci" = q ] && [ -n "$hits" ] && hits=$(printf '%s\n' "$hits" | cut -d: -f1,2)
  if [ -n "$hits" ]; then
    printf 'FAIL privacy: %s\n' "$label"
    printf '%s\n' "$hits" | sed 's/^/    /'
    fails=$((fails + 1))
  else
    printf 'PASS privacy: no %s\n' "$label"
  fi
}

scan "/Users/ paths" "/Users/"
scan "@gmail" "@gmail" i
scan "em dash (U+2014)" "$emdash"

terms=${FLEET_PRIVACY_TERMS:-}
if [ -n "$terms" ]; then
  old=$IFS; IFS='|'; ti=0
  for t in $terms; do  # the label is the term's index: a log never quotes the private list (#769)
    ti=$((ti + 1))
    [ -n "$t" ] || continue
    tlen=$(printf '%s' "$t" | python3 -Ic 'import sys; print(len(sys.stdin.buffer.read().decode("utf-8", "replace")))')
    if [ "$tlen" -lt 3 ]; then  # too short to mean anything: refused like a SHORT list line, never scanned (#829)
      printf 'FAIL privacy: FLEET_PRIVACY_TERMS term #%s can match fewer than 3 chars\n' "$ti"; fails=$((fails + 1))
      continue
    fi
    scan "FLEET_PRIVACY_TERMS term #$ti" "$t" q
  done
  IFS=$old
else
  echo "SKIPPED privacy: FLEET_PRIVACY_TERMS is not set, so NO NAME WAS LOOKED FOR (issue #1209)"
fi

list=${FLEET_PRIVACY_LIST:-${SCRUB_BLOCKLIST:-}}
if [ -z "$list" ] && [ -f "${HOME:-/nonexistent}/.config/scrub/blocklist.txt" ]; then
  list=$HOME/.config/scrub/blocklist.txt
fi
if [ -z "$list" ]; then
  echo "SKIPPED privacy: no local term list, so NO LIST ENTRY WAS LOOKED FOR (issue #1209)"
elif [ ! -r "$list" ]; then
  printf 'FAIL privacy: local term list %s is not readable\n' "$list"; fails=$((fails + 1))
else
  lout=$(python3 -I - "$ROOT" "$list" "$flist" <<'LISTSCAN'
import os, re, sys
try:
    import re._parser as sre_parse
except ImportError:  # Python < 3.11
    import sre_parse
MIN_WIDTH = 3  # an entry that can match fewer chars is refused, as scrub-check does (#829)
root, lpath, flist = sys.argv[1], sys.argv[2], sys.argv[3]
terms, allows, bad, short = [], [], [], []
for n, raw in enumerate(open(lpath, encoding="utf-8", errors="replace").read().splitlines(), 1):
    line = raw.strip()
    if not line or line.startswith("#"):
        continue
    try:
        if line.startswith("allow:"):
            allows.append(re.compile(line[6:].strip(), re.I)); continue
        if line.startswith("re:"):
            pat = line[3:].strip()
        else:
            lb = r"\b" if (line[0].isalnum() or line[0] == "_") else ""
            rb = r"\b" if (line[-1].isalnum() or line[-1] == "_") else ""
            pat = lb + re.escape(line) + rb
        rx = re.compile(pat, re.I)
        if sre_parse.parse(pat).getwidth()[0] < MIN_WIDTH:
            short.append(n)  # never scanned with, and only its line number is printed
        else:
            terms.append((n, rx))
    except re.error:
        bad.append(n)
hits = []
for entry in open(flist, "rb").read().split(b"\0"):
    if not entry:
        continue
    rel = entry.decode("utf-8", "surrogateescape")[2:]
    try:
        data = open(os.path.join(root, rel), "rb").read()
    except OSError:
        continue
    if b"\0" in data[:8192]:
        continue
    for ln, text in enumerate(data.decode("utf-8", "replace").splitlines(), 1):
        spans = [m.span() for a in allows for m in a.finditer(text)]
        for n, rx in terms:
            if any(not any(s <= m.start() and m.end() <= e for s, e in spans) for m in rx.finditer(text)):
                hits.append(f"./{rel}:{ln} (list line {n})")
for n in bad:
    print(f"BAD list line {n}: not a valid regex")
for n in short:
    print(f"SHORT list line {n}: can match fewer than {MIN_WIDTH} chars")
for h in hits:
    print(h)
print(f"SUMMARY {len(terms)} {len(allows)} {len(hits)} {len(bad)} {len(short)}")
LISTSCAN
)
  set -- $(printf '%s\n' "$lout" | sed -n 's/^SUMMARY //p')
  nterms=${1:-0} nallow=${2:-0} nhits=${3:-x} nbad=${4:-0} nshort=${5:-0}
  if [ "$nhits" = x ]; then
    printf 'FAIL privacy: local term list scan did not run\n'; fails=$((fails + 1))
  elif [ "$nhits" -gt 0 ] || [ "$nbad" -gt 0 ] || [ "$nshort" -gt 0 ]; then
    printf 'FAIL privacy: local term list (%s terms, %s allow): %s hit(s), %s bad line(s), %s short line(s)\n' \
      "$nterms" "$nallow" "$nhits" "$nbad" "$nshort"
    printf '%s\n' "$lout" | grep -v '^SUMMARY ' | sed 's/^/    /'
    fails=$((fails + 1))
  else
    printf 'PASS privacy: local term list (%s terms, %s allow), no hits\n' "$nterms" "$nallow"
  fi
fi

# a literal credential in watch.json is refused by `fleet watch check` (control: a reference passes)
wtmp=$(mktemp -d)
printf '{"sources":[{"name":"x","kind":"command","argv":["true"],"auth":{"type":"bearer","token":"literal-value-1"}}]}' > "$wtmp/watch.json"
if FLEET_STATE=$wtmp "$ROOT/bin/fleet" watch check >/dev/null 2>&1; then
  printf 'FAIL privacy: fleet watch check accepted a literal token\n'; fails=$((fails + 1))
else
  printf 'PASS privacy: fleet watch check refuses a literal token\n'
fi
printf '{"sources":[{"name":"x","kind":"command","argv":["true"],"auth":{"type":"bearer","token":"env:X_TOKEN"}}]}' > "$wtmp/watch.json"
if FLEET_STATE=$wtmp "$ROOT/bin/fleet" watch check >/dev/null 2>&1; then
  printf 'PASS privacy: fleet watch check takes a reference (control)\n'
else
  printf 'FAIL privacy: fleet watch check refused a reference\n'; fails=$((fails + 1))
fi
rm -rf "$wtmp"

echo "---"
if [ $fails -gt 0 ]; then echo "FAIL test_privacy.sh: $fails category(ies) with hits"; exit 1; fi
echo "PASS test_privacy.sh: no hits"

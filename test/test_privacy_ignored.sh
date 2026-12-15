#!/usr/bin/env bash
# test_privacy_ignored.sh: test_privacy.sh scans what git can commit, never a gitignored file (#795).
# A copy of the working tree gets a fake local list term and a fake FLEET_PRIVACY_TERMS term planted
# in a gitignored cache file (must PASS), an untracked file and a tracked file (must FAIL with
# file:line), then the same tree with no .git (the walk scans the ignored file again: FAIL).
# The planted terms are built at runtime, so their literal text is never in the repo.
set -u
ROOT=$(cd "$(dirname "$0")/.." && pwd -P)
T=$(mktemp -d)
trap 'rm -rf "${T:?}"' EXIT
fails=0
check() { # label, condition result (0 = pass)
  if [ "$2" -eq 0 ]; then printf 'PASS %s\n' "$1"; else printf 'FAIL %s\n' "$1"; fails=$((fails + 1)); fi
}

lterm="zorb""laxquent795"
eterm="quux""flimmer795"
tree=$T/tree
mkdir -p "$tree" "$T/home"
(cd "$ROOT" && git ls-files -co --exclude-standard -z | tar --null -T - -cf -) | tar -xf - -C "$tree"
printf '# fake list\n%s\n' "$lterm" > "$T/list.txt"

run() { # prints the test output to $T/out, returns its exit code
  (cd "$tree" && env -i PATH="$PATH" HOME="$T/home" GIT_CONFIG_NOSYSTEM=1 GIT_CONFIG_GLOBAL=/dev/null \
    FLEET_PRIVACY_LIST="$T/list.txt" FLEET_PRIVACY_TERMS="$eterm" bash test/test_privacy.sh) > "$T/out" 2>&1
}
leaks() { grep -ciE "$lterm|$eterm" "$T/out"; }

(cd "$tree" && GIT_CONFIG_NOSYSTEM=1 GIT_CONFIG_GLOBAL=/dev/null git init -q && git add .) || { echo "FAIL setup: git init"; exit 1; }
run; rc=$?
check "copied tree is clean before any plant (rc=$rc)" "$rc"

# 1. gitignored cache file: not scanned
mkdir -p "$tree/deploy-795/.wrangler/cache"
printf '.wrangler/\n' > "$tree/deploy-795/.gitignore"
printf '{\n  "account": "%s %s"\n}\n' "$lterm" "$eterm" > "$tree/deploy-795/.wrangler/cache/acct.json"
run; rc=$?
check "a plant in a gitignored file passes (rc=$rc)" "$rc"

# 2. untracked, not ignored: scanned, file:line only
printf 'line one\nsee %s and %s\n' "$lterm" "$eterm" > "$tree/notes-795.md"
run; rc=$?
[ "$rc" -eq 1 ]; check "an untracked plant fails (rc=$rc)" $?
grep -qF './notes-795.md:2 (list line 2)' "$T/out"; check "the list hit prints file:line and the list line" $?
grep -qF 'FLEET_PRIVACY_TERMS term #1' "$T/out" && grep -qE '^    \./notes-795\.md:2$' "$T/out"; check "the env term hit is masked and prints file:line" $?
grep -q 'acct.json' "$T/out"; [ $? -ne 0 ]; check "the ignored file is still not scanned" $?
n=$(leaks); [ "$n" -eq 0 ]; check "no planted term in the output ($n)" $?

# 3. tracked: scanned
(cd "$tree" && GIT_CONFIG_NOSYSTEM=1 GIT_CONFIG_GLOBAL=/dev/null git add notes-795.md)
run; rc=$?
[ "$rc" -eq 1 ] && grep -qF './notes-795.md:2 (list line 2)' "$T/out"; check "a tracked plant fails (rc=$rc)" $?

# 4. no .git (an exported tree): the walk scans the ignored file again
rm -f "$tree/notes-795.md"
rm -rf "${tree:?}/.git"
run; rc=$?
[ "$rc" -eq 1 ] && grep -qF './deploy-795/.wrangler/cache/acct.json:2 (list line 2)' "$T/out"; check "with no .git the ignored file is scanned (rc=$rc)" $?
n=$(leaks); [ "$n" -eq 0 ]; check "no planted term in the no-.git output ($n)" $?

echo "---"
if [ $fails -gt 0 ]; then echo "FAIL test_privacy_ignored.sh: $fails"; exit 1; fi
echo "PASS test_privacy_ignored.sh"

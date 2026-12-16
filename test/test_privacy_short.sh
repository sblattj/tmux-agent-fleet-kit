#!/usr/bin/env bash
# test_privacy_short.sh: test_privacy.sh refuses a local list entry that can match fewer than 3 chars (#829).
# A decoy list with a 1-char literal, a 2-char literal and a regex whose shortest match is 2 chars must FAIL
# with one 'SHORT list line N' per entry, never print the entry, and never scan with it. A decoy list whose
# entries can only match 3 chars or more must still PASS (control). The decoys are built at runtime, so their
# literal text is never in the repo, and no real list is read (HOME and every list variable are fakes).
# FLEET_PRIVACY_TERMS gets the same rule: a term under 3 chars fails by its index, never printed or scanned.
set -u
ROOT=$(cd "$(dirname "$0")/.." && pwd -P)
T=$(mktemp -d)
trap 'rm -rf "${T:?}"' EXIT
fails=0
check() { # label, condition result (0 = pass)
  if [ "$2" -eq 0 ]; then printf 'PASS %s\n' "$1"; else printf 'FAIL %s\n' "$1"; fails=$((fails + 1)); fi
}
mkdir -p "$T/home"

one=$(printf '\320\226')      # a 1-char literal (U+0416), no word bounds
two="q""z"                    # a 2-char literal, word-bounded
rx2="k8""v?"                  # re: shortest match is 2 chars
long="zorb""quent829"         # controls: shortest match 3 or more
rx3="w8""?x7"

run() { # list file [FLEET_PRIVACY_TERMS] -> output in $T/out, returns the test's exit code
  (cd "$ROOT" && env -i PATH="$PATH" HOME="$T/home" GIT_CONFIG_NOSYSTEM=1 GIT_CONFIG_GLOBAL=/dev/null \
    FLEET_PRIVACY_LIST="$1" FLEET_PRIVACY_TERMS="${2:-}" bash test/test_privacy.sh) > "$T/out" 2>&1
}

# 1. short entries: refused by line number, entry never printed, never used to scan
printf '# decoy list\n%s\n%s\nre:%s\n%s\n' "$one" "$two" "$rx2" "$long" > "$T/short.txt"
run "$T/short.txt"; rc=$?; cp "$T/out" "$T/out.short"
[ "$rc" -eq 1 ]; check "a list with short entries fails (rc=$rc)" $?
for n in 2 3 4; do
  grep -qF "SHORT list line $n: can match fewer than 3 chars" "$T/out"; check "list line $n is refused as SHORT" $?
  grep -qF "(list line $n)" "$T/out"; [ $? -ne 0 ]; check "list line $n is not used to scan" $?
done
grep -qF "SHORT list line 5" "$T/out"; [ $? -ne 0 ]; check "the 3+ char entry on line 5 is not refused" $?
grep -qE '^FAIL privacy: local term list \(1 terms, 0 allow\): 0 hit\(s\), 0 bad line\(s\), 3 short line\(s\)$' "$T/out"
check "the summary counts 1 term and 3 short lines" $?
n=$(( $(grep -cE "$one|k8v" "$T/out") + $(grep -ciw "$two" "$T/out") )); [ "$n" -eq 0 ]; check "no short entry in the output ($n)" $?

# 2. control: entries that can only match 3+ chars pass
printf '# decoy list\n%s\nre:%s\n' "$long" "$rx3" > "$T/ok.txt"
run "$T/ok.txt"; rc=$?
check "a list with only 3+ char entries passes (rc=$rc)" "$rc"
grep -qF 'SHORT list line' "$T/out"; [ $? -ne 0 ]; check "the control prints no SHORT line" $?

# 3. FLEET_PRIVACY_TERMS: a 1-char and a 2-char term fail by index, a 3+ char term is scanned as before
run "$T/ok.txt" "$one|$two|$long"; rc=$?; cp "$T/out" "$T/out.terms"
[ "$rc" -eq 1 ]; check "short FLEET_PRIVACY_TERMS terms fail (rc=$rc)" $?
for n in 1 2; do
  grep -qF "FAIL privacy: FLEET_PRIVACY_TERMS term #$n can match fewer than 3 chars" "$T/out"; check "term #$n is refused as short" $?
  grep -qF "term #$n" "$T/out" && ! grep -qF "FAIL privacy: FLEET_PRIVACY_TERMS term #$n can match" "$T/out"; [ $? -ne 0 ]
  check "term #$n is not scanned" $?
done
grep -qF "PASS privacy: no FLEET_PRIVACY_TERMS term #3" "$T/out"; check "term #3 is scanned and passes" $?
n=$(( $(grep -c "$one" "$T/out") + $(grep -ciw "$two" "$T/out") )); [ "$n" -eq 0 ]; check "no short term in the output ($n)" $?
run "$T/ok.txt" "$long"; rc=$?
check "a 3+ char FLEET_PRIVACY_TERMS term passes (control, rc=$rc)" "$rc"

echo "---"
if [ $fails -gt 0 ]; then cat "$T/out.short" "$T/out.terms" "$T/out" | grep -v '^PASS' | sed 's/^/    /'; echo "FAIL test_privacy_short.sh: $fails"; exit 1; fi
echo "PASS test_privacy_short.sh"

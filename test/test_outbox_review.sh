#!/usr/bin/env bash
# Issue #151, part 4 of 5: the review-regression script, run beside the crash script (test_outbox_regress.sh).
# Exit 1 on any FAIL.
. "$(dirname "$0")/outbox_common.sh"

python3 "$HERE/outbox_review_regressions.py" "$FLEET" || FAILS=$((FAILS+1))

echo
if [ "$FAILS" = 0 ]; then echo "ALL PASS"; exit 0; else echo "$FAILS FAILED"; exit 1; fi

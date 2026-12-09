#!/usr/bin/env bash
# Issue #151, part 5 of 6: the other half of the review-regression script (tests dealt by known time); the first half
# is test_outbox_review.sh.
# Exit 1 on any FAIL.
. "$(dirname "$0")/outbox_common.sh"

OUTBOX_REVIEW_PART=2/2 python3 "$HERE/outbox_review_regressions.py" "$FLEET" || FAILS=$((FAILS+1))

echo
if [ "$FAILS" = 0 ]; then echo "ALL PASS"; exit 0; else echo "$FAILS FAILED"; exit 1; fi

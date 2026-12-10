#!/usr/bin/env bash
# Issue #151, part 4 of 6: half of the review-regression script (tests dealt by known time), run beside the
# crash script (test_outbox_regress.sh) and the other half (test_outbox_review_second.sh).
# Exit 1 on any FAIL.
. "$(dirname "$0")/outbox_common.sh"

OUTBOX_REVIEW_PART=1/2 python3 "$HERE/outbox_review_regressions.py" "$FLEET" || FAILS=$((FAILS+1))

echo
if [ "$FAILS" = 0 ]; then echo "ALL PASS"; exit 0; else echo "$FAILS FAILED"; exit 1; fi

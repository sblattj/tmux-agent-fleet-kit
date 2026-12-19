#!/usr/bin/env bash
# test_learn_focus.sh: focus the quiz (issue #106) on temp FLEET_STATEs. One PASS/FAIL line per assertion; every
# positive check has a control. due/quiz/export take --tag/--lid/--cid (AND across kinds, OR within one),
# --include-not-due serves focused cards early (teach-first still holds), and bump/add --priority order rows inside
# their stack until --until passes.
set -u
ROOT=$(cd "$(dirname "$0")/.." && pwd -P)
FL=$ROOT/bin/fleet-learn
tmp=$(mktemp -d "${TMPDIR:-/tmp}/fleet-test-focus.XXXXXX" | sed "s#//#/#g")
tmp=$(cd "$tmp" && pwd -P)
trap 'rm -rf "$tmp"' EXIT
unset FLEET_ROLE FLEET_LEARN_NOW
fails=0

pass() { printf 'PASS %s\n' "$1"; }
fail() { printf 'FAIL %s\n' "$1"; fails=$((fails + 1)); }
expect() { local label=$1; shift; if "$@" >/dev/null 2>&1; then pass "$label"; else fail "$label"; fi; }
contains() { case $1 in *"$2"*) return 0 ;; *) return 1 ;; esac; }
has() { if contains "$2" "$3"; then pass "$1"; else fail "$1 (missing: $3; got: $2)"; fi; }
hasnt() { if contains "$2" "$3"; then fail "$1 (unexpected: $3)"; else pass "$1"; fi; }
rc_is() { if [ "$2" -eq "$3" ]; then pass "$1"; else fail "$1 (rc=$2, want $3)"; fi; }
eq() { if [ "$2" = "$3" ]; then pass "$1"; else fail "$1 (got: '$2', want: '$3')"; fi; }
new_state() { mkdir -p "$1/learn" && printf '%s\n' '{"scheduler":"fixed","cardFormats":["recall","source","choice"],"firstDueHours":0,"cardLevel":"detail","newPerDay":1000}' > "$1/learn/learn.json"; }
at() { local st=$1 now=$2; shift 2; FLEET_STATE=$st FLEET_LEARN_NOW=$now "$FL" "$@"; }
# the lids of `due --json` in serve order, each once; extra args go to due
due_lids() { local st=$1 now=$2; shift 2; FLEET_STATE=$st FLEET_LEARN_NOW=$now "$FL" due --json "$@" | python3 -I -c 'import json,sys
out=[]
for c in json.load(sys.stdin):
    if c["lid"] not in out: out.append(c["lid"])
print(" ".join(out))'; }
due_cids() { local st=$1 now=$2; shift 2; FLEET_STATE=$st FLEET_LEARN_NOW=$now "$FL" due --json "$@" | python3 -I -c 'import json,sys; print(" ".join(c["cid"] for c in json.load(sys.stdin)))'; }
seen_all() { local st=$1 now=$2 i o; for i in 1 2 3 4 5 6 7 8 9 10; do
  o=$(at "$st" "$now" lesson 2>&1); contains "$o" "no new lessons" && return 0; done; return 1; }
cid_of() { jq -r "select(.lid==\"$2\" and .format==\"$3\")|.cid" "$1/learn/cards.jsonl"; }
review_lids() { jq -r '.lid' "$1/learn/reviews.jsonl" 2>/dev/null | sort -u | tr '\n' ' ' | sed 's/ $//'; }

T0=2026-01-01T00:00:00Z

# ================================================================ help
out=$("$FL" -h 2>&1)
has "-h lists fleet learn bump" "$out" "fleet learn bump <lid> --priority N [--until ISO]"
has "-h lists due --tag/--lid/--cid/--include-not-due" "$out" "fleet learn due [--topic T] [--tag T ...] [--lid L ...] [--cid C ...] [--include-not-due]"
has "-h lists quiz focus flags" "$out" "fleet learn quiz [--topic T] [--tag T ...] [--lid L ...] [--cid C ...] [--include-not-due]"
has "-h lists export focus flags" "$out" "fleet learn export [--to DIR] [--topic T] [--tag T ...]"
has "-h lists add --priority" "$out" "[--priority N]"

# ================================================================ filters: --tag, --lid, --cid, with --topic
# L1 demo+prep, L2 demo+other, L3 widget+prep, L4 widget (no tag), L5..L8 more due cards on topic bulk
S1=$tmp/s1; new_state "$S1"
at "$S1" 2026-01-01T00:00:01Z add --kind decision --origin fleet --source manual:a1 --topic demo --tag prep --quote "demo fact one holds for every upload" --teach >/dev/null
at "$S1" 2026-01-01T00:00:02Z add --kind decision --origin fleet --source manual:a2 --topic demo --tag other --quote "demo fact two holds for every upload" --teach >/dev/null
at "$S1" 2026-01-01T00:00:03Z add --kind decision --origin fleet --source manual:a3 --topic widget --tag prep --tag Other2 --quote "widget fact three holds for every upload" --teach >/dev/null
at "$S1" 2026-01-01T00:00:04Z add --kind decision --origin fleet --source manual:a4 --topic widget --quote "widget fact four holds for every upload" --teach >/dev/null
for i in 5 6 7 8; do at "$S1" 2026-01-01T00:00:0${i}Z add --kind decision --origin fleet --source manual:b$i --topic bulk --quote "bulk fact $i holds for every upload" --teach >/dev/null; done
seen_all "$S1" "$T0"
N=2026-01-01T06:00:00Z
eq "  control: unfocused due serves every row" "$(due_lids "$S1" "$N")" "L1 L2 L3 L4 L5 L6 L7 L8"
eq "due --tag prep serves only rows tagged prep" "$(due_lids "$S1" "$N" --tag prep)" "L1 L3"
eq "due --tag is case-insensitive" "$(due_lids "$S1" "$N" --tag PREP)" "L1 L3"
eq "due --tag prep --tag other: OR within a kind" "$(due_lids "$S1" "$N" --tag prep --tag other)" "L1 L2 L3"
eq "due --tag prep --topic demo: AND across kinds" "$(due_lids "$S1" "$N" --tag prep --topic demo)" "L1"
eq "due --tag nope serves nothing" "$(due_lids "$S1" "$N" --tag nope)" ""
eq "due --lid L2 serves only L2" "$(due_lids "$S1" "$N" --lid L2)" "L2"
eq "due --lid L2 --lid L4: OR within a kind" "$(due_lids "$S1" "$N" --lid L2 --lid L4)" "L2 L4"
eq "due --lid L1-L3 takes a range" "$(due_lids "$S1" "$N" --lid L1-L3)" "L1 L2 L3"
eq "due --lid L1-L3 --tag prep: AND across kinds" "$(due_lids "$S1" "$N" --lid L1-L3 --tag prep --tag nope)" "L1 L3"
c2r=$(cid_of "$S1" L2 recall); c4s=$(cid_of "$S1" L4 source); c1r=$(cid_of "$S1" L1 recall)
eq "due --cid serves only that card" "$(due_cids "$S1" "$N" --cid "$c2r")" "$c2r"
eq "due --cid A --cid B: OR within a kind" "$(due_cids "$S1" "$N" --cid "$c2r" --cid "$c4s")" "$c2r $c4s"
eq "due --cid of an L1 card --tag other: AND across kinds, nothing" "$(due_cids "$S1" "$N" --cid "$c1r" --tag other)" ""
out=$(at "$S1" "$N" due --cid X1 2>&1); rc=$?
rc_is "  control: a bad card id is refused (exit 1)" $rc 1
out=$(at "$S1" "$N" due --tag prep 2>&1)
has "due text output counts the focused cards" "$out" "4 due"

# ---- quiz --tag X serves only cards of rows tagged X, even with many other due cards
S1q=$tmp/s1q; cp -R "$S1" "$S1q"
out=$(yes '' | head -40 | FLEET_STATE=$S1q FLEET_LEARN_NOW=$N "$FL" quiz --tag prep 2>&1); rc=$?
rc_is "quiz --tag prep exits 0" $rc 0
has "quiz --tag prep says how many cards it serves" "$out" "4 card(s) due"
eq "ACCEPT #106: quiz --tag prep reviewed only rows tagged prep" "$(review_lids "$S1q")" "L1 L3"
expect "quiz --tag kept proof.json in step" at "$S1q" "$N" proof --check
S1c=$tmp/s1c; cp -R "$S1" "$S1c"
yes '' | head -60 | FLEET_STATE=$S1c FLEET_LEARN_NOW=$N "$FL" quiz >/dev/null 2>&1
eq "  control: an unfocused quiz reviews every row" "$(review_lids "$S1c")" "L1 L2 L3 L4 L5 L6 L7 L8"
S1l=$tmp/s1l; cp -R "$S1" "$S1l"
yes '' | head -40 | FLEET_STATE=$S1l FLEET_LEARN_NOW=$N "$FL" quiz --lid L4 >/dev/null 2>&1
eq "quiz --lid L4 reviews only L4" "$(review_lids "$S1l")" "L4"
S1k=$tmp/s1k; cp -R "$S1" "$S1k"
yes '' | head -40 | FLEET_STATE=$S1k FLEET_LEARN_NOW=$N "$FL" quiz --cid "$c4s" >/dev/null 2>&1
eq "quiz --cid reviews only that card" "$(jq -r .cid "$S1k/learn/reviews.jsonl" | tr '\n' ' ' | sed 's/ $//')" "$c4s"
out=$(printf 'q\n' | FLEET_STATE=$S1 FLEET_LEARN_NOW=$N "$FL" quiz --tag nope 2>&1)
has "quiz on an empty focus says nothing due and names the filter" "$out" "nothing due for tag nope"

# ---- export takes the same filters
expect "export --tag prep exits 0" at "$S1" "$N" export --to "$tmp/ex1" --tag prep
expect "export --tag prep writes the prep rows" bash -c 'grep -q "^## L1:" "$1/demo.md" && grep -q "^## L3:" "$1/widget.md"' _ "$tmp/ex1"
expect "  and leaves out the untagged rows" bash -c '! grep -q "^## L2:" "$1/demo.md" && ! grep -q "^## L4:" "$1/widget.md" && ! test -e "$1/bulk.md"' _ "$tmp/ex1"
at "$S1" "$N" export --to "$tmp/ex0" >/dev/null 2>&1
expect "  control: an unfocused export has every row" bash -c 'grep -q "^## L2:" "$1/demo.md" && grep -q "^## L4:" "$1/widget.md" && test -e "$1/bulk.md"' _ "$tmp/ex0"
at "$S1" "$N" export --to "$tmp/ex2" --lid L2 >/dev/null 2>&1
expect "export --lid L2 writes only L2" bash -c 'grep -q "^## L2:" "$1/demo.md" && ! grep -q "^## L1:" "$1/demo.md" && test "$(ls "$1" | wc -l | tr -d " ")" = 1' _ "$tmp/ex2"
at "$S1" "$N" export --to "$tmp/ex3" --cid "$c4s" >/dev/null 2>&1
expect "export --cid writes that card's row only" bash -c 'grep -q "^## L4:" "$1/widget.md" && ! grep -q "^## L3:" "$1/widget.md" && test "$(ls "$1" | wc -l | tr -d " ")" = 1' _ "$tmp/ex3"
at "$S1" "$N" export --to "$tmp/ex4" --topic widget --tag prep >/dev/null 2>&1
expect "export --topic widget --tag prep: AND, L3 only" bash -c 'grep -q "^## L3:" "$1/widget.md" && ! grep -q "^## L4:" "$1/widget.md" && test "$(ls "$1" | wc -l | tr -d " ")" = 1' _ "$tmp/ex4"

# ================================================================ --include-not-due (teach-first still holds)
S2=$tmp/s2; new_state "$S2"
at "$S2" "$T0" add --kind decision --origin fleet --source manual:n1 --topic demo --tag prep --quote "demo early fact one holds for every upload" --teach >/dev/null
at "$S2" "$T0" add --kind decision --origin fleet --source manual:n2 --topic demo --quote "demo early fact two holds for every upload" --teach >/dev/null
seen_all "$S2" "$T0"
r1=$(cid_of "$S2" L1 recall); s1=$(cid_of "$S2" L1 source)
at "$S2" "$T0" review "$r1" --answer "fact one" --rating good >/dev/null
at "$S2" "$T0" add --kind decision --origin fleet --source manual:n3 --topic demo --tag prep --quote "demo unseen fact three holds for every upload" --teach >/dev/null
N2=2026-01-01T06:00:00Z
eq "  control: without --include-not-due the reviewed (not due) card is absent" "$(due_cids "$S2" "$N2" --tag prep)" "$s1"
eq "due --tag prep --include-not-due adds the not-due card" "$(due_cids "$S2" "$N2" --tag prep --include-not-due)" "$s1 $r1"
eq "--include-not-due still needs the lesson seen (L3 unseen is absent)" "$(due_lids "$S2" "$N2" --tag prep --include-not-due)" "L1"
eq "--include-not-due stays inside the focus (untagged L2 absent)" "$(due_lids "$S2" "$N2" --tag prep --include-not-due | tr ' ' '\n' | grep -c L2)" "0"
out=$(at "$S2" "$N2" due --tag prep --include-not-due 2>&1)
has "due text marks the early card" "$out" "[not due until 2026-01-02T00:00:00Z]"
has "due text counts due and not-yet-due" "$out" "1 due, 1 not due yet"
out=$(printf 'answer from memory\ng\nq\n' | FLEET_STATE=$S2 FLEET_LEARN_NOW=$N2 "$FL" quiz --cid "$r1" --include-not-due 2>&1); rc=$?
rc_is "quiz --include-not-due exits 0" $rc 0
has "quiz --include-not-due says how many are early" "$out" "1 card(s), 1 not due yet"
expect "the early card was graded through review(): one more review row" bash -c 'test "$(jq -s "map(select(.cid==\"$2\"))|length" "$1")" = 2' _ "$S2/learn/reviews.jsonl" "$r1"
expect "  and its schedule moved on from the review" bash -c 'jq -se "map(select(.cid==\"$2\"))[0].sched.lastReview==\"$3\"" "$1"' _ "$S2/learn/cards.jsonl" "$r1" "$N2"
expect "proof --check still passes after an early review" at "$S2" "$N2" proof --check
out=$(printf 'q\n' | FLEET_STATE=$S2 FLEET_LEARN_NOW=$N2 "$FL" quiz --cid "$r1" 2>&1)
has "  control: quiz --cid on the not-due card without the flag has nothing due" "$out" "nothing due"

# ================================================================ priority: bump and add --priority
S3=$tmp/s3; new_state "$S3"
at "$S3" 2026-01-01T00:00:00Z add --kind decision --origin fleet --source manual:p1 --topic demo --quote "demo older fact one holds for every upload" --teach >/dev/null
at "$S3" 2026-01-01T01:00:00Z add --kind decision --origin fleet --source manual:p2 --topic demo --quote "demo newer fact two holds for every upload" --teach >/dev/null
seen_all "$S3" 2026-01-01T02:00:00Z
N3=2026-01-01T03:00:00Z
eq "  control: without a bump the older row serves first" "$(due_lids "$S3" "$N3")" "L1 L2"
cp "$S3/learn/cards.jsonl" "$tmp/cards.before"; cp "$S3/learn/proof.json" "$tmp/proof.before"
n0=$(wc -l < "$S3/learn/ledger.jsonl" | tr -d ' ')
out=$(FLEET_ROLE=learn FLEET_STATE=$S3 FLEET_LEARN_NOW=$N3 "$FL" bump L2 --priority 5 --until 2026-01-03T00:00:00Z 2>&1); rc=$?
rc_is "bump runs for the learn role (exit 0)" $rc 0
has "bump prints what it set" "$out" "OK bumped L2 to priority 5 until 2026-01-03T00:00:00Z"
eq "bump appends one ledger row" "$(wc -l < "$S3/learn/ledger.jsonl" | tr -d ' ')" "$((n0 + 1))"
expect "the bump row keeps lid, at and by, and carries priority, priorityUntil, bumpedAt" bash -c 'tail -1 "$1" | jq -e ".lid==\"L2\" and .at==\"2026-01-01T01:00:00Z\" and .by==\"manual\" and .priority==5 and .priorityUntil==\"2026-01-03T00:00:00Z\" and .bumpedAt==\"$2\""' _ "$S3/learn/ledger.jsonl" "$N3"
expect "bump leaves cards.jsonl byte-identical" cmp "$tmp/cards.before" "$S3/learn/cards.jsonl"
expect "bump leaves proof.json byte-identical" cmp "$tmp/proof.before" "$S3/learn/proof.json"
out=$(at "$S3" "$N3" proof --check 2>&1)
has "proof --check is unaffected by a bump" "$out" "OK proof.json matches a rebuild"
eq "ACCEPT #106: a bumped row serves ahead of an older priority-0 row" "$(due_lids "$S3" "$N3")" "L2 L1"
out=$(printf 'q\n' | FLEET_STATE=$S3 FLEET_LEARN_NOW=$N3 "$FL" quiz 2>&1)
has "quiz serves the bumped row first" "$out" "] L2  ("
eq "the bump holds until --until" "$(due_lids "$S3" 2026-01-02T23:59:59Z)" "L2 L1"
eq "ACCEPT #106: after --until the bumped row sorts normally again" "$(due_lids "$S3" 2026-01-03T00:00:00Z)" "L1 L2"
out=$(at "$S3" "$N3" show L2 2>&1)
has "ACCEPT #106: show lists the bump in the history" "$out" "$N3 bump priority 5 until 2026-01-03T00:00:00Z"
has "show prints the row's priority" "$out" "- priority: 5 until 2026-01-03T00:00:00Z"
has "show lists the row's first version" "$out" "2026-01-01T01:00:00Z added (confirmed, by manual)"
hasnt "  control: before expiry show does not call it expired" "$out" "expired"
out=$(at "$S3" 2026-01-04T00:00:00Z show L2 2>&1)
has "show after --until says the priority expired" "$out" "(expired, serves as 0)"
expect "show --json carries the bump in history" bash -c 'FLEET_STATE=$2 "$1" show L2 --json | jq -e "(.history|length)==2 and .history[1].priority==5"' _ "$FL" "$S3"
out=$(at "$S3" "$N3" show L1 2>&1)
hasnt "  control: an unbumped row shows no bump" "$out" " bump "
# add --priority, and bump without --until
at "$S3" 2026-01-01T02:30:00Z add --kind decision --origin fleet --source manual:p3 --topic demo --priority 3 --quote "demo newest fact three holds for every upload" --teach >/dev/null
seen_all "$S3" 2026-01-01T02:40:00Z
expect "add --priority stores the priority on the row" bash -c 'FLEET_STATE=$2 "$1" show L3 --json | jq -e ".priority==3 and (has(\"priorityUntil\")|not)"' _ "$FL" "$S3"
expect "  control: a plain add stores no priority field" bash -c 'FLEET_STATE=$2 "$1" show L1 --json | jq -e "has(\"priority\")|not"' _ "$FL" "$S3"
eq "serve order: priority 5, then add --priority 3, then priority 0" "$(due_lids "$S3" "$N3")" "L2 L3 L1"
eq "after L2 expires: priority 3, then the rest oldest first" "$(due_lids "$S3" 2026-01-03T00:00:00Z)" "L3 L1 L2"
at "$S3" "$N3" bump L1 --priority 9 >/dev/null
eq "a bump with no --until never expires" "$(due_lids "$S3" 2027-01-01T00:00:00Z)" "L1 L3 L2"
at "$S3" "$N3" bump L1 --priority 0 >/dev/null
expect "bump --priority 0 clears the fields" bash -c 'FLEET_STATE=$2 "$1" show L1 --json | jq -e "(has(\"priority\")|not) and (has(\"priorityUntil\")|not)"' _ "$FL" "$S3"
eq "  and the row sorts as priority 0 again" "$(due_lids "$S3" 2027-01-01T00:00:00Z)" "L3 L1 L2"
# priority sorts inside each stack: a bumped auto row stays behind a priority-0 manual row
at "$S3" 2026-01-01T02:50:00Z add --kind decision --origin fleet --source manual:m1 --topic gadget --title "What is gadget rule one?" --quote "gadget rule one says the lid stays shut" --manual >/dev/null
seen_all "$S3" 2026-01-01T02:55:00Z
eq "a priority-0 manual row still serves ahead of bumped auto rows" "$(due_lids "$S3" "$N3")" "L4 L2 L3 L1"
# the issue's case: a manual row jumps ahead of a newer manual request, then sorts normally after --until
S4=$tmp/s4; new_state "$S4"
at "$S4" 2026-01-01T00:00:00Z add --kind decision --origin fleet --source manual:q1 --topic alpha --title "What is alpha rule one?" --quote "alpha rule one says the lid stays shut" --manual >/dev/null
at "$S4" 2026-01-01T01:00:00Z add --kind decision --origin fleet --source manual:q2 --topic beta --title "What is beta rule two?" --quote "beta rule two says the door stays open" --manual >/dev/null
seen_all "$S4" 2026-01-01T02:00:00Z
eq "  control: unbumped, the newest manual request serves first" "$(due_lids "$S4" "$N3")" "L2 L1"
at "$S4" "$N3" bump L1 --priority 2 --until 2026-01-02T00:00:00Z >/dev/null
eq "ACCEPT #106: a bumped manual row serves ahead of a newer manual request" "$(due_lids "$S4" "$N3")" "L1 L2"
eq "  and after --until the manual stack is back in request order" "$(due_lids "$S4" 2026-01-02T00:00:00Z)" "L2 L1"
# a sync after a bump keeps it (sync writes row versions from the latest row)
at "$S4" "$N3" sync --force >/dev/null 2>&1
eq "a sync after a bump keeps the priority order" "$(due_lids "$S4" "$N3")" "L1 L2"
expect "  and the row still carries the bump" bash -c 'FLEET_STATE=$2 "$1" show L1 --json | jq -e ".priority==2 and .priorityUntil==\"2026-01-02T00:00:00Z\""' _ "$FL" "$S4"

# refusals and the role guard
out=$(at "$S3" "$N3" bump L1 --priority 2 --until tomorrow 2>&1); rc=$?
rc_is "  control: bump with an unparsable --until exits 1" $rc 1
has "  and names --until" "$out" "--until"
at "$S3" "$N3" bump L1 >/dev/null 2>&1; rc=$?
rc_is "  control: bump without --priority is a usage error (2)" $rc 2
at "$S3" "$N3" bump L99 --priority 1 >/dev/null 2>&1; rc=$?
rc_is "  control: bump of an unknown row exits 1" $rc 1
at "$S3" "$N3" drop L1 --reason "test" >/dev/null
at "$S3" "$N3" bump L1 --priority 1 >/dev/null 2>&1; rc=$?
rc_is "  control: bump of a dropped row exits 1" $rc 1
FLEET_ROLE=watch FLEET_STATE=$S3 FLEET_LEARN_NOW=$N3 "$FL" bump L2 --priority 1 >/dev/null 2>&1; rc=$?
rc_is "  control: a non-LEARN role is refused bump (exit 4)" $rc 4
printf 'q\n' | FLEET_ROLE=learn FLEET_STATE=$S3 FLEET_LEARN_NOW=$N3 "$FL" quiz --tag prep >/dev/null 2>&1; rc=$?
rc_is "quiz stays human-only under the learn role (exit 4)" $rc 4

if [ "$fails" -eq 0 ]; then echo "---"; echo "PASS test_learn_focus.sh: all assertions"; else echo "---"; echo "FAIL test_learn_focus.sh: $fails failed"; fi
[ "$fails" -eq 0 ]

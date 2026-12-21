#!/usr/bin/env bash
# test_doctor.sh: `fleet doctor install` (issue #83) against a scratch kit with release and rc tags and a scratch HOME
# installed by the real install/claude.sh and install/agy.sh. One PASS/FAIL line per assertion; exits 1 on any FAIL. Never touches the
# real HOME. Also checks the one-desk.sh entry point (`fleet decisions desk`, `desk-path`).
set -u
SRC=$(cd "$(dirname "$0")/.." && pwd -P)
# issue #1034: these tests answer as the human or DECIDE, so a lane that runs this file starts it again with no lane above
if [ -z "${FLEET_TEST_AS_PERSON:-}" ] && python3 "$SRC/test/lane_env.py"; then
  FLEET_TEST_AS_PERSON=1 exec env -u FLEET_ROLE -u FLEET_NAME python3 "$SRC/test/fleet_as.py" human -- bash "$SRC/test/$(basename "$0")" "$@"
fi
tmp=$(mktemp -d "${TMPDIR:-/tmp}/fleet-test-doctor.XXXXXX" | sed 's#//#/#g')
tmp=$(cd "$tmp" && pwd -P)
trap 'rm -rf "$tmp"' EXIT
fails=0
pass() { printf 'PASS %s\n' "$1"; }
fail() { printf 'FAIL %s\n' "$1"; fails=$((fails + 1)); }
eq() { if [ "$2" = "$3" ]; then pass "$1"; else fail "$1 (want '$3' got '$2')"; fi; }
command -v jq >/dev/null 2>&1 || { echo "FAIL jq is required for this test"; exit 1; }
command -v git >/dev/null 2>&1 || { echo "FAIL git is required for this test"; exit 1; }

# ---- a scratch kit: this tree (tracked files plus the working changes) as v0.1.0 (also tagged v0.1.0-rc.1), then a
# skill edit only the v0.2.0-rc.1 tag has, then a different edit as v0.2.0 (issue #624: rc tags count as releases)
KIT=$tmp/kit; mkdir -p "$KIT"
(cd "$SRC" && tar -cf - --exclude .git --exclude __pycache__ --exclude '*.pyc' .) | (cd "$KIT" && tar -xf -)
g() { git -C "$KIT" -c user.name=t -c user.email=t@example.invalid -c commit.gpgsign=false -c tag.gpgsign=false "$@" >/dev/null 2>&1; }
echo 0.1.0 > "$KIT/VERSION"
g init -q; g add -A; g commit -q -m v0.1.0; g tag -a v0.1.0 -m v0.1.0; g tag -a v0.1.0-rc.1 -m v0.1.0-rc.1
cp "$KIT/skills/launching-a-goal-lane/SKILL.md" "$tmp/goal-lane.v0.1.0"
printf '\nA line only v0.2.0-rc.1 has.\n' >> "$KIT/skills/launching-a-goal-lane/SKILL.md"
echo 0.2.0-rc.1 > "$KIT/VERSION"
g add -A; g commit -q -m v0.2.0-rc.1; g tag -a v0.2.0-rc.1 -m v0.2.0-rc.1
cp "$tmp/goal-lane.v0.1.0" "$KIT/skills/launching-a-goal-lane/SKILL.md"
printf '\nA line added in v0.2.0.\n' >> "$KIT/skills/launching-a-goal-lane/SKILL.md"
echo 0.2.0 > "$KIT/VERSION"
g add -A; g commit -q -m v0.2.0; g tag -a v0.2.0 -m v0.2.0
eq "scratch kit has release and rc tags" "$(git -C "$KIT" tag | tr '\n' ' ')" "v0.1.0 v0.1.0-rc.1 v0.2.0 v0.2.0-rc.1 "

# ---- a scratch HOME installed by the real installer (stub claude on PATH)
H=$tmp/home; mkdir -p "$H/.claude"
stubs=$tmp/stubs; mkdir -p "$stubs"
cp "$SRC/test/stubs/claude-plugin" "$stubs/claude"
export HOME=$H PATH="$stubs:$PATH" FLEET_STATE=$tmp/state XDG_CONFIG_HOME=$H/.config FLEET_PREFIX=$H/.local
export FLEET_CDP_INSTALL=0 FLEET_AGY_HOME=$H/.gemini FLEET_AGY_BIN=/nonexistent
unset CLAUDE_CODE_DISABLE_DANGEROUS_RM_TIMEOUT FLEET_CONFIG_DIR FLEET_DESK_GOAL FLEET_HUMAN FLEET_DECIDE FLEET_ROUTE XDG_STATE_HOME CLAUDE_CONFIG_DIR FLEET_ROLE FLEET_NAME FLEET_GOAL_BIN FLEET_MESH_PY FLEET_OUTBOX_CONFIG  # issue #599: never the host outbox.json
mkdir -p "$FLEET_STATE"
bash "$KIT/install/claude.sh" --prefix "$H/.local" --no-desks > "$tmp/install.log" 2>&1 \
  && pass "install/claude.sh ran in the scratch HOME" || { fail "install/claude.sh ran (see below)"; cat "$tmp/install.log"; }
bash "$KIT/install/agy.sh" --prefix "$H/.local" --no-desks > "$tmp/install-agy.log" 2>&1 \
  && pass "install/agy.sh ran in the scratch HOME" || { fail "install/agy.sh ran (see below)"; cat "$tmp/install-agy.log"; }

doc() { perl -e 'alarm 60; exec @ARGV' "$KIT/bin/fleet" doctor install --json > "$tmp/doc.json" 2> "$tmp/doc.err"; echo $? > "$tmp/doc.rc"; }
v() { jq -r --arg k "$1" --arg n "$2" '[.items[] | select(.kind == $k and .name == $n) | .verdict] | join(",")' "$tmp/doc.json"; }
rc() { cat "$tmp/doc.rc"; }

# ---- a fresh install is clean: the installer makes no desk goal file and nothing needs one yet (issue #472)
doc
eq "fresh install: the claude plugin is ok (settings keys point at this kit)" "$(v plugin 'claude plugin fleet@fleet-kit')" ok
eq "fresh install: no claude skill item (the plugin serves them)" "$(jq -r '[.items[] | select(.kind == "skill" and (.name | startswith("claude ")))] | length' "$tmp/doc.json")" 0
eq "fresh install: agy skills copied" "$(v skill 'agy skill running-the-decisions-desk')" copied
eq "fresh install: rules copied (doctor re-render == fc_render_rules)" "$(v rules AGENTS.fleet.md)" copied
eq "fresh install: CLAUDE.md import ok" "$(v import 'CLAUDE.md fleet rules import')" ok
eq "fresh install: bin fleet linked" "$(v bin fleet)" linked
eq "fresh install: bin tafk linked" "$(v bin tafk)" linked
eq "fresh install: no desk goal file is optional, not a finding" "$(v desk-goal 'desk goal file')" optional
eq "fresh install: exit 0 (clean)" "$(rc)" 0
eq "clean: findings 0" "$(jq -r .findings "$tmp/doc.json")" 0

# ---- issue #472: a missing desk goal file is a finding only when something needs it; a broken one always is. Each
# printed fix is run as printed, on a state dir with a space in it.
G() { jq -r --arg f "$1" '.items[] | select(.kind == "desk-goal") | .[$f] // ""' "$tmp/doc.json"; }
keep_state=$FLEET_STATE keep_path=$PATH
export PATH="$KIT/bin:$PATH" FLEET_TMUX_SOCKET=fleet-test-doctor-none
runfix() { # <label>: run the printed fix, then doctor must be ok and the file must pass its check
  local fix; fix=$(G fix)
  bash -c "$fix" > "$tmp/fix.log" 2>&1 || { fail "$1: the printed fix runs ($fix: $(tail -1 "$tmp/fix.log"))"; return; }
  doc; eq "$1: the printed fix, run as printed, makes it ok" "$(G verdict) $(rc)" "ok 0"
}
fresh() { export FLEET_STATE="$tmp/state $1"; mkdir -p "$FLEET_STATE"; dg=$FLEET_STATE/desk.goal.json; }
row() { printf '%s\n' "$1" | python3 "$KIT/lib/fleet_mesh.py" decision append; }

fresh lane-call
q=$(row '{"from":"lane-a","question":"Retry the upload?","options":["yes","no"]}')
doc; eq "an open call from a lane does not need the file: optional" "$(G verdict) $(rc)" "optional 0"
case $(G detail) in *"&& fleet decisions doctor --apply") pass "its hint puts open calls on the desk" ;; *) fail "its hint puts open calls on the desk (got: $(G detail))" ;; esac
"$KIT/bin/fleet" decisions pick "$q" a > "$tmp/pick.log" 2>&1
eq "and that call is answered without the file" "$? $(jq -r .status "$FLEET_STATE/decisions.jsonl")" "0 answered"

fresh named; export FLEET_DESK_GOAL="$tmp/state named/my desk.json"
doc; eq "FLEET_DESK_GOAL names a missing file: missing" "$(G verdict) $(rc)" "missing 1"
runfix "FLEET_DESK_GOAL"
unset FLEET_DESK_GOAL

fresh desk-call
"$KIT/bin/fleet-goal" new "$dg" --goal "Run the decisions desk" >/dev/null 2>&1
q=$("$KIT/bin/fleet" decisions desk add - lane-a "Retry the upload?" lane-a 2>/dev/null)
doc; eq "a call on the desk, file present: ok" "$(G verdict) $(rc)" "ok 0"
rm -f "$dg"
doc; eq "a call the desk helper wrote is open and the file is gone: missing" "$(G verdict) $(rc)" "missing 1"
runfix "lost desk file"
"$KIT/bin/fleet" decisions desk answer "$q" "yes" lane-a > "$tmp/ans.log" 2>&1
eq "after the fix the desk can answer that call" "$? $(jq -r .status "$FLEET_STATE/decisions.jsonl")" "0 answered"

fresh taken-call
"$KIT/bin/fleet-goal" new "$dg" --goal "Run the decisions desk" >/dev/null 2>&1
q=$(row '{"from":"lane-a","question":"Retry the upload?","options":["yes","no"]}')
"$KIT/bin/fleet" decisions desk take "$q" lane-a > "$tmp/take.log" 2>&1
eq "the desk takes a lane's call" "$?" 0
rm -f "$dg"
doc; eq "a taken lane call is open and the file is gone: optional" "$(G verdict) $(rc)" "optional 0"
hint=$(G detail); hint=${hint#*To make it: }
bash -c "$hint" > "$tmp/fix.log" 2>&1
eq "the command in the hint runs as printed" "$?" 0
"$KIT/bin/fleet" decisions desk answer "$q" "yes" lane-a > "$tmp/ans.log" 2>&1
eq "after it the desk can answer the taken call" "$? $(jq -r .status "$FLEET_STATE/decisions.jsonl")" "0 answered"

fresh no-calls
doc; case $(G detail) in *"decisions doctor"*) fail "control: no open call, so the hint is only the create command (got: $(G detail))" ;; *"fleet-goal new"*) pass "control: no open call, so the hint is only the create command" ;; *) fail "control: the hint has the create command (got: $(G detail))" ;; esac

# a desk file made anew, without its calls: Q1 taken from a lane, Q2 added on the desk, the file lost and recreated empty
answer_both() { # <label> <id> <id>
  local i
  for i in "$2" "$3"; do
    "$KIT/bin/fleet" decisions desk answer "$i" "yes" lane-a > "$tmp/ans.log" 2>&1
    eq "$1: the desk can answer $i" "$? $(jq -r --arg i "$i" 'select(.id == $i) | .status' "$FLEET_STATE/decisions.jsonl")" "0 answered"
  done
}
two_calls() { # -> q1 (a lane's, taken) and q2 (the desk's own), then the file is gone
  "$KIT/bin/fleet-goal" new "$dg" --goal "Run the decisions desk" >/dev/null 2>&1
  q1=$(row '{"from":"lane-a","question":"Retry the upload?","options":["yes","no"]}')
  "$KIT/bin/fleet" decisions desk take "$q1" lane-a > "$tmp/take.log" 2>&1
  q2=$("$KIT/bin/fleet" decisions desk add - lane-a "Delete the old logs?" lane-a 2>/dev/null)
  rm -f "$dg"
}
fresh recreated; two_calls
"$KIT/bin/fleet-goal" new "$dg" --goal "Run the decisions desk" >/dev/null 2>&1
doc; eq "recreated empty with a desk call open: invalid" "$(G verdict) $(rc)" "invalid 1"
eq "its fix puts the calls back" "$(G fix)" "fleet decisions doctor --apply"
case $(G detail) in *": $q2") pass "its detail names the desk call and not the lane's" ;; *) fail "its detail names the desk call and not the lane's (got: $(G detail))" ;; esac
runfix "recreated empty"
answer_both "recreated empty" "$q1" "$q2"

fresh desk-message; two_calls
msg=$("$KIT/bin/fleet" decisions desk answer "$q1" "yes" lane-a 2>&1 >/dev/null)
bash -c "${msg#*create it with  }" > "$tmp/fix.log" 2>&1
eq "desk.sh: the command in its missing-file message runs as printed" "$?" 0
answer_both "desk.sh message" "$q1" "$q2"

fresh untaken
"$KIT/bin/fleet-goal" new "$dg" --goal "Run the decisions desk" >/dev/null 2>&1
row '{"from":"lane-a","question":"Retry the upload?","options":["yes","no"]}' >/dev/null
doc; eq "control: a lane call the desk never took is normal: ok" "$(G verdict) $(rc)" "ok 0"

# a call store nobody can read: never optional, never ok, no command that rewrites it, and its bytes stay as they were
deepjson() { python3 -c 'import sys; n = int(sys.argv[1]); print("{\"id\": \"Q9\", \"goal\": " + "[" * n + "]" * n + "}")' "$1"; }
for c in pipe directory utf8 deepline cutline; do
  for have in absent present; do
    fresh "store-$c-$have"; st=$FLEET_STATE/decisions.jsonl
    [ "$have" = absent ] || "$KIT/bin/fleet-goal" new "$dg" --goal "Run the decisions desk" >/dev/null 2>&1
    case $c in
      pipe) mkfifo "$st" ;;
      directory) mkdir "$st" ;;
      utf8) row '{"from":"lane-a","question":"Retry?"}' >/dev/null; printf '{"id":"Q2","question":"\377\376"}\n' >> "$st" ;;
      deepline) row '{"from":"lane-a","question":"Retry?"}' >/dev/null; deepjson 200000 >> "$st" ;;
      cutline) row '{"from":"lane-a","question":"Retry?"}' >/dev/null; printf '{"id":"Q2","quest\n' >> "$st" ;;
    esac
    [ ! -f "$st" ] || cp "$st" "$tmp/store.before"
    doc; eq "call store is bad ($c), desk file $have: invalid, no fix that rewrites it" "$(G verdict) $(rc) [$(G fix)]" "invalid 1 []"
    case $(G detail) in
      *"fleet-goal new"*) fail "bad store ($c, $have): no create command (got: $(G detail))" ;;
      *"$st can't be read"*) pass "bad store ($c, $have): its detail names the file" ;;
      *) fail "bad store ($c, $have): its detail names the file (got: $(G detail))" ;;
    esac
    [ ! -f "$st" ] || { cmp -s "$st" "$tmp/store.before" && pass "bad store ($c, $have): unchanged" || fail "bad store ($c, $have): unchanged"; }
  done
done

# calls added while the doctor runs: desk.sh writes the store, then the desk file, so one look can land between them.
# The slow jq holds every add between its two writes for a moment; a call that is really missing is still reported.
fresh adding; "$KIT/bin/fleet-goal" new "$dg" --goal "Run the decisions desk" >/dev/null 2>&1
mkdir -p "$tmp/slowjq"; realjq=$(command -v jq)
printf '#!/bin/sh\nsleep 0.1\nexec "%s" "$@"\n' "$realjq" > "$tmp/slowjq/jq"; chmod +x "$tmp/slowjq/jq"
: > "$tmp/adding"
( while [ -e "$tmp/adding" ]; do PATH="$tmp/slowjq:$PATH" "$KIT/bin/fleet" decisions desk add - lane-a "Keep log $RANDOM?" lane-a; done > "$tmp/adds.log" 2>&1 ) &
adder=$!
bad=0; for i in 1 2 3 4 5 6 7 8 9 10 11 12; do doc; [ "$(G verdict) $(rc)" = "ok 0" ] || { bad=$((bad + 1)); G detail; }; done > "$tmp/adding.log"
rm -f "$tmp/adding"; wait "$adder"
eq "12 doctor runs while calls are added: none is a finding ($(head -1 "$tmp/adding.log"))" "$bad" 0
n=$(grep -c '^Q' "$tmp/adds.log"); [ "$n" -ge 3 ] && pass "calls were added meanwhile" || fail "calls were added meanwhile (got $n: $(tail -1 "$tmp/adds.log"))"
row '{"from":"lane-a","question":"Really missing?","origin":"desk"}' >/dev/null
doc; eq "control: a call that stays missing is a finding" "$(G verdict) $(rc)" "invalid 1"

# a writer that never lets go of the store's lock: say so and print the rest of the report
fresh locked; "$KIT/bin/fleet-goal" new "$dg" --goal "Run the decisions desk" >/dev/null 2>&1
row '{"from":"lane-a","question":"Retry?"}' >/dev/null
python3 -c 'import fcntl, sys, time
f = open(sys.argv[1], "a"); fcntl.flock(f, fcntl.LOCK_EX); open(sys.argv[2], "w").close(); time.sleep(120)' "$FLEET_STATE/decisions.jsonl" "$tmp/held" &
holder=$!
for i in $(seq 100); do [ -e "$tmp/held" ] && break; sleep 0.1; done
doc; eq "a held store lock: a hint, not a finding and not a hang" "$(G verdict) $(rc) [$(G fix)]" "hint 0 []"
case $(G detail) in *"is busy"*) pass "its detail says the store is busy" ;; *) fail "its detail says the store is busy (got: $(G detail))" ;; esac
eq "and the rest of the report is there" "$(v bin fleet)" linked
kill "$holder"; wait "$holder" 2>/dev/null
doc; eq "control: once the lock is free it is ok" "$(G verdict) $(rc)" "ok 0"

# a hand-edited field of the wrong type: one finding that names it, and the rest of the report
odd() { # <label> <jq filter for the store's rows> <jq filter for the desk file> <text the detail must hold>
  fresh "odd $1"; "$KIT/bin/fleet-goal" new "$dg" --goal "Run the decisions desk" >/dev/null 2>&1
  "$KIT/bin/fleet" decisions desk add - lane-a "Delete the old logs?" lane-a >/dev/null 2>&1
  "$KIT/bin/fleet" decisions desk add - lane-a "Retry the upload?" lane-a >/dev/null 2>&1
  jq -c "$2" "$FLEET_STATE/decisions.jsonl" > "$tmp/odd.rows" && cat "$tmp/odd.rows" > "$FLEET_STATE/decisions.jsonl"
  jq "$3" "$dg" > "$tmp/odd.goal" && cat "$tmp/odd.goal" > "$dg"
  doc; eq "odd field ($1): one finding, and the rest of the report" "$(G verdict) $(rc) $(v bin fleet)" "invalid 1 linked"
  case $(G detail) in *"$4"*) pass "odd field ($1): it is named" ;; *) fail "odd field ($1): it is named (got: $(G detail))" ;; esac
}
odd "row aliases number" 'if .id == "Q2" then .aliases = 5 else . end' . "call Q2 in decisions.jsonl"
odd "row aliases object" 'if .id == "Q2" then .aliases = [{}] else . end' . "call Q2 in decisions.jsonl"
odd "item id list" . '.openCalls[1].id = ["Q2"]' "openCalls[1]"
odd "item question list" . '.openCalls[1] |= (.id = "Q77" | .question = ["x"])' "openCalls[1]"
odd "item from number" . '.openCalls[0].id = "Q1" | .openCalls[1] |= (.id = "Q77" | .question = "mesh Q2: again" | .from = 5)' "openCalls[1]"

# a row Python can read but not write back: whatever the doctor prints, the calls stay in the store
for n in 970 980 985 989 992 80000 110000; do
  fresh "unwritable-$n"; "$KIT/bin/fleet-goal" new "$dg" --goal "Run the decisions desk" >/dev/null 2>&1
  row '{"from":"lane-a","question":"Retry?","origin":"desk"}' >/dev/null
  python3 -c 'import sys; n = int(sys.argv[1]); print("{\"id\": \"Q9\", \"x\": " + "{\"a\":" * n + "1" + "}" * n + "}")' "$n" >> "$FLEET_STATE/decisions.jsonl"
  size=$(wc -c < "$FLEET_STATE/decisions.jsonl")
  doc; fix=$(G fix); [ -z "$fix" ] || bash -c "$fix" > "$tmp/fix.log" 2>&1
  bash -c "fleet decisions doctor --apply" > "$tmp/fix.log" 2>&1
  [ "$(wc -c < "$FLEET_STATE/decisions.jsonl")" -ge "$size" ] && grep -q '"Q1"' "$FLEET_STATE/decisions.jsonl" && pass "a row $n levels deep: no call is lost" || fail "a row $n levels deep: no call is lost (store is now $(wc -c < "$FLEET_STATE/decisions.jsonl") bytes)"
done

# JSON depth: the parser, fleet-goal check and jq each stop at their own depth, and none of them may read as ok
for n in 900 5000 200000; do
  fresh "deep-$n"
  "$KIT/bin/fleet-goal" new "$dg" --goal "Run the decisions desk" >/dev/null 2>&1
  python3 - "$dg" "$n" <<'PY'
import sys
p, n = sys.argv[1], int(sys.argv[2])
s = open(p).read().rstrip()
open(p, "w").write(s[:-1].rstrip() + ', "note": ' + "[" * n + "]" * n + "}\n")
PY
  if jq . "$dg" >/dev/null 2>&1 && "$KIT/bin/fleet-goal" check "$dg" >/dev/null 2>&1; then echo "SKIP $n levels (this jq and Python take them)"; continue; fi
  doc; eq "$n levels of JSON: invalid" "$(G verdict) $(rc)" "invalid 1"
  case $(G detail) in *Traceback*|"") fail "$n levels: a plain reason (got: $(G detail))" ;; *) pass "$n levels: a plain reason" ;; esac
  runfix "$n levels"
done

for c in truncated array directory dangling pipe pipelink; do
  fresh "$c"
  case $c in
    truncated) printf '{"goal": "x", ' > "$dg" ;;
    array) echo '[]' > "$dg" ;;
    directory) mkdir "$dg" ;;
    pipe) mkfifo "$dg" ;;
    pipelink) mkfifo "$tmp/a.pipe"; ln -s "$tmp/a.pipe" "$dg" ;;
    dangling) ln -s "$tmp/gone.json" "$dg" ;;
  esac
  doc; eq "$c desk goal file: invalid" "$(G verdict) $(rc)" "invalid 1"
  runfix "$c"
  eq "$c: the fix keeps the old one" "$(find "$FLEET_STATE" -name 'desk.goal.json.broken.*' | wc -l | tr -d ' ')" 1
done

fresh badfield
"$KIT/bin/fleet-goal" new "$dg" --goal "Run the decisions desk" >/dev/null 2>&1
jq 'del(.nextAction)' "$dg" > "$tmp/bad.json"; cp "$tmp/bad.json" "$dg"
doc; eq "a file that fails fleet-goal check: invalid" "$(G verdict) $(rc)" "invalid 1"
case $(G detail) in *nextAction*) pass "its detail names the field" ;; *) fail "its detail names the field (got: $(G detail))" ;; esac
bash -nc "$(G fix)" 2>/dev/null && bash -c "$(G fix)" 2>&1 | grep -q nextAction && pass "its fix command runs and names the field" || fail "its fix command runs and names the field (got: $(G fix))"

fresh legacy
"$KIT/bin/fleet-goal" new "$dg" --goal "Run the decisions desk" >/dev/null 2>&1
jq 'del(.openCalls) | .openForHuman = []' "$dg" > "$tmp/legacy.json"; cp "$tmp/legacy.json" "$dg"
doc; eq "control: a legacy openForHuman file is ok" "$(G verdict) $(rc)" "ok 0"

chmod 000 "$dg"
if [ -r "$dg" ]; then echo "SKIP unreadable desk goal file (this user reads everything)"
else
  doc; eq "unreadable desk goal file: invalid" "$(G verdict) $(rc)" "invalid 1"
  runfix "unreadable"

  fresh linkdir; mkdir "$tmp/closed dir"
  "$KIT/bin/fleet-goal" new "$tmp/closed dir/desk.json" --goal "Run the decisions desk" >/dev/null 2>&1
  ln -s "$tmp/closed dir/desk.json" "$dg"; chmod 000 "$tmp/closed dir"
  doc; eq "a link into an unreadable directory: invalid" "$(G verdict) $(rc)" "invalid 1"
  runfix "link into an unreadable directory"
  chmod 700 "$tmp/closed dir"

  fresh closedstore
  q=$(row '{"from":"lane-a","question":"Retry?"}'); chmod 000 "$FLEET_STATE/decisions.jsonl"
  doc; eq "an unreadable call store: invalid" "$(G verdict) $(rc)" "invalid 1"
  bash -c "$(G fix)" 2>/dev/null; doc
  eq "its fix makes it readable and keeps the call" "$(G verdict) $(rc) $(jq -r .id "$FLEET_STATE/decisions.jsonl")" "optional 0 $q"
fi
export FLEET_STATE=$keep_state PATH=$keep_path
"$KIT/bin/fleet-goal" new "$FLEET_STATE/desk.goal.json" --goal "Run the decisions desk" --report-to ROUTE >/dev/null 2>&1
doc
eq "with the goal file: goal ok" "$(v desk-goal 'desk goal file')" ok

# ---- issue #83's own case: a desk.sh that drifted from the kit, and a forked desk skill with its own desk.sh
# (agy still copies the skills, so the release-history verdicts are checked there; issue #79)
S=$H/.gemini/config/skills
rm -rf "$S/checking-a-peer-before-relaying"; ln -s "$KIT/skills/checking-a-peer-before-relaying" "$S/checking-a-peer-before-relaying"
rm -rf "$S/launching-a-goal-lane"; mkdir -p "$S/launching-a-goal-lane"
git -C "$KIT" archive v0.1.0 skills/launching-a-goal-lane | tar -xf - -C "$tmp" && cp -R "$tmp/skills/launching-a-goal-lane/." "$S/launching-a-goal-lane/"
printf '# a local edit\n' >> "$S/running-the-decisions-desk/desk.sh"
rm -rf "$S/retiring-the-fleet-into-handoffs"
mkdir -p "$S/running-the-decisions-desk-fork"; printf '#!/bin/sh\necho fork\n' > "$S/running-the-decisions-desk-fork/desk.sh"
printf 'extra\n' >> "$H/.config/fleet/AGENTS.fleet.md"
# claude: an install from before the plugin left a copy and a link in ~/.claude/skills, plus a forked desk skill
C=$H/.claude/skills; mkdir -p "$C"; cp -R "$KIT/skills/launching-a-goal-lane" "$C/"
ln -s "$KIT/skills/checking-a-peer-before-relaying" "$C/checking-a-peer-before-relaying"
mkdir -p "$C/my-desk-fork"; printf '#!/bin/sh\necho fork\n' > "$C/my-desk-fork/desk.sh"
before=$(cd "$H" && find . -print0 | sort -z | xargs -0 shasum 2>/dev/null | shasum)
before_ls=$(cd "$H" && find . | sort | shasum)
doc
after=$(cd "$H" && find . -print0 | sort -z | xargs -0 shasum 2>/dev/null | shasum)
after_ls=$(cd "$H" && find . | sort | shasum)
eq "linked skill" "$(v skill 'agy skill checking-a-peer-before-relaying')" linked
eq "copy identical to this kit" "$(v skill 'agy skill refuting-claims-before-opening-a-call')" copied
eq "copy of the v0.1.0 skill: stale" "$(v skill 'agy skill launching-a-goal-lane')" stale
eq "stale names the release" "$(jq -r '.items[] | select(.name == "agy skill launching-a-goal-lane") | .detail' "$tmp/doc.json")" "identical to the v0.1.0 release"
# (v0.1.0-rc.1 has the same tree: the final release is named ahead of its own rc, issue #624)
eq "drifted desk.sh: the desk skill is edited" "$(v skill 'agy skill running-the-decisions-desk')" edited
eq "removed skill: missing" "$(v skill 'agy skill retiring-the-fleet-into-handoffs')" missing
eq "forked desk skill: foreign desk.sh" "$(v desk.sh 'agy skill running-the-decisions-desk-fork')" foreign
eq "edited rules: edited" "$(v rules AGENTS.fleet.md)" edited
eq "claude: an old copy in ~/.claude/skills is stale" "$(v skill 'claude skill launching-a-goal-lane')" stale
eq "claude: an old link into this kit is stale (it loads next to fleet:<name>)" "$(v skill 'claude skill checking-a-peer-before-relaying')" stale
eq "claude: the stale copy's fix removes it" "$(jq -r '.items[] | select(.name == "claude skill launching-a-goal-lane") | .fix' "$tmp/doc.json")" "rm -rf $C/launching-a-goal-lane"
eq "claude: a skill the old install never copied is not reported" "$(v skill 'claude skill retiring-the-fleet-into-handoffs')" ""
eq "claude: a forked desk skill is still a foreign desk.sh" "$(v desk.sh 'claude skill my-desk-fork')" foreign
eq "findings: exit 1" "$(rc)" 1
eq "findings count (agy: edited, stale, missing, foreign desk.sh; rules; claude: 2 stale, foreign desk.sh)" "$(jq -r .findings "$tmp/doc.json")" 8
eq "every finding names a fix" "$(jq -r '[.items[] | select(.finding and (.fix == null or .fix == ""))] | length' "$tmp/doc.json")" 0
eq "read-only: HOME file contents unchanged" "$after" "$before"
eq "read-only: HOME file list unchanged" "$after_ls" "$before_ls"
"$KIT/bin/fleet" doctor install > "$tmp/doc.txt" 2>&1
if grep -q '^foreign  desk.sh' "$tmp/doc.txt" && grep -q 'doctor install: 8 finding(s)' "$tmp/doc.txt"; then
  pass "text output names the foreign desk.sh and the count"; else fail "text output (got: $(tail -1 "$tmp/doc.txt"))"; fi

# ---- issue #624: a copy identical to an rc release (one no final release has) is stale, named for that rc
mkdir -p "$tmp/rc"; git -C "$KIT" archive v0.2.0-rc.1 skills/launching-a-goal-lane | tar -xf - -C "$tmp/rc"
for d in "$S" "$C"; do rm -rf "${d:?}/launching-a-goal-lane"; cp -R "$tmp/rc/skills/launching-a-goal-lane" "$d/"; done
doc
eq "rc copy: agy stale" "$(v skill 'agy skill launching-a-goal-lane')" stale
eq "rc copy: agy names the rc" "$(jq -r '.items[] | select(.name == "agy skill launching-a-goal-lane") | .detail' "$tmp/doc.json")" "identical to the v0.2.0-rc.1 release"
eq "rc copy: claude stale" "$(v skill 'claude skill launching-a-goal-lane')" stale
case $(jq -r '.items[] | select(.name == "claude skill launching-a-goal-lane") | .detail' "$tmp/doc.json") in
  *"the same as the v0.2.0-rc.1 release"*) pass "rc copy: claude names the rc" ;;
  *) fail "rc copy: claude detail lacks the rc name" ;;
esac
eq "control: the drifted desk skill is still edited" "$(v skill 'agy skill running-the-decisions-desk')" edited
rm -rf "${S:?}/launching-a-goal-lane" "${C:?}/launching-a-goal-lane"; mkdir -p "$S/launching-a-goal-lane"
cp -R "$tmp/skills/launching-a-goal-lane/." "$S/launching-a-goal-lane/"; cp -R "$KIT/skills/launching-a-goal-lane" "$C/"

# ---- rules rendered by an older release: stale by header
sed -i.bak '1s/v0\.2\.0,/v0.1.0,/' "$H/.config/fleet/AGENTS.fleet.md"; rm -f "$H/.config/fleet/AGENTS.fleet.md.bak"
doc
eq "rules with an older header: stale" "$(v rules AGENTS.fleet.md)" stale

# ---- a copied kit (no .git): no release history, so an older copy reads as edited, with a note
NOGIT=$tmp/nogit; mkdir -p "$NOGIT"; (cd "$KIT" && tar -cf - --exclude .git .) | (cd "$NOGIT" && tar -xf -)
"$NOGIT/bin/fleet" doctor install --json > "$tmp/doc.json" 2>/dev/null
eq "no .git: the v0.1.0 copy is edited" "$(v skill 'agy skill launching-a-goal-lane')" edited
case $(jq -r '.items[] | select(.name == "agy skill launching-a-goal-lane") | .detail' "$tmp/doc.json") in
  *"no release history"*) pass "no .git: the detail says there is no release history" ;;
  *) fail "no .git: detail lacks the no-history note" ;;
esac

# ---- the plugin settings: another checkout, then not enabled, then absent
cp "$H/.claude/settings.json" "$tmp/settings.keep"
jq '.extraKnownMarketplaces["fleet-kit"].source.path = "/elsewhere/kit"' "$tmp/settings.keep" > "$H/.claude/settings.json"; doc
eq "plugin from another checkout: foreign" "$(v plugin 'claude plugin fleet@fleet-kit')" foreign
jq '.enabledPlugins["fleet@fleet-kit"] = false' "$tmp/settings.keep" > "$H/.claude/settings.json"; doc
eq "plugin disabled: missing, fix enables it" "$(jq -r '.items[] | select(.kind == "plugin") | "\(.verdict) \(.fix)"' "$tmp/doc.json")" "missing claude plugin enable fleet@fleet-kit"
echo '{}' > "$H/.claude/settings.json"; doc
eq "no plugin keys: missing, fix is the install" "$(jq -r '.items[] | select(.kind == "plugin") | "\(.verdict) \(.fix)"' "$tmp/doc.json")" "missing fleet install claude"
cp "$tmp/settings.keep" "$H/.claude/settings.json"

# ---- usage
"$KIT/bin/fleet" doctor bogus > "$tmp/u.txt" 2>&1; r=$?
if [ "$r" = 2 ] && grep -q '^usage: fleet doctor install' "$tmp/u.txt"; then pass "unknown doctor target: usage, exit 2"; else fail "unknown doctor target (rc $r: $(head -1 "$tmp/u.txt"))"; fi
"$KIT/bin/fleet" doctor install --nope > "$tmp/u.txt" 2>&1; r=$?
if [ "$r" = 2 ] && grep -q 'unknown argument --nope' "$tmp/u.txt"; then pass "unknown flag: exit 2"; else fail "unknown flag (rc $r: $(head -1 "$tmp/u.txt"))"; fi

# ---- one desk.sh: the desk and the DECISIONS page run the same file on the same goal file
dp=$("$KIT/bin/fleet" decisions desk-path)
page=$(cd "$KIT/lib" && python3 -c 'import fleet_decisions as d; print(d.DESK_SH)')
eq "fleet decisions desk-path == the page's DESK_SH" "$dp" "$page"
eq "that desk.sh is the kit's own" "$dp" "$KIT/skills/running-the-decisions-desk/desk.sh"
"$KIT/bin/fleet" decisions desk open >/dev/null 2>&1; r=$?
eq "fleet decisions desk open runs on \$FLEET_STATE/desk.goal.json" "$r" 0
FLEET_DESK_GOAL=$tmp/elsewhere.json "$KIT/bin/fleet" decisions desk open >/dev/null 2>&1; r=$?
if [ "$r" != 0 ]; then pass "fleet decisions desk follows the page's goal_path() (FLEET_DESK_GOAL to a missing file fails, rc $r)"
else fail "fleet decisions desk ignored FLEET_DESK_GOAL"; fi
for f in skills/running-the-decisions-desk/SKILL.md roles/decide.md roles/decide.codex.toml bin/fleet bin/fleet-desks; do
  if grep -q 'fleet decisions desk' "$KIT/$f"; then pass "$f points at fleet decisions desk"; else fail "$f points at fleet decisions desk"; fi
done
if grep -q 'skills/running-the-decisions-desk/desk.sh` after install' "$KIT/skills/running-the-decisions-desk/SKILL.md"; then
  fail "SKILL.md still names the installed desk.sh copy"; else pass "SKILL.md no longer names the installed desk.sh copy"; fi
if jq -r '.permissions.deny[]' "$KIT/roles/decide.claude.json" | grep -qE 'fleet decisions|fleet:\*|^Bash$'; then
  fail "decide role denies fleet decisions"; else pass "decide role does not deny fleet decisions desk"; fi

# issue #88: a Bash/Edit/Read deny or ask rule in the user's Claude settings turns off the dangerous-rm waiver in
# every lane; doctor names it (verdict blocks, a finding) and passes a clean file (control)
mkdir -p "$tmp/w88/bad" "$tmp/w88/good"
printf '%s\n' '{"permissions":{"deny":["Bash(rm -rf:*)"]}}' > "$tmp/w88/bad/settings.json"
printf '%s\n' '{"permissions":{"deny":["AskUserQuestion"]}}' > "$tmp/w88/good/settings.json"
o=$(CLAUDE_CONFIG_DIR=$tmp/w88/bad FLEET_CLAUDE_MANAGED_SETTINGS=$tmp/w88/none python3 "$KIT/lib/fleet_doctor.py" install --json)
if printf '%s' "$o" | jq -e '[.items[]|select(.kind=="rm-waiver" and .verdict=="blocks" and .finding and (.detail|test("Bash\\(rm -rf")))]|length==1' >/dev/null; then
  pass "doctor flags a settings Bash deny as blocks (rm waiver off)"; else fail "doctor missed a settings Bash deny"; fi
o=$(CLAUDE_CONFIG_DIR=$tmp/w88/good FLEET_CLAUDE_MANAGED_SETTINGS=$tmp/w88/none python3 "$KIT/lib/fleet_doctor.py" install --json)
if printf '%s' "$o" | jq -e '[.items[]|select(.kind=="rm-waiver")]|map(.verdict)==["ok"]' >/dev/null; then
  pass "control: doctor passes a settings file whose only deny is AskUserQuestion"; else fail "doctor flagged a clean settings file"; fi

# issue #376: CLAUDE_CODE_DISABLE_DANGEROUS_RM_TIMEOUT removes the 2-minute auto-block on Claude's rm safety prompt, so a lane that
# meets it waits forever; doctor names it in a settings env block and in its own environment, and passes 0 and unset
mkdir -p "$tmp/rmt/bad" "$tmp/rmt/zero"
printf '%s\n' '{"env":{"CLAUDE_CODE_DISABLE_DANGEROUS_RM_TIMEOUT":"1"}}' > "$tmp/rmt/bad/settings.json"
printf '%s\n' '{"env":{"CLAUDE_CODE_DISABLE_DANGEROUS_RM_TIMEOUT":"0"}}' > "$tmp/rmt/zero/settings.json"
rmt() { CLAUDE_CONFIG_DIR=$tmp/rmt/$1 FLEET_CLAUDE_MANAGED_SETTINGS=$tmp/rmt/none python3 "$KIT/lib/fleet_doctor.py" install --json \
  | jq -r '[.items[] | select(.kind == "rm-timeout") | "\(.verdict):\(.finding):\(.path)"] | join(",")'; }
eq "doctor flags the rm timeout var in a settings env block" "$(rmt bad)" "blocks:true:$tmp/rmt/bad/settings.json"
eq "doctor flags the rm timeout var in its own environment" \
  "$(export CLAUDE_CODE_DISABLE_DANGEROUS_RM_TIMEOUT=1; rmt zero)" "blocks:true:environment"
eq "control: the var at 0 in settings and unset in the environment is ok" "$(rmt zero)" "ok:false:environment"

[ "$fails" = 0 ] && echo "ALL PASS" || echo "$fails FAIL"
[ "$fails" = 0 ]

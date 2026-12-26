#!/usr/bin/env bash
# test_pr_ledger.sh: issue #213, the private PR ledger and `fleet who-opened`.
# A scratch FLEET_STATE and a fake Claude projects dir (made-up repos, lanes and session ids only):
# - backfill reads a pr-link record from a fake transcript, adds one row, and who-opened finds it (lane, session, transcript)
# - the role PostToolUse Bash hook, run with the exact command string from roles/worker.claude.json, records a row from
#   a stubbed `gh pr create`; a hook row outranks a backfill row for the same PR
# - incremental scan, the daily tick floor, manual record for a no-hook CLI, ledger mode 0600, not-found exit 1
set -u
SRC=$(cd "$(dirname "$0")/.." && pwd -P)
tmp=$(mktemp -d "${TMPDIR:-/tmp}/fleet-test-pr-ledger.XXXXXX"); tmp=$(cd "$tmp" && pwd -P)
. "$(dirname "$0")/no_host_tick.sh"
no_host_tick "$tmp"  # issue #383: fleet tick never reads the host's browser or home
trap 'rm -rf "$tmp"' EXIT
fails=0
pass() { printf 'PASS %s\n' "$1"; }
fail() { printf 'FAIL %s\n' "$1"; fails=$((fails + 1)); }
eq() { if [ "$2" = "$3" ]; then pass "$1"; else fail "$1 (want '$3' got '$2')"; fi; }
has() { case $2 in *"$3"*) pass "$1" ;; *) fail "$1 (no '$3' in: $(printf '%s' "$2" | head -5))" ;; esac; }
hasnt() { case $2 in *"$3"*) fail "$1 (found '$3')" ;; *) pass "$1" ;; esac; }
command -v jq >/dev/null 2>&1 || { echo "FAIL jq is required"; exit 1; }
F=$SRC/bin/fleet
export HOME=$tmp/home FLEET_STATE=$tmp/state FLEET_CLAUDE_PROJECTS=$tmp/projects
unset FLEET_NAME FLEET_MESH CLAUDE_CONFIG_DIR FLEET_PR_LEDGER FLEET_PR_LEDGER_EVERY FLEET_NOW
mkdir -p "$HOME" "$FLEET_STATE" "$FLEET_CLAUDE_PROJECTS/-tmp-acme"
L=$FLEET_STATE/pr-ledger.jsonl
S1=11111111-2222-4333-8444-555555555555
S2=22222222-3333-4444-8555-666666666666
S3=33333333-4444-4555-8666-777777777777
T1=$FLEET_CLAUDE_PROJECTS/-tmp-acme/$S1.jsonl
printf '{"demo-lane":{"name":"demo-lane","cli":"claude","role":"worker","session_id":"%s"},"cx-lane":{"name":"cx-lane","cli":"codex","role":"worker","session_id":"%s"}}\n' "$S1" "$S3" > "$FLEET_STATE/roster.json"
prlink() { printf '{"type":"pr-link","sessionId":"%s","prNumber":%s,"prUrl":"https://github.com/%s/pull/%s","prRepository":"%s","timestamp":"%s"}\n' "$1" "$3" "$2" "$3" "$2" "$4"; }
{
  printf '{"type":"user","sessionId":"%s","message":{"role":"user","content":"open the PR"}}\n' "$S1"
  prlink "$S1" acme/widgets 42 2026-01-02T03:04:05.000Z
  prlink "$S1" acme/widgets 42 2026-01-02T03:09:00.000Z
} > "$T1"

# ---- backfill + who-opened (the issue's acceptance case)
out=$("$F" pr-ledger backfill 2>&1); r=$?
eq "backfill exits 0" "$r" 0
has "backfill adds one row" "$out" "1 new row(s)"
eq "ledger has one row" "$(wc -l < "$L" | tr -d ' ')" 1
eq "ledger row: lane from the roster" "$(jq -r .lane "$L")" demo-lane
eq "ledger row: earliest timestamp" "$(jq -r .at "$L")" 2026-01-02T03:04:05.000Z
eq "ledger row: source backfill" "$(jq -r .source "$L")" backfill
eq "ledger is mode 600" "$(stat -c %a "$L" 2>/dev/null || stat -f %Lp "$L")" 600
out=$("$F" who-opened acme/widgets#42); r=$?
eq "who-opened owner/repo#N exits 0" "$r" 0
has "who-opened prints the lane" "$out" "lane demo-lane (claude)"
has "who-opened prints the session id" "$out" "session $S1"
has "who-opened prints the transcript path" "$out" "transcript: $T1"
out=$("$F" who-opened https://GitHub.com/Acme/Widgets/pull/42/files)
has "who-opened takes a PR URL (any case, /files tail)" "$out" "session $S1"
eq "who-opened --json: one row" "$("$F" who-opened acme/widgets#42 --json | jq -r '.[0].session_id')" "$S1"

# ---- incremental: nothing new, then a new link from another session (not a lane) shows as also linked
out=$("$F" pr-ledger backfill)
has "second backfill: no new rows" "$out" "0 new row(s), 0 of 1"
mkdir -p "$FLEET_CLAUDE_PROJECTS/-tmp-other"
prlink "$S2" acme/widgets 42 2026-01-03T00:00:00.000Z > "$FLEET_CLAUDE_PROJECTS/-tmp-other/$S2.jsonl"
printf 'partial line with no newline "type":"pr-link"' >> "$T1"
out=$("$F" pr-ledger backfill)
has "third backfill: the new session's row" "$out" "1 new row(s)"
out=$("$F" who-opened acme/widgets#42)
has "earliest link stays first" "$(printf '%s\n' "$out" | sed -n 2p)" "session $S1"
has "the later session is also linked" "$out" "also linked: lane - (claude)  session $S2"

# ---- the hook: exact role-file command, stubbed gh pr create
HOOKCMD=$(jq -r '.hooks.PostToolUse[] | select(.matcher == "Bash") | .hooks[0].command' "$SRC/roles/worker.claude.json")
has "worker role file has the Bash PostToolUse hook" "$HOOKCMD" "fleet_pr_ledger.py\" hook"
for role in auth browse decide learn listen outbox route watch; do
  eq "role $role has the same hook" "$(jq -r '.hooks.PostToolUse[] | select(.matcher == "Bash") | .hooks[0].command' "$SRC/roles/$role.claude.json")" "$HOOKCMD"
done
mkdir -p "$tmp/bin"
printf '#!/bin/sh\n[ "$1 $2" = "pr create" ] && { echo "Creating pull request for feature/x into main in acme/gadgets"; echo; echo "https://github.com/acme/gadgets/pull/5"; }\n' > "$tmp/bin/gh"
chmod +x "$tmp/bin/gh"
GHCMD='export GH_TOKEN=x; gh pr create --fill --title "t"'
ghout=$(PATH="$tmp/bin:$PATH" sh -c "$GHCMD")
hookjson() { jq -cn --arg c "$1" --arg o "$2" --arg s "$S2" --arg t "$tmp/projects/-tmp-other/$S2.jsonl" \
  '{hook_event_name:"PostToolUse",session_id:$s,transcript_path:$t,tool_name:"Bash",tool_input:{command:$c},tool_response:{stdout:$o,stderr:"",interrupted:false,isImage:false}}'; }
rolehook() { FLEET_MESH=$SRC/lib/fleet_mesh.py FLEET_NAME=hook-lane sh -c "$HOOKCMD"; }
out=$(hookjson "$GHCMD" "$ghout" | rolehook 2>&1); r=$?
eq "hook exits 0" "$r" 0
eq "hook prints nothing" "$out" ""
row=$(jq -c 'select(.repo == "acme/gadgets")' "$L")
eq "hook row: lane from FLEET_NAME" "$(printf '%s' "$row" | jq -r .lane)" hook-lane
eq "hook row: session from the hook JSON" "$(printf '%s' "$row" | jq -r .session_id)" "$S2"
eq "hook row: transcript from the hook JSON" "$(printf '%s' "$row" | jq -r .transcript)" "$tmp/projects/-tmp-other/$S2.jsonl"
eq "hook row: source hook, cli claude" "$(printf '%s' "$row" | jq -r '.source + " " + .cli')" "hook claude"
eq "hook row: number 5" "$(printf '%s' "$row" | jq -r .number)" 5
n0=$(wc -l < "$L" | tr -d ' ')
hookjson "$GHCMD" "$ghout" | rolehook
eq "same hook twice: no duplicate row" "$(wc -l < "$L" | tr -d ' ')" "$n0"
hookjson "gh pr view 5" "https://github.com/acme/gadgets/pull/6" | rolehook
hookjson "echo pr create" "https://github.com/acme/gadgets/pull/7" | rolehook
eq "a command that is not gh pr create records nothing" "$(wc -l < "$L" | tr -d ' ')" "$n0"
eq "no FLEET_MESH (not a lane): no-op, exit 0" "$(hookjson "$GHCMD" "https://github.com/acme/gadgets/pull/8" | env -u FLEET_MESH sh -c "$HOOKCMD"; echo "rc=$?")" "rc=0"
eq "bad JSON on stdin: exit 0" "$(printf 'not json pr create' | FLEET_MESH=$SRC/lib/fleet_mesh.py sh -c "$HOOKCMD"; echo "rc=$?")" "rc=0"
eq "no stray rows from the no-ops" "$(wc -l < "$L" | tr -d ' ')" "$n0"
# a backfill link from an earlier session for the same PR: the hook row still ranks first
prlink "$S1" acme/gadgets 5 2025-12-31T00:00:00.000Z >> "$T1.tmp"; printf '\n' >> "$T1"; cat "$T1.tmp" >> "$T1"; rm -f "$T1.tmp"
"$F" pr-ledger backfill >/dev/null
out=$("$F" who-opened acme/gadgets#5)
has "hook row ranks first" "$(printf '%s\n' "$out" | sed -n 2p)" "opened by: lane hook-lane (claude)  session $S2  [hook"
has "the backfill link is listed after it" "$out" "also linked: lane demo-lane (claude)  session $S1"

# ---- manual record for a lane with no hook (codex)
out=$(FLEET_NAME=cx-lane "$F" pr-ledger record https://github.com/acme/tools/pull/3)
has "record prints the row" "$out" "recorded acme/tools#3 lane=cx-lane session=$S3"
out=$("$F" who-opened acme/tools#3)
has "who-opened finds the manual row" "$out" "opened by: lane cx-lane (codex)  session $S3  [manual"

# ---- not found, bad ref
out=$("$F" who-opened acme/nothing#1); r=$?
eq "not found: exit 1" "$r" 1
has "not found: says so" "$out" "not in the PR ledger"
"$F" who-opened not-a-ref >/dev/null 2>&1; eq "bad ref: exit 2" "$?" 2

# ---- tick: once a day after a complete scan; FLEET_PR_LEDGER=off skips
eq "tick right after a complete scan: nothing" "$("$F" pr-ledger tick 2>&1)" ""
mkdir -p "$FLEET_CLAUDE_PROJECTS/-tmp-late"
prlink "$S3" acme/late 9 2026-02-01T00:00:00.000Z > "$FLEET_CLAUDE_PROJECTS/-tmp-late/$S3.jsonl"
eq "tick inside the day: still nothing" "$("$F" pr-ledger tick 2>&1)" ""
later=$(( $(date +%s) + 2 * 86400 ))
eq "FLEET_PR_LEDGER=off: nothing" "$(FLEET_NOW=$later FLEET_PR_LEDGER=off "$F" pr-ledger tick 2>&1)" ""
has "tick a day later: picks up the new link" "$(FLEET_NOW=$later "$F" pr-ledger tick 2>&1)" "pr-ledger: backfill +1 row(s)"
eq "tick again right after: nothing" "$(FLEET_NOW=$later "$F" pr-ledger tick 2>&1)" ""
# fleet tick itself runs it (no lanes in this roster are live; the table still prints)
prlink "$S3" acme/late 10 2026-02-02T00:00:00.000Z >> "$FLEET_CLAUDE_PROJECTS/-tmp-late/$S3.jsonl"
much=$(( later + 2 * 86400 ))
out=$(FLEET_NOW=$much FLEET_TMUX_SOCKET=fleet-test-pr-ledger-$$ "$F" tick 2>&1)
has "fleet tick runs the daily backfill" "$out" "pr-ledger: backfill +1 row(s)"
out=$(FLEET_NOW=$((much + 3 * 86400)) FLEET_TMUX_SOCKET=fleet-test-pr-ledger-$$ "$F" tick --no-hooks 2>&1)
hasnt "fleet tick --no-hooks skips it" "$out" "pr-ledger"

# ---- issue #1094: a create Claude moved to the background (or started there) has no pr-link record. The backfill takes
# the address from the command's output file
S4=44444444-4444-4444-8444-444444444444
AT=$(date -u +%Y-%m-%dT%H:%M:%S.000Z)
MV=$FLEET_CLAUDE_PROJECTS/-tmp-moved/$S4.jsonl; mkdir -p "${MV%/*}" "$tmp/tasks"
call() { # ID COMMAND
  jq -cn --arg i "$1" --arg c "$2" --arg s "$S4" --arg at "$AT" '{type:"assistant",sessionId:$s,timestamp:$at,message:{role:"assistant",content:[{type:"tool_use",id:$i,name:"Bash",input:{command:$c}}]}}' >> "$MV"; }
moved() { # ID: the result Claude writes when it moves the command
  jq -cn --arg i "$1" --arg o "$tmp/tasks/$1.output" --arg s "$S4" --arg at "$AT" '{type:"user",sessionId:$s,timestamp:$at,message:{role:"user",content:[{tool_use_id:$i,type:"tool_result",content:"Command was moved to the background",is_error:false}]},toolUseResult:{stdout:"",stderr:"",backgroundTaskId:$i,backgroundOutputPath:$o}}' >> "$MV"; }
nums() { jq -r --arg s "$S4" 'select(.session_id == $s) | "\(.number):\(.source)"' "$L" | sort | paste -sd, -; }
bf() { "$F" pr-ledger backfill > /dev/null; }
call t70 'gh pr create --title t'; bf; moved t70
printf 'Creating pull request for x into main in acme/widgets\n' > "$tmp/tasks/t70.output"
call t71 'gh pr create --title t || true'; moved t71
printf 'a pull request for branch "x" into branch "main" already exists:\nhttps://github.com/acme/widgets/pull/71\n\n[exited with code 0]\n' > "$tmp/tasks/t71.output"
call t72 'gh pr create --title t'; moved t72
printf 'pull request create failed: GraphQL: no commits between main and x, see https://github.com/acme/widgets/pull/72 (createPullRequest)\n\n[exited with code 1]\n' > "$tmp/tasks/t72.output"
call t77 'gh pr create || gh pr view --json url -q .url'; moved t77
printf 'a pull request for branch "x" into branch "main" already exists:\nhttps://github.com/acme/widgets/pull/77\nhttps://github.com/acme/widgets/pull/77\n\n[exited with code 0]\n' > "$tmp/tasks/t77.output"
call t73 'gh pr view 73'; moved t73
printf 'https://github.com/acme/widgets/pull/73\n\n[exited with code 0]\n' > "$tmp/tasks/t73.output"
call t74 'gh pr create --title t'; moved t74   # its output file is gone
bf
eq "moved create still running, failed ones and another command: no row" "$(nums)" ""
printf 'https://github.com/acme/widgets/pull/70\n\n[exited with code 0]\n' >> "$tmp/tasks/t70.output"
bf
eq "moved create that ended: the next backfill finds it, though the transcript did not grow" "$(nums)" "70:backfill"
eq "its row has the transcript" "$(jq -r 'select(.number == 70) | .transcript' "$L")" "$MV"
bf; eq "and only once" "$(nums)" "70:backfill"
eq "nothing is left to wait for" "$(jq -r --arg p "$MV" '.files[$p].wait // {} | length' "$FLEET_STATE/pr-ledger-scan.json")" 0
call t76 'gh pr create --title t'; moved t76; : > "$tmp/tasks/t76.output"; bf
eq "one that still runs is waited for" "$(jq -r --arg p "$MV" '.files[$p].wait | keys | join(",")' "$FLEET_STATE/pr-ledger-scan.json")" t76
FLEET_NOW=$(( $(date +%s) + 8 * 86400 )) "$F" pr-ledger backfill > /dev/null
eq "but not for more than a week" "$(jq -r --arg p "$MV" '.files[$p].wait // {} | length' "$FLEET_STATE/pr-ledger-scan.json")" 0
call t75 'gh pr create'; moved t75; printf 'https://github.com/acme/widgets/pull/75\n\n[exited with code 0]\n' > "$tmp/tasks/t75.output"
jq -cn --arg s "$S4" '{at:"2026-03-01T00:00:03Z",host:"github.com",repo:"acme/widgets",number:75,url:"https://github.com/acme/widgets/pull/75",lane:"m",cli:"claude",session_id:$s,transcript:"",source:"shim"}' >> "$L"
prlink "$S4" acme/widgets 75 2026-03-01T00:00:04.000Z >> "$MV"
bf; eq "a create the shim recorded gets no second row from the backfill" "$(nums)" "70:backfill,75:shim"

# the PR is open once gh printed its address alone on a line, whatever became of the rest
call t80 'gh pr create && npm test'; moved t80; printf 'https://github.com/acme/widgets/pull/80\nnot ok 1\n\n[exited with code 1]\n' > "$tmp/tasks/t80.output"
call t81 'gh pr create && gh pr checks --watch'; moved t81; printf 'https://github.com/acme/widgets/pull/81\n\n[killed]\n' > "$tmp/tasks/t81.output"
call t82 "gh  pr \\
  create"; moved t82; printf 'https://github.com/acme/widgets/pull/82\n' > "$tmp/tasks/t82.output"
call t83 'gh pr create'; moved t83; { printf 'https://github.com/acme/widgets/pull/83\n'; head -c 3000000 /dev/zero | tr '\0' x; printf '\n\n[exited with code 0]\n'; } > "$tmp/tasks/t83.output"
# records of another shape are skipped, and stop nothing
printf '%s\n' '{"type":"assistant","timestamp":7,"message":{"content":[{"type":"tool_use","id":"b1","name":"Bash","input":"gh pr create"}]}}' \
  '{"type":"user","message":{"content":[{"type":"tool_result","tool_use_id":["gh pr create"]}]}}' >> "$MV"
printf '%s\n' '{"type":"pr-link","sessionId":["x"],"prUrl":"https://github.com/a/b/pull/1","timestamp":"2026-02-01T00:00:00Z"}' \
  '{"type":"pr-link","sessionId":"x","prUrl":9}' '{"type":"pr-link","sessionId":"x","prUrl":"https://github.com/a/b/pull/1","timestamp":7}' \
  '{"type":"assistant","sessionId":["x"],"timestamp":"2026-02-01T00:00:00Z","message":{"content":[{"type":"tool_use","id":"b3","name":"Bash","input":{"command":"gh pr create"}}]}}' >> "$MV"
call b2 'gh pr create'; jq -c 'if .message.content[0].id? == "b2" then .timestamp = 7 else . end' "$MV" > "$tmp/mv" && cat "$tmp/mv" > "$MV"
bf; eq "a later step failed, a kill, no recorded end, a long output, odd records: all four found" "$(nums)" "70:backfill,75:shim,80:backfill,81:backfill,82:backfill,83:backfill"
eq "only the one without an end is still waited for" "$(jq -r --arg p "$MV" '.files[$p].wait // {} | keys | join(",")' "$FLEET_STATE/pr-ledger-scan.json")" t82
# a URL that another gh call printed is no opened PR, and a loop is not read (in a lane the shim has its PRs)
call t85 'gh pr view 85 --json url -q .url; gh pr create'; moved t85; printf 'https://github.com/acme/widgets/pull/85\n\n[exited with code 1]\n' > "$tmp/tasks/t85.output"
call t86 'for r in a b; do gh pr create -R $r; done'; moved t86; printf 'https://github.com/acme/widgets/pull/86\n' > "$tmp/tasks/t86.output"
bf; printf 'https://github.com/acme/widgets/pull/87\n\n[exited with code 0]\n' >> "$tmp/tasks/t86.output"; bf
eq "gh pr view and a failed create, a loop: no row" "$(nums | tr , "\n" | grep -E "^8[5-7]" | paste -sd, -)" ""
# which address the create printed, when other gh calls run in the same command
W=https://github.com/acme/widgets/pull
mix() { # NUMBER COMMAND OUTPUT: a moved command that has ended
  call "t$1" "$2"; moved "t$1"; printf "$3" > "$tmp/tasks/t$1.output"; }
mix 100 'gh pr create --fill && gh pr edit --add-label x' "$W/100\n\n[exited with code 1]\n"
mix 101 'gh pr create && gh pr view --json title && npm test' "$W/101\nnot ok\n\n[exited with code 1]\n"
mix 102 'gh pr create && gh pr checks --watch && gh pr view -q .url --json url' "$W/102\n\n[killed]\n"
mix 103 'gh pr create --body "uses gh api" && npm test' "$W/103\n\n[exited with code 1]\n"
mix 104 'gh pr view 904 --json url -q .url; gh pr create' "$W/904\n$W/104\n\n[exited with code 0]\n"
mix 105 'gh pr create; gh pr view 905 --json url -q .url' "$W/905\n\n[exited with code 0]\n"
mix 106 'gh pr create && gh pr comment 906 --body-file x 2>&1' "$W/106\n$W/906#issuecomment-1\n\n[exited with code 0]\n"
mix 107 'gh pr create && gh pr list --json url' "$W/107\n$W/907\n$W/908\n\n[exited with code 0]\n"
mix 108 'gh pr create; gh pr list --json url -q ".[].url"' "$W/909\n$W/910\n\n[exited with code 0]\n"
mix 109 'gh pr -R acme/widgets view 911 --json url -q .url; gh pr create' "$W/911\n\n[exited with code 1]\n"
mix 110 'gh -R acme/widgets pr view 912 --json url; gh pr create' "$W/912\n\n[exited with code 1]\n"
mix 111 'gh pr ls --json url; gh pr create' "$W/913\n\n[exited with code 1]\n"
mix 112 'gh pr -R acme/widgets create' "$W/112\n\n[exited with code 0]\n"
mix 113 'gh -R acme/widgets pr create' "$W/113\n\n[exited with code 0]\n"
mix 114 'gh pr new --fill' "$W/114\n\n[exited with code 0]\n"
mix 115 "$(printf 'gh pr create --body "$(cat <<'"'EOF'"'\nit'"'"'s like gh pr view 115\nEOF\n)" && npm test')" "$W/115\n\n[exited with code 1]\n"
# records that broke a whole run before it saved how far it had read
printf '%s\n' '{"type":"pr-link","sessionId":"x","prRepository":"a/b","prNumber":"x"}' '{"type":"pr-link","sessionId":"x","prRepository":"a/b","prNumber":[]}' '{"type":"pr-link","sessionId":"x","prRepository":"a/b","prNumber":1e999}' >> "$MV"
call t116 'gh pr create'; moved t116; sed 's#[^"]*/t116.output#/tmp/a\\u0000b#' "$MV" > "$tmp/mv"; cat "$tmp/mv" > "$MV"
call t117 'gh pr create'; moved t117; sed 's#[^"]*/t117.output#/tmp/a\\ud83d#' "$MV" > "$tmp/mv"; cat "$tmp/mv" > "$MV"
mix 118 'gh pr create' "$W/118\n\n[exited with code 0]\n"
eq "a backfill over odd records ends well" "$("$F" pr-ledger backfill > /dev/null 2>&1; echo $?)" 0
eq "with other gh calls in the command, only an address that must be the created PR (the shim has the rest)" "$(nums | tr , "\n" | sed 's/:.*//' | awk '$1 >= 100' | paste -sd, -)" \
  "100,101,102,103,106,107,112,113,114,115,118"
# after `;` or a new line a step also runs when the create failed; a captured address, a subshell and a loop are not read
mix 200 'url=$(gh pr create --fill); echo "$url"; gh pr checks "$url" --watch' "$W/200\n\n[exited with code 1]\n"
mix 201 'url=$(gh pr create --fill); echo "Opened $url"; gh pr checks "$url" --watch' "Opened $W/201\n\n[exited with code 0]\n"
mix 202 'url=$(gh pr create --fill) && gh pr comment "$url" --body "ready now"' "$W/202#issuecomment-9\n\n[exited with code 0]\n"
mix 203 'url="$(gh pr create --fill)" && echo "PR: $url" && gh pr merge "${url}" --auto --squash' "PR: $W/203\n\n[exited with code 0]\n"
mix 204 "$(printf 'gh pr create --fill\ngh pr checks --watch  # wait for the CI')" "$W/204\n\n[exited with code 1]\n"
mix 205 'gh pr create --fill; gh pr checks my-branch --watch' "$W/205\n\n[exited with code 1]\n"
mix 206 'PR=$(gh pr create --draft --fill); echo $PR; npm test && gh pr ready $PR' "$W/206\n\n[exited with code 1]\n"
mix 207 'for r in a b; do url=$(gh pr create -R acme/$r --fill); echo "$url"; gh pr edit "$url" --add-label x; done' "$W/207\n$W/208\n\n[exited with code 0]\n"
mix 209 '(cd a && gh pr create --fill) && (cd b && gh pr create --fill) && gh pr list --author @me --json url' "$W/209\n$W/210\n$W/920\n\n[exited with code 0]\n"
mix 211 'gh pr create --fill && gh pr checks --watch --interval 211' "$W/211\n\n[exited with code 0]\n"
mix 212 'gh pr list --limit 212 --json title; gh pr create --fill' "$W/212\n\n[exited with code 0]\n"
mix 213 'gh pr view 213 -R other/x --json title; gh pr create --fill' "$W/213\n\n[exited with code 0]\n"
mix 214 'url=$(gh pr create --fill) && gh pr view "$OLD" --json url -q .url && echo "$url"' "$W/921\n$W/214\n\n[exited with code 0]\n"
mix 215 "$(printf "gh pr create --title t -F - <<'EOF' ; gh pr view 922 --json url -q .url\nbody\nEOF")" "$W/922\n\n[exited with code 0]\n"
mix 216 "$(printf "gh pr create --title t -F - <<'EOF' && gh pr list --json url\nbody\nEOF")" "$W/216\n$W/923\n\n[exited with code 0]\n"
mix 217 'gh pr view "https://github.com/acme/widgets/pull/924" --json url -q .url; gh pr create --fill' "$W/924\n$W/217\n\n[exited with code 0]\n"
mix 218 'gh pr create --fill; n=$( gh pr view --json number -q .number )' "$W/218\n\n[exited with code 1]\n"
mix 219 'gh pr view --comments 925 --json url; gh pr create --fill' "$W/925\n\n[exited with code 1]\n"
bf; eq "the created PR is kept where it is sure, and never another" "$(nums | tr , "\n" | sed 's/:.*//' | awk '$1 >= 200' | paste -sd, -)" \
  "211"
# what looks like a create, or prints other PRs' addresses, must not add a row
mix 300 'gh release view v1; gh pr create --fill' "notes $W/930\n$W/931\n$W/300\n\n[exited with code 0]\n"
mix 301 'gh pr create --fill && gh issue comment 932 --body x' "$W/301\n$W/932\n\n[exited with code 0]\n"
mix 302 'gh pr create --fill && gh pr diff' "$W/302\n$W/933\n\n[exited with code 0]\n"
mix 303 'gh pr create --fill && gh run view 5 --log' "$W/303\n$W/934\n\n[exited with code 0]\n"
mix 304 'OLD="$(gh pr view 935 --json url -q .url)"; echo "$OLD"; gh pr create --fill' "$W/935\n\n[exited with code 1]\n"
mix 305 'bash -lc "gh pr view 936 --json url -q .url; gh pr create --fill"' "$W/936\n\n[exited with code 1]\n"
mix 306 "$(printf "# Don't wait\ngh pr view 937 --json url -q '.url'; gh pr create --fill")" "$W/937\n\n[exited with code 1]\n"
mix 307 'gh pr view --json url -q .url 2>/dev/null || gh pr create --fill' "$W/938\n\n[exited with code 0]\n"
mix 308 'if gh pr view --json url -q .url; then echo there; else gh pr create --fill; fi' "$W/939\nthere\n\n[exited with code 0]\n"
mix 309 "rg -n 'gh pr create' docs/" "$W/940\n\n[exited with code 0]\n"
mix 310 'gh pr create --dry-run --fill' "$W/941\n\n[exited with code 0]\n"
mix 311 'gh pr create >/tmp/u && gh pr edit "$OLD" --add-label x' "$W/942\n\n[exited with code 0]\n"
mix 312 'cat notes.md; gh pr create --fill' "$W/943\n$W/944\n$W/312\n\n[exited with code 0]\n"
mix 313 'GH_TOKEN=$(gh auth token) timeout 60 gh pr create --fill && npm test' "$W/313\nsee $W/945\n\n[exited with code 0]\n"
bf; eq "another gh call, a text that names a create, a dry run: only what is sure to be new" \
  "$(nums | tr , "\n" | sed 's/:.*//' | awk '$1 >= 300' | paste -sd, -)" "301,302,303,313"
# an address printed before the create, or by a step that also runs when the create failed, is another PR's
mix 400 'cat b.md && gh pr create --title x --body-file b.md && gh pr view --json state' "Stacked on\n$W/950\n$W/400\n\n[exited with code 0]\n"
call t401 'cat b.md; gh pr create --title x --body-file b.md'; moved t401; printf "Stacked on\n$W/951\n" > "$tmp/tasks/t401.output"
mix 402 'cat b.md; gh pr create --title x --body-file b.md' "$W/952\n\n[exited with code 1]\n"
mix 403 'git log -1 --format=%%b && git push && gh pr create --fill' "$W/953\n\n[exited with code 1]\n"
mix 404 "gh pr create --title 'Add retry for uploads' --body-file b.md && cat b.md" "$W/404\n$W/954\n\n[exited with code 0]\n"
mix 405 'url=$(gh pr create --title x --body-file b.md); echo "PR: $url"; cat b.md' "PR: $W/405\n$W/955\n\n[exited with code 0]\n"
mix 406 "gh pr create --fill && gh pr view --json number; gh pr list --json url --jq '.[].url'" "$W/956\n\n[exited with code 0]\n"
mix 407 "$(printf "cat > s.sh <<'EOF'\ngh pr create --fill\nEOF\nsleep 3; cat prs.txt")" "$W/957\n\n[exited with code 0]\n"
mix 408 'gh pr create --fill | tail -1 && cat b.md' "$W/958\n\n[exited with code 0]\n"
mix 409 'gh pr create --fill; cat b.md' "$W/959\n\n[exited with code 0]\n"
mix 410 'gh pr create --dry-run=true --fill' "$W/960\n\n[exited with code 0]\n"
mix 411 'gh pr create --fill; echo "$OLD"' "$W/961\n\n[exited with code 0]\n"
mix 412 'cat b.md & gh pr create --fill' "$W/962\n\n[exited with code 0]\n"
mix 413 "$(printf 'export GH_TOKEN=$(gh auth token --user x)\ncd /tmp/w && git add a.txt && git commit -qm "it is for you; cat b.md" && git push -u origin x 2>&1 && gh pr create --title "a \\"b\\"" --body "$(cat <<'"'EOF'"'\ndon'"'"'t (see) `x`; cat b.md\nEOF\n)" 2>&1 | tail -3')" "$W/413\n\n[exited with code 0]\n"
bf; eq "none of those is taken for the new PR, and a usual commit, push and create still is" \
  "$(nums | tr , "\n" | sed 's/:.*//' | awk '$1 >= 400 && $1 < 420' | paste -sd, -)" "404,413"
# what a second look at the command reader found: gh's error cut short, || before the create, steps that print an address,
# text a shell reads in another way, a create that opens nothing
AE='a pull request for branch "b" into branch "main" already exists:\n'
mix 420 'git push -u origin b && gh pr create --fill 2>&1 | tail -1' "$W/970\n\n[exited with code 0]\n"
mix 421 'git push || gh pr create --fill && gh pr view --json url -q .url' "$W/970\n\n[exited with code 0]\n"
mix 422 'glab mr merge 970 -y && glab mr create --fill' "$W/970\n\n[exited with code 1]\n"
mix 423 "git commit -m 'Follow-up to $W/970' && git push && gh pr create --fill && gh pr edit 970 --add-label x" "[b 1a2b3c] Follow-up to $W/970\n$W/423\n$W/970\n\n[exited with code 0]\n"
mix 424 "$(printf "set -x\ngh pr create --title x --body 'Stacked on\n$W/970\nx'")" "+ gh pr create --title x --body 'Stacked on\n$W/970\nx'\n$W/424\n\n[exited with code 0]\n"
n=425; while IFS= read -r c; do mix $n "$(printf '%b' "$c")" "$W/970\n\n[exited with code 0]\n"; n=$((n + 1)); done <<'CASES'
gh pr create --fill # opens it \\\ncat b.md
git commit -m a\\\\\ncat b.md\ngh pr create --fill
git commit -m fix\\ #12; cat b.md\ngh pr create --fill
gh pr create --title $'Don\\'t stop' --fill\ncat b.md # it's the base
gh pr create --fill # <<EOF\ncat b.md\nEOF
git commit -m "see <<EOF"\ncat b.md\nEOF\ngh pr create --fill
gh pr create --fill --base v2>/tmp/o && cat b.md
gh pr create --web && gh pr view 970 --json url -q .url
gh pr create -fw && cat b.md
gh pr create --help && cat b.md
gh pr create "--dry-run" --body-file b.md
D=--dry-run; gh pr create $D --body-file b.md
D=--dry-run; gh pr create "$D" --body-file b.md
gh pr create --fill | tail -3 b.md
gh pr create --fill 2>&1 | tail -3 && cat b.md
gh pr create --body "$(cat <<'EOF'\nx\nEOF\n)$(cat b.md >&2)" --fill
gh pr create --body "$(cat <<EOF\n$(cat b.md >&2)\nEOF\n)" --fill
git push `cat b.md >&2` && gh pr create --fill
CASES
# what a third look found: the command's own text printed back, git options that print lines of files, more ways to say --web
n=460; while IFS= read -r c; do mix $n "$(printf '%b' "$c")" "$W/970\n\n[exited with code 1]\n"; n=$((n + 1)); done <<CASES
cd . && gh pr create --title "Fix pager" --body "\$(cat <<'EOF'\nFix it (see #12)\n\nStacked on:\n$W/970\nEOF\n)" 2>&1 | tail -5
git add -A && git commit -m "Fix it" "Follow-up to:\n$W/970\n\nmore" && git push -u origin b && gh pr create --title t --body x
export GIT_TRACE=1 && git add -A && git commit -m x && gh pr create --fill
GH_DEBUG=api gh pr create --fill
git add -p && git commit -m x && gh pr create --fill
git commit -v --dry-run && gh pr create --fill
git commit -vv -m x\ngh pr create --fill
git commit --amend --allow-empty && gh pr create --fill
git commit && gh pr create --fill
git add \$OPTS && gh pr create --fill
gh pr create -w=true && gh pr view 970 --json url -q .url
gh pr create -wBv2 && gh pr view 970 --json url -q .url
export GH_REPO=acme/widgets && git commit -m "Fix it" "Stacked on\nhttps://github.com/\$GH_REPO/pull/970\n" && gh pr create --fill
export && gh pr create --fill
export GH_REPO=acme/widgets && git push origin "Stacked on\nhttps://github.com/\$GH_REPO/pull/970\n" && gh pr create --fill
export GH_REPO=acme/widgets && cd "Stacked on\nhttps://github.com/\$GH_REPO/pull/970\n" && gh pr create --fill
git push origin \$'x\\\\nhttps://github.com/acme/widg\\\\x65ts/pull/970\\\\n' && gh pr create --fill
export GH_REPO=acme/widgets && git commit -F "Fix it\n\nStacked on\nhttps://github.com/\$GH_REPO/pull/970\n" && gh pr create --fill
git commit -F "Fix it\nhttps://github.com/"acme"/widgets/pull/970\n" && gh pr create --fill
git commit --amend --file= && gh pr create --fill
git commit --amend -F "" && gh pr create --fill
CASES
mix 479 'git commit -m x; gh pr create --fill' "a\r$W/970\r\n one\n $W/970\n two\n\n[exited with code 1]\n"
mix 481 'git add -A && git commit -m "Fix it" && git push -u origin "$BRANCH" && gh pr create --fill' "$W/481\n\n[exited with code 0]\n"
mix 480 "$(printf "git add -A . && git commit -am '- fix it' -- a.txt && git commit --amend -m 'fix it' && git push --force-with-lease && gh pr create --title t --body 'Stacked on\n$W/970\n'")" "error: 'Stacked on\n$W/970\n'\n$W/480\n\n[exited with code 0]\n"
# a commit hook (commitlint) prints the whole message, also one from a file or from the commit before
mix 482 'git add f && git commit -F ../msg.txt && git push -u origin HEAD && gh pr create --fill' "feat: x\nStacked on:\n$W/970\n$W/482\n\n[exited with code 0]\n"
mix 483 'git commit --file=../msg.txt && gh pr create --fill' "x\nStacked on:\n$W/970\n\n[exited with code 1]\n"
mix 484 'git commit --amend --no-edit && git push --force-with-lease && gh pr create --fill' "feat: x\nStacked on:\n$W/970\n$W/484\n\n[exited with code 0]\n"
mix 485 "$(printf "git commit -m 'feat: x\nStacked on:\n$W/970' && git push && gh pr create --fill")" "feat: x\nStacked on:\n$W/970\n$W/485\n\n[exited with code 0]\n"
# a git hook prints what it likes before the create runs: the message out of a variable, an earlier message, a PR list
mix 486 'git commit -m "$MSG" && gh pr create --fill' "Stacked on:\n$W/970\n$W/486\n\n[exited with code 0]\n"
mix 487 "$(printf 'git commit -m "$(cat <<EOF\nx\n$MSG\nEOF\n)"; gh pr create --fill')" "x\n$W/970\n\n[exited with code 1]\n"
mix 488 'git push -u origin f && gh pr create --fill' "$W/970\n$W/488\n\n[exited with code 0]\n"
mix 489 "git add a && git commit -m 'fix' && gh pr create --fill" "$W/970\npull request create failed\n\n[exited with code 1]\n"
mix 490 'git push && gh pr create --fill && gh pr checks --watch' "$W/970\n$W/490\n\n[exited with code 0]\n"
mix 491 'git push && gh pr create --fill && gh pr checks --watch' "$W/491\n\n[exited with code 0]\n"
mix 492 'git push && gh pr create --fill && npm test' "$W/970\n\n[exited with code 1]\n"
mix 493 'git push && gh pr create --fill' "$W/970\n\n[killed]\n"
mix 494 'git push && gh pr create --fill' "$W/970\n"
mix 495 'git push && gh pr create --fill 2>&1 | tail -3' "$W/970\npull request create failed: no commits\n\n[exited with code 0]\n"
mix 496 'git push && gh pr create --fill 2>&1 | tail -3' "$W/970\n$W/496\n\n[exited with code 0]\n"
mix 497 'git commit -qm x && gh pr create --fill 2>/dev/null | tail -3' "$W/970\n\n[exited with code 0]\n"
mix 498 'git commit -qm x && timeout 9 gh pr create --fill | tail -3' "$W/970\n\n[exited with code 0]\n"
mix 499 'git push && gh pr create --fill' "$W/970\n !499 x\n $W/499\n\n[exited with code 0]\n"
G=https://gitlab.com/acme/widgets/-/merge_requests
mix 500 'glab mr create --fill --yes' "$G/970\n$G/500\n\n[exited with code 0]\n"   # --fill pushes: its hook prints first
mix 501 'glab mr create --fill --yes' "$G/970\n\n[exited with code 1]\n"
mix 502 'git push && gh pr create --fill && gh pr create -B v2 --fill 2>&1 | tail -3' "$W/970\n$W/502\n$AE$W/502\n\n[exited with code 0]\n"
call t503 'git push && gh pr create --fill && gh pr checks --watch'; moved t503  # over 1 MB in bytes, not in characters
python3 -c 'import sys; w = sys.argv[1]; print(w + "/970"); print("  \u2713 parses a url (2 ms)\n" * 42000 + w + "/503"); print("x" * 79 + "\n" + ("y" * 79 + "\n") * 1100 + "\n[exited with code 0]")' "$W" > "$tmp/tasks/t503.output"
# without 2>&1 glab's error is not in the pipe: it is written before what tail prints, and the hook's address ends the output
mix 504 'glab mr create --fill --yes | tail -3' "ERROR: 409\nStacked on:\n$G/970\n\n[exited with code 0]\n"
mix 505 'glab mr create --fill --yes 2>&1 | tail -3' "Stacked on:\n$G/970\n$G/505\n\n[exited with code 0]\n"
mix 506 $'glab mr create --fill --yes 2>&1 \\\n  | tail -3' "Stacked on:\n$G/970\n$G/506\n\n[exited with code 0]\n"
mix 450 'git push 2>&1 && gh pr create --fill 2>&1 | tail -3' "$AE$W/970\n\n[exited with code 0]\n"
mix 451 'cd "$W" && git add -A && git commit -q -m "Fix it (#12); see <<EOF" && git push -u origin b && gh pr create -R acme/widgets --title "Don'"'"'t stop" --body-file /tmp/b.md 2>&1 | tail -5' "$W/451\n\n[exited with code 0]\n"
bf; eq "nor any of these; the new PR's own line and a usual tail are read" \
  "$(nums | tr , "\n" | sed 's/:.*//' | awk '$1 >= 420' | paste -sd, -)" "423,451,480,481,482,484,485,486,488,491,496,500,505,506"
python3 - "$SRC/lib" <<'PY' || fails=$((fails + 1))
import sys, time
sys.path.insert(0, sys.argv[1])
import fleet_pr_ledger as L
n = 50000
for t in ("<<" + "a" * n, "<<" + "a" * (n // 2) + "\nab" * (n // 6), "gh pr create --body '" + "std::cout <<x <<y;\n" * (n // 20) + "'",
          'gh pr create --body "$(cat <<EOF\n' + "EO\n" * (n // 3), '"' + "\\" * n, "'a'" * (n // 3) + "#", "\\\n" * (n // 2) + "#", "a " * (n // 2),
          "gh pr create -" + "w" * n + "1", "a=1 " * (n // 2) + "gh pr create", "GH_TOKEN=1 " * (n // 9) + "gh pr create", "gh pr create | tail -" + "9" * n):
    t0 = time.process_time(); L.tracked(t); took = time.process_time() - t0
    if took > 1:
        print("FAIL a long command is read quickly (%.1f s: %r)" % (took, t[:30])); sys.exit(1)
print("ok   a long command is read quickly")
PY
# a subagent's command: its own file, the session's id and transcript
main=$MV; MV=${main%.jsonl}/subagents/agent-a1.jsonl; mkdir -p "${MV%/*}"
call t84 'gh pr create'; moved t84; printf 'https://github.com/acme/widgets/pull/84\n\n[exited with code 0]\n' > "$tmp/tasks/t84.output"
bf; eq "a subagent's moved create is its session's" "$(jq -r 'select(.number == 84) | "\(.session_id) \(.transcript)"' "$L")" "$S4 $main"

# ---- privacy: nothing here pushes the ledger, and it lives only under FLEET_STATE
eq "pr-ledger path is under FLEET_STATE" "$("$F" pr-ledger path)" "$L"

[ "$fails" = 0 ] && echo "ALL PASS" || { echo "$fails FAILED"; exit 1; }

#!/usr/bin/env bash
# Tests for issue #346: `fleet inbox poll`, the INBOX desk's sources part (lib/fleet_inbox.py). Temp FLEET_STATE and
# FLEET_CONFIG_DIR; every source is a fake script under $T that prints JSONL from a local file, so no mail or chat app
# is ever touched. No tmux. INBOX_TEST_FLEET: run against an older tree for a red run. Exit 1 on any FAIL.
set -u
HERE=$(cd "$(dirname "$0")" && pwd -P)
FLEET=${INBOX_TEST_FLEET:-$HERE/../bin/fleet}
T=$(mktemp -d "${TMPDIR:-/tmp}/inboxtest.XXXXXX")
export FLEET_STATE=$T/state
export FLEET_CONFIG_DIR=$T/config
unset FLEET_ROLE FLEET_NAME TMUX FLEET_INBOX_CONFIG FLEET_ROLES_FILE FLEET_INBOX_TOML_SUBSET
mkdir -p "$FLEET_STATE" "$FLEET_CONFIG_DIR" "$T/src"
cleanup() {
  local rc=$?
  # poll kills a hung fake source's group; if it did not, kill the sleeping child here so it never outlives the test
  [ -s "$T/hang.pid" ] && kill -KILL "$(cat "$T/hang.pid")" 2>/dev/null
  rm -rf "${T:?}"
  exit "$rc"
}
trap cleanup EXIT

FAILS=0
t() { local label=$1; shift; if "$@" >/dev/null 2>&1; then echo "PASS $label"; else echo "FAIL $label"; FAILS=$((FAILS+1)); return 1; fi; }
eq() { if [ "$2" = "$3" ]; then echo "PASS $1"; else echo "FAIL $1 (expected '$2', got '$3')"; FAILS=$((FAILS+1)); fi; }
has() { printf '%s' "$1" | grep -qF -- "$2"; }
hasnot() { ! printf '%s' "$1" | grep -qF -- "$2"; }
count() { printf '%s\n' "$1" | grep -c "^INBOX $2 " || true; }  # INBOX item lines of one source
CFG=$FLEET_CONFIG_DIR/inbox.toml

ctl=$(FAILS=0; eq "inner" a b; echo "inner_fails=$FAILS")
t "control: a failing check prints FAIL and counts it" bash -c 'printf "%s" "$1" | grep -q "^FAIL inner" && printf "%s" "$1" | grep -q "inner_fails=1"' _ "$ctl"

# ---- fake sources: each prints its data file; the hung one sleeps in a child, as a real export script might
cat > "$T/src/cat-src" <<'EOF'
#!/usr/bin/env bash
cat "$1"
EOF
cat > "$T/src/hang-src" <<'EOF'
#!/usr/bin/env bash
echo '{"id":"never","body":"printed before the hang"}'
sleep 300 &
echo $! > "$(dirname "$0")/../hang.pid"
wait
EOF
cat > "$T/src/fail-src" <<'EOF'
#!/usr/bin/env bash
echo "mailbox locked" >&2
exit 3
EOF
chmod +x "$T/src/"*
MAIL=$T/mail.jsonl CHAT=$T/chat.jsonl
cat > "$MAIL" <<'EOF'
{"id":"m1","category":"task","time":"2026-01-02T03:04:05Z","from":"Alice Example <alice@example.com>","subject":"rollout plan","body":"can you look at\nthe rollout plan today","thread":"t1","link":"https://mail.example.com/m1"}
{"id":"m2","category":"task","time":"2026-01-02T03:05:00Z","from":"bob@example.com","subject":"lunch","body":"lunch?","thread":"t2","link":"https://mail.example.com/m2"}
{"id":"m30","time":"2026-01-02T03:06:00Z","from":"carol@example.com","subject":"logs","body":"see the logs","thread":"t3","link":"https://mail.example.com/m30"}
EOF
cat > "$CHAT" <<'EOF'
{"id":"c1","category":"task","time":"2026-01-02T04:00:00Z","from":"Dana Example","chat":"build team","body":"the build is green","thread":"th1","link":"https://chat.example.com/c1"}
{"id":"c2","time":"2026-01-02T04:01:00Z","from":"Erin Example","chat":"build team","body":"nice","thread":"th1","link":"https://chat.example.com/c2"}
EOF
write_cfg() { # mail script, chat script, mail timeout
  printf '[sources.mail]\ncmd = ["%s", "%s"]\ntimeout = %s\n\n[sources.chat]\ncmd = ["%s", "%s"]  # chat cache export\n' \
    "$1" "$MAIL" "${3:-20}" "$2" "$CHAT" > "$CFG"
}
poll() { "$FLEET" inbox poll "$@" 2>"$T/err"; }

# ---- (1) no config: each source skipped with a one-line note, nothing printed, exit 0
out=$(poll); rc=$?
eq "no config: exit 0" 0 "$rc"
eq "no config: no item lines" "" "$out"
t "no config: mail skip note" grep -q "^INBOX-SKIP mail no source configured" "$T/err"
t "no config: chat skip note" grep -q "^INBOX-SKIP chat no source configured" "$T/err"
eq "no config: exactly two notes" 2 "$(wc -l < "$T/err" | tr -d ' ')"

# ---- (2) first poll prints every message, second prints none
write_cfg "$T/src/cat-src" "$T/src/cat-src"
out=$(poll); rc=$?
eq "first poll: exit 0" 0 "$rc"
eq "first poll: 3 mail lines" 3 "$(count "$out" mail)"
eq "first poll: 2 chat lines" 2 "$(count "$out" chat)"
line=$(printf '%s\n' "$out" | grep '^INBOX mail m1 ')
eq "mail line format" 'INBOX mail m1 2026-01-02T03:04:05Z from="Alice Example <alice@example.com>" subject="rollout plan" :: can you look at the rollout plan today' "$line"
t "chat line says chat=" has "$out" 'INBOX chat c1 2026-01-02T04:00:00Z from="Dana Example" chat="build team" :: the build is green'
t "seen file for mail exists" test -s "$FLEET_STATE/inbox-poll/seen-mail.jsonl"
eq "seen file is mode 600" 600 "$(stat -c %a "$FLEET_STATE/inbox-poll/seen-mail.jsonl" 2>/dev/null || stat -f %Lp "$FLEET_STATE/inbox-poll/seen-mail.jsonl")"
eq "inbox state dir is mode 700" 700 "$(stat -c %a "$FLEET_STATE/inbox-poll" 2>/dev/null || stat -f %Lp "$FLEET_STATE/inbox-poll")"
t "seen file keeps ids, never bodies" bash -c '! grep -q "rollout plan" "$1"' _ "$FLEET_STATE/inbox-poll/seen-mail.jsonl"
out=$(poll); rc=$?
eq "second poll: exit 0" 0 "$rc"
eq "second poll: nothing new" "" "$out"

# ---- (3) a new message prints once
echo '{"id":"m4","category":"task","time":"2026-01-02T05:00:00Z","from":"frank@example.com","subject":"new one","body":"fresh"}' >> "$MAIL"
out=$(poll)
eq "new message: 1 line" 1 "$(printf '%s\n' "$out" | grep -c '^INBOX ')"
t "new message: it is m4" has "$out" "INBOX mail m4 "
eq "after it: nothing new" "" "$(poll)"

# ---- (4) --json: one object per line with thread and link and the whole body; --no-mark leaves seen alone
echo '{"id":"c3","category":"task","time":"2026-01-02T06:00:00Z","from":"Gus Example","chat":"build team","body":"line one\nline two","thread":"th1","link":"https://chat.example.com/c3"}' >> "$CHAT"
out=$(poll --source chat --json --no-mark)
eq "json: one line" 1 "$(printf '%s\n' "$out" | grep -c .)"
eq "json: fields" 'chat c3 2026-01-02T06:00:00Z Gus Example build team th1 https://chat.example.com/c3' \
  "$(printf '%s' "$out" | jq -r '[.source,.id,.time,.from,.chat,.thread,.link]|join(" ")')"
eq "json: whole body kept" 'line one
line two' "$(printf '%s' "$out" | jq -r .body)"
eq "no-mark: still new next time" 1 "$(count "$(poll --source chat)" chat)"
eq "then marked" "" "$(poll --source chat)"

# ---- (5) --source mail polls only mail
echo '{"id":"c4","category":"task","from":"Hal Example","chat":"build team","body":"only chat"}' >> "$CHAT"
echo '{"id":"m50","category":"task","from":"ivy@example.com","subject":"only mail","body":"mail"}' >> "$MAIL"
out=$(poll --source mail)
eq "source mail: 1 mail line" 1 "$(count "$out" mail)"
eq "source mail: no chat line" 0 "$(count "$out" chat)"
eq "chat c4 still waits" 1 "$(count "$(poll --source chat)" chat)"

# ---- (6) a bad JSON line is skipped and counted; the good ones print
printf 'not json\n{"no":"id"}\n[1,2]\n{"id":"m6","category":"task","from":"jo@example.com","subject":"after junk","body":"ok"}\n' >> "$MAIL"
out=$(poll --source mail); rc=$?
eq "bad lines: exit 0" 0 "$rc"
eq "bad lines: good line still prints" 1 "$(count "$out" mail)"
t "bad lines: m6 printed" has "$out" "INBOX mail m6 "
t "bad lines: warning counts 3" grep -q "^INBOX-WARN mail skipped 3 bad line(s)" "$T/err"

# ---- (7) a hung source times out with INBOX-ERR; the other source still prints; its seen file is untouched
echo '{"id":"c5","category":"task","from":"Kim Example","chat":"build team","body":"while mail hangs"}' >> "$CHAT"
write_cfg "$T/src/hang-src" "$T/src/cat-src" 1
before=$(cat "$FLEET_STATE/inbox-poll/seen-mail.jsonl")
start=$(date +%s)
out=$(poll); rc=$?
took=$(( $(date +%s) - start ))
eq "hung: exit 0" 0 "$rc"
t "hung: INBOX-ERR mail timed out" has "$out" "INBOX-ERR mail timed out after 1s"
t "hung: chat still prints c5" has "$out" "INBOX chat c5 "
t "hung: the half-printed mail line is not shown" hasnot "$out" "INBOX mail never"
t "hung: done within 15s (timeout 1s), not the 300s sleep" test "$took" -lt 15
eq "hung: mail seen file untouched" "$before" "$(cat "$FLEET_STATE/inbox-poll/seen-mail.jsonl")"
hpid=$(cat "$T/hang.pid" 2>/dev/null)
t "hung: the source wrote its sleeping child's pid" test -n "$hpid"
t "hung: the sleeping grandchild was killed with its group" bash -c '! kill -0 "$1" 2>/dev/null' _ "${hpid:-0}"

eq "seen state lives in inbox-poll/, never the mesh inbox/ dir" "" "$(ls "$FLEET_STATE/inbox" 2>/dev/null)"
echo '{"id":"c7","category":"task","from":"Ned Example","chat":"build team","body":"json while mail hangs"}' >> "$CHAT"
out=$(poll --json); rc=$?
eq "hung --json: exit 0" 0 "$rc"
eq "hung --json: every stdout line is JSON" "" "$(printf '%s\n' "$out" | grep . | while IFS= read -r l; do printf '%s' "$l" | jq -e . >/dev/null 2>&1 || echo "$l"; done)"
eq "hung --json: the error is an object" "mail timed out after 1s" "$(printf '%s\n' "$out" | jq -r 'select(.error) | .source + " " + .error')"
eq "hung --json: chat c7 still prints" c7 "$(printf '%s\n' "$out" | jq -r 'select(.source == "chat") | .id')"

# ---- (8) a failing source: INBOX-ERR with its exit code and last stderr line; chat unaffected
write_cfg "$T/src/fail-src" "$T/src/cat-src"
echo '{"id":"c6","category":"task","from":"Lee Example","chat":"build team","body":"while mail fails"}' >> "$CHAT"
out=$(poll)
t "failing: INBOX-ERR mail exit 3" has "$out" "INBOX-ERR mail exit 3: mailbox locked"
t "failing: chat prints c6" has "$out" "INBOX chat c6 "
write_cfg "$T/missing-src" "$T/src/cat-src"
out=$(poll)
t "missing command: INBOX-ERR mail cannot run" has "$out" "INBOX-ERR mail cannot run"

# ---- (9) a bad config: exit 2 with the problem named; the subset parser (python3 without tomllib) reads the same file
printf '[sources.mail]\ncmd = "a string"\n' > "$CFG"
out=$("$FLEET" inbox poll 2>&1); rc=$?
eq "bad config: exit 2" 2 "$rc"
t "bad config: names cmd" has "$out" "cmd must be a non-empty list of strings"
write_cfg "$T/src/cat-src" "$T/src/cat-src"
echo '{"id":"m7","category":"task","from":"max@example.com","subject":"subset","body":"parsed without tomllib"}' >> "$MAIL"
out=$(FLEET_INBOX_TOML_SUBSET=1 poll --source mail); rc=$?
eq "subset parser: exit 0" 0 "$rc"
t "subset parser: m7 printed" has "$out" "INBOX mail m7 "

# only the subset parser refuses a list spread over lines; tomllib (the control, 3.11+) reads it
printf '[sources.mail]\ncmd = [\n  "%s",\n  "%s",\n]\n' "$T/src/cat-src" "$MAIL" > "$CFG"
out=$(FLEET_INBOX_TOML_SUBSET=1 "$FLEET" inbox poll --source mail 2>&1); rc=$?
eq "subset parser: multi-line list exits 2" 2 "$rc"
t "subset parser: names the one-line rule" has "$out" "a list must open and close on one line"
if python3 -c 'import tomllib' 2>/dev/null; then
  out=$("$FLEET" inbox poll --source mail 2>&1); rc=$?
  eq "tomllib control: multi-line list reads, exit 0" 0 "$rc"
fi

# ---- (10) path prints the config file next to roles.toml
eq "path" "$CFG" "$("$FLEET" inbox path 2>&1)"

# ---- (11) unlabelled no-reply goes in the default digest regardless of wording
write_cfg "$T/src/cat-src" "$T/src/cat-src"
echo '{"id":"d-plain","from":"no-reply@example.com","body":"Your domain expires in 3 days"}' >> "$MAIL"
echo '{"id":"d-action","from":"no-reply@example.com","body":"Pay by Friday","category":"deadline"}' >> "$MAIL"
out=$(poll --json)
eq "no-reply: only the explicit deadline prints at once" d-action "$(printf '%s\n' "$out" | jq -r 'select((.id // "") | startswith("d-")) | .id')"
out=$("$FLEET" inbox what-changed --json)
eq "no-reply: default digest shows the unlabelled item" d-plain "$(printf '%s\n' "$out" | jq -r 'select(.id) | .id')"

echo "fails=$FAILS"
[ "$FAILS" = 0 ]

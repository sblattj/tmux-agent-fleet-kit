# Sourced by test/test_lifecycle*.sh after they set up T, the private tmux server and cleanup: the check helpers,
# the fixture helpers, the fake opencode server and the codex goals db. Not a test file on its own.
FAILS=0
t() { # label cmd...
  local label=$1; shift
  if "$@" >/dev/null 2>&1; then echo "PASS $label"; else echo "FAIL $label"; FAILS=$((FAILS+1)); return 1; fi
}
eq() { # label expected actual
  if [ "$2" = "$3" ]; then echo "PASS $1"; else echo "FAIL $1 (expected '$2', got '$3')"; FAILS=$((FAILS+1)); fi
}
neq() { # label unwanted actual
  if [ "$2" != "$3" ]; then echo "PASS $1"; else echo "FAIL $1 (did not want '$2')"; FAILS=$((FAILS+1)); fi; }
has() { printf '%s' "$1" | grep -qF -- "$2"; }
hasnt() { ! printf '%s' "$1" | grep -qF -- "$2"; }

# ---- helpers
uid() { printf '00000000-0000-4000-8000-%012d' "$1"; }
ago() { python3 -c 'import sys,time;print(int(time.time())-int(sys.argv[1]))' "$1"; }
iso_ago() { python3 -c 'import sys,time;print(time.strftime("%Y-%m-%dT%H:%M:%SZ",time.gmtime(time.time()-int(sys.argv[1]))))' "$1"; }
reset_state() {
  rm -rf "$FLEET_STATE" ; mkdir -p "$FLEET_STATE/inbox"; printf '{}\n' > "$FLEET_STATE/roster.json"
  local w
  for w in $(tm list-windows -t "$FLEET_TMUX_SESSION" -F '#{window_id} #{window_name}' | grep -v ' home$' | cut -d' ' -f1); do tm kill-window -t "$w"; done
}
mkwin() { # name [cmd]: a window started the way the launcher starts lane NAME (issue #388: that is how the kit knows it)
  mkdir -p "$FLEET_STATE/launch"
  printf 'exec sh -c %q\n' "${2:-sleep 300}" > "$FLEET_STATE/launch/$1.sh"
  tm new-window -d -P -F '#{pane_id}' -t "$FLEET_TMUX_SESSION:" -n "$1" "bash $(printf %q "$FLEET_STATE/launch/$1.sh")"
}
addlane() { # name cli role sid pane [extra-json]
  local extra=${6:-'{}'} t2
  t2=$(mktemp "$T/r.XXXXXX")
  jq --arg n "$1" --arg c "$2" --arg r "$3" --arg s "$4" --arg p "$5" --arg d "$W" --argjson x "$extra" \
    '.[$n] = ({name:$n,cli:$c,role:$r,mode:"goal",pane:$p,session_id:(if $s=="" then null else $s end),port:null,dir:$d,model:"opus",pid:null,at:"2026-01-01T00:00:00Z"} + $x)' \
    "$FLEET_STATE/roster.json" > "$t2" && mv "$t2" "$FLEET_STATE/roster.json"
}
cfix() { mkdir -p "$FLEET_CLAUDE_HOME/projects/slug"; cp "$FIX/$1.jsonl" "$FLEET_CLAUDE_HOME/projects/slug/$2.jsonl"; }
kfix() { # fixture sid [no-session-json]: a kiro session dir under KIRO_HOME (cwd-hash dir is arbitrary)
  local d=$KIRO_HOME/sessions/h$(printf '%s' "$2" | cksum | cut -d' ' -f1)/$2
  mkdir -p "$d"; cp "$FIX/$1.jsonl" "$d/messages.jsonl"
  [ -n "${3:-}" ] || sed "s/sess_KSID/$2/" "$FIX/kiro-session.json" > "$d/session.json"
  printf '%s' "$d"
}
afix() { # fixture cid: an agy conversation transcript under FLEET_AGY_HOME (both file names, like agy 1.5)
  local d=$FLEET_AGY_HOME/antigravity-cli/brain/$2/.system_generated/logs
  mkdir -p "$d"; cp "$FIX/$1.jsonl" "$d/transcript_full.jsonl"; cp "$FIX/$1.jsonl" "$d/transcript.jsonl"
  printf '%s' "$d"
}
epoch() { python3 -c 'import sys,calendar,time;print(calendar.timegm(time.strptime(sys.argv[1],"%Y-%m-%dT%H:%M:%SZ")))' "$1"; }
ticks() { "$LC" tick --json; }
field() { # name field
  ticks | jq -r --arg n "$1" --arg f "$2" '.[]|select(.name==$n)|.[$f]'
}
inbox_line() { # name secs-ago
  mkdir -p "$FLEET_STATE/inbox"
  printf '{"id":"m1","at":"%s","from":"X","to":"%s","text":"hi"}\n' "$(iso_ago "$2")" "$1" >> "$FLEET_STATE/inbox/$1.jsonl"
}

# ---- opencode fake server
cat > "$T/oc_server.py" <<'PY'
import json, sys, http.server
from loopback_httpd import Server  # copied next to this file: no reverse DNS lookup at bind (#367)
sess = [
 {"id": "ses_oa", "directory": "/work", "title": "a", "time": {"created": 1, "updated": 1000}, "metadata": {"goal": {"state": "complete"}}},
 {"id": "ses_ob", "directory": "/work", "title": "b", "time": {"created": 2, "updated": 1000}, "metadata": {"goal": {"state": "active"}}},
 {"id": "ses_oc", "directory": "/work", "title": "c", "time": {"created": 3, "updated": 1000}, "metadata": {"goal": {"state": "paused"}}},
 {"id": "ses_od", "directory": "/work", "title": "d", "time": {"created": 4, "updated": 1000}, "metadata": {}},
 # the goal plugin's real shape (issue #125): no session metadata, the goal status is the title's leading icon
 {"id": "ses_ti", "directory": "/work", "title": "\u25b6 Goal: ship it", "time": {"created": 5, "updated": 1000}, "metadata": None},
 {"id": "ses_td", "directory": "/work", "title": "\u2713 Goal: ship it", "time": {"created": 6, "updated": 1000}, "metadata": None},
 {"id": "ses_tp", "directory": "/work", "title": "\u23f8 Goal: ship it", "time": {"created": 7, "updated": 1000}, "metadata": None},
 {"id": "ses_tb", "directory": "/work", "title": "\u26d4 Goal: ship it", "time": {"created": 8, "updated": 1000}, "metadata": None},
 {"id": "ses_tn", "directory": "/work", "title": "plain title", "time": {"created": 9, "updated": 1000}, "metadata": None},
 {"id": "ses_oe", "directory": "/work", "title": "e", "time": {"created": 10, "updated": 1000}, "metadata": {"goal": {"state": "completed"}}},
 # a title that only mentions an icon later on is no goal
 {"id": "ses_tm", "directory": "/work", "title": "why \u25b6 shows", "time": {"created": 11, "updated": 1000}, "metadata": None},
]
# an old session: GET /session/<id> serves it, the newest-100 /session list does not hold it
old = {"id": "ses_old", "directory": "/work", "title": "\u25b6 Goal: old", "time": {"created": 0, "updated": 1000}, "metadata": None}
msgs = [{"info": {"role": "user"}, "parts": [{"type": "text", "text": "Add dark mode"}]},
        {"info": {"role": "assistant"}, "parts": [{"type": "text", "text": "Dark mode added."},
                                                  {"type": "tool", "state": {"input": {"filePath": "/work/ui.css"}}}]}]
class H(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        if self.path == "/session":
            body = sess
        elif self.path == "/session/ses_ocomp/message":
            import os
            done = os.path.exists(sys.argv[1] + ".compacted")
            body = msgs + ([{"info": {"role": "assistant", "summary": True, "mode": "compaction", "time": {"completed": 5}}, "parts": []}] if done else [])
        elif self.path == "/session/ses_ocfail/message":  # issue #604: an aborted compact, completed with error set
            import os
            failed = os.path.exists(sys.argv[1] + ".failed")
            body = msgs + ([{"info": {"role": "assistant", "summary": True, "mode": "compaction", "time": {"completed": 5},
                                      "error": {"name": "MessageAbortedError", "data": {}}}, "parts": []}] if failed else [])
        elif self.path.startswith("/session/") and self.path.endswith("/message"):
            body = msgs
        elif self.path.startswith("/session/") and self.path.count("/") == 2:
            sid = self.path.split("/")[2]
            hit = [x for x in sess + [old] if x["id"] == sid]
            if not hit:
                self.send_response(404); self.end_headers(); return
            body = hit[0]
        else:
            self.send_response(404); self.end_headers(); return
        b = json.dumps(body).encode()
        self.send_response(200); self.send_header("Content-Type", "application/json"); self.end_headers(); self.wfile.write(b)
    def log_message(self, *a): pass
s = Server(("127.0.0.1", 0), H)
open(sys.argv[1], "w").write(str(s.server_address[1]))
s.serve_forever()
PY
cp "$HERE/loopback_httpd.py" "$T/"
python3 "$T/oc_server.py" "$T/oc_port" >/dev/null 2>&1 &
SRVPID=$!
for _ in 1 2 3 4 5 6 7 8 9 10; do [ -s "$T/oc_port" ] && break; sleep 1; done
OCPORT=$(cat "$T/oc_port" 2>/dev/null || echo 0)
t "opencode fake server is up" test "$OCPORT" != 0

# ---- codex goals db
python3 - "$CODEX_HOME/goals_1.sqlite" <<'PY'
import sqlite3, sys
c = sqlite3.connect(sys.argv[1])
c.execute("create table thread_goals(thread_id text, goal_id text, objective text, status text)")
for tid, st in (("cx-a", "complete"), ("cx-b", "active"), ("cx-c", "paused"), ("cx-e", "blocked"), ("cx-f", "usage_limited")):
    c.execute("insert into thread_goals values(?,?,?,?)", (tid, "g-" + tid, "obj", st))
c.commit()
PY

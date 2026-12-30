#!/usr/bin/env bash
# test_update_green_only.sh: `fleet update --green-only` takes the newest newer tag whose Linux CI passed, installs the
# commit it checked, and changes nothing when it can't read the CI results in full. A local bare origin with v0.8.1
# (installed), v0.9.0 and v0.10.0, file:// check-run fixtures and a local HTTP stub in place of the GitHub API. Never
# touches the network, the real HOME or ~/.local/bin. One PASS/FAIL line per assertion; exit 1 on any FAIL.
# FLEET_TEST_ROOT=<an older kit tree> runs the same checks against that tree (the red half of red/green).
set -u
HERE=$(cd "$(dirname "$0")" && pwd -P)
ROOT=${FLEET_TEST_ROOT:-$(cd "$HERE/.." && pwd -P)}
tmp=$(mktemp -d "${TMPDIR:-/tmp}/fleet-test-update-green.XXXXXX"); tmp=$(cd "$tmp" && pwd -P)
stub_pid=
trap '[ -z "$stub_pid" ] || kill "$stub_pid" 2>/dev/null; rm -rf "${tmp:?}"' EXIT
export TMUX_TMPDIR=$tmp/tmux; mkdir -p "$TMUX_TMPDIR"; unset TMUX
fails=0
pass() { printf 'PASS %s\n' "$1"; }
fail() { printf 'FAIL %s\n' "$1"; fails=$((fails + 1)); }
eq() { if [ "$2" = "$3" ]; then pass "$1"; else fail "$1 (want '$3' got '$2')"; fi; }
has() { case $2 in *"$3"*) pass "$1" ;; *) fail "$1 (no '$3' in: $(printf '%s' "$2" | tail -5))" ;; esac; }
hasnt() { case $2 in *"$3"*) fail "$1 ('$3' in: $(printf '%s' "$2" | tail -5))" ;; *) pass "$1" ;; esac; }

export HOME=$tmp/home; mkdir -p "$HOME"
export GIT_AUTHOR_NAME=t GIT_AUTHOR_EMAIL=t@example.invalid GIT_COMMITTER_NAME=t GIT_COMMITTER_EMAIL=t@example.invalid
export GIT_CONFIG_NOSYSTEM=1 FLEET_UPDATE_TIMEOUT=10
for v in ${!FLEET_@}; do case $v in FLEET_UPDATE_TIMEOUT) ;; *) unset "$v" ;; esac; done
export FLEET_UI_PAGES=off
unset CODEX_HOME CLAUDE_CONFIG_DIR KIRO_HOME OPENCODE_CONFIG OPENCODE_CONFIG_DIR
. "$HERE/no_host_roles.sh"; export FLEET_SCHEDULE_SPAWN=0
unset XDG_CONFIG_HOME XDG_STATE_HOME XDG_DATA_HOME XDG_CACHE_HOME FLEET_CONFIG_DIR
export no_proxy='127.0.0.1' NO_PROXY='127.0.0.1'
PFX=$tmp/prefix; export FLEET_PREFIX=$PFX
g() { git -C "$1" "${@:2}"; }

# ---- fixture: this kit's tree as v0.8.1, v0.9.0 and v0.10.0 on a bare origin; the install knows only v0.8.1
src=$tmp/src; mkdir -p "$src"
(cd "$ROOT" && tar --exclude .git --exclude __pycache__ -cf - .) | (cd "$src" && tar -xf -)
g "$src" init -q -b main; printf '0.8.1\n' > "$src/VERSION"
g "$src" add -A; g "$src" commit -q -m c1; g "$src" tag -a v0.8.1 -m v0.8.1
git init -q --bare -b main "$tmp/origin.git"; g "$src" remote add origin "$tmp/origin.git"
g "$src" push -q origin main v0.8.1
inst=$tmp/inst; git clone -q "$tmp/origin.git" "$inst"
for v in 0.9.0 0.10.0; do
  printf '%s\n' "$v" > "$src/VERSION"; g "$src" commit -q -am "c$v"; g "$src" tag -a "v$v" -m "v$v"
done
g "$src" push -q origin main v0.9.0 v0.10.0
mkdir -p "$PFX/bin"; ln -s "$inst/bin/fleet" "$PFX/bin/fleet"
F=$PFX/bin/fleet
c9=$(g "$src" rev-parse 'v0.9.0^{commit}'); c10=$(g "$src" rev-parse 'v0.10.0^{commit}')
head0=$(g "$inst" rev-parse HEAD)
refs0=$(g "$inst" for-each-ref)
unchanged() { eq "$1: HEAD unchanged" "$(g "$inst" rev-parse HEAD)" "$head0"; }
untouched() { unchanged "$1"; eq "$1: refs unchanged" "$(g "$inst" for-each-ref)" "$refs0"; eq "$1: tree clean" "$(g "$inst" status --porcelain)" ""; }

# check-run fixtures: runs <dir under commits/> <name> <id> <status> <conclusion> ...
api=$tmp/api
runs() {
  local at=$1 sep="" body="" n=0; shift
  while [ "$#" -ge 4 ]; do
    body="$body$sep{\"id\":$2,\"name\":\"$1\",\"status\":\"$3\",\"conclusion\":\"$4\"}"; sep=","; n=$((n + 1)); shift 4
  done
  mkdir -p "$api/commits/$at"; printf '{"total_count":%s,"check_runs":[%s]}\n' "$n" "$body" > "$api/commits/$at/check-runs"
}
L1='suite (ubuntu-latest, 1/2)' L2='suite (ubuntu-latest, 2/2)' M1='suite (macos-latest, 1/2)'
helper() { python3 -B "$ROOT/lib/fleet_update_green.py" --api "$@" 2>"$tmp/err"; }
TE() { env FLEET_UPDATE_API="file://$api" "$@"; }

# ---- the helper on its own
# v0.10.0: Linux part 2 failed (macOS green does not count); v0.9.0: part 1 failed once, its rerun (higher id) passed
for at in v0.10.0 "$c10"; do runs "$at" "$L1" 10 completed success "$L2" 11 completed failure "$M1" 12 completed success; done
for at in v0.9.0 "$c9"; do
  runs "$at" "$L1" 5 completed failure "$L1" 7 completed success "$L2" 6 completed success "$M1" 8 completed failure
done
out=$(helper "file://$api" v0.10.0 v0.9.0); rc=$?
eq "helper: exit 0 when a tag is green" "$rc" 0
eq "helper: picks v0.9.0 (v0.10.0 is red on Linux)" "$out" v0.9.0
has "helper: says why v0.10.0 was skipped" "$(cat "$tmp/err")" "v0.10.0 skipped: Linux parts not green: 2/2 completed/failure"
has "helper: the newest attempt of a part wins" "$(cat "$tmp/err")" "v0.9.0: all 2 Linux parts green"
out=$(helper "file://$api" v0.10.0); eq "helper: none green: exit 3" "$?" 3
helper "file://$tmp/no-api" v0.10.0 >/dev/null; eq "helper: API unreadable: exit 1" "$?" 1
runs v1.0.0 "$L1" 1 completed success
helper "file://$api" v1.0.0 >/dev/null; eq "helper: a missing Linux part is not green" "$?" 3
has "helper: names the missing part" "$(cat "$tmp/err")" "Linux parts missing: [2] of 2"
runs v1.0.1 "$M1" 1 completed success
helper "file://$api" v1.0.1 >/dev/null; eq "helper: no Linux runs at all is not green" "$?" 3
runs v1.0.4 'suite (ubuntu-latest, 0/0)' 1 completed success
helper "file://$api" v1.0.4 >/dev/null; eq "helper: a part 0 of 0 is not green" "$?" 3
runs v1.0.5 "$L1" 1 completed '\u001b[31mred' "$L2" 2 completed success
helper "file://$api" v1.0.5 >/dev/null; hasnt "helper: no escape bytes from the API reach the terminal" "$(cat "$tmp/err")" "$(printf '\033')"
runs v1.0.2 "$L1" 1 in_progress null "$L2" 2 completed success
out=$(helper "file://$api" v1.0.2 v0.9.0); eq "helper: a run still going: exit 4" "$?" 4
eq "helper: a run still going: no older tag is picked" "$out" ""
runs v1.0.3 "$L1" 1 in_progress null "$L2" 2 completed failure
helper "file://$api" v1.0.3 >/dev/null; eq "helper: a failed part counts even with another still going" "$?" 3

# ---- fleet update --green-only --check: reports the green tag, writes nothing
out=$(TE "$F" update --check 2>&1); has "plain --check offers the newest tag" "$out" "update available: v0.8.1 -> v0.10.0"
out=$(TE "$F" update --green-only --check 2>&1); eq "--green-only --check: exit 0" "$?" 0
has "--green-only --check offers v0.9.0" "$out" "update available: v0.8.1 -> v0.9.0"
has "--green-only --check says which release it skipped and why" "$out" "v0.10.0 skipped: Linux parts not green"
untouched "--green-only --check"
out=$(TE "$F" update --green-only --dry-run 2>&1); eq "--green-only --dry-run: exit 0" "$?" 0
has "--green-only --dry-run previews v0.9.0" "$out" "dry run: v0.8.1 -> v0.9.0, nothing changed"
unchanged "--green-only --dry-run"
eq "--green-only --dry-run: refs unchanged" "$(g "$inst" for-each-ref)" "$refs0"
eq "--green-only --dry-run: tree clean" "$(g "$inst" status --porcelain)" ""

# ---- refusals
out=$(TE "$F" update --green-only --to v0.9.0 2>&1); eq "--green-only with --to: exit 2" "$?" 2
has "--green-only with --to: says why" "$out" "can't go with --to"
for bad in 0 abc -1 1.5; do
  out=$(TE env FLEET_UPDATE_GREEN_MAX=$bad "$F" update --green-only 2>&1); eq "GREEN_MAX=$bad: exit 2" "$?" 2
  has "GREEN_MAX=$bad: says what it wants" "$out" "FLEET_UPDATE_GREEN_MAX must be a number"
done
untouched "bad GREEN_MAX"
out=$(TE env FLEET_UPDATE_GREEN_MAX= "$F" update --green-only --check 2>&1)
has "empty GREEN_MAX means the default" "$out" "update available: v0.8.1 -> v0.9.0"
out=$(TE env FLEET_UPDATE_GREEN_MAX=1 "$F" update --green-only --check 2>&1); eq "GREEN_MAX=1: exit 0" "$?" 0
has "GREEN_MAX=1: only the newest is looked at" "$out" "none of the 1 newest releases after v0.8.1 is green on Linux CI"
out=$(env FLEET_UPDATE_API="file://$tmp/no-api" "$F" update --green-only 2>&1); eq "CI results unreadable: exit 1" "$?" 1
has "CI results unreadable: refused, nothing changed" "$out" "--green-only can't read the CI results"
untouched "CI results unreadable"
mkdir -p "$tmp/copy"; (cd "$src" && tar --exclude .git -cf - .) | (cd "$tmp/copy" && tar -xf -)
out=$(TE env FLEET_PREFIX="$tmp/copy-prefix" bash "$tmp/copy/bin/fleet-update" --green-only 2>&1); eq "copied tree: exit 1" "$?" 1
has "copied tree: says it needs a Git checkout" "$out" "--green-only requires a Git checkout"
runs "$c10" "$L1" 10 queued null "$L2" 11 completed success
out=$(TE "$F" update --green-only 2>&1); eq "newest still running: exit 1" "$?" 1
has "newest still running: says so" "$out" "the CI of a newer release is still running"
untouched "newest still running"

# ---- answers that can't be trusted, from a local HTTP stub
cat > "$tmp/stub.py" <<'EOF'
import http.server, json, subprocess, sys, time
from loopback_httpd import ThreadingServer  # copied next to this file: no reverse DNS lookup at bind (#367)
portfile, origin, other = sys.argv[1:4]


def part(i, k, n=2, conclusion="success"):
    return {"id": i, "name": f"suite (ubuntu-latest, {k}/{n})", "status": "completed", "conclusion": conclusion}


class H(http.server.BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def send(self, body, code=200, kind="application/json", length=None):
        self.send_response(code)
        self.send_header("Content-Type", kind)
        self.send_header("Content-Length", str(len(body) if length is None else length))
        self.end_headers()
        self.wfile.write(body)

    def answer(self, total, runs):
        self.send(json.dumps({"total_count": total, "check_runs": runs}).encode())

    def do_GET(self):
        mode = self.path.split("/")[1]
        page = int(self.path.rsplit("page=", 1)[-1]) if "page=" in self.path else 1
        hundred = [part(page * 1000 + i, 1 + i % 2) for i in range(100)]
        green = [part(1, 1), part(2, 2)]
        if mode == "html":
            self.send(b"<html>Sign in to the proxy</html>", kind="text/html")
        elif mode == "list":
            self.send(b"[1, 2]")
        elif mode == "empty-object":
            self.send(b"{}")
        elif mode == "string-runs":
            self.send(b'{"total_count": 1, "check_runs": ["x"]}')
        elif mode == "bad-id":
            self.answer(1, [dict(part(1, 1), id="1")])
        elif mode == "cut-body":
            self.send(b'{"total_count": 2, "check_', length=4000)
        elif mode == "page-missing":
            self.answer(250, hundred if page < 3 else [])
        elif mode == "too-many-pages":
            self.answer(9999, hundred)
        elif mode == "total-shrinks":
            self.answer(150 if page == 1 else 0, hundred if page == 1 else [])
        elif mode == "trickle":
            self.send_response(200)
            self.send_header("Content-Length", "1000")
            self.end_headers()
            try:
                for _ in range(60):
                    self.wfile.write(b" ")
                    self.wfile.flush()
                    time.sleep(0.5)
            except OSError:
                pass
        elif mode == "ratelimit":
            if page == 1:
                self.answer(150, hundred)
            else:
                self.send(b'{"message": "API rate limit exceeded"}', code=403)
        elif mode == "seven-pages":
            self.answer(650, hundred if page < 7 else hundred[:50])
        elif mode == "tag-moves":
            subprocess.run(["git", "-C", origin, "tag", "-f", "-a", "v0.10.0", "-m", "moved", other], check=True,
                           stdout=subprocess.DEVNULL)
            self.answer(2, green)
        else:
            self.send(b"{}", code=404)


s = ThreadingServer(("127.0.0.1", 0), H)
with open(portfile, "w") as f:
    f.write(str(s.server_address[1]))
s.serve_forever()
EOF
cp "$HERE/loopback_httpd.py" "$tmp/"
python3 -B "$tmp/stub.py" "$tmp/port" "$tmp/origin.git" "$c9" 2>"$tmp/stub.err" & stub_pid=$!
for _ in $(seq 1 200); do [ -s "$tmp/port" ] && break; sleep 0.05; done
url=http://127.0.0.1:$(cat "$tmp/port")
for mode in html list empty-object string-runs bad-id cut-body page-missing too-many-pages total-shrinks ratelimit not-found; do
  out=$(env FLEET_UPDATE_API="$url/$mode" "$F" update --green-only 2>&1); eq "$mode: exit 1" "$?" 1
  has "$mode: refused" "$out" "--green-only can't read the CI results"
  hasnt "$mode: no traceback" "$out" "Traceback"
  untouched "$mode"
done
out=$(env FLEET_UPDATE_API="$url/seven-pages" "$F" update --green-only --check 2>&1)
has "more than five pages are all read" "$out" "update available: v0.8.1 -> v0.10.0"

# a server that keeps sending slowly: the whole request has the deadline, not each read
start=$SECONDS
out=$(env FLEET_UPDATE_API="$url/trickle" FLEET_UPDATE_TIMEOUT=3 "$F" update --green-only 2>&1); eq "trickle: exit 1" "$?" 1
has "trickle: refused" "$out" "--green-only can't read the CI results"
if [ $((SECONDS - start)) -lt 25 ]; then pass "trickle: gave up within the deadline"; else fail "trickle: took $((SECONDS - start))s"; fi
untouched "trickle"
# the values plain update takes for FLEET_UPDATE_TIMEOUT work here too (bounded() reads them with perl)
for t in 20s 0; do
  out=$(env FLEET_UPDATE_API="$url/seven-pages" FLEET_UPDATE_TIMEOUT=$t "$F" update --green-only --check 2>&1); eq "FLEET_UPDATE_TIMEOUT=$t: exit 0" "$?" 0
  has "FLEET_UPDATE_TIMEOUT=$t: offers the green tag" "$out" "update available: v0.8.1 -> v0.10.0"
  hasnt "FLEET_UPDATE_TIMEOUT=$t: no traceback" "$out" "Traceback"
done

# ---- the tag moves after its commit was checked: the unchecked commit is not installed
out=$(env FLEET_UPDATE_API="$url/tag-moves" FLEET_UPDATE_GREEN_MAX=6 "$F" update --green-only 2>&1); rc=$?
eq "tag moved during the check: exit 1" "$rc" 1
has "tag moved during the check: says so" "$out" "moved during the update"
has "tag moved during the check: the rerun hint keeps --green-only" "$out" "rerun fleet update --green-only"
unchanged "tag moved during the check"
g "$tmp/origin.git" fetch -q "$src" '+refs/tags/v0.10.0:refs/tags/v0.10.0'
g "$inst" tag -d v0.9.0 >/dev/null 2>&1; g "$inst" tag -d v0.10.0 >/dev/null 2>&1

# ---- nothing newer is green: stays put
for at in "$c10" "$c9"; do runs "$at" "$L1" 5 completed failure "$L2" 6 completed success; done
out=$(TE "$F" update --green-only --check 2>&1); eq "none green: exit 0" "$?" 0
has "none green: says so" "$out" "none of the 2 newest releases after v0.8.1 is green on Linux CI"
has "none green: already at v0.8.1" "$out" "already at v0.8.1"
untouched "none green"

# ---- the real update moves to the green tag, not the newest; the fixtures are keyed by commit, not by tag name
rm -rf "${api:?}"
runs "$c10" "$L1" 10 completed success "$L2" 11 completed failure
runs "$c9" "$L1" 7 completed success "$L2" 6 completed success
out=$(TE "$F" update --green-only 2>&1); eq "--green-only update: exit 0" "$?" 0
has "--green-only update: v0.8.1 -> v0.9.0" "$out" "updated: v0.8.1 -> v0.9.0"
eq "--green-only update: HEAD is the commit that was checked" "$(g "$inst" rev-parse HEAD)" "$c9"

[ "$fails" = 0 ] || { printf '%s FAIL\n' "$fails"; exit 1; }
echo "all PASS"

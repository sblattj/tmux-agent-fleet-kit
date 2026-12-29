#!/usr/bin/env bash
# test_show_hold_iterm_excalidraw.sh: issue #857. `fleet show --hold` draws again when a client attaches late or the
# pane resizes (a kitty upload goes out once, so a late viewer saw a blank box), FLEET_GFX=iterm (OSC 1337 through
# tmux passthrough, never picked by auto), `fleet show DRAWING.excalidraw` (built-in SVG export, rsvg-convert to PNG,
# --section by name or number, --sections, the SVG fallback with no rsvg-convert) and --full (zoom the pane, undone
# when a --hold ends). With the real chafa it also measures what a late client receives: kitty upload bytes with and
# without --hold, and the OSC 1337 bytes of iterm mode. Throwaway tmux server (tmux -L), stub chafa and rsvg-convert,
# temp state; never the live fleet. Exit 1 on any FAIL.
set -u
for v in $(env | sed -n 's/^\(FLEET_[A-Za-z0-9_]*\)=.*/\1/p'); do unset "$v"; done
. "$(dirname "$0")/no_host_roles.sh"  # issue #255: the drop above also drops run_all.py's host roles.toml shield
unset TMUX TMUX_PANE TERM_PROGRAM KITTY_WINDOW_ID
HERE=$(cd "$(dirname "$0")" && pwd -P)
ROOT=$(cd "$HERE/.." && pwd -P)
FLEET=$ROOT/bin/fleet
T=$(mktemp -d "${TMPDIR:-/tmp}/fleetshowhold.XXXXXX")
S=showhold-$$
export FLEET_STATE=$T/state FLEET_TMUX_SOCKET=$S  # on a Mac with the kit installed, a copy without its own is refused (#1140)
. "$(dirname "$0")/reap_run_procs.sh"  # issue #110: reap what outlives the tmux server
cleanup() {
  local rc=$?
  touch "$T/stop-clients"
  kill_own_tmux "$S" || rc=1  # #305: a refused kill fails the test, never leaks silently
  reap_run_procs "$T"; rm -rf "${T:?}"
  exit "$rc"
}
trap cleanup EXIT

FAILS=0
t() { local label=$1; shift
  if "$@" >/dev/null 2>&1; then echo "PASS $label"; else echo "FAIL $label"; FAILS=$((FAILS+1)); return 1; fi; }
has() { printf '%s' "$1" | grep -qF -- "$2"; }
hasnot() { ! printf '%s' "$1" | grep -qF -- "$2"; }
waitfor() { # seconds cmd...: poll the condition every 0.1 s, at most that long
  local n=$(( $1 * 10 )) i=0; shift
  while [ $i -lt $n ]; do "$@" >/dev/null 2>&1 && return 0; sleep 0.1; i=$((i+1)); done
  "$@" >/dev/null 2>&1
}

# ---- control: the harness reports a failing check
ctl=$(FAILS=0; t "inner" false; echo "inner_fails=$FAILS")
t "control: a failing check prints FAIL and counts it" bash -c 'printf "%s" "$1" | grep -q "^FAIL inner" && printf "%s" "$1" | grep -q "inner_fails=1"' _ "$ctl"

# ---- fixtures: a real 16x16 PNG, a scene with two frames and a scene-kit zone, stub chafa and rsvg-convert
IMG=$T/chart.png
python3 - "$IMG" <<'EOF'
import struct, sys, zlib
w = h = 16
raw = b"".join(b"\x00" + b"".join(bytes((x * 16, y * 16, 200)) for x in range(w)) for y in range(h))
def chunk(k, d): return struct.pack(">I", len(d)) + k + d + struct.pack(">I", zlib.crc32(k + d) & 0xffffffff)
open(sys.argv[1], "wb").write(b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", w, h, 8, 2, 0, 0, 0)) + chunk(b"IDAT", zlib.compress(raw)) + chunk(b"IEND", b""))
EOF
SCENE=$T/flow.excalidraw
cat > "$SCENE" <<'EOF'
{"type": "excalidraw", "version": 2, "appState": {"viewBackgroundColor": "#ffffff"}, "elements": [
 {"id": "f1", "type": "frame", "x": 0, "y": 0, "width": 400, "height": 300, "name": "Intake"},
 {"id": "f2", "type": "frame", "x": 600, "y": 0, "width": 400, "height": 300, "name": "Review"},
 {"id": "z1", "type": "rectangle", "x": 0, "y": 500, "width": 400, "height": 200, "customData": {"zone": true}, "strokeColor": "#868e96", "backgroundColor": "#f1f3f5"},
 {"id": "zt", "type": "text", "x": 10, "y": 510, "width": 120, "height": 25, "text": "Ops zone", "fontSize": 20, "fontFamily": 2},
 {"id": "r1", "type": "rectangle", "x": 40, "y": 40, "width": 160, "height": 60, "roundness": {"type": 3}, "backgroundColor": "#a5d8ff"},
 {"id": "r1t", "type": "text", "x": 60, "y": 58, "width": 120, "height": 25, "text": "queue <in>", "fontSize": 20, "fontFamily": 3, "containerId": "r1", "textAlign": "center"},
 {"id": "e1", "type": "ellipse", "x": 640, "y": 40, "width": 120, "height": 80},
 {"id": "d1", "type": "diamond", "x": 800, "y": 40, "width": 100, "height": 100, "strokeStyle": "dashed"},
 {"id": "a1", "type": "arrow", "x": 200, "y": 70, "width": 440, "height": 10, "points": [[0, 0], [440, 10]], "endArrowhead": "arrow"},
 {"id": "gone", "type": "rectangle", "x": 5000, "y": 5000, "width": 10, "height": 10, "isDeleted": true}
], "files": {}}
EOF
mkdir -p "$T/bin"
CLOG=$T/chafa.log RLOG=$T/rsvg.log
cat > "$T/bin/chafa" <<EOF
#!/usr/bin/env bash
printf 'CHAFA %s\n' "\$*" >> "$CLOG"
printf 'CHAFA-DREW\n'
EOF
cat > "$T/bin/rsvg-convert" <<EOF
#!/usr/bin/env bash
# stub rsvg-convert: log argv, keep a copy of the SVG it was given, write a PNG header to -o
printf 'RSVG %s\n' "\$*" >> "$RLOG"
out= prev= svg=
for a in "\$@"; do [ "\$prev" = -o ] && out=\$a; case \$a in *.svg) svg=\$a ;; esac; prev=\$a; done
cp "\$svg" "$T/last.svg"
printf '\211PNG\r\n\032\n' > "\$out"
w=\$(printf '%s\n' "\$@" | sed -n '/^-w\$/{n;p;}' | head -1)
[ -z "\$w" ] || head -c "\$w" /dev/zero >> "\$out"   # the PNG grows with -w, so a narrower export is smaller
EOF
chmod +x "$T/bin/chafa" "$T/bin/rsvg-convert"
STUB=$T/bin/chafa RSTUB=$T/bin/rsvg-convert
nt() { env -u TMUX -u TMUX_PANE -u TERM_PROGRAM -u KITTY_WINDOW_ID FLEET_CHAFA_BIN=$STUB FLEET_RSVG_BIN=$RSTUB FLEET_SHOW_SIZE=40x12 "$@"; }

# ======================================================== 1. Excalidraw: sections, export, zoom
out=$(nt "$FLEET" show "$SCENE" --sections 2>&1)
t "--sections lists the frames and the zone, top to bottom then left to right (got: $(echo $out))" test "$out" = "$(printf '1\tIntake\t400x300\n2\tReview\t400x300\n3\tOps zone\t400x200')"
: > "$CLOG"; : > "$RLOG"
out=$(nt TERM=xterm-256color "$FLEET" show "$SCENE" 2>"$T/e1"); err=$(cat "$T/e1")
t "whole drawing: exported to PNG" has "$err" "fleet-show: excalidraw exported to PNG"
t "whole drawing: rsvg-convert -w 2400 on the SVG" grep -q "^RSVG -w 2400 .*/drawing.svg -o .*/drawing.png$" "$RLOG"
t "whole drawing: chafa draws the exported PNG" grep -q "^CHAFA -f symbols .*/drawing.png$" "$CLOG"
t "whole drawing: viewBox covers every live element plus 20 px (deleted ones left out)" grep -q 'viewBox="-20 -20 1040 740"' "$T/last.svg"
t "whole drawing: default text line names the drawing" bash -c 'test "$(printf "%s\n" "$1" | tail -1)" = "excalidraw: flow.excalidraw"' _ "$out"
for k in "<rect" "<ellipse" "<polygon" "<polyline" ">Intake</text>" ">queue &lt;in&gt;</tspan>" "stroke-dasharray"; do
  t "whole drawing: the SVG has $k" grep -qF -- "$k" "$T/last.svg"
done
out=$(nt TERM=xterm-256color "$FLEET" show "$SCENE" --section review 2>"$T/e2"); err=$(cat "$T/e2")
t "--section by name (case-insensitive): viewBox is the Review frame plus 20 px" grep -q 'viewBox="580 -20 440 340"' "$T/last.svg"
t "--section: stderr names the section" has "$err" "section: Review"
t "--section: the text line says the section" bash -c 'test "$(printf "%s\n" "$1" | tail -1)" = "excalidraw: flow.excalidraw (section: Review)"' _ "$out"
nt "$FLEET" show "$SCENE" --section 3 >/dev/null 2>&1
t "--section by number: 3 is the zone" grep -q 'viewBox="-20 480 440 240"' "$T/last.svg"
out=$(nt "$FLEET" show "$SCENE" --section 9 2>&1); rc=$?
t "--section 9: exit 2, out of range (rc=$rc)" bash -c '[ "$1" = 2 ] && printf "%s" "$2" | grep -q "^FAIL section 9 is out of range: this drawing has 3"' _ "$rc" "$out"
out=$(nt "$FLEET" show "$SCENE" --section i 2>&1); rc=$?
t "--section matching two names: exit 2 and both named (rc=$rc)" bash -c '[ "$1" = 2 ] && printf "%s" "$2" | grep -q "matches 2 sections: Intake; Review"' _ "$rc" "$out"
out=$(nt "$FLEET" show "$IMG" --section 1 2>&1); rc=$?
t "--section on a PNG: exit 2" bash -c '[ "$1" = 2 ] && printf "%s" "$2" | grep -q "take an .excalidraw drawing"' _ "$rc" "$out"
: > "$CLOG"
err=$(nt FLEET_RSVG_BIN=$T/no-such-rsvg "$FLEET" show "$SCENE" 2>&1 >/dev/null)
t "no rsvg-convert: says so and hands chafa the SVG" bash -c 'printf "%s" "$1" | grep -q "no PNG export" && grep -q "^CHAFA .*/drawing.svg$" "$2"' _ "$err" "$CLOG"
t "the export's temp dir is removed after a draw" bash -c '! ls -d "${TMPDIR:-/tmp}"/fleet-show.* 2>/dev/null | grep -q .'
printf '{"elements": "no"}' > "$T/bad.excalidraw"
out=$(nt "$FLEET" show "$T/bad.excalidraw" 2>&1); rc=$?
t "a file that is not a scene: exit 2 with one FAIL line (rc=$rc)" bash -c '[ "$1" = 2 ] && printf "%s" "$2" | grep -q "^FAIL .*not an Excalidraw scene"' _ "$rc" "$out"

# ======================================================== 2. iterm mode
# fleet show writes the OSC 1337 sequence itself (chafa's iterm output ignores --passthrough tmux and is a raw TIFF)
printf '%s\n' 'import base64, sys' 'img, cols, rows, text, tmux = sys.argv[1:6]' 'b = open(img, "rb").read()' \
  'name = base64.b64encode(img.rsplit("/", 1)[-1].encode()).decode()' \
  'body = "]1337;File=name=%s;size=%d;inline=1;width=%s;height=%s;preserveAspectRatio=1:%s" % (name, len(b), cols, rows, base64.b64encode(b).decode())' \
  'seq = ("\x1bPtmux;\x1b\x1b" + body + "\x07\x1b\\") if tmux == "1" else ("\x1b" + body + "\x07")' \
  'sys.stdout.buffer.write((text + "\n" + seq).encode())' > "$T/iterm_expect.py"
: > "$CLOG"
nt FLEET_GFX=iterm "$FLEET" show "$IMG" --text 'chart sum' > "$T/it.out" 2> "$T/it.err"
python3 "$T/iterm_expect.py" "$IMG" 40 9 'chart sum' 0 > "$T/it.want"
t "FLEET_GFX=iterm -> mode=iterm" grep -qF "fleet-show: mode=iterm (FLEET_GFX=iterm)" "$T/it.err"
t "iterm, no tmux: stdout is the text line, then ESC ] 1337;File=...:<the PNG, base64> BEL, byte for byte" cmp -s "$T/it.out" "$T/it.want"
t "iterm: chafa is not run" test ! -s "$CLOG"
err=$(nt FLEET_GFX=iterm FLEET_CHAFA_BIN=$T/no-such-chafa "$FLEET" show "$IMG" 2>&1 >/dev/null)
t "iterm needs no chafa" has "$err" "mode=iterm (FLEET_GFX=iterm)"
nt TMUX=$T/no-such-sock,1,0 TMUX_PANE=%0 FLEET_GFX=iterm "$FLEET" show "$IMG" --text 'chart sum' > "$T/itm.out" 2> "$T/itm.err"
python3 "$T/iterm_expect.py" "$IMG" 40 9 'chart sum' 1 > "$T/itm.want"
t "iterm in tmux: wrapped for passthrough (ESC P tmux; ESC ESC ] 1337 ... BEL ESC \\), byte for byte" cmp -s "$T/itm.out" "$T/itm.want"
: > "$CLOG"
err=$(nt TMUX=$T/no-such-sock,1,0 TMUX_PANE=%0 FLEET_GFX=iterm FLEET_SHOW_ITERM_LIMIT=100 "$FLEET" show "$IMG" 2>&1 >/dev/null)
t "iterm in tmux, too big for input-buffer-size: falls back to symbols and says why" has "$err" "mode=symbols ($(wc -c < "$IMG" | tr -d ' ') bytes is too big for tmux's input-buffer-size (100) once encoded (wanted iterm: FLEET_GFX=iterm))"
t "iterm fallback: symbols drawn by chafa" grep -qF -- "-f symbols" "$CLOG"
: > "$RLOG"
err=$(nt TMUX=$T/no-such-sock,1,0 TMUX_PANE=%0 FLEET_GFX=iterm FLEET_SHOW_ITERM_LIMIT=2700 "$FLEET" show "$SCENE" 2>&1 >"$T/itx.out")
t "iterm, a drawing too big at 2400 px: exported again 1600 px wide" has "$err" "mode=iterm (FLEET_GFX=iterm, re-exported 1600 px wide to fit tmux's input-buffer-size (2700))"
t "iterm re-export: rsvg-convert ran with -w 1600" grep -qF -- "-w 1600" "$RLOG"
t "iterm re-export: the sequence went out" grep -qaF "]1337;File=name=$(printf 'drawing-iterm.png' | base64)" "$T/itx.out"
err=$(nt FLEET_GFX=iterm FLEET_RSVG_BIN=$T/no-such-rsvg "$FLEET" show "$SCENE" 2>&1 >/dev/null)
t "iterm with only an SVG (no rsvg-convert): falls back to symbols and says why" has "$err" "mode=symbols (iterm needs a raster image and there is no PNG export (wanted iterm: FLEET_GFX=iterm))"
err=$(nt TERM=xterm-256color "$FLEET" show "$IMG" 2>&1 >/dev/null)
t "auto never picks iterm (a Blink-like xterm-256color gets symbols)" has "$err" "mode=symbols (no tmux, TERM=xterm-256color is not Kitty-capable)"
err=$(nt FLEET_GFX=bogus "$FLEET" show "$IMG" 2>&1)
t "FLEET_GFX names iterm among the modes" has "$err" "FLEET_GFX must be auto, kitty, iterm, symbols or text"

# ======================================================== 3. --hold from a clients file (no tmux server needed)
: > "$CLOG"; : > "$T/clients"
nt FLEET_SHOW_CLIENTS_FILE=$T/clients FLEET_SHOW_PS=/dev/null FLEET_SHOW_PASSTHROUGH=on FLEET_SHOW_POLL=0.2 FLEET_SHOW_HOLD_SECS=20 \
  TMUX=/nonexistent/sock,1,0 "$FLEET" show "$IMG" --hold >/dev/null 2>"$T/h.err" &
hp=$!
t "--hold: first draw with no viewer is block art" waitfor 10 grep -q "mode=symbols (no client attached to this session)" "$T/h.err"
t "--hold: says it holds" waitfor 5 grep -q "fleet-show: holding:" "$T/h.err"
echo "4242 xterm-ghostty" > "$T/clients"
t "--hold: a Kitty client attaching -> redraw naming it" waitfor 10 grep -q "fleet-show: redraw (client attached: 4242)" "$T/h.err"
t "--hold: the redraw decides afresh -> kitty" waitfor 5 grep -q "mode=kitty (1 Kitty-capable client(s), allow-passthrough on on this pane)" "$T/h.err"
t "--hold: chafa ran twice (block art, then kitty)" waitfor 5 bash -c '[ "$(grep -c "^CHAFA" "$1")" = 2 ] && grep -q "^CHAFA -f kitty" "$1"' _ "$CLOG"
n0=$(grep -c "^CHAFA" "$CLOG")
waitfor 2 false  # four polls with the same client list (a bounded absence check)
t "--hold: the same clients again -> no redraw (chafa ran $(grep -c '^CHAFA' "$CLOG") times, was $n0)" test "$(grep -c "^CHAFA" "$CLOG")" = "$n0"
kill -TERM "$hp" 2>/dev/null
t "--hold: TERM ends it" waitfor 5 bash -c '! kill -0 "$1"' _ "$hp"
wait "$hp" 2>/dev/null

# ======================================================== 4. static: fleet show never installs a tmux hook (#683)
t "bin/fleet-show runs no set-hook (comments aside)" bash -c '! grep -v "^[[:space:]]*#" "$1" | grep -q "set-hook"' _ "$ROOT/bin/fleet-show"

# ======================================================== 4b. a big ps table with SIGPIPE ignored (an agent CLI's shell)
# the mosh walk used printf | awk '...; exit': awk's early exit broke the pipe, and with SIGPIPE ignored (node ignores it,
# so every agent shell does) bash printed "printf: write error: Broken pipe" on the stderr meant for the human.
{ echo '90000 1 /Applications/Ghostty.app/ghostty'; i=2; while [ $i -lt 30000 ]; do echo "$i 1 /usr/bin/proc$i"; i=$((i+1)); done; } > "$T/bigps.txt"
pipeout=$(TMUX=/nonexistent/sock,1,0 TMUX_PANE=%0 FLEET_SHOW_CLIENTS="90000 xterm-ghostty" FLEET_SHOW_PS="$T/bigps.txt" \
  FLEET_SHOW_PASSTHROUGH=on FLEET_SHOW_SIZE=80x24 FLEET_CHAFA_BIN=$T/bin/chafa bash -c 'trap "" PIPE; exec "$0" "$@"' "$FLEET" show "$IMG" 2>&1 >/dev/null)
t "big ps table, SIGPIPE ignored: mode still kitty" has "$pipeout" "mode=kitty"
t "big ps table, SIGPIPE ignored: no Broken pipe line on stderr" hasnot "$pipeout" "Broken pipe"

# ======================================================== 5. a real tmux server and late clients
cat > "$T/client.py" <<'EOF'
# a tmux client on a pty that saves every byte it receives until the stop file appears
import os, pty, select, sys, time
sock, target, term, cap, stop = sys.argv[1:6]
pid, fd = pty.fork()
if pid == 0:
    os.environ["TERM"] = term
    os.execvp("tmux", ["tmux", "-L", sock, "attach-session", "-t", target])
import fcntl, struct, termios
fcntl.ioctl(fd, termios.TIOCSWINSZ, struct.pack("HHHH", 30, 100, 0, 0))
with open(cap, "ab") as f:
    end = time.time() + 60
    while time.time() < end and not os.path.exists(stop):
        r, _, _ = select.select([fd], [], [], 0.1)
        if r:
            try:
                b = os.read(fd, 65536)
            except OSError:
                break
            if not b:
                break
            f.write(b); f.flush()
try:
    os.kill(pid, 15)
except OSError:
    pass
EOF
client() { # name session term: a late client in the background; its bytes go to $T/<name>.cap
  python3 "$T/client.py" "$S" "$2" "$3" "$T/$1.cap" "$T/$1.stop" >/dev/null 2>&1 &
}
nclients() { tmux -L "$S" list-clients -t "$1" 2>/dev/null | grep -c .; }
nclients_is() { [ "$(nclients "$1")" = "$2" ]; }  # a function, so waitfor re-counts on every poll
tmux -L "$S" -f /dev/null new-session -d -s base -x 80 -y 24 'sleep 600'
tmux -L "$S" set -g allow-passthrough off

# 5a --hold in a real pane: resize, then a late client
: > "$CLOG"
{ echo '#!/usr/bin/env bash'
  printf 'exec env PATH=%q FLEET_CHAFA_BIN=%q FLEET_SHOW_POLL=0.2 %q show %q --hold --text %q >%q 2>%q\n' "$PATH" "$STUB" "$FLEET" "$IMG" "summary hold" "$T/hold.out" "$T/hold.err"
} > "$T/hold.sh"
tmux -L "$S" new-session -d -s h1 -x 80 -y 24 "bash $T/hold.sh; sleep 600"
tmux -L "$S" set-option -p -t h1: allow-passthrough on
t "real pane: --hold drew once with nobody attached (symbols)" waitfor 10 grep -q "mode=symbols (no client attached to this session)" "$T/hold.err"
t "real pane: holding" waitfor 5 grep -q "fleet-show: holding:" "$T/hold.err"
tmux -L "$S" resize-window -t h1: -x 100 -y 30
t "real pane: a resize redraws at the new size" waitfor 10 grep -q "fleet-show: redraw (pane resized to 100x30)" "$T/hold.err"
t "real pane: chafa sized from the new pane (100x27)" waitfor 5 grep -q -- "--size 100x27" "$CLOG"
client late1 h1 xterm-256color
t "real pane: the late client attached" waitfor 10 nclients_is h1 1
cpid=$(tmux -L "$S" list-clients -t h1 -F '#{client_pid}' | head -1)
t "real pane: --hold redraws for the late client (pid $cpid)" waitfor 10 grep -q "fleet-show: redraw (client attached: $cpid)" "$T/hold.err"
t "real pane: the redraw re-decided the mode for that client" waitfor 5 grep -q "mode=symbols (client pid $cpid TERM=xterm-256color is not Kitty-capable)" "$T/hold.err"
touch "$T/late1.stop"; waitfor 10 nclients_is h1 0
if infocmp xterm-kitty >/dev/null 2>&1; then
  client late2 h1 xterm-kitty
  t "real pane: a kitty client attached" waitfor 10 nclients_is h1 1
  kpid=$(tmux -L "$S" list-clients -t h1 -F '#{client_pid}' | head -1)
  t "real pane: the kitty client gets a redraw in kitty mode" waitfor 10 grep -q "mode=kitty (1 Kitty-capable client(s), allow-passthrough on on this pane)" "$T/hold.err"
  touch "$T/late2.stop"; waitfor 10 nclients_is h1 0
else
  echo "SKIP real kitty client: no xterm-kitty terminfo here (the clients-file leg covers symbols -> kitty)"
fi

# 5b the real chafa: what a late kitty client receives, without and with --hold; iterm's OSC 1337 bytes
REAL_CHAFA=$(command -v chafa || true)
if [ -n "$REAL_CHAFA" ] && infocmp xterm-kitty >/dev/null 2>&1; then
  real() { # session name gfx extra-args...: fleet show on the real chafa in a new session, then sleep
    local sess=$1 n=$2 gfx=$3; shift 3
    { echo '#!/usr/bin/env bash'
      printf 'env PATH=%q FLEET_SHOW_POLL=0.2 FLEET_GFX=%q %q show %q --text %q' "$PATH" "$gfx" "$FLEET" "$IMG" "summary $n"
      [ "$#" = 0 ] || printf ' %q' "$@"   # with no args printf would still print '' (an empty second IMAGE)
      printf ' 2>%q\n' "$T/$n.err"   # stdout is the pane: the late client must see the text line and the upload
      echo 'sleep 600'
    } > "$T/$n.sh"
    tmux -L "$S" new-session -d -s "$sess" -x 80 -y 24 "bash $T/$n.sh"
    tmux -L "$S" set-option -p -t "$sess:" allow-passthrough on
  }
  printf '%s\n' 'import sys' 'try: print(open(sys.argv[1], "rb").read().count(b"\x1b_G"))' 'except OSError: print(0)' > "$T/kcount.py"
  kbytes() { python3 "$T/kcount.py" "$1"; }
  pane_has() { tmux -L "$S" capture-pane -p -t "$1" | grep -qF -- "$2"; }
  f5b=$FAILS
  # without --hold (what main does): the draw went out before anyone watched
  real once once kitty
  t "real chafa, no --hold: drew" waitfor 10 grep -q "mode=kitty (FLEET_GFX=kitty)" "$T/once.err"
  # the text line comes after chafa's upload: once it is in the pane, the draw is over and nobody saw it
  t "real chafa, no --hold: the draw finished before any client attached" waitfor 10 pane_has once: "summary once"
  client once once xterm-kitty
  t "real chafa, no --hold: the late client saw the pane (its text line)" waitfor 10 grep -q "summary once" "$T/once.cap"
  t "real chafa, no --hold: a late client gets 0 kitty uploads (got $(kbytes "$T/once.cap"))" test "$(kbytes "$T/once.cap")" = 0
  touch "$T/once.stop"
  # with --hold: the attach redraw sends the upload to the late client
  real held held kitty --hold
  t "real chafa, --hold: holding" waitfor 10 grep -q "fleet-show: holding:" "$T/held.err"
  client held held xterm-kitty
  t "real chafa, --hold: redraw for the late client" waitfor 10 grep -q "fleet-show: redraw (client attached:" "$T/held.err"
  t "real chafa, --hold: the late client gets the kitty upload (APC _G count > 0)" waitfor 10 bash -c '[ "$(python3 "$1" "$2")" -gt 0 ]' _ "$T/kcount.py" "$T/held.cap"
  touch "$T/held.stop"
  [ "$FAILS" = "$f5b" ] || for f in once held; do echo "--- $f.err"; cat "$T/$f.err" 2>/dev/null; echo "--- $f.cap: $(wc -c < "$T/$f.cap" 2>/dev/null) bytes"; done
else
  echo "SKIP real-chafa byte checks: chafa ${REAL_CHAFA:+found}${REAL_CHAFA:-missing}, xterm-kitty terminfo $(infocmp xterm-kitty >/dev/null 2>&1 && echo found || echo missing)"
fi

# 5b2 iterm through tmux (no chafa needed): what a watching client and a late client receive
b64img=$(base64 < "$IMG" | tr -d '\n')
printf '%s\n' 'import sys' 'd = open(sys.argv[1], "rb").read() if __import__("os").path.exists(sys.argv[1]) else b""' \
  'i = d.find(b"\x1b]1337;File=")' 'ok = i >= 0 and (b"inline=1;" in d[i:i+300]) and d.find(sys.argv[2].encode() + b"\x07", i) > i' \
  'sys.exit(0 if ok else 1)' > "$T/osc.py"
client iview base xterm-256color
t "iterm: a client is watching" waitfor 10 nclients_is base 1
tmux -L "$S" set-option -p -t base: allow-passthrough on
tmux -L "$S" respawn-pane -k -t base: "env PATH=$(printf %q "$PATH") FLEET_GFX=iterm $(printf %q "$FLEET") show $(printf %q "$IMG") --text 'summary iterm' 2>$T/iterm.err; sleep 600"
t "iterm through tmux: mode=iterm" waitfor 10 grep -q "mode=iterm (FLEET_GFX=iterm)" "$T/iterm.err"
t "iterm through tmux: the client receives ESC ] 1337;File= with the whole PNG, then BEL" waitfor 10 python3 "$T/osc.py" "$T/iview.cap" "$b64img"
t "iterm through tmux: no tmux DCS wrapper reaches the client" python3 -c 'import sys; d=open(sys.argv[1],"rb").read(); sys.exit(1 if b"\x1bPtmux;" in d else 0)' "$T/iview.cap"
touch "$T/iview.stop"
tmux -L "$S" new-session -d -s ih -x 80 -y 24 "env PATH=$(printf %q "$PATH") FLEET_GFX=iterm FLEET_SHOW_POLL=0.2 $(printf %q "$FLEET") show $(printf %q "$IMG") --hold 2>$T/ih.err; sleep 600"
tmux -L "$S" set-option -p -t ih: allow-passthrough on
t "iterm --hold: holding" waitfor 10 grep -q "fleet-show: holding:" "$T/ih.err"
client ilate ih xterm-256color
t "iterm --hold: redraw for the late client" waitfor 10 grep -q "fleet-show: redraw (client attached:" "$T/ih.err"
t "iterm --hold: the late client gets the OSC 1337 image" waitfor 10 python3 "$T/osc.py" "$T/ilate.cap" "$b64img"
touch "$T/ilate.stop"

# 5c --full: zoom the pane, undone when the --hold ends; left zoomed without --hold
zoomed() { tmux -L "$S" display-message -p -t "$1" '#{window_zoomed_flag}'; }
zoomed_is() { [ "$(zoomed "$1")" = "$2" ]; }
tmux -L "$S" new-session -d -s fz -x 80 -y 24 'sleep 600'
fp=$(tmux -L "$S" split-window -d -t fz: -P -F '#{pane_id}' "env PATH=$(printf %q "$PATH") FLEET_CHAFA_BIN=$STUB FLEET_SHOW_POLL=0.2 FLEET_SHOW_HOLD_SECS=3 $(printf %q "$FLEET") show $(printf %q "$IMG") --full --hold 2>$T/full.err; sleep 600")
t "--full --hold: the pane is zoomed to the whole window" waitfor 10 zoomed_is "$fp" 1
t "--full: says it zoomed" grep -q "fleet-show: --full: zoomed the pane to the whole window" "$T/full.err"
t "--full --hold: the zoom is undone when the hold ends" waitfor 15 zoomed_is "$fp" 0
fp2=$(tmux -L "$S" split-window -d -t fz: -P -F '#{pane_id}' "env PATH=$(printf %q "$PATH") FLEET_CHAFA_BIN=$STUB $(printf %q "$FLEET") show $(printf %q "$IMG") --full 2>$T/full2.err; touch $T/full2.done; sleep 600")
t "--full alone: ran" waitfor 10 test -e "$T/full2.done"
t "--full alone: the pane stays zoomed (prefix z restores)" test "$(zoomed "$fp2")" = 1
t "--full: no option was set (allow-passthrough global still off)" test "$(tmux -L "$S" show -gv allow-passthrough)" = off

echo "fails=$FAILS"
[ "$FAILS" = 0 ]

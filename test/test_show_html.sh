#!/usr/bin/env bash
# test_show_html.sh: issue #912, `fleet show PAGE.html` and `fleet show https://...` draw the whole page. A fake
# headless browser (test/fake_cdp_browser.py: real CDP over a websocket, no network) stands in for Chromium, and a
# stub chafa records what it was handed. Checks: chafa gets a PNG, not the html; the PNG comes from
# Page.captureScreenshot with captureBeyondViewport over the whole page; a tall page pages into sections
# (--sections, --section N); a URL needs no file; the browser gets --headless=new --use-mock-keychain
# --password-store=basic, its own profile under the work dir and a port that is never 9222; browser discovery
# (FLEET_SHOW_BROWSER, Chromium, Chrome for Testing in the Playwright cache, the box's CDP_BROWSER_APP) never picks
# Google Chrome and names FLEET_SHOW_BROWSER when it finds nothing; and no browser process (helpers included) or
# profile is left behind, after a normal run, a load timeout, or a TERM mid-capture. No tmux. Exit 1 on any FAIL.
set -u
for v in $(env | sed -n 's/^\(FLEET_[A-Za-z0-9_]*\)=.*/\1/p'); do unset "$v"; done
. "$(dirname "$0")/no_host_roles.sh"
unset TMUX TMUX_PANE TERM_PROGRAM KITTY_WINDOW_ID CDP_BROWSER_APP PLAYWRIGHT_BROWSERS_PATH
HERE=$(cd "$(dirname "$0")" && pwd -P)
ROOT=$(cd "$HERE/.." && pwd -P)
FLEET=$ROOT/bin/fleet
T=$(cd "$(mktemp -d "${TMPDIR:-/tmp}/fleetshowhtml.XXXXXX")" && pwd -P)  # resolved: file:// URLs come from the real path
LOG=$T/log
mkdir -p "$LOG" "$T/tmp" "$T/home" "$T/apps" "$T/bin"
export FAKE_BROWSER_LOG=$LOG HOME=$T/home TMPDIR=$T/tmp FLEET_BROWSER_APP_DIRS=$T/apps
export FLEET_STATE=$T/state FLEET_TMUX_SOCKET=showhtml-$$  # on a Mac with the kit installed, a copy without its own is refused (#1140)

alive_pids() { [ -f "$LOG/pids" ] || return 0; while read -r p; do [ -n "$p" ] && kill -0 "$p" 2>/dev/null && printf '%s ' "$p"; done < "$LOG/pids"; return 0; }
cleanup() {
  local rc=$? left
  left=$(alive_pids)
  if [ -n "$left" ]; then echo "FAIL cleanup: fake browser pids still alive: $left"; kill -9 $left 2>/dev/null; rc=1; fi
  rm -rf "${T:?}"
  exit "$rc"
}
trap cleanup EXIT

FAILS=0
t() { local label=$1; shift
  if "$@" >/dev/null 2>&1; then echo "PASS $label"; else echo "FAIL $label"; FAILS=$((FAILS+1)); return 1; fi; }
has() { printf '%s' "$1" | grep -qF -- "$2"; }
hasnot() { ! printf '%s' "$1" | grep -qF -- "$2"; }

ctl=$(FAILS=0; t "inner" false; echo "inner_fails=$FAILS")
t "control: a failing check prints FAIL and counts it" bash -c 'printf "%s" "$1" | grep -q "^FAIL inner" && printf "%s" "$1" | grep -q "inner_fails=1"' _ "$ctl"

# ---- fixtures
CLOG=$T/chafa.log
cat > "$T/bin/chafa" <<EOF
#!/usr/bin/env bash
printf '%s\n' "\$*" >> "$CLOG"
last=\${@: -1}
if [ -f "\$last" ]; then head -c 8 "\$last" | od -An -tx1 | tr -d ' \n' >> "$CLOG.magic"; echo >> "$CLOG.magic"; fi
printf 'CHAFA-DREW\n'
EOF
chmod +x "$T/bin/chafa"
FAKE=$HERE/fake_cdp_browser.py
chmod +x "$FAKE"
PAGE=$T/page.html
printf '<!doctype html><title>t</title><body style="height:3000px">tall</body>\n' > "$PAGE"
export FLEET_CHAFA_BIN=$T/bin/chafa FLEET_GFX=symbols FLEET_SHOW_SIZE=80x24 FLEET_SHOW_HTML_TIMEOUT=15

reset_logs() { rm -f "$LOG"/argv.* "$LOG/cdp.jsonl" "$LOG/pids" "$CLOG" "$CLOG.magic"; }
argv() { cat "$LOG"/argv.* 2>/dev/null; }
cdp() { cat "$LOG/cdp.jsonl" 2>/dev/null; }
shots() { cdp | python3 -c 'import json,sys
for l in sys.stdin:
    r=json.loads(l)
    if r["method"]=="Page.captureScreenshot":
        p=r["params"]; c=p.get("clip",{})
        print("beyond=%s y=%s h=%s w=%s" % (p.get("captureBeyondViewport"), c.get("y"), c.get("height"), c.get("width")))'; }
tmp_empty() { [ -z "$(ls -A "$T/tmp")" ]; }

# ======================================================== 1. a short page
reset_logs
out=$(FLEET_SHOW_BROWSER=$FAKE "$FLEET" show "$PAGE" 2>"$T/err"); rc=$?; err=$(cat "$T/err")
t "html: exit 0" [ "$rc" = 0 ]
t "html: the fake browser was launched" [ -n "$(argv)" ]
t "html: chafa got a .png, not the html" bash -c 'tail -n1 "$1" | grep -q "\.png$" && ! grep -q "page\.html" "$1"' _ "$CLOG"
t "html: the file chafa got is a PNG (magic bytes)" grep -q '^89504e470d0a1a0a$' "$CLOG.magic"
t "html: navigated to the file:// URL of the page" has "$(cdp)" "\"url\": \"file://$PAGE\""
t "html: captureScreenshot with captureBeyondViewport over the whole page" has "$(shots)" "beyond=True y=0 h=900 w=1200"
t "html: stderr names the page size and section count" has "$err" "fleet-show: html page 1200x900 css px, 1 section"
t "html: default text line is page: NAME" has "$out" "page: page.html"
t "html: --headless=new" has "$(argv)" "--headless=new"
t "html: --use-mock-keychain" has "$(argv)" "--use-mock-keychain"
t "html: --password-store=basic" has "$(argv)" "--password-store=basic"
t "html: its own profile, under the work dir in TMPDIR" bash -c 'grep -q "^--user-data-dir=$1/fleet-show\." "$2"/argv.*' _ "$T/tmp" "$LOG"
t "html: never the everyday profile (no --profile-directory)" hasnot "$(argv)" "--profile-directory"
t "html: port 0 (the browser picks a free one), never 9222" bash -c 'grep -qx -- "--remote-debugging-port=0" "$1"/argv.* && ! grep -q 9222 "$1"/argv.*' _ "$LOG"
t "html: browser gone after the run" [ -z "$(alive_pids)" ]
t "html: profile and work dir removed" tmp_empty

# ======================================================== 2. a tall page pages into sections
reset_logs
lst=$(FAKE_PAGE_H=3000 FLEET_SHOW_BROWSER=$FAKE "$FLEET" show "$PAGE" --sections 2>/dev/null); rc=$?
t "tall: --sections exit 0" [ "$rc" = 0 ]
t "tall: --sections lists 4 slices of 900 css px" [ "$lst" = "$(printf '1\tpage 1\t1200x900\n2\tpage 2\t1200x900\n3\tpage 3\t1200x900\n4\tpage 4\t1200x300')" ]
t "tall: --sections leaves no browser behind" [ -z "$(alive_pids)" ]
reset_logs
out=$(FAKE_PAGE_H=3000 FLEET_SHOW_BROWSER=$FAKE "$FLEET" show "$PAGE" --section 2 2>"$T/err"); rc=$?; err=$(cat "$T/err")
t "tall: --section 2 exit 0" [ "$rc" = 0 ]
t "tall: --section 2 captures y=900 h=900 beyond the viewport" [ "$(shots)" = "beyond=True y=900 h=900 w=1200" ]
t "tall: --section 2 text line says which" has "$out" "page: page.html (section 2 of 4)"
t "tall: stderr says 4 sections and the one drawn" has "$err" "1200x3000 css px, 4 sections, section: 2"
reset_logs
out=$(FAKE_PAGE_H=3000 FLEET_SHOW_BROWSER=$FAKE "$FLEET" show "$PAGE" 2>"$T/err"); err=$(cat "$T/err")
t "tall: no --section draws the whole page in one capture" [ "$(shots)" = "beyond=True y=0 h=3000 w=1200" ]
t "tall: whole page hints at --section" has "$err" "--section N"
reset_logs
FAKE_PAGE_H=3000 FLEET_SHOW_BROWSER=$FAKE "$FLEET" show "$PAGE" --section 9 >/dev/null 2>"$T/err"; rc=$?
t "tall: --section 9 of 4 exits 2" [ "$rc" = 2 ]
t "tall: --section 9 says how many there are" grep -q "section 9: the page has 4 sections" "$T/err"
t "tall: a refused section leaves no browser behind" [ -z "$(alive_pids)" ]
t "tall: work dirs removed" tmp_empty

# ======================================================== 3. a URL needs no file
reset_logs
out=$(FLEET_SHOW_BROWSER=$FAKE "$FLEET" show "https://example.invalid/report" 2>"$T/err"); rc=$?
t "url: exit 0 (no 'no such image')" [ "$rc" = 0 ]
t "url: navigated to the URL itself" has "$(cdp)" '"url": "https://example.invalid/report"'
t "url: text line names the URL" has "$out" "page: https://example.invalid/report"

# ======================================================== 4. which browser
reset_logs
# The system tools without any real browser (a CI runner has chromium in /usr/bin), so only the fakes are found
SYS=$T/sys; mkdir -p "$SYS"
for f in /usr/bin/* /bin/*; do
  n=${f##*/}
  case $n in chromium*|google-chrome*|chrome|microsoft-edge*|brave*|vivaldi*) continue ;; esac
  [ -e "$SYS/$n" ] || ln -s "$f" "$SYS/$n"
done
ln -sf "$(command -v python3)" "$SYS/python3"
NOPATH="$T/bin:$SYS"
FLEET_SHOW_BROWSER= PATH=$NOPATH "$FLEET" show "$PAGE" >/dev/null 2>"$T/err"; rc=$?
t "none: exit 2" [ "$rc" = 2 ]
t "none: the error names FLEET_SHOW_BROWSER" grep -q "set FLEET_SHOW_BROWSER" "$T/err"
t "none: no work dir left" tmp_empty
mkchrome() { mkdir -p "$1/Contents/MacOS"; ln -sf "$FAKE" "$1/Contents/MacOS/$2"; }
mkchrome "$T/apps/Google Chrome.app" "Google Chrome"
FLEET_SHOW_BROWSER="$T/apps/Google Chrome.app" PATH=$NOPATH "$FLEET" show "$PAGE" >/dev/null 2>"$T/err"; rc=$?
t "chrome: FLEET_SHOW_BROWSER=Google Chrome.app is refused (exit 2)" [ "$rc" = 2 ]
t "chrome: the refusal says why" grep -q "never Google Chrome" "$T/err"
t "chrome: Google Chrome was never launched" [ -z "$(argv)" ]
FLEET_SHOW_BROWSER="$T/apps/Google Chrome.app/Contents/MacOS/Google Chrome" PATH=$NOPATH "$FLEET" show "$PAGE" >/dev/null 2>"$T/err"; rc=$?
t "chrome: its binary path is refused too" bash -c '[ "$1" = 2 ] && grep -q "never Google Chrome" "$2"' _ "$rc" "$T/err"
CDP_BROWSER_APP="Google Chrome" PATH=$NOPATH "$FLEET" show "$PAGE" >/dev/null 2>"$T/err"; rc=$?
t "chrome: CDP_BROWSER_APP=Google Chrome is skipped, not launched" bash -c '[ "$1" = 2 ] && [ -z "$(cat "$2"/argv.* 2>/dev/null)" ] && grep -q "set FLEET_SHOW_BROWSER" "$3"' _ "$rc" "$LOG" "$T/err"
mkchrome "$T/apps/Vivaldi.app" "Vivaldi"
reset_logs
CDP_BROWSER_APP=Vivaldi PATH=$NOPATH "$FLEET" show "$PAGE" >/dev/null 2>"$T/err"; rc=$?
t "cdp app: CDP_BROWSER_APP's binary is used when nothing else is found" bash -c '[ "$1" = 0 ] && grep -q "browser: .*Vivaldi.app/Contents/MacOS/Vivaldi" "$2"' _ "$rc" "$T/err"
CFT="$HOME/Library/Caches/ms-playwright/chromium-1234/chrome-mac-arm64/Google Chrome for Testing.app"
mkchrome "$CFT" "Google Chrome for Testing"
reset_logs
CDP_BROWSER_APP=Vivaldi PATH=$NOPATH "$FLEET" show "$PAGE" >/dev/null 2>"$T/err"; rc=$?
t "cft: Chrome for Testing in the Playwright cache wins over CDP_BROWSER_APP" bash -c '[ "$1" = 0 ] && grep -q "browser: .*Google Chrome for Testing.app/Contents/MacOS/Google Chrome for Testing" "$2"' _ "$rc" "$T/err"
mkchrome "$T/apps/Chromium.app" "Chromium"
reset_logs
CDP_BROWSER_APP=Vivaldi PATH=$NOPATH "$FLEET" show "$PAGE" >/dev/null 2>"$T/err"; rc=$?
t "chromium: Chromium.app wins over the Playwright cache" bash -c '[ "$1" = 0 ] && grep -q "browser: .*Chromium.app/Contents/MacOS/Chromium" "$2"' _ "$rc" "$T/err"
t "discovery runs leave no browser behind" [ -z "$(alive_pids)" ]

# ======================================================== 5. nothing is left behind, whatever happens
reset_logs
FAKE_CHILD=1 FLEET_SHOW_BROWSER=$FAKE "$FLEET" show "$PAGE" >/dev/null 2>&1; rc=$?
t "helpers: run with a browser child exits 0" [ "$rc" = 0 ]
t "helpers: the browser and its child are both gone" bash -c '[ "$(wc -l < "$1")" -ge 2 ] && [ -z "$2" ]' _ "$LOG/pids" "$(alive_pids)"
reset_logs
FAKE_HANG=1 FAKE_CHILD=1 FLEET_SHOW_HTML_TIMEOUT=2 FLEET_SHOW_BROWSER=$FAKE "$FLEET" show "$PAGE" >/dev/null 2>"$T/err"; rc=$?
t "timeout: a page that never loads exits 2" [ "$rc" = 2 ]
t "timeout: the error says it timed out" grep -q "timed out" "$T/err"
t "timeout: browser and child gone" [ -z "$(alive_pids)" ]
t "timeout: work dir removed" tmp_empty
reset_logs
mkdir -p "$T/w1"
FAKE_HANG=1 FAKE_CHILD=1 FLEET_SHOW_HTML_TIMEOUT=60 FLEET_SHOW_BROWSER=$FAKE python3 "$ROOT/lib/fleet_show_html.py" "$PAGE" "$T/w1" >/dev/null 2>&1 &
hp=$!
n=0; while [ "$n" -lt 100 ] && ! grep -q Page.navigate "$LOG/cdp.jsonl" 2>/dev/null; do sleep 0.1; n=$((n+1)); done
t "term: the helper reached Page.navigate (mid-capture)" grep -q Page.navigate "$LOG/cdp.jsonl"
kill -TERM "$hp" 2>/dev/null; wait "$hp"; rc=$?
t "term: the helper exits non-zero on TERM" [ "$rc" != 0 ]
t "term: browser and child gone after TERM" [ -z "$(alive_pids)" ]
t "term: the profile is removed after TERM" [ -z "$(ls -A "$T/w1")" ]

# TERM to `fleet show` itself (the real entry point), for a capture and for --sections (profile in TMPDIR)
gone_within() { local n=0; while [ "$n" -lt 150 ]; do [ -z "$(alive_pids)" ] && tmp_empty && return 0; sleep 0.1; n=$((n+1)); done; return 1; }
for mode in capture sections; do
  reset_logs
  if [ "$mode" = sections ]; then set -- --sections; else set --; fi
  FAKE_HANG=1 FAKE_CHILD=1 FLEET_SHOW_HTML_TIMEOUT=60 FLEET_SHOW_BROWSER=$FAKE "$FLEET" show "$PAGE" "$@" >/dev/null 2>&1 &
  sp=$!
  n=0; while [ "$n" -lt 100 ] && ! grep -q Page.navigate "$LOG/cdp.jsonl" 2>/dev/null; do sleep 0.1; n=$((n+1)); done
  t "term show $mode: fleet show reached Page.navigate" grep -q Page.navigate "$LOG/cdp.jsonl"
  kill -TERM "$sp" 2>/dev/null; wait "$sp"; rc=$?
  t "term show $mode: fleet show exits non-zero on TERM" [ "$rc" != 0 ]
  t "term show $mode: browser, child, profile and work dir all gone within 15 s" gone_within
done
set --

# ======================================================== 6. unchanged paths
FLEET_SHOW_BROWSER=$FAKE "$FLEET" show "$T/bin/chafa" --section 1 >/dev/null 2>"$T/err"; rc=$?
t "other: --section on a non-drawing, non-page file still refused" bash -c '[ "$1" = 2 ] && grep -q "take an .excalidraw drawing" "$2"' _ "$rc" "$T/err"
"$FLEET" show "$T/nope.html" >/dev/null 2>"$T/err"; rc=$?
t "other: a missing .html file is still 'no such image'" bash -c '[ "$1" = 2 ] && grep -q "no such image" "$2"' _ "$rc" "$T/err"

echo "fails=$FAILS"
[ "$FAILS" = 0 ]

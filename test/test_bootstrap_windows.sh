#!/usr/bin/env bash
# Q1265 (refs #872): install/windows/bootstrap.ps1, the Windows starter, gets a PC ready for the fleet in WSL and runs
# the kit's bootstrap.sh inside it. It runs here under pwsh (FLEET_TEST_PWSH, else pwsh on PATH; none: the pwsh cases
# SKIP) against a fake wsl, a fake admin prompt, a fake RunOnce file and throwaway USERPROFILE/LOCALAPPDATA dirs.
# Never touches the real HOME, a real WSL or the network. One PASS/FAIL line per assertion; exit 1 on any FAIL.
set -u
ROOT=$(cd "$(dirname "$0")/.." && pwd -P)
PS1F=$ROOT/install/windows/bootstrap.ps1
T=$(mktemp -d "${TMPDIR:-/tmp}/fleetwin.XXXXXX"); T=$(cd "$T" && pwd -P)
case $T in /*/fleetwin.*) ;; *) echo "FAIL bad scratch dir '$T'"; exit 1 ;; esac
APIPID=
trap '[ -z "$APIPID" ] || kill "$APIPID" 2>/dev/null; [ -n "${KEEP:-}" ] || rm -rf "${T:?}"' EXIT
fails=0
pass() { printf 'PASS %s\n' "$1"; }
fail() { printf 'FAIL %s\n' "$1"; fails=$((fails + 1)); }
has() { printf '%s' "$1" | grep -qF -- "$2"; }
no() { ! "$@"; }
# one command only: `check A && B` would report A alone, so a pair is written `A && B; check [ $? = 0 ]`
check() { if "$@"; then pass "$label"; else fail "$label"; fi; }

# ---- static: the file exists, is ASCII (Windows PowerShell 5.1 reads a BOM-less file as ANSI), no personal paths
if [ -f "$PS1F" ]; then pass "install/windows/bootstrap.ps1 exists"; else fail "install/windows/bootstrap.ps1 exists"; fi
if [ -f "$PS1F" ] && ! LC_ALL=C grep -q '[^ -~	]' "$PS1F"; then pass "bootstrap.ps1 is plain ASCII"; else fail "bootstrap.ps1 is plain ASCII"; fi
if [ -f "$PS1F" ] && ! grep -qE "/$(printf Users)/|/home/[a-z]|C:[\\\\]$(printf Users)[\\\\][A-Za-z]" "$PS1F"; then pass "bootstrap.ps1 names no home path"; else fail "bootstrap.ps1 names no home path"; fi
# The README only points at docs/ui/windows.md, as unproven, until the real PC check passes (Q1297)
if grep -q 'install/windows/bootstrap.ps1' "$ROOT/docs/ui/windows.md"; then pass "docs/ui/windows.md names the Windows starter"; else fail "docs/ui/windows.md names the Windows starter"; fi

PWSH=${FLEET_TEST_PWSH:-$(command -v pwsh 2>/dev/null || true)}
if [ -z "$PWSH" ] || ! "$PWSH" -NoProfile -c 'exit 0' >/dev/null 2>&1; then
  echo "SKIP pwsh cases: no pwsh (set FLEET_TEST_PWSH)"
  [ "$fails" = 0 ] && { echo "ALL PASS (pwsh cases skipped)"; exit 0; }
  echo "$fails FAILED"; exit 1
fi
[ -f "$PS1F" ] || { echo "$fails FAILED"; exit 1; }

# ---- parse with PowerShell's own parser
perr=$(PS1F=$PS1F "$PWSH" -NoProfile -NonInteractive -c '$e=$null; [void][System.Management.Automation.Language.Parser]::ParseFile($env:PS1F,[ref]$null,[ref]$e); $e | ForEach-Object { $_.ToString() }; exit $e.Count' 2>&1)
if [ $? = 0 ]; then pass "PowerShell parses bootstrap.ps1"; else fail "PowerShell parses bootstrap.ps1: $perr"; fi

# ---- the fake world
FB=$T/fakebin; mkdir -p "$FB"
cat > "$FB/wsl" <<'EOS'
#!/usr/bin/env bash
# fake wsl.exe: state in $W (installed, reboot, pending, distros "name ver", user.<distro>, kitrc, port_ok)
# Like a real PC (seen on Windows 11 26300): after `--install --no-distribution` that needs a restart,
# --status already exits 0 while -l and --set-default-version exit -1 until the restart (pending). Seen on the same
# build later: both answer too, and only the distribution's install fails (quiet).
echo "wsl $*" >> "$W/wsl.log"
case ${1:-} in
  --status) [ -f "$W/installed" ] && { echo "Default Version: 2"; exit 0; }; echo "WSL is not installed"; exit 1 ;;
  -l) [ -f "$W/installed" ] || exit 1; [ -f "$W/pending" ] && [ ! -f "$W/quiet" ] && exit 255; printf '  NAME      STATE           VERSION\n'
      [ -f "$W/distros" ] && while read -r n v; do printf '* %s    Stopped         %s\n' "$n" "$v"; done < "$W/distros"; exit 0 ;;
  --set-default-version) [ "$2" = 1 ] && [ -f "$W/nowsl1" ] && { echo "Error code: Wsl/WSL_E_WSL1_NOT_SUPPORTED"; exit 255; }; [ -f "$W/pending" ] && [ ! -f "$W/quiet" ] && exit 255; echo "$2" > "$W/defver"; exit 0 ;;
  --shutdown|--terminate) exit 0 ;;
  --install)
    echo "WSL-SAYS installing"  # real wsl.exe prints progress; it must reach the screen, not the exit code
    if [ "${3:-}" = --enable-wsl1 ] && [ ! -f "$W/wsl1stuck" ]; then rm -f "$W/nowsl1"; fi
    if [ "${2:-}" = --no-distribution ]; then touch "$W/installed"; [ -f "$W/reboot" ] && touch "$W/pending"; exit 0; fi
    if [ "${2:-}" = -d ] && [ -f "$W/pending" ]; then echo "Changes will not be effective until the system is rebooted."; exit 0; fi
    if [ "${2:-}" = -d ] && [ "${6:-}" = 1 ] && [ -f "$W/nowsl1" ]; then
      printf 'Downloading: Ubuntu\nError code: Wsl/WSL_E_WSL1_NOT_SUPPORTED\nIf this error was unexpected, see https://github.com/microsoft/WSL/issues\n'; exit 255; fi
    if [ "${2:-}" = -d ]; then v=2; [ "${5:-}" = --version ] && v=$6; echo "$3 $v" >> "$W/distros"; exit 0; fi
    exit 1 ;;
  -d)
    d=$2; shift 2; u=; if [ "${1:-}" = -u ]; then u=$2; shift 2; fi
    [ "${1:-}" = -e ] || exit 1; shift
    case $1 in
      id) cat "$W/user.$d" 2>/dev/null || echo root; exit 0 ;;
      true) exit 0 ;;
      passwd) echo "passwd $2" >> "$W/passwd.log"; echo "PASSWD-SAYS updated"; exit 0 ;;
      curl) [ -f "$W/port_ok" ] && { echo '{"Browser": "Edg/1.0"}'; exit 0; }; exit 7 ;;
      bash)
        n=$(ls "$W/scripts" | wc -l | tr -d ' '); n=$((n + 1))
        b64=${3#*echo }; b64=${b64%%|base64*}
        # two calls can run at once (the held hub and a probe): mkdir takes the number
        until mkdir "$W/scripts/.$n" 2>/dev/null; do n=$((n + 1)); done
        f=$W/scripts/$(printf '%02d' "$n").${u:-default}.sh
        printf '%s' "$b64" | base64 -d > "$f" 2>/dev/null || base64 -D <<< "$b64" > "$f"
        case $3 in *"bash -l"*) echo login > "$f.login" ;; esac
        case $(head -1 "$f") in
          "# fleet-probe tools")
            if [ -f "$W/probe.tools" ]; then cat "$W/probe.tools"; else
              echo "profile noise"; for t in fleet bun node uv claude git tmux; do echo "FW tool.$t=1"; done
              echo "FW ver.node=v22.11.0"; echo "FW ver.kit=1.0.38"; echo "FW page=1"; echo "FW signedin=0"; fi; exit 0 ;;
          "# fleet-probe hub")
            [ -f "$W/hub_up" ] && { echo "FW hub=1"; echo "FW port=7343"; echo "FW id=$(cat "$W/hub_up")"; echo "FW listen=$(cat "$W/lxlisten" 2>/dev/null || echo 127.0.0.1:7343)"; }; exit 0 ;;
          "# fleet-hub hold") echo hold > "$W/hub_up"; echo hold >> "$W/hub.log"; for _ in $(seq 300); do [ -f "$W/hub_up" ] || exit 0; sleep 0.1; done; exit 0 ;;
          "# fleet-ubuntu metrics") echo "FW metrics=$(cat "$W/metrics_says" 2>/dev/null || echo off)"; exit 0 ;;
          "# fleet-hub stop") rm -f "$W/hub_up"; echo stop >> "$W/hub.log"; exit 0 ;;
          "# fleet-log "*) cat "$W/log.txt" 2>/dev/null; exit 0 ;;
        esac
        echo "LINUX-SAYS script $n"
        if grep -q 'bootstrap.sh' "$f" && [ -f "$W/kitrc" ]; then exit "$(cat "$W/kitrc")"; fi
        if grep -q useradd "$f" && [ -f "$W/useradd_fails" ]; then exit 1; fi
        exit 0 ;;
    esac
    exit 1 ;;
esac
exit 1
EOS
cat > "$FB/elevate" <<'EOS'
#!/usr/bin/env bash
echo "ELEVATE $*" >> "$W/elevate.log"; shift; exec "$W/../fakebin/wsl" "$@"
EOS
cat > "$FB/start" <<'EOS'
#!/usr/bin/env bash
echo "START $*" >> "$W/start.log"; touch "$W/port_ok"; echo 900 >> "$W/windows"
EOS
cat > "$FB/claude-install" <<'EOS'
#!/usr/bin/env bash
echo "CLAUDE-INSTALL" >> "$W/claude.log"
mkdir -p "$W/../home/.local/bin"; : > "$W/../home/.local/bin/claude.exe"  # where Anthropic's installer puts it
EOS
cat > "$FB/winget" <<'EOS'
#!/usr/bin/env bash
echo "WINGET ${__COMPAT_LAYER:-none} $*" >> "$W/winget.log"
mkdir -p "$W/../local/Programs/Git/cmd"; : > "$W/../local/Programs/Git/cmd/git.exe"
EOS
# the open windows of browsers and the app, one process id per line; `min ID` is the minimize
cat > "$FB/windows" <<'EOS'
#!/usr/bin/env bash
case $1 in list) cat "$W/windows" 2>/dev/null ;; min) echo "MINIMIZED $2" ;; esac; exit 0
EOS
# the app: what starts, closes and looks for its window; its installer; Windows' curl and its list of listeners
cat > "$FB/app" <<'EOS'
#!/usr/bin/env bash
echo "APP $1" >> "$W/app.log"
case $1 in
  start) echo 901 >> "$W/windows"; [ -f "$W/app_broken" ] || [ -f "$W/hub_up" ] || echo "hub$(wc -l < "$W/app.log" | tr -d ' ')" > "$W/hub_up" ;;
  close) [ ! -f "$W/hub_dies" ] || rm -f "$W/hub_up" ;;
  running) [ -f "$W/app_open" ] || exit 1 ;;
esac
exit 0
EOS
cat > "$FB/setup-run" <<'EOS'
#!/usr/bin/env bash
echo "SETUP $(basename "$1") $2 $(cat "$1")" >> "$W/setup.log"
[ ! -f "$W/setuprc" ] || exit "$(cat "$W/setuprc")"
sed -n 's/^installer //p' "$1" > "$W/appver"
EOS
cat > "$FB/wincurl" <<'EOS'
#!/usr/bin/env bash
echo "CURL $*" >> "$W/curl.log"; printf '%s' "$(cat "$W/health" 2>/dev/null || echo 403)"
EOS
cat > "$FB/listen" <<'EOS'
#!/usr/bin/env bash
cat "$W/listen" 2>/dev/null || echo 127.0.0.1
EOS
chmod +x "$FB"/*

# the releases API and downloads, on a loopback port of its own: one directory per world under $T/api
mkdir -p "$T/api"
cat > "$T/api.py" <<'EOS'
import functools, http.server, os, sys
from loopback_httpd import ThreadingServer  # copied next to this file: no reverse DNS lookup at bind (#367)
class H(http.server.SimpleHTTPRequestHandler):
    def guess_type(self, p): return "application/json" if "/downloads/" not in p else "application/octet-stream"
    def log_message(self, *a): pass
s = ThreadingServer(("127.0.0.1", 0), functools.partial(H, directory=sys.argv[1]))
open(sys.argv[2] + ".tmp", "w").write(str(s.server_address[1])); os.replace(sys.argv[2] + ".tmp", sys.argv[2])
s.serve_forever()
EOS
cp "$ROOT/test/loopback_httpd.py" "$T/"
python3 "$T/api.py" "$T/api" "$T/api.port" & APIPID=$!
for _ in $(seq 100); do [ -s "$T/api.port" ] && break; sleep 0.1; done
API=http://127.0.0.1:$(cat "$T/api.port")
sha() { if command -v sha256sum >/dev/null 2>&1; then sha256sum "$1"; else shasum -a 256 "$1"; fi | cut -d' ' -f1; }
# release VERSION [full|nowin|badsum|nosum]: one ui-v release of the current world
release() {
  local v=$1 kind=${2:-full} d=$T/api/$WN dl f
  dl=$d/downloads/ui-v$v; f=fleet-ui-$v-windows-x64-setup.exe
  mkdir -p "$d/git/matching-refs/tags" "$d/releases/tags" "$dl"
  echo "$v" >> "$d/versions"
  python3 - "$d" <<'EOS'
import json, os, sys
d = sys.argv[1]
vs = open(os.path.join(d, "versions")).read().split()
json.dump([{"ref": "refs/tags/ui-v" + v} for v in vs], open(os.path.join(d, "git/matching-refs/tags/ui-v"), "w"))
EOS
  echo "installer $v" > "$dl/$f"
  { echo "0000000000000000000000000000000000000000000000000000000000000000  fleet-ui-$v-macos-arm64.dmg"
    if [ "$kind" = badsum ]; then echo "1111111111111111111111111111111111111111111111111111111111111111  $f"
    elif [ "$kind" != nosum ]; then echo "$(sha "$dl/$f")  $f"; fi; } > "$dl/SHA256SUMS"
  python3 - "$d" "$API/$WN/downloads/ui-v$v" "$v" "$kind" "$f" <<'EOS'
import json, sys
d, base, v, kind, f = sys.argv[1:]
names = ["SHA256SUMS", "fleet-ui-%s-macos-arm64.dmg" % v] + ([] if kind == "nowin" else [f])
json.dump({"tag_name": "ui-v" + v, "draft": False, "prerelease": False,
           "assets": [{"name": n, "browser_download_url": base + "/" + n} for n in names]},
          open("%s/releases/tags/ui-v%s" % (d, v), "w"))
EOS
}

# world NAME: a fresh fake PC under $T/NAME; sets W, WH (USERPROFILE), WL (LOCALAPPDATA), WB (browser root)
world() {
  WN=$1; WD=$T/$1/Desktop; REP=$WD/fleet-setup-report.txt; mkdir -p "$WD"
  W=$T/$1/w; WH=$T/$1/home; WL=$T/$1/local; WB=$T/$1/pf
  mkdir -p "$W/scripts" "$WH" "$WL" "$WB/Microsoft/Edge/Application" "$WB/Google/Chrome/Application"
  ln -sfn "$FB" "$T/$1/fakebin"
  : > "$WB/Microsoft/Edge/Application/msedge.exe"
  : > "$W/wsl.log"
}
# run ARGS...: the starter in the current world; output in $out, exit code in $rc
run() { pw -File "$PS1F" "$@"; }
# runc 'ARGS': the same, as PowerShell reads a typed command line (a list stays a list, as -File cannot)
runc() { pw -Command "& '$PS1F' $1; exit \$LASTEXITCODE"; }
pw() {
  out=$(cd "$T" && env W="$W" FLEET_WIN_WSL="$FB/wsl" FLEET_WIN_ELEVATE="$FB/elevate" FLEET_WIN_SCHTASKS="$FB/no-schtasks" FLEET_WIN_START="${WSTART:-$FB/start}" \
    FLEET_WIN_CLAUDE_INSTALL="$FB/claude-install" FLEET_WIN_WINGET="$FB/winget" FLEET_WIN_RUNONCE="${RUNONCE:-$W/runonce}" FLEET_WIN_RUNONCE_WAIT="${RUNONCEWAIT:-0.2}" FLEET_WIN_USERPATH="$W/userpath" FLEET_WIN_RESTART_PENDING="$W/pending" \
    FLEET_WIN_HOME="$WH" FLEET_WIN_LOCALAPPDATA="$WL" FLEET_WIN_BROWSER_ROOTS="$WB" FLEET_WIN_BUILD="${BUILD:-26100}" \
    FLEET_WIN_CLAUDE_CMD=fleet-test-no-claude FLEET_WIN_GIT_CMD="${GITCMD:-bash}" FLEET_KIT_RAW=https://kit.invalid/raw \
    FLEET_WIN_STARTER_URL="${STARTER:-https://kit.invalid/raw/install/windows/bootstrap.ps1}" \
    FLEET_WIN_DESKTOP="$WD" FLEET_WIN_APP_API="$API/$WN" FLEET_WIN_APP_SETUP="${APPSETUP:-$FB/setup-run}" FLEET_WIN_APP_CTL="${APPCTL-$FB/app}" FLEET_WIN_APP_EXE="${APPEXE:-}" \
    FLEET_WIN_APP_VERSION="$W/appver" FLEET_WIN_CURL="$FB/wincurl" FLEET_WIN_LISTEN="$FB/listen" FLEET_WIN_WINDOWS="$FB/windows" FLEET_WIN_METRICS="$W/metrics" FLEET_WIN_CLOSE_WAIT=0 \
    FLEET_WIN_HUB_WAIT="${HUBWAIT:-10}" USERNAME="${WUSER:-Sam.Doe}" COMPUTERNAME=FRONTDESK-PC USERPROFILE="$WH" \
    "$PWSH" -NoProfile -NonInteractive "$@" < /dev/null 2>&1); rc=$?
}
tree_sum() { (cd "$1" && find . -print | sort; find . -type f -print0 | sort -z | xargs -0 cat 2>/dev/null) | cksum; }
script_with() { grep -l -F -- "$1" "$W"/scripts/*.sh 2>/dev/null | head -1; }

# ---- A. a fresh PC, dry run: every step planned, only read-only wsl calls, nothing written
world fresh
h0=$(tree_sum "$T/fresh/home"); l0=$(tree_sum "$T/fresh/local")
run -DryRun -Yes -LinuxUser sam
label="dry run on a fresh PC exits 0"; check [ "$rc" = 0 ]
for want in "would run (admin prompt): $FB/wsl --install --no-distribution" "RunOnce" \
            "would run: $FB/wsl --install -d Ubuntu --no-launch --version 2" "create the Linux user sam" \
            "networkingMode=mirrored" "fleet-cdp-browser.cmd" "export CDP_PORT=9222 CDP_BROWSER_APP=edge" \
            "install/linux-root.sh" "bootstrap.sh --no-desks --yes --dry-run" "claude.ai/install.ps1" \
            "dry run: nothing changed"; do
  label="dry run plans: $want"; check has "$out" "$want"
done
label="dry run calls wsl only to look (--status)"; check [ -z "$(grep -v -E '^wsl (--status|-l -v)$' "$W/wsl.log")" ]
label="dry run opens no admin prompt"; check [ ! -e "$W/elevate.log" ]
label="dry run registers no resume"; check [ ! -e "$W/runonce" ]
label="dry run writes nothing in USERPROFILE"; check [ "$(tree_sum "$T/fresh/home")" = "$h0" ]
label="dry run writes nothing in LOCALAPPDATA"; check [ "$(tree_sum "$T/fresh/local")" = "$l0" ]

# ---- B. a fresh PC, real run, Windows wants a restart: one admin prompt, resume registered, exit 3
touch "$W/reboot"
run -Yes -LinuxUser sam -Browser edge
label="restart needed exits 3"; check [ "$rc" = 3 ]
label="the admin prompt runs wsl --install --no-distribution"; check grep -qx "ELEVATE $FB/wsl --install --no-distribution" "$W/elevate.log"
label="it asks for a restart"; check has "$out" "restart Windows now"
label="what wsl --install prints reaches the screen"; check has "$out" "WSL-SAYS installing"
RS=$WL/fleet-bootstrap/resume.ps1
label="the RunOnce command runs resume.ps1"; check [ "$(cat "$W/runonce")" = "powershell.exe -NoProfile -ExecutionPolicy Bypass -NoExit -File \"$RS\"" ]
label="the RunOnce command fits Windows' 260 characters with a long home"; check [ $(( $(wc -c < "$W/runonce") - ${#RS} + 120 )) -lt 260 ]  # 120: a long C:\Users\<name>\AppData\Local\fleet-bootstrap\resume.ps1
label="resume.ps1 reruns the saved copy with the same options"; grep -qF -- "& '$WL/fleet-bootstrap/bootstrap.ps1' " "$RS" && grep -qF -- "-Yes" "$RS"; check [ $? = 0 ]
label="resume.ps1 hands on the exit code"; check [ "$(tr -d '\r' < "$RS" | tail -1)" = 'exit $LASTEXITCODE' ]
label="resume.ps1 keeps the kit scripts' source (FLEET_KIT_RAW) across the restart"; check grep -qxF "\$env:FLEET_KIT_RAW = 'https://kit.invalid/raw'" <(tr -d '\r' < "$RS")
label="resume.ps1 keeps -LinuxUser and -Browser"; grep -qF -- "-LinuxUser 'sam'" "$RS" && grep -qF -- "-Browser 'edge'" "$RS"; check [ $? = 0 ]
label="the saved copy is this script"; check cmp -s "$PS1F" "$WL/fleet-bootstrap/bootstrap.ps1"
label="no distro install before the restart"; check [ ! -e "$W/distros" ]
label="if no window opens after the restart, it says what to do"; check has "$out" "paste the same line again: it picks up where it stopped"

# ---- B0. the entry that reopens the setup does not stay: written again, and never promised when it is not there
(
world eaten; touch "$W/reboot"
( n=0; until [ -s "$W/runonce" ] || [ $n -ge 1200 ]; do sleep 0.05; n=$((n + 1)); done; rm -f "$W/runonce"; echo gone > "$W/eaten" ) & eater=$!
RUNONCEWAIT=4 run -Yes; wait "$eater"
label="the resume entry is removed once: it is written again"; [ "$rc" = 3 ] && [ -e "$W/eaten" ] && [ -s "$W/runonce" ] && has "$out" "carries on by itself"; check [ $? = 0 ]
world neverkept; touch "$W/reboot"
RUNONCE=/dev/null run -Yes
last=$(printf '%s\n' "$out" | sed -n '/==> restart Windows now/,$p')
label="the resume entry never stays: it does not promise to carry on by itself"; [ "$rc" = 3 ] && [ -n "$last" ] && no has "$last" "carries on by itself"; check [ $? = 0 ]
label="and says to paste the same line again after signing in"; has "$last" "after you sign in again, open PowerShell and paste the same line again"; check [ $? = 0 ]
# the line pasted again after the restart, with no entry to reopen it: both lines, as text, with no options kept for them
for kind in plain wsl1; do
  if [ $kind = plain ]; then line="Get-Content -Raw '$PS1F' | iex"; v=2; else line="& ([scriptblock]::Create((Get-Content -Raw '$PS1F'))) -Wsl1"; v=1; fi
  world "again$kind"; release 0.2.0; touch "$W/reboot"; [ $kind = plain ] || touch "$W/installed" "$W/nowsl1"
  cp "$PS1F" "$T/api/$WN/bootstrap.ps1"; STARTER="$API/$WN/bootstrap.ps1" pw -Command "$line; exit \$LASTEXITCODE"
  label="$kind line pasted: stops for the restart, saves itself, names the fallback"; [ "$rc" = 3 ] && [ -s "$W/runonce" ] && cmp -s "$PS1F" "$WL/fleet-bootstrap/bootstrap.ps1" && has "$out" "paste the same line again: it picks up where it stopped"; check [ $? = 0 ]
  rm -f "$W/runonce" "$W/reboot" "$W/pending"; : > "$W/elevate.log"
  pw -Command "$line; exit \$LASTEXITCODE"
  label="$kind line pasted again after the restart: picks up and finishes, WSL asked for no second time"; [ "$rc" = 0 ] && grep -qx "Ubuntu $v" "$W/distros" && [ ! -s "$W/elevate.log" ] && has "$out" "==> done."; check [ $? = 0 ]
done
world offline; touch "$W/reboot"; pw -Command "Get-Content -Raw '$PS1F' | iex; exit \$LASTEXITCODE"
label="it cannot save itself for the restart: still asks for it, and says to paste the line again"; [ "$rc" = 3 ] && no has "$out" FAIL && no has "$(printf '%s\n' "$out" | sed -n '/==> restart Windows now/,$p')" "carries on by itself" && has "$out" "paste the same line again: it picks up"; check [ $? = 0 ]
exit "$fails"
); fails=$((fails + $?))

# ---- B1. the restart is pending but WSL answers as if it were ready (Windows 11 26300): still exit 3, never a FAIL
(
world pendquiet; touch "$W/reboot" "$W/quiet"
run -Yes
label="quiet pending restart: exit 3 right after WSL installs"; check [ "$rc" = 3 ]
label="quiet pending restart: no distribution is tried before it"; check no grep -q -- '--install -d' "$W/wsl.log"
label="quiet pending restart: it carries on after the restart"; check [ -s "$W/runonce" ]
rm -f "$W/runonce"; run -Yes
label="pasted again before restarting: exit 3, no FAIL"; [ "$rc" = 3 ] && no has "$out" "FAIL"; check [ $? = 0 ]
label="pasted again before restarting: registered again"; check [ -s "$W/runonce" ]
rm -f "$W/pending"; run -Yes -NoKit -NoClaude -NoBrowser -NoApp
label="after the restart Ubuntu installs"; check grep -q '^Ubuntu 2' "$W/distros"
exit "$fails"
); fails=$((fails + $?))

# ---- B2. rerun before restarting: WSL looks installed, Windows still has the restart pending: exit 3 again
rm -f "$W/runonce" "$W/elevate.log"
run -Yes -LinuxUser sam -Browser edge
label="a rerun before the restart exits 3"; check [ "$rc" = 3 ]
label="and asks no admin prompt again"; check [ ! -e "$W/elevate.log" ]
label="and registers the resume again"; check [ -s "$W/runonce" ]
label="still no distro install"; check [ ! -e "$W/distros" ]

# ---- C. after the restart: WSL is there, the rest runs
rm -f "$W/reboot" "$W/pending"; touch "$W/installed"; : > "$W/wsl.log"
runc "-Yes -LinuxUser sam -Browser edge -BootstrapArgs '--human','Sam Doe','--github-user','samdoe'"
label="full run exits 0"; check [ "$rc" = 0 ]
label="what Linux prints reaches the screen"; check has "$out" "LINUX-SAYS script"
label="a Linux step that exits 0 is not reported as a failure"; check [ -z "$(printf '%s\n' "$out" | grep -E 'exited|FAIL')" ]
label="WSL 2 is the default version"; check grep -qx 2 "$W/defver"
label="Ubuntu installed as WSL 2 with --no-launch"; check grep -qx "wsl --install -d Ubuntu --no-launch --version 2" "$W/wsl.log"
mk=$(script_with useradd)
label="the Linux user is created as root"; [ -n "$mk" ] && case $mk in *.root.sh) true ;; *) false ;; esac; check [ $? = 0 ]
label="the user is made the default in /etc/wsl.conf"; check grep -q "default=sam" "$mk"
label="no password question without -Ask"; check [ ! -e "$W/passwd.log" ]
label=".wslconfig gets networkingMode=mirrored under [wsl2]"; check [ "$(tr -d '\r' < "$WH/.wslconfig" | head -2 | tr '\n' ' ')" = "[wsl2] networkingMode=mirrored " ]
label=".wslconfig has exactly one networkingMode"; check [ "$(grep -c networkingMode "$WH/.wslconfig")" = 1 ]
label="wsl --shutdown after the change"; check grep -qx "wsl --shutdown" "$W/wsl.log"
LCH=$WL/fleet-bootstrap/fleet-cdp-browser.cmd
label="launcher starts Edge"; check grep -qF "$WB/Microsoft/Edge/Application/msedge.exe" "$LCH"
label="launcher opens the debug port on loopback"; check grep -qF -- "--remote-debugging-port=9222 --remote-debugging-address=127.0.0.1" "$LCH"
label="Edge gets cdp-toolkit's profile dir (shared with cdp browser-launch)"; check grep -qF -- "--user-data-dir=\"$WL/cdp-toolkit/edge-profile\"" "$LCH"
cdps=$(script_with 'fleet cdp browser')
label="CDP_PORT block is written as the Linux user"; [ -n "$cdps" ] && case $cdps in *.sam.sh) true ;; *) false ;; esac; check [ $? = 0 ]
root=$(script_with 'install/linux-root.sh')
label="linux-root.sh runs as root, from the kit ref"; [ -n "$root" ] && grep -qF "curl -fsSL -o \"\$f\" 'https://kit.invalid/raw/install/linux-root.sh'" "$root" && case $root in *.root.sh) true ;; *) false ;; esac; check [ $? = 0 ]
kit=$(script_with 'bootstrap.sh')
label="-Yes is handed on to bootstrap.sh as --yes (never ask)"; check grep -qF "'--yes'" "$kit"
label="bootstrap.sh runs as the Linux user in a login shell"; [ -n "$kit" ] && [ -f "$kit.login" ] && case $kit in *.sam.sh) true ;; *) false ;; esac; check [ $? = 0 ]
label="bootstrap.sh gets --no-desks and the person's args, quoted"; check grep -qF "bash \"\$f\" '--no-desks' '--human' 'Sam Doe' '--github-user' 'samdoe'" "$kit"
# J. the generated Linux scripts, run for real with a fake curl and wslpath
LX=$T/linux; mkdir -p "$LX/bin" "$LX/home"
cat > "$LX/bin/curl" <<'EOS'
#!/usr/bin/env bash
# fake curl: -o FILE URL; CURL_FAIL=1 fails like a 404; else writes a script that logs its args
o=; while [ $# -gt 0 ]; do case $1 in -o) o=$2; shift 2 ;; -*) shift ;; *) u=$1; shift ;; esac; done
[ -n "${CURL_FAIL:-}" ] && exit 22
printf '#!/bin/sh\necho "ran %s $*" >> "$LXLOG"\n' "${u##*/}" > "$o"
EOS
cat > "$LX/bin/wslpath" <<'EOS'
#!/usr/bin/env bash
[ "$1" = -u ] && echo "/mnt/c/Program Files/Edge/msedge.exe"
EOS
chmod +x "$LX/bin/curl" "$LX/bin/wslpath"
lx() { env -i PATH="$LX/bin:/usr/bin:/bin" HOME="$LX/home" LXLOG="$LX/log" CURL_FAIL="${CURL_FAIL:-}" bash "$1" > "$LX/out" 2>&1; }
: > "$LX/log"; lx "$root"; label="root script runs the downloaded linux-root.sh"; [ $? = 0 ] && grep -qx "ran linux-root.sh " "$LX/log"; check [ $? = 0 ]
: > "$LX/log"; lx "$kit"; label="user script runs bootstrap.sh with its args"; [ $? = 0 ] && grep -qxF "ran bootstrap.sh --no-desks --human Sam Doe --github-user samdoe --yes" "$LX/log"; check [ $? = 0 ]
: > "$LX/log"; CURL_FAIL=1 lx "$root"; rcf=$?; label="a failed download of linux-root.sh is a failure, not ok"; [ "$rcf" != 0 ] && [ ! -s "$LX/log" ]; check [ $? = 0 ]
CURL_FAIL=1 lx "$kit"; rcf=$?; label="a failed download of bootstrap.sh is a failure, not ok"; [ "$rcf" != 0 ] && has "$(cat "$LX/out")" "could not download"; check [ $? = 0 ]
lx "$cdps"; label="the cdp block names the browser exe as Linux sees it (EDGE_BIN)"; grep -qxF "export EDGE_BIN='/mnt/c/Program Files/Edge/msedge.exe'" "$LX/home/.bashrc" && grep -qxF "export CDP_PORT=9222 CDP_BROWSER_APP=edge" "$LX/home/.bashrc"; check [ $? = 0 ]
lx "$cdps"; label="the cdp block with EDGE_BIN lands once on a rerun"; check [ "$(grep -c '^export EDGE_BIN=' "$LX/home/.bashrc")" = 1 ]
label="bootstrap.sh env names the port, the browser and WSL"; check grep -qF "export FLEET_BOOTSTRAP_WSL=1 CDP_PORT=9222 CDP_BROWSER_APP=edge" "$kit"
label="no fixed CDP_BASE anywhere (cdp-toolkit finds the host)"; check [ -z "$(grep -l CDP_BASE "$W"/scripts/*.sh)" ]
label="the root half runs before the user half"; check [ "$(basename "$root")" \< "$(basename "$kit")" ]
label="no --dry-run in a real run"; check [ -z "$(grep -F -- '--dry-run' "$kit")" ]
for f in "$W"/scripts/*.sh; do label="$(basename "$f") is valid bash"; check bash -n "$f"; done
label="Claude Code installer runs when claude is missing"; check grep -qx CLAUDE-INSTALL "$W/claude.log"
label="git present: no winget"; check [ ! -e "$W/winget.log" ]
label="the browser is started from the launcher"; check grep -qF "START $LCH" "$W/start.log"
label="Linux reaches the browser"; check has "$out" "ok: Linux reaches the browser at http://127.0.0.1:9222"
label="no admin prompt once WSL is there"; check [ ! -s "$W/elevate.log" ]  # B2 cleared it after the one prompt in B

# the CDP_BASE script itself, run twice in a throwaway Linux-like HOME: one block, idempotent
LH=$T/linuxhome; mkdir -p "$LH"; echo 'export KEEP=1' > "$LH/.bashrc"
HOME=$LH bash "$cdps" > /dev/null 2>&1; HOME=$LH bash "$cdps" > /dev/null 2>&1
label="CDP_PORT block lands once after two runs"; check [ "$(grep -c '^export CDP_PORT=9222 CDP_BROWSER_APP=edge$' "$LH/.bashrc")" = 1 ]
label="the rest of ~/.bashrc is kept"; check grep -qx 'export KEEP=1' "$LH/.bashrc"
label="a login shell that is not interactive gets it too (~/.profile), once"; check [ "$(grep -c '^export CDP_PORT=9222 CDP_BROWSER_APP=edge$' "$LH/.profile")" = 1 ]
LB=$T/bphome; mkdir -p "$LB"; : > "$LB/.bash_profile"; HOME=$LB bash "$cdps" > /dev/null 2>&1
label="with a ~/.bash_profile the block goes there, not in an unread ~/.profile"; grep -q '^export CDP_PORT=' "$LB/.bash_profile" && [ ! -e "$LB/.profile" ]; check [ $? = 0 ]
label="no ~/.zshenv for a bash user"; check [ ! -e "$LH/.zshenv" ]
sed 's/9222/9333/g' "$cdps" > "$T/cdp9333.sh"; HOME=$LH bash "$T/cdp9333.sh" > /dev/null 2>&1
label="a new port replaces the block"; [ "$(grep -c '^export CDP_PORT=' "$LH/.bashrc")" = 1 ] && grep -qx 'export CDP_PORT=9333 CDP_BROWSER_APP=edge' "$LH/.bashrc"; check [ $? = 0 ]

# the doc's PowerShell lines: Windows PowerShell 5.1 drops double quotes inside an argument it hands to wsl.exe
label="docs/ui/windows.md: no double quotes inside a bash -lc '...' line"; check no grep -qE "wsl -d [A-Za-z]+ --exec bash -lc '[^']*\"" "$ROOT/docs/ui/windows.md"

# ---- D. rerun: nothing installed twice, files unchanged
echo sam > "$W/user.Ubuntu"; : > "$W/wsl.log"; rm -f "$W/passwd.log"
w0=$(cksum < "$WH/.wslconfig"); c0=$(cksum < "$LCH"); n0=$(ls "$W/scripts" | grep -c '\.sh$')
run -Yes -Browser edge
label="rerun exits 0"; check [ "$rc" = 0 ]
label="rerun installs no distro"; check [ -z "$(grep -F -- '--install' "$W/wsl.log")" ]
label="rerun runs no wsl --shutdown"; check [ -z "$(grep -F -- '--shutdown' "$W/wsl.log")" ]
label="rerun keeps .wslconfig as it is"; check [ "$(cksum < "$WH/.wslconfig")" = "$w0" ]
label="rerun keeps the launcher as it is"; check [ "$(cksum < "$LCH")" = "$c0" ]
label="rerun creates no user and asks no password"; [ ! -e "$W/passwd.log" ] && [ -z "$(grep -l useradd $(ls "$W"/scripts/*.sh | tail -n +$((n0 + 1))) 2>/dev/null)" ]; check [ $? = 0 ]
label="rerun names the existing Linux user"; check has "$out" "ok: Linux user: sam"

# ---- E. dry run on a ready PC: bootstrap.sh's own dry run, nothing written
: > "$W/wsl.log"; h1=$(tree_sum "$T/fresh/home"); l1=$(tree_sum "$T/fresh/local"); n1=$(ls "$W/scripts" | grep -c '\.sh$')
rm -f "$WH/.wslconfig"; h1=$(tree_sum "$T/fresh/home")
run -DryRun -Yes -Browser chrome
label="dry run on a ready PC exits 0"; check [ "$rc" = 0 ]
last=$(ls "$W"/scripts/*.sh | tail -1)
label="dry run hands --dry-run to bootstrap.sh"; [ "$(ls "$W/scripts" | grep -c '\.sh$')" = $((n1 + 1)) ] && grep -qF -- "'--no-desks' '--yes' '--dry-run'" "$last"; check [ $? = 0 ]
label="and keeps no log file in Linux"; [ -s "$last" ] && ! grep -q 'fleet-setup' "$last"; check [ $? = 0 ]
label="dry run on a ready PC runs no root script"; check [ -z "$(grep -lF linux-root.sh "$last")" ]
label="dry run on a ready PC writes nothing in USERPROFILE"; check [ "$(tree_sum "$T/fresh/home")" = "$h1" ]
label="dry run on a ready PC writes nothing in LOCALAPPDATA"; check [ "$(tree_sum "$T/fresh/local")" = "$l1" ]
label="a browser that is not installed is a FAIL line"; check has "$out" "FAIL Google Chrome is not installed"

# ---- F. an existing .wslconfig: other settings kept; another networkingMode kept with a warning
world cfg; echo sam > "$W/user.Ubuntu"; touch "$W/installed"; echo "Ubuntu 2" > "$W/distros"
printf '[wsl2]\r\nmemory=4GB\r\n\r\n[experimental]\r\nautoMemoryReclaim=gradual\r\n' > "$WH/.wslconfig"
run -Yes -NoKit -NoClaude -Browser edge
label="kept settings: memory"; check grep -q '^memory=4GB' "$WH/.wslconfig"
label="kept settings: experimental"; check grep -q '^autoMemoryReclaim=gradual' "$WH/.wslconfig"
label="mirrored goes under [wsl2], not [experimental]"; check [ "$(sed -n 2p "$WH/.wslconfig" | tr -d '\r')" = networkingMode=mirrored ]
label="CRLF kept"; check [ "$(grep -c $'\r$' "$WH/.wslconfig")" = "$(wc -l < "$WH/.wslconfig" | tr -d ' ')" ]
printf '[wsl2]\nnetworkingMode=nat\n' > "$WH/.wslconfig"; : > "$W/wsl.log"
run -Yes -NoKit -NoClaude -Browser edge
label="another networkingMode is kept"; check grep -qx 'networkingMode=nat' "$WH/.wslconfig"
label="and warned about"; check has "$out" "sets another networkingMode; kept"
label="and no wsl --shutdown"; check [ -z "$(grep -F -- '--shutdown' "$W/wsl.log")" ]

# ---- G. -Wsl1: WSL 1 everywhere, no .wslconfig
world one; touch "$W/reboot"
run -Yes -Wsl1 -LinuxUser sam -Browser edge
label="-Wsl1 asks for the WSL 1 feature"; check grep -qx "ELEVATE $FB/wsl --install --no-distribution --enable-wsl1" "$W/elevate.log"
rm -f "$W/reboot" "$W/pending"; touch "$W/installed"
run -Yes -Wsl1 -LinuxUser sam -Browser edge
label="-Wsl1 run exits 0"; check [ "$rc" = 0 ]
label="-Wsl1 sets default version 1"; check grep -qx 1 "$W/defver"
label="-Wsl1 installs Ubuntu as WSL 1"; check grep -qx "wsl --install -d Ubuntu --no-launch --version 1" "$W/wsl.log"
label="-Wsl1 writes no .wslconfig"; check [ ! -e "$WH/.wslconfig" ]
label="-Wsl1 says localhost is shared"; check has "$out" "WSL 1 shares localhost"

# -Wsl1 on a PC where a plain run installed WSL without WSL 1
world wsl1late; touch "$W/installed" "$W/nowsl1" "$W/reboot"
run -Wsl1 -NoKit -NoClaude -NoBrowser -NoApp
label="-Wsl1 after a plain run: asks Windows for WSL 1, then for a restart"; [ "$rc" = 3 ] && grep -qx "ELEVATE $FB/wsl --install --no-distribution --enable-wsl1" "$W/elevate.log"; check [ $? = 0 ]
rm -f "$W/reboot" "$W/pending"; : > "$W/elevate.log"
run -Wsl1 -NoKit -NoClaude -NoBrowser -NoApp
label="after that restart Ubuntu installs as WSL 1, no second prompt"; grep -qx 'Ubuntu 1' "$W/distros" && [ ! -s "$W/elevate.log" ]; check [ $? = 0 ]
world wsl1stuck; touch "$W/installed" "$W/nowsl1" "$W/wsl1stuck" "$W/reboot"
run -Wsl1 -NoKit -NoClaude -NoBrowser -NoApp; rm -f "$W/reboot" "$W/pending"; : > "$W/elevate.log"
run -Wsl1 -NoKit -NoClaude -NoBrowser -NoApp
label="WSL 1 still off after the restart: a FAIL, not a restart loop"; [ "$rc" = 1 ] && has "$out" "FAIL Ubuntu did not install" && [ ! -s "$W/elevate.log" ]; check [ $? = 0 ]
label="the error keeps WSL's code, without its progress and issue lines"; has "$out" WSL_E_WSL1_NOT_SUPPORTED && ! has "$out" "microsoft/WSL/issues" && ! has "$out" "Downloading: Ubuntu"; check [ $? = 0 ]

# ---- H. Windows 10 with WSL 2: a warning, no mirrored setting
world ten; touch "$W/installed"; echo "Ubuntu 2" > "$W/distros"; echo sam > "$W/user.Ubuntu"
BUILD=19045 run -Yes -NoKit -NoClaude -Browser edge
label="Windows 10 WSL 2 warns about the browser port"; check has "$out" "cannot share localhost"
label="Windows 10 gets no .wslconfig"; check [ ! -e "$WH/.wslconfig" ]
BUILD=18363 run -Yes
label="a build before 19041 stops with exit 1"; check [ "$rc" = 1 ]

# ---- I. bad usage, and bootstrap.sh's exit 3
world bad
run -Browser firefox; label="-Browser firefox is exit 2"; check [ "$rc" = 2 ]
run -LinuxUser 'Bad Name'; label="-LinuxUser with a space is exit 2"; check [ "$rc" = 2 ]
run -Port 70000; label="-Port 70000 is exit 2"; check [ "$rc" = 2 ]
label="bad usage touches no wsl"; check [ ! -s "$W/wsl.log" ]
touch "$W/installed"; echo "Ubuntu 2" > "$W/distros"; echo sam > "$W/user.Ubuntu"; echo 3 > "$W/kitrc"
run -Yes -NoClaude -Browser edge
label="bootstrap.sh exit 3 makes the run exit 1"; check [ "$rc" = 1 ]
label="and says Linux packages are missing"; check has "$out" "says Linux packages are missing"

# ---- L. -Ask brings the questions back: Linux asks for a password, and bootstrap.sh may ask on the terminal
world ask; touch "$W/installed"
run -Ask -LinuxUser sam -Browser edge -NoClaude
kit=$(grep -l -F -- 'bootstrap.sh' "$W"/scripts/*.sh 2>/dev/null | tail -1)
label="a run with -Ask exits 0"; check [ "$rc" = 0 ]
label="-Ask: Linux asks for the user's password"; check grep -qx "passwd sam" "$W/passwd.log"
label="-Ask: what passwd prints reaches the screen"; check has "$out" "PASSWD-SAYS updated"
label="-Ask: no --yes goes to bootstrap.sh"; [ -n "$kit" ] && ! grep -qF -- "--yes" "$kit"; check [ $? = 0 ]
run -Ask -Yes; label="-Ask with -Yes is exit 2"; check [ "$rc" = 2 ]

# ---- K. a restart in the middle keeps a list option a list: resume.ps1 itself is run after it
world resume
touch "$W/reboot"
runc "-Yes -LinuxUser sam -Browser edge -NoClaude -BootstrapArgs '--human','Sam Doe'"
label="restart with -BootstrapArgs exits 3"; check [ "$rc" = 3 ]
rm -f "$W/reboot" "$W/pending"; touch "$W/installed"
pw -File "$WL/fleet-bootstrap/resume.ps1"
label="the resumed run finishes"; check [ "$rc" = 0 ]
kit=$(script_with 'bootstrap.sh')
label="the resumed run hands bootstrap.sh the list, not one joined string"; check grep -qF "'--no-desks' '--human' 'Sam Doe'" "$kit"

# ---- M. the pasted line itself (text into iex, no options) on a fresh PC: no question, the app, the checks, a report
world plain; release 0.2.0; touch "$W/installed"; : > "$WB/Google/Chrome/Application/chrome.exe"
pw -Command "Get-Content -Raw '$PS1F' | iex; exit \$LASTEXITCODE"
label="the pasted line exits 0"; check [ "$rc" = 0 ]
for want in "asks for permission twice, once for WSL and once for Git" "restart" "carries on by itself" "paste the same line again"; do
  label="it says up front: $want"; check has "$(printf '%s\n' "$out" | sed -n '1,/==> /p')" "$want"
done
label="the Linux user comes from the Windows name"; check grep -q "default=samdoe" "$(script_with useradd)"
label="the pasted line asks no Linux password"; check [ ! -e "$W/passwd.log" ]
label="Edge is the browser, no question"; check grep -qF msedge.exe "$WL/fleet-bootstrap/fleet-cdp-browser.cmd"
kit=$(script_with 'bootstrap.sh'); label="bootstrap.sh is told not to ask"; check grep -qF "'--no-desks' '--yes'" "$kit"
label="the app installer runs quietly"; check grep -qx "SETUP fleet-ui-0.2.0-windows-x64-setup.exe /S installer 0.2.0" "$W/setup.log"
label="the installer file is not left behind"; check [ -z "$(find "$T/plain" -name '*setup.exe')" ]
label="a fresh Ubuntu is restarted before the app opens"; check grep -qx "wsl --terminate Ubuntu" "$W/wsl.log"
label="the app is opened, closed and opened again"; check [ "$(grep -v running "$W/app.log" | tr '\n' ' ')" = "APP start APP close APP start " ]
label="the report is on the Desktop"; check [ -s "$REP" ]
label="one file on the Desktop"; check [ "$(ls "$WD" | wc -l | tr -d ' ')" = 1 ]
R=$(tr -d '\r' < "$REP" 2>/dev/null)
for want in "PASS  Ubuntu runs on WSL 2" "PASS  The fleet and its tools are in Ubuntu" "PASS  The fleet page is built" \
            "PASS  Fleet UI is installed" "PASS  Fleet UI opens the fleet" "PASS  The fleet stays up after Fleet UI closes" \
            "PASS  Fleet UI comes back to the same fleet" "PASS  Only this PC can reach the fleet" \
            "PASS  The fleet refuses a visitor without its key" "PASS  Ubuntu reaches the browser" \
            "Windows build: 26100" "Kit: 1.0.38" "Fleet UI: 0.2.0" "node: 22.11.0" "Not checked here"; do
  label="the report says: $want"; check has "$R" "$want"
  case $want in PASS*) label="the screen says: $want"; check has "$out" "$want" ;; esac
done
label="the report has no FAIL line"; [ -n "$R" ] && ! has "$R" "FAIL"; check [ $? = 0 ]
label="one command is left for the person: fleet start"; [ "$(printf '%s\n' "$out" | sed -n '/==> done/,$p' | grep -cE '^ +fleet ')" = 1 ] && printf '%s\n' "$out" | grep -qE '^ +fleet start *$'; check [ $? = 0 ]
label="it says Claude will ask them to sign in"; check has "$out" "opens Claude for you to sign in with your own account"
label="claude's folder is put on the Windows PATH"; check [ "$(cat "$W/userpath")" = "$WH/.local/bin" ]
label="it says windows open and are minimized"; check has "$out" "minimizes them"
label="the browser and the app are minimized before the last lines"; last=$(printf '%s\n' "$out" | sed -n '/Ubuntu reaches the browser/,/==> done/p'); has "$last" "MINIMIZED 900" && has "$last" "MINIMIZED 901"; check [ $? = 0 ]
label="Ubuntu's metrics question is settled as off, and said so"; has "$out" "usage reports to Canonical: left off"; check [ $? = 0 ]
label="the screen names the report file"; check has "$out" "fleet-setup-report.txt"
label="it says nothing was uploaded"; check has "$out" "Nothing was uploaded"

# a rerun of the same line: nothing installed twice, an open app left alone, no Ubuntu restart
echo samdoe > "$W/user.Ubuntu"; touch "$W/app_open"; printf '%s' "%KEEP%\\x;$WH/.local/bin/;C:\\y" > "$W/userpath"; : > "$W/claude.log"; : > "$W/setup.log"; : > "$W/app.log"; : > "$W/wsl.log"; : > "$W/start.log"
pw -Command "Get-Content -Raw '$PS1F' | iex; exit \$LASTEXITCODE"
label="a second paste exits 0"; check [ "$rc" = 0 ]
label="a second paste leaves the PATH as it is"; check [ "$(cat "$W/userpath")" = "%KEEP%\\x;$WH/.local/bin/;C:\\y" ]
label="a second paste does not install Claude again"; check [ ! -s "$W/claude.log" ]
label="a second paste does not start the open browser again (a new tab over the result)"; [ ! -s "$W/start.log" ] && has "$out" "PASS  Ubuntu reaches the browser"; check [ $? = 0 ]
label="a second paste installs no app"; check [ ! -s "$W/setup.log" ]
label="a second paste never closes an open app"; check no grep -q 'APP close' "$W/app.log"
label="a second paste never restarts Ubuntu"; check no grep -qE -- '--(terminate|shutdown)' "$W/wsl.log"
label="a skipped check is never a PASS"; check grep -q '^ *SKIP  The fleet stays up after Fleet UI closes' "$REP"

# ---- N. the app: which release, the checksum, and no usable release
ready() { world "$1"; touch "$W/installed"; echo "Ubuntu 2" > "$W/distros"; echo sam > "$W/user.Ubuntu"; }
ready old; release 0.1.0
run -NoClaude
label="only an old app release: the run still exits 0"; check [ "$rc" = 0 ]
label="it says the app is not published yet"; check has "$out" "no Fleet UI for Windows is published yet"
label="the old app is never installed"; check [ ! -e "$W/setup.log" ]
label="the fleet is checked without the app"; check grep -q 'PASS  Only this PC can reach the fleet' "$REP"
label="the hub started for the check is stopped again"; check [ "$(tr '\n' ' ' < "$W/hub.log")" = "hold stop " ]
label="no app: its checks are SKIP, not PASS"; check grep -q '^ *SKIP  Fleet UI opens the fleet' "$REP"
ready none
run -NoClaude
label="no app release at all: the run still exits 0"; [ "$rc" = 0 ] && has "$out" "no Fleet UI for Windows is published yet"; check [ $? = 0 ]
ready pick; release 0.2.0; release 0.10.0; release 0.11.0 nowin
run -NoClaude
label="the newest release that has a Windows installer (0.10.0, not 0.2.0 or 0.11.0)"; check grep -q '^SETUP fleet-ui-0.10.0-windows-x64-setup.exe' "$W/setup.log"
for kind in badsum nosum; do
  ready "$kind"; release 0.2.0 "$kind"
  run -NoClaude
  label="$kind: exit 1"; check [ "$rc" = 1 ]
  label="$kind: the installer never runs"; check [ ! -e "$W/setup.log" ]
  label="$kind: the download is deleted"; check [ -z "$(find "$T/$kind" -name '*setup.exe')" ]
  label="$kind: says so"; check has "$out" "FAIL The Fleet UI download does not match its published checksum"
done
ready setupfails; release 0.2.0; echo 2 > "$W/setuprc"
run -NoClaude
label="a failed app install is exit 1 and a FAIL line"; [ "$rc" = 1 ] && has "$out" "FAIL The Fleet UI installer stopped (exit 2)"; check [ $? = 0 ]
label="and the rest still runs to a report"; check grep -q 'PASS  The fleet and its tools are in Ubuntu' "$REP"
ready nogit; GITCMD=fleet-test-no-git run
label="git missing: it says Windows asks for permission, then installs Git"; has "$out" "Windows now asks for permission to install Git: choose Yes" && grep -qF -- "WINGET none install --id Git.Git -e --source winget --scope user --accept" "$W/winget.log"; check [ $? = 0 ]
: > "$W/winget.log"; GITCMD=fleet-test-no-git run
label="git there but not on this window's PATH: a rerun does not install it again"; [ ! -s "$W/winget.log" ] && has "$out" "ok: git: $WL"; check [ $? = 0 ]
ready noapp; release 0.2.0
run -NoClaude -NoApp; label="-NoApp installs no app"; [ "$rc" = 0 ] && [ ! -e "$W/setup.log" ]; check [ $? = 0 ]
ready have; release 0.2.0; echo 0.2.0 > "$W/appver"; run -NoClaude
label="the same app version is kept"; [ "$rc" = 0 ] && [ ! -e "$W/setup.log" ]; check [ $? = 0 ]
ready upg; release 0.2.0; echo 0.1.0 > "$W/appver"; run -NoClaude
label="an older app is updated"; check [ "$(cat "$W/appver")" = 0.2.0 ]

# ---- R. nothing covers the result, and Ubuntu's own question never meets the person
ready wins; echo 100 > "$W/windows"; run -NoClaude
label="a window that was open before is never minimized"; has "$out" "MINIMIZED 900" && no has "$out" "MINIMIZED 100"; check [ $? = 0 ]
met=$(script_with '# fleet-ubuntu metrics')
label="the metrics answer is written as root"; case $met in *.root.sh) true ;; *) false ;; esac; check [ $? = 0 ]
UI=$T/insights; mkdir -p "$UI/bin"
cat > "$UI/bin/su" <<'EOS'
#!/usr/bin/env bash
echo "su $1" >> "$UILOG"; [ "$2" = -c ] && exec bash -c "$3"
EOS
cat > "$UI/bin/ubuntu-insights" <<'EOS'
#!/usr/bin/env bash
# like the real one: `consent SOURCE` exits 1 until an answer is stored
if [ $# = 2 ]; then [ -f "$UISTATE" ]; else echo "$*" >> "$UILOG"; [ -z "${UIFAIL:-}" ] && echo "$3" > "$UISTATE"; fi
EOS
chmod +x "$UI/bin"/*
ui() { : > "$UI/log"; env -i PATH="$1/usr/bin:/bin" UILOG="$UI/log" UISTATE="$UI/state" UIFAIL="${UIFAIL:-}" bash "$met" > "$UI/out" 2>&1; }
ui "$UI/bin:"; label="no answer yet: only Ubuntu's setup source is set, to false, as the person's user"; [ $? = 0 ] && grep -qx "FW metrics=off" "$UI/out" && grep -qx "su sam" "$UI/log" && grep -qx "consent wsl_setup -s=false" "$UI/log" && no grep -q true "$UI/log"; check [ $? = 0 ]
echo "-s=true" > "$UI/state"; ui "$UI/bin:"; label="an answer the person gave is kept"; [ $? = 0 ] && [ "$(cat "$UI/state")" = "-s=true" ] && no grep -q consent "$UI/log"; check [ $? = 0 ]
echo "-s=false" > "$UI/state"; ui "$UI/bin:"; label="an earlier no is kept too"; [ "$(cat "$UI/state")" = "-s=false" ] && no grep -q consent "$UI/log"; check [ $? = 0 ]
rm -f "$UI/state"; ui "$UI/bin:"; label="nothing is opted in: one answer in all, and it is no; nothing collected or sent"; [ "$(grep -v '^su ' "$UI/log")" = "consent wsl_setup -s=false" ] && [ "$(cat "$UI/state")" = "-s=false" ]; check [ $? = 0 ]
label="no Linux script the setup ran says yes to a usage report"; check [ -z "$(grep -l -- '-s=true\|-s true\|insights collect\|insights upload' "$W"/scripts/* 2>/dev/null)" ]
ui ""; label="an Ubuntu without that question: nothing to do"; check grep -qx "FW metrics=none" "$UI/out"
rm -f "$UI/state"; UIFAIL=1 ui "$UI/bin:"; label="an answer that did not stick is told apart"; check grep -qx "FW metrics=ask" "$UI/out"
ready asked; echo 1 > "$W/metrics"; run -NoClaude
label="answered on this PC before: Ubuntu uses that, nothing is written"; check [ -z "$(script_with '# fleet-ubuntu metrics')" ]
ready askfail; echo ask > "$W/metrics_says"; run -NoClaude
label="when it cannot be settled, the last lines say what to answer first"; [ "$rc" = 0 ] && has "$(printf '%s\n' "$out" | sed -n '/==> done/,$p')" "type y or n"; check [ $? = 0 ]

# ---- O. a failure: a readable message, the error text in the report with nothing personal in it, and a rerun that works
ready broke; release 0.2.0; echo 5 > "$W/kitrc"
GHT=ghp_$(printf 'A%.0s' $(seq 36)); ANT=sk-ant-$(printf 'b%.0s' $(seq 40)); U=Users; HEX=$(printf 'c0%.0s' $(seq 24))
cat > "$W/log.txt" <<EOS
E: could not get lock on /home/sam/.cache/thing
open http://127.0.0.1:7343/?t=$HEX&x=1
error at C:\\Users\\Sam.Doe\\AppData and /mnt/c/$U/Sam.Doe/x and C:\\Users\\Pat Roe\\y
token $GHT and $ANT from sam.doe@mail.example
host frontdesk-pc at 192.168.1.44, fe80::1c2d:3eff:fe4f:5a6b and 10.1.2.3
password=hunter22 Authorization: Bearer abc.def-123
Samantha and the sample are ordinary words
EOS
runc "-NoClaude -BootstrapArgs '--human','Pat Roe','--github-user','patroe99'"
label="a failed kit step is exit 1"; check [ "$rc" = 1 ]
label="it says how to try again"; check has "$out" "paste the same line again"
label="it says which file to send back"; check has "$out" "send back"
R=$(tr -d '\r' < "$REP")
label="the report carries the error text"; check has "$R" "could not get lock on"
label="ordinary words stay"; check has "$R" "Samantha and the sample are ordinary words"
label="loopback stays readable"; check has "$R" "127.0.0.1"
for leak in "$GHT" "$ANT" "$HEX" "am.Doe" "am.doe" "/home/sam" "Pat Roe" "patroe99" "rontdesk" "RONTDESK" "192.168" "10.1.2.3" "fe80" "mail.example" hunter22 abc.def "$T"; do
  label="the report does not hold: $(printf '%.12s' "$leak")"; [ -n "$R" ] && ! has "$R" "$leak"; check [ $? = 0 ]
done
label="nor the Linux user as a word"; check no grep -qwi sam "$REP"
rm -f "$W/kitrc" "$W/log.txt"
run -NoClaude
label="the rerun finishes"; check [ "$rc" = 0 ]
label="the report is the new run's"; check no grep -q 'could not get lock' "$REP"

# a name with an accent, and a stop before the Linux user exists
ready accent; echo 5 > "$W/kitrc"; echo 'José.Roe said no' > "$W/log.txt"
WUSER='José.Roe' run -NoClaude
label="a name with an accent is taken out whole"; grep -q 'said no' "$REP" && ! grep -q 'Roe' "$REP"; check [ $? = 0 ]
world early; touch "$W/installed" "$W/useradd_fails"; run -NoClaude -LinuxUser patroe
label="a Linux user that could not be made is not named in the report"; [ "$rc" = 1 ] && grep -q 'could not create the Linux user' "$REP" && ! grep -q 'patroe' "$REP"; check [ $? = 0 ]

# an error nobody planned for (.wslconfig is a directory): no raw PowerShell error, still a report
ready odd; mkdir "$WH/.wslconfig"
pw -Command "Get-Content -Raw '$PS1F' | iex; exit \$LASTEXITCODE"
label="an unplanned error is exit 1"; check [ "$rc" = 1 ]
label="and one readable FAIL line"; check has "$out" "FAIL Something went wrong that this setup did not expect"
label="and a report"; check grep -q 'Something went wrong' "$REP"
label="WSL missing virtualization is explained"; check grep -q 'virtualization is turned off' "$PS1F"

# ---- P. checks that must fail
ready open; release 0.2.0; echo 0.0.0.0 > "$W/listen"; echo 200 > "$W/health"
run -NoClaude
label="a hub on every address is a FAIL"; check has "$out" "FAIL  Only this PC can reach the fleet"
label="a hub that answers without its key is a FAIL"; check has "$out" "FAIL  The fleet refuses a visitor without its key"
label="failed checks are exit 1"; check [ "$rc" = 1 ]
ready lxopen; release 0.2.0; echo '0.0.0.0:7343' > "$W/lxlisten"; run -NoClaude
label="a hub on every Linux address is a FAIL"; check has "$out" "FAIL  Only this PC can reach the fleet"
ready dies; release 0.2.0; touch "$W/hub_dies"; run -NoClaude
label="a hub that stops with the app is a FAIL"; check has "$out" "FAIL  The fleet stays up after Fleet UI closes"
ready dead; release 0.2.0; touch "$W/app_broken"; HUBWAIT=1 run -NoClaude
label="an app that never reaches the fleet is a FAIL"; check has "$out" "FAIL  Fleet UI opens the fleet"
ready tools; printf 'FW tool.fleet=1\nFW tool.bun=0\nFW tool.node=1\nFW tool.uv=1\nFW ver.node=v20.1.0\nFW page=0\n' > "$W/probe.tools"; run -NoClaude
label="a missing tool is named"; check grep -q 'FAIL  The fleet and its tools are in Ubuntu.*bun' "$REP"
label="an old node is named"; check grep -q 'FAIL  The fleet and its tools are in Ubuntu.*node 20' "$REP"
label="a missing page is a FAIL"; check has "$out" "FAIL  The fleet page is built"

# ---- Q. what writes no report (a dry run, bad usage), and the short one a restart leaves
world quiet; release 0.2.0
run -DryRun; label="a dry run plans the app and writes no report"; has "$out" "would download and quietly install the Fleet UI app" && [ ! -e "$REP" ]; check [ $? = 0 ]
run -Port 0; label="bad usage writes no report"; [ "$rc" = 2 ] && [ ! -e "$REP" ]; check [ $? = 0 ]
touch "$W/reboot"; run; label="a restart leaves a short report and says it carries on"; [ "$rc" = 3 ] && [ -f "$REP" ] && has "$out" "carries on by itself"; check [ $? = 0 ]
label="the restart report says Windows must restart and the setup carries on"; check grep -q '^Result: Windows has to be restarted.*carries on by itself' "$REP"
label="the restart report claims no check"; no grep -qE '^ *(PASS|FAIL|SKIP) ' "$REP"; check [ $? = 0 ]
label="the restart report holds no user or PC name"; no grep -qiE 'sam\.doe|FRONTDESK' "$REP"; check [ $? = 0 ]
rm -f "$W/pending" "$W/reboot"; run -NoKit -NoClaude -NoBrowser -NoApp
label="the finished run replaces the restart report"; grep -q '^Result: finished' "$REP" && no grep -q 'has to be restarted' "$REP"; check [ $? = 0 ]
world restartnokeep; touch "$W/reboot"; RUNONCE=/dev/null run
label="resume not kept: the restart report says to paste the line again"; grep -q '^Result: Windows has to be restarted.*paste the same line again' "$REP" && no grep -q '^Result:.*carries on by itself' "$REP"; check [ $? = 0 ]

# ---- S. Windows refuses to start a program (blocked, cancelled, file gone): one plain line, the checks still run (#1004)
ready refused; release 0.2.0; APPSETUP="$T/nothing-there" run
label="installer cannot start: the setup says so in one line with what to do"; check has "$out" "FAIL Fleet UI was not installed"
label="installer cannot start: it says to paste the line again"; printf '%s\n' "$out" | grep -F 'FAIL Fleet UI was not installed' | grep -qF 'paste the same line again'; check [ $? = 0 ]
label="installer cannot start: nothing unexpected, the checks still run"; [ "$rc" = 1 ] && no has "$out" "did not expect" && has "$out" "PASS  Ubuntu reaches the browser" && has "$out" "Only this PC can reach the fleet"; check [ $? = 0 ]
label="installer cannot start: the report names it"; check grep -q '^ *FAIL  Fleet UI is installed (the installer failed to start)' "$REP"
ready appblocked; release 0.2.0; APPCTL= APPEXE="$T/nothing-there" run
label="app cannot start: one line, the other checks still run"; [ "$rc" = 1 ] && no has "$out" "did not expect" && has "$out" "did not let Fleet UI start" && has "$out" "PASS  Ubuntu reaches the browser" && has "$out" "Only this PC can reach the fleet"; check [ $? = 0 ]
label="app cannot start: the report names it"; check grep -q '^ *FAIL  Fleet UI opens the fleet' "$REP"
ready browserblocked; release 0.2.0; WSTART="$T/nothing-there" run
label="browser cannot start: nothing unexpected, the check names it"; [ "$rc" = 1 ] && no has "$out" "did not expect" && grep -q '^ *FAIL  Ubuntu reaches the browser (Windows did not let the browser start)' "$REP"; check [ $? = 0 ]

# ---- T. a PC halfway through the earlier script: restart pending with its saved copy, WSL in, app already in
ready halfway; release 0.2.0; echo 0.2.0 > "$W/appver"; mkdir -p "$WL/fleet-bootstrap"
printf 'throw "old copy"\r\n' > "$WL/fleet-bootstrap/bootstrap.ps1"; printf 'old\r\n' > "$WL/fleet-bootstrap/resume.ps1"; echo old > "$W/runonce"
run
label="halfway PC: the new line finishes, installs nothing twice, asks for no permission"; [ "$rc" = 0 ] && [ ! -e "$W/setup.log" ] && [ ! -e "$W/elevate.log" ] && grep -q '^Result: finished' "$REP"; check [ $? = 0 ]

if [ "$fails" = 0 ]; then echo "ALL PASS"; exit 0; fi
echo "$fails FAILED"; exit 1

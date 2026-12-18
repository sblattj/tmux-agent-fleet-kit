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
trap '[ -n "${KEEP:-}" ] || rm -rf "${T:?}"' EXIT
fails=0
pass() { printf 'PASS %s\n' "$1"; }
fail() { printf 'FAIL %s\n' "$1"; fails=$((fails + 1)); }
has() { printf '%s' "$1" | grep -qF -- "$2"; }
check() { if "$@"; then pass "$label"; else fail "$label"; fi; }

# ---- static: the file exists, is ASCII (Windows PowerShell 5.1 reads a BOM-less file as ANSI), no personal paths
if [ -f "$PS1F" ]; then pass "install/windows/bootstrap.ps1 exists"; else fail "install/windows/bootstrap.ps1 exists"; fi
if [ -f "$PS1F" ] && ! LC_ALL=C grep -q '[^ -~	]' "$PS1F"; then pass "bootstrap.ps1 is plain ASCII"; else fail "bootstrap.ps1 is plain ASCII"; fi
if [ -f "$PS1F" ] && ! grep -qE "/$(printf Users)/|/home/[a-z]|C:[\\\\]$(printf Users)[\\\\][A-Za-z]" "$PS1F"; then pass "bootstrap.ps1 names no home path"; else fail "bootstrap.ps1 names no home path"; fi
# Q1297: the README section waits for the real PC check; docs/ui/windows.md names the starter meanwhile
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
# --status already exits 0 while -l and --set-default-version exit -1 until the restart (pending).
echo "wsl $*" >> "$W/wsl.log"
case ${1:-} in
  --status) [ -f "$W/installed" ] && { echo "Default Version: 2"; exit 0; }; echo "WSL is not installed"; exit 1 ;;
  -l) [ -f "$W/installed" ] || exit 1; [ -f "$W/pending" ] && exit 255; printf '  NAME      STATE           VERSION\n'
      [ -f "$W/distros" ] && while read -r n v; do printf '* %s    Stopped         %s\n' "$n" "$v"; done < "$W/distros"; exit 0 ;;
  --set-default-version) [ -f "$W/pending" ] && exit 255; echo "$2" > "$W/defver"; exit 0 ;;
  --shutdown|--terminate) exit 0 ;;
  --install)
    echo "WSL-SAYS installing"  # real wsl.exe prints progress; it must reach the screen, not the exit code
    if [ "${2:-}" = --no-distribution ]; then touch "$W/installed"; [ -f "$W/reboot" ] && touch "$W/pending"; exit 0; fi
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
        f=$W/scripts/$(printf '%02d' "$n").${u:-default}.sh
        printf '%s' "$b64" | base64 -d > "$f" 2>/dev/null || base64 -D <<< "$b64" > "$f"
        case $3 in *"bash -l"*) echo login > "$f.login" ;; esac
        echo "LINUX-SAYS script $n"
        if grep -q 'bootstrap.sh' "$f" && [ -f "$W/kitrc" ]; then exit "$(cat "$W/kitrc")"; fi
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
echo "START $*" >> "$W/start.log"; touch "$W/port_ok"
EOS
cat > "$FB/claude-install" <<'EOS'
#!/usr/bin/env bash
echo "CLAUDE-INSTALL" >> "$W/claude.log"
EOS
cat > "$FB/winget" <<'EOS'
#!/usr/bin/env bash
echo "WINGET $*" >> "$W/winget.log"
EOS
chmod +x "$FB"/*

# world NAME: a fresh fake PC under $T/NAME; sets W, WH (USERPROFILE), WL (LOCALAPPDATA), WB (browser root)
world() {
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
  out=$(cd "$T" && env W="$W" FLEET_WIN_WSL="$FB/wsl" FLEET_WIN_ELEVATE="$FB/elevate" FLEET_WIN_START="$FB/start" \
    FLEET_WIN_CLAUDE_INSTALL="$FB/claude-install" FLEET_WIN_WINGET="$FB/winget" FLEET_WIN_RUNONCE="$W/runonce" FLEET_WIN_RESTART_PENDING="$W/pending" \
    FLEET_WIN_HOME="$WH" FLEET_WIN_LOCALAPPDATA="$WL" FLEET_WIN_BROWSER_ROOTS="$WB" FLEET_WIN_BUILD="${BUILD:-26100}" \
    FLEET_WIN_CLAUDE_CMD=fleet-test-no-claude FLEET_WIN_GIT_CMD=bash FLEET_KIT_RAW=https://kit.invalid/raw \
    FLEET_WIN_STARTER_URL=https://kit.invalid/raw/install/windows/bootstrap.ps1 \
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
label="resume.ps1 reruns the saved copy with the same options"; check grep -qF -- "& '$WL/fleet-bootstrap/bootstrap.ps1' " "$RS" && grep -qF -- "-Yes" "$RS"
label="resume.ps1 hands on the exit code"; check [ "$(tr -d '\r' < "$RS" | tail -1)" = 'exit $LASTEXITCODE' ]
label="resume.ps1 keeps the kit scripts' source (FLEET_KIT_RAW) across the restart"; check grep -qxF "\$env:FLEET_KIT_RAW = 'https://kit.invalid/raw'" <(tr -d '\r' < "$RS")
label="resume.ps1 keeps -LinuxUser and -Browser"; check grep -qF -- "-LinuxUser 'sam'" "$RS" && grep -qF -- "-Browser 'edge'" "$RS"
label="the saved copy is this script"; check cmp -s "$PS1F" "$WL/fleet-bootstrap/bootstrap.ps1"
label="no distro install before the restart"; check [ ! -e "$W/distros" ]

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
label="what passwd prints reaches the screen"; check has "$out" "PASSWD-SAYS updated"
label="a Linux step that exits 0 is not reported as a failure"; check [ -z "$(printf '%s\n' "$out" | grep -E 'exited|FAIL')" ]
label="WSL 2 is the default version"; check grep -qx 2 "$W/defver"
label="Ubuntu installed as WSL 2 with --no-launch"; check grep -qx "wsl --install -d Ubuntu --no-launch --version 2" "$W/wsl.log"
mk=$(script_with useradd)
label="the Linux user is created as root"; check [ -n "$mk" ] && case $mk in *.root.sh) true ;; *) false ;; esac
label="the user is made the default in /etc/wsl.conf"; check grep -q "default=sam" "$mk"
label="Linux asks for the user's password"; check grep -qx "passwd sam" "$W/passwd.log"
label=".wslconfig gets networkingMode=mirrored under [wsl2]"; check [ "$(tr -d '\r' < "$WH/.wslconfig" | head -2 | tr '\n' ' ')" = "[wsl2] networkingMode=mirrored " ]
label=".wslconfig has exactly one networkingMode"; check [ "$(grep -c networkingMode "$WH/.wslconfig")" = 1 ]
label="wsl --shutdown after the change"; check grep -qx "wsl --shutdown" "$W/wsl.log"
LCH=$WL/fleet-bootstrap/fleet-cdp-browser.cmd
label="launcher starts Edge"; check grep -qF "$WB/Microsoft/Edge/Application/msedge.exe" "$LCH"
label="launcher opens the debug port on loopback"; check grep -qF -- "--remote-debugging-port=9222 --remote-debugging-address=127.0.0.1" "$LCH"
label="Edge gets cdp-toolkit's profile dir (shared with cdp browser-launch)"; check grep -qF -- "--user-data-dir=\"$WL/cdp-toolkit/edge-profile\"" "$LCH"
cdps=$(script_with 'fleet cdp browser')
label="CDP_PORT block is written as the Linux user"; check [ -n "$cdps" ] && case $cdps in *.sam.sh) true ;; *) false ;; esac
root=$(script_with 'install/linux-root.sh')
label="linux-root.sh runs as root, from the kit ref"; check [ -n "$root" ] && grep -qF "curl -fsSL -o \"\$f\" 'https://kit.invalid/raw/install/linux-root.sh'" "$root" && case $root in *.root.sh) true ;; *) false ;; esac
kit=$(script_with 'bootstrap.sh')
label="-Yes is handed on to bootstrap.sh as --yes (never ask)"; check grep -qF "'--yes'" "$kit"
label="bootstrap.sh runs as the Linux user in a login shell"; check [ -n "$kit" ] && [ -f "$kit.login" ] && case $kit in *.sam.sh) true ;; *) false ;; esac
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
: > "$LX/log"; lx "$root"; label="root script runs the downloaded linux-root.sh"; check [ $? = 0 ] && grep -qx "ran linux-root.sh " "$LX/log"
: > "$LX/log"; lx "$kit"; label="user script runs bootstrap.sh with its args"; check [ $? = 0 ] && grep -qxF "ran bootstrap.sh --no-desks --human Sam Doe --github-user samdoe" "$LX/log"
: > "$LX/log"; CURL_FAIL=1 lx "$root"; rcf=$?; label="a failed download of linux-root.sh is a failure, not ok"; check [ "$rcf" != 0 ] && [ ! -s "$LX/log" ]
CURL_FAIL=1 lx "$kit"; rcf=$?; label="a failed download of bootstrap.sh is a failure, not ok"; check [ "$rcf" != 0 ] && has "$(cat "$LX/out")" "could not download"
lx "$cdps"; label="the cdp block names the browser exe as Linux sees it (EDGE_BIN)"; check grep -qxF "export EDGE_BIN='/mnt/c/Program Files/Edge/msedge.exe'" "$LX/home/.bashrc" && grep -qxF "export CDP_PORT=9222 CDP_BROWSER_APP=edge" "$LX/home/.bashrc"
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
label="no ~/.zshenv for a bash user"; check [ ! -e "$LH/.zshenv" ]
sed 's/9222/9333/g' "$cdps" > "$T/cdp9333.sh"; HOME=$LH bash "$T/cdp9333.sh" > /dev/null 2>&1
label="a new port replaces the block"; check [ "$(grep -c '^export CDP_PORT=' "$LH/.bashrc")" = 1 ] && grep -qx 'export CDP_PORT=9333 CDP_BROWSER_APP=edge' "$LH/.bashrc"

# ---- D. rerun: nothing installed twice, files unchanged
echo sam > "$W/user.Ubuntu"; : > "$W/wsl.log"; rm -f "$W/passwd.log"
w0=$(cksum < "$WH/.wslconfig"); c0=$(cksum < "$LCH"); n0=$(ls "$W/scripts" | grep -c '\.sh$')
run -Yes -Browser edge
label="rerun exits 0"; check [ "$rc" = 0 ]
label="rerun installs no distro"; check [ -z "$(grep -F -- '--install' "$W/wsl.log")" ]
label="rerun runs no wsl --shutdown"; check [ -z "$(grep -F -- '--shutdown' "$W/wsl.log")" ]
label="rerun keeps .wslconfig as it is"; check [ "$(cksum < "$WH/.wslconfig")" = "$w0" ]
label="rerun keeps the launcher as it is"; check [ "$(cksum < "$LCH")" = "$c0" ]
label="rerun creates no user and asks no password"; check [ ! -e "$W/passwd.log" ] && [ -z "$(grep -l useradd $(ls "$W"/scripts/*.sh | tail -n +$((n0 + 1))) 2>/dev/null)" ]
label="rerun names the existing Linux user"; check has "$out" "ok: Linux user: sam"

# ---- E. dry run on a ready PC: bootstrap.sh's own dry run, nothing written
: > "$W/wsl.log"; h1=$(tree_sum "$T/fresh/home"); l1=$(tree_sum "$T/fresh/local"); n1=$(ls "$W/scripts" | grep -c '\.sh$')
rm -f "$WH/.wslconfig"; h1=$(tree_sum "$T/fresh/home")
run -DryRun -Yes -Browser chrome
label="dry run on a ready PC exits 0"; check [ "$rc" = 0 ]
last=$(ls "$W"/scripts/*.sh | tail -1)
label="dry run hands --dry-run to bootstrap.sh"; check [ "$(ls "$W/scripts" | grep -c '\.sh$')" = $((n1 + 1)) ] && grep -qF -- "'--no-desks' '--dry-run'" "$last"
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

# ---- L. without -Yes nothing adds --yes: bootstrap.sh may still ask on the terminal
world noyes; touch "$W/installed"; echo "Ubuntu 2" > "$W/distros"; echo sam > "$W/user.Ubuntu"
run -LinuxUser sam -Browser edge -NoClaude
kit=$(grep -l -F -- 'bootstrap.sh' "$W"/scripts/*.sh 2>/dev/null | tail -1)
label="a run without -Yes exits 0"; check [ "$rc" = 0 ]
label="without -Yes no --yes goes to bootstrap.sh"; check [ -n "$kit" ] && ! grep -qF -- "--yes" "$kit"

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

if [ "$fails" = 0 ]; then echo "ALL PASS"; exit 0; fi
echo "$fails FAILED"; exit 1

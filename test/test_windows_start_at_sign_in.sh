#!/usr/bin/env bash
# Issue #1028: after a Windows restart nothing started the desks or the relay. The Windows starter registers one task
# for the signed-in user that runs `fleet start --at-sign-in` in Linux: no admin rights, no window, unchanged by a
# second run, never put back once the person removed it, never switched on again once they disabled it.
# Runs bootstrap.ps1 under pwsh (FLEET_TEST_PWSH, else pwsh on PATH; none: SKIP) with a fake schtasks and a fake wsl.
# What only a real PC can show (no admin prompt, no window, Task Scheduler taking the file) is in docs/ui/windows.md.
# SIGN_IN_TEST_KIT runs another tree (the red run against main). One PASS/FAIL per assertion; exit 1 on any FAIL.
set -u
HERE=$(cd "$(dirname "$0")" && pwd -P); ROOT=$(cd "${SIGN_IN_TEST_KIT:-$HERE/..}" && pwd -P)
PS1F=$ROOT/install/windows/bootstrap.ps1
PWSH=${FLEET_TEST_PWSH:-$(command -v pwsh 2>/dev/null || true)}
if [ -z "$PWSH" ] || ! "$PWSH" -NoProfile -c 'exit 0' >/dev/null 2>&1; then echo "SKIP no pwsh (set FLEET_TEST_PWSH)"; exit 0; fi
T=$(mktemp -d "${TMPDIR:-/tmp}/fleetsignin.XXXXXX"); T=$(cd "$T" && pwd -P); trap 'rm -rf "${T:?}"' EXIT
fails=0
t() { local l=$1; shift; if "$@"; then echo "PASS $l"; else echo "FAIL $l"; fails=$((fails + 1)); fi; }
has() { case $1 in *"$2"*) return 0 ;; esac; return 1; }
no() { ! "$@"; }

FB=$T/fakebin; mkdir -p "$FB" "$T/home"
cat > "$FB/wsl" <<'EOS'
#!/usr/bin/env bash
# a PC with WSL, Ubuntu and the Linux user sam; answers the starter's probes by their first line
echo "wsl $*" >> "$W/wsl.log"
case ${1:-} in
  --status) [ ! -f "$W/fresh" ]; exit ;;
  -l) [ ! -f "$W/fresh" ] || exit 1; printf '  NAME      STATE           VERSION\n* Ubuntu    Stopped         2\n'; exit 0 ;;
  -d) while [ "$1" != -e ]; do shift; done; shift ;;
  *) exit 0 ;;
esac
case $1 in
  id) echo sam; exit 0 ;;
  bash) b=${3#*echo }; s=$(printf '%s' "${b%%|base64*}" | { base64 -d 2>/dev/null || base64 -D; }) ;;
  *) exit 0 ;;
esac
case $s in
  "# fleet-probe tools"*) for x in fleet bun node uv claude git tmux; do echo "FW tool.$x=1"; done; echo "FW page=1" ;;
  "# fleet-probe hub"*) echo "FW hub=1"; echo "FW port=7343"; echo "FW id=1"; echo "FW listen=127.0.0.1:7343" ;;
  "# fleet-probe sign-in"*) echo "profile noise"; cat "$W/kit" ;;
  *bootstrap.sh*) echo kit >> "$W/kit.log" ;;
esac
exit 0
EOS
cat > "$FB/schtasks" <<'EOS'
#!/usr/bin/env python3
"""Windows' schtasks as far as the starter uses it: tasks are files in $W/tasks. It refuses what the real one refuses a
normal user (Microsoft, MS-TSCH 3.2.5.1.1: a sign-in trigger that names nobody or somebody else, a raised run level)."""
import os, sys, xml.etree.ElementTree as E
W = os.environ["W"]; a = sys.argv[1:]; low = [x.lower() for x in a]
open(W + "/schtasks.log", "a").write(" ".join(a) + "\n")
def opt(k):
    return a[low.index(k) + 1] if k in low and low.index(k) + 1 < len(a) else None
def die(m):
    sys.stderr.write("ERROR: %s\n" % m); sys.exit(1)
os.makedirs(W + "/tasks", exist_ok=True)
f = os.path.join(W, "tasks", opt("/tn") or "")
if low[0] == "/query":
    if not os.path.isfile(f): die("The system cannot find the file specified.")
    if "/xml" in low: sys.stdout.write(open(f, encoding="utf-16").read())
elif low[0] == "/create":
    if os.path.exists(W + "/deny"): die("Access is denied.")
    if "/f" not in low and os.path.isfile(f): die("it asks before it replaces a task")
    raw = open(opt("/xml"), "rb").read()
    if raw[:2] != b"\xff\xfe": die("(1,40)::ERROR: unable to switch the encoding")
    try: x = E.fromstring(raw)
    except E.ParseError as e: die("The task XML is malformed. %s" % e)
    n = {"t": "http://schemas.microsoft.com/windows/2004/02/mit/task"}
    who = lambda p: (x.find(p, n).text if x.find(p, n) is not None else "")
    if who("t:Triggers/t:LogonTrigger/t:UserId") != os.environ["FLEET_WIN_SID"]: die("Access is denied.")
    if who("t:Principals/t:Principal/t:UserId") != os.environ["FLEET_WIN_SID"]: die("Access is denied.")
    if who("t:Principals/t:Principal/t:RunLevel") not in ("", "LeastPrivilege"): die("Access is denied.")
    open(f, "wb").write(raw)
else: die("Invalid argument/option")
EOS
printf '#!/usr/bin/env bash\nprintf 403\n' > "$FB/curl"
printf '#!/usr/bin/env bash\necho 127.0.0.1\n' > "$FB/listen"
printf '#!/usr/bin/env bash\necho "ELEVATE $*" >> "$W/elevate.log"\n' > "$FB/elevate"
chmod +x "$FB"/*

SID=S-1-5-21-1-2-3-1001
pc() { W=$T/$1; mkdir -p "$W/home" "$W/local" "$W/desk"; : > "$W/wsl.log"; : > "$W/schtasks.log"
  printf 'FW fleet=/home/sam/.local/bin/fleet\nFW atsignin=1\n' > "$W/kit"; }
run() { # ARGS...: the starter on the current PC: $out, $rc
  out=$(cd "$T" && env HOME="$T/home" W="$W" FLEET_WIN_WSL="$FB/wsl" FLEET_WIN_SCHTASKS="${SCHTASKS:-$FB/schtasks}" FLEET_WIN_SID=$SID \
    FLEET_WIN_ELEVATE="$FB/elevate" FLEET_WIN_RUNONCE="$W/runonce" FLEET_WIN_RUNONCE_WAIT=0.2 FLEET_WIN_RESTART_PENDING="$W/pending" \
    FLEET_WIN_HOME="$W/home" FLEET_WIN_LOCALAPPDATA="$W/local" FLEET_WIN_BUILD=26100 FLEET_KIT_RAW=https://kit.invalid/raw \
    FLEET_WIN_DESKTOP="$W/desk" FLEET_WIN_CURL="$FB/curl" FLEET_WIN_LISTEN="$FB/listen" FLEET_WIN_WINDOWS=/usr/bin/true \
    FLEET_WIN_METRICS="$W/metrics" FLEET_WIN_HUB_WAIT=10 USERNAME=Sam.Doe COMPUTERNAME=FRONTDESK-PC USERPROFILE="$W/home" \
    "$PWSH" -NoProfile -NonInteractive -File "$PS1F" -NoBrowser -NoClaude -NoApp "$@" < /dev/null 2>&1); rc=$?
}
creates() { grep -ci '^/create' "$W/schtasks.log"; }
TN=FleetStartAtSignIn-Sam.Doe
xml() { python3 - "$W/tasks/$TN" "$1" <<'EOS'
import sys, xml.etree.ElementTree as E
try: x = E.fromstring(open(sys.argv[1], "rb").read())
except OSError: sys.exit(1)
n = {"t": "http://schemas.microsoft.com/windows/2004/02/mit/task"}
print("|".join((e.text or "") for e in x.findall(sys.argv[2], n)))
EOS
}

# ---- a PC the setup finishes on
pc a; run
t "control: the setup ran the kit's bootstrap.sh and exits 0" test "$rc:$(cat "$W/kit.log" 2>/dev/null)" = 0:kit
t "it registers one start at sign-in" test "$(creates)" = 1
t "for this Windows user, at sign-in" test "$(xml t:Triggers/t:LogonTrigger/t:UserId)" = "$SID"
t "as a normal user, only while signed in, with no password" test "$(xml t:Principals/t:Principal/t:LogonType)$(xml t:Principals/t:Principal/t:RunLevel)" = InteractiveTokenLeastPrivilege
t "no admin prompt for it" test ! -e "$W/elevate.log"
t "through the console host without a window" has "$(xml t:Actions/t:Exec/t:Command)" 'System32\conhost.exe'
t "it runs fleet start --at-sign-in as the Linux user, with a login shell" test "$(xml t:Actions/t:Exec/t:Arguments)" = "--headless $FB/wsl -d Ubuntu -u sam -e bash -l /home/sam/.local/bin/fleet start --at-sign-in"
t "on battery too, with no time limit, one at a time" test "$(xml t:Settings/t:DisallowStartIfOnBatteries) $(xml t:Settings/t:StopIfGoingOnBatteries) $(xml t:Settings/t:ExecutionTimeLimit) $(xml t:Settings/t:MultipleInstancesPolicy)" = "false false PT0S IgnoreNew"
t "it tells the person" has "$out" "start by themselves when you sign in"
t "and how to remove it" has "$out" "schtasks /Delete /TN $TN /F"
t "the report does not name the person" no grep -q "Sam.Doe" "$W/desk/fleet-setup-report.txt"

cp "$W/tasks/$TN" "$W/before" 2>/dev/null; : > "$W/schtasks.log"; run
t "a second run registers nothing" test "$rc:$(creates)" = 0:0
t "and leaves the task as it was" cmp -s "$W/tasks/$TN" "$W/before"

# the person switched it off in Task Scheduler
python3 - "$W/tasks/$TN" <<'EOS' 2>/dev/null
import sys
s = open(sys.argv[1], encoding="utf-16").read().replace("<Settings>", "<Settings><Enabled>false</Enabled>")
open(sys.argv[1], "w", encoding="utf-16").write(s)
EOS
printf 'FW fleet=/opt/other/fleet\nFW atsignin=1\n' > "$W/kit"; : > "$W/schtasks.log"; run
t "one the person disabled stays disabled, even when its command changed" test "$(creates):$(xml t:Settings/t:Enabled)" = 0:false

# the person removed it
rm -f "$W/tasks/$TN"; : > "$W/schtasks.log"; run
t "one the person removed stays removed" test "$rc:$(creates)" = 0:0
t "and the setup says how to get it back" has "$out" "-StartAtSignIn"
run -StartAtSignIn
t "-StartAtSignIn registers it again" test "$(creates):$(xml t:Actions/t:Exec/t:Arguments | grep -c /opt/other/fleet)" = 1:1
printf 'FW fleet=/home/sam/.local/bin/fleet\nFW atsignin=1\n' > "$W/kit"; run
t "a changed command replaces the task" has "$(xml t:Actions/t:Exec/t:Arguments)" "/home/sam/.local/bin/fleet start"

printf 'FW fleet=/home/sam/.local/bin/Fleet\nFW atsignin=1\n' > "$W/kit"; run
t "also when only upper and lower case differ" has "$(xml t:Actions/t:Exec/t:Arguments)" "/home/sam/.local/bin/Fleet start"

# ---- Windows says no, or cannot be asked
pc b; touch "$W/deny"; run
t "refused by Windows: a warning, the setup still finishes" bash -c '[ "$1" = 0 ] && case $2 in *"Windows did not accept"*) ;; *) exit 1 ;; esac' _ "$rc" "$out"
rm -f "$W/deny"; run
t "and a later run tries again" test -f "$W/tasks/$TN"
pc c; SCHTASKS=$T/no-such-schtasks run
t "no schtasks: the setup still finishes" bash -c '[ "$1" = 0 ] && case $2 in *"Windows did not accept"*) ;; *) exit 1 ;; esac' _ "$rc" "$out"
pc d; printf 'FW fleet=/home/sam/.local/bin/fleet\nFW atsignin=0\n' > "$W/kit"; run
t "an older kit without it: nothing registered, the setup finishes" test "$rc:$(creates)" = 0:0

# ---- nothing to start, or only looking
pc e; run -NoKit
t "-NoKit registers nothing" test "$(creates)" = 0
pc f; touch "$W/fresh"; run -DryRun
t "a dry run plans it" has "$out" "would register a start at sign-in"
t "a dry run asks Windows and Linux nothing for it" test ! -s "$W/schtasks.log" -a -z "$(grep -v -E '^wsl (--status|-l -v)$' "$W/wsl.log")"
pc g; run -DryRun
t "a dry run on a PC that has Ubuntu registers nothing either" test "$rc:$(cat "$W/schtasks.log"):$(grep -c . "$W/kit.log")" = "0::1"

[ "$fails" = 0 ] && echo "ALL PASS" || { echo "$fails FAILED"; exit 1; }

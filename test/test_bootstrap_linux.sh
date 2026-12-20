#!/usr/bin/env bash
# Issue #916: bootstrap.sh sets up a new person on Ubuntu (WSL 2) too. With FLEET_BOOTSTRAP_OS=Linux and no Homebrew:
# the root half (apt packages) is install/linux-root.sh, never run by the bootstrap (exit 3 names it when packages are
# missing); node 22+, bun and uv come from the pinned, checksummed archives in deps/linux/toolchain.json under the
# person's home; Claude Code from its own installer; ~/.local/bin on PATH through ~/.profile for bash; Windows shims
# under /mnt/ (WSL appends the Windows PATH) never count as installed. Everything runs against a throwaway HOME with a
# minimal PATH: stub root packages, a test pins file whose file:// archives this test builds, a stub Claude installer,
# a stub tools module, a stub fleet that logs `desks` and `doctor`, and tripwire sudo/ssh/apt-get. Never touches the
# real HOME, the live fleet or the network. One PASS/FAIL line per assertion; exit 1 on any FAIL.
set -u
for v in $(env | sed -n 's/^\(FLEET_[A-Za-z0-9_]*\)=.*/\1/p'); do unset "$v"; done
export FLEET_UI_PAGES=off  # never fetch the Fleet UI page from GitHub (#1021)
. "$(dirname "$0")/no_host_roles.sh"
unset CODEX_HOME KIRO_HOME XDG_CONFIG_HOME XDG_DATA_HOME XDG_STATE_HOME CDP_BROWSER_APP CDP_PORT CDP_BASE
ROOT=$(cd "$(dirname "$0")/.." && pwd -P)
REAL_HOME=$HOME
T=$(mktemp -d "${TMPDIR:-/tmp}/fleetbl.XXXXXX"); T=$(cd "$T" && pwd -P)
case $T in /*/fleetbl.*) ;; *) echo "FAIL bad scratch dir '$T'"; exit 1 ;; esac
trap '[ -n "${KEEP:-}" ] || rm -rf "${T:?}"' EXIT
fails=0
pass() { printf 'PASS %s\n' "$1"; }
fail() { printf 'FAIL %s\n' "$1"; fails=$((fails + 1)); }
t() { local label=$1; shift; if "$@" >/dev/null 2>&1; then pass "$label"; else fail "$label"; fi; }
has() { printf '%s' "$1" | grep -qF -- "$2"; }
tree_sum() { (cd "$1" && find . -print0 2>/dev/null | sort -z | xargs -0 ls -ld 2>/dev/null | sed 's/  */ /g' | cut -d' ' -f1,5,9-; find . -type f -print0 | sort -z | xargs -0 cat 2>/dev/null) | cksum; }
sha() { if command -v sha256sum >/dev/null 2>&1; then sha256sum "$1" | cut -d' ' -f1; else shasum -a 256 "$1" | cut -d' ' -f1; fi; }

LOG=$T/calls.log; TRIP=$T/trip.log; : > "$LOG"; : > "$TRIP"
export STUBLOG=$LOG TRIPLOG=$TRIP

TOOLS=$T/tools STUBS=$T/stubs PKG=$T/pkg WIN=$T/winmnt/c/bin
mkdir -p "$TOOLS" "$STUBS" "$PKG" "$WIN"
for n in jq python3 git curl unzip tar xz gzip; do p=$(command -v "$n") && ln -s "$p" "$TOOLS/$n"; done
for n in sudo ssh apt-get apt brew; do printf '#!/bin/sh\necho "TRIP %s $*" >> "$TRIPLOG"\nexit 97\n' "$n" > "$STUBS/$n"; done
# the apt half, as if install/linux-root.sh had run: fake tmux mosh-server gh
for n in tmux mosh-server gh; do printf '#!/bin/sh\necho "%s 9.9"\n' "$n" > "$PKG/$n"; done
# Windows shims WSL puts on PATH: a claude.exe and a node that must not count as installed
printf '#!/bin/sh\necho "WINDOWS claude $*" >> "$STUBLOG"\n' > "$WIN/claude"
printf '#!/bin/sh\necho v24.0.0\n' > "$WIN/node"
# stub fleet: desks and doctor are logged; everything else goes to the real kit
cat > "$STUBS/fleet" <<EOS
#!/bin/sh
# UI_CLIENT=1: a kit whose fleet ui build has --client (#922), the build is logged instead of run; unset or 0: an
# older kit, whose fleet ui build has no --client (this checkout's own bin/fleet has it, so it is never asked)
if [ "\$1 \$2" = "ui build" ]; then
  if [ "\${UI_CLIENT:-0}" = 1 ]; then
    case \$3 in --help) echo "usage: fleet ui build [--client]"; exit 0 ;; *) echo "fleet \$*" >> "\$STUBLOG"; exit 0 ;; esac
  fi
  echo "usage: fleet ui {serve,url,build}" >&2; exit 2
fi
case \$1 in desks|doctor) echo "fleet \$*" >> "\$STUBLOG"; [ "\$1" = doctor ] && exit "\${DOCTOR_RC:-0}"; exit 0 ;; esac
exec bash "$ROOT/bin/fleet" "\$@"
EOS
printf '#!/bin/sh\necho "tools $*" >> "$STUBLOG"\necho "    ok: fake-tool 1.0"\nexit 0\n' > "$STUBS/tools.sh"
# stub Claude Code installer: what https://claude.ai/install.sh does, into the person's ~/.local/bin
cat > "$T/claude-install.sh" <<'EOS'
#!/bin/bash
echo "claude-installer $*" >> "$STUBLOG"
mkdir -p "$HOME/.local/bin"
printf '#!/bin/sh\necho "claude $*" >> "$STUBLOG"\nexit 0\n' > "$HOME/.local/bin/claude"
chmod +x "$HOME/.local/bin/claude"
EOS
chmod +x "$STUBS"/* "$PKG"/* "$WIN"/* "$T/claude-install.sh"

# fake vendor archives, laid out like the real ones, and a pins file naming them by file:// URL and sha256
A=$T/archives; mkdir -p "$A/src"
mk_bin() { mkdir -p "$(dirname "$1")"; printf '#!/bin/sh\necho "%s"\n' "$2" > "$1"; chmod +x "$1"; }
mk_bin "$A/src/node-v24.22.3-linux-x64/bin/node" v24.22.3
mk_bin "$A/src/node-v24.22.3-linux-x64/bin/npm" 11.0.0
ln -s node "$A/src/node-v24.22.3-linux-x64/bin/npx"
mk_bin "$A/src/bun-linux-x64/bun" 1.4.5
mk_bin "$A/src/uv-x86_64-unknown-linux-gnu/uv" "uv 0.9.0"
mk_bin "$A/src/uv-x86_64-unknown-linux-gnu/uvx" "uvx 0.9.0"
find "$A/src" -type d -exec chmod 755 {} +
# #940: zip is not on every box (the release gate's Linux machine has unzip only); python3 zipfile makes the same archive
zipdir() { # <zip> <dir>: zip -r, keeping each file's mode so the unpacked bun stays executable
  if command -v zip >/dev/null 2>&1; then zip -qr "$1" "$2"; return; fi
  python3 -c 'import os, sys, zipfile
z = zipfile.ZipFile(sys.argv[1], "w", zipfile.ZIP_DEFLATED)
for root, dirs, files in os.walk(sys.argv[2]):
    for n in sorted(dirs) + sorted(files):
        z.write(os.path.join(root, n))
z.close()' "$1" "$2"
}
(cd "$A/src" && tar -cJf "$A/node.tar.xz" node-v24.22.3-linux-x64 && tar -czf "$A/uv.tar.gz" uv-x86_64-unknown-linux-gnu \
  && zipdir "$A/bun.zip" bun-linux-x64)
pins() { # [bad-tool]: a pins file; the named tool gets a wrong sha256
  local bad=${1:-} ns bs us; ns=$(sha "$A/node.tar.xz"); bs=$(sha "$A/bun.zip"); us=$(sha "$A/uv.tar.gz")
  [ "$bad" != node ] || ns=0000000000000000000000000000000000000000000000000000000000000000
  jq -n --arg a "$A" --arg ns "$ns" --arg bs "$bs" --arg us "$us" '{
    node: {version: "24.22.3", assets: {x64: {url: ("file://" + $a + "/node.tar.xz"), sha256: $ns, dir: "node-v24.22.3-linux-x64"}}},
    bun:  {version: "1.4.5",   assets: {x64: {url: ("file://" + $a + "/bun.zip"),     sha256: $bs, dir: "bun-linux-x64"}}},
    uv:   {version: "0.9.0",   assets: {x64: {url: ("file://" + $a + "/uv.tar.gz"),   sha256: $us, dir: "uv-x86_64-unknown-linux-gnu"}}}}'
}
pins > "$T/pins.json"; pins node > "$T/pins-bad.json"

SYS=$T/sys; mkdir -p "$SYS" "$T/sshbase"
for d in /usr/bin /bin /usr/sbin /sbin; do for f in "$d"/*; do
  case ${f##*/} in tmux|mosh|mosh-server|mosh-client|node|npm|npx|bun|bunx|uv|uvx|gh|claude|git|python3|jq|brew|apt|apt-get|sudo|ssh|curl|unzip|xz|tar|gzip) continue ;; esac
  [ -e "$f" ] && [ ! -e "$SYS/${f##*/}" ] && ln -s "$f" "$SYS/${f##*/}"
done; done
BASEPATH=$STUBS:$PKG:$TOOLS:$SYS:$WIN
SB=$T/sb; mkdir -p "$SB/bin" "$SB/etc/ssh/sshd_config.d"

newhome() { H=$T/home.$1; rm -rf "${H:?}"; mkdir -p "$H"; }
# The person's own environment on Ubuntu: throwaway HOME, bash login shell, minimal PATH, no tty answers.
B() {
  ( export HOME=$H PATH=${BPATH:-$BASEPATH} SHELL=/bin/bash FLEET_BIN=$STUBS/fleet FLEET_REMOTE_SANDBOX=$SB FLEET_REMOTE_OS=Linux \
      FLEET_REMOTE_SSH_SHELL=/bin/bash FLEET_REMOTE_SSH_BASEPATH=$T/sshbase FLEET_BOOTSTRAP_OS=Linux FLEET_BOOTSTRAP_ARCH=x64 \
      FLEET_LINUX_TOOLCHAIN=${PINS:-$T/pins.json} FLEET_CLAUDE_INSTALL_URL=file://$T/claude-install.sh \
      FLEET_BOOTSTRAP_WINPATH_RE="^$T/winmnt/" FLEET_TMUX_SOCKET=bltest-$$ FLEET_TMUX_SESSION=blsess FLEET_CDP_INSTALL=0 \
      FLEET_BOOTSTRAP_TOOLS=$STUBS/tools.sh FLEET_BOOTSTRAP_TTY=/dev/null LANG=en_US.UTF-8
    "$@" )
}
BS() { B /bin/bash "$ROOT/bootstrap.sh" --no-desks "$@" 2>&1; }
LB() { printf '%s' "$H/.local/bin"; }
TC() { printf '%s' "$H/.local/lib/fleet-toolchain"; }

# ============================================== (1) fresh Ubuntu: root packages in, no node, bun, uv or claude
newhome first; : > "$LOG"
out=$(BS --yes --human "Alex Example" --github-user alex-example); rc=$?
[ -z "${DEBUG:-}" ] || printf '%s\n' "$out" > "$T/first.out"
t "linux: first run exits 0" test "$rc" = 0
t "linux: no Homebrew, apt or sudo is called" test ! -s "$TRIP"
t "linux: node 24.22.3 from the pinned archive, linked into ~/.local/bin" test "$("$(LB)/node" --version 2>/dev/null)" = v24.22.3
t "linux: node lives under the toolchain dir" bash -c 'case $(readlink "$1") in "$2"/node-24.22.3/*) ;; *) exit 1 ;; esac' _ "$(LB)/node" "$(TC)"
t "linux: npm and npx linked too" test -x "$(LB)/npm" -a -e "$(LB)/npx"
t "linux: bun 1.4.5 linked" test "$("$(LB)/bun" 2>/dev/null)" = 1.4.5
t "linux: bunx is bun" test "$(readlink "$(LB)/bunx")" = "$(readlink "$(LB)/bun")"
t "linux: uv and uvx linked" test -x "$(LB)/uv" -a -x "$(LB)/uvx"
t "linux: Claude Code from its own installer (not the Windows shim)" grep -q '^claude-installer' "$LOG"
t "linux: the Windows claude shim is never run" bash -c '! grep -q "^WINDOWS" "$1"' _ "$LOG"
t "linux: claude is in ~/.local/bin" test -x "$(LB)/claude"
t "linux: the kit plugin is installed through the new claude (install/claude.sh ran)" has "$out" "install/claude.sh"
t "linux: ~/.local/bin on PATH through a marker block in ~/.profile (bash)" grep -qF 'export PATH="$HOME/.local/bin:$PATH"' "$H/.profile"
t "linux: ~/.zshenv is not written for a bash person" test ! -e "$H/.zshenv"
t "linux: sources.json names the person's GitHub user" test "$(jq -r '.prSweep.hosts[0].me' "$H/.local/state/fleet/sources.json")" = alex-example
t "linux: the tools module ran" grep -qx 'tools --yes' "$LOG"
t "linux: fleet doctor install is the last fleet call" test "$(grep '^fleet ' "$LOG" | tail -1)" = 'fleet doctor install'
t "linux: OrbStack is not offered (macOS only)" bash -c '! printf "%s" "$1" | grep -q -- "--orbstack adds it"' _ "$out"
t "linux: home holds no path of the real HOME" bash -c '! grep -rqF -- "$1/" "$2"' _ "$REAL_HOME" "$H"

# ============================================== (2) idempotent rerun: nothing downloaded, nothing changed
# the root script is stamped with the minute it was written: an older stamp must not make the rerun rewrite it
RS=$H/.local/state/fleet/bootstrap-root.sh
t "linux: the root script is written" test -f "$RS"
sed 's/ on [0-9T:-]*Z\./ on 2000-01-01T00:00Z./' "$RS" > "$RS.t" && cat "$RS.t" > "$RS" && rm -f "$RS.t"
t "control: the stamp was backdated" grep -q '2000-01-01T00:00Z' "$RS"
s1=$(tree_sum "$(TC)"); p1=$(cksum < "$H/.profile"); s2=$(tree_sum "$H/.local/state/fleet"); : > "$LOG"
out=$(BS --yes --human "Alex Example" --github-user alex-example); rc=$?
t "linux rerun: exits 0" test "$rc" = 0
t "linux rerun: no download" bash -c '! printf "%s" "$1" | grep -q "downloading"' _ "$out"
t "linux rerun: the Claude installer does not run again" bash -c '! grep -q "^claude-installer" "$1"' _ "$LOG"
t "linux rerun: toolchain byte-identical" test "$s1" = "$(tree_sum "$(TC)")"
t "linux rerun: ~/.profile unchanged" test "$p1" = "$(cksum < "$H/.profile")"
t "linux rerun: the fleet state dir byte-identical" test "$s2" = "$(tree_sum "$H/.local/state/fleet")"

# ============================================== (3) root packages missing: exit 3, the root script is named, nothing else
newhome noroot; : > "$LOG"
out=$(BPATH=$STUBS:$TOOLS:$SYS B /bin/bash "$ROOT/bootstrap.sh" --no-desks --yes 2>&1); rc=$?
t "linux, no tmux/mosh/gh: exit 3" test "$rc" = 3
t "...names install/linux-root.sh, run as root" has "$out" "install/linux-root.sh"
t "...names the missing packages" has "$out" "tmux"
t "...downloads nothing" test ! -e "$(TC)"
t "...runs no sudo itself" test ! -s "$TRIP"

# ============================================== (4) an old apt node: the pinned one is installed and comes first
newhome oldnode; OLD=$T/oldnode; mkdir -p "$OLD"; printf '#!/bin/sh\necho v18.19.1\n' > "$OLD/node"; chmod +x "$OLD/node"
out=$(BPATH=$BASEPATH:$OLD B /bin/bash "$ROOT/bootstrap.sh" --no-desks --yes 2>&1); rc=$?
t "linux, node 18 on PATH: the pinned node 24 is installed" test "$("$(LB)/node" --version 2>/dev/null)" = v24.22.3

# ============================================== (5) checksum mismatch: refused, nothing linked
newhome badsum; : > "$LOG"
out=$(PINS=$T/pins-bad.json BS --yes); rc=$?
t "linux, wrong node sha256: exit non-zero" test "$rc" != 0
t "...says sha256 mismatch" has "$out" "sha256"
t "...node is not linked" test ! -e "$(LB)/node"
t "...the unpacked archive is not kept" bash -c '[ ! -d "$1" ] || [ -z "$(ls "$1" | grep "^node")" ]' _ "$(TC)"

# ============================================== (6) dry run writes nothing and prints the plan
newhome dry; : > "$LOG"; before=$(tree_sum "$H")
out=$(BS --dry-run --yes --human "Alex Example" --codex --orbstack); rc=$?
t "linux dry run: exits 0" test "$rc" = 0
t "linux dry run: HOME byte-identical" test "$before" = "$(tree_sum "$H")"
t "linux dry run: prints the node download" has "$out" "would install node 24.22.3"
t "linux dry run: prints the Claude Code installer" has "$out" "would run the Claude Code installer"
t "linux dry run: prints the ~/.profile line" has "$out" "would append to ~/.profile"
t "linux dry run: --orbstack is macOS only" has "$out" "OrbStack is macOS only"
t "linux dry run: --codex prints its npm line" has "$out" "npm install -g @openai/codex"
t "linux dry run: the Claude installer did not run" bash -c '! grep -q "^claude-installer" "$1"' _ "$LOG"

# ============================================== (7) a dotfiles-managed ~/.profile is left alone
newhome managed; printf '# managed by chezmoi\n' > "$H/.profile"; m1=$(cksum < "$H/.profile")
out=$(BS --yes); rc=$?
t "linux: a managed ~/.profile is not edited" test "$m1" = "$(cksum < "$H/.profile")"
t "...and the line is printed instead" has "$out" 'export PATH="$HOME/.local/bin:$PATH"'

# ============================================== (7b) WSL: the starter's CDP_BROWSER_APP reaches the tools module
newhome wslbrowser; : > "$LOG"
out=$(B env FLEET_BOOTSTRAP_WSL=1 CDP_PORT=9399 CDP_BROWSER_APP=edge /bin/bash "$ROOT/bootstrap.sh" --no-desks --yes 2>&1); rc=$?
t "wsl: exits 0" test "$rc" = 0
t "wsl: says Windows programs never count" has "$out" "WSL: Windows programs"
t "wsl: CDP_BROWSER_APP is handed on as --browser" grep -qx 'tools --yes --browser edge' "$LOG"
t "wsl: no CDP_BASE is written anywhere" bash -c '! grep -rq CDP_BASE "$1"' _ "$H"
: > "$LOG"; out=$(B env CDP_BROWSER_APP=edge /bin/bash "$ROOT/bootstrap.sh" --no-desks --yes --browser chrome 2>&1)
t "wsl: an explicit --browser wins" grep -qx 'tools --yes --browser chrome' "$LOG"

# ============================================== (7c) WSL 1: GNU tar cannot extract, python3 tarfile does (same sha256, safe paths)
# WSL 1 (kernel 4.4.0-*) GNU tar 1.35 fails every member with "Cannot open: Function not implemented"
BT=$T/brokentar; mkdir -p "$BT"
printf '#!/bin/sh\necho "tar: x: Cannot open: Function not implemented" >&2\nexit 2\n' > "$BT/tar"; chmod +x "$BT/tar"
newhome wsl1; : > "$LOG"
out=$(umask 002; BPATH=$BT:$BASEPATH BS --yes); rc=$?
[ -z "${DEBUG:-}" ] || printf '%s\n' "$out" > "$T/wsl1.out"
t "wsl1, tar broken: exits 0" test "$rc" = 0
t "wsl1: node 24.22.3 unpacked by python3 tarfile" test "$("$(LB)/node" --version 2>/dev/null)" = v24.22.3
mode() { python3 -c 'import os, sys; print(oct(os.stat(sys.argv[1]).st_mode & 0o777))' "$1"; }
t "wsl1: dirs keep the archive mode, as tar gives (755 under umask 002)" test "$(mode "$(TC)/node-24.22.3/bin")" = 0o755
t "wsl1: npx symlink kept" test -L "$(TC)/node-24.22.3/bin/npx"
t "wsl1: uv and uvx unpacked and executable" test -x "$(LB)/uv" -a -x "$(LB)/uvx"
t "wsl1: says which extractor ran" has "$out" "unpacked with python3 tarfile (tar failed: "
out=$(BPATH=$BT:$BASEPATH BS --yes); rc=$?
t "wsl1: rerun exits 0" test "$rc" = 0
t "wsl1: rerun downloads nothing" bash -c '! printf "%s" "$1" | grep -q downloading' _ "$out"
# an archive with an absolute or .. member is refused by the fallback, and nothing lands outside
E=$T/evil; mkdir -p "$E"
python3 -I - "$E" "$A/src" <<'PY'
import io, sys, tarfile
e, src = sys.argv[1], sys.argv[2]
for name, bad in (("dotdot", "uv-x86_64-unknown-linux-gnu/../../../../escaped-dotdot"), ("abs", e + "/escaped-abs")):
    with tarfile.open(f"{e}/{name}.tar.gz", "w:gz") as t:
        t.add(src + "/uv-x86_64-unknown-linux-gnu", arcname="uv-x86_64-unknown-linux-gnu")
        i = tarfile.TarInfo(bad); d = b"x"; i.size = len(d); t.addfile(i, io.BytesIO(d))
PY
for kind in dotdot abs; do
  jq --arg u "file://$E/$kind.tar.gz" --arg s "$(sha "$E/$kind.tar.gz")" '.uv.assets.x64.url=$u | .uv.assets.x64.sha256=$s' "$T/pins.json" > "$T/pins-$kind.json"
  newhome "evil$kind"; : > "$LOG"
  out=$(BPATH=$BT:$BASEPATH PINS=$T/pins-$kind.json BS --yes); rc=$?
  t "wsl1, $kind member: exits non-zero" test "$rc" != 0
  t "wsl1, $kind member: says unsafe member" has "$out" "unsafe member"
  t "wsl1, $kind member: uv not linked" test ! -e "$(LB)/uv"
  t "wsl1, $kind member: nothing written outside the toolchain dir" bash -c '[ ! -e "$1/escaped-abs" ] && [ ! -e "$2/escaped-dotdot" ] && [ ! -e "$3/escaped-dotdot" ]' _ "$E" "$(TC)" "$H/.local/lib"
done

# ============================================== (7d) the page-only UI build (#922), only when fleet ui build has --client
newhome uiold; : > "$LOG"
out=$(BS --yes); rc=$?
t "ui: a kit without --client: exits 0" test "$rc" = 0
t "ui: a kit without --client: the build is skipped and says why" has "$out" "fleet ui build has no --client"
newhome uinew; : > "$LOG"
out=$(B env UI_CLIENT=1 /bin/bash "$ROOT/bootstrap.sh" --no-desks --yes 2>&1); rc=$?
t "ui: a kit with --client: exits 0" test "$rc" = 0
t "ui: a kit with --client: runs fleet ui build --client" grep -qx 'fleet ui build --client' "$LOG"
: > "$LOG"; out=$(B env UI_CLIENT=1 /bin/bash "$ROOT/bootstrap.sh" --no-desks --yes --dry-run 2>&1)
t "ui dry run: prints the build, runs nothing" bash -c 'printf "%s" "$1" | grep -q "would run: .*ui build --client" && ! grep -q "ui build" "$2"' _ "$out" "$LOG"

# ============================================== (8) install/linux-root.sh
rs=$(bash "$ROOT/install/linux-root.sh" --dry-run 2>&1); rc=$?
t "linux-root.sh --dry-run exits 0" test "$rc" = 0
for p in tmux mosh jq git curl unzip xz-utils python3 gh; do t "linux-root.sh installs $p" has "$rs" "$p"; done
t "linux-root.sh adds GitHub's apt repo for gh" has "$rs" "cli.github.com/packages"
if [ "$(id -u)" != 0 ]; then
  rs=$(bash "$ROOT/install/linux-root.sh" 2>&1); rc=$?
  t "linux-root.sh as a plain user: refused, exit 1" test "$rc" = 1
  t "...and says to run it as root" has "$rs" "as root"
fi

# ============================================== (9) the real pins file: both arches, sha256 shaped, node 22+
P=$ROOT/deps/linux/toolchain.json
t "deps/linux/toolchain.json is valid JSON" jq -e . "$P"
for tool in node bun uv; do for a in x64 arm64; do
  t "pins: $tool $a has an https URL and a sha256" jq -e --arg t "$tool" --arg a "$a" \
    '.[$t].assets[$a] | (.url|startswith("https://")) and (.sha256|test("^[0-9a-f]{64}$")) and (.dir|length>0)' "$P"
done; done
t "pins: node is 22 or newer" jq -e '(.node.version|split(".")[0]|tonumber) >= 22' "$P"

t "tripwire: sudo, apt and brew never called" test ! -s "$TRIP"
echo
if [ "$fails" = 0 ]; then echo "ALL PASS"; exit 0; else echo "$fails FAILED"; exit 1; fi

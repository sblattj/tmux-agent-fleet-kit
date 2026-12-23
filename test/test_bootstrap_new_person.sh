#!/usr/bin/env bash
# Issue #872: bootstrap.sh sets up a fresh Mac for a new person: brew deps, Claude Code, the person's own name and
# GitHub user, a fresh config and an empty fleet state, the tools module, fleet doctor last. Everything runs against a
# throwaway HOME with a minimal PATH: stub brew (installs fake bins), no real agent CLI until the stub cask installs
# one, a stub tools module, a stub fleet that logs `desks` and `doctor`, and tripwire sudo/ssh. Never touches the real
# HOME, the live fleet or the network. One PASS/FAIL line per assertion; exit 1 on any FAIL.
set -u
HOST_HUMAN=${FLEET_HUMAN:-}
for v in $(env | sed -n 's/^\(FLEET_[A-Za-z0-9_]*\)=.*/\1/p'); do unset "$v"; done
export FLEET_UI_PAGES=off  # never fetch the Fleet UI page from GitHub (#1021)
. "$(dirname "$0")/no_host_roles.sh"
unset CODEX_HOME KIRO_HOME XDG_CONFIG_HOME XDG_DATA_HOME XDG_STATE_HOME
ROOT=$(cd "$(dirname "$0")/.." && pwd -P)
REAL_HOME=$HOME
T=$(mktemp -d "${TMPDIR:-/tmp}/fleetbnp.XXXXXX"); T=$(cd "$T" && pwd -P)
case $T in /*/fleetbnp.*) ;; *) echo "FAIL bad scratch dir '$T'"; exit 1 ;; esac
trap '[ -n "${KEEP:-}" ] || rm -rf "${T:?}"' EXIT
fails=0
pass() { printf 'PASS %s\n' "$1"; }
fail() { printf 'FAIL %s\n' "$1"; fails=$((fails + 1)); }
t() { local label=$1; shift; if "$@" >/dev/null 2>&1; then pass "$label"; else fail "$label"; fi; }
has() { printf '%s' "$1" | grep -qF -- "$2"; }
tree_sum() { (cd "$1" && find . -print0 2>/dev/null | sort -z | xargs -0 ls -ld 2>/dev/null | sed 's/  */ /g' | cut -d' ' -f1,5,9-; find . -type f -print0 | sort -z | xargs -0 cat 2>/dev/null) | cksum; }
# the host's own saved name (never printed): it must never reach a throwaway HOME
if [ -z "$HOST_HUMAN" ] && [ -f "$REAL_HOME/.config/fleet/rules.env" ]; then
  HOST_HUMAN=$(sed -n "s/^FLEET_HUMAN=//p" "$REAL_HOME/.config/fleet/rules.env" | tr -d "'\"" | head -1)
fi
[ "$HOST_HUMAN" != "the human" ] || HOST_HUMAN=
HOST_LOGIN=$(id -un)

LOG=$T/calls.log; TRIP=$T/trip.log; : > "$LOG"; : > "$TRIP"
export STUBLOG=$LOG TRIPLOG=$TRIP STUBT=$T

TOOLS=$T/tools STUBS=$T/stubs BREW=$T/brew
mkdir -p "$TOOLS" "$STUBS" "$BREW/bin"
for n in jq python3 git; do p=$(command -v "$n") && ln -s "$p" "$TOOLS/$n"; done
for n in sudo ssh; do printf '#!/bin/sh\necho "TRIP %s $*" >> "$TRIPLOG"\nexit 97\n' "$n" > "$STUBS/$n"; done
# stub brew: formulae and casks become fake bins in $BREW/bin; node answers its version from $NODE_VERSION
cat > "$STUBS/brew" <<EOS
#!/bin/sh
echo "brew \$*" >> "\$STUBLOG"
case \$1 in
  --prefix) echo "$BREW" ;;
  install) shift; cask=0
    for f in "\$@"; do case \$f in --cask) cask=1; continue ;; -*) continue ;; esac
      case \$f in mosh) b=mosh-server ;; claude-code) b=claude ;; *) b=\$f ;; esac
      if [ "\$b" = claude ]; then printf '#!/bin/sh\necho "claude \$*" >> "\$STUBLOG"\nexit 0\n' > "$BREW/bin/claude"
      elif [ "\$b" = node ]; then printf '#!/bin/sh\necho "v\${NODE_VERSION:-22.1.0}"\n' > "$BREW/bin/node"
      else printf '#!/bin/sh\necho "%s 9.9"\n' "\$b" > "$BREW/bin/\$b"; fi
      chmod +x "$BREW/bin/\$b"; done ;;
esac
EOS
# stub fleet: desks and doctor are logged (doctor exits DOCTOR_RC); everything else goes to the real kit
cat > "$STUBS/fleet" <<EOS
#!/bin/sh
case \$1 in desks|doctor) echo "fleet \$*" >> "\$STUBLOG"; [ "\$1" = doctor ] && exit "\${DOCTOR_RC:-0}"; exit 0 ;; esac
exec bash "$ROOT/bin/fleet" "\$@"
EOS
# stub tools module: logs its args
printf '#!/bin/sh\necho "tools $*" >> "$STUBLOG"\necho "toolstty ${FLEET_TOOLS_TTY:-unset}" >> "$STUBLOG"\necho "    ok: fake-tool 1.0"\nexit "${TOOLS_RC:-0}"\n' > "$STUBS/tools.sh"
chmod +x "$STUBS"/*
clear_brew() { find "${BREW:?}/bin" -mindepth 1 -delete; }
SYS=$T/sys; mkdir -p "$SYS" "$T/sshbase"
for d in /usr/bin /bin /usr/sbin /sbin; do for f in "$d"/*; do
  case ${f##*/} in tmux|mosh|mosh-server|mosh-client|node|bun|uv|gh|claude|git|python3|jq) continue ;; esac
  [ -e "$f" ] && [ ! -e "$SYS/${f##*/}" ] && ln -s "$f" "$SYS/${f##*/}"
done; done
BASEPATH=$STUBS:$BREW/bin:$TOOLS:$SYS
SB=$T/sb; mkdir -p "$SB/bin" "$SB/etc/ssh/sshd_config.d"

newhome() { H=$T/home.$1; rm -rf "${H:?}"; mkdir -p "$H"; }
# The person's own environment: throwaway HOME, minimal PATH, no tty answers unless a test gives a file.
B() {
  ( export HOME=$H PATH=${BPATH:-$BASEPATH} SHELL=/bin/zsh FLEET_BIN=$STUBS/fleet FLEET_REMOTE_SANDBOX=$SB FLEET_REMOTE_OS=Darwin \
      FLEET_REMOTE_SSH_SHELL=/bin/zsh FLEET_REMOTE_SSH_BASEPATH=$T/sshbase FLEET_BOOTSTRAP_OS=Darwin \
      FLEET_TMUX_SOCKET=bnptest-$$ FLEET_TMUX_SESSION=bnpsess FLEET_CDP_INSTALL=0 FLEET_BOOTSTRAP_APPS=$T/apps \
      FLEET_BOOTSTRAP_BREW_DIRS=${BREWDIRS:-$T/no-brew-here} FLEET_BOOTSTRAP_ARCH=arm64 \
      FLEET_DARWIN_TOOLCHAIN=$T/pins.json FLEET_CLAUDE_INSTALL_URL=file://$T/claude-install.sh \
      FLEET_BOOTSTRAP_TOOLS=$STUBS/tools.sh FLEET_BOOTSTRAP_TTY=${TTYFILE:-/dev/null} LANG=en_US.UTF-8
    "$@" )
}
BS() { B /bin/bash "$ROOT/bootstrap.sh" --no-desks "$@" 2>&1; }
# installed/<cli> is install/common.sh's per-run stamp (kit version + time), rewritten by every install by design
tree_sum_cfg() { (cd "$H/.config/fleet" && find . -path ./installed -prune -o -type f -print | sort | xargs cat) | cksum; }
SRC() { printf '%s' "$H/.local/state/fleet/sources.json"; }
RULES() { printf '%s' "$H/.config/fleet/rules.env"; }

# ============================================== (0) help names the new flags
help=$(bash "$ROOT/bootstrap.sh" --help 2>&1)
for f in --human --github-user --yes --codex --orbstack --no-tools; do t "help names $f" has "$help" "$f"; done

# ============================================== (1) fresh Mac, flags given
newhome first; clear_brew; : > "$LOG"
out=$(BS --yes --human "Alex Example" --github-user alex-example); rc=$?
[ -z "${DEBUG:-}" ] || printf '%s\n' "$out" > "$T/first.out"
t "first run exits 0" test "$rc" = 0
t "brew installs the missing deps (tmux mosh uv bun node gh; jq and git present)" grep -qx 'brew install tmux mosh uv bun node gh' "$LOG"
t "Claude Code comes from the Homebrew cask when missing" grep -qx 'brew install --cask claude-code' "$LOG"
t "Codex is opt-in: no cask without --codex" bash -c '! grep -q "cask codex" "$1"' _ "$LOG"
t "OrbStack is opt-in: no cask without --orbstack" bash -c '! grep -q "orbstack" "$1"' _ "$LOG"
t "the kit plugin is installed through the new claude (install/claude.sh ran)" has "$out" "install/claude.sh"
t "rules.env holds the person's own name" grep -qx "FLEET_HUMAN='Alex Example'" "$(RULES)"
t "sources.json is valid JSON" jq -e . "$(SRC)"
t "sources.json: one github host for the person, me=alex-example" test "$(jq -c '.prSweep.hosts' "$(SRC)")" = '[{"kind":"github","me":"alex-example"}]'
t "sources.json: no repos babysat yet" test "$(jq -c '.prSweep.repos' "$(SRC)")" = '[]'
t "~/.local/bin goes on PATH through a marker block in ~/.zshenv" grep -qF 'export PATH="$HOME/.local/bin:$PATH"' "$H/.zshenv"
t "the tools module ran non-interactively" grep -qx 'tools --yes' "$LOG"
t "default: no --whosaid-full, whosaid stays the PyPI MCP package" bash -c '! grep -q -- "--whosaid-full" "$1"' _ "$LOG"
t "fleet doctor install ran" grep -qx 'fleet doctor install' "$LOG"
t "fleet doctor install is the last fleet call" test "$(grep '^fleet ' "$LOG" | tail -1)" = 'fleet doctor install'
t "no roles.toml is written" test ! -e "$H/.config/fleet/roles.toml"
t "no sudo" test ! -s "$TRIP"

# ============================================== (2) idempotent rerun: config byte-identical, nothing installed
s1=$(tree_sum_cfg); s2=$(tree_sum "$H/.local/state/fleet"); z1=$(cksum < "$H/.zshenv"); : > "$LOG"
out=$(BS --yes --human "Alex Example" --github-user alex-example); rc=$?
t "rerun exits 0" test "$rc" = 0
t "rerun: brew installs nothing" bash -c '! grep -q "^brew install" "$1"' _ "$LOG"
t "rerun: the installers' stamp exists (control: the exclusion hides a real file)" test -f "$H/.config/fleet/installed/claude"
t "rerun: ~/.config/fleet byte-identical (but the installers' per-run stamp, installed/<cli>)" test "$s1" = "$(tree_sum_cfg)"
t "rerun: sources.json unchanged" test "$(jq -c . "$(SRC)")" = '{"prSweep":{"hosts":[{"kind":"github","me":"alex-example"}],"repos":[]}}'
t "rerun: the fleet state dir byte-identical" test "$s2" = "$(tree_sum "$H/.local/state/fleet")"
t "rerun: ~/.zshenv unchanged" test "$z1" = "$(cksum < "$H/.zshenv")"
t "rerun: doctor still runs" grep -qx 'fleet doctor install' "$LOG"

# ============================================== (3) saved values win over silence; an existing sources.json is kept
: > "$LOG"; out=$(BS --yes); rc=$?
t "rerun without flags keeps the saved name" grep -qx "FLEET_HUMAN='Alex Example'" "$(RULES)"
t "rerun without flags keeps the github user" test "$(jq -r '.prSweep.hosts[0].me' "$(SRC)")" = alex-example
cp "$(SRC)" "$T/src.keep"
out=$(BS --yes --github-user other-user); rc=$?
t "an existing sources.json is never rewritten" cmp -s "$T/src.keep" "$(SRC)"
t "...and the run says so" has "$out" "sources.json"

# ============================================== (4) no personal data from this host
newhome canary; : > "$LOG"
out=$(B env FLEET_HUMAN=CANARY-HOST-NAME /bin/bash "$ROOT/bootstrap.sh" --no-desks --yes 2>&1); rc=$?
t "canary run exits 0" test "$rc" = 0
t "an inherited FLEET_HUMAN never lands in the config" bash -c '! grep -rqF CANARY-HOST-NAME "$1"' _ "$H"
t "with no name given the rules keep the neutral default" grep -qx "FLEET_HUMAN='the human'" "$(RULES)"
t "no github user given: sources.json has no github identity" bash -c '[ ! -e "$1" ] || [ "$(jq -c "[.prSweep.hosts[]?|select(.me)]" "$1")" = "[]" ]' _ "$(SRC)"
for h in first canary; do
  t "home.$h holds no path of the real HOME" bash -c '! grep -rqF -- "$1/" "$2"' _ "$REAL_HOME" "$T/home.$h"
  # a login that is also a word of the kit's own text (a CI box's "user") can't tell a leak from the rules: skipped, said so
  if grep -rqwF -- "$HOST_LOGIN" "$ROOT/rules" "$ROOT/roles" "$ROOT/install" 2>/dev/null; then echo "SKIP home.$h login check: the login is a word in the kit's own text"
  else t "home.$h holds no host login name as a word" bash -c '! grep -rqwF -- "$1" "$2"' _ "$HOST_LOGIN" "$T/home.$h"; fi
  if [ -n "$HOST_HUMAN" ]; then t "home.$h holds not the host's saved FLEET_HUMAN" bash -c '! grep -rqF -- "$1" "$2"' _ "$HOST_HUMAN" "$T/home.$h"; fi
done
t "control: the host-login grep catches a planted login" bash -c 'd=$(mktemp -d "$3/ctl.XXXXXX"); echo "user $1 here" > "$d/f"; grep -rqwF -- "$1" "$d"' _ "$HOST_LOGIN" x "$T"

# ============================================== (5) prompts read the tty file; empty answers keep defaults
newhome tty; TTYFILE=$T/answers; printf 'Sam Sample\nsam-sample\n' > "$TTYFILE"
out=$(BS); rc=$?
t "tty run exits 0" test "$rc" = 0
t "tty: asks for the name" has "$out" "Your name"
t "tty: asks for the GitHub user" has "$out" "GitHub user"
t "tty: name saved" grep -qx "FLEET_HUMAN='Sam Sample'" "$(RULES)"
t "tty: github user saved" test "$(jq -r '.prSweep.hosts[0].me' "$(SRC)")" = sam-sample
t "tty: tools module gets no --yes" grep -Eqx 'tools ?' "$LOG"
t "tty: tools module reads the same tty (FLEET_TOOLS_TTY)" grep -Fqx "toolstty $TTYFILE" "$LOG"
: > "$TTYFILE"; out=$(BS)
t "tty: a saved name is not asked again" bash -c '! printf "%s" "$1" | grep -q "Your name"' _ "$out"
TTYFILE=; newhome bad
out=$(BS --yes --github-user 'bad user!'); rc=$?
t "an invalid GitHub user is refused with exit 2" test "$rc" = 2
t "...before anything is written" test ! -e "$H/.config/fleet/rules.env"

# ============================================== (5b) Claude Code not signed in yet (issue #1049)
# claude_says LOGGED-IN RC: the installed fake claude answers `claude auth status` like the real one
claude_says() { printf '#!/bin/sh\necho "claude $*" >> "$STUBLOG"\ncase "$1 $2" in "auth status") echo "{\\"loggedIn\\": %s}"; exit %s ;; esac\nexit 0\n' "$1" "$2" > "$BREW/bin/claude"; }
DS() { B /bin/bash "$ROOT/bootstrap.sh" --yes "$@" 2>&1; }  # with the desks step
newhome signin; clear_brew; out=$(BS --yes); claude_says false 1; : > "$LOG"
out=$(DS); rc=$?
t "signed out: bootstrap exits 0" test "$rc" = 0
t "signed out: no desk is started" bash -c '! grep -q "^fleet desks up" "$1"' _ "$LOG"
printf '%s\n' "$out" | tail -3 > "$T/last3"
t "signed out: the last three lines are the next step" bash -c 'sed -n 1p "$1" | grep -q "^==> next: sign in to Claude Code" && sed -n 2p "$1" | grep -q "1. open a new terminal window .* run: claude " && sed -n 3p "$1" | grep -q "2. .* run: fleet desks up --cli claude$"' _ "$T/last3"
t "signed out: the doctor still runs" grep -qx 'fleet doctor install' "$LOG"
out=$(DOCTOR_RC=1 DS); rc=$?
t "signed out and a doctor finding: exit 1, the next step still last" bash -c '[ "$1" = 1 ] && printf "%s\n" "$2" | tail -1 | grep -qF "fleet desks up --cli claude"' _ "$rc" "$out"
: > "$LOG"; out=$(DS --cli codex); rc=$?
t "signed out, desks on codex: started as before" grep -qx 'fleet desks up --cli codex' "$LOG"
claude_says true 0; : > "$LOG"; out=$(DS); rc=$?
t "signed in: the desks start as before, exit 0" bash -c '[ "$1" = 0 ] && grep -qx "fleet desks up --cli claude" "$2"' _ "$rc" "$LOG"
t "signed in: no sign-in line" bash -c '! printf "%s" "$1" | grep -q "sign in to Claude Code"' _ "$out"
printf '#!/bin/sh\nexit 1\n' > "$BREW/bin/claude"; : > "$LOG"; out=$(DS)
t "can't tell: the desks are tried as before" grep -qx 'fleet desks up --cli claude' "$LOG"

# ============================================== (6) dry run writes nothing
newhome dry; clear_brew; : > "$LOG"; before=$(tree_sum "$H"); bb=$(tree_sum "$BREW")
out=$(BS --dry-run --yes --human "Alex Example" --github-user alex-example --codex --orbstack); rc=$?
t "dry run exits 0" test "$rc" = 0
t "dry run: HOME byte-identical" test "$before" = "$(tree_sum "$H")"
t "dry run: brew ran nothing" test "$bb" = "$(tree_sum "$BREW")" -a "$(grep -c '^brew install' "$LOG")" = 0
t "dry run: prints the deps install" has "$out" "would run: brew install tmux mosh uv bun node gh"
t "dry run: prints the Claude Code cask" has "$out" "would run: brew install --cask claude-code"
t "dry run: prints the Codex cask (--codex)" has "$out" "brew install --cask codex"
t "dry run: prints the OrbStack cask (--orbstack)" has "$out" "brew install --cask orbstack"
t "dry run: prints the sources.json it would write" has "$out" '"me": "alex-example"'
t "dry run: tools module gets --dry-run" grep -qx 'tools --dry-run --yes' "$LOG"
t "dry run: doctor still reports" grep -qx 'fleet doctor install' "$LOG"

# ============================================== (7) failures: no Homebrew, old node, tools and doctor
newhome nobrew; : > "$LOG"
out=$(BPATH=$BREW/bin:$TOOLS:$SYS B /bin/bash "$ROOT/bootstrap.sh" --no-desks --yes 2>&1); rc=$?
t "no Homebrew on macOS: exit 1" test "$rc" = 1
t "no Homebrew: prints the official install line" has "$out" "raw.githubusercontent.com/Homebrew/install/HEAD/install.sh"
t "no Homebrew: nothing written" test -z "$(ls -A "$H")"
newhome oldnode; clear_brew; printf '#!/bin/sh\necho v20.1.0\n' > "$BREW/bin/node"; chmod +x "$BREW/bin/node"
out=$(BS --yes); rc=$?
t "node older than 22: warned" has "$out" "node 22"
newhome toolsfail; : > "$LOG"
out=$(B env TOOLS_RC=1 /bin/bash "$ROOT/bootstrap.sh" --no-desks --yes 2>&1); rc=$?
t "tools module failure: exit non-zero" test "$rc" != 0
t "tools module failure: doctor still runs" grep -qx 'fleet doctor install' "$LOG"
newhome docfail
out=$(B env DOCTOR_RC=1 /bin/bash "$ROOT/bootstrap.sh" --no-desks --yes 2>&1); rc=$?
t "doctor findings: exit non-zero" test "$rc" != 0
newhome notools; : > "$LOG"
out=$(BS --yes --no-tools); rc=$?
t "--no-tools: module not run" bash -c '! grep -q "^tools" "$1"' _ "$LOG"
newhome wsfull; : > "$LOG"
out=$(BS --yes --whosaid-full --browser Vivaldi); rc=$?
t "--whosaid-full: handed to the tools module" grep -qx 'tools --yes --browser Vivaldi --whosaid-full' "$LOG"
out=$(B env FLEET_BOOTSTRAP_TOOLS="$T/none.sh" /bin/bash "$ROOT/bootstrap.sh" --no-desks --yes 2>&1); rc=$?
t "missing tools module: a warn, not a failure" bash -c '[ "$1" = 0 ] && printf "%s" "$2" | grep -q "warn: no install/tools.sh"' _ "$rc" "$out"

# ============================================== (8) curl | bash pins the newest release tag
newhome pin; : > "$LOG"
REPO=$T/repo.git; W=$T/repow
git init -q "$W" && cp -R "$ROOT"/. "$W"/ 2>/dev/null; rm -rf "${W:?}/.git"; git init -q "$W"
( cd "$W" && git add -A >/dev/null && git -c user.name=t -c user.email=t@example.invalid commit -qm one && git tag v1.0.0 \
  && git tag v1.2.0 && git tag v1.10.0-rc1 && echo later > later.txt && git add later.txt && git -c user.name=t -c user.email=t@example.invalid commit -qm two )
git clone -q --bare "$W" "$REPO"
out=$(B env FLEET_KIT_REPO="$REPO" /bin/bash -s -- --dry-run --yes < "$ROOT/bootstrap.sh" 2>&1); rc=$?
t "curl|bash --dry-run names the newest release tag (v1.2.0, not an rc or main)" has "$out" "at v1.2.0"
out=$(B env FLEET_KIT_REPO="$REPO" /bin/bash -s -- --no-desks --yes < "$ROOT/bootstrap.sh" 2>&1); rc=$?
t "curl|bash clones the release tag (no later commit)" test -f "$H/.local/share/tmux-agent-fleet-kit/bootstrap.sh" -a ! -e "$H/.local/share/tmux-agent-fleet-kit/later.txt"

# ============================================== (9) Homebrew that belongs to another account: used read-only
# A real unwritable prefix (chmod 555) with its own brew, which refuses to install as the real one does.
if [ "$(id -u)" = 0 ]; then echo "SKIP shared Homebrew: root can write anywhere"
else
SH=$T/shared; mkdir -p "$SH/bin" "$SH/Cellar"
cat > "$SH/bin/brew" <<EOS
#!/bin/sh
echo "brew \$*" >> "\$STUBLOG"
case \$1 in --prefix) echo "$SH" ;; install) echo "Error: The following directories are not writable by your user" >&2; exit 1 ;; esac
EOS
for b in tmux mosh-server gh; do printf '#!/bin/sh\necho "%s 9.9"\n' "$b" > "$SH/bin/$b"; done
chmod +x "$SH/bin"/*; chmod 555 "$SH/bin" "$SH/Cellar"
trap 'chmod -R u+w "$SH" 2>/dev/null; [ -n "${KEEP:-}" ] || rm -rf "${T:?}"' EXIT
cat > "$T/claude-install.sh" <<'EOS'
#!/bin/bash
echo "claude-installer" >> "$STUBLOG"; mkdir -p "$HOME/.local/bin"
printf '#!/bin/sh\necho "claude $*" >> "$STUBLOG"\nexit 0\n' > "$HOME/.local/bin/claude"; chmod +x "$HOME/.local/bin/claude"
EOS
AR=$T/archives; mkdir -p "$AR/node-d/bin" "$AR/bun-d" "$AR/uv-d"
printf '#!/bin/sh\necho v24.22.3\n' > "$AR/node-d/bin/node"
printf '#!/bin/sh\necho "npm $*" >> "$STUBLOG"\n' > "$AR/node-d/bin/npm"; cp "$AR/node-d/bin/npm" "$AR/node-d/bin/npx"
for b in bun-d/bun uv-d/uv uv-d/uvx; do printf '#!/bin/sh\necho 1.0\n' > "$AR/$b"; done
chmod +x "$AR"/node-d/bin/* "$AR/bun-d/bun" "$AR"/uv-d/*
for d in node bun uv; do tar -czf "$AR/$d.tar.gz" -C "$AR" "$d-d"; done
sum() { python3 -c 'import hashlib,sys; print(hashlib.sha256(open(sys.argv[1],"rb").read()).hexdigest())' "$1"; }
jq -n --arg a "file://$AR" --arg n "$(sum "$AR/node.tar.gz")" --arg b "$(sum "$AR/bun.tar.gz")" --arg u "$(sum "$AR/uv.tar.gz")" '
  {node:{version:"24.22.3",assets:{arm64:{url:($a+"/node.tar.gz"),sha256:$n,dir:"node-d"}}},
   bun:{version:"1.4.5",assets:{arm64:{url:($a+"/bun.tar.gz"),sha256:$b,dir:"bun-d"}}},
   uv:{version:"0.13.14",assets:{arm64:{url:($a+"/uv.tar.gz"),sha256:$u,dir:"uv-d"}}}}' > "$T/pins.json"
NOBREW=$T/nobrewstubs; mkdir -p "$NOBREW"; for f in sudo ssh; do cp "$STUBS/$f" "$NOBREW/$f"; done
SHPATH=$NOBREW:$TOOLS:$SYS
SHB() { BPATH=$SHPATH BREWDIRS=$SH/bin BS "$@"; }

newhome shdry; : > "$LOG"
out=$(SHB --dry-run --yes --codex); rc=$?
t "shared Homebrew, dry run: exit 0" test "$rc" = 0
t "shared Homebrew, dry run: nothing written" test -z "$(ls -A "$H")"
t "shared Homebrew, dry run: plans the pinned node, not brew" bash -c 'printf "%s" "$1" | grep -q "would install node 24.22.3" && ! printf "%s" "$1" | grep -q "would run: brew install"' _ "$out"

newhome shared; : > "$LOG"
out=$(SHB --yes --human "Alex Example" --codex); rc=$?
[ -z "${DEBUG:-}" ] || printf '%s\n' "$out" > "$T/shared.out"
t "shared Homebrew off PATH: found, exit 0" test "$rc" = 0
t "shared Homebrew: the run says it is another account's" has "$out" "belongs to another account"
t "shared Homebrew: brew install is never run" bash -c '! grep -q "^brew install" "$1"' _ "$LOG"
for b in node npm bun bunx uv claude; do t "shared Homebrew: $b is in ~/.local/bin" test -x "$H/.local/bin/$b"; done
t "shared Homebrew: Codex goes to ~/.local with npm" grep -qx "npm install -g @openai/codex --prefix $H/.local" "$LOG"
t "shared Homebrew: tmux is the shared one" has "$out" "tmux: $SH/bin/tmux"
t "shared Homebrew: its bin goes last on PATH in ~/.zshenv" grep -qxF "export PATH=\"\$PATH:$SH/bin\"" "$H/.zshenv"
: > "$LOG"; z1=$(cksum < "$H/.zshenv"); c1=$(tree_sum "$H/.local/lib")
out=$(SHB --yes); rc=$?
t "shared Homebrew rerun: exit 0" test "$rc" = 0
t "shared Homebrew rerun: ~/.zshenv and the toolchain unchanged" test "$z1$c1" = "$(cksum < "$H/.zshenv")$(tree_sum "$H/.local/lib")"
t "shared Homebrew rerun: no installer runs again" bash -c '! grep -Eq "^(brew install|claude-installer)" "$1"' _ "$LOG"

newhome shold; chmod 755 "$SH/bin"; printf '#!/bin/sh\necho v20.1.0\n' > "$SH/bin/node"; chmod +x "$SH/bin/node"; chmod 555 "$SH/bin"
out=$(SHB --yes); rc=$?
t "shared Homebrew with node 20: the pinned node is used instead" test "$rc" = 0 -a -x "$H/.local/bin/node"

newhome shmiss; : > "$LOG"; chmod 755 "$SH/bin"; rm -f "$SH/bin/tmux" "$SH/bin/mosh-server"; chmod 555 "$SH/bin"
out=$(SHB --yes); rc=$?
t "shared Homebrew without tmux and mosh: exit 3" test "$rc" = 3
t "...with the one line for its owner" has "$out" "brew install tmux mosh"
t "...before anything is written" test -z "$(ls -A "$H")"

newhome ownoff; clear_brew; : > "$LOG"; mkdir -p "$T/ownbrew"; cp "$STUBS/brew" "$BREW/bin/brew"
out=$(BPATH=$SHPATH BREWDIRS=$BREW/bin BS --yes); rc=$?
t "own Homebrew off PATH: used, exit 0" test "$rc" = 0
t "own Homebrew off PATH: brew installs as before" grep -qx 'brew install tmux mosh uv bun node gh' "$LOG"
fi
P=$ROOT/deps/darwin/toolchain.json
for tool in node bun uv; do for a in x64 arm64; do
  t "darwin pins: $tool $a has an https URL and a sha256" jq -e --arg t "$tool" --arg a "$a" \
    '.[$t].assets[$a] | (.url|startswith("https://")) and (.sha256|test("^[0-9a-f]{64}$")) and (.dir|length>0)' "$P"
  t "darwin pins: $tool is the Linux pin's version" test "$(jq -r ".$tool.version" "$P" 2>/dev/null)" = "$(jq -r ".$tool.version" "$ROOT/deps/linux/toolchain.json")"
done; done

t "tripwire: sudo never called" test ! -s "$TRIP"
echo
if [ "$fails" = 0 ]; then echo "ALL PASS"; exit 0; else echo "$fails FAILED"; exit 1; fi

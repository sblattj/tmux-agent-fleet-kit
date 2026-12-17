#!/usr/bin/env bash
# bootstrap.sh: set up tmux-agent-fleet-kit on a new computer, for a new person (issues #40, #872). Also `fleet bootstrap`.
#
#   curl -fsSL https://raw.githubusercontent.com/sblattj/tmux-agent-fleet-kit/main/bootstrap.sh | bash
#   curl -fsSL .../bootstrap.sh | bash -s -- --dry-run
#   fleet bootstrap [--dry-run] [--verify] [--yes] [--human NAME] [--github-user USER] [--codex] [--orbstack]
#                   [--no-tools] [--browser NAME] [--whosaid-full] [--no-desks] [--cli C] [--pubkey KEY|FILE]
#
# No-sudo half (runs now, idempotent, prints every step):
#   1. you         your name (for the fleet rules) and your GitHub user, asked once on the terminal; a saved answer is
#                  kept and never asked again. --human / --github-user answer up front, --yes (or no terminal) never asks
#   2. packages    brew install the missing ones of tmux mosh jq git uv bun node gh (no Docker; containers: OrbStack)
#   3. Claude Code brew install --cask claude-code when claude is missing; --codex adds the codex cask, --orbstack
#                  the orbstack cask
#   4. agent CLIs  each installed CLI (claude, codex, opencode, kiro-cli, agy) gets its install/<cli>.sh --no-desks,
#                  with --human NAME (Claude Code: the fleet plugin, the rules, the bin links)
#   5. fleet state a fresh, empty fleet state; $FLEET_STATE/sources.json names your GitHub user (prSweep, no repos
#                  yet). An existing sources.json is never rewritten. No roles.toml is written: the kit defaults apply
#   6. PATH        ~/.local/bin, and the brew bin dir on the non-interactive ssh PATH: marker-guarded blocks in
#                  ~/.zshenv. A symlinked or dotfiles-managed ~/.zshenv is never edited; the line is printed instead
#   7. tools       install/tools.sh (the public companion tools; FLEET_BOOTSTRAP_TOOLS overrides it, --no-tools skips)
#   8. pubkey      --pubkey appends a phone key to ~/.ssh/authorized_keys (fleet remote add-key)
#   9. desks       fleet desks up --cli <first CLI found>; --no-desks skips it
#  10. doctor      fleet doctor install, read-only: exit 1 when it has findings
# Sudo half (never run here): Homebrew's own installer (printed when brew is missing; it asks for your password
#   itself), and the remote-access root steps (key-only sshd drop-in, Remote Login, mosh-server firewall allow),
#   written to $FLEET_STATE/bootstrap-root.sh by `fleet remote root-script`. Afterwards `fleet bootstrap --verify`.
#
# --dry-run      print every step, write nothing (no clone, no brew, no files, no root script; its body is printed)
# --verify       unprivileged checks only (fleet remote verify): sshd listening, the drop-in, ssh localhost tmux -V
# --yes, -y      never prompt: take the flags and the saved answers, leave the rest at the neutral defaults
# --human NAME   your name in the fleet rules (default: the saved one, else asked, else "the human")
# --github-user U  your GitHub login, written to sources.json when that file does not exist yet
# --codex        also install Codex (brew cask); --orbstack also install OrbStack (brew cask)
# --no-tools     skip step 7; --browser NAME is handed to the tools module (the CDP browser it sets up)
# --whosaid-full  handed to the tools module: whosaid's full install (live calls, transcription; several GB),
#                not just its MCP package from PyPI (the default). Also FLEET_WHOSAID_FULL=1
# --no-desks     skip step 9 (also FLEET_NO_DESKS=1)
# --cli C        the CLI the desks run on (default: the first one found, in the order above)
# --pubkey K     an ssh public key (or a file holding one) to authorize for the phone
# Piped from curl there is no checkout: the kit is cloned to $FLEET_KIT_DIR (default ~/.local/share/tmux-agent-fleet-kit)
# from $FLEET_KIT_REPO at its newest vX.Y.Z release tag ($FLEET_KIT_REF picks another), and that clone's bootstrap.sh
# takes over. An existing clone is reused, never pulled. Answers are read from /dev/tty ($FLEET_BOOTSTRAP_TTY).
#
# Safe for curl | bash: the entry point runs at the end, so a cut-off download runs nothing.

# This check lives here so curl | bash can run it before cloning the checkout.
# Keep traps and job control local to this subshell.
fleet_python_check() (
  local python status=0 expired= version= field
  local prefix=${1:-} suffix=${2:-}
  # Startup can be slow on a busy machine. Give the check 15 seconds.
  local limit=15
  python_check_error() { printf '%s%s (Python 3.9 or newer is required)%s\n' "$prefix" "$1" "$suffix" >&2; }
  python=$(type -P python3) || {
    python_check_error "python3 is missing from PATH"
    return 1
  }

  local probe= grouped=
  stop_probe() {
    [ -n "$probe" ] || return 0
    # A shim can leave children behind even after its own process exits.
    if [ -z "$grouped" ] || ! kill -KILL -- "-$probe" 2>/dev/null; then
      if kill -0 "$probe" 2>/dev/null; then
        kill -KILL "$probe" 2>/dev/null || :
      fi
    fi
    wait "$probe" 2>/dev/null || :
    probe=
  }
  interrupted() {
    stop_probe 2>/dev/null
    exit "$1"
  }
  trap 'interrupted 129' HUP
  trap 'interrupted 130' INT
  trap 'interrupted 143' TERM

  run_probe() {
    status=0 expired=
    {
      set -m || :
      case $- in *m*) grouped=1 ;; *) grouped= ;; esac
      "$python" -B -c "$@" </dev/null >/dev/null 2>&1 &
      probe=$!
      set +m
      while kill -0 "$probe" 2>/dev/null; do
        if [ "$SECONDS" -ge "$limit" ]; then
          stop_probe
          expired=1
          return
        fi
        /bin/sleep 0.05 || :
      done
      # Stop any remaining children before waiting for the result. A missing
      # group here means there is nothing else to stop.
      [ -z "$grouped" ] || kill -KILL -- "-$probe" 2>/dev/null || :
      local finished=$probe
      probe=
      wait "$finished" || status=$?
    } 2>/dev/null
  }
  SECONDS=0
  # Reserve codes outside the ordinary success and shell error statuses.
  run_probe 'import sys; sys.exit(73 if sys.version_info >= (3, 9) else 74)'
  if [ -n "$expired" ]; then
    python_check_error "python3 at $python did not answer within $limit seconds"
    return 1
  fi
  case $status in
    73) return 0 ;;
    74)
      # The refusal is already decided. Read version components through exit
      # codes as well, using only time left in the original startup budget.
      for field in 0 1 2; do
        run_probe 'import sys; v = sys.version_info[int(sys.argv[1])]; sys.exit(10 + v if 0 <= v < 63 else 1)' "$field"
        if [ -n "$expired" ] || [ "$status" -lt 10 ] || [ "$status" -ge 73 ]; then
          version=
          break
        fi
        version=${version:+$version.}$((status - 10))
      done
      if [ -n "$version" ]; then
        python_check_error "python3 at $python is Python $version"
      else
        python_check_error "python3 at $python is older than Python 3.9"
      fi
      ;;
    *) python_check_error "python3 at $python could not report its version" ;;
  esac
  return 1
)

fleet_bootstrap() {
  set -u
  local dry=0 verify=0 nodesks=${FLEET_NO_DESKS:-0} cli= pubkey= os=${FLEET_BOOTSTRAP_OS:-$(uname -s)}
  local yes=0 human= ghuser= codex=0 orbstack=0 notools=0 wsfull=0 browser=${FLEET_BOOTSTRAP_BROWSER:-}
  local args=("$@")
  while [ $# -gt 0 ]; do
    case $1 in
      --dry-run|-n) dry=1; shift ;;
      --verify) verify=1; shift ;;
      --no-desks) nodesks=1; shift ;;
      --yes|-y) yes=1; shift ;;
      --codex) codex=1; shift ;;
      --orbstack) orbstack=1; shift ;;
      --no-tools) notools=1; shift ;;
      --whosaid-full) wsfull=1; shift ;;
      --human) [ $# -ge 2 ] && [ -n "$2" ] || { echo "ERROR: --human needs a name" >&2; return 2; }; human=$2; shift 2 ;;
      --github-user) [ $# -ge 2 ] || { echo "ERROR: --github-user needs a login" >&2; return 2; }; ghuser=$2; shift 2 ;;
      --browser) [ $# -ge 2 ] || { echo "ERROR: --browser needs a name" >&2; return 2; }; browser=$2; shift 2 ;;
      --cli) [ $# -ge 2 ] || { echo "ERROR: --cli needs a name" >&2; return 2; }; cli=$2; shift 2 ;;
      --pubkey) [ $# -ge 2 ] || { echo "ERROR: --pubkey needs KEY or FILE" >&2; return 2; }; pubkey=$2; shift 2 ;;
      -h|--help) fb_usage; return 0 ;;
      *) echo "ERROR: unknown arg $1 (see --help)" >&2; return 2 ;;
    esac
  done
  if [ -n "$ghuser" ] && ! fb_valid_gh "$ghuser"; then
    echo "ERROR: --github-user '$ghuser' is not a GitHub login (letters, digits and single hyphens, 39 at most)" >&2; return 2
  fi
  case $human in *[[:cntrl:]]*) echo "ERROR: --human holds a control character" >&2; return 2 ;; esac

  if [ "$verify" = 0 ]; then
    # A fresh Mac has no Command Line Tools, so python3 and git are only stubs until Homebrew's installer adds them.
    if [ "$os" = Darwin ] && ! command -v brew >/dev/null 2>&1; then
      fb_fail "Homebrew is missing; install it first (it asks for your password itself and adds git and python3), then rerun:"
      echo '        /bin/bash -c "$(curl -fsSL https://raw.githubusercontent.com/Homebrew/install/HEAD/install.sh)"'
      echo '        then follow its "Next steps" (the brew shellenv line), open a new terminal and rerun this bootstrap'
      return 1
    fi
    fleet_python_check "FAIL " || return $?
  fi

  # ---- the kit: this checkout, or a clone of the newest release when piped from curl
  local src=${BASH_SOURCE[0]:-} kit=
  if [ -n "$src" ] && [ -f "$src" ] && [ -f "$(dirname "$src")/bin/fleet-remote" ]; then
    kit=$(cd "$(dirname "$src")" && pwd -P)
  else
    kit=${FLEET_KIT_DIR:-$HOME/.local/share/tmux-agent-fleet-kit}
    local repo=${FLEET_KIT_REPO:-https://github.com/sblattj/tmux-agent-fleet-kit.git} ref=${FLEET_KIT_REF:-}
    fb_step "kit"
    if [ -f "$kit/bootstrap.sh" ] && [ -f "$kit/bin/fleet-remote" ]; then
      fb_ok "using the existing clone $kit (update it with: fleet update)"
    else
      command -v git >/dev/null 2>&1 || { fb_fail "git is required to fetch the kit (macOS: xcode-select --install)"; return 1; }
      [ -n "$ref" ] || ref=$(fb_newest_tag "$repo")
      [ -n "$ref" ] || fb_warn "no vX.Y.Z release tag found in $repo; using its default branch"
      if [ "$dry" = 1 ]; then
        fb_plan "would clone $repo${ref:+ at $ref} -> $kit, then run $kit/bootstrap.sh${args[*]:+ ${args[*]}}"
        fb_step "dry run: nothing changed"; return 0
      fi
      local ca=(clone --depth 1 -c advice.detachedHead=false); [ -z "$ref" ] || ca+=(--branch "$ref")
      mkdir -p "$(dirname "$kit")" && git "${ca[@]}" "$repo" "$kit" || { fb_fail "git clone $repo failed"; return 1; }
      fb_ok "cloned $repo${ref:+ at $ref} -> $kit"
    fi
    echo "==> handing over to $kit/bootstrap.sh"
    bash "$kit/bootstrap.sh" ${args[@]+"${args[@]}"}
    return $?
  fi

  local fleet=${FLEET_BIN:-$kit/bin/fleet}
  if [ "$verify" = 1 ]; then "$fleet" remote verify; return $?; fi

  local state=${FLEET_STATE:-$HOME/.local/state/fleet} bad=0
  local cfg=${FLEET_CONFIG_DIR:-${XDG_CONFIG_HOME:-$HOME/.config}/fleet}
  # Markers that mean "a dotfiles tool owns this file": never edit it, print the line instead.
  local FB_MANAGED_RE='dotfiles|chezmoi|yadm|home-manager|nix-darwin|stow|managed by|do not edit'
  local FB_BEGIN='# >>> fleet bootstrap: brew bin on the non-interactive ssh PATH (tmux-agent-fleet-kit) >>>'
  local FB_END='# <<< fleet bootstrap <<<'
  local FB_LB_BEGIN='# >>> fleet bootstrap: ~/.local/bin on PATH (tmux-agent-fleet-kit) >>>'
  local root_script=$state/bootstrap-root.sh
  [ "$dry" = 0 ] || echo "==> dry run: every step is printed, nothing is written"

  # ---- 1. you: name and GitHub user. Asked once on the terminal; never from an inherited FLEET_HUMAN.
  fb_step "1/10 you: your name and GitHub user"
  local tty=
  if [ "$yes" = 0 ]; then
    if [ -n "${FLEET_BOOTSTRAP_TTY:-}" ]; then [ -r "$FLEET_BOOTSTRAP_TTY" ] && tty=$FLEET_BOOTSTRAP_TTY
    elif (: < /dev/tty) 2>/dev/null; then tty=/dev/tty; fi
  fi
  [ -z "$tty" ] || exec 3< "$tty"
  local saved_human saved_gh sources=$state/sources.json
  saved_human=$(fb_saved_human "$kit" "$cfg")
  saved_gh=$(fb_saved_gh "$sources")
  if [ -n "$human" ]; then fb_ok "name: $human (--human)"
  elif [ -n "$saved_human" ]; then human=$saved_human; fb_ok "name: $human (saved in $(fb_tilde "$cfg")/rules.env)"
  elif [ -n "$tty" ]; then
    printf '    Your name, as the fleet rules should call you (Enter to skip): '
    IFS= read -r human <&3 || human=; echo
    case $human in *[[:cntrl:]]*) fb_warn "that name holds a control character; skipped"; human= ;; esac
    if [ -n "$human" ]; then fb_ok "name: $human"; else fb_ok "no name given; the rules say \"the human\" (rerun with --human NAME)"; fi
  else fb_ok "no name given and no terminal; the rules say \"the human\" (rerun with --human NAME)"; fi
  if [ -n "$saved_gh" ] && [ -z "$ghuser" ]; then ghuser=$saved_gh; fb_ok "GitHub user: $ghuser (saved in $(fb_tilde "$sources"))"
  elif [ -n "$ghuser" ]; then fb_ok "GitHub user: $ghuser (--github-user)"
  elif [ -f "$sources" ]; then fb_ok "$(fb_tilde "$sources") already exists and names no GitHub user; not asked"
  elif [ -n "$tty" ]; then
    local ans=
    printf '    Your GitHub user, for the PR sweep (Enter to skip): '
    IFS= read -r ans <&3 || ans=; echo
    if [ -z "$ans" ]; then fb_ok "no GitHub user given (rerun with --github-user USER)"
    elif fb_valid_gh "$ans"; then ghuser=$ans; fb_ok "GitHub user: $ghuser"
    else fb_warn "'$ans' is not a GitHub login; skipped (rerun with --github-user USER)"; fi
  else fb_ok "no GitHub user given and no terminal (rerun with --github-user USER)"; fi
  [ -z "$tty" ] || exec 3<&-

  # ---- 2. packages
  fb_step "2/10 packages: tmux mosh jq git uv bun node gh"
  local missing=() t b
  for t in tmux mosh jq git uv bun node gh; do
    b=$t; [ "$t" != mosh ] || b=mosh-server
    if command -v "$b" >/dev/null 2>&1; then fb_ok "$t: $(command -v "$b")"; else missing+=("$t"); fi
  done
  if [ ${#missing[@]} = 0 ]; then
    fb_ok "nothing to install"
  elif command -v brew >/dev/null 2>&1; then
    fb_brew "${missing[@]}" || return 1
  else
    fb_fail "missing ${missing[*]}; install them with your package manager (e.g. apt install ${missing[*]}), then rerun"
    return 1
  fi
  local nv; nv=$(node --version 2>/dev/null | sed -n 's/^v\([0-9][0-9]*\).*/\1/p')
  if [ -n "$nv" ] && [ "$nv" -lt 22 ]; then fb_warn "node 22 or newer is needed by the tools (found $(node --version)); run: brew upgrade node"; fi
  echo "    (no Docker needed; if you ever want containers next to the fleet, use OrbStack: --orbstack)"

  # ---- 3. Claude Code (and the opt-in casks)
  fb_step "3/10 Claude Code"
  fb_cask claude-code "${FLEET_CLAUDE_BIN:-claude}" "" || bad=1
  if [ "$codex" = 1 ]; then fb_cask codex "${FLEET_CODEX_BIN:-codex}" "" || bad=1; else fb_ok "Codex: not asked for (--codex adds it)"; fi
  if [ "$orbstack" = 1 ]; then fb_cask orbstack orb "${FLEET_BOOTSTRAP_APPS:-/Applications}/OrbStack.app" || bad=1; else fb_ok "OrbStack: not asked for (--orbstack adds it)"; fi

  # ---- 4. agent CLIs (Claude Code: the fleet plugin)
  fb_step "4/10 agent CLIs"
  local found=() spec name bin inst
  for spec in "claude:${FLEET_CLAUDE_BIN:-claude}:claude.sh" "codex:${FLEET_CODEX_BIN:-codex}:codex.sh" \
              "opencode:${FLEET_OPENCODE_BIN:-opencode}:opencode.sh" "kiro:${FLEET_KIRO_BIN:-kiro-cli}:kiro.sh" \
              "agy:${FLEET_AGY_BIN:-agy}:agy.sh" "gemini:gemini:"; do
    name=${spec%%:*}; bin=${spec#*:}; inst=${bin#*:}; bin=${bin%%:*}
    if ! command -v "$bin" >/dev/null 2>&1; then
      [ "$dry" = 1 ] && [ "$name" = claude ] && fb_plan "would run: $kit/install/claude.sh --no-desks once Claude Code is installed"
      continue
    fi
    if [ -z "$inst" ] || [ ! -f "$kit/install/$inst" ]; then
      fb_ok "$name: found ($(command -v "$bin")); this kit has no install/$name.sh, skipped"; continue
    fi
    found+=("$name")
    local ia=(--no-desks); [ "$dry" = 0 ] || ia+=(--dry-run); [ -z "$human" ] || ia+=(--human "$human")
    echo "    running: $kit/install/$inst ${ia[*]}"
    # FLEET_HUMAN is unset for the installer: a name this shell inherited (a tmux server's env) must not be saved.
    if env -u FLEET_HUMAN bash "$kit/install/$inst" "${ia[@]}" 2>&1 | sed 's/^/        /'; [ "${PIPESTATUS[0]}" = 0 ]; then fb_ok "$name installed"
    else fb_warn "install/$inst failed (above); rerun it by hand"; bad=1; fi
  done
  [ ${#found[@]} -gt 0 ] || [ "$dry" = 1 ] || fb_warn "no supported agent CLI on PATH (claude, codex, opencode, kiro-cli, agy); install one and rerun"

  # ---- 5. fleet state: an empty state dir and sources.json naming the GitHub user
  fb_step "5/10 fleet state: $(fb_tilde "$state")"
  fb_state "$state" "$sources" "$ghuser" "$saved_gh" "$dry" || bad=1

  # ---- 6. PATH: ~/.local/bin, and the non-interactive ssh PATH (a phone's `ssh host cmd` and mosh's server start)
  fb_step "6/10 PATH: ~/.local/bin, and the ssh PATH for tmux and mosh-server (ssh host cmd)"
  fb_zshenv_block "$FB_LB_BEGIN" 'export PATH="$HOME/.local/bin:$PATH"' "$dry" "~/.local/bin" || bad=1
  fb_ssh_path "$fleet" "$dry" || bad=1

  # ---- 7. tools: the public companion tools (install/tools.sh)
  fb_step "7/10 tools"
  local tmod=${FLEET_BOOTSTRAP_TOOLS:-$kit/install/tools.sh}
  if [ "$notools" = 1 ]; then fb_ok "skipped (--no-tools)"
  elif [ ! -f "$tmod" ]; then fb_warn "no install/tools.sh in this kit ($tmod); the companion tools are not installed"
  else
    local ta=(); [ "$dry" = 0 ] || ta+=(--dry-run); [ -n "$tty" ] || ta+=(--yes); [ -z "$browser" ] || ta+=(--browser "$browser"); [ "$wsfull" = 0 ] || ta+=(--whosaid-full)
    echo "    running: $tmod${ta[*]:+ ${ta[*]}}"
    if FLEET_BOOTSTRAP_TTY=${tty:-/dev/null} FLEET_TOOLS_TTY=${tty:-/dev/null} bash "$tmod" ${ta[@]+"${ta[@]}"}; then fb_ok "tools done"
    else fb_warn "the tools module failed (above); rerun: fleet bootstrap"; bad=1; fi
  fi

  # ---- 8. phone key
  fb_step "8/10 phone key"
  if [ -n "$pubkey" ]; then
    local ka=(remote add-key "$pubkey"); [ "$dry" = 0 ] || ka+=(--dry-run)
    "$fleet" "${ka[@]}" || bad=1
  else
    fb_ok "no --pubkey; ~/.ssh/authorized_keys untouched (generate a key in Blink, then: fleet bootstrap --pubkey '<key>')"
  fi

  # ---- 9. desks (install/common.sh fc_desks_up runs the same command at the end of every installer)
  fb_step "9/10 desks"
  [ -n "$cli" ] || cli=${found[0]:-}
  if [ "$nodesks" = 1 ]; then fb_ok "skipped (--no-desks)"
  elif [ -z "$cli" ]; then fb_warn "no agent CLI found, so no desks; rerun once one is installed"
  elif [ "$dry" = 1 ]; then fb_plan "would run: $fleet desks up --cli $cli"
  else
    echo "    running: $fleet desks up --cli $cli"
    "$fleet" desks up --cli "$cli" || { fb_warn "fleet desks up failed; rerun: fleet desks up --cli $cli"; bad=1; }
  fi

  # ---- sudo half: write the root steps to a script for the human; never run them
  fb_step "root steps for remote access (sudo half): written to a script for you, never run here"
  if [ "$dry" = 1 ]; then
    fb_plan "would write $root_script:"
    "$fleet" remote root-script - | sed 's/^/        /'
  else
    mkdir -p "$state"
    "$fleet" remote root-script "$root_script" || { fb_fail "could not write $root_script"; return 1; }
    fb_ok "wrote $root_script"
    echo "    only for phone access: run it yourself (it asks for your password), then check it without sudo:"
    echo "        ! sudo bash $root_script"
    echo "        fleet bootstrap --verify"
  fi
  fb_step "attach from the phone (after --verify passes)"
  "$fleet" remote attach-line | sed 's/^/    /'

  # ---- 10. doctor, last: read-only, so it runs in a dry run too
  fb_step "10/10 doctor: fleet doctor install"
  if "$fleet" doctor install 2>&1 | sed 's/^/    /'; [ "${PIPESTATUS[0]}" = 0 ]; then fb_ok "doctor: nothing to fix"
  else fb_warn "doctor has findings (above); each names its fix"; bad=1; fi
  if [ "$dry" = 1 ]; then fb_step "dry run: nothing changed"; elif [ "$bad" = 0 ]; then fb_step "done"; else fb_step "done, with warnings above"; fi
  return $bad
}

fb_step() { printf '==> %s\n' "$*"; }
fb_ok() { printf '    ok: %s\n' "$*"; }
fb_warn() { printf '    warn: %s\n' "$*"; }
fb_plan() { printf '    [dry-run] %s\n' "$*"; }
fb_fail() { printf 'FAIL %s\n' "$*" >&2; }
fb_usage() { awk 'NR>1 && /^#/ {sub(/^# ?/, ""); print; next} NR>1 {exit}' "${BASH_SOURCE[0]:-/dev/null}" 2>/dev/null | grep . || echo "usage: bootstrap.sh [--dry-run] [--verify] [--yes] [--human NAME] [--github-user USER] [--codex] [--orbstack] [--no-tools] [--whosaid-full] [--no-desks] [--cli C] [--pubkey KEY|FILE]"; }
fb_tilde() { case $1 in "$HOME"/*) printf '~/%s' "${1#"$HOME"/}" ;; *) printf '%s' "$1" ;; esac; }
fb_valid_gh() { printf '%s' "$1" | grep -Eq '^[A-Za-z0-9]([A-Za-z0-9]|-[A-Za-z0-9]){0,38}$' && [ ${#1} -le 39 ]; }

fb_newest_tag() { # repo: the newest vX.Y.Z tag (no rc), or empty
  git ls-remote --tags --refs "$1" 'v*' 2>/dev/null | sed -n 's|.*refs/tags/\(v[0-9][0-9]*\.[0-9][0-9]*\.[0-9][0-9]*\)$|\1|p' \
    | sort -t. -k1.2,1n -k2,2n -k3,3n | tail -1
}

fb_saved_human() { # kit cfg: the saved FLEET_HUMAN, or empty when none or the default. Never from the environment.
  [ -f "$2/rules.env" ] || return 0
  local v
  v=$(env -u FLEET_HUMAN python3 -B "$1/lib/fleet_rules_env.py" read "$2/rules.env" 2>/dev/null | tr '\0' '\n' | head -1)
  [ "$v" = "the human" ] || printf '%s' "$v"
}

fb_saved_gh() { # sources.json: the first github prSweep host's me or account
  [ -f "$1" ] || return 0
  python3 -B -c 'import json,sys
try: c=json.load(open(sys.argv[1]))
except Exception: sys.exit(0)
for h in ((c.get("prSweep") or {}).get("hosts") or []) if isinstance(c,dict) else []:
    if isinstance(h,dict) and h.get("kind")=="github":
        v=h.get("me") or h.get("account")
        if isinstance(v,str) and v: print(v); break' "$1" 2>/dev/null
}

fb_state() { # state sources ghuser saved_gh dry
  local state=$1 sources=$2 gh=$3 saved=$4 dry=$5 body
  if [ -d "$state" ]; then fb_ok "$(fb_tilde "$state") exists"
  elif [ "$dry" = 1 ]; then fb_plan "would create $(fb_tilde "$state") (empty)"
  else mkdir -p "$state" && fb_ok "created $(fb_tilde "$state") (empty)" || return 1; fi
  if [ -f "$sources" ]; then
    if [ -n "$gh" ] && [ "$gh" != "$saved" ]; then
      fb_warn "$(fb_tilde "$sources") already exists, so it is kept as is; to add $gh, put {\"kind\": \"github\", \"me\": \"$gh\"} in its prSweep.hosts"
    else fb_ok "$(fb_tilde "$sources") already exists; kept as is"; fi
    return 0
  fi
  [ -n "$gh" ] || { fb_ok "no GitHub user, so no sources.json yet"; return 0; }
  body=$(jq -n --arg me "$gh" '{prSweep: {hosts: [{kind: "github", me: $me}], repos: []}}') || return 1
  if [ "$dry" = 1 ]; then fb_plan "would write $(fb_tilde "$sources"):"; printf '%s\n' "$body" | sed 's/^/        /'; return 0; fi
  printf '%s\n' "$body" > "$sources.tmp.$$" && mv "$sources.tmp.$$" "$sources" || { rm -f "$sources.tmp.$$"; return 1; }
  fb_ok "wrote $(fb_tilde "$sources") (GitHub user $gh; no repos babysat until you accept some: fleet pr-loop repos suggest)"
}

fb_brew() { # formulae...: brew install, or the plan in a dry run
  if [ "$dry" = 1 ]; then fb_plan "would run: brew install $*"; return 0; fi
  echo "    running: brew install $*"
  brew install "$@" || { fb_fail "brew install $* failed"; return 1; }
  hash -r
}

fb_cask() { # cask bin app: brew install --cask <cask> unless <bin> is on PATH (or <app> exists)
  local cask=$1 bin=$2 app=$3
  if command -v "$bin" >/dev/null 2>&1; then fb_ok "$cask: $(command -v "$bin")"; return 0; fi
  if [ -n "$app" ] && [ -d "$app" ]; then fb_ok "$cask: $app"; return 0; fi
  if [ "$dry" = 1 ]; then fb_plan "would run: brew install --cask $cask"; return 0; fi
  command -v brew >/dev/null 2>&1 || { fb_warn "$cask is missing and there is no Homebrew; install it yourself"; return 1; }
  echo "    running: brew install --cask $cask"
  brew install --cask "$cask" || { fb_warn "brew install --cask $cask failed"; return 1; }
  hash -r
}

fb_zshenv_block() { # begin line dry what: one marker-guarded block in ~/.zshenv, unless managed or not zsh
  local begin=$1 line=$2 dry=$3 what=$4 sh f=$HOME/.zshenv
  sh=$(basename "${FLEET_REMOTE_SSH_SHELL:-${SHELL:-/bin/zsh}}")
  if [ "$sh" != zsh ]; then
    fb_warn "login shell is $sh, not zsh: add this where $sh reads it (bootstrap only edits ~/.zshenv):"
    printf '        %s\n' "$line"; return 0
  fi
  if [ -f "$f" ] && grep -qF "$begin" "$f"; then fb_ok "~/.zshenv already puts $what on PATH"; return 0; fi
  if [ -L "$f" ]; then
    fb_warn "~/.zshenv is a symlink (dotfiles?), so it is left alone; add this line to its source yourself:"
    printf '        %s\n' "$line"; return 0
  fi
  if [ -f "$f" ] && grep -qiE "$FB_MANAGED_RE" "$f"; then
    fb_warn "~/.zshenv looks managed ($(grep -oiE "$FB_MANAGED_RE" "$f" | head -1)), so it is left alone; add this line yourself:"
    printf '        %s\n' "$line"; return 0
  fi
  if [ "$dry" = 1 ]; then fb_plan "would append to ~/.zshenv: $line"; return 0; fi
  { if [ -s "$f" ] && [ -n "$(tail -c1 "$f")" ]; then printf '\n'; fi
    printf '%s\n%s\n%s\n' "$begin" "$line" "$FB_END"; } >> "$f"
  fb_ok "appended to ~/.zshenv: $line"
}

fb_ssh_path() { # fleet dry: tmux and mosh-server on the ssh PATH, via ~/.zshenv when needed
  local fleet=$1 dry=$2 bin sh line f=$HOME/.zshenv
  if "$fleet" remote ssh-path --check >/dev/null 2>&1; then
    fb_ok "tmux and mosh-server are already on the non-interactive ssh PATH"
    "$fleet" remote ssh-path --check | sed 's/^/        /'
    return 0
  fi
  bin=$("$fleet" remote ssh-path --brew-bin 2>/dev/null)
  [ -n "$bin" ] || bin=/opt/homebrew/bin
  line="export PATH=\"$bin:\$PATH\""
  sh=$(basename "${FLEET_REMOTE_SSH_SHELL:-${SHELL:-/bin/zsh}}")
  if [ "$sh" != zsh ]; then
    fb_warn "login shell is $sh, not zsh: add this where $sh reads it for ssh host cmd (bootstrap only edits ~/.zshenv):"
    printf '        %s\n' "$line"; return 0
  fi
  if [ -f "$f" ] && grep -qF "$FB_BEGIN" "$f"; then
    fb_ok "~/.zshenv already has the fleet bootstrap block"; return 0
  fi
  if [ -L "$f" ]; then
    fb_warn "~/.zshenv is a symlink (dotfiles?), so it is left alone; add this line to its source yourself:"
    printf '        %s\n' "$line"; return 0
  fi
  if [ -f "$f" ] && grep -qiE "$FB_MANAGED_RE" "$f"; then
    fb_warn "~/.zshenv looks managed ($(grep -oiE "$FB_MANAGED_RE" "$f" | head -1)), so it is left alone; add this line yourself:"
    printf '        %s\n' "$line"; return 0
  fi
  if [ "$dry" = 1 ]; then fb_plan "would append to ~/.zshenv: $line"; return 0; fi
  { if [ -s "$f" ] && [ -n "$(tail -c1 "$f")" ]; then printf '\n'; fi
    printf '%s\n%s\n%s\n' "$FB_BEGIN" "$line" "$FB_END"; } >> "$f"
  fb_ok "appended to ~/.zshenv: $line"
  "$fleet" remote ssh-path --check | sed 's/^/        /' || fb_warn "still not on the ssh PATH after the append; check ~/.zshenv"
  return 0
}

# Run as a file or on stdin, and only define helpers when sourced.
if [ -z "${BASH_SOURCE[0]:-}" ] || [ "${BASH_SOURCE[0]}" = "$0" ]; then
  fleet_bootstrap "$@"
fi

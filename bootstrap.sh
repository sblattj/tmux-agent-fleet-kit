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
# A Mac whose Homebrew belongs to another account (#1038): its programs are used, nothing is installed into it. node 22+, bun
#   and uv come from deps/darwin/toolchain.json (sha256 checked) and Claude Code from its own installer, all under
#   ~/.local; a missing tmux, mosh, jq, git or gh makes step 2 exit 3 and print the line for that account.
# Sudo half (never run here): Homebrew's own installer (printed when brew is missing; it asks for your password
#   itself), and the remote-access root steps (key-only sshd drop-in, Remote Login, mosh-server firewall allow),
#   written to $FLEET_STATE/bootstrap-root.sh by `fleet remote root-script`. Afterwards `fleet bootstrap --verify`.
#
# Ubuntu and WSL 2 (issue #916): the same steps, with no Homebrew. Root half first, once: sudo bash install/linux-root.sh
#   (apt: tmux mosh jq git curl unzip xz-utils python3, gh from GitHub's apt repo); missing ones make step 2 exit 3 and print
#   that line. Then node 22+, bun and uv come from deps/linux/toolchain.json (sha256 checked) under ~/.local, Claude Code from
#   its own installer, ~/.local/bin on PATH through ~/.profile (bash). Windows programs under /mnt/ never count. No OrbStack.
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
# Claude Code not signed in yet (issue #1049): step 9 is skipped, the last lines say to sign in and which command starts
#   the desks, and the exit code stays 0 when nothing else needs fixing.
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
    [ "$os" != Darwin ] || fb_find_brew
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
      command -v git >/dev/null 2>&1 || { fb_fail "git is required to fetch the kit (macOS: xcode-select --install; Ubuntu: run install/linux-root.sh as root, see the README)"; return 1; }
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

  # This kit may use the real records from here on. A git worktree is asked before there are any, for the home's sake.
  if [ -f "$kit/lib/fleet_state_guard.sh" ] && { [ -d "$state" ] || [ -f "$kit/.git" ]; }; then
    . "$kit/lib/fleet_state_guard.sh"; fleet_state_adopt "$kit" "$state" "$dry"
  fi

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
  local wsl=0 shared=   # shared: the Homebrew prefix when this user can't write to it (#1038)
  if [ "$os" = Linux ]; then
    if [ "${FLEET_BOOTSTRAP_WSL:-}" = 1 ] || grep -qi microsoft /proc/version 2>/dev/null; then wsl=1; fi
    fb_step "2/10 packages: tmux mosh jq git curl unzip xz python3 gh (root, apt), node bun uv (yours, pinned)"
    [ "$wsl" = 0 ] || fb_ok "WSL: Windows programs on PATH (under /mnt/) never count as installed"
    fb_linux_root "$kit" || return $?
    fb_toolchain "${FLEET_LINUX_TOOLCHAIN:-$kit/deps/linux/toolchain.json}" "$dry" || return 1
  else
  fb_step "2/10 packages: tmux mosh jq git uv bun node gh"
  local missing=() t b pkgs="tmux mosh jq git uv bun node gh"
  shared=$(fb_shared_brew)
  if [ -n "$shared" ]; then
    fb_ok "Homebrew at $shared belongs to another account: its programs are used, nothing is installed into it"
    pkgs="tmux mosh jq git gh"
  fi
  for t in $pkgs; do
    b=$t; [ "$t" != mosh ] || b=mosh-server
    if fb_which "$b" >/dev/null; then fb_ok "$t: $(fb_which "$b")"; else missing+=("$t"); fi
  done
  if [ -n "$shared" ]; then
    if [ ${#missing[@]} -gt 0 ]; then
      fb_fail "missing ${missing[*]}, and this user can't install into the Homebrew at $shared."
      echo "    Ask the account that owns it to run this once, then rerun this bootstrap:"
      echo "        brew install ${missing[*]}"
      return 3
    fi
    fb_toolchain "${FLEET_DARWIN_TOOLCHAIN:-$kit/deps/darwin/toolchain.json}" "$dry" || return 1
  elif [ ${#missing[@]} = 0 ]; then
    fb_ok "nothing to install"
  elif command -v brew >/dev/null 2>&1; then
    fb_brew "${missing[@]}" || return 1
  else
    fb_fail "missing ${missing[*]}; install them with your package manager, then rerun"
    return 1
  fi
  local nv; nv=$(node --version 2>/dev/null | sed -n 's/^v\([0-9][0-9]*\).*/\1/p')
  if [ -n "$nv" ] && [ "$nv" -lt 22 ]; then fb_warn "node 22 or newer is needed by the tools (found $(node --version)); run: brew upgrade node"; fi
  echo "    (no Docker needed; if you ever want containers next to the fleet, use OrbStack: --orbstack)"
  fi

  # ---- 3. Claude Code (and the opt-in casks)
  fb_step "3/10 Claude Code"
  if [ "$os" = Linux ] || [ -n "$shared" ]; then
    fb_claude_native "$dry" || bad=1
    if [ "$codex" = 1 ]; then
      if fb_which "${FLEET_CODEX_BIN:-codex}" >/dev/null; then fb_ok "codex: $(fb_which "${FLEET_CODEX_BIN:-codex}")"
      elif [ "$dry" = 1 ]; then fb_plan "would run: npm install -g @openai/codex --prefix ~/.local"
      else echo "    running: npm install -g @openai/codex --prefix ~/.local"
        npm install -g @openai/codex --prefix "$HOME/.local" || { fb_warn "npm install of codex failed"; bad=1; }; hash -r; fi
    else fb_ok "Codex: not asked for (--codex adds it)"; fi
    if [ "$orbstack" = 1 ] && [ "$os" = Linux ]; then fb_ok "OrbStack is macOS only; skipped (no Docker needed)"
    elif [ "$orbstack" = 1 ] && [ -d "${FLEET_BOOTSTRAP_APPS:-/Applications}/OrbStack.app" ]; then fb_ok "orbstack: ${FLEET_BOOTSTRAP_APPS:-/Applications}/OrbStack.app"
    elif [ "$orbstack" = 1 ]; then fb_warn "OrbStack is missing; ask the account that owns Homebrew to run: brew install --cask orbstack"; bad=1; fi
  else
  fb_cask claude-code "${FLEET_CLAUDE_BIN:-claude}" "" || bad=1
  if [ "$codex" = 1 ]; then fb_cask codex "${FLEET_CODEX_BIN:-codex}" "" || bad=1; else fb_ok "Codex: not asked for (--codex adds it)"; fi
  if [ "$orbstack" = 1 ]; then fb_cask orbstack orb "${FLEET_BOOTSTRAP_APPS:-/Applications}/OrbStack.app" || bad=1; else fb_ok "OrbStack: not asked for (--orbstack adds it)"; fi
  fi

  # ---- 4. agent CLIs (Claude Code: the fleet plugin)
  fb_step "4/10 agent CLIs"
  local found=() spec name bin inst
  for spec in "claude:${FLEET_CLAUDE_BIN:-claude}:claude.sh" "codex:${FLEET_CODEX_BIN:-codex}:codex.sh" \
              "opencode:${FLEET_OPENCODE_BIN:-opencode}:opencode.sh" "kiro:${FLEET_KIRO_BIN:-kiro-cli}:kiro.sh" \
              "agy:${FLEET_AGY_BIN:-agy}:agy.sh" "gemini:gemini:"; do
    name=${spec%%:*}; bin=${spec#*:}; inst=${bin#*:}; bin=${bin%%:*}
    if ! fb_which "$bin" >/dev/null; then
      [ "$dry" = 1 ] && [ "$name" = claude ] && fb_plan "would run: $kit/install/claude.sh --no-desks once Claude Code is installed"
      continue
    fi
    if [ -z "$inst" ] || [ ! -f "$kit/install/$inst" ]; then
      fb_ok "$name: found ($(fb_which "$bin")); this kit has no install/$name.sh, skipped"; continue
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
  fb_zshenv_block "$FB_LB_BEGIN" 'export PATH="$HOME/.local/bin:$PATH"' "$dry" "~/.local/bin" "$os" || bad=1
  fb_ssh_path "$fleet" "$dry" || bad=1

  # ---- 7. tools: the public companion tools (install/tools.sh)
  fb_step "7/10 tools and the Fleet UI page"
  local tmod=${FLEET_BOOTSTRAP_TOOLS:-$kit/install/tools.sh}
  if [ "$notools" = 1 ]; then fb_ok "skipped (--no-tools)"
  elif [ ! -f "$tmod" ]; then fb_warn "no install/tools.sh in this kit ($tmod); the companion tools are not installed"
  else
    # WSL: the Windows starter exports the browser it set up as CDP_BROWSER_APP; the tools module gets the same choice
    [ -n "$browser" ] || [ "$os" != Linux ] || browser=${CDP_BROWSER_APP:-}
    local ta=(); [ "$dry" = 0 ] || ta+=(--dry-run); [ -n "$tty" ] || ta+=(--yes); [ -z "$browser" ] || ta+=(--browser "$browser"); [ "$wsfull" = 0 ] || ta+=(--whosaid-full)
    echo "    running: $tmod${ta[*]:+ ${ta[*]}}"
    if FLEET_BOOTSTRAP_TTY=${tty:-/dev/null} FLEET_TOOLS_TTY=${tty:-/dev/null} bash "$tmod" ${ta[@]+"${ta[@]}"}; then fb_ok "tools done"
    else fb_warn "the tools module failed (above); rerun: fleet bootstrap"; bad=1; fi
  fi
  # Linux and WSL: the Fleet UI page, so the hub serves /app/ (the Tauri app needs Rust and webkit there): the ready one
  # of this version, else a build with bun (#1021). A Mac gets only the ready one here; Fleet UI builds it otherwise.
  # Only where this kit's fleet ui build has --client (#922); an older kit skips it.
  if [ "$os" = Linux ]; then
    if ! "$fleet" ui build --help 2>/dev/null | grep -q -- --client; then fb_ok "UI page: skipped (this kit's fleet ui build has no --client yet)"
    elif [ "$dry" = 1 ]; then fb_plan "would run: $fleet ui build --client (the ready page of this version, else bun install + bun run build in ui/, for the hub's /app/)"
    else
      echo "    running: $fleet ui build --client"
      if "$fleet" ui build --client; then fb_ok "UI page built (the hub serves it at /app/)"
      else fb_warn "fleet ui build --client failed (above); rerun: fleet ui build --client"; bad=1; fi
    fi
  elif [ -f "$kit/lib/fleet_ui_page.py" ]; then
    if [ "$dry" = 1 ]; then fb_plan "would run: $fleet ui page (the ready built Fleet UI page of this version)"
    else "$fleet" ui page || true; fi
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
  local signed=0 signin=0
  [ -n "$cli" ] || cli=${found[0]:-}
  if [ "$nodesks" = 1 ]; then fb_ok "skipped (--no-desks)"
  elif [ -z "$cli" ]; then fb_warn "no agent CLI found, so no desks; rerun once one is installed"
  elif [ "$dry" = 1 ]; then fb_plan "would run: $fleet desks up --cli $cli"
  elif [ "$cli" = claude ] && { signed=0; python3 "$kit/lib/fleet_first_prompt.py" signed-in "${FLEET_CLAUDE_BIN:-claude}" || signed=$?; [ "$signed" = 1 ]; }; then
    signin=1; fb_ok "skipped: Claude Code is not signed in yet, and a desk can't start before that (the last lines say what to do)"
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
    # written to a temp file first: an unchanged script (but its "written ... on <date>" line) is kept, so a rerun changes nothing
    "$fleet" remote root-script "$root_script.new.$$" || { rm -f "$root_script.new.$$"; fb_fail "could not write $root_script"; return 1; }
    if [ -f "$root_script" ] && cmp -s <(grep -v '^# Root steps for' "$root_script") <(grep -v '^# Root steps for' "$root_script.new.$$"); then
      rm -f "$root_script.new.$$"; fb_ok "$root_script is up to date"
    else mv "$root_script.new.$$" "$root_script" && fb_ok "wrote $root_script" || { fb_fail "could not write $root_script"; return 1; }; fi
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
  if [ "$signin" = 1 ]; then  # issue #1049: the last thing on the screen
    fb_step "next: sign in to Claude Code, then start the desks"
    echo "    1. open a new terminal window (this one can't find fleet yet) and run: claude   (sign in, answer its first questions, then /exit)"
    echo "    2. in that window run: fleet desks up --cli $cli"
  fi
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

fb_find_brew() { # Homebrew off PATH (a new user has no shellenv line): add its bin dir, last, for this run (#1038)
  local d IFS=:
  ! command -v brew >/dev/null 2>&1 || return 0
  for d in ${FLEET_BOOTSTRAP_BREW_DIRS:-/opt/homebrew/bin:/usr/local/bin}; do
    if [ -x "$d/brew" ]; then export PATH="$PATH:$d"; hash -r; return 0; fi
  done
}

fb_shared_brew() { # prints the Homebrew prefix when this user can't write to it, else nothing
  local p; command -v brew >/dev/null 2>&1 || return 0
  p=$(brew --prefix 2>/dev/null) && [ -d "$p/bin" ] || return 0
  if [ ! -w "$p/bin" ] || { [ -e "$p/Cellar" ] && [ ! -w "$p/Cellar" ]; }; then printf '%s' "$p"; fi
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

fb_rc_file() { # os sh: the file this login shell reads on every login (zsh: ~/.zshenv; bash on Linux: ~/.profile)
  case $2 in
    zsh) printf '%s' "$HOME/.zshenv" ;;
    bash) [ "$1" = Linux ] || return 1
      # bash reads only the first of these; Ubuntu ships ~/.profile alone
      if [ -e "$HOME/.bash_profile" ]; then printf '%s' "$HOME/.bash_profile"
      elif [ -e "$HOME/.bash_login" ]; then printf '%s' "$HOME/.bash_login"
      else printf '%s' "$HOME/.profile"; fi ;;
    *) return 1 ;;
  esac
}

fb_zshenv_block() { # begin line dry what [os]: one marker-guarded block in the login shell's rc file, unless managed
  local begin=$1 line=$2 dry=$3 what=$4 os=${5:-Darwin} sh f n
  sh=$(basename "${FLEET_REMOTE_SSH_SHELL:-${SHELL:-/bin/zsh}}")
  if ! f=$(fb_rc_file "$os" "$sh"); then
    fb_warn "login shell is $sh: add this where $sh reads it (bootstrap edits ~/.zshenv for zsh, and ~/.profile for bash on Linux):"
    printf '        %s\n' "$line"; return 0
  fi
  n=$(fb_tilde "$f")
  if [ -f "$f" ] && grep -qF "$begin" "$f"; then fb_ok "$n already puts $what on PATH"; return 0; fi
  if [ -L "$f" ]; then
    fb_warn "$n is a symlink (dotfiles?), so it is left alone; add this line to its source yourself:"
    printf '        %s\n' "$line"; return 0
  fi
  if [ -f "$f" ] && grep -qiE "$FB_MANAGED_RE" "$f"; then
    fb_warn "$n looks managed ($(grep -oiE "$FB_MANAGED_RE" "$f" | head -1)), so it is left alone; add this line yourself:"
    printf '        %s\n' "$line"; return 0
  fi
  if [ "$dry" = 1 ]; then fb_plan "would append to $n: $line"; return 0; fi
  { if [ -s "$f" ] && [ -n "$(tail -c1 "$f")" ]; then printf '\n'; fi
    printf '%s\n%s\n%s\n' "$begin" "$line" "$FB_END"; } >> "$f"
  fb_ok "appended to $n: $line"
}

fb_ssh_path() { # fleet dry: tmux and mosh-server on the ssh PATH, via ~/.zshenv when needed
  local fleet=$1 dry=$2 bin sh line f=$HOME/.zshenv
  if "$fleet" remote ssh-path --check >/dev/null 2>&1; then
    fb_ok "tmux and mosh-server are already on the non-interactive ssh PATH"
    "$fleet" remote ssh-path --check | sed 's/^/        /'
    return 0
  fi
  if [ "${os:-Darwin}" = Linux ]; then
    fb_warn "tmux or mosh-server is not on the non-interactive ssh PATH; only phone access needs it (run install/linux-root.sh as root)"
    return 0
  fi
  bin=$("$fleet" remote ssh-path --brew-bin 2>/dev/null)
  [ -n "$bin" ] || bin=/opt/homebrew/bin
  line="export PATH=\"$bin:\$PATH\""
  # another account's Homebrew goes last, so this user's own ~/.local/bin wins over it
  [ -z "${shared:-}" ] || line="export PATH=\"\$PATH:$bin\""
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

fb_which() { # bin: its path on PATH, skipping Windows programs WSL appends (/mnt/<drive>/...); exit 1 when none
  local re=${FLEET_BOOTSTRAP_WINPATH_RE:-^/mnt/[a-zA-Z]/} d IFS=:
  case $1 in */*) [ -x "$1" ] && printf '%s\n' "$1" && return 0; return 1 ;; esac
  for d in $PATH; do
    [ -n "$d" ] || continue
    printf '%s' "$d/" | grep -Eq -- "$re" && continue
    if [ -f "$d/$1" ] && [ -x "$d/$1" ]; then printf '%s\n' "$d/$1"; return 0; fi
  done
  return 1
}

fb_sha256() { if command -v sha256sum >/dev/null 2>&1; then sha256sum "$1" | cut -d' ' -f1; else shasum -a 256 "$1" | cut -d' ' -f1; fi; }

fb_linux_root() { # kit: the apt half (install/linux-root.sh, run as root); exit 3 with its line when anything is missing
  local missing=() t b
  for t in tmux mosh jq git curl unzip xz python3 gh; do
    b=$t; [ "$t" != mosh ] || b=mosh-server
    if fb_which "$b" >/dev/null; then fb_ok "$t: $(fb_which "$b")"; else missing+=("$t"); fi
  done
  [ ${#missing[@]} -gt 0 ] || return 0
  fb_fail "missing ${missing[*]}: these come from apt, which needs root, so the bootstrap never installs them itself."
  echo "    Run the root half once as root, then rerun this bootstrap:"
  echo "        sudo bash $1/install/linux-root.sh"
  local ref; ref=$(git -C "$1" describe --tags --exact-match 2>/dev/null) || ref=main
  echo "    or, from Windows PowerShell:"
  echo "        wsl.exe -u root -- bash -c 'curl -fsSL https://raw.githubusercontent.com/sblattj/tmux-agent-fleet-kit/$ref/install/linux-root.sh | bash'"
  return 3
}

fb_arch() {
  local m=${FLEET_BOOTSTRAP_ARCH:-$(uname -m)}
  case $m in x86_64|amd64|x64) echo x64 ;; aarch64|arm64) echo arm64 ;; *) echo "$m" ;; esac
}

fb_toolchain() { # pins dry: node 22+, bun and uv from deps/<linux|darwin>/toolchain.json into ~/.local/lib/fleet-toolchain
  local pins=$1 dry=$2 arch tool nv have rc=0
  arch=$(fb_arch)
  [ -f "$pins" ] || { fb_fail "no toolchain pins at $pins"; return 1; }
  for tool in node bun uv; do
    have=
    case $tool in
      node) if fb_which node >/dev/null; then nv=$("$(fb_which node)" --version 2>/dev/null | sed -n 's/^v\([0-9][0-9]*\).*/\1/p')
              [ -n "$nv" ] && [ "$nv" -ge 22 ] && have=$(fb_which node); fi ;;
      *) have=$(fb_which "$tool") || have= ;;
    esac
    case $have in "$HOME/.local/bin/"*) have= ;; esac   # ours: re-checked against the pin below
    if [ -n "$have" ]; then fb_ok "$tool: $have"; continue; fi
    fb_tool "$pins" "$tool" "$arch" "$dry" || rc=1
  done
  export PATH="$HOME/.local/bin:$PATH"; hash -r
  return $rc
}

fb_tool() { # pins tool arch dry: one pinned archive, sha256-checked, unpacked under the toolchain dir and linked
  local pins=$1 tool=$2 arch=$3 dry=$4 ver url sum dir key=$3 tc=$HOME/.local/lib/fleet-toolchain lb=$HOME/.local/bin
  if [ "$tool" = bun ] && [ "$arch" = x64 ] && [ -r /proc/cpuinfo ] && ! grep -qw avx2 /proc/cpuinfo \
     && jq -e '.bun.assets["x64-baseline"]' "$pins" >/dev/null 2>&1; then key=x64-baseline; fi
  ver=$(jq -r --arg t "$tool" '.[$t].version // empty' "$pins")
  url=$(jq -r --arg t "$tool" --arg a "$key" '.[$t].assets[$a].url // empty' "$pins")
  sum=$(jq -r --arg t "$tool" --arg a "$key" '.[$t].assets[$a].sha256 // empty' "$pins")
  dir=$(jq -r --arg t "$tool" --arg a "$key" '.[$t].assets[$a].dir // empty' "$pins")
  [ -n "$ver" ] && [ -n "$url" ] && [ -n "$sum" ] && [ -n "$dir" ] || { fb_fail "$tool: no pin for $arch in $pins"; return 1; }
  local dest=$tc/$tool-$ver sub bins=() b
  case $tool in node) sub=bin; bins=(node npm npx) ;; bun) sub=; bins=(bun) ;; uv) sub=; bins=(uv uvx) ;; esac
  if [ ! -x "$dest/${sub:+$sub/}${bins[0]}" ]; then
    if [ "$dry" = 1 ]; then fb_plan "would install $tool $ver from $url (sha256 $sum) into $(fb_tilde "$tc"), linked in ~/.local/bin"; return 0; fi
    echo "    downloading $tool $ver: $url"
    mkdir -p "$tc" || return 1
    local tmp; tmp=$(mktemp -d "$tc/.dl.XXXXXX") || return 1
    local f=$tmp/archive
    if ! curl -fsSL --retry 2 -o "$f" "$url"; then fb_fail "$tool: download failed: $url"; rm -rf "${tmp:?}"; return 1; fi
    local got; got=$(fb_sha256 "$f")
    if [ "$got" != "$sum" ]; then fb_fail "$tool: sha256 mismatch for $url (want $sum, got $got); nothing installed"; rm -rf "${tmp:?}"; return 1; fi
    mkdir -p "$tmp/x"
    local how=unzip
    case $url in
      *.zip) unzip -q "$f" -d "$tmp/x" ;;
      *) how=$(fb_untar "$f" "$tmp/x" "$url") ;;
    esac || { fb_fail "$tool: could not unpack $url${how:+ ($how)}"; rm -rf "${tmp:?}"; return 1; }
    [ -d "$tmp/x/$dir" ] || { fb_fail "$tool: $url has no $dir/"; rm -rf "${tmp:?}"; return 1; }
    mv "$tmp/x/$dir" "$dest" || { rm -rf "${tmp:?}"; return 1; }
    rm -rf "${tmp:?}"
    fb_ok "$tool $ver: sha256 matches, unpacked with $how to $(fb_tilde "$dest")"
  elif [ "$dry" = 1 ]; then fb_ok "$tool $ver: $(fb_tilde "$dest")"; return 0
  fi
  mkdir -p "$lb"
  [ "$tool" != bun ] || bins+=(bunx)
  for b in "${bins[@]}"; do
    local target=$dest/${sub:+$sub/}$b
    [ "$b" != bunx ] || target=$dest/bun
    [ "$(readlink "$lb/$b" 2>/dev/null)" = "$target" ] || ln -sfn "$target" "$lb/$b"
  done
  fb_ok "$tool $ver: ~/.local/bin/${bins[*]}"
}

# python3 tarfile, for when GNU tar cannot extract (WSL 1: "Cannot open: Function not implemented"). Every member is
# checked first: no absolute or .. names, no link pointing out of the dir, only files, dirs and links; else exit 3.
FB_PY_UNTAR='import os, sys, tarfile
f, d = sys.argv[1], sys.argv[2]
root = os.path.realpath(d)
def inside(p):
    p = os.path.realpath(p)
    return p == root or p.startswith(root + os.sep)
with tarfile.open(f) as t:
    ms = t.getmembers()
    for m in ms:
        n = m.name
        bad = n.startswith("/") or ".." in n.split("/") or not inside(os.path.join(d, n))
        bad = bad or not (m.isfile() or m.isdir() or m.issym() or m.islnk())
        if m.issym():
            bad = bad or m.linkname.startswith("/") or not inside(os.path.join(d, os.path.dirname(n), m.linkname))
        if m.islnk():
            bad = bad or m.linkname.startswith("/") or not inside(os.path.join(d, m.linkname))
        if bad:
            sys.stderr.write("unsafe member %r in %s; nothing unpacked\n" % (n, f))
            sys.exit(3)
    kw = {"filter": "data"} if hasattr(tarfile, "data_filter") else {}
    t.extractall(d, members=ms, **kw)
    for m in ms:
        if m.isdir():
            os.chmod(os.path.join(d, m.name), (m.mode & 0o755) | 0o700)'

fb_untar() { # archive dir url: prints the extractor that worked (tar, else python3 tarfile); exit 1 when neither did
  local f=$1 d=$2 url=$3 flag=z err
  case $url in *.tar.xz) flag=J ;; esac
  if err=$(tar -x${flag}f "$f" -C "$d" 2>&1); then echo tar; return 0; fi
  err=$(printf '%s\n' "$err" | head -1)
  rm -rf "${d:?}"; mkdir -p "$d" || return 1
  if ! fb_which python3 >/dev/null; then echo "tar failed: $err; no python3 to fall back on"; return 1; fi
  python3 -I -c "$FB_PY_UNTAR" "$f" "$d" >&2 || { echo "tar failed: $err; python3 tarfile refused or failed"; return 1; }
  echo "python3 tarfile (tar failed: $err)"
}

fb_claude_native() { # dry: Claude Code from its own installer (into ~/.local/bin), unless one is on PATH (Linux, or a Mac whose Homebrew is another account's)
  local bin=${FLEET_CLAUDE_BIN:-claude} url=${FLEET_CLAUDE_INSTALL_URL:-https://claude.ai/install.sh}
  if fb_which "$bin" >/dev/null; then fb_ok "claude: $(fb_which "$bin")"; return 0; fi
  if [ "$dry" = 1 ]; then fb_plan "would run the Claude Code installer: curl -fsSL $url | bash (installs ~/.local/bin/claude)"; return 0; fi
  echo "    running the Claude Code installer: curl -fsSL $url | bash"
  local sc; sc=$(curl -fsSL "$url") || { fb_warn "could not download $url"; return 1; }
  printf '%s\n' "$sc" | bash 2>&1 | sed 's/^/        /'
  hash -r
  if fb_which "$bin" >/dev/null; then fb_ok "claude: $(fb_which "$bin")"; else fb_warn "the Claude Code installer ran but claude is not on PATH"; return 1; fi
}

# Run as a file or on stdin, and only define helpers when sourced.
if [ -z "${BASH_SOURCE[0]:-}" ] || [ "${BASH_SOURCE[0]}" = "$0" ]; then
  fleet_bootstrap "$@"
fi

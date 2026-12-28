#!/usr/bin/env bash
# opencode_plugins.sh: the two OpenCode plugins the kit pins, shared by install/opencode.sh and install/rules.sh refresh
# (issue #542). Source it after common.sh, do not run it.
URL=${FLEET_OC_GOAL_PLUGIN_URL:-https://github.com/sblattj/opencode-goal-pro-max-complete-plugin}
REF=${FLEET_OC_GOAL_PLUGIN_REF:-v1.6.0}
PLUGIN_DIR=${XDG_DATA_HOME:-$HOME/.local/share}/opencode-goal-pro-max-complete-plugin
C_URL=${FLEET_OC_COMPACT_PLUGIN_URL:-https://github.com/sblattj/opencode-compact-at-token-limit}
C_REF=${FLEET_OC_COMPACT_PLUGIN_REF:-v0.1.2}
OC_PLUGIN_KEPT=  # set when oc_plugin left an older clone in place
C_DIR=${XDG_DATA_HOME:-$HOME/.local/share}/opencode-compact-at-token-limit

# oc_plugin LABEL URL REF DIR: clone a plugin at REF into DIR, or reuse what is there
oc_plugin() {
  local label=$1 url=$2 ref=$3 dir=$4
  if [ -d "$dir/.git" ]; then
    # issue #801: a clone at an older pin moves to the new one (the goal plugin needs v1.6.0 on OpenCode v2), unless
    # someone changed files in it: those are left alone, with a warning
    local old; old=$(git -C "$dir" describe --tags --always 2>/dev/null || echo "unknown ref")
    if [ "$old" = "$ref" ]; then
      fc_say "unchanged: $label already cloned at $dir ($old)"
    elif [ -n "$(git -C "$dir" status --porcelain 2>/dev/null)" ]; then
      fc_warn "$label at $dir has local changes, so it stays at $old (wanted $ref); commit or drop them and run this again"
      OC_PLUGIN_KEPT=1
    elif [ "$FC_DRY" = 1 ]; then
      fc_say "would run: git -C $dir fetch --depth 1 origin tag $ref && git -C $dir checkout $ref (now $old)"
    else
      # issue #542: a commit of your own that no branch or tag holds gets a branch before the clone moves
      if [ -z "$(git -C "$dir" for-each-ref --contains HEAD 2>/dev/null)" ]; then
        git -C "$dir" branch "fleet-kept-$FC_RUN_ID" || fc_die "could not keep your commit in $dir on a branch"
        fc_say "kept: your commit in $dir is on the branch fleet-kept-$FC_RUN_ID"
      fi
      git -C "$dir" fetch --depth 1 origin tag "$ref" && git -C "$dir" -c advice.detachedHead=false checkout --quiet "$ref" \
        || fc_die "could not move $label at $dir from $old to $ref"
      fc_say "updated: $label $old -> $ref"
    fi
  elif [ -f "$dir/package.json" ]; then
    # installed by the plugin's own installer (no .git): use it as is, never clone over it
    fc_say "unchanged: $label already installed at $dir (not a git clone; wanted $ref)"
  elif [ -d "$dir" ] && [ -n "$(ls -A "$dir" 2>/dev/null)" ]; then
    fc_die "$dir exists, is not empty and holds no plugin; move it aside or set XDG_DATA_HOME"
  elif [ "$FC_DRY" = 1 ]; then
    fc_say "would run: git clone --depth 1 --branch $ref $url $dir"
  else
    fc_need git
    mkdir -p "$(dirname "$dir")"
    git clone --depth 1 --branch "$ref" "$url" "$dir"
    fc_say "cloned: $label $ref -> $dir"
  fi
}

# The goal plugin's /goal command (#801): on OpenCode v1 the server knows /goal only from this config entry, so without
# it a command call for goal fails (500) and a lane's goal can't be armed over the session command API (#794). The
# plugin's own installer writes the same entry; a kit-only box had none. OpenCode v2 reads /goal through the plugin
# and runs the same with or without it. One the user already has is kept as it is.
oc_goal_cmd='.command.goal = (.command.goal // {description: "Set a session-scoped goal and auto-continue until complete.", template: "$ARGUMENTS", agent: "build"})'

# oc_plugin_refresh LABEL URL REF DIR: issue #542, for a refresh. Move the installer's own clone from an older release to
# the pin. A clone on anything but a release tag (your own commit, a branch), one newer than the pin and one that is not a
# git clone are left alone; a clone with changed files stays too, and returns 1, as does a failed or slow download.
oc_plugin_refresh() {
  local label=$1 ref=$3 dir=$4 at
  [ -d "$dir/.git" ] || return 0
  at=$(git -C "$dir" describe --tags --exact-match 2>/dev/null) || at=
  if [ "$at" = "$ref" ]; then fc_say "unchanged: $label at $dir ($at)"; return 0; fi
  if ! python3 -c 'import re,sys
a,b=[re.fullmatch(r"v(\d+)\.(\d+)\.(\d+)",x) for x in sys.argv[1:]]
sys.exit(not (a and b and tuple(map(int,a.groups())) < tuple(map(int,b.groups()))))' "$at" "$ref"; then
    fc_say "note: $label at $dir is not on an older release (${at:-no release tag}, the kit pins $ref); left alone"; return 0
  fi
  if [ -n "$(git -C "$dir" status --porcelain 2>/dev/null)" ]; then
    fc_warn "$label at $dir has local changes, so it stays at $at (the kit pins $ref); commit or drop them first"; return 1
  fi
  if [ "$FC_DRY" = 1 ]; then fc_say "would update: $label $at -> $ref ($dir)"; return 0; fi
  # macOS has no timeout(1); a commit already here needs no network
  if ! git -C "$dir" rev-parse -q --verify "refs/tags/$ref" >/dev/null \
    && ! GIT_TERMINAL_PROMPT=0 perl -e 'alarm shift; exec @ARGV or exit 127' "${FLEET_UPDATE_TIMEOUT:-20}" \
      git -C "$dir" fetch -q --depth 1 origin tag "$ref" </dev/null; then
    fc_warn "could not download $label $ref (offline?); it stays at $at"; return 1
  fi
  git -C "$dir" -c advice.detachedHead=false checkout --quiet "$ref" || { fc_warn "could not move $label at $dir to $ref"; return 1; }
  fc_say "updated: $label $at -> $ref"
}

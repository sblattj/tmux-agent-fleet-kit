# Shared setup of the test_roles*.sh files: scratch state, a private tmux server, the cleanup trap and the
# helpers every part uses. Sourced, never run on its own; the parts run side by side.
# Tests for per-role launches. Private tmux server, temp state, stub CLIs. Exit 1 on any FAIL.
set -u
. "$(dirname "$0")/scrub_secret_env.sh"  # issue #321: no secret-shaped caller vars, umask 077
HERE=$(cd "$(dirname "$0")" && pwd -P)
ROOT=$(cd "$HERE/.." && pwd -P)
FLEET=$ROOT/bin/fleet
T=$(mktemp -d "${TMPDIR:-/tmp}/rolestest.XXXXXX")
. "$(dirname "$0")/no_host_tick.sh"
. "$(dirname "$0")/lane_pane.sh"
no_host_tick "$T"  # issue #383: fleet tick never reads the host's browser or home
export FLEET_TMUX_SOCKET=rolestest-$$
export FLEET_TMUX_SESSION=rolesess
export FLEET_STATE=$T/state
unset FLEET_PROBE_ALLOW_UNVERIFIED  # test-only override for test_probe_live.sh; never inherited here
export FLEET_CLAUDE_BIN=$HERE/stubs/claude
export FLEET_CODEX_BIN=$HERE/stubs/codex
export FLEET_OPENCODE_BIN=$HERE/stubs/opencode
export FLEET_OC_COMPACT_PLUGIN_DIR=${FLEET_OC_COMPACT_PLUGIN_DIR:-$HERE/stubs/opencode-compact-plugin}  # #742: alone, no compact plugin refuses an opencode launch (#704)
export FLEET_DIR=$T
export FLEET_CONFIG_DIR=$T/config  # issue #103: never the host's rules.env (a host in lanes scope changed every role-file check)
unset FLEET_RULES_SCOPE
export FLEET_NO_DESKS=1  # issue #9: lanes here launch into a scratch fleet with no desks on purpose; desks tests opt back in
unset FLEET_ROLE
# issue #290: `fleet tick` backfills the PR ledger from Claude transcripts and reads Chrome's tab list. Point both at
# this run's temp dir, never the host's ~/.claude/projects (a ~2 s scan per tick) or its live browser on 9222
export FLEET_CLAUDE_PROJECTS=$T/claude-projects FLEET_CDP_URL=http://127.0.0.1:1 CDP_ARTIFACT_DIR=$T/cdp
mkdir -p "$FLEET_STATE" "$FLEET_CLAUDE_PROJECTS"
. "$(dirname "$0")/reap_run_procs.sh"  # issue #110: reap lane wrappers and stub CLIs that outlive the tmux server
cleanup() {
  local rc=$?
  # #305: every socket this file can start (the sections' own kill-servers run earlier); a refused kill fails the test
  kill_own_tmux "$FLEET_TMUX_SOCKET" park-$$ tick-$$ desks-$$ byhand-$$ upauth-$$ upbrowse-$$ slots-$$ nodesks-$$ dry-$$ beside-$$ || rc=1
  reap_run_procs "$T"; rm -rf "$T"
  exit "$rc"
}
trap cleanup EXIT
# #913: a TERM, HUP or INT ends the run through cleanup, with the signal's exit status
trap 'exit 143' TERM; trap 'exit 129' HUP; trap 'exit 130' INT

FAILS=0
t() { local label=$1; shift
  if "$@" >/dev/null 2>&1; then echo "PASS $label"; else echo "FAIL $label"; FAILS=$((FAILS+1)); return 1; fi; }
has() { printf '%s' "$1" | grep -qF -- "$2"; }
hasnot() { ! printf '%s' "$1" | grep -qF -- "$2"; }
until_ok() { # secs cmd... -> polls cmd every 0.1 s until it succeeds or secs run out; the check after it decides
  local i n=$(( $1 * 10 )); shift
  for (( i = 0; i < n; i++ )); do "$@" >/dev/null 2>&1 && return 0; sleep 0.1; done; return 1; }

printf '%s\n' 'Do the thing.' > "$T/prompt.txt"

ROLES="route decide watch learn auth browse listen outbox inbox worker"
OLD_ROLES="orchestrator desk listener"  # retired with the pre-desks sessions: no files, refused at launch in every mode
dry() { "$FLEET" launch --dry-run "$@" 2>&1; }
# ---- claude.json + guard.json (issue #88): the role fences live in roles/<role>.guard.json, enforced by the
# deny-only PreToolUse hook lib/fleet_role_guard.py. The --settings file keeps only rules that match no Bash, Edit
# or Read tool, because any such deny/ask rule turns off Claude's dangerous-rm waiver (the lane then stops on the
# rm safety prompt). The guard lists are the old --settings lists minus AskUserQuestion.
want_orch='["Edit","Write","NotebookEdit","Bash(git commit:*)","Bash(git push:*)","AskUserQuestion"]'
want_desk='["Edit","Write","NotebookEdit","Bash(fleet launch:*)","Bash(tafk launch:*)","Bash(fleet park:*)","Bash(tafk park:*)","Bash(fleet stop:*)","Bash(tafk stop:*)","Bash(fleet reopen:*)","Bash(fleet restore:*)","Bash(fleet prepare-restart:*)","Bash(fleet restart:*)","Bash(tafk reopen:*)","Bash(tafk restore:*)","Bash(tafk prepare-restart:*)","Bash(tafk restart:*)","Bash(git commit:*)","Bash(git push:*)","AskUserQuestion"]'
want_work='["Bash(fleet launch:*)","Bash(tafk launch:*)","Bash(fleet park:*)","Bash(tafk park:*)","Bash(fleet stop:*)","Bash(tafk stop:*)","Bash(fleet reopen:*)","Bash(fleet restore:*)","Bash(fleet prepare-restart:*)","Bash(fleet restart:*)","Bash(tafk reopen:*)","Bash(tafk restore:*)","Bash(tafk prepare-restart:*)","Bash(tafk restart:*)","AskUserQuestion"]'
G="$ROOT/lib/fleet_role_guard.py"

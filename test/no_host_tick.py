"""no_host_tick: the environment for a test that runs `fleet tick` (issue #383). Shell twin: no_host_tick.sh.

`fleet tick` reads more than FLEET_STATE: the browser's tabs (FLEET_CDP_URL, else cdp-toolkit's settings, else port
9222), cdp-toolkit's lease files, the transcripts under ~/.claude/projects (PR ledger), ~/.claude/sessions, the other
CLIs' homes, roles.toml and ach's run records. This points HOME and the browser at the test's own dir and drops every
variable that would lead back to the host. Call it first, then set what the test needs.
On a 1.x kit a tick also starts the timer jobs (fleet_schedule.py), which outlive the test: FLEET_SCHEDULE_SPAWN=0.
A resume or restore waits up to 30 s per wave while the host's load is high: FLEET_RESUME_LOAD_WAIT=0 (issue #1095; the
wait has its own test, test_overload_has_deadline in test_fleet_pause.py).
"""
import os

# each of these beats HOME or the dead browser port below
DROP = ("AGENTIC_CODING_HARNESS_STATE_DIR", "CDP_BASE", "CDP_ENDPOINTS", "CDP_ENDPOINTS_FILE", "CLAUDE_CONFIG_DIR",
        "CODEX_HOME", "FLEET_AGY_HOME", "FLEET_AUTH_SSO_CACHE", "FLEET_CLAUDE_HOME", "FLEET_CLAUDE_JSON",
        "FLEET_CLAUDE_PROJECTS",
        "FLEET_CONFIG_DIR", "FLEET_INBOX_CONFIG", "KIRO_HOME", "XDG_CACHE_HOME", "XDG_CONFIG_HOME", "XDG_DATA_HOME",
        "XDG_STATE_HOME")


def no_host_tick(env, root):
    """Change env (a dict) so a tick reads only root, a dir the test owns and removes. Returns env."""
    for k in DROP:
        env.pop(k, None)
    home = os.path.join(root, "nohost-home")
    os.makedirs(home, exist_ok=True)
    env.update(HOME=home, FLEET_CDP_URL="http://127.0.0.1:1", CDP_ARTIFACT_DIR=os.path.join(root, "nohost-cdp"),
               FLEET_ROLES_FILE=os.path.join(root, "nohost-roles.toml"),  # never written
               FLEET_SCHEDULE_SPAWN="0", FLEET_RESUME_LOAD_WAIT="0")
    return env

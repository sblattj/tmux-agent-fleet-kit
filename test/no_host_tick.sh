# no_host_tick.sh: source it in a test that runs `fleet tick`, then call `no_host_tick "$T"` right after making the temp
# dir T and before the test's own exports (issue #383). It points HOME and the browser at T and drops every variable that
# would lead tick back to the host's browser, transcripts, sessions, roles.toml or run records. Why and what: the
# docstring of its Python twin, no_host_tick.py; test_no_host_tick.py checks that the two do the same.
no_host_tick() {
  unset AGENTIC_CODING_HARNESS_STATE_DIR CDP_BASE CDP_ENDPOINTS CDP_ENDPOINTS_FILE CLAUDE_CONFIG_DIR \
    CODEX_HOME FLEET_AGY_HOME FLEET_AUTH_SSO_CACHE FLEET_CLAUDE_HOME FLEET_CLAUDE_JSON FLEET_CLAUDE_PROJECTS \
    FLEET_CONFIG_DIR FLEET_INBOX_CONFIG KIRO_HOME XDG_CACHE_HOME XDG_CONFIG_HOME XDG_DATA_HOME XDG_STATE_HOME
  export HOME=$1/nohost-home FLEET_CDP_URL=http://127.0.0.1:1 CDP_ARTIFACT_DIR=$1/nohost-cdp
  export FLEET_ROLES_FILE=$1/nohost-roles.toml  # never written
  export FLEET_SCHEDULE_SPAWN=0  # a 1.x tick starts the timer jobs, which outlive the test
  export FLEET_RESUME_LOAD_WAIT=0  # each wave of a resume or restore waits up to 30 s for the HOST's load to drop (#1095)
  mkdir -p "$HOME"
}

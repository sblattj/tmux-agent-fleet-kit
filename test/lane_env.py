"""The one list of variables that tie a process to a live fleet lane (issue #720), for tests that copy their own
environment instead of building it: a test run straight from a lane (not through run_all.py, which drops every FLEET_*)
must not hand them to the kit code it starts. FLEET_TMUX_SOCKET_PATH is the live fleet's socket path (#680), so a pane
that inherited it once aimed tmux calls at the live server.

  from lane_env import LANE_ENV, without_lane
  env = without_lane(os.environ, "FLEET_BIN")   # a copy, minus LANE_ENV and the extra names
"""

LANE_ENV = ("FLEET_ROLE", "FLEET_NAME", "TMUX", "TMUX_PANE", "FLEET_TMUX_SOCKET_PATH", "FLEET_LANE_TMUX_DIR",
            "FLEET_LANE_TMUX_TMPDIR", "FLEET_TMUX_SOCKET_LEGACY")


def without_lane(env, *more):
    """A copy of env without LANE_ENV and the names in more."""
    drop = set(LANE_ENV) | set(more)
    return {k: v for k, v in env.items() if k not in drop}

"""The one list of variables that tie a process to a live fleet lane (issue #720), for tests that copy their own
environment instead of building it: a test run straight from a lane (not through run_all.py, which drops every FLEET_*)
must not hand them to the kit code it starts. FLEET_TMUX_SOCKET_PATH is the live fleet's socket path (#680), so a pane
that inherited it once aimed tmux calls at the live server.

  from lane_env import LANE_ENV, without_lane
  env = without_lane(os.environ, "FLEET_BIN")   # a copy, minus LANE_ENV and the extra names

Dropping them doesn't hide the lane from `fleet outbox`, which reads the process tree above it (#165), and a lane reads no
other lane's draft (#999). A test that plays the human with bare `fleet` calls starts with run_as_person(); a shell test
does what outbox_common.sh does.
"""
import os
from pathlib import Path
import re
import sys

HERE = Path(__file__).resolve().parent

LANE_ENV = ("FLEET_ROLE", "FLEET_NAME", "TMUX", "TMUX_PANE", "FLEET_TMUX_SOCKET_PATH", "FLEET_LANE_TMUX_DIR",
            "FLEET_LANE_TMUX_TMPDIR", "FLEET_TMUX_SOCKET_LEGACY")


def without_lane(env, *more):
    """A copy of env without LANE_ENV and the names in more."""
    drop = set(LANE_ENV) | set(more)
    return {k: v for k, v in env.items() if k not in drop}


def under_lane():
    """A process above this one was launched as a lane, whatever this process's own env says."""
    sys.path.insert(0, str(HERE.parent / "lib"))
    try:
        import fleet_outbox
        return bool(fleet_outbox._env_roles(fleet_outbox._chain(os.getpid(), fleet_outbox._proc_table())))
    finally:
        sys.path.remove(str(HERE.parent / "lib"))


def without_note(text):
    """An answer line without the note it gets when the test run has no terminal above it; test_answers_signed_human.py checks it."""
    return text.replace("] (given without a terminal) ", "] ", 1).replace("; given without a terminal) ", ") ", 1)


def run_as_person():
    """Start this test run (`python3 test_x.py` or `python3 -m unittest`, by path or dotted id) again with no lane above it
    (fleet_as.py), if a lane started it. Does nothing in CI, nor in a `python3 -c` that imports a test module."""
    argv = getattr(sys, "orig_argv", [])[1:]  # python 3.10 and later
    if (os.environ.get("FLEET_TEST_AS_PERSON") or "-c" in argv
            or not any(re.search(r"(^|[/.])test_", x) for x in argv) or not under_lane()):
        return
    sys.stdout.flush()
    os.execve(sys.executable, [sys.executable, str(HERE / "fleet_as.py"), "human", "--", sys.executable, *argv],
              dict(without_lane(os.environ), FLEET_TEST_AS_PERSON="1"))


if __name__ == "__main__":
    sys.exit(0 if under_lane() else 1)

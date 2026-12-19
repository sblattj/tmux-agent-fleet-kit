"""The kit's test package."""
import os

# issue #974: a test run as `python3 -m unittest test.NAME` under `git bisect run` or a git hook inherits GIT_DIR, so a
# fixture `git init` in a scratch dir would reinitialize the calling repo (as bare, from a worktree). Same list as
# run_all.GIT_REPO_VARS (`git rev-parse --local-env-vars`).
for _k in ("GIT_ALTERNATE_OBJECT_DIRECTORIES", "GIT_CONFIG", "GIT_CONFIG_PARAMETERS", "GIT_CONFIG_COUNT",
           "GIT_OBJECT_DIRECTORY", "GIT_DIR", "GIT_WORK_TREE", "GIT_IMPLICIT_WORK_TREE", "GIT_GRAFT_FILE",
           "GIT_INDEX_FILE", "GIT_NO_REPLACE_OBJECTS", "GIT_REPLACE_REF_BASE", "GIT_PREFIX", "GIT_SHALLOW_FILE",
           "GIT_COMMON_DIR"):
    os.environ.pop(_k, None)

"""Import first in a test file that calls human-only verbs or reads FLEET_*: it gives a direct run, from a fleet lane too,
the environment test/run_all.py gives every file (its clean_env), so FLEET_NAME and the rest of the lane are gone."""
import os

import run_all

_env = run_all.clean_env()
for _k in [k for k in os.environ if k not in _env]:
    del os.environ[_k]
os.environ.update(_env)

#!/usr/bin/env python3
"""fleet acp attach|handoff: the headed-mode verbs (issue #297 mirror attach, issue #298 native TUI handoff).

    fleet acp attach NAME [--here] [--focus] [--from LABEL] [--replay N]   lib/fleet_acp_attach.py
    fleet acp handoff NAME ...                                             lib/fleet_acp_handoff.py

Every other `fleet acp NAME VERB` goes straight to lib/fleet_acp_host.py ctl (bin/fleet routes it).
"""
import importlib
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import fleet_state_guard  # noqa: E402,F401  only the installed kit uses the real records
VERBS = {"attach": "fleet_acp_attach", "handoff": "fleet_acp_handoff"}


def main(argv):
    if not argv or argv[0] not in VERBS:
        sys.exit(__doc__)
    mod = VERBS[argv[0]]
    if not os.path.exists(os.path.join(os.path.dirname(os.path.abspath(__file__)), mod + ".py")):
        sys.exit("FAIL fleet acp %s is not built in this checkout (lib/%s.py)" % (argv[0], mod))
    return importlib.import_module(mod).main(argv)


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]) or 0)

#!/usr/bin/env python3
"""Start the fleet MCP server (lib/fleet_mesh.py) from Python's saved bytecode (issue #1183).

  fleet_mesh_serve.py serve [--kiro]    the same server and arguments as `fleet_mesh.py serve`

Python saves bytecode only for a file that is imported. Run as a script, fleet_mesh.py is compiled in full on every start,
and what the compiler used stays in the server's memory. So this file stays small and imports it. `fleet_mesh.py serve`
still works: it hands over to this file.
"""
import os
import sys

sys.path += {os.path.dirname(os.path.realpath(__file__))}.difference(sys.path)  # PYTHONSAFEPATH leaves it out
import fleet_state_guard  # noqa: E402,F401  only the installed kit uses the real records
import fleet_mesh  # noqa: E402

if __name__ == "__main__":
    sys.exit(fleet_mesh.main(sys.argv))

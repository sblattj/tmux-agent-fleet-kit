#!/usr/bin/env python3
"""The one lane-name rule (issue #737): `fleet launch`, a call's `source`, `--reply-to`, the UI API's /lanes/NAME
routes and its tell body all check names here, so every one of them takes every lane the launcher starts.

A lane name is `[A-Za-z0-9._-]`, 1 to MAX_LANE characters, and not only dots (`.` and `..` are path steps: the name
becomes a file name under $FLEET_STATE). A relayed sender is `NAME@FLEET`, FLEET the relay's fleet-name rule.

usage: fleet_names.py lane NAME   exit 0 when NAME is a lane name the launcher takes, 3 when it is reserved, else 1 (prints nothing)
"""
import re
import sys
import os
sys.path += {os.path.dirname(os.path.realpath(__file__))}.difference(sys.path)  # this file may be loaded on its own
import fleet_state_guard  # noqa: E402,F401  only the installed kit uses the real records

# The one real limit: a lane's files are single path components holding the name plus a kit prefix or suffix
# (inbox/NAME.jsonl, NAME.goal.json, seen-NAME.jsonl ...), and a component is at most 255 bytes (NAME_MAX). 200 leaves
# 55 for the affix. Unix sockets need no cap of their own: fleet_acp_host links a long NAME.sock path to a short one.
MAX_LANE = 200

# Embeddable (no anchors), so the UI API can put it inside a route: at least one character that is not a dot.
LANE_NAME_RX = r"(?=[A-Za-z0-9._-]*[A-Za-z0-9_-])[A-Za-z0-9._-]{1,%d}" % MAX_LANE
LANE_NAME = re.compile(LANE_NAME_RX)
FLEET_NAME = re.compile(r"[a-z0-9][a-z0-9-]{0,31}")  # a peer fleet's name, as lib/fleet_relay_server.py NAME


RESERVED = frozenset(("human", "plain-shell", "unnamed"))  # senders that are no lane (#1045), in any case


def is_lane_name(s):
    """True for a name `fleet launch` accepts."""
    return isinstance(s, str) and LANE_NAME.fullmatch(s) is not None


def is_source(s):
    """True for a call's `source`: a lane name (probe, listen, watch and human are lane-shaped too), NAME@FLEET, or
    NAME@FLEET:RELAY for a fleet on a further relay (#888)."""
    if not isinstance(s, str):
        return False
    name, at, fleet = s.partition("@")
    fleet, colon, relay = fleet.partition(":")
    return is_lane_name(name) and (not at or FLEET_NAME.fullmatch(fleet) is not None) \
        and (not colon or FLEET_NAME.fullmatch(relay) is not None)


def main(argv):
    if len(argv) != 3 or argv[1] != "lane":
        sys.stderr.write(__doc__.split("usage: ", 1)[1])
        return 2
    return 1 if not is_lane_name(argv[2]) else 3 if argv[2].lower() in RESERVED else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))

#!/usr/bin/env python3
"""The 200000-token compaction cap for per-launch env values (issue #700, Q996).

No kit-launched lane's context grows past COMPACT_CAP: roles.toml values are capped by lib/fleet_roles.py, each CLI's
own config by its helper, and this caps the compaction env a lane gets from `fleet launch --env`, the stored launch
env of a reopen, or FLEET_PRELAUNCH_HOOK, which beat the kit's own export:

  CLAUDE_CODE_AUTO_COMPACT_WINDOW   a window; Claude compacts CLAUDE_AUTOCOMPACT_BUFFER (33000) under it, so the
                                    window is capped at 200000 + 33000
  AGY_CLI_AUTO_COMPACT_OVERRIDE     a token count, a K or M shorthand (800K, 0.5M) or a percent of the model window
                                    (80%). A count above 200000 becomes 200000. A percent can't be checked without
                                    the model's window, so it is replaced by the kit's agy threshold.

  fleet_compact_cap.py env KEY VALUE [--agy-default N]
      prints the value the lane gets (VALUE itself when it is under the cap or KEY is another variable); a lowered
      value prints a `fleet compact:` warning on stderr (the launch log). Exit 0.
"""
import os
import re
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
from fleet_roles import CLAUDE_AUTOCOMPACT_BUFFER, COMPACT_CAP  # noqa: E402

CLAUDE_KEY = "CLAUDE_CODE_AUTO_COMPACT_WINDOW"
AGY_KEY = "AGY_CLI_AUTO_COMPACT_OVERRIDE"
_AGY = re.compile(r"^\s*([0-9]+(?:\.[0-9]+)?)\s*([kKmM]?)\s*$")


def warn(msg):
    sys.stderr.write("fleet compact: %s\n" % msg)


def agy_tokens(v):
    """Tokens for an agy count or K/M shorthand, None for a percent or anything else."""
    m = _AGY.match(v)
    if not m:
        return None
    mult = {"": 1, "k": 1000, "m": 1000000}[m.group(2).lower()]
    return int(float(m.group(1)) * mult)


def cap(key, value, agy_default=None):
    if key == CLAUDE_KEY:
        top = COMPACT_CAP + CLAUDE_AUTOCOMPACT_BUFFER
        if value.strip().isdigit() and int(value) > top:
            warn("WARNING: %s=%s compacts above the %d cap; this lane gets %d (#700)" % (key, value, COMPACT_CAP, top))
            return str(top)
        return value
    if key == AGY_KEY:
        n = agy_tokens(value)
        if n is not None and n <= COMPACT_CAP:
            return value
        if not agy_default:
            import fleet_agy_compact
            agy_default = fleet_agy_compact.threshold()
        new = agy_default
        if n is None:
            new = min(int(new), COMPACT_CAP)
            warn("WARNING: %s=%s is not a token count the kit can check against the %d cap; this lane gets %d (#700)"
                 % (key, value, COMPACT_CAP, new))
            return str(new)
        warn("WARNING: %s=%s is above the %d cap; this lane gets %d (#700)" % (key, value, COMPACT_CAP, COMPACT_CAP))
        return str(COMPACT_CAP)
    return value


def main(argv):
    a = argv[1:]
    agy_default = None
    if "--agy-default" in a:
        i = a.index("--agy-default")
        agy_default = a[i + 1] if i + 1 < len(a) else None
        del a[i:i + 2]
    if len(a) != 3 or a[0] != "env":
        sys.stderr.write(__doc__)
        return 2
    print(cap(a[1], a[2], agy_default))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))

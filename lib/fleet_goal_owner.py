"""Issue #386: whose goal file is it? `fleet-goal wait` and the goal re-arm (fleet_mesh) both ask here, so a session that
only looked at another lane's goal never gets that /goal typed into it. Stdlib only, no fleet_mesh import, reads only.

not_owner(name, goal, roster, state) -> why `name` may not wait on or be re-armed with `goal`, or None when it may:
  1. a standing desk (by its name or its roster role) owns no goal;
  2. a pr-loop goal belongs to the lane its loop's registry row names;
  3. a lane whose roster goalFile is this file owns it, also when another row names it (a successor under a new name);
  4. a lane whose roster goalFile is another file does not;
  5. a lane with no goalFile does, unless another row's goalFile is this file.
The goal file's own `owner` field is not used: it records who created the file (often ROUTE)."""
import json
import os

from fleet_roles import DESKS, ROLES

DESK_ROLES = tuple(r for r in ROLES if r != "worker")
RETIRED = ("DECISIONS", "ORCHESTRATOR")  # fleet_mesh.RETIRED_DESKS: desks from before the rename


def same_file(a, b):
    """/tmp and /private/tmp, or a symlink, are one goal."""
    return bool(a and b) and os.path.realpath(os.path.expanduser(a)) == os.path.realpath(os.path.expanduser(b))


def _read(path):
    try:
        with open(path) as f:
            d = json.load(f)
        return d if isinstance(d, dict) else {}
    except (OSError, ValueError):
        return {}


def is_desk(name, entry=None):
    names = DESKS + RETIRED + (os.environ.get("FLEET_ROUTE"), os.environ.get("FLEET_DECIDE"))
    return name in names or (entry or {}).get("role") in DESK_ROLES


def loop_lane(goal, state):
    """The lane the registry names for this goal's pr-loop, or None."""
    pl = _read(os.path.expanduser(goal)).get("prLoop")
    key = pl.get("key") if isinstance(pl, dict) else None
    loops = _read(os.path.join(state, "pr-loops.json")).get("loops") if key else None
    row = loops.get(key) if isinstance(loops, dict) else None
    return row.get("lane") if isinstance(row, dict) else None


def not_owner(name, goal, roster, state):
    rows = dict((n, e) for n, e in (roster or {}).items() if isinstance(e, dict))
    me = rows.get(name) or {}
    if is_desk(name, me):
        return "%s is a standing desk, and a desk never holds a goal" % name
    if loop_lane(goal, state) == name or same_file(me.get("goalFile"), goal):
        return None
    others = sorted(n for n, e in rows.items() if n != name and same_file(e.get("goalFile"), goal))
    if others:
        return "this goal belongs to %s, not %s" % (" and ".join(others), name)
    if me.get("goalFile"):
        return "this is not the goal of %s (its goal file is %s)" % (name, me["goalFile"])
    return None


def read_roster(state):
    return _read(os.path.join(state, "roster.json"))

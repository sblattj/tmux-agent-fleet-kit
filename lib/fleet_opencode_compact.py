"""Q844: the token count an OpenCode lane or desk the kit launches compacts at, wired per launch.

OpenCode v1 has no absolute compaction setting: its own check (packages/opencode/src/session/overflow.ts, isOverflow
and usable, v1.19.0) compacts at the model's window minus an output reserve, and never when the model reports
limit.context 0. So the kit uses the compact plugin install/opencode.sh clones at a pinned tag
(sblattj/opencode-compact-at-token-limit, default ${XDG_DATA_HOME:-~/.local/share}/opencode-compact-at-token-limit)
and puts `[file://<that dir>, {"limit": N}]` in the lane's OPENCODE_CONFIG_CONTENT. That config merges last, and
OpenCode dedupes plugins on the exact file URL with the last source winning (src/config/plugin.ts,
deduplicatePluginOrigins), so the launch entry replaces the install's global entry and its limit. Nothing is written
to the user's OpenCode config.

  python3 fleet_opencode_compact.py threshold      the threshold for --cli opencode (one integer)
  python3 fleet_opencode_compact.py plugin-dir     the compact plugin dir (exit 1 and a reason when it is missing)
  python3 fleet_opencode_compact.py merge          OPENCODE_CONFIG_CONTENT JSON on stdin -> the same with the plugin
                                                   entry on stdout. A missing plugin prints one `refused:` line on
                                                   stderr naming the fix and exits 3: without it nothing caps the
                                                   lane at 200000 tokens, so fleet launch refuses it (#704). Input
                                                   that is not a JSON object exits 2. A `limit` the input already
                                                   gives the kit's plugin entry is kept when it is lower (a user's
                                                   --env OPENCODE_CONFIG_CONTENT may only lower it). The lane
                                                   guard's plugin goes in after it (lib/fleet_lane_checks.py, #1127).

Threshold rule (Q844, Q996): the effective threshold is capped at CAP (200000 tokens) and a user's own setting may
only go lower, never above. The kit value is roles.toml [compact.opencode] threshold, else [compact] threshold, else
KIT_DEFAULT (175000); `fleet roles get compact threshold --cli opencode` (lib/fleet_roles.py) is the one reader and
already caps it; when it gives no answer the kit default applies. The user's limit is the `limit` option of the
plugin entry with the kit's file URL in the user's global opencode.json (the file install/opencode.sh writes:
${FLEET_OC_CONFIG_DIR:-${XDG_CONFIG_HOME:-~/.config}/opencode}/opencode.json). It counts only when it is a positive
number (or 150k / 1.5m text) below the kit value; 0 (no forced compaction), a missing or unparsable file, or a
higher value is ignored. The user's file is only read, never written. `threshold` prints the effective number.
`merge --desk-limit N` (issue #1230, lib/fleet_compact_desk.py): a standing desk's own limit takes the kit value's place and
may be above CAP; the user's own limits still lower it, other than a number the installer
wrote there (INSTALLED).
Env: FLEET_OC_COMPACT_PLUGIN_DIR overrides the plugin dir (tests, a non-default install).
"""
import json
import os
import re
import subprocess
import sys
sys.path += {os.path.dirname(os.path.realpath(__file__))}.difference(sys.path)  # this file may be loaded on its own
import fleet_state_guard  # noqa: E402,F401  only the installed kit uses the real records

import fleet_lane_checks

HERE = os.path.dirname(os.path.abspath(__file__))
CLI = "opencode"
KIT_DEFAULT = 175000
CAP = 200000
PLUGIN = "opencode-compact-at-token-limit"


def _from_fleet_roles():
    """The value `fleet roles get compact threshold --cli opencode` prints, or None when it does not know it."""
    try:
        r = subprocess.run([sys.executable, os.path.join(HERE, "fleet_roles.py"), "get", "compact", "threshold",
                            "--cli", CLI], capture_output=True, text=True, timeout=20)
    except (OSError, subprocess.SubprocessError):
        return None
    if r.stderr:  # the shared reader's warning (a bad roles.toml) reaches the launch log
        sys.stderr.write(r.stderr)
    out = r.stdout.strip()
    if r.returncode == 0 and re.fullmatch(r"[0-9]+", out):
        return int(out)
    return None


def _parse_limit(v):
    """A positive token count from a JSON number or the plugin's own text grammar (150000, 150k, 1.5m), else None."""
    if isinstance(v, bool):
        return None
    if isinstance(v, (int, float)):
        n = v
    elif isinstance(v, str) and re.fullmatch(r"[0-9]+(\.[0-9]+)?[kKmM]?", v.strip()):
        t = v.strip()
        mult = {"k": 1000, "m": 1000000}.get(t[-1].lower(), 1)
        n = float(t[:-1] if t[-1].isalpha() else t) * mult
    else:
        return None
    return int(n) if n >= 1 else None


def user_config_path():
    d = os.environ.get("FLEET_OC_CONFIG_DIR")
    if not d:
        base = os.environ.get("XDG_CONFIG_HOME") or os.path.join(os.path.expanduser("~"), ".config")
        d = os.path.join(base, "opencode")
    return os.path.join(d, "opencode.json")


INSTALLED = (KIT_DEFAULT, 200000)  # what install/opencode.sh writes as the plugin's limit: now, and up to v1.0.14


def user_limit(ref):
    """(limit, file) of the user's own plugin entry for ref in their global opencode.json, or (None, file)."""
    path = user_config_path()
    try:
        with open(path) as f:
            plugins = json.load(f).get("plugin")
    except (OSError, ValueError, AttributeError):
        return None, path
    if not isinstance(plugins, list):
        return None, path
    for p in plugins:
        if isinstance(p, list) and p and p[0] == ref and len(p) > 1 and isinstance(p[1], dict):
            return _parse_limit(p[1].get("limit")), path
    return None, path


def threshold(ref=None, desk=None):
    v = desk or _from_fleet_roles()
    v = KIT_DEFAULT if v is None else v
    cap = desk or CAP
    v = min(v, cap)
    if ref is None:
        d, want = plugin_dir()
        ref = "file://" + (d or want)
    u, path = user_limit(ref)
    if desk and u in INSTALLED:
        u = None  # issue #1230: install/opencode.sh wrote that number, not the person
    if u is not None and u < v:
        sys.stderr.write("note: using the opencode compact limit %d from %s (lower than the kit's %d)\n" % (u, path, v))
        v = u
    return min(v, cap)


def plugin_dir():
    d = os.environ.get("FLEET_OC_COMPACT_PLUGIN_DIR")
    if not d:
        base = os.environ.get("XDG_DATA_HOME") or os.path.join(os.path.expanduser("~"), ".local", "share")
        d = os.path.join(base, PLUGIN)
    if not os.path.isfile(os.path.join(d, "package.json")):
        return None, d
    return d, d


def merge(occ, limit, d, cap=CAP):
    ref = "file://" + d
    plugins = occ.get("plugin") or []
    if not isinstance(plugins, list):
        plugins = []
    for p in plugins:  # an entry already in the input (a user's --env OPENCODE_CONFIG_CONTENT) may only go lower
        if isinstance(p, list) and len(p) > 1 and p[0] == ref and isinstance(p[1], dict):
            u = _parse_limit(p[1].get("limit"))
            if u is not None and u < limit:
                limit = u
    plugins = [p for p in plugins if (p[0] if isinstance(p, list) and p else p) != ref]
    occ["plugin"] = plugins + [[ref, {"limit": min(limit, cap)}]]
    return fleet_lane_checks.with_plugin(occ)


def main(argv):
    cmd = argv[1] if len(argv) > 1 else ""
    if cmd == "threshold":
        print(threshold())
        return 0
    if cmd == "plugin-dir":
        d, want = plugin_dir()
        if d is None:
            print("compact plugin not installed at %s (run install/opencode.sh)" % want, file=sys.stderr)
            return 1
        print(d)
        return 0
    if cmd == "merge":
        desk = int(argv[3]) if argv[2:3] == ["--desk-limit"] and argv[3:4] != [""] else None
        try:
            occ = json.loads(sys.stdin.read() or "{}")
        except ValueError:
            occ = None
        if not isinstance(occ, dict):
            print("refused: OPENCODE_CONFIG_CONTENT is not a JSON object, so the compact plugin can't be added to it "
                  "(#704)", file=sys.stderr)
            return 2
        d, want = plugin_dir()
        if d is None:
            print("refused: the OpenCode compact plugin is not installed at %s, and without it nothing caps this "
                  "lane's context at %d tokens (#704); run install/opencode.sh (or point FLEET_OC_COMPACT_PLUGIN_DIR "
                  "at the plugin)" % (want, CAP), file=sys.stderr)
            return 3
        try:
            occ = merge(occ, threshold(desk=desk), d, desk or CAP)
        except fleet_lane_checks.Refused as e:
            print("refused: %s (#1127); reinstall the kit" % e, file=sys.stderr)
            return 3
        print(json.dumps(occ, separators=(",", ":")))
        return 0
    print(__doc__, file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv))

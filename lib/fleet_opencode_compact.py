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
                                                   entry on stdout; a missing plugin leaves it unchanged and prints
                                                   one `warn:` line on stderr (exit 0: the launch goes on, loudly)

Threshold rule (the Q844 contract): roles.toml [compact.opencode] threshold, else [compact] threshold, else 200000.
`fleet roles get compact threshold --cli opencode` (lib/fleet_roles.py) is the one reader;
when it gives no answer the kit default applies.
Env: FLEET_OC_COMPACT_PLUGIN_DIR overrides the plugin dir (tests, a non-default install).
"""
import json
import os
import re
import subprocess
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
CLI = "opencode"
KIT_DEFAULT = 200000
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


def threshold():
    v = _from_fleet_roles()
    return KIT_DEFAULT if v is None else v


def plugin_dir():
    d = os.environ.get("FLEET_OC_COMPACT_PLUGIN_DIR")
    if not d:
        base = os.environ.get("XDG_DATA_HOME") or os.path.join(os.path.expanduser("~"), ".local", "share")
        d = os.path.join(base, PLUGIN)
    if not os.path.isfile(os.path.join(d, "package.json")):
        return None, d
    return d, d


def merge(occ, limit, d):
    ref = "file://" + d
    plugins = [p for p in (occ.get("plugin") or []) if (p[0] if isinstance(p, list) else p) != ref]
    occ["plugin"] = plugins + [[ref, {"limit": limit}]]
    return occ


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
        occ = json.loads(sys.stdin.read() or "{}")
        limit = threshold()
        d, want = plugin_dir()
        if d is None:
            print("warn: OpenCode compact plugin not installed at %s; this lane launches without forced compaction "
                  "at %d tokens (roles.toml [compact]); run install/opencode.sh" % (want, limit), file=sys.stderr)
        else:
            occ = merge(occ, limit, d)
        print(json.dumps(occ, separators=(",", ":")))
        return 0
    print(__doc__, file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv))

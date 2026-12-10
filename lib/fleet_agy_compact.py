"""The auto-compact threshold for agy lanes and desks the kit launches (Q844, agy part).

  python3 lib/fleet_agy_compact.py threshold    print the token count (an integer) an agy launch compacts at

agy reads AGY_CLI_AUTO_COMPACT_OVERRIDE at start (agy 1.5.15 changelog: "pass a token count (700000), a K or M
shorthand (800K, 0.5M), or a percentage (80%) up to the model's context window to set when conversations compact";
1.5.27 prints "Auto-compact at %s tokens (overridden by %s=%s)" in /context). bin/fleet exports it per launch, on
tmux in the lane wrapper and on ACP in the host config's env, so no agy user config is ever written. agy caps the
value at the model's window: a model whose window is under the threshold compacts at its window.

The value comes from roles.toml (lib/fleet_roles.py path()): `[compact.agy] threshold`, else `[compact] threshold`,
else 200000. `fleet roles get compact threshold --cli agy` wins when it answers with a positive integer (the shared
Q844 reader); until that reader exists this module applies the same rule itself with a line reader that looks only
at those two tables (python 3.9+, no tomllib), so a `[compact]` table the roles check does not know yet never hides
the threshold. A value that is not a positive integer is ignored with one warning on stderr, and the next layer
applies.
"""
import os
import re
import subprocess
import sys

DEFAULT = 200000
HERE = os.path.dirname(os.path.abspath(__file__))


def _from_roles_reader():
    """The shared reader's answer, or None when it is missing, fails or answers anything but a positive integer."""
    try:
        r = subprocess.run([sys.executable, os.path.join(HERE, "fleet_roles.py"), "get", "compact", "threshold",
                            "--cli", "agy"], capture_output=True, text=True, timeout=10)
    except (OSError, subprocess.TimeoutExpired):
        return None
    out = r.stdout.strip().split("\t")[0] if r.returncode == 0 else ""
    return int(out) if out.isdigit() and int(out) > 0 else None


def _roles_path():
    sys.path.insert(0, HERE)
    try:
        import fleet_roles
        return fleet_roles.path()
    finally:
        sys.path.pop(0)


def _read_tables(text):
    """{"compact": {key: raw}, "compact.agy": {key: raw}} from roles.toml text; every other table and line is skipped."""
    out, table = {}, None
    for raw in text.splitlines():
        s = raw.split("#", 1)[0].strip()
        if not s:
            continue
        m = re.match(r"^\[\s*([A-Za-z0-9_.-]+)\s*\]$", s)
        if m:
            table = m.group(1) if m.group(1) in ("compact", "compact.agy") else None
            continue
        if table and "=" in s:
            k, v = (x.strip() for x in s.split("=", 1))
            out.setdefault(table, {})[k.strip('"')] = v
    return out


def _from_file(p, warn):
    try:
        with open(p, encoding="utf-8") as f:
            tables = _read_tables(f.read())
    except FileNotFoundError:
        return None
    except (OSError, UnicodeDecodeError) as e:
        warn("%s: can't read [compact] (%s); agy compacts at the default %d tokens" % (p, e, DEFAULT))
        return None
    for where in ("compact.agy", "compact"):
        v = tables.get(where, {}).get("threshold")
        if v is None:
            continue
        if re.match(r"^\+?[0-9]+(_[0-9]+)*$", v) and int(v.replace("_", "")) > 0:
            return int(v.replace("_", ""))
        warn("%s: [%s] threshold = %s is not a positive token count; ignored" % (p, where, v))
    return None


def threshold(warn=None):
    warn = warn or (lambda m: sys.stderr.write("fleet: %s\n" % m))
    return _from_roles_reader() or _from_file(_roles_path(), warn) or DEFAULT


def main(argv):
    if argv[1:] != ["threshold"]:
        sys.stderr.write("usage: fleet_agy_compact.py threshold\n")
        return 2
    print(threshold())
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))

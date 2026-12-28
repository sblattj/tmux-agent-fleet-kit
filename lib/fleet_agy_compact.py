"""The auto-compact threshold for agy lanes and desks the kit launches (Q844, agy part).

  python3 lib/fleet_agy_compact.py threshold    print the token count (an integer) an agy launch compacts at

agy reads AGY_CLI_AUTO_COMPACT_OVERRIDE at start (agy 1.5.15 changelog: "pass a token count (700000), a K or M
shorthand (800K, 0.5M), or a percentage (80%) up to the model's context window to set when conversations compact";
1.5.27 prints "Auto-compact at %s tokens (overridden by %s=%s)" in /context). bin/fleet exports it per launch, on
tmux in the lane wrapper and on ACP in the host config's env, so no agy user config is ever written. agy caps the
value at the model's window: a model whose window is under the threshold compacts at its window.

The value comes from roles.toml (lib/fleet_roles.py path()): `[compact.agy] threshold`, else `[compact] threshold`,
else 175000, capped at 200000 (#700), read by `fleet roles get compact threshold --cli agy` (the shared Q844
reader). An --env AGY_CLI_AUTO_COMPACT_OVERRIDE above the cap is lowered by lib/fleet_compact_cap.py. When it gives no
positive count (a roles.toml the check rejects is ignored kit-wide) the default applies.
"""
import os
import subprocess
import sys
sys.path += {os.path.dirname(os.path.realpath(__file__))}.difference(sys.path)  # this file may be loaded on its own
import fleet_state_guard  # noqa: E402,F401  only the installed kit uses the real records

DEFAULT = 175000  # lib/fleet_roles.py KIT_COMPACT_THRESHOLD (#700)
HERE = os.path.dirname(os.path.abspath(__file__))


def _from_roles_reader():
    """The shared reader's answer, or None when it is missing, fails or answers anything but a positive integer."""
    try:
        r = subprocess.run([sys.executable, os.path.join(HERE, "fleet_roles.py"), "get", "compact", "threshold",
                            "--cli", "agy"], capture_output=True, text=True, timeout=10)
    except (OSError, subprocess.TimeoutExpired):
        return None
    if r.stderr:  # the shared reader's warning (a bad roles.toml) reaches the launch log
        sys.stderr.write(r.stderr)
    out = r.stdout.strip().split("\t")[0] if r.returncode == 0 else ""
    return int(out) if out.isdigit() and int(out) > 0 else None


def threshold(warn=None):
    return _from_roles_reader() or DEFAULT


def main(argv):
    if argv[1:] != ["threshold"]:
        sys.stderr.write("usage: fleet_agy_compact.py threshold\n")
        return 2
    print(threshold())
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))

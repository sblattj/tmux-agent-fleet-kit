#!/usr/bin/env python3
"""tmux's `mouse` option on the fleet's own server (issue #1071): roles.toml tmux_mouse, off by default.

  python3 lib/fleet_tmux_mouse.py apply [--dry-run]   what roles.toml tmux_mouse says: off (kit default), on or keep
  python3 lib/fleet_tmux_mouse.py status              what the fleet server has now

With off, a click or drag in the terminal stays the terminal's (its own selection and copy), and no wheel turn drops a
pane into tmux copy-mode. It is tmux's option, not a CLI's mouse capture: a pane that asks for the mouse, as a Claude
Code pane in fullscreen does, still gets the wheel and clicks while it is the active pane.

Where: only a fleet on a socket of its own ($FLEET_TMUX_SOCKET, `tmux -L`), with set-option -g, so tmux.conf's value
goes. On a shared default server the kit sets nothing and says so: -g there would reach the human's other sessions.
bin/fleet runs it when it starts the server or the fleet session, and every `fleet desks up` runs it over a live one.
`mouse` set on one session (`set-option mouse on`, no -g) still wins for that session; keep leaves the server alone.
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from fleet_tmux_rgb import Server, dry_line  # noqa: E402

KEY = "tmux_mouse"
OFF = "off"
KEEP = "keep"


def wanted():
    """roles.toml tmux_mouse, else the kit default; the caller already warns about a file it can't read."""
    try:
        import fleet_roles
        return fleet_roles.resolve(KEY, settings=fleet_roles.load(warn=False)[0])[0] or OFF
    except Exception:  # an unreadable file: the kit default, as for every other setting
        return OFF


def apply(server, want, dry=False):
    if want == KEEP:
        return "tmux mouse left alone (roles.toml tmux_mouse)"
    if not server.live():
        return "tmux mouse: no fleet tmux server running; nothing to do"
    if server.socket in (None, "", "default"):  # `tmux -L default` is the shared server too
        return ("tmux mouse not set: the fleet shares your default tmux server, where it would reach your other "
                "sessions too (set FLEET_TMUX_SOCKET for a fleet server of its own)")
    step = ["set-option", "-g", "mouse", want]
    if dry:
        return dry_line([step])
    code, _, err = server.tm(*step)
    if code != 0:
        return "WARN tmux mouse: tmux set-option -g mouse failed: %s" % err.strip()
    return "OK tmux mouse %s on the fleet server" % want


def main(argv):
    if not argv or argv[0] in ("-h", "--help", "help"):
        print(__doc__.strip())
        return 0
    server = Server(os.environ.get("FLEET_TMUX_SOCKET"), os.environ.get("FLEET_TMUX_SESSION") or "fleet")
    if argv == ["status"]:
        print("tmux mouse: %s" % (server.out("show-options", "-gv", "mouse") or "no fleet tmux server running"))
        return 0
    if argv not in (["apply"], ["apply", "--dry-run"]):
        print("usage: fleet_tmux_mouse.py apply [--dry-run] | status", file=sys.stderr)
        return 2
    print(apply(server, wanted(), dry=len(argv) == 2))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))

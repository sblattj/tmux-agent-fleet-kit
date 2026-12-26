#!/usr/bin/env python3
"""24-bit color for xterm-256color viewers of the fleet (issue #855): roles.toml tmux_rgb, opt-in.

  python3 lib/fleet_tmux_rgb.py apply [--dry-run] [--want on|off]   what roles.toml tmux_rgb says (default off)
  python3 lib/fleet_tmux_rgb.py status                              what the fleet server has now

Why: tmux picks color depth per attached client. A client whose TERM is xterm-256color (mosh-server sets it for
Blink and Termius; plain ssh passes the phone's) gets every 24-bit color mapped to the nearest of 256 unless tmux
gives that client the RGB feature. `fleet remote`'s attach line already sets COLORTERM=truecolor, which tmux 3.6+
reads as RGB. This switch covers the rest: tmux older than 3.6, and attaches that don't use the printed line.

With on, the kit appends one entry to the fleet server's terminal-features (a server option):
  xterm-256color:RGB
Clients that attach after it get 24-bit color; one attached before keeps its features until it reattaches.
It is opt-in because it reaches every xterm-256color client of the server, and a real terminal that says
xterm-256color but can't draw 24-bit (an old Terminal.app) then shows wrong colors rather than near ones.

Where: only a fleet on a socket of its own ($FLEET_TMUX_SOCKET, `tmux -L`). terminal-features is server-wide, so on a
shared default server it would reach the human's other sessions too: the kit sets nothing there and says so.

Whose it is: the kit records @fleet-rgb on the server when it appends the entry. An xterm-256color:RGB entry with no
marker is the human's, and the kit leaves it alone. off (tmux_rgb = "off", the kit default) takes out only the kit's
entry, and with no marker makes no tmux call at all. Every run is idempotent: a second on never adds a second entry.
"""
import os
import subprocess
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import fleet_rows  # noqa: E402

ENTRY = "xterm-256color:RGB"
OPTION = "terminal-features"
ON = "on"
OFF = "off"
MARK = "@fleet-rgb"


class Server:
    """The fleet's tmux server. run() returns (exit code, stdout, stderr)."""

    def __init__(self, socket=None, session="fleet", run=None):
        self.socket = socket or None
        self.session = session or "fleet"
        self._run = run or self._subprocess

    def _subprocess(self, argv):
        try:
            p = fleet_rows.run(argv, capture_output=True, timeout=10)
        except (OSError, subprocess.TimeoutExpired) as err:
            return 127, "", str(err)
        return p.returncode, p.stdout, p.stderr

    def tm(self, *args):
        return self._run(["tmux", "-u"] + (["-L", self.socket] if self.socket else []) + list(args))

    def out(self, *args):
        code, out, _ = self.tm(*args)
        return out.rstrip("\n") if code == 0 else None

    def live(self):
        if self.socket:
            return self.tm("list-sessions")[0] == 0
        return self.tm("has-session", "-t", "=%s" % self.session)[0] == 0

    def entries(self):
        """[(index, value)] of terminal-features, as `show-options -s terminal-features` lists them."""
        return parse(self.out("show-options", "-s", OPTION) or "")

    def mark(self):
        return self.out("show-options", "-gqv", MARK) or ""


def parse(text):
    """`terminal-features[2] xterm-256color:RGB` lines -> [(2, 'xterm-256color:RGB')]; tmux quotes a value with * in
    it ("xterm*:clipboard:..."), so the quotes go."""
    rows = []
    for line in fleet_rows.split(text):
        name, _, value = line.strip().partition(" ")
        if not name.startswith(OPTION + "[") or not name.endswith("]"):
            continue
        try:
            idx = int(name[len(OPTION) + 1:-1])
        except ValueError:
            continue
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
            value = value[1:-1]
        rows.append((idx, value))
    return rows


def quote(arg):
    return "'%s'" % arg if (" " in arg or "[" in arg or not arg) else arg


def dry_line(steps):
    return "would run: " + "; ".join("tmux " + " ".join(quote(a) for a in s) for s in steps)


def run_steps(server, steps):
    for s in steps:
        code, _, err = server.tm(*s)
        if code != 0:
            return "WARN tmux RGB: tmux %s failed: %s" % (" ".join(s[:2]), err.strip())
    return None


def apply(server, want, dry=False):
    """Bring the fleet server to WANT (on or off). Returns (status, line): status is set, kept, off, none, shared,
    nolive or warn."""
    if want == OFF and not server.socket:
        return "none", "tmux RGB off (roles.toml tmux_rgb); the kit sets none on a shared tmux server"
    if not server.live():
        return "nolive", "tmux RGB: no fleet tmux server running; nothing to do"
    if not server.socket:
        return "shared", ("tmux RGB not set: the fleet shares your default tmux server, where terminal-features "
                          "reaches your other sessions too (set FLEET_TMUX_SOCKET for a fleet server of its own)")
    mark = server.mark()
    if want == OFF:
        return off(server, mark, dry)
    ours = [i for i, v in server.entries() if v == ENTRY]
    if ours and not mark:
        return "kept", "tmux RGB: %s is already in the fleet server's terminal-features (yours); the kit adds none" % ENTRY
    if ours:
        return "set", "OK tmux RGB on the fleet server (terminal-features %s)" % ENTRY
    steps = [["set-option", "-sa", OPTION, ENTRY], ["set-option", "-g", MARK, ENTRY]]
    if dry:
        return "set", dry_line(steps)
    warn = run_steps(server, steps)
    if warn:
        return "warn", warn
    if not any(v == ENTRY for _, v in server.entries()):
        return "warn", "WARN tmux RGB not confirmed: terminal-features has no %s after adding it" % ENTRY
    return "set", ("OK tmux RGB on the fleet server (terminal-features %s): xterm-256color viewers that attach from "
                   "now on get 24-bit color" % ENTRY)


def off(server, mark, dry):
    if not mark:
        return "none", "tmux RGB off (roles.toml tmux_rgb); the kit set none on the fleet server"
    # highest index first, so taking one out never shifts the index of the next
    steps = [["set-option", "-su", "%s[%d]" % (OPTION, i)]
             for i, v in sorted(server.entries(), reverse=True) if v == ENTRY][:1]
    steps.append(["set-option", "-gu", MARK])
    if dry:
        return "off", dry_line(steps)
    warn = run_steps(server, steps)
    if warn:
        return "warn", warn
    return "off", "OK tmux RGB off on the fleet server: the kit's %s entry is out of terminal-features" % ENTRY


def status_line(server):
    if not server.live():
        return "tmux RGB: no fleet tmux server running"
    has = any(v == ENTRY for _, v in server.entries())
    mark = server.mark()
    whose = "none" if not has else "the kit's" if mark else "yours"
    shared = "" if server.socket else " (shared tmux server: the kit sets nothing here)"
    return "tmux RGB (terminal-features %s): %s%s" % (ENTRY, whose, shared)


def wanted():
    """roles.toml tmux_rgb. A file that fails the check gives the kit default off with no warning of its own: the
    caller (fleet desks up) already warns once for it and uses the kit defaults for every setting."""
    try:
        sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
        import fleet_roles
        settings = fleet_roles.load(warn=False)[0]
        return fleet_roles.resolve("tmux_rgb", settings=settings)[0] or OFF
    except Exception:  # an unreadable file: the kit default, as for every other setting
        return OFF


def main(argv):
    if not argv or argv[0] in ("-h", "--help", "help"):
        print(__doc__.strip())
        return 0
    server = Server(os.environ.get("FLEET_TMUX_SOCKET"), os.environ.get("FLEET_TMUX_SESSION") or "fleet")
    cmd, rest = argv[0], argv[1:]
    if cmd == "status":
        print(status_line(server))
        return 0
    if cmd != "apply":
        print("usage: fleet_tmux_rgb.py apply [--dry-run] [--want on|off] | status", file=sys.stderr)
        return 2
    dry, want = False, None
    i = 0
    while i < len(rest):
        if rest[i] == "--dry-run":
            dry = True
        elif rest[i] == "--want" and i + 1 < len(rest) and rest[i + 1] in (ON, OFF):
            want = rest[i + 1]
            i += 1
        else:
            print("unknown argument %s" % rest[i], file=sys.stderr)
            return 2
        i += 1
    status, line = apply(server, want or wanted(), dry)
    # the default (off, nothing of the kit's) says nothing, so a desks up without the opt-in looks as before
    if status != "none" or want:
        print(line)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))

#!/usr/bin/env python3
"""The fleet tmux server's second prefix (issue #647): backtick, next to tmux's own C-b.

  python3 lib/fleet_tmux_prefix2.py apply [--dry-run] [--want '`'|off]   what roles.toml tmux_prefix2 says (default `)
  python3 lib/fleet_tmux_prefix2.py status                                one line: what the fleet server has now

With backtick (the kit default) the kit sets tmux's prefix2 to ` and binds ` in the prefix table to send-prefix -2, so
` then a key works as C-b then that key, and ` twice types one literal backtick. C-b stays the main prefix.

Where: only the fleet's tmux server ($FLEET_TMUX_SOCKET, `tmux -L`), never a tmux.conf. On a socket of its own the
option is global (-g), so every session there gets it. With no FLEET_TMUX_SOCKET the fleet shares the default server,
and the option is set on the fleet session only ($FLEET_TMUX_SESSION, default fleet), so the human's other sessions
keep theirs. Key tables are server-wide in tmux: the ` binding is too (as prefix R is, #644). In a session without the
prefix2 it only means that C-b then ` types a backtick, which a stock tmux leaves unbound.

Whose it is: the kit sets prefix2 only when it is unset (None) where it would set it, and on a shared server only when
the global prefix2 is unset too, and then records @fleet-prefix2 = ` next to it. A prefix2 the human set (any key,
backtick included) is theirs and stays. The ` binding goes in first, and only when ` is unbound in the prefix table or already
send-prefix -2: a ` the human bound to something else stays theirs, and then the kit sets no prefix2 at all (a prefix2
whose literal can't be typed would take the backtick away). off (tmux_prefix2 = "off") takes out only what
the kit set: prefix2 back to unset, the send-prefix -2 binding, the marker. Every run is idempotent.
"""
import os
import subprocess
import sys

KEY = "`"
OFF = "off"
MARK = "@fleet-prefix2"
NOTE = "fleet: backtick twice types a literal backtick (#647)"
BINDING = "send-prefix -2"


class Server:
    """The fleet's tmux server. run() returns (exit code, stdout, stderr)."""

    def __init__(self, socket=None, session="fleet", run=None):
        self.socket = socket or None
        self.session = session or "fleet"
        self._run = run or self._subprocess

    def _subprocess(self, argv):
        try:
            p = subprocess.run(argv, capture_output=True, text=True, timeout=10)
        except (OSError, subprocess.TimeoutExpired) as err:
            return 127, "", str(err)
        return p.returncode, p.stdout, p.stderr

    def tm(self, *args):
        return self._run(["tmux", "-u"] + (["-L", self.socket] if self.socket else []) + list(args))

    def out(self, *args):
        code, out, _ = self.tm(*args)
        return out.rstrip("\n") if code == 0 else None

    def scope(self):
        """-g on a socket of the fleet's own, the fleet session on a shared server."""
        return ["-g"] if self.socket else ["-t", "=%s:" % self.session]

    def socket_label(self):
        return "the fleet server" if self.socket else "the shared tmux server"

    def live(self):
        if self.socket:
            return self.tm("list-sessions")[0] == 0
        return self.tm("has-session", "-t", "=%s" % self.session)[0] == 0

    def read(self):
        """(prefix2 where the kit would set it, global prefix2, marker, the ` binding in the prefix table or "")."""
        here = self.out("show-options", *self.scope(), "-qv", "prefix2") or ""
        glob = self.out("show-options", "-gqv", "prefix2") or ""
        mark = self.out("show-options", *self.scope(), "-qv", MARK) or ""
        keys = self.out("list-keys", "-T", "prefix", KEY) or ""  # an unbound key is an error ("unknown key")
        return here, glob, mark, keys


def unset(value):
    return value in ("", "None")


def ours_binding(keys):
    return " ".join(keys.split()).endswith(BINDING)


def apply(server, want, dry=False):
    """Bring the fleet server to WANT (` or off). Returns (status, line): status is set, kept, off, none or nolive."""
    where = "the fleet server" if server.socket else "fleet session %s" % server.session
    if not server.live():
        return "nolive", "tmux prefix2: no fleet tmux server running; nothing to do"
    here, glob, mark, keys = server.read()
    ours = mark == KEY and here == KEY
    if want == OFF:
        if mark != KEY:
            return "none", "tmux prefix2 off (roles.toml tmux_prefix2); the kit set none on %s" % where
        steps = []
        if here == KEY:
            steps.append(["set-option", *server.scope(), "-u", "prefix2"])
        if ours_binding(keys):
            steps.append(["unbind-key", "-T", "prefix", KEY])
        steps.append(["set-option", *server.scope(), "-u", MARK])
        if dry:
            return "off", "would run: " + "; ".join("tmux " + " ".join(s) for s in steps)
        for s in steps:
            server.tm(*s)
        return "off", "OK tmux prefix2 off on %s: the kit's backtick prefix2 and its binding are out" % where
    if not ours:
        theirs = here if not unset(here) else (glob if not server.socket and not unset(glob) else "")
        if theirs:
            return "kept", "tmux prefix2 kept: %s already has prefix2 %s (yours); the kit's backtick stays off" % (
                where, theirs)
    if keys and not ours_binding(keys):
        # never prefix2 without its literal: with ` bound to something else, ` twice could not type a backtick
        return "kept", ("tmux prefix2 not set: backtick in the prefix table is bound to something else (yours) on %s; "
                        "unbind it and run fleet desks up for the kit's backtick prefix2" % server.socket_label())
    steps = []
    if not keys:  # the binding first, so prefix2 never goes in without it
        steps.append(["bind-key", "-N", NOTE, "-T", "prefix", KEY, *BINDING.split()])
    if not ours:
        steps.append(["set-option", *server.scope(), "prefix2", KEY])
        steps.append(["set-option", *server.scope(), MARK, KEY])
    if dry:
        if not steps:
            return "set", "tmux prefix2 backtick already on %s" % where
        return "set", "would run: " + "; ".join("tmux " + " ".join(s) for s in steps)
    for s in steps:
        code, _, err = server.tm(*s)
        if code != 0:
            return "warn", "WARN tmux prefix2: tmux %s failed: %s" % (s[0], err.strip())
    return "set", "OK tmux prefix2 backtick on %s (C-b stays the prefix; backtick twice types a backtick)" % where


def wanted():
    """roles.toml tmux_prefix2. A file that fails the check gives the kit default ` with no warning of its own: the
    caller (fleet desks up) already warns once for it and uses the kit defaults for every setting."""
    try:
        sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
        import fleet_roles
        settings = fleet_roles.load(warn=False)[0]
        return fleet_roles.resolve("tmux_prefix2", settings=settings)[0] or KEY
    except Exception:  # an unreadable file: the kit default, as for every other setting
        return KEY


def main(argv):
    if not argv or argv[0] in ("-h", "--help", "help"):
        print(__doc__.strip())
        return 0
    server = Server(os.environ.get("FLEET_TMUX_SOCKET"), os.environ.get("FLEET_TMUX_SESSION") or "fleet")
    cmd, rest = argv[0], argv[1:]
    if cmd == "status":
        if not server.live():
            print("tmux prefix2: no fleet tmux server running")
            return 0
        here, glob, mark, keys = server.read()
        whose = "the kit's" if mark == KEY and here == KEY else "yours" if not unset(here) else "none"
        print("tmux prefix2: %s (%s); backtick binding: %s" % (here or glob or "None", whose,
                                                                " ".join(keys.split()) or "none"))
        return 0
    if cmd != "apply":
        print("usage: fleet_tmux_prefix2.py apply [--dry-run] [--want '`'|off] | status", file=sys.stderr)
        return 2
    dry, want = False, None
    i = 0
    while i < len(rest):
        if rest[i] == "--dry-run":
            dry = True
        elif rest[i] == "--want" and i + 1 < len(rest) and rest[i + 1] in (KEY, OFF):
            want = rest[i + 1]
            i += 1
        else:
            print("unknown argument %s" % rest[i], file=sys.stderr)
            return 2
        i += 1
    _, line = apply(server, want or wanted(), dry)
    print(line)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))

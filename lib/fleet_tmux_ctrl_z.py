#!/usr/bin/env python3
"""Ctrl+Z off in fleet panes (issue #796): prefix + Ctrl+Z still sends one.

  python3 lib/fleet_tmux_ctrl_z.py apply [--dry-run] [--want block|off]   what roles.toml tmux_ctrl_z says (default block)
  python3 lib/fleet_tmux_ctrl_z.py status                                 what the fleet server has now

Why: a lane or desk pane runs `bash <lane>.sh`, not an interactive shell, so a Ctrl+Z that suspends the agent CLI has
no job control to bring it back: the `fg` the CLI suggests can't work, and the pane looks frozen until someone sends
SIGCONT to the CLI's pid. Claude Code keeps Ctrl+Z for suspend, so the block lives in tmux.

With block (the kit default) the kit binds, on the fleet's own tmux server only:
  root table:   C-z  display-message 'Ctrl+Z is off (prefix + Ctrl+Z sends it)'
  prefix table: C-z  send-keys C-z     (stock tmux has suspend-client there)
The prefix binding goes in first, so the root block never goes in without the way to send a real Ctrl+Z.

Where: only a fleet on a socket of its own ($FLEET_TMUX_SOCKET, `tmux -L`), never a tmux.conf. Key tables are
server-wide in tmux, so on a shared default server (no FLEET_TMUX_SOCKET) the block would reach the human's other
sessions too: the kit binds nothing there and says so.

Whose it is: right after binding, the kit records tmux's own list-keys line for each binding in @fleet-ctrl-z (root)
and @fleet-ctrl-z-prefix, and the prefix binding it replaced in @fleet-ctrl-z-prefix-was (suspend-client, or empty
for none). A binding is the kit's only while it is still exactly that line. A root C-z the human bound, or a prefix
C-z bound to anything but stock suspend-client, is theirs: the kit then binds neither key. off (tmux_ctrl_z = "off")
takes out only what the kit set and puts the prefix binding back as it found it. Every run is idempotent.
"""
import os
import subprocess
import sys

KEY = "C-z"
BLOCK = "block"
OFF = "off"
MESSAGE = "Ctrl+Z is off (prefix + Ctrl+Z sends it)"
NOTE = "fleet: Ctrl+Z is off in fleet panes (#796)"
NOTE_PREFIX = "fleet: send a real Ctrl+Z to the pane (#796)"
STOCK = "suspend-client"
MARK = "@fleet-ctrl-z"
MARK_PREFIX = "@fleet-ctrl-z-prefix"
MARK_WAS = "@fleet-ctrl-z-prefix-was"
ROOT_BIND = ["bind-key", "-N", NOTE, "-T", "root", KEY, "display-message", MESSAGE]
PREFIX_BIND = ["bind-key", "-N", NOTE_PREFIX, "-T", "prefix", KEY, "send-keys", KEY]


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

    def live(self):
        if self.socket:
            return self.tm("list-sessions")[0] == 0
        return self.tm("has-session", "-t", "=%s" % self.session)[0] == 0

    def key(self, table):
        """The C-z line in TABLE, whitespace folded, or "" when unbound. It reads the whole listing and picks the line
        itself: tmux 3.7c prints nothing for `list-keys -T root C-z` and exits 0 even while C-z is bound (#809), where
        3.6 printed the one line. The folded line is the same either way, so markers recorded before still match."""
        return table_key(self.out("list-keys") or "", table, KEY)

    def opt(self, name):
        return self.out("show-options", "-gqv", name) or ""

    def opt_set(self, name):
        """Whether the user option NAME exists at all (an empty value still counts; -v can't tell the two apart)."""
        return bool((self.out("show-options", "-gq", name) or "").strip())

    def read(self):
        """(root line, prefix line, root marker, prefix marker, prefix-was marker). A server the kit bound before #809
        on tmux 3.7c holds the kit's bindings and @fleet-ctrl-z-prefix-was but no line markers, since the kit read its
        own bindings back as unbound and stopped: those bindings are adopted as the kit's (see adopt)."""
        root, pfx, mark, mark_p, was = (self.key("root"), self.key("prefix"), self.opt(MARK), self.opt(MARK_PREFIX),
                                        self.opt(MARK_WAS))
        if not (mark or mark_p) and self.opt_set(MARK_WAS):
            mark, mark_p = adopt(root, pfx)
            if mark_p and not was:
                # that run read prefix C-z as unbound too, so it wrote an empty -was over stock suspend-client
                was = STOCK
        return root, pfx, mark, mark_p, was


def table_key(listing, table, key):
    """The line of LISTING (tmux list-keys output) that binds KEY in TABLE, whitespace folded, or ""."""
    for raw in listing.splitlines():
        words = raw.split()
        if not words or words[0] != "bind-key" or "-T" not in words:
            continue
        i = words.index("-T")
        if words[i + 1:i + 3] == [table, key]:
            return " ".join(words)
    return ""


def adopt(root, pfx):
    """(root marker, prefix marker) for a server where only the kit's @fleet-ctrl-z-prefix-was is set: each binding that
    is still the kit's own command (the root display-message with the kit's text, prefix send-keys C-z) is the kit's."""
    kit_root = "display-message" in root.split() and MESSAGE in root
    kit_pfx = pfx.split()[-2:] == ["send-keys", KEY]
    return (root if kit_root else ""), (pfx if kit_pfx else "")


def stock(line):
    return line.endswith(" " + STOCK)


def quote(arg):
    return "'%s'" % arg if (" " in arg or not arg) else arg


def dry_line(steps):
    return "would run: " + "; ".join("tmux " + " ".join(quote(a) for a in s) for s in steps)


def run_steps(server, steps):
    for s in steps:
        code, _, err = server.tm(*s)
        if code != 0:
            return "WARN tmux Ctrl+Z block: tmux %s failed: %s" % (s[0], err.strip())
    return None


def apply(server, want, dry=False):
    """Bring the fleet server to WANT (block or off). Returns (status, line): status is set, kept, off, none, shared,
    nolive or warn."""
    if not server.live():
        return "nolive", "tmux Ctrl+Z block: no fleet tmux server running; nothing to do"
    if not server.socket:
        if want == OFF:
            return "none", "tmux Ctrl+Z block off (roles.toml tmux_ctrl_z); the kit sets none on a shared tmux server"
        return "shared", ("tmux Ctrl+Z block not set: the fleet shares your default tmux server, where a key binding "
                          "reaches your other sessions too (set FLEET_TMUX_SOCKET for a fleet server of its own)")
    root, pfx, mark, mark_p, was = server.read()
    ours_root = bool(root) and root == mark
    ours_pfx = bool(pfx) and pfx == mark_p
    if want == OFF:
        return off(server, root, pfx, mark, mark_p, was, ours_root, ours_pfx, dry)
    if root and not ours_root:
        return "kept", ("tmux Ctrl+Z block kept off: Ctrl+Z is already bound on the fleet server (yours: %s); "
                        "the kit binds nothing" % root)
    if pfx and not ours_pfx and not stock(pfx):
        return "kept", ("tmux Ctrl+Z block kept off: prefix + Ctrl+Z is already bound on the fleet server (yours: %s); "
                        "the kit binds nothing" % pfx)
    steps = []
    if not ours_pfx:  # the way to send a real Ctrl+Z first, so the block never goes in without it
        steps.append(PREFIX_BIND)
        steps.append(["set-option", "-g", MARK_WAS, STOCK if pfx else ""])
    if not ours_root:
        steps.append(ROOT_BIND)
    if dry:
        return "set", "tmux Ctrl+Z block already on the fleet server" if not steps else dry_line(steps)
    if steps or server.opt(MARK) != mark or server.opt(MARK_PREFIX) != mark_p:  # bound now, or adopted (#809)
        warn = run_steps(server, steps)
        if warn:
            return "warn", warn
        # record tmux's own rendering of what the kit bound: the binding is the kit's while it still reads the same
        root, pfx = server.key("root"), server.key("prefix")
        if not root or not pfx:
            return "warn", "WARN tmux Ctrl+Z block not confirmed: tmux lists no C-z binding after binding it"
        marks = [["set-option", "-g", MARK, root], ["set-option", "-g", MARK_PREFIX, pfx]]
        if ours_pfx:  # kept, not bound now: -was as read() gives it (an adopted one is fixed there, #809)
            marks.append(["set-option", "-g", MARK_WAS, was])
        warn = run_steps(server, marks)
        if warn:
            return "warn", warn
    return "set", "OK tmux Ctrl+Z block on the fleet server (Ctrl+Z is off in fleet panes; prefix + Ctrl+Z sends it)"


def off(server, root, pfx, mark, mark_p, was, ours_root, ours_pfx, dry):
    if not (mark or mark_p):
        return "none", "tmux Ctrl+Z block off (roles.toml tmux_ctrl_z); the kit set none on the fleet server"
    steps = []
    if ours_root:
        steps.append(["unbind-key", "-T", "root", KEY])
    if ours_pfx:
        steps.append(["bind-key", "-T", "prefix", KEY, STOCK] if was == STOCK else ["unbind-key", "-T", "prefix", KEY])
    steps += [["set-option", "-gu", MARK], ["set-option", "-gu", MARK_PREFIX], ["set-option", "-gu", MARK_WAS]]
    if dry:
        return "off", dry_line(steps)
    warn = run_steps(server, steps)
    if warn:
        return "warn", warn
    return "off", "OK tmux Ctrl+Z block off on the fleet server: the kit's bindings are out, prefix + Ctrl+Z as before"


def status_line(server):
    if not server.live():
        return "tmux Ctrl+Z block: no fleet tmux server running"
    root, pfx, mark, mark_p, _ = server.read()
    def whose(line, m):
        return "none" if not line else "the kit's" if line == m else "stock" if stock(line) else "yours"
    shared = "" if server.socket else " (shared tmux server: the kit binds nothing here)"
    return "tmux Ctrl+Z: %s (%s); prefix + Ctrl+Z: %s (%s)%s" % (
        root or "unbound", whose(root, mark), pfx or "unbound", whose(pfx, mark_p), shared)


def wanted():
    """roles.toml tmux_ctrl_z. A file that fails the check gives the kit default block with no warning of its own: the
    caller (fleet desks up) already warns once for it and uses the kit defaults for every setting."""
    try:
        sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
        import fleet_roles
        settings = fleet_roles.load(warn=False)[0]
        return fleet_roles.resolve("tmux_ctrl_z", settings=settings)[0] or BLOCK
    except Exception:  # an unreadable file: the kit default, as for every other setting
        return BLOCK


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
        print("usage: fleet_tmux_ctrl_z.py apply [--dry-run] [--want block|off] | status", file=sys.stderr)
        return 2
    dry, want = False, None
    i = 0
    while i < len(rest):
        if rest[i] == "--dry-run":
            dry = True
        elif rest[i] == "--want" and i + 1 < len(rest) and rest[i + 1] in (BLOCK, OFF):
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

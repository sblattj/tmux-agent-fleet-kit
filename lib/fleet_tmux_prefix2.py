#!/usr/bin/env python3
"""The fleet tmux server's second prefix (issue #647): backtick, next to tmux's own C-b.

  python3 lib/fleet_tmux_prefix2.py apply [--dry-run] [--want '`'|off]   what roles.toml tmux_prefix2 says (default `)
  python3 lib/fleet_tmux_prefix2.py status                                what the fleet server has now

With backtick (the kit default) the kit sets tmux's prefix2 to ` and binds ` in the prefix table to send-prefix -2, so
` then a key works as C-b then that key, and ` twice types one literal backtick. C-b stays the main prefix.

Where: only the fleet's tmux server ($FLEET_TMUX_SOCKET, `tmux -L`), never a tmux.conf. On a socket of its own the
option is global (-g), so every session there gets it. With no FLEET_TMUX_SOCKET the fleet shares the default server,
and the option is set per session: the fleet session ($FLEET_TMUX_SESSION, default fleet) and every session grouped
with it (a second client's `tmux new-session -t fleet`, issue #684), so the human's other sessions keep theirs. tmux
keeps session options per session even in a group, so each one is set on its own. For a grouped session made later,
the kit appends one entry to the server's session-created hook: a new session whose group is the fleet's, and whose
prefix2 is still None, gets the backtick and the marker. Key tables are server-wide in tmux: the ` binding is too (as
prefix R is, #644). In a session without the prefix2 it only means that C-b then ` types a backtick, which a stock
tmux leaves unbound.

Whose it is: the kit sets prefix2 in a session only when it is unset (None) there, and on a shared server only when
the global prefix2 is unset too, and then records @fleet-prefix2 = ` next to it in that session. A prefix2 the human
set (any key, backtick included) in a session is theirs and stays. The ` binding goes in first, and only when ` is
unbound in the prefix table or already send-prefix -2: a ` the human bound to something else stays theirs, and then
the kit sets no prefix2 and no hook at all (a prefix2 whose literal can't be typed would take the backtick away). The
kit's hook entry carries @fleet-prefix2 in its command, and the server records it in @fleet-prefix2-hook; a hook entry
the human set stays. off (tmux_prefix2 = "off") takes out only what the kit set: prefix2 back to unset in every
marked session, the markers, the kit's hook entry, the send-prefix -2 binding. Every run is idempotent.
"""
import os
import re
import subprocess
import sys

from fleet_tmux_keys import table_key
import fleet_rows

KEY = "`"
OFF = "off"
MARK = "@fleet-prefix2"
HOOK_MARK = "@fleet-prefix2-hook"
HOOK = "session-created"
NOTE = "fleet: backtick twice types a literal backtick (#647)"
BINDING = "send-prefix -2"


def hook_command(group):
    """The kit's session-created entry: a new session in GROUP whose prefix2 is still None (no global one the human
    set) gets the backtick and the marker. Run by the hook, set-option with no -t is the new session."""
    test = "#{&&:#{==:#{session_group},%s},#{==:#{prefix2},None}}" % group
    return "if-shell -F '%s' { set-option prefix2 '%s' ; set-option %s '%s' }" % (test, KEY, MARK, KEY)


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
        # the whole listing: tmux 3.7c prints nothing for any filtered `list-keys -T prefix <key>` (#810)
        keys = table_key(self.out("list-keys") or "", "prefix", KEY)
        return here, glob, mark, keys

    def sessions(self):
        """[(session id, name, group)] of every session on the server; one field per call (#626: no tab trouble)."""
        ids = (self.out("list-sessions", "-F", "#{session_id}") or "").split("\n")
        found = []
        for sid in filter(None, ids):
            name = self.out("display-message", "-p", "-t", sid, "#{session_name}")
            group = self.out("display-message", "-p", "-t", sid, "#{session_group}")
            if name is not None:
                found.append((sid, name, group or ""))
        return found

    def group(self):
        """The fleet session's group, or the name it will get: tmux names a new group after the session it groups with
        (`new-session -t fleet` makes group fleet), so an ungrouped fleet session's group-to-be is its own name."""
        got = self.out("display-message", "-p", "-t", "=%s:" % self.session, "#{session_group}")
        return got or self.session

    def targets(self):
        """[(session id, name)]: the fleet session, then every session in its group (shared server only)."""
        group = self.group()
        all_ = self.sessions()
        fleet = [(sid, name) for sid, name, _ in all_ if name == self.session]
        rest = [(sid, name) for sid, name, grp in all_ if grp and grp == group and name != self.session]
        return fleet + rest

    def session_state(self, sid):
        """(prefix2 set in that session, its marker)."""
        return (self.out("show-options", "-t", sid, "-qv", "prefix2") or "",
                self.out("show-options", "-t", sid, "-qv", MARK) or "")

    def hooks(self):
        """[(index, command)] of the global session-created hook entries."""
        text = self.out("show-hooks", "-g", HOOK) or ""
        found = []
        for line in text.split("\n"):
            m = re.match(r"^%s\[(\d+)\]\s+(.*)$" % re.escape(HOOK), line.strip())
            if m:
                found.append((int(m.group(1)), m.group(2)))
        return found

    def kit_hooks(self):
        return [i for i, cmd in self.hooks() if MARK in cmd]


def unset(value):
    return value in ("", "None")


def ours_binding(keys):
    return " ".join(keys.split()).endswith(BINDING)


def run_steps(server, steps, dry):
    if dry:
        return None
    for s in steps:
        code, _, err = server.tm(*s)
        if code != 0:
            return "WARN tmux prefix2: tmux %s failed: %s" % (s[0], err.strip())
    return None


def dry_line(steps):
    return "would run: " + "; ".join("tmux " + " ".join(s) for s in steps)


def apply(server, want, dry=False):
    """Bring the fleet server to WANT (` or off). Returns (status, line): status is set, kept, off, none, nolive or
    warn."""
    if not server.live():
        return "nolive", "tmux prefix2: no fleet tmux server running; nothing to do"
    if server.socket:
        return apply_global(server, want, dry)
    return apply_shared(server, want, dry)


def apply_global(server, want, dry):
    """A socket of the fleet's own: the option is global, so every session there (grouped ones too) has it."""
    where = "the fleet server"
    here, _, mark, keys = server.read()
    ours = mark == KEY and here == KEY
    if want == OFF:
        if mark != KEY:
            return "none", "tmux prefix2 off (roles.toml tmux_prefix2); the kit set none on %s" % where
        steps = []
        if here == KEY:
            steps.append(["set-option", "-g", "-u", "prefix2"])
        if ours_binding(keys):
            steps.append(["unbind-key", "-T", "prefix", KEY])
        steps.append(["set-option", "-g", "-u", MARK])
        if dry:
            return "off", dry_line(steps)
        run_steps(server, steps, dry)
        return "off", "OK tmux prefix2 off on %s: the kit's backtick prefix2 and its binding are out" % where
    if not ours and not unset(here):
        return "kept", "tmux prefix2 kept: %s already has prefix2 %s (yours); the kit's backtick stays off" % (
            where, here)
    if keys and not ours_binding(keys):
        return "kept", taken_line(server)
    steps = []
    if not keys:  # the binding first, so prefix2 never goes in without it
        steps.append(["bind-key", "-N", NOTE, "-T", "prefix", KEY, *BINDING.split()])
    if not ours:
        steps.append(["set-option", "-g", "prefix2", KEY])
        steps.append(["set-option", "-g", MARK, KEY])
    if dry:
        return "set", ("tmux prefix2 backtick already on %s" % where) if not steps else dry_line(steps)
    warn = run_steps(server, steps, dry)
    if warn:
        return "warn", warn
    return "set", "OK tmux prefix2 backtick on %s (C-b stays the prefix; backtick twice types a backtick)" % where


def taken_line(server):
    # never prefix2 without its literal: with ` bound to something else, ` twice could not type a backtick
    return ("tmux prefix2 not set: backtick in the prefix table is bound to something else (yours) on %s; "
            "unbind it and run fleet desks up for the kit's backtick prefix2" % server.socket_label())


def apply_shared(server, want, dry):
    """The default server, shared with the human's own sessions: per session, the fleet's and its group's (#684)."""
    where = "fleet session %s" % server.session
    _, glob, _, keys = server.read()
    if want == OFF:
        return off_shared(server, keys, where, dry)
    if not unset(glob):
        return "kept", "tmux prefix2 kept: %s already has prefix2 %s (yours); the kit's backtick stays off" % (
            where, glob)
    here, mark = server.session_state("=%s:" % server.session)
    if not unset(here) and not (mark == KEY and here == KEY):  # the human's prefix2 on the fleet session: hands off
        return "kept", "tmux prefix2 kept: %s already has prefix2 %s (yours); the kit's backtick stays off" % (
            where, here)
    if keys and not ours_binding(keys):
        return "kept", taken_line(server)
    steps, set_in, ours_in, theirs = [], [], [], []
    if not keys:  # the binding first, so prefix2 never goes in without it
        steps.append(["bind-key", "-N", NOTE, "-T", "prefix", KEY, *BINDING.split()])
    for sid, name in server.targets():
        here, mark = server.session_state(sid)
        if mark == KEY and here == KEY:
            ours_in.append(name)
        elif unset(here):
            steps.append(["set-option", "-t", sid, "prefix2", KEY])
            steps.append(["set-option", "-t", sid, MARK, KEY])
            set_in.append(name)
        else:
            theirs.append("%s has %s" % (name, here))
    group = server.group()
    plain = re.fullmatch(r"[A-Za-z0-9_-]+", group) is not None  # it goes into a tmux format: nothing to escape
    hooks = server.kit_hooks()
    recorded = server.out("show-options", "-gqv", HOOK_MARK) or ""
    if plain and hooks and recorded != group:  # a kit entry for another group (the fleet session was renamed): out
        steps += [["set-hook", "-gu", "%s[%d]" % (HOOK, i)] for i in sorted(hooks, reverse=True)]
        hooks = []
    if plain and not hooks:
        steps.append(["set-hook", "-ag", HOOK, hook_command(group)])
    if plain and recorded != group:
        steps.append(["set-option", "-g", HOOK_MARK, group])
    grouped = [n for n in set_in + ours_in if n != server.session]
    kept = "; kept yours: %s" % ", ".join(theirs) if theirs else ""
    if not plain:
        kept += "; no hook for sessions grouped later (group name %r has characters a tmux format can't take)" % group
    if dry:
        return "set", (("tmux prefix2 backtick already on %s" % where) + kept) if not steps else dry_line(steps)
    warn = run_steps(server, steps, dry)
    if warn:
        return "warn", warn
    also = " and %d grouped session%s (%s)" % (len(grouped), "" if len(grouped) == 1 else "s", ", ".join(grouped)) \
        if grouped else ""
    later = ", and on sessions grouped with it later" if plain else ""
    return "set", ("OK tmux prefix2 backtick on %s%s%s (C-b stays the prefix; backtick twice types a backtick)%s"
                   % (where, also, later, kept))


def off_shared(server, keys, where, dry):
    """Out with what the kit set: prefix2 and the marker in every marked session (wherever its group went), the kit's
    hook entry and its server marker, the binding."""
    steps, marked = [], False
    for sid, _name, _grp in server.sessions():
        here, mark = server.session_state(sid)
        if mark != KEY:
            continue
        marked = True
        if here == KEY:
            steps.append(["set-option", "-t", sid, "-u", "prefix2"])
        steps.append(["set-option", "-t", sid, "-u", MARK])
    hooks = server.kit_hooks()
    hook_mark = server.out("show-options", "-gqv", HOOK_MARK) or ""
    if not marked and not hooks and not hook_mark:
        return "none", "tmux prefix2 off (roles.toml tmux_prefix2); the kit set none on %s" % where
    for i in sorted(hooks, reverse=True):
        steps.append(["set-hook", "-gu", "%s[%d]" % (HOOK, i)])
    if hook_mark:
        steps.append(["set-option", "-gu", HOOK_MARK])
    if ours_binding(keys):
        steps.append(["unbind-key", "-T", "prefix", KEY])
    if dry:
        return "off", dry_line(steps)
    run_steps(server, steps, dry)
    return "off", ("OK tmux prefix2 off on %s and its group: the kit's backtick prefix2, its hook and its binding "
                   "are out" % where)


def status_line(server):
    if not server.live():
        return "tmux prefix2: no fleet tmux server running"
    here, glob, mark, keys = server.read()
    whose = "the kit's" if mark == KEY and here == KEY else "yours" if not unset(here) else "none"
    line = "tmux prefix2: %s (%s); backtick binding: %s" % (here or glob or "None", whose,
                                                             " ".join(keys.split()) or "none")
    if server.socket:
        return line
    rows = []
    for sid, name in server.targets()[1:]:
        p2, m = server.session_state(sid)
        rows.append("%s %s (%s)" % (name, p2 or glob or "None",
                                    "the kit's" if m == KEY and p2 == KEY else "yours" if not unset(p2) else "none"))
    line += "; grouped sessions: %s" % ("; ".join(rows) if rows else "none")
    line += "; session-created hook: %s" % ("the kit's" if server.kit_hooks() else "none")
    return line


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
        print(status_line(server))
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

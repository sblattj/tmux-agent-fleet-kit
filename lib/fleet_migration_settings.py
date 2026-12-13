"""Settings units of the 1.0 migration that a fleet which finished the move on an earlier 1.x still gets. Python 3.9+.

The settings the move itself turned on ran on releases up to fleet_update_migration.LAST_MOVE and are gone from this
one (#645). inbox_units() writes INBOX's accepted sources (#574), roles_units() takes the retired desks out of
roles.toml's desks line (#620). A setting that is already there is the human's choice and stays.
"""

import base64
import fcntl
import importlib
import json
import os
import re
import time

import fleet_update_migration as core


def read_text(path):
    """The text and the mode, or (None, 0o600) without a file."""
    image = core.snapshot(path)
    if image is None:
        return None, 0o600
    try:
        return base64.b64decode(image["data"]).decode("utf-8"), image["mode"]
    except UnicodeDecodeError as exc:
        raise core.Refusal(f"{path} is not UTF-8 text; correct it and run the update again") from exc


def parsed(line):
    """One log row, or None for a line a kill cut short."""
    try:
        return json.loads(line)
    except ValueError:
        return None


class InboxAccepted(core.Unit):
    """INBOX's accepted-sources list (#402), written once so that a source added to inbox.toml later waits for the
    human's yes. Without it the poll's first load would accept every source inbox.toml has by then.

    plan: sources (accepted whole: the ones in inbox.toml without a list_cmd at the move; none on a fleet that moved
    before this step existed, since its later sources can't be told apart). A list or a sources log already there is
    the human's and is never touched; undo leaves the list, which only narrows what INBOX reads.
    """

    @property
    def lists(self):
        return self.ctx.roots.target("state", "inbox-poll")

    def apply(self):
        core.mkdir_durable(self.lists)
        accepted, log = self.lists / "accepted.json", self.lists / "sources-log.jsonl"
        with open(self.lists / ".lock", "a") as lock:  # the poll's own lock (fleet_inbox_sources.locked)
            fcntl.flock(lock, fcntl.LOCK_EX)
            at = self.record.get("at")
            if at is None:
                if accepted.exists() or log.exists():
                    self.remember(kept=True)
                    return
                at = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
                self.remember(at=at)  # before the write: a retry knows the list is this step's own
            mine = {"sources": {name: at for name in self.plan["sources"]}, "conversations": {}, "declined": {},
                    "at": at, "by": "upgrade"}
            current, image = core.read_object(accepted)
            if image is None:
                core.atomic_file(accepted, core.json_bytes(mine), 0o600)
            elif current != mine:
                return  # changed by the human since: theirs, and the log row belongs to that change
            row = {"at": at, "by": "upgrade", "how": "upgrade", "source": None, "added": sorted(self.plan["sources"]),
                   "dropped": []}
            text, _ = read_text(log)
            if text is None or row not in [parsed(line) for line in text.splitlines()]:
                fd = os.open(log, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
                with os.fdopen(fd, "a", encoding="utf-8") as file:
                    cut = text is not None and text != "" and not text.endswith("\n")  # a kill's half line
                    file.write(("\n" if cut else "") + json.dumps(row, sort_keys=True) + "\n")
                    file.flush()
                    os.fsync(file.fileno())
                core.fsync_dir(self.lists)

    def done(self):
        return (self.lists / "accepted.json").exists() or (self.lists / "sources-log.jsonl").exists()


def inbox_units(ctx):
    """Added after rc.4, so a fleet that moved on rc.1 to rc.4 gets it on its next update."""
    lists = ctx.roots.target("state", "inbox-poll")
    if (lists / "accepted.json").exists() or (lists / "sources-log.jsonl").exists():
        return []
    # Planned with a fresh move (no plan yet, or one rolled back) or added to an earlier release's plan, finished or
    # not. Asked before that plan is finished, so the preview and the run that finishes it give the same answer.
    journal = core.Journal(ctx.roots)
    late = bool(journal.entries) and journal.phase != "rolled-back"
    sources = []
    if not late:
        path = os.environ.get("FLEET_INBOX_CONFIG") or str(ctx.roots.target("config", "inbox.toml"))  # as the poll reads
        try:
            cfg, _ = importlib.import_module("fleet_inbox").load_config(path)
        except Exception as exc:
            raise core.Refusal(f"{path} can't be read ({exc}); correct it and run the update again") from exc
        sources = sorted(name for name, src in cfg.items() if not src.get("list_cmd"))
    label = ("write INBOX's accepted sources: none yet, the next poll asks about each" if late else
             "write INBOX's accepted sources from inbox.toml")
    return [InboxAccepted(ctx, "inbox-accepted", label, {"sources": sources, "late": late})]


# Issue #620: roles.toml's desks line, which a 0.x box may still have with the desks 1.0 retired.
STANDS_IN = ("WATCH", "LISTEN")  # a desks line naming either one starts INBOX (fleet_desks_retired.inbox_runs)


def roles_file(ctx):
    """roles.toml in the config root, or None when $FLEET_ROLES_FILE points at another file, which is the human's."""
    path = ctx.roots.target("config", "roles.toml")
    named = importlib.import_module("fleet_roles").path()
    return path if os.path.realpath(named) == os.path.realpath(path) else None


def list_tokens(body):
    """The items of a one-line TOML list body as written (quotes and case kept), as fleet_roles._split_list splits them."""
    items, cur, quote = [], [], None
    for char in body:
        if quote:
            cur.append(char)
            if char == quote:
                quote = None
        elif char in "\"'":
            quote = char
            cur.append(char)
        elif char == ",":
            items.append("".join(cur).strip())
            cur = []
        else:
            cur.append(char)
    items.append("".join(cur).strip())
    if items and items[-1] == "":
        items.pop()  # a trailing comma
    return items


def desks_line(text, path, key="desks"):
    """(index, line without its end) of the top-level KEY line (desks or night_desks), or None. Refuses a file
    `fleet roles check` refuses."""
    roles = importlib.import_module("fleet_roles")
    try:
        doc = roles.parse(text)
        roles.validate(doc)
    except roles.RolesError as exc:
        raise core.Refusal(f"{path}: {exc}; correct it (fleet roles check) and run the update again") from exc
    if key not in doc["top"]:
        return None
    index = doc["top"][key][1] - 1
    return index, text.splitlines()[index]


def without_retired(line, key="desks"):
    """(the KEY line without the retired desks, the names dropped, INBOX put in). In a desks line INBOX takes the place
    of the first WATCH or LISTEN when the line does not name it, so the same desks start; a night_desks line gets no
    INBOX, which runs through the night on 1.x unless the line names it (#587). The comment and spacing stay."""
    roles = importlib.import_module("fleet_roles")
    retired = importlib.import_module("fleet_desks_retired").RETIRED
    code = roles._strip_comment(line)
    lead = len(line) - len(line.lstrip())
    if line[lead:lead + len(code)] != code or not code.endswith("]") or "[" not in code:
        raise core.Refusal(f"roles.toml: can't read its {key} line; take out " + ", ".join(retired) + " by hand and run "
                           "the update again")
    start = code.index("[") + 1
    body = code[start:-1]
    tokens = list_tokens(body)
    names = [str(roles._scalar(token, 0, key)).upper() for token in tokens]
    inbox = key == "desks" and "INBOX" not in names and any(name in STANDS_IN for name in names)
    kept, dropped = [], []
    for token, name in zip(tokens, names):
        if name not in retired:
            kept.append(token)
            continue
        dropped.append(name)
        if inbox and name in STANDS_IN and not any(t[1:-1] == "INBOX" for t in kept):
            kept.append(token[0] + "INBOX" + token[0])
    inner = body[:len(body) - len(body.lstrip())] + ", ".join(kept) + ("," if body.rstrip().endswith(",") else "") + \
        body[len(body.rstrip()):]
    new = code[:start] + inner + "]"
    return line[:lead] + new + line[lead + len(code):], dropped, inbox


def with_line(text, index, line):
    lines = text.splitlines(keepends=True)
    end = lines[index][len(lines[index].rstrip("\r\n")):]
    lines[index] = line + end
    return "".join(lines)


class RolesDesks(core.Unit):
    """Takes the retired desks out of roles.toml's desks line (#620), or its night_desks line (#587). Only that line
    changes. The whole earlier file is
    kept in this unit's private directory next to the migration backup, and an undo puts the earlier line back while the
    line is still the one this unit wrote; a line the human changed since is theirs and stays.

    plan: key (desks or night_desks), before, after (the line), dropped (the names taken out), inbox (INBOX was put in).
    """

    @property
    def path(self):
        return self.ctx.roots.target("config", "roles.toml")

    @property
    def line_key(self):
        return self.plan.get("key", "desks")

    def current(self):
        """(text, mode, index, KEY line), or (None, mode, None, None) without a file or that line."""
        text, mode = read_text(self.path)
        found = desks_line(text, self.path, self.line_key) if text is not None else None
        return (text, mode, *found) if found else (text, mode, None, None)

    def note(self):
        more = "; INBOX takes the place of WATCH and LISTEN, so the same desks start" if self.plan["inbox"] else ""
        return (f"roles.toml {self.line_key}: took out {', '.join(self.plan['dropped'])}, retired in 1.0{more}; the earlier file is "
                f"{self.record.get('saved', 'in the migration backup')}")

    def preflight(self):
        line = self.current()[3]
        if line != self.plan["before"] and not (self.started and line == self.plan["after"]):
            raise core.Refusal(f"{self.path}: the {self.line_key} line changed since the update looked at it; run the update "
                               "again")

    def apply(self):
        text, mode, index, line = self.current()
        if line == self.plan["after"]:
            return
        if line != self.plan["before"]:
            raise core.Refusal(f"{self.path}: the {self.line_key} line changed since the update looked at it; run the update "
                               "again")
        if "saved" not in self.record:
            saved = self.ctx.private(self) / "roles.toml"
            core.atomic_file(saved, text.encode("utf-8"), 0o600)
            self.remember(saved=str(saved))
        new = with_line(text, index, self.plan["after"])
        if desks_line(new, self.path, self.line_key)[1] != self.plan["after"]:
            raise core.Refusal(f"{self.path}: can't rewrite its {self.line_key} line; take out {', '.join(self.plan['dropped'])} "
                               "by hand and run the update again")
        core.atomic_file(self.path, new.encode("utf-8"), mode)

    def done(self):
        return self.current()[3] == self.plan["after"]

    def undo(self):
        text, mode, index, line = self.current()
        if line == self.plan["after"]:
            core.atomic_file(self.path, with_line(text, index, self.plan["before"]).encode("utf-8"), mode)

    def undone(self):
        return self.current()[3] != self.plan["after"]


def roles_units(ctx):
    """Added after 1.0.0 (#620, #587), so a fleet that already moved gets them on its next update: one unit for the
    desks line and one for the night_desks line, each when its line names a retired desk."""
    path = roles_file(ctx)
    text = read_text(path)[0] if path else None
    if text is None:
        return []
    roles = importlib.import_module("fleet_roles")
    units = []
    for key, unit_key in (("desks", "roles-desks"), ("night_desks", "roles-night-desks")):
        found = desks_line(text, path, key)
        if not found:
            continue
        after, dropped, inbox = without_retired(found[1], key)
        if not dropped:
            continue
        old, new = roles.parse(text), roles.parse(with_line(text, found[0], after))
        kept = [d for d in roles.validate(old)[key] if d not in dropped] + (["INBOX"] if inbox else [])
        want = [d for d in roles.DESKS if d in kept] if key == "desks" else kept  # validate sorts desks, not night_desks
        if roles.validate(new).get(key) != want or \
                {**old, "top": {**old["top"], key: None}} != {**new, "top": {**new["top"], key: None}}:
            raise core.Refusal(f"{path}: can't rewrite its {key} line; take out {', '.join(dropped)} by hand and run "
                               "the update again")
        label = f"take {', '.join(dropped)} out of roles.toml's {key} line" + (", INBOX in their place" if inbox else "")
        units.append(RolesDesks(ctx, unit_key, label, {"key": key, "before": found[1], "after": after,
                                                       "dropped": dropped, "inbox": inbox}))
    return units


# Issue #644: roles.toml deska_burn_pane, which puts the burn pane where ROUTE sits in deskA (lib/fleet_desk_layout.py).
BURN_KEY = "deska_burn_pane"
# Issue #659: the pane is the info pane now and deska_info_pane its key's new name. The unit keeps writing the old
# name, which still works, so a box that took this unit has nothing to rename; a deska_info_pane the human set is theirs.
INFO_KEY = "deska_info_pane"
BURN_LINE = 'deska_burn_pane = "on"  # issue #644: the burn pane in ROUTE\'s deskA spot, ROUTE in window hidden-route'


def with_burn_line(text):
    """TEXT with BURN_LINE among the top-level keys: before the first [table] header, else at the end."""
    lines = text.splitlines(keepends=True)
    for index, line in enumerate(lines):
        if re.match(r"[ \t]*\[", line):
            return "".join(lines[:index]) + BURN_LINE + "\n" + "".join(lines[index:])
    return text + ("" if not text or text.endswith("\n") else "\n") + BURN_LINE + "\n"


class RolesBurnPane(core.Unit):
    """Adds the line deska_burn_pane = "on" to roles.toml (#644), or writes a roles.toml with only that line. Only that
    line changes, so a unit before it that rewrites another line of the same file (roles_units) keeps its work. The
    earlier file is kept in this unit's private directory next to the migration backup. An undo takes out only the line
    it wrote (and the file it wrote, when that line is all that is left); a deska_burn_pane the human set is theirs.

    plan: created (no roles.toml when the update looked).
    """

    @property
    def path(self):
        return self.ctx.roots.target("config", "roles.toml")

    def current(self):
        """(text, mode, ours: the line this unit writes is there, theirs: another deska_burn_pane line is)."""
        text, mode = read_text(self.path)
        if text is None:
            return None, mode, False, False
        ours = BURN_LINE in text.splitlines()
        roles = importlib.import_module("fleet_roles")
        try:
            top = roles.parse(text)["top"]
            theirs = not ours and (BURN_KEY in top or INFO_KEY in top)
        except roles.RolesError as exc:
            raise core.Refusal(f"{self.path}: {exc}; correct it (fleet roles check) and run the update again") from exc
        return text, mode, ours, theirs

    def note(self):
        earlier = self.record.get("saved", "in the migration backup") if not self.plan.get("created") else "none"
        return (f'roles.toml: deska_burn_pane = "on", so the burn pane sits in ROUTE\'s deskA spot and ROUTE in window '
                f'{"hidden-route"} (prefix R or fleet desks layout swap-route swaps them; "off" puts ROUTE back); the '
                f"earlier file is {earlier}")

    def preflight(self):
        self.current()

    def apply(self):
        text, mode, ours, theirs = self.current()
        if ours or theirs:
            return
        if text is None:
            core.mkdir_durable(self.path.parent)
        elif "saved" not in self.record:
            saved = self.ctx.private(self) / "roles.toml"
            core.atomic_file(saved, text.encode("utf-8"), 0o600)
            self.remember(saved=str(saved))
        core.atomic_file(self.path, with_burn_line(text or "").encode("utf-8"), mode)

    def done(self):
        _, _, ours, theirs = self.current()
        return ours or theirs

    def undo(self):
        text, mode, ours, _ = self.current()
        if not ours:
            return
        lines = text.splitlines(keepends=True)
        rest = "".join(line for line in lines if line.rstrip("\r\n") != BURN_LINE)
        if not rest and self.plan.get("created"):
            os.unlink(self.path)
            core.fsync_dir(self.path.parent)
        else:
            core.atomic_file(self.path, rest.encode("utf-8"), mode)

    def undone(self):
        return not self.current()[2]


def burn_units(ctx):
    """Added after 1.0.5 (#644): one unit that turns the deskA burn pane on, unless roles.toml already says
    deska_burn_pane (the human's choice, on or off) or $FLEET_ROLES_FILE names another file."""
    path = roles_file(ctx)
    if path is None:
        return []
    text = read_text(path)[0]
    roles = importlib.import_module("fleet_roles")
    try:
        doc = roles.parse(text or "")
        old = roles.validate(doc)
    except roles.RolesError as exc:
        raise core.Refusal(f"{path}: {exc}; correct it (fleet roles check) and run the update again") from exc
    if BURN_KEY in doc["top"] or INFO_KEY in doc["top"]:
        return []
    after = with_burn_line(text or "")
    new = roles.validate(roles.parse(after))
    pane = (BURN_KEY, INFO_KEY)  # issue #659: the two names of one setting resolve together
    if new.get(BURN_KEY) != "on" or {k: v for k, v in new.items() if k not in pane} != {
            k: v for k, v in old.items() if k not in pane}:
        raise core.Refusal(f"{path}: can't add {BURN_KEY} = \"on\"; add it by hand at the top of the file and run the "
                           "update again")
    return [RolesBurnPane(ctx, "roles-burn-pane", 'put the burn pane in ROUTE\'s deskA spot (roles.toml '
                          'deska_burn_pane = "on"; "off" puts ROUTE back)', {"created": text is None})]


# Issue #647: backtick as the fleet tmux server's second prefix (lib/fleet_tmux_prefix2.py). fleet desks up applies it on
# every run; this unit applied it once, on the first update after 1.0.6. Since #684 the end of every applied update
# applies it as well (fleet_update_migration.prefix2_on), so a later prefix2 fix reaches a live server too.
class TmuxPrefix2(core.Unit):
    """Applies roles.toml tmux_prefix2 (default `) to the live fleet tmux server: prefix2 ` and ` bound to send-prefix
    -2, unless the human set a prefix2 there (theirs stays). No file changes. No server running: nothing to do, done.
    An undo takes out only what this unit set (record: set).

    plan: want (` or off, roles.toml as the update read it).
    """

    def prefix2(self):
        return importlib.import_module("fleet_tmux_prefix2")

    def server(self):
        def run(argv):
            try:
                return self.ctx.run(argv, 10)
            except FileNotFoundError as exc:
                return 127, "", str(exc)
        return self.prefix2().Server(self.ctx.socket, self.ctx.session, run=run)

    def state(self):
        """None without a live fleet server, else (prefix2 where the kit sets it, global prefix2, marker, binding)."""
        server = self.server()
        return server.read() if server.live() else None

    def note(self):
        return self.record.get("line", "tmux prefix2 left as it was")

    def apply(self):
        """Best effort: a convenience key must never stop an update (fleet desks up sets it again on every run), so a
        tmux that fails or keeps nothing gives a WARN note, not a refusal."""
        try:
            status, line = self.prefix2().apply(self.server(), self.plan["want"])
            if not self.matches():
                status, line = "warn", ("WARN tmux prefix2 not confirmed on the fleet server; fleet desks up sets it "
                                        "again")
        except Exception as exc:  # a tmux that can't be read or run
            status, line = "warn", f"WARN tmux prefix2 not applied ({exc}); fleet desks up sets it again"
        self.remember(line=line, set=bool(self.record.get("set")) or (status == "set" and self.plan["want"] != "off"))

    def done(self):
        return "line" in self.record or self.matches()

    def matches(self):
        state = self.state()
        if state is None:
            return True
        here, glob, mark, keys = state
        p2 = self.prefix2()
        if self.plan["want"] == p2.OFF:
            return mark != p2.KEY
        if mark == p2.KEY and here == p2.KEY:
            return True
        theirs = not p2.unset(here) or (not self.ctx.socket and not p2.unset(glob))  # the human's prefix2 stays
        taken = bool(keys) and not p2.ours_binding(keys)  # a backtick bound to something else: no prefix2 (#647)
        return theirs or taken

    def undo(self):
        if self.record.get("set"):
            try:
                self.prefix2().apply(self.server(), self.prefix2().OFF)
            except Exception:  # best effort, as apply
                pass

    def undone(self):
        if not self.record.get("set"):
            return True
        try:
            state = self.state()
        except Exception:  # best effort, as apply
            return True
        return state is None or state[2] != self.prefix2().KEY


def prefix2_units(ctx):
    """Added after 1.0.6 (#647): one unit that puts roles.toml tmux_prefix2 on the live fleet tmux server."""
    roles = importlib.import_module("fleet_roles")
    want = roles.resolve("tmux_prefix2", settings=ctx.roles())[0] or "`"
    label = ("set tmux prefix2 to backtick on the live fleet server (roles.toml tmux_prefix2; \"off\" takes it out)"
             if want != "off" else "take the kit's tmux prefix2 off the live fleet server (roles.toml tmux_prefix2 = \"off\")")
    return [TmuxPrefix2(ctx, "tmux-prefix2", label, {"want": want})]

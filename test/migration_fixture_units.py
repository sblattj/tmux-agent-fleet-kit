"""Fixture units for tests that reach the migration's journal, lock, backup and rollback through a first plan (#645).

This release has no units for the move from 0.x and refuses that move (fleet_update_migration.FIRST_MOVE). A test sets
FIRST_MOVE to True and lists this module in UNIT_MODULES: in-process tests patch both, a kit tree that a subprocess runs
gets them from first_move_tree(). Settings files, as the 1.0 move wrote them: a key is added only when it is
missing, and an undo takes out only the keys that still have the value this unit added. Five, so that a
rollback has more than ten writes for the stop tests.
"""
from pathlib import Path
import re
import shutil

import fleet_update_migration as core

FILES = (("browser-jobs", "turn browser jobs on", "config", "browser-jobs.json", {"enabled": True}),
         ("pr-schedule", "set the PR poll interval", "state", "pr-poller/schedule.json", {"intervalSec": 180}),
         ("live-calls", "send live calls to INBOX", "state", "live-nudge.json", {"inbox": True}),
         ("pr-lanes", "turn the PR lanes on", "state", "pr-lanes.json", {"state": "on"}),
         ("inbox-switches", "turn INBOX's mail switch on", "config", "inbox-switches.json", {"mail": True}))
NAME = Path(__file__).stem


def first_move_tree(lib, modules=None):
    """Make the kit tree whose lib/ is LIB move a 0.x fleet with these units: this file goes into LIB, and its engine
    gets FIRST_MOVE = True and UNIT_MODULES = MODULES (default: this module before the release's own entries)."""
    lib = Path(lib)
    shutil.copy(__file__, lib / Path(__file__).name)
    engine = lib / "fleet_update_migration.py"
    source, count = re.subn(r"(?m)^FIRST_MOVE = False$", "FIRST_MOVE = True", engine.read_text())
    assert count == 1, "FIRST_MOVE = False is not in " + str(engine)
    if modules is None:
        modules = (NAME, *core.UNIT_MODULES)
    source = with_modules(source, modules)
    engine.write_text(source)


def with_modules(source, modules):
    """The engine's SOURCE with UNIT_MODULES = MODULES, written as the engine writes it: each entry in double quotes and
    followed by a comma, so that a test can take one out with a plain match."""
    line = "UNIT_MODULES = (" + "".join(f'"{name}", ' for name in modules).rstrip() + ")"
    source, count = re.subn(r"(?ms)^UNIT_MODULES = \(.*?\)$", lambda _: line, source)
    assert count == 1, "UNIT_MODULES is not in the engine"
    return source


class Setting(core.Unit):
    """plan: root, name, add (the keys)."""

    @property
    def path(self):
        return self.ctx.roots.target(self.plan["root"], self.plan["name"])

    def read(self):
        return core.read_object(self.path)

    def missing(self, doc):
        return {key: value for key, value in self.plan["add"].items() if key not in doc}

    def preflight(self):
        self.read()

    def apply(self):
        doc, image = self.read()
        if "added" not in self.record:
            self.remember(created=image is None, added=self.missing(doc))
        add = self.missing(doc)
        if add:
            core.atomic_file(self.path, core.json_bytes({**doc, **add}), image["mode"] if image else 0o600)

    def done(self):
        doc, image = self.read()
        return image is not None and not self.missing(doc)

    def ours(self):
        doc, image = self.read()
        return doc, image, {key: value for key, value in self.record.get("added", {}).items() if doc.get(key) == value}

    def preflight_undo(self):
        self.ours()  # a file that can't be read refuses before the first undo

    def undo(self):
        doc, image, ours = self.ours()
        if not ours:
            return
        rest = {key: value for key, value in doc.items() if key not in ours}
        if self.record.get("created") and not rest:
            core.put_image(self.path, None)
        else:
            core.atomic_file(self.path, core.json_bytes(rest), image["mode"])

    def undone(self):
        return not self.ours()[2]


def units(ctx):
    result = []
    for key, label, root, name, add in FILES:
        unit = Setting(ctx, key, label, {"root": root, "name": name, "add": add})
        doc, image = unit.read()
        if image is None or unit.missing(doc):
            result.append(unit)
    return result

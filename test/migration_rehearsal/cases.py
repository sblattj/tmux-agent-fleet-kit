"""What the rehearsal's test files share: fleets to update, the refusal check, the undo and the checks after an update.

An update rehearsal: a scratch fleet from a real old release goes to the 1.0 candidate, and nothing may be lost. Stub CLIs,
a release server in the scratch dir, no network. FLEET_REHEARSAL_CANDIDATE=<commit> tests another tree than HEAD,
FLEET_REHEARSAL_KEEP=1 leaves the scratch dir. Every failure names the part that is missing.

test_migration_rehearsal.py, _resume.py and _undo.py run in CI. They never skip: a missing tool is a failure. The cases in
test_migration_rehearsal_more.py need TAFK_REHEARSAL=all, because CI stops a file after 900 s.
"""
import itertools
import json
import os
import shutil
import subprocess
import time
import unittest

from . import checks, seed
from .fleet import LAST_0X_TAG, Fleet

WORKERS = (("w-claude", "claude"), ("w-codex", "codex"), ("w-opencode", "opencode"), ("w-parked", "claude"))


def python310():
    uv = shutil.which("uv")
    found = shutil.which("python3.10")
    if not found and uv:
        r = subprocess.run([uv, "python", "find", "--no-python-downloads", "3.10"], capture_output=True, text=True)
        found = r.stdout.strip() if r.returncode == 0 else None
    return found


class Rehearsal(unittest.TestCase):
    maxDiff = None

    def setUp(self):
        self.bad, self.t0 = [], time.monotonic()

    def check(self, step, problems):
        self.bad += ["%s: %s" % (step, p) for p in problems]
        print("%s %4.0fs %s: %s%s" % ("FAIL" if problems else "PASS", time.monotonic() - self.t0, self._testMethodName, step,
                                      "".join("\n     " + p for p in problems[:30])), flush=True)

    def verdict(self):
        self.assertFalse(self.bad, "\n" + "\n".join(self.bad))

    def claude_fleet(self, label, tag, python=None, held=seed.held, disk=0, desks="claude"):
        """Desks on Claude Code (or DESKS), workers on three CLIs, one of them parked, the human's own files, pending work.
        TAG v0.74.1 is the last 0.x (the bridge's tree), installed directly."""
        f = Fleet(label, tag, python=python)
        self.addCleanup(f.close)
        if disk:
            f.small_disk(disk)
        f.build_origin()
        if tag == LAST_0X_TAG:
            f.publish_bridge()
            self.last = f.publish_last_0x()
        f.checkout()
        own = {"home/.claude/settings.json": json.dumps({"theme": "dark", "enabledPlugins": {"mine@local": True}}, indent=4),
               "home/.claude/skills/mine/SKILL.md": "my own skill\n", "home/.claude/CLAUDE.md": "my own rules\n",
               "home/.codex/config.toml": "# mine\nmodel = \"my-model\"\n",
               "x/config/opencode/plugins/mine.js": "export const Mine = async () => ({})\n"}
        if desks == "kiro":  # the human's own Kiro steering and MCP server, next to the ones the installer adds
            own["home/.kiro/steering/mine.md"] = "my own steering\n"
            own["home/.kiro/settings/mcp.json"] = json.dumps({"mcpServers": {"mine": {"command": "mine"}}}, indent=2)
        if desks != "claude":  # INBOX, which the update starts, follows the desks' CLI
            own["config/roles.toml"] = '[cli]\ndesks = "%s"\n' % desks
        if desks == "opencode":
            # a desk window takes the size of the terminal attached to it; this server has none, so tmux's 80x24 would
            # leave 39-column desks, narrower than any screen the OpenCode idle check calls idle (it says it can't tell)
            own["home/.tmux.conf"] = "set -g default-size 200x50\n"
        for name, text in own.items():
            p = f.tmp / name
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(text)
        f.run("bash", f.kit / "install/claude.sh", "--prefix", f.tmp / "prefix", "--no-desks")
        if desks == "opencode":
            # 0.x installers write ~/.config/opencode while opencode and the launcher read $XDG_CONFIG_HOME/opencode
            # (#555), so 0.x OpenCode desks have their role agents only where the two are one dir
            f.env["XDG_CONFIG_HOME"] = str(f.home / ".config")
        if desks != "claude":
            f.run("bash", f.kit / ("install/%s.sh" % desks), "--prefix", f.tmp / "prefix", "--no-desks")
        if desks == "opencode":
            f.opencode_desks()
        f.fleet("desks", "up", "--no-proof", "--dir", f.work, "--cli", desks, timeout=300)
        if desks == "opencode":
            f.opencode_sessions(seed.KEPT + seed.RETIRED)
        if desks == "agy":
            f.agy_sessions(seed.KEPT + seed.RETIRED)
        if desks == "kiro":
            f.kiro_sessions(seed.KEPT + seed.RETIRED)
        for name, cli in WORKERS:
            f.fleet("launch", "--no-proof", "--dir", f.work, "--cli", cli, name, "prompt", "Do the thing.")
        f.fleet("park", "w-parked", "--no-compact")
        self.check("%s desks run on %s" % (tag, desks), ["%s runs on %s" % (d, (f.roster().get(d) or {}).get("cli"))
                                                        for d in seed.KEPT + seed.RETIRED
                                                        if (f.roster().get(d) or {}).get("cli", "claude") != desks])
        self.check("%s is up" % tag, checks.desks(f, seed.KEPT + seed.RETIRED + ("w-claude", "w-codex", "w-opencode")))
        seed.stays(f)
        for n in range(1, 5):
            f.fleet("pr-ledger", "record", "https://github.com/org/project/pull/%d" % n, "--lane", "w-codex")
        seed.message(f, "w-codex")
        self.items = held(f)
        self.user, self.old = checks.files(f, checks.USER_FILES), checks.files(f, checks.OLD_FILES)
        return f

    def to_bridge(self, f):
        bridge = f.publish_bridge()
        f.fleet("update", timeout=300)
        self.assertEqual(f.git(f.kit, "rev-parse", "HEAD"), bridge, "MISSING bridge: the first update didn't reach v0.74.0")
        self.unchanged(f, "v0.74.0")
        self.target = f.publish_candidate()

    def unchanged(self, f, when, burn=False):
        """BURN: True after a finished 1.0.6+ update (roles.toml gains its one deska_burn_pane line, #644), None after
        one that stopped half way, False everywhere else (see checks.without_burn)."""
        self.check(when + ": calls, draft and lane PR stay in place", checks.in_place(f))
        self.check(when + ": the human's files are the same", checks.same(self.user, f, checks.USER_FILES, burn))
        self.check(when + ": the old desks' files are the same", checks.same(self.old, f, checks.OLD_FILES))
        self.check(when + ": nothing was sent, no PR touched", checks.outside(f))
        self.check(when + ": nothing but learn sync read the feed", checks.feed(f))

    def refused(self, f, why, *words, env=None):
        """The update says no, names the words and changes nothing. It has to fetch the new release before it can look,
        and says so: git objects, the new tag and FETCH_HEAD may change, the checkout and everything else may not."""
        before = checks.everything(f)
        r = f.fleet("update", code=None, timeout=300, env=env)
        said = r.stdout + r.stderr
        self.check(why + ": refused", [] if r.returncode else ["exit 0: " + said.strip()[-300:]])
        self.check(why + ": the line names it", ["no %r in: %s" % (w, said.strip()[-600:]) for w in words if w not in said])
        self.check(why + ": no message text in the line", ["it shows seeded text"] if "seed-" in said else [])
        where = os.path.relpath(f.git(f.kit, "rev-parse", "--absolute-git-dir"), str(f.tmp))  # a submodule's is in its parent
        fetched = tuple(w % where for w in ("added %s/objects/", "added %s/refs/tags/", "added %s/FETCH_HEAD", "changed %s/FETCH_HEAD"))
        self.check(why + ": nothing changed", [c for c in checks.untouched(before, f) if not c.startswith(fetched)])
        # an update that went through leaves nothing to refuse
        self.assertNotEqual(f.git(f.kit, "rev-parse", "HEAD"), self.target, "\n".join(self.bad))

    def other_cli(self, label, tag, cli, submodule=False, python=None, roles=None):
        """Desks on a CLI whose move isn't tested: the old version keeps running and nothing changes."""
        f = Fleet(label, tag, python=python)
        self.addCleanup(f.close)
        f.build_origin()
        f.checkout(submodule=submodule)
        if roles:
            (f.config / "roles.toml").write_text(roles)
        f.run("bash", f.kit / ("install/%s.sh" % cli), "--prefix", f.tmp / "prefix", "--no-desks")
        f.fleet("desks", "up", "--no-proof", "--dir", f.work, "--cli", cli, "--only", "ROUTE,DECIDE,WATCH", timeout=300)
        self.check("%s desks on %s are up" % (tag, cli), checks.desks(f, ("ROUTE", "DECIDE", "WATCH")))
        self.check("they run on %s" % cli, ["%s runs on %s" % (n, e.get("cli")) for n, e in f.roster().items() if e.get("cli") != cli])
        return f

    def refused_for_cli(self, f, cli):
        bridge = f.publish_bridge()
        f.fleet("update", timeout=300)
        self.assertEqual(f.git(f.kit, "rev-parse", "HEAD"), bridge, "MISSING bridge: the first update didn't reach v0.74.0")
        self.target = f.publish_candidate()
        # a complete save file, so that the CLI is the only reason left
        seed.save(f, {d: [] for d in seed.RETIRED})
        self.refused(f, "%s desks" % cli, "runs on %s" % cli, "ROUTE")
        self.check("the old desks still answer", checks.desks(f, ("ROUTE", "DECIDE", "WATCH")))
        self.verdict()

    def go_back(self, f, said, commit, when):
        """Run exactly the commands that the kit printed."""
        lines = said.partition("To go back to the earlier version, run:\n")[2].splitlines()
        commands = list(itertools.takewhile(lambda ln: ln.startswith("  "), lines))
        self.check(when + ": it prints commands to go back", [] if commands else ["none in: " + said[-600:]])
        path = "%s:%s" % (f.tmp / "prefix/bin", f.env["PATH"])
        for c in commands:
            r = f.run("bash", "-c", c, code=None, env={"PATH": path})
            self.check("%s: %s" % (when, c.strip().replace(str(f.kit), "KIT")),
                       ["exit %d: %s" % (r.returncode, (r.stdout + r.stderr)[-300:])] if r.returncode else [])
        self.check(when + ": the old commit is checked out", [] if f.git(f.kit, "rev-parse", "HEAD") == commit else ["it isn't"])
        f.restarted()

    def undone(self, f=None):
        """An update to 1.0 and its undo, of F (made ready for the update) or of a claude fleet. Returns the fleet and the
        restart lines {desk: keys} its old desks got."""
        if f is None:
            f = self.claude_fleet("A", "v0.73.1")
            self.to_bridge(f)
        seed.save(f, self.items)
        bridge, roster, panes = f.git(f.kit, "rev-parse", "HEAD"), f.roster(), f.panes()
        old = (f.kit / "VERSION").read_text().strip()
        f.fleet("update", timeout=600)
        self.after(f, roster, panes, "1.0")
        r = f.run("python3", f.kit / "lib/fleet_update_migration.py", "--from", old, "--to", "1.0.0",
                  "--install-root", f.kit, "--rollback", timeout=600)
        self.go_back(f, r.stdout + r.stderr, bridge, "undo")
        self.check("undone: the old desks are back", checks.desks(f, seed.KEPT + seed.RETIRED))
        self.check("undone: INBOX is closed", checks.processes(f, "INBOX", 0))
        self.check("undone: every desk has its session", checks.sessions(roster, f, seed.KEPT + seed.RETIRED))
        self.check("undone: no desk is recorded as retired", checks.retired(f, False))
        self.check("undone: the schedule is stopped", checks.schedule(f, False))
        self.check("undone: lanes go on", checks.lanes(roster, panes, f, [n for n, _ in WORKERS]))
        keys, bad = checks.restart_lines(self.old, f)
        self.check("undone: the old desks' inboxes only got the restart's line", bad)
        self.old = {**checks.files(f, checks.OLD_FILES), **{k: v for k, v in self.old.items() if not k.endswith(".jsonl") or "/inbox/" not in k}}
        self.unchanged(f, "undone")
        self.check("undone: desks answer a message", checks.answers(f, seed.KEPT))
        return f, keys

    def after(self, f, roster, panes, when, inbox=True):
        want = seed.DESKS_10 if inbox else seed.KEPT
        self.check(when + ": the desks are the 1.0 set", checks.desks(f, want, gone=seed.RETIRED + (() if inbox else ("INBOX",))))
        self.check(when + ": INBOX runs %s" % ("once" if inbox else "nowhere"), checks.processes(f, "INBOX", int(inbox)))
        self.check(when + ": kept and closed desks have their sessions", checks.sessions(roster, f, seed.KEPT + seed.RETIRED))
        self.check(when + ": the old desks are recorded as retired", checks.retired(f))
        self.check(when + ": the schedule runs", checks.schedule(f))
        self.check(when + ": lanes go on", checks.lanes(roster, panes, f, [n for n, _ in WORKERS]))
        self.unchanged(f, when, burn=True)
        self.check(when + ": one read-back message per desk", checks.read_back(f, self.items, inbox))
        self.check(when + ": the receipt counts the seeds", checks.receipt(f, self.items))

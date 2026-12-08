#!/usr/bin/env python3
"""Update rehearsal: a scratch fleet from a real old release goes to the 1.0 candidate, and nothing may be lost.

Each test builds its own fleet (test/migration_rehearsal), so run_all.py can split this file by method. Stub CLIs, a
release server in the scratch dir, no network. FLEET_REHEARSAL_CANDIDATE=<commit> tests another tree than HEAD,
FLEET_REHEARSAL_KEEP=1 leaves the scratch dir. Every failure names the part that is missing.
"""
import copy
import json
import os
import random
import shutil
import subprocess
import sys
import time
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from migration_rehearsal import checks, seed  # noqa: E402
from migration_rehearsal.fleet import Fleet  # noqa: E402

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

    def claude_fleet(self, label, tag, python=None, held=seed.held):
        """Desks on Claude Code, workers on three CLIs, one of them parked, the human's own files, pending work."""
        f = Fleet(label, tag, python=python)
        self.addCleanup(f.close)
        f.build_origin()
        f.checkout()
        own = {"home/.claude/settings.json": json.dumps({"theme": "dark", "enabledPlugins": {"mine@local": True}}, indent=4),
               "home/.claude/skills/mine/SKILL.md": "my own skill\n", "home/.claude/CLAUDE.md": "my own rules\n",
               "home/.codex/config.toml": "# mine\nmodel = \"my-model\"\n",
               "x/config/opencode/plugins/mine.js": "export const Mine = async () => ({})\n"}
        for name, text in own.items():
            p = f.tmp / name
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(text)
        f.run("bash", f.kit / "install/claude.sh", "--prefix", f.tmp / "prefix", "--no-desks")
        f.fleet("desks", "up", "--no-proof", "--dir", f.work, "--cli", "claude", timeout=300)
        for name, cli in WORKERS:
            f.fleet("launch", "--no-proof", "--dir", f.work, "--cli", cli, name, "prompt", "Do the thing.")
        f.fleet("park", "w-parked", "--no-compact")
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

    def unchanged(self, f, when):
        self.check(when + ": calls, draft and lane PR stay in place", checks.in_place(f))
        self.check(when + ": the human's files are the same", checks.same(self.user, f, checks.USER_FILES))
        self.check(when + ": the old desks' files are the same", checks.same(self.old, f, checks.OLD_FILES))
        self.check(when + ": nothing was sent, no PR touched", checks.outside(f))
        self.check(when + ": the feed script didn't run", ["it ran"] if (f.log / "feed.txt").exists() else [])

    def refused(self, f, why, *words, fetched=False):
        """The update says no, names the words and changes nothing. fetched: an already released updater gets the new
        tag before it looks, so new git objects and that tag are allowed; the checkout and everything else aren't."""
        before = checks.everything(f)
        r = f.fleet("update", code=None, timeout=300)
        said = r.stdout + r.stderr
        self.check(why + ": refused", [] if r.returncode else ["exit 0: " + said.strip()[-300:]])
        self.check(why + ": the line names it", ["no %r in: %s" % (w, said.strip()[-600:]) for w in words if w not in said])
        self.check(why + ": no message text in the line", ["it shows seeded text"] if "seed-" in said else [])
        changed = checks.untouched(before, f)
        if fetched:
            changed = [c for c in changed if not c.startswith(("added kit/.git/objects/", "added kit/.git/refs/tags/",
                                                               "added kit/.git/FETCH_HEAD"))]
        self.check(why + ": nothing changed", changed)
        # an update that went through leaves nothing to refuse
        self.assertNotEqual(f.git(f.kit, "rev-parse", "HEAD"), self.target, "\n".join(self.bad))

    def test_a_refused_without_a_complete_save_file(self):
        f = self.claude_fleet("A", "v0.73.1")
        self.to_bridge(f)
        before = checks.everything(f)
        time.sleep(3)
        self.check("control: an idle fleet doesn't change by itself", checks.untouched(before, f))
        self.refused(f, "no save file", str(seed.save_path(f)))
        for desk, rows in self.items.items():
            for i, row in enumerate(rows):
                if row["source"] != "session":
                    less = copy.deepcopy(self.items)
                    del less[desk][i]
                    seed.save(f, less)
                    self.refused(f, "%s %s not saved" % (desk, row["kind"]), row["source"])
        seed.save(f, self.items, age_min=125)
        self.refused(f, "save file too old", str(seed.save_path(f)))
        seed.save(f, self.items)
        self.refused(f, "a message after the save", seed.message(f, "WATCH", "seed-late"))
        self.verdict()

    def test_a_update_with_a_save_file(self):
        f = self.claude_fleet("A", "v0.73.1")
        self.to_bridge(f)
        seed.save(f, self.items)
        roster, panes, saved = f.roster(), f.panes(), seed.save_path(f).read_bytes()
        f.fleet("update", timeout=600)
        self.assertEqual(f.git(f.kit, "rev-parse", "HEAD"), self.target)
        self.after(f, roster, panes, "1.0")
        self.check("1.0: the save file is the same", [] if seed.save_path(f).read_bytes() == saved else ["it changed"])
        before = checks.everything(f)
        f.fleet("update", timeout=300)
        self.check("a second update does nothing", checks.untouched(before, f))
        self.check("1.0: desks answer a message", checks.answers(f, seed.DESKS_10))
        self.verdict()

    def test_a_killed_and_resumed(self):
        """kill -9 of the update and its worker at random moments, several times, then one update to the end."""
        rnd = int(os.environ.get("FLEET_REHEARSAL_SEED") or 670)
        rng, f = random.Random(rnd), self.claude_fleet("A", "v0.73.1")
        self.to_bridge(f)
        seed.save(f, self.items)
        roster, panes, kills = f.roster(), f.panes(), []
        for _ in range(6):
            p = f.start("update")
            wait = rng.uniform(0.5, 12)
            try:
                p.wait(wait)
                break  # it got to its end before the kill
            except subprocess.TimeoutExpired:
                kills.append("%.1fs, journal: %s" % (wait, seed.read_json(
                    f.state / "migration-1.0/journal.json", {}).get("phase")))
                f.kill_updates(p)
        print("seed %d, killed after: %s" % (rnd, "; ".join(kills) or "never"), flush=True)
        self.check("seed %d: at least one kill hit the migration itself" % rnd,
                   [] if any("applying" in k for k in kills) else ["no kill while the journal said applying: %s" % kills])
        f.fleet("update", timeout=600)
        self.after(f, roster, panes, "seed %d, resumed" % rnd)
        self.verdict()

    def test_a_undo_and_forward_again(self):
        f = self.claude_fleet("A", "v0.73.1")
        self.to_bridge(f)
        seed.save(f, self.items)
        bridge, roster, panes = f.git(f.kit, "rev-parse", "HEAD"), f.roster(), f.panes()
        f.fleet("update", timeout=600)
        self.after(f, roster, panes, "1.0")
        f.run("python3", f.kit / "lib/fleet_update_migration.py", "--from", "0.74.0", "--to", "1.0.0",
              "--install-root", f.kit, "--rollback", timeout=600)
        f.git(f.kit, "reset", "-q", "--hard", bridge)
        self.check("undone: the old desks are back", checks.desks(f, seed.KEPT + seed.RETIRED))
        self.check("undone: every desk has its session", checks.sessions(roster, f, seed.KEPT + seed.RETIRED))
        self.check("undone: lanes go on", checks.lanes(roster, panes, f, [n for n, _ in WORKERS]))
        self.unchanged(f, "undone")
        self.check("undone: desks answer a message", checks.answers(f, seed.KEPT))
        seed.save(f, self.items)
        f.fleet("update", timeout=600)
        self.check("forward again: the desks are the 1.0 set", checks.desks(f, seed.DESKS_10, gone=seed.RETIRED))
        self.unchanged(f, "forward again")
        self.verdict()

    def test_e_local_commits_and_stopped_desks(self):
        py = python310()
        print("python: %s" % (py or "no 3.10 here, using %s" % sys.version.split()[0]), flush=True)
        f = self.claude_fleet("E", "v0.70.1", python=py, held=seed.held_by_stopped_desks)
        for d in ("WATCH", "LEARN"):
            f.tmux("kill-pane", "-t", f.roster()[d]["pane"])
        f.git(f.kit, "checkout", "-q", "-b", "our-changes")
        for n in (1, 2):
            (f.kit / ("local-%d.txt" % n)).write_text("ours\n")
            f.git(f.kit, "add", "local-%d.txt" % n)
            f.git(f.kit, "commit", "-q", "-m", "local change %d" % n)
        ours = f.git(f.kit, "rev-parse", "HEAD")
        self.target = f.publish_bridge()
        self.refused(f, "two local commits", "diverged", fetched=True)
        # what the refusal asks for, in the form that keeps the commits: they stay on their branch
        f.git(f.kit, "checkout", "-q", "-B", "main", "v0.70.1")
        self.to_bridge(f)
        self.check("v0.74.0: the local commits are still on their branch",
                   [] if f.git(f.kit, "rev-parse", "our-changes") == ours else ["our-changes moved"])
        self.refused(f, "no save file", str(seed.save_path(f)))
        seed.save(f, self.items)
        roster, panes = f.roster(), f.panes()
        f.fleet("update", timeout=600)
        self.assertEqual(f.git(f.kit, "rev-parse", "HEAD"), self.target)
        self.after(f, roster, panes, "1.0")
        self.check("1.0: the local commits are still on their branch",
                   [] if f.git(f.kit, "rev-parse", "our-changes") == ours else ["our-changes moved"])
        self.verdict()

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

    def test_b_kiro_desks_are_refused(self):
        self.refused_for_cli(self.other_cli("B", "v0.71.0", "kiro", roles='[cli]\ndesks = "kiro"\n'), "kiro")

    def test_c_agy_desks_in_a_submodule_are_refused(self):
        self.refused_for_cli(self.other_cli("C", "v0.73.0", "agy", submodule=True), "agy")

    def test_d_opencode_desks_are_refused(self):
        self.refused_for_cli(self.other_cli("D", "v0.73.1", "opencode"), "opencode")

    def test_f_codex_desks_are_refused(self):
        self.refused_for_cli(self.other_cli("F", "v0.73.1", "codex"), "codex")

    def test_f_direct_jump_of_untested_desks(self):
        """v0.73.1's own updater has no look ahead: it moves the kit first. What it leaves has to be a way back."""
        f = self.other_cli("F", "v0.73.1", "codex")
        old, panes = f.git(f.kit, "rev-parse", "HEAD"), f.panes()
        f.publish_bridge()
        self.target = f.publish_candidate()
        seed.save(f, {d: [] for d in seed.RETIRED})
        r = f.fleet("update", code=None, timeout=300)
        said = r.stdout + r.stderr
        print("direct jump: exit %d, kit moved: %s\n%s" % (r.returncode, f.git(f.kit, "rev-parse", "HEAD") != old, said[-3000:]), flush=True)
        self.check("the refusal names the CLI", [] if "runs on codex" in said else [said.strip()[-600:]])
        self.check("no desk was closed or restarted", [] if f.panes() == panes else ["panes changed"])
        self.verdict()

    def after(self, f, roster, panes, when):
        self.check(when + ": the desks are the 1.0 set", checks.desks(f, seed.DESKS_10, gone=seed.RETIRED))
        self.check(when + ": kept desks have their sessions", checks.sessions(roster, f, seed.KEPT))
        self.check(when + ": lanes go on", checks.lanes(roster, panes, f, [n for n, _ in WORKERS]))
        self.unchanged(f, when)
        self.check(when + ": one read-back message per desk", checks.read_back(f, self.items))
        self.check(when + ": the receipt counts the seeds", checks.receipt(f, self.items))


if __name__ == "__main__":
    unittest.main(verbosity=2)

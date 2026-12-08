#!/usr/bin/env python3
"""Update rehearsal: a scratch fleet from a real old release goes to the 1.0 candidate, and nothing may be lost.

Each test builds its own fleet (test/migration_rehearsal), so run_all.py can split this file by method. Stub CLIs, a
release server in the scratch dir, no network. FLEET_REHEARSAL_CANDIDATE=<commit> tests another tree than HEAD,
FLEET_REHEARSAL_KEEP=1 leaves the scratch dir. Every failure names the part that is missing.
"""
import copy
import itertools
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

    def claude_fleet(self, label, tag, python=None, held=seed.held, disk=0):
        """Desks on Claude Code, workers on three CLIs, one of them parked, the human's own files, pending work."""
        f = Fleet(label, tag, python=python)
        self.addCleanup(f.close)
        if disk:
            f.small_disk(disk)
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

    def saved_by_the_steps(self, f):
        """The steps the agents follow on the old kit: unpack 1.0 next to it, look what is open, save it, compare."""
        tree = f.tmp / "unpacked/kit"
        tree.parent.mkdir(mode=0o700)
        f.run("git", "clone", "-q", "--depth", "1", "--branch", "v1.0.0", f.git(f.kit, "remote", "get-url", "origin"), tree)
        self.assertEqual(f.git(tree, "rev-parse", "HEAD"), self.target)
        tool = tree / "lib/fleet_migration_save.py"
        self.assertTrue(tool.exists(), "MISSING save module: no lib/fleet_migration_save.py in the candidate")

        def look(*args):
            return f.run("python3", "-B", tool, "check", *args, code=None)

        def keys(said):
            return sorted(tuple(ln.split(" ", 2)) for ln in said.splitlines() if ln.startswith(seed.RETIRED))
        want = sorted((desk, row["kind"], key) for desk, rows in self.items.items() for row in rows
                      if row["source"] != "session"
                      for key in ([row["source"]] if isinstance(row["source"], str) else row["source"]))
        before = checks.everything(f)
        r = look()
        self.check("steps: the check says no before anything is saved", [] if r.returncode else ["exit 0"])
        got = keys(r.stdout)
        self.check("steps: the check finds the seeded work and nothing else",
                   ["not found: %s %s %s" % k for k in want if k not in got] +
                   ["not seeded: %s %s %s" % k for k in got if k not in want])
        self.check("steps: no message text without --raw", ["it shows seeded text"] if "seed-" in r.stdout + r.stderr else [])
        raw = look("--desk", "LEARN", "--raw").stdout
        self.check("steps: --raw shows the desk's messages", [] if "seed-message" in raw else [raw[-300:]])
        if any("#line:" in k for d, _, k in want if d == "LEARN"):
            self.check("steps: --raw shows the damaged line", [] if "cut off in the mid" in raw else [raw[-300:]])
        self.check("steps: looking changes nothing", checks.untouched(before, f))
        seed.save(f, self.items)
        r = look()
        self.check("steps: with everything saved the check says ok",
                   [] if r.returncode == 0 and "ok: the update would accept" in r.stdout else [(r.stdout + r.stderr)[-600:]])
        late = seed.message(f, "BROWSE", "seed-late")
        r = look()
        self.check("steps: a message after the save is named, and only that one",
                   [] if r.returncode and keys(r.stdout) == [("BROWSE", "message", late)] else [(r.stdout + r.stderr)[-600:]])

    def test_a_save_steps(self):
        f = self.claude_fleet("A", "v0.73.1")
        self.to_bridge(f)
        self.saved_by_the_steps(f)
        self.verdict()

    def test_e_save_steps(self):
        f = self.claude_fleet("E", "v0.70.1", python=python310(), held=seed.held_by_stopped_desks)
        for d in ("WATCH", "LEARN"):
            f.tmux("kill-pane", "-t", f.roster()[d]["pane"])
        self.to_bridge(f)
        self.saved_by_the_steps(f)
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
        journal = f.state / "migration-1.0/journal.json"
        for n in range(6):
            p, end = f.start("update"), time.monotonic() + 120
            while n % 2 == 0 and time.monotonic() < end and p.poll() is None and not journal.exists():
                time.sleep(0.01)  # every second kill counts from the first journal, the others from the start
            wait = rng.uniform(0, 1.5) if n % 2 == 0 else rng.uniform(0.2, 4)
            try:
                p.wait(wait)
                break  # it got to its end before the kill
            except subprocess.TimeoutExpired:
                kills.append("%.2fs, journal: %s" % (wait, seed.read_json(journal, {}).get("phase")))
                f.kill_updates(p)
        print("seed %d, killed after: %s" % (rnd, "; ".join(kills) or "never"), flush=True)
        self.check("seed %d: at least one kill hit the migration itself" % rnd,
                   [] if any("applying" in k for k in kills) else ["no kill while the journal said applying: %s" % kills])
        f.fleet("update", timeout=600)
        self.after(f, roster, panes, "seed %d, resumed" % rnd)
        self.verdict()

    def test_a_no_space_and_no_release_server(self):
        """Only the reading of the free space is faked; a disk that fills up during the update isn't tested here."""
        f = self.claude_fleet("A", "v0.73.1")
        self.to_bridge(f)
        seed.save(f, self.items)
        fake = f.tmp / "fake"
        fake.mkdir()
        (fake / "sitecustomize.py").write_text(
            "import shutil\nreal = shutil.disk_usage\n"
            "shutil.disk_usage = lambda p: real(p)._replace(free=10 * 2**20)\n")
        self.refused(f, "10 MB free", "MB free in", "there are 10 MB", env={"PYTHONPATH": str(fake)})
        away = f.tmp / "away.git"
        f.origin.rename(away)
        self.refused(f, "no release server", "origin")
        away.rename(f.origin)
        roster, panes = f.roster(), f.panes()
        f.fleet("update", timeout=600)  # the control: the same fleet goes through once both faults are gone
        self.assertEqual(f.git(f.kit, "rev-parse", "HEAD"), self.target)
        self.after(f, roster, panes, "after both refusals")
        self.verdict()

    @unittest.skipUnless(sys.platform == "darwin", "needs a disk image that a user can mount")
    def test_a_disk_fills_up(self):
        """The state's disk is full from the first journal on. With room again, the next update finishes the job."""
        f = self.claude_fleet("A", "v0.73.1", disk=400)
        self.to_bridge(f)
        seed.save(f, self.items)
        roster, panes, journal = f.roster(), f.panes(), f.state / "migration-1.0/journal.json"
        p, end = f.start("update"), time.monotonic() + 300
        while time.monotonic() < end and p.poll() is None and not journal.exists():
            time.sleep(0.01)
        filler = f.fill()
        code, phase = p.wait(600), seed.read_json(journal, {}).get("phase")
        said = (f.log / "started.txt").read_text()
        print("disk full: exit %d, journal: %s\n%s" % (code, phase, said[-1500:]), flush=True)
        self.check("disk full: the update stops half way", [] if code and phase == "applying" else [
            "exit %d, journal: %s, so this test proves nothing" % (code, phase)])
        self.check("disk full: no traceback", ["there is one"] if "Traceback" in said else [])
        filler.unlink()
        self.unchanged(f, "disk full")
        f.fleet("update", timeout=600)
        self.assertEqual(f.git(f.kit, "rev-parse", "HEAD"), self.target)
        self.after(f, roster, panes, "with room again")
        self.verdict()

    def test_a_update_in_the_c_locale(self):
        """With LC_ALL=C tmux prints a tab as an underscore, unless it is called with -u."""
        f = self.claude_fleet("A", "v0.73.1")
        self.to_bridge(f)
        seed.save(f, self.items)
        f.env.update(LC_ALL="C", LANG="C")
        roster, panes = f.roster(), f.panes()
        f.fleet("update", timeout=600)
        self.after(f, roster, panes, "LC_ALL=C")
        self.verdict()

    def test_a_update_without_locale_variables(self):
        """The shell that ssh or a launchd job gives."""
        f = self.claude_fleet("A", "v0.73.1")
        self.to_bridge(f)
        seed.save(f, self.items)
        for name in [n for n in f.env if n == "LANG" or n.startswith("LC_")]:
            del f.env[name]
        roster, panes = f.roster(), f.panes()
        f.fleet("update", timeout=600)
        self.after(f, roster, panes, "no locale variables")
        self.verdict()

    def test_a_update_while_a_desk_restart_is_pending(self):
        """`fleet desks restart` returns before the desk is stopped, so an update can start in between."""
        f = self.claude_fleet("A", "v0.73.1")
        self.to_bridge(f)
        seed.save(f, self.items)
        roster, panes = f.roster(), f.panes()
        f.fleet("desks", "restart", "DECIDE")
        self.check("control: the restart is pending when the update starts",
                   [] if (f.state / "locks/desk-restart-DECIDE").exists() else ["it is already over"])
        f.fleet("update", timeout=600)
        self.after(f, roster, panes, "pending restart")
        self.verdict()

    def test_a_two_updates_at_once(self):
        f = self.claude_fleet("A", "v0.73.1")
        self.to_bridge(f)
        seed.save(f, self.items)
        roster, panes = f.roster(), f.panes()
        codes = [p.wait(600) for p in [f.start("update"), f.start("update")]]
        print("two updates at once: exit %s" % codes, flush=True)
        self.check("at least one of two updates goes through", [] if 0 in codes else [
            "exit %s: %s" % (codes, (f.log / "started.txt").read_text()[-900:])])
        f.fleet("update", timeout=600)
        self.assertEqual(f.git(f.kit, "rev-parse", "HEAD"), self.target)
        self.after(f, roster, panes, "two updates")
        self.verdict()

    def test_a_invoking_pane_closed(self):
        """The human types the update in a pane of the fleet's own tmux server and that pane goes away half way."""
        f = self.claude_fleet("A", "v0.73.1")
        self.to_bridge(f)
        seed.save(f, self.items)
        roster, panes, journal = f.roster(), f.panes(), f.state / "migration-1.0/journal.json"
        pane = f.tmux("new-window", "-d", "-P", "-F", "#{pane_id}", "-c", f.work,
                      "env", *["%s=%s" % kv for kv in f.env.items()], f.kit / "bin/fleet", "update").stdout.strip()
        end = time.monotonic() + 300
        while time.monotonic() < end and not journal.exists() and pane in f.panes():
            time.sleep(0.05)
        phase = seed.read_json(journal, {}).get("phase")
        self.check("the pane is closed during the migration", [] if pane in f.panes() and phase == "applying" else [
            "pane open: %s, journal: %s" % (pane in f.panes(), phase)])
        f.tmux("kill-pane", "-t", pane, code=None)
        end = time.monotonic() + 300
        while time.monotonic() < end and f.updating():
            time.sleep(0.5)
        self.check("the update ends by itself", ["still running: %s" % f.updating()] if f.updating() else [])
        print("journal after the pane closed: %s" % seed.read_json(journal, {}).get("phase"), flush=True)
        f.fleet("update", timeout=600)
        self.assertEqual(f.git(f.kit, "rev-parse", "HEAD"), self.target)
        self.after(f, roster, panes, "pane closed")
        self.verdict()

    def test_a_message_during_the_update(self):
        """A message for an old desk arrives after the first check. It is either named as not saved, and the update
        goes on once it is saved, or it goes to the desk that took over. It is never lost."""
        f = self.claude_fleet("A", "v0.73.1")
        self.to_bridge(f)
        seed.save(f, self.items)
        roster, panes, journal = f.roster(), f.panes(), f.state / "migration-1.0/journal.json"
        p, end = f.start("update"), time.monotonic() + 300
        while time.monotonic() < end and p.poll() is None and not journal.exists():
            time.sleep(0.01)
        phase = seed.read_json(journal, {}).get("phase")
        key = seed.message(f, "LEARN", "seed-during")
        self.check("the message arrives during the update", [] if phase == "applying" else ["journal: %s" % phase])
        code = p.wait(600)
        got = [b.stem for b in sorted((f.state / "inbox").glob("*.jsonl")) if "seed-during" in b.read_text()]
        print("a message during the update: exit %d, it is in the inbox of %s" % (code, got), flush=True)
        self.check("the message is in one inbox", [] if len(got) == 1 else ["in %s" % got])
        self.old = checks.files(f, checks.OLD_FILES)
        if got == ["LEARN"]:
            said = (f.log / "started.txt").read_text()
            self.check("the update stops and names it", [] if code and key in said else ["exit %d: %s" % (code, said[-600:])])
            self.check("LEARN stays open", checks.desks(f, ("LEARN",)))
            seed.add(self.items, "LEARN", "message", key, "DECIDE")
            seed.save(f, self.items)
            f.fleet("update", timeout=600)
        else:
            self.check("the update goes through", ["exit %d" % code] if code else [])
        self.after(f, roster, panes, "message during the update")
        self.verdict()

    def test_a_turn_starts_late(self):
        """WATCH starts a turn after the update saw it idle. The turn gets to its end, whatever the update does then."""
        f = self.claude_fleet("A", "v0.73.1")
        self.to_bridge(f)
        seed.save(f, self.items)
        roster, panes = f.roster(), f.panes()
        f.turn_after_idle("WATCH", 8)
        r = f.fleet("update", code=None, timeout=600)
        print("late turn: exit %d, %s\n%s" % (r.returncode, f.turns(), (r.stdout + r.stderr)[-600:]), flush=True)
        self.check("late turn: it started", [] if "start WATCH" in f.turns() else ["it didn't, so this test proves nothing"])
        end = time.monotonic() + 20
        while time.monotonic() < end and "end WATCH" not in f.turns():
            time.sleep(0.2)
        self.check("late turn: it got to its end", [] if "end WATCH" in f.turns() else ["the update killed it"])
        if r.returncode:
            self.check("late turn: WATCH stays open", checks.desks(f, ("WATCH",)))
            self.check("late turn: WATCH isn't recorded as retired",
                       ["it is"] if "WATCH" in seed.read_json(f.state / "desks-off.json", {}) else [])
            f.fleet("update", timeout=600)
        self.after(f, roster, panes, "late turn")
        self.verdict()

    def killed_while_closing(self):
        """The update dies while the command that closes WATCH waits for a CLI that ignores C-c. That command goes on."""
        f = self.claude_fleet("A", "v0.73.1")
        self.to_bridge(f)
        seed.save(f, self.items)
        roster, panes = f.roster(), f.panes()
        f.tmux("send-keys", "-t", roster["WATCH"]["pane"], "stubborn", "Enter")
        p, end = f.start("update"), time.monotonic() + 300
        while time.monotonic() < end and p.poll() is None and not f.closing("WATCH"):
            time.sleep(0.05)
        time.sleep(3)
        f.kill_updates(p)
        self.check("killed while closing: the close of WATCH goes on", [] if f.closing("WATCH") and "WATCH" in f.live() else [
            "it doesn't, so this test proves nothing"])
        return f, roster, panes

    def test_a_killed_while_closing_then_undone(self):
        f, roster, _ = self.killed_while_closing()
        for n in range(3):
            r = f.run("python3", f.kit / "lib/fleet_update_migration.py", "--from", "0.74.0", "--to", "1.0.0",
                      "--install-root", f.kit, "--rollback", code=None, timeout=600)
            print("rollback %d: exit %d\n%s" % (n + 1, r.returncode, (r.stdout + r.stderr)[-600:]), flush=True)
            if r.returncode == 0:
                break
        self.check("undone at once: the rollback says it is done", ["exit %d" % r.returncode] if r.returncode else [])
        end = time.monotonic() + 90
        while time.monotonic() < end and f.closing("WATCH"):
            time.sleep(0.5)
        time.sleep(1)
        self.check("undone at once: no close is left over", f.closing("WATCH"))
        self.check("undone at once: the old desks are back", checks.desks(f, seed.KEPT + seed.RETIRED))
        self.check("undone at once: every desk has its session", checks.sessions(roster, f, seed.KEPT + seed.RETIRED))
        self.check("undone at once: no desk is recorded as retired", checks.retired(f, False))
        self.verdict()

    def test_a_killed_while_closing_then_updated(self):
        f, roster, panes = self.killed_while_closing()
        r = f.fleet("update", code=None, timeout=600)
        self.check("updated at once: it goes through", [
            "exit %d: %s" % (r.returncode, (r.stdout + r.stderr)[-600:])] if r.returncode else [])
        if r.returncode:
            f.fleet("update", timeout=600)
        self.after(f, roster, panes, "updated at once")
        self.verdict()

    def test_a_refused_for_a_desk_that_cannot_come_back(self):
        """Without its session id or its transcript a closed desk can't be opened again, so the update may not close it."""
        f = self.claude_fleet("A", "v0.73.1")
        self.to_bridge(f)
        seed.save(f, self.items)
        path, whole, away = f.state / "roster.json", (f.state / "roster.json").read_bytes(), f.tmp / "transcript"
        found = list((f.home / ".claude/projects").glob("*/%s.jsonl" % f.roster()["WATCH"]["session_id"]))
        self.assertEqual(len(found), 1, "WATCH's transcript")
        less = json.loads(whole)
        del less["WATCH"]["session_id"]
        path.write_text(json.dumps(less))
        self.refused(f, "WATCH has no session id", "WATCH")
        path.write_bytes(whole)
        found[0].rename(away)
        self.refused(f, "WATCH has no transcript", "WATCH")
        away.rename(found[0])
        pid = [c["pid"] for c in f.logged("cli") if c["name"] == "WATCH"][-1]
        (f.home / (".claude/sessions/%d.json" % pid)).write_text(json.dumps({"pid": pid, "sessionId": "another-one"}))
        self.refused(f, "WATCH runs another session", "WATCH", "another-one")
        self.verdict()

    def test_a_refused_on_another_tmux_server(self):
        """In a shell with another socket name tmux shows none of the desks, and they still run. Never test this with an empty
        name: that is the default server, and a mistake there could reach a real fleet."""
        f = self.claude_fleet("A", "v0.73.1")
        self.to_bridge(f)
        seed.save(f, self.items)
        self.refused(f, "another socket name", "WATCH", "FLEET_TMUX_SOCKET", env={"FLEET_TMUX_SOCKET": f.socket + "-other"})
        self.check("another socket name: the old desks still answer", checks.desks(f, seed.KEPT + seed.RETIRED))
        f.fleet("update", timeout=600)
        self.check("control, with the right name: the desks are the 1.0 set", checks.desks(f, seed.DESKS_10, gone=seed.RETIRED))
        self.verdict()

    def test_a_open_tabs_are_not_closed(self):
        """A desk's toolkit server closes its tabs when the desk's pane ends, so the update and the undo have to wait."""
        f = self.claude_fleet("A", "v0.73.1")
        self.to_bridge(f)
        seed.save(f, self.items)
        bridge = f.git(f.kit, "rev-parse", "HEAD")

        def kept(when, pid):
            self.check(when + ": the toolkit server still runs", [] if checks.runs(pid) else ["it was ended"])
        for desk, does in (("WATCH", "closes"), ("DECIDE", "restarts")):
            when = "open tab in %s, which the update %s" % (desk, does)
            tab, pid = f.open_tab(desk)
            self.refused(f, when, desk, tab)
            kept(when, pid)
        f.tabs()  # the records stay, only the tabs are closed
        f.fleet("update", timeout=600)
        self.check("tabs closed: the desks are the 1.0 set", checks.desks(f, seed.DESKS_10, gone=seed.RETIRED))

        def undo():
            return f.run("python3", f.kit / "lib/fleet_update_migration.py", "--from", "0.74.0", "--to", "1.0.0",
                         "--install-root", f.kit, "--rollback", code=None, timeout=600)
        tab, pid = f.open_tab("INBOX")
        panes, r = f.panes(), undo()
        said, when = r.stdout + r.stderr, "open tab in INBOX, which the undo closes"
        self.check(when + ": refused", [] if r.returncode else ["exit 0: " + said.strip()[-300:]])
        self.check(when + ": the line names it", [] if "INBOX" in said and tab in said else [said.strip()[-600:]])
        self.check(when + ": every pane is the same", [] if f.panes() == panes else ["before %s, now %s" % (panes, f.panes())])
        self.check(when + ": the desks are the 1.0 set", checks.desks(f, seed.DESKS_10, gone=seed.RETIRED))
        kept(when, pid)
        tab, pid = f.open_tab("DECIDE")
        roster = f.roster()
        f.tmux("kill-pane", "-t", roster["AUTH"]["pane"])
        self.check("control: AUTH is down", checks.desks(f, (), gone=("AUTH",)))
        r = undo()
        said, when = r.stdout + r.stderr, "undo with an open tab in DECIDE and AUTH down"
        self.check(when + ": it goes through", ["exit %d: %s" % (r.returncode, said.strip()[-600:])] if r.returncode else [])
        kept(when, pid)
        self.check(when + ": it warns before DECIDE's restart",
                   [] if any(ln.startswith("Before you restart DECIDE:") and tab in ln for ln in said.splitlines())
                   else [said.strip()[-600:]])
        self.check(when + ": the old desks and AUTH are back", checks.desks(f, seed.KEPT + seed.RETIRED))
        self.check(when + ": every desk has its session", checks.sessions(roster, f, seed.KEPT + seed.RETIRED))
        f.tabs()
        self.go_back(f, said, bridge, "undo")
        self.check("gone back: the old desks are live", checks.desks(f, seed.KEPT + seed.RETIRED))
        self.verdict()

    def test_a_undo_and_forward_again(self):
        f = self.claude_fleet("A", "v0.73.1")
        self.to_bridge(f)
        seed.save(f, self.items)
        bridge, roster, panes = f.git(f.kit, "rev-parse", "HEAD"), f.roster(), f.panes()
        f.fleet("update", timeout=600)
        self.after(f, roster, panes, "1.0")
        r = f.run("python3", f.kit / "lib/fleet_update_migration.py", "--from", "0.74.0", "--to", "1.0.0",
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
        for d, new in keys.items():  # a real desk reads its line; the stub doesn't, so it counts as open work
            for key in new:
                seed.add(self.items, d, "message", key, "ROUTE")
        seed.save(f, self.items)
        f.fleet("update", timeout=600)
        self.check("forward again: the desks are the 1.0 set", checks.desks(f, seed.DESKS_10, gone=seed.RETIRED))
        self.unchanged(f, "forward again")
        self.verdict()

    def inbox_rule(self, when, inbox, desks=None):
        """INBOX was never on in this fleet. DESKS is the line in roles.toml; without one INBOX is turned off by command."""
        f = self.claude_fleet("A", "v0.73.1")
        self.to_bridge(f)
        if desks:
            (f.config / "roles.toml").write_text("desks = %s\n" % json.dumps(desks))
            self.user = checks.files(f, checks.USER_FILES)
        else:
            f.fleet("desks", "off", "INBOX")
        seed.save(f, self.items)
        roster, panes = f.roster(), f.panes()
        f.fleet("update", timeout=600)
        self.after(f, roster, panes, when, inbox=inbox)
        self.verdict()

    def test_a_inbox_turned_off(self):
        self.inbox_rule("INBOX is off", False)

    def test_a_inbox_not_in_the_desks_line(self):
        self.inbox_rule("the line has no INBOX, WATCH or LISTEN", False, ["ROUTE", "DECIDE", "AUTH", "OUTBOX", "LEARN"])

    def test_a_inbox_follows_watch_in_the_desks_line(self):
        self.inbox_rule("the line has WATCH", True, ["ROUTE", "DECIDE", "AUTH", "OUTBOX", "WATCH"])

    def test_a_direct_jump(self):
        """0.73.1 straight to 1.0: its updater moves the kit first, the new kit does the rest."""
        f = self.claude_fleet("A", "v0.73.1")
        f.publish_bridge()
        self.target = f.publish_candidate()
        seed.save(f, self.items)
        roster, panes = f.roster(), f.panes()
        r = f.fleet("update", code=None, timeout=600)
        print("direct jump: exit %d\n%s" % (r.returncode, (r.stdout + r.stderr)[-3000:]), flush=True)
        self.assertEqual(f.git(f.kit, "rev-parse", "HEAD"), self.target)
        self.after(f, roster, panes, "direct jump")
        self.verdict()

    def test_a_direct_jump_refused_then_saved(self):
        """The refusal leaves its lock file. The way back and a later real update have to work with that file there."""
        f = self.claude_fleet("A", "v0.73.1")
        self.target = f.publish_candidate()
        old, lock = f.git(f.kit, "rev-parse", "HEAD"), f.state / "migration-1.0/lock"
        r = f.fleet("update", code=None, timeout=300)
        said = r.stdout + r.stderr
        self.check("no save file: the line names it", [] if str(seed.save_path(f)) in said else [said.strip()[-600:]])
        self.go_back(f, said, old, "no save file")
        self.check("the refusal left its lock file", [] if lock.exists() else ["it didn't, so this test proves nothing"])
        self.unchanged(f, "way back")
        seed.save(f, self.items)
        roster, panes = f.roster(), f.panes()
        r = f.fleet("update", code=None, timeout=600)
        print("update with the old lock file: exit %d\n%s" % (r.returncode, (r.stdout + r.stderr)[-2000:]), flush=True)
        self.assertEqual(f.git(f.kit, "rev-parse", "HEAD"), self.target)
        self.after(f, roster, panes, "with the old lock file")
        self.verdict()

    def test_g_fresh_install(self):
        """Nothing to move: no migration files, no message, and an update changes nothing."""
        f = Fleet("G", "v0.73.1")
        self.addCleanup(f.close)
        f.build_origin()
        f.publish_bridge()
        f.publish_candidate()
        f.tag = "v1.0.0"
        f.checkout()
        f.run("bash", f.kit / "install/claude.sh", "--prefix", f.tmp / "prefix", "--no-desks")
        f.fleet("desks", "up", "--no-proof", "--dir", f.work, "--cli", "claude", timeout=300)
        self.check("fresh 1.0: no old desk", checks.desks(f, seed.KEPT, gone=seed.RETIRED))
        before = checks.everything(f)
        f.fleet("update", timeout=300)
        self.check("fresh 1.0: an update changes nothing", [c for c in checks.untouched(before, f) if "FETCH_HEAD" not in c])
        self.check("fresh 1.0: no migration files", ["migration-1.0 is there"] if seed.save_path(f).parent.exists() else [])
        self.check("fresh 1.0: no read-back message", checks.read_back(f, {}))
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
        self.refused(f, "two local commits", "diverged")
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
        self.adopt_leaves_lanes_alone(f)
        self.verdict()

    def adopt_leaves_lanes_alone(self, f):
        """The PRs of lanes that are there stay with them, and a goal lane without a PR row isn't touched."""
        roster, panes = f.roster(), f.panes()
        rows = checks.files(f, ("state/pr-ledger.jsonl",))["state/pr-ledger.jsonl"]
        # this fleet has no watch.json, so there is no list of repos: PR lanes stay off and say why
        for args in (("on",), ("on",), ("adopt",), ("adopt", "--apply")):
            r = f.fleet("pr-lanes", *args, code=None)
            said = (r.stdout + r.stderr).strip()
            self.check("pr-lanes %s: refused, not broken" % " ".join(args),
                       [] if r.returncode == 1 and "broken" not in said else ["exit %d: %s" % (r.returncode, said[-300:])])
        self.check("pr-lanes: no watch.json appears", ["it's there"] if (f.state / "watch.json").exists() else [])
        self.check("pr-lanes: lanes go on", checks.lanes(roster, panes, f, [n for n, _ in WORKERS]))
        self.check("pr-lanes: no new lane", ["%s is new" % n for n in f.roster() if n not in roster])
        self.check("pr-lanes: calls, draft and lane PR stay in place", checks.in_place(f))
        self.check("pr-lanes: the PR ledger is the same",
                   [] if checks.files(f, ("state/pr-ledger.jsonl",)).get("state/pr-ledger.jsonl") == rows else ["it changed"])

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
        f = self.other_cli("D", "v0.73.1", "opencode")  # no roles.toml
        for n in ("one", "two", "three"):  # refused_for_cli compares them with everything else
            p = f.tmp / "x/config/opencode/plugins" / (n + ".js")
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text("export const Mine = async () => ({})\n")
        self.refused_for_cli(f, "opencode")

    def test_f_codex_desks_are_refused(self):
        self.refused_for_cli(self.other_cli("F", "v0.73.1", "codex"), "codex")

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

    def test_f_direct_jump_of_untested_desks(self):
        """v0.73.1's own updater moves the kit first, then 1.0 refuses. The commands it prints have to lead back."""
        f = self.other_cli("F", "v0.73.1", "codex")
        f.fleet("launch", "--no-proof", "--dir", f.work, "--cli", "codex", "w-codex", "prompt", "Do the thing.")
        seed.message(f, "ROUTE")
        self.target = f.publish_candidate()
        seed.save(f, {d: [] for d in seed.RETIRED})
        old, before = f.git(f.kit, "rev-parse", "HEAD"), checks.everything(f)
        r = f.fleet("update", code=None, timeout=300)
        said = r.stdout + r.stderr
        print("direct jump: exit %d\n%s" % (r.returncode, said[-3000:]), flush=True)
        self.assertEqual(f.git(f.kit, "rev-parse", "HEAD"), self.target, "this updater didn't install the files first")
        # v0.73.1 exits 0 here and prints "updated:" before the refusal; that release is out and can't be changed
        self.check("direct jump: it names desk and CLI", [] if "desk ROUTE runs on codex" in said else [said.strip()[-600:]])
        self.check("direct jump: it says what is installed and that the state is unchanged",
                   ["no %r" % w for w in ("The 1.0.0 files are installed in", "state is unchanged") if w not in said])
        self.go_back(f, said, old, "way back")
        self.check("way back: files, state, config and panes are as before",
                   [c for c in checks.untouched(before, f) if " kit/.git/" not in c and c != "added state/migration-1.0/lock"])
        for args in (("ls",), ("doctor", "--help"), ("tick",)):
            r = f.fleet(*args, code=None)
            self.check("way back: fleet %s works" % " ".join(args),
                       ["exit %d: %s" % (r.returncode, (r.stdout + r.stderr)[-300:])] if r.returncode else [])
        self.check("way back: desks and lane are live", checks.desks(f, ("ROUTE", "DECIDE", "WATCH", "w-codex")))
        self.check("way back: desks answer a message", checks.answers(f, ("ROUTE", "DECIDE")))
        self.verdict()

    def test_f_way_back_to_the_last_0x(self):
        """The same refusal when v0.74.1 is out: the commands lead to that release, and its updater refuses cleanly."""
        f = self.other_cli("F", "v0.73.1", "codex")
        seed.message(f, "ROUTE")
        f.publish_bridge()
        last = f.publish_last_0x()
        self.target = f.publish_candidate(last)
        seed.save(f, {d: [] for d in seed.RETIRED})
        roster, inbox = f.roster(), (f.state / "inbox/ROUTE.jsonl").read_bytes()
        r = f.fleet("update", code=None, timeout=300)
        self.go_back(f, r.stdout + r.stderr, last, "way back to v0.74.1")
        self.check("v0.74.1: the desks are live with their sessions",
                   checks.desks(f, ("ROUTE", "DECIDE", "WATCH")) + checks.sessions(roster, f, ("ROUTE", "DECIDE", "WATCH")))
        self.check("v0.74.1: ROUTE's inbox is the same",
                   [] if (f.state / "inbox/ROUTE.jsonl").read_bytes() == inbox else ["it changed"])
        self.refused(f, "update from v0.74.1", "runs on codex", "ROUTE")
        self.check("v0.74.1: desks answer a message", checks.answers(f, ("ROUTE", "DECIDE")))
        self.verdict()

    def after(self, f, roster, panes, when, inbox=True):
        want = seed.DESKS_10 if inbox else seed.KEPT
        self.check(when + ": the desks are the 1.0 set", checks.desks(f, want, gone=seed.RETIRED + (() if inbox else ("INBOX",))))
        self.check(when + ": INBOX runs %s" % ("once" if inbox else "nowhere"), checks.processes(f, "INBOX", int(inbox)))
        self.check(when + ": kept and closed desks have their sessions", checks.sessions(roster, f, seed.KEPT + seed.RETIRED))
        self.check(when + ": the old desks are recorded as retired", checks.retired(f))
        self.check(when + ": the schedule runs", checks.schedule(f))
        self.check(when + ": lanes go on", checks.lanes(roster, panes, f, [n for n, _ in WORKERS]))
        self.unchanged(f, when)
        self.check(when + ": one read-back message per desk", checks.read_back(f, self.items, inbox))
        self.check(when + ": the receipt counts the seeds", checks.receipt(f, self.items))


if __name__ == "__main__":
    unittest.main(verbosity=2)

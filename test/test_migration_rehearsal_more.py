#!/usr/bin/env python3
"""The cases CI has no time for: TAFK_REHEARSAL=all runs them. See migration_rehearsal/cases.py."""
import json
import os
import sys
import time
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from migration_rehearsal import cases, checks, seed  # noqa: E402


@unittest.skipUnless(os.environ.get("TAFK_REHEARSAL") == "all", "not run by default: TAFK_REHEARSAL=all runs it")
class More(cases.Rehearsal):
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
        return late

    def test_a_save_steps(self):
        f = self.claude_fleet("A", "v0.73.1")
        self.to_bridge(f)
        self.saved_by_the_steps(f)
        self.verdict()

    def test_e_save_steps(self):
        f = self.claude_fleet("E", "v0.70.1", python=cases.python310(), held=seed.held_by_stopped_desks)
        for d in ("WATCH", "LEARN"):
            f.tmux("kill-pane", "-t", f.roster()[d]["pane"])
        self.to_bridge(f)
        self.saved_by_the_steps(f)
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
        self.unchanged(f, "disk full", burn=None)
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

    def test_a_watch_loop_ends_with_watch(self):
        """WATCH ran `fleet watch run` as a background command. A loop left running after WATCH is retired would send the
        same PRs as the 1.0 finder, so closing WATCH must end it, also in a session of its own."""
        f = self.claude_fleet("A", "v0.73.1")
        self.to_bridge(f)
        seed.save(f, self.items)
        roster, panes = f.roster(), f.panes()
        cursors = f.state / "watch/cursors.json"
        seeded = cursors.read_bytes() if cursors.exists() else None
        f.tmux("send-keys", "-t", roster["WATCH"]["pane"], "loop %s %s" % (f.kit / "bin/fleet", f.state), "Enter")
        pids, end = f.log / "loop.pids", time.monotonic() + 30
        while time.monotonic() < end and not (pids.exists() and pids.read_text().split()):
            time.sleep(0.2)
        loop = int(pids.read_text().split()[0]) if pids.exists() and pids.read_text().split() else 0
        held, end = f.state / "watch/held.jsonl", time.monotonic() + 60
        def passed():  # its first pass releases the seeded held ask, then rewrites its cursors
            return not held.exists() and cursors.exists() and cursors.read_bytes() != seeded
        while time.monotonic() < end and not passed():
            time.sleep(0.2)
        time.sleep(0.5)
        self.check("watch loop: it runs before the update", [] if loop and checks.runs(loop) and passed() else [
            "it doesn't, so this test proves nothing: %s" % ((f.log / "loop.out").read_text()[-400:]
                                                              if (f.log / "loop.out").exists() else "no output")])
        self.old = checks.files(f, checks.OLD_FILES)  # the loop's first pass moved its cursors and held items
        f.fleet("update", timeout=600)
        end = time.monotonic() + 15
        while time.monotonic() < end and loop and checks.runs(loop):
            time.sleep(0.2)
        self.check("watch loop: the update ended it", ["pid %d still runs" % loop] if loop and checks.runs(loop) else [])
        self.after(f, roster, panes, "watch loop")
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
        f, keys = self.undone()
        for d, new in keys.items():  # a real desk reads its line; the stub doesn't, so it counts as open work
            for key in new:
                seed.add(self.items, d, "message", key, "ROUTE")
        seed.save(f, self.items)
        f.fleet("update", timeout=600)
        self.check("forward again: the desks are the 1.0 set", checks.desks(f, seed.DESKS_10, gone=seed.RETIRED))
        self.unchanged(f, "forward again", burn=True)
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

    def bare_fleet(self, tag):
        """Only ROUTE and DECIDE, no watch.json, no PR work and no old desk's inbox: nothing but the roster says it is 0.x."""
        f = cases.Fleet("G", tag)
        self.addCleanup(f.close)
        f.build_origin()
        f.checkout()
        f.run("bash", f.kit / "install/claude.sh", "--prefix", f.tmp / "prefix", "--no-desks")
        f.fleet("desks", "up", "--no-proof", "--dir", f.work, "--cli", "claude", "--only", "ROUTE,DECIDE", timeout=300)
        self.check("%s: ROUTE and DECIDE are up" % tag, checks.desks(f, ("ROUTE", "DECIDE")))
        loops = seed.read_json(f.state / "pr-loops.json", {}).get("loops") or {}
        traces = [str(p.relative_to(f.tmp)) for p in [f.state / "watch.json", f.config / "watch.json", f.state / "watch/pr-sweep.json",
                                                      f.state / "started-on-1.json"] + [f.state / ("inbox/%s.jsonl" % d) for d in seed.RETIRED]
                  if p.exists()] + ["a WATCH PR loop" for row in loops.values() if isinstance(row, dict) and row.get("lane") == "WATCH"]
        roster = sorted(f.roster())
        self.check("before: the roster is ROUTE and DECIDE only", [] if roster == ["DECIDE", "ROUTE"] else ["it is %s" % roster])
        self.check("before: no other sign of 0.x", traces)
        self.assertFalse(self.bad, "the fleet isn't the bare case, so the run would prove nothing:\n" + "\n".join(self.bad))
        return f

    def pending(self, f):
        """What the 1.0 kit's own check says is left to do on this fleet."""
        return f.run("python3", f.kit / "lib/fleet_update_migration.py", "--from", "v1.0.0", "--to", "v1.0.0",
                     "--install-root", f.kit, "--check", code=None)

    def migrated(self, f, said, when):
        """The whole migration ran: never trust the old updater's exit code or its 'updated:' line."""
        journal = seed.read_json(f.state / "migration-1.0/journal.json", {})
        self.check(when + ": the kit is the candidate", [] if f.git(f.kit, "rev-parse", "HEAD") == self.target else ["it isn't"])
        self.check(when + ": the journal says complete",
                   [] if journal.get("phase") == "complete" else ["phase %r; output: %s" % (journal.get("phase"), said.strip()[-1500:])])
        self.check(when + ": browser jobs are on", [] if (f.config / "browser-jobs.json").exists() else ["no browser-jobs.json"])
        self.check(when + ": no failure text", ["it says migration failed"] if "migration failed" in said else [])
        r = self.pending(f)
        self.check(when + ": --check says nothing is pending", [] if not r.stdout.strip() and r.returncode == 0 else
                   ["exit %d: %s" % (r.returncode, (r.stdout + r.stderr).strip()[-300:])])
        mine = ("state/migration-1.0/journal.json", "state/migration-1.0/backup.json", "config/browser-jobs.json")
        before = checks.files(f, mine)
        self.check(when + ": the journal, the backup and browser jobs are there to compare", [n for n in mine if n not in before])
        r = f.fleet("update", code=None, timeout=300)
        self.check(when + ": a second update runs no step", checks.same(before, f, mine) +
                   (["it says: " + (r.stdout + r.stderr).strip()[-600:]] if "migration failed" in r.stdout + r.stderr else []))

    def test_g_legacy_updater_with_only_route_and_decide(self):
        """v0.73.1's updater runs the migration with --from legacy. With only ROUTE and DECIDE in the roster, an engine
        that took that for 'nothing to migrate' left a 1.0 kit without browser jobs or desk restarts. The control is
        the engine before its 1.0 fix."""
        f = self.bare_fleet("v0.73.1")
        self.target = f.publish_candidate()
        r = f.fleet("update", code=None, timeout=600)
        said = r.stdout + r.stderr
        print("legacy update: exit %d\n%s" % (r.returncode, said[-3000:]), flush=True)
        self.migrated(f, said, "legacy update")
        self.check("legacy update: INBOX runs once", checks.processes(f, "INBOX", 1))
        self.verdict()

    def test_g_files_moved_before_the_migration_ran(self):
        """The kit files are 1.0 but the migration never started (an updater killed in between, or a move by hand).
        A plain fleet update on the 1.0 kit has to run it, whatever --from it passes."""
        f = self.bare_fleet("v0.73.1")
        self.target = f.publish_candidate()
        f.git(f.kit, "fetch", "-q", "origin", "--tags")
        f.git(f.kit, "reset", "-q", "--keep", self.target)
        self.check("moved: no journal yet", [] if not (f.state / "migration-1.0/journal.json").exists() else ["there is one"])
        r = self.pending(f)
        self.check("moved: --check says the migration is pending",  # a check that fails also prints the pending line
                   [] if r.stdout.strip() and "fleet migration:" not in r.stderr else
                   ["exit %d, said %r: %s" % (r.returncode, r.stdout.strip(), r.stderr.strip()[-300:])])
        r = f.fleet("update", code=None, timeout=600)
        said = r.stdout + r.stderr
        print("update after the move: exit %d\n%s" % (r.returncode, said[-3000:]), flush=True)
        self.migrated(f, said, "after the move")
        self.check("after the move: INBOX runs once", checks.processes(f, "INBOX", 1))
        self.verdict()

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

    def test_c_agy_desks(self):
        """Desks on agy, INBOX too, the full fleet of the claude cases: the update runs to the end and passes their checks."""
        f = self.claude_fleet("C", "v0.73.1", desks="agy")
        self.to_bridge(f)
        seed.save(f, self.items)
        roster, panes = f.roster(), f.panes()
        survey = ("ROUTE", "WATCH")  # agy's feedback survey on a desk the update restarts and on one it closes
        for d in survey:
            f.tmux("send-keys", "-t", roster[d]["pane"], "survey", "Enter")
        r = f.fleet("update", code=None, timeout=600)
        print("agy desks: exit %d\n%s" % (r.returncode, (r.stdout + r.stderr)[-3000:]), flush=True)
        self.assertEqual(f.git(f.kit, "rev-parse", "HEAD"), self.target, "\n".join(self.bad))
        self.after(f, roster, panes, "agy desks")
        now = f.roster()
        self.check("agy desks: the 1.0 desks run on agy", ["%s runs on %s" % (d, (now.get(d) or {}).get("cli"))
                                                          for d in sorted(seed.DESKS_10) if (now.get(d) or {}).get("cli") != "agy"])
        self.check("agy desks: each kept desk came back on its own conversation", [
            "%s: no live agy process with --conversation %s" % (d, roster[d].get("session_id")) for d in seed.KEPT
            if not any(c["cli"] == "agy" and c["name"] == d and checks.runs(c["pid"]) and
                       c["argv"][c["argv"].index("--conversation") + 1:][:1] == [roster[d].get("session_id")]
                       for c in f.logged("cli") if "--conversation" in c["argv"])])
        skipped = (f.log / "survey.txt").read_text().split() if (f.log / "survey.txt").exists() else []
        self.check("agy desks: the update skipped agy's survey on ROUTE and WATCH",
                   ["%s's survey was not skipped" % d for d in survey if d not in skipped])
        self.check("agy desks: desks answer a message", checks.answers(f, seed.DESKS_10))
        self.verdict()

    def test_d_opencode_desks(self):
        """Desks on OpenCode, INBOX too, the full fleet of the claude cases: the update runs to the end and passes their checks."""
        f = self.claude_fleet("D", "v0.73.1", desks="opencode")
        self.to_bridge(f)
        seed.save(f, self.items)
        roster, panes = f.roster(), f.panes()
        r = f.fleet("update", code=None, timeout=600)
        print("opencode desks: exit %d\n%s" % (r.returncode, (r.stdout + r.stderr)[-3000:]), flush=True)
        self.assertEqual(f.git(f.kit, "rev-parse", "HEAD"), self.target, "\n".join(self.bad))
        self.after(f, roster, panes, "opencode desks")
        now = f.roster()
        self.check("opencode desks: the 1.0 desks run on opencode", ["%s runs on %s" % (d, (now.get(d) or {}).get("cli"))
                                                                    for d in sorted(seed.DESKS_10) if (now.get(d) or {}).get("cli") != "opencode"])
        self.check("opencode desks: each kept desk came back on its own session", [
            "%s: no live opencode process with -s %s" % (d, roster[d].get("session_id")) for d in seed.KEPT
            if not any(c["cli"] == "opencode" and c["name"] == d and checks.runs(c["pid"]) and
                       c["argv"][c["argv"].index("-s") + 1:][:1] == [roster[d].get("session_id")]
                       for c in f.logged("cli") if "-s" in c["argv"])])
        # the update started INBOX with launch proofs off (FLEET_MIGRATION_NO_PROOF), and the proof is what records an
        # OpenCode session id, which its wake posts to; the real-OpenCode run checks the proof itself
        f.opencode_sessions(["INBOX"])
        self.check("opencode desks: desks answer a message", checks.answers(f, seed.DESKS_10))
        self.verdict()

    def kiro_fleet(self):
        """Desks on Kiro, INBOX too, the full fleet of the claude cases, installed at v0.74.1."""
        f = self.claude_fleet("K", "v0.74.1", desks="kiro")
        self.assertEqual((f.kit / "VERSION").read_text().strip(), "0.74.1", "the fleet isn't on v0.74.1")
        self.target = f.publish_candidate(self.last)
        return f

    def kiro_after(self, f, roster, when):
        """The bar agy has: each kept desk's live kiro-cli runs with --resume-id <its roster session id>. The rehearsal
        runs with --no-proof, so the kit never reads the stub's lease or session.json (proof_kiro and kiro_probe don't
        run, and check_session stops early for a CLI that isn't claude); the real kiro-cli resuming that id isn't proven."""
        now = f.roster()
        self.check(when + ": the 1.0 desks run on kiro", ["%s runs on %s" % (d, (now.get(d) or {}).get("cli"))
                                                         for d in sorted(seed.DESKS_10) if (now.get(d) or {}).get("cli") != "kiro"])
        self.check(when + ": each kept desk came back on its own session", [
            "%s: no live kiro-cli process with --resume-id %s" % (d, roster[d].get("session_id")) for d in seed.KEPT
            if not any(c["cli"] == "kiro-cli" and c["name"] == d and checks.runs(c["pid"]) and
                       c["argv"][c["argv"].index("--resume-id") + 1:][:1] == [roster[d].get("session_id")]
                       for c in f.logged("cli") if "--resume-id" in c["argv"])])
        mcp = seed.read_json(f.home / ".kiro/settings/mcp.json", {}).get("mcpServers", {})
        self.check(when + ": the human's own Kiro MCP server stays", [] if "mine" in mcp else ["gone: %s" % sorted(mcp)])

    def test_k_kiro_desks(self):
        """From v0.74.1, the save steps, then the update typed in ROUTE's own pane: ROUTE restarts itself once the update
        has ended, back on its own session like the other kept desks, and the claude cases' checks pass."""
        f = self.kiro_fleet()
        seed.add(self.items, "BROWSE", "message", self.saved_by_the_steps(f), "ROUTE")
        self.old = checks.files(f, checks.OLD_FILES)  # the steps' late message is in BROWSE's inbox now
        seed.save(f, self.items)
        roster, panes = f.roster(), f.panes()
        r = f.fleet("update", code=None, timeout=600, env=f.tmux_env("ROUTE"))
        print("kiro desks: exit %d\n%s" % (r.returncode, (r.stdout + r.stderr)[-3000:]), flush=True)
        self.assertEqual(f.git(f.kit, "rev-parse", "HEAD"), self.target, "\n".join(self.bad))
        ended = len(f.logged("cli"))  # what the CLIs had started when the update returned
        f.restarted()
        late = [c for c in f.logged("cli")[ended:] if c["cli"] == "kiro-cli" and c["name"] == "ROUTE" and "--resume-id" in c["argv"]]
        self.check("kiro desks: ROUTE restarted itself after the update ended", [] if late else ["no kiro-cli start for ROUTE after it"])
        self.check("kiro desks: the queued restart is done",
                   ["restart-queued-ROUTE is still there"] if (f.state / "migration-1.0/restart-queued-ROUTE").exists() else [])
        self.after(f, roster, panes, "kiro desks")
        self.kiro_after(f, roster, "kiro desks")
        self.check("kiro desks: desks answer a message", checks.answers(f, seed.DESKS_10))
        self.verdict()

    def test_k_kiro_desks_undone(self):
        """From v0.74.1 to 1.0 and back with the commands the kit prints, then forward again."""
        f = self.kiro_fleet()
        f, keys = self.undone(f)
        self.check("undone: the old desks run on kiro", ["%s runs on %s" % (d, (f.roster().get(d) or {}).get("cli"))
                                                        for d in seed.KEPT + seed.RETIRED if (f.roster().get(d) or {}).get("cli") != "kiro"])
        for d, new in keys.items():
            for key in new:
                seed.add(self.items, d, "message", key, "ROUTE")
        seed.save(f, self.items)
        roster, panes = f.roster(), f.panes()
        f.fleet("update", timeout=600)
        self.check("forward again: the desks are the 1.0 set", checks.desks(f, seed.DESKS_10, gone=seed.RETIRED))
        self.kiro_after(f, roster, "forward again")
        self.unchanged(f, "forward again", burn=True)
        self.verdict()

    def test_c_codex_desks_in_a_submodule_are_refused(self):
        self.refused_for_cli(self.other_cli("C", "v0.73.0", "codex", submodule=True), "codex")

    def test_f_codex_desks_are_refused(self):
        self.refused_for_cli(self.other_cli("F", "v0.73.1", "codex"), "codex")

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


if __name__ == "__main__":
    unittest.main(verbosity=2)

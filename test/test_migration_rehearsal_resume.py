#!/usr/bin/env python3
"""An update that is killed and run again, and a fleet with local commits and stopped desks. See migration_rehearsal/cases.py."""
import os
import random
import subprocess
import sys
import time
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from migration_rehearsal import cases, checks, seed  # noqa: E402


class Resume(cases.Rehearsal):
    def test_a_killed_and_resumed(self):
        """kill -9 of the update and its worker at random moments, several times, then one update to the end."""
        rnd = int(os.environ.get("FLEET_REHEARSAL_SEED") or 670)
        rng, f = random.Random(rnd), self.claude_fleet("A", "v0.73.1")
        self.to_bridge(f)
        seed.save(f, self.items)
        roster, panes, kills = f.roster(), f.panes(), []
        journal = f.state / "migration-1.0/journal.json"
        for n in range(6):
            said = f.log / "started.txt"
            mark = said.stat().st_size if said.exists() else 0
            p, end = f.start("update"), time.monotonic() + 120
            while n % 2 == 0 and time.monotonic() < end and p.poll() is None and not journal.exists():
                time.sleep(0.01)  # every second kill counts from the first journal, the others from the start
            wait = rng.uniform(0, 1.5) if n % 2 == 0 else rng.uniform(0.2, 4)
            try:
                code = p.wait(wait)
                self.check("seed %d: an update that ends before its kill ends well" % rnd,
                           [] if code == 0 else [self.early_end(f, n, code, said.read_bytes()[mark:])])
                break  # it got to its end before the kill
            except subprocess.TimeoutExpired:
                kills.append("%.2fs, journal: %s" % (wait, seed.read_json(journal, {}).get("phase")))
                f.kill_updates(p)
        print("seed %d, killed after: %s" % (rnd, "; ".join(kills) or "never"), flush=True)
        self.check("seed %d: at least one kill hit the migration itself" % rnd,
                   [] if any("applying" in k for k in kills) else ["no kill while the journal said applying: %s" % kills])
        self.check("seed %d: no update or worker outlives its kill" % rnd, f.updating())
        f.fleet("update", timeout=600)
        self.after(f, roster, panes, "seed %d, resumed" % rnd)
        self.verdict()

    @staticmethod
    def early_end(f, n, code, said):
        """What an update that ended early said, and which processes of the fleet were still running then: a command
        that a killed update had started (a park, a desks restart) is not one of the kills (issue #643)."""
        ps = subprocess.run(["ps", "-axo", "pid=,command="], capture_output=True, text=True, errors="replace").stdout
        left = [line.strip()[:400] for line in ps.splitlines() if str(f.tmp) in line]
        return "update %d exited %s before its kill, it said:\n%s\nstill running then:\n%s" % (
            n + 1, code, said.decode(errors="replace")[-3000:] or "(nothing)", "\n".join(left) or "(nothing)")

    def test_e_local_commits_and_stopped_desks(self):
        py = cases.python310()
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
        self.check("pr-lanes: lanes go on", checks.lanes(roster, panes, f, [n for n, _ in cases.WORKERS]))
        self.check("pr-lanes: no new lane", ["%s is new" % n for n in f.roster() if n not in roster])
        self.check("pr-lanes: calls, draft and lane PR stay in place", checks.in_place(f))
        self.check("pr-lanes: the PR ledger is the same",
                   [] if checks.files(f, ("state/pr-ledger.jsonl",)).get("state/pr-ledger.jsonl") == rows else ["it changed"])


if __name__ == "__main__":
    unittest.main(verbosity=2)

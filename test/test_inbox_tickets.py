"""Assigned tickets in 1.0 (#505): INBOX reports each newly assigned ticket once and starts no work on it.

Every test drives the real `bin/fleet inbox poll` in a subprocess with a temp HOME, FLEET_STATE and FLEET_CONFIG_DIR,
a tmux socket that does not exist, and a fake `gh` first on PATH that prints a local search result. No host is asked.

  OnceTest      a ticket shows once; a later poll shows only the new one; one WATCH reported is left out
  NoWorkTest    the feed writes nothing, and a poll writes only INBOX's own files (no call, no message, no lane)
  HostFailTest  a broken host is one attention item, and the other host's tickets still come through
Run: python3 -m unittest test/test_inbox_tickets.py
"""
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
FLEET = os.path.join(ROOT, "bin", "fleet")
FEED = os.path.join(ROOT, "lib", "fleet_inbox_tickets.py")

GH = """#!/bin/sh
d=$(dirname "$0")
echo "$@" >> "$d/gh.argv"
case "$1" in api) printf 'HTTP/1.1 200 OK\\ncontent-type: application/json\\n\\n';; esac
cat "$d/search.json"
"""


def issue(repo, n, title):
    return {"repository_url": "https://api.github.com/repos/%s" % repo, "number": n, "title": title,
            "html_url": "https://github.com/%s/issues/%d" % (repo, n), "updated_at": "2026-01-02T03:04:05Z"}


class Base(unittest.TestCase):
    def setUp(self):
        self.t = tempfile.mkdtemp(prefix="inbox-tickets-")
        self.addCleanup(shutil.rmtree, self.t, True)
        for d in ("home", "state", "config", "bin"):
            os.makedirs(os.path.join(self.t, d))
        self.state = os.path.join(self.t, "state")
        self.bin = os.path.join(self.t, "bin")
        with open(os.path.join(self.bin, "gh"), "w") as f:
            f.write(GH)
        os.chmod(os.path.join(self.bin, "gh"), 0o755)
        os.symlink(sys.executable, os.path.join(self.bin, "python3"))
        self.env = {"PATH": self.bin + os.pathsep + os.environ["PATH"], "HOME": os.path.join(self.t, "home"),
                    "FLEET_STATE": self.state, "FLEET_CONFIG_DIR": os.path.join(self.t, "config"), "USER": "tester",
                    "LANG": "en_US.UTF-8", "FLEET_TMUX_SOCKET": "inboxtickets-none-%d" % os.getpid(),
                    "FLEET_COST_MODE": "off", "FLEET_PR_SWEEP_GAP_SEC": "0"}
        self.tickets([{"kind": "github"}])
        self.assigned([issue("o/r", 1, "first ticket"), issue("o/r", 2, "second ticket")])
        with open(os.path.join(self.t, "config", "inbox.toml"), "w") as f:
            f.write('[sources.tickets]\nkind = "mail"\ncmd = ["%s", "%s"]\n' % (sys.executable, FEED))

    def tickets(self, rows):
        with open(os.path.join(self.state, "watch.json"), "w") as f:
            json.dump({"prSweep": {"hosts": [], "tickets": rows}}, f)

    def assigned(self, items):
        with open(os.path.join(self.bin, "search.json"), "w") as f:
            json.dump({"items": items}, f)

    def poll(self):
        r = subprocess.run([FLEET, "inbox", "poll", "--json"], env=self.env, capture_output=True, text=True,
                           timeout=120)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        return [json.loads(line) for line in r.stdout.splitlines() if line.startswith("{")]

    def ids(self, rows):
        return sorted(r["id"] for r in rows if r.get("source") == "tickets")


class OnceTest(Base):
    def test_each_ticket_once(self):
        first = self.poll()
        self.assertEqual(self.ids(first), ["ticket:o/r#1", "ticket:o/r#2"])
        self.assertTrue(all(r["category"] == "task" for r in first), first)
        self.assertEqual({r["thread"] for r in first}, {"o/r#1", "o/r#2"})
        self.assertEqual(self.ids(self.poll()), [], "a second poll reports nothing again")
        self.assertEqual(os.path.getsize(os.path.join(self.bin, "gh.argv")) > 0, True, "the host was asked")
        self.assigned([issue("o/r", 1, "first ticket"), issue("o/r", 2, "second ticket"), issue("o/r", 3, "new")])
        self.assertEqual(self.ids(self.poll()), ["ticket:o/r#3"], "only the newly assigned one")

    def test_a_ticket_watch_already_reported_is_left_out(self):
        os.makedirs(os.path.join(self.state, "watch"))
        with open(os.path.join(self.state, "watch", "pr-sweep.json"), "w") as f:
            json.dump({"tickets": {"o/r#1": "2026-01-01T00:00:00Z"}}, f)
        self.assertEqual(self.ids(self.poll()), ["ticket:o/r#2"])

    def test_no_ticket_entries_prints_nothing(self):
        self.tickets([])
        self.assertEqual(self.ids(self.poll()), [])
        self.assertFalse(os.path.exists(os.path.join(self.bin, "gh.argv")), "no host asked without an entry")


class NoWorkTest(Base):
    def files(self):
        out = set()
        for top, _, names in os.walk(self.state):
            out.update(os.path.relpath(os.path.join(top, n), self.state) for n in names)
        return out

    def test_the_feed_writes_nothing(self):
        before = self.files()
        r = subprocess.run([sys.executable, FEED], env=self.env, capture_output=True, text=True, timeout=60)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(len(r.stdout.splitlines()), 2)
        self.assertEqual(self.files(), before)

    def test_a_poll_starts_no_work(self):
        self.poll()
        other = sorted(p for p in self.files() - {"watch.json"} if not p.startswith("inbox-poll" + os.sep))
        self.assertEqual(other, [], "no call, mesh message, lane or table entry is written")


class HostFailTest(Base):
    def test_a_broken_host_is_one_attention_item(self):
        self.tickets([{"kind": "nope", "name": "bad"}, {"kind": "github"}])
        rows = self.poll()
        self.assertEqual([i for i in self.ids(rows) if i.startswith("ticket:")], ["ticket:o/r#1", "ticket:o/r#2"])
        bad = [r for r in rows if r.get("source") == "tickets" and r["id"].startswith("ticket-error:bad:")]
        self.assertEqual(len(bad), 1, rows)
        self.assertEqual(bad[0]["category"], "attention")
        self.assertEqual([r for r in self.poll() if r.get("source") == "tickets"], [], "reported once")

    def test_an_unreadable_config_fails_the_source(self):
        with open(os.path.join(self.state, "watch.json"), "w") as f:
            f.write("{not json")
        r = subprocess.run([FLEET, "inbox", "poll", "--json"], env=self.env, capture_output=True, text=True,
                           timeout=120)
        self.assertTrue(re.search(r'"source": "tickets".*"error"', r.stdout), r.stdout + r.stderr)


if __name__ == "__main__":
    unittest.main()

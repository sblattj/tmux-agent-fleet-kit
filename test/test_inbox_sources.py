"""Issue #402: INBOX has a SUGGESTED list of what it could read and an ACCEPTED list that only the human writes.

Every test drives the real `bin/fleet inbox ...` in a subprocess with a clean environment: a temp HOME, FLEET_STATE and
FLEET_CONFIG_DIR, a tmux socket that does not exist, and fake source commands that print local JSONL. No mail, chat or
message app is touched, and no call reaches a live desk.

  PollTest     nothing accepted = cmd never runs; one accepted = only its messages, even when cmd prints all three
  HumanTest    an agent role can't accept or drop; the human's shell can; who decided is logged
  AskTest      one call, the human's answer applies, the same difference is not asked twice
  SendersTest  the new-senders row, its downside in the call, and what it may never let in
  UpgradeTest  mail and chat with no list_cmd keep running; a source added later waits for the human
  PrivacyTest  list files are 0600 and hold no message text
Run: python3 -m unittest test/test_inbox_sources.py
"""
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
FLEET = os.path.join(ROOT, "bin", "fleet")
LIB = os.path.join(ROOT, "lib")

READER = """#!/bin/sh
d=$(dirname "$0")
echo run >> "$d/cmd.runs"
echo "$@" >> "$d/cmd.argv"
[ -z "${FLEET_INBOX_ACCEPTED:-}" ] || {
  cp "$FLEET_INBOX_ACCEPTED" "$d/handed.json"
  ls -l "$FLEET_INBOX_ACCEPTED" | cut -c1-10 > "$d/handed.mode"
}
cat "$d/msgs.jsonl"
"""
LISTER = """#!/bin/sh
d=$(dirname "$0")
[ ! -e "$d/list.fail" ] || { echo "list broke" >&2; exit 4; }
cat "$d/list.jsonl"
"""
PLAIN = """#!/bin/sh
cat "$1"
"""


def conv(i, label, count=3, last="2026-01-02T03:04:05Z", **kw):
    return dict({"id": i, "label": label, "count": count, "last": last}, **kw)


THREE = [conv("t-a", "Alice Example", 12, "2026-01-05T00:00:00Z", body="SECRETBODY in a list row"),
         conv("t-b", "Bob Example", 4, "2026-01-04T00:00:00Z"),
         conv("t-c", "Climbing group", 90, "2026-01-03T00:00:00Z")]
SENDERS = {"id": "new-senders", "label": "New senders", "count": 0}


def msg(i, thread, **kw):
    return dict({"id": i, "time": "2026-01-06T00:00:00Z", "from": "x", "chat": "c", "body": "text of " + i,
                 "thread": thread}, **kw)


class Base(unittest.TestCase):
    def setUp(self):
        self.t = tempfile.mkdtemp(prefix="inbox-sources-")
        self.addCleanup(shutil.rmtree, self.t, True)
        for d in ("home", "state", "config", "src"):
            os.makedirs(os.path.join(self.t, d))
        self.state = os.path.join(self.t, "state")
        self.lists = os.path.join(self.state, "inbox-poll")
        self.env = {"PATH": os.environ["PATH"], "HOME": os.path.join(self.t, "home"), "FLEET_STATE": self.state,
                    "FLEET_CONFIG_DIR": os.path.join(self.t, "config"), "USER": "tester", "LANG": "en_US.UTF-8",
                    "FLEET_TMUX_SOCKET": "inboxsources-none-%d" % os.getpid(), "FLEET_COST_MODE": "off"}
        for name, text in (("reader", READER), ("lister", LISTER), ("plain", PLAIN)):
            with open(self.src(name), "w") as f:
                f.write(text)
            os.chmod(self.src(name), 0o755)
        self.rows(THREE)
        self.msgs([msg("m1", "t-a"), msg("m2", "t-b"), msg("m3", "t-c")])
        self.config()

    # --- fixtures
    def src(self, n):
        return os.path.join(self.t, "src", n)

    def jsonl(self, name, rows):
        with open(self.src(name), "w") as f:
            f.writelines(json.dumps(r) + "\n" for r in rows)

    def rows(self, rows):
        self.jsonl("list.jsonl", rows)

    def msgs(self, rows):
        self.jsonl("msgs.jsonl", rows)

    def config(self, texts=True, plain=()):
        out = []
        if texts:
            out.append('[sources.texts]\ncmd = ["%s"]\nlist_cmd = ["%s"]\n' % (self.src("reader"), self.src("lister")))
        for n in plain:
            self.jsonl(n + ".jsonl", [{"id": n + "1", "from": "x", "body": "hello from " + n}])
            out.append('[sources.%s]\ncmd = ["%s", "%s"]\n' % (n, self.src("plain"), self.src(n + ".jsonl")))
        with open(os.path.join(self.env["FLEET_CONFIG_DIR"], "inbox.toml"), "w") as f:
            f.write("\n".join(out))

    # --- running
    def fleet(self, *args, **env):
        return subprocess.run([FLEET, "inbox"] + list(args), env=dict(self.env, **env), capture_output=True, text=True,
                              timeout=60)

    def poll(self, *args, **env):
        r = self.fleet("poll", *args, **env)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        return r

    def ids(self, r):
        return re.findall(r"(?m)^INBOX (\S+ \S+) ", r.stdout)

    def ok(self, *args, **env):
        r = self.fleet("sources", *args, **env)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        return r.stdout

    def refresh(self):
        return self.ok("suggested", "--refresh")

    def ran(self):
        return os.path.exists(self.src("cmd.runs"))

    def py(self, code, *args, **env):
        r = subprocess.run([sys.executable, "-c", "import sys, json; sys.path.insert(0, %r); import fleet_mesh as mesh\n"
                            % LIB + code] + list(args), env=dict(self.env, **env), capture_output=True, text=True,
                           timeout=60)
        self.assertEqual(r.returncode, 0, r.stderr)
        return r.stdout

    def calls(self):
        return json.loads(self.py("print(json.dumps(mesh.decisions()))"))

    def answer(self, cid, text, who=None):
        desk = self.py("print(mesh.desk_name())").strip()
        who = who or desk
        return json.loads(self.py("print(json.dumps(mesh.call_tool('decision_answer', "
                                  "{'id': sys.argv[1], 'answer': sys.argv[2]})))", cid, text,
                                  FLEET_NAME=who, FLEET_ROLE="decide" if who == desk else "inbox"))

    def handed(self):
        with open(self.src("handed.json")) as f:
            return json.load(f)

    def log(self):
        with open(os.path.join(self.lists, "sources-log.jsonl")) as f:
            return [json.loads(line) for line in f]


class PollTest(Base):
    def test_nothing_accepted_never_runs_cmd(self):
        r = self.poll()
        self.assertFalse(self.ran(), "cmd ran with nothing accepted")
        self.assertEqual(self.ids(r), [])
        self.assertIn("INBOX-SKIP texts nothing accepted", r.stderr)

    def test_one_accepted_only_its_messages(self):
        self.refresh()
        self.ok("accept", "texts", "t-b")
        r = self.poll()
        self.assertTrue(self.ran())
        self.assertEqual(self.ids(r), ["texts m2"], "cmd printed all three conversations")
        with open(os.path.join(self.lists, "seen-texts.jsonl")) as f:
            self.assertEqual([json.loads(x)["id"] for x in f], ["m2"], "a left-out message is not recorded")
        self.ok("accept", "texts", "t-a")
        self.assertEqual(self.ids(self.poll()), ["texts m1"])

    def test_what_cmd_is_handed(self):
        self.refresh()
        self.ok("accept", "texts", "t-b")
        self.poll()
        h = self.handed()
        self.assertEqual((h["source"], h["accepted"], h["declined"]), ("texts", ["t-b"], []))
        self.assertRegex(h["since"]["t-b"], r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ$")
        with open(self.src("handed.mode")) as f:
            self.assertEqual(f.read().strip(), "-rw-------")
        with open(self.src("cmd.argv")) as f:
            self.assertNotIn("t-b", f.read(), "ids never go in argv")

    def test_drop_stops_it_at_the_next_poll(self):
        self.refresh()
        self.ok("accept", "texts", "t-a", "t-b")
        self.assertEqual(self.ids(self.poll()), ["texts m1", "texts m2"])
        self.msgs([msg("m4", "t-a"), msg("m5", "t-b")])
        self.ok("drop", "texts", "t-a")
        self.assertEqual(self.ids(self.poll()), ["texts m5"])
        self.ok("drop", "texts")  # the whole source
        os.remove(self.src("cmd.runs"))
        self.poll()
        self.assertFalse(self.ran(), "nothing left accepted, so cmd does not run")

    def test_an_item_with_no_thread_is_left_out(self):
        self.refresh()
        self.ok("accept", "texts", "t-a")
        self.msgs([{"id": "m9", "body": "no thread"}, msg("m1", "t-a")])
        self.assertEqual(self.ids(self.poll()), ["texts m1"])

    def test_an_unreadable_accepted_list_reads_nothing(self):
        self.config(plain=["mail"])
        self.assertEqual(self.ids(self.poll()), ["mail mail1"])
        self.jsonl("mail.jsonl", [{"id": "mail2", "body": "later"}])
        with open(os.path.join(self.lists, "accepted.json"), "w") as f:
            f.write("{broken")
        r = self.fleet("poll")
        self.assertEqual(r.returncode, 2)
        self.assertEqual(self.ids(r), [])
        os.remove(os.path.join(self.lists, "accepted.json"))  # gone: not an upgrade again, the log says so
        self.assertEqual(self.ids(self.poll()), [])


class HumanTest(Base):
    def test_agent_roles_are_refused(self):
        self.refresh()
        for role in ("inbox", "decide", "route", "worker"):
            r = self.fleet("sources", "accept", "texts", "t-a", FLEET_ROLE=role)
            self.assertEqual(r.returncode, 3, "%s: %s" % (role, r.stderr))
            self.assertIn("only the human", r.stderr)
        self.ok("accept", "texts", "t-a")  # control: the human's own shell
        self.assertEqual(self.fleet("sources", "drop", "texts", "t-a", FLEET_ROLE="inbox").returncode, 3)
        self.assertEqual(self.ids(self.poll()), ["texts m1"])
        self.assertEqual((self.log()[-1]["by"], self.log()[-1]["added"]), ("human:tester", ["t-a"]))

    def test_only_listed_conversations_can_be_accepted(self):
        self.refresh()
        r = self.fleet("sources", "accept", "texts", "t-zzz")
        self.assertEqual(r.returncode, 1)
        self.assertIn("not in the suggested list", r.stderr)
        self.assertEqual(self.fleet("sources", "accept", "texts").returncode, 1, "name the conversations, or --all")
        self.ok("accept", "texts", "--all")
        self.assertEqual(len(self.ids(self.poll())), 3)


class AskTest(Base):
    def ask(self):
        self.poll(FLEET_ROLE="inbox", FLEET_NAME="INBOX")
        return self.calls()

    def test_accept_all_by_the_desk(self):
        rows = self.ask()
        self.assertEqual(len(rows), 1)
        q = rows[0]["question"]
        for label in ("Alice Example", "Bob Example", "Climbing group"):
            self.assertIn(label, q)
        self.assertNotIn("t-a", q)
        self.assertEqual(len(self.ask()), 1, "one call at a time")
        self.assertFalse(self.ran(), "nothing is read before the answer")
        self.answer(rows[0]["id"], "a")
        r = self.poll(FLEET_ROLE="inbox", FLEET_NAME="INBOX")
        self.assertEqual(len(self.ids(r)), 3, "the answer applies to the same poll")
        self.assertEqual(len(self.calls()), 1)
        self.assertEqual((self.log()[-1]["by"], self.log()[-1]["how"], self.log()[-1]["callId"]),
                         (self.py("print(mesh.desk_name())").strip(), "call", rows[0]["id"]))

    def test_pick_by_number_uses_the_rows_of_the_call(self):
        rows = self.ask()
        self.assertRegex(rows[0]["question"], r"\+2 [^;]*Bob Example")
        self.rows(list(reversed(THREE)) + [conv("t-0", "Newest", 1, "2026-02-01T00:00:00Z")])
        self.refresh()  # the list moves while the call is open
        self.answer(rows[0]["id"], "+2")
        self.assertEqual(self.ids(self.poll()), ["texts m2"])
        rows = self.calls()
        self.assertEqual(len(rows), 2, "the conversation that came later is asked about")
        self.assertIn("Newest", rows[1]["question"])
        self.assertNotIn("Alice", rows[1]["question"], "seen and not taken: not asked again")

    def test_the_ways_to_type_an_answer(self):
        for text, want in (("accept all", 3), ("a: accept all", 3), ("b: +1 +3", 2), ("b +2", 1), ("(b) 2", 1),
                           ("1, 3", 2), ("pick 2", 1), ("accept all but 2", 0)):
            with self.subTest(text):
                self.setUp()
                self.answer(self.ask()[0]["id"], text)
                self.assertEqual(len(self.ids(self.poll())), want)

    def test_pick_without_numbers_asks_again(self):
        self.answer(self.ask()[0]["id"], "b")
        rows = self.ask()
        self.assertEqual(len(rows), 2, "the human wants some of them, so the call comes back for the numbers")
        self.answer(rows[1]["id"], "+2")
        self.assertEqual(self.ids(self.poll()), ["texts m2"])

    def test_keep_and_free_text_change_nothing_and_are_not_reasked(self):
        for text in ("c", "maybe the 2 newest ones", "1-3", "-1"):
            with self.subTest(text):
                self.setUp()
                rows = self.ask()
                self.answer(rows[0]["id"], text)
                self.ask()
                self.assertEqual(len(self.ask()), 1)
                self.assertFalse(self.ran())

    def test_counts_and_dates_are_not_a_difference(self):
        rows = self.ask()
        self.answer(rows[0]["id"], "c")
        self.ask()
        self.rows([dict(r, count=r["count"] + 1, last="2026-03-01T00:00:00Z") for r in THREE])
        self.refresh()
        self.assertEqual(len(self.ask()), 1)

    def test_an_answer_that_is_not_the_humans_writes_nothing(self):
        rows = self.ask()
        result = self.answer(rows[0]["id"], "a", who="INBOX")
        self.assertTrue(result["isError"], result)
        self.ask()
        self.assertFalse(self.ran())

    def test_a_gone_conversation_is_offered_as_a_drop(self):
        self.refresh()
        self.ok("accept", "texts", "--all")
        self.rows(THREE[:2])
        self.refresh()
        rows = self.ask()
        self.assertEqual(len(rows), 1)
        self.assertRegex(rows[0]["question"], r"-1 [^;]*Climbing group")
        self.answer(rows[0]["id"], "a")
        self.msgs([msg("m7", "t-c"), msg("m8", "t-a")])
        self.assertEqual(self.ids(self.poll()), ["texts m8"])

    def test_an_empty_or_failed_list_offers_no_drop(self):
        self.refresh()
        self.ok("accept", "texts", "--all")
        self.rows([])
        self.refresh()
        self.assertEqual(self.ask(), [])
        self.rows(THREE)
        self.refresh()
        with open(self.src("list.fail"), "w"):
            pass
        r = self.fleet("sources", "suggested", "--refresh")
        self.assertIn("list broke", r.stdout + r.stderr)
        self.assertIn("Alice Example", r.stdout, "the last good list stays")
        self.assertEqual(self.ask(), [])

    def test_a_long_list_offers_only_what_it_shows(self):
        self.rows([conv("t-%02d" % i, "Person %02d" % i, 1, "2026-01-%02dT00:00:00Z" % (i + 1)) for i in range(25)])
        rows = self.ask()
        q = rows[0]["question"]
        self.assertIn("Person 24", q)
        self.assertNotIn("Person 00", q)
        self.assertIn("5 more", q)
        self.answer(rows[0]["id"], "a")
        self.msgs([msg("x", "t-00"), msg("y", "t-24")])
        self.assertEqual(self.ids(self.poll()), ["texts y"], "accept all takes only the rows the human saw")
        self.assertEqual(len(self.ask()), 1)

    def test_one_not_shown_is_asked_once_it_gets_a_new_message(self):
        people = [conv("t-%02d" % i, "Person %02d" % i, 1, "2026-01-%02dT00:00:00Z" % (i + 1)) for i in range(25)]
        self.rows(people)
        self.answer(self.ask()[0]["id"], "+1")
        self.refresh()
        self.assertEqual(len(self.ask()), 1, "nothing moved")
        self.ok("drop", "texts", "t-01")  # the human's own no is final, and leaves the others as they were
        for i in (0, 1, 23):  # not shown, dropped, shown and not taken
            people[i] = dict(people[i], count=2, last="2026-02-01T00:00:00Z")
        self.rows(people)
        self.refresh()
        rows = self.ask()
        self.assertEqual(len(rows), 2)
        self.assertIn("Person 00", rows[1]["question"])
        for label in ("Person 01", "Person 02", "Person 23"):
            self.assertNotIn(label, rows[1]["question"])
        self.msgs([msg("x", "t-00")])
        self.assertEqual(self.ids(self.poll()), [], "a suggestion is not read")
        self.answer(rows[1]["id"], "c")
        self.ask()
        people[0] = dict(people[0], last="2026-03-01T00:00:00Z")
        self.rows(people)
        self.refresh()
        self.assertEqual(len(self.ask()), 2, "seen and not taken by now")

    def test_several_active_again_share_one_call_after_the_open_one(self):
        people = [conv("t-%02d" % i, "Person %02d" % i, 1, "2026-01-%02dT00:00:00Z" % (i + 1)) for i in range(25)]
        self.rows(people)
        rows = self.ask()
        self.rows([dict(p, last="2026-02-01T00:00:00Z") if i < 3 else p for i, p in enumerate(people)])
        self.refresh()
        self.assertEqual(len(self.ask()), 1, "the first call is still open")
        self.answer(rows[0]["id"], "c")
        rows = self.ask()
        self.assertEqual(len(rows), 2, "one call for all three")
        self.assertEqual(re.findall(r"Person \d\d", rows[1]["question"]), ["Person 00", "Person 01", "Person 02"])
        self.assertEqual(len(self.ask()), 2)

    def test_cost_mode_and_no_mark_hold_the_ask(self):
        self.poll(FLEET_COST_MODE="on")
        self.poll("--no-mark")
        self.assertEqual(self.calls(), [])
        self.assertEqual(len(self.ask()), 1)  # control

    def test_json_stdout_stays_json(self):
        self.config(plain=["mail"])
        r = self.poll("--json")
        self.assertEqual([json.loads(x)["id"] for x in r.stdout.splitlines()], ["mail1"])
        self.assertIn("asked DECIDE", r.stderr)


class SendersTest(Base):
    def setUp(self):
        super().setUp()
        self.rows(THREE + [SENDERS])

    def test_the_call_shows_the_downside(self):
        self.poll()
        row = self.calls()[0]
        self.assertIn("people you never picked", row["question"])
        self.assertIn("people you never picked", row["options"][0]["downside"])

    def test_lets_in_new_ones_never_the_left_out_ones(self):
        self.refresh()
        self.ok("accept", "texts", "t-a", "new-senders")
        via = {"via": "new-senders"}
        self.msgs([msg("m1", "t-a"), msg("m2", "t-b", **via), msg("m3", "t-new", **via), msg("m4", "t-new2"),
                   {"id": "m5", "body": "no thread", "via": "new-senders"}])
        self.assertEqual(self.ids(self.poll()), ["texts m1", "texts m3"],
                         "t-b was listed and left out; t-new2 has no via")
        h = self.handed()
        self.assertEqual(sorted(h["declined"]), ["t-b", "t-c"])
        self.assertIn("new-senders", h["since"])

    def test_rows_the_call_did_not_show_stay_out(self):
        self.rows([conv("t-%02d" % i, "Person %02d" % i, 1, "2026-01-%02dT00:00:00Z" % (i + 1)) for i in range(25)]
                  + [SENDERS])
        self.poll()
        self.answer(self.calls()[0]["id"], "a")
        via = {"via": "new-senders"}
        self.msgs([msg("x", "t-00", **via), msg("y", "t-24"), msg("z", "t-new", **via)])
        self.assertEqual(self.ids(self.poll()), ["texts y", "texts z"], "t-00 was listed but not shown")
        self.assertEqual(self.handed()["declined"], ["t-%02d" % i for i in range(5)])
        self.assertEqual(len(self.calls()), 1)

    def test_not_accepted_lets_in_nobody(self):
        self.refresh()
        self.ok("accept", "texts", "t-a")
        self.msgs([msg("m3", "t-new", via="new-senders")])
        self.assertEqual(self.ids(self.poll()), [])

    def test_a_dropped_new_sender_stays_out_and_is_not_asked(self):
        self.refresh()
        self.ok("accept", "texts", "new-senders")
        self.rows(THREE + [SENDERS, conv("t-new", "New Person")])
        self.refresh()
        self.poll()
        self.assertEqual(self.calls(), [], "new-senders already reads it, so there is nothing to ask")
        self.msgs([msg("m3", "t-new", via="new-senders")])
        self.assertEqual(self.ids(self.poll()), ["texts m3"])
        self.ok("drop", "texts", "t-new")
        self.msgs([msg("m6", "t-new", via="new-senders")])
        self.assertEqual(self.ids(self.poll()), [])


class UpgradeTest(Base):
    def test_existing_sources_keep_running_with_no_call(self):
        self.config(texts=False, plain=["mail", "chat"])
        self.assertEqual(self.ids(self.poll()), ["mail mail1", "chat chat1"])
        self.assertEqual(self.calls(), [])

    def test_a_source_added_later_waits_for_the_human(self):
        self.config(texts=False, plain=["mail"])
        self.poll()
        self.config(texts=False, plain=["mail", "forum"])
        r = self.poll()
        self.assertNotIn("forum forum1", self.ids(r))
        rows = self.calls()
        self.assertEqual(len(rows), 1)
        self.assertIn("forum", rows[0]["question"])
        self.answer(rows[0]["id"], "a")
        self.assertIn("forum forum1", self.ids(self.poll()))

    def test_drop_a_whole_source(self):
        self.config(texts=False, plain=["mail", "chat"])
        self.ok("drop", "mail")
        self.assertEqual(self.ids(self.poll()), ["chat chat1"])
        self.assertEqual(self.calls(), [], "what the human just dropped is not offered back")


class PrivacyTest(Base):
    def test_files_are_private_and_hold_no_message_text(self):
        self.poll()
        self.answer(self.calls()[0]["id"], "a")
        self.poll()
        names = os.listdir(self.lists)
        for n in ("suggested.json", "accepted.json", "sources-ask.json", "sources-log.jsonl"):
            self.assertIn(n, names)
        for n in names:
            p = os.path.join(self.lists, n)
            with open(p) as f:
                text = f.read()
            self.assertNotIn("SECRETBODY", text, n)
            self.assertNotIn("text of m", text, n)
            if n != ".lock":
                self.assertEqual(stat.S_IMODE(os.stat(p).st_mode), 0o600, n)
        self.assertEqual([n for n in names if n.startswith("handed-")], [], "the file cmd reads is gone after the run")


if __name__ == "__main__":
    unittest.main()

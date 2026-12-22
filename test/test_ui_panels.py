#!/usr/bin/env python3
"""The panel routes burn, outbox, decisions/recent and relay/messages (docs/ui/api-v1.md "Panels", refs #989).

Equal: each body holds what the CLI verb prints as JSON on the same fixture. Isolated: a source that hangs or fails
never holds or breaks another, and says so on its own panel. All data is made up. The hang is real: a named pipe where
the relay's ledger goes blocks the reader's open() until it is killed.
Run: python3 -m unittest test.test_ui_panels -v"""
import datetime
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
from ui_harness import LIB, ROOT, UiCase, example  # noqa: E402
from ui_shape import NULLABLE, assert_shape  # noqa: E402

import fleet_ui_api  # noqa: E402
import fleet_ui_panels as panels  # noqa: E402

FLEET = os.path.join(ROOT, "bin", "fleet")
AS = os.path.join(HERE, "fleet_as.py")
BOUND = 60  # a hang guard on polls, not a wait


def iso(ago):
    return (datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(seconds=ago)).strftime("%Y-%m-%dT%H:%M:%SZ")


def wait_for(cond, what):
    end = time.monotonic() + BOUND
    while time.monotonic() < end:
        got = cond()
        if got:
            return got
        time.sleep(0.05)
    raise AssertionError("no %s within %d s" % (what, BOUND))


class PanelCase(UiCase):
    def setUp(self):
        super().setUp()
        self.addCleanup(panels._entries.clear)

    def cli(self, *args):
        p = subprocess.run([FLEET] + list(args), env=self.env, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                           timeout=BOUND)
        self.assertEqual(p.returncode, 0, p.stderr.decode())
        return json.loads(p.stdout.decode())

    def ready(self, fn, *args):
        """The route's body once its first read is done."""
        def got():
            status, body = fn(self.ctx(), *args)
            self.assertEqual(status, 200)
            return None if body["loading"] else body
        return wait_for(got, "data from %s" % fn.__name__)

    def usage(self, ago_out):
        """One Claude transcript with a call per (seconds ago, out tokens)."""
        d = os.path.join(self.tmp, ".claude", "projects", "-home-demo")
        os.makedirs(d, exist_ok=True)
        sid = "0000000a-0000-4000-8000-00000000000a"
        with open(os.path.join(d, sid + ".jsonl"), "w") as f:
            for n, (ago, out) in enumerate(ago_out):
                f.write(json.dumps({"type": "assistant", "sessionId": sid, "timestamp": iso(ago), "requestId": "r%d" % n,
                                    "message": {"id": "m%d" % n, "role": "assistant", "model": "claude-x", "usage": {
                                        "input_tokens": 10, "cache_creation_input_tokens": 20,
                                        "cache_read_input_tokens": 30, "output_tokens": out}}}) + "\n")

    def relay_rows(self, n):
        d = os.path.join(self.state, "relay", "seen")
        os.makedirs(d, exist_ok=True)
        with open(os.path.join(d, "bravo.jsonl"), "w") as f:
            for i in range(n):
                f.write(json.dumps({"id": "%032x" % i, "seq": i, "status": "delivered", "at": iso(600 - i), "detail": "",
                                    "from_lane": "bob", "to_lane": "demo-api", "line": "made-up line %d" % i}) + "\n")

    def hang_relay(self):
        os.makedirs(os.path.join(self.state, "relay"), exist_ok=True)
        os.mkfifo(os.path.join(self.state, "relay", "outbox.jsonl"))

    def break_outbox(self):
        os.makedirs(os.path.join(self.state, "outbox"), exist_ok=True)
        with open(os.path.join(self.state, "outbox", "ledger.json"), "w") as f:
            f.write("{not json")


class TestSameAsTheCli(PanelCase):
    def test_burn_totals(self):
        self.usage([(60, 1), (7200, 100), (2 * 86400, 10000), (5 * 86400, 1000000)])
        body = self.ready(panels.burn)
        want = self.cli("burn", "--json")["totals"]
        for k in ("h1", "h24", "d3", "d7"):
            got = dict(body[k])
            total = got.pop("total")
            self.assertEqual(got, want[k], k)
            self.assertEqual(total, sum(want[k].values()), k)
        self.assertEqual([body[k]["out"] for k in ("h1", "h24", "d3", "d7")], [1, 101, 10101, 1010101])
        self.assertNotIn("$", json.dumps(body))
        assert_shape(self, body, example("burn"), NULLABLE["burn"])

    def answered(self, *rows):
        """More answered calls in this test's own copy of the state: the shared fixture has one, Q900."""
        for cid, at, letter in rows:
            with open(os.path.join(self.state, "decisions.jsonl"), "a") as f:
                f.write(json.dumps({"id": cid, "from": "demo-docs", "question": "Made-up call %s (a) yes (b) no" % cid,
                                    "origin": "lane", "at": at, "status": "answered", "answer": cid[1:] + letter,
                                    "answeredAt": at, "options": []}) + "\n")
            with open(os.path.join(self.state, "decisions-log.jsonl"), "a") as f:
                f.write(json.dumps({"id": cid, "at": at, "asker": "demo-docs", "verbatim": cid[1:] + letter,
                                    "relayedTo": ["demo-docs"]}) + "\n")

    def test_decisions_and_the_limit(self):
        self.answered(("Q903", "2026-11-30T18:30:00Z", "a"), ("Q904", "2026-11-30T18:40:00Z", "b"))
        want = self.cli("decisions", "recent", "--json", "--limit", "200")
        self.assertEqual([r["id"] for r in want], ["Q904", "Q903", "Q900"])
        self.assertEqual(self.ready(panels.decisions_recent, 2)["decisions"], want[:2])
        body = self.ready(panels.decisions_recent, 200)
        self.assertEqual(body["decisions"], want)
        assert_shape(self, body, example("decisions-recent"), NULLABLE["decisions-recent"])
        self.assertEqual(self.ready(panels.decisions_recent, 1)["decisions"], want[:1])
        self.assertEqual(self.ready(panels.decisions_recent, 0)["decisions"], want[:1])

    def test_relay_and_the_limit(self):
        self.relay_rows(panels.LIMIT_MAX + 5)
        want = self.cli("relay", "messages", "--json", "--limit", "0")["messages"]
        self.assertEqual(len(want), panels.LIMIT_MAX + 5)
        self.assertEqual(self.ready(panels.relay_messages, 3)["messages"], want[:3])
        body = self.ready(panels.relay_messages)
        self.assertEqual(body["messages"], want[:50])
        assert_shape(self, body, example("relay-messages"), NULLABLE["relay-messages"])
        self.assertEqual(self.ready(panels.relay_messages, 10 ** 6)["messages"], want[:panels.LIMIT_MAX])

    def test_desks(self):
        want = self.cli("desk-view", "--json")
        self.assertTrue(want)
        body = self.ready(panels.desks)
        self.assertEqual([(d["name"], d["state"], d["healthy"]) for d in body["desks"]],
                         [(d["name"], d["state"], d["healthy"]) for d in want])
        assert_shape(self, body, example("desks"), NULLABLE["desks"])

    def test_outbox_as_the_human(self):
        """The hub runs as the human, so the read is made under a detached parent, as a lane sees less (#777)."""
        body = os.path.join(self.tmp, "body.md")
        with open(body, "w") as f:
            f.write("made-up draft text\n")
        self.env["FLEET_CONFIG_DIR"] = os.path.join(self.tmp, "config")
        for mid in ("draft-live", "draft-old-card", "draft-no-card"):
            subprocess.run([FLEET, "outbox", "add", mid, "--app", "teams", "--thread", "t-" + mid, "--chat", "c-" + mid,
                            "--topic", "made-up topic", "--text-file", body, "--from", "demo-api"], env=self.env,
                           check=True, stdout=subprocess.DEVNULL, timeout=BOUND)
        ledger = os.path.join(self.state, "outbox", "ledger.json")
        set_up = ("import json,sys,fleet_outbox_numbers as n\np=sys.argv[1]\nd=json.load(open(p))\n"
                  "for i in ('draft-live','draft-old-card'):\n"
                  " m=d[i]; m['state']='verified'\n"
                  " m['sendPreview']={'version':'v1','number':7,'letter':'b','way':'copy','what':n.desk.what(m)}\n"
                  "d['draft-old-card']['sendPreview'].update(number=8,what='what an older card showed')\n"
                  "json.dump(d,open(p,'w'))\n")
        env = dict(self.env, PYTHONPATH=LIB)
        subprocess.run([sys.executable, "-c", "import fleet_outbox\n" + set_up, ledger], env=env, check=True,
                       timeout=BOUND)

        def human(*argv):
            p = subprocess.run([sys.executable, AS, "human", "--"] + list(argv), env=env, stdout=subprocess.PIPE,
                               stderr=subprocess.PIPE, timeout=BOUND)
            self.assertEqual(p.returncode, 0, p.stderr.decode())
            return json.loads(p.stdout.decode())
        route = ("import json,time,fleet_ui_api as a,fleet_ui_panels as p\n"
                 "end=time.time()+50\n"
                 "while True:\n"
                 " b=p.outbox(a.Ctx())[1]\n"
                 " if not b['loading'] or time.time()>end: break\n"
                 "print(json.dumps(b))")
        got = human(sys.executable, "-c", route)
        want = human(FLEET, "outbox", "ll", "--json")
        self.assertEqual(got["drafts"], [{k: r[k] for k in panels.DRAFT_FIELDS} for r in want])
        assert_shape(self, got, example("outbox"), NULLABLE["outbox"])
        rows = {r["id"]: r for r in got["drafts"]}
        self.assertEqual({r["app"] for r in got["drafts"]}, {"teams"})  # so the page can say where to paste a copy draft
        self.assertEqual(rows["draft-live"]["number"], "7b")
        self.assertIsNone(rows["draft-old-card"]["number"], "a card that shows older text has no live number")
        self.assertIsNone(rows["draft-no-card"]["number"])
        self.assertEqual((rows["draft-live"]["line"], rows["draft-live"]["topic"]), ("made-up draft text", "made-up topic"))

    def test_draft_text_is_the_verbs_answer_and_a_lane_gets_the_reason_only(self):
        body = os.path.join(self.tmp, "body.md")
        with open(body, "w") as f:
            f.write("made-up first line\n\nmade-up last line\n")
        self.env["FLEET_CONFIG_DIR"] = os.path.join(self.tmp, "config")
        subprocess.run([FLEET, "outbox", "add", "draft-demo", "--app", "teams", "--thread", "t-demo", "--chat", "Robin",
                        "--topic", "shed", "--text-file", body, "--from", "demo-api"], env=self.env, check=True,
                       stdout=subprocess.DEVNULL, timeout=BOUND)
        ask = "import json,sys,fleet_ui_api as a,fleet_ui_panels as p\nprint(json.dumps(p.draft_text(a.Ctx(),sys.argv[1])[1]))"

        def read(role, mid):
            p = subprocess.run([sys.executable, AS, role, "--", sys.executable, "-c", ask, mid],
                               env=dict(self.env, PYTHONPATH=LIB), stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=BOUND)
            self.assertEqual(p.returncode, 0, p.stderr.decode())
            return json.loads(p.stdout.decode())
        got = read("human", "draft-demo")
        self.assertEqual((got["text"], got["number"], got["withheld"]), ("made-up first line\n\nmade-up last line", None, None))
        self.assertTrue(got["cardWhy"])
        assert_shape(self, got, example("outbox-text"), NULLABLE["outbox-text"] + ("number", "way"))
        self.assertEqual(read("human", "--help")["withheld"]["code"], "unknown")
        self.assertEqual(read("human", "draft-gone")["withheld"]["code"], "unknown")
        lane = read("lane:worker:demo-other", "draft-demo")
        self.assertEqual((lane["withheld"]["code"], lane["text"]), ("caller", None))
        self.assertNotIn("made-up", json.dumps(lane))

    def test_encoded_draft_id_through_http(self):
        for method, verb, fn in (("GET", "text", "draft_text"), ("POST", "snooze", "snooze_draft")):
            with mock.patch.object(panels, fn, return_value=(200, {})) as action:
                for part, mid in (("a-b", "a-b"), ("a%3Ab", "a:b"), ("a%40b", "a@b"),
                                  ("a%252Fb", None), ("a%2Fb", None), ("a%253Ab", None), ("a%0Ab", None)):
                    with self.subTest(method=method, part=part):
                        action.reset_mock()
                        req = mock.Mock(path="/api/v1/outbox/%s/%s" % (part, verb), headers={})
                        fleet_ui_api.handle(req, method)
                        self.assertEqual(req._send.call_args.args[0], 200 if mid else 404)
                        if mid:
                            self.assertEqual(action.call_args.args[1], mid)
                        else:
                            action.assert_not_called()

    def test_a_snooze_leaves_the_drafts_as_a_count_and_a_refusal_has_its_reason(self):
        """Issue #1054, through the hub's own dispatch: the button's route, the list right after it, and a refusal."""
        body = os.path.join(self.tmp, "body.md")
        with open(body, "w") as f:
            f.write("made-up draft text\n")
        self.env["FLEET_CONFIG_DIR"] = os.path.join(self.tmp, "config")
        for mid in ("d1", "d2"):
            subprocess.run([FLEET, "outbox", "add", mid, "--app", "teams", "--thread", "t-" + mid, "--chat", "c-" + mid,
                            "--topic", "shed", "--text-file", body, "--from", "demo-api"], env=self.env, check=True, stdout=subprocess.DEVNULL,
                           timeout=BOUND)
        ask = ("import json,time,fleet_ui_api as a,fleet_ui_panels as p\nc=a.Ctx()\n"
               "def drafts():\n"
               " end=time.time()+50\n"
               " while True:\n"
               "  b=p.outbox(c)[1]\n"
               "  if not b['loading'] or time.time()>end: return b\n"
               "def snooze(mid,when):\n"
               " try: return p.snooze_draft(c,mid,when)\n"
               " except a.ApiError as e: return [e.status,e.code,e.detail]\n"
               "print(json.dumps([drafts(),snooze('d1','3h'),drafts(),snooze('d1','someday'),snooze('gone',None),snooze('--help',None)]))")
        p = subprocess.run([sys.executable, AS, "human", "--", sys.executable, "-c", ask], env=dict(self.env, PYTHONPATH=LIB),
                           stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=BOUND * 3)
        self.assertEqual(p.returncode, 0, p.stderr.decode())
        before, done, after, bad, gone, flag = json.loads(p.stdout.decode())
        self.assertEqual(([r["id"] for r in before["drafts"]], before["snoozed"]), (["d1", "d2"], 0))
        self.assertEqual((done[0], done[1]["ok"], done[1]["id"]), (200, True, "d1"))
        self.assertRegex(done[1]["snoozedUntil"], r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ$")
        self.assertEqual(([r["id"] for r in after["drafts"]], after["snoozed"]), (["d2"], 1))
        assert_shape(self, after, example("outbox"), NULLABLE["outbox"])
        for got, why in ((bad, "a duration"), (gone, "no message gone"), (flag, "no message --help")):
            self.assertEqual(got[:2], [409, "refused"])
            self.assertIn(why, got[2])

    def test_a_snooze_that_failed_is_no_refusal_and_the_list_is_read_anew(self):
        ask = ("import json,fleet_ui_api as a,fleet_ui_panels as p\nc=a.Ctx()\nout=[]\n"
               "def late(src,state): raise p.SourceError('too slow')\n"
               "p.run=late\np._entries[(c.state,'outbox')]=p.Entry()\n"
               "try: p.snooze_draft(c,'d1',None)\n"
               "except a.ApiError as e: out=[e.status,e.code,(c.state,'outbox') in p._entries]\n"
               "print(json.dumps(out))")
        got = subprocess.check_output([sys.executable, "-c", ask], env=dict(self.env, PYTHONPATH=LIB), timeout=BOUND)
        self.assertEqual(json.loads(got.decode()), [503, "source_failed", False])

    def test_outbox_read_takes_no_lock(self):
        import fcntl
        os.makedirs(os.path.join(self.state, "outbox"), exist_ok=True)
        lock = subprocess.check_output([sys.executable, "-c", "import fleet_outbox; print(fleet_outbox.LOCK)"],
                                       env=dict(self.env, PYTHONPATH=LIB), timeout=BOUND).decode().strip()
        os.makedirs(os.path.dirname(lock), exist_ok=True)
        with open(lock, "a") as f:
            fcntl.flock(f, fcntl.LOCK_EX)
            p = subprocess.run([sys.executable, AS, "human", "--", FLEET, "outbox", "ll", "--json", "--read-only"],
                               env=self.env, stdout=subprocess.PIPE, timeout=BOUND)
        self.assertEqual((p.returncode, json.loads(p.stdout.decode())), (0, []))


class TestUnknown(PanelCase):
    def test_a_total_the_verb_does_not_give_is_null_never_0(self):
        full = {"in": 0, "cacheWrite": 0, "cacheRead": 0, "out": 0}
        with mock.patch.object(panels, "run", lambda src, state: {"totals": {
                "h1": full, "h24": None, "d3": {"in": 1}}}):
            body = self.ready(panels.burn)
        self.assertEqual(body["h1"], dict(full, total=0))  # a quiet hour is a real 0
        self.assertEqual([body[k] for k in ("h24", "d3", "d7")], [None] * 3)


class TestSlowAndBroken(PanelCase):
    def test_a_first_read_under_way_says_loading_with_no_made_up_empty_list(self):
        self.hang_relay()
        with mock.patch.object(panels.SOURCES["relay"], "wait", 0.05):
            status, body = panels.relay_messages(self.ctx())
        self.assertEqual((status, body["loading"], body["messages"], body["at"], body["ageSec"]),
                         (200, True, None, None, None))
        panels._kill(wait_for(lambda: list(panels._children), "child")[0])
        wait_for(lambda: not panels._children, "end of the read")

    def test_a_read_that_hangs_is_killed_at_its_timeout_and_the_panel_says_so(self):
        self.hang_relay()
        with mock.patch.object(panels.SOURCES["relay"], "timeout", 1), mock.patch.object(panels.SOURCES["relay"], "wait", 30):
            with self.assertRaises(fleet_ui_api.ApiError) as c:
                panels.relay_messages(self.ctx())
        self.assertEqual((c.exception.status, c.exception.code), (503, "source_failed"))
        self.assertIn("fleet relay messages took over 1 s", c.exception.detail)
        self.assertFalse(panels._children)

    def test_one_read_at_a_time_however_many_ask(self):
        reads = []

        def slow(src, state):
            reads.append(1)
            time.sleep(0.3)
            return []
        with mock.patch.object(panels, "run", slow), mock.patch.object(panels.SOURCES["decisions"], "wait", 0):
            for _ in range(20):
                panels.decisions_recent(self.ctx())
            self.ready(panels.decisions_recent)
        self.assertEqual(len(reads), 1)

    def test_a_failed_refresh_keeps_the_old_data_and_rests_before_the_next_try(self):
        calls = []

        def run(src, state):
            calls.append(1)
            if len(calls) > 1:
                raise panels.SourceError("made-up failure")
            return [{"id": "Q1"}]
        src = panels.SOURCES["decisions"]
        with mock.patch.object(panels, "run", run):
            first = self.ready(panels.decisions_recent)
            self.assertEqual((first["stale"], first["error"]), (False, None))
            entry = panels._entries[(self.state, "decisions")]
            entry.read -= src.ttl  # due now
            panels.decisions_recent(self.ctx())
            body = wait_for(lambda: (lambda b: b["error"] and b)(panels.decisions_recent(self.ctx())[1]), "error")
            for _ in range(5):
                panels.decisions_recent(self.ctx())
        self.assertEqual(body["decisions"], [{"id": "Q1"}])
        self.assertEqual((body["stale"], body["error"], body["at"]), (True, "made-up failure", first["at"]))
        self.assertGreaterEqual(body["ageSec"], src.ttl)
        self.assertEqual(len(calls), 2)

    def test_the_rev_changes_with_the_data_and_not_with_its_age(self):
        with mock.patch.object(panels, "run", lambda src, state: [{"id": "Q1"}]):
            one = self.ready(panels.decisions_recent)
            panels._entries[(self.state, "decisions")].read -= 5
            two = self.ready(panels.decisions_recent)
        self.assertEqual(one["rev"], two["rev"])
        self.assertGreater(two["ageSec"], one["ageSec"])


class TestHostData(PanelCase):
    """A fixture hub never sees the host's own data, whatever the lane that runs the test has in its environment."""
    # names lib/ reads that name no data of the host's: the terminal, the shell, the build and where tools are
    HARMLESS = {"PATH", "HOME", "USER", "SHELL", "TERM", "COLUMNS", "NO_COLOR", "PORT", "SSL_CERT_DIR",
                "CARGO_TARGET_DIR", "PLAYWRIGHT_BROWSERS_PATH", "TMPDIR"}

    def setUp(self):
        before = dict(os.environ)

        def restore():  # runs after tearDown, which puts the planted names back
            os.environ.clear()
            os.environ.update(before)
        self.addCleanup(restore)
        self.host = tempfile.mkdtemp(prefix="fleet-ui-host-")
        self.addCleanup(shutil.rmtree, self.host, True)
        self.names = self.names_lib_reads()
        os.environ.update(dict.fromkeys(self.names, self.host))
        super().setUp()

    def names_lib_reads(self):
        out = set()
        for base, _, files in os.walk(LIB):
            for name in files:
                if name.endswith(".py"):
                    with open(os.path.join(base, name), encoding="utf-8") as f:
                        out.update(re.findall(r"""(?:environ(?:\.get\(|\.pop\(|\[)|getenv\()\s*["']([A-Z][A-Z0-9_]+)["']""",
                                              f.read()))
        return out - self.HARMLESS

    def test_no_name_the_kit_reads_gets_through(self):
        for name in ("CODEX_HOME", "CLAUDE_CONFIG_DIR", "XDG_DATA_HOME", "XDG_STATE_HOME", "KIRO_HOME", "FLEET_STATE"):
            self.assertIn(name, self.names)  # the scan finds the ones known to matter
        for env in (self.env, os.environ):
            self.assertEqual(sorted(k for k, v in env.items() if v == self.host), [])
            self.assertEqual(env["HOME"], self.tmp)

    def test_a_hub_counts_none_of_the_hosts_tokens(self):
        d = os.path.join(self.host, "sessions", "2026", "12", "01")
        os.makedirs(d)
        usage = {"input_tokens": 700, "cached_input_tokens": 0, "output_tokens": 7, "total_tokens": 707}
        with open(os.path.join(d, "rollout-x-h1.jsonl"), "w") as f:
            f.write(json.dumps({"type": "session_meta", "timestamp": iso(120), "payload": {"id": "h1"}}) + "\n")
            f.write(json.dumps({"type": "event_msg", "timestamp": iso(60), "payload": {
                "type": "token_count", "info": {"total_token_usage": usage, "last_token_usage": usage}}}) + "\n")
        seen = subprocess.run([FLEET, "burn", "--json"], env=dict(self.env, CODEX_HOME=self.host),
                              stdout=subprocess.PIPE, timeout=BOUND)
        self.assertEqual(json.loads(seen.stdout.decode())["totals"]["h1"]["out"], 7, "the control: it is there to find")
        with self.hub() as h:
            def got():
                b = h.get("/api/v1/burn")[1]
                return None if b["loading"] else b
            body = wait_for(got, "burn")
        self.assertEqual([body[k]["total"] for k in ("h1", "h24", "d3", "d7")], [0] * 4)


class TestHub(PanelCase):
    """The real hub: one source hangs and one is broken, and every other route answers."""

    def test_each_failure_stays_on_its_own_panel(self):
        self.usage([(60, 1)])
        self.hang_relay()
        self.break_outbox()
        with self.hub() as h:
            for p in ("burn", "outbox", "decisions/recent", "relay/messages", "desks"):
                self.assertEqual(h.get("/api/v1/" + p, token=False)[0], 403, p)

            def body(path):
                def got():
                    code, b, _ = h.get(path)
                    return (code, b) if code != 200 or not b.get("loading") else None
                return wait_for(got, path)
            self.assertTrue(h.get("/api/v1/relay/messages")[1]["loading"])
            code, bad = body("/api/v1/outbox")
            self.assertEqual((code, bad["error"]), (503, "source_failed"))
            self.assertIn("cannot read the outbox ledger", bad["detail"])
            code, dec = body("/api/v1/decisions/recent?limit=1")
            self.assertEqual((code, len(dec["decisions"])), (200, 1))
            code, burn = body("/api/v1/burn")
            self.assertEqual((code, burn["h1"]["out"]), (200, 1))
            for p in ("lanes", "calls", "auth", "health"):
                self.assertEqual(h.get("/api/v1/" + p)[0], 200, p)
            self.assertTrue(h.get("/api/v1/relay/messages")[1]["loading"], "still hanging: the answers above came first")
            code, _, head = h.get("/api/v1/decisions/recent?limit=1")
            etag = {k.lower(): v for k, v in head.items()}["etag"]
            self.assertIn(h.get("/api/v1/decisions/recent?limit=1", headers={"If-None-Match": etag})[0], (200, 304))
            # the hub leaves no hung child behind
            h.proc.terminate()
            h.proc.wait(30)
        left = subprocess.run(["ps", "-axo", "pid=,command="], stdout=subprocess.PIPE, timeout=BOUND).stdout.decode()
        mine = os.path.join(LIB, "fleet_relay_agent.py") + " messages --json --limit %d" % panels.LIMIT_MAX
        self.assertNotIn(mine, left)


if __name__ == "__main__":
    unittest.main()

"""Issue #405: a pinned pull request is re-read on the host it is on (GitHub, Bitbucket, GitLab, Azure DevOps).

Before #405 read_subject always ran `gh pr view`, so a call about a Bitbucket PR could never be answered: GitHub does
not have the PR, the read fails, and an irreversible pick on an unread subject is refused.

The hosts are one loopback server; gh is a stub that logs its argv, so "gh was never called" is a file that does not
exist. Run: python3 -m unittest test/test_subject_hosts.py
"""
import datetime
import http.server
import importlib.util
import json
import os
from pathlib import Path
import sys
import threading
import unittest
import urllib.parse

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import loopback_httpd  # noqa: E402

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


TT = _load("test_call_ttl_base405", os.path.join(ROOT, "test", "test_call_ttl.py"))
TD, mesh, stale = TT.TD, TT.mesh, TT.stale

REF = "acme/widget#39"
H1, H2 = "c0ffee" * 2, "decade" * 2  # Bitbucket's PR resource gives a 12-char hash
BB = "/2.0/repositories/acme/widget/pullrequests/39"
GL = "/api/v4/projects/acme%2Fwidget/merge_requests/39"
GL_SUB = "/api/v4/projects/acme%2Fsub%2Fwidget/merge_requests/3"
ADO = "/acme/proj/_apis/git/repositories/widget/pullRequests/5"
ASKER = "pr-acme-widget-12"


class HostBase(TT.TtlBase):
    def setUp(self):
        super().setUp()
        self.routes, self.seen, self.code = {}, [], None
        case = self

        class H(http.server.BaseHTTPRequestHandler):
            def do_GET(self):  # noqa: N802
                path = urllib.parse.urlsplit(self.path).path
                case.seen.append(path)
                body = case.routes.get(path)
                self.send_response(case.code or (200 if body is not None else 404))
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(json.dumps(body or {}).encode())

            def log_message(self, *a):
                pass
        self.srv = loopback_httpd.ThreadingServer(("127.0.0.1", 0), H)
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()
        self.url = "http://127.0.0.1:%d" % self.srv.server_address[1]
        self.env["HOST_TEST_TOKEN"] = os.environ["HOST_TEST_TOKEN"] = "tok-example"
        self.bb()
        self.hosts(self.bitbucket())

    def tearDown(self):
        self.srv.shutdown()
        self.srv.server_close()
        os.environ.pop("HOST_TEST_TOKEN", None)
        super().tearDown()

    def auth(self, typ="bearer"):
        return {"type": typ, "token": "env:HOST_TEST_TOKEN"}

    def bitbucket(self, **kw):
        return dict({"kind": "bitbucket", "name": "bb", "api": self.url + "/2.0", "repos": ["acme/widget"],
                     "auth": self.auth()}, **kw)

    def gitlab(self, **kw):
        return dict({"kind": "gitlab", "api": self.url + "/api/v4", "auth": self.auth()}, **kw)

    def ado(self, **kw):
        return dict({"kind": "ado", "org": "acme", "project": "proj", "base": self.url + "/acme",
                     "auth": self.auth("pat")}, **kw)

    def hosts(self, *hosts):
        with open(os.path.join(self.state, "watch.json"), "w") as f:
            json.dump({"prSweep": {"hosts": list(hosts)}}, f)

    def loop(self, key, host):
        with open(os.path.join(self.state, "pr-loops.json"), "w") as f:
            json.dump({"version": 1, "loops": {key: {"key": key, "host": host, "lane": ASKER}}}, f)

    def bb(self, head=H1, state="OPEN"):
        self.routes[BB] = {"id": 39, "state": state, "source": {"commit": {"hash": head}},
                           "updated_on": "2030-01-02T10:00:00Z"}

    def open_call(self, hours=0.0, **subject):
        return self.open_pr_call(subject=dict({"ref": REF}, **subject), hours=hours)

    def gh_calls(self):
        try:
            with open(self.gh + ".argv") as f:
                return f.read()
        except OSError:
            return ""

    def passes(self, cid):
        res = self.answer(cid, "a")
        self.assertFalse(res["isError"], res)
        self.assertEqual(self.rows()[cid]["status"], "answered")

    def refused(self, cid, *words):
        res = self.answer(cid, "a")
        self.assertTrue(res["isError"], res)
        for w in words:
            self.assertIn(w, self.text(res))
        self.assertEqual(self.rows()[cid]["status"], "open")
        return self.text(res)

    def tool(self, name, args):
        os.environ["FLEET_NAME"] = ASKER
        try:
            return mesh.call_tool(name, args)
        finally:
            os.environ.pop("FLEET_NAME", None)


class TestPickOnBitbucket(HostBase):
    """The issue's acceptance: a plain owner/repo#N subject, as calls already open have."""

    def test_unchanged_goes_through_and_gh_is_never_called(self):
        cid = self.open_call(headSha=H1, state="open")
        self.assertNotIn("host", self.rows()[cid]["subject"])
        self.passes(cid)
        self.assertEqual(self.gh_calls(), "")
        self.assertEqual(self.seen, [BB])  # one read: no comments, statuses or user lookup

    def test_full_sha_pin_matches_the_short_hash(self):
        self.passes(self.open_call(headSha=H1 + "0" * 28, state="OPEN"))

    def test_new_head_is_refused_as_moved(self):
        cid = self.open_call(headSha=H1, state="open")
        self.bb(head=H2)
        self.refused(cid, "subject moved: head %s -> %s" % (H1[:7], H2[:7]))

    def test_new_state_is_refused_as_moved(self):
        for raw, shown in (("MERGED", "merged"), ("DECLINED", "declined"), ("SUPERSEDED", "declined")):
            self.bb()
            cid = self.open_call(headSha=H1, state="open")
            self.bb(state=raw)
            self.refused(cid, "subject moved: state open -> %s" % shown)
        self.assertEqual(self.gh_calls(), "")

    def test_unreadable_host_is_refused_naming_bitbucket(self):
        cid = self.open_call(headSha=H1, state="open")
        self.code = 401
        text = self.refused(cid, "could not be re-read", "Bitbucket", "HTTP 401")
        self.assertNotIn("gh pr view", text)
        self.assertNotIn("GitHub", text)
        self.assertNotIn("tok-example", text)
        self.assertEqual(self.gh_calls(), "")

    def test_rate_limit_and_missing_credential_are_refusals_too(self):
        cid = self.open_call(headSha=H1, state="open")
        self.code = 429
        self.refused(cid, "Bitbucket", "rate limit")
        self.code = None
        os.environ.pop("HOST_TEST_TOKEN")
        self.refused(cid, "Bitbucket", "HOST_TEST_TOKEN")

    def test_an_answer_without_a_state_or_head_is_not_a_pass(self):
        cid = self.open_call(headSha=H1)
        for body in ({}, {"state": "OPEN"}, {"source": {"commit": {"hash": H1}}}):
            self.routes[BB] = body
            self.refused(cid, "could not be re-read", "Bitbucket")

    def test_hand_pinned_review_is_not_compared(self):
        self.passes(self.open_call(headSha=H1, state="open", reviewDecision="REVIEW_REQUIRED"))


class TestOtherReaders(HostBase):
    def test_open_without_a_head_pins_from_bitbucket(self):
        cid = self.open_call()
        subj = self.rows()[cid]["subject"]
        self.assertEqual((subj["headSha"], subj["state"], subj["host"]), (H1, "open", "bitbucket"))
        self.assertEqual(self.gh_calls(), "")

    def test_open_that_cannot_be_read_names_the_host(self):
        self.code = 403
        res = self.tool("decision_open", {"question": TT.PRQ, "options": TT.PR_OPTS, "subject": {"ref": REF}})
        self.assertTrue(res["isError"], res)
        self.assertIn("Bitbucket", self.text(res))
        self.assertNotIn("gh pr view", self.text(res))

    def test_refresh_repins(self):
        cid = self.open_call(hours=5, headSha=H1, state="open")
        self.bb(head=H2)
        res = self.tool("decision_refresh", {"id": cid})
        self.assertFalse(res["isError"], res)
        self.assertEqual(self.rows()[cid]["subject"]["headSha"], H2)
        self.passes(cid)

    def test_revise_repins(self):
        cid = self.open_call(headSha=H1, state="open")
        self.bb(head=H2)
        res = self.tool("decision_revise", {"id": cid, "question": TT.PRQ + " Two findings now.", "why": "new commit"})
        self.assertFalse(res["isError"], res)
        self.assertEqual(self.rows()[cid]["subject"]["headSha"], H2)
        self.assertEqual(self.gh_calls(), "")

    def test_desk_check_and_fleet_decisions_pick(self):
        cid = self.open_call(headSha=H1, state="open")
        self.run_ok([TD.DESK, "take", cid, ASKER])
        p = self.fleet("ll", "--json")
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        shown = next(card for card in json.loads(p.stdout)["calls"] if card["id"] == cid)
        version = shown["pickVersion"]
        check = [TD.DESK, "check", cid, "a", "--version", version]
        missing = self.sh([TD.DESK, "check", cid, "a"])
        self.assertEqual(missing.returncode, 4, missing.stdout + missing.stderr)
        self.assertIn("requires the displayed pickVersion", missing.stderr)
        self.assertIn("re-checked: unchanged", self.run_ok(check).stdout)
        self.bb(head=H2)
        p = self.sh(check)
        self.assertEqual(p.returncode, 4, p.stdout + p.stderr)
        self.assertIn("subject moved: head", p.stderr)
        self.bb()
        current = self.rows()[cid]
        self.assertIn("subjectChangedAt", current)
        p = self.fleet("pick", cid, "--version", mesh.decision_version(current), "a")
        self.assertNotEqual(p.returncode, 0, p.stdout + p.stderr)
        self.assertIn("changed facts", p.stdout + p.stderr)
        refreshed = self.tool("decision_refresh", {"id": cid})
        self.assertFalse(refreshed["isError"], refreshed)
        version = mesh.decision_version(self.rows()[cid])
        p = self.fleet("pick", cid, "--version", version, "a")
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        self.assertEqual(self.gh_calls(), "")

    def test_watch_recheck_refreshes_an_unchanged_one(self):
        W = _load("fleet_watch_t405", os.path.join(ROOT, "lib", "fleet_watch.py"))
        cid = self.open_call(hours=5, headSha=H1, state="open")
        W.Engine(self.state, {})._stale([], datetime.datetime.now(datetime.timezone.utc), {})
        self.assertEqual(self.rows()[cid].get("refreshedBy"), "WATCH")
        self.assertEqual(self.gh_calls(), "")


class TestHostFromTheShellAndUnreadRevise(HostBase):
    """Issue #471: refresh-call can name the host, and a revise says when it could not read the subject."""

    def cli(self, *args):
        return self.sh([TD.FLEET, "decisions"] + list(args), env=dict(self.env, FLEET_NAME=ASKER, FLEET_ROLE="worker"))

    def revise(self, cid, words):
        res = self.tool("decision_revise", {"id": cid, "question": TT.PRQ + words, "why": "more findings"})
        self.assertFalse(res["isError"], res)
        return self.text(res)

    def revised_lines(self, cid):
        return [m["text"] for m in self.inbox("DECISIONS") if m["text"].startswith("[revised %s " % cid)]

    def test_refresh_call_names_the_host_of_an_unlisted_repo(self):
        self.hosts(self.bitbucket(repos=["acme/other"]))
        cid = self.open_call(hours=5, headSha=H1, state="open")
        open(self.gh + ".fail", "w").close()
        p = self.cli("refresh-call", cid)
        self.assertNotEqual(p.returncode, 0, p.stdout)
        self.assertIn("--host", p.stderr)
        self.assertNotIn("refreshedAt", self.rows()[cid])
        os.unlink(self.gh + ".argv")
        self.bb(head=H2)
        p = self.cli("refresh-call", cid, "--host", "bitbucket", "--note", "still holds")
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        subj = self.rows()[cid]["subject"]
        self.assertEqual((subj["host"], subj["headSha"]), ("bitbucket", H2))
        self.assertEqual(self.cli("refresh-call", cid).returncode, 0)  # the host stays on the call
        self.passes(cid)
        self.assertEqual(self.gh_calls(), "")

    def test_refresh_call_backfills_host_on_shared_pin_but_refuses_a_host_switch(self):
        for neighbors in ([], ["lane-b"]):
            with self.subTest(askers=len(neighbors) + 1):
                cid = self.open_call(headSha=H1, state="open")
                self.set_row(cid, askers=neighbors)
                self.assertNotIn("host", self.rows()[cid]["subject"])
                result = self.cli("refresh-call", cid, "--host", "bitbucket", "--note", "still holds")
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assertEqual(self.rows()[cid]["subject"]["host"], "bitbucket")
                self.assertEqual(self.rows()[cid]["askers"], neighbors)
                before = self.rows()[cid]
                self.pr(H1)
                result = self.cli("refresh-call", cid, "--host", "github", "--note", "still holds")
                if neighbors:
                    self.assertIn("other askers", result.stderr)
                    self.assertNotEqual(result.returncode, 0)
                    self.assertEqual(self.rows()[cid], before)
                else:
                    self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                    self.assertEqual(self.rows()[cid]["subject"]["host"], "github")

    def test_refresh_call_host_errors(self):
        cid = self.open_call(headSha=H1, state="open")
        self.assertIn("svn", self.cli("refresh-call", cid, "--host", "svn").stderr)
        self.code = 401
        p = self.cli("refresh-call", cid, "--host", "bitbucket")
        self.assertNotEqual(p.returncode, 0)
        self.assertIn("HTTP 401", p.stderr)
        self.assertNotIn("refreshedAt", self.rows()[cid])
        p = self.cli("refresh-call", self.open_pr_call(subject=False), "--host", "bitbucket")
        self.assertNotEqual(p.returncode, 0)
        self.assertIn("no subject", p.stderr)

    def test_refresh_call_refuses_an_unusable_host_and_reads_nothing(self):
        self.hosts(self.bitbucket(repos=["acme/other"]))  # unlisted: without a host this ref is read with gh
        cid = self.open_call(hours=5, headSha=H1, state="open")
        before = self.rows()[cid]
        for bad in ("", "  ", "b" * 201, "bitbucket\n", "bit\nbucket"):
            with self.subTest(host=bad[:12]):
                p = self.cli("refresh-call", cid, "--host", bad)
                self.assertNotEqual(p.returncode, 0, p.stdout)
                self.assertIn("must be github, bitbucket", p.stderr)
                self.assertEqual((self.gh_calls(), self.seen), ("", []))
                self.assertEqual(self.rows()[cid], before)
        self.assertEqual(self.cli("refresh-call", cid).returncode, 0)  # control: no flag, and gh answers here
        self.assertIn("pr\nview\n39\n", self.gh_calls())

    def test_the_tools_refuse_an_unusable_host_and_read_nothing(self):
        cid = self.open_call(hours=5, headSha=H1, state="open", host="bitbucket")
        before = self.rows()
        for bad in ("", "  ", "b" * 201, "bitbucket\n", "bit\nbucket"):
            for more in ({}, {"headSha": H2, "state": "open"}):
                subj = dict({"ref": REF, "host": bad}, **more)
                for name, args in (("decision_refresh", {"id": cid}),
                                   ("decision_open", {"question": TT.PRQ + " Again?", "options": TT.PR_OPTS})):
                    with self.subTest(tool=name, host=bad[:12], pinned=bool(more)):
                        res = self.tool(name, dict(args, subject=subj))
                        self.assertTrue(res["isError"], res)
                        self.assertIn("must be github, bitbucket", self.text(res))
                        self.assertEqual((self.gh_calls(), self.seen), ("", []))
                        self.assertEqual(self.rows(), before)
        res = self.tool("decision_refresh", {"id": cid, "subject": {"ref": REF}})  # control: no host given
        self.assertFalse(res["isError"], res)
        self.assertEqual((self.rows()[cid]["subject"]["host"], self.seen, self.gh_calls()), ("bitbucket", [BB], ""))

    def test_a_stale_call_stays_off_the_queue_until_its_host_is_read(self):
        def on_a_card():
            self.run_ok([TD.FLEET, "decisions", "queue", "--width", "100"])
            try:
                with open(os.path.join(self.state, "decisions-queue.json")) as f:
                    return cid in json.load(f)["slots"]
            except OSError:
                return False
        for old in [i for i, r in self.rows().items() if r["status"] == "open"]:
            self.set_row(old, status="answered")  # the fixture's own calls would fill both slots
        cid = self.open_call(hours=5, headSha=H1, state="open", host="bitbucket")
        self.assertFalse(on_a_card())
        self.code = 401
        self.assertIn("not re-read", self.revise(cid, " Two findings."))
        self.assertFalse(on_a_card())
        self.code = None
        p = self.cli("refresh-call", cid, "--host", "bitbucket")
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        self.assertTrue(on_a_card())

    def test_refresh_call_host_takes_an_entry_name(self):
        self.hosts(self.bitbucket(name="bb-a", api=self.url + "/wrong", repos=["acme/other"]),
                   self.bitbucket(name="bb-b", repos=["acme/third"]))
        cid = self.open_call(hours=5, headSha=H1, state="open")
        self.bb(head=H2)
        p = self.cli("refresh-call", cid, "--host", "bb-b")
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        subj = self.rows()[cid]["subject"]
        self.assertEqual((subj["host"], subj["headSha"]), ("bb-b", H2))
        self.assertEqual((self.gh_calls(), self.seen), ("", [BB]))

    def test_refresh_call_host_keeps_the_asker_and_open_checks(self):
        cid = self.open_call(headSha=H1, state="open")
        p = self.sh([TD.FLEET, "decisions", "refresh-call", cid, "--host", "bitbucket"],
                    env=dict(self.env, FLEET_NAME="lane-x", FLEET_ROLE="worker"))
        self.assertNotEqual(p.returncode, 0, p.stdout)
        self.assertIn("only its asker or the desk", p.stderr)
        self.assertEqual(self.seen, [])
        self.passes(cid)
        del self.seen[:]
        p = self.cli("refresh-call", cid, "--host", "bitbucket")
        self.assertNotEqual(p.returncode, 0, p.stdout)
        self.assertIn("answered", p.stderr)
        self.assertEqual(self.seen, [])
        self.assertNotIn("refreshedAt", self.rows()[cid])

    def test_a_failed_read_keeps_the_last_refresh(self):
        cid = self.open_call(hours=5, headSha=H1, state="open", host="bitbucket")
        self.set_row(cid, refreshedAt="2030-01-02T09:00:00Z", refreshedBy="DECISIONS")
        self.code = 401
        self.assertIn("not re-read", self.revise(cid, " Two findings."))
        self.assertNotEqual(self.cli("refresh-call", cid, "--host", "bitbucket").returncode, 0)
        row = self.rows()[cid]
        self.assertEqual((row["refreshedAt"], row["refreshedBy"]), ("2030-01-02T09:00:00Z", "DECISIONS"))

    def test_revise_says_the_subject_was_not_read_and_is_no_refresh(self):
        cid = self.open_call(hours=5, headSha=H1, state="open", host="bitbucket")
        self.set_row(cid, recheckAfter="2030-01-02T10:00:00Z")
        self.code = 401
        out = self.revise(cid, " Two findings.")
        row = self.rows()[cid]
        self.assertTrue(row["question"].endswith("Two findings."))
        self.assertEqual((row["subject"]["headSha"], row["recheckAfter"]), (H1, "2030-01-02T10:00:00Z"))
        self.assertNotIn("refreshedAt", row)
        for text in [out] + self.revised_lines(cid):
            self.assertIn("subject acme/widget#39 not re-read", text)
            self.assertIn("HTTP 401", text)
        self.assertEqual(len(self.revised_lines(cid)), 1)
        p = self.cli("revise", cid, "--question", TT.PRQ + " Three findings.", "--why", "more")
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertIn("HTTP 401", json.loads(p.stdout)["subjectUnread"])
        self.run_ok([TD.DESK, "take", cid, ASKER])
        out = self.run_ok([TD.DESK, "revise", cid, TT.PRQ + " Still three findings."]).stdout
        self.assertRegex(out, r"(?m)^OK\nNOTE subject acme/widget#39 not re-read.*HTTP 401")
        self.code = None  # control: a readable host re-pins and refreshes, with no warning
        self.bb(head=H2)
        self.assertNotIn("not re-read", self.revise(cid, " Four findings."))
        row = self.rows()[cid]
        self.assertEqual((row["subject"]["headSha"], row["refreshedBy"]), (H2, ASKER))
        self.assertNotIn("recheckAfter", row)

    def test_unread_revise_keeps_recorded_changes_when_the_host_recovers(self):
        watch = _load("fleet_watch_unread_revise", os.path.join(ROOT, "lib", "fleet_watch.py"))
        changed = "acme/other#2"
        for via, by, role in (("cli", ASKER, "worker"), ("mcp", ASKER, "worker"),
                              ("cli", "DECISIONS", "decide")):
            with self.subTest(via=via, by=by):
                self.code = None
                cid = self.open_call(hours=1, headSha=H1, state="open", host="bitbucket")
                self.set_row(cid, claims=[{"id": "c1", "text": "Related review", "refs": [changed]}])
                now = stale.utcnow()
                watch.Engine(self.state, {})._stale(
                    [{"ref": changed, "eid": cid + "-related", "type": "pr.merged",
                      "at": stale.iso(now - datetime.timedelta(minutes=1))}], now, {})
                self.assertEqual(len(stale.current_fact_changes(self.rows()[cid])), 1)
                self.assertNotIn("factsRefreshedAt", self.rows()[cid])
                self.code = 502
                env = dict(self.env, FLEET_NAME=by, FLEET_ROLE=role)
                wording = TT.PRQ + " Wording corrected."
                if via == "cli":
                    revised = self.sh([TD.FLEET, "decisions", "revise", cid,
                                       "--question", wording, "--why", "typo"], env=env)
                    self.assertEqual(revised.returncode, 0, revised.stdout + revised.stderr)
                    self.assertIn("not re-read", revised.stdout)
                else:
                    req = {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {
                        "name": "decision_revise", "arguments": {"id": cid, "question": wording, "why": "typo"}}}
                    revised = self.sh(["python3", TD.MESH, "serve"], stdin=json.dumps(req) + "\n", env=env)
                    self.assertEqual(revised.returncode, 0, revised.stderr)
                    result = json.loads(revised.stdout.splitlines()[-1])["result"]
                    self.assertFalse(result.get("isError"), result)
                    self.assertIn("not re-read", self.text(result))
                row = self.rows()[cid]
                self.assertEqual(row["question"], wording)
                self.code = None
                ll = self.fleet("ll", "--json")
                shown = next(card for card in json.loads(ll.stdout)["calls"] if card["id"] == cid)
                answer = self.fleet("pick", cid, "--version", shown["pickVersion"], "a")
                self.assertNotEqual(answer.returncode, 0, answer.stdout + answer.stderr)
                self.assertIn("changed facts", answer.stderr)
                self.assertEqual(len(stale.current_fact_changes(row)), 1)
                self.assertIsNone(row["factsRefreshedAt"])
                self.assertEqual(self.rows()[cid]["status"], "open")
                self.assertFalse(any(f"[answer {cid}]" in msg for msg in self.answers_in(ASKER)))

    def test_desk_copy_cannot_replace_damaged_pinned_store_row(self):
        desk = os.path.join(ROOT, "skills", "running-the-decisions-desk", "desk.sh")
        goal = Path(self.state, "desk.goal.json")
        store = Path(self.state, "decisions.jsonl")
        cid = self.open_call(headSha=H1, state="open", host="bitbucket")
        row = self.rows()[cid]
        version = mesh.decision_version(row)
        goal.write_text(json.dumps({"openCalls": [{k: row[k] for k in ("id", "from", "question", "options",
                                                                        "status", "at")}]}))
        intact = store.read_bytes()
        env = dict(self.env, FLEET_DESK_GOAL=str(goal), FLEET_MESH_PY=TD.MESH,
                   FLEET_GOAL_BIN=os.path.join(ROOT, "bin", "fleet-goal"))
        before_goal = goal.read_bytes()
        other_rows = b"".join(line for line in intact.splitlines(keepends=True) if json.loads(line)["id"] != cid)
        row_bytes = next(line for line in intact.splitlines(keepends=True) if json.loads(line)["id"] == cid)
        request = {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {
            "name": "decision_answer", "arguments": {"id": cid, "answer": "a", "version": version}}}

        for host in ("moved", "unreadable"):
            self.bb(head=H2)
            self.code = 502 if host == "unreadable" else None
            for damage, raw in (("torn", other_rows + b'{"id":"' + cid.encode() + b'","subject":'),
                                ("NUL", other_rows + b"\x00" + row_bytes), ("intact", intact)):
                with self.subTest(host=host, damage=damage):
                    store.write_bytes(raw)
                    goal.write_bytes(before_goal)
                    self.seen.clear()
                    pick = self.fleet("pick", cid, "--version", version, "a", env=env)
                    shell = self.sh(["bash", desk, "answer", cid, "a", "--version", version], env=env)
                    rpc = self.sh(["python3", TD.MESH, "serve"], stdin=json.dumps(request) + "\n", env=env)
                    reply = json.loads(rpc.stdout.splitlines()[-1])["result"]
                    self.assertTrue(reply.get("isError"), reply)
                    for result in (pick, shell):
                        self.assertNotEqual(result.returncode, 0, result.stdout)
                    if damage != "intact":
                        check = self.sh(["bash", desk, "check", cid, "a", "--version", version], env=env)
                        amend = self.sh(["bash", desk, "amend", cid, "add details"], env=env)
                        revise = self.fleet("revise", cid, "--question", TT.PRQ + " Advised.", "--why", "details",
                                            env=env)
                        for outcome in (pick.stderr, shell.stderr, check.stderr, amend.stderr, revise.stderr,
                                        self.text(reply)):
                            self.assertIn("the store row is damaged, repair it first", outcome)
                        self.assertFalse(self.seen, "an untrusted desk mirror was sent to the provider")
                    else:
                        self.assertNotIn("store row is damaged", pick.stderr)
                        self.assertTrue(self.seen, "the intact pinned row was not checked at the host")
                    if (host, damage) == ("moved", "intact"):
                        after = self.rows()[cid]
                        self.assertTrue(after.pop("subjectChangedAt"))
                        self.assertEqual(after, row)
                    else:
                        self.assertEqual(store.read_bytes(), raw)
                    self.assertEqual(goal.read_bytes(), before_goal)
                    self.assertFalse(self.answers_in(ASKER))
                    self.assertFalse(self.log_lines())

        self.bb()
        self.code = None
        store.write_bytes(intact)
        goal.write_bytes(before_goal)
        result = self.fleet("pick", cid, "--version", version, "a", env=env)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(self.rows()[cid]["status"], "answered")
        self.assertEqual(len(self.answers_in(ASKER)), 1)

    def test_revise_unread_on_the_other_hosts(self):
        self.hosts(self.gitlab(), self.ado())
        for subj, label in (({"ref": "acme/widget#12", "host": "github"}, "gh pr view"),
                            ({"ref": "acme/sub/widget#3", "host": "gitlab"}, "GitLab"),
                            ({"ref": "acme/proj/widget#5", "host": "ado"}, "Azure DevOps")):
            cid = self.open_pr_call(subject=dict(subj, headSha=TT.HEAD1, state="open"))
            self.code = 401
            open(self.gh + ".fail", "w").close()
            out = self.revise(cid, " Findings for %s." % label)
            self.assertIn("not re-read", out)
            self.assertIn(label, out)
            self.assertNotIn("refreshedAt", self.rows()[cid])


class TestWhichHost(HostBase):
    def test_pr_loop_registry_names_the_host(self):
        self.hosts(self.bitbucket(repos=["acme/other"]))
        self.loop(REF, "bitbucket")
        self.passes(self.open_call(headSha=H1, state="open"))
        self.assertEqual(self.gh_calls(), "")

    def test_host_on_the_subject_wins_and_survives_a_refresh(self):
        self.hosts(self.bitbucket(repos=["acme/other"]))
        cid = self.open_call(headSha=H1, state="open", host="bitbucket")
        self.assertFalse(self.tool("decision_refresh", {"id": cid})["isError"])
        self.assertFalse(self.tool("decision_refresh", {"id": cid, "subject": {"ref": REF, "headSha": H1}})["isError"])
        self.assertEqual(self.rows()[cid]["subject"]["host"], "bitbucket")
        self.passes(cid)
        self.assertEqual(self.gh_calls(), "")

    def test_explicit_github_wins_over_the_config(self):
        self.passes(self.open_call(host="github"))
        self.assertIn("view", self.gh_calls())
        self.assertEqual(self.seen, [])

    def test_unknown_host_is_refused_at_open(self):
        res = self.tool("decision_open", {"question": TT.PRQ, "options": TT.PR_OPTS,
                                          "subject": {"ref": REF, "headSha": H1, "host": "svn"}})
        self.assertTrue(res["isError"], res)
        self.assertIn("svn", self.text(res))

    def test_registered_host_with_no_entry_says_what_is_missing(self):
        self.hosts({"kind": "github"})
        self.loop(REF, "bitbucket")
        text = self.refused(self.open_call(headSha=H1, state="open"), "Bitbucket", "prSweep.hosts")
        self.assertNotIn("gh pr view", text)
        self.assertEqual(self.gh_calls(), "")

    def test_loop_on_a_host_the_kit_cannot_read_is_not_github(self):
        self.loop(REF, "gitea")
        self.refused(self.open_call(headSha=H1, state="open"), "gitea", "without a subject")
        self.assertEqual((self.gh_calls(), self.seen), ("", []))

    def test_loop_goal_tells_the_lane_its_host(self):
        prl = _load("fleet_pr_loop_t405", os.path.join(ROOT, "lib", "fleet_pr_loop.py"))
        p4 = {h: json.dumps(prl.goal_doc(REF, "reviewer", ASKER, host=h)["phases"][3]) for h in ("github", "bitbucket")}
        self.assertIn('host: \\"bitbucket\\"}`', p4["bitbucket"])
        self.assertNotIn("host: ", p4["github"])

    def test_repo_listed_on_two_hosts_is_not_guessed(self):
        self.hosts({"kind": "github", "repos": ["acme/widget"]}, self.bitbucket())
        self.refused(self.open_call(headSha=H1, state="open"), "subject.host", "GitHub", "Bitbucket")
        self.assertEqual((self.gh_calls(), self.seen), ("", []))

    def test_unlisted_repo_is_read_on_github_and_a_failure_says_what_to_do(self):
        self.hosts(self.bitbucket(repos=["acme/other"]))
        cid = self.open_call()
        self.assertEqual(self.rows()[cid]["subject"]["host"], "github")
        open(self.gh + ".fail", "w").close()
        self.refused(cid, "gh pr view")
        reply = self.tool("decision_open", {"question": TT.PRQ, "options": TT.PR_OPTS, "subject": {"ref": REF}})
        self.assertTrue(reply["isError"], reply)
        self.assertIn("subject.host", self.text(reply))
        os.unlink(self.gh + ".fail")
        self.passes(cid)
        self.assertEqual(self.seen, [])

    def test_accepted_list_entry_and_github_owners_before_it(self):
        os.makedirs(os.path.join(self.state, "watch"), exist_ok=True)
        with open(os.path.join(self.state, "watch", "accepted-repos.json"), "w") as f:
            json.dump({"default": "human-example", "accounts": {"human-example": ["acme/widget"]}}, f)
        self.hosts(self.bitbucket(repos="accepted"), self.bitbucket(name="bb2", repos=["acme/other"]))
        cid = self.open_call()
        self.assertEqual(self.rows()[cid]["subject"]["host"], "bitbucket")
        self.passes(cid)
        self.assertEqual(self.gh_calls(), "")
        self.seen[:] = []
        self.hosts({"kind": "github", "owners": ["acme"]}, self.bitbucket(repos="accepted"))
        self.passes(self.open_call())
        self.assertEqual(self.seen, [])

    def test_shared_accepted_list_does_not_take_a_github_pr(self):
        os.makedirs(os.path.join(self.state, "watch"), exist_ok=True)
        with open(os.path.join(self.state, "watch", "accepted-repos.json"), "w") as f:
            json.dump({"default": "human-example", "accounts": {"human-example": ["acme/widget"],
                                                                "bb-example": ["acme/widget"]}}, f)
        self.hosts({"kind": "github"}, self.bitbucket(repos="accepted"))
        self.passes(self.open_call())
        self.assertEqual(self.seen, [])
        self.hosts({"kind": "github"}, self.bitbucket(repos="accepted", account="bb-example"))
        self.passes(self.open_call())
        self.assertEqual(set(self.seen), {BB})

    def test_three_parts_that_fit_ado_and_gitlab_are_not_guessed(self):
        self.hosts(self.gitlab(), self.ado())
        cid = self.open_pr_call(subject={"ref": "acme/sub/widget#3", "headSha": TT.HEAD1, "state": "open"})
        self.refused(cid, "subject.host", "GitLab", "Azure DevOps")
        self.assertEqual((self.gh_calls(), self.seen), ("", []))

    def test_entry_name_picks_one_of_two(self):
        self.hosts(self.bitbucket(name="one", repos=["acme/a"], api=self.url + "/wrong"),
                   self.bitbucket(name="two", repos=["acme/b"]))
        cid = self.open_call(headSha=H1, state="open", host="two")
        self.assertFalse(self.tool("decision_refresh", {"id": cid})["isError"])
        self.assertEqual(self.rows()[cid]["subject"]["host"], "two")
        self.passes(cid)
        res = self.tool("decision_open", {"question": TT.PRQ, "options": TT.PR_OPTS,
                                          "subject": {"ref": REF, "headSha": H1, "host": "bitbucket"}})
        self.assertTrue(res["isError"], res)
        self.assertIn("entry's name", self.text(res))

    def test_named_github_entry_still_compares_the_review(self):
        self.hosts({"kind": "github", "name": "work"})
        now = stale.read_subject("acme/widget#12", "work")
        self.assertEqual(now["host"], "github")
        self.assertTrue(stale.subject_moved({"reviewDecision": "SOMETHING_ELSE"}, now))

    def test_gitlab(self):
        self.hosts(self.gitlab())
        self.routes[GL] = {"state": "opened", "sha": TT.HEAD1}
        cid = self.open_call(headSha=TT.HEAD1, state="opened", host="gitlab")
        self.passes(cid)
        self.routes[GL_SUB] = {"state": "opened", "sha": TT.HEAD1}
        cid = self.open_pr_call(subject={"ref": "acme/sub/widget#3"})  # a subgroup path is never GitHub
        self.routes[GL_SUB] = {"state": "closed", "sha": TT.HEAD1}
        self.refused(cid, "subject moved: state open -> declined")
        self.assertEqual(self.gh_calls(), "")

    def test_azure_devops(self):
        self.hosts(self.gitlab(), self.ado())
        self.routes[ADO] = {"status": "active", "lastMergeSourceCommit": {"commitId": TT.HEAD1}}
        cid = self.open_pr_call(subject={"ref": "acme/proj/widget#5", "headSha": TT.HEAD1, "state": "active"})
        self.code = 401
        self.refused(cid, "Azure DevOps", "HTTP 401")
        self.code = None
        self.routes[ADO]["lastMergeSourceCommit"] = {"commitId": TT.HEAD2}
        self.refused(cid, "subject moved: head abc1234 -> def5678")
        self.routes[ADO]["lastMergeSourceCommit"] = {"commitId": TT.HEAD1}
        self.refused(cid, "has changed facts")
        refreshed = self.tool("decision_refresh", {"id": cid})
        self.assertFalse(refreshed["isError"], refreshed)
        self.passes(cid)
        self.assertEqual(self.gh_calls(), "")


if __name__ == "__main__":
    unittest.main()

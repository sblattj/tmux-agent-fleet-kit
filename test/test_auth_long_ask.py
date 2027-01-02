"""A long request to AUTH arrives whole (#1237): the inbox line holds the whole --what and --why with their line
breaks, one that is over the bound is refused with nothing logged or sent, the kit's own askers are never refused for
length, a secret split over two lines is caught, and every display stays one short line. Each run uses a temp
FLEET_STATE and a private tmux socket; the calling lane's FLEET_* vars are dropped so the live fleet is never touched."""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import types
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
LIB = os.path.join(ROOT, "lib")
FA = os.path.join(ROOT, "bin", "fleet-auth")
TOKEN = "gh" + "p_" + "A1b2C3d4E5f6G7h8I9j0K1l2M3n4O5p6Q7r8"  # fake, shaped like a GitHub token
LIMIT = 4000


def long_text(n, last="LIMITS: read only, never delete the old grant"):
    """n characters: a blank line, indentation, a double space, and the limit on the last line."""
    head = "Sign in again for the build box.\n\n  - the token   expired\n  - two spaces:  kept\n"
    body = head + ("detail " * (n // 7 + 1))
    return body[:n - len(last) - 1] + "\n" + last


def read_jsonl(p):
    if not os.path.exists(p):
        return []
    with open(p) as f:
        return [json.loads(ln) for ln in f.read().split("\n") if ln.strip()]


class Case(unittest.TestCase):
    def setUp(self):
        self.st = tempfile.mkdtemp(prefix="authlong.")
        self.env = {k: v for k, v in os.environ.items() if not k.startswith("FLEET_") and k not in ("TMUX", "TMUX_PANE")}
        self.env.update(FLEET_STATE=self.st, FLEET_TMUX_SOCKET="authlong-%d" % os.getpid(), FLEET_ROLE="worker",
                        FLEET_NAME="W1")

    def tearDown(self):
        shutil.rmtree(self.st, ignore_errors=True)

    def run_cmd(self, argv, **extra):
        env = dict(self.env, **extra)
        p = subprocess.run(argv, env=env, capture_output=True, text=True, timeout=60)
        return p.returncode, p.stdout + p.stderr

    def fa(self, *args, **extra):
        return self.run_cmd([FA] + list(args), **extra)

    def ok(self, *args, **extra):
        rc, out = self.fa(*args, **extra)
        self.assertEqual(rc, 0, out)
        return out

    def auth(self, *args):
        return self.ok(*args, FLEET_ROLE="auth", FLEET_NAME="AUTH")

    def py(self, code):
        """Run code in a fresh interpreter with lib/ first, under this case's env."""
        rc, out = self.run_cmd([sys.executable, "-c", "import sys; sys.path.insert(0, %r)\n%s" % (LIB, code)])
        self.assertEqual(rc, 0, out)
        return out

    def log(self):
        return read_jsonl(os.path.join(self.st, "auth", "auth-log.jsonl"))

    def inbox(self, name="AUTH"):
        return [m["text"] for m in read_jsonl(os.path.join(self.st, "inbox", name + ".jsonl"))]

    def nothing_filed(self):
        self.assertEqual(self.log(), [])
        self.assertEqual(self.inbox(), [])


class TestWhole(Case):
    def test_every_cli_path_delivers_2000_characters_unchanged(self):
        what = long_text(2000)
        self.assertEqual(len(what), 2000)
        paths = [[os.path.join(ROOT, "bin", "fleet"), "auth"], [FA], [sys.executable, os.path.join(LIB, "fleet_auth.py")]]
        for i, argv in enumerate(paths):
            rc, out = self.run_cmd(argv + ["ask", "--what", what, "--why", "line one\nline two"])
            self.assertEqual(rc, 0, out)
            self.assertEqual(self.inbox()[i], "AUTH-ASK A%d from W1: %s (why: line one\nline two)" % (i + 1, what))
        self.py("import fleet_auth; fleet_auth.ask(%r)" % what)
        self.assertEqual(self.inbox()[3], "AUTH-ASK A4 from W1: %s" % what)

    def test_log_keeps_a_short_line_and_the_whole_text(self):
        what = long_text(2000)
        self.ok("ask", "--what", what)
        row = self.log()[0]
        self.assertEqual(row["what"], " ".join(what.split())[:297] + "...")
        self.assertEqual(row["whatFull"], what)
        shown = self.ok("log", "--id", "A1")
        self.assertIn("LIMITS: read only, never delete the old grant", shown)
        self.assertIn("log --id A1", self.ok("status"))

    def test_short_ask_row_and_line_as_before(self):
        """passes on base and branch."""
        self.ok("ask", "--what", "tracker token expired", "--why", "cannot read issues")
        self.assertEqual(sorted(self.log()[0]), ["at", "by", "event", "for", "id", "what", "why"])
        self.assertEqual(self.inbox(), ["AUTH-ASK A1 from W1: tracker token expired (why: cannot read issues)"])

    def test_old_cut_row_still_reads(self):
        """passes on base and branch."""
        os.makedirs(os.path.join(self.st, "auth"))
        with open(os.path.join(self.st, "auth", "auth-log.jsonl"), "w") as f:
            f.write(json.dumps({"id": "A1", "at": "2026-01-01T00:00:00Z", "event": "requested", "by": "W1",
                                "for": "W1", "what": "x" * 297 + "..."}) + "\n")
        self.assertIn("x" * 297, self.ok("status"))
        self.auth("resolve", "A1", "--note", "done")
        self.assertIn("x" * 297 + "...", self.inbox("W1")[0])

    def test_near_the_bound_the_wake_points_instead_of_cutting(self):
        what = long_text(LIMIT)
        self.ok("ask", "--what", what)
        self.assertIn("ok", self.py("import fleet_mesh as m\nassert m._carry_text('AUTH', 1, 'W1') is None\n"
                                    "assert %r in m.inbox_line(m.read_inbox('AUTH')[0]).replace('\\n    | ', '\\n')\n"
                                    "print('ok')" % what))


class TestBound(Case):
    def test_over_the_bound_refused_with_nothing_filed(self):
        for what, why in ((long_text(LIMIT + 1), ""), (long_text(2500), long_text(1501))):
            rc, out = self.fa("ask", "--what", what, "--why", why)
            self.assertNotEqual(rc, 0, out)
            self.assertIn("FAIL", out)
            self.assertIn(str(len(what) + len(why)), out)
            self.assertIn(str(LIMIT), out)
            self.assertIn("file", out)
            self.assertNotIn("Traceback", out)
            self.nothing_filed()
        self.assertIn("OK A1", self.ok("ask", "--what", long_text(LIMIT)))  # control: at the bound, and no id spent

    def test_the_kits_own_askers_are_never_refused(self):
        big = long_text(LIMIT + 500)
        self.ok("ask", "--what", big, FLEET_AUTH_AUTO="1")
        self.assertEqual(self.inbox()[-1], "AUTH-ASK A1 from W1: %s" % big)
        self.py("import fleet_auth; fleet_auth.ask(%r)" % big)
        self.py("import fleet_account_rollover as r\nr._state_dir = lambda: %r\n"
                "assert r.ask_signin('acct', 'read', %r, 1)" % (self.st, big))
        self.py("import fleet_account_dialog as d\nd._hand_over('W1', %r)" % ("failed: " + big))
        self.py("import fleet_relay_agent as a\nassert a._auth_ask(%r, 'why')" % big)
        self.assertEqual(len(self.inbox()), 5, self.inbox())
        for text in self.inbox():
            self.assertIn("LIMITS: read only", text)

    def test_the_launchers_own_askers_are_never_refused(self):
        big = long_text(LIMIT + 500)
        with open(os.path.join(ROOT, "bin", "fleet")) as f:
            src = f.read()
        funcs = ""
        for name in ("codex_auth_route", "opencode_auth_ask"):
            start = src.index("\n%s() {" % name) + 1
            funcs += src[start:src.index("\n}\n", start) + 3]
        script = ('set -u\nROOT=$1 STATE=$2 SESSION=fleet SOCKET=$FLEET_TMUX_SOCKET\nflog() { :; }\n%s'
                  'codex_auth_route W2 worker "Codex requires sign-in: $3"\necho\nopencode_auth_ask W3 "$3"\n' % funcs)
        rc, out = self.run_cmd(["bash", "-c", script, "t", ROOT, self.st, big])
        self.assertEqual(rc, 0, out)
        self.assertEqual(len(self.inbox()), 2, out)
        for text in self.inbox():
            self.assertIn("LIMITS: read only", text)

    def test_outbox_and_browser_job_askers_say_auto(self):
        for name in ("fleet_outbox_living.py", "browser_jobs_prompt.md"):
            with open(os.path.join(LIB, name)) as f:
                self.assertIn("FLEET_AUTH_AUTO", f.read(), name)


class TestSecret(Case):
    def refused_unrepeated(self, what, why=""):
        rc, out = self.fa("ask", "--what", what, "--why", why)
        self.assertNotEqual(rc, 0, out)
        self.assertIn("looks like a secret", out)
        for part in (TOKEN, TOKEN[:12], TOKEN[12:]):
            self.assertNotIn(part, out)
        self.nothing_filed()

    def test_past_character_300(self):
        """passes on base and branch: base checks the whole text before it cuts."""
        self.refused_unrepeated("x " * 400 + TOKEN)

    def test_split_over_two_lines(self):
        self.refused_unrepeated("the build token\n%s\n%s\nexpired" % (TOKEN[:12], TOKEN[12:]))
        self.refused_unrepeated("sso", why="use %s\r\n    %s" % (TOKEN[:12], TOKEN[12:]))

    def test_split_token_with_words_around_it(self):
        """Fake keys only the shape rules catch: nothing long and mixed enough for the random-string rule."""
        for head, tail in (("AKIA" + "IOSFO", "DNN7EXAMPLE"), ("gh" + "p_a1b2c3d4", "e5f6a7b8c9d0e1f2g3h4")):
            for text in ("key from the console\n%s\n%s" % (head, tail), "%s\n%s\nfrom the console" % (head, tail),
                         "the key %s\n%s was shown" % (head, tail), "> %s\\\n> %s" % (head, tail)):
                rc, out = self.fa("ask", "--what", text)
                self.assertNotEqual(rc, 0, text + out)
                self.assertNotIn(tail, out)
                self.nothing_filed()

    def test_ordinary_lists_are_not_secrets(self):
        for text in ("1. Git host token: expired\n2. Do not delete the old grant",
                     "The saved password is wrong\n* read only", "API key: expired\n3 lanes wait on it",
                     "Lanes waiting:\nBuildBox\nReviewDesk\nWorker12\nDeployBot3\nRelayHost",
                     "Timed out with FLEET_AUTH_SLOT_SECS=900\notherwise the page was fine",
                     "broke at commit " + "3f9a1c7e" * 5 + "\nWorker12 waits on it"):
            self.ok("ask", "--what", text)
        self.assertEqual(len(self.inbox()), 6)

    def test_split_key_with_no_known_shape(self):
        head, tail = "aB3dE5gH7jK9" + "mN1pQ3", "rS5tU7vW9xY1" + "zA3bC5"
        for text in ("use %s\n%s now" % (head, tail), "\u2502 %s \u2502\n\u2502 %s \u2502" % (head, tail)):
            rc, out = self.fa("ask", "--what", text)
            self.assertNotEqual(rc, 0, out)
            self.assertNotIn(tail, out)
            self.nothing_filed()

    def test_over_the_bound_with_a_secret_repeats_nothing(self):
        """passes on base and branch."""
        self.refused_unrepeated(long_text(LIMIT + 10) + "\n" + TOKEN)


class TestDisplay(Case):
    HOSTILE = "first line\x1b[2J\rsecond\u202e line\u2028third " + "z" * 500

    def one_short_line(self, text):
        self.assertNotRegex(text, "[\x00-\x09\x0b-\x1f\x7f\u202e\u2028]")
        self.assertLessEqual(len(text), 300)
        self.assertNotIn("\n", text)

    def test_banner_status_and_page_stay_one_short_line(self):
        out = self.ok("ask", "--what", self.HOSTILE)
        self.one_short_line([ln for ln in out.split("\n") if ln.startswith("OK A1")][0][len("OK A1 asked AUTH: "):])
        self.one_short_line(self.log()[0]["what"])
        status = self.ok("status")
        self.assertNotIn("\x1b", status)
        self.assertEqual(len([ln for ln in status.split("\n") if "second" in ln]), 1, status)
        self.auth("begin", "--what", self.HOSTILE, "--for", "W1", "--ask", "A1")
        self.auth("number", "42")
        status = self.ok("status")
        self.assertNotRegex(status, "[\x0d\x1b\u202e\u2028]")
        slot = [ln for ln in status.split("\n") if ln.startswith("slot")]
        self.assertEqual(len(slot), 1, status)
        self.assertLess(len(slot[0]), 500)
        page = json.loads(self.py("import json, os, types, fleet_ui_authbanner as b\n"
                                  "ctx = types.SimpleNamespace(path=lambda *p: os.path.join(%r, *p))\n"
                                  "print(json.dumps(b.auth(ctx)[1]))" % self.st))
        self.one_short_line(page["banner"]["what"])
        self.one_short_line(page["signin"]["what"])
        view = json.loads(self.py("import json, fleet_signin_view as v\n"
                                  "print(json.dumps(v.takeover()))"))
        for key in ("what", "askWhat"):
            self.one_short_line(view[key])


class TestResultMessages(Case):
    def test_begin_heads_up_is_whole(self):
        what = long_text(900)
        self.auth("begin", "--what", what)
        heads = self.inbox("DECIDE")[0]
        self.assertNotIn("\n", heads)
        self.assertIn(" / ".join(x.strip() for x in what.split("\n") if x.strip()), heads)

    def test_end_resolve_and_wrong_account_notes_are_whole(self):
        note = long_text(900, last="NOTE END: use the second profile")
        for _ in range(2):
            self.ok("ask", "--what", "sso expired")
        self.auth("resolve", "A1", "--note", note)
        self.assertIn(note, self.inbox("W1")[-1])
        self.auth("begin", "--what", "sso", "--for", "W1", "--ask", "A2")
        self.auth("end", "A3", "--result", "failed", "--note", note)
        self.assertIn(note, self.inbox("W1")[-1])
        self.auth("wrong-account", "A3", "--note", note)
        self.assertIn(note, self.inbox("W1")[-1])

    def test_over_the_bound_notes_refused_with_nothing_logged(self):
        self.ok("ask", "--what", "sso expired")
        rows = self.log()
        rc, out = self.fa("resolve", "A1", "--note", long_text(LIMIT + 1), FLEET_ROLE="auth", FLEET_NAME="AUTH")
        self.assertNotEqual(rc, 0, out)
        self.assertIn(str(LIMIT), out)
        self.assertEqual(self.log(), rows)
        self.assertEqual(self.inbox("W1"), [])

    def test_a_refused_end_says_first_that_the_slot_is_held(self):
        self.ok("ask", "--what", "sso expired")
        self.auth("begin", "--what", "work sso", "--flow", "session")
        sid = self.log()[-1]["id"]
        for note, why in ((long_text(LIMIT + 1), str(LIMIT)), ("the key was " + TOKEN, "looks like a secret")):
            rc, out = self.fa("end", sid, "--result", "failed", "--note", note, FLEET_ROLE="auth", FLEET_NAME="AUTH")
            self.assertNotEqual(rc, 0, out)
            first = out.strip().splitlines()[0]
            self.assertTrue(first.startswith("FAIL sign-in %s NOT ENDED, the slot is STILL HELD. " % sid), first)
            self.assertIn("run the same fleet auth end %s command again, every other flag as before." % sid, first)
            self.assertIn(why, first)
            self.assertNotIn(TOKEN, out)
        self.auth("end", sid, "--result", "failed", "--note", "shorter")
        rc, out = self.fa("end", sid, "--result", "failed", "--note", long_text(LIMIT + 1), FLEET_ROLE="auth",
                          FLEET_NAME="AUTH")
        self.assertNotIn("STILL HELD", out)
        rc, out = self.fa("resolve", "A1", "--note", long_text(LIMIT + 1), FLEET_ROLE="auth", FLEET_NAME="AUTH")
        self.assertIn("ask A1 NOT RESOLVED, it is STILL OPEN. ", out.strip().splitlines()[0])

    def test_a_refusal_claims_nothing_that_is_not_so(self):
        auth = {"FLEET_ROLE": "auth", "FLEET_NAME": "AUTH"}
        long = long_text(LIMIT + 1)
        self.ok("ask", "--what", "sso expired")
        self.auth("begin", "--what", "work sso", "--flow", "session", "--ask", "A1")
        sid = self.log()[-1]["id"]
        rc, out = self.fa("resolve", "A1", "--note", long, **auth)
        self.assertIn("STILL OPEN. Sign-in %s serves it: finish with fleet auth end %s." % (sid, sid), out)
        os.remove(os.path.join(self.st, "auth", "slot.json"))  # as when a later begin broke a stale slot
        rc, out = self.fa("end", sid, "--result", "failed", "--note", long, **auth)
        self.assertIn("sign-in %s NOT ENDED. Shorten" % sid, out)
        self.assertNotIn("STILL HELD", out)
        self.auth("end", sid, "--result", "failed", "--note", "no luck")
        rc, out = self.fa("resolve", "A1", "--note", long, **auth)
        self.assertNotEqual(rc, 0, out)
        self.assertNotIn("STILL OPEN", out)


if __name__ == "__main__":
    unittest.main()

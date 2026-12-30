"""Tests for `fleet auth mcp-login` (#108, lib/fleet_auth_mcp.py via bin/fleet-auth): renew an HTTP MCP server's OAuth
grant with no human step. The kit runs the CLI's own login on a pty, hands the authorize URL to the human's
per-provider hook through a 0600 file, waits for the CLI, verifies, and cleans up on every exit.

Every run has a temp HOME, FLEET_STATE and TMPDIR, a fake CLI installed as `claude` and `opencode` first on PATH
(test/fixtures/mcp/fake_mcp_cli) and a fake hook (test/fixtures/mcp/fake_hook) named in a temp helpers.json, so no
real CLI, MCP server or browser is reached. "acme" is a placeholder provider."""
import glob
import json
import os
import shutil
import signal
import subprocess
import tempfile
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
FA = os.path.join(ROOT, "bin", "fleet-auth")
FIX = os.path.join(ROOT, "test", "fixtures", "mcp")
URL_MARK = "fakestate999"  # in the fake authorize URL; must never reach a log, an output or a state file


def read_jsonl(p):
    if not os.path.exists(p):
        return []
    with open(p) as f:
        return [json.loads(ln) for ln in f if ln.strip()]


def alive(pid):
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    st = subprocess.run(["ps", "-o", "stat=", "-p", str(pid)], capture_output=True, text=True).stdout.strip()
    return bool(st) and not st.startswith("Z")


def desk_line(rid, service, lane):
    return ("AUTH %s wrong account: the %s sign-in for %s did not land on the expected account "
            "(details: fleet auth log)" % (rid, service, lane))


class McpLoginCase(unittest.TestCase):
    def setUp(self):
        self.t = tempfile.mkdtemp(prefix="mcptest.")
        self.d = os.path.join(self.t, "fake")
        self.tmp = os.path.join(self.t, "tmp")
        self.bin = os.path.join(self.t, "bin")
        for p in (self.d, self.tmp, self.bin):
            os.makedirs(p)
        for n in ("claude", "codex", "opencode"):
            os.symlink(os.path.join(FIX, "fake_mcp_cli"), os.path.join(self.bin, n))
        self.helpers = os.path.join(self.t, "helpers.json")
        self.write_helpers({})
        self.env = {k: v for k, v in os.environ.items()
                    if not k.startswith(("FLEET_", "CLAUDE_", "CDP_")) and k not in ("TMUX", "TMUX_PANE", "BROWSER")}
        self.env.update(HOME=os.path.join(self.t, "home"), TMPDIR=self.tmp, PATH=self.bin + os.pathsep + self.env["PATH"],
                        FLEET_STATE=os.path.join(self.t, "state"), FLEET_TMUX_SOCKET="mcptest-%d" % os.getpid(),
                        FLEET_AUTH_HELPERS=self.helpers, FAKE_MCP_DIR=self.d,
                        FLEET_AUTH_MCP_URL_SECS="5", FLEET_AUTH_MCP_SECS="15")
        self.outs = []

    def tearDown(self):
        for fn in ("cli.pid", "grandchild.pid"):
            p = os.path.join(self.d, fn)
            if os.path.exists(p):
                try:
                    with open(p) as f:
                        os.kill(int(f.read()), signal.SIGKILL)
                except (OSError, ValueError):
                    pass
        shutil.rmtree(self.t, ignore_errors=True)

    def write_helpers(self, extra, server="acme", entries=None):
        e = dict({"name": "acme-consent", "ref": "~/bin/acme-consent", "use": "consent page for acme",
                  "mcp": server, "hook": [os.path.join(FIX, "fake_hook")]}, **extra)
        with open(self.helpers, "w") as f:
            json.dump(entries if entries is not None else [{"name": "other", "ref": "x", "use": "y"}, e], f)

    def run_fa(self, *args, role="auth", name="AUTH", **extra):
        env = dict(self.env, FLEET_ROLE=role, FLEET_NAME=name)
        env.update(extra)
        p = subprocess.run([FA] + list(args), env=env, capture_output=True, text=True, timeout=120)
        out = p.stdout + p.stderr
        self.outs.append(out)
        self.assertNotIn("Traceback", out)
        return p.returncode, out

    def log(self):
        return read_jsonl(os.path.join(self.t, "state", "auth", "auth-log.jsonl"))

    def rows(self, event):
        return [r for r in self.log() if r.get("event") == event]

    def hook_calls(self):
        return read_jsonl(os.path.join(self.d, "hook.log"))

    def cli_runs(self):
        return read_jsonl(os.path.join(self.d, "cli.log"))

    def assert_clean(self):
        """The URL is in no output, log or state file; no step dir is left; the CLI and its group are gone; the slot
        is free."""
        blobs = list(self.outs)
        for dp, _, fs in os.walk(os.path.join(self.t, "state")):
            for fn in fs:
                with open(os.path.join(dp, fn), errors="replace") as f:
                    blobs.append(f.read())
        for b in blobs:
            self.assertNotIn(URL_MARK, b)
        self.assertEqual(glob.glob(os.path.join(self.tmp, "fleet-mcp-login.*")), [])
        for fn in ("cli.pid", "grandchild.pid"):
            p = os.path.join(self.d, fn)
            if os.path.exists(p):
                with open(p) as f:
                    pid = int(f.read())
                self.assertFalse(alive(pid), "%s still running" % fn)
        self.assertFalse(os.path.exists(os.path.join(self.t, "state", "auth", "slot.json")))
        for c in self.hook_calls():
            self.assertFalse(c["urlInEnv"] or c["urlInArgv"], c)

    # ------------------------------------------------------------ the generic half

    def test_claude_login_renews_with_the_hook_and_no_human_step(self):
        rc, out = self.run_fa("mcp-login", "acme")
        self.assertEqual(rc, 0, out)
        self.assertIn("OK mcp login acme: renewed", out)
        run = self.cli_runs()[0]
        self.assertEqual((run["name"], run["argv"]), ("claude", ["mcp", "login", "acme"]))
        self.assertTrue(run["tty"])
        self.assertIn(run["browser"], ("/usr/bin/true", "true"))
        self.assertTrue(run["open"].startswith(self.tmp), run["open"])  # `open` is the kit's no-op shim
        calls = self.hook_calls()
        self.assertEqual([c["action"] for c in calls], ["consent", "close"])
        self.assertTrue(calls[0]["mode600"] and calls[0]["hasUrl"], calls[0])
        self.assertEqual(calls[0]["server"], "acme")
        ml = self.rows("mcp-login")
        self.assertEqual([(r["server"], r["step"], r["result"]) for r in ml], [("acme", "cli", "ok")])
        self.assertEqual([r["result"] for r in self.rows("ended")], ["ok"])
        self.assertTrue(self.rows("started"))
        self.assert_clean()

    def test_opencode_needs_its_success_text_and_answers_reauthenticate(self):
        self.write_helpers({"cli": "opencode"})
        rc, out = self.run_fa("mcp-login", "acme", FAKE_MCP_MODE="reauth")
        self.assertEqual(rc, 0, out)
        run = self.cli_runs()[0]
        self.assertEqual((run["name"], run["argv"]), ("opencode", ["mcp", "auth", "acme"]))
        self.assert_clean()

    def test_opencode_exit_0_without_success_text_fails(self):
        rc, out = self.run_fa("mcp-login", "acme", "--cli", "opencode", FAKE_MCP_MODE="silent")
        self.assertEqual(rc, 1, out)
        self.assertIn("without its success text", out)
        self.assertEqual(self.cli_runs()[0]["name"], "opencode")
        self.assert_clean()

    def test_codex_login_runs_no_browser_and_checks_success_text(self):
        self.write_helpers({"cli": "codex"})
        rc, out = self.run_fa("mcp-login", "acme",
                              FAKE_MCP_SUCCESS="Successfully logged in to MCP server 'acme'.")
        self.assertEqual(rc, 0, out)
        run = self.cli_runs()[0]
        self.assertEqual((run["name"], run["argv"]), ("codex", ["mcp", "login", "--no-browser", "acme"]))
        self.assert_clean()

    def test_codex_exit_0_without_success_text_fails(self):
        rc, out = self.run_fa("mcp-login", "acme", "--cli", "codex", FAKE_MCP_MODE="silent")
        self.assertEqual(rc, 1, out)
        self.assertIn("without its success text", out)
        self.assertEqual(self.cli_runs()[0]["name"], "codex")
        self.assert_clean()

    def test_cli_exit_nonzero_fails(self):
        rc, out = self.run_fa("mcp-login", "acme", FAKE_MCP_MODE="fail")
        self.assertEqual(rc, 1, out)
        self.assertIn("exited 2", out)
        self.assertEqual([r["result"] for r in self.rows("ended")], ["failed"])
        self.assert_clean()

    def test_cli_that_never_finishes_times_out_and_is_killed_with_its_group(self):
        rc, out = self.run_fa("mcp-login", "acme", FAKE_MCP_MODE="hang", FAKE_MCP_GRANDCHILD="1",
                              FLEET_AUTH_MCP_SECS="3")
        self.assertEqual(rc, 1, out)
        self.assertIn("did not finish within 3s", out)
        self.assertTrue(os.path.exists(os.path.join(self.d, "grandchild.pid")))
        self.assert_clean()

    def test_cli_that_exits_leaves_no_grandchild(self):
        rc, out = self.run_fa("mcp-login", "acme", FAKE_MCP_MODE="fail", FAKE_MCP_GRANDCHILD="1")
        self.assertEqual(rc, 1, out)
        self.assertTrue(os.path.exists(os.path.join(self.d, "grandchild.pid")))
        self.assert_clean()

    def test_no_url_fails_without_calling_the_hook(self):
        rc, out = self.run_fa("mcp-login", "acme", FAKE_MCP_MODE="nourl", FLEET_AUTH_MCP_URL_SECS="2")
        self.assertEqual(rc, 1, out)
        self.assertIn("printed no authorize URL", out)
        self.assertEqual(self.hook_calls(), [])
        self.assert_clean()

    def test_url_off_the_entry_hosts_is_refused_before_the_hook(self):
        self.write_helpers({"hosts": ["auth.other.example"]})
        rc, out = self.run_fa("mcp-login", "acme")
        self.assertEqual(rc, 1, out)
        self.assertIn("auth.acme.example is not on the entry's hosts list", out)
        self.assertEqual(self.hook_calls(), [])
        self.assert_clean()

    def test_url_on_the_entry_hosts_passes(self):
        self.write_helpers({"hosts": ["auth.acme.example"]})
        rc, out = self.run_fa("mcp-login", "acme")
        self.assertEqual(rc, 0, out)

    def test_plain_http_authorize_url_is_refused(self):
        rc, out = self.run_fa("mcp-login", "acme",
                              FAKE_MCP_URL="http://auth.acme.example/authorize?client_id=x&state=fakestate999")
        self.assertEqual(rc, 1, out)
        self.assertIn("is not https", out)
        self.assertEqual(self.hook_calls(), [])

    def test_paste_back_cli_gets_the_redirect_from_the_hooks_file(self):
        self.write_helpers({"login": [os.path.join(self.bin, "claude"), "mcp", "login", "--no-browser", "{server}"]})
        redirect = "http://localhost:19876/callback?code=fakecode777&state=fakestate999"
        rc, out = self.run_fa("mcp-login", "acme", FAKE_MCP_MODE="paste", FAKE_HOOK_MODE="paste",
                              FAKE_MCP_REDIRECT=redirect)
        self.assertEqual(rc, 0, out)
        self.assertEqual(self.cli_runs()[0]["argv"], ["mcp", "login", "--no-browser", "acme"])
        for b in self.outs + [json.dumps(self.log())]:
            self.assertNotIn("fakecode777", b)
        self.assert_clean()

    def test_verify_runs_after_and_its_failure_is_exit_4(self):
        self.write_helpers({"verify": ["true"]})
        rc, out = self.run_fa("mcp-login", "acme")
        self.assertEqual(rc, 0, out)
        self.assertIn("renewed and verified", out)
        self.write_helpers({"verify": ["false"]})
        rc, out = self.run_fa("mcp-login", "acme")
        self.assertEqual(rc, 4, out)
        self.assertIn("verify failed", out)
        self.assertEqual(self.rows("mcp-login")[-1]["result"], "verify-failed")
        self.assert_clean()

    # ------------------------------------------------------------ the hook

    def test_hook_failure_closes_the_tab_and_kills_the_cli_group(self):
        rc, out = self.run_fa("mcp-login", "acme", FAKE_HOOK_MODE="fail", FAKE_MCP_GRANDCHILD="1")
        self.assertEqual(rc, 1, out)
        self.assertIn("consent: no Accept button", out)
        self.assertEqual([c["action"] for c in self.hook_calls()], ["consent", "close"])
        self.assert_clean()

    def test_hook_on_another_account_is_exit_3(self):
        rc, out = self.run_fa("mcp-login", "acme", FAKE_HOOK_MODE="mismatch")
        self.assertEqual(rc, 3, out)
        self.assertIn("another account; nothing consented", out)
        self.assertEqual(self.rows("mcp-login")[-1]["result"], "mismatch")
        self.assert_clean()

    def test_hook_output_holding_the_url_is_discarded(self):
        rc, out = self.run_fa("mcp-login", "acme", FAKE_HOOK_MODE="leak")
        self.assertEqual(rc, 1, out)
        self.assertIn("held the authorize URL; discarded unread", out)
        self.assert_clean()

    # ------------------------------------------------------------ DECIDE hears of a wrong account (#1194)

    def desk(self):
        rows = read_jsonl(os.path.join(self.t, "state", "inbox", "DECIDE.jsonl"))
        return [r["text"] for r in rows if not r["text"].startswith("AUTH heads-up:")]

    def test_another_account_is_told_to_the_desk(self):
        rc, out = self.run_fa("mcp-login", "acme", FAKE_HOOK_MODE="mismatch")
        self.assertEqual(rc, 3, out)
        self.assertEqual(self.desk(), [desk_line("A1", "acme", "human")])

    def test_a_sign_in_ended_by_someone_else_still_exits_3_and_tells_the_desk(self):
        self.write_helpers({"hook": ["sh", "-c", '[ "$1" != consent ] || "%s" end A1 --result cancelled >&2; '
                                     'exec "%s" "$@"' % (FA, os.path.join(FIX, "fake_hook")), "sh"]})
        rc, out = self.run_fa("mcp-login", "acme", FAKE_HOOK_MODE="mismatch")
        self.assertEqual(rc, 3, out)
        self.assertEqual(self.desk(), [desk_line("A1", "acme", "human")])

    def test_a_sign_in_that_could_not_be_ended_says_so(self):
        rc, out = self.run_fa("mcp-login", "acme", FAKE_HOOK_MODE="mismatch")
        self.assertNotIn("was not ended", out)
        self.write_helpers({"hook": ["sh", "-c", '[ "$1" != consent ] || "%s" end A3 --result cancelled >&2; '
                                     'exec "%s" "$@"' % (FA, os.path.join(FIX, "fake_hook")), "sh"]})
        rc, out = self.run_fa("mcp-login", "acme", FAKE_HOOK_MODE="mismatch")
        self.assertEqual(rc, 3, out)
        self.assertIn("sign-in A3 was not ended here: sign-in A3 already ended", out)

    def test_a_failed_step_or_verify_tells_the_desk_nothing(self):
        rc, out = self.run_fa("mcp-login", "acme", FAKE_HOOK_MODE="fail")
        self.assertEqual(rc, 1, out)
        self.write_helpers({"verify": ["false"]})
        rc, out = self.run_fa("mcp-login", "acme")
        self.assertEqual(rc, 4, out)
        self.assertEqual(self.desk(), [])

    def test_an_unwritable_desk_inbox_keeps_the_result_and_says_so(self):
        box = os.path.join(self.t, "state", "inbox", "DECIDE.jsonl")
        self.write_helpers({"hook": ["sh", "-c", '[ -d "%s" ] || { rm -f "%s"; mkdir "%s"; }; exec "%s" "$@"'
                                     % (box, box, box, os.path.join(FIX, "fake_hook")), "sh"]})
        rc, out = self.run_fa("mcp-login", "acme", FAKE_HOOK_MODE="mismatch")
        self.assertEqual(rc, 3, out)
        self.assertIn("DECIDE was not told", out)
        self.assertEqual(self.rows("mcp-login")[-1]["result"], "mismatch")

    # ------------------------------------------------------------ refusals before anything starts

    def test_no_hook_entry_is_refused_before_the_slot_or_the_cli(self):
        self.write_helpers({}, server="other-server")
        rc, out = self.run_fa("mcp-login", "acme")
        self.assertEqual(rc, 1, out)
        self.assertIn("no hook for MCP server acme", out)
        self.assertEqual((self.cli_runs(), self.rows("started")), ([], []))

    def test_no_helpers_file_is_refused(self):
        os.unlink(self.helpers)
        rc, out = self.run_fa("mcp-login", "acme")
        self.assertEqual(rc, 1, out)
        self.assertIn("no hook for MCP server acme", out)

    def test_malformed_hook_is_refused(self):
        self.write_helpers({"hook": "not-a-list"})
        rc, out = self.run_fa("mcp-login", "acme")
        self.assertEqual(rc, 1, out)
        self.assertIn("must be a non-empty argv list", out)
        self.assertEqual(self.cli_runs(), [])

    def test_bad_server_name_is_refused(self):
        rc, out = self.run_fa("mcp-login", "../acme")
        self.assertEqual(rc, 1, out)
        self.assertIn("MCP server name must be", out)

    def test_only_auth_or_the_human_runs_it(self):
        rc, out = self.run_fa("mcp-login", "acme", role="worker", name="lane1")
        self.assertEqual(rc, 1, out)
        self.assertIn("only AUTH runs sign-ins", out)
        self.assertEqual(self.cli_runs(), [])
        rc, out = self.run_fa("mcp-login", "acme", role="", name="")
        self.assertEqual(rc, 0, out)

    def test_frozen_sign_ins_stop_it(self):
        rc, out = self.run_fa("freeze", "--reason", "drill", role="", name="")
        self.assertEqual(rc, 0, out)
        rc, out = self.run_fa("mcp-login", "acme")
        self.assertEqual(rc, 1, out)
        self.assertIn("frozen", out)
        self.assertEqual(self.cli_runs(), [])

    def test_helpers_lists_the_mcp_hook(self):
        rc, out = self.run_fa("helpers")
        self.assertEqual(rc, 0, out)
        self.assertIn("(mcp-login hook for acme)", out)

    def test_json_output(self):
        rc, out = self.run_fa("mcp-login", "acme", "--json")
        self.assertEqual(rc, 0, out)
        r = json.loads([ln for ln in out.splitlines() if ln.startswith("{")][-1])
        self.assertEqual((r["rc"], r["result"], r["server"]), (0, "ok", "acme"))


if __name__ == "__main__":
    unittest.main()

"""Issue #664: an AUTH desk on agy (or any CLI with no SendMessage) gets a kit-side WAKE-DECIDE line from `fleet auth
begin` and `number`, and `fleet doctor` and `fleet desks up` say plainly when that AUTH can't reach fill_totp.

Every run uses its own temp FLEET_STATE, a decoy FLEET_AGY_HOME and HOME, a private tmux socket that no server
listens on, and drops the calling lane's FLEET_* vars, so the live fleet and the box's own agy config are never read.
AGY_TOTP_TEST_ROOT runs the same tests against another tree (origin/main) for a red run."""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
from loopback_httpd import ThreadingServer  # noqa: E402
import http.server  # noqa: E402

ROOT = os.environ.get("AGY_TOTP_TEST_ROOT") or os.path.dirname(HERE)
FA = os.path.join(ROOT, "bin", "fleet-auth")
FLEET = os.path.join(ROOT, "bin", "fleet")
TOTP = os.path.join(ROOT, "lib", "fleet_auth_totp.py")
DOCTOR_LIB = os.path.join(ROOT, "lib")


class Case(unittest.TestCase):
    def setUp(self):
        self.t = tempfile.mkdtemp(prefix="agytotp.")
        self.st = os.path.join(self.t, "state")
        self.agy = os.path.join(self.t, "gemini")
        self.home = os.path.join(self.t, "home")
        self.work = os.path.join(self.t, "work")
        for d in (self.st, os.path.join(self.agy, "config"), self.home, self.work):
            os.makedirs(d)
        self.env = {k: v for k, v in os.environ.items()
                    if not k.startswith("FLEET_") and k not in ("TMUX", "TMUX_PANE", "CLAUDECODE", "CODEX_HOME")}
        self.env.update(FLEET_STATE=self.st, FLEET_AGY_HOME=self.agy, HOME=self.home, FLEET_WAKE_SPAWN="0",
                        FLEET_TMUX_SOCKET="agytotp-none-%d" % os.getpid(), FLEET_AUTH_TOTP_STDIO_SECS="10")

    def tearDown(self):
        shutil.rmtree(self.t, ignore_errors=True)

    def roster(self, auth_cli, decide_cli="claude"):
        with open(os.path.join(self.st, "roster.json"), "w") as f:
            json.dump({"AUTH": {"name": "AUTH", "cli": auth_cli, "role": "auth", "pane": "%901", "status": "live",
                                "mode": "desk", "dir": self.work},
                       "DECIDE": {"name": "DECIDE", "cli": decide_cli, "role": "decide", "pane": "%902",
                                  "status": "live", "mode": "desk"}}, f)

    def mcp_config(self, servers, where=None):
        path = where or os.path.join(self.agy, "config", "mcp_config.json")
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w") as f:
            json.dump({"mcpServers": servers}, f)

    def run_cmd(self, argv, **extra):
        env = dict(self.env)
        env.update(extra)
        p = subprocess.run(argv, env=env, capture_output=True, text=True, timeout=90, cwd=self.work)
        return p.returncode, p.stdout + p.stderr

    def auth(self, *args, **extra):
        rc, out = self.run_cmd([FA] + list(args), FLEET_ROLE="auth", FLEET_NAME="AUTH", **extra)
        self.assertEqual(rc, 0, out)
        return out


class TestKitWakeLine(Case):
    def test_begin_on_agy_prints_kit_wake_line_before_started(self):
        self.roster("agy")
        out = self.auth("begin", "--what", "sso", "--flow", "session")
        lines = out.splitlines()
        wl = [i for i, ln in enumerate(lines) if ln.startswith("WAKE-DECIDE sent by the kit")]
        st = [i for i, ln in enumerate(lines) if ln.startswith("OK A1 started")]
        self.assertTrue(wl and st and wl[0] < st[0], out)
        self.assertIn("AUTH on agy has no SendMessage, nothing to send yourself", lines[wl[0]])
        self.assertIn("DECIDE its inbox doorbell wakes it within seconds", lines[wl[0]])
        self.assertNotIn("SendMessage to=", out)
        ib = [json.loads(x) for x in open(os.path.join(self.st, "inbox", "DECIDE.jsonl"))]
        self.assertIn("AUTH heads-up: sign-in A1", ib[-1]["text"])
        self.assertNotIn("native", ib[-1])  # no native-pending line: nobody would ever send its SendMessage

    def test_number_on_agy_prints_kit_wake_line(self):
        self.roster("agy")
        self.auth("begin", "--what", "sso")
        out = self.auth("number", "42")
        self.assertIn("MATCH THIS NUMBER", out)
        self.assertTrue(any(ln.startswith("WAKE-DECIDE sent by the kit") for ln in out.splitlines()), out)

    def test_agy_decide_says_not_woken(self):
        self.roster("agy", decide_cli="agy")
        out = self.auth("begin", "--what", "sso")
        line = next((ln for ln in out.splitlines() if ln.startswith("WAKE-DECIDE")), "")
        self.assertIn("NOT woken: DECIDE runs on agy with no inbox doorbell", line, out)

    def test_codex_auth_gets_the_line_too(self):
        self.roster("codex")
        out = self.auth("begin", "--what", "sso")
        self.assertIn("WAKE-DECIDE sent by the kit (AUTH on codex", out)

    def test_control_claude_auth_keeps_sendmessage_line(self):
        self.roster("claude")
        out = self.auth("begin", "--what", "sso", CLAUDECODE="1")
        self.assertIn("WAKE-DECIDE before you start: SendMessage to=\"DECIDE\"", out)
        self.assertNotIn("sent by the kit", out)

    def test_control_human_shell_gets_no_line(self):
        self.roster("agy")
        rc, out = self.run_cmd([FA, "begin", "--what", "sso"], FLEET_ROLE="auth", FLEET_NAME="human")
        self.assertNotIn("WAKE-DECIDE", out)


class _Gateway(http.server.BaseHTTPRequestHandler):
    tools = []

    def log_message(self, *_a):
        pass

    def do_POST(self):
        msg = json.loads(self.rfile.read(int(self.headers.get("Content-Length") or 0)) or b"{}")
        if "id" not in msg:
            self.send_response(202)
            self.end_headers()
            return
        if msg.get("method") == "initialize":
            result = {"protocolVersion": "2025-06-18", "capabilities": {"tools": {}},
                      "serverInfo": {"name": "gw", "version": "1"}}
        elif msg.get("method") == "tools/list":
            result = {"tools": [{"name": n, "inputSchema": {"type": "object"}} for n in self.tools]}
        else:
            result = {}
        body = json.dumps({"jsonrpc": "2.0", "id": msg["id"], "result": result}).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_DELETE(self):
        self.send_response(200)
        self.end_headers()


STDIO = r'''import json, sys
tools = json.loads(sys.argv[1])
for line in sys.stdin:
    m = json.loads(line)
    if "id" not in m:
        continue
    if m["method"] == "initialize":
        r = {"protocolVersion": "2025-06-18", "capabilities": {}, "serverInfo": {"name": "stub"}}
    elif m["method"] == "tools/list":
        r = {"tools": [{"name": n, "inputSchema": {"type": "object"}} for n in tools]}
    else:
        r = {}
    print(json.dumps({"jsonrpc": "2.0", "id": m["id"], "result": r}), flush=True)
'''


class TestTotpCheck(Case):
    def gateway(self, tools):
        handler = type("GW", (_Gateway,), {"tools": tools})
        srv = ThreadingServer(("127.0.0.1", 0), handler)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)
        return "http://127.0.0.1:%d/mcp" % srv.server_address[1]

    def stdio(self, tools):
        p = os.path.join(self.t, "stub_mcp.py")
        with open(p, "w") as f:
            f.write(STDIO)
        return {"command": sys.executable, "args": [p, json.dumps(tools)]}

    def check(self):
        return self.run_cmd([sys.executable, TOTP, "check", "--dir", self.work])

    def test_gateway_without_fill_totp_is_missing(self):
        self.mcp_config({"toolbox": {"serverUrl": self.gateway(["cdp-toolkit_list_pages", "whosaid_search"])}})
        rc, out = self.check()
        self.assertEqual(rc, 1, out)
        self.assertIn("missing no server in agy's MCP config (toolbox) exposes fill_totp", out)
        self.assertNotIn("127.0.0.1", out)  # names only, never a URL from the config

    def test_gateway_with_prefixed_fill_totp_is_ok(self):
        self.mcp_config({"toolbox": {"serverUrl": self.gateway(["agentic-password-injector_fill_totp"])}})
        rc, out = self.check()
        self.assertEqual((rc, out.strip()), (0, "ok toolbox"), out)

    def test_disabled_tool_does_not_count(self):
        self.mcp_config({"toolbox": {"serverUrl": self.gateway(["fill_totp"]), "disabledTools": ["fill_totp"]}})
        rc, out = self.check()
        self.assertEqual(rc, 1, out)

    def test_stdio_injector_in_workspace_config_is_ok(self):
        self.mcp_config({"toolbox": {"serverUrl": self.gateway(["whosaid_search"])}})
        self.mcp_config({"password-injector": self.stdio(["login", "fill_totp"])},
                        where=os.path.join(self.work, ".agents", "mcp_config.json"))
        rc, out = self.check()
        self.assertEqual((rc, out.strip()), (0, "ok password-injector"), out)

    def test_no_config_is_missing(self):
        rc, out = self.check()
        self.assertEqual(rc, 1, out)
        self.assertIn("lists no server for AUTH", out)

    def mcp_json(self, tools):
        cfg = os.path.join(self.t, "cfg")
        os.makedirs(cfg, exist_ok=True)
        stub = self.stdio(tools)
        with open(os.path.join(cfg, "mcp.json"), "w") as f:
            json.dump({"servers": {"password-injector": stub}, "roles": {"auth": ["password-injector"]}}, f)
        return cfg

    def lane_agent(self, tools):
        d = os.path.join(self.st, "launch", "AUTH.agy-agent", ".agents", "agents")
        os.makedirs(d)
        stub = dict(self.stdio(tools), name="password-injector")
        fleet = {"name": "fleet", "command": "/nonexistent/fleet-mesh", "args": []}  # skipped, never started
        with open(os.path.join(d, "fleet-auth-direct.md"), "w") as f:
            f.write("---\nname: fleet-auth-direct\nmainAgent: true\nmcpServers:\n  - %s\n  - %s\ninheritMcp: true\n"
                    "---\nrole text\n" % (json.dumps(fleet), json.dumps(stub)))

    def test_lane_agent_from_666_counts_its_servers(self):
        self.lane_agent(["fill_totp"])
        rc, out = self.run_cmd([sys.executable, TOTP, "check", "--dir", self.work, "--lane", "AUTH"])
        self.assertEqual((rc, out.strip()), (0, "ok password-injector (the lane's direct servers)"), out)

    def test_agy_direct_switch_counts_mcp_json_before_launch(self):
        cfg = self.mcp_json(["fill_totp"])
        code = ("import sys; sys.path.insert(0, %r); import fleet_mcp_direct as d; d.AGY_DIRECT = True; "
                "import fleet_auth_totp as t; print(t.check(workdir=%r, lane='AUTH'))" % (DOCTOR_LIB, self.work))
        rc, out = self.run_cmd([sys.executable, "-c", code], FLEET_CONFIG_DIR=cfg)
        self.assertIn("(True, \"password-injector (the lane's direct servers)\")", out)

    def test_control_without_lane_agent_mcp_json_is_not_counted(self):
        # the half that must differ from test_agy_direct_switch_counts_mcp_json_before_launch: the same mcp.json with
        # #666's switch off counts nothing, since that launch would attach none of its servers (#729)
        cfg = self.mcp_json(["fill_totp"])
        code = ("import sys; sys.path.insert(0, %r); import fleet_mcp_direct as d; d.AGY_DIRECT = False; "
                "import fleet_auth_totp as t; print(t.check(workdir=%r, lane='AUTH'))" % (DOCTOR_LIB, self.work))
        rc, out = self.run_cmd([sys.executable, "-c", code], FLEET_CONFIG_DIR=cfg)
        self.assertIn("(False, ", out)
        self.assertNotIn("direct servers)\")", out)

    def test_lane_agent_with_injector_lacking_totp_is_missing(self):
        self.lane_agent(["login"])
        rc, out = self.run_cmd([sys.executable, TOTP, "check", "--dir", self.work, "--lane", "AUTH"])
        self.assertEqual(rc, 1, out)
        self.assertIn("its direct servers (password-injector) have no fill_totp", out)

    def test_doctor_reports_agy_auth_without_fill_totp(self):
        self.roster("agy")
        self.mcp_config({"toolbox": {"serverUrl": self.gateway(["whosaid_search"])}})
        code = ("import sys, json; sys.path.insert(0, %r); import fleet_doctor as d; "
                "print(json.dumps([i for i in d.check_agy_auth_totp()]))" % DOCTOR_LIB)
        rc, out = self.run_cmd([sys.executable, "-c", code])
        self.assertEqual(rc, 0, out)
        items = json.loads(out.strip().splitlines()[-1])
        self.assertEqual([(i["kind"], i["verdict"]) for i in items], [("auth-totp", "missing")], out)
        self.assertIn("password injector", items[0]["fix"])

    def test_doctor_ok_once_injector_is_listed(self):
        self.roster("agy")
        self.mcp_config({"password-injector": self.stdio(["fill_totp"])})
        code = ("import sys, json; sys.path.insert(0, %r); import fleet_doctor as d; "
                "print(json.dumps(d.check_agy_auth_totp()))" % DOCTOR_LIB)
        rc, out = self.run_cmd([sys.executable, "-c", code])
        items = json.loads(out.strip().splitlines()[-1])
        self.assertEqual([(i["kind"], i["verdict"]) for i in items], [("auth-totp", "ok")], out)

    def test_doctor_control_claude_auth_has_no_item(self):
        self.roster("claude")
        code = ("import sys, json; sys.path.insert(0, %r); import fleet_doctor as d; "
                "print(json.dumps(d.check_agy_auth_totp()))" % DOCTOR_LIB)
        rc, out = self.run_cmd([sys.executable, "-c", code])
        self.assertEqual(json.loads(out.strip().splitlines()[-1]), [], out)

    def test_desks_up_dry_run_warns(self):
        self.mcp_config({"toolbox": {"serverUrl": self.gateway(["whosaid_search"])}})
        rc, out = self.run_cmd([FLEET, "desks", "up", "--dry-run", "--no-proof", "--cli", "agy", "--only", "AUTH",
                                "--dir", self.work], FLEET_TMUX_SESSION="agytotp",
                               FLEET_CONFIG_DIR=os.path.join(self.t, "cfg"))
        self.assertIn("WARN AUTH on agy can't reach fill_totp (no server in agy's MCP config (toolbox) exposes "
                      "fill_totp)", out)

    def test_desks_up_dry_run_quiet_when_reachable(self):
        self.mcp_config({"toolbox": {"serverUrl": self.gateway(["fill_totp"])}})
        rc, out = self.run_cmd([FLEET, "desks", "up", "--dry-run", "--no-proof", "--cli", "agy", "--only", "AUTH",
                                "--dir", self.work], FLEET_TMUX_SESSION="agytotp",
                               FLEET_CONFIG_DIR=os.path.join(self.t, "cfg"))
        self.assertIn("would run:", out)  # the dry run got as far as the launch, so the quiet result is real
        self.assertNotIn("fill_totp", out)


if __name__ == "__main__":
    unittest.main()

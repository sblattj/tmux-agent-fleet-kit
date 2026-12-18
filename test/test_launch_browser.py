"""Browser requirements through bin/fleet with synthetic homes and inert CLI/MCP stand-ins."""
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler
import json
import os
import shlex
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
from loopback_httpd import ThreadingServer
from own_tmux import guard_own_tmux, kill_own_tmux, reap_dead_owners

FLEET = HERE.parent / "bin/fleet"
CLIS = ("claude", "codex", "kiro", "opencode", "agy")
ENTRY = {"cdp-toolkit": {"command": "fixture-cdp"}}


@contextmanager
def gateway(tool_names, *, sse=False, fault=None):
    methods = []
    release = threading.Event()

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_args):
            pass

        def do_POST(self):
            message = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            method = message["method"]
            methods.append(method)
            if method == "initialize":
                result = {"protocolVersion": "2025-06-18", "capabilities": {"tools": {}}}
            elif (self.headers.get("Mcp-Session-Id"), self.headers.get("MCP-Protocol-Version")) != (
                    "fixture-session", "2025-06-18"):
                self.send_error(400)
                return
            elif method == "notifications/initialized":
                self.send_response(202)
                self.end_headers()
                return
            elif method == "tools/list":
                if fault == "timeout":
                    release.wait(15)
                    return
                if fault == "redirect":
                    self.send_response(307)
                    self.send_header("Location", "/other")
                    self.end_headers()
                    return
                cursor = message["params"].get("cursor")
                if cursor == "second":
                    result = {"tools": [{"name": name} for name in tool_names]}
                else:
                    result = {"tools": [{"name": "list_pages"}], "nextCursor": "second"}
            else:
                self.send_error(405)
                return
            body = json.dumps({"jsonrpc": "2.0", "id": message["id"], "result": result}).encode()
            if method == "tools/list" and fault == "malformed":
                body = b"fixture-private-response"
            if sse:
                body = b"event: message\ndata: " + body + b"\n\n"
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream" if sse else "application/json")
            if method == "initialize":
                self.send_header("Mcp-Session-Id", "fixture-session")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_DELETE(self):
            methods.append("DELETE")
            self.send_response(200 if self.headers.get("Mcp-Session-Id") == "fixture-session" else 400)
            self.end_headers()

    with ThreadingServer(("127.0.0.1", 0), Handler) as server:
        runner = threading.Thread(target=server.serve_forever, daemon=True)
        runner.start()
        try:
            yield f"http://127.0.0.1:{server.server_port}/mcp", methods
        finally:
            release.set()
            server.shutdown()
            runner.join(timeout=5)


class LaunchBrowserTests(unittest.TestCase):
    def setUp(self):
        reap_dead_owners(os.path.join(tempfile.gettempdir(), "fb*"))  # #913
        tmp = tempfile.TemporaryDirectory(prefix="fb")
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.state = self.root / "state"
        self.work = self.root / "work"
        self.work.mkdir()
        self.prompt = self.write("prompt", "Read-only fixture.")
        self.env = {
            "PATH": os.environ["PATH"],
            "HOME": str(self.root),
            "FLEET_STATE": str(self.state),
            "FLEET_CONFIG_DIR": str(self.root / "fleet-config"),
            "FLEET_ROLES_FILE": str(self.root / "roles.toml"),
            "FLEET_NO_DESKS": "1",
            "FLEET_TMUX_SOCKET": "browser-" + self.root.name,
            # Nested test-runner TMPDIR paths can exceed macOS's socket path limit.
            "TMUX_TMPDIR": "/tmp",
            "TMPDIR": str(self.root),
            "FLEET_TMUX_SESSION": "browser-fixture",
            "CODEX_HOME": str(self.root / "codex"),
            "KIRO_HOME": str(self.root / "kiro"),
            "XDG_CONFIG_HOME": str(self.root / "xdg"),
            "FLEET_AGY_HOME": str(self.root / "agy"),
            "PYTHONDONTWRITEBYTECODE": "1",
            # issue #704: an opencode launch with no compact plugin is refused; the do-nothing stub stands in
            "FLEET_OC_COMPACT_PLUGIN_DIR": str(HERE / "stubs" / "opencode-compact-plugin"),
        }
        self.tmux = ["tmux", "-L", self.env["FLEET_TMUX_SOCKET"]]
        guard_own_tmux(self.env["FLEET_TMUX_SOCKET"], self.env["TMUX_TMPDIR"], [str(self.root)])  # #913
        for cli in CLIS:
            self.env[f"FLEET_{cli.upper()}_BIN"] = str(HERE / "stubs" / cli)

    def write(self, name, value):
        path = self.root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(value if isinstance(value, str) else json.dumps(value), encoding="utf-8")
        return path

    def launch(self, *flags, dry=True, name="fixture", mode="prompt", arg=None):
        argv = [FLEET, "launch", "--no-proof", "--dir", self.work]
        if dry:
            argv.append("--dry-run")
        return subprocess.run(
            [*argv, *flags, name, mode, arg or self.prompt], env=self.env,
            capture_output=True, text=True, timeout=20,
        )

    def assert_uses(self, result, cli):
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn(f"(prompt, {cli})", result.stdout)

    def assert_refused(self, result, cli):
        self.assertNotEqual(result.returncode, 0, result.stdout)
        self.assertIn(f"--needs browser for {cli}", result.stderr)
        self.assertIn("cdp-toolkit", result.stderr)
        self.assertNotIn("## script", result.stdout)

    def test_default_claude_and_monitor(self):
        self.assert_uses(self.launch("--needs", "browser"), "claude")
        self.write("roles.toml", '[cli]\nworker="kiro"\n')
        self.assert_uses(self.launch("--needs", "monitor,browser"), "claude")
        result = self.launch("--cli", "kiro", "--needs", "browser", "--needs", "monitor")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("--needs monitor needs claude", result.stderr)
        self.assert_uses(self.launch("--cli", "claude", "--needs", "browser,monitor"), "claude")

    def test_codex_uses_only_selected_home_and_profile(self):
        flags = ("--cli", "codex", "--needs", "browser")
        self.write("codex/fleet-learn.config.toml", '[mcp_servers.cdp-toolkit]\ncommand="fixture-cdp"\n')
        self.assert_refused(self.launch(*flags), "codex")
        profile = self.write("alt/fleet-worker.config.toml", '[mcp_servers."cdp-toolkit"]\ncommand="fixture-cdp"\n')
        result = self.launch(*flags, "--env", f"CODEX_HOME={profile.parent}")
        self.assert_uses(result, "codex")
        self.assertIn("-p fleet-worker", result.stdout)
        self.assert_refused(self.launch(*flags), "codex")
        self.write("alt/config.toml", '[mcp_servers.cdp-toolkit]\ncommand="fixture-cdp"\n')
        self.write("alt/fleet-worker.config.toml", '[mcp_servers.cdp-toolkit]\nenabled=false\n')
        self.assert_refused(self.launch(*flags, "--env", f"CODEX_HOME={profile.parent}"), "codex")

    def test_codex_finds_toml_python_after_older_python(self):
        system = Path("/usr/bin/python3")
        older = system.is_file() and subprocess.run(
            [system, "-c", "import tomllib"], capture_output=True, timeout=5,
        ).returncode != 0
        if older:
            legacy = self.root / "legacy/python3"
            legacy.parent.mkdir()
            legacy.symlink_to(system)
        else:
            # Emulate the relevant missing module when CI has no pre-3.11 interpreter.
            legacy = self.write("legacy/python3", f'''#!/bin/sh
case "$*" in
  *tomllib*|*fleet_browser_need.py*|*fleet_acp_codex.py*) exit 1 ;;
esac
exec {shlex.quote(sys.executable)} "$@"
''')
            legacy.chmod(0o755)
        modern = self.root / "modern/python3"
        modern.parent.mkdir()
        modern.symlink_to(sys.executable)
        self.env["PATH"] = os.pathsep.join(map(str, (legacy.parent, modern.parent, self.env["PATH"])))
        self.write("codex/fleet-worker.config.toml", '[mcp_servers.cdp-toolkit]\ncommand="fixture-cdp"\n')
        flags = ("--cli", "codex", "--needs", "browser")
        self.assert_uses(self.launch(*flags), "codex")
        self.assert_uses(self.launch(*flags, "--transport", "acp"), "codex")
        self.assert_uses(self.launch("--cli", "codex", "--transport", "acp"), "codex")
        self.write("codex/fleet-worker.config.toml", '[mcp_servers.cdp-toolkit]\nenabled=false\n')
        self.assert_refused(self.launch(*flags), "codex")

    def test_codex_direct_server_and_acp_profile(self):
        self.write("fleet-config/mcp.json", {
            "servers": {"cdp-toolkit": {"command": "/bin/sh", "args": []}},
        })
        flags = ("--cli", "codex", "--needs", "browser")
        self.assert_refused(self.launch(*flags), "codex")
        result = self.launch(*flags, "--mcp", "cdp-toolkit")
        self.assert_uses(result, "codex")
        self.assertIn("mcp_servers.cdp-toolkit.command", result.stdout)
        self.write("codex/fleet-worker.config.toml", '[mcp_servers.cdp-toolkit]\ncommand="fixture-cdp"\n')
        result = self.launch(*flags, "--transport", "acp")
        self.assert_uses(result, "codex")
        self.assertIn('cdp-toolkit', result.stdout)

    def test_kiro_selected_agent_inheritance_and_workspace_disable(self):
        self.write("roles.toml", '[cli]\nworker="kiro"\n')
        profile = {"name": "fleet-worker", "tools": ["*"], "includeMcpJson": False}
        self.write("kiro/agents/fleet-worker.json", profile)
        self.write("kiro/settings/mcp.json", {"mcpServers": ENTRY})
        flags = ("--needs", "browser")
        self.assert_refused(self.launch(*flags), "kiro")
        profile["includeMcpJson"] = True
        self.write("kiro/agents/fleet-worker.json", profile)
        result = self.launch(*flags)
        self.assert_uses(result, "kiro")
        self.assertIn("--agent fleet-worker", result.stdout)
        self.write("work/.kiro/settings/mcp.json", {
            "mcpServers": {"cdp-toolkit": {"command": "fixture-cdp", "disabled": True}},
        })
        self.assert_refused(self.launch(*flags), "kiro")
        profile.update(includeMcpJson=False, mcpServers=ENTRY)
        self.write("kiro/agents/fleet-worker.json", profile)
        self.assert_uses(self.launch(*flags), "kiro")
        profile["tools"] = ["read"]
        self.write("kiro/agents/fleet-worker.json", profile)
        self.assert_refused(self.launch(*flags), "kiro")

    def test_kiro_explicit_home_selects_role_from_the_override(self):
        alternate = self.write("alternate/agents/fleet-worker.json", {
            "tools": ["*"], "mcpServers": ENTRY,
        }).parent.parent
        flags = ("--cli", "kiro", "--needs", "browser")
        self.assert_refused(self.launch(*flags), "kiro")
        result = self.launch(*flags, "--env", f"KIRO_HOME={alternate}")
        self.assert_uses(result, "kiro")
        self.assertIn("--agent fleet-worker", result.stdout)

    def test_kiro_acp_uses_lane_home_on_resume(self):
        self.write("kiro/settings/mcp.json", {"mcpServers": ENTRY})
        flags = ("--cli", "kiro", "--transport", "acp", "--needs", "browser")
        self.assert_uses(self.launch(*flags), "kiro")
        saved = self.write("kiro-lane/settings/mcp.json", {"mcpServers": {}})
        self.write("state/roster.json", {"fixture": {
            "cli": "kiro", "dir": str(self.work), "kiroHome": str(saved.parent.parent),
        }})
        result = self.launch(*flags, mode="resume", arg="sess_11111111-2222-4333-8444-555555555555")
        self.assert_refused(result, "kiro")

    def test_opencode_uses_jsonc_and_final_inline_override(self):
        self.write("xdg/opencode/opencode.jsonc", '''{
          // URL with slashes should survive parsing
          "mcp": {"cdp-toolkit": {"type":"remote","url":"http://fixture.invalid", /* trailing comment */},},
        }''')
        flags = ("--cli", "opencode", "--needs", "browser")
        self.assert_uses(self.launch(*flags), "opencode")
        off = json.dumps({"mcp": {"cdp-toolkit": {"enabled": False}}})
        self.assert_refused(self.launch(*flags, "--env", "OPENCODE_CONFIG_CONTENT=" + off), "opencode")
        self.write("work/.opencode/opencode.json", off)
        self.assert_refused(self.launch(*flags), "opencode")
        self.write("fleet-config/mcp.json", {
            "servers": {"cdp-toolkit": {"command": "/bin/sh", "args": []}},
        })
        self.assert_uses(self.launch(*flags, "--mcp", "cdp-toolkit"), "opencode")
        self.assert_refused(self.launch(*flags, "--mcp-only", "none"), "opencode")

    def test_agy_tui_uses_native_home_and_inheriting_agent(self):
        flags = ("--cli", "agy", "--needs", "browser")
        self.write("agy/config/mcp_config.json", {"mcpServers": ENTRY})
        self.assert_refused(self.launch(*flags), "agy")
        self.write(".gemini/config/mcp_config.json", {"mcpServers": ENTRY})
        profile = self.write(".gemini/config/agents/fleet-worker.md", "---\ninheritMcp: false\n---\n")
        self.assert_refused(self.launch(*flags), "agy")
        profile.write_text("---\ninheritMcp: true\n---\n")
        result = self.launch(*flags)
        self.assert_uses(result, "agy")
        self.assertIn("--agent fleet-worker", result.stdout)
        self.assertNotIn("--gemini-dir", result.stdout)

    def test_agy_acp_uses_selected_gemini_dir(self):
        flags = ("--cli", "agy", "--transport", "acp", "--needs", "browser")
        self.write(".gemini/config/mcp_config.json", {"mcpServers": ENTRY})
        self.assert_refused(self.launch(*flags), "agy")
        self.write("agy/config/mcp_config.json", {"mcpServers": ENTRY})
        result = self.launch(*flags)
        self.assert_uses(result, "agy")
        self.assertIn('"--gemini-dir"', result.stdout)
        self.assertIn(str(self.root / "agy"), result.stdout)

    def test_gateway_browser_requires_advertised_and_allowed_namespaced_tool(self):
        successful_requests = ["initialize", "notifications/initialized", "tools/list", "tools/list", "DELETE"]
        for cli, sse in (("opencode", True), ("agy", False), ("codex", False), ("kiro", False)):
            with self.subTest(cli=cli), gateway(["cdp-toolkit_list_pages"], sse=sse) as (url, requests):
                if cli == "opencode":
                    path = "xdg/opencode/opencode.json"
                    config = {"mcp": {"toolbox": {"type": "remote", "enabled": True, "url": url}}}
                    refused = {**config, "tools": {"toolbox_cdp-toolkit_*": False}}
                elif cli == "agy":
                    path = ".gemini/config/mcp_config.json"
                    config = {"mcpServers": {"toolbox": {"serverUrl": url, "disabled": False}}}
                    refused = {"mcpServers": {"toolbox": {"serverUrl": url, "disabled": True}}}
                elif cli == "codex":
                    path = "codex/config.toml"
                    config = f'[mcp_servers.toolbox]\nurl="{url}"\n'
                    refused = config + 'enabled=false\n'
                else:
                    path = "kiro/agents/fleet-worker.json"
                    config = {"mcpServers": {"toolbox": {"url": url}}, "tools": ["@toolbox"]}
                    refused = {**config, "tools": ["read"]}
                self.write(path, config)
                flags = ("--cli", cli, "--needs", "browser")
                self.assert_uses(self.launch(*flags), cli)
                self.assertEqual(requests, successful_requests)
                requests.clear()
                self.write(path, refused)
                self.assert_refused(self.launch(*flags), cli)
                # OpenCode's filter blocks the advertised spelling. Before querying,
                # the alternate underscore spelling could still have been exposed.
                self.assertEqual(requests, successful_requests if cli == "opencode" else [])

    def test_toolbox_name_or_bare_list_pages_does_not_prove_browser(self):
        with gateway(["unrelated_read"]) as (url, requests):
            self.write("xdg/opencode/opencode.json", {
                "mcp": {"toolbox": {"type": "remote", "enabled": True, "url": url}},
            })
            self.assert_refused(self.launch("--cli", "opencode", "--needs", "browser"), "opencode")
            self.assertEqual(requests, ["initialize", "notifications/initialized", "tools/list", "tools/list", "DELETE"])

    def test_gateway_fails_closed_and_closes_metadata_session(self):
        for fault in ("timeout", "malformed", "redirect"):
            with self.subTest(fault=fault), gateway(["cdp-toolkit_list_pages"], fault=fault) as (url, requests):
                self.write("xdg/opencode/opencode.json", {
                    "mcp": {"toolbox": {"type": "remote", "enabled": True, "url": url}},
                })
                start = time.monotonic()
                result = self.launch("--cli", "opencode", "--needs", "browser")
                self.assertLess(time.monotonic() - start, 8)
                self.assert_refused(result, "opencode")
                self.assertNotIn(url, result.stderr)
                self.assertNotIn("fixture-private-response", result.stderr)
                self.assertEqual(requests, ["initialize", "notifications/initialized", "tools/list", "DELETE"])

    def test_gateway_does_not_bootstrap_client_managed_auth(self):
        with gateway(["cdp-toolkit_list_pages"]) as (url, requests):
            self.write("xdg/opencode/opencode.json", {
                "mcp": {"toolbox": {"type": "remote", "url": url, "oauth": {"clientId": "fixture"}}},
            })
            self.assert_refused(self.launch("--cli", "opencode", "--needs", "browser"), "opencode")
            self.assertEqual(requests, [])

    def test_real_launcher_starts_only_the_configured_cli(self):
        for cli in ("codex", "kiro"):
            self.write(f"{cli}-stub", '#!/bin/sh\nprintf "%s\n" "$@" > "$FLEET_STATE/$FLEET_NAME.argv"\n')
            binary = self.root / f"{cli}-stub"
            binary.chmod(0o755)
            self.env[f"FLEET_{cli.upper()}_BIN"] = str(binary)
        # An interactive default shell can write its history after tmux kill-server returns.
        subprocess.run([*self.tmux, "-f", "/dev/null", "new-session", "-d",
                        "-s", self.env["FLEET_TMUX_SESSION"], "/bin/sleep", "120"],
                       env=self.env, check=True, timeout=10)
        def stop_tmux():
            with patch.dict(os.environ, {"TMUX_TMPDIR": self.env["TMUX_TMPDIR"]}):
                kill_own_tmux(self.env["FLEET_TMUX_SOCKET"])

        self.addCleanup(stop_tmux)

        cases = (
            ("codex", "codex/fleet-worker.config.toml", '[mcp_servers.cdp-toolkit]\ncommand="fixture-cdp"\n', "-p"),
            ("kiro", "kiro/agents/fleet-worker.json", {"tools": ["*"], "mcpServers": ENTRY}, "--agent"),
        )
        for cli, path, content, profile_flag in cases:
            with self.subTest(cli=cli):
                flags = ("--cli", cli, "--needs", "browser")
                blocked = self.launch(*flags, dry=False, name=f"blocked-{cli}")
                self.assert_refused(blocked, cli)
                self.assertFalse((self.state / "launch" / f"blocked-{cli}.sh").exists())
                self.write(path, content)
                live = self.launch(*flags, dry=False, name=f"present-{cli}")
                self.assertEqual(live.returncode, 0, live.stdout + live.stderr)
                self.assertIn(f"OK present-{cli} cli={cli}", live.stdout)
                # The wrapper writes its exit record after the stub has closed argv.
                # Observe that record before reading argv or removing the scratch state.
                log = self.state / "log/fleet.log"
                exit_record = f"present-{cli} exited rc=0"
                deadline = time.monotonic() + 10
                while exit_record not in log.read_text() and time.monotonic() < deadline:
                    time.sleep(0.05)
                self.assertIn(exit_record, log.read_text())
                args = (self.state / f"present-{cli}.argv").read_text().splitlines()
                self.assertEqual(args[args.index(profile_flag) + 1], "fleet-worker")
                roster = json.loads((self.state / "roster.json").read_text())
                self.assertEqual(roster[f"present-{cli}"]["needs"], "browser")
                self.assertNotIn(f"blocked-{cli}", roster)


if __name__ == "__main__":
    unittest.main()

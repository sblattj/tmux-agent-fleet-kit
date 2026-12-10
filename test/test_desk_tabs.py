"""fleet_desk_tabs: which open browser tabs would close with a desk (issue #505). Fake processes, records and browser."""
import http.server
import json
import os
import socket
import sys
import tempfile
import threading
import unittest
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path[:0] = [os.path.join(HERE, "..", "lib"), HERE]
import fleet_desk_tabs as tabs
import loopback_httpd

PANE, SERVER, OTHER = 100, 102, 200


class Browser(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        self.server.asked.append(self.path)
        self.send_response(200)
        self.end_headers()
        self.wfile.write(self.server.body)

    def log_message(self, *args):
        pass


class DeskTabs(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = os.path.join(tmp.name, "records")
        os.mkdir(self.dir)
        self.web = loopback_httpd.ThreadingServer(("127.0.0.1", 0), Browser)
        self.web.asked = []
        threading.Thread(target=self.web.serve_forever, daemon=True).start()
        self.addCleanup(self.web.server_close)
        self.addCleanup(self.web.shutdown)
        self.base = f"http://127.0.0.1:{self.web.server_port}"
        self.show("T1", "T2", "T3")
        self.env = {"CDP_BASE": self.base, "CDP_ARTIFACT_DIR": self.dir}
        self.argv = {PANE: ["/bin/zsh", "launch/WATCH.sh"], 101: ["claude"], SERVER: ["bun", "/x/cdp-toolkit/dist/mcp.js"],
                     OTHER: ["bun", "/x/cdp-toolkit/dist/mcp.js"]}
        self.hidden = {PANE}
        for patch in (mock.patch.object(tabs.procs, "ppid_table", lambda: {PANE: 1, 101: PANE, SERVER: 101, OTHER: 1}),
                      mock.patch.object(tabs.procs, "procargs", self.procargs), mock.patch.object(tabs.time, "sleep"),
                      mock.patch.dict(os.environ, {"CDP_ARTIFACT_DIR": self.dir})):
            patch.start()
            self.addCleanup(patch.stop)

    def procargs(self, pid):
        return self.argv[pid], [] if pid in self.hidden else ["{}={}".format(*kv) for kv in self.env.items()]

    def show(self, *ids):
        self.web.body = json.dumps([{"id": i, "url": "https://secret.example/", "title": "Secret"} for i in ids]).encode()

    def record(self, tab, backend="chrome", **fields):
        with open(os.path.join(self.dir, f"origin-{backend}-{tab}.json"), "w") as f:
            json.dump({"pid": SERVER, "openedBy": "server", "kept": False, "label": "Secret", **fields}, f)

    def ask(self):
        return tabs.refusal("WATCH", str(PANE))

    def cant_tell(self, why):
        said = self.ask()
        self.assertTrue(said and said.startswith("can't tell whether stopping WATCH would close browser tabs"), said)
        self.assertIn(why, said)

    def test_open_tabs_are_counted_and_named_by_id_only(self):
        self.record("T1")
        self.assertIn("stopping WATCH would close 1 open browser tab (T1); in WATCH, call claim_page", self.ask())
        self.record("T2")
        said = self.ask()
        self.assertIn("2 open browser tabs (T1, T2)", said)
        self.assertIn("release_page with that lease and close:false", said)
        self.assertNotIn("ecret", said)

    def test_what_does_not_close_with_the_desk(self):
        self.record("T1", kept=True, keptWhy="released")
        self.record("T2", pid=OTHER)
        self.record("T3", openedBy="cli")
        self.assertIsNone(self.ask())
        self.assertEqual(self.web.asked, [])
        self.record("GONE")
        self.assertIsNone(self.ask())
        self.assertEqual(self.web.asked, ["/json/list"])

    def test_a_record_from_before_kept_was_written_counts(self):
        with open(os.path.join(self.dir, "origin-chrome-T1.json"), "w") as f:
            json.dump({"pid": SERVER}, f)
        self.assertIn("1 open browser tab (T1)", self.ask())

    def test_a_server_that_leaves_its_tabs_open(self):
        self.record("T1")
        for value, stays in (("0", True), (" Off ", True), ("1", False), ("", False)):
            self.env["CDP_CLOSE_ON_EXIT"] = value
            self.assertEqual(self.ask() is None, stays, value)

    def test_no_server_no_records_no_browser(self):
        self.assertIsNone(self.ask())
        os.rmdir(self.dir)
        self.assertIsNone(self.ask())
        os.mkdir(self.dir)
        self.record("T1")
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            port = s.getsockname()[1]
        self.env["CDP_BASE"] = f"http://127.0.0.1:{port}"  # closed again, so a connection is refused
        self.assertIsNone(self.ask())

    def test_a_browser_with_no_usable_answer(self):
        self.record("T1")
        for body in (b"not json", b'{"a": 1}', b"[1]"):
            self.web.body = body
            self.cant_tell("no usable answer")
        with mock.patch.object(tabs.urllib.request.OpenerDirector, "open", side_effect=TimeoutError):
            self.cant_tell("no usable answer")

    def test_named_browsers(self):
        self.record("T1", backend="chrome@app-one")
        self.cant_tell("can't be asked")
        self.env.update(CDP_BASE="http://127.0.0.1:1", CDP_ENDPOINTS=f"app-one={self.base}?mode=write")
        self.assertIn("(T1)", self.ask())
        del self.env["CDP_ENDPOINTS"]
        self.env["CDP_ENDPOINTS_FILE"] = os.path.join(self.dir, "endpoints.json")
        self.cant_tell("addresses")
        with open(self.env["CDP_ENDPOINTS_FILE"], "w") as f:
            json.dump({"endpoints": {"app-one": {"base": self.base}}}, f)
        self.assertIn("(T1)", self.ask())

    def test_firefox_can_not_be_asked(self):
        self.record("T1", backend="firefox", kept=True)
        self.assertIsNone(self.ask())
        self.record("T1", backend="firefox")
        self.cant_tell("can't be asked")

    def test_an_unreadable_record_matters_only_while_its_tab_is_open(self):
        for tab, refuses in (("GONE", False), ("T1", True)):
            with open(os.path.join(self.dir, f"origin-chrome-{tab}.json"), "w") as f:
                f.write("{")
            if refuses:
                self.cant_tell("record of an open tab")
            else:
                self.assertIsNone(self.ask())

    def test_hidden_settings(self):
        self.argv[PANE] = ["/bin/sh", "-c", "bun /x/cdp-toolkit/dist/mcp.js"]
        self.assertIsNone(self.ask())  # only the shell above the server is hidden
        self.hidden.add(SERVER)
        self.cant_tell("settings")
        self.argv[SERVER] = ["node", "mcp.js"]
        self.assertIsNone(self.ask())
        self.record("T1")
        self.cant_tell("settings")

    def npm_wrapped(self, *below):
        """101 runs `npm exec cdp-toolkit`: npm's process title over its argv, its environment hidden; BELOW is the chain
        under it, ending in the server."""
        wrapper, chain, up = 101, [101, *below], {PANE: 1, OTHER: 1}
        for parent, pid in zip(chain, chain[1:]):
            up[pid] = parent
        up[wrapper] = PANE
        self.argv[wrapper] = ["npm exec cdp-toolkit --port 0", "", "", "", "", ""]
        self.hidden.add(wrapper)
        tabs.procs.ppid_table = lambda: up

    def test_an_npm_exec_wrapper_over_a_readable_server(self):
        self.npm_wrapped(SERVER)
        self.assertIsNone(self.ask())
        self.record("T1")
        self.assertIn("1 open browser tab (T1)", self.ask())

    def test_an_npm_exec_wrapper_over_a_shell_over_the_server(self):
        self.argv[103] = ["/bin/sh", "-c", "cdp-toolkit --port 0"]
        self.npm_wrapped(103, SERVER)
        self.assertIsNone(self.ask())
        self.argv[101] = ["npx cdp-toolkit"] + [""] * 3
        self.assertIsNone(self.ask())
        self.record("T2")
        self.assertIn("1 open browser tab (T2)", self.ask())

    def test_an_npm_exec_wrapper_with_no_readable_server_below(self):
        self.npm_wrapped(SERVER)
        self.hidden.add(SERVER)
        self.cant_tell("settings")  # the server's own settings are hidden
        self.argv[SERVER] = ["node", "mcp.js"]
        self.hidden.discard(SERVER)
        self.cant_tell("settings")  # nothing below names cdp-toolkit
        self.npm_wrapped()
        self.cant_tell("settings")  # nothing below it at all
        self.argv[103] = ["/bin/sh", "-c", "cdp-toolkit --port 0"]
        self.hidden.update({103, SERVER})
        self.npm_wrapped(103, SERVER)
        self.cant_tell("settings")  # only a hidden shell names it; the server under it is hidden too

    def test_a_hidden_process_that_is_not_npm_still_cant_be_read(self):
        self.npm_wrapped(SERVER)
        self.argv[101] = ["/usr/local/bin/cdp-toolkit-launcher", "cdp-toolkit"]
        self.cant_tell("settings")

    def test_an_unknown_pane(self):
        for pid in (None, "", "x", 999):
            self.assertTrue(tabs.refusal("WATCH", pid).startswith("can't tell"), pid)


if __name__ == "__main__":
    unittest.main()

#!/usr/bin/env python3
"""Static deny-list tests for roles/probe.* on every CLI (docs/design/four-desks.md 2.5, layer 1: the tool allowlist).

Each positive check runs the same predicate on a role that must fail it (worker or watch), so a predicate that
passes everything is caught. The live proof (a probe lane really can't write or comment) is test_probe_live.sh.
"""
import json
import os
import re
import subprocess
import sys
import unittest

try:
    import re._parser as sre_parse
except ImportError:  # Python < 3.11
    import sre_parse

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
R = os.path.join(ROOT, "roles")
sys.path.insert(0, os.path.join(ROOT, "lib"))
import fleet_probe as P  # noqa: E402

SHELLS = ("Bash", "Edit", "Write", "NotebookEdit", "MultiEdit")
MESH_WRITES = ("mcp__fleet__peer_send", "mcp__fleet__decision_open", "mcp__fleet__decision_answer",
               "mcp__fleet__decision_report")


def j(name):
    with open(os.path.join(R, name)) as f:
        return json.load(f)


def text(name):
    with open(os.path.join(R, name)) as f:
        return f.read()


def claude_blocks_writes(d):
    deny = set(d.get("permissions", {}).get("deny", []))
    return all(x in deny for x in SHELLS + MESH_WRITES + ("AskUserQuestion", "SendMessage"))


def opencode_blocks_writes(d):
    t = d.get("tools", {})
    return (t.get("*") is False and all(t.get(k) is False for k in ("bash", "write", "edit", "patch"))
            and not [k for k, v in t.items() if v is True and re.search(r"bash|write|edit|patch|shell", k)]
            and d.get("permission", {}).get("bash") in ({"*": "deny"}, "deny")
            and d.get("permission", {}).get("edit") == "deny")


def kiro_blocks_writes(d):
    tools = d.get("tools", [])
    rules = d.get("permissions", {}).get("rules", [])
    deny = {(r["capability"], tuple(r["match"])) for r in rules if r.get("effect") == "deny"}
    return ("*" not in tools and not [t for t in tools if t in ("shell", "fs_write", "execute_bash", "use_aws")]
            and ("shell", ("*",)) in deny and ("fs_write", ("**",)) in deny and d.get("includeMcpJson") is False
            and not [t for t in tools if t.startswith("@") and t not in ("@fleet-probe", "@fleet/peer_inbox")])


def agy_blocks_writes(d, md):
    deny = set(d.get("permissions", {}).get("deny", []))
    m = re.search(r"^tools: \[(.*)\]$", md, re.M)
    tools = [x.strip() for x in m.group(1).split(",")] if m else ["?"]
    return ({"command(*)", "write_file(*)"} <= deny and "run_command" not in tools and "write_file" not in tools
            and re.search(r"^inheritMcp: false$", md, re.M) is not None)


def codex_toml(name):
    s = text(name)
    m = re.match(r'developer_instructions = """\n(.*?)\n"""\n', s, re.S)
    tools = re.search(r'\[mcp_servers\.fleet\]\nenabled_tools = \[(.*?)\]', s)
    return (m.group(1) if m else None), (re.findall(r'"([^"]+)"', tools.group(1)) if tools else None), s



def local_term_list():
    """The optional local term list test_privacy.sh reads (#769): FLEET_PRIVACY_LIST, else SCRUB_BLOCKLIST, else
    ~/.config/scrub/blocklist.txt. Same rules: re:<regex>, a literal (word-bounded at word-char ends), allow:<regex>,
    all case-insensitive. An entry that can match fewer than 3 chars is left out (test_privacy.sh fails on it as
    SHORT, #829). Returns ([(list line, regex)], [allow regex]); no list gives ([], [])."""
    path = os.environ.get("FLEET_PRIVACY_LIST") or os.environ.get("SCRUB_BLOCKLIST") or ""
    if not path:
        path = os.path.join(os.path.expanduser("~"), ".config", "scrub", "blocklist.txt")
        if not os.path.isfile(path):
            return [], []
    terms, allows = [], []
    with open(path, encoding="utf-8", errors="replace") as fh:
        for n, raw in enumerate(fh.read().splitlines(), 1):
            line = raw.strip()
            if not line or line.startswith("#"):
                continue
            if line.startswith("allow:"):
                allows.append(re.compile(line[6:].strip(), re.I))
                continue
            if line.startswith("re:"):
                pat = line[3:].strip()
            else:
                lb = r"\b" if (line[0].isalnum() or line[0] == "_") else ""
                rb = r"\b" if (line[-1].isalnum() or line[-1] == "_") else ""
                pat = lb + re.escape(line) + rb
            rx = re.compile(pat, re.I)
            if sre_parse.parse(pat).getwidth()[0] >= 3:
                terms.append((n, rx))
    return terms, allows


class TestLocalTermListMinWidth(unittest.TestCase):
    def test_short_entries_are_left_out(self):
        """#829: a 1-char literal, a 2-char literal and a regex whose shortest match is 2 chars are left out; 3+ stay.
        The decoys are built at runtime; no real list is read."""
        import tempfile
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "list.txt")
            with open(path, "w", encoding="utf-8") as fh:
                fh.write("# decoy\n\u0416\n" + "q" + "z\n" + "re:k8" + "v?\n" + "zorb" + "quent829\n" + "re:w8" + "?x7\n")
            old = os.environ.get("FLEET_PRIVACY_LIST")
            os.environ["FLEET_PRIVACY_LIST"] = path
            try:
                listed, _ = local_term_list()
            finally:
                if old is None:
                    os.environ.pop("FLEET_PRIVACY_LIST", None)
                else:
                    os.environ["FLEET_PRIVACY_LIST"] = old
        self.assertEqual([n for n, _ in listed], [5, 6])

class TestProbeRoleFiles(unittest.TestCase):
    def test_every_cli_has_a_probe_file(self):
        for f in ("probe.md", "probe.claude.json", "probe.codex.toml", "probe.kiro.json", "probe.opencode.json",
                  "probe.agy.json", "probe.agy.md"):
            self.assertTrue(os.path.isfile(os.path.join(R, f)), f)

    def test_md_shape(self):
        md = text("probe.md")
        n = md.count("\n")
        self.assertTrue(15 <= n <= 40, n)
        self.assertNotIn("\u2014", md)  # no em dash
        self.assertIsNone(re.search(r"happy|squarely", md, re.I))
        self.assertTrue(md.startswith("# Role: probe\n"))
        # probe_tool_ask's own description tells a probe of it; the role text follows in its own change (#1166),
        # and this list fails once it has
        later = {"probe_tool_ask"}
        self.assertEqual({verb[0] for verb in P.MCP_TOOLS if verb[0] not in md}, later)

    def test_claude_denies_shell_writes_and_mesh_writes(self):
        self.assertTrue(claude_blocks_writes(j("probe.claude.json")))
        self.assertEqual(set(j("probe.claude.json")), {"permissions"})  # no hooks: SendMessage is denied outright
        for r in ("worker", "watch", "decide"):  # controls
            self.assertFalse(claude_blocks_writes(j(r + ".claude.json")), r)

    def test_opencode_allowlist(self):
        d = j("probe.opencode.json")
        self.assertTrue(opencode_blocks_writes(d))
        self.assertEqual(d["prompt"], "{file:./roles/probe.md}")
        self.assertEqual(d["mode"], "primary")
        for r in ("worker", "watch"):
            self.assertFalse(opencode_blocks_writes(j(r + ".opencode.json")), r)

    def test_kiro_allowlist(self):
        d = j("probe.kiro.json")
        self.assertTrue(kiro_blocks_writes(d))
        self.assertEqual(d["name"], "fleet-probe")
        for r in ("worker", "watch"):
            self.assertFalse(kiro_blocks_writes(j(r + ".kiro.json")), r)

    def test_agy_blocks_shell_and_mcp_inheritance(self):
        self.assertTrue(agy_blocks_writes(j("probe.agy.json"), text("probe.agy.md")))
        self.assertIn("REFUSED", text("probe.agy.md"))
        self.assertFalse(agy_blocks_writes(j("watch.agy.json"), text("watch.agy.md")))

    def test_codex_toml_matches_md_and_disables_shell(self):
        body, tools, raw = codex_toml("probe.codex.toml")
        self.assertEqual(body.rstrip("\n"), text("probe.md").rstrip("\n"))
        self.assertEqual(tools, ["peer_inbox"])
        self.assertIn("shell_tool = false", raw)
        self.assertIn("unified_exec = false", raw)
        _, wtools, wraw = codex_toml("worker.codex.toml")  # control
        self.assertNotIn("shell_tool = false", wraw)

    def test_can_host_matches_the_files(self):
        """A CLI the kit lets host a probe must have a blocking role file; refused ones say REFUSED."""
        checks = {"claude": lambda: claude_blocks_writes(j("probe.claude.json")),
                  "opencode": lambda: opencode_blocks_writes(j("probe.opencode.json")),
                  "kiro": lambda: kiro_blocks_writes(j("probe.kiro.json"))}
        for cli, (ok, _) in P.PROBE_HOSTS.items():
            if ok:
                self.assertTrue(checks[cli](), cli)
        self.assertEqual(sorted(c for c, (ok, _) in P.PROBE_HOSTS.items() if not ok), ["agy", "codex"])
        self.assertIn("REFUSED", text("probe.codex.toml"))
        self.assertFalse(P.can_host("gemini")[0])  # control: unknown CLIs fail closed

    def test_no_private_strings(self):
        """FLEET_PRIVACY_TERMS and the local term list test_privacy.sh reads (#769); a failure names the file and the
        term's index or list line, never the term."""
        terms = [t for t in re.split(r"[|,]", os.environ.get("FLEET_PRIVACY_TERMS") or "") if t]  # test_privacy.sh: pipes
        terms = [t if len(t) >= 3 else "" for t in terms]  # a term under 3 chars is refused by test_privacy.sh (#829)
        listed, allows = local_term_list()
        names = [f for f in os.listdir(R) if f.startswith("probe.")]
        for f in names:
            s = text(f)
            self.assertIsNone(re.search("/" + "Users/|/" + "home/[a-z]", s), f)  # no home paths
            for i, t in enumerate(terms, 1):
                self.assertFalse(t and t.lower() in s.lower(), "%s: FLEET_PRIVACY_TERMS term #%d" % (f, i))
            for ln, line in enumerate(s.splitlines(), 1):
                spans = [m.span() for a in allows for m in a.finditer(line)]
                for n, rx in listed:
                    hit = any(not any(b <= m.start() and m.end() <= e for b, e in spans) for m in rx.finditer(line))
                    self.assertFalse(hit, "%s:%d (list line %d)" % (f, ln, n))


class TestProblemProbeRouting(unittest.TestCase):
    """Issue #144, #208: LISTEN -> ROUTE carries a problem probe's PROBE-REQUEST and nothing else; a finding is never work
    until the human picks a fix at DECIDE. Every CLI reads the same text: the md (claude, opencode, and kiro and agy at
    install) and codex.toml's developer_instructions, which must equal it."""

    def bodies(self, role):
        body, _, _ = codex_toml(role + ".codex.toml")
        md = text(role + ".md")
        self.assertEqual(body.rstrip("\n"), md.rstrip("\n"), role)
        self.assertEqual(j(role + ".opencode.json")["prompt"], "{file:./roles/%s.md}" % role)
        return md

    def test_listen_sends_route_only_the_problem_probe_request(self):
        md = self.bodies("listen")  # issue #208: the live-call duty and its ROUTE exception moved to LISTEN
        line = [ln for ln in md.splitlines() if ln.startswith("- Never message ROUTE")][0]
        self.assertIn("`PROBE-REQUEST` of a read-only problem probe", line)
        self.assertIn("nothing else ever goes from LISTEN to ROUTE", line)
        self.assertIn("never launch, park, stop, reopen or restore a lane", line)
        self.assertIn("it is never work until the human picks one", md)
        self.assertIn("only while a whosaid call is live", md)
        self.assertIn("only on repos the human accepted", md)

    def test_watch_never_messages_route(self):
        md = self.bodies("watch")  # issue #208: WATCH keeps feeds only; no ROUTE exception is left
        line = [ln for ln in md.splitlines() if ln.startswith("- Never message ROUTE")][0]
        self.assertNotIn("PROBE-REQUEST", md)
        self.assertNotIn("exception", line)
        self.assertIn("Turn each feed event into one short message to DECIDE", md)  # task candidates still go to DECIDE

    def test_route_launches_probe_requests_from_listen_but_work_only_from_a_task(self):
        md = self.bodies("route")
        self.assertIn("comes from DECIDE, INBOX, LISTEN or your own `fleet probe start`; a second line `PROBLEM", md)
        self.assertIn("A probe's finding is never work. Launch a writer only from a `TASK` line that DECIDE sends after "
                      "the human says yes.", md)
        self.assertIn("never straight from INBOX, WATCH or LISTEN (a `PROBE-REQUEST` is a read-only probe, not work)", md)

    def test_decide_forwards_one_task_per_fix_pick(self):
        md = self.bodies("decide")
        self.assertIn("a `fix N` pick forwards exactly one `TASK ... by human:<Qn>` carrying that fix; no and nuke "
                      "forward none", md)

    def test_probe_role_offers_solutions_and_keeps_its_allowlist(self):
        md = self.bodies("probe")
        self.assertIn("up to three `solutions`, each `{fix, quotes, cost}`", md)
        self.assertTrue(claude_blocks_writes(j("probe.claude.json")))  # unchanged read-only allowlist

    def test_control_a_role_without_the_rule_fails(self):
        self.assertNotIn("PROBE-REQUEST", text("worker.md"))
        self.assertNotIn("nothing else ever goes from WATCH to ROUTE", text("decide.md"))


class TestLaunchGuard(unittest.TestCase):
    """bin/fleet's probe launch guard (LANDER-NOTES patch 1) shells out to `fleet probe can-host <cli>`."""

    def test_can_host_exit_codes(self):
        fp = os.path.join(ROOT, "bin", "fleet-probe")
        env = {k: v for k, v in os.environ.items() if k != "FLEET_PROBE_ALLOW_UNVERIFIED"}
        for cli, want in (("claude", 0), ("kiro", 0), ("opencode", 0), ("codex", 1), ("agy", 1), ("", 1)):
            p = subprocess.run([fp, "can-host", cli], stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=env)
            self.assertEqual(p.returncode, want, cli)


if __name__ == "__main__":
    unittest.main(verbosity=2)

"""Every role's five rule sets give the same answer for the outbox and draft commands, and DECIDE's role text keeps
it off the send (Q731).

A role's shell fences live in five files or tables: the Claude guard (roles/<role>.guard.json, lib/fleet_role_guard.py),
roles/<role>.kiro.json, roles/<role>.opencode.json, roles/<role>.agy.json and the ACP host policy (lib/fleet_acp_perm.py).
They are written by hand, so they drift: INBOX (#345) joined the four files but not the ACP table, so an INBOX lane on
ACP was refused every command. This test runs each command through all five and asks for one answer per role.
"""
import fnmatch
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "lib"))
with tempfile.TemporaryDirectory(prefix="rule-sets-import-") as scratch, \
        mock.patch.dict(os.environ, FLEET_STATE=scratch, FLEET_CONFIG_DIR=scratch):
    import fleet_acp_perm as perm  # noqa: E402
    import fleet_role_guard as guard  # noqa: E402

ROLES = sorted(p.name[:-len(".guard.json")] for p in (ROOT / "roles").glob("*.guard.json"))
OUTBOX_VERBS = ("status", "ll", "add", "verify", "preview", "cards", "approve", "answer", "mark-sent", "mark-unsent", "drop", "stage", "send")
PREFIXES = ("fleet", "tafk", "/opt/kit/bin/fleet")


def commands():
    for prefix in PREFIXES:
        for verb in OUTBOX_VERBS:
            yield "%s outbox %s d1 -h" % (prefix, verb)
        for verb in ("", " ask web --why x", " add W1 web", " deny T1 --why x"):
            yield "%s tools%s" % (prefix, verb)
    for prefix in ("whosaid", "/opt/bin/whosaid"):
        for verb in ("send", "stage", "list"):
            yield "%s drafts %s d1" % (prefix, verb)


def verdicts(role, command):
    """{rule set: allowed} for one shell command."""
    found = {"claude-guard": not guard.decide(role, "Bash", command)}
    got = "allow"
    for pattern, action in json.loads((ROOT / "roles" / (role + ".opencode.json")).read_text())["permission"]["bash"].items():
        if fnmatch.fnmatchcase(command, pattern):
            got = action
    found["opencode"] = got != "deny"
    rules = json.loads((ROOT / "roles" / (role + ".kiro.json")).read_text())["permissions"]["rules"]
    found["kiro"] = not any(fnmatch.fnmatchcase(command, pattern) for rule in rules
                            if rule["capability"] == "shell" and rule["effect"] == "deny" for pattern in rule["match"])
    request = {"toolCall": {"kind": "execute", "rawInput": {"command": command, "CommandLine": command}}}
    found["agy"] = not any(perm.agy_match(rule, request)
                           for rule in json.loads((ROOT / "roles" / (role + ".agy.json")).read_text())["permissions"]["deny"])
    # codex: an ACP lane whose CLI carries no deny rules of its own the host reads, so the role table alone answers
    found["acp"] = perm.decide({"role": role, "cli": "codex"}, request)["verdict"] == "allow"
    return found


# Wordings #527's trim cut or garbled, restored for v1.0.32: the shortest piece of each rule that carries its meaning.
KEPT = {
    "roles/auth": ["GitHub keeps a push open only about a minute"],
    "roles/decide": [
        "`unverified (REASON)` delivery is still sent and is never tried again",
        "undoes a send recorded on the human's word",
        "`fleet outbox cards` for every ready draft at once",
        "`FYI ...` lines from WATCH, LISTEN or INBOX",
        "`fleet probe due --start` runs the hourly ones",
        "`ACCOUNT-ROUTE arrived <fleet>` closes it"],
    "roles/inbox": ["never run either yourself; the notices need nothing beyond the poll"],
    "roles/outbox": ["delivery-unclear draft on your own"],
    "rules/AGENTS.fleet.md": [
        "`$TMUX` wins over `TMUX_TMPDIR`",
        "`rm -rf` (or any recursive `rm`) a path built from a bare variable"],
}


class RuleTextKept(unittest.TestCase):
    def test_trimmed_texts_keep_each_rules_meaning(self):
        """Refs #527: in the .md every CLI but codex gets, and in the codex profile."""
        gone = []
        for name, phrases in KEPT.items():
            for path in ([name] if name.endswith(".md") else [name + ".md", name + ".codex.toml"]):
                text = (ROOT / path).read_text()
                gone += [(path, p) for p in phrases if p not in text]
        self.assertEqual(gone, [])


class RuleSetsAgree(unittest.TestCase):
    maxDiff = None

    def test_roles_found(self):
        for role in ("decide", "outbox", "inbox", "route", "worker"):
            self.assertIn(role, ROLES)

    def test_every_role_one_answer_per_command(self):
        drift = []
        for role in ROLES:
            for command in commands():
                found = verdicts(role, command)
                if len(set(found.values())) > 1:
                    drift.append((role, command, found))
        self.assertEqual(drift, [])

    def test_decide_runs_its_outbox_verbs_and_never_sends(self):
        """#503: DECIDE shows, approves, records and answers; OUTBOX sends. Every rule set says so, -h included."""
        for verb in ("status", "preview", "cards", "approve", "answer", "mark-sent", "mark-unsent"):  # mark-unsent: #619
            self.assertTrue(all(verdicts("decide", "fleet outbox %s d1 -h" % verb).values()), verb)
        self.assertFalse(any(verdicts("decide", "fleet outbox send d1 -h").values()))

    def test_decide_role_text_never_sends_and_stops_after_a_deny(self):
        """Q731: a Kiro DECIDE whose approve failed tried `fleet outbox send -h`. The role text (every CLI renders
        roles/decide.md; Codex carries its own copy) says DECIDE never runs it, and stops after a refusal."""
        for name in ("decide.md", "decide.codex.toml"):
            text = (ROOT / "roles" / name).read_text()
            self.assertIn("You never run `fleet outbox send` or `tafk outbox send`, not even with `-h`", text, name)
            self.assertIn("When a role rule or the kit refuses one of your commands, stop there", text, name)
            self.assertIn("Never read guard, profile or config files looking for another way", text, name)

    def test_inbox_reads_and_drafts_but_never_approves_stages_or_sends(self):
        for command in ("fleet inbox poll --json", "fleet outbox status", "fleet outbox add d1 --chat c"):
            self.assertTrue(all(verdicts("inbox", command).values()), command)
        for command in ("fleet outbox approve d1", "fleet outbox stage d1", "fleet outbox send d1", "whosaid drafts send d1",
                        "whosaid drafts stage d1"):
            self.assertFalse(any(verdicts("inbox", command).values()), command)

    def test_the_restore_plan_and_help_are_readable_and_nothing_else(self):
        """#1053: exactly these commands pass the Claude and OpenCode rules; anything added or wrapped is refused."""
        reads = ["restore -h", "restore --help", "restore --dry-run", "restore --dry-run --json"]
        for role in (r for r in ROLES if guard.decide(r, "Bash", "fleet restore")):
            for prefix in ("fleet", "tafk"):
                self.assertTrue(guard.decide(role, "Bash", prefix + " restore"), role)
                self.assertFalse(verdicts(role, prefix + " restore")["opencode"], role)
                for r in reads:
                    c = "%s %s" % (prefix, r)
                    self.assertIsNone(guard.decide(role, "Bash", c), (role, c))
                    self.assertTrue(verdicts(role, c)["opencode"], (role, c))
                    for bad in (c + " --drop-record", c + " --no-proof", c + "\n--drop-record", c + "\\\n --drop-record", c + " $X", c + " `x`",
                                c + "{,x}", c + "; %s restore" % prefix, c + " && %s restore" % prefix, "%s restore; %s" % (prefix, c),
                                "xargs " + c, "echo --drop-record | xargs " + c, "%s restore --drop-record --dry-run" % prefix,
                                c + "\n%s restore" % prefix):
                        self.assertIsNotNone(guard.decide(role, "Bash", bad), (role, bad))
                for c in ("%s prepare-restart --help" % prefix, "%s prepare-restart --dry-run" % prefix):
                    self.assertIsNone(guard.decide(role, "Bash", c), (role, c))
                    self.assertTrue(verdicts(role, c)["opencode"], (role, c))
                    self.assertIsNotNone(guard.decide(role, "Bash", c + " --cut X"), (role, c))
                    self.assertFalse(verdicts(role, c + " --cut X")["opencode"], (role, c))

    def test_a_drifted_table_is_caught(self):
        """Control: drop DECIDE's send deny from the ACP table and the comparison reports it."""
        with mock.patch.dict(perm.OUTBOX_VERBS, decide=()):
            found = verdicts("decide", "fleet outbox send d1 -h")
        self.assertEqual(found["acp"], True)
        self.assertGreater(len(set(found.values())), 1)


if __name__ == "__main__":
    unittest.main()

#!/usr/bin/env python3
"""Issue #737: every check of a lane name takes exactly the names `fleet launch` takes, because all of them use the one
rule in lib/fleet_names.py: a call's `source`, probe's --reply-to, the UI API's /lanes/NAME routes and its tell body,
and a codex OUTBOX's sandbox workspace. One table goes through the launcher's own check (cut from bin/fleet, run
in bash) and through each of them; the refused half (dots only, over 200, bad characters) keeps the test able to fail.
No tmux, no live fleet, no network. Run: python3 test/test_lane_name_rule.py
"""
import os
import re
import subprocess
import sys
import tempfile
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "lib"))
import fleet_mesh as mesh  # noqa: E402
import fleet_names  # noqa: E402
import fleet_outbox_sandbox as box  # noqa: E402
import fleet_probe as probe  # noqa: E402
import fleet_ui_api as api  # noqa: E402
import fleet_ui_input as ui_input  # noqa: E402

MARK = "name must match [A-Za-z0-9._-], 1 to 200 characters, not only dots: "
LANES = ["a", "lane-a", "l" * 40, "kit-outbox-drop-ask-for-a-lane-with-a-long-name-x1", "a" * 120, "b" * 200,
         ".dot-first", "-dash-first", "_under_first", "a..b", "..x", "x..", "Mixed.Case_9", "probe", "humans", "un-named"]
RESERVED = ["human", "HUMAN", "Human", "plain-shell", "Plain-Shell", "unnamed", "UNNAMED"]  # senders that are no lane (#1045)
NOT_LANES = [".", "..", "...", "c" * 201, "two words", "a/b", "tab\tin", "semi;colon", "dollar$", "naïve", "new\nline"]


def launcher_check():
    """The launcher's whole name check: from its fleet_names.py call to the "name must match" line."""
    with open(os.path.join(ROOT, "bin", "fleet"), encoding="utf-8") as f:
        lines = f.read().splitlines()
    first = [i for i, x in enumerate(lines) if 'lib/fleet_names.py" lane' in x]
    last = [i for i, x in enumerate(lines) if MARK.strip() in x]
    assert len(first) == len(last) == 1 and 0 <= last[0] - first[0] < 5, (first, last)
    return "\n".join(x.strip() for x in lines[first[0]:last[0] + 1])


def launcher_says(name):
    """None when the launcher's own name check takes the name, else what it says. Run with its ROOT and a die that exits 3."""
    script = 'ROOT=$1; die() { echo "$*" >&2; exit 3; }\ncheck() { local name=$1\n%s\n}\ncheck "$2"\necho TAKEN\n' % launcher_check()
    r = subprocess.run(["bash", "-c", script, "check", ROOT, name], capture_output=True, text=True, timeout=30)
    if r.returncode == 0 and r.stdout.strip() == "TAKEN" and not r.stderr:
        return None
    assert r.returncode == 3 and r.stderr, (name, r)
    return r.stderr


def launcher_takes(name):
    said = launcher_says(name)
    assert said is None or MARK + name in said, (name, said)
    return said is None


def source_takes(name):
    try:
        return mesh._clean_source(name) == name
    except ValueError as e:
        assert "`source` must be one word" in str(e), e
        return False


def reply_to_takes(name):
    """probe's --reply-to: a bad name is refused before the roster is read; a good one fails later, on the roster."""
    try:
        probe.reply_to_ok(name)
    except ValueError as e:
        return "bad --reply-to lane name" not in str(e)
    return True


def route_takes(name):
    """The UI API's /lanes/NAME/screen route matches the whole name, or the request matches no route."""
    for meth, rx, _feat, _mod, fn, _args in api._COMPILED:
        if fn == "screen":
            m = rx.match("/lanes/%s/screen" % name)
            return bool(m) and m.group(1) == name
    raise AssertionError("no screen route")


def tell_takes(name):
    try:
        ui_input.tell(None, name, "hi")
    except api.ApiError as e:
        return not (e.status == 400 and e.code == "bad_body")
    except Exception:  # past the name check, on the missing ctx
        return True
    return True


def workspace_takes(state, name):
    try:
        return os.path.basename(box.make_workspace(state, name, create=False)) == name
    except SystemExit:
        return False


class LaneNameRule(unittest.TestCase):
    def setUp(self):
        self.state = tempfile.mkdtemp()
        self.saved = os.environ.get("FLEET_STATE")
        os.environ["FLEET_STATE"] = self.state  # reply_to_ok reads this (empty) roster, never the host's

    def tearDown(self):
        if self.saved is None:
            os.environ.pop("FLEET_STATE", None)
        else:
            os.environ["FLEET_STATE"] = self.saved

    def test_every_check_agrees_with_the_launcher_on_every_name(self):
        checks = {"launcher": launcher_takes, "_clean_source": source_takes, "--reply-to": reply_to_takes,
                  "ui route": route_takes, "ui tell": tell_takes,
                  "outbox workspace": lambda n: workspace_takes(self.state, n)}
        for name in LANES + NOT_LANES:
            want = name in LANES
            for label, takes in checks.items():
                if label == "ui route" and "\n" in name:
                    continue  # a URL path never carries a raw newline
                with self.subTest(name=name, check=label):
                    self.assertEqual(takes(name), want)

    def test_only_the_launcher_refuses_a_reserved_name(self):
        """The launcher is where a lane gets its name, so it alone refuses one. The others must take it: a call's
        `source` is `human` when the human's own shell opens it, and the rest look a lane up (or only mention it), so
        a lane named before #1045 can still be read, answered and cleaned up. None of them makes a lane, and
        --reply-to still wants a worker on the roster."""
        for name in RESERVED:
            with self.subTest(name=name, check="launcher"):
                said = launcher_says(name)
                self.assertIsNotNone(said)
                self.assertIn("lane name %s is reserved" % name, said)
                self.assertNotIn(MARK, said)
            for label, takes in (("_clean_source", source_takes), ("--reply-to", reply_to_takes), ("ui route", route_takes),
                                 ("ui tell", tell_takes), ("outbox workspace", lambda n: workspace_takes(self.state, n))):
                with self.subTest(name=name, check=label):
                    self.assertTrue(takes(name))
            with self.subTest(name=name, check="--reply-to with no such lane"), \
                    self.assertRaisesRegex(ValueError, "not ROUTE or a worker lane on the roster"):
                probe.reply_to_ok(name)

    def test_the_launcher_refuses_an_empty_name(self):
        self.assertFalse(launcher_takes(""))

    def test_a_relayed_sender_keeps_its_fleet_suffix(self):
        for ok in ("lane-a@peer-fleet", ("x" * 60) + "@f1"):
            self.assertEqual(mesh._clean_source(ok), ok)
        for bad in ("a@b@c", "lane@Upper", "lane@", "@fleet", "lane@" + "f" * 33, "..@fleet"):
            with self.subTest(bad=bad):
                self.assertFalse(source_takes(bad))

    def test_an_empty_source_is_the_asker(self):
        self.assertIsNone(mesh._clean_source(None))
        self.assertIsNone(mesh._clean_source(""))

    def test_a_route_with_a_dot_lane_never_reaches_a_handler(self):
        for name in (".", ".."):
            status, out, _ = api.dispatch("GET", "/lanes/%s/screen" % name, {}, None, ctx=object())
            self.assertEqual(status, 404, out)

    def test_there_is_one_rule(self):
        # every check imports fleet_names; no capped copy of the class is left in any of them
        check = launcher_check()
        self.assertEqual(check.count('lib/fleet_names.py" lane "$name"'), 1)
        for own in ("grep", "case ", "=~"):  # the launcher asks fleet_names.py and keeps no pattern of its own
            self.assertNotIn(own, check)
        self.assertEqual({x.lower() for x in RESERVED}, set(fleet_names.RESERVED))
        self.assertEqual(set(mesh.RESERVED_SENDERS), set(fleet_names.RESERVED))
        for f in ("fleet_mesh.py", "fleet_probe.py", "fleet_ui_api.py", "fleet_ui_input.py", "fleet_outbox_sandbox.py"):
            with open(os.path.join(ROOT, "lib", f), encoding="utf-8") as fh:
                src = fh.read()
            with self.subTest(file=f):
                self.assertIn("fleet_names", src)
                self.assertIsNone(re.search(r"\[A-Za-z0-9\]\[A-Za-z0-9\._@?-\]\{0,(39|63)\}", src))
        self.assertEqual(fleet_names.MAX_LANE, 200)


if __name__ == "__main__":
    unittest.main()

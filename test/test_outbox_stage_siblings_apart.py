#!/usr/bin/env python3
"""Issue #848: `fleet outbox stage` on a whosaid draft whose exact thread has another open draft. The outbox keeps such
drafts apart (#628: each is approved and sent on its own), but whosaid's `drafts stage` refuses while any other draft to
that chat is open ("other open draft(s) to ... fold them into one"), which blocked an approved send. whosaid 1.74.0
added `drafts stage --siblings-apart` (sblattj/whosaid#303): the open siblings don't refuse, and one that is staged (it
holds the compose box) still does. The kit passes it to whosaid's `drafts stage` when the installed whosaid has it, and
never to an older one, which would refuse the unknown flag.

A stub `whosaid` (the only one on PATH) answers --version from $FIXTURE/version and logs every other call. Its
`drafts stage ID` models whosaid with an open sibling: it refuses unless --siblings-apart is passed, and a version
before 1.74.0 refuses that flag the way argparse does (exit 2). No tmux, no Teams. OUTBOX_TEST_FLEET runs an older
tree for the red run."""
import json
import os
from pathlib import Path
import sys
import unittest

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import outbox_living_base as base  # noqa: E402
from outbox_living_base import LivingBase  # noqa: E402

if os.environ.get("OUTBOX_TEST_FLEET"):
    base.FLEET = os.environ["OUTBOX_TEST_FLEET"]

THREAD = "19:0a1b2c3d4e5f60718293a4b5c6d7e8f9@thread.v2"

WHOSAID = r'''
import json, os, sys
from pathlib import Path
fx = Path(os.environ["FIXTURE"])
ver = (fx / "version").read_text().strip() if (fx / "version").exists() else "1.74.0"
args = sys.argv[1:]
if args == ["--version"]:
    print("whosaid " + ver)
    sys.exit(0)
with (fx / "whosaid-calls").open("a") as f:
    f.write(json.dumps(args) + "\n")
if args[:2] != ["drafts", "stage"]:
    sys.exit(2)
mid, flags = args[2], args[3:]
if "--siblings-apart" in flags and tuple(int(x) for x in ver.split(".")) < (1, 74, 0):
    print("usage: whosaid drafts stage ...\nwhosaid: error: unrecognized arguments: --siblings-apart", file=sys.stderr)
    sys.exit(2)
if "--siblings-apart" not in flags:
    print("%s: other open draft(s) to Test Person: w2. Teams has one compose box per chat, so fold them into one"
          % mid, file=sys.stderr)
    sys.exit(1)
print("%s: staged in Test Person. {\"sent\": false}" % mid)
'''


class SiblingsApart(LivingBase):
    def setUp(self):
        super().setUp()
        stub = self.root / "stub"
        stub.mkdir()
        (stub / "whosaid").write_text("#!%s\n%s" % (sys.executable, WHOSAID))
        (stub / "whosaid").chmod(0o755)
        self.env.update(PATH="%s:%s" % (stub, self.env["PATH"]))
        self.whosaid({"id": "w1", "state": "verified", "to": "Test Person", "thread_id": THREAD},
                     {"id": "w2", "state": "verified", "to": "Test Person", "thread_id": THREAD})
        cfg = json.loads(self.config.read_text())
        cfg["adapter"]["stage"] = ["whosaid", "drafts", "stage", "{id}"]
        self.config.write_text(json.dumps(cfg))

    def calls(self):
        p = self.root / "whosaid-calls"
        return [json.loads(x) for x in p.read_text().splitlines()] if p.exists() else []

    def test_both_drafts_share_the_exact_thread_and_stay_apart(self):
        self.assertEqual((self.row("w1")["threadId"], self.row("w2")["threadId"]), (THREAD, THREAD))
        self.assertEqual((self.row("w1")["state"], self.row("w2")["state"]), ("verified", "verified"))

    def test_stage_passes_siblings_apart_and_stages_with_a_sibling_open(self):
        out = self.fleet("stage", "w1", rc=None)
        self.assertNotIn("fold them into one", out)
        self.assertEqual(self.row("w1")["state"], "staged", out)
        self.assertEqual(self.row("w2")["state"], "verified")
        stages = [c for c in self.calls() if c[:2] == ["drafts", "stage"]]
        self.assertEqual(len(stages), 1, stages)
        self.assertEqual(stages[0][2], "w1")
        self.assertIn("--siblings-apart", stages[0])

    def test_replace_keeps_siblings_apart(self):
        self.fleet("stage", "w1")
        self.fleet("stage", "w1", "--replace")
        last = [c for c in self.calls() if c[:2] == ["drafts", "stage"]][-1]
        self.assertIn("--replace", last)
        self.assertIn("--siblings-apart", last)

    def test_an_older_whosaid_never_gets_the_flag(self):
        (self.root / "version").write_text("1.73.0")
        out = self.fleet("stage", "w1", rc=1)
        stages = [c for c in self.calls() if c[:2] == ["drafts", "stage"]]
        self.assertEqual(len(stages), 1, stages)
        self.assertNotIn("--siblings-apart", stages[0])
        self.assertNotIn("unrecognized arguments", out)
        self.assertIn("fold them into one", out)  # 1.73.0 still refuses: upgrade whosaid
        self.assertEqual(self.row("w1")["state"], "verified")

    def test_a_stage_file_stage_never_gets_the_flag(self):
        sys.path.insert(0, str(HERE.parent / "lib"))  # stage-file has no rival check (#303)
        import fleet_outbox_surface as surface
        argv = ["whosaid", "drafts", "stage-file", "{stage_file}"]
        self.assertEqual(surface.with_siblings_apart(argv), argv)


if __name__ == "__main__":
    unittest.main()

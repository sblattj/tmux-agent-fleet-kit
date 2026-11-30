"""Tests for issue #86 part 2: WATCH asks DECIDE for a probe when a live call names a PR, ticket, build or repo.

lib/fleet_probe_hear.py (fleet probe hear), its hook in lib/fleet_listen.py, and the PROBE-ASK line in
lib/fleet_decisions.py intake. Stdlib unittest, temp FLEET_STATE, invented fixture text only.

Run: python3 -m unittest test.test_probe_hear   (from the repo root)
"""
import importlib.util
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
LIB = os.path.join(ROOT, "lib")
FLEET = os.path.join(ROOT, "bin", "fleet")
FX = os.path.join(ROOT, "test", "fixtures", "listen", "probe-call.jsonl")
sys.path.insert(0, LIB)

ALIASES = {"WID": "acme/datepicker", "widget": "acme/widget", "gadget": "acme/gadget", "default": "acme/docs"}


def load(name):
    spec = importlib.util.spec_from_file_location(name, os.path.join(LIB, name + ".py"))
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m


def read_jsonl(path):
    if not os.path.exists(path):
        return []
    with open(path) as f:
        return [json.loads(ln) for ln in f if ln.strip()]


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="probehear-")
        self.state = os.path.join(self.tmp, "state")
        os.makedirs(self.state)
        self.env = {"FLEET_STATE": self.state, "FLEET_NAME": "WATCH", "FLEET_DECIDE": "DECISIONS",
                    "FLEET_ROUTE": "ORCHESTRATOR", "FLEET_TMUX_SOCKET": "probehear-none", "FLEET_ROLE": ""}
        self._saved = {k: os.environ.get(k) for k in self.env}
        os.environ.update(self.env)

    def tearDown(self):
        for k, v in self._saved.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        shutil.rmtree(self.tmp, ignore_errors=True)

    def write_cfg(self, probe):
        p = os.path.join(self.tmp, "listener.json")
        with open(p, "w") as f:
            json.dump({"probe": probe}, f)
        return p

    def hear_cli(self, probe, path=FX, extra=()):
        with open(path) as f:
            data = f.read()
        e = dict(os.environ)
        e["FLEET_ROLE"] = "watch"
        return subprocess.run([FLEET, "probe", "hear", "--config", self.write_cfg(probe), "--plain"] + list(extra),
                              input=data, capture_output=True, text=True, timeout=60, env=e)

    def desk_asks(self):
        return [m["text"] for m in read_jsonl(os.path.join(self.state, "inbox", "DECISIONS.jsonl"))
                if m["text"].startswith("PROBE-ASK")]


class HearCliTest(Base):
    """The acceptance case: a fixture call through `fleet probe hear` gives exactly these asks at DECIDE."""

    def test_fixture_call_sends_one_ask_per_target_per_call(self):
        r = self.hear_cli({"aliases": ALIASES, "minGapSec": 0})
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(self.desk_asks(), [
            'PROBE-ASK acme/widget "the flaky test is in https://github.com/acme/widget/pull/12 and it failed again" '
            '(Bob_Example, 09:01:10)',
            'PROBE-ASK acme/datepicker "WID-42 is the ticket for the date picker" (Bob_Example, 09:02:30)',
            'PROBE-ASK acme/docs "build 3401 on the docs site went red after lunch" (Bob_Example, 09:03:50)',
            'PROBE-ASK acme/gadget "the widget repo needs a look and so does the gadget one" (Bob_Example, 09:05:00)',
            'PROBE-ASK acme/widget "back to acme/widget#12, it is still flaky" (Carol_Example, 14:00:01)',
        ])
        self.assertIn("DONE 5 probe asks", r.stdout)

    def test_not_probed(self):
        r = self.hear_cli({"aliases": ALIASES, "minGapSec": 0})
        sent = "\n".join(self.desk_asks())
        for absent in ("ZZZ", "secretrepo", "FAKE0123", "gizmo", "decided"):  # unmapped ticket, secret, for_me, decision
            self.assertNotIn(absent, sent, absent)
        self.assertEqual(r.returncode, 0)

    def test_bare_number_without_default_is_not_probed(self):
        al = dict(ALIASES)
        al.pop("default")
        self.hear_cli({"aliases": al, "minGapSec": 0})
        self.assertNotIn("build 3401", "\n".join(self.desk_asks()))
        self.assertEqual(len(self.desk_asks()), 4)

    def test_rate_cap_per_call(self):
        r = self.hear_cli({"aliases": ALIASES, "minGapSec": 0, "maxPerCall": 2})
        asks = self.desk_asks()
        self.assertEqual([a.split()[1] for a in asks], ["acme/widget", "acme/datepicker", "acme/widget"])
        self.assertIn("NOTE probe ask for acme/docs not sent (the cap of 2 probe asks this call)", r.stdout)
        self.assertIn("NOTE probe ask for acme/gadget not sent (the cap of 2 probe asks this call)", r.stdout)

    def test_disabled_sends_nothing(self):
        r = self.hear_cli({"aliases": ALIASES, "enabled": False})
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(self.desk_asks(), [])

    def test_read_only_writes_only_the_desk_inbox(self):
        before = set()
        for d, _, fs in os.walk(self.state):
            before.update(os.path.relpath(os.path.join(d, f), self.state) for f in fs)
        self.hear_cli({"aliases": ALIASES, "minGapSec": 0})
        after = set()
        for d, _, fs in os.walk(self.state):
            after.update(os.path.relpath(os.path.join(d, f), self.state) for f in fs)
        new = sorted(after - before)
        self.assertIn(os.path.join("inbox", "DECISIONS.jsonl"), new)
        for p in new:  # mesh delivery bookkeeping only: no probes.jsonl, no decisions, nothing outside the mesh
            self.assertNotIn("probes", p)
            self.assertNotIn("decisions.jsonl", p)


class FilterUnitTest(Base):
    def setUp(self):
        super().setUp()
        self.H = load("fleet_probe_hear")
        self.t = [1000.0]
        self.sent, self.notes = [], []

    def pa(self, **cfg):
        c = {"aliases": ALIASES}
        c.update(cfg)
        return self.H.ProbeAsks(c, self.sent.append, self.notes.append, now=lambda: self.t[0])

    def test_dedup_same_target_many_mentions(self):
        p = self.pa(minGapSec=0)
        for line in ("see acme/widget#1", "and acme/widget#2", "https://github.com/acme/widget/issues/3",
                     "the widget thing"):
            p.hear(line, "A", "10:00:00")
        self.assertEqual(len(self.sent), 1)
        p.hear("acme/widget#1 again", "A", "10:00:00", call_id="next-call")
        self.assertEqual(len(self.sent), 2, "a new call asks again")

    def test_gap_between_asks(self):
        p = self.pa(minGapSec=60)
        p.hear("look at acme/one#1", "A", "10:00:00")
        self.t[0] += 10
        p.hear("and acme/two#2", "A", "10:00:10")
        self.assertEqual([s.split()[1] for s in self.sent], ["acme/one"])
        self.assertEqual(self.notes, ["probe ask for acme/two not sent (the 60s gap between probe asks)"])
        self.t[0] += 5
        p.hear("acme/two#2 still", "A", "10:00:15")
        self.assertEqual(len(self.notes), 1, "a dropped target is noted once")
        self.t[0] += 60
        p.hear("acme/three#3", "A", "10:01:15")
        self.assertEqual([s.split()[1] for s in self.sent], ["acme/one", "acme/three"],
                         "the dropped target was not queued and sent later")

    def test_mentions_shapes(self):
        m = self.H.mentions
        self.assertEqual(m("https://github.com/acme/widget.git and https://github.com/acme/gadget/actions/runs/9.", {}),
                         ["acme/widget", "acme/gadget"])
        self.assertEqual(m("and/or the 9/11 thing, see docs/readme#intro", {}), [])
        self.assertEqual(m("PR 12 is up", {"default": "acme/docs"}), ["acme/docs"])
        self.assertEqual(m("PR 12 is up", {}), [])
        self.assertEqual(m("widgets are cool", {"widget": "acme/widget"}), [])
        self.assertEqual(m("bad alias", {"bad": "not a repo"}), [])

    def test_quote_is_one_line_without_double_quotes(self):
        self.assertEqual(self.H.ask_line("acme/w", 'he said "ship  it"\nnow', "A", ""),
                         'PROBE-ASK acme/w "he said \'ship it\' now" (A, ?)')


class ListenTest(Base):
    """`fleet listen` (the WATCH UI) runs the same filter on its routable lines."""

    def test_listener_sends_probe_asks(self):
        L = load("fleet_listen")
        cfg = L.load_config({"probe": {"aliases": ALIASES, "minGapSec": 0}, "batchSec": 0})
        lis = L.Listener(cfg)
        with open(FX) as f:
            for raw in f:
                d = json.loads(raw)
                if d.get("event") != "utterance":
                    continue
                lis.feed(L.parse_utterance(raw))
        lis.flush()
        self.assertEqual([a.split()[1] for a in self.desk_asks()],
                         ["acme/widget", "acme/datepicker", "acme/docs", "acme/gadget"])
        self.assertEqual(len(lis.probe_asks), 4)

    def test_listener_cap_note(self):
        L = load("fleet_listen")
        lis = L.Listener(L.load_config({"probe": {"aliases": ALIASES, "minGapSec": 0, "maxPerCall": 1}, "batchSec": 0}))
        for text in ("acme/widget#12 failed", "and acme/gadget#3 too"):
            lis.feed(L.parse_utterance(json.dumps({"clock": "09:00:01", "speaker": "A", "text": text})))
        lis.flush()
        self.assertEqual([a.split()[1] for a in self.desk_asks()], ["acme/widget"])
        self.assertIn("probe ask for acme/gadget not sent (the cap of 1 probe asks this call)", json.dumps(lis.lines))

    def test_listener_probe_off(self):
        L = load("fleet_listen")
        lis = L.Listener(L.load_config({"probe": {"enabled": False}, "batchSec": 0}))
        lis.feed(L.parse_utterance('{"clock": "09:00:01", "speaker": "A", "text": "acme/widget#12 failed"}'))
        lis.flush()
        self.assertEqual(self.desk_asks(), [])


class IntakeTest(Base):
    """DECIDE: `fleet decisions intake` turns a PROBE-ASK into a queued read-only probe; ROUTE gets PROBE-REQUEST."""

    def intake(self, text):
        e = dict(os.environ)
        e["FLEET_ROLE"] = "decide"
        return subprocess.run([FLEET, "decisions", "intake", text], capture_output=True, text=True, timeout=60, env=e)

    def test_probe_ask_starts_a_probe(self):
        line = 'PROBE-ASK acme/widget "the flaky test is in acme/widget#12" (Bob_Example, 09:01:10)'
        r = self.intake(line)
        self.assertEqual(r.returncode, 0, r.stderr)
        out = json.loads(r.stdout)
        self.assertEqual(out["probes"][0]["target"], "acme/widget")
        rows = read_jsonl(os.path.join(self.state, "decide", "probes.jsonl"))
        self.assertEqual(len(rows), 1)
        self.assertEqual((rows[0]["target"], rows[0]["status"]), ("acme/widget", "queued"))
        self.assertIn('heard on the call (Bob_Example, 09:01:10): "the flaky test is in acme/widget#12"', rows[0]["what"])
        route = "\n".join(m["text"] for m in read_jsonl(os.path.join(self.state, "inbox", "ORCHESTRATOR.jsonl")))
        self.assertIn("PROBE-REQUEST %s acme/widget" % rows[0]["id"], route)
        # busy: a second ask for the same target while the first runs starts nothing new
        r = self.intake(line)
        self.assertEqual(len(read_jsonl(os.path.join(self.state, "decide", "probes.jsonl"))), 1)
        self.assertIn("BUSY", json.loads(r.stdout)["probes"][0]["result"])

    def test_nuked_target_is_not_probed(self):
        e = dict(os.environ)
        e["FLEET_ROLE"] = "decide"
        subprocess.run([FLEET, "probe", "nuke", "acme/widget"], capture_output=True, text=True, timeout=60, env=e)
        r = self.intake('PROBE-ASK acme/widget "acme/widget#12 again" (A, 09:00:00)')
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("NUKED", json.loads(r.stdout)["probes"][0]["result"])
        self.assertEqual(read_jsonl(os.path.join(self.state, "decide", "probes.jsonl")), [])

    def test_bad_target_is_skipped(self):
        r = self.intake('PROBE-ASK not-a-repo "x" (A, 09:00:00)')
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(json.loads(r.stdout)["probes"], [])
        self.assertTrue(any("not-a-repo" in s for s in json.loads(r.stdout)["skipped"]))


if __name__ == "__main__":
    unittest.main()

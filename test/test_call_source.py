"""Q385: every call carries where it came from, shown as a short `from <source>` tag in `ll`, the TUI, the page and
/api/v1/calls. A call opened by a probe reads `from probe`, one opened by LISTEN's heard asks reads `from listen`; a
row written before the field (no `source`) renders exactly as before.

The two calls are opened through the real code paths (fleet_probe.start/report and a fleet_listen replay), not by
hand-written rows. Temp FLEET_STATE, no live fleet. Run: python3 -m unittest test/test_call_source.py
"""
import importlib.util
import io
import json
import os
import re
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


TP = _load("test_probe_for_source", os.path.join(ROOT, "test", "test_probe.py"))
L = _load("fleet_listen_for_source", os.path.join(ROOT, "lib", "fleet_listen.py"))
mesh, D = TP.mesh, TP.D
import fleet_calls_table  # noqa: E402  (lib/ is on sys.path through test_probe)
import fleet_ui_calls  # noqa: E402

PAGE = os.path.join(ROOT, "lib", "decisions-ui.html")
OLD_Q = "Rename the widget lane before the release?"


class TestCallSource(TP.Base):
    def setUp(self):
        super().setUp()
        # an old row from before the field: no `source` at all
        with open(os.path.join(self.state, "decisions.jsonl"), "a") as f:
            f.write(json.dumps({"id": "Q1", "at": "2026-11-30T10:00:00Z", "from": "lane-old", "status": "open",
                                "question": OLD_Q, "options": [{"letter": "a", "text": "rename it"}],
                                "answer": None, "answeredAt": None}) + "\n")
        _, r = self.probe(found=True)
        self.probe_id = r["callId"]
        saved = os.environ.get("FLEET_NAME")
        os.environ["FLEET_NAME"] = "LISTEN"
        try:
            cfg = L.load_config({"me": "Human_Example", "speakerAliases": {"SPEAKER_00": "Bob_Example"},
                                 "batchSec": 0})
            lis = L.Listener(cfg)
            with open(os.path.join(ROOT, "test", "fixtures", "listen", "call.jsonl")) as f:
                for raw in f:
                    u = L.parse_utterance(raw, cfg["speakerAliases"])
                    if u:
                        lis.feed(u)
            lis.flush()
        finally:
            if saved is None:
                os.environ.pop("FLEET_NAME", None)
            else:
                os.environ["FLEET_NAME"] = saved
        # the listener's own name is WATCH or LISTEN depending on the desk split; its heard asks read "Heard on the call"
        listen = [d for d in mesh.decisions() if d.get("question", "").startswith("Heard on the call:")]
        self.assertEqual(len(listen), 1, mesh.decisions())
        self.listen_id = listen[0]["id"]

    def rows(self):
        return {d["id"]: d for d in mesh.decisions()}

    def test_rows_store_the_source(self):
        rows = self.rows()
        self.assertEqual(rows[self.probe_id]["source"], "probe")
        self.assertEqual(rows[self.listen_id]["source"], "listen")
        self.assertNotIn("source", rows["Q1"])

    def test_desk_delivery_names_the_source(self):
        texts = [m.get("text", "") for m in mesh._parse_lines(os.path.join(self.state, "inbox",
                                                                          mesh.desk_name() + ".jsonl"))]
        self.assertTrue([t for t in texts if t.startswith("[decision %s from " % self.probe_id)
                         and "(from probe)]" in t], texts)

    def ll_block(self, out, cid):
        lines = out.splitlines()
        start = [i for i, ln in enumerate(lines) if ln.startswith(cid + " ")][0]
        end = next((i for i in range(start + 1, len(lines)) if not lines[i].strip()), len(lines))
        return lines[start:end]

    def asker_cell(self, out, cid):
        """What follows `by ` in a call's header: the asker, then its source tag (issue #283 block layout)."""
        head = []
        for ln in self.ll_block(out, cid):
            head.append(ln.strip())
            if "by " in ln:
                break
        joined = "  ".join(head)
        return joined[joined.index("by ") + 3:].strip()

    def test_ll(self):
        entries, _ = fleet_calls_table.calls()
        for width in (120, 80):
            out = fleet_calls_table.render(entries, width)
            self.assertIn("from probe", self.asker_cell(out, self.probe_id), out)
            self.assertIn("from listen", self.asker_cell(out, self.listen_id), out)
            self.assertEqual(self.asker_cell(out, "Q1"), "lane-old", out)  # old row: nothing new
            self.assertNotIn("None", out)
            self.assertTrue(all(len(ln) <= width for ln in out.splitlines()), out)
        by = {e["id"]: e for e in entries}
        self.assertEqual(by[self.probe_id]["sourceTag"], "from probe")
        self.assertEqual(by["Q1"]["sourceTag"], "")

    def test_tui(self):
        cards = {c["id"]: c for c in D.open_cards()[0]}
        t = D.Tui(io.StringIO())
        self.assertIn("[from probe]", t.render_card(cards[self.probe_id], False)[1])  # 0 is its label (#1052)
        self.assertIn("[from listen]", t.render_card(cards[self.listen_id], False)[1])
        old = t.render_card(cards["Q1"], False)[1]
        self.assertEqual(old.split()[:3], ["Q1", "from", "lane-old"], old)
        self.assertNotIn("[", old)
        self.assertNotIn("None", old)

    def test_page(self):
        snap = D.snapshot()
        tags = {c["id"]: c["sourceTag"] for c in snap["open"]}
        self.assertEqual(tags[self.probe_id], "from probe")
        self.assertEqual(tags[self.listen_id], "from listen")
        self.assertEqual(tags["Q1"], "")
        with open(PAGE) as f:
            page = f.read()
        # the page prints the server's own text with textContent, and only when there is one
        self.assertIn('return c.sourceTag ? el("span", { class: "badge b-from", text: c.sourceTag }) : null;', page)
        top = [ln for ln in page.splitlines() if 'el("span", { text: "from " + c.from })' in ln]
        self.assertTrue(top and "fromBadge(c)" in top[0], top)

    def test_api_v1_card(self):
        rows = self.rows()
        self.assertEqual(fleet_ui_calls._card(rows[self.probe_id])["sourceTag"], "from probe")
        self.assertEqual(fleet_ui_calls._card(rows[self.listen_id])["sourceTag"], "from listen")
        self.assertIsNone(fleet_ui_calls._card(rows["Q1"])["sourceTag"])

    def test_source_equal_to_the_asker_is_not_repeated_and_junk_is_refused(self):
        res = mesh.t_decision_open({"from": "lane-a", "question": "Ship the docs fix alone?"})
        cid = re.match(r"opened (Q\d+)", res).group(1)
        row = self.rows()[cid]
        self.assertEqual(row["source"], "lane-a")  # left out: the asker
        self.assertEqual(mesh.source_tag(row), "")
        with self.assertRaises(ValueError):
            mesh.t_decision_open({"from": "lane-a", "question": "x?", "source": "two words"})


if __name__ == "__main__":
    unittest.main()

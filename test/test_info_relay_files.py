"""Q1272: the info pane shows relay file transfers, incoming and outgoing, in the simple and the dev view: per transfer
the file name, size, chunks got/total and percent, rate, ETA, peer, and done / failed / sha-verified state.

Synthetic relay state under a temp FLEET_STATE, laid out as lib/fleet_relay_file.py leaves it on disk:
  in progress   relay/incoming/<fleet>/<xfer>/meta.json plus chunk files c/<i> (mtimes set by the test)
  finished      no transfer dir, a delivered row in incoming/<fleet>/done.jsonl, the drop dir's index.jsonl line
  failed        a refused row in done.jsonl only (the receiver keeps no name or size)
  outgoing      relay/sending/<xfer>/meta.json (the payload is not read)
plus what must not show: a private lane's transfer, a finished row past the age-out, a damaged meta.json (which must
survive the read: the pane writes nothing under the relay's state), and a second relay's transfer that must show
with its relay's label.

In process, on a hand-made model, through V.info() then UI.screen(): no tmux, no pty, no network, no home read.

Run: python3 -m unittest test/test_info_relay_files.py
"""
import hashlib
import json
import os
import re
import shutil
import sys
import tempfile
import time
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
LIB = os.path.join(ROOT, "lib")
TEST = os.path.join(ROOT, "test")
for p in (LIB, TEST):
    if p not in sys.path:
        sys.path.insert(0, p)

SAVED = ("HOME", "FLEET_STATE", "FLEET_CONFIG_DIR", "CODEX_HOME", "FLEET_INFO_PIECES_OFF", "FLEET_ROLES_FILE",
         "NO_COLOR", "FLEET_INFO_COST_CMD", "FLEET_ROLE", "FLEET_INFO_ACH", "FLEET_RELAY_DROP", "FLEET_RELAY_CONFIG",
         "XDG_STATE_HOME")
SIBLINGS = ("fleet_signin_view", "fleet_lane_decisions")
CHUNK = 32768
ANSI = re.compile(r"\x1b\[[0-9;]*m")


def iso(t):
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(t))


def xid(word):
    return hashlib.md5(word.encode()).hexdigest()


def write(path, obj):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w") as f:
        f.write(obj if isinstance(obj, str) else json.dumps(obj))


def manifest(name, size, files=None):
    files = files or [{"name": name, "size": size, "sha256": "0" * 64}]
    return {"files": files, "size": size, "sha256": "1" * 64, "chunk": CHUNK, "chunks": max(1, -(-size // CHUNK)),
            "report": 256}


def tree(root):
    """Every path under root with its bytes and mtime: what a read-only reader must leave as it was."""
    out = {}
    for d, _, files in os.walk(root):
        out[d] = None
        for f in files:
            p = os.path.join(d, f)
            with open(p, "rb") as fh:
                out[p] = (fh.read(), os.stat(p).st_mtime)
    return out


class RelayFiles(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix="fleet-info-relay-files-")
        self.addCleanup(shutil.rmtree, self.dir, True)
        old = {k: os.environ.get(k) for k in SAVED}
        oldmods = {k: sys.modules.get(k, "unset") for k in SIBLINGS}

        def restore():
            for k, v in old.items():
                if v is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = v
            for k, v in oldmods.items():
                if v == "unset":
                    sys.modules.pop(k, None)
                else:
                    sys.modules[k] = v
        self.addCleanup(restore)
        for k in SAVED:
            os.environ.pop(k, None)
        self.state = os.path.join(self.dir, "state")
        os.makedirs(self.state)
        os.environ.update({"HOME": self.dir, "FLEET_STATE": self.state,
                           "FLEET_CONFIG_DIR": os.path.join(self.dir, "config"),
                           "CODEX_HOME": os.path.join(self.dir, "codex"), "FLEET_INFO_COST_CMD": "",
                           "FLEET_INFO_ACH": ""})
        for k in SIBLINGS:
            sys.modules[k] = None
        import fleet_burn_pane as bp
        import fleet_info_pieces as pieces
        import fleet_info_views as V
        self.bp, self.pieces, self.V, self.g = bp, pieces, V, bp.ASCII
        self.now = time.time()
        self.ui = V.UI(self.g)
        self.ui.run = lambda args: "ran " + " ".join(args)

    # ---- fixtures

    def relay(self, label=""):
        return os.path.join(self.state, "relays", label, "relay") if label else os.path.join(self.state, "relay")

    def in_progress(self, fleet="peer-a", label="", name="build-artifact.tar", chunks=100, got=40, lane="ROUTE"):
        x = xid("in-%s-%s" % (fleet, name))
        d = os.path.join(self.relay(label), "incoming", fleet, x)
        size = chunks * CHUNK - 1000
        write(os.path.join(d, "meta.json"), {"xfer": x, "from_lane": "DECIDE", "to_lane": lane,
                                             "manifest": manifest(name, size), "progress": self.now - 2,
                                             "nacked": 0, "got": got})
        os.makedirs(os.path.join(d, "c"))
        for i in range(got):  # one chunk every 2 s, the last one 2 s ago
            p = os.path.join(d, "c", str(i))
            write(p, "x")
            t = self.now - 2 - 2 * (got - 1 - i)
            os.utime(p, (t, t))
        return x, size

    def finished(self, fleet="peer-a", name="report-final.pdf", size=12345, ago=300):
        x = xid("done-" + name)
        base = os.path.join(self.relay(), "incoming", fleet)
        with open(os.path.join(base, "done.jsonl") if os.path.isdir(base) else self._mk(base, "done.jsonl"), "a") as f:
            f.write(json.dumps({"xfer": x, "status": "delivered", "detail": "1 files, %d bytes, sha256 abcdef0123456789"
                                % size, "at": iso(self.now - ago)}) + "\n")
        idx = os.path.join(self.relay(), "files", "index.jsonl")
        os.makedirs(os.path.dirname(idx), exist_ok=True)
        with open(idx, "a") as f:
            f.write(json.dumps({"xfer": x, "files": [{"name": name, "size": size, "sha256": "2" * 64}], "size": size,
                                "sha256": "2" * 64, "from": "DECIDE@" + fleet, "from_lane": "DECIDE",
                                "to_lane": "ROUTE", "path": os.path.join(os.path.dirname(idx), fleet, x),
                                "at": iso(self.now - ago)}) + "\n")
        return x

    def _mk(self, base, name):
        os.makedirs(base, exist_ok=True)
        return os.path.join(base, name)

    def refused(self, fleet="peer-a", detail="too big for this fleet", ago=120):
        x = xid("refused-" + detail)
        with open(self._mk(os.path.join(self.relay(), "incoming", fleet), "done.jsonl"), "a") as f:
            f.write(json.dumps({"xfer": x, "status": "refused", "detail": detail, "at": iso(self.now - ago)}) + "\n")
        return x

    def outgoing(self, to="peer-b", name="dataset.csv", chunks=200, got=50, pushed=80, state="sending", **extra):
        x = xid("out-%s-%s-%s" % (to, name, state))
        meta = {"xfer": x, "to": to, "to_lane": "ROUTE", "from_lane": "ROUTE", "manifest": manifest(name, chunks * CHUNK),
                "state": state, "manifest_sent": True, "next": pushed, "pending": [], "got": got, "rounds": 0,
                "created": self.now - 100, "last": self.now - 1, "wires": []}
        meta.update(extra)
        write(os.path.join(self.relay(), "sending", x, "meta.json"), meta)
        return x

    def noise(self):
        """What must not show: a private lane, an aged-out finished row, a damaged meta.json."""
        self.in_progress(name="live-transcript.jsonl", lane="LIVE-INTAKE", chunks=4, got=1)
        self.finished(name="old-drop.zip", ago=7200)
        bad = os.path.join(self.relay(), "incoming", "peer-a", xid("damaged"), "meta.json")
        write(bad, "{not json")
        return bad

    # ---- drawing

    def model(self):
        from test_info_one_glance import model
        m = model(self.pieces, self.now)
        self.V.info(m, self.now)
        return m

    def draw(self, mode, width=140, rows=70):
        m = self.model()
        st = self.ui.new_state()
        st["mode"] = mode
        lines = self.ui.screen(m, width, rows, self.g, st)
        self.assertEqual(len(lines), rows)
        for ln in lines:
            self.assertLessEqual(self.V._width(ANSI.sub("", ln)), width, "a line wider than the pane: %r" % ln)
        return [ANSI.sub("", ln) for ln in lines]

    def row(self, lines, needle):
        hits = [ln for ln in lines if needle in ln]
        self.assertEqual(len(hits), 1, "one row with %r in:\n%s" % (needle, "\n".join(lines)))
        return hits[0]

    # ---- issue #991: in color too

    def test_a_failed_or_stalled_transfer_draws_in_color(self):
        """The row was painted as a parked lane's wait, whose painter needs name_w: KeyError, and no pane at all."""
        self.refused()
        self.outgoing(last=self.now - 600)
        m = self.model()
        self.assertEqual({r["state"] for r in m["relayFiles"]}, {"failed", "stalled"})
        for mode in ("simple", "dev"):
            for width in (40, 140):
                st = self.ui.new_state()
                st["mode"] = mode
                text = "\n".join(self.ui.screen(m, width, 70, self.g, st, color=True))
                self.assertIn("RELAY FILES", text)
                self.assertNotIn("KeyError", text)
        self.assertEqual(m.get("errors") or [], [])
        self.assertFalse(os.path.exists(os.path.join(self.state, "info-pane-errors.log")))

    # ---- the four transfers, both views

    def test_every_transfer_has_its_row_in_both_views(self):
        _, size = self.in_progress()
        self.finished()
        self.refused()
        self.outgoing()
        bad = self.noise()
        before = tree(self.state)
        for mode in ("simple", "dev"):
            with self.subTest(mode=mode):
                lines = self.draw(mode)
                text = "\n".join(lines)
                self.assertIn("RELAY FILES", text)
                # in progress: 40 of 100 chunks; 29 chunks in the last 60 s (one every 2 s) -> rate, ETA from it
                r = self.row(lines, "build-artifact.tar")
                rate = 29 * CHUNK / 60.0
                left = min(60 * CHUNK, size - 40 * CHUNK)
                eta = int(round(left / rate))
                self.assertIn("<-", r)
                self.assertIn("3.3 MB", r)
                self.assertIn("40/100 40.0%", r)
                self.assertIn("%.1f KB/s" % (rate / 1000), r)
                self.assertIn("ETA %dm%02ds" % (eta // 60, eta % 60), r)
                self.assertIn("from peer-a", r)
                self.assertIn("receiving", r)
                # finished and sha-verified, name and size from the drop index
                r = self.row(lines, "report-final.pdf")
                self.assertIn("12.3 KB", r)
                self.assertIn("from peer-a", r)
                self.assertIn("done, sha256 verified", r)
                # failed: what the receiver kept, the reason
                r = self.row(lines, "too big for this fleet")
                self.assertIn("failed", r)
                self.assertIn("from peer-a", r)
                # outgoing: 50 of 200 acked in 100 s -> the average rate, labelled avg
                r = self.row(lines, "dataset.csv")
                self.assertIn("->", r)
                self.assertIn("50/200 25.0%", r)
                self.assertIn("16.4 KB/s avg", r)
                self.assertIn("ETA 5m00s", r)
                self.assertIn("to peer-b", r)
                self.assertIn("sending", r)
                # what must not show
                self.assertNotIn("live-transcript", text)
                self.assertNotIn("old-drop.zip", text)
        self.assertEqual(tree(self.state), before, "the pane wrote, moved or removed something under the relay state")
        self.assertTrue(os.path.exists(bad), "the damaged meta.json is left for the relay agent")

    def test_a_second_relay_and_finished_outgoing(self):
        self.in_progress(fleet="peer-c", label="second", name="second-relay.bin", chunks=10, got=5)
        os.makedirs(os.path.join(self.state, "relays", "second"), exist_ok=True)
        self.outgoing(name="sent-ok.tgz", state="delivered", got=200, pushed=200, finished=self.now - 60,
                      detail="1 files, 6553600 bytes, sha256 aaaa")
        self.outgoing(name="sent-bad.tgz", state="failed", finished=self.now - 30, detail="no answer after 6 rounds")
        self.outgoing(name="sent-long-ago.tgz", state="delivered", finished=self.now - 7200, detail="x")
        for mode in ("simple", "dev"):
            with self.subTest(mode=mode):
                lines = self.draw(mode)
                self.assertIn("from peer-c:second", self.row(lines, "second-relay.bin"))
                r = self.row(lines, "sent-ok.tgz")
                self.assertIn("to peer-b", r)
                self.assertIn("done, sha256 verified", r)
                r = self.row(lines, "sent-bad.tgz")
                self.assertIn("failed: no answer after 6 rounds", r)
                self.assertNotIn("sent-long-ago", "\n".join(lines))

    def test_stalled_shows_unknown_rate_never_a_guess(self):
        x, _ = self.in_progress(name="slow.iso")
        meta = os.path.join(self.relay(), "incoming", "peer-a", x, "meta.json")
        rec = json.load(open(meta))
        rec["progress"] = self.now - 900
        write(meta, rec)
        for p in os.listdir(os.path.join(os.path.dirname(meta), "c")):
            q = os.path.join(os.path.dirname(meta), "c", p)
            os.utime(q, (self.now - 900, self.now - 900))
        for mode in ("simple", "dev"):
            with self.subTest(mode=mode):
                r = self.row(self.draw(mode), "slow.iso")
                self.assertIn("?/s", r)
                self.assertIn("ETA ?", r)
                self.assertIn("stalled", r)

    def test_a_peer_name_cannot_put_escapes_on_the_pane(self):
        self.in_progress(name="evil\x1b[2Jname.bin")
        for mode in ("simple", "dev"):
            with self.subTest(mode=mode):
                m = self.model()
                st = self.ui.new_state()
                st["mode"] = mode
                raw = "\n".join(self.ui.screen(m, 140, 70, self.g, st))
                self.assertNotIn("\x1b[2J", raw)
                self.assertIn("evil [2Jname.bin", raw)

    def test_no_transfers_no_section(self):
        os.makedirs(os.path.join(self.relay(), "incoming", "peer-a"))
        os.makedirs(os.path.join(self.relay(), "sending"))
        for mode in ("simple", "dev"):
            with self.subTest(mode=mode):
                self.assertNotIn("RELAY FILES", "\n".join(self.draw(mode)))

    def test_switched_off(self):
        self.in_progress()
        os.environ["FLEET_INFO_PIECES_OFF"] = "relayfiles"
        for mode in ("simple", "dev"):
            with self.subTest(mode=mode):
                self.assertNotIn("build-artifact.tar", "\n".join(self.draw(mode)))

    def test_narrow_simple_keeps_percent_rate_eta(self):
        self.in_progress()
        r = self.row(self.draw("simple", width=48, rows=40), "build-artifact")
        self.assertIn("40.0%", r)
        self.assertIn("KB/s", r)
        self.assertIn("ETA", r)


if __name__ == "__main__":
    unittest.main()

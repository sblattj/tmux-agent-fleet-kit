#!/usr/bin/env python3
# own-tmux: the ui harness's stub tmux, no real server
"""Pictures to a lane (issue #1018): `fleet send --image`, /input with images, and the folder they are kept in. All
pictures are made here from bytes; the panes are the stub tmux's, never the live fleet.
Run: python3 -m unittest test.test_send_pictures -v"""
import base64
import json
import os
import stat
import struct
import subprocess
import sys
import time
import unittest
import zlib

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from ui_harness import ROOT, UiCase  # noqa: E402

FLEET = os.path.join(ROOT, "bin", "fleet")


def png(pad=0):
    def chunk(tag, data):
        return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", zlib.crc32(tag + data))
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", 2, 2, 8, 2, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(b"\x00\x10\x20\x30\x40\x50\x60" * 2)) + chunk(b"tEXt", b"p\x00" + b"x" * pad)
            + chunk(b"IEND", b""))


def b64(data):
    return {"data": base64.b64encode(data).decode("ascii")}


GOOD = {"png": png(), "jpg": b"\xff\xd8\xff\xe0" + b"j" * 40 + b"\xff\xd9", "gif": b"GIF89a" + b"g" * 20 + b"\x3b",
        "webp": b"RIFF" + struct.pack("<I", 24) + b"WEBPVP8 " + b"v" * 4 + b"w" * 12}
BAD = {"text": b"hello, I am a text file", "cut png": png()[:-12], "cut jpg": GOOD["jpg"][:-2], "nothing": b"",
       "svg": b"<svg xmlns='http://www.w3.org/2000/svg'/>", "cut webp": GOOD["webp"][:-4], "pdf": b"%PDF-1.7\n%%EOF"}


class Base(UiCase):
    def setUp(self):
        super().setUp()
        import fleet_claude_box
        for k, v in (("ECHO_SEC", 1.0), ("STILL_SEC", 0.15), ("PICTURE_SEC", 1.0)):
            self.addCleanup(setattr, fleet_claude_box, k, getattr(fleet_claude_box, k, v))
            setattr(fleet_claude_box, k, v)
        self.folder = os.path.join(os.path.realpath(self.state), "images")

    def kept(self):
        return sorted(os.listdir(self.folder)) if os.path.isdir(self.folder) else []


class TestFolder(Base):
    def test_the_type_comes_from_the_bytes_and_a_cut_file_is_no_picture(self):
        import fleet_images
        for ext, data in GOOD.items():
            self.assertEqual(fleet_images.kind(data), ext)
        for label, data in BAD.items():
            self.assertIsNone(fleet_images.kind(data), label)

    def test_only_the_user_can_read_them_and_old_ones_go(self):
        import fleet_images
        one, two = fleet_images.store(self.state, [GOOD["png"], GOOD["jpg"]])
        self.assertTrue(one.endswith(".png") and two.endswith(".jpg"))
        self.assertEqual(stat.S_IMODE(os.stat(self.folder).st_mode), 0o700)
        self.assertEqual([stat.S_IMODE(os.stat(p).st_mode) for p in (one, two)], [0o600, 0o600])
        mine = os.path.join(self.folder, "notes.txt")
        with open(mine, "w") as f:
            f.write("not a picture of ours")
        old = time.time() - fleet_images.KEEP_SEC - 60
        os.utime(one, (old, old))
        os.utime(mine, (old, old))
        three, = fleet_images.store(self.state, [GOOD["gif"]])
        self.assertEqual(self.kept(), sorted(os.path.basename(p) for p in (two, three, mine)))

    def test_a_link_in_place_of_the_folder_is_refused(self):
        import fleet_images
        os.symlink(self.tmp, self.folder)
        with self.assertRaises(OSError):
            fleet_images.store(self.state, [GOOD["png"]])

    def test_limits(self):
        import fleet_images
        for code, blobs in (("too_many", [GOOD["png"]] * (fleet_images.MAX_COUNT + 1)),
                            ("too_large", [png(fleet_images.MAX_ONE)]),
                            ("too_large", [png(fleet_images.MAX_ONE - 1000)] * 3),
                            ("not_image", [GOOD["png"], BAD["text"]])):
            with self.assertRaises(fleet_images.Refused) as cm:
                fleet_images.store(self.state, blobs)
            self.assertEqual(cm.exception.code, code)
        self.assertEqual(self.kept(), [])


class TestCommand(Base):
    def send(self, *args, stdin=b""):
        return subprocess.run([FLEET, "send", *args], cwd=self.tmp, env=dict(self.env, FLEET_NAME="sender"), input=stdin,
                              capture_output=True, timeout=60)

    def picture(self, name, data):
        with open(os.path.join(self.tmp, name), "wb") as f:
            f.write(data)
        return name

    def inbox(self):
        with open(os.path.join(self.state, "inbox", "receiver.jsonl"), encoding="utf-8") as f:
            return json.loads(f.read().splitlines()[-1])["text"]

    def test_pictures_go_with_and_without_text(self):
        a, b = self.picture("a b.png", GOOD["png"]), self.picture("wrong name.txt", GOOD["jpg"])
        r = self.send("receiver", "--image", a, "--image", b, "what", "is", "this?")
        self.assertEqual(r.returncode, 0, r.stderr)
        text = self.inbox()
        self.assertTrue(text.startswith("what is this?\n\n"), text)
        names = self.kept()
        self.assertEqual(sorted(n.rsplit(".", 1)[1] for n in names), ["jpg", "png"])
        for n in names:
            self.assertIn(os.path.join(self.folder, n), text)
        r = self.send("receiver", "--image", a)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertTrue(self.inbox().startswith("[picture 1 of 1: "), self.inbox())
        r = self.send("receiver", "--image", a, "-", stdin=b"from stdin")
        self.assertTrue(self.inbox().startswith("from stdin\n\n[picture"), r.stderr)

    def test_a_bad_picture_or_another_computer_sends_nothing(self):
        good, bad = self.picture("a.png", GOOD["png"]), self.picture("fake.png", BAD["text"])
        for args in (["receiver", "--image", good, "--image", bad, "hi"], ["receiver", "--image", "missing.png", "hi"],
                     ["receiver", "--image"], ["receiver@other", "--image", good, "hi"]):
            r = self.send(*args)
            self.assertNotEqual(r.returncode, 0, args)
            self.assertIn(b"fleet send", r.stderr)
        self.assertFalse(os.path.exists(os.path.join(self.state, "inbox", "receiver.jsonl")))
        self.assertEqual(self.kept(), [])

    def test_the_word_inside_a_message_stays_text(self):
        self.assertEqual(self.send("receiver", "use", "--image", "a.png").returncode, 0)
        self.assertEqual(self.inbox(), "use --image a.png")


class TestInput(Base):
    PANES = {"claude": ("ROUTE", "%2"), "codex": ("demo-codex", "%9")}

    def box(self, cli="claude", cols=100, rows=40, **knobs):
        d, pane = self.panes(), self.PANES[cli][1]
        row = "\u203a \x1b[2mAsk Codex to do anything\x1b[0m" if cli == "codex" else "\u276f\u00a0"
        d[pane] = {"lines": ["idle", "", "\u2500" * cols, row, "\u2500" * cols, "  ? for shortcuts"], "cols": cols,
                   "rows": rows, "cursor": [2, 3],
                   "box": dict({"items": [], "at": 0, "sent": [], "pastes": 0, "cli": cli}, **knobs)}
        with open(self.panes_file, "w", encoding="utf-8") as f:
            json.dump(d, f, ensure_ascii=False)

    def now(self, cli="claude"):
        b = self.panes()[self.PANES[cli][1]]["box"]
        return b["sent"], "".join(b["items"]).strip()

    def type(self, text, blobs, cli="claude", submit=True):
        import fleet_ui_input
        from fleet_ui_api import ApiError
        try:
            return fleet_ui_input.type_input(self.ctx(), self.PANES[cli][0], text, submit, [b64(b) for b in blobs])
        except ApiError as e:
            return e.status, {"error": e.code, "detail": e.detail}

    def test_pictures_go_first_then_the_text_then_enter(self):
        for cli in self.PANES:
            for cols in (100, 40):
                self.box(cli, cols=cols)
                self.assertEqual(self.type("which shapes?", [GOOD["png"], GOOD["jpg"]], cli)[0], 200)
                self.assertEqual(self.now(cli), (["[Image #1] [Image #2] which shapes?"], ""))
            self.box(cli, images=6)  # Claude Code counts on over the whole session
            self.assertEqual(self.type("", [GOOD["png"]], cli)[0], 200)
            self.assertEqual(self.now(cli), (["[Image #7]"], ""))

    def test_a_space_in_the_folder_is_escaped(self):
        spaced = os.path.join(self.tmp, "a state (1)")
        os.rename(self.state, spaced)
        os.environ["FLEET_STATE"] = self.state = spaced
        self.box("codex")
        import fleet_ui_input  # whose pane it is comes from the launch script's path: not what this test is about
        self.addCleanup(setattr, fleet_ui_input, "_check_owner", fleet_ui_input._check_owner)
        fleet_ui_input._check_owner = lambda *a: None
        self.assertEqual(self.type("hi", [GOOD["png"]], "codex"), (200, {"ok": True, "detail": "typed"}))
        self.assertEqual(self.now("codex"), (["[Image #1] hi"], ""))

    def test_through_the_hub_with_its_token_and_its_own_body_limit(self):
        self.box()
        big = png(300 * 1024)
        with self.hub() as h:
            path = "/api/v1/lanes/ROUTE/input"
            self.assertIn("input-images", h.get("/api/v1/health")[1]["features"])
            self.assertEqual(h.post(path, {"text": "hi", "images": [b64(big)]}, token=False)[0], 403)
            self.assertEqual(self.kept(), [])
            code, body, _ = h.post(path, {"text": "hi", "submit": True, "images": [b64(big)]})
            self.assertEqual((code, body), (200, {"ok": True, "detail": "typed"}))
            self.assertEqual(self.now(), (["[Image #1] hi"], ""))
            with open(os.path.join(self.folder, self.kept()[0]), "rb") as f:
                self.assertEqual(f.read(), big)
            code, body, _ = h.post("/api/v1/tell", {"text": "x" * 70000})
            self.assertEqual((code, body["error"]), (413, "too_large"))

    def test_bad_pictures_are_refused_and_nothing_is_typed(self):
        import fleet_images
        import fleet_ui_input
        from fleet_ui_api import ApiError
        self.box()
        for code, blobs in (("not_image", [BAD["text"]]), ("too_large", [png(fleet_images.MAX_ONE)]),
                            ("too_many", [GOOD["png"]] * 6)):
            status, body = self.type("hi", blobs)
            self.assertEqual((status, body["error"]), (400, code))
        for raw in ("x", [1], [{"data": 3}], [{"data": "not base64!"}], [{}]):
            with self.assertRaises(ApiError) as cm:
                fleet_ui_input.type_input(self.ctx(), "ROUTE", "hi", True, raw)
            self.assertEqual(cm.exception.status, 400)
        self.assertEqual(self.type("", [])[1]["error"], "empty")
        self.assertEqual((self.now(), self.kept()), (([], ""), []))

    def test_a_cli_that_takes_no_picture_by_paste_is_refused(self):
        import fleet_ui_input
        from fleet_ui_api import ApiError
        p = os.path.join(self.state, "roster.json")
        with open(p, encoding="utf-8") as f:
            roster = json.load(f)
        roster["ROUTE"]["cli"] = "opencode"
        with open(p, "w", encoding="utf-8") as f:
            json.dump(roster, f)
        with self.assertRaises(ApiError) as cm:
            fleet_ui_input.type_input(self.ctx(), "ROUTE", "hi", True, [b64(GOOD["png"])])
        self.assertEqual((cm.exception.status, cm.exception.code), (422, "no_images"))
        self.assertIn("fleet send ROUTE --image", cm.exception.detail)
        self.assertEqual(self.kept(), [])

    def test_a_path_that_stays_a_path_is_taken_back_and_nothing_is_sent(self):
        for cli in self.PANES:
            self.box(cli, plain=True)
            status, body = self.type("hi", [GOOD["png"]], cli)
            self.assertEqual((status, body["error"]), (409, "busy"))
            self.assertIn("did not take the picture", body["detail"])
            self.assertEqual((self.now(cli), self.kept()), (([], ""), []))

    def test_a_persons_key_stops_the_send_and_stays(self):
        for cli in self.PANES:
            for k in (1, 2, 3):  # after picture 1, after picture 2, after the text
                self.box(cli, human=[k, "zq"])
                status, body = self.type("hello there", [GOOD["png"], GOOD["png"]], cli)
                self.assertEqual((status, body["error"]), (409, "busy"), (cli, k))
                self.assertEqual((self.now(cli), self.kept()), (([], "zq"), []), (cli, k))
            self.box(cli, human=[0, "zq"])  # right before picture 1: not told apart, so nothing of theirs is deleted
            self.assertEqual(self.type("hello there", [GOOD["png"]], cli)[0], 409)
            self.assertEqual(self.now(cli)[0], [])
            self.assertIn("zq", self.now(cli)[1])

    def test_an_enter_that_does_not_send_is_unsure_and_keeps_the_file(self):
        self.box(deaf=True)
        status, body = self.type("hi", [GOOD["png"]])
        self.assertEqual((status, body["error"]), (409, "unsure"))
        self.assertEqual(self.now(), ([], ""))
        self.assertEqual(len(self.kept()), 1)  # the lane may still open it


class TestDecide(Base):
    def test_a_picture_before_the_words_is_never_a_pick_or_a_send(self):
        import contextlib
        import io
        import fleet_decide_queue as q
        for words in ("[Image #1] 342a", "[Image #1] a", "[Image #2] send 3", "[Image #1] later", "[Image #1]"):
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                self.assertEqual(q.route_input(words, "calls", None), 0)
            self.assertEqual(json.loads(out.getvalue()), {"route": "decision", "text": words})


if __name__ == "__main__":
    unittest.main()

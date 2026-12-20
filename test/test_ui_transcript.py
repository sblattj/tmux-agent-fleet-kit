"""GET /api/v1/lanes/<name>/transcript on the fixture (docs/ui/lanes.md row api-transcript, refs #124).

Run: python3 -m unittest test.test_ui_transcript -v
"""
import glob
import json
import os
import shutil
import unittest

from test.ui_harness import UiCase, example
from test.ui_shape import NULLABLE, assert_shape

import fleet_ui_api
import fleet_ui_transcript as tr

API_SID = "00000007-0000-4000-8000-000000000007"
DOCS_FILE_SID = "00000008-0000-4000-8000-0000000000ff"


class TranscriptCase(UiCase):
    def setUp(self):
        UiCase.setUp(self)
        tr._fallback_cache.clear()

    def get(self, name, after=None, limit=200):
        return tr.transcript(self.ctx(), name, after, limit)

    def api_file(self):
        return glob.glob(os.path.join(self.projects, "*", API_SID + ".jsonl"))[0]

    def append(self, path, rec, newline=True):
        with open(path, "a", encoding="utf-8") as f:
            f.write(json.dumps(rec) + ("\n" if newline else ""))

    def rec(self, rtype, uuid, content, **kw):
        r = {"type": rtype, "uuid": uuid, "parentUuid": None, "sessionId": API_SID,
             "timestamp": "2026-11-30T19:00:30Z", "isSidechain": False, "cwd": "/home/demo/code/kit",
             "message": {"role": rtype, "content": content}}
        r.update(kw)
        return r


class TestMessages(TranscriptCase):
    def test_kinds_in_order(self):
        code, body = self.get("demo-api")
        self.assertEqual(code, 200)
        got = [(m["id"], m["kind"]) for m in body["messages"]]
        self.assertEqual(got, [
            ("u-1", "text"), ("a-1", "thinking"), ("a-2:0", "text"), ("toolu_01", "tool"), ("toolu_02", "tool"),
            ("toolu_03", "tool"), ("toolu_04", "tool"), ("u-6", "notice"), ("toolu_05", "tool"), ("a-7", "text"),
            ("toolu_06", "tool")])
        self.assertEqual(body["lane"], "demo-api")
        self.assertEqual(body["sessionId"], API_SID)
        self.assertEqual(body["source"], "claude")
        self.assertFalse(body["reset"])
        self.assertEqual(body["patches"], [])
        roles = {m["id"]: m["role"] for m in body["messages"]}
        self.assertEqual(roles["u-1"], "user")
        self.assertEqual(roles["u-6"], "user")
        self.assertEqual(roles["toolu_01"], "assistant")
        self.assertEqual(body["messages"][0]["at"], "2026-11-30T19:00:01Z")

    def test_sidechain_and_non_chat_records_skipped(self):
        code, body = self.get("demo-api")
        ids = [m["id"] for m in body["messages"]]
        self.assertNotIn("side-1", ids)
        self.assertNotIn("att-1", ids)
        self.assertFalse(any("subagent text" in (m.get("text") or "") for m in body["messages"]))
        # tool_result records never become messages of their own
        for u in ("u-2", "u-3", "u-4", "u-5", "u-7"):
            self.assertFalse(any(i == u or i.startswith(u + ":") for i in ids), u)

    def test_tool_status(self):
        code, body = self.get("demo-api")
        tools = {m["id"]: m["tool"] for m in body["messages"] if m["kind"] == "tool"}
        self.assertEqual(tools["toolu_04"]["status"], "error")
        self.assertEqual(tools["toolu_04"]["result"], "exit 1: no module named pytest")
        self.assertEqual(tools["toolu_06"]["status"], "running")
        self.assertIsNone(tools["toolu_06"]["result"])
        for t in ("toolu_01", "toolu_02", "toolu_03", "toolu_05"):
            self.assertEqual(tools[t]["status"], "ok", t)
        self.assertEqual(tools["toolu_01"]["result"], "def app():\n    return routes\n")

    def test_diffs(self):
        code, body = self.get("demo-api")
        tools = {m["id"]: m["tool"] for m in body["messages"] if m["kind"] == "tool"}
        path = "/home/demo/code/kit/lib/demo.py"
        self.assertEqual(tools["toolu_02"]["diffs"], [
            {"path": path, "old": "    return routes\n", "new": "    routes['/health'] = ok\n    return routes\n"}])
        self.assertEqual(tools["toolu_05"]["diffs"], [
            {"path": path, "old": "ok", "new": "ok_json"}, {"path": path, "old": "routes", "new": "ROUTES"}])
        self.assertEqual(tools["toolu_03"]["diffs"], [
            {"path": "/home/demo/code/kit/test/test_demo.py", "old": None,
             "new": "def test_health():\n    assert True\n"}])
        self.assertEqual(tools["toolu_01"]["diffs"], [])
        self.assertEqual(tools["toolu_04"]["diffs"], [])

    def test_summary_one_line(self):
        code, body = self.get("demo-api")
        tools = {m["id"]: m["tool"] for m in body["messages"] if m["kind"] == "tool"}
        self.assertEqual(tools["toolu_01"]["summary"], "sed -n 1,40p lib/demo.py")
        self.assertEqual(tools["toolu_02"]["summary"], "lib/demo.py")  # relative to the record's cwd
        self.assertEqual(tools["toolu_03"]["summary"], "test/test_demo.py")
        self.assertEqual(tools["toolu_02"]["input"]["file_path"], "/home/demo/code/kit/lib/demo.py")
        self.assertEqual(tr.summary("Bash", {"command": "a\nb"}), "a")
        self.assertEqual(tr.summary("Grep", {"pattern": "x+"}), "x+")
        self.assertEqual(tr.summary("Task", {"description": "look"}), "look")

    def test_ids_single_and_multi_block(self):
        code, body = self.get("demo-api")
        ids = [m["id"] for m in body["messages"]]
        self.assertIn("a-1", ids)       # one block: the record uuid alone
        self.assertIn("a-2:0", ids)     # two blocks: uuid:index for the text
        self.assertIn("toolu_01", ids)  # tools use their tool_use id

    def test_shape_matches_contract(self):
        code, body = self.get("demo-api")
        assert_shape(self, body, example("transcript"), NULLABLE["transcript"])
        code, body = self.get("demo-api", after=body["cursor"])
        assert_shape(self, body, example("transcript"), NULLABLE["transcript"])

    def test_notice_kinds(self):
        path = self.api_file()
        self.append(path, self.rec("user", "m-1", "<system-reminder>be brief</system-reminder>"))
        self.append(path, self.rec("user", "m-2", [{"type": "text", "text": "plain words"}]))
        self.append(path, self.rec("user", "m-3", "meta line", isMeta=True))
        code, body = self.get("demo-api")
        kinds = {m["id"]: m["kind"] for m in body["messages"]}
        self.assertEqual(kinds["m-1"], "notice")
        self.assertEqual(kinds["m-2"], "text")
        self.assertEqual(kinds["m-3"], "notice")

    def test_what_a_person_typed_is_never_a_notice(self):
        """The CLI marks a typed record with origin.kind "human": such text shows even when it starts like machine text."""
        path, human = self.api_file(), {"kind": "human"}
        for uuid, text, want in (
                ("h-1", "<local-command-stdout> shows up in the chat, why?", "text"),
                ("h-2", "Stop hook keeps firing, turn it off", "text"),
                ("h-3", "<command-name> is a tag I saw", "text"),
                ("h-4", "[fleet] message from demo-docs: run peer_inbox to read it", "notice"),
                ("h-5", "<command-message>tidy</command-message>\n<command-name>/tidy</command-name>", "notice")):
            self.append(path, self.rec("user", uuid, text, origin=human))
            got = [m for m in self.get("demo-api")[1]["messages"] if m["id"] == uuid]
            self.assertEqual([(m["kind"], m["text"]) for m in got], [(want, text)], uuid)

    def test_a_typed_shell_command_comes_without_its_tag(self):
        path = self.api_file()
        self.append(path, self.rec("user", "b-1", "<bash-input>ls garden</bash-input>"))
        self.append(path, self.rec("user", "b-2", "<bash-input>x</bash-input>", origin={"kind": "human"}))
        got = {m["id"]: (m["kind"], m.get("text")) for m in self.get("demo-api")[1]["messages"]}
        self.assertEqual(got["b-1"], ("text", "! ls garden"))
        self.assertEqual(got["b-2"], ("text", "<bash-input>x</bash-input>"))


class TestPaging(TranscriptCase):
    def test_cursor_is_end_of_file(self):
        code, body = self.get("demo-api")
        self.assertEqual(body["cursor"], "%s:%d" % (API_SID, os.path.getsize(self.api_file())))

    def test_after_cursor_returns_only_new(self):
        code, first = self.get("demo-api")
        code, again = self.get("demo-api", after=first["cursor"])
        self.assertEqual(again["messages"], [])
        self.assertEqual(again["patches"], [])
        self.assertEqual(again["cursor"], first["cursor"])
        self.assertFalse(again["reset"])

    def test_appended_line_appears_next_call(self):
        code, first = self.get("demo-api")
        self.append(self.api_file(), self.rec("assistant", "a-9", [{"type": "text", "text": "All green."}]))
        code, nxt = self.get("demo-api", after=first["cursor"])
        self.assertEqual([(m["id"], m["text"]) for m in nxt["messages"]], [("a-9", "All green.")])
        self.assertNotEqual(nxt["cursor"], first["cursor"])
        self.assertEqual(nxt["cursor"], "%s:%d" % (API_SID, os.path.getsize(self.api_file())))
        code, third = self.get("demo-api", after=nxt["cursor"])
        self.assertEqual(third["messages"], [])

    def test_partial_line_waits(self):
        code, first = self.get("demo-api")
        path = self.api_file()
        self.append(path, self.rec("assistant", "a-10", [{"type": "text", "text": "half"}]), newline=False)
        code, nxt = self.get("demo-api", after=first["cursor"])
        self.assertEqual(nxt["messages"], [])
        self.assertEqual(nxt["cursor"], first["cursor"])
        with open(path, "a") as f:
            f.write("\n")
        code, nxt = self.get("demo-api", after=first["cursor"])
        self.assertEqual([m["id"] for m in nxt["messages"]], ["a-10"])

    def test_result_for_earlier_tool_is_a_patch(self):
        code, first = self.get("demo-api")
        self.append(self.api_file(), self.rec("user", "u-9", [
            {"type": "tool_result", "tool_use_id": "toolu_06", "content": [{"type": "text", "text": "OK"}],
             "is_error": False}]))
        code, nxt = self.get("demo-api", after=first["cursor"])
        self.assertEqual(nxt["messages"], [])
        self.assertEqual(nxt["patches"], [{"id": "toolu_06", "status": "ok", "result": "OK"}])
        assert_shape(self, nxt, example("transcript"), NULLABLE["transcript"])
        # a full reload folds it in
        code, full = self.get("demo-api")
        t = [m for m in full["messages"] if m["id"] == "toolu_06"][0]["tool"]
        self.assertEqual((t["status"], t["result"]), ("ok", "OK"))
        self.assertEqual(full["patches"], [])

    def test_result_on_same_page_folds_in(self):
        code, first = self.get("demo-api")
        path = self.api_file()
        self.append(path, self.rec("assistant", "a-11", [
            {"type": "tool_use", "id": "toolu_07", "name": "Read", "input": {"file_path": "/home/demo/code/kit/x"}}]))
        self.append(path, self.rec("user", "u-11", [
            {"type": "tool_result", "tool_use_id": "toolu_07", "content": "boom", "is_error": True}]))
        code, nxt = self.get("demo-api", after=first["cursor"])
        self.assertEqual(nxt["patches"], [])
        self.assertEqual(nxt["messages"][0]["tool"]["status"], "error")
        self.assertEqual(nxt["messages"][0]["tool"]["result"], "boom")

    def test_other_session_sets_reset(self):
        code, body = self.get("demo-api", after="00000002-0000-4000-8000-000000000002:100")
        self.assertTrue(body["reset"])
        self.assertEqual(len(body["messages"]), 11)
        self.assertEqual(body["sessionId"], API_SID)

    def test_offset_past_end_sets_reset(self):
        size = os.path.getsize(self.api_file())
        code, body = self.get("demo-api", after="%s:%d" % (API_SID, size + 10))
        self.assertTrue(body["reset"])
        self.assertEqual(len(body["messages"]), 11)

    def test_garbage_or_mid_line_after_sets_reset(self):
        for after in ("nonsense", "%s:x" % API_SID, "%s:5" % API_SID):
            code, body = self.get("demo-api", after=after)
            self.assertTrue(body["reset"], after)
            self.assertEqual(len(body["messages"]), 11, after)

    def test_limit_keeps_last_messages(self):
        code, body = self.get("demo-api", limit=3)
        self.assertEqual([m["id"] for m in body["messages"]], ["toolu_05", "a-7", "toolu_06"])
        self.assertEqual(body["cursor"], "%s:%d" % (API_SID, os.path.getsize(self.api_file())))

    def test_limit_pages_forward(self):
        code, body = self.get("demo-api", after="%s:0" % API_SID, limit=4)
        self.assertEqual([m["id"] for m in body["messages"]], ["u-1", "a-1", "a-2:0", "toolu_01"])
        seen = [m["id"] for m in body["messages"]]
        patches = []
        cursor = body["cursor"]
        for _ in range(20):
            code, body = self.get("demo-api", after=cursor, limit=4)
            if not body["messages"] and not body["patches"]:
                break
            seen += [m["id"] for m in body["messages"]]
            patches += body["patches"]
            cursor = body["cursor"]
        self.assertEqual(seen, ["u-1", "a-1", "a-2:0", "toolu_01", "toolu_02", "toolu_03", "toolu_04", "u-6",
                                "toolu_05", "a-7", "toolu_06"])
        self.assertEqual(cursor, "%s:%d" % (API_SID, os.path.getsize(self.api_file())))
        # results that landed past a page edge came back as patches
        for p in patches:
            self.assertIn(p["id"], seen)


class TestSource(TranscriptCase):
    def test_agent_name_fallback(self):
        # demo-docs' roster session id (...0008) has no file; its transcript names it in an agent-name record
        code, body = self.get("demo-docs")
        self.assertEqual(body["source"], "claude")
        self.assertEqual(body["sessionId"], DOCS_FILE_SID)
        self.assertTrue(body["cursor"].startswith(DOCS_FILE_SID + ":"))
        self.assertEqual([m["id"] for m in body["messages"]], ["d-1", "d-2"])

    def test_custom_title_fallback_picks_newest(self):
        proj = os.path.join(self.projects, "-other-project")
        os.makedirs(proj)
        older = os.path.join(proj, "aaaa.jsonl")
        newer = os.path.join(proj, "bbbb.jsonl")
        for p, txt in ((older, "old"), (newer, "new")):
            with open(p, "w") as f:
                f.write(json.dumps({"type": "custom-title", "customTitle": "demo-codex"}) + "\n")
                f.write(json.dumps(self.rec("user", "c-" + txt, txt)) + "\n")
        os.utime(older, (1000, 1000))
        os.utime(newer, (2000, 2000))
        code, body = self.get("demo-codex")
        self.assertEqual(body["sessionId"], "bbbb")
        self.assertEqual([m["text"] for m in body["messages"]], ["new"])

    def test_no_file_gives_null_source(self):
        code, body = self.get("demo-codex")
        self.assertEqual(code, 200)
        self.assertIsNone(body["source"])
        self.assertIsNone(body["cursor"])
        self.assertEqual(body["messages"], [])
        self.assertEqual(body["patches"], [])
        self.assertFalse(body["reset"])
        assert_shape(self, body, example("transcript"), NULLABLE["transcript"])

    def test_unknown_lane_404(self):
        with self.assertRaises(fleet_ui_api.ApiError) as cm:
            self.get("nobody")
        self.assertEqual((cm.exception.status, cm.exception.code), (404, "no_lane"))

    def test_session_glob_not_dir(self):
        # the file is found by session id even when it sits under an unrelated project slug
        src = self.api_file()
        dst_dir = os.path.join(self.projects, "-somewhere-else")
        os.makedirs(dst_dir)
        shutil.move(src, os.path.join(dst_dir, os.path.basename(src)))
        code, body = self.get("demo-api")
        self.assertEqual(body["sessionId"], API_SID)
        self.assertEqual(len(body["messages"]), 11)


class TestCaps(TranscriptCase):
    def test_long_text_truncated(self):
        big = "x" * (20 * 1024)
        self.append(self.api_file(), self.rec("assistant", "a-big", [{"type": "text", "text": big}]))
        code, body = self.get("demo-api")
        m = body["messages"][-1]
        self.assertEqual(m["id"], "a-big")
        self.assertTrue(m["truncated"])
        self.assertEqual(len(m["text"].encode("utf-8")), 16 * 1024)
        self.assertNotIn("truncated", body["messages"][0])

    def test_multibyte_cut_on_char_boundary(self):
        s, cut = tr.cap("é" * 10000)
        self.assertTrue(cut)
        self.assertLessEqual(len(s.encode("utf-8")), 16 * 1024)
        s.encode("utf-8")  # valid text

    def test_long_result_and_input_truncated(self):
        path = self.api_file()
        self.append(path, self.rec("assistant", "a-12", [
            {"type": "tool_use", "id": "toolu_big", "name": "Bash",
             "input": {"command": "echo " + "y" * 5000}}]))
        self.append(path, self.rec("user", "u-12", [
            {"type": "tool_result", "tool_use_id": "toolu_big", "content": "z" * (20 * 1024)}]))
        code, body = self.get("demo-api")
        t = body["messages"][-1]["tool"]
        self.assertTrue(t["truncated"])
        self.assertEqual(len(t["result"]), 16 * 1024)
        self.assertEqual(len(t["input"]["command"]), 2 * 1024)
        self.assertLessEqual(len(t["summary"]), 200)


class TestThroughHub(TranscriptCase):
    def test_http_and_feature(self):
        with self.hub() as h:
            code, body, headers = h.get("/api/v1/lanes/demo-api/transcript")
            self.assertEqual(code, 200)
            self.assertEqual(len(body["messages"]), 11)
            assert_shape(self, body, example("transcript"), NULLABLE["transcript"])
            etag = headers.get("ETag")
            self.assertTrue(etag)
            code, _, _ = h.get("/api/v1/lanes/demo-api/transcript", headers={"If-None-Match": etag})
            self.assertEqual(code, 304)
            code, nxt, _ = h.get("/api/v1/lanes/demo-api/transcript?after=%s&limit=5" % body["cursor"])
            self.assertEqual((code, nxt["messages"]), (200, []))
            code, health, _ = h.get("/api/v1/health")
            self.assertIn("transcript", health["features"])
            code, err, _ = h.get("/api/v1/lanes/nobody/transcript")
            self.assertEqual((code, err["error"]), (404, "no_lane"))


if __name__ == "__main__":
    unittest.main()

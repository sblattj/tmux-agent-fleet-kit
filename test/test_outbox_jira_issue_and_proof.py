#!/usr/bin/env python3
"""A Jira draft addressed only as jira:KEY gets a sendable card, sent N finds the human's own comment, and the comment
read back is compared as ADF, HTML or plain text (issues 978, 979, 980).

The stub Jira of test_jira_send answers on a loopback port; the MCP desk's part is played as in test_jira_mcp_send.
Keys, hosts and names are made up.
usage: test_outbox_jira_issue_and_proof.py [unittest args]
"""
import json
from pathlib import Path
import sys
import time
import unittest

HERE = Path(__file__).resolve().parent
sys.path[:0] = [str(HERE), str(HERE.parent / "lib")]
import fleet_jira_send as jira  # noqa: E402
import outbox_living_base as living  # noqa: E402
import test_jira_mcp_send as mcp  # noqa: E402  (modules, not names: their tests don't run here again)
import test_jira_send as rest  # noqa: E402

KEY = "ABC-1"
TEXT = "The fix is in [PR 7](https://example.com/pr/7).\n"
WIKI = "The fix is in [PR 7|https://example.com/pr/7]."
ME = {"accountId": "acct-example-0009", "displayName": "Sam Example"}
OTHER = {"accountId": "acct-example-0002", "displayName": "Lee Example"}
NO_TESTS = {n: None for c in (rest.JiraSend, mcp.JiraMcp) for n in dir(c) if n.startswith("test_")}


def stamp(ago=0, hours=-5):
    """A time as Jira writes it, in a zone that isn't UTC."""
    return time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(time.time() - ago + hours * 3600)) + ".000%+03d00" % hours


def doc(*blocks):
    return {"type": "doc", "version": 1, "content": list(blocks)}


def para(*nodes):
    return {"type": "paragraph", "content": list(nodes)}


def txt(text, href=None):
    return {"type": "text", "text": text, **({"marks": [{"type": "link", "attrs": {"href": href}}]} if href else {})}


class AsDecide:
    def typed(self, *a, **kw):
        """The human types in DECIDE: the Jira stubs run everything else as the OUTBOX desk."""
        mine, self.env = self.env, {k: v for k, v in self.env.items() if k != "FLEET_NAME"}
        try:
            return super().typed(*a, **kw)
        finally:
            self.env = mine


class Stub(rest.Stub):
    """The stub of test_jira_send, which also says whose token it is."""

    def do_GET(self):
        srv = self.server
        if not self.path.endswith("/myself"):
            return super().do_GET()
        srv.who_reads.append(self.path)
        out = json.dumps(srv.me).encode()
        self.send_response(srv.me_status)
        self.send_header("Content-Length", str(len(out)))
        self.end_headers()
        self.wfile.write(out)


class Rest(type("RestBase", (AsDecide, rest.JiraSend), dict(NO_TESTS))):
    def setUp(self):
        super().setUp()
        self.srv.RequestHandlerClass = Stub
        self.srv.who_reads, self.srv.me, self.srv.me_status = [], ME, 200

    def draft(self, mid="j1", text=TEXT, chat="jira:" + KEY, thread=None, **kw):
        out = self.add(mid, text, app="jira", thread=thread, chat=chat, **kw)
        self.fleet("verify", mid)
        return out

    def comment(self, body=WIKI, author=ME, ago=0, cid="501"):
        self.srv.comments.append({"id": cid, "author": author, "created": stamp(ago), "updated": stamp(ago), "body": body})


class TheIssueFromTheToField(Rest):
    def test_a_draft_with_only_a_to_gets_a_send_card_for_that_issue_and_posts_there(self):
        for mid, thread in (("with", KEY), ("without", None)):  # the first is the control: it works on every version
            with self.subTest(mid):
                self.draft(mid, thread=thread, chat="jira:" + KEY)
                card = self.preview(mid)
                self.assertEqual(card["delivery"]["way"], "send", card["delivery"])
                self.assertIn("on issue " + KEY, card["delivery"]["reason"])
                self.assertIn("Goes to: Jira issue %s on 127.0.0.1" % KEY, self.card(mid)[0])
                self.approve(mid)
                self.send(mid)
                self.assertEqual(self.requests()[-1]["path"], "/rest/api/2/issue/%s/comment" % KEY)
                self.assertEqual(self.row(mid)["state"], "sent")
        self.assertEqual(len(self.requests()), 2)

    def test_a_draft_saved_with_no_thread_before_the_fix_works_too(self):
        for n, empty in enumerate((None, "")):
            with self.subTest(empty=empty):
                mid = "old%d" % n
                self.draft(mid, chat="jira:ABC-%d" % (n + 1), thread="ABC-%d" % (n + 1))
                self.edit(mid, threadId=empty)
                self.assertIn("Goes to: Jira issue ABC-%d on" % (n + 1), self.card(mid)[0])

    def test_a_to_and_a_thread_that_name_two_issues_are_refused_and_both_are_named(self):
        out = self.add("two", TEXT, app="jira", thread="ABC-2", chat="jira:ABC-1", rc=1)
        self.assertIn("ABC-1", out)
        self.assertIn("ABC-2", out)
        self.assertFalse((self.odir / "ledger.json").exists() and "two" in self.ledger())
        self.draft("saved", thread=KEY)  # one that was saved before add refused it
        self.edit("saved", threadId="ABC-2")
        out = self.preview("saved", rc=1)
        self.assertIn("ABC-1", out)
        self.assertIn("ABC-2", out)
        self.assertEqual(self.requests(), [])

    def test_a_label_that_only_mentions_a_key_names_no_issue(self):
        for n, chat in enumerate(("about ABC-1", "jira:ABC-1 and ABC-2", "jira:abc", "jira:")):
            with self.subTest(chat=chat):
                self.draft("l%d" % n, chat=chat)
                self.assertEqual(self.preview("l%d" % n)["delivery"]["way"], "copy")
        self.draft("free", chat="Issue ABC-7", thread=KEY)  # a free label beside a thread is no second address
        self.assertIn("Jira issue %s on" % KEY, self.card("free")[0])

    def test_a_draft_by_to_and_one_by_thread_are_the_same_place(self):
        self.draft("first", thread=KEY, chat="Issue " + KEY)
        out = self.add("second", "Another text.\n", app="jira", thread=None, chat="jira:" + KEY)
        self.assertIn("NOTE second stays apart from first for the same thread", out)

    def test_another_issue_in_the_to_after_the_approval_posts_nothing(self):
        self.draft()
        self.approve("j1")
        self.edit("j1", chat="jira:ABC-2")
        self.send("j1", rc=None)
        self.assertEqual(self.requests(), [])


class SentNFindsTheComment(Rest):
    def sent_n(self, mid="j1", found=True):
        self.card(mid)
        self.typed("sent %s" % self.label, run_rc=0 if found else 3)
        self.assertEqual(self.requests(), [])  # it only reads
        return self.row(mid)

    def asks(self, mid="j1"):
        row = self.sent_n(mid, found=False)
        self.assertNotEqual(row["state"], "sent")
        self.assertTrue(row.get("sentAsk"))

    def test_the_humans_own_comment_settles_it(self):
        self.draft(thread=KEY)
        self.comment()
        row = self.sent_n()
        self.assertEqual((row["state"], row.get("messageId"), row.get("sentProof"), row.get("sentBy")),
                         ("sent", "jira-comment:501", "chat", "decide"))

    def test_a_draft_with_only_a_to(self):
        self.draft()
        self.comment()
        self.assertEqual(self.sent_n()["messageId"], "jira-comment:501")
        self.assertIn("/issue/%s/comment" % KEY, self.srv.reads[-1]["path"])

    def test_cloud_gives_the_comment_as_adf(self):
        self.jira(deployment="cloud")
        self.draft(thread=KEY)
        self.comment(doc(para(txt("The fix is in "), txt("PR 7", "https://example.com/pr/7"), txt("."))))
        self.assertEqual(self.sent_n()["messageId"], "jira-comment:501")
        self.assertIn("/rest/api/3/", self.srv.reads[-1]["path"])

    def test_a_server_account_by_its_key(self):
        self.srv.me = {"key": "JIRAUSER1", "name": "sam"}
        self.draft(thread=KEY)
        self.comment(author={"key": "JIRAUSER1", "name": "sam"})
        self.assertEqual(self.sent_n()["state"], "sent")

    # ---- each of these is the passing case with one thing changed

    def test_no_comment_still_asks(self):
        self.draft(thread=KEY)
        self.asks()

    def test_other_words_or_another_link_still_ask(self):
        self.draft(thread=KEY)
        self.comment(WIKI.replace("fix", "cause"))
        self.comment(WIKI.replace("/pr/7", "/pr/8"), cid="502")
        self.asks()

    def test_someone_elses_comment_still_asks(self):
        self.draft(thread=KEY)
        self.comment(author=OTHER)
        self.asks()

    def test_a_comment_from_before_the_draft_still_asks(self):
        self.draft(thread=KEY)
        self.comment(ago=600)
        self.asks()

    def test_two_matching_comments_still_ask(self):
        self.draft(thread=KEY)
        self.comment()
        self.comment(cid="502")
        self.asks()

    def test_a_comment_another_draft_has_already_still_asks(self):
        self.draft("j0", thread=KEY)
        self.comment()
        self.sent_n("j0")
        self.draft("j1", thread=KEY)
        self.edit("j1", createdAt=self.row("j0")["createdAt"])
        self.asks("j1")

    def test_a_failed_read_still_asks(self):
        for n, (what, value) in enumerate((("read_status", 500), ("me_status", 401), ("me", {}), ("me", []))):
            with self.subTest(what=what, value=value):
                self.srv.comments, self.srv.read_status, self.srv.me_status, self.srv.me = [], 200, 200, ME
                setattr(self.srv, what, value)
                mid = "f%d" % n
                self.draft(mid, thread="ABC-%d" % (n + 10), chat="Issue %d" % n)
                self.comment()
                self.asks(mid)
        self.assert_no_token()


class SentNWithoutJiraSettings(Rest):
    def test_a_box_that_can_only_copy_still_asks(self):
        """No jira block, or one that can't be used: sent N can't look, says so and asks, as before."""
        whole = json.loads(self.config.read_text())
        for n, block in enumerate((None, "no", [], {}, {"api": "https://jira.example.com"}, {"sender": "other"})):
            with self.subTest(block=block):
                cfg = {k: v for k, v in whole.items() if k != "jira"}
                self.config.write_text(json.dumps(cfg if block is None else dict(cfg, jira=block)))
                mid = "c%d" % n
                self.draft(mid, chat="jira:ABC-%d" % (n + 1))
                self.comment()
                version = self.preview(mid)["version"]
                out = self.fleet("mark-sent", mid, "--version", version, desk="decide", rc=3)
                self.assertIn("ASK sent", out)
                self.assertIn("the issue's comments weren't checked", out)
                self.assertNotEqual(self.row(mid)["state"], "sent")
        self.assertEqual((self.srv.who_reads, self.srv.reads, self.requests()), ([], [], []))


class Mcp(type("McpBase", (AsDecide, mcp.JiraMcp), dict(NO_TESTS))):
    reads = True  # replies.jira: the box's own command that prints the issue's comments

    def setUp(self):
        super().setUp()
        self.env["OUTBOX_CHAT"] = str(self.root / "issue.json")
        self.comments()

    def comments(self, *rows):
        (self.root / "issue.json").write_text(json.dumps([
            dict({"id": "501", "at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), "own": True, "text": WIKI}, **x)
            for x in rows]))

    def test_the_to_field_names_the_issue_for_the_desk(self):
        self.add("j1", TEXT, app="jira", thread=None, chat="jira:" + KEY)
        self.fleet("verify", "j1")
        self.approve("j1")
        self.assertIn("POST-MCP j1 issue=%s attempt=" % KEY, self.send("j1"))

    def test_sent_n_reads_the_issue_with_the_boxs_command(self):
        old = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() - 600))
        for n, (change, found) in enumerate((({}, True), ({"own": False}, False), ({"text": "Other words."}, False),
                                             ({"at": old}, False), ({"text": None}, False))):
            with self.subTest(change=change):
                mid = "r%d" % n
                self.ready(mid, key="ABC-%d" % (n + 20))
                self.comments({**change, "id": "60%d" % n})
                self.card(mid)
                self.typed("sent %s" % self.label, run_rc=0 if found else 3)
                self.assertEqual(self.row(mid)["state"] == "sent", found, self.row(mid))

    def test_sent_n_without_a_reader_says_why_and_asks(self):
        self.reads = False
        self.jira("mcp")
        self.ready()
        version = self.preview("j1")["version"]
        out = self.fleet("mark-sent", "j1", "--version", version, desk="decide", rc=3)
        self.assertIn("replies.jira", out)
        self.assertIn("ASK sent", out)

    # ---- the read-back of a post through the MCP

    def record(self, mid, key, said, text=TEXT, rc=0):
        attempt = self.handed(mid, key=key, text=text)
        self.body(mid, attempt)
        return self.posted(mid, attempt, said=said, rc=rc)

    def test_html_is_verified_and_a_cut_off_one_names_the_format(self):
        page = '<p>The fix is in <a href="https://example.com/pr/7" class="external-link">PR 7</a>.</p>'
        self.assertIn("read back and matched", self.record("h1", "ABC-31", page))
        self.assertEqual(self.row("h1").get("sentProof"), "readback")
        out = self.record("h2", "ABC-32", page[:60])
        self.assertIn("HTML", out)
        self.assertNotIn("differs from the approved text", out)
        self.assertIn("HTML", self.row("h2")["flag"])
        self.assertIsNone(self.row("h2").get("sentProof"))

    def test_the_kit_reads_the_comment_back_itself(self):
        attempt = self.handed()
        self.body("j1", attempt)
        self.comments({"id": "10077"}, {"id": "10078", "text": "Other words."})
        out = self.fleet("jira-posted", "j1", "--attempt", attempt, "--comment-id", "10077", desk="outbox")
        self.assertIn("read back and matched", out)
        self.assertEqual(self.row("j1").get("sentProof"), "readback")

    def test_a_comment_the_kit_read_that_differs_is_unverified(self):
        attempt = self.handed()
        self.body("j1", attempt)
        self.comments({"id": "10077", "text": "Other words."})
        out = self.fleet("jira-posted", "j1", "--attempt", attempt, "--comment-id", "10077", desk="outbox")
        self.assertIn("unverified: the comment read back differs", out)

    def test_a_read_that_fails_records_nothing_so_the_file_can_still_be_given(self):
        attempt = self.handed()
        self.body("j1", attempt)
        out = self.fleet("jira-posted", "j1", "--attempt", attempt, "--comment-id", "10077", desk="outbox", rc=1)
        self.assertIn("--readback-file", out)
        self.assertEqual(self.row("j1")["state"], "delivery-unclear")
        self.assertIn("read back and matched", self.posted("j1", attempt, said=WIKI))


# One draft with a list, a labelled link, a bare link, code and an ordered list, and how each format gives it back.
DRAFT = ("## Status\n\n- the **fix** is in [PR 7](https://example.com/pr/7)\n- logs: https://example.com/logs\n\n"
         "1. stop `svc_a`\n2. start it\n\n```sh\nrun --now\n```\n")
L7, LOGS = "https://example.com/pr/7", "https://example.com/logs"
ADF = doc({"type": "heading", "attrs": {"level": 2}, "content": [txt("Status")]},
          {"type": "bulletList", "content": [
              {"type": "listItem", "content": [para(txt("the "), {"type": "text", "text": "fix", "marks": [{"type": "strong"}]},
                                                    txt(" is in "), txt("PR 7", L7))]},
              {"type": "listItem", "content": [para(txt("logs: "), txt(LOGS, LOGS))]}]},
          {"type": "orderedList", "attrs": {"order": 1}, "content": [
              {"type": "listItem", "content": [para(txt("stop "), {"type": "text", "text": "svc_a", "marks": [{"type": "code"}]})]},
              {"type": "listItem", "content": [para(txt("start it"))]}]},
          {"type": "codeBlock", "attrs": {"language": "sh"}, "content": [txt("run --now")]})
HTML = ('<h2><a name="Status"></a>Status</h2>\n<ul class="alternate" type="square">\n\t<li>the <b>fix</b> is in '
        '<a href="%s" class="external-link" rel="nofollow noreferrer">PR 7</a></li>\n\t<li>logs: <a href="%s">%s</a></li>\n'
        '</ul>\n<ol>\n\t<li>stop <tt>svc_a</tt></li>\n\t<li>start it</li>\n</ol>\n<div class="code panel"><pre>run --now</pre>'
        '</div>' % (L7, LOGS, LOGS))
PLAIN = ("Status\n\n* the fix is in PR 7 (%s)\n* logs: %s\n\n1. stop svc_a\n2. start it\n\nrun --now\n" % (L7, LOGS))
WIKI_ALL = ("h2. Status\n\n* the *fix* is in [PR 7|%s]\n* logs: [%s|%s|smart-link]\n\n# stop {{svc_a}}\n# start it\n\n"
            "{code:sh}\nrun --now\n{code}\n" % (L7, LOGS, LOGS))


def compare(approved, readback, mentions=None):
    """What the kit says about a read-back; same_text alone on a version without reasons."""
    if hasattr(jira, "compared"):
        return jira.compared(approved, readback, mentions)
    return "match" if jira.same_text(approved, readback, mentions) else "differs"


class ReadBackFormats(unittest.TestCase):
    FORMATS = (("ADF", json.dumps(ADF)), ("ADF as a dict", ADF), ("HTML", HTML), ("plain", PLAIN), ("wiki", WIKI_ALL),
               ("Markdown", DRAFT), ("Markdown with *", DRAFT.replace("\n- ", "\n* ")),
               ("a REST comment with ADF", json.dumps({"id": "7", "author": {"displayName": "Sam"}, "body": ADF})),
               ("a REST comment with wiki", json.dumps({"id": "7", "body": WIKI_ALL})))

    def test_the_same_wording_matches_in_every_format(self):
        for name, said in self.FORMATS:
            with self.subTest(name):
                self.assertEqual(compare(DRAFT, said), "match")

    def test_a_changed_missing_or_added_word_or_link_differs_in_every_format(self):
        for name, said in self.FORMATS:
            as_text = said if isinstance(said, str) else json.dumps(said)
            for what, old, new in (("changed word", "fix", "cause"), ("missing word", "start it", "start"),
                                   ("added word", "start it", "start it again"), ("changed link", L7, L7 + "1"),
                                   ("changed bare link", LOGS, LOGS + "2"), ("changed label", "PR 7", "PR 9")):
                with self.subTest(name, what=what):
                    self.assertIn(old, as_text)
                    changed = as_text.replace(old, new)
                    self.assertEqual(compare(DRAFT, changed if isinstance(said, str) else json.loads(changed)), "differs")

    def test_an_added_or_dropped_link_differs(self):
        card = {"type": "inlineCard", "attrs": {"url": "https://example.com/added"}}
        media = {"type": "mediaSingle", "content": [{"type": "media", "attrs": {"id": "x", "type": "file"}}]}
        status = para({"type": "status", "attrs": {"text": "DONE"}})
        for name, said in (("ADF card", doc(*ADF["content"], para(card))), ("ADF image", doc(*ADF["content"], media)),
                           ("ADF status", doc(*ADF["content"], status)),
                           ("HTML link on old words", HTML.replace("start it", '<a href="https://example.com/x">start it</a>')),
                           ("HTML image", HTML + '<p><img src="https://example.com/x.png"></p>'),
                           ("HTML dropped link", HTML.replace('<a href="%s" class="external-link" rel="nofollow noreferrer">'
                                                              'PR 7</a>' % L7, "PR 7")),
                           ("wiki", WIKI_ALL + "[x|https://example.com/added]")):
            with self.subTest(name):
                self.assertEqual(compare(DRAFT, said), "differs")

    def test_a_link_that_is_gone_or_new_on_the_same_words_in_every_format(self):
        new = "https://example.com/new"
        adf = json.dumps(ADF)
        mark = json.dumps(txt("PR 7", L7)), json.dumps(txt("PR 7"))
        word = json.dumps(txt("start it")), json.dumps(txt("start it", new))
        for name, said, gone, added in (
                ("ADF", adf, mark, word),
                ("wiki", WIKI_ALL, ("[PR 7|%s]" % L7, "PR 7"), ("start it", "[start it|%s]" % new)),
                ("Markdown", DRAFT, ("[PR 7](%s)" % L7, "PR 7"), ("start it", "[start it](%s)" % new)),
                ("plain", PLAIN, (" (%s)" % L7, ""), ("start it", "start it (%s)" % new)),
                ("a bare link, plain", PLAIN, (LOGS, ""), ("start it", "start it " + new))):
            for what, (old, now) in (("gone", gone), ("added", added)):
                with self.subTest(name, what=what):
                    self.assertIn(old, said)
                    # text that keeps the label can't say where it went, so it names the link
                    unsure = what == "gone" and name in ("wiki", "Markdown", "plain")
                    self.assertEqual(compare(DRAFT, said.replace(old, now)), "links" if unsure else "differs")

    def test_plain_text_without_a_links_address_is_not_passed(self):
        gone = PLAIN.replace(" (%s)" % L7, "")
        self.assertEqual(compare(DRAFT, gone), "links")
        self.assertEqual(compare(DRAFT, gone.replace("fix", "cause")), "differs")
        self.assertEqual(compare("No links here.", "No links here."), "match")

    def test_what_cannot_be_parsed_names_its_format(self):
        for said, code in ((json.dumps(ADF)[:-9], "format-json"), ('{"some": "thing"}', "format-json"),
                           (HTML[:-9], "format-html"), (HTML[:HTML.index("external")], "format-html")):
            with self.subTest(said=said[-30:]):
                self.assertEqual(compare(DRAFT, said), code)
        for code, says in (("format-json", "JSON"), ("format-html", "HTML"), ("format-text", "UTF-8")):
            self.assertIn(says, jira.READBACK[code])
            self.assertNotIn("differs", jira.READBACK[code])
        self.assertEqual(compare(DRAFT, "  \n"), "failed")

    def test_each_markup_change_jira_makes(self):
        url = "https://example.com/a"
        key_link = '<a href="https://jira.example.com/browse/ABC-2" class="issue-link" data-issue-key="ABC-2">%s</a>'
        for name, approved, said, want in (
                ("bare link as [url|url]", "See %s now" % url, "See [%s|%s] now" % (url, url), "match"),
                ("bare link as [url](url)", "See %s now" % url, "See [%s](%s) now" % (url, url), "match"),
                ("smart link", "See %s now" % url, "See [%s|%s|smart-link] now" % (url, url), "match"),
                ("smart card", "See %s now" % url, "See [%s|%s|smart-card] now" % (url, url), "match"),
                ("smart embed", "See %s now" % url, "See [%s|%s|smart-embed] now" % (url, url), "match"),
                ("two addresses", "See %s now" % url, "See [%s|%s2] now" % (url, url), "differs"),
                ("ADF card of a bare link", "See %s now" % url,
                 doc(para(txt("See "), {"type": "inlineCard", "attrs": {"url": url}}, txt(" now"))), "match"),
                ("numbers dropped", "1. one\n2. two", "# one\n# two", "match"),
                ("a number changed", "1. one\n2. two", "1. one\n3. two", "differs"),
                ("a number that is no list", "In 2024. one", "In . one", "differs"),
                ("code language dropped", "```java\nx()\n```", "{code}\nx()\n{code}", "match"),
                ("HTML entities", "a & b < c", "<p>a &amp; b &lt; c</p>", "match"),
                ("an issue key made a link", "See ABC-2", "<p>See %s</p>" % (key_link % "ABC-2"), "match"),
                ("another key under it", "See ABC-2", "<p>See %s</p>" % (key_link % "ABC-3"), "differs"),
                ("HTML frame", "See it", '<p>See it</p><iframe src="https://example.com/x"></iframe>', "differs"),
                ("text that shows tags", "Use `<p>` here", "Use {{<p>}} here", "match")):
            with self.subTest(name):
                self.assertEqual(compare(approved, said), want)

    def test_a_mention_in_html_is_its_account(self):
        people = ["Sam Roe=accountid:acc-1"]
        page = '<p>Ask <a href="https://jira.example.com/people/%s" data-account-id="%s">@Sam Roe</a> now</p>'
        for who, want in (("acc-1", "match"), ("acc-2", "differs")):
            self.assertEqual(jira.compared("Ask @Sam Roe now", page % (who, who), people), want)
        self.assertEqual(jira.compared("Ask @Sam Roe now", "<p>Ask @Sam Roe now</p>", people), "differs")


if __name__ == "__main__":
    unittest.main(verbosity=2)

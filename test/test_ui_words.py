#!/usr/bin/env python3
"""Which lines count as an answer to a call (lib/fleet_ui_words.py, docs/ui/api-v1.md, "Answers").
Run: python3 -m unittest test.test_ui_words -v"""
import itertools
import os
import re
import sys
import unicodedata
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "lib"))
import fleet_decide_queue as queue  # noqa: E402
import fleet_ui_words as words  # noqa: E402

PLAIN = ("yes", "ship it after lunch", "use the second one, but only for 3 days", "send it to the other lane first",
         "ask again at 17:30", "the sender was 3 hours late", "Zoë says 5 is fine", "はい、2番目で", "да, вторая", "👍 👩‍💻", "weekend 3 works",
         "resend later", "a < b & c > d", "it's $5, not 50%", "only 2 of 3", "n", "end 3 of the 4 trials", "/tmp/x is fine", "! no",
         "option 2, send it to Ana for review", "after 17:30 send the reminder", "please send that one", "send them 2 reminders, a day apart",
         "send two reminders", "v2. Send the summary to Ana", "it's end 3 of the list that is wrong", "3: send", "send the third", "Send the message first, then close it",
         "Send this first.", "send the draft first", "Send no one.", "вариант 2", "версия 3", "2 вариант")
NEVER = ("send 3", "SEND 3b", "Send\t3", "ſend 3", "send３", "s e n d 3", "s.e.n.d 3", "send #3", "send no. 3", "send card 3", "send draft 3",
         "yes, send 3", "ok: send 3 please", "send 3 send 4", "sending 3", "resend 3", "5end 3", "s3nd 3", "$end 3", "ｓｅｎｄ 3", "𝐬𝐞𝐧𝐝 𝟑", "ⓢⓔⓝⓓ ③",
         "ѕеnd 3", "sεnd 3", "śénd 3", "s\u0336end 3", "se\u200bnd 3", "s\u00adend 3", "send\u200b3", "send\u00a03", "send\u20033", "send\u30003",
         "send ²", "send ٣", "send three", "sжnd 3", "send one", "send-3", "send_3", "send(3)", "sEnD nUmBeR 3", "🅂🄴🄽🄳 3",
         "🅢🅔🅝🅓 3", "🆂🅴🅽🅳 3", "s\u3164end 3", "send3b", "sендd 3".replace("нд", "n"))
ODD = ("a\nb", "a\rb", "a\x1b[31m", "a\x00", "a\x7f", "a\x85b", "a\x1cb", "a\u2028b", "a\u2029b", "a\u202eb", "a\u2066b", "a\u200fb", "a\ud800")
JOINS = (" ", "\t", "\u00a0", "\u2003", "\u202f", "\u3000", "\u200b", "\u2060", "-", ".", ": ", " # ", " no. ")


class TestWords(unittest.TestCase):
    def test_a_letter_and_own_words_are_answers(self):
        for line in ["12a", "12a 13b", "9999z"] + ["Q12: " + t for t in PLAIN]:
            self.assertIsNone(words.why_not(line), line)

    def test_anything_else_is_not(self):
        for line in ("", " ", "a", "12", "12A", "12a ", " 12a", "12a  13b", "12a, 13b", "12ab", "12а", "１２a", "Q12", "Q12:", "Q12: ", "Q12:x", "q12: x",
                     "12: x", "Q1٢: x", "send 3", "/clear", "!ls", "hello", "Q12 a", "x Q12: y"):
            self.assertIsNotNone(words.why_not(line), repr(line))

    def test_lines_that_are_refused(self):
        for text in NEVER:
            self.assertTrue(words.send_words(text), ascii(text))
            for line in ("Q12: " + text, "Q12: well then, " + text, "Q12: " + text + ", and go on"):
                self.assertEqual(words.why_not(line), words.ODD if "\t" in text else words.SEND, ascii(text))
        for text in ODD:
            self.assertEqual(words.why_not("Q12: " + text), words.ODD, ascii(text))

    def test_the_word_alone_on_the_last_line(self):
        for text in ("send", " SEND: ", "ok\nsend\n", "s e n d", "\u017fend", "5end", "\u0455end\n\u200b\n"):
            self.assertTrue(words.send_alone(text), ascii(text))
        for text in ("", "\n", "Tell me what to send.", "please send the draft", "a godsend", "send\nit on", "sender", "send it", "resend", "Sending.", "Send the draft.", "the one to send no.", "send no."):
            self.assertFalse(words.send_alone(text), ascii(text))

    def test_a_line_that_starts_with_an_exclamation_mark(self):
        for text in ("!ls", " !ls", "ok\n!ls", "\uff01ls", "\u200b!ls", "\u00a0!ls", "!"):
            self.assertTrue(words.shell_line(text), ascii(text))
        for text in ("ok!", "no! 2", "a\nb!", "", "\n"):
            self.assertFalse(words.shell_line(text), ascii(text))

    def test_every_letter_that_folds_to_one_of_the_word(self):
        """Every character that Python's own matching or folding reads as s, e, n or d, in its place."""
        checked = 0
        for n in range(sys.maxunicode + 1):
            c = chr(n)
            if n in range(0xD800, 0xE000):
                continue
            flat = "".join(x for x in unicodedata.normalize("NFKD", c).casefold() if not unicodedata.combining(x))
            for i, plain in enumerate("send"):
                if flat == plain or re.fullmatch(plain, c, re.I):
                    checked += 1
                    self.assertTrue(words.send_words("send"[:i] + c + "send"[i + 1:] + " 3"), ascii(c))
        self.assertGreater(checked, 100)

    def test_every_part_of_an_answer_reads_as_words(self):
        """Whatever run of words is cut out of an answer that may go, the desk's own pattern does not take it."""
        passed = 0
        heads, tails = ("", "ok ", "x\u00a0", "(", "1 "), ("", " please", ".", " 4", "b")
        forms = ("send", "Send", "ſend", "ｓend", "sends", "sen d", "end", "se\u200bnd", "senд")
        for head, form, join, number, tail in itertools.product(heads, forms, JOINS, ("3", "3b", "３", "x", ""), tails):
            text = (head + form + join + number + tail).strip()
            if not text or words.why_not("Q12: " + " ".join(text.split())) is not None:
                continue
            passed += 1
            for view in (text, unicodedata.normalize("NFKC", text)):
                bits = [b for b in re.split(r"([\W_]+)", view) if b]
                for i, k in itertools.combinations(range(len(bits) + 1), 2):
                    cut = "".join(bits[i:k]).strip()
                    self.assertIsNone(re.fullmatch(queue.SEND, cut, re.I), ascii(text))
                    self.assertIsNone(queue.several_sends(cut), ascii(text))
        self.assertGreater(passed, 200)


if __name__ == "__main__":
    unittest.main()

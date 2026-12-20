#!/usr/bin/env python3
"""Type a text of any length into a Claude Code input box, whole and once (issue #998).

  send(tmux, mesh, pane, name, text, submit, size, send_piece)   raises NotSent(why) when the text was not sent

Claude Code (2.1.353, measured) shows a paste of more than 800 characters, or of 4 or more lines, as
`[Pasted text #N +L lines]`, and hands the model that text inside a <pasted_content> tag: not what the person typed. So
the text goes in as small bracketed pastes, each under both limits, and after each one the box must read back as our
text so far and nothing else. The box is read between its own rules, so blank lines and any number of wrapped rows
count; when it is taller than the pane shows, the rows on screen must be the end of our text and cover the new piece
plus some of the one before. Every piece is checked, so a key typed by a person in between can't scroll out of sight.

Enter goes only after the last check, and the box must empty after it. A send that stops takes our own text back out
with counted Backspaces: they queue behind the pastes in the pane's input, so a paste drawn late is removed too. A
person's key that landed before or after a piece stays in the box. Python 3.9+ stdlib only."""
import re
import time

PIECE_CHARS = 300  # well under Claude Code's 800
PIECE_NEWLINES = 2  # 3 lines; the 4th makes it a placeholder
ECHO_SEC = 3.0  # seconds for a piece to show in the box
SUBMIT_SEC = 8.0  # seconds after Enter for the box to let go of our text
CLEAR_SEC = 4.0  # seconds for the Backspaces to show
ARROWS = (150, 61, 7)  # arrow keys per batch (3 bytes each); the odd sizes tell the end from a chance same column
MOVE_SEC = 0.5  # seconds for a batch of arrow keys to show
STILL_SEC = 0.4  # the box must read the same for this long before our text is taken out from around a person's keys
TRIES = 3  # attempts when keys are eaten and the box was emptied again
POLL = 0.03
MIN_OVERLAP = 8  # characters of the earlier text that must show above a new piece in a scrolled box
_CHIP = re.compile(r"\[Pastedtext#\d+(?:\+\d+lines?)?\]")
_CONTROL = re.compile("[\x00-\x08\x0b-\x1f\x7f-\x9f]")  # an ESC could end the bracketed paste early


class NotSent(Exception):
    """The text was not sent. str() is one plain sentence or two for the person who typed it."""


class MaybeSent(NotSent):
    """Enter was pressed and the box did not show that Claude took it: it may still have gone, just late."""


def clean(text):
    """The text as it can be typed: one kind of line end, no control characters, no blank lines around it (Claude
    Code drops those itself), a tab as the 4 spaces Claude Code makes of it. A last backslash
    gets a space after it: before Enter it would mean "new line"."""
    text = _CONTROL.sub("", text.replace("\r\n", "\n").replace("\r", "\n"))
    text = text.replace("\t", "    ").strip("\n").rstrip()
    return text + " " if text.endswith("\\") else text


def pieces(text, cols, rows):
    """text cut into pastes that stay under Claude Code's placeholder limits and fit in a part of the pane."""
    most = max(40, min(PIECE_CHARS, (cols - 6) * max(2, rows // 5)))
    out, i = [], 0
    while i < len(text):
        j, seen = i, 0
        while j < len(text) and j - i < most:
            if text[j] == "\n":
                if seen == PIECE_NEWLINES:
                    break
                seen += 1
            j += 1
        # never cut inside one drawn character
        while j < len(text) and (_joins(text[j]) or text[j - 1] == "\u200d") and j - i > 1:
            j -= 1
        out.append(text[i:j])
        i = j
    return out


def _joins(ch):
    import unicodedata
    return bool(unicodedata.combining(ch)) or ch in "\u200d\ufe0e\ufe0f" or 0x1F3FB <= ord(ch) <= 0x1F3FF


def steps(text):
    """How many cursor steps Claude Code takes over text: one per drawn character (measured: skin tones, joined emoji,
    flags, accents). None when it holds marks whose steps were not measured."""
    import unicodedata
    n, flag, joined = 0, False, False
    for ch in text:
        o = ord(ch)
        if _joins(ch):
            if unicodedata.combining(ch) and not 0x300 <= o <= 0x36F:
                return None
            joined = ch == "\u200d"
            continue
        if unicodedata.category(ch)[0] == "M" or 0x1100 <= o <= 0x11FF or 0xE0000 <= o <= 0xE007F:
            return None
        if joined or (flag and 0x1F1E6 <= o <= 0x1F1FF):  # the second half of a joined emoji or of a flag
            flag = joined = False
            continue
        flag = 0x1F1E6 <= o <= 0x1F1FF
        n += 1
    return n


class Box(object):
    """One read of the input box: cells [(char, row, col)] without blanks, for the solid text and for all of it."""

    def __init__(self, solid, every, cut, cursor):
        self.solid, self.every, self.cut, self.cursor = solid, every, cut, cursor

    def views(self):
        return (self.solid, self.every)


def read(mesh, pane):
    """The Box at the cursor, or None when the pane shows no input box (a dialog, another screen, no pane)."""
    got = mesh._read_screen(pane)
    if got is None or got[0] is None or got[3]:
        return None
    return parse(mesh, *got[:3])


def parse(mesh, screen, cx, cy):
    lines = screen.split("\n")
    if not 0 <= cy < len(lines):
        return None
    rows = [mesh.screen_cells(ln) for ln in lines]
    plain = [mesh._plain(r) for r in rows]
    first, cut, prompt = None, False, False
    for r in range(cy, -1, -1):
        t = plain[r].strip()
        if t[:1] in mesh.PROMPT_GLYPHS and len(plain[r]) - len(plain[r].lstrip()) <= 1:  # text rows are indented by 2
            first, prompt = r, True
            break
        if plain[r][:1] == "!" and plain[r][1:2].strip() == "":  # shell mode: the text's "!" is drawn as the prompt
            first = r
            break
        if plain[r][:1] == "\u2500":
            if not mesh._SCROLLED_TOP.match(t):
                return None
            first, cut = r + 1, True
            break
    if first is None:  # the box is taller than the pane: its first rows are above the screen
        first, cut = 0, True
    end = next((r for r in range(cy + 1, len(lines)) if plain[r][:1] == "\u2500" and mesh._is_rule(plain[r])), None)
    if end is None:
        if cut:
            return None
        end = len(lines)
    solid, every = [], []
    for r in range(first, end):
        col, glyph = 0, prompt and r == first
        for ch, dim, width in rows[r]:
            if not ch.isspace():
                if glyph:
                    glyph = False
                else:
                    every.append((ch, r, col))
                    if not dim:
                        solid.append((ch, r, col))
            col += width
    return Box(solid, every, cut, (cx, cy))


def _text(cells):
    return "".join(c[0] for c in cells)


def holds(box, before, piece, squash):
    """True when the box holds before + piece and nothing else (as far as it shows, and it shows enough)."""
    want, new = squash(before + piece), squash(piece)
    for cells in box.views():
        b = _text(cells)
        if b == want:
            return True
        if box.cut and b and want.endswith(b) and len(b) >= min(len(want), len(new) + MIN_OVERLAP):
            return True
    return False


def foreign(box, before, piece, squash):
    """(text, where): what a person typed at the edge of our text, or None when the two can't be told apart.
    where: "after" our text, or "between" `before` and the piece. Text that repeats itself can match in both places,
    so the reading with the fewest keys that are not ours wins, and a tie is None."""
    old, new = squash(before), squash(piece)
    for cells in box.views():
        b, hits = _text(cells), []
        for where, head, tail in (("after", old + new, ""), ("between", old, new)):
            stop = len(b) - len(tail)
            if not b.endswith(tail):
                continue
            if not box.cut:
                if b.startswith(head) and stop > len(head):
                    hits.append((stop - len(head), stop, where))
                continue
            n = next((n for n in range(1, min(stop - MIN_OVERLAP, stop // 2) + 1) if head.endswith(b[:stop - n])), None)
            if n:
                hits.append((n, stop, where))
        hits.sort()
        if hits and (len(hits) == 1 or hits[0][0] < hits[1][0]):
            n, stop, where = hits[0]
            return b[stop - n:stop], where
    return None


class Typing(object):
    def __init__(self, tmux, mesh, pane, send_piece):
        self.tmux, self.mesh, self.pane, self.send_piece = tmux, mesh, pane, send_piece
        self.before = self.piece = ""

    def read(self):
        return read(self.mesh, self.pane)

    def wait(self, test, seconds):
        """(True, box) once test(box) holds, else (False, the last box read)."""
        end = time.time() + seconds
        while True:
            box = self.read()
            if test(box):
                return True, box
            if time.time() > end:
                return False, box
            time.sleep(POLL)

    def ours(self, box):
        return box is not None and holds(box, self.before, self.piece, self.mesh._squash)

    def type(self, parts):
        """None once the box holds all of it alone, else why not: "tmux: ..", "lost" or "other"."""
        self.before = self.piece = ""
        for part in parts:
            self.before, self.piece = self.before + self.piece, part
            ok, detail = self.send_piece(part)
            if not ok:
                return "tmux: %s" % detail
            ok, box = self.wait(self.ours, ECHO_SEC)
            if not ok:
                return self.judge(box)
        return None

    def judge(self, box):
        """Why the box is not our text alone: "lost" when nothing but pieces of our text is in it."""
        if box is None:
            return "other"
        sq = self.mesh._squash
        want = sq(self.before + self.piece)
        for cells in box.views():
            b = _text(cells)
            if _CHIP.search(b) and not _CHIP.search(want):
                return "lost" if _CHIP.sub("", b) in want else "other"
            # a few letters that also occur in our text may be a person's: only a longer run of it counts as ours
            if b in want and (not b or b == sq(self.before) or len(b) >= MIN_OVERLAP):
                return "lost"
        return "other"

    def empty(self, box):
        if box is None or box.cut or box.solid:
            return False
        left = _text(box.every)  # Claude draws a typed /command in colour, like its placeholder: ours is not "empty"
        return not left or left not in self.mesh._squash(self.before + self.piece)

    def take_back(self):
        """Take our text out of the box, leaving a person's keys. True once nothing of ours is in it."""
        box = self.settled()
        if box is None:
            return False
        sq, text = self.mesh._squash, self.before + self.piece
        if self.ours(box) or self.judge(box) == "lost":
            self.delete(len(text))
            return self.wait(self.empty, CLEAR_SEC + len(text) / 2000.0)[0]
        hit, last = foreign(box, self.before, self.piece, sq), steps(self.piece)
        if hit is None:
            return False
        keep, where = hit
        between = where == "between"
        if between and last is None:
            return False
        head, tail = (sq(self.before), sq(self.piece)) if between else (sq(text), "")
        full = head + keep + tail
        if head:
            # Step left over the person's keys only (blanks and wrapped rows make their number unsure, so the last steps
            # go one by one) until all that stands before the cursor is ours, then delete that in one go.
            n = (last if between else 0) + (steps(keep) or 0)
            if not self.walk("Right", None, full) or not self.walk("Left", n, full):
                return False
            for _ in range(len(keep) + 20):
                if self.behind(head):
                    break
                if not self.walk("Left", 1, full):
                    return False
            else:
                return False
            self.delete(len(text))
            full = keep + tail
            if not self.wait(lambda b: b is not None and not b.cut and _text(b.every) == full,
                             CLEAR_SEC + len(text) / 2000.0)[0]:
                return False
        if not self.walk("Right", None, full):
            return False
        if between:
            if not self.behind(full):
                return False
            self.delete(last, 0)
        return self.wait(lambda b: b is not None and not b.cut and _text(b.every) == keep, CLEAR_SEC)[0]

    def delete(self, n, spare=50):
        """n Backspaces, and some spare ones (they do nothing at the start of the box), in one tmux call: a key typed
        meanwhile comes after all of them."""
        self.tmux("send-keys", "-t", self.pane, "-N", str(n + spare), "BSpace")

    def walk(self, key, steps_, full):
        """Move the cursor by steps_, or to the end of the box when None. False when the box stops reading as `full`.

        An arrow key is 3 bytes. Hundreds at once reach Claude Code cut in the middle of one, which then lands in the
        box as text (seen live), so each batch fits one read and the next waits until the box has drawn it. Above the
        top of the pane only the cursor's column shows, and a batch can end on the column it began at."""
        def look(b):
            return None if b is None else (_text(b.every), b.cut, b.cursor)
        box, left, same = self.read(), steps_, 0
        while same < len(ARROWS) if left is None else left > 0:
            n = ARROWS[same] if left is None else min(left, ARROWS[0])
            was = look(box)
            self.tmux("send-keys", "-t", self.pane, "-N", str(n), key)
            moved, box = self.wait(lambda b: look(b) != was, MOVE_SEC)
            while moved:  # drawn to the end: two reads alike
                time.sleep(POLL)
                now = self.read()
                if look(now) == look(box):
                    break
                box = now
            if box is None or _text(box.every) not in full:
                return False
            same = 0 if moved else same + 1
            if left is not None:
                left -= n
        return True

    def behind(self, head):
        """True when the cursor stands right behind `head` (as far as the box shows)."""
        box = self.read()
        if box is None:
            return False
        x, y = box.cursor
        seen = "".join(ch for ch, r, c in box.every if (r, c) < (y, x))
        return head.endswith(seen) and len(seen) >= MIN_OVERLAP if box.cut else seen == head

    def settled(self):
        """The box once it has read the same for STILL_SEC (nobody is typing in it), or None."""
        def key(b):
            return None if b is None else (_text(b.every), b.cut, b.cursor)
        box, since, end = self.read(), time.time(), time.time() + CLEAR_SEC
        while time.time() < end:
            time.sleep(POLL)
            now = self.read()
            if key(now) != key(box):
                box, since = now, time.time()
            elif time.time() - since >= STILL_SEC:
                return box
        return None

    def let_go(self, box):
        """After Enter: True once the box no longer holds our text."""
        return box is None or (not self.ours(box) and self.judge(box) != "lost") or self.empty(box)


def _left(taken):
    return "" if taken else " Part of your text may still be in its input box; clear it there before you send again."


def send(tmux, mesh, pane, name, text, submit, size, send_piece):
    """Type text into the empty Claude box of `pane` and press Enter when submit is true. The caller holds the pane
    lock and has seen the box empty. tmux(*args) -> (ok, detail); send_piece(text) -> (ok, detail);
    size (cols, rows)."""
    text = clean(text)
    if not text.strip():
        raise NotSent("There is nothing to type once control characters are taken out.")
    parts = pieces(text, *size)
    run = Typing(tmux, mesh, pane, send_piece)
    for attempt in range(1, TRIES + 1):
        why = run.type(parts)
        if why is None:
            break
        taken = run.take_back()
        mesh.log("ui input %s: attempt %d stopped after %d of %d characters (%s); %s" % (
            pane, attempt, len(run.before + run.piece), len(text), why,
            "our text taken back" if taken else "our text could not be taken back"))
        if why == "other":
            raise NotSent("Something else was typed into %s's input box at the same moment, so Enter was not pressed.%s"
                          % (name, _left(taken)))
        if why.startswith("tmux") or not taken:
            raise NotSent("%s's input box did not take the whole text, so Enter was not pressed.%s"
                          % (name, _left(taken)))
    else:
        raise NotSent("%s's input box lost part of the text %d times, so Enter was not pressed." % (name, TRIES))
    if not submit:
        return
    ok, detail = tmux("send-keys", "-t", pane, "Enter")
    if ok and run.wait(run.let_go, SUBMIT_SEC)[0]:
        return
    taken = run.take_back()
    mesh.log("ui input %s: Enter did not send %d characters (%s); %s" % (
        pane, len(text), detail, "taken back" if taken else "could not be taken back"))
    raise MaybeSent("%s did not react to Enter, so this may or may not have been sent. "
                    "Check the lane before you send it again.%s"
                    % (name, _left(taken)))

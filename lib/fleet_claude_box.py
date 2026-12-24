#!/usr/bin/env python3
"""Type a text of any length into a Claude Code or Codex input box, whole and once (issues #998, #1001).

  send(tmux, mesh, pane, name, text, submit, size, send_piece, ...)   raises NotSent(why) when the text was not sent

Claude Code (2.1.353, measured) shows a paste of more than 800 characters, or of 4 or more lines, as
`[Pasted text #N +L lines]`, and hands the model that text inside a <pasted_content> tag: not what the person typed. So
the text goes in as small bracketed pastes, each under both limits, and after each one the box must read back as our
text so far and nothing else. The box is read between its own rules, so blank lines and any number of wrapped rows
count; when it is taller than the pane shows, the rows on screen must be the end of our text and cover the new piece
plus some of the one before. Every piece is checked, so a key typed by a person in between can't scroll out of sight.

Enter goes only after the last check, and the box must empty after it. A send that stops takes our own text back out
with counted Backspaces: they queue behind the pastes in the pane's input, so a paste drawn late is removed too. A
person's key that landed before or after a piece stays in the box.

Codex (0.177.4, measured) draws the same kind of box between two rules, and Backspace and the arrow keys count the same.
Its placeholder is `[Pasted Content N chars]`, over 1000 characters. It takes fast typed keys for a paste, and an Enter
right behind them for a new line (0 of 12 sent); behind a bracketed paste the Enter sends (12 of 12). When its box is
taller than the pane allows, the first row on screen keeps the `\u203a` and ends in a dim arrow.

Pictures (issue #1018) go first, each path as a paste of its own: both CLIs turn it into `[Image #N]` and load the file
(measured: png, jpg, gif, webp, 6 MB). N counts on over a Claude session and starts again in Codex, so it is read, not
guessed. A path that stays a path was not taken. One Backspace removes a chip or only the blank behind it. Python 3.9+
stdlib only."""
import re
import time

PIECE_CHARS = 300  # well under Claude Code's 800 and Codex's 1000
PIECE_NEWLINES = 2  # 3 lines; the 4th makes it a placeholder
ECHO_SEC = 3.0  # seconds for a piece to show in the box
SUBMIT_SEC = 8.0  # seconds after Enter for the box to let go of our text
PICTURE_SEC = 10.0  # seconds for a pasted picture path to become [Image #N]
CLEAR_SEC = 4.0  # seconds for the Backspaces to show
ARROWS = (150, 61, 7)  # arrow keys per batch (3 bytes each); the odd sizes tell the end from a chance same column
MOVE_SEC = 0.5  # seconds for a batch of arrow keys to show
STILL_SEC = 0.4  # the box must read the same for this long before our text is taken out from around a person's keys
MIN_ROWS = 6  # rows a pane needs for Claude Code to draw its box at all (issue #1019)
TRIES = 3  # attempts when keys are eaten and the box was emptied again
POLL = 0.03
MIN_OVERLAP = 8  # characters of the earlier text that must show above a new piece in a scrolled box
_CHIP = re.compile(r"\[Pasted(?:text#\d+(?:\+\d+lines?)?|Content\d+chars)\]")
_IMAGE = re.compile(r"\[Image#\d+\]")
_CONTROL = re.compile("[\x00-\x08\x0b-\x1f\x7f-\x9f]")  # an ESC could end the bracketed paste early


LEFT = " Part of your text may still be in its input box; clear it there before you send again."


class NotSent(Exception):
    """The text was not sent. str() is one plain sentence or two for the person who typed it."""

    @property
    def left(self):
        """Some of the text may still be in the box, or on its way there."""
        return isinstance(self, Undrawn) or LEFT in str(self)


class Skipped(NotSent):
    """The caller's still() said the text is no longer wanted, so Enter was not pressed."""


class Undrawn(NotSent):
    """A piece went out and the box did not show it, or would not give it back: it may still be on its way."""


class MaybeSent(NotSent):
    """Enter was pressed and the box did not show that the CLI took it: it may still have gone, just late."""


def clean(text):
    """The text as it can be typed: one kind of line end, no control characters, no blank lines around it (Claude
    Code drops those itself), a tab as the 4 spaces Claude Code makes of it. A last backslash
    gets a space after it: before Enter it would mean "new line"."""
    text = _CONTROL.sub("", text.replace("\r\n", "\n").replace("\r", "\n"))
    text = text.replace("\t", "    ").strip("\n").rstrip()
    return text + " " if text.endswith("\\") else text


def pieces(text, cols, rows):
    """text cut into pastes that stay under Claude Code's placeholder limits and fit in a part of the pane."""
    # Claude Code shows about rows / 2 - 5 rows of a long box (measured: 3 of 14, 4 of 18, 7 of 24): a piece has to show
    # whole, with some of the text before it, or it can't be checked
    fit = max(1, min(rows // 5, rows // 2 - 7))
    most = max(20, min(PIECE_CHARS, (cols - 6) * fit))
    low = fit < 4  # a few short lines fill such a box: each line and each line break goes on its own (see holds)
    out, i = [], 0
    while i < len(text):
        j, seen = i, 0
        while j < len(text) and j - i < most:
            if text[j] == "\n":
                if seen == PIECE_NEWLINES or (low and j > i):
                    break
                seen += 1
            j += 1
            if low and text[j - 1] == "\n":
                break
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
    """One read of the input box: cells [(char, row, col)] without blanks, for the solid text and for all of it.
    ruled: the rule under the box shows, so the cells end where the box does."""

    def __init__(self, solid, every, cut, cursor, ruled=False):
        self.solid, self.every, self.cut, self.cursor, self.ruled = solid, every, cut, cursor, ruled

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
    ruled = end is not None
    if not ruled:
        if cut:
            return None
        end = len(lines)
    for r, arrow in ((first, "\u2191"), (end - 1, "\u2193")):  # Codex's dim "more rows" arrows at the end of a row
        at = next((i for i in range(len(rows[r]) - 1, -1, -1) if not rows[r][i][0].isspace()), None)
        if at is not None and rows[r][at][0] == arrow and rows[r][at][1]:
            rows[r] = rows[r][:at]
            cut = cut or r == first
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
    return Box(solid, every, cut, (cx, cy), ruled)


def _text(cells):
    return "".join(c[0] for c in cells)


def holds(box, before, piece, squash):
    """True when the box holds before + piece and nothing else (as far as it shows, and it shows enough)."""
    want, new = squash(before + piece), squash(piece)
    # A piece that starts a row: a person's keys before it would be on that same row, in sight with the piece. Else some
    # of the text before it has to show: 8 characters, or 3 that don't repeat (a person's "e" after "eee" looks like ours).
    starts_row = before.endswith("\n")
    for cells in box.views():
        b = _text(cells)
        if b == want:
            return True
        if not box.cut or not want.endswith(b) or len(b) < len(new):
            continue
        over = b[:len(b) - len(new)]
        if starts_row or len(over) >= MIN_OVERLAP or (
                len(over) >= 3 and all(over[p:] != over[:-p] for p in range(1, len(over)))):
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
            if not b.endswith(tail) or (where == "between" and not new):  # a piece of blanks has no two sides to tell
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


class Picture(str):
    """A part that is the path of a picture, as it is typed."""


class Typing(object):
    def __init__(self, tmux, mesh, pane, send_piece, vim=False, late=0):
        self.tmux, self.mesh, self.pane, self.send_piece = tmux, mesh, pane, send_piece
        self.vim, self.late = vim, late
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
        """None once the box holds all of it alone, else why not: "tmux: ..", "lost", "slow" or "other"."""
        self.before = self.piece = ""
        for part in parts:
            self.before, self.piece = self.before + self.piece, part
            if isinstance(part, Picture):
                why = self.picture(part)
                if why:
                    return why
                continue
            ok, detail = self.send_piece(part)
            if not ok:
                return "tmux: %s" % detail
            ok, box = self.wait(self.ours, ECHO_SEC)
            if not ok and self.late > ECHO_SEC and self.undrawn(box):  # a busy screen: wait for it, don't type again
                if not self.wait(lambda b: not self.undrawn(b), self.late - ECHO_SEC)[0]:
                    return "slow"
                ok, box = self.wait(self.ours, ECHO_SEC)
            if not ok:
                return self.judge(box)
        return None

    def picture(self, path):
        """Paste one picture's path and wait for its chip, which then counts as our text. None, or why not: "path" when
        it stayed a path."""
        had = len(_IMAGE.findall(self.before))

        def chip(box):
            for cells in box.views() if box else ():
                got = _IMAGE.findall(_text(cells))
                if len(got) > had:
                    return got[had]
        ok, detail = self.send_piece(path)
        if not ok:
            return "tmux: %s" % detail
        ok, box = self.wait(chip, PICTURE_SEC)
        if not ok:
            return "path" if self.ours(box) else "slow" if self.undrawn(box) else self.judge(box)
        self.piece = Picture(chip(box))
        return None if self.ours(box) else self.judge(box)

    def undrawn(self, box):
        """True while the box still reads as it did before the last piece."""
        sq = self.mesh._squash
        if box is None:
            return False
        want = sq(self.before)
        return any(_text(v) == want or (box.cut and want.endswith(_text(v))) for v in box.views())

    def normal(self):
        """True when the pane is a Claude Code box in vim NORMAL mode."""
        got = self.mesh._read_screen(self.pane) if self.vim else None
        return bool(got) and got[0] is not None and self.mesh._vim_normal(got[0], got[2])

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
        sq, text, normal = self.mesh._squash, self.before + self.piece, self.normal()
        if self.ours(box) or self.judge(box) == "lost":
            if normal:  # there Backspace only moves; a pasted text leaves the cursor in its last row
                self.tmux("send-keys", "-t", self.pane, "A")
            self.delete(len(text))
            taken = self.wait(self.empty, CLEAR_SEC + len(text) / 2000.0)[0]
            if normal and taken and not self.normal():
                self.tmux("send-keys", "-t", self.pane, "Escape")  # INSERT shows in the footer: back to NORMAL
            return taken
        if normal:
            return False
        hit, last = foreign(box, self.before, self.piece, sq), steps(self.piece)
        if hit is None:
            return False
        keep, where = hit
        between = where == "between"
        if between and (last is None or isinstance(self.piece, Picture)):  # a chip is not one Backspace per character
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
    return "" if taken else LEFT


def send(tmux, mesh, pane, name, text, submit, size, send_piece, vim=False, still=None, late=0,
         pictures=()):
    """Type text into the empty Claude or Codex box of `pane` and press Enter when submit is true. The caller holds the
    pane lock and has seen the box empty. tmux(*args) -> (ok, detail); send_piece(text) -> (ok, detail), a bracketed
    paste; size (cols, rows); vim: a Claude pane, whose box may be in vim mode; still(): asked before Enter, False
    takes the text back (Skipped); late: seconds a box that draws nothing at all is waited for; pictures: paths as they
    are typed, put before the text."""
    text = clean(text)
    if not text.strip() and not pictures:
        raise NotSent("There is nothing to type once control characters are taken out.")
    if vim and size[1] < MIN_ROWS:  # nothing typed there can be read back (issue #1019)
        raise NotSent("%s's pane is too low to show its input box, so nothing was typed. Make the pane taller." % name)
    parts = [Picture(p) for p in pictures] + (pieces(text, *size) if text.strip() else [])
    run = Typing(tmux, mesh, pane, send_piece, vim, late)
    for attempt in range(1, TRIES + 1):
        why = run.type(parts)
        if why is None:
            break
        taken = run.take_back()
        mesh.log("typing into %s: attempt %d stopped after %d of %d characters (%s); %s" % (
            pane, attempt, len(run.before + run.piece), len(text), why,
            "our text taken back" if taken else "our text could not be taken back"))
        if why == "other":
            raise NotSent("Something else was typed into %s's input box at the same moment, so Enter was not pressed.%s"
                          % (name, _left(taken)))
        if why == "path":
            raise NotSent("%s did not take the picture, so nothing was sent.%s" % (name, _left(taken)))
        if why == "slow" or why.startswith("tmux") or not taken:
            raise Undrawn("%s's input box did not take the whole text, so Enter was not pressed.%s"
                          % (name, _left(taken)))
    else:
        raise NotSent("%s's input box lost part of the text %d times, so Enter was not pressed." % (name, TRIES))
    if not submit:
        return
    if still is not None and not still():
        taken = run.take_back()
        raise Skipped("The text is no longer needed, so Enter was not pressed.%s" % _left(taken))
    if still is not None and not run.ours(run.read()):  # still() may take a moment: a person's key since the last look
        taken = run.take_back()
        raise NotSent("Something else was typed into %s's input box at the same moment, so Enter was not pressed.%s"
                      % (name, _left(taken)))
    ok, detail = tmux("send-keys", "-t", pane, "Enter")
    if ok and run.wait(run.let_go, SUBMIT_SEC)[0]:
        return
    taken = run.take_back()
    mesh.log("typing into %s: Enter did not send %d characters (%s); %s" % (
        pane, len(text), detail, "taken back" if taken else "could not be taken back"))
    raise MaybeSent("%s did not react to Enter, so this may or may not have been sent. "
                    "Check the lane before you send it again.%s"
                    % (name, _left(taken)))

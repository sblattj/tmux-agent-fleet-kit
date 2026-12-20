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
STILL_SEC = 0.4  # the box must read the same for this long before our text is taken out from around a person's keys
TRIES = 3  # attempts when keys are eaten and the box was emptied again
POLL = 0.03
MIN_OVERLAP = 8  # characters of the earlier text that must show above a new piece in a scrolled box
_CHIP = re.compile(r"\[Pastedtext#\d+(?:\+\d+lines?)?\]")
_CONTROL = re.compile("[\x00-\x08\x0b-\x1f\x7f-\x9f]")  # an ESC could end the bracketed paste early


class NotSent(Exception):
    """The text was not sent. str() is one plain sentence or two for the person who typed it."""


def clean(text):
    """The text as it can be typed: one kind of line end, no control characters, no blank lines around it (Claude
    Code drops those itself). A last backslash gets a space after it: before Enter it would mean "new line"."""
    text = _CONTROL.sub("", text.replace("\r\n", "\n").replace("\r", "\n")).strip("\n").rstrip()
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
        while j < len(text) and _joins(text[j]) and j - i > 1:  # never cut inside one drawn character
            j -= 1
        out.append(text[i:j])
        i = j
    return out


def _joins(ch):
    import unicodedata
    return bool(unicodedata.combining(ch)) or ch in "\u200d\ufe0e\ufe0f" or 0x1F3FB <= ord(ch) <= 0x1F3FF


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
    """(start, end, where): the cells a person typed at the edge of our text, or None when they can't be told apart.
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
            n = next((n for n in range(1, stop - MIN_OVERLAP + 1) if head.endswith(b[:stop - n])), None)
            if n:
                hits.append((n, stop, where))
        hits.sort()
        if hits and (len(hits) == 1 or hits[0][0] < hits[1][0]):
            n, stop, where = hits[0]
            return cells[stop - n], cells[stop - 1], where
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

    def backspaces(self, text):
        # a tab is drawn as up to 8 blanks; more Backspaces than needed do nothing once the box is empty
        return len(text) + 8 * text.count("\t")

    def take_back(self):
        """Take our text out of the box, leaving a person's keys. True once nothing of ours is in it."""
        box = self.settled()
        if box is None:
            return False
        sq, text = self.mesh._squash, self.before + self.piece
        if self.ours(box) or self.judge(box) == "lost":
            n = self.backspaces(text)
            while n > 0:
                self.tmux("send-keys", "-t", self.pane, "-N", str(min(n, 2000)), "BSpace")
                n -= 2000
            return self.wait(self.empty, CLEAR_SEC + len(text) / 2000.0)[0]
        hit = foreign(box, self.before, self.piece, sq)
        if hit is None or "\t" in text:
            return False
        start, end, where = hit
        if start[1] != end[1]:
            return False
        theirs = [c for c in box.every if c[1] == start[1] and start[2] <= c[2] <= end[2]]
        cmds, t = [], ["send-keys", "-t", self.pane]
        if where == "after":
            if box.cursor[1] != start[1] or box.cursor[0] <= end[2]:
                return False  # the person moved the cursor, or their keys wrapped
            left, mine = box.cursor[0] - start[2], len(text)
        else:
            left, mine = end[2] - start[2] + 1, len(self.before)
            cmds.append(t + ["-N", str(len(self.piece)), "BSpace"])
        if mine:
            cmds += [t + ["-N", str(left), "Left"], t + ["-N", str(mine), "BSpace"], t + ["-N", str(left), "Right"]]
        argv = []
        for c in cmds:
            argv += ([";"] if argv else []) + c
        self.tmux(*argv)  # one tmux call: no key can get in between its commands
        keep = _text(theirs)
        return self.wait(lambda b: b is not None and not b.cut and _text(b.every) in (keep, sq(keep)), CLEAR_SEC)[0]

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
    lock and has seen the box empty. tmux(*args) -> (ok, detail); send_piece(text) -> (ok, detail); size (cols, rows)."""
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
    raise NotSent("%s did not accept Enter.%s" % (name, _left(taken)))

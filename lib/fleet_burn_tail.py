"""What fleet burn took from a transcript, kept for the life of the process (issue #1002).

Transcripts only grow at the end, and the info pane reads the same few hundred every 30 seconds. So each file's parsed
figures stay here with the byte offset they go up to, and the next read starts there. Only what the reader's parse()
returns is kept: times, token counts, ids and names, no message text.

A file is read whole again when anything says it did not just grow: another inode, a smaller size, the same size with
another time, or other bytes just before the offset. A last line without its newline is parsed on each read and never
kept, so a half-written line is read again once it is whole. Entries nobody asked for in KEEP_SECS are dropped.
"""
import os
import time

KEEP_SECS = 1800  # longer than any reader's own period (the weekly figure is worked out every 10 minutes)
CHECK = 256       # bytes before the offset that must still be the same

_kept = {}  # (kind, path) -> [signature, offset, the bytes before it, rows, carry, rows of an unfinished line, last use]


def _sig(st):
    return st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns


def rows(path, kind, parse, carry=None):
    """Every row of the file, oldest first. parse(line, carry) gives (its rows, the new carry); carry is what one line
    hands the next, and must not be changed in place. KIND names the parse, so two readers never share rows.
    Raises OSError like open() does. An entry is replaced, never changed, so two threads can read at once."""
    key, now = (kind, path), time.monotonic()
    e, sig = _kept.get(key), _sig(os.stat(path))
    if e and e[0] == sig:
        e[6] = now
        return e[3] + e[5]
    with open(path, "rb") as f:
        sig = _sig(os.fstat(f.fileno()))
        at, seen, got = 0, b"", []
        if e and e[0][:2] == sig[:2] and sig[2] > e[0][2] and sig[2] >= e[1]:
            f.seek(e[1] - len(e[2]))
            if f.read(len(e[2])) == e[2]:
                at, seen, got, carry = e[1], e[2], list(e[3]), e[4]
        f.seek(at)
        rest = []
        for ln in f:
            new, after = parse(ln, carry)
            if not ln.endswith(b"\n"):
                rest = list(new)
                break
            got.extend(new)
            carry, at = after, at + len(ln)
            seen = ln[-CHECK:] if len(ln) >= CHECK else (seen + ln)[-CHECK:]
    for k, x in list(_kept.items()):
        if now - x[6] > KEEP_SECS:
            _kept.pop(k, None)
    _kept[key] = [sig, at, seen, got, carry, rest, now]
    return got + rest


def whole(path, kind, make):
    """make(path), kept until the file changes at all."""
    key, now = (kind, path), time.monotonic()
    sig = _sig(os.stat(path))
    e = _kept.get(key)
    if e and e[0] == sig:
        e[6] = now
        return e[3]
    got = make(path)
    _kept[key] = [sig, 0, b"", got, None, None, now]
    return got

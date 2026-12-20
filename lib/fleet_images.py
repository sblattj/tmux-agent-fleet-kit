#!/usr/bin/env python3
"""Pictures a person hands to a lane (issue #1018): `fleet send --image` and the Fleet UI's message boxes.

  kind(data)            "png" | "jpg" | "gif" | "webp", told from the bytes alone, or None: no picture, or a cut one
  store(state, blobs)   check them all, then write them; the paths, or Refused (nothing written)
  drop(paths)           take back what store() wrote: the message surely did not go out
  sweep(state)          delete pictures older than KEEP_SEC; store() and the hub's start call it
  typed(path)           the path as it goes into an input box

They are kept in <state>/images (0700), files 0600, under names made here: no name from outside reaches a disk path or a
lane's input box. They stay for KEEP_SEC, since a lane may open one long after the message. Python 3.9+ stdlib only."""
import os
import re
import secrets
import struct
import time

MAX_ONE = 10 * 1024 * 1024
MAX_ALL = 20 * 1024 * 1024
MAX_COUNT = 5
KEEP_SEC = 7 * 86400
FOLDER = "images"
TYPES = "PNG, JPEG, GIF or WebP"
_OURS = re.compile(r"img-\d{8}-\d{6}-[0-9a-f]{12}\.(?:png|jpg|gif|webp)\Z")


class Refused(ValueError):
    """The pictures can't be taken. code: too_many, too_large or not_image; str() is one plain sentence."""

    def __init__(self, code, detail):
        ValueError.__init__(self, detail)
        self.code = code


def kind(data):
    """A cut file is refused too: an agent's API turns it down, after the message has gone out."""
    if data[:8] == b"\x89PNG\r\n\x1a\n":
        return "png" if data[12:16] == b"IHDR" and data.rfind(b"IEND\xaeB`\x82") > 0 else None
    if data[:3] == b"\xff\xd8\xff":
        return "jpg" if data.rfind(b"\xff\xd9") > 3 else None
    if data[:6] in (b"GIF87a", b"GIF89a"):
        return "gif" if len(data) > 14 and data.rstrip(b"\0")[-1:] == b"\x3b" else None
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "webp" if struct.unpack("<I", data[4:8])[0] + 8 <= len(data) else None
    return None


def check(blobs):
    """The extension of each picture, or Refused."""
    if len(blobs) > MAX_COUNT:
        raise Refused("too_many", "At most %d pictures go in one message." % MAX_COUNT)
    if any(len(b) > MAX_ONE for b in blobs):
        raise Refused("too_large", "A picture is over %d MB." % (MAX_ONE >> 20))
    if sum(len(b) for b in blobs) > MAX_ALL:
        raise Refused("too_large", "The pictures are over %d MB together." % (MAX_ALL >> 20))
    kinds = [kind(b) for b in blobs]
    if None in kinds:
        raise Refused("not_image", "File %d is not a whole %s picture." % (kinds.index(None) + 1, TYPES))
    return kinds


def _folder(state):
    path = os.path.join(os.path.realpath(state), FOLDER)
    os.makedirs(path, mode=0o700, exist_ok=True)
    if os.path.islink(path):
        raise OSError("%s is a link, so no picture is written there" % path)
    os.chmod(path, 0o700)
    return path


def store(state, blobs):
    kinds = check(blobs)
    folder, out = _folder(state), []
    sweep(state)
    try:
        for data, ext in zip(blobs, kinds):
            path = os.path.join(folder, "img-%s-%s.%s" % (time.strftime("%Y%m%d-%H%M%S"), secrets.token_hex(6), ext))
            fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            out.append(path)
            with os.fdopen(fd, "wb") as f:
                f.write(data)
    except OSError:
        drop(out)
        raise
    return out


def drop(paths):
    for p in paths:
        try:
            os.remove(p)
        except OSError:
            pass


def sweep(state, now=None):
    folder = os.path.join(os.path.realpath(state), FOLDER)
    limit = (time.time() if now is None else now) - KEEP_SEC
    if os.path.islink(folder):
        return
    try:
        names = os.listdir(folder)
    except OSError:
        return
    for n in names:
        p = os.path.join(folder, n)
        try:
            if _OURS.match(n) and os.lstat(p).st_mtime < limit:
                os.remove(p)
        except OSError:
            pass


def typed(path):
    """A backslash before every blank or special character, as a terminal writes a dropped file: Codex needs it (0.177.4,
    measured), Claude Code takes both."""
    return re.sub(r"([^\w./@%+=:,-])", r"\\\1", path)

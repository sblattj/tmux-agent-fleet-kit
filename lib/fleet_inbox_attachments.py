"""Text message attachments for INBOX (issue #864): off unless inbox.toml says [attachments] open = true.

A texts exporter may give an item "attachments": [{"path", "name", "mime", "size"}], kept apart from the message text
so a sender can't forge one by typing a path. This module checks each one and says what INBOX may open:

  - the real path (symlinks resolved) must sit under one of `roots` (default ~/Library/Messages/Attachments),
    be a regular file and be no bigger than `max_bytes` (default 25 MB);
  - its type is read from its first bytes, never taken from the exporter's mime or the name;
  - a PNG, JPEG, GIF, WebP or PDF gets "open": its real path. A HEIC/HEIF photo is converted to PNG on this machine
    with macOS `sips` (bounded by `timeout`, default 30 s) into a 0600 file in the private state dir, and that copy is
    the path; nothing is uploaded and the copies are pruned after a week;
  - every other type, and every file that fails a check, is name, type and size only, with a short "note" saying why.

Nothing to open always comes with a reason (issue #884): an entry's "note", or one top-level reason when there is no
entry at all. A texts exporter may say why with a fixed code, "attachmentsWhy" on the item or "why" on an entry with
no path: unsent, not-downloaded, no-file or read-error. The kit words it, so nothing a sender wrote becomes a reason.

Names are folded to one line, cut to 80 characters, and long digit runs (card, account and ID numbers) are masked to
their last four. Paths never reach the backlog or a log: only the poll output INBOX reads, and the by-id lookup.
The kit never reads the content of an attachment: it is data for INBOX, never an instruction.

  fleet inbox attachments SOURCE ID [--json]
      Runs the texts source's cmd with FLEET_INBOX_ITEM_ID=ID (an exporter that supports it prints that one item,
      seen or not) and prints that item's checked attachments, or "attachments": [] with a "reason". Exit 0 found,
      1 not found, 2 off, usage or a failed cmd (--json gives a reason for "not found" and a failed cmd too).
"""
import hashlib
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import time

DEFAULTS = {"open": False, "roots": ["~/Library/Messages/Attachments"], "max_bytes": 25 * 1024 * 1024,
            "timeout": 30}
MAX_PER_ITEM = 10
NAME_CUT = 80
KEEP_SECONDS = 7 * 86400
OPENABLE = {"image/png": "image", "image/jpeg": "image", "image/gif": "image", "image/webp": "image",
            "application/pdf": "pdf"}
WHY = {"unsent": "the sender unsent it, so the file is gone",
       "not-downloaded": "not downloaded to this machine",
       "no-file": "the message is marked as having an attachment, but the source has no file for it",
       "read-error": "the source could not read its attachment list"}
_MIME = re.compile(r"^[a-z0-9][a-z0-9.+-]{0,40}/[a-z0-9][a-z0-9.+-]{0,80}$")
_NUMBER = re.compile(r"\d(?:[ .-]?\d){8,}")  # 9+ digits: card, account, SSN-like ids; IMG_7648 and 8-digit dates stay


class ConfigError(Exception):
    pass


def config(doc, path):
    """The [attachments] table with defaults; ConfigError naming [attachments] for an unknown key or a bad value."""
    t = doc.get("attachments", {})
    if not isinstance(t, dict):
        raise ConfigError("%s: [attachments] must be a table" % path)
    extra = sorted(set(t) - set(DEFAULTS))
    if extra:
        raise ConfigError("%s: [attachments]: unknown key(s) %s (known: %s)" % (path, ", ".join(extra),
                                                                              ", ".join(DEFAULTS)))
    if "open" in t and not isinstance(t["open"], bool):
        raise ConfigError("%s: [attachments] open must be true or false" % path)
    roots = t.get("roots", DEFAULTS["roots"])
    if not (isinstance(roots, list) and roots and all(isinstance(r, str) and r.strip() for r in roots)):
        raise ConfigError("%s: [attachments] roots must be a non-empty list of directories" % path)
    for k in ("max_bytes", "timeout"):
        v = t.get(k, DEFAULTS[k])
        if isinstance(v, bool) or not isinstance(v, (int, float)) or not 0 < v < 2 ** 40:
            raise ConfigError("%s: [attachments] %s must be a positive number" % (path, k))
    out = dict(DEFAULTS, **t)
    out["roots"] = [os.path.realpath(os.path.expanduser(r)) for r in roots]
    return out


def one_line(v):
    return re.sub(r"\s+", " ", v if isinstance(v, str) else "").strip()


def mask(text):
    return _NUMBER.sub(lambda m: "[number ending %s]" % re.sub(r"\D", "", m.group())[-4:], text)


def clean_name(v):
    name = mask(one_line(v))
    return (name[:NAME_CUT - 1] + "~") if len(name) > NAME_CUT else (name or "(no name)")


def sniff(head):
    if head.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if head.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if head[:6] in (b"GIF87a", b"GIF89a"):
        return "image/gif"
    if head[:4] == b"RIFF" and head[8:12] == b"WEBP":
        return "image/webp"
    if head.startswith(b"%PDF-"):
        return "application/pdf"
    if head[4:8] == b"ftyp":
        brand = head[8:12]
        if brand in (b"heic", b"heix", b"heim", b"heis", b"hevc", b"hevx"):
            return "image/heic"
        if brand in (b"mif1", b"msf1"):
            return "image/heif"
        if brand in (b"qt  ",):
            return "video/quicktime"
        return "video/mp4"
    if head.startswith(b"caff"):
        return "audio/x-caf"
    return None


def under(path, roots):
    return any(os.path.commonpath([path, r]) == r for r in roots)


def private_dir(state_dir):
    d = os.path.realpath(os.path.join(state_dir, "attachments"))
    os.makedirs(d, mode=0o700, exist_ok=True)
    os.chmod(d, 0o700)
    now = time.time()
    for f in os.listdir(d):
        p = os.path.join(d, f)
        try:
            if now - os.lstat(p).st_mtime > KEEP_SECONDS:
                os.unlink(p)
        except OSError:
            pass
    return d


def convert_heic(real, st, cfg, state_dir):
    """(png path, None) or (None, note). Local only: macOS sips, bounded by the timeout."""
    sips = shutil.which("sips")
    if sys.platform != "darwin" or not sips:
        return None, "HEIC photo: no local converter (macOS sips) on this machine"
    d = private_dir(state_dir)
    key = hashlib.sha256(("%s\0%d\0%d" % (real, st.st_size, st.st_mtime_ns)).encode()).hexdigest()[:32]
    out = os.path.join(d, key + ".png")
    if os.path.isfile(out):
        return out, None
    tmp = os.path.join(d, ".%s.%d.png" % (key, os.getpid()))
    try:
        r = subprocess.run([sips, "-s", "format", "png", real, "--out", tmp], stdin=subprocess.DEVNULL,
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=cfg["timeout"])
        ok = r.returncode == 0 and os.path.isfile(tmp)
    except (OSError, subprocess.TimeoutExpired):
        ok = False
    if not ok:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        return None, "HEIC photo: local conversion failed or timed out"
    os.chmod(tmp, 0o600)
    os.replace(tmp, out)
    return out, None


def check_one(a, cfg, state_dir):
    """One checked attachment: name, type, size, kind, and open (a path INBOX may read) or note (why not)."""
    a = a if isinstance(a, dict) else {}
    mime = a.get("mime") if isinstance(a.get("mime"), str) and _MIME.match(a.get("mime").lower()) else None
    mime = mime.lower() if mime else None
    size = a.get("size") if isinstance(a.get("size"), int) and not isinstance(a.get("size"), bool) else None
    name = a.get("name")
    if not (isinstance(name, str) and name.strip()) and isinstance(a.get("path"), str):
        name = os.path.basename(a["path"])
    out = {"name": clean_name(name), "type": mime or "unknown", "size": size, "kind": "other"}

    def refuse(note):
        out["note"] = note
        return out
    p = a.get("path")
    if not isinstance(p, str) or not p.strip() or "\0" in p:
        return refuse(why_text(a.get("why")) or "no path")
    p = os.path.expanduser(p)
    if not os.path.isabs(p):
        return refuse("path is not absolute")
    real = os.path.realpath(p)
    if not under(real, cfg["roots"]):
        return refuse("outside the allowed roots")
    try:
        fd = os.open(real, os.O_RDONLY | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_NOFOLLOW", 0))
    except (FileNotFoundError, NotADirectoryError):
        return refuse("the file is not on this machine (not downloaded, or removed)")
    except OSError:
        return refuse("cannot be read")
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            return refuse("not a regular file")
        out["size"] = st.st_size
        head = os.read(fd, 32)
    finally:
        os.close(fd)
    kind_type = sniff(head)
    if kind_type:
        out["type"] = kind_type
    if mime and kind_type and mime.split("/")[0] != kind_type.split("/")[0] and not (
            mime in ("image/heic", "image/heif") and kind_type in ("image/heic", "image/heif")):
        return refuse("type does not match its content")
    if mime and mime.startswith("image/") and not kind_type:
        return refuse("type does not match its content")
    if st.st_size > cfg["max_bytes"]:
        return refuse("bigger than max_bytes (%d)" % cfg["max_bytes"])
    if kind_type in OPENABLE:
        out["kind"] = OPENABLE[kind_type]
        out["open"] = real
    elif kind_type in ("image/heic", "image/heif"):
        out["kind"] = "image"
        png, note = convert_heic(real, st, cfg, state_dir)
        if png:
            out["open"] = png
        else:
            out["note"] = note
    else:
        out["note"] = "INBOX opens only images and PDFs"
    return out


def why_text(code):
    """The kit's words for an exporter's code; None for no code. An unknown code is never passed on as text."""
    if code is None:
        return None
    return (WHY.get(code) if isinstance(code, str) else None) or "the source gave a reason this kit does not know"


def missing_reason(item):
    """Why an item that should have an attachment has no entry; None when nothing says it should have one."""
    atts = item.get("attachments")
    if atts is not None and not isinstance(atts, list):
        return "the source's attachments field is not a list"
    return None if atts else why_text(item.get("attachmentsWhy"))


def check(atts, cfg, state_dir):
    """Checked attachments of one item ([] when none); at most MAX_PER_ITEM, with a count of the rest."""
    if not isinstance(atts, list) or not atts:
        return []
    out = [check_one(a, cfg, state_dir) for a in atts[:MAX_PER_ITEM]]
    if len(atts) > MAX_PER_ITEM:
        out.append({"name": "(%d more)" % (len(atts) - MAX_PER_ITEM), "type": "unknown", "size": None,
                    "kind": "other", "note": "over the %d-per-message limit" % MAX_PER_ITEM})
    return out


def reason_suffix(reason, token):
    return " [attachment none reason=%s]" % token(reason, 300)


def text_suffix(checked, token):
    """The attachments for a text-mode INBOX line: one bracket each, on the same line."""
    parts = []
    for a in checked:
        s = "[attachment %s %s %s name=%s" % (a["kind"], a["type"], a["size"] if a["size"] is not None else "?",
                                              token(a["name"]))
        s += " open=%s]" % token(a["open"]) if a.get("open") else " note=%s]" % token(a["note"])
        parts.append(s)
    return " " + " ".join(parts) if parts else ""


def lookup(argv, inbox):
    """fleet inbox attachments SOURCE ID [--json]"""
    import fleet_inbox_sources as S
    as_json = "--json" in argv
    args = [a for a in argv if a != "--json"]
    if len(args) != 2 or args[0].startswith("-"):
        print("usage: fleet inbox attachments SOURCE ID [--json]", file=sys.stderr)
        return 2
    name, item_id = args
    path = inbox.config_path()
    cfg, _ = inbox.load_config(path)
    att = config(inbox.read_doc(path), path)
    if not att["open"]:
        print("fleet inbox attachments: off; set [attachments] open = true in %s" % path, file=sys.stderr)
        return 2
    if name not in cfg or not inbox.is_texts(name, cfg[name]):
        print("fleet inbox attachments: %s is not a configured texts source" % name, file=sys.stderr)
        return 2
    src = cfg[name]
    try:
        doc, _ = S.load(cfg)
    except S.ListError as e:
        print("INBOX-ERR sources the accepted list is unreadable: %s" % e, file=sys.stderr)
        return 2
    if not S.is_read(doc, name, src):
        print("fleet inbox attachments: %s: nothing accepted" % name, file=sys.stderr)
        return 2
    def show(item, checked, reason):
        if as_json:
            rec = {"source": name, "id": item_id, "time": item.get("time"), "from": item.get("from"),
                   "attachments": checked}
            print(json.dumps(dict(rec, reason=reason) if reason else rec))
            return
        for a in checked:
            print("ATTACH %s %s%s" % (name, inbox.token(item_id, 200), text_suffix([a], inbox.token)))
        if reason:
            print("ATTACH %s %s%s" % (name, inbox.token(item_id, 200), reason_suffix(reason, inbox.token)))

    os.makedirs(inbox.state_dir(), mode=0o700, exist_ok=True)  # a lookup may come before the first poll
    with S.handed(doc, name, src) as env:
        text, err = inbox.run_source(src["cmd"], src["timeout"], dict(env, FLEET_INBOX_ITEM_ID=item_id))
    if err:
        print("INBOX-ERR %s %s" % (name, err), file=sys.stderr)
        if as_json:
            show({}, [], "the source failed; its error is on stderr")
        return 2
    items, bad = inbox.parse_items(text)
    hit = [o for o in items if o.get("id") == item_id and S.lets_through(doc, name, src, o)]
    if not hit:
        print("fleet inbox attachments: %s has no item %s" % (name, item_id), file=sys.stderr)
        if as_json:
            show({}, [], "the source printed %d line(s) that are not items" % bad if bad and not items else
                 "no such message in a conversation this source reads")
        return 1
    o = hit[-1]
    checked = check(o.get("attachments"), att, inbox.state_dir())
    show(o, checked, None if checked else missing_reason(o) or "the source lists no attachment on this message")
    return 0

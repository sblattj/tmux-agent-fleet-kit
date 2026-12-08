"""Recover in-place decisions.jsonl updates under the caller's inode lock.

Older mesh servers still lock and write the inode itself. A whitespace-only
marker beyond both snapshots survives an interrupted overwrite, but an older
server's successful rewrite drops it. That distinguishes a torn write from
a subsequent legacy update with coincidentally matching JSON rows.
"""
import errno
import hashlib
import json
import os
import re
import stat
import uuid

# These say nothing about the file itself, so a good recovery copy must stay where it is.
TEMPORARY = {errno.EMFILE, errno.ENFILE, errno.ENOMEM, errno.EINTR, errno.EAGAIN}


def _digest(data):
    return hashlib.sha256(data).hexdigest()


def _marker(token):
    bits = format(int(token, 16), "0128b").encode("ascii")
    return b"\n" + bits.translate(bytes.maketrans(b"01", b" \t")) + b"\n"


def _write(stream, offset, data):
    stream.seek(offset)
    remaining = memoryview(data)
    while remaining:
        count = stream.write(remaining)
        if not count:
            raise OSError(errno.EIO, "short decisions-store write")
        remaining = remaining[count:]


def _sync(stream):
    os.fsync(stream.fileno())


def _overwrite(stream, snapshot):
    _write(stream, 0, snapshot)
    stream.truncate(len(snapshot))
    _sync(stream)


def _remove(path):
    try:
        os.unlink(path)
    except FileNotFoundError:
        pass


def _pending(path):
    return path + ".pending"


def _stage(path, meta, snapshot):
    # A killed staging process can leave an incomplete .tmp. Under the inode
    # lock no other new writer owns it, and it was never eligible for replay.
    pending = _pending(path)
    tmp = pending + ".tmp"
    try:
        _remove(tmp)
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "wb", buffering=0) as stream:
            _write(stream, 0, json.dumps(meta).encode("ascii") + b"\n")
            _write(stream, stream.tell(), snapshot)
            _sync(stream)
        os.replace(tmp, pending)
    finally:
        _remove(tmp)


def _mark(stream, size, offset, token):
    padding = b"\n" + b" " * (offset - size - 1)
    _write(stream, size, padding + _marker(token))
    _sync(stream)


def _load(pending):
    """The recovery copy as (meta, rows), None without one. ValueError says why it can never be applied."""
    try:
        fd = os.open(pending, os.O_RDONLY | os.O_NONBLOCK)  # a named pipe must not block the open
        try:
            if not stat.S_ISREG(os.fstat(fd).st_mode):
                raise ValueError("not a regular file")
            with os.fdopen(fd, "rb", closefd=False) as journal:
                head, new = journal.readline(), journal.read()
        finally:
            os.close(fd)
    except FileNotFoundError:
        return None
    except OSError as exc:
        if exc.errno in TEMPORARY:
            raise
        raise ValueError(exc.strerror) from exc
    try:
        meta = json.loads(head.decode("ascii"))
    except (ValueError, RecursionError):
        raise ValueError("its first line can't be read") from None
    if not (isinstance(meta, dict) and all(isinstance(meta.get(k), str) for k in ("token", "old", "new"))
            and re.fullmatch("[0-9a-f]{32}", meta["token"]) and type(meta.get("old_size")) is int
            and meta["old_size"] >= 0):
        raise ValueError("its first line has missing or wrong fields")
    if _digest(new) != meta["new"]:
        raise ValueError("its rows are damaged")
    return meta, new


def _torn(current):
    """Whether the store may hold an unfinished write: a line that is no row, or the blank padding and marker."""
    for line in current.split(b"\n"):
        try:
            if line and not isinstance(json.loads(line.decode("utf-8")), dict):
                return True
        except (ValueError, RecursionError):
            return True
    return False


def _keep(path, current):
    """Save the store's raw bytes next to it. The name is their digest, so a repeat finds the same copy."""
    target = path + ".torn-" + _digest(current)
    try:
        with open(target, "rb") as saved:
            if saved.read() == current:
                return target
        target += "-" + uuid.uuid4().hex
    except FileNotFoundError:
        pass
    tmp = path + ".torn.tmp"
    try:
        _remove(tmp)
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "wb", buffering=0) as stream:
            _write(stream, 0, current)
            _sync(stream)
        os.rename(tmp, target)
    except OSError:
        try:
            _remove(tmp)
        except OSError:
            pass
        raise
    return target


def _set_aside(path, current, why, report, required):
    """Move an unusable recovery copy out of the way. A torn store is saved first: once the copy is gone, nothing tells
    the next writer that the store's bytes may be all that is left."""
    pending = _pending(path)
    aside = pending + ".unusable-" + uuid.uuid4().hex
    try:
        kept = _keep(path, current) if _torn(current) else None
        os.rename(pending, aside)
    except OSError as exc:
        if required:
            raise OSError(exc.errno, "decisions.jsonl was not changed: its recovery copy is unusable (%s) and could not "
                          "be set aside safely (%s)" % (why, exc), pending) from exc
        return
    report("the recovery copy of decisions.jsonl is unusable (%s); kept the current store and moved the copy to %s%s" % (
        why, aside, "; the store has an unfinished write, its raw bytes are in %s" % kept if kept else ""))


def rows_lost(path, snapshot):
    """Whether an unfinished write may have cost this snapshot rows: it is torn and its recovery copy was no use, now or
    when an earlier reader set that copy aside. A malformed line alone, with no unfinished write, doesn't count."""
    if not _torn(snapshot):
        return False
    folder, name = os.path.split(path)
    if any(entry.startswith(name + ".torn-") for entry in os.listdir(folder or ".")):
        return True
    try:
        _load(_pending(path))
    except ValueError:
        return True
    return False


def recover(stream, path, *, repair, report, required=False):
    """Return a full snapshot, repairing it when the caller can write."""
    stream.seek(0)
    current = stream.read()
    pending = _pending(path)
    try:
        journal = _load(pending)
    except ValueError as exc:
        if getattr(exc.__cause__, "errno", None) == errno.EIO and _torn(current):
            # A disk read error can pass, and a good copy is the only whole version of a torn store.
            if required:
                raise OSError(errno.EIO, "decisions.jsonl was not changed: it has an unfinished write and its recovery "
                              "copy can't be read now (%s)" % exc, pending) from exc
            return current
        if repair:
            _set_aside(path, current, exc, report, required)
        return current
    if journal is None:
        return current

    meta, new = journal
    token = meta["token"]
    old_size = meta["old_size"]
    offset = max(old_size, len(new)) + 1
    old = current[:old_size]

    if current[:len(new)] == new and not current[len(new):].strip():
        snapshot = new
    elif _digest(old) == meta["old"] and not current[old_size:].strip():
        # Staging or marker installation interrupted before the overwrite.
        snapshot = old
    elif current[offset:] == _marker(token):
        snapshot = new
    else:
        # A legacy writer removed the marker and published its own update.
        # Retain the staged bytes for inspection and report only on archiving.
        if not repair:
            return current
        archive = pending + ".conflict-" + token
        try:
            os.rename(pending, archive)
        except OSError:
            if required:
                raise
        else:
            report("decisions.jsonl changed during recovery; kept the current store and saved %s" % archive)
        return current

    if repair:
        try:
            if snapshot != current:
                # Leave the recovery marker intact until the write is complete.
                _overwrite(stream, snapshot)
            _remove(pending)
        except OSError:
            if required:
                raise
    return snapshot


def commit(stream, path, old, new, report):
    """Stage the new bytes before touching the store. Restore old on error."""
    if old == new:
        return
    token = uuid.uuid4().hex
    meta = {"token": token, "old_size": len(old), "old": _digest(old), "new": _digest(new)}
    _stage(path, meta, new)
    offset = max(len(old), len(new)) + 1
    marked = False
    try:
        # Any interruption before the marker is complete leaves the old rows
        # and optional blank padding. Only then start changing the rows.
        _mark(stream, len(old), offset, token)
        marked = True
        _overwrite(stream, new)
    except OSError:
        try:
            if marked:
                # fsync can fail after truncate removed the marker. Reinstall
                # it before starting rollback so a second failure is recoverable.
                if stream.seek(0, os.SEEK_END) == len(new):
                    _mark(stream, len(new), offset, token)
                _overwrite(stream, old)
            else:
                stream.truncate(len(old))
                _sync(stream)
            _remove(_pending(path))
        except OSError as exc:
            report("decisions.jsonl rollback failed; kept its recovery copy: %s" % exc)
        raise
    try:
        _remove(_pending(path))
    except OSError as exc:
        report("decisions.jsonl was saved; could not remove its completed recovery copy: %s" % exc)

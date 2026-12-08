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
import uuid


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


def recover(stream, path, *, repair, report, required=False):
    """Return a full snapshot, repairing it when the caller can write."""
    stream.seek(0)
    current = stream.read()
    pending = _pending(path)
    try:
        with open(pending, "rb") as journal:
            meta = json.loads(journal.readline())
            new = journal.read()
    except FileNotFoundError:
        return current

    token = meta["token"]
    old_size = meta["old_size"]
    offset = max(old_size, len(new)) + 1
    old = current[:old_size]
    if _digest(new) != meta["new"]:
        raise OSError(errno.EIO, "damaged decisions-store recovery copy", pending)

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

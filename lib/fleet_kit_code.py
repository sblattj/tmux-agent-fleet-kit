"""Which kit code is on disk: one fingerprint for every long-running kit process that must notice an update.

Python 3.9+ stdlib only. Users: the `fleet watch run` loop (#315) and the relay agent (#381).
"""
import hashlib
import os

KIT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def kit_fingerprint(kit=None):
    """'v<version> <hash>' of the kit code a long-running process would load: VERSION plus every .py under lib/,
    source plugins included (relative paths and bytes). A release, a pull or an edit of any of them changes it."""
    kit = kit or KIT
    h = hashlib.sha256()
    try:
        with open(os.path.join(kit, "VERSION"), "rb") as f:
            version = f.read().decode("utf-8", "replace").strip() or "?"
    except OSError:
        version = "?"
    h.update(version.encode() + b"\0")
    lib = os.path.join(kit, "lib")
    names = []
    for d, dirs, files in os.walk(lib):
        dirs[:] = [x for x in dirs if x != "__pycache__" and not x.startswith(".")]
        names += [os.path.relpath(os.path.join(d, n), lib) for n in files if n.endswith(".py")]
    for name in sorted(names):
        try:
            with open(os.path.join(lib, name), "rb") as f:
                h.update(name.encode() + b"\0" + f.read() + b"\0")
        except OSError:
            h.update(name.encode() + b"\0missing\0")
    return "v%s %s" % (version, h.hexdigest()[:12])

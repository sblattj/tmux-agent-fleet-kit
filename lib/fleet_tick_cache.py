"""What `fleet tick`, its hooks job and keep-warm keep between runs, so that a run does not read every lane ever launched
again (issue #1204). Files in $FLEET_STATE/tick-cache/, all safe to delete at any time:

Kept    what was read from a parked or closed lane's files. An entry holds the inode, size, mtime and ctime of each file
        it came from, and counts only while all of them are the same. A file changed in the last FRESH seconds is never
        kept: a second write in the same clock step would look the same. Nor is what a read gave while one of its files
        could not be opened. What another version of the kit kept does not count. Only lanes whose row is not live
        are kept, and in facts() only one with no live pane either, so nothing kept decides a park or a re-arm.
Finder  which project folder holds a session's transcript. The answer is glob's (the first folder in listing order), but
        only the folders whose own times changed are listed again.

A file that can't be read or written costs time, never an answer: everything is then read as before."""
import glob
import json
import os
import time

FRESH = 2.0
LEFT = 3600  # a half-written file this old is from a run that was killed
LIB = os.path.dirname(os.path.abspath(__file__))
CODE = [os.path.join(LIB, "../bin/fleet-lifecycle")] + sorted(glob.glob(os.path.join(glob.escape(LIB), "*.py")))
MANY = 20  # more ids than this that no run has looked for: list every folder instead of asking each folder for each id


def sig(path):
    """What changes when the file does; None when there is none."""
    try:
        s = os.stat(path)
    except (OSError, ValueError):
        return None
    return [s.st_ino, s.st_size, s.st_mtime_ns, s.st_ctime_ns]


def settled(s, now):
    return s is None or max(s[2], s[3]) / 1e9 < now - FRESH


def opens(path):
    try:
        with open(path, "rb") as f:
            f.read(1)
        return True
    except (OSError, ValueError):
        return False


def _load(path):
    try:
        with open(path) as f:
            d = json.load(f)
        return d if isinstance(d, dict) else {}
    except (OSError, ValueError, RecursionError):
        return {}


def _save(path, doc):
    tmp = "%s.%d.tmp" % (path, os.getpid())
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        for old in glob.glob(glob.escape(path) + ".*.tmp"):
            try:
                if os.path.getmtime(old) < time.time() - LEFT:
                    os.remove(old)
            except OSError:  # another run took it first, or it won't go: this save goes on
                pass
        with open(tmp, "w") as f:
            json.dump(doc, f, separators=(",", ":"))
        os.replace(tmp, path)
    except OSError:
        try:
            os.remove(tmp)
        except OSError:
            pass


def _dict(d, key):
    v = d.get(key)
    return v if isinstance(v, dict) else {}


class Kept:
    def __init__(self, state, name):
        self.path = os.path.join(state, "tick-cache", name + ".json")
        self.rows, self.used, self.changed, self.code = None, set(), False, [sig(p) for p in CODE]

    def get(self, kind, name, paths, read):
        """read(), or what it gave the last time while none of the PATHS it reads has changed."""
        if self.rows is None:
            doc = _load(self.path)
            self.rows = _dict(doc, "rows") if doc.get("code") == self.code else {}
        now, key = time.time(), "%s %s" % (kind, name)
        self.used.add(key)
        sigs = [[p, sig(p)] for p in paths]
        old = self.rows.get(key)
        if isinstance(old, list) and len(old) == 2 and old[0] == sigs:
            return old[1]
        there = [p for p, s in sigs if s]
        sure = all(settled(s, now) for _, s in sigs) and all(opens(p) for p in there)
        value = read()  # most readers turn a file they can't open into "nothing there": that is no answer to keep
        if sure and all(opens(p) for p in there) and [[p, sig(p)] for p in paths] == sigs:
            self.rows[key], self.changed = [sigs, value], True
        elif self.rows.pop(key, None) is not None:
            self.changed = True
        return value

    def save(self, names):
        """NAMES: the lanes on the roster; what was kept of any other goes."""
        if self.rows is None:
            return
        gone = [k for k in self.rows if k not in self.used and k.partition(" ")[2] not in names]
        for k in gone:
            del self.rows[k]
        if gone or self.changed:
            _save(self.path, {"code": self.code, "rows": self.rows})
            self.changed = False


class Finder:
    def __init__(self, state, name):
        self.path = os.path.join(state, "tick-cache", name + ".json")
        self.doc, self.roots, self.changed = None, {}, False

    def _root(self, root, suffix, ids):
        if self.doc is None:
            self.doc = _load(self.path)
        key = "%s/*/ID%s" % (root, suffix)
        now, was = time.time(), _dict(self.doc, key)
        names = []
        try:
            with os.scandir(root) as it:  # glob's own order and choice: the first hit must stay the same file
                for e in it:
                    try:
                        if not e.name.startswith(".") and e.is_dir():
                            names.append(e.name)
                    except OSError:  # a link to itself: glob passes over it too
                        pass
        except OSError:
            pass
        folders, found, sigs = _dict(was, "folders"), _dict(was, "found"), {}
        ids = set(ids)
        known = {i: set(v) & set(names) for i, v in found.items() if i in ids and isinstance(v, list)}
        new = ids - set(known)
        every = len(new) > MANY
        for i in new:
            known[i] = set()
        for n in names:
            d = os.path.join(root, n)
            s = sig(d)
            sigs[n] = s if settled(s, now) else None
            if every or s is None or folders.get(n) != s:
                try:
                    there = {x.casefold() for x in os.listdir(d)}  # the disk may take either case: it is asked for a hit
                except OSError:
                    there, sigs[n] = None, None
                for i, v in known.items():
                    if (there is None or (i + suffix).casefold() in there) and os.path.lexists(os.path.join(d, i + suffix)):
                        v.add(n)
                    else:
                        v.discard(n)
            else:
                for i in new:
                    if os.path.lexists(os.path.join(d, i + suffix)):
                        known[i].add(n)
        doc = {"folders": sigs, "found": {i: sorted(v) for i, v in sorted(known.items())}}
        if doc != was:
            self.doc[key], self.changed = doc, True
        self.roots[root, suffix] = names, known

    def find(self, root, sid, suffix, ids):
        """The path glob(ROOT/*/SID+SUFFIX) gives first, or None. IDS: every id this run may ask for."""
        return next(iter(self.every(root, sid, suffix, ids)), None)

    def every(self, root, sid, suffix, ids):
        """All that glob gives, in its order."""
        if (root, suffix) not in self.roots:
            self._root(root, suffix, ids)
        names, known = self.roots[root, suffix]
        if sid not in known:
            return glob.glob(os.path.join(root, "*", sid + suffix))
        return [os.path.join(root, n, sid + suffix) for n in names if n in known[sid]]

    def save(self):
        if self.changed:
            _save(self.path, self.doc)
            self.changed = False

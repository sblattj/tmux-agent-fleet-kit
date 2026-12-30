#!/usr/bin/env python3
"""Live-test home guard (#309): live tests never change the human's real CLI homes.

  live_home.py snapshot SNAP MARK          fingerprint the real homes into SNAP before a live run; MARK is the test's
                                           scratch dir (real path)
  live_home.py check SNAP                  compare the real homes with SNAP; one PASS/FAIL line per check, exit 1 on a FAIL
  live_home.py claude-home DIR [--dead-refresh] TRUSTED...
                                           make DIR a scratch CLAUDE_CONFIG_DIR: a read-only copy of the real
                                           .credentials.json (never a link: a write through a link lands in the real
                                           home, the #293 path), the onboarding flags from the real ~/.claude.json and
                                           a trust entry for each TRUSTED dir, so the TUI shows no first-run dialog.
                                           When that file is missing or stale it takes claudeAiOauth from the macOS
                                           keychain item "Claude Code-credentials" instead (#311: claude refreshes only
                                           the keychain there); both are only read, the secret is never printed.
                                           Exit 2 with the reason on stdout when it cannot (no login in either, or the
                                           token expires within LIVE_HOME_MIN_TOKEN_MIN minutes, default 45: a refresh
                                           in the scratch copy would rotate the refresh token and strand the real login).
                                           With --dead-refresh the copy holds a made-up refresh token, as below
  live_home.py claude-home DIR --no-login TRUSTED...
                                           the same dir without a login: nothing is copied from the real login and the
                                           account fields are left out, for a caller that hands claude its token in
                                           CLAUDE_CODE_OAUTH_TOKEN (#395)
  live_home.py codex-home DIR [--dead-refresh]
                                           same for a scratch CODEX_HOME: a copy of the real auth.json; exit 2 when codex
                                           would refresh it during the run (last_refresh older than 7 days). With
                                           --dead-refresh the copy holds a made-up refresh token, so it can't renew
                                           itself and so can't use up the real one (#1170)
  live_home.py record FILE                 add a credential copy the caller made itself to the copies check has to hash

The real home root is LIVE_HOME_REAL (default $HOME), so the self-test (test/test_live_home.sh) points the guard at a
fake home and sees it fail. What counts as a change:
  - a key added to ~/.claude.json's projects under MARK (the file itself is state live sessions rewrite all the time,
    so its mtime and other sessions' new keys are not compared; those are listed as notes)
  - any config or credentials file below (mtime or sha256 changed, added or removed; links are followed)
  - an OpenCode runtime file (RUNTIME: its SQLite db and journals, logs, snapshots, session storage, the TUI's
    ~/.local/state/opencode) that changed and holds MARK. Every running OpenCode session on the box writes these all
    the time, so a change alone is a note, not a FAIL (#779); a leaked session from the test would name its scratch dir.
    They are fingerprinted by mtime and size only (the db can be gigabytes) and searched for MARK only when changed.
  - anything naming MARK under ~/.claude/projects (the slug) or ~/.claude/sessions (a session file holding MARK)
  - a scratch credentials copy claude-home/codex-home/record made whose bytes changed (a refresh happened in scratch)
check then deletes every recorded copy, so no login copy outlives the test (a kept scratch dir included).
"""
import calendar
import hashlib
import json
import os
import re
import subprocess
import sys
import time

WATCH = (".claude/settings.json", ".claude/settings.local.json", ".claude/CLAUDE.md", ".claude/.credentials.json",
         ".claude/agents", ".claude/commands", ".codex/config.toml", ".codex/auth.json", ".codex/rules",
         ".codex/AGENTS.md", ".kiro/settings", ".kiro/agents", ".kiro/steering", ".config/opencode",
         ".local/share/opencode", ".local/state/opencode")
# OpenCode runtime state below the watched dirs: compared by mtime and size, a FAIL only when a changed one names MARK
RUNTIME = (".local/state/opencode/", ".local/share/opencode/opencode.db", ".local/share/opencode/log/",
           ".local/share/opencode/snapshot/", ".local/share/opencode/storage/", ".local/share/opencode/tool-output/",
           ".local/share/opencode/shell/", ".local/share/opencode/repos/", ".local/share/opencode/bin/")
COPIES = "live-home-copies.json"  # in the snapshot's dir: scratch credential copies to re-hash at check


def real_root():
    return os.environ.get("LIVE_HOME_REAL") or os.path.expanduser("~")


def slug(p):
    return re.sub(r"[^A-Za-z0-9]", "-", p)


def runtime(rel):
    return rel.startswith(RUNTIME)


def fingerprint(q, rel):
    st = os.stat(q)
    return [st.st_mtime_ns, st.st_size] if runtime(rel) else [st.st_mtime_ns, sha(q)]


def names(p, mark):
    """True when file p holds the bytes of MARK (mmap, so a multi-gigabyte db is not read into memory)."""
    import mmap
    try:
        with open(p, "rb") as f:
            if os.fstat(f.fileno()).st_size == 0:
                return False
            with mmap.mmap(f.fileno(), 0, access=mmap.ACCESS_READ) as m:
                return m.find(mark.encode()) != -1
    except (OSError, ValueError):
        return False


def sha(p):
    h = hashlib.sha256()
    with open(p, "rb") as f:
        for b in iter(lambda: f.read(1 << 16), b""):
            h.update(b)
    return h.hexdigest()


def files(root):
    out = {}
    for rel in WATCH:
        p = os.path.join(root, rel)
        if os.path.isdir(p):
            for d, _, fs in os.walk(p, followlinks=True):
                for f in fs:
                    q = os.path.join(d, f)
                    try:
                        if not os.path.isfile(q):
                            continue
                        rel = os.path.relpath(q, root)
                        out[rel] = fingerprint(q, rel)
                    except OSError:
                        pass
        elif os.path.isfile(p):
            out[rel] = fingerprint(p, rel)
    return out


def project_keys(root):
    try:
        with open(os.path.join(root, ".claude.json")) as f:
            return sorted((json.load(f).get("projects") or {}).keys())
    except (OSError, ValueError):
        return []


def marked(root, mark):
    """Real-home entries naming MARK: projects dirs with its slug, session files holding the path."""
    hits = []
    pd = os.path.join(root, ".claude", "projects")
    s = slug(mark)
    for n in (os.listdir(pd) if os.path.isdir(pd) else []):
        if n.startswith(s):
            hits.append(os.path.join(".claude/projects", n))
    sd = os.path.join(root, ".claude", "sessions")
    for n in (os.listdir(sd) if os.path.isdir(sd) else []):
        try:
            with open(os.path.join(sd, n), errors="replace") as f:
                if mark in f.read():
                    hits.append(os.path.join(".claude/sessions", n))
        except OSError:
            pass
    return sorted(hits)


def under(k, mark):
    return k == mark or k.startswith(mark.rstrip("/") + "/")


def snapshot(snap, mark):
    root = real_root()
    mark = os.path.realpath(mark)
    doc = {"root": root, "mark": mark, "keys": project_keys(root), "files": files(root), "marked": marked(root, mark)}
    with open(snap, "w") as f:
        json.dump(doc, f)
    return 0


def check(snap):
    with open(snap) as f:
        s = json.load(f)
    root, mark = s["root"], s["mark"]
    fails = 0

    def line(ok, label):
        nonlocal fails
        print(("PASS " if ok else "FAIL ") + label)
        fails += 0 if ok else 1

    keys = project_keys(root)
    added = sorted(set(keys) - set(s["keys"]))
    ours = [k for k in added if under(k, mark)]
    line(not ours, "real home: no ~/.claude.json projects key added under the scratch dir"
         + (" (added: %s)" % ", ".join(ours) if ours else ""))
    if added and not ours:
        print("  note: %d projects key(s) added by other sessions during the run, not this test" % len(added))
    now = files(root)
    moved = sorted(k for k in set(now) | set(s["files"]) if now.get(k) != s["files"].get(k))
    changed = [k for k in moved if not runtime(k)]
    line(not changed, "real home: config and credentials files unchanged (%d watched)" % len(s["files"])
         + (" (changed: %s)" % ", ".join(changed) if changed else ""))
    rt = [k for k in moved if runtime(k)]
    ours = [k for k in rt if k in now and names(os.path.join(root, k), mark)]
    line(not ours, "real home: no OpenCode runtime file names the scratch dir"
         + (" (found in: %s)" % ", ".join(ours) if ours else ""))
    if rt and not ours:
        print("  note: %d OpenCode runtime file(s) changed by other sessions during the run, none naming the scratch "
              "dir: %s" % (len(rt), ", ".join(rt[:5]) + (", ..." if len(rt) > 5 else "")))
    left = sorted(set(marked(root, mark)) - set(s["marked"]))
    line(not left, "real home: nothing names the scratch dir under ~/.claude/projects or ~/.claude/sessions"
         + (" (found: %s)" % ", ".join(left) if left else ""))
    cp = os.path.join(os.path.dirname(os.path.abspath(snap)), COPIES)
    if os.path.exists(cp):
        with open(cp) as f:
            copies = json.load(f)
        for path, h in copies.items():
            same = os.path.isfile(path) and not os.path.islink(path) and sha(path) == h
            line(same, "scratch credentials copy %s unchanged (no token refresh in scratch)"
                 % os.path.basename(path))
            try:  # a login copy never outlives the test, even in a scratch dir kept for review
                if os.path.lexists(path):
                    os.remove(path)
            except OSError as e:
                line(False, "scratch credentials copy %s removed (%s)" % (os.path.basename(path), e.strerror))
        os.remove(cp)  # so a second check is a no-op for the copies
    return 1 if fails else 0


def record_copy(dst, snapdir):
    if not snapdir:
        return
    cp = os.path.join(snapdir, COPIES)
    doc = {}
    if os.path.exists(cp):
        with open(cp) as f:
            doc = json.load(f)
    doc[dst] = sha(dst)
    with open(cp, "w") as f:
        json.dump(doc, f)


def write_ro(dst, b):
    fd = os.open(dst, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o400)  # O_EXCL: never through an existing link
    with os.fdopen(fd, "wb") as f:
        f.write(b)


KEYCHAIN = "Claude Code-credentials"  # the item claude on macOS keeps its login in, and the only one it refreshes


def keychain_login():
    """claudeAiOauth from the macOS keychain item, or None. The secret goes from security's stdout straight into json,
    never printed, never in argv. Off when LIVE_HOME_KEYCHAIN=off, and for a fake LIVE_HOME_REAL unless the caller
    names its own LIVE_HOME_SECURITY (the self-test's stand-in), so a test never reads the real keychain by accident."""
    sec = os.environ.get("LIVE_HOME_SECURITY")
    if os.environ.get("LIVE_HOME_KEYCHAIN") == "off" or (not sec and real_root() != os.path.expanduser("~")):
        return None
    try:
        r = subprocess.run([sec or "/usr/bin/security", "find-generic-password", "-s", KEYCHAIN, "-w"],
                           capture_output=True, text=True, timeout=20, stdin=subprocess.DEVNULL)
        o = json.loads(r.stdout).get("claudeAiOauth") if r.returncode == 0 else None
    except (OSError, ValueError, subprocess.TimeoutExpired, AttributeError):
        return None
    return o if isinstance(o, dict) else None


def left_min(o):
    exp = (o or {}).get("expiresAt")
    return (exp / 1000 - time.time()) / 60 if isinstance(exp, (int, float)) else None


def claude_home(d, trusted, dead=False, login=True):
    """The file's login when it is fresh, else the keychain's (#311: on macOS claude refreshes only the keychain item,
    so the file goes stale); a login due for a refresh within LIVE_HOME_MIN_TOKEN_MIN is never carried."""
    root = real_root()
    if not login:
        return claude_seed(root, d, trusted, ())
    cred = os.path.join(root, ".claude", ".credentials.json")
    need = int(os.environ.get("LIVE_HOME_MIN_TOKEN_MIN") or 45)
    body = None
    if os.path.isfile(cred):
        try:
            with open(cred) as f:
                fo = json.load(f).get("claudeAiOauth")
        except (OSError, ValueError, AttributeError):
            fo = None
        left = left_min(fo)
        if left is not None and left >= need:
            with open(cred, "rb") as f:
                body = f.read()
    if body is None:
        ko = keychain_login()
        if ko is None and os.path.isfile(cred):  # a stale file and no keychain: say why the file was not taken
            ko = {}
        left = left_min(ko)
        if ko is None:
            print("no claude login to carry into a scratch CLAUDE_CONFIG_DIR: %s is missing or stale and the "
                  "keychain item %r cannot be read" % (cred, KEYCHAIN))
            return 2
        if left is None or left < need:
            print("the claude token expires within %d min: run any claude command to refresh it in the real home first"
                  % need)
            return 2
        body = json.dumps({"claudeAiOauth": ko}).encode()
    if dead:
        try:
            login = json.loads(body)["claudeAiOauth"]
            if not isinstance(login["refreshToken"], str):
                raise TypeError
        except (ValueError, KeyError, TypeError):  # never fall back to a copy that can renew itself
            print("the claude login has no refresh token to take out")
            return 2
        body = json.dumps({"claudeAiOauth": dict(login, refreshToken=DEAD_REFRESH)}).encode()
    os.makedirs(d, exist_ok=True)
    dst = os.path.join(d, ".credentials.json")
    write_ro(dst, body)
    claude_seed(root, d, trusted, ("oauthAccount", "userID"))
    record_copy(dst, os.environ.get("LIVE_HOME_SNAPDIR"))
    return 0


def claude_seed(root, d, trusted, account):
    os.makedirs(d, exist_ok=True)
    try:
        with open(os.path.join(root, ".claude.json")) as f:
            real = json.load(f)
    except (OSError, ValueError):
        real = {}
    seed = {k: real[k] for k in ("hasCompletedOnboarding", "lastOnboardingVersion", "lastReleaseNotesSeen",
                                 "groveChoiceSeenAt") + account if k in real}
    seed.setdefault("hasCompletedOnboarding", True)
    seed["projects"] = {os.path.realpath(t): {"hasTrustDialogAccepted": True} for t in trusted}
    with open(os.path.join(d, ".claude.json"), "w") as f:
        json.dump(seed, f)
    with open(os.path.join(d, "settings.json"), "w") as f:
        json.dump({"theme": "dark", "skipDangerousModePermissionPrompt": True}, f)
    return 0


DEAD_REFRESH = "not-a-real-refresh-token"


def codex_home(d, dead=False):
    src = os.path.join(real_root(), ".codex", "auth.json")
    if not os.path.isfile(src):
        print("no codex login (%s)" % src)
        return 2
    try:
        with open(src) as f:
            lr = json.load(f).get("last_refresh") or ""
        age = time.time() - calendar.timegm(time.strptime(lr[:19], "%Y-%m-%dT%H:%M:%S"))
    except (OSError, ValueError):
        age = None
    if age is not None and age > 7 * 86400:
        print("codex would refresh its token during the run (last_refresh over 7 days ago): run codex once first")
        return 2
    with open(src, "rb") as f:
        body = f.read()
    if dead:
        try:
            doc = json.loads(body)
            if not isinstance(doc["tokens"]["refresh_token"], str):
                raise TypeError
        except (ValueError, KeyError, TypeError):  # never fall back to a copy that can renew itself
            print("the codex login (%s) has no refresh token to take out" % src)
            return 2
        doc["tokens"]["refresh_token"] = DEAD_REFRESH
        body = json.dumps(doc).encode()
    os.makedirs(d, exist_ok=True)
    dst = os.path.join(d, "auth.json")
    fd = os.open(dst, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)  # codex opens it read-write; a refresh is caught
    with os.fdopen(fd, "wb") as g:
        g.write(body)
    record_copy(dst, os.environ.get("LIVE_HOME_SNAPDIR"))
    return 0


def main(a):
    if a[:1] == ["snapshot"] and len(a) == 3:
        return snapshot(a[1], a[2])
    if a[:1] == ["check"] and len(a) == 2:
        return check(a[1])
    if a[:1] == ["claude-home"] and a[2:3] == ["--no-login"]:
        return claude_home(a[1], a[3:], login=False)
    if a[:1] == ["claude-home"] and len(a) >= 2:
        dead = a[2:3] == ["--dead-refresh"]
        return claude_home(a[1], a[2 + dead:], dead)
    if a[:1] == ["codex-home"] and (len(a) == 2 or a[2:] == ["--dead-refresh"]):
        return codex_home(a[1], len(a) == 3)
    if a[:1] == ["record"] and len(a) == 2:  # a credential copy a caller made itself: hashed and removed at check
        record_copy(os.path.abspath(a[1]), os.environ.get("LIVE_HOME_SNAPDIR"))
        return 0
    print(__doc__, file=sys.stderr)
    return 64


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))

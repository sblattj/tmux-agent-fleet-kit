#!/usr/bin/env python3
"""Live-test home guard (#309): live tests never change the human's real CLI homes.

  live_home.py snapshot SNAP MARK          fingerprint the real homes into SNAP before a live run; MARK is the test's
                                           scratch dir (real path)
  live_home.py check SNAP                  compare the real homes with SNAP; one PASS/FAIL line per check, exit 1 on a FAIL
  live_home.py claude-home DIR TRUSTED...  make DIR a scratch CLAUDE_CONFIG_DIR: a read-only copy of the real
                                           .credentials.json (never a link: a write through a link lands in the real
                                           home, the #293 path), the onboarding flags from the real ~/.claude.json and
                                           a trust entry for each TRUSTED dir, so the TUI shows no first-run dialog.
                                           Exit 2 with the reason on stdout when it cannot (no credentials file, or the
                                           token expires within LIVE_HOME_MIN_TOKEN_MIN minutes, default 45: a refresh
                                           in the scratch copy would rotate the refresh token and strand the real login)
  live_home.py codex-home DIR              same for a scratch CODEX_HOME: a copy of the real auth.json; exit 2 when codex
                                           would refresh it during the run (last_refresh older than 7 days)
  live_home.py record FILE                 add a credential copy the caller made itself to the copies check has to hash

The real home root is LIVE_HOME_REAL (default $HOME), so the self-test (test/test_live_home.sh) points the guard at a
fake home and sees it fail. What counts as a change:
  - a key added to ~/.claude.json's projects under MARK (the file itself is state live sessions rewrite all the time,
    so its mtime and other sessions' new keys are not compared; those are listed as notes)
  - any config or credentials file below (mtime or sha256 changed, added or removed; links are followed)
  - anything naming MARK under ~/.claude/projects (the slug) or ~/.claude/sessions (a session file holding MARK)
  - a scratch credentials copy claude-home/codex-home/record made whose bytes changed (a refresh happened in scratch)
check then deletes every recorded copy, so no login copy outlives the test (a kept scratch dir included).
"""
import calendar
import hashlib
import json
import os
import re
import sys
import time

WATCH = (".claude/settings.json", ".claude/settings.local.json", ".claude/CLAUDE.md", ".claude/.credentials.json",
         ".claude/agents", ".claude/commands", ".codex/config.toml", ".codex/auth.json", ".codex/rules",
         ".codex/AGENTS.md", ".kiro/settings", ".kiro/agents", ".kiro/steering", ".config/opencode")
COPIES = "live-home-copies.json"  # in the snapshot's dir: scratch credential copies to re-hash at check


def real_root():
    return os.environ.get("LIVE_HOME_REAL") or os.path.expanduser("~")


def slug(p):
    return re.sub(r"[^A-Za-z0-9]", "-", p)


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
                        out[os.path.relpath(q, root)] = [os.stat(q).st_mtime_ns, sha(q)]
                    except OSError:
                        pass
        elif os.path.isfile(p):
            out[rel] = [os.stat(p).st_mtime_ns, sha(p)]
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
    changed = sorted(k for k in set(now) | set(s["files"]) if now.get(k) != s["files"].get(k))
    line(not changed, "real home: config and credentials files unchanged (%d watched)" % len(s["files"])
         + (" (changed: %s)" % ", ".join(changed) if changed else ""))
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


def copy_ro(src, dst):
    with open(src, "rb") as f:
        b = f.read()
    fd = os.open(dst, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o400)  # O_EXCL: never through an existing link
    with os.fdopen(fd, "wb") as f:
        f.write(b)


def claude_home(d, trusted):
    root = real_root()
    cred = os.path.join(root, ".claude", ".credentials.json")
    if not os.path.isfile(cred):
        print("no %s to carry into a scratch CLAUDE_CONFIG_DIR (a keychain-only login cannot be isolated)" % cred)
        return 2
    try:
        with open(cred) as f:
            exp = (json.load(f).get("claudeAiOauth") or {}).get("expiresAt")
    except (OSError, ValueError):
        exp = None
    need = int(os.environ.get("LIVE_HOME_MIN_TOKEN_MIN") or 45)
    if not exp or exp / 1000 - time.time() < need * 60:
        print("the claude token expires within %d min: run any claude command to refresh it in the real home first"
              % need)
        return 2
    os.makedirs(d, exist_ok=True)
    dst = os.path.join(d, ".credentials.json")
    copy_ro(cred, dst)
    try:
        with open(os.path.join(root, ".claude.json")) as f:
            real = json.load(f)
    except (OSError, ValueError):
        real = {}
    seed = {k: real[k] for k in ("hasCompletedOnboarding", "lastOnboardingVersion", "lastReleaseNotesSeen",
                                 "groveChoiceSeenAt", "oauthAccount", "userID") if k in real}
    seed.setdefault("hasCompletedOnboarding", True)
    seed["projects"] = {os.path.realpath(t): {"hasTrustDialogAccepted": True} for t in trusted}
    with open(os.path.join(d, ".claude.json"), "w") as f:
        json.dump(seed, f)
    with open(os.path.join(d, "settings.json"), "w") as f:
        json.dump({"theme": "dark", "skipDangerousModePermissionPrompt": True}, f)
    record_copy(dst, os.environ.get("LIVE_HOME_SNAPDIR"))
    return 0


def codex_home(d):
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
    os.makedirs(d, exist_ok=True)
    dst = os.path.join(d, "auth.json")
    fd = os.open(dst, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)  # codex opens it read-write; a refresh is caught
    with open(src, "rb") as f, os.fdopen(fd, "wb") as g:
        g.write(f.read())
    record_copy(dst, os.environ.get("LIVE_HOME_SNAPDIR"))
    return 0


def main(a):
    if a[:1] == ["snapshot"] and len(a) == 3:
        return snapshot(a[1], a[2])
    if a[:1] == ["check"] and len(a) == 2:
        return check(a[1])
    if a[:1] == ["claude-home"] and len(a) >= 2:
        return claude_home(a[1], a[2:])
    if a[:1] == ["codex-home"] and len(a) == 2:
        return codex_home(a[1])
    if a[:1] == ["record"] and len(a) == 2:  # a credential copy a caller made itself: hashed and removed at check
        record_copy(os.path.abspath(a[1]), os.environ.get("LIVE_HOME_SNAPDIR"))
        return 0
    print(__doc__, file=sys.stderr)
    return 64


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))

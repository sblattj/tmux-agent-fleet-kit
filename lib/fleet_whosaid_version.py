#!/usr/bin/env python3
"""Does the installed whosaid have the features this box's outbox.json uses? (issue #599)

The outbox sends Teams drafts through whosaid features that first shipped in a given version:
  1.64.0  `drafts send ID --approval-file FILE` (send.command with --approval-file, read only with WHOSAID_DRAFTS_SEND=1)
  1.65.0  `drafts stage-file` (adapter.stage / adapter.replace) and `drafts send --snapshot` (send.command)
  1.66.0  `drafts posted` (adapter.posted)
  1.68.0  `drafts arrived` (adapter.arrived, issue #634)
`fleet doctor install` and `fleet outbox switches` read `whosaid --version` once, with a timeout, and compare it with the
highest minimum the raw outbox.json names. The raw file, not fleet_outbox.load_config: that one drops send.command while
send.enabled is false, and an old whosaid should show up before the first refused send. No whosaid command in
outbox.json, or none on PATH: optional, never a finding. A version that can't be read is a note, never a finding.
"""
import json
import os
import re
import shutil
import subprocess



def timeout_s():
    """FLEET_WHOSAID_VERSION_TIMEOUT in seconds, else 5. Read per call, so a bad value never breaks an import."""
    try:
        t = float(os.environ.get("FLEET_WHOSAID_VERSION_TIMEOUT") or 5)
    except ValueError:
        return 5.0
    return t if t > 0 else 5.0

# (minimum, outbox.json key, what in it needs that version)
SEND_FILE = ((1, 64, 0), "send.command", "drafts send --approval-file")
STAGE_FILE = ((1, 65, 0), "adapter.%s", "drafts stage-file")
SEND_SNAPSHOT = ((1, 65, 0), "send.command", "drafts send --snapshot")
POSTED = ((1, 66, 0), "adapter.posted", "drafts posted")
ARRIVED = ((1, 68, 0), "adapter.arrived", "drafts arrived")
TEAMS_FIND = ((1, 77, 0), "replies.teams.find", "teams find")  # issue #948: a chat looked for by its members


def config_path():
    """$FLEET_OUTBOX_CONFIG, else ${FLEET_CONFIG_DIR:-${XDG_CONFIG_HOME:-~/.config}/fleet}/outbox.json."""
    if os.environ.get("FLEET_OUTBOX_CONFIG"):
        return os.environ["FLEET_OUTBOX_CONFIG"]
    d = os.environ.get("FLEET_CONFIG_DIR") or os.path.join(
        os.environ.get("XDG_CONFIG_HOME") or os.path.join(os.path.expanduser("~"), ".config"), "fleet")
    return os.path.join(d, "outbox.json")


def vstr(v):
    return ".".join(str(n) for n in v)


def program(argv):
    """The program an argv runs: past `env` and its NAME=VALUE words, as fleet_update_migration does."""
    if not isinstance(argv, list) or not all(isinstance(w, str) for w in argv):
        return None, []
    words = argv[1:] if argv and os.path.basename(argv[0]) == "env" else list(argv)
    while words and "=" in words[0] and not words[0].startswith("-"):
        words = words[1:]
    return (words[0], words[1:]) if words else (None, [])


def is_whosaid(prog):
    return bool(prog) and os.path.basename(prog) == "whosaid"


def needs(cfg):
    """(program, [(minimum, key, feature)]) for a raw outbox.json object. program: the first whosaid the file runs."""
    ad = cfg.get("adapter") if isinstance(cfg.get("adapter"), dict) else {}
    sd = cfg.get("send") if isinstance(cfg.get("send"), dict) else {}
    found, prog = [], None
    for key in ("list", "show", "stage", "replace", "reconcile", "posted", "arrived"):
        p, rest = program(ad.get(key))
        if not is_whosaid(p):
            continue
        prog = prog or p
        if key in ("stage", "replace") and "stage-file" in rest:
            m, k, f = STAGE_FILE
            found.append((m, k % key, f))
        if key == "posted":
            found.append(POSTED)
        if key == "arrived":
            found.append(ARRIVED)
    rp = cfg.get("replies") if isinstance(cfg.get("replies"), dict) else {}
    teams = rp.get("teams") if isinstance(rp.get("teams"), dict) else {}
    p, rest = program(teams.get("find"))
    if is_whosaid(p) and rest[:2] == ["teams", "find"]:
        prog = prog or p
        found.append(TEAMS_FIND)
    p, rest = program(sd.get("command"))
    if is_whosaid(p):
        prog = prog or p
        if "--approval-file" in rest:
            found.append(SEND_FILE)
        if "--snapshot" in rest:
            found.append(SEND_SNAPSHOT)
    return prog, found


_installed = {}


def installed(prog, timeout=None):
    """(path, version tuple | None, why). path None: not on PATH. Asked once per process and program (#843: switches
    reads it for the version note and for where the next Teams stage goes)."""
    timeout = timeout or timeout_s()
    path = shutil.which(prog) if prog else None
    key = path or prog
    if key in _installed:
        return _installed[key]
    _installed[key] = res = _ask(path, prog, timeout)
    return res


def _ask(path, prog, timeout):
    if not path:
        return None, None, "%s is not on PATH" % (prog or "whosaid")
    try:
        r = subprocess.run([path, "--version"], capture_output=True, encoding="utf-8", errors="replace",
                           stdin=subprocess.DEVNULL, timeout=timeout, check=False)
    except subprocess.TimeoutExpired:
        return path, None, "`whosaid --version` did not answer within %gs" % timeout
    except OSError as e:
        return path, None, "`whosaid --version` did not run: %s" % e
    m = re.search(r"\b(\d+)\.(\d+)\.(\d+)\b", r.stdout or "")
    if r.returncode != 0 or not m:
        return path, None, "`whosaid --version` printed no version (exit %d)" % r.returncode
    return path, tuple(int(x) for x in m.groups()), ""


def check(timeout=None):
    """One dict: status none|absent|ok|old|unknown|unreadable, path, config, have, need, by (the keys that need it),
    and a one-line reason. Only `old` is a finding."""
    p = config_path()
    out = {"config": p, "path": None, "have": None, "need": None, "by": []}
    if not os.path.exists(p):
        return dict(out, status="none", reason="no outbox.json, so nothing needs whosaid")
    try:
        with open(p) as f:
            cfg = json.load(f)
        if not isinstance(cfg, dict):
            raise ValueError("not a JSON object")
    except (OSError, ValueError, RecursionError) as e:
        return dict(out, status="unreadable", reason="outbox.json can't be read (%s); the version was not checked" % e)
    prog, found = needs(cfg)
    if not prog:
        return dict(out, status="none", reason="outbox.json runs no whosaid command")
    need = max((m for m, _, _ in found), default=None)
    by = sorted({"%s (%s)" % (k, f) for m, k, f in found if m == need})
    out.update(need=vstr(need) if need else None, by=by)
    path, have, why = installed(prog, timeout)
    out.update(path=path, have=vstr(have) if have else None)
    if not path:
        return dict(out, status="absent", reason="outbox.json runs whosaid, but " + why)
    if have is None:
        return dict(out, status="unknown", reason=why + "; the version was not checked")
    if need is None:
        return dict(out, status="ok", reason="whosaid %s; outbox.json uses no feature with a minimum version"
                    % vstr(have))
    if have < need:
        return dict(out, status="old", reason="whosaid %s is older than %s, which outbox.json needs for %s"
                    % (vstr(have), vstr(need), ", ".join(by)))
    return dict(out, status="ok", reason="whosaid %s meets %s (%s)" % (vstr(have), vstr(need), ", ".join(by)))


def fix(c):
    return "upgrade whosaid to %s or later (or drop %s from %s)" % (c["need"], ", ".join(b.split(" ")[0] for b in c["by"]),
                                                                    c["config"])

"""What is looked at after each step. Every check returns the problems it found, one line each; [] means it holds."""
import json
import os
import time

from .fleet import diff, snapshot
from .seed import DRAFT, RETIRED, jsonl, read_json, save_path

USER_FILES = ("config/roles.toml", "config/outbox.json", "home/.claude/settings.json", "home/.claude/skills/mine",
              "home/.claude/CLAUDE.md", "home/.codex/config.toml", "x/config/opencode/plugins/mine.js")
# what the old desks leave on disk; the update reads these and changes none
OLD_FILES = tuple("state/inbox/%s.%s" % (d, e) for d in RETIRED for e in ("jsonl", "cursor")) + (
    "state/watch/held.jsonl", "state/watch/cursors.json", "state/watch.json", "state/table", "state/pr-loops.json", "state/pr-ledger.jsonl", "state/inbox/w-codex.jsonl")
GH_WRITES = ("-X", "--method", "-f", "-F", "--field", "--raw-field", "--input")


def files(fleet, names):
    out = {}
    for n in names:
        p = fleet.tmp / n
        if p.is_dir():
            out.update({"%s/%s" % (n, k): v for k, v in snapshot(p).items()})
        elif p.exists():
            out[n] = (p.stat().st_mode & 0o777, p.read_bytes())
    return out


def same(before, fleet, names):
    return diff(before, files(fleet, names))


def everything(fleet):
    """Kit with .git, config, state, HOME, XDG dirs and panes, for 'nothing changed'."""
    out = {}
    for n in ("dotfiles", "kit", "config", "state", "home", "x", "prefix"):
        out.update({"%s/%s" % (n, k): v for k, v in snapshot(fleet.tmp / n).items()})
    out.update({"pane " + k: v for k, v in fleet.panes().items()})
    return out


def untouched(before, fleet):
    return diff(before, everything(fleet))


def desks(fleet, want, gone=()):
    live = fleet.live()
    return ["%s is still live" % d for d in gone if d in live] + ["%s isn't live" % d for d in sorted(set(want) - live)]


def runs(pid):
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    return True


def processes(fleet, desk, want):
    """So many processes of the desk's CLI run, whatever the roster says."""
    n = len({c["pid"] for c in fleet.logged("cli") if c["name"] == desk and runs(c["pid"])})
    return [] if n == want else ["%d processes of %s, expected %d" % (n, desk, want)]


def sessions(before, fleet, names):
    now = fleet.roster()
    return ["%s had session %s and has %s" % (n, before[n].get("session_id"), now.get(n, {}).get("session_id"))
            for n in names if now.get(n, {}).get("session_id") != before[n].get("session_id")]


def retired(fleet, want=True):
    """The old desks are recorded as retired, or, after the way back, none is."""
    off = read_json(fleet.state / "desks-off.json", {})
    return ["%s is %sretired in desks-off.json" % (d, "not " if want else "still ") for d in RETIRED
            if ((off.get(d) or {}).get("retired") is True) != want]


def schedule(fleet, want=True):
    """The program that polls instead of the old desks runs, or is stopped again."""
    r = fleet.fleet("schedule", "status", "--json", code=None)
    try:
        up = json.loads(r.stdout)["running"]
    except (ValueError, KeyError):
        return [] if not want else ["no answer: %s" % (r.stdout + r.stderr).strip()[:200]]
    return [] if up == want else ["it %s" % ("runs" if up else "doesn't run")]


def feed(fleet):
    """Only `fleet learn sync`, a job of the 1.0 schedule, may read the feed, and with its own position, not WATCH's."""
    p = fleet.log / "feed.txt"
    runs = p.read_text().splitlines() if p.exists() else []
    return ["run with " + r[:300] for r in runs if not ("fleet_learn.py sync" in r and r.startswith("cursor= by"))]


def restart_lines(old, fleet):
    """What the way back adds to the old desks' inboxes: {desk: [key]}, and the problems. Only the restart's own line may."""
    keys, bad = {}, []
    for d in RETIRED:
        name = "state/inbox/%s.jsonl" % d
        was, now = old[name][1], (fleet.tmp / name).read_bytes()
        rows = [json.loads(ln) for ln in now[len(was):].splitlines()]
        keys[d] = ["inbox/%s.jsonl#%s" % (d, r["id"]) for r in rows]
        if not now.startswith(was):
            bad.append("%s's old lines changed" % d)
        bad += ["%s has a line from %s" % (d, r.get("from")) for r in rows if r.get("from") != "desk-restart"]
    return keys, bad


def lanes(before, panes, fleet, names):
    """Worker lanes go on in the same pane with the same process."""
    now, after = fleet.roster(), fleet.panes()
    out = []
    for n in names:
        pane = before[n].get("pane")
        if now.get(n, {}).get("status") != before[n].get("status"):
            out.append("%s was %s and is %s" % (n, before[n].get("status"), now.get(n, {}).get("status")))
        if pane in panes and after.get(pane, ("",))[0] != panes[pane][0]:
            out.append("%s lost its process in pane %s" % (n, pane))
    return out


def in_place(fleet):
    """Open calls, the staged draft and a lane's PR are where they were, each once."""
    out = []
    calls = [r for r in jsonl(fleet.state / "decisions.jsonl") if "seed-call" in r.get("question", "")]
    for asker in ("WATCH", "w-codex"):
        mine = [r for r in calls if "from %s:" % asker in r["question"]]
        if len(mine) != 1 or mine[0].get("status") != "open":
            out.append("the call from %s is there %d times, status %s" % (asker, len(mine), [r.get("status") for r in mine]))
    row = read_json(fleet.state / "outbox/ledger.json", {}).get("deploy-note") or {}
    body = fleet.state / "outbox/bodies/deploy-note.md"
    if row.get("state") != "staged":
        out.append("the draft is %s, not staged" % row.get("state"))
    if not body.exists() or body.read_text() != DRAFT:
        out.append("the draft's text changed")
    lane = read_json(fleet.state / "pr-loops.json", {}).get("loops", {}).get("org/project#2", {}).get("lane")
    if lane != "w-codex":
        out.append("the lane's PR belongs to %s" % lane)
    return out


def outside(fleet):
    """No message to a person and no write to a code host. A read by gh may be tried; the stub refuses it."""
    out = []
    for c in fleet.logged("outside"):
        a = c["argv"]
        read = a[:1] in (["auth"], ["search"]) or a[:2] in (["pr", "view"], ["pr", "list"], ["pr", "checks"]) or (
            a[:1] == ["api"] and not any(x in GH_WRITES for x in a))
        if c["cmd"] != "gh" or not read:
            out.append("%s %s" % (c["cmd"], " ".join(a)[:200]))
    return out


def read_back(fleet, items, inbox=True):
    """One message per desk that has items, naming the file; none for anybody else. DECIDE gets INBOX's when that is down."""
    path = str(save_path(fleet))
    want = {"DECIDE" if i["to"] == "INBOX" and not inbox else i["to"] for rows in items.values() for i in rows}
    out = []
    for p in sorted((fleet.state / "inbox").glob("*.jsonl")):
        n = sum(path in m.get("text", "") for m in jsonl(p))
        if n != (p.stem in want):
            out.append("%s has %d read-back messages, expected %d" % (p.stem, n, p.stem in want))
    return out + ["%s has no inbox" % d for d in sorted(want) if not (fleet.state / "inbox" / (d + ".jsonl")).exists()]


def receipt(fleet, items, done=0):
    r = fleet.fleet("saved-work", "receipt", "--json", code=None)
    if r.returncode:
        return ["fleet saved-work receipt exits %d: %s" % (r.returncode, (r.stderr or r.stdout).strip()[:200])]
    got, n = json.loads(r.stdout), sum(map(len, items.values()))
    want = {"saved": n, "done": done, "open": n - done}
    return ["the receipt says %s %s, expected %d" % (k, got.get(k), v) for k, v in want.items() if got.get(k) != v]


def answers(fleet, names):
    """A message from a lane reaches each desk: one inbox line, and its CLI gets the wake."""
    out = []
    for d in sorted(names):
        mark = "ping-%s-%d" % (d, time.monotonic_ns())
        n = len(fleet.logged("typed"))

        def woken():
            # Codex gets its wake from `codex queue` with the message, the others from a typed line
            return any(t["name"] == d for t in fleet.logged("typed")[n:]) or any(
                c["cli"] == "codex" and c["argv"][:1] == ["queue"] and mark in " ".join(c["argv"]) for c in fleet.logged("cli"))
        r = fleet.run("python3", fleet.kit / "lib/fleet_mesh.py", "send", "w-codex", d, mark, code=None)
        said = (r.stdout + r.stderr).strip()[:200]
        box = fleet.state / "inbox" / (d + ".jsonl")
        if d not in fleet.live() or not box.exists() or box.read_text().count(mark) != 1:
            out.append("%s isn't live or didn't get the message once (%s)" % (d, said))
            continue
        if d == "DECIDE":
            continue  # never typed into; only a real CLI can show that it wakes
        end = time.monotonic() + 20
        while time.monotonic() < end and not woken():
            time.sleep(0.2)
        if not woken():
            out.append("%s got no wake (%s)" % (d, said))
    return out

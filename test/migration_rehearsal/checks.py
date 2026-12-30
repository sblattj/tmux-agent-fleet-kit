"""What is looked at after each step. Every check returns the problems it found, one line each; [] means it holds."""
import re

from .fleet import diff, snapshot
from .seed import jsonl, save_path

OBJECTS = re.compile(r"(?:^|/)\.git/(?:modules/.+/)?objects/(.*)$")


def housekeeping(path):
    """git's own object-store upkeep, which it may do on any run (gc.auto, fetch.writeCommitGraph, maintenance) and which
    holds no tree, ref or HEAD state: commit-graph files, pack indexes, info/packs. Which of these appear depends on the
    git version and config of the machine, so a byte compare of them is not a check of the update."""
    m = OBJECTS.search(path)  # a submodule kit keeps its objects in .git/modules/<name>/objects/
    if not m:
        return False
    rest = m.group(1)
    name = rest.rsplit("/", 1)[-1]
    return (rest in ("info", "info/packs", "info/commit-graph") or rest.startswith("info/commit-graphs")
            or name.startswith("multi-pack-index") or (rest.startswith("pack/") and name.endswith((".idx", ".rev", ".bitmap", ".midx", ".mtimes"))))


def everything(fleet):
    """Kit with .git, config, state, HOME, XDG dirs and panes, for 'nothing changed'."""
    out = {}
    for n in ("dotfiles", "kit", "config", "state", "home", "x", "prefix"):
        out.update({"%s/%s" % (n, k): v for k, v in snapshot(fleet.tmp / n).items() if not housekeeping(k)})
    out.update({"pane " + k: v for k, v in fleet.panes().items()})
    return out


# The schedule's jobs (started by desks up, run on the supervisor's own timer, never by `fleet update`) write runtime
# state the first time they run: locks, cursors, caches, the repo offer log. On a slow runner that lands between two
# snapshots. state/schedule/ holds only job records, so any line there is runtime. In learn/, pr-sweep/ and watch/ only
# an `added` line is: those dirs also hold the human's choices and config (learn.json, accepted-repos.json,
# active-config.json, repos-ask.json ...), so a changed or removed line there still counts.
SCHEDULE_DIR = "state/schedule"
JOB_DIRS = ("state/learn", "state/pr-sweep", "state/watch")
# The tick-hooks job (#787) keeps its runtime files at the top of state/: its first run makes its lock and the hold
# recheck's, and may write the recheck and register-renew records. Only an `added` line is runtime; wake.json and any
# changed or removed line still count (#800).
JOB_FILES = ("state/tick-hooks.lock", "state/hold-recheck.lock", "state/hold-recheck.json",
             "state/register-renew.json", "state/logs/register-renew.log")
# Its hooks-only tick also runs the approval-dialog check (#370), whose first run makes state/approval-dialog/ and its
# lock and may write an episode file there; only an `added` line is runtime (#804).
JOB_DIRS += ("state/approval-dialog",)
# Its first tick also makes the decisions desk's intake lock and the tick's saved lane and folder lists (#1204).
JOB_DIRS += ("state/decide", "state/tick-cache")


def schedule_runtime(line):
    """True for a diff() line about runtime state the schedule's jobs write while they run."""
    what, _, path = line.partition(" ")
    if path == SCHEDULE_DIR or path.startswith(SCHEDULE_DIR + "/"):
        return True
    return what == "added" and (path in JOB_FILES or any(path == d or path.startswith(d + "/") for d in JOB_DIRS))


def untouched(before, fleet):
    return diff(before, everything(fleet))


def desks(fleet, want, gone=()):
    live = fleet.live()
    return ["%s is still live" % d for d in gone if d in live] + ["%s isn't live" % d for d in sorted(set(want) - live)]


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

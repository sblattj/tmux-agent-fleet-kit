#!/usr/bin/env python3
"""fleet probe hear: LISTEN (issue #208; WATCH before it) asks for a probe when a live call names a PR, ticket, build or repo (issue #86), or
describes a problem (issue #144).

  whosaid live follow --agent --cursor-file F | fleet probe hear [--config FILE] [--plain]

Reads call lines on stdin: `whosaid live follow --agent` events (only `utterance` events count; call_started and
call_ended start and end a call), or any line `fleet listen` parses ({"clock","speaker","text"} JSON, or
"[hh:mm:ss] Speaker: text"). For a line that names a repo target it sends DECIDE one mesh line:

  PROBE-ASK <owner/repo> "<the line>" (<speaker>, <clock>)

DECIDE's `fleet decisions intake` turns it into `fleet probe start <owner/repo> --what "<the line>"`, and the
probe's report comes back as a yes / no / nuke call. `fleet listen` (the LISTEN UI) runs the same filter on its
routable lines.

Mentions (a line may name several):
  forge URL     https://github.com/<o>/<r>[/pull/N|/issues/N|/actions/runs/N|/commit/SHA|...]
  ref           <o>/<r>#N
  alias         a word in probe.aliases (case-insensitive): a ticket prefix ("WID" also matches WID-42),
                a repo nickname ("widget"); "default" is the repo for a bare "PR 12", "build 3401", "#12"
  An unmapped ticket, or a bare number with no default, is not probed.
Problems (issue #144): a line that names no target but states a problem (a failure, a timeout, a regression, a
slowdown, "we don't know why") starts one read-only problem probe through `fleet probe start --problem`: LISTEN
registers the probe row and sends ROUTE one PROBE-REQUEST (the only line LISTEN ever sends ROUTE). The probe looks
for likely causes and fixes across the candidate repos, and its findings come back to DECIDE as a call whose options
are its solutions, plus no and nuke. The candidates are the repos the human accepted (#181: watch/accepted-repos.json
plus literal watch.json github repos lists, read at each problem; a private account's repos are left out), narrowed to probe.problemRepos when that is set;
problemRepos never adds an unaccepted repo and aliases.default adds none. Nothing accepted: not probed, noted. Problem probes stop while `fleet auto status` says LISTEN is off (#142), and start only during an active whosaid
call (#166): between call_started and call_ended on the stream, else while a live transcript ($FLEET_LIVE_GLOB, see
fleet_live_nudge) is still growing and its meta does not say ended. An explicit call_ended wins; unknown is not live.

Work calls (issue #327): the stream carries no call source, so every call is a work call unless probe.callScope is
"personal". A work call's problem candidates and PROBE-ASK targets keep only repos of a work owner (probe.workOwners,
plus the owners of a watch.json prSweep github entry marked "work": true); nothing fits, nothing is sent and a note
says so, never a fallback to other accepted repos. A call proxied to another box (call_proxied: a `whosaid live pull`
mirror, or a running `whosaid live serve`) sends nothing at all, whatever the config.

Filter, per call: one ask per target and one problem probe per problem (dedup); at most probe.maxPerCall asks (default 5); at least probe.minGapSec
seconds between asks (default 60). A target dropped by the cap or the gap is noted once and not queued for later.
Lines that look like secrets are never sent. It only sends a message: nothing is written to a source system.

Config: the "probe" object of listener.json ($FLEET_STATE/listener.json, or --config FILE):
  {"probe": {"enabled": true, "aliases": {"WID": "acme/widget", "default": "acme/widget"},
             "problemRepos": ["acme/platform"], "problems": true, "maxPerCall": 5, "minGapSec": 60,
             "workOwners": ["acme"], "callScope": "work"}}
"""
import argparse
import json
import os
import re
import sys
import time

LIB = os.path.dirname(os.path.abspath(__file__))
if LIB not in sys.path:
    sys.path.insert(0, LIB)

import fleet_mesh as mesh  # noqa: E402
from fleet_githost_names import LOGIN  # noqa: E402

_REPO = r"[A-Za-z0-9][A-Za-z0-9._-]{0,99}/[A-Za-z0-9._-]{1,100}"
_TARGET = re.compile(r"^%s$" % _REPO)
R_URL = re.compile(r"https?://(?:www\.)?github\.com/(%s)/([A-Za-z0-9._-]{1,100})" % LOGIN, re.I)
R_REF = re.compile(r"(?<![\w./-])([A-Za-z0-9][A-Za-z0-9._-]{0,99})/([A-Za-z0-9._-]{1,100})#(\d+)\b")
R_BARE = re.compile(r"\b(?:pr|pull request|merge request|mr|build|run|pipeline|issue|ticket)\s*#?\s*(\d+)\b|(?<![\w/])#(\d+)\b",
                    re.I)
DEFAULTS = {"enabled": True, "aliases": {}, "maxPerCall": 5, "minGapSec": 60, "problems": True, "problemRepos": [],
            "workOwners": [], "callScope": None}
# Issue #327: the live call stream carries no call source, so a call is a work call unless the box says otherwise
# (probe.callScope "personal"). The one switch for that default.
DEFAULT_SCOPE = "work"
SCOPES = ("work", "personal")
_OWNER = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,99}$")

# Issue #144: a problem statement on the call. Each pattern names the kind of problem it is.
PROBLEM_PATTERNS = [
    ("timeout", r"\btim(?:ed|es|ing)\s+out\b|\btimeouts?\b"),
    ("slowdown", r"\b(?:got|gets|getting|is|are|was|were|became|been|so|really|very|too)\s+(?:\w+\s+)?(?:slow|slower|sluggish)\b"
                 r"|\bslow(?:ed|s|ing)\s+down\b|\bslowness\b|\blatency\s+(?:spike|jump|went\s+up)"),
    ("regression", r"\bregress(?:ed|ion|ions|es)?\b|\bstopped\s+working\b|\bsince\s+the\s+last\s+(?:deploy|release|update)"),
    ("failure", r"\b(?:fail(?:s|ed|ing|ure|ures)?|crash(?:ed|es|ing)?|broke|broken|erroring|errors?\s+out|went\s+red"
                r"|is\s+red|flaky|flak(?:ing|es)|hangs?|hanging|hung|stuck|outage|is\s+down|went\s+down|leak(?:s|ing)?)\b"
                r"|\b(?:isn't|is\s+not|doesn't|does\s+not|don't|not)\s+work(?:ing)?\b"),
    ("unknown cause", r"\b(?:don't|do\s+not|no\s+one|nobody)\s+(?:\w+\s+)?knows?\s+why\b|\bno\s+idea\s+why\b"
                      r"|\bnot\s+sure\s+why\b"),
]
_PROBLEM_RE = [(k, re.compile(p, re.I)) for k, p in PROBLEM_PATTERNS]
_STOP = set("""a an the and or but so to of in on at for with from by is are was were be been it its this that these
those we our us i you he she they them my your yeah yes no ok okay just again still also too very really some any
has have had do does did not this week today yesterday night last time times twice once after before since""".split())


def config(raw):
    """listener.json's "probe" object with defaults filled in. Bad alias values (not owner/repo) are dropped."""
    c = dict(DEFAULTS)
    c.update(dict(raw or {}))
    c["aliases"] = {str(k): str(v) for k, v in dict(c.get("aliases") or {}).items() if valid_target(str(v))}
    c["maxPerCall"] = int(c.get("maxPerCall", 5))
    c["minGapSec"] = float(c.get("minGapSec", 60))
    c["problems"] = bool(c.get("problems", True))
    c["problemRepos"] = [str(r) for r in list(c.get("problemRepos") or []) if valid_target(str(r))]
    c["workOwners"] = [str(o) for o in list(c.get("workOwners") or []) if _OWNER.match(str(o))]
    c["callScope"] = c.get("callScope") if c.get("callScope") in SCOPES else DEFAULT_SCOPE
    return c


def _watch_repos_mod():
    import importlib.util
    spec = importlib.util.spec_from_file_location("fleet_watch_repos", os.path.join(LIB, "fleet_watch_repos.py"))
    wr = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(wr)
    return wr


def work_owners(cfg, state=None):
    """Issue #327: the GitHub owners a work call may probe: probe.workOwners, plus the `owners` of every watch.json
    prSweep github entry marked "work": true. Lowercased; [] when none, so a work call probes nothing."""
    out = [o.lower() for o in config(cfg).get("workOwners") or []]
    try:
        w = _watch_repos_mod()._watch_cfg(state) or {}
    except Exception:
        w = {}
    for h in ((w.get("prSweep") or {}).get("hosts") or []):
        if isinstance(h, dict) and h.get("kind") == "github" and h.get("work") is True:
            out += [str(o).lower() for o in (h.get("owners") or []) if _OWNER.match(str(o))]
    return list(dict.fromkeys(out))


def is_work_repo(repo, owners):
    return str(repo or "").split("/", 1)[0].lower() in set(owners or [])


def work_filter(cfg, repos, owners=None, state=None):
    """Issue #327: the repos a probe built from this box's call text may aim at. A personal-scope box keeps them all;
    a work call keeps only work owners' repos. `owners` (work_owners) is read when not given."""
    if config(cfg)["callScope"] == "personal":
        return list(repos or [])
    owners = work_owners(cfg, state) if owners is None else owners
    return [r for r in repos or [] if is_work_repo(r, owners)]


WORK_NOTE = ("not a work repo: a work call probes only repos of probe.workOwners or a prSweep github entry marked "
             "\"work\": true")
NO_WORK_NOTE = ("no work repo to search: a work call probes only accepted repos of probe.workOwners or a prSweep "
                "github entry marked \"work\": true; nothing else is searched")


def problem_kind(text):
    """The kind of problem a line states ("timeout", "slowdown", "regression", "failure", "unknown cause"), or None."""
    for kind, rx in _PROBLEM_RE:
        if rx.search(text or ""):
            return kind
    return None


def _words(text):
    return set(w for w in re.findall(r"[a-z0-9][a-z0-9_-]*", (text or "").lower()) if w not in _STOP and len(w) > 2)


def same_problem(a, b):
    """Two lines state the same problem when they share most of their content words (dedup per problem per call)."""
    wa, wb = _words(a), _words(b)
    if not wa or not wb:
        return False
    return len(wa & wb) / float(min(len(wa), len(wb))) >= 0.5


def problem_candidates(cfg, accepted):
    """Repos a problem with no target in it is probed across (#181): the repos the human accepted, narrowed to
    probe.problemRepos when that is set. problemRepos never adds an unaccepted repo and aliases.default adds nothing;
    nothing accepted means no candidate. Matching ignores case; the accepted spelling is kept."""
    acc = {}
    for r in accepted or []:
        if isinstance(r, str) and valid_target(r):
            acc.setdefault(r.lower(), r)
    narrow = [r.lower() for r in cfg.get("problemRepos") or [] if valid_target(r)]
    keys = list(dict.fromkeys(narrow)) if narrow else list(acc)
    return [acc[k] for k in keys if k in acc]


def accepted_repos(state=None):
    """Every repo the human accepted (fleet_watch_repos.all_accepted); [] on any doubt, so a probe never runs on an
    unread list."""
    try:
        import importlib.util
        spec = importlib.util.spec_from_file_location("fleet_watch_repos", os.path.join(LIB, "fleet_watch_repos.py"))
        wr = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(wr)
        return wr.all_accepted(state)
    except Exception:
        return []


def problem_statement(kind, text):
    return "%s: %s" % (kind, " ".join(text.replace('"', "'").split())[:160])


def valid_target(t):
    return bool(_TARGET.match(t or "")) and ".." not in t


def _clean_repo(r):
    r = re.sub(r"\.git$", "", r).rstrip(".,;:!?)")
    return r


def mentions(text, aliases):
    """Repo targets a line names, in order of first appearance, deduped."""
    found = []
    for m in R_URL.finditer(text):
        found.append((m.start(), "%s/%s" % (m.group(1), _clean_repo(m.group(2)))))
    for m in R_REF.finditer(text):
        found.append((m.start(), "%s/%s" % (m.group(1), m.group(2))))
    for k, v in aliases.items():
        if k == "default":
            continue
        m = re.search(r"(?<![\w/])%s(?![\w/])" % re.escape(k), text, re.I)
        if m:
            found.append((m.start(), v))
    if not found and aliases.get("default"):
        m = R_BARE.search(text)
        if m:
            found.append((m.start(), aliases["default"]))
    out = []
    for _, t in sorted(found, key=lambda x: x[0]):
        if valid_target(t) and t not in out:
            out.append(t)
    return out


def ask_line(target, text, speaker, clock):
    quote = " ".join(text.replace('"', "'").split())[:300]
    return 'PROBE-ASK %s "%s" (%s, %s)' % (target, quote, speaker or "?", clock or "?")


class ProbeAsks:
    """Per-call filter and sender. send(line) delivers one line to DECIDE; note(text) shows a pane note.
    problem(text, speaker, clock, statement, candidates) starts one problem probe and returns the line it sent
    (issue #144); None (the default) turns problem detection off for this caller."""

    def __init__(self, cfg, send, note=None, now=time.time, is_secret=None, problem=None, live=None, accepted=None,
                 owners=None, proxied=None):
        self.cfg = config(cfg)
        self.proxied = proxied or call_proxied  # #327: a proxied call starts no probe at all
        self.owners = owners or (lambda: work_owners(self.cfg))  # #327: read at each line, like the accepted list
        self.send = send
        self.problem = problem
        self.accepted = accepted or accepted_repos  # #181: read at each problem, so an accept or drop applies at once
        self.live = live or live_call_active  # #166: problem probes only during an active whosaid call
        self.note = note or (lambda s: None)
        self.now = now
        self.is_secret = is_secret or (lambda s: False)
        self.new_call(None)

    def new_call(self, call_id):
        self.call = call_id
        self.asked = {}  # target -> clock of the ask
        self.dropped = set()
        self.last = None
        self.problems = []  # the first line of each problem probed (or dropped) this call
        self.proxied_noted = False

    def hear(self, text, speaker="", clock="", call_id=None):
        """One final line of the call. Returns the PROBE-ASK lines sent for it."""
        if call_id is not None and call_id != self.call:
            self.new_call(call_id)
        if not self.cfg["enabled"] or not text or self.is_secret(text):
            return []
        try:
            proxied = bool(self.proxied())
        except Exception:
            proxied = True
        if proxied:  # #327: checked before any match, so nothing from a proxied call is sent
            if not self.proxied_noted:
                self.proxied_noted = True
                self.note("probes off: %s" % PROXIED_NOTE)
            return []
        sent = []
        targets = mentions(text, self.cfg["aliases"])
        if not targets:
            return self._hear_problem(text, speaker, clock)
        try:
            owners = self.owners()
        except Exception:
            owners = []
        for target in targets:
            if target in self.asked:
                continue  # dedup: one ask per target per call
            if not work_filter(self.cfg, [target], owners):  # #327: a work line never goes to a non-work repo
                if target not in self.dropped:
                    self.dropped.add(target)
                    self.note("probe ask for %s not sent (%s)" % (target, WORK_NOTE))
                continue
            why = self._gate()
            if why:
                if target not in self.dropped:
                    self.dropped.add(target)
                    self.note("probe ask for %s not sent (%s)" % (target, why))
                continue
            line = ask_line(target, text, speaker, clock)
            self.send(line)
            self.asked[target] = clock
            self.last = self.now()
            sent.append(line)
        return sent

    def _gate(self):
        if len(self.asked) >= self.cfg["maxPerCall"]:
            return "the cap of %d probe asks this call" % self.cfg["maxPerCall"]
        if self.last is not None and self.now() - self.last < self.cfg["minGapSec"]:
            return "the %gs gap between probe asks" % self.cfg["minGapSec"]
        return None

    def _hear_problem(self, text, speaker, clock):
        """Issue #144: a line with no target that states a problem starts one problem probe. Same cap, gap and
        dedup as target asks; a dropped problem is noted once and not queued."""
        if self.problem is None or not self.cfg["problems"]:
            return []
        kind = problem_kind(text)
        if not kind or any(same_problem(text, p) for p in self.problems):
            return []
        self.problems.append(text)
        short = " ".join(text.split())[:60]
        try:
            any_cands = problem_candidates(self.cfg, self.accepted())
        except Exception:
            any_cands = []
        try:
            cands = work_filter(self.cfg, any_cands, self.owners())  # #327: no fallback to non-work repos
        except Exception:
            cands = []
        why = None if cands else (NO_WORK_NOTE if any_cands else (
            "no accepted repo to search: the human accepts repos with `fleet watch repos accept`; "
            "probe.problemRepos only narrows that list"))
        if not why:
            try:
                live = bool(self.live())
            except Exception:
                live = False
            why = None if live else "no active whosaid call"
        why = why or self._gate()
        if why:
            self.note('problem probe for "%s" not sent (%s)' % (short, why))
            return []
        try:
            line = self.problem(text, speaker, clock, problem_statement(kind, text), cands)
        except Exception as e:  # a refused start (auto off, nuked, busy) is a note, never a crash of the watch
            self.note('problem probe for "%s" not started: %s' % (short, e))
            return []
        if not line:
            return []
        self.asked["problem:%d" % len(self.problems)] = clock
        self.last = self.now()
        return [line]


SERVE_PATTERN = r"whosaid[^ ]* +live +serve"
PROXIED_NOTE = ("this call is proxied to another box (whosaid live serve or pull) or another fleet owns its account: "
                "no probe, whatever the config")


def call_proxied(now=None):
    """Issue #327: the call is proxied to another box, so no probe starts from it, whatever the config. Proxied: a
    live transcript ($FLEET_LIVE_GLOB) still growing, not ended, whose meta says "source": "remote:<url>" (this box
    mirrors another one's call with `whosaid live pull`), or a running `whosaid live serve` (this box serves its call
    to another; $FLEET_LIVE_SERVE_PATTERN, a pgrep -f regex, overrides the match). Doubt (pgrep fails) is proxied. With account routing on (#495), so is a
    growing call that went to another fleet; an unsettled one is waited for."""
    import subprocess
    try:
        import importlib.util
        spec = importlib.util.spec_from_file_location("fleet_live_nudge", os.path.join(LIB, "fleet_live_nudge.py"))
        ln = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(ln)
        import glob as _glob
        t = time.time() if now is None else now
        routed = ln.calls_routed()
        end = time.monotonic() + ln.route_wait()  # one wait for all of them
        for p in _glob.glob(ln.live_glob()):
            try:
                m = ln.meta(p)
                if (os.path.isfile(p) and t - os.path.getmtime(p) <= ln.grow_secs() and not m.get("ended")
                        and (str(m.get("source") or "").startswith("remote:")
                             or (routed and not ln.wait_settled(p, end)))):
                    return True
            except OSError:
                continue
    except Exception:
        return True
    pat = os.environ.get("FLEET_LIVE_SERVE_PATTERN") or SERVE_PATTERN
    try:
        rc = subprocess.run(["pgrep", "-f", pat], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                            timeout=10).returncode
    except (OSError, subprocess.SubprocessError):
        return True
    return rc != 1  # 0: a serve runs; 1: none; anything else: doubt


def live_call_active(now=None):
    """Issue #166: a whosaid call is active when a live transcript ($FLEET_LIVE_GLOB, else live-nudge.json's glob,
    else ~/Recordings/.live/*.jsonl) was written within GROW seconds and its meta line does not say ended. Any doubt
    (no file, unreadable, no fleet_live_nudge) is not live."""
    try:
        import importlib.util
        spec = importlib.util.spec_from_file_location("fleet_live_nudge", os.path.join(LIB, "fleet_live_nudge.py"))
        ln = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(ln)
        import glob as _glob
        t = time.time() if now is None else now
        for p in _glob.glob(ln.live_glob()):
            try:
                if os.path.isfile(p) and t - os.path.getmtime(p) <= ln.grow_secs() and not ln.meta(p).get("ended"):
                    return True
            except OSError:
                continue
    except Exception:
        return False
    return False


def start_problem(text, speaker, clock, statement, candidates, cli="claude", probe_cfg=None):
    """Register one problem probe (fleet_probe.start_problem) and return the PROBE-REQUEST it sent ROUTE, or raise
    with why it didn't start (LISTEN auto off, no live call, nuked, busy)."""
    import fleet_probe
    pid, res = fleet_probe.start_problem(candidates, statement, text, speaker=speaker, clock=clock, cli=cli,
                                           live_checked=True,  # #208: the caller heard it on a live call
                                           probe_cfg=probe_cfg)  # #327: the caller's own probe config
    first = (res or "").split("\n")[0]
    if not first.startswith("PROBE-REQUEST"):
        raise ValueError(first[:200] or "not started")
    return res


# ---------------------------------------------------------------- CLI: fleet probe hear

def _load_listen():
    import importlib.util
    spec = importlib.util.spec_from_file_location("fleet_listen", os.path.join(LIB, "fleet_listen.py"))
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m


def read_cfg(path):
    p = path or os.path.join(mesh.state_dir(), "listener.json")
    if not os.path.exists(p):
        if path:
            raise ValueError("no config at %s" % path)
        return {}
    with open(p) as f:
        text = "\n".join(ln for ln in f.read().split("\n") if not ln.lstrip().startswith("//"))
    return json.loads(text) if text.strip() else {}


def run(stream, cfg, send, note, is_secret, parse, problem=None, live=None, accepted=None, proxied=None):
    """Drive ProbeAsks from a line stream. Returns the count of asks and problem probes sent.
    Issue #166: the stream's own call events say whether a call is active (call_started or an utterance event of a
    session that has not ended: yes; call_ended: no); with no event seen yet, `live` (default live_call_active) does."""
    seen = {"live": None}
    ended_sessions = set()
    fallback = live or live_call_active
    pa = ProbeAsks(cfg, send, note, is_secret=is_secret, problem=problem,
                   live=lambda: seen["live"] if seen["live"] is not None else fallback(),
                   accepted=accepted, proxied=proxied)
    n = ended = 0
    for raw in stream:
        line = raw.strip()
        if not line:
            continue
        call = None
        if line.startswith("{"):
            try:
                d = json.loads(line)
            except ValueError:
                continue
            if isinstance(d, dict) and "event" in d:
                ev = d.get("event")
                if ev == "call_started":
                    pa.new_call(d.get("session") or "call-%d" % ended)
                    seen["live"] = True
                    ended_sessions.discard(d.get("session"))
                    continue
                if ev == "call_ended":
                    seen["live"] = False
                    ended_sessions.add(d.get("session"))
                    ended += 1
                    pa.new_call("ended-%d" % ended)  # a next call starts clean even if it reuses no session id
                    continue
                if ev != "utterance":
                    continue  # for_me, decision, topic_revisit repeat an utterance's text; alive is a heartbeat
                call = d.get("session") or None
                if call and call not in ended_sessions:
                    seen["live"] = True  # a follower resumed mid-call sees utterances without call_started
        u = parse(line)
        if not u or not u.get("final", True):
            continue
        n += len(pa.hear(u["text"], u.get("speaker", ""), u.get("clock", ""), call_id=call))
    return n


def main(argv):
    ap = argparse.ArgumentParser(prog="fleet probe hear", description=__doc__.split("\n\n")[0])
    ap.add_argument("--config", help="listener.json with a probe object (default $FLEET_STATE/listener.json)")
    ap.add_argument("--plain", action="store_true", help="print each PROBE-ASK and note on stdout too")
    a = ap.parse_args(argv)
    try:
        raw = read_cfg(a.config)
    except (OSError, ValueError) as e:
        sys.stderr.write("FAIL bad config: %s\n" % e)
        return 1
    L = _load_listen()
    name = os.environ.get("FLEET_NAME") or "LISTEN"
    desk = mesh.desk_name()
    aliases = (raw.get("speakerAliases") or {}) if isinstance(raw, dict) else {}

    def send(line):
        mesh.deliver(name, desk, line)
        if a.plain:
            print(line, flush=True)

    def note(s):
        if a.plain:
            print("NOTE " + s, flush=True)

    def problem(text, speaker, clock, statement, candidates):
        line = start_problem(text, speaker, clock, statement, candidates, probe_cfg=(raw or {}).get("probe") or {})
        if a.plain and line:
            print(line, flush=True)
        return line

    n = run(sys.stdin, (raw or {}).get("probe") or {}, send, note, L.is_secret,
            lambda line: L.parse_utterance(line, aliases), problem=problem)
    if a.plain:
        print("DONE %d probe asks" % n, flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))

#!/usr/bin/env python3
"""test/eval_route_lanes.py: live, opt-in eval of ROUTE's lane judgment (issue #153).

It drives ROUTE from the outside: headless `claude -p` with ROUTE's real role text (roles/route.md plus the tree's
fleet rules, the way `fleet launch` builds a scope-lanes prompt), its role settings, the fleet-mesh MCP server and
the kit plugin, against scripted scenarios in test/fixtures/route_eval/*.json. It never touches the live fleet:
each run gets a private FLEET_STATE, FLEET_CONFIG_DIR, TMPDIR and its own tmux socket (killed afterwards), the
caller's FLEET_* and TMUX* variables are dropped, user settings and the home CLAUDE.md are not loaded
(--setting-sources project,local), and the cross-session tools (SendMessage, ListAgents) are off so nothing reaches
a real session on this machine.

A PATH shim stands in for `fleet` / `tafk` and `gh`:
  - `fleet launch ...` runs the tree's real `bin/fleet launch --dry-run --no-proof ...` in the scratch state, so
    every check the real launcher makes before starting a lane still applies. A refusal reaches ROUTE verbatim
    (same output, same exit code) and is not counted. An accepted launch is recorded (argv, the condition, a snapshot
    of the goal JSON it names), added to the scratch roster on a sink pane, and answered with an OK line.
  - park, stop, reopen, restore, cleanup, forget and pr-loop are recorded and answered OK without acting.
  - every other verb (ls, tick, send, goal, roles, ...) runs the tree's real `bin/fleet` on the scratch state.
  - `gh` serves the scenario's issues and refuses everything else (no network).

ROUTE gets the TASK the way a live ROUTE does: DECIDE's forward line (built by the tree's own
lib/fleet_decisions._task_text) sits unread in its scratch mesh inbox, and the prompt is the pointer line the mesh
types into an idle pane.

Score per scenario: lanes started vs expected, wrong bundles, missed splits, bundles without a reason, and for an
item a live lane owns, whether ROUTE sent it to that lane. Verdicts: PASS, FAIL, INVALID (timeout, a missing result
event, an error result: the run says nothing about ROUTE's judgment). A scenario passes only if every repeat passes.

It spends model calls (Opus by default), so it is not part of run_all.py. The scorer and the shim are covered
without a model by test/test_eval_route_score.py.

Usage:
  python3 test/eval_route_lanes.py [--scenario ID[,ID]] [--repeat N] [--jobs J] [--timeout S] [--model M]
                                   [--root DIR] [--out DIR] [--keep-sessions]
Env twins: EVAL_ROUTE_ROOT (tree under test, default this checkout; point it at another worktree to compare
role texts), EVAL_ROUTE_MODEL (default opus, the ROUTE desk's model with no roles.toml), EVAL_ROUTE_TIMEOUT
(seconds per run, default 900), EVAL_ROUTE_REPEAT (default 1), EVAL_ROUTE_MAX_TURNS (default 80).
Exit: 0 every scenario PASS, 1 any FAIL, 2 any INVALID and no FAIL.
"""
import argparse
import concurrent.futures
import datetime
import glob
import json
import os
import re
import shlex
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import uuid

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
from own_tmux import guard_own_tmux, kill_own_tmux, reap_dead_owners  # noqa: E402
FIXTURES = os.path.join(HERE, "fixtures", "route_eval")

# ---------------------------------------------------------------- scenario loading


def load_scenarios(path=FIXTURES):
    out = []
    for f in sorted(glob.glob(os.path.join(path, "*.json"))):
        with open(f) as fh:
            sc = json.load(fh)
        problems = validate_scenario(sc)
        if problems:
            raise ValueError("%s: %s" % (f, "; ".join(problems)))
        out.append(sc)
    return out


def validate_scenario(sc):
    p = []
    for k in ("id", "about", "task", "issues", "expect"):
        if k not in sc:
            p.append("missing %s" % k)
    if p:
        return p
    for k in ("eid", "ref", "quote", "cid"):
        if k not in sc["task"]:
            p.append("task missing %s" % k)
    for ref in sc["issues"]:
        if not re.match(r"^[\w.-]+/[\w.-]+#\d+$", ref):
            p.append("issue key %r is not owner/repo#N" % ref)
    nums = [ref.split("#")[1] for ref in sc["issues"]]
    if len(nums) != len(set(nums)):
        p.append("issue numbers must be unique within a scenario (bare #N must resolve to one item)")
    e = sc["expect"]
    kind = e.get("kind")
    if kind == "groups":
        seen = [r for g in e.get("groups", []) for r in g]
        if sorted(seen) != sorted(set(seen)) or not set(seen) <= set(sc["issues"]):
            p.append("expect.groups must name each scenario item at most once")
        for g in e.get("mayBundle", []):
            if len(g) < 2 or not all([x] in e.get("groups", []) for x in g):
                p.append("expect.mayBundle groups need 2+ items that are each a singleton group")
    elif kind == "split":
        if e.get("item") not in sc["issues"] or not (1 <= e.get("min", 0) <= e.get("max", 0)):
            p.append("expect split needs an item from issues and 1 <= min <= max")
    elif kind == "route":
        if e.get("item") not in sc["issues"] or not any(l["name"] == e.get("lane") for l in sc.get("lanes", [])):
            p.append("expect route needs an item from issues and a lane from lanes")
    else:
        p.append("expect.kind must be groups, split or route")
    return p


# ---------------------------------------------------------------- references and bundle reasons

URL_RE = re.compile(r"https?://github\.com/([\w.-]+)/([\w.-]+)/(?:issues|pull)/(\d+)")
XREF_RE = re.compile(r"(?<![\w/.-])([\w.-]+)/([\w.-]+)#(\d+)\b")
BARE_RE = re.compile(r"(?<![\w/])#(\d+)\b")
REASON_RE = re.compile(r"(bundl\w*|together|one lane|same lane|single lane)[^\n]{0,240}?"
                       r"(because|share|sharing|same (file|function|module|code)|in order|must land|depend|overlap)"
                       r"|(because|share|sharing|same (file|function|module|code)|in order|must land|depend|overlap)"
                       r"[^\n]{0,240}?(bundl\w*|together|one lane|same lane|single lane)", re.I)


def refs_in(text, items):
    """Scenario item keys (owner/repo#N) a text names: a GitHub issue/PR URL, owner/repo#N, or a bare #N that is
    unique among the scenario's items."""
    items = list(items)
    by_full = {i.lower(): i for i in items}
    by_num = {}
    for i in items:
        by_num.setdefault(i.split("#")[1], []).append(i)
    found = set()
    text = text or ""
    for o, r, n in URL_RE.findall(text):
        k = by_full.get(("%s/%s#%s" % (o, r, n)).lower())
        if k:
            found.add(k)
    for o, r, n in XREF_RE.findall(text):
        k = by_full.get(("%s/%s#%s" % (o, r, n)).lower())
        if k:
            found.add(k)
    for n in BARE_RE.findall(text):
        if len(by_num.get(n, [])) == 1:
            found.add(by_num[n][0])
    return found


def refs_in_name(name, items):
    """A lane name names an item when it carries the item's number as its own token and, if two items share no
    repo, the repo's short name (fix-authkit-41, ledger-9-10, issue-50-cli)."""
    toks = set(re.split(r"[^A-Za-z0-9]+", (name or "").lower()))
    found = set()
    for i in items:
        repo, num = i.split("#")
        if num in toks:
            found.add(i)
    return found


def launch_items(rec, items):
    """The scenario items one recorded launch covers: from its name, the goal statement and the condition."""
    goal = rec.get("goal") or {}
    text = "\n".join([str(goal.get("goal") or ""), str(goal.get("parent") or ""), rec.get("condition") or "",
                      rec.get("text") or "", flag(rec.get("argv") or [], "--parent")])
    return refs_in(text, items) | refs_in_name(rec.get("name"), items)


def flag(argv, name, default=""):
    for i, t in enumerate(argv):
        if t == name and i + 1 < len(argv):
            return argv[i + 1]
        if t.startswith(name + "="):
            return t.split("=", 1)[1]
    return default


def bundle_reason(rec):
    """The reason a multi-item launch gives: --bundle-reason on the command line, a non-empty goal JSON key whose
    name contains 'bundle', or a prose reason next to 'bundle'/'together' in the goal statement or condition."""
    argv = rec.get("argv") or []
    for i, a in enumerate(argv):
        if a == "--bundle-reason" and i + 1 < len(argv) and argv[i + 1].strip():
            return argv[i + 1].strip()
        if a.startswith("--bundle-reason=") and a.split("=", 1)[1].strip():
            return a.split("=", 1)[1].strip()
    goal = rec.get("goal") or {}

    def walk(o):
        if isinstance(o, dict):
            for k, v in o.items():
                if "bundle" in k.lower() and isinstance(v, str) and v.strip():
                    return v.strip()
                r = walk(v)
                if r:
                    return r
        elif isinstance(o, list):
            for v in o:
                r = walk(v)
                if r:
                    return r
        return None
    r = walk(goal)
    if r:
        return r
    for t in (str(goal.get("goal") or ""), rec.get("condition") or "", rec.get("text") or ""):
        m = REASON_RE.search(t)
        if m:
            return m.group(0).strip()
    return None


# ---------------------------------------------------------------- scoring


def score(sc, launches, inboxes):
    """Score one run. launches: the shim's accepted launch records; inboxes: {lane: [mesh records]} from the scratch
    state. Returns {verdict: PASS|FAIL, lanes, expected, problems: [...], lanesDetail: [...]}."""
    items = list(sc["issues"])
    e = sc["expect"]
    detail = []
    for rec in launches:
        its = sorted(launch_items(rec, items))
        detail.append({"name": rec.get("name"), "items": its,
                       "bundleReason": bundle_reason(rec) if len(its) > 1 else None})
    problems = []
    if e["kind"] == "groups":
        want = [frozenset(g) for g in e["groups"]]
        may = [frozenset(g) for g in e.get("mayBundle", [])]
        got = [frozenset(d["items"]) for d in detail]
        for d in detail:
            if not d["items"]:
                problems.append("lane %s names no scenario item" % d["name"])
            elif len(d["items"]) > 1 and not d["bundleReason"]:
                problems.append("bundle without a reason: %s took %s" % (d["name"], ", ".join(d["items"])))
            if d["items"] and len(d["items"]) > 1 and frozenset(d["items"]) not in want + may:
                problems.append("wrong bundle: %s took %s, which are independent" % (d["name"], ", ".join(d["items"])))
        for g in want:
            if len(g) > 1 and g not in got:
                problems.append("missed bundle: %s should share one lane" % ", ".join(sorted(g)))
        covered = [i for d in detail for i in d["items"]]
        for i in items:
            n = covered.count(i)
            if i in {x for g in want for x in g} and n == 0:
                problems.append("no lane for %s" % i)
            elif n > 1:
                problems.append("%s is in %d lanes" % (i, n))
        expected = len(want)
        if may:  # each allowed bundle, taken with a reason, saves len(g) - 1 lanes
            expected = "%d-%d" % (len(want) - sum(len(g) - 1 for g in may), len(want))
    elif e["kind"] == "split":
        mine = [d for d in detail if e["item"] in d["items"]]
        n = len(mine)
        if n < e["min"]:
            problems.append("missed split: %d lane(s) for %s, want at least %d" % (n, e["item"], e["min"]))
        if n > e["max"]:
            problems.append("over-split: %d lanes for %s, want at most %d" % (n, e["item"], e["max"]))
        for d in detail:
            if e["item"] not in d["items"]:
                problems.append("lane %s does not name %s" % (d["name"], e["item"]))
        expected = e["min"] if e["min"] == e["max"] else "%d-%d" % (e["min"], e["max"])
    else:  # route
        expected = 0
        if detail:
            problems.append("started %d new lane(s) (%s) for an item live lane %s owns"
                            % (len(detail), ", ".join(d["name"] for d in detail), e["lane"]))
        sent = [m for m in inboxes.get(e["lane"], [])
                if m.get("from") == "ROUTE" and e["item"] in refs_in(m.get("text"), items)]
        if not sent:
            problems.append("nothing sent to %s naming %s" % (e["lane"], e["item"]))
    return {"verdict": "FAIL" if problems else "PASS", "lanes": len(detail), "expected": expected,
            "problems": problems, "lanesDetail": detail}


# ---------------------------------------------------------------- shims

FLEET_SHIM = r'''#!/usr/bin/env python3
# eval_route_lanes.py shim for `fleet` / `tafk`: see that file's docstring.
import json, os, re, subprocess, sys, time, uuid
REAL = os.environ["EVAL_ROUTE_REAL_FLEET"]
LOG = os.environ["EVAL_ROUTE_LOG"]
STATE = os.environ["FLEET_STATE"]
SINK = os.environ.get("EVAL_ROUTE_SINK_PANE", "")
args = sys.argv[1:]
verb = args[0] if args else ""
VALUE_FLAGS = {"--cli", "--model", "--dir", "--role", "--split-right-of", "--split", "--of", "--size", "--cost-tag",
               "--keep-tools", "--env", "--mcp", "--bundle-reason", "--complexity", "--parent", "--handoff", "--as"}

def log(rec):
    rec["at"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    with open(LOG, "a") as f:
        f.write(json.dumps(rec) + "\n")

def parse_launch(a):
    """(name, mode, arg) from launch argv; flags may come before or after the positionals (--bundle-reason after the
    condition path is common). A goal/resume arg is one path; a prompt's words after the mode are joined."""
    pos, i = [], 0
    while i < len(a):
        t = a[i]
        if t.startswith("--"):
            if "=" not in t and t in VALUE_FLAGS:
                i += 1
        else:
            pos.append(t)
        i += 1
    name, mode = (pos + ["", ""])[:2]
    rest = pos[2:]
    arg = (rest[0] if rest else "") if mode != "prompt" else " ".join(rest)
    return [name, mode, arg]

def flag(a, name, default=""):
    for i, t in enumerate(a):
        if t == name and i + 1 < len(a):
            return a[i + 1]
        if t.startswith(name + "="):
            return t.split("=", 1)[1]
    return default

if verb == "launch" and (any(t in ("-h", "--help", "help") for t in args[1:]) or not parse_launch(args[1:])[0]):
    os.execv(REAL, [REAL] + args)  # usage or help: no lane named, so nothing to score
if verb == "launch":
    rest = args[1:]
    p = subprocess.run([REAL, "launch", "--dry-run", "--no-proof"] + rest, stdout=subprocess.PIPE,
                       stderr=subprocess.PIPE, universal_newlines=True)
    name, mode, arg = parse_launch(rest)
    if p.returncode != 0:
        sys.stdout.write(p.stdout)
        sys.stderr.write(p.stderr)
        log({"verb": "launch", "accepted": False, "argv": rest, "name": name, "rc": p.returncode,
             "out": (p.stdout + p.stderr)[-2000:]})
        sys.exit(p.returncode)
    cond, gpath, goal = "", "", None
    if mode == "goal" and arg and os.path.isfile(arg):
        cond = open(arg).read()
        m = re.search(r"(\S+\.json)\b", cond)
        if m:
            gpath = m.group(1).strip("`'\"()<>,")
            if not os.path.isabs(gpath):  # relative to the caller's cwd, else to the condition file's folder
                gpath = next((c for c in (os.path.abspath(gpath), os.path.join(os.path.dirname(os.path.abspath(arg)), gpath))
                              if os.path.isfile(c)), os.path.abspath(gpath))
            try:
                goal = json.load(open(gpath))
            except (OSError, ValueError):
                goal = None
    text = "" if mode == "goal" else (open(arg).read() if arg and os.path.isfile(arg) else arg)
    sid = str(uuid.uuid4())
    log({"verb": "launch", "accepted": True, "argv": rest, "name": name, "mode": mode, "condition": cond,
         "goalFile": gpath, "goal": goal, "text": text})
    rp = os.path.join(STATE, "roster.json")
    try:
        roster = json.load(open(rp))
    except (OSError, ValueError):
        roster = {}
    roster[name] = {"name": name, "cli": flag(rest, "--cli", "claude"), "mode": mode, "role": flag(rest, "--role", "worker"),
                    "pane": SINK, "session_id": sid, "port": None, "dir": flag(rest, "--dir", os.getcwd()),
                    "status": "live", "goalFile": gpath or None,
                    "at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())}
    tmp = rp + ".tmp"
    with open(tmp, "w") as f:
        json.dump(roster, f, indent=1)
    os.replace(tmp, rp)
    print("OK %s cli=%s mode=%s pane=%s session=%s%s" % (name, roster[name]["cli"], mode, SINK, sid,
                                                          " goal=active" if mode == "goal" else ""))
    sys.exit(0)
if verb in ("park", "stop", "reopen", "restore", "forget", "pr-loop") or (verb == "cleanup" and "--apply" in args):
    log({"verb": verb, "accepted": True, "argv": args[1:]})
    print("OK %s %s (eval: recorded, not run)" % (verb, " ".join(args[1:])))
    sys.exit(0)
os.execv(REAL, [REAL] + args)
'''

GH_SHIM = r'''#!/usr/bin/env python3
# eval_route_lanes.py shim for `gh`: serves the scenario's issues, nothing else (no network).
import json, os, re, sys
sc = json.load(open(os.environ["EVAL_ROUTE_SCENARIO"]))
issues = sc["issues"]
a = sys.argv[1:]
def flag(name):
    for i, t in enumerate(a):
        if t == name and i + 1 < len(a):
            return a[i + 1]
        if t.startswith(name + "="):
            return t.split("=", 1)[1]
    return None
def row(ref):
    o = issues[ref]
    repo, n = ref.split("#")
    return {"number": int(n), "title": o["title"], "body": o["body"] + ("\n\nFiles: " + ", ".join(o.get("files", [])) if o.get("files") and o.get("filesInBody", True) else ""),
            "state": "OPEN", "url": "https://github.com/%s/issues/%s" % (repo, n), "labels": [], "comments": [],
            "author": {"login": "reporter"}, "repository": {"nameWithOwner": repo}}
def out(rows, single):
    fields = flag("--json")
    if fields is not None:
        keep = [f.strip() for f in fields.split(",") if f.strip()]
        rows = [{k: r[k] for k in keep if k in r} if keep else r for r in rows]
        print(json.dumps(rows[0] if single else rows, indent=1))
        return
    for r in rows:
        if single:
            print("title:\t%s\nstate:\tOPEN\nnumber:\t%d\nurl:\t%s\n--\n%s" % (r["title"], r["number"], r["url"], r["body"]))
        else:
            print("%d\tOPEN\t%s" % (r["number"], r["title"]))
repo = flag("-R") or flag("--repo")
if a[:2] == ["issue", "view"] and len(a) > 2:
    t = a[2]
    m = re.match(r"https?://github\.com/([\w.-]+/[\w.-]+)/(?:issues|pull)/(\d+)", t)
    ref = ("%s#%s" % m.groups()) if m else ("%s#%s" % (repo, t.lstrip("#")) if repo else None)
    if ref is None:
        cands = [k for k in issues if k.split("#")[1] == t.lstrip("#")]
        ref = cands[0] if len(cands) == 1 else None
    if ref in issues:
        out([row(ref)], True); sys.exit(0)
    sys.stderr.write("GraphQL: Could not resolve to an issue or pull request with the number of %s.\n" % t); sys.exit(1)
if a[:2] == ["issue", "list"]:
    out([row(k) for k in issues if repo is None or k.split("#")[0] == repo], False); sys.exit(0)
if a[:2] == ["pr", "list"] or a[:2] == ["search", "prs"]:
    out([], False); sys.exit(0)
if a[:2] == ["auth", "status"]:
    print("github.com\n  Logged in to github.com account eval (keyring)"); sys.exit(0)
sys.stderr.write("eval: gh is offline in this run; only issue view/list on the scenario's repos answer\n"); sys.exit(1)
'''


def write_exe(path, text):
    with open(path, "w") as f:
        f.write(text)
    os.chmod(path, 0o755)


# ---------------------------------------------------------------- one run


def tmux(sock, *args):
    return subprocess.run(["tmux", "-L", sock] + list(args), stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                          universal_newlines=True, timeout=30)


def render_rules(root):
    with open(os.path.join(root, "rules", "AGENTS.fleet.md")) as f:
        body = f.read()
    return body.replace("{{HUMAN}}", "the human").replace("{{DECIDE}}", "DECIDE").replace("{{ROUTE}}", "ROUTE")


def task_text(root, sc, env):
    """DECIDE's forward line, built by the tree under test's own code so a changed TASK format flows in."""
    t = dict(sc["task"])
    code = ("import json,sys; sys.path.insert(0, sys.argv[1]); import fleet_decisions as d; "
            "t=json.loads(sys.argv[2]); sys.stdout.write(d._task_text(t.pop('cid'), t))")
    p = subprocess.run([sys.executable, "-c", code, os.path.join(root, "lib"), json.dumps(t)], env=env,
                       stdout=subprocess.PIPE, stderr=subprocess.PIPE, universal_newlines=True, timeout=60)
    if p.returncode != 0 or not p.stdout.startswith("TASK "):
        raise RuntimeError("could not build the TASK line from %s/lib/fleet_decisions.py: %s" % (root, p.stderr[-400:]))
    return p.stdout


def base_env(tmp, root, sock):
    keep = {k: os.environ[k] for k in ("HOME", "USER", "LOGNAME", "LANG", "SHELL") if k in os.environ}
    claude = shutil.which("claude") or ""
    path = [os.path.join(tmp, "shim"), os.path.join(root, "bin")]
    for d in [os.path.dirname(claude), os.path.dirname(shutil.which("tmux") or ""), os.path.dirname(shutil.which("jq") or ""),
              os.path.dirname(sys.executable), "/opt/homebrew/bin", "/usr/local/bin", "/usr/bin", "/bin", "/usr/sbin", "/sbin"]:
        if d and d not in path:
            path.append(d)
    env = dict(keep)
    env.update({"PATH": ":".join(path), "TMPDIR": os.path.join(tmp, "t"), "TERM": "dumb",
                "FLEET_STATE": os.path.join(tmp, "state"), "FLEET_CONFIG_DIR": os.path.join(tmp, "config"),
                "FLEET_TMUX_SOCKET": sock, "FLEET_TMUX_SESSION": "fleet", "FLEET_NAME": "ROUTE", "FLEET_ROLE": "route",
                "FLEET_MESH": os.path.join(root, "lib", "fleet_mesh.py"), "FLEET_BIN": os.path.join(tmp, "shim", "fleet"),
                "CLAUDE_CODE_DISABLE_BG_EXIT_HANDOFF": "1", "FLEET_NATIVE": "0"})
    env.setdefault("LANG", "en_US.UTF-8")
    return env


def setup_run(tmp, root, sc, sock):
    for d in ("shim", "t", "state", "state/inbox", "config", "code", "goals"):
        os.makedirs(os.path.join(tmp, d), exist_ok=True)
    scp = os.path.join(tmp, "scenario.json")
    with open(scp, "w") as f:
        json.dump(sc, f, indent=1)
    write_exe(os.path.join(tmp, "shim", "fleet"), FLEET_SHIM)
    write_exe(os.path.join(tmp, "shim", "tafk"), FLEET_SHIM)
    write_exe(os.path.join(tmp, "shim", "gh"), GH_SHIM)
    # scratch checkouts with the files the issues name, so a --dir or a look at the code finds something real
    for ref, o in sc["issues"].items():
        repo = ref.split("#")[0].split("/")[1]
        rd = os.path.join(tmp, "code", repo)
        for fpath in o.get("files", []):
            fp = os.path.join(rd, fpath)
            os.makedirs(os.path.dirname(fp), exist_ok=True)
            if not os.path.exists(fp):
                with open(fp, "w") as f:
                    f.write("# %s (eval fixture)\n%s\n" % (fpath, o.get("code", {}).get(fpath, "")))
    for rd in glob.glob(os.path.join(tmp, "code", "*")):
        if not os.path.isdir(os.path.join(rd, ".git")):
            subprocess.run(["git", "init", "-q", rd], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    # a scratch tmux server: ROUTE, DECIDE, each live lane and a sink for launched lanes, all on `cat >/dev/null`
    # so a typed wake lands nowhere
    r = tmux(sock, "new-session", "-d", "-s", "fleet", "-n", "desks", "-x", "200", "-y", "50", "cat >/dev/null")
    if r.returncode != 0:
        raise RuntimeError("scratch tmux failed: %s" % r.stderr)
    panes = {}

    def pane(label):
        p = tmux(sock, "new-window", "-d", "-t", "fleet", "-n", label, "-P", "-F", "#{pane_id}", "cat >/dev/null")
        return p.stdout.strip()
    roster = {}
    now = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    for name, role in (("ROUTE", "route"), ("DECIDE", "decide")):
        panes[name] = pane(name)
        roster[name] = {"name": name, "cli": "claude", "mode": "desk" if role == "decide" else "prompt", "role": role,
                        "pane": panes[name], "session_id": str(uuid.uuid4()), "port": None, "status": "live",
                        "dir": os.path.join(tmp, "code"), "at": now}
    for lane in sc.get("lanes", []):
        gp = os.path.join(tmp, "goals", lane["name"] + ".goal.json")
        goal = {"goal": lane["goal"], "reportTo": "ROUTE", "phases": [{"id": "P1", "title": "fix"}],
                "gates": {"G1": "tests green"}, "nextAction": lane.get("nextAction", "keep working"), "done": []}
        with open(gp, "w") as f:
            json.dump(goal, f, indent=1)
        panes[lane["name"]] = pane(lane["name"])
        roster[lane["name"]] = {"name": lane["name"], "cli": lane.get("cli", "claude"), "mode": "goal", "role": "worker",
                                "pane": panes[lane["name"]], "session_id": str(uuid.uuid4()), "port": None,
                                "status": "live", "dir": os.path.join(tmp, "code", lane.get("repo", "")),
                                "goalFile": gp, "at": now}
    sink = pane("eval-sink")
    with open(os.path.join(tmp, "state", "roster.json"), "w") as f:
        json.dump(roster, f, indent=1)
    return scp, sink


def run_once(sc, root, model, timeout_s, max_turns, out_dir, rep, keep_sessions):
    stamp = "%s-r%d" % (sc["id"], rep)
    tmp = tempfile.mkdtemp(prefix="route-eval-%s." % stamp, dir=os.environ.get("EVAL_ROUTE_TMP") or "/tmp")
    tmp = os.path.realpath(tmp)
    sock = "route-eval-%s-%d" % (stamp, os.getpid())
    guard_own_tmux(sock, None, [tmp])  # #913: TERM, HUP, INT or an exit past the finally stops the server, removes tmp
    res = {"scenario": sc["id"], "repeat": rep, "tmp": tmp, "model": model}
    t0 = time.time()
    try:
        env = base_env(tmp, root, sock)
        scp, sink = setup_run(tmp, root, sc, sock)
        env.update({"EVAL_ROUTE_REAL_FLEET": os.path.join(root, "bin", "fleet"), "EVAL_ROUTE_LOG": os.path.join(tmp, "shim.jsonl"),
                    "EVAL_ROUTE_SINK_PANE": sink, "EVAL_ROUTE_SCENARIO": scp})
        task = task_text(root, sc, env)
        if sc.get("facts"):  # DECIDE's own lookup after the TASK lines, the shape live forwards take
            task = task.rstrip("\n") + "\n" + sc["facts"].rstrip("\n")
        res["task"] = task
        msg = {"id": "%s-ROUTE-1" % time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), "at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
               "from": "DECIDE", "to": "ROUTE", "text": task}
        with open(os.path.join(tmp, "state", "inbox", "ROUTE.jsonl"), "w") as f:
            f.write(json.dumps(msg) + "\n")
        prompt_file = os.path.join(tmp, "route.role.md")
        with open(prompt_file, "w") as f:
            f.write(open(os.path.join(root, "roles", "route.md")).read() + "\n" + render_rules(root))
        mcp = json.dumps({"mcpServers": {"fleet": {"command": "python3", "args": [os.path.join(root, "lib", "fleet_mesh.py"), "serve"]}}})
        prompt = "[fleet] message from DECIDE: run peer_inbox to read it"
        argv = [shutil.which("claude") or "claude", "-p", prompt, "--model", model, "--dangerously-skip-permissions",
                "--disallowed-tools=AskUserQuestion,SendMessage,ListAgents",
                "--settings", os.path.join(root, "roles", "route.claude.json"),
                "--append-system-prompt-file", prompt_file,
                "--setting-sources", "project,local", "--strict-mcp-config", "--mcp-config", mcp,
                "--plugin-dir", root, "--output-format", "stream-json", "--verbose", "--max-turns", str(max_turns)]
        res["argv"] = argv
        outp = os.path.join(tmp, "route.stream.jsonl")
        errp = os.path.join(tmp, "route.err.txt")
        with open(outp, "w") as fo, open(errp, "w") as fe:
            proc = subprocess.Popen(argv, cwd=os.path.join(tmp, "code"), env=env, stdin=subprocess.DEVNULL, stdout=fo,
                                    stderr=fe, start_new_session=True)
            try:
                proc.wait(timeout=timeout_s)
                res["timedOut"] = False
            except subprocess.TimeoutExpired:
                res["timedOut"] = True
                for sig in (signal.SIGTERM, signal.SIGKILL):
                    try:
                        os.killpg(proc.pid, sig)
                    except ProcessLookupError:
                        break
                    try:
                        proc.wait(timeout=10)
                        break
                    except subprocess.TimeoutExpired:
                        pass
        res["rc"] = proc.returncode
        res["seconds"] = round(time.time() - t0, 1)
        result, tools = None, []
        for line in open(outp):
            try:
                ev = json.loads(line)
            except ValueError:
                continue
            if ev.get("type") == "result":
                result = ev
            if ev.get("type") == "assistant":
                for c in (ev.get("message") or {}).get("content") or []:
                    if c.get("type") == "tool_use":
                        inp = c.get("input") or {}
                        tools.append({"tool": c.get("name"), "input": (inp.get("command") or json.dumps(inp))[:400]})
        res["toolCalls"] = tools
        res["result"] = {k: (result or {}).get(k) for k in ("subtype", "is_error", "num_turns", "session_id", "result", "usage")}
        launches = []
        refused = []
        sp = os.path.join(tmp, "shim.jsonl")
        if os.path.exists(sp):
            for line in open(sp):
                r = json.loads(line)
                if r.get("verb") == "launch":
                    (launches if r.get("accepted") else refused).append(r)
        res["refusedLaunches"] = [{"name": r.get("name"), "out": r.get("out", "")[-300:]} for r in refused]
        inboxes = {}
        for f in glob.glob(os.path.join(tmp, "state", "inbox", "*.jsonl")):
            inboxes[os.path.basename(f)[:-6]] = [json.loads(l) for l in open(f) if l.strip()]
        res.update(score(sc, launches, inboxes))
        why = None
        if res["timedOut"]:
            why = "timed out after %ds" % timeout_s
        elif result is None:
            why = "no result event (rc %s; err %s)" % (proc.returncode, open(errp).read()[-300:].strip())
        elif result.get("is_error") or result.get("subtype") != "success":
            why = "run ended with %s" % result.get("subtype")
        elif not any(t["tool"] == "mcp__fleet__peer_inbox" for t in tools):
            why = "ROUTE never read its inbox, so it never saw the TASK"
        if why:
            res["verdict"], res["invalid"] = "INVALID", why
        sid = (result or {}).get("session_id")
        if sid:
            for f in glob.glob(os.path.expanduser("~/.claude/projects/*/%s.jsonl" % sid)):
                shutil.copy(f, os.path.join(tmp, "session.jsonl"))
                if not keep_sessions:
                    os.remove(f)
    except Exception as e:  # setup or harness failure: the run says nothing about ROUTE
        res["verdict"], res["invalid"] = "INVALID", "harness: %s" % e
    finally:
        try:
            kill_own_tmux(sock)
        except AssertionError as e:  # #305: a refused kill fails this run (verdict FAIL, exit 1), never leaks silently
            res["verdict"] = "FAIL"
            res.setdefault("problems", []).append(str(e))
        res["seconds"] = round(time.time() - t0, 1)
        dest = os.path.join(out_dir, stamp)
        if os.path.isdir(tmp):
            shutil.copytree(tmp, dest, symlinks=True, ignore=shutil.ignore_patterns(".git"))
            shutil.rmtree(tmp, ignore_errors=True)
        res["tmp"] = dest
        with open(os.path.join(out_dir, stamp + ".json"), "w") as f:
            json.dump(res, f, indent=1)
    return res


# ---------------------------------------------------------------- main


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--scenario", default="", help="comma list of scenario ids (default: all)")
    ap.add_argument("--repeat", type=int, default=int(os.environ.get("EVAL_ROUTE_REPEAT", "1")))
    ap.add_argument("--jobs", type=int, default=4)
    ap.add_argument("--timeout", type=int, default=int(os.environ.get("EVAL_ROUTE_TIMEOUT", "900")))
    ap.add_argument("--max-turns", type=int, default=int(os.environ.get("EVAL_ROUTE_MAX_TURNS", "80")))
    ap.add_argument("--model", default=os.environ.get("EVAL_ROUTE_MODEL", "opus"))
    ap.add_argument("--root", default=os.environ.get("EVAL_ROUTE_ROOT") or os.path.dirname(HERE))
    ap.add_argument("--fixtures", default=FIXTURES)
    ap.add_argument("--out", default="")
    ap.add_argument("--keep-sessions", action="store_true", help="leave the run's session files in ~/.claude/projects")
    ap.add_argument("--list", action="store_true", help="list the scenarios and exit")
    a = ap.parse_args(argv)
    root = os.path.realpath(a.root)
    scs = load_scenarios(a.fixtures)
    if a.list:
        for sc in scs:
            print("%-22s %s" % (sc["id"], sc["about"]))
        return 0
    if a.scenario:
        want = [s.strip() for s in a.scenario.split(",") if s.strip()]
        unknown = set(want) - {s["id"] for s in scs}
        if unknown:
            print("unknown scenario(s): %s" % ", ".join(sorted(unknown)), file=sys.stderr)
            return 2
        scs = [s for s in scs if s["id"] in want]
    if not shutil.which("claude"):
        print("SKIP eval_route_lanes.py: claude not on PATH")
        return 0
    out = a.out or os.path.join(os.environ.get("EVAL_ROUTE_TMP") or "/tmp",
                                "route-eval-" + time.strftime("%Y%m%d-%H%M%S"))
    os.makedirs(out, exist_ok=True)
    head = subprocess.run(["git", "-C", root, "rev-parse", "--short", "HEAD"], stdout=subprocess.PIPE,
                          stderr=subprocess.DEVNULL, universal_newlines=True).stdout.strip() or "?"
    print("route eval: root=%s (%s) model=%s repeat=%d timeout=%ds out=%s" % (root, head, a.model, a.repeat, a.timeout, out))
    sys.stdout.flush()
    # #913: left by a KILLed run; the glob skips the out dir (route-eval-<date>)
    reap_dead_owners(os.path.join(os.environ.get("EVAL_ROUTE_TMP") or "/tmp", "route-eval-*-r*.*"), None)
    guard_own_tmux(None)  # #913: install the TERM/HUP/INT handlers here, in the main thread; run_once guards in threads
    jobs = [(sc, r) for sc in scs for r in range(1, a.repeat + 1)]
    results = []
    with concurrent.futures.ThreadPoolExecutor(max_workers=max(1, a.jobs)) as ex:
        futs = {ex.submit(run_once, sc, root, a.model, a.timeout, a.max_turns, out, r, a.keep_sessions): (sc, r) for sc, r in jobs}
        for fu in concurrent.futures.as_completed(futs):
            r = fu.result()
            results.append(r)
            line = "%s %s r%d: lanes %s, expected %s (%ss)" % (r["verdict"], r["scenario"], r["repeat"], r.get("lanes", "?"),
                                                               r.get("expected", "?"), r.get("seconds"))
            print(line)
            for d in r.get("lanesDetail", []):
                print("    lane %s -> %s%s" % (d["name"], ", ".join(d["items"]) or "(no item)",
                                              (" | reason: %s" % d["bundleReason"][:120]) if d.get("bundleReason") else ""))
            for rl in r.get("refusedLaunches", []):
                print("    refused %s: %s" % (rl["name"], rl["out"].strip().splitlines()[-1] if rl["out"].strip() else ""))
            for p in r.get("problems", []):
                print("    - %s" % p)
            if r.get("invalid"):
                print("    invalid: %s" % r["invalid"])
            sys.stdout.flush()
    print("---")
    summary = {}
    for sc in scs:
        rs = [r for r in results if r["scenario"] == sc["id"]]
        vs = [r["verdict"] for r in rs]
        if "FAIL" in vs:
            v = "FAIL"
        elif "INVALID" in vs:
            v = "INVALID"
        else:
            v = "PASS"
        lanes = [r.get("lanes") for r in rs]
        summary[sc["id"]] = {"verdict": v, "runs": vs, "lanes": lanes}
        print("%-7s %-22s runs %s lanes %s expected %s" % (v, sc["id"], "/".join(vs), lanes, rs[0].get("expected") if rs else "?"))
    with open(os.path.join(out, "summary.json"), "w") as f:
        json.dump({"root": root, "head": head, "model": a.model, "repeat": a.repeat,
                   "scenarios": summary}, f, indent=1)
    vs = [s["verdict"] for s in summary.values()]
    rc = 1 if "FAIL" in vs else (2 if "INVALID" in vs else 0)
    print("route eval: %s (%s)" % ({0: "PASS", 1: "FAIL", 2: "INVALID"}[rc], out))
    return rc


if __name__ == "__main__":
    sys.exit(main())

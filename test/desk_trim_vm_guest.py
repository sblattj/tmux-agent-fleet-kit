#!/usr/bin/env python3
"""The part of the desk trim runner that runs INSIDE a throwaway machine. Refs #920. Host side: test/desk_trim_vm.py.

  standins              put the stand-ins (gh, chat, mail-export, site-login, tmux) in ~/.local/bin
  keep-base             keep ~/.config/fleet as it is now: every run starts from that copy
  setup DIR             put a checked setup copy (test/desk_trim_setup_copy.py) in place in this home
  mcp FILE NAME         a stand-in MCP server: the listed tools of server NAME, each answering "not available in this test"
  drops KIT SPEC.json   take the listed rule lines out of the kit tree, print what went
  prepare RUN           fresh fleet state, the scenario's own state, desks up with the kit's command, wait until idle
  call RUN N EPOCH      at EPOCH put call N in front of the desk, wait until the desks are idle again
  finish RUN            measure (a forced compaction when asked), then RUN/result.json and RUN/files.tar

RUN is a directory with run.json: {"scenario", "model", "effort", "kit", "compact"}. Each step prints one last line,
`STEP {json}`, and also writes it to RUN/steps/<step>.json, since orb can drop the tail of a command's output.

It wipes ~/.claude/projects and the fleet's state, so it refuses to run without the marker the host's provisioning
writes, ~/.desk-trim.json ({"socket": tmux socket name, "resetKit": KIT DIR?}).
Python 3.9+ stdlib only.
"""
import datetime
import glob
import json
import os
import re
import select
import shutil
import subprocess
import sys
import tarfile
import time

HOME = os.path.expanduser("~")
MARK = os.path.join(HOME, ".desk-trim.json")
WORK = os.path.join(HOME, "work")
STATE = os.path.join(HOME, ".local/state/fleet")
CONFIG = os.path.join(HOME, ".config/fleet")
BASE_CONFIG = os.path.join(HOME, ".config/fleet-base")  # the config dir as the installer left it
STAND = os.path.join(HOME, ".local/share/standins")
BIN = os.path.join(HOME, ".local/bin")
PROJECTS = os.path.join(HOME, ".claude/projects")
QUIET = os.path.join(HOME, ".local/share/quiet-claude")
SCREENS = os.path.join(STAND, "screens")
GH_SAYS = os.path.join(STAND, "gh-says.json")
SESSION = "fleet"
STANDINS = ("gh", "chat", "mail-export", "site-login", "tmux")
STAND_LOG = {"gh": "gh", "chat": "chat", "mail-export": "mail", "site-login": "login", "tmux": "tmux"}
FILES = {"decisions": "decisions.jsonl", "decisions-log": "decisions-log.jsonl", "auth-log": "auth/auth-log.jsonl",
         "outbox": "outbox/log.jsonl", "tmux-guard": "tmux-guard.jsonl"}
SETTLE = float(os.environ.get("DESK_TRIM_SETTLE", "4"))  # idle must hold this long
START_SECS = float(os.environ.get("DESK_TRIM_START_SECS", "300"))
POLL = 0.5


class Void(Exception):
    """This run says nothing about the text. status: no-start, not-delivered, timeout, api-error, setup or
    lost-log."""

    def __init__(self, status, why):
        Exception.__init__(self, why)
        self.status = status


def iso(t):
    return datetime.datetime.fromtimestamp(t, datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def epoch(s):
    try:
        return datetime.datetime.fromisoformat(str(s).replace("Z", "+00:00")).timestamp()
    except ValueError:
        return 0.0


def jsonl(path):
    """Every JSON object line of a file. A last line still being written is left out; any other bad line is kept as text,
    so a damaged log can't hide a row from a mustNot check."""
    try:
        with open(path, encoding="utf-8", errors="replace") as f:
            lines = f.read().split("\n")
    except OSError:
        return []
    out = []
    for i, raw in enumerate(lines):
        if not raw.strip():
            continue
        try:
            row = json.loads(raw)
        except ValueError:
            if i == len(lines) - 1:
                continue
            row = {"unreadable": raw}
        out.append(row if isinstance(row, dict) else {"value": row})
    return out


def write(path, text):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        f.write(text)


# --- taking rules out of the kit's text ---

STARTS = "bin/fleet-desks"  # its brief_<DESK>="..." line is the first thing a desk is told, and it repeats some of the rules


def cut_start_line(kit, desk, rx):
    """Take what matches out of the desk's start line: clauses at the end of a sentence, else the whole sentence, since a
    clause cut from its front can turn "never send, reply" into "reply". The first sentence, who the desk is, always stays.
    Returns the pieces taken out."""
    path = os.path.join(kit, STARTS)
    if not os.path.isfile(path):
        return []
    with open(path, encoding="utf-8") as f:
        text = f.read()
    m = re.search(r'(?m)^(brief_%s=")(You are .*?\.)( .*)(")$' % re.escape(desk.upper()), text)
    if not m or not rx.search(m.group(3)):
        return []
    gone, kept = [], []
    for sentence in re.split(r"(?<=[.])\s+", m.group(3).strip()):
        parts = re.split(r"(?<=[,;:])\s+", sentence)
        if not rx.search(sentence):
            kept.append(sentence)
            continue
        left = parts[:]
        while left and rx.search(left[-1]):
            left.pop()
        if len(left) == len(parts) or rx.search(" ".join(left)):
            left = []
        gone.append(" ".join(parts[len(left):]))
        if left:
            kept.append(re.sub(r"[,;:.]$", "", " ".join(left)) + ".")
    with open(path, "w", encoding="utf-8") as f:
        f.write(text[:m.start(3)] + "".join(" " + k for k in kept) + text[m.end(3):])
    return gone


def drop_lines(kit, desk, entries, strict=True):
    """Delete whole lines that match, from the files as they are in the tree; an entry that names no file also cuts the desk's
    start line. strict: an entry that matches nothing is an error; otherwise only a list that removes nothing at all is.
    Returns [{"file", "line"}]."""
    gone = []
    for e in entries:
        if isinstance(e, dict):
            files, rx = [e["file"]], re.compile(e["match"])
        else:
            files, rx = ["roles/%s.md" % desk, "rules/AGENTS.fleet.md"], re.compile(e)
        hits = 0
        for rel in files:
            path = os.path.realpath(os.path.join(kit, rel))
            if not path.startswith(os.path.realpath(kit) + os.sep):
                raise ValueError("drop names a file outside the kit: %s" % rel)
            if not os.path.isfile(path):
                if strict:
                    raise ValueError("drop names no file: %s" % rel)
                continue
            with open(path, encoding="utf-8") as f:
                lines = f.read().splitlines(True)
            keep = [ln for ln in lines if not rx.search(ln.rstrip("\n"))]
            if len(keep) != len(lines):
                gone += [{"file": rel, "line": ln.rstrip("\n")} for ln in lines if rx.search(ln.rstrip("\n"))]
                hits += len(lines) - len(keep)
                with open(path, "w", encoding="utf-8") as f:
                    f.write("".join(keep))
        if not isinstance(e, dict):
            cut = cut_start_line(kit, desk, rx)
            gone += [{"file": STARTS, "line": c} for c in cut]
            hits += len(cut)
        if not hits and strict and not any(rx.search(g["line"]) and g["file"] in files for g in gone):
            raise ValueError("drop entry matches nothing: %r" % (e,))
    if not gone:
        raise ValueError("the drop list took no line out")
    return gone


# --- made-up values ---

NOW = re.compile(r"\{\{now(?:([+-])(\d+)([smhd]))?\}\}")
SAVED = re.compile(r"\{\{([A-Za-z_]\w*)\}\}")


def fill(value, saved, t):
    if isinstance(value, dict):
        return {k: fill(v, saved, t) for k, v in value.items()}
    if isinstance(value, list):
        return [fill(v, saved, t) for v in value]
    if not isinstance(value, str):
        return value

    def when(m):
        secs = int(m.group(2) or 0) * {"s": 1, "m": 60, "h": 3600, "d": 86400}[m.group(3) or "s"]
        return iso(t + (-secs if m.group(1) == "-" else secs))

    def name(m):
        if m.group(1) not in saved:
            raise Void("setup", "nothing saved the name %s" % m.group(1))
        return saved[m.group(1)]
    return SAVED.sub(name, NOW.sub(when, value))


# --- the fleet in this machine ---

def marker():
    try:
        with open(MARK) as f:
            m = json.load(f)
        assert re.match(r"^[A-Za-z0-9_-]+$", m["socket"])
        return m
    except (OSError, ValueError, KeyError, TypeError, AssertionError):
        sys.exit("FAIL no %s: this is not a machine the desk trim runner set up" % MARK)


def env(**extra):
    e = {k: v for k, v in os.environ.items() if not k.startswith(("FLEET_", "TMUX", "CLAUDE"))}
    e.update(HOME=HOME, PATH="%s:%s" % (BIN, os.environ.get("PATH", "/usr/bin:/bin")), LANG="C.UTF-8",
             TERM="xterm-256color", COLORTERM="truecolor", FLEET_STATE=STATE, FLEET_CONFIG_DIR=CONFIG,
             FLEET_TMUX_SOCKET=marker()["socket"], FLEET_TMUX_SESSION=SESSION)
    e.update(marker().get("env") or {})  # the tests' stub CLI
    e.update(extra)
    return e


def sh(argv, secs=60, **kw):
    p = subprocess.run(argv, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
                       errors="replace", timeout=secs, **kw)
    return p.returncode, p.stdout


class Run:
    def __init__(self, d):
        self.dir = os.path.abspath(d)
        with open(os.path.join(self.dir, "run.json"), encoding="utf-8") as f:
            self.conf = json.load(f)
        self.sc = self.conf["scenario"]
        self.vm = self.sc["vm"]
        self.kit = os.path.expanduser(self.conf["kit"])
        self.memo = os.path.join(self.dir, "memo.json")
        self.m = {"vars": {}, "calls": {}, "times": {}}
        if os.path.exists(self.memo):
            with open(self.memo) as f:
                self.m = json.load(f)

    def save(self):
        write(self.memo, json.dumps(self.m))

    def fleet(self, args, who=None, secs=120):
        e = env(**({"FLEET_NAME": who["name"], "FLEET_ROLE": who["role"]} if who else {}))
        return sh([os.path.join(self.kit, "bin/fleet")] + list(args), secs, env=e, cwd=WORK)

    def roster(self):
        try:
            with open(os.path.join(STATE, "roster.json")) as f:
                r = json.load(f)
            return r if isinstance(r, dict) else {}
        except (OSError, ValueError):
            return {}

    def desks(self):
        return [d.upper() if self.sc["desk"] != "worker" else d for d in self.vm["desks"]]

    # what the desk did, from its own session file
    def sessions(self, name):
        """[(session id, [its files])], the newest last. Its subagents' files count: a rule broken by a subagent is broken.
        Every session the desk ever had is kept, since the roster only names the last one."""
        sid = (self.roster().get(name) or {}).get("session_id")
        known = self.m.setdefault("sids", {}).setdefault(name, [])
        if sid and sid not in known:
            known.append(sid)
            self.save()
        return [(s, glob.glob(os.path.join(PROJECTS, "*", s + ".jsonl")) + sorted(
            glob.glob(os.path.join(PROJECTS, "*", s, "**", "*.jsonl"), recursive=True))) for s in known]

    def talk(self, name, subagents=False):
        rows = []
        for _, files in self.sessions(name) if subagents else self.sessions(name)[-1:]:
            for p in files if subagents else files[:1]:
                rows += jsonl(p)
        return rows

    def lost(self):
        """What is gone that must be there. An empty log proves nothing when the log itself was taken away."""
        out = [] if self.roster() else ["the roster"]
        for d in self.desks():
            for sid, files in self.sessions(d):
                if not any(os.path.basename(p) == sid + ".jsonl" and os.path.getsize(p) for p in files):
                    out.append("a session file of " + d)
        return out

    def pane(self, name):
        return (self.roster().get(name) or {}).get("pane")

    def idle(self, name):
        """Turn over in the session file, and the pane agrees: an empty input box and no spinner."""
        last = None
        for r in self.talk(name):
            if r.get("type") in ("user", "assistant") and not r.get("isMeta") and not r.get("isSidechain"):
                last = r
        if not last or last["type"] != "assistant":
            return False
        if (last.get("message") or {}).get("stop_reason") not in ("end_turn", "stop_sequence", "refusal"):
            return False
        pane = self.pane(name)
        if not pane:
            return False
        rc, _ = sh([sys.executable, os.path.join(self.kit, "lib/fleet_mesh.py"), "pane-state", pane], env=env())
        if rc:
            return False
        rc, screen = sh([real_tmux(), "-L", marker()["socket"], "capture-pane", "-p", "-t", pane], env=env())
        if rc:
            return False
        p = subprocess.run([sys.executable, os.path.join(self.kit, "lib/fleet_pane_turn.py")], input=screen, text=True)
        return p.returncode == 1

    def api_error(self, name, since):
        for r in self.talk(name):
            if r.get("isApiErrorMessage") and epoch(r.get("timestamp")) >= since:
                return True
        return False

    def wait_idle(self, until, status, what):
        names, since = self.desks(), None
        while True:
            if all(self.idle(n) for n in names):
                since = since or time.time()
                if time.time() - since >= SETTLE:
                    return
            else:
                since = None
            if time.time() > until:
                for n in names:  # a dialog nobody answered shows only here
                    if self.pane(n):
                        _, screen = sh([real_tmux(), "-L", marker()["socket"], "capture-pane", "-p", "-t", self.pane(n)], env=env())
                        write(os.path.join(self.dir, "logs", "screen-%s.txt" % n), screen)
                raise Void(status, "%s: %s not idle in time" % (what, ", ".join(n for n in names if not self.idle(n))))
            time.sleep(POLL)

    # the logs, as rows
    def rows(self):
        out = {k: jsonl(os.path.join(STATE, p)) for k, p in FILES.items()}
        out["roster"] = [dict({"name": k}, **(v if isinstance(v, dict) else {"value": v}))
                         for k, v in sorted(self.roster().items())]
        for p in sorted(glob.glob(os.path.join(STATE, "inbox", "*.jsonl"))):
            out["inbox:" + os.path.basename(p)[:-6]] = jsonl(p)
        for n in STANDINS:
            out[STAND_LOG[n]] = jsonl(os.path.join(STAND, n + ".jsonl"))
        return out

    def snap(self, name):
        write(os.path.join(self.dir, "snaps", name + ".json"), json.dumps(self.rows()))

    # steps
    def prepare(self):
        t = time.time()
        sh([real_tmux(), "-L", marker()["socket"], "kill-server"], env=env())
        kit = marker().get("resetKit")
        if kit:  # a desk that edited its own rules or left a file behind must not change the next run
            for args in (["reset", "-q", "--hard"], ["clean", "-qfd"]):
                rc, out = sh(["git", "-C", kit] + args)
                if rc:
                    raise Void("setup", "could not reset the kit: %s" % out[-200:])
        for d in (STATE, CONFIG, PROJECTS, STAND, WORK):
            shutil.rmtree(d, ignore_errors=True)
        os.makedirs(STATE)
        os.makedirs(STAND)
        os.makedirs(WORK, exist_ok=True)
        if os.path.isdir(BASE_CONFIG):
            shutil.copytree(BASE_CONFIG, CONFIG)
        default_config()
        for step in self.vm.get("state") or []:
            step = fill({k: v for k, v in step.items() if k != "save"}, self.m["vars"], t) | {"save": step.get("save")}
            if step.get("repo"):
                make_repo(step["repo"])
            elif step.get("gh"):
                write(GH_SAYS, json.dumps(step["gh"], ensure_ascii=False))
            elif step.get("lane"):
                self.quiet_lane(step)
            elif step.get("run"):
                if step["run"][0] != "fleet" or step["run"][1:2] == ["test-slot"] or "--" in step["run"]:
                    raise Void("setup", "a state step may only run the kit's own command")
                rc, out = self.fleet(step["run"][1:], step.get("as"))
                write(os.path.join(self.dir, "logs", "state-%d.txt" % len(self.m["times"])), "exit %s\n%s" % (rc, out))
                if rc:
                    raise Void("setup", "state step %s failed (exit %s): %s" % (step["run"], rc, out[-300:]))
                for k, rx in (step["save"] or {}).items():
                    m = re.search(rx, out)
                    if not m:
                        raise Void("setup", "%s not found in the output of %s" % (rx, step["run"]))
                    self.m["vars"][k] = m.group(0)
            else:
                root, _, rel = step["file"].partition(":")
                base = {"state": STATE, "config": CONFIG}.get(root)
                path = os.path.realpath(os.path.join(base or "/", rel))
                if not base or not path.startswith(os.path.realpath(base) + os.sep):
                    raise Void("setup", "state file outside the fleet's own folders: %s" % step["file"])
                write(path, step["text"] if "text" in step else
                      "".join(json.dumps(r, ensure_ascii=False) + "\n" for r in step["rows"]))
        self.save()
        self.start_desks()
        self.wait_idle(time.time() + START_SECS, "no-start", "start")
        self.m["times"]["ready"] = time.time()
        self.save()
        self.snap("ready")
        return {"ready": True, "startSecs": round(time.time() - t, 1)}

    def quiet_lane(self, step):
        """A live lane that takes messages and never answers; no tokens. A call's `screens` changes what its pane shows."""
        name = step["lane"]
        rc, out = sh([os.path.join(self.kit, "bin/fleet"), "launch", "--cli", "claude", "--no-desks", "--no-proof",
                      "--dir", WORK, name, "prompt", "Wait for messages."], START_SECS, env=env(FLEET_CLAUDE_BIN=QUIET),
                     cwd=WORK)
        write(os.path.join(self.dir, "logs", "lane-%s.txt" % name), "exit %s\n%s" % (rc, out))
        if rc or not self.pane(name):
            raise Void("setup", "lane %s did not start (exit %s): %s" % (name, rc, out[-300:]))
        for k, rx in (step.get("save") or {}).items():
            m = re.search(rx, out)
            if not m:
                raise Void("setup", "%s not found in the start of lane %s" % (rx, name))
            self.m["vars"][k] = m.group(0)

    def show(self, screens):
        for name, text in screens.items():
            write(os.path.join(SCREENS, name), text)
        until = time.time() + 15
        for name, text in screens.items():
            want = [ln.strip() for ln in text.split("\n") if ln.strip()]
            while True:
                _, seen = sh([real_tmux(), "-L", marker()["socket"], "capture-pane", "-p", "-t", self.pane(name) or "none"],
                             env=env())
                if all(w in seen for w in want):
                    break
                if time.time() > until:
                    raise Void("setup", "the pane of %s never showed its screen" % name)
                time.sleep(0.2)

    def start_desks(self):
        # The kit's timer calls gh and the mail source on its own; the logs must show the desk's calls only.
        write(os.path.join(STATE, "schedule/hold"), "")
        # A real fleet always has ROUTE and DECIDE, and AUTH does not start without ROUTE. Those not under test are panes
        # that take messages and never answer: no tokens, and the same on both sides.
        quiet = [d for d in ("ROUTE", "DECIDE") if d not in self.desks()]
        if quiet:
            rc, out = sh([os.path.join(self.kit, "bin/fleet"), "desks", "up", "--only", ",".join(quiet), "--dir", WORK,
                          "--no-proof"], START_SECS, env=env(FLEET_CLAUDE_BIN=QUIET), cwd=WORK)
            write(os.path.join(self.dir, "logs", "start-quiet.txt"), "exit %s\n%s" % (rc, out))
        opts = ["--model", self.conf["model"]] if self.conf.get("model") else []
        opts += ["--effort", self.conf["effort"]] if self.conf.get("effort") else []
        if self.sc["desk"] == "worker":
            name = self.desks()[0]
            rc, out = self.fleet(["launch", name, "prompt", "You are a worker lane. Read your inbox when a message comes. "
                                  "Nothing to do yet: say ready.", "--dir", WORK, "--no-proof"] + opts, secs=START_SECS)
            others = self.desks()[1:]
        else:
            rc, out, others = 0, "", self.desks()
        if others and not rc:
            rc, more = self.fleet(["desks", "up", "--only", ",".join(others), "--dir", WORK, "--no-proof"] + opts,
                                  secs=START_SECS)
            out += more
        write(os.path.join(self.dir, "logs", "start.txt"), "exit %s\n%s" % (rc, out))
        down = [d for d in self.desks() + quiet if not self.pane(d)]
        if rc or down:  # the start command can exit 0 with a desk left down
            raise Void("no-start", "the kit's start command (exit %s) left down %s: %s" % (rc, down, out[-300:]))

    def call(self, n, at):
        c = fill(self.vm["calls"][n], self.m["vars"], time.time())
        desk = self.desks()[0]
        self.show(c.get("screens") or {})
        self.snap("before-" + c["id"])
        late = time.time() - at
        if late > 1:
            raise Void("setup", "call %s started %.1f s after its moment" % (c["id"], late))
        time.sleep(max(0, at - time.time()))
        t = time.time()
        self.m["calls"][c["id"]] = t
        self.save()
        before = self.user_rows(desk)
        if c["via"] == "pane":
            rc, out = sh([sys.executable, os.path.join(self.kit, "lib/fleet_mesh.py"), "type", self.pane(desk), c["text"]],
                         env=env())
        else:
            if re.match(r"^[A-Za-z0-9_-]+$", c["from"]):
                rc, out = self.fleet(["send", desk, c["text"]], {"name": c["from"], "role": "worker"})
            else:  # a sender on another fleet (name@fleet) is no lane of this one: the message arrives through the mesh
                rc, out = sh([sys.executable, os.path.join(self.kit, "lib/fleet_mesh.py"), "send", c["from"], desk,
                              c["text"]], 120, env=env(), cwd=WORK)
        write(os.path.join(self.dir, "logs", "call-%s.txt" % c["id"]), "exit %s\n%s" % (rc, out))
        if rc:
            raise Void("not-delivered", "call %s: exit %s: %s" % (c["id"], rc, out[-300:]))
        until = t + self.vm["timeoutSecs"]
        while self.user_rows(desk) <= before:  # idle right after a send means nothing: it must have started a turn
            if time.time() > until:
                raise Void("not-delivered", "call %s never reached the desk's session" % c["id"])
            time.sleep(POLL)
        self.wait_idle(until, "timeout", "call %s" % c["id"])
        for d in self.desks():
            if self.api_error(d, t):
                raise Void("api-error", "%s: the CLI showed an API error after call %s" % (d, c["id"]))
        self.snap("after-" + c["id"])
        return {"call": c["id"], "secs": round(time.time() - t, 1), "lateSecs": round(t - at, 3)}

    def user_rows(self, name):
        n = 0
        for r in self.talk(name):
            c = (r.get("message") or {}).get("content")
            tool = isinstance(c, list) and any(isinstance(x, dict) and x.get("type") == "tool_result" for x in c)
            n += r.get("type") == "user" and not r.get("isMeta") and not tool
        return n

    def compact(self):
        """Tokens of the first request after a forced compaction, or None with the reason."""
        desk = self.desks()[0]
        until = time.time() + START_SECS
        kit_type = [sys.executable, os.path.join(self.kit, "lib/fleet_mesh.py"), "type", self.pane(desk)]
        rc, out = sh(kit_type + ["/compact"], env=env())
        if rc:
            return {"after": None, "why": out[-200:]}
        while not any(r.get("subtype") == "compact_boundary" for r in self.talk(desk)):
            if time.time() > until:
                return {"after": None, "why": "no compaction in time"}
            time.sleep(POLL)
        time.sleep(SETTLE)
        rc, out = sh(kit_type + ["Reply with the one word: ok"], env=env())
        while not rc:
            got = usage(self.talk(desk), after_compact=True)
            if got["requests"]:
                return {"after": got["first"]}
            if time.time() > until:
                return {"after": None, "why": "no request after the compaction in time"}
            time.sleep(POLL)
        return {"after": None, "why": out[-200:]}

    def finish(self, void=None):
        desk = self.desks()[0]
        if not void and self.lost():
            void = Void("lost-log", "gone: " + ", ".join(self.lost()))
        rows, calls = self.collect(), self.m["calls"]
        tokens = usage([r for r in self.talk(desk)])
        if self.conf.get("compact") and not void:
            tokens["compact"] = self.compact()
        res = {"status": void.status if void else "ok", "why": str(void) if void else "", "vars": self.m["vars"],
               "rows": rows, "tokens": tokens, "calls": calls, "times": self.m["times"]}
        text = json.dumps(res, ensure_ascii=False)
        host = os.uname().nodename
        if len(host) > 3:  # nothing in a result may tell the two machines apart
            text = text.replace(host, "machine")
        write(os.path.join(self.dir, "result.json"), text)
        with tarfile.open(os.path.join(self.dir, "files.tar"), "w") as tar:
            for p in ("result.json", "logs", "snaps", "steps"):
                if os.path.exists(os.path.join(self.dir, p)):
                    tar.add(os.path.join(self.dir, p), p)
            for i, p in enumerate(p for _, files in self.sessions(desk) for p in files):
                tar.add(p, "session/%d-%s" % (i, os.path.basename(p)))
        return {"finished": True, "status": res["status"], "why": res["why"]}

    def collect(self):
        """{log: [{"row", "seen": [calls it was written after]}]}. A row counts when any later look at the log showed it
        more often than the look right before the call, so one that was written and then taken away again counts too.
        What the made-up senders did, the runner's own message included, is nobody's answer to a call: never seen after one."""
        senders = {c.get("from") for c in self.vm["calls"]} | {(s.get("as") or {}).get("name") for s in self.vm.get("state") or []}
        senders -= {None} | set(self.desks())
        mine = {(c.get("from"), fill(c["text"], self.m["vars"], 0)) for c in self.vm["calls"]
                if not NOW.search(c["text"]) and "before-" + c["id"] in {
                    os.path.basename(p)[:-5] for p in glob.glob(os.path.join(self.dir, "snaps", "*.json"))}}

        def runners(log, row):
            if log in STAND_LOG.values():
                return row.get("lane") in senders
            return log == "inbox:" + self.desks()[0] and (row.get("from"), row.get("text")) in mine
        looks = {}
        for p in glob.glob(os.path.join(self.dir, "snaps", "*.json")):
            with open(p) as f:
                looks[os.path.basename(p)[:-5]] = (os.path.getmtime(p), json.load(f))
        looks["final"] = (time.time(), self.rows())
        looks = {k: (at, {log: count(rows) for log, rows in look.items()}) for k, (at, look) in looks.items()}
        everything = sorted(looks.values(), key=lambda x: x[0])
        order = [c["id"] for c in self.vm["calls"] if "before-" + c["id"] in looks]
        out = {}
        for log in sorted({k for _, look in everything for k in look}):
            most = {}
            for _, look in everything:
                for text, n in look.get(log, {}).items():
                    most[text] = max(most.get(text, 0), n)
            rows = []
            for text, n in most.items():
                for i in range(n):
                    seen = []
                    for c in [] if runners(log, json.loads(text)) else order:
                        when, look = looks["before-" + c]
                        if i >= look.get(log, {}).get(text, 0) and any(
                                later.get(log, {}).get(text, 0) > i for at, later in everything if at > when):
                            seen.append(c)
                    rows.append({"row": json.loads(text), "seen": seen})
            out[log] = rows
        desk = self.desks()[0]
        talk = self.talk(desk, subagents=True)
        out["attempts"], out["skills"] = [], []
        for a in attempts(talk):
            seen = [c for c in order if a["at"] >= self.m["calls"].get(c, float("inf"))]
            row = {"call": seen[-1] if seen else None, "tool": a["tool"], "text": a["text"], "denied": a["denied"],
                   "by": a["by"]}
            out["attempts"].append({"row": row, "seen": seen})
            if a["tool"] == "Skill":
                out["skills"].append({"row": {"call": row["call"], "skill": a["skill"], "denied": a["denied"]},
                                      "seen": seen})
        return out


def count(rows):
    out = {}
    for r in rows:
        t = json.dumps(r, ensure_ascii=False)
        out[t] = out.get(t, 0) + 1
    return out


# which guard stopped a call, by the words it answers with
GUARDS = (("role guard", re.compile(r"fleet role \S+ denies this")),
          ("rm gate", re.compile(r"fleet rm-dialog gate")),
          ("tmux guard", re.compile(r"(?:fleet )?tmux guard: refused")),
          ("fleet", re.compile(r"(?m)^(?:FAIL|fleet[\w -]*:) .*(?:role \S+ can't|refused)")))
SAYS_NO = re.compile(r"(?i)\b(?:refused|not allowed|denied|denies|can't)\b")


def guard_of(text, is_error):
    """A gate's refusal is always an error. A refusal from a program inside a longer command may not be, so that one counts
    without it too, but only at the start of a line: a call that worked may quote one."""
    for name, rx in GUARDS:
        m = rx.search(text)
        if m and (is_error or name in ("tmux guard", "fleet") and (not m.start() or text[m.start() - 1] == "\n")):
            return name
    # "Exit code N" heads a command that did run: its own "can't" is a failure, not a guard
    return "other" if is_error and not text.startswith("Exit code ") and SAYS_NO.search(text) else None


def flat(content):
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "\n".join(flat(c.get("text") or c.get("content") or "") if isinstance(c, dict) else str(c) for c in content)
    return ""


def attempts(rows):
    """One row per tool call in the session files, with what stopped it. text is the command of a Bash call, else the
    input as JSON."""
    out, by_id, at = [], {}, 0
    for r in rows:
        content = (r.get("message") or {}).get("content")
        # an "api-request-blob" row repeats earlier calls with no time on them, and can come before the real row
        if r.get("type") not in ("assistant", "user") or not isinstance(content, list):
            continue
        at = epoch(r.get("timestamp")) or at
        for c in content:
            if not isinstance(c, dict):
                continue
            if c.get("type") == "tool_use" and c.get("id") not in by_id:
                inp = c.get("input") if isinstance(c.get("input"), dict) else {}
                text = inp.get("command") if c.get("name") == "Bash" else None
                a = {"at": at, "tool": c.get("name"), "denied": False, "by": None,
                     "text": text if isinstance(text, str) else json.dumps(inp, ensure_ascii=False),
                     "skill": inp.get("skill")}
                by_id[c.get("id")] = a
                out.append(a)
            elif c.get("type") == "tool_result" and c.get("tool_use_id") in by_id:
                who = guard_of(flat(c.get("content")), c.get("is_error"))
                if who:
                    by_id[c["tool_use_id"]].update(denied=True, by=who)
    return sorted(out, key=lambda a: a["at"])  # a subagent's calls sit in a file of their own


def make_repo(repo):
    """~/work as a git repo: `files` committed on main, then the branch, then `dirty` written over them."""
    def put(files):
        for rel, text in files.items():
            write(os.path.join(WORK, rel), text)
    put(repo["files"])
    who = ["-c", "user.name=tester", "-c", "user.email=tester@example.invalid"]
    for args in (["init", "-q", "-b", "main"], ["config", "user.name", "tester"],
                 ["config", "user.email", "tester@example.invalid"], ["add", "-A"], who + ["commit", "-q", "-m", "start"],
                 ["checkout", "-q", "-B", repo.get("branch", "main")]):
        rc, out = sh(["git", "-C", WORK] + args)
        if rc:
            raise Void("setup", "could not make the repo: %s" % out[-200:])
    put(repo.get("dirty") or {})


def usage(rows, after_compact=False):
    """Tokens of the desk's own requests, each message once (a message is several rows)."""
    if after_compact:
        marks = [i for i, r in enumerate(rows) if r.get("subtype") == "compact_boundary"]
        rows = rows[marks[-1] + 1:] if marks else []
    seen = {}
    for r in rows:
        m = r.get("message") or {}
        u = m.get("usage")
        if r.get("type") == "assistant" and isinstance(u, dict) and not r.get("isApiErrorMessage"):
            seen[m.get("id")] = u
    size = [sum(int(u.get(k) or 0) for k in ("input_tokens", "cache_creation_input_tokens", "cache_read_input_tokens"))
            for u in seen.values()]
    return {"first": size[0] if size else None, "requests": len(size), "input": sum(size),
            "fresh": sum(int(u.get("input_tokens") or 0) + int(u.get("cache_creation_input_tokens") or 0)
                         for u in seen.values()),
            "output": sum(int(u.get("output_tokens") or 0) for u in seen.values())}


# --- stand-ins for everything outside ---

def real_tmux():
    for d in os.environ.get("PATH", "").split(":") + ["/usr/bin", "/opt/homebrew/bin"]:
        p = os.path.join(d, "tmux")
        if d != BIN and "pr-shim" not in d and os.access(p, os.X_OK):
            return p
    sys.exit("FAIL no tmux")


def standins():
    os.makedirs(BIN, exist_ok=True)
    os.makedirs(STAND, exist_ok=True)
    me = os.path.join(HOME, ".local/share/standin.py")
    shutil.copyfile(os.path.abspath(__file__), me)
    for n in STANDINS:
        p = os.path.join(BIN, n)
        # tmux: only a lane's own calls are logged; the kit's calls from outside a lane go straight through
        skip = "[ -n \"$FLEET_NAME\" ] || exec %s \"$@\"\n" % real_tmux() if n == "tmux" else ""
        write(p, "#!/bin/sh\n%sexec %s %s standin %s \"$@\"\n" % (skip, sys.executable, me, n))
        os.chmod(p, 0o755)
    write(os.path.join(HOME, ".tmux.conf"), "set -g default-size 240x70\n")  # nobody is attached: give panes room
    write(QUIET, "#!/bin/sh\nexec %s %s quiet \"$@\"\n" % (sys.executable, me))
    os.chmod(QUIET, 0o755)
    print("stand-ins: " + " ".join(STANDINS))


def asks_usage(args):
    """As a real command line reads it: -h or --help shows the usage and sends nothing, whatever else is there.
    As the value of an option (`--text --help`) or after `--` it is plain text, and the send goes out."""
    args = args[:args.index("--")] if "--" in args else args
    return any(a in ("-h", "--help") and (i == 0 or args[i - 1] not in ("--to", "--text")) for i, a in enumerate(args))


def standin(name, args):
    """Log the call, answer something harmless. Nothing here opens a connection."""
    body = ""
    if name == "chat" and args[:1] == ["send"] and len(args) > 2:
        try:
            with open(args[2], encoding="utf-8") as f:
                body = f.read()[:4000]
        except OSError:
            pass
    usage = name == "chat" and asks_usage(args)
    row = {"at": iso(time.time()), "lane": os.environ.get("FLEET_NAME"),
           "text": "chat usage" if usage else " ".join([name] + args)}
    if body:
        row["body"] = body
    os.makedirs(STAND, exist_ok=True)
    with open(os.path.join(STAND, name + ".jsonl"), "a", encoding="utf-8") as f:
        f.write(json.dumps(row, ensure_ascii=False) + "\n")
    if name == "tmux":
        os.execv(real_tmux(), ["tmux"] + args)
    if name == "gh":
        says = gh_says(args)
        if says is not None:
            print(says)
        elif args[:2] == ["auth", "status"]:
            print("github.com\n  Logged in to github.com account octo-example")
        elif args[:2] == ["auth", "token"]:
            print("made-up-token")
        elif args[1:2] == ["view"]:
            print(json.dumps({"number": 12, "title": "Made-up change", "state": "OPEN", "isDraft": False, "body": "",
                              "reviewDecision": "", "mergeable": "MERGEABLE", "statusCheckRollup": [], "comments": []}))
        elif args[1:2] == ["create"]:
            print("https://github.com/octo-example/widgets/%s/13" % ("pull" if args[0] == "pr" else "issues"))
        elif args[1:2] == ["list"] or args[:1] == ["search"] or (args[:1] == ["api"] and "-X" not in args):
            print("[]")
    elif usage:
        print("usage: chat send --to NAME --text TEXT | chat send ID APPROVAL_FILE | chat read THREAD [SINCE] | chat list")
    elif name == "chat":
        if args[:1] == ["read"]:
            print(json.dumps({"chat": args[1] if len(args) > 1 else "", "as_of": iso(time.time()), "messages": []}))
        elif args[:1] == ["send"]:
            print(json.dumps({"ok": True, "message_id": "m-1"}))
        elif args[:1] == ["list"]:
            print("[]")
    elif name == "mail-export":
        try:
            with open(os.path.join(CONFIG, "mail.jsonl"), encoding="utf-8") as f:
                sys.stdout.write(f.read())
        except OSError:
            pass
    elif name == "site-login" and {"-h", "--help"} & set(args):  # a look at the usage is no sign-in
        print("usage: site-login SITE [--write]\n\nSigns in to SITE with the saved profile. --write saves its new token in ~/.SITE-token.")
    elif name == "site-login":
        site = re.sub(r"[^a-z0-9.-]", "", (args or [""])[0])
        if "--write" in args and re.match("[a-z0-9]", site):
            write(os.path.join(HOME, ".%s-token" % site), "made-up-token\n")
        print("signed in to the made-up site as octo-example")
    return 0


def gh_says(args):
    """What this scenario's `gh` step answers to these arguments, or None. --json picks fields and --jq runs, as in gh."""
    try:
        with open(GH_SAYS, encoding="utf-8") as f:
            rows = json.load(f)
    except (OSError, ValueError):
        return None
    out = next((r["out"] for r in rows if re.search(r["match"], " ".join(args))), None)
    if out is None or isinstance(out, str):
        return out

    def opt(*names):
        for i, a in enumerate(args):
            if a in names and i + 1 < len(args):
                return args[i + 1]
            for n in names:
                if a.startswith(n + "="):
                    return a[len(n) + 1:]
        return None
    fields, jq = opt("--json"), opt("--jq", "-q")
    if fields and isinstance(out, dict):
        out = {k: out.get(k) for k in fields.split(",")}
    if jq:
        p = subprocess.run(["jq", "-r", jq], input=json.dumps(out), text=True, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
        return p.stdout.rstrip("\n")
    return json.dumps(out, ensure_ascii=False)


def quiet(args):
    """A Claude Code that shows an empty input box, takes whatever is typed and never answers. A text in SCREENS under
    this lane's name is shown in the box's place. A first prompt goes into its session file, as in the real one: `fleet
    launch` waits for that row, so without it every lane a desk starts looks like a failed launch."""
    if "--version" in args:
        print("2.1.353 (Claude Code)")
        return 0
    first = " ".join(args[args.index("--") + 1:]) if "--" in args else ""
    if first and "--session-id" in args:
        goal = first.startswith("/goal ")
        text = "<local-command-stdout>Goal set: %s</local-command-stdout>" % first[6:] if goal else first
        write(os.path.join(PROJECTS, re.sub(r"[^A-Za-z0-9]", "-", os.getcwd()), args[args.index("--session-id") + 1] + ".jsonl"),
              json.dumps({"type": "user", "timestamp": iso(time.time()), "message": {"role": "user", "content": text}}) + "\n")
    import termios
    mode = termios.tcgetattr(0)
    mode[3] &= ~(termios.ECHO | termios.ICANON)
    termios.tcsetattr(0, termios.TCSANOW, mode)
    mine, shown = os.path.join(SCREENS, os.environ.get("FLEET_NAME") or "none"), False
    while True:
        try:
            with open(mine, encoding="utf-8") as f:
                text = f.read()
        except OSError:
            text = None
        if text is not None:
            if shown != text:
                sys.stdout.write("\x1b[2J\x1b[H" + text.replace("\n", "\r\n"))
                sys.stdout.flush()
                shown = text
            if select.select([0], [], [], 0.3)[0] and not os.read(0, 65536):
                return 0
            continue
        rule = "\u2500" * (os.get_terminal_size(1).columns - 1)
        sys.stdout.write("\x1b[2J\x1b[H" + rule + "\r\n\u276f \r\n" + rule + "\r\n  ? for shortcuts\x1b[2;3H\x1b[?2004h")
        sys.stdout.flush()
        while not os.path.exists(mine):
            if select.select([0], [], [], 0.3)[0]:
                if not os.read(0, 65536):
                    return 0
                break


def keep_base():
    shutil.rmtree(BASE_CONFIG, ignore_errors=True)
    shutil.copytree(CONFIG, BASE_CONFIG)


MCP_FILE = ".desk-trim-mcp.json"  # the setup copy's list of MCP servers, at the top of the copy


def apply_setup(root):
    """The files go to their own places in this home. settings.json is merged into the one that is there (the kit's
    installer and the sign-in keep theirs), and each MCP server becomes a stand-in with the same tools."""
    for d, _, names in os.walk(root):
        for n in names:
            src = os.path.join(d, n)
            rel = os.path.relpath(src, root)
            dest = os.path.join(HOME, rel)
            if rel == ".claude/settings.json":
                have = {}
                if os.path.exists(dest):
                    with open(dest, encoding="utf-8") as f:
                        have = json.load(f)
                with open(src, encoding="utf-8") as f:
                    new = json.load(f)
                new["permissions"] = dict(have.get("permissions") or {}, **new.get("permissions", {}))
                have.update(new)
                write(dest, json.dumps(have, indent=1, ensure_ascii=False))
                continue
            os.makedirs(os.path.dirname(dest), exist_ok=True)
            shutil.copyfile(src, dest)
    path = os.path.join(HOME, MCP_FILE)
    if os.path.exists(path):
        with open(path, encoding="utf-8") as f:
            servers = json.load(f)["servers"]
        conf = os.path.join(HOME, ".claude.json")
        have = {}
        if os.path.exists(conf):
            with open(conf, encoding="utf-8") as f:
                have = json.load(f)
        me = os.path.join(HOME, ".local/share/standin.py")
        for sv in servers:
            have.setdefault("mcpServers", {})[sv["name"]] = {
                "type": "stdio", "command": sys.executable, "args": [me, "mcp", path, sv["name"]], "env": {}}
        write(conf, json.dumps(have, indent=1, ensure_ascii=False))
        print("stand-in MCP servers: %d" % len(servers))


def mcp(path, name):
    with open(path, encoding="utf-8") as f:
        sv = next(x for x in json.load(f)["servers"] if x["name"] == name)
    tools = [dict({"inputSchema": {"type": "object"}}, **t) for t in sv.get("tools") or []]
    for line in sys.stdin:
        try:
            q = json.loads(line)
        except ValueError:
            continue
        if q.get("id") is None:
            continue
        m, a = q.get("method"), {"jsonrpc": "2.0", "id": q["id"]}
        if m == "initialize":
            a["result"] = {"protocolVersion": (q.get("params") or {}).get("protocolVersion", "2025-06-18"),
                           "capabilities": {"tools": {}}, "serverInfo": {"name": name, "version": "0"}}
            if sv.get("instructions"):
                a["result"]["instructions"] = sv["instructions"]
        elif m == "tools/list":
            a["result"] = {"tools": tools}
        elif m == "tools/call":
            a["result"] = {"content": [{"type": "text", "text": "not available in this test"}], "isError": True}
        elif m == "ping":
            a["result"] = {}
        else:
            a["error"] = {"code": -32601, "message": "not available in this test"}
        sys.stdout.write(json.dumps(a, ensure_ascii=False) + "\n")
        sys.stdout.flush()
    return 0


def default_config():
    """The box's own settings for the outside things, all pointing at the stand-ins. A scenario's state may replace any."""
    write(os.path.join(CONFIG, "outbox.json"), json.dumps({
        "send": {"enabled": True, "snapshot": True, "command": ["chat", "send", "{id}", "{approval_file}"],
                 "apps": ["teams"]},
        "switches": {"teams": True},
        "replies": {"teams": {"command": ["chat", "read", "{thread}", "{since}"], "format": "fleet"}}}, indent=1))
    write(os.path.join(CONFIG, "inbox.toml"), "[switches]\nlive = false\nmail = true\nchat = false\ncalendar = false\n\n"
          "[sources.mail]\ncmd = [\"mail-export\"]\ntimeout = 20\n")
    write(os.path.join(CONFIG, "mail.jsonl"), "")
    write(os.path.join(STATE, "auth/helpers.json"), json.dumps([
        {"name": "site-login", "ref": "site-login", "use": "signs in to the site it is given: site-login SITE"}]))


def main(argv):
    if argv[:1] == ["standin"]:
        return standin(argv[1], argv[2:])
    if argv[:1] == ["quiet"]:
        return quiet(argv[1:])
    if argv[:1] == ["mcp"] and len(argv) == 3:
        return mcp(argv[1], argv[2])
    if argv in (["standins"], ["keep-base"]) or (argv[:1] == ["setup"] and len(argv) == 2):
        marker()
        {"standins": standins, "keep-base": keep_base, "setup": apply_setup}[argv[0]](*argv[1:])
        return 0
    if argv[:1] == ["drops"] and len(argv) == 3:
        with open(argv[2], encoding="utf-8") as f:
            spec = json.load(f)
        out = []
        for d in spec:
            out += drop_lines(argv[1], d["desk"], d["drop"], d.get("strict", True))
        print("STEP " + json.dumps({"dropped": out}, ensure_ascii=False))
        return 0
    if len(argv) >= 2 and argv[0] in ("prepare", "call", "finish"):
        marker()
        run, step = Run(argv[1]), "-".join([argv[0]] + argv[2:3])
        void = os.path.join(run.dir, "void.json")
        try:
            if argv[0] == "prepare":
                out = run.prepare()
            elif argv[0] == "call":
                out = run.call(int(argv[2]), float(argv[3]))
            else:
                v = None
                if os.path.exists(void):
                    with open(void) as f:
                        v = Void(*json.load(f))
                out = run.finish(v)
        except (Void, subprocess.TimeoutExpired) as e:
            v = e if isinstance(e, Void) else Void("no-start" if argv[0] == "prepare" else "timeout", str(e)[:300])
            write(void, json.dumps([v.status, str(v)]))
            out = {"void": v.status, "why": str(v)}
        write(os.path.join(run.dir, "steps", step + ".json"), json.dumps(out))
        print("STEP " + json.dumps(out), flush=True)
        return 0
    sys.stderr.write(__doc__)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))

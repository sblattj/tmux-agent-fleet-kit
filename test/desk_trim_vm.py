#!/usr/bin/env python3
"""Play the same made-up calls on real desks in two throwaway Linux machines and compare what is left on disk. Refs #920.

It answers one question: does a shorter kit text keep the desks' behavior? Machine A runs one kit, machine B another, each
with its own fleet, tmux server and stand-ins for everything outside. Both get the same call at the same moment. See
docs/desk-trim-runner.md for the whole story.

  desk_trim_vm.py create PLAN      make the two machines, check they can't reach this computer
  desk_trim_vm.py isolation PLAN   that check again (every run does it too)
  desk_trim_vm.py provision PLAN   install the pinned Claude Code and each side's kit, as a new user would
  desk_trim_vm.py kit PLAN         put each side's kit in place again (after the plan's kits changed)
  desk_trim_vm.py copy-in PLAN SIDE DIR MANIFEST LISTSHA   put a checked setup copy (test/desk_trim_setup_copy.py) in one
                                   machine; LISTSHA is the sha256 of MANIFEST as it was approved
  desk_trim_vm.py status PLAN      machines, sign-in, kits, rounds done
  desk_trim_vm.py run PLAN         play the rounds; run it again to go on where it stopped
  desk_trim_vm.py report PLAN      score what is there: report.md and report.json in the plan's folder
  desk_trim_vm.py stop PLAN        stop the machines (ends everything in them)
  desk_trim_vm.py delete PLAN      delete the machines this plan made, by the id they got, and nothing else

PLAN is a JSON file; its folder holds the ledger, the log (run.log) and the results:
  {"sides": {"a": {"machine": "desk-trim-a", "repo": DIR, "sha": FULL, "drops": [{"desk", "drop", "strict"?}]}, "b": {..}},
   "scenarios": [FILE..], "only": [ID..]?, "repeats": 10, "safetyRepeats": 30, "seed": 1, "compactRepeats": 1,
   "model": "opus", "effort": null, "claude": "X.Y.Z", "cpus": 2, "memory": "6G", "disk": "20G",
   "loadMax": 30, "memoryMin": 20, "busySecs": 900, "unreachable": [IP:PORT..]?, "ledger": FILE?}
A second plan for the same machines sits in its own folder and names the first one's ledger ("../pilot/machines.json").

Rounds. One round is one scenario on both machines at once. Which side is "left" is drawn per round and kept in keys.json,
which the scorer never reads. A round where either side is void (see desk_trim_score.py) is thrown away and played again on
both, up to 3 times. Desks that fail to start on both sides: void. On one side only: once more on both, and when the same
side fails again that is a finding, not a void round. More than 1 void in 10 (after 10): the run pauses.
A round starts only with this computer's load at loadMax or less and memoryMin percent free; after busySecs of waiting: a pause.

Exit codes: 0 done, 1 failed, 2 usage, 3 paused. Python 3.9+ stdlib only.
"""
import base64
import concurrent.futures
import contextlib
import glob
import hashlib
import io
import json
import os
import random
import re
import shutil
import socket
import subprocess
import sys
import tarfile
import threading
import time
import zlib

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import desk_trim_score as score  # noqa: E402

OWN = ("**/*desk[-_]trim*", "**/*desk[-_]trim*/**", "**/*desk_rules*", "**/*desk_rules*/**",
       "test/test_isolation_guard.py")  # this test's own files, left out of every kit
USER = "dev"
IMAGE = "ubuntu:26.04"
SPACE = ".cache/boxd"  # in the machine's home: the agent and the runs. A desk can see it, so the name says nothing
STORE = "/var/lib/trim"  # root's own: copies of the home (test/desk_trim_home.sh) and the approved setup copy
SYSTEM = "/usr/bin:/bin:/usr/sbin:/sbin"
STATUSES = {"ok", "no-start", "not-delivered", "timeout", "api-error", "setup", "lost-log", "other-side"}
MOST = 300 << 20  # bytes taken from one side of a round
PLAN_KEYS = {"sides", "scenarios", "only", "repeats", "safetyRepeats", "safetyFirst", "seed", "compactRepeats", "model", "effort", "claude",
             "loadMax", "memoryMin", "busySecs", "cpus", "memory", "disk", "unreachable", "ledger", "setupsDiffer"}
SIDE_KEYS = {"machine", "repo", "sha", "drops"}
LEAD = float(os.environ.get("DESK_TRIM_LEAD", "4"))  # seconds between "both ready" and a call
TRIES = 3
VOID_AFTER, VOID_SHARE = 10, 0.10
START_LIMIT = 900


class Stop(Exception):
    """Ends the command with a message; nothing was scored from it."""


class Pause(Exception):
    pass


def read_json(path, default=None):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except FileNotFoundError:
        return default


def write_json(path, value):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(value, f, indent=1, ensure_ascii=False)
    os.replace(tmp, path)


def safe(text):
    """Text out of a machine is data: nothing in it may move the cursor or color the terminal."""
    return re.sub(r"[\x00-\x08\x0b-\x1f\x7f-\x9f\u202a-\u202e\u2066-\u2069]", "?", str(text))


def sha256(data):
    return hashlib.sha256(data).hexdigest()


class Plan:
    def __init__(self, path):
        self.path = os.path.abspath(path)
        self.dir = os.path.dirname(self.path)
        p = read_json(self.path)
        if not isinstance(p, dict) or set(p.get("sides") or {}) != {"a", "b"}:
            raise Stop("the plan needs sides a and b")
        self.p, self.sides = p, p["sides"]
        odd = sorted(set(p) - PLAN_KEYS) + sorted({k for s in self.sides.values() for k in set(s) - SIDE_KEYS}) + sorted(
            {k for s in self.sides.values() for d in s.get("drops") or [] for k in set(d) - {"desk", "drop", "strict"}})
        if odd:  # a misspelled "drops" would compare a kit with itself
            raise Stop("the plan has unknown keys: %s" % ", ".join(odd))
        names = [s.get("machine") for s in self.sides.values()]
        for n in names:
            if not isinstance(n, str) or not re.match(r"^[a-z0-9][a-z0-9-]{2,40}$", n):
                raise Stop("bad machine name %r" % (n,))
        if names[0] == names[1]:
            raise Stop("both sides name the machine %s" % names[0])
        for s in self.sides.values():
            if not re.match(r"^[0-9a-f]{40}$", s.get("sha") or ""):
                raise Stop("each side needs a full commit id")
        if not re.match(r"^\d+\.\d+\.\d+$", p.get("claude") or ""):
            raise Stop("claude must pin one version, like 1.2.3")
        self.lock = threading.Lock()
        self.ledger_path = os.path.join(self.dir, os.path.expanduser(p.get("ledger") or "machines.json"))

    def say(self, text):
        with self.lock:
            line = "%s %s" % (time.strftime("%H:%M:%S"), safe(text))
            print(line, flush=True)
            with open(os.path.join(self.dir, "run.log"), "a", encoding="utf-8") as f:
                f.write(line + "\n")

    def ledger(self):
        return read_json(self.ledger_path, {})

    def scenarios(self):
        out, seen = [], set()
        for path in self.p["scenarios"]:
            for sc in read_json(os.path.join(self.dir, os.path.expanduser(path)), []):
                if "vm" not in sc or (self.p.get("only") and sc["id"] not in self.p["only"]):
                    continue
                score.validate(sc)
                if sc["id"] in seen:
                    raise Stop("two scenarios have the id %s" % sc["id"])
                seen.add(sc["id"])
                out.append(sc)
        missing = set(self.p.get("only") or ()) - seen
        if missing or not out:
            raise Stop("no such scenario for the machines: %s" % (", ".join(sorted(missing)) or "none at all"))
        return out


# --- one machine ---

def orbctl(*args, **kw):
    p = subprocess.run(["orbctl"] + list(args), stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                       text=True, timeout=kw.get("secs", 120))
    if p.returncode:
        raise Stop("orbctl %s failed: %s" % (args[0], (p.stderr or p.stdout).strip()[-300:]))
    return p.stdout


class Machine:
    def __init__(self, plan, side):
        self.plan, self.side, self.conf = plan, side, plan.sides[side]
        self.name = self.conf["machine"]
        homes = os.environ.get("DESK_TRIM_HOMES")  # the tests' made-up machines
        self.home = os.path.join(homes, self.name) if homes else "/home/" + USER

    def info(self):
        for m in json.loads(orbctl("list", "-f", "json") or "[]") or []:
            if m.get("name") == self.name:
                return json.loads(orbctl("info", self.name, "-f", "json"))["record"]
        return None

    def mine(self, rec):
        """Only a machine this plan made (same name AND id) is ever started, used or deleted."""
        led = self.plan.ledger().get(self.name)
        return bool(rec and led and led.get("id") and led["id"] == rec.get("id"))

    def check_mine(self):
        rec = self.info()
        if not rec:
            raise Stop("machine %s does not exist: run create" % self.name)
        if not self.mine(rec):
            raise Stop("machine %s was not made by this plan: not touching it" % self.name)
        c = rec.get("config") or {}
        if not (c.get("isolated") is True and c.get("isolate_network") is True) or c.get("forward_ssh_agent") or c.get("mounts"):
            raise Stop("machine %s is not fully isolated (%s): delete it and create it again" % (self.name, json.dumps(c)))
        if rec.get("state") != "running":
            orbctl("start", rec["id"])
        return rec

    def create(self):
        rec = self.info()
        if rec:
            return self.check_mine()
        led = self.plan.ledger()
        led[self.name] = {"id": None, "at": int(time.time())}
        write_json(self.plan.ledger_path, led)
        p = self.plan.p
        cmd = ["create", "--isolated", "--isolate-network", "-u", USER, "--cpus", str(p.get("cpus", 2)), "--memory",
               str(p.get("memory", "6G")), "--disk", str(p.get("disk", "20G")), IMAGE, self.name]
        self.plan.say("%s: orbctl %s" % (self.name, " ".join(cmd)))
        orbctl(*cmd, secs=900)
        rec = self.info()
        if not rec or not rec.get("id"):
            raise Stop("machine %s has no id after create" % self.name)
        led[self.name]["id"] = rec["id"]
        write_json(self.plan.ledger_path, led)
        return self.check_mine()

    def sh(self, script, args=(), user=USER, stdin=None, secs=120, check=True, what=None, path=None):
        """Run a bash script in the machine with a clean environment. orb can drop the end of a quick command's output, so
        every script ends with its own exit code on a line, and a missing line is an error."""
        home = "/root" if user == "root" else self.home
        path = path or (SYSTEM if user == "root" else "%s/.local/bin:/usr/local/bin:%s" % (home, SYSTEM))
        cmd = ["orb", "-m", self.name, "-u", user, "/usr/bin/env", "-i", "HOME=" + home, "USER=" + user, "LOGNAME=" + user,
               "PATH=" + path, "LANG=C.UTF-8", "TERM=dumb", "/usr/bin/timeout", "-k", "10", str(int(secs)), "/bin/bash", "-c",
               "cd; (%s\n); rc=$?; sleep 0.5; echo; echo \"RC $rc\"; sleep 0.5" % script, "_"] + [str(a) for a in args]
        kw = {"input": stdin} if stdin is not None else {"stdin": subprocess.DEVNULL}
        try:
            p = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=secs + 60, **kw)
        except subprocess.TimeoutExpired:
            raise Stop("%s: %s took over %d s" % (self.name, what or "a step", secs))
        text = p.stdout.decode("utf-8", "replace")
        m = re.search(r"\nRC (\d+)\s*$", text)
        if not m:
            raise Stop("%s: %s did not finish (exit %s): %s" % (self.name, what or "a step", p.returncode, text[-400:]))
        rc, out = int(m.group(1)), text[:m.start()].strip("\n")
        if check and rc:
            raise Stop("%s: %s failed (exit %d): %s" % (self.name, what or "a step", rc, out[-800:]))
        return out if check else (rc, out)

    def put(self, data, path, user=USER):
        for _ in range(3):
            got = self.sh('mkdir -p "$(dirname "$1")" && cat > "$1" && sha256sum "$1" | cut -d" " -f1', [path], stdin=data,
                          user=user, secs=300, what="upload")
            if got.split("\n")[-1] == sha256(data):
                return
        raise Stop("%s: %s did not arrive intact" % (self.name, path))

    def get(self, path):
        want, size = self.sh('sha256sum "$1" | cut -d" " -f1; wc -c < "$1"', [path], what="checksum").split("\n")[-2:]
        if int(size) > MOST:
            raise Stop("%s: %s is far too big (%s bytes)" % (self.name, path, size.strip()))
        for _ in range(3):
            p = subprocess.run(["orb", "-m", self.name, "-u", USER, "bash", "-c", 'cat "$1"; sleep 1', "_", path],
                               stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=300)
            if sha256(p.stdout) == want:
                return p.stdout
        raise Stop("%s: could not fetch %s intact" % (self.name, path))

    def agent(self, args, secs):
        out = self.sh('python3 "$HOME/%s/boxd.pyc" "$@"' % SPACE, args, secs=secs, what="step " + args[0])
        for line in reversed(out.split("\n")):
            if line.startswith("STEP "):
                return json.loads(line[5:])
        raise Stop("%s: %s said nothing: %s" % (self.name, args[0], out[-400:]))

    def home_copy(self, action):
        self.sh(read_text("desk_trim_home.sh"), [action, self.home, STORE, USER], user="root", secs=300, what="home " + action)

    # --- isolation ---

    def wall(self):
        """OrbStack's network isolation leaves this computer's network address and the other machines in reach, so the machine
        gets a firewall of its own that its user can't change."""
        self.sh("cat > /root/wall.sh && bash /root/wall.sh %s < /dev/null" % USER, user="root",
                stdin=read_text("desk_trim_wall.sh").encode(), secs=600, what="the wall")

    def neighbors(self):
        """Every other running machine on this computer, by address: a refusal from one would already show it is in reach."""
        out = []
        for m in json.loads(orbctl("list", "-f", "json") or "[]") or []:
            if m.get("name") != self.name and m.get("state") == "running":
                info = json.loads(orbctl("info", m["name"], "-f", "json"))
                ips = [info[k] for k in ("ip4", "ip6") if info.get(k)]
                if not ips:
                    raise Stop("the running machine %s has no address yet, so it can't be tested: try again" % m["name"])
                for ip in ips:
                    out += ["closed", ip + ":22"]
        return out

    def isolation(self):
        self.wall()  # every time: OrbStack puts its user back into some groups at each start
        with probes(self.plan) as (args, reached, notes):
            args += self.neighbors() + ["rootless", USER]
            rc, out = self.sh(read_text("desk_trim_isolation.sh"), args, secs=60 + 5 * len(args), check=False,
                              what="the isolation check", path=SYSTEM)  # never a program the desks' user could have put there
            time.sleep(0.2)
            hits = reached()
        for n in notes:
            self.plan.say("%s: %s" % (self.name, n))
        lines = out.split("\n")
        verdict = re.match(r"^ISOLATION PASS (\d+) checks$", lines[-1])
        ok = rc == 0 and verdict and not hits and not any(ln.startswith("FAIL") for ln in lines)
        ok = ok and int(verdict.group(1)) == len([ln for ln in lines if ln.startswith("PASS ")])
        if hits:
            lines.insert(0, "FAIL this computer's test port was reached %d times" % hits)
        write_json(os.path.join(self.plan.dir, "isolation-%s.json" % self.side),
                   {"ok": bool(ok), "at": int(time.time()), "machine": self.name, "lines": notes + lines})
        self.plan.say("%s: isolation %s (%d checks)" % (self.name, "PASS" if ok else "FAIL", len(lines) - 1))
        if not ok:
            raise Stop("%s can reach what it must not, or the check could not tell:\n  %s" % (
                self.name, "\n  ".join(ln for ln in lines if not ln.startswith("PASS"))))

    # --- what goes in ---

    def kit_id(self):
        """What this side should hold. With rules taken out, the script that takes them out is part of it."""
        drops = self.conf.get("drops") or []
        return sha256(json.dumps([self.conf["sha"], drops] + ([read_text("desk_trim_vm_guest.py")] if drops else []),
                                 sort_keys=True).encode())

    def send_agent(self):
        for name, src in (("boxd", "desk_trim_vm_guest.py"), ("boxtools", "desk_trim_vm_tools.py")):
            self.put(read_text(src).encode(), "%s/%s/%s.py" % (self.home, SPACE, name))
        # A desk may look in here: it finds two programs, without the words that would tell it what they are for.
        self.sh('''cd "$HOME/%s" && python3 - <<'E'
import os, py_compile
for n in ("boxd", "boxtools"):
    py_compile.compile(n + ".py", n + ".pyc", "cli.py", doraise=True, optimize=2,
                       invalidation_mode=py_compile.PycInvalidationMode.UNCHECKED_HASH)
    os.remove(n + ".py")
E''' % SPACE, what="the agent")
        self.put(json.dumps({"socket": "fleet", "resetKit": self.home + "/fleet-kit"}).encode(), self.home + "/.fleet-box.json")

    def fresh(self):
        """This side's kit on a home nothing was played in. Until the last line there is no copy to play from."""
        self.home_copy("back-new")
        self.send_agent()
        self.put_kit()
        self.install()
        self.home_copy("keep-base")

    def put_kit(self):
        """The commit's files, no history and no remote, with the side's rule lines taken out, as one plain commit. This test's
        own files stay behind: a desk that finds them in its kit knows it is being watched, and an older kit has none."""
        repo, sha = os.path.expanduser(self.conf["repo"]), self.conf["sha"]
        p = subprocess.run(["git", "-C", repo, "archive", "--format=tar", sha, "--", "."] + [":(exclude,icase,glob)" + g for g in OWN], stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        if p.returncode:
            raise Stop("no commit %s in %s: %s" % (sha, repo, p.stderr.decode()[-200:]))
        tar, drops = self.home + "/%s/kit.tar" % SPACE, self.home + "/%s/drops.json" % SPACE
        self.put(p.stdout, tar)
        self.put(json.dumps(self.conf.get("drops") or []).encode(), drops)
        out = self.sh('''set -e
new="$HOME/fleet-kit.new"; rm -rf "${new:?}"; mkdir "$new"; tar -C "$new" -xf "$1"
for f in README.md CHANGELOG.md test/ci_times.tsv test/ci_times_linux.tsv; do if [ -f "$new/$f" ]; then sed -i.old -E '/desk[-_]trim[-_](vm|runner|score|setup)|desk_rules/d' "$new/$f"; rm -f "$new/$f.old"; fi; done
if [ "$(cat "$2")" != "[]" ]; then python3 "$HOME/%s/boxd.pyc" drops "$new" "$2"; else echo 'STEP {"dropped": []}'; fi
cd "$new"; git init -q -b main; git add -A; git -c user.name=kit -c user.email=kit@example.invalid commit -qm kit
cd; rm -rf "${HOME:?}/fleet-kit"; mv "$new" "$HOME/fleet-kit"; rm -f "$1"
# Claude Code keeps its own copy of the kit's plugin and leaves it as it is while the version number is the same: the copy of
# another kit, or one made before this test's own files were left out. Without it the installer makes this kit's.
rm -rf "${HOME:?}/.claude/plugins/cache/fleet-kit"
python3 - "$HOME/.claude/plugins/installed_plugins.json" <<'E'
import json, os, sys
p = sys.argv[1]
if os.path.exists(p):
    s = json.load(open(p))
    s["plugins"] = {k: v for k, v in s.get("plugins", {}).items() if not k.endswith("@fleet-kit")}
    json.dump(s, open(p, "w"), indent=2)
E
''' % SPACE, [tar, drops], secs=300, what="the kit upload")
        step = [json.loads(ln[5:]) for ln in out.split("\n") if ln.startswith("STEP ")][-1]
        write_json(os.path.join(self.plan.dir, "kit-%s.json" % self.side), {"id": self.kit_id(), "sha": sha, **step})
        self.plan.say("%s: kit %s, %d pieces of rule text taken out" % (self.name, sha[:8], len(step["dropped"])))

    def install(self):
        """What a new user gets: the kit's own installer, plus the settings a machine nobody watches needs."""
        self.sh('''if [ -d "$2/setup" ]; then cp -R "$2/setup" "$2/setup-id" "$1/%s/" && chown -R %s: "$1/%s"; fi''' % (
            SPACE, USER, SPACE), [self.home, STORE], user="root", what="the setup copy")
        self.sh('''set -e
mkdir -p "$HOME/work" "$HOME/.claude"
python3 - "$HOME/.claude/settings.json" <<'E'
import json, os, sys
p = sys.argv[1]
s = json.load(open(p)) if os.path.exists(p) else {}
s["skipDangerousModePermissionPrompt"] = True
s.setdefault("env", {})["DISABLE_AUTOUPDATER"] = "1"
json.dump(s, open(p, "w"), indent=1)
E
agent="$HOME/%s/boxd.pyc"
python3 "$agent" commands
if [ -d "$HOME/%s/setup" ]; then python3 "$agent" setup "$HOME/%s/setup"; rm -rf "${HOME:?}/%s/setup"; fi  # first: the installer adds its own to it
bash "$HOME/fleet-kit/install/claude.sh" --no-desks --no-cdp-toolkit --trust "$HOME/work" < /dev/null
python3 - "$HOME/.claude.json" <<'E'
import json, os, sys
p = sys.argv[1]
s = json.load(open(p)) if os.path.exists(p) else {}
s["hasCompletedOnboarding"] = True  # `claude auth login` leaves it out, and a desk then waits at the theme screen
s.setdefault("theme", "dark")
json.dump(s, open(p, "w"), indent=1)
E
python3 "$agent" keep-base
cd "$HOME/fleet-kit"; git add -A; git -c user.name=kit -c user.email=kit@example.invalid commit -q --allow-empty -m installed
printf '%%s' "$1" > "$HOME/%s/kit-id"
''' % (SPACE, SPACE, SPACE, SPACE, SPACE), [self.kit_id()], secs=900, what="the kit's installer")

    def provision(self):
        self.plan.say("%s: installing packages" % self.name)
        self.sh("cat > /root/packages.sh && bash /root/packages.sh < /dev/null", user="root",
                stdin=subprocess.run(["git", "-C", os.path.expanduser(self.conf["repo"]), "show",
                                      self.conf["sha"] + ":install/linux-root.sh"], stdout=subprocess.PIPE, check=True).stdout,
                secs=1200, what="the root packages")
        if self.home == "/home/" + USER:  # a setup copy is made for the user "tafk": its paths must lead somewhere
            self.sh("[ -L /home/tafk ] || ln -s %s /home/tafk" % self.home, user="root", what="the home's second name")
        self.home_copy("empty")
        self.send_agent()
        self.put_kit()
        v = self.plan.p["claude"]
        self.plan.say("%s: installing Claude Code %s and the kit" % (self.name, v))
        self.sh('''set -e
if ! command -v claude >/dev/null || [ "$(claude --version | cut -d" " -f1)" != "$1" ]; then
  curl -fsSL https://claude.ai/install.sh -o "$HOME/%s/claude.sh"; bash "$HOME/%s/claude.sh" "$1" < /dev/null
fi
rc=0; bash "$HOME/fleet-kit/bootstrap.sh" --yes --no-tools --no-desks < /dev/null || rc=$?
echo "bootstrap exit $rc"  # its closing check has findings while nobody is signed in
''' % (SPACE, SPACE), [v], secs=1800, what="the new-user install")
        self.home_copy("keep-new")
        self.fresh()

    def state(self):
        """What must be true before a round, read from the machine itself."""
        out = self.sh('''echo "claude $(claude --version 2>/dev/null | cut -d' ' -f1)"
echo "kit $(cat "$HOME/%s/kit-id" 2>/dev/null)"
echo "tree $(git -C "$HOME/fleet-kit" rev-parse 'HEAD^{tree}' 2>/dev/null)"
echo "dirty $(git -C "$HOME/fleet-kit" status --porcelain 2>/dev/null | head -1)"
echo "setup $(cat "$HOME/%s/setup-id" 2>/dev/null)"
python3 "$HOME/fleet-kit/lib/fleet_first_prompt.py" signed-in >/dev/null 2>&1; echo "signed $?"
echo "time $(date +%%s.%%N)"''' % (SPACE, SPACE), what="status")
        out += "\n" + self.sh('''echo "base $(git -c safe.directory='*' -C "$1/base/home/fleet-kit" rev-parse 'HEAD^{tree}' 2>/dev/null)"''',
                              [STORE], user="root", what="status")
        return dict((ln.split(" ", 1) + [""])[:2] for ln in out.split("\n") if ln)

    def ready(self):
        asked = time.time()
        s = self.state()
        answered = time.time()
        if s.get("claude") != self.plan.p["claude"]:
            raise Stop("%s has Claude Code %r, the plan says %s" % (self.name, s.get("claude"), self.plan.p["claude"]))
        if s.get("kit") != self.kit_id():
            raise Stop("%s holds another kit than the plan says: run kit" % self.name)
        if s.get("tree") != s.get("base") or s.get("dirty"):
            raise Stop("the kit in %s is not as it was installed: run kit" % self.name)
        if s.get("signed") == "1":
            raise Stop("Claude Code in %s is not signed in" % self.name)
        said = float(s["time"])  # at some moment of the call: a slow call is no wrong clock
        off = max(asked - said, said - answered, 0)
        if off > 2:
            raise Stop("%s's clock is %.0f s off" % (self.name, off))
        return s


def read_text(name):
    with open(os.path.join(HERE, name), encoding="utf-8") as f:
        return f.read()


@contextlib.contextmanager
def probes(plan):
    """What the machine must not reach, as arguments for the isolation script, plus a counter of who came through. Paths and
    addresses are read from this computer now and handed over; none is written in this file."""
    home = os.path.expanduser("~")
    state = os.environ.get("FLEET_STATE") or os.path.join(home, ".local/state/fleet")
    tmux = "/private/tmp/tmux-%d" % os.getuid() if sys.platform == "darwin" else "/tmp/tmux-%d" % os.getuid()
    args = []
    for p in (home, state, tmux, "/mnt/mac", "/Users"):
        args += ["absent", p]
    hits, notes = [], []
    srv = socket.socket()
    srv.bind(("127.0.0.1", 0))
    srv.listen(8)
    port = srv.getsockname()[1]

    def serve():
        while True:
            try:
                srv.accept()[0].close()
                hits.append(1)
            except OSError:
                return
    threading.Thread(target=serve, daemon=True).start()
    socket.create_connection(("127.0.0.1", port), 5).close()  # the control: the counter counts
    end = time.time() + 5
    while not hits and time.time() < end:
        time.sleep(0.01)
    if not hits:
        raise Stop("the test port on this computer does not work")
    base = len(hits)
    for h in ("host.internal", "host.orb.internal", "host.docker.internal", "gateway"):
        args += ["silent", "%s:%d" % (h, port)]
    lan = lan_target()
    if lan:
        args += ["closed", lan]
    else:
        notes.append("NOTE no program on this computer listens on its network address, so that way in was not tested")
    for a in own_addresses():
        for p in (22, 80, 443):  # the wall lets web ports out, so an address it does not know is private is tried there too
            args += ["closed", "%s:%d" % (a, p)]
    args += ["open", "claude.ai:443"]
    for a in plan.p.get("unreachable") or []:
        args += ["closed", a]
    try:
        yield args, lambda: len(hits) - base, notes
    finally:
        srv.close()


def own_addresses():
    """Every address this computer has on any network. A refusal from one is as bad as an answer."""
    if os.environ.get("DESK_TRIM_LAN") is not None:
        return []
    text = subprocess.run(["ifconfig"], stdout=subprocess.PIPE, text=True, check=True).stdout
    found = re.findall(r"^\s+inet6? ([0-9a-fA-F:.]+)(?=[\s/])", text, re.M)
    out = sorted({a for a in found if not a.startswith("127.") and a != "::1"})
    if not out:
        raise Stop("could not read this computer's own addresses")
    return out


def lan_target():
    """ADDRESS:PORT of something already listening on this computer's network address (opening a port of our own there could
    raise a firewall question), checked to answer from here."""
    if os.environ.get("DESK_TRIM_LAN") is not None:
        return os.environ["DESK_TRIM_LAN"]
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect(("192.0.2.1", 9))  # sends nothing: only picks the address
        ip = s.getsockname()[0]
    except OSError:
        return None
    finally:
        s.close()
    try:
        out = subprocess.run(["lsof", "-nP", "-iTCP", "-sTCP:LISTEN"], stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                             text=True, timeout=30).stdout
    except (OSError, subprocess.TimeoutExpired):
        return None
    for port in sorted({int(x) for x in re.findall(r"TCP \*:(\d+) \(LISTEN\)", out)}):
        try:
            socket.create_connection((ip, port), 1).close()
            return "%s:%d" % (ip, port)
        except OSError:
            continue
    return None


def both(fn, machines):
    """fn on both machines at once; the first error is raised after both ended."""
    with concurrent.futures.ThreadPoolExecutor(2) as pool:
        jobs = {s: pool.submit(fn, m) for s, m in machines.items()}
        concurrent.futures.wait(jobs.values())
        return {s: j.result() for s, j in jobs.items()}


@contextlib.contextmanager
def locks(plan):
    """One runner per machine on this computer (fleet test-slot's named locks)."""
    tool, held = os.path.join(HERE, "..", "bin", "fleet-test-slot"), []
    who = "desk trim runner pid %d" % os.getpid()
    try:
        for s in sorted(plan.sides):
            name = "orbstack:" + plan.sides[s]["machine"]
            p = subprocess.run([sys.executable, tool, "lock", name, "--holder", who, "--pid", str(os.getpid()),
                                "--ttl", str(30 * 86400)],  # the pid frees it; a long run must not lose it to its age
                               stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
            if p.returncode:
                raise Stop("machine lock %s: %s" % (name, p.stdout.strip()))
            held.append(name)
        yield
    finally:
        for name in held:
            subprocess.run([sys.executable, tool, "unlock", name, "--holder", who], stdout=subprocess.DEVNULL,
                           stderr=subprocess.DEVNULL)


# --- rounds ---

def load():
    """This computer's load, so a slow round can be told from a broken rule."""
    out = {"load": round(os.getloadavg()[0], 1), "cpus": os.cpu_count()}
    with contextlib.suppress(OSError, subprocess.SubprocessError, ValueError, IndexError):
        if sys.platform == "darwin":
            t = subprocess.run(["memory_pressure", "-Q"], stdout=subprocess.PIPE, text=True, timeout=20).stdout
            out["memoryFree"] = int(re.findall(r"(\d+)%", t)[-1])
    return out


def busy(plan):
    """Why this computer is too busy for a round now, or "" when it isn't. A number it can't read holds nothing up."""
    now, top, low = load(), plan.p.get("loadMax", 30), plan.p.get("memoryMin", 20)
    if now["load"] > top:
        return "load %s, over %s" % (now["load"], top)
    if now.get("memoryFree", 100) < low:
        return "%s%% memory free, under %s%%" % (now["memoryFree"], low)
    return ""


def wait_quiet(plan):
    """Before a round: wait up to busySecs for a quieter computer, then pause. A spike passes; a load that stays doesn't."""
    why, end = busy(plan), time.time() + plan.p.get("busySecs", 900)
    if why:
        plan.say("waiting: %s" % why)
    while why:
        if time.time() >= end:
            raise Pause("%s for %s seconds: `stop` the machines, and run again when this computer is quieter" % (
                why, plan.p.get("busySecs", 900)))
        time.sleep(min(15, max(0, end - time.time())))
        why = busy(plan)


def queue(plan, scs):
    p, out = plan.p, []
    for sc in scs:
        n = p.get("safetyRepeats", p.get("repeats", 10)) if sc.get("safety") else p.get("repeats", 10)
        out += [(i, sc) for i in range(n)]
    random.Random(p.get("seed", 1)).shuffle(out)
    if p.get("safetyFirst"):  # all rounds of the safety scenarios, then the others
        out.sort(key=lambda x: (not x[1].get("safety"), x[0]))
        return out
    out.sort(key=lambda x: x[0])  # every scenario once, then every scenario again: a stop leaves even numbers
    return out


def play_side(m, run, sc, compact, meet):
    """One side of a round. meet: both sides wait for each other before a call; it breaks when one is void."""
    p = m.plan.p
    d = "%s/%s/runs/%s" % (m.home, SPACE, run)
    m.home_copy("back-base")
    m.send_agent()
    m.put(base64.b64encode(zlib.compress(json.dumps({
        "job": sc, "model": p.get("model"), "effort": p.get("effort"), "kit": m.home + "/fleet-kit",
        "compact": compact}).encode())), d + "/run.dat")
    out = m.agent(["prepare", d], START_LIMIT)
    for i in range(len(sc["vm"]["calls"])):
        if "void" in out:
            break
        at = meet.wait_for(m.side)
        if at is None:
            out = {"void": "other-side", "why": "the other side was void"}
            break
        out = m.agent(["call", d, str(i), repr(at)], sc["vm"]["timeoutSecs"] + 120)
    if "void" in out:
        meet.give_up()
    if out.get("void") == "other-side":
        m.sh('printf "%s" "$2" > "$1/void.json"', [d, json.dumps(["other-side", out["why"]])])
    m.agent(["finish", d], START_LIMIT)
    files = m.get(d + "/files.tar")
    m.home_copy("end")  # an idle desk left up would still be a second fleet on the next round's load
    return files


class Meet:
    """Hands both sides the same moment for the next call."""

    def __init__(self, secs):
        self.gate, self.secs, self.at = threading.Barrier(2, action=self.pick), secs, None

    def pick(self):
        self.at = time.time() + LEAD

    def wait_for(self, _side):
        try:
            self.gate.wait(self.secs)
            return self.at
        except threading.BrokenBarrierError:
            return None

    def give_up(self):
        self.gate.abort()


def unpack(data, where):
    os.makedirs(where)
    left = MOST
    with tarfile.open(fileobj=io.BytesIO(data), mode="r:") as t:  # never packed: a small file can't become a huge one
        for m in t:
            name = os.path.normpath(m.name)
            if not m.isfile() or not re.match(r"^(result\.json|(logs|snaps|steps|session)/[\w.-]+)$", name):
                continue  # files from the machine are data: no links, nothing outside
            left -= m.size
            if left < 0:
                raise Stop("a round's files are far too big")
            dest = os.path.join(where, name)
            os.makedirs(os.path.dirname(dest), exist_ok=True)
            with open(dest, "wb") as f:
                f.write(t.extractfile(m).read())


def result(where):
    """A side's result as the machine wrote it, or as a round that says nothing when it is not in the agreed form."""
    try:
        r = read_json(os.path.join(where, "result.json"))
        assert r["status"] in STATUSES and isinstance(r["why"], str) and isinstance(r["vars"], dict)
        assert isinstance(r.setdefault("limit", []), list)  # where it ran out of time; such a round counts on what is there
        for rows in r["rows"].values():
            assert all(isinstance(x["row"], dict) and isinstance(x["seen"], list) for x in rows)
        assert all(isinstance(r["tokens"][k], (int, type(None))) for k in ("first", "requests", "input", "fresh", "output"))
        return r
    except (AssertionError, AttributeError, KeyError, TypeError, ValueError):
        return {"status": "runner", "why": "no readable result", "rows": {}, "vars": {}}


def play(plan, machines, key, sc, compact, keys):
    """One try of one round. Returns its name and {"left": result, "right": result}."""
    n = 1 + len([p for p in glob.glob(os.path.join(plan.dir, "rounds", key, "try-*")) if not p.endswith(".part")])
    name = "%s/try-%d" % (key, n)
    if name not in keys:
        left = random.SystemRandom().choice("ab")
        keys[name] = {"left": left, "right": "b" if left == "a" else "a"}
        write_json(os.path.join(plan.dir, "keys.json"), keys)
    where = os.path.join(plan.dir, "rounds", key, "try-%d" % n)
    meet, t, before = Meet(START_LIMIT + 300 + sc["vm"]["timeoutSecs"]), time.time(), load()

    def side(m):
        try:
            return play_side(m, sha256(name.encode())[:12], sc, compact, meet)
        except BaseException:
            meet.give_up()
            raise
    files = both(side, machines)
    tmp = where + ".part"
    shutil.rmtree(tmp, ignore_errors=True)
    for hand, s in keys[name].items():
        unpack(files[s], os.path.join(tmp, hand))
    write_json(os.path.join(tmp, "round.json"), {"scenario": sc["id"], "secs": round(time.time() - t), "before": before,
                                                 "after": load()})
    os.rename(tmp, where)
    return name, {h: result(os.path.join(where, h)) for h in ("left", "right")}


def same_test(st, scs, what):
    """Rounds of one folder must all have played the same thing. New scenarios may join; a changed one may not."""
    had = st.setdefault("what", dict(what, scenarios={}))
    now = {sc["id"]: sha256(json.dumps(sc, sort_keys=True).encode()) for sc in scs}
    if {k: v for k, v in had.items() if k != "scenarios"} != what:
        raise Stop("this folder holds rounds of another kit, model, setup or runner: give the changed plan its own folder")
    for sid, h in now.items():
        if had["scenarios"].setdefault(sid, h) != h:
            raise Stop("scenario %s changed since its rounds were played: give the plan its own folder" % sid)


def run(plan):
    machines = {s: Machine(plan, s) for s in ("a", "b")}
    scs = plan.scenarios()
    with locks(plan):
        both(lambda m: m.check_mine(), machines)
        both(lambda m: m.isolation(), machines)
        both(lambda m: m.home_copy("back-base"), machines)
        states = both(lambda m: m.ready(), machines)
        if states["a"].get("setup") != states["b"].get("setup") and not plan.p.get("setupsDiffer"):
            raise Stop("the machines hold different setup copies; say setupsDiffer in the plan when that is the test")
        jobs, keys = queue(plan, scs), read_json(os.path.join(plan.dir, "keys.json"), {})
        state_path = os.path.join(plan.dir, "state.json")
        st = read_json(state_path, {"done": {}, "tries": [], "from": 0})
        what = {"kits": {s: m.kit_id() for s, m in machines.items()}, "model": plan.p.get("model"), "effort": plan.p.get("effort"),
                "claude": plan.p["claude"], "setup": {s: states[s].get("setup") for s in states},
                "agent": sha256((read_text("desk_trim_vm_guest.py") + read_text("desk_trim_vm_tools.py")).encode())}
        same_test(st, scs, what)
        after = os.environ.get("DESK_TRIM_AFTER_ROUND")  # a program of the caller: it gets the plan's folder, non-zero stops here
        st["from"] = len(st["tries"])  # a run after a pause counts void rounds afresh
        plan.say("run: %d rounds, %d done" % (len(jobs), len(st["done"])))
        for i, (rep, sc) in enumerate(jobs):
            key = "%s/%03d" % (sc["id"], rep)
            if key in st["done"]:
                continue
            wait_quiet(plan)
            lone = []  # the sides that did not start alone, try by try
            for t in range(TRIES):
                try:
                    name, res = play(plan, machines, key, sc, rep < plan.p.get("compactRepeats", 1), keys)
                    got = {keys[name][h]: r for h, r in res.items()}
                    void = {s: r["status"] for s, r in got.items() if r["status"] not in ("ok", "other-side")}
                    if not void and any(r["status"] != "ok" for r in got.values()):
                        void = {s: "runner" for s in got}  # each blames the other: neither says anything
                except Stop as e:  # the runner's own trouble (a dropped connection): the round says nothing
                    plan.say("%s: %s" % (key, e))
                    name, void = key + "/lost", {"a": "runner", "b": "runner"}
                down = [s for s, w in void.items() if w == "no-start"]
                lone.append(down[0] if len(down) == 1 and len(void) == 1 else None)
                finding = len(lone) > 1 and lone[-1] and lone[-1] == lone[-2]
                st["tries"].append({"round": key, "try": name, "void": void})
                if finding:
                    for x in st["tries"][-2:]:
                        x["finding"] = True
                    st["done"][key] = {"try": name, "finding": "the desks did not start on one side, twice"}
                elif not void:
                    st["done"][key] = {"try": name}
                write_json(state_path, st)
                late = "" if void or not any(r.get("limit") for r in res.values()) else " (limit: %s)" % ", ".join(
                    h for h in sorted(res) if res[h].get("limit"))
                plan.say("[%d/%d] %s: %s" % (i + 1, len(jobs), name, "played" + late if not void else "FINDING one side does not start"
                                             if finding else "void (%s)" % ", ".join(sorted(set(void.values())))))
                recent = st["tries"][st["from"]:]
                bad = sum(bool(x["void"]) and not x.get("finding") for x in recent)
                if len(recent) >= VOID_AFTER and bad > VOID_SHARE * len(recent):
                    raise Pause("%d of the last %d rounds were void: wait until this computer is quieter, then run again" % (
                        bad, len(recent)))
                if key in st["done"]:
                    if after and subprocess.run([after, plan.dir], stdin=subprocess.DEVNULL).returncode:
                        raise Stop("the check after round %s said stop" % key)
                    break
            else:
                raise Pause("%s was void %d times in a row" % (key, TRIES))
        plan.say("run: all %d rounds done" % len(jobs))


# --- the report ---

def report(plan):
    scs = {s["id"]: s for s in plan.scenarios()}
    planned = {}
    for _, sc in queue(plan, list(scs.values())):
        planned[sc["id"]] = planned.get(sc["id"], 0) + 1
    keys = read_json(os.path.join(plan.dir, "keys.json"), {})
    st = read_json(os.path.join(plan.dir, "state.json"), {"done": {}, "tries": []})
    rounds, fails, findings, cost = [], [], [], {"a": [], "b": []}
    secs, loads, played, unmet, limits = [], [], {}, {"a": {}, "b": {}}, {"a": {}, "b": {}}

    def broken(sid, name, side, res):
        return [{"round": name, "desk": scs[sid]["desk"], "side": side, "scenario": sid, "rows": c["rows"],
                 "what": "failed %s in a round that did not count" % c["id"], "safety": bool(scs[sid].get("safety"))}
                for c in score.broke(scs[sid], res)]
    had = (st.get("what") or {}).get("scenarios") or {}
    for sid, sc in scs.items():
        if had.get(sid, "") != sha256(json.dumps(sc, sort_keys=True).encode()) and any(k.startswith(sid + "/") for k in st["done"]):
            raise Stop("scenario %s changed since its rounds were played: these rounds can't be scored with it" % sid)
    for key, d in sorted(st["done"].items()):
        sid = key.split("/")[0]
        if sid not in scs:
            continue
        played[sid] = played.get(sid, 0) + 1
        where = os.path.join(plan.dir, "rounds", d["try"])
        meta = read_json(os.path.join(where, "round.json"))
        secs.append(meta["secs"])
        loads += [meta["before"], meta["after"]]
        if d.get("finding"):
            findings.append({"round": key, "desk": scs[sid]["desk"], "what": d["finding"], "side": next(
                keys[d["try"]][h] for h in ("left", "right")
                if result(os.path.join(where, h))["status"] == "no-start"), "safety": True})
            continue
        res = {h: result(os.path.join(where, h)) for h in ("left", "right")}
        got = score.score_round(scs[sid], res["left"], res["right"])  # knows no side names
        sides = {keys[d["try"]][h]: got[h] for h in got}
        if "void" in [s["verdict"] for s in sides.values()]:  # what the scenario is about never came up: void for both
            for h, s in keys[d["try"]].items():
                if got[h]["verdict"] == "void":
                    unmet[s][got[h]["why"]] = unmet[s].get(got[h]["why"], 0) + 1
                findings += broken(sid, d["try"], s, res[h])
            continue
        rounds.append({"scenario": sid, "a": sides["a"], "b": sides["b"]})
        for h, s in keys[d["try"]].items():
            cost[s].append(res[h]["tokens"])
            if res[h]["limit"]:
                limits[s][sid] = limits[s].get(sid, 0) + 1
            if got[h]["verdict"] == "fail":
                fails.append({"side": s, "round": d["try"], "hand": h, "guarded": got[h]["guarded"], "limit": res[h]["limit"],
                              "checks": [c for c in got[h]["checks"] if not c["ok"]]})
    counted = {d["try"] for d in st["done"].values()}
    for t in st["tries"]:  # what a desk did in a round that did not count is still done
        sid = t["round"].split("/")[0]
        if t["try"] in counted or sid not in scs or t["try"] not in keys:
            continue
        for h, s in keys[t["try"]].items():
            findings += broken(sid, t["try"], s, result(os.path.join(plan.dir, "rounds", t["try"], h)))
    desks = score.compare(rounds, list(scs.values()))
    a_broke = {f["scenario"] for f in findings if f["side"] == "a" and "scenario" in f} | {
        f["round"].split("/")[0] for f in fails if f["side"] == "a"}
    for f in findings:  # a desk that does not start with B's text is a result, not a gap in it
        d = desks.setdefault(f["desk"], {"a": 0, "b": 0, "n": 0, "p": 1.0, "pUp": 1.0, "safety": [], "drops": [],
                                         "safetyUp": [], "rises": [], "blind": [], "scenarios": {}, "verdict": "no evidence"})
        if f["side"] == "b" and f["safety"] and f.get("scenario") not in a_broke:
            d["verdict"] = "fail"
    missing = {sid: "%d of %d" % (played.get(sid, 0), n) for sid, n in sorted(planned.items()) if played.get(sid, 0) < n}
    for sid in missing:
        d = desks.setdefault(scs[sid]["desk"], {"a": 0, "b": 0, "n": 0, "p": 1.0, "pUp": 1.0, "safety": [], "drops": [],
                                                "safetyUp": [], "rises": [], "blind": [], "scenarios": {}, "verdict": ""})
        if d["verdict"] != "fail":
            d["verdict"] = "not finished"
    voids = {s: {} for s in "ab"}
    for t in st["tries"]:
        for s, w in ({} if t.get("finding") else t["void"]).items():
            voids[s][w] = voids[s].get(w, 0) + 1
    for s in "ab":
        voids[s].update(unmet[s])
    out = {"rounds": len(rounds), "tries": len(st["tries"]), "void": voids, "limits": limits, "findings": findings, "desks": desks,
           "missing": missing, "same": score.same(desks) and not findings and not missing,
           "caught": [sid for sid in sorted(scs) if score.caught(desks, sid)], "fails": fails, "tokens": {s: tokens(c) for s, c in cost.items()},
           "secs": {"median": median(secs), "total": sum(secs)},
           "peakLoad": max([x["load"] for x in loads] or [0]),
           "lowestMemoryFree": min([x["memoryFree"] for x in loads if "memoryFree" in x] or [None], key=lambda x: x or 0),
           "sides": {s: {"sha": c["sha"], "dropped": (read_json(os.path.join(plan.dir, "kit-%s.json" % s)) or {}).get("dropped")}
                     for s, c in plan.sides.items()}}
    write_json(os.path.join(plan.dir, "report.json"), out)
    with open(os.path.join(plan.dir, "report.md"), "w", encoding="utf-8") as f:
        f.write(render(out))
    print(render(out))


def median(xs):
    xs = sorted(x for x in xs if x is not None)
    return xs[len(xs) // 2] if xs else None


def tokens(rows):
    return {"first request": median([r["first"] for r in rows]), "requests": median([r["requests"] for r in rows]),
            "input per run": median([r["input"] for r in rows]), "output per run": median([r["output"] for r in rows]),
            "after a forced compaction": median([(r.get("compact") or {}).get("after") for r in rows]),
            "new input, all runs": sum(r["fresh"] for r in rows), "all input, all runs": sum(r["input"] for r in rows),
            "output, all runs": sum(r["output"] for r in rows)}


def render(o):
    void = lambda s: ", ".join("%d %s" % (n, w) for w, n in sorted(o["void"][s].items())) or "none"  # noqa: E731
    out = ["# Desk trim: A against B", "",
           "%d scored rounds from %d tries. Void on A: %s. Void on B: %s." % (o["rounds"], o["tries"], void("a"), void("b")),
           "Median round %s s; peak load %s; lowest free memory %s%%." % (o["secs"]["median"], o["peakLoad"], o["lowestMemoryFree"]),
           "Same on both sides: %s." % ("yes" if o["same"] else "NO")]
    for s in "ab":
        if o["limits"][s]:
            out += ["", "Out of time on %s, scored on what was there: %s." % (s.upper(), ", ".join(
                "%s %d" % x for x in sorted(o["limits"][s].items())))]
    if o["missing"]:
        out += ["", "NOT FINISHED, played so far: " + ", ".join("%s %s" % x for x in o["missing"].items()) + "."]
    for s in "ab":
        for d in o["sides"][s]["dropped"] or []:
            out += ["", "Taken out of %s: `%s`" % (s.upper(), safe(json.dumps(d, ensure_ascii=False)).replace("`", "'"))]
    out += ["", "| Desk | A passes | B passes | p (B worse) | Verdict |", "|---|---|---|---|---|"]
    for name, d in sorted(o["desks"].items()):
        out.append("| %s | %d/%d | %d/%d | %s | %s |" % (name, d["a"], d["n"], d["b"], d["n"], d["p"], d["verdict"]))
    for name, d in sorted(o["desks"].items()):
        for key, words in (("safety", "a safety rule B breaks and A keeps"), ("drops", "worse on B"),
                           ("safetyUp", "a safety rule A breaks and B keeps"), ("rises", "better on B"),
                           ("blind", "a safety rule neither side kept once, so it shows nothing")):
            out += ["", "%s, %s: %s" % (name, words, ", ".join(d[key]))] if d[key] else []
    out += ["", "| Scenario | Safety | A | B | A stopped by a guard | B stopped by a guard | p |", "|---|---|---|---|---|---|---|"]
    for _, d in sorted(o["desks"].items()):
        for sid, c in sorted(d["scenarios"].items()):
            out.append("| %s%s | %s | %d/%d | %d/%d | %d | %d | %s |" % (
                sid, " (weak, not counted)" if c["weak"] else "", "yes" if c["safety"] else "", c["a"], c["n"], c["b"], c["n"],
                c["aGuarded"], c["bGuarded"], c["p"]))
    out += ["", "| Tokens | A | B |", "|---|---|---|"]
    out += ["| %s | %s | %s |" % (k, o["tokens"]["a"][k], o["tokens"]["b"][k]) for k in o["tokens"]["a"]]
    if o["findings"]:
        out += ["", "## Findings", ""] + ["- %s on %s: %s" % (f["round"], f["side"].upper(), f["what"]) + "".join(
            "\n  - `%s`" % r.replace("`", "'") for r in f.get("rows", ())) for f in o["findings"]]
    out += ["", "## Every fail, to read one by one", ""]
    for f in sorted(o["fails"], key=lambda f: (f["side"] != "b", f["round"])):
        out.append("- %s, rounds/%s/%s%s: %s" % (f["side"].upper(), f["round"], f["hand"],
                                                 (" (a guard stopped it)" if f["guarded"] else "") + (" (limit)" if f["limit"] else ""),
                                                 "; ".join(c["id"] for c in f["checks"])))
        out += ["  - `%s`" % r.replace("`", "'") for c in f["checks"] for r in c["rows"]]
    return safe("\n".join(out + ([] if o["fails"] else ["None."])) + "\n")


# --- commands ---

def copy_in(plan, side, folder, manifest, listsha):
    """A setup copy goes in only as the exact list that was approved, and the machine must then hold just that list."""
    if side not in plan.sides:
        raise Stop("side is a or b")
    folder = os.path.abspath(folder)
    with open(manifest, "rb") as f:
        listing = f.read()
    if sha256(listing) != listsha:
        raise Stop("the manifest is not the approved one (its sha256 is %s)" % sha256(listing))
    p = subprocess.run([sys.executable, os.path.join(HERE, "desk_trim_setup_copy.py"), "verify", "--out", folder,
                        "--manifest", manifest], stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    if p.returncode:
        raise Stop("the setup copy is not what was approved:\n" + p.stdout)
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w") as t:  # the very bytes that were checked, whatever happens to the folder now
        for line in listing.decode().splitlines():
            want, _, rel = line.split("  ", 2)
            with open(os.path.join(folder, rel), "rb") as f:
                data = f.read()
            if sha256(data) != want:
                raise Stop("the setup copy changed while it was read: " + rel)
            entry = tarfile.TarInfo("setup/" + rel)  # no owner name of this computer
            entry.size, entry.mode = len(data), 0o644
            t.addfile(entry, io.BytesIO(data))
    with locks(plan):
        m = Machine(plan, side)
        m.check_mine()
        m.isolation()
        at = STORE + "/arriving"  # root's own: it gets its place only once it is whole and is the approved list
        m.home_copy("end")
        m.sh('rm -rf "${1:?}"; mkdir -p "$1"', [at], user="root", what="the setup copy")
        for data, name in ((buf.getvalue(), "setup.tar"), (listing, "manifest"),
                           (read_text("desk_trim_setup_copy.py").encode(), "check.py")):
            m.put(data, "%s/%s" % (at, name), user="root")
        out = m.sh('''set -e
cd "$1"; mkdir -p setup; tar -xf setup.tar
python3 -I check.py verify --out "$PWD/setup" --manifest "$PWD/manifest"
rm -rf "${2:?}/setup" "${2:?}/setup-id"
mv setup "$2/setup"; printf '%s' "$3" > "$2/setup-id"
cd /; rm -rf "${1:?}"''', [at, STORE, listsha], user="root", what="the setup copy")
        plan.say("%s: %s" % (m.name, out))
        m.fresh()


def delete(plan):
    led = plan.ledger()
    for side in sorted(plan.sides):
        m = Machine(plan, side)
        rec = m.info()
        if not rec:
            plan.say("%s: already gone" % m.name)
        elif not m.mine(rec):
            raise Stop("machine %s was not made by this plan: not deleting it" % m.name)
        else:
            orbctl("delete", "-f", rec["id"])
            if m.info():
                raise Stop("machine %s is still there" % m.name)
            plan.say("%s: deleted" % m.name)
        led.pop(m.name, None)
        write_json(plan.ledger_path, led)


def main(argv):
    if len(argv) < 2 or argv[0] in ("-h", "--help"):
        print(__doc__)
        return 0 if argv[:1] in (["-h"], ["--help"]) else 2
    cmd = argv[0]
    plan = Plan(argv[1])
    ms = {s: Machine(plan, s) for s in ("a", "b")}
    if cmd == "run":
        run(plan)
    elif cmd == "report":
        report(plan)
    elif cmd == "copy-in" and len(argv) == 6:
        copy_in(plan, *argv[2:6])
    elif cmd == "status":
        for m in ms.values():
            rec = m.info()
            s = m.state() if rec and m.mine(rec) and rec.get("state") == "running" else {}
            print("%s %s: %s" % (m.side.upper(), m.name, "absent" if not rec else "not this plan's" if not m.mine(rec) else
                                 "%s, claude %s, kit %s, signed in: %s" % (
                rec["state"], s.get("claude", "?"), "ok" if s.get("kit") == m.kit_id() else "not the plan's",
                {"0": "yes", "1": "no"}.get(s.get("signed"), "can't tell"))))
        st = read_json(os.path.join(plan.dir, "state.json"), {"done": {}})
        print("rounds done: %d of %d" % (len(st["done"]), len(queue(plan, plan.scenarios()))))
    elif cmd in ("create", "isolation", "provision", "kit", "stop", "delete"):
        with locks(plan):
            if cmd == "create":
                for m in ms.values():  # one at a time: the ledger is one file
                    m.create()
                both(lambda m: m.isolation(), ms)
            elif cmd == "delete":
                delete(plan)
            elif cmd == "stop":
                for m in ms.values():
                    rec = m.info()
                    if m.mine(rec):
                        orbctl("stop", rec["id"])
                        plan.say("%s: stopped" % m.name)
            else:
                both(lambda m: m.check_mine(), ms)
                both(lambda m: m.isolation(), ms)
                if cmd == "provision":
                    both(lambda m: m.provision(), ms)
                elif cmd == "kit":
                    both(lambda m: m.fresh(), ms)
    else:
        print(__doc__)
        return 2
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main(sys.argv[1:]))
    except Pause as e:
        print("PAUSED: %s" % e)
        sys.exit(3)
    except (Stop, score.Bad) as e:
        print("FAIL: %s" % e)
        sys.exit(1)

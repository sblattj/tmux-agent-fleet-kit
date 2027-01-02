#!/usr/bin/env python3
"""Run the kit's full test suite: every test/test_*.sh (bash) and test/test_*.py (python3 -m unittest), in parallel.

    python3 test/run_all.py [-j N] [-t SECS] [-o DIR] [--serial] [--list] [--no-shard] [--part I/N] [--set FILE]
                            [--retry-failed] [NAME ...]

- -j N       files run at once (default: CPU count; never more than 8). On a shared Mac the run looks at the load
             again before each new test: load that other work makes takes it down to 4 at the least, and it goes back
             up when there is room. Its own tests and the release gate's Linux leg don't count as other work. A run of
             the whole suite first waits up to 10 minutes for a quiet Mac, then starts anyway (issue #611). While the
             box is short of memory (the limit fleet test-slot uses, issue #1232) one test runs at a time, whatever -j
             is and for named files too.
- -t SECS    per-file timeout (default 900; a file named in test/ci_caps.tsv gets the larger of -t and its own seconds,
             for a file that only waits out a slow box, #909). A file over it is stopped (TERM to its process group, then KILL) and
             counted as TIMEOUT. After every file, whatever is left of its group and every process whose argv or
             environment names its TMPDIR (scratch tmux servers and the CLIs in their panes) is stopped too.
- -o DIR     where each file's output goes (DIR/<file>.log) plus results.tsv (file, status, rc, seconds). Default: a
             new temp dir, printed at the start. part.json in it says what was discovered, assigned and run. Both are
             saved after every file, whole or not at all, so a run that is cut off, even by a kill, shows what passed
             and failed, what was running (UNFINISHED) and what never ran (NOT-RUN); part.json then says
             "finished": false and check_parts.py fails it (issue #611).
- NAME       run only these files (test_fleet.sh, test/test_fleet.sh or test_fleet all work).
- --part I/N run only part I of N: a fixed split of all files by the committed times (test/ci_times.tsv; on Linux test/ci_times_linux.tsv when present; never the local cache),
             the same on every machine for one commit. A file without a time there gets PART_DEFAULT_SECS and still
             runs. CI runs one part per job and test/check_parts.py checks that every file ran exactly once.
- --set FILE only the test files named in FILE (one per line, # comments allowed): discovery is restricted to them and
             a listed name that is not discovered is an error. --part then splits just that set.
- --serial   same as -j 1.
- --retry-failed  when 1 to RETRY_MAX (5) files failed or timed out, run each of them once more, whole (no shards),
             one at a time with nothing else running, after every other file is done (issue #941). A file that passes
             then is FLAKY: that status in results.tsv and part.json (plus part.json "flaky"), a `run_all: FLAKY` line
             naming both logs, and a line in DIR/flaky.txt; the run still passes. A file that fails again stays FAIL or
             TIMEOUT and fails the run; its first log stays <file>.log and the retry's is <file>.retry.log. More than
             RETRY_MAX failed files is a real break: no retry. A STOPPED file is never retried. The gate legs and the
             CI parts run with it; check_parts.py fails a system with more than RETRY_MAX flaky plus failed files
             across its parts.
- quiet files: the files named in test/ci_quiet.txt (one per line, # comments allowed) run first, one run (a file
             or one of its shards) at a time; every other file starts once they are done. They hold a timing
             assertion that a busy neighbour (dozens of child processes on a 3-CPU runner, or its own shards) can
             push over. --part counts a quiet file's seconds once per -j slot, since the other slots sit idle.
- --no-shard run each python file in one process (default: a python file whose last run took over 30 s is split
             into shards of whole test methods (about 15 s each, at most -j), each in its own process; the file passes only if every shard does).
             The tests are dealt to the shards by measured seconds (longest first, each to the shard with the least so far),
             using the committed per-test times (test/ci_test_times.tsv; on Linux test/ci_test_times_linux.tsv when present;
             one `<test id><TAB><secs>` per line). A test with no time there gets an even share of what is left of its file's
             time; with no file at all the tests are split evenly. On Python 3.12+ every python file runs with `--durations 0`
             and part.json records `tests` ({id: secs}), which check_parts.py --write-times turns into those files.

Each file gets its own TMPDIR (so every mktemp in it lands in a private dir) and its own short TMUX_TMPDIR under /tmp
(so a tmux that reaches no -L/-S finds an empty dir, never the fleet's default socket, issue #673) and runs with the calling fleet's
FLEET_* and TMUX* variables removed, so a run inside a fleet lane never touches the live fleet. Secret-shaped variables
(a TOKEN, SECRET, KEY, PASSWORD, PAT, AUTH or CREDENTIAL part, see secret_env_name) are removed too, unless named in
TAFK_TEST_KEEP_ENV, and the runner and every file run under umask 077 (issue #321). So are the per-user config
overrides in USER_CONFIG_VARS (CODEX_HOME, XDG_*_HOME, CLAUDE_CONFIG_DIR, KIRO_HOME, OPENCODE_CONFIG*): each beats HOME
in the kit's installers, so a test's own scratch HOME decides every config path (issue #613). Children never write
bytecode (PYTHONDONTWRITEBYTECODE); before the first file starts, the runner compiles lib/ and test/ into checked-hash
pycs in their __pycache__, so no child recompiles the kit and an edited source is never hidden (issue #678). The slowest files
from the last run start first (timings cached in ~/.cache/tafk-tests/timings.tsv), which keeps the tail short.
Ends with one line per failed or timed-out file and a PASS/FAIL summary; exits 1 if any file failed or timed out.

On SIGTERM, SIGINT or SIGHUP (one or a burst) no new file starts, every running file's process group gets TERM, then
KILL after 5 s, whatever still names a file's TMPDIR is reaped, results.tsv and the summary are written for what
finished (killed files show as STOPPED, files that never ran as NOT-RUN), and the runner exits 128+signal. A watchdog exits it after STOP_SECS (20 s)
whatever happens (issue #251).
"""
import argparse
import collections
import contextlib
import json
import math
import re
import os
import platform
import runpy
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
SHARD_SECS = 15  # target seconds per shard of a split python file
CACHE = os.path.join(os.environ.get("XDG_CACHE_HOME") or os.path.expanduser("~/.cache"), "tafk-tests", "timings.tsv")
CI_TIMES = os.path.join(HERE, "ci_times.tsv")  # committed seconds per file (macOS, and any system without its own file)
CI_TIMES_LINUX = os.path.join(HERE, "ci_times_linux.tsv")  # committed seconds per file on Linux, used there when present
CI_TEST_TIMES = os.path.join(HERE, "ci_test_times.tsv")  # committed seconds per test id (macOS, and any system without its own file)
CI_TEST_TIMES_LINUX = os.path.join(HERE, "ci_test_times_linux.tsv")  # the same on Linux, used there when present
PART_DEFAULT_SECS = 30.0  # a file with no committed time
CI_QUIET = os.path.join(HERE, "ci_quiet.txt")  # files that run first, before any other file starts
CI_CAPS = os.path.join(HERE, "ci_caps.tsv")  # files whose per-file timeout is longer than -t (#909)
RETRY_MAX = 5  # --retry-failed: at most this many failed files get their one retry (#941)


def ci_times_path(system=None):
    """The committed times file --part uses on this system: Linux its own file when it exists, else ci_times.tsv."""
    if (system or platform.system()) == "Linux" and os.path.exists(CI_TIMES_LINUX):
        return CI_TIMES_LINUX
    return CI_TIMES


def ci_test_times_path(system=None):
    """The committed per-test times file for this system, chosen like ci_times_path."""
    if (system or platform.system()) == "Linux" and os.path.exists(CI_TEST_TIMES_LINUX):
        return CI_TEST_TIMES_LINUX
    return CI_TEST_TIMES


def discover():
    names = sorted(n for n in os.listdir(HERE)
                   if n.startswith("test_") and (n.endswith(".sh") or n.endswith(".py")))
    return names


def load_set(path):
    """The test file names in a --set file: one per line, blank lines and # comments (whole line or trailing) ignored."""
    try:
        with open(path) as f:
            lines = f.read().splitlines()
    except OSError as e:
        sys.exit(f"run_all: cannot read --set file {path}: {e.strerror or e}")
    return sorted({x.split("#")[0].strip() for x in lines if x.split("#")[0].strip()})


def pick(names, wanted):
    if not wanted:
        return names
    out = []
    for w in wanted:
        b = os.path.basename(w)
        hits = [n for n in names if n == b or os.path.splitext(n)[0] == b]
        if not hits:
            sys.exit(f"run_all: no test file named {w}")
        out += [h for h in hits if h not in out]
    return out


def load_quiet(path=CI_QUIET):
    """-> set of file names in the quiet list (none if the file is missing)."""
    return set(load_set(path)) if os.path.exists(path) else set()


def load_caps(path=CI_CAPS):
    """-> {file name: seconds} from test/ci_caps.tsv (`<file><TAB><secs>`, # comments); none if it is missing."""
    caps = {}
    try:
        with open(path) as f:
            for line in f:
                p = line.split("#", 1)[0].strip().split("\t")
                if len(p) == 2 and p[0].strip():
                    caps[p[0].strip()] = float(p[1])
    except OSError:
        pass
    return caps


def file_cap(name, default, caps):
    """A file's timeout: the larger of -t and its own line in ci_caps.tsv, so a list never lowers -t (#909)."""
    return max(default, caps.get(name, 0.0))


def load_times(path=None):
    t = {}
    try:
        with open(path or CACHE) as f:
            for line in f:
                p = line.rstrip("\n").split("\t")
                if len(p) == 2:
                    t[p[0]] = float(p[1])
    except (OSError, ValueError):
        pass
    return t


def part_arg(text):
    m = re.fullmatch(r"([0-9]+)/([0-9]+)", text)
    if not m or not 1 <= int(m[1]) <= int(m[2]):
        raise argparse.ArgumentTypeError(f"{text!r} is not I/N with 1 <= I <= N")
    return int(m[1]), int(m[2])


def split_parts(names, n, times, quiet=(), slots=1):
    """-> n sorted lists holding every name once: longest file first, each to the part with the least time so far.
    A quiet file runs one run at a time with every other slot idle, so it costs its seconds times slots (the part's
    -j). Depends only on its arguments, so every machine with the same commit and -j gets the same parts (every
    part of one CI run has the same -j)."""
    def cost(x):
        return times.get(x, PART_DEFAULT_SECS) * (slots if x in quiet else 1)
    parts, load = [[] for _ in range(n)], [0.0] * n
    for name in sorted(names, key=lambda x: (-cost(x), x)):
        i = min(range(n), key=lambda k: (load[k], k))
        parts[i].append(name)
        load[i] += cost(name)
    return [sorted(p) for p in parts]


def commit_id():
    try:
        r = subprocess.run(["git", "rev-parse", "HEAD"], cwd=ROOT, capture_output=True, text=True, timeout=30)
    except (OSError, subprocess.TimeoutExpired):
        return ""
    return r.stdout.strip() if r.returncode == 0 else ""


def save_times(new):
    t = load_times()
    t.update(new)
    try:
        os.makedirs(os.path.dirname(CACHE), exist_ok=True)
        tmp = CACHE + f".{os.getpid()}"
        with open(tmp, "w") as f:
            for k in sorted(t):
                f.write(f"{k}\t{t[k]:.1f}\n")
        os.replace(tmp, CACHE)
    except OSError:
        pass


# issue #321: secret-shaped names. A name is secret if one of its _-separated parts is in SECRET_PARTS, or it holds
# one of SECRET_WORDS anywhere (GITHUBTOKEN, NPM_CONFIG_AUTHTOKEN). PATH, PWD, KEYCHAIN_X and AUTHOR_X stay. Keep this
# rule in step with test/scrub_secret_env.sh (test/test_run_all_env_secrets.py checks both on one list).
SECRET_PARTS = {"TOKEN", "TOKENS", "SECRET", "SECRETS", "KEY", "KEYS", "APIKEY", "PASSWORD", "PASSWD", "PAT", "AUTH",
                "CREDENTIAL", "CREDENTIALS"}
SECRET_WORDS = ("TOKEN", "SECRET", "PASSWORD", "PASSWD", "APIKEY", "CREDENTIAL")
# issue #613: per-user config locations the kit (installers, rules refresh, launcher) reads before HOME, e.g.
# install/rules.sh CODEX_HOME, XDG_CONFIG_HOME and KIRO_HOME. Passed through, a lane's CODEX_HOME sent a scratch-HOME
# test's refresh into the real ~/.codex. Same list as no_host_tick's non-FLEET_ drops, plus OpenCode's two config
# overrides; FLEET_* (FLEET_CONFIG_DIR, FLEET_CLAUDE_HOME, FLEET_AGY_HOME, FLEET_OC_CONFIG_DIR) go with the FLEET_ filter.
# test/scrub_secret_env.sh unsets the same names for a file run directly; test_env_isolation.py checks the two agree.
USER_CONFIG_VARS = ("CODEX_HOME", "XDG_CONFIG_HOME", "XDG_STATE_HOME", "XDG_DATA_HOME", "XDG_CACHE_HOME",
                    "CLAUDE_CONFIG_DIR", "KIRO_HOME", "OPENCODE_CONFIG", "OPENCODE_CONFIG_DIR")
# issue #974: git's repo-local variables (`git rev-parse --local-env-vars`). `git bisect run` and git hooks export
# GIT_DIR, so a test's fixture `git init` (cwd= only) would reinitialize the calling repo, as bare from a worktree.
GIT_REPO_VARS = ("GIT_ALTERNATE_OBJECT_DIRECTORIES", "GIT_CONFIG", "GIT_CONFIG_PARAMETERS", "GIT_CONFIG_COUNT",
                 "GIT_OBJECT_DIRECTORY", "GIT_DIR", "GIT_WORK_TREE", "GIT_IMPLICIT_WORK_TREE", "GIT_GRAFT_FILE",
                 "GIT_INDEX_FILE", "GIT_NO_REPLACE_OBJECTS", "GIT_REPLACE_REF_BASE", "GIT_PREFIX", "GIT_SHALLOW_FILE",
                 "GIT_COMMON_DIR")
KEEP_VAR = "TAFK_TEST_KEEP_ENV"  # comma or space list of secret-shaped names a run really needs (opt-in, empty)


def secret_env_name(name):
    u = name.upper()
    return any(w in u for w in SECRET_WORDS) or any(p in SECRET_PARTS for p in u.split("_"))


def clean_env():
    keep = set(os.environ.get(KEEP_VAR, "").replace(",", " ").split())
    env = {k: v for k, v in os.environ.items() if not k.startswith("FLEET_") and k not in ("TMUX", "TMUX_PANE") and k not in GIT_REPO_VARS
           and (k in keep or (not secret_env_name(k) and k not in USER_CONFIG_VARS))}
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    # issue #143: never read the box's own roles.toml (a test that wants one sets FLEET_ROLES_FILE)
    env["FLEET_ROLES_FILE"] = os.path.join(tempfile.gettempdir(), "tafk-tests-no-roles", "roles.toml")
    # issue #290: never scan the box's own Claude transcripts. `fleet tick` backfills the PR ledger from
    # FLEET_CLAUDE_PROJECTS, else ~/.claude/projects (it ignores FLEET_CLAUDE_HOME), so every test that ticked read the
    # real home, seconds per tick. A test that wants transcripts sets FLEET_CLAUDE_PROJECTS; this dir never exists.
    env["FLEET_CLAUDE_PROJECTS"] = os.path.join(tempfile.gettempdir(), "tafk-tests-no-claude-projects")
    # issue #505: on a 1.x kit `fleet tick` and `fleet desks up` start the timer jobs in a tmux session that outlives them.
    # test_schedule.py, which is about them, turns this off again.
    env["FLEET_SCHEDULE_SPAWN"] = "0"
    # issue #845: a tmux lane launch asks the human's shell (`$SHELL -l -i`) for the FLEET_LOGIN_ENV allowlist, which
    # would run the box's own interactive rc files in every test that launches a lane. off: the lane keeps its env.
    # test_login_env_drift.sh, which is about it, sets its own allowlist and a decoy HOME and shell.
    env["FLEET_LOGIN_ENV"] = "off"
    # issue #147: FLEET_COST_MODE (on|off) beats $FLEET_STATE/cost-mode.json; the FLEET_ filter above drops it, and
    # this pop keeps it dropped if that filter ever narrows. A test that wants the mode sets it or runs `cost-mode on`.
    env.pop("FLEET_COST_MODE", None)
    # issue #704: an opencode lane launch is refused when the compact plugin is missing, and no runner installs it, so
    # every test file gets the do-nothing stub. test_opencode_compact.sh, which is about the plugin, unsets it.
    env["FLEET_OC_COMPACT_PLUGIN_DIR"] = os.path.join(HERE, "stubs", "opencode-compact-plugin")
    # issue #704: a Claude launch reads the box's managed settings; a test that wants one sets these dirs itself
    env["FLEET_CLAUDE_MANAGED_DIRS"] = ""
    # issue #1021: the installers, `fleet update` and `fleet ui` fetch the ready Fleet UI page from the GitHub release;
    # no test does that. test_ui_ready_page.py, which is about it, names a file:// place of its own.
    env["FLEET_UI_PAGES"] = "off"
    # issue #1232: a test that takes slots of its own never waits for room on the real box. test_test_slot_box.py, which
    # is about that wait, makes up its readings.
    env["FLEET_TEST_BOX_CHECK"] = "off"
    return env


LIVE = set()  # (Popen, private TMPDIR, label, start time, log) of each running file, for the signal handler
LIVE_LOCK = threading.Lock()  # held by workers only around Popen + LIVE.add and LIVE.discard, never while waiting
STOPPING = False  # set by the first stop signal: no file starts after it, and later signals are no-ops (#251)
STOP_SECS = 20  # hard bound on the stop path: a watchdog thread os._exit()s the runner after this many seconds
STOP_SIGNALS = (signal.SIGTERM, signal.SIGINT, signal.SIGHUP)


# issue #678: every child runs with PYTHONDONTWRITEBYTECODE, and a fresh checkout has no __pycache__, so each python
# start compiled every lib module it imported (about 100 ms per `fleet` call). The runner writes the bytecode once,
# before any file starts; the children only read it. Checked-hash pycs are checked against the source's hash on every
# import, so a test that rewrites a source file (same size, same second) still runs the new source.
BYTECODE_DIRS = ("lib", "test")


def precompile(env, root=ROOT, dirs=BYTECODE_DIRS):
    """Compile root's python into checked-hash pycs with every interpreter a child may start; -> the ones it ran.
    Best effort: a read-only tree or a missing interpreter only costs the speed."""
    code = ("import compileall, py_compile, sys\n"
            "ok = all([compileall.compile_dir(d, quiet=2, workers=0,\n"
            "          invalidation_mode=py_compile.PycInvalidationMode.CHECKED_HASH) for d in sys.argv[1:]])\n"
            "sys.exit(0 if ok else 1)\n")
    ran, seen = [], set()
    for exe in (sys.executable, shutil.which("python3", path=env.get("PATH"))):
        real = exe and os.path.realpath(exe)
        if not real or real in seen:
            continue
        seen.add(real)
        paths = [os.path.join(root, d) for d in dirs if os.path.isdir(os.path.join(root, d))]
        try:
            subprocess.run([exe, "-c", code] + paths, env=dict(env, PYTHONDONTWRITEBYTECODE=""), cwd=root,
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=120)
            ran.append(exe)
        except (OSError, subprocess.SubprocessError):
            pass
    return ran


def group_alive(p):
    p.poll()  # reap the leader if it has exited, so a zombie leader alone does not count as a live group
    try:
        os.killpg(p.pid, 0)
        return True
    except (ProcessLookupError, PermissionError):
        return False


def stop_groups(procs):
    """TERM every group at once, KILL whatever is left after 5 s, wait up to 3 s more: about 8 s whatever -j is."""
    for sig, wait in ((signal.SIGTERM, 5), (signal.SIGKILL, 3)):
        left = [p for p in procs if group_alive(p)]
        if not left:
            return
        for p in left:
            try:
                os.killpg(p.pid, sig)
            except (ProcessLookupError, PermissionError):
                pass
        end = time.monotonic() + wait
        while time.monotonic() < end and any(group_alive(p) for p in left):
            time.sleep(0.05)


def pids_naming(tmps):
    """Pids of this user's processes whose argv or environment names one of these private TMPDIRs.

    A test's scratch tmux server and the CLIs it runs in its panes (fleet watch, live nudge, stub lanes) leave the
    file's process group, and often only their environment (TMPDIR=...) names the file's TMPDIR, so neither killpg
    nor an argv match reaches them (#251). Linux: /proc/PID/{cmdline,environ}. macOS: ps -E (env of own processes).
    """
    keys = [t.rstrip("/") for t in tmps if t and t.rstrip("/")]
    found = set()
    if not keys:
        return []
    # the TMPDIR path must end where a path component ends: `<tmp>`, `<tmp>/...`, never `<tmp>x` (a sibling's dir)
    pat = re.compile("(?:%s)(?=$|[/\\s\\x00'\":])" % "|".join(re.escape(k) for k in keys))
    bpat = re.compile(pat.pattern.encode())
    if os.path.isdir("/proc/self"):
        for d in os.listdir("/proc"):
            if not d.isdigit():
                continue
            for part in ("cmdline", "environ"):
                try:
                    with open(f"/proc/{d}/{part}", "rb") as f:
                        data = f.read()
                except OSError:
                    continue
                if bpat.search(data):
                    found.add(int(d))
                    break
    else:
        try:
            out = subprocess.run(["ps", "-axwwE", "-o", "pid=,command="], capture_output=True, timeout=30).stdout
        except (OSError, subprocess.TimeoutExpired):
            out = b""
        for line in out.decode(errors="replace").splitlines():
            pid, _, rest = line.strip().partition(" ")
            if pid.isdigit() and pat.search(rest):
                found.add(int(pid))
    found.discard(os.getpid())
    return sorted(found)


def reap_tmp(*tmps):
    """Stop whatever still names one of these private TMPDIRs (daemonized tmux servers, stub CLIs, lane wrappers):
    TERM, then KILL after up to 2 s, then wait up to 1 s more. Runs after every file, not only a timed-out one."""
    for sig, wait in ((signal.SIGTERM, 2), (signal.SIGKILL, 1)):
        pids = pids_naming(tmps)
        if not pids:
            return
        for pid in pids:
            try:
                os.kill(pid, sig)
            except (ProcessLookupError, PermissionError):
                pass
        end = time.monotonic() + wait
        while time.monotonic() < end and pids_naming(tmps):
            time.sleep(0.1)


def test_ids(name, env):
    """Every test id in a python test file, listed in a child process (the runner never imports a test module)."""
    mod = "test." + os.path.splitext(name)[0]
    code = ("import sys, unittest\n"
            "def walk(s):\n"
            "    for t in s:\n"
            "        yield from walk(t) if isinstance(t, unittest.TestSuite) else [t]\n"
            "for t in walk(unittest.defaultTestLoader.loadTestsFromName(sys.argv[1])): print(t.id())\n")
    try:
        r = subprocess.run([sys.executable, "-c", code, mod], cwd=ROOT, env=env, capture_output=True, text=True,
                           timeout=60)
    except (OSError, subprocess.TimeoutExpired):
        return []
    ids = r.stdout.split()
    return ids if r.returncode == 0 and all(i.startswith(mod + ".") for i in ids) else []


def deal(ids, t, test_times):
    """-> {id: secs}: known ones from test_times, the rest an even share of what is left
    of the file time t (or t/len(ids) when nothing is left or no id is known)."""
    known = {i: test_times[i] for i in ids if i in test_times}
    unknown = [i for i in ids if i not in known]
    even = t / len(ids)
    fill = (t - sum(known.values())) / len(unknown) if known and unknown else even
    if fill <= 0:
        fill = even
    return {i: known.get(i, fill) for i in ids}


def shards(ids, t, k, test_times):
    """-> k lists of ids and their summed seconds: longest id first (ties by id), each to the shard with the least so
    far (ties to the lowest index). Inside a shard the ids keep their listing order. Depends only on its arguments."""
    secs = deal(ids, t, test_times or {})
    pos = {i: n for n, i in enumerate(ids)}
    bins, load = [[] for _ in range(k)], [0.0] * k
    for i in sorted(ids, key=lambda x: (-secs[x], x)):
        j = min(range(k), key=lambda b: (load[b], b))
        bins[j].append(i)
        load[j] += secs[i]
    return [sorted(b, key=pos.get) for b in bins], load


def plan(names, times, jobs, shard, env, test_times=None):
    """-> units (name, shard label or None, test ids or None, estimated secs), slowest first."""
    units = []
    for n in names:
        t = times.get(n)
        k = math.ceil(t / SHARD_SECS) if (shard and t and n.endswith(".py") and t > 2 * SHARD_SECS) else 1
        ids = test_ids(n, env) if k > 1 else []
        k = min(k, len(ids), jobs)
        if k > 1:
            bins, load = shards(ids, t, k, test_times)
            for i in range(k):
                units.append((n, f"{i + 1}of{k}", bins[i], load[i]))
        else:
            units.append((n, None, None, t if t is not None else 1e9))
    return sorted(units, key=lambda u: -u[3])  # unknown first, then slowest first


DURATION_LINE = re.compile(r"^\s*([0-9]+(?:\.[0-9]+)?)s\s+.*\(([^()\s]+)\)\s*$")


def parse_durations(text):
    """-> {test id: secs} from the "Slowest test durations" block of a unittest log (3.12+ --durations); {} when there
    is none. The block ends at the first blank line; the "durations < 0.001s were hidden" line is not a row."""
    out, inside = {}, False
    for line in text.splitlines():
        if not inside:
            inside = line.strip() == "Slowest test durations"
        elif not line.strip():
            break
        else:
            m = DURATION_LINE.match(line)
            if m:
                out[m[2]] = float(m[1])
    return out


def run_one(unit, outdir, timeout, base_env, suffix=""):
    """suffix: a tag for the log name (".retry" for a --retry-failed run), so a retry never overwrites the first log"""
    name, part, ids = unit[:3]
    cmd = ["bash", os.path.join("test", name)] if name.endswith(".sh") else \
        [sys.executable, "-m", "unittest", "-v"] + (["--durations", "0"] if sys.version_info >= (3, 12) else []) + (ids or [os.path.join("test", name)])
    label = name + (f"#{part}" if part else "")
    log = os.path.join(outdir, name + (f".{part}" if part else "") + suffix + ".log")
    t0 = time.monotonic()
    # the STOPPING check, the spawn and LIVE.add happen under one LIVE_LOCK hold, so the signal handler's snapshot
    # (taken under the same lock, after STOPPING is set) holds every child that will ever start (#251)
    with LIVE_LOCK:
        if STOPPING:
            return None
        out = open(log, "wb")  # first: when this fails, no dir is left behind
        tmp = tempfile.mkdtemp(prefix=f"tafk-{os.path.splitext(name)[0]}.")
        # issue #673: a private TMUX_TMPDIR too, so a bare tmux in a test (a login shell's tmux ahead of the guard,
        # `env -u TMUX`, a tmux by full path) finds an empty dir, never the default socket the fleet may run on. Short
        # and under /tmp: a socket path over 104 bytes fails on macOS, and TMPDIR there is long. Its servers carry
        # TMPDIR too, so reap_tmp(tmp) reaches them; a test that wants another dir sets its own.
        ttmp = tempfile.mkdtemp(prefix="tafk-tm.", dir="/tmp")
        env = dict(base_env, TMPDIR=tmp + "/", TMUX_TMPDIR=ttmp)
        p = subprocess.Popen(cmd, cwd=ROOT, env=env, stdin=subprocess.DEVNULL, stdout=out, stderr=subprocess.STDOUT,
                             start_new_session=True)
        entry = (p, tmp, label, t0, log)
        LIVE.add(entry)
    with out:
        try:
            rc = p.wait(timeout)
            status = "PASS" if rc == 0 else ("STOPPED" if STOPPING else "FAIL")
        except subprocess.TimeoutExpired:
            stop_groups([p])  # the whole group, even members that outlive the leader or ignore TERM
            rc = p.returncode if p.returncode is not None else -9
            status = "TIMEOUT"
            out.write(f"\nrun_all: TIMEOUT after {timeout}s, process group stopped\n".encode())
    with LIVE_LOCK:
        LIVE.discard(entry)
    secs = time.monotonic() - t0
    if group_alive(p):  # a passing file can still leave members of its group behind
        stop_groups([p])
    reap_tmp(tmp, ttmp)
    shutil.rmtree(tmp, ignore_errors=True)
    shutil.rmtree(ttmp, ignore_errors=True)
    tests = {}
    if name.endswith(".py"):
        try:
            with open(log, errors="replace") as f:
                tests = parse_durations(f.read())
        except OSError:
            pass
    return label, status, rc, secs, log, tests


MAX_JOBS = 8  # never more files at once, whatever -j or the slot says (#611)
LOAD_FLOOR = 4  # the width CI and the gate's parts are timed at
QUIET_SECS = 600.0  # a whole-suite run waits at most this long for a quiet Mac, then starts anyway
LOAD_PER_TEST = 1.5  # load one running test makes: a gate with nothing beside its 8 tests read 7 to 20, median 13 (#611)
LEG_LOOK_SECS = 10.0  # how often the runner looks whether the gate's other leg still runs


def load_cap(jobs, cores, load):
    """Trim jobs to the cores the load leaves free, but never below LOAD_FLOOR: a busy Mac must not make hours of a
    run serial."""
    return min(jobs, max(LOAD_FLOOR, cores - math.ceil(load)))


def linux_leg_up(commit):
    """Is the release gate's Linux leg for this commit at work in its VM, so with an orb client right under its script?
    A leg that still waits for a suite lock makes no load, so it excuses none."""
    try:
        out = subprocess.run(["ps", "-axww", "-o", "pid=,ppid=,command="], capture_output=True, timeout=5).stdout
    except (OSError, subprocess.TimeoutExpired):
        return False
    legs, orbs = set(), set()  # pids of the leg's script, its subshells included; parents of the orb clients
    for line in out.decode(errors="replace").splitlines():
        w = line.split()
        if len(w) > 4 and w[2].endswith("bash") and w[3].endswith("release_gate_linux_leg.sh") and w[4] == commit:
            legs.add(w[0])
        elif len(w) > 2 and os.path.basename(w[2]) == "orb":
            orbs.add(w[1])
    return bool(legs & orbs)


class Width:
    """How many tests may run now (#611). Only load that someone else makes counts: the run's own tests, and the
    gate's other leg while it runs, are taken off the one-minute load average first. The load average trails what runs
    by about a minute, so what is taken off trails it the same way. Tests that mostly wait make less load than
    LOAD_PER_TEST and hide some of the other work, but not much: 8 at once needs load - 12 <= 10 on 18 cores, so 22 at
    the most. load, clock and leg_up are parameters for tests. short() says why memory is short, for a run of any width."""

    def __init__(self, ceiling, cores=None, load=None, clock=time.monotonic, leg_workers=0, leg_up=lambda: False,
                 short=lambda: ""):
        self.ceiling, self.cores, self.clock = ceiling, cores or os.cpu_count() or 1, clock
        self.load = load or (lambda: os.getloadavg()[0])
        self.leg_workers, self.leg_up = leg_workers, leg_up
        self.short, self.low = short, ""  # why memory is short now, "" when it is not (#1232)
        self.running, self.leg = 0, 0  # now: this run's tests, the other leg's workers
        self.mine, self.legs = 0.0, 0.0  # each averaged the way the load average is
        self.at, self.leg_at = clock(), None
        self.why, self.other = "no load reading", 0.0  # the numbers behind the last answer
        self.lock, self.looking = threading.Lock(), threading.Lock()

    def _step(self):
        now = self.clock()
        k = math.exp(-max(0.0, now - self.at) / 60)
        self.mine = self.mine * k + self.running * (1 - k)
        self.legs = self.legs * k + self.leg * (1 - k)
        self.at = now

    def begin(self):
        with self.lock:
            self._step()
            self.running += 1

    def end(self):
        with self.lock:
            self._step()
            self.running -= 1

    def _look_for_leg(self):
        if self.leg_workers and self.looking.acquire(blocking=False):
            try:
                if self.leg_at is None or self.clock() - self.leg_at >= LEG_LOOK_SECS:
                    up = self.leg_up()
                    with self.lock:
                        self._step()
                        self.leg = self.leg_workers if up else 0
                    self.leg_at = self.clock()
            finally:
                self.looking.release()

    def allowed(self):
        self._look_for_leg()
        self.low = self.short()
        if self.low:  # unlike load, memory that runs out takes the whole box down: one test at a time, never none
            self.why = self.low
            return 1
        try:
            load = self.load()
        except (AttributeError, OSError):
            return self.ceiling
        with self.lock:
            self._step()
            mine, leg = LOAD_PER_TEST * self.mine, LOAD_PER_TEST * self.legs
            other = self.other = max(0.0, load - mine - leg)
            self.why = (f"load {load:.1f}, own tests {mine:.1f}, " + (f"Linux leg {leg:.1f}, " if self.leg_workers else "")
                        + f"other work {other:.1f}")
            return load_cap(self.ceiling, self.cores, other)

    def quiet(self, room):
        """Room for the full width, or other work on at most a third of the cores: on a Mac with 8 or 10 cores even
        an idle load leaves less than the full width, so waiting for that would never end. Short memory is no reason to
        wait here: the run goes one by one then."""
        return bool(self.low) or room >= self.ceiling or self.other <= self.cores / 3


def wait_quiet(width, say, sleep=time.sleep, clock=time.monotonic):
    """Before the first test: wait until the Mac is quiet, at most QUIET_SECS."""
    t0, room = clock(), width.allowed()
    if width.quiet(room):
        return
    say(f"run_all: waiting for a quiet Mac before the first test, at most {QUIET_SECS / 60:g} min "
        f"({width.why}; room for {room} of {width.ceiling} at once)")
    while not width.quiet(room) and clock() - t0 < QUIET_SECS:
        sleep(0.25)
        room = width.allowed()
    say(f"run_all: {'quiet' if width.quiet(room) else 'still busy'} after {clock() - t0:.0f}s "
        f"({width.why}), starting with {room} at once")


def shares_the_machine():
    """A GitHub runner has no other run to share with, and its workflow chose -j. A standalone copy of this file in a
    test's fixture has no slots either."""
    return os.environ.get("GITHUB_ACTIONS") != "true" and os.path.isfile(os.path.join(ROOT, "bin", "fleet-test-slot"))


def memory_rule():
    """#1232: the slot tool's look at free memory, or None when it is turned off (a release gate's own legs)."""
    if os.environ.get("FLEET_TEST_BOX_CHECK", "").strip().lower() == "off":
        return None
    return runpy.run_path(os.path.join(ROOT, "bin", "fleet-test-slot")).get("memory_short")


def load_width(ceiling, commit=""):
    """-> the Width for this run, or None when it keeps its width: see shares_the_machine, or there is nothing to trim.
    The load trims nothing at the floor or under it; short memory does."""
    if ceiling <= 1 or not shares_the_machine():
        return None
    short = memory_rule()
    if ceiling <= LOAD_FLOOR and not short:
        return None
    leg = os.environ.get("FLEET_TEST_SLOT_OTHER_LEG", "")
    return Width(ceiling, leg_workers=int(leg) if leg.isdigit() else 0, leg_up=lambda: linux_leg_up(commit),
                 short=short or (lambda: ""))


def admit_parallel(jobs):
    """#867: share the gate's pool across worktrees, including named and --set runs. -> the most files at once."""
    jobs = min(jobs, MAX_JOBS)
    if not shares_the_machine():
        return jobs
    slot = os.path.join(ROOT, "bin", "fleet-test-slot")
    api = runpy.run_path(slot)
    _, record = api["inherited_slot"](api["state_dir"](), api["default_holder"]())
    if os.environ.get("CI") == "true":  # a CI machine, the release gate's Linux one included, has nobody to wait for
        os.environ.setdefault("FLEET_TEST_BOX_CHECK", "off")
    wrapper = os.environ.pop("FLEET_RUN_ALL_WRAPPER", "")
    if record is None:
        if wrapper == str(os.getppid()):
            sys.exit("run_all: could not verify the slot just acquired")
        # Keep the slot owner outside the runner so even the signal path's
        # os._exit releases admission. The load is looked at only after the wait.
        os.environ["FLEET_RUN_ALL_WRAPPER"] = str(os.getpid())
        os.execv(sys.executable, [sys.executable, slot, "run", "--note", "parallel run_all", "--",
                                  sys.executable, os.path.abspath(__file__), *sys.argv[1:]])
    if str(record.get("holder")).startswith("release-gate:") or os.environ.get("FLEET_TEST_SLOT_OTHER_LEG"):
        os.environ.setdefault("FLEET_TEST_BOX_CHECK", "off")  # a gate older than the check runs this file and doesn't say so
    jobs = min(jobs, record["jobs"])
    share = os.environ.get("FLEET_TEST_SLOT_JOBS", "")
    if share.isdigit() and int(share) > 0:
        jobs = min(jobs, int(share))
    return jobs


def main():
    ap = argparse.ArgumentParser(description="Run the kit's test files in parallel.")
    ap.add_argument("-j", type=int, default=min(os.cpu_count() or 4, MAX_JOBS))
    ap.add_argument("-t", type=float, default=900)
    ap.add_argument("-o")
    ap.add_argument("--serial", action="store_true")
    ap.add_argument("--list", action="store_true")
    ap.add_argument("--no-shard", action="store_true")
    ap.add_argument("--part", type=part_arg, metavar="I/N")
    ap.add_argument("--set", metavar="FILE")
    ap.add_argument("--retry-failed", action="store_true")
    ap.add_argument("names", nargs="*")
    a = ap.parse_args()
    if a.part and a.names:
        ap.error("--part splits the whole suite, so it takes no NAME")
    os.umask(0o077)  # issue #321: every log, results.tsv and file a test writes is private to this user
    found = discover()
    if a.set:
        want = load_set(a.set)
        gone = [n for n in want if n not in found]
        if gone:
            sys.exit(f"run_all: --set names no discovered test file: {', '.join(gone)}")
        found = want
    part, parts = a.part or (1, 1)
    committed = load_times(ci_times_path())
    jobs = 1 if a.serial else max(1, min(a.j, MAX_JOBS))
    quiet = load_quiet()
    caps = load_caps()
    names = split_parts(found, parts, committed, quiet, jobs)[part - 1] if a.part else pick(found, a.names)
    if a.list:
        print("\n".join(names))
        return 0
    # Partition with the requested width so a slot's share cannot move files
    # between parts or change the membership reported by --list.
    width = None
    if __name__ == "__main__" and jobs > 1:
        jobs = admit_parallel(jobs)
        width = load_width(jobs, commit_id())
    outdir = a.o or tempfile.mkdtemp(prefix="tafk-tests.")
    os.makedirs(outdir, exist_ok=True)
    for old in ("results.tsv", "part.json", "flaky.txt"):  # an earlier run's, in a DIR used again
        with contextlib.suppress(FileNotFoundError):
            os.unlink(os.path.join(outdir, old))
    commit = commit_id()
    test_times = load_times(ci_test_times_path())
    times = dict(committed, **load_times())  # this machine's own last run wins; a fresh one still starts slowest first
    env = clean_env()
    precompile(env)
    units = plan(names, times, jobs, not a.no_shard, env, test_times)
    phases = [[u for u in units if u[0] in quiet], [u for u in units if u[0] not in quiet]]
    queue = []  # the phase running now; the workers pop from it
    started = [0]  # units the workers have taken; on a signal, len(units) minus this is "not started"
    split = len(units) - len(names)
    print("run_all: " + (f"part {part} of {parts}, " if a.part else "") + f"{len(names)} files" + (f" ({len(units)} runs, slow python files split by test)" if split else "")
          + (f", {len(phases[0])} quiet run(s) first" if phases[0] else "")
          + f", -j {jobs}, timeout {a.t:g}s, logs in {outdir}", flush=True)

    lock = threading.Lock()
    results, retries = [], {}
    taken = set()  # files a worker has started
    t0 = time.monotonic()

    save_lock = threading.Lock()

    def judge(rows, retries):
        """-> ({file: {status, rc, secs}} for every file with a row, [files that failed and passed their retry]).
        A split file is the sum of its shards, and it fails, times out or stops if any shard did. One with a shard
        that has no row, and no bad one, is UNFINISHED."""
        files, runs = {}, collections.Counter(u[0] for u in units)
        for label, s, rc, secs, log, tests in rows:
            n = label.split("#")[0]
            f = files.setdefault(n, {"status": "PASS", "rc": 0, "secs": 0.0})
            runs[n] -= 1
            f["secs"] += secs
            if s != "PASS" and f["status"] not in ("TIMEOUT", "STOPPED"):
                f["status"], f["rc"] = s, rc
        for n, f in files.items():
            if runs[n] > 0 and f["status"] == "PASS":
                f["status"], f["rc"] = "UNFINISHED", "-"
        flaky = []
        for n, r in sorted(retries.items()):
            if r[1] == "PASS" and files[n]["status"] in ("FAIL", "TIMEOUT"):
                files[n]["status"], files[n]["rc"] = "FLAKY", 0
                flaky.append(n)
        return files, flaky

    def write_whole(name, text):
        """Replace DIR/name in one step: a reader, or a kill at any moment, finds the old file or the new one."""
        fd, tmp = tempfile.mkstemp(prefix=f".{name}.tmp", dir=outdir)
        try:
            with os.fdopen(fd, "w") as f:
                f.write(text)
            os.replace(tmp, os.path.join(outdir, name))
        except OSError:
            with contextlib.suppress(OSError):
                os.unlink(tmp)
            raise

    def save(rows, retries, finished):
        """Write results.tsv and part.json. It always lists the files that were running and those that never ran.
        finished=False (after every file, and in a stopped run), or any such file: the record isn't a finished run's,
        and check_parts.py never counts it as passed (#611). -> (files with a result, flaky ones, files without)."""
        files, flaky = judge(rows, retries)
        ended = {n: f for n, f in files.items() if f["status"] != "UNFINISHED"}
        begun = [n for n in names if n not in ended and (n in files or n in taken)]
        never = [n for n in names if n not in ended and n not in begun]
        out = {n: (f["status"], f["rc"], f["secs"]) for n, f in ended.items()}
        out.update({n: ("UNFINISHED", "-", files.get(n, {"secs": 0.0})["secs"]) for n in begun})
        out.update({n: ("NOT-RUN", "-", 0.0) for n in never})
        write_whole("results.tsv", "".join(f"{n}\t{s}\t{rc}\t{secs:.1f}\n" for n, (s, rc, secs) in sorted(out.items())))
        write_whole("part.json", json.dumps({
            "system": platform.system(), "part": part, "parts": parts, "commit": commit,
            "finished": finished and not (begun or never), "unfinished": sorted(begun), "not_run": sorted(never),
            "discovered": found, "assigned": names,
            "units": [{"file": label.split("#")[0], "shard": label.split("#")[1] if "#" in label else None,
                       "status": s, "secs": round(secs, 1)} for label, s, rc, secs, log, tests in sorted(rows)],
            "tests": {i: round(x, 2) for r in sorted(rows) for i, x in sorted(r[5].items())},
            "results": [{"file": n, "status": ended[n]["status"], "secs": round(ended[n]["secs"], 1)} for n in sorted(ended)],
            "flaky": flaky,
            "retries": [{"file": n, "status": r[1], "secs": round(r[3], 1)} for n, r in sorted(retries.items())]},
            indent=1 if finished else None))
        return ended, flaky, begun + never

    def save_so_far():
        """After every start and end of a file, from its worker. Never over a stopped run's own, last save."""
        with save_lock:
            if not STOPPING:
                with lock:
                    rows, again = list(results), dict(retries)
                try:
                    save(rows, again, False)
                except OSError as e:  # a full disk must not end a worker; the last save says it again, loudly
                    print(f"run_all: could not save the results so far: {e}", flush=True)

    def report(rows, stopped_by=None, not_started=0, retries=None):
        """Write results.tsv and print the failures and the verdict line; -> exit code. retries: {file: row} of the
        --retry-failed runs; a file whose retry passed is FLAKY, one whose retry did not keeps its first status."""
        wall = time.monotonic() - t0
        retries = retries or {}
        got = save_lock.acquire(timeout=3)  # bounded: a signal can land while this thread holds it (#251)
        try:
            files, flaky, missing = save(rows, retries, stopped_by is None)
        finally:
            if got:
                save_lock.release()
        if stopped_by is None:
            # first-pass seconds only, and none of a file that failed or timed out: a failure's time is no estimate
            save_times({n: f["secs"] for n, f in files.items() if f["status"] == "PASS"})
        if flaky:
            write_whole("flaky.txt", "".join(n + "\n" for n in flaky))
        print("")
        for label, s, rc, secs, log, tests in sorted(rows):
            if s != "PASS" and files.get(label.split("#")[0], {}).get("status") != "FLAKY":
                print(f"{s} {label} (rc={rc}, {secs:.1f}s): {log}")
        for n, r in sorted(retries.items()):
            if n not in flaky:
                print(f"{r[1]} {n} again on its retry (rc={r[2]}, {r[3]:.1f}s): {r[4]}")
        firsts = {}
        for label, s, rc, secs, log, tests in sorted(rows):
            if s != "PASS":
                firsts.setdefault(label.split("#")[0], []).append(f"{s} {log}")
        for n in flaky:
            print(f"run_all: FLAKY {n} (failed, then passed alone on its retry): first " + ", ".join(firsts.get(n, []))
                  + f"; retry {retries[n][4]}")
        nfail = sum(f["status"] == "FAIL" for f in files.values())
        nto = sum(f["status"] == "TIMEOUT" for f in files.values())
        nstop = sum(f["status"] == "STOPPED" for f in files.values())
        if stopped_by is not None:
            verdict = f"STOPPED by signal {stopped_by}:"
        else:
            verdict = "PASS" if not (nfail or nto or missing) else "FAIL"
            for n in missing:  # a worker that died, say on a full disk, takes its file with it
                print(f"NO RESULT {n}: it never ran, or its worker died")
        print(f"run_all: {verdict} {len(files) - nfail - nto - nstop}/{len(files)} files passed, {nfail} failed, "
              f"{nto} timed out" + (f", {len(flaky)} flaky" if flaky else "")
              + (f", {len(missing)} without a result" if missing and stopped_by is None else "")
              + (f", {nstop} stopped, {not_started} not started" if stopped_by is not None else "")
              + f", wall {wall:.1f}s, results {os.path.join(outdir, 'results.tsv')}", flush=True)
        if stopped_by is not None:
            return 128 + stopped_by
        return 0 if verdict == "PASS" else 1

    def on_signal(sig, _frame):
        # Python runs this on the main thread between bytecodes, so a second signal can land inside a running
        # handler and run a nested one on the same thread. The flag makes every nested or later call a no-op, and
        # the handler never blocks without a bound: a nested handler waiting on a lock its outer frame held was
        # the #251 hang.
        global STOPPING
        if STOPPING:
            return
        STOPPING = True
        code = 128 + sig
        try:
            for s in STOP_SIGNALS:
                signal.signal(s, signal.SIG_IGN)
            threading.Thread(target=lambda: (time.sleep(STOP_SECS), os._exit(code)), daemon=True).start()
            # workers hold LIVE_LOCK only around a spawn; once we hold it with STOPPING set, no child can start
            got = LIVE_LOCK.acquire(timeout=5)
            try:
                running = list(LIVE)
            finally:
                if got:
                    LIVE_LOCK.release()
            stop_groups([e[0] for e in running])
            reap_tmp(*[e[1] for e in running])
            end = time.monotonic() + 2
            for th in threads:  # the stopped files' workers record their STOPPED rows and exit
                th.join(max(0.0, end - time.monotonic()))
            print(f"run_all: stopped by signal {sig}, {len(running)} running file(s) stopped", flush=True)
            # a stopped file's worker may still be busy (removing its TMPDIR); its row is written here, not awaited
            rows = list(results)
            done = {r[0] for r in rows}
            now = time.monotonic()
            rows += [(label, "STOPPED", p.returncode if p.returncode is not None else -sig, now - started, log, {})
                     for p, _, label, started, log in running if label not in done]
            code = report(rows, stopped_by=sig, not_started=len(units) - started[0], retries=dict(retries))
        except BaseException as e:  # never let a failed summary skip the exit
            try:
                os.write(2, f"run_all: stop path failed: {e!r}\n".encode())
            except OSError:
                pass
        finally:
            os._exit(code)

    threads = []

    said = [jobs]  # the width last printed

    def worker():
        while True:
            room = width.allowed() if width else jobs  # looked at again before each new test
            why = width.why if width else ""
            with lock:
                if STOPPING or not queue:
                    return
                n = None
                if not width or width.running < room:
                    n = queue.pop(0)
                    started[0] += 1
                    taken.add(n[0])
                    if width:
                        width.begin()
                        if room != said[0]:
                            said[0] = room
                            print(f"run_all: {room} at once now ({why})", flush=True)
            if n is None:
                time.sleep(0.25)  # short, so a stop never waits for it
                continue
            save_so_far()
            try:
                r = run_one(n, outdir, file_cap(n[0], a.t, caps), env)
            finally:
                if width:
                    width.end()
            if r is None:
                return
            with lock:
                results.append(r)
                print(f"{r[1]:7} {r[0]} ({r[3]:.1f}s)", flush=True)
            save_so_far()

    for s in STOP_SIGNALS:
        signal.signal(s, on_signal)

    save_so_far()  # every file as NOT-RUN: a kill during the wait below leaves a record too
    if width and not (a.part or a.set or a.names):  # a few named files never wait
        wait_quiet(width, lambda x: print(x, flush=True))
    for ph in phases:  # each phase ends (its workers joined) before the next one starts
        with lock:
            queue[:] = ph
        batch = []
        for _ in range(min(1 if ph is phases[0] else jobs, len(ph))):  # quiet runs go one at a time
            th = threading.Thread(target=worker, daemon=True)
            th.start()
            threads.append(th)  # only a started thread, so on_signal never joins one that never ran
            batch.append(th)
        for th in batch:
            while th.is_alive():  # #961: an untimed join parks the main thread in C, and a stop signal the kernel gave
                th.join(0.25)  # a worker thread then only marks the handler pending; a timed one wakes to run it
    if a.retry_failed and not STOPPING:
        failed = sorted({r[0].split("#")[0] for r in results if r[1] in ("FAIL", "TIMEOUT")}
                        - {r[0].split("#")[0] for r in results if r[1] == "STOPPED"})
        if len(failed) > RETRY_MAX:
            print(f"run_all: {len(failed)} files failed, more than {RETRY_MAX}: no retry", flush=True)
        elif failed:
            print(f"run_all: retrying {len(failed)} failed file(s) once each, one at a time: {' '.join(failed)}", flush=True)

            def retrier():  # one thread, so the retries run alone; it is in threads, so on_signal joins it
                for n in failed:
                    if STOPPING:
                        return
                    r = run_one((n, None, None, times.get(n, 0.0)), outdir, file_cap(n, a.t, caps), env, ".retry")
                    if r is None:
                        return
                    with lock:
                        retries[n] = r
                        print(f"{r[1]:7} {n} (retry, {r[3]:.1f}s)", flush=True)
                    save_so_far()

            th = threading.Thread(target=retrier, daemon=True)
            th.start()
            threads.append(th)
            while th.is_alive():  # timed, as above (#961)
                th.join(0.25)
    return report(results, retries=retries)


if __name__ == "__main__":
    sys.exit(main())

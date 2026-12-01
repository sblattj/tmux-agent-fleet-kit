#!/usr/bin/env python3
"""Run the kit's full test suite: every test/test_*.sh (bash) and test/test_*.py (python3 -m unittest), in parallel.

    python3 test/run_all.py [-j N] [-t SECS] [-o DIR] [--serial] [--list] [--no-shard] [NAME ...]

- -j N       files run at once (default: CPU count, at most 16).
- -t SECS    per-file timeout (default 900). A file over it is stopped (TERM to its process group, then KILL) and
             counted as TIMEOUT.
- -o DIR     where each file's output goes (DIR/<file>.log) plus results.tsv (file, status, rc, seconds). Default: a
             new temp dir, printed at the start.
- NAME       run only these files (test_fleet.sh, test/test_fleet.sh or test_fleet all work).
- --serial   same as -j 1.
- --no-shard run each python file in one process (default: a python file whose last run took over 30 s is split
             into shards of whole test methods (about 15 s each, at most -j), each in its own process; the file passes only if every shard does).

Each file gets its own TMPDIR (so every mktemp in it lands in a private dir) and runs with the calling fleet's
FLEET_* and TMUX* variables removed, so a run inside a fleet lane never touches the live fleet. The slowest files
from the last run start first (timings cached in ~/.cache/tafk-tests/timings.tsv), which keeps the tail short.
Ends with one line per failed or timed-out file and a PASS/FAIL summary; exits 1 if any file failed or timed out.
"""
import argparse
import math
import os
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


def discover():
    names = sorted(n for n in os.listdir(HERE)
                   if n.startswith("test_") and (n.endswith(".sh") or n.endswith(".py")))
    return names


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


def load_times():
    t = {}
    try:
        with open(CACHE) as f:
            for line in f:
                p = line.rstrip("\n").split("\t")
                if len(p) == 2:
                    t[p[0]] = float(p[1])
    except (OSError, ValueError):
        pass
    return t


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


def clean_env():
    env = {k: v for k, v in os.environ.items() if not k.startswith("FLEET_") and k not in ("TMUX", "TMUX_PANE")}
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    # issue #143: never read the box's own roles.toml (a test that wants one sets FLEET_ROLES_FILE)
    env["FLEET_ROLES_FILE"] = os.path.join(tempfile.gettempdir(), "tafk-tests-no-roles", "roles.toml")
    # issue #147: FLEET_COST_MODE (on|off) beats $FLEET_STATE/cost-mode.json; the FLEET_ filter above drops it, and
    # this pop keeps it dropped if that filter ever narrows. A test that wants the mode sets it or runs `cost-mode on`.
    env.pop("FLEET_COST_MODE", None)
    return env


def stop_group(p):
    for sig, wait in ((signal.SIGTERM, 5), (signal.SIGKILL, 5)):
        try:
            os.killpg(p.pid, sig)
        except (ProcessLookupError, PermissionError):
            return
        try:
            p.wait(wait)
            return
        except subprocess.TimeoutExpired:
            pass


LIVE = set()  # (Popen, private TMPDIR) of each running file, for the signal handler
LIVE_LOCK = threading.Lock()


def reap_tmp(tmp):
    """Stop whatever still names this file's private TMPDIR (daemonized tmux servers, stub CLIs, lane wrappers)."""
    for sig in (signal.SIGTERM, signal.SIGKILL):
        try:
            out = subprocess.run(["pgrep", "-f", "--", tmp], capture_output=True, text=True).stdout.split()
        except OSError:
            return
        pids = [int(x) for x in out if x.isdigit() and int(x) != os.getpid()]
        if not pids:
            return
        for pid in pids:
            try:
                os.kill(pid, sig)
            except (ProcessLookupError, PermissionError):
                pass
        time.sleep(1)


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


def plan(names, times, jobs, shard, env):
    """-> units (name, shard label or None, test ids or None, estimated secs), slowest first."""
    units = []
    for n in names:
        t = times.get(n)
        k = math.ceil(t / SHARD_SECS) if (shard and t and n.endswith(".py") and t > 2 * SHARD_SECS) else 1
        ids = test_ids(n, env) if k > 1 else []
        k = min(k, len(ids), jobs)
        if k > 1:
            for i in range(k):
                units.append((n, f"{i + 1}of{k}", ids[i::k], t / k))
        else:
            units.append((n, None, None, t if t is not None else 1e9))
    return sorted(units, key=lambda u: -u[3])  # unknown first, then slowest first


def run_one(unit, outdir, timeout, base_env):
    name, part, ids = unit[:3]
    cmd = ["bash", os.path.join("test", name)] if name.endswith(".sh") else \
        [sys.executable, "-m", "unittest", "-v"] + (ids or [os.path.join("test", name)])
    label = name + (f"#{part}" if part else "")
    tmp = tempfile.mkdtemp(prefix=f"tafk-{os.path.splitext(name)[0]}.")
    env = dict(base_env, TMPDIR=tmp + "/")
    log = os.path.join(outdir, name + (f".{part}" if part else "") + ".log")
    t0 = time.monotonic()
    with open(log, "wb") as out:
        p = subprocess.Popen(cmd, cwd=ROOT, env=env, stdin=subprocess.DEVNULL, stdout=out, stderr=subprocess.STDOUT,
                             start_new_session=True)
        with LIVE_LOCK:
            LIVE.add((p, tmp))
        try:
            rc = p.wait(timeout)
            status = "PASS" if rc == 0 else "FAIL"
        except subprocess.TimeoutExpired:
            stop_group(p)
            rc = p.returncode if p.returncode is not None else -9
            status = "TIMEOUT"
            out.write(f"\nrun_all: TIMEOUT after {timeout}s, process group stopped\n".encode())
    with LIVE_LOCK:
        LIVE.discard((p, tmp))
    secs = time.monotonic() - t0
    if status == "TIMEOUT":
        reap_tmp(tmp)
    shutil.rmtree(tmp, ignore_errors=True)
    return label, status, rc, secs, log


def main():
    ap = argparse.ArgumentParser(description="Run the kit's test files in parallel.")
    ap.add_argument("-j", type=int, default=min(os.cpu_count() or 4, 16))
    ap.add_argument("-t", type=float, default=900)
    ap.add_argument("-o")
    ap.add_argument("--serial", action="store_true")
    ap.add_argument("--list", action="store_true")
    ap.add_argument("--no-shard", action="store_true")
    ap.add_argument("names", nargs="*")
    a = ap.parse_args()
    names = pick(discover(), a.names)
    if a.list:
        print("\n".join(names))
        return 0
    jobs = 1 if a.serial else max(1, a.j)
    outdir = a.o or tempfile.mkdtemp(prefix="tafk-tests.")
    os.makedirs(outdir, exist_ok=True)
    times = load_times()
    env = clean_env()
    queue = plan(names, times, jobs, not a.no_shard, env)
    split = len(queue) - len(names)
    print(f"run_all: {len(names)} files" + (f" ({len(queue)} runs, slow python files split by test)" if split else "")
          + f", -j {jobs}, timeout {a.t:g}s, logs in {outdir}", flush=True)

    def on_signal(sig, _frame):
        with LIVE_LOCK:
            running = list(LIVE)
        for p, tmp in running:
            stop_group(p)
            reap_tmp(tmp)
        print(f"run_all: stopped by signal {sig}, {len(running)} running file(s) stopped", flush=True)
        os._exit(128 + sig)

    signal.signal(signal.SIGTERM, on_signal)
    signal.signal(signal.SIGINT, on_signal)
    signal.signal(signal.SIGHUP, on_signal)

    lock = threading.Lock()
    results = []
    t0 = time.monotonic()

    def worker():
        while True:
            with lock:
                if not queue:
                    return
                n = queue.pop(0)
            r = run_one(n, outdir, a.t, env)
            with lock:
                results.append(r)
                print(f"{r[1]:7} {r[0]} ({r[3]:.1f}s)", flush=True)

    threads = [threading.Thread(target=worker, daemon=True) for _ in range(min(jobs, len(queue)))]
    for th in threads:
        th.start()
    for th in threads:
        th.join()
    wall = time.monotonic() - t0
    # one row per file: a split file is the sum of its shards, and it fails or times out if any shard did
    files = {}
    for label, s, rc, secs, log in results:
        n = label.split("#")[0]
        f = files.setdefault(n, {"status": "PASS", "rc": 0, "secs": 0.0})
        f["secs"] += secs
        if s != "PASS" and f["status"] != "TIMEOUT":
            f["status"], f["rc"] = s, rc
    save_times({n: f["secs"] for n, f in files.items() if f["status"] != "TIMEOUT"})

    with open(os.path.join(outdir, "results.tsv"), "w") as f:
        for n in sorted(files):
            f.write(f"{n}\t{files[n]['status']}\t{files[n]['rc']}\t{files[n]['secs']:.1f}\n")
    print("")
    for label, s, rc, secs, log in sorted(results):
        if s != "PASS":
            print(f"{s} {label} (rc={rc}, {secs:.1f}s): {log}")
    nfail = sum(f["status"] == "FAIL" for f in files.values())
    nto = sum(f["status"] == "TIMEOUT" for f in files.values())
    verdict = "PASS" if not (nfail or nto) else "FAIL"
    print(f"run_all: {verdict} {len(files) - nfail - nto}/{len(files)} files passed, {nfail} failed, {nto} timed out, "
          f"wall {wall:.1f}s, results {os.path.join(outdir, 'results.tsv')}")
    return 0 if verdict == "PASS" else 1


if __name__ == "__main__":
    sys.exit(main())

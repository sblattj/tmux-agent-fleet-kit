#!/usr/bin/env python3
"""A fake OrbStack (`orb` and `orbctl`) for test_release_gate_linux_leg.sh. Symlink it as orb and orbctl in a dir on
PATH; it keeps its state in $FAKE_ORB_DIR (machines.json, calls.log, home/ as the machine user's home) and never runs a
VM. It acts out each command release_gate_linux_leg.sh sends, matched by its text:

- orbctl list -f json: machines.json ([] when absent); FAKE_LIST_RC fails it. orbctl start NAME: marks it running.
  orbctl info NAME -f json: its record, config.isolated and config.isolate_network from machines.json (default true).
- orb create ... DISTRO NAME: records a running machine (isolate_network only with --isolate-network); FAKE_CREATE_RC
  fails it.
- the lock step (`flock`): removes leftover home/tafk-gate/run-* dirs and prints FREE, or with FAKE_BUSY=1 "BUSY: run-x" until a `reap` step has run.
- orb -m M -u root ...: provisioning; reads stdin, exits FAKE_PROVISION_RC (default 0).
- the upload (`cat > up.tar`): stores stdin under home/RUNREL, prints its sha256, unpacks it, logs the bundle's heads.
- the inner run (inner.sh): logs its args and whether it is under env -i, checks the bundle holds SHA, writes out/rc
  (FAKE_SUITE_RC, default 0), packs out.tgz and prints OUT_SHA; FAKE_NO_OUTSHA=1 leaves that line out;
  FAKE_INNER_SLEEP=N sleeps N seconds first.
- the fetch (`cat ... out.tgz`): prints out.tgz; the first FAKE_TRUNCATE_FETCHES fetches lose their second half.
- the stop (`pkill -TERM -s`): removes home/RUNREL, FAKE_STOP_SLEEP seconds late (a loaded machine).
Like the real client it dies on TERM, INT and HUP even when its parent ignores them.
Every call is appended to calls.log as one line.
"""
import hashlib
import io
import json
import os
import shutil
import signal
import subprocess
import sys
import tarfile
import time

D = os.environ["FAKE_ORB_DIR"]
HOME = os.path.join(D, "home")
MACHINES = os.path.join(D, "machines.json")


def log(line):
    with open(os.path.join(D, "calls.log"), "a") as f:
        f.write(line + "\n")


def machines():
    try:
        with open(MACHINES) as f:
            return json.load(f)
    except FileNotFoundError:
        return []


def save(ms):
    with open(MACHINES, "w") as f:
        json.dump(ms, f)


def rc(name, default=0):
    return int(os.environ.get(name, default))


def counter(name):
    p = os.path.join(D, name)
    n = int(open(p).read()) if os.path.exists(p) else 0
    with open(p, "w") as f:
        f.write(str(n + 1))
    return n


def orbctl(args):
    log("orbctl " + " ".join(args))
    if args[:1] == ["list"]:
        if rc("FAKE_LIST_RC"):
            sys.exit(rc("FAKE_LIST_RC"))
        print(json.dumps(machines()))
    elif args[:1] == ["info"]:
        for m in machines():
            if m["name"] == args[1]:
                print(json.dumps({"record": {"name": m["name"], "state": m["state"], "config": {
                    "isolated": m.get("isolated", True), "isolate_network": m.get("isolate_network", True)}}}))
                return
        sys.exit("fake orbctl: no machine " + args[1])
    elif args[:1] == ["start"]:
        ms = machines()
        for m in ms:
            if m["name"] == args[1]:
                m["state"] = "running"
        save(ms)
    else:
        sys.exit("fake orbctl: unknown " + " ".join(args))


def run(args):
    machine = user = None
    while args and args[0] in ("-m", "-u"):
        if args[0] == "-m":
            machine = args[1]
        else:
            user = args[1]
        args = args[2:]
    if args[:1] == ["create"]:
        log("orb " + " ".join(args))
        if rc("FAKE_CREATE_RC"):
            sys.exit(rc("FAKE_CREATE_RC"))
        save(machines() + [{"name": args[-1], "state": "running", "isolated": "--isolated" in args,
                            "isolate_network": "--isolate-network" in args}])
        return
    if user == "root":
        sys.stdin.buffer.read()
        log(f"provision m={machine} " + " ".join(args))
        sys.exit(rc("FAKE_PROVISION_RC"))
    if args[:2] != ["bash", "-c"] or len(args) < 5:
        sys.exit("fake orb: unexpected " + " ".join(args))
    script, rest = args[2], args[4:]
    runrel = rest[0]
    run_dir = os.path.join(HOME, runrel)
    if "flock -n 9" in script:
        reaped = os.path.join(D, "reaped")
        if runrel == "reap":
            open(reaped, "w").close()
            print("REAPED")
            res = "REAPED"
        elif os.environ.get("FAKE_BUSY") == "1" and not os.path.exists(reaped):
            res = "BUSY: run-x"
            print(res)
        else:
            base = os.path.join(D, "home", "tafk-gate")
            for d in sorted(os.listdir(base)) if os.path.isdir(base) else []:
                if d.startswith("run-"):
                    shutil.rmtree(os.path.join(base, d), ignore_errors=True)
                    print("removed leftover " + d)
                    log("leftover removed " + d)
            res = "FREE"
            print(res)
        log(f"lock m={machine} {runrel} -> {res}")
        return
    if "cat > up.tar" in script:
        data = sys.stdin.buffer.read()
        os.makedirs(run_dir, exist_ok=True)
        print(hashlib.sha256(data).hexdigest())
        with tarfile.open(fileobj=io.BytesIO(data)) as t:
            t.extractall(run_dir, filter="data") if sys.version_info >= (3, 12) else t.extractall(run_dir)
        heads = subprocess.run(["git", "bundle", "list-heads", os.path.join(run_dir, "kit.bundle")],
                               capture_output=True, text=True).stdout.split("\n")
        log(f"upload m={machine} runrel={runrel} bytes={len(data)} heads=" + ",".join(
            sorted(h.split(" ", 1)[1] for h in heads if h)))
    elif "inner.sh" in script:
        sha, tests = rest[1], rest[6:]
        log(f"inner m={machine} envi={'env -i' in script} setsid={'setsid -w' in script} args=" + " ".join(rest[1:]))
        if os.environ.get("FAKE_INNER_SLEEP"):
            time.sleep(float(os.environ["FAKE_INNER_SLEEP"]))
        heads = subprocess.run(["git", "bundle", "list-heads", os.path.join(run_dir, "kit.bundle")],
                               capture_output=True, text=True).stdout
        out = os.path.join(run_dir, "out")
        os.makedirs(out, exist_ok=True)
        with open(os.path.join(out, "rc"), "w") as f:
            f.write("%d\n" % (rc("FAKE_SUITE_RC") if f"{sha} refs/heads/gate" in heads else 1))
        with open(os.path.join(out, "tests.txt"), "w") as f:
            f.write(" ".join(tests) + "\n")
        with tarfile.open(os.path.join(run_dir, "out.tgz"), "w:gz") as t:
            t.add(out, arcname="out")
        blob = open(os.path.join(run_dir, "out.tgz"), "rb").read()
        print("inner: fake run")
        if os.environ.get("FAKE_NO_OUTSHA") != "1":
            print("OUT_SHA %s %d" % (hashlib.sha256(blob).hexdigest(), len(blob)))
    elif "out.tgz" in script:
        blob = open(os.path.join(run_dir, "out.tgz"), "rb").read()
        n = counter("fetches")
        log(f"fetch m={machine} n={n}")
        if n < rc("FAKE_TRUNCATE_FETCHES"):
            blob = blob[: len(blob) // 2]
        sys.stdout.buffer.write(blob)
    elif "pkill -TERM -s" in script:
        log(f"stopping m={machine} runrel={runrel}")
        time.sleep(float(os.environ.get("FAKE_STOP_SLEEP", 0)))
        log(f"stop m={machine} runrel={runrel}")
        shutil.rmtree(run_dir, ignore_errors=True)
    else:
        sys.exit("fake orb: unknown script " + script)


if __name__ == "__main__":
    for sig in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):  # a Python child would keep its parent's SIG_IGN
        signal.signal(sig, signal.SIG_DFL)
    if os.path.basename(sys.argv[0]) == "orbctl":
        orbctl(sys.argv[1:])
    else:
        run(sys.argv[1:])

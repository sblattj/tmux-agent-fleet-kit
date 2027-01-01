#!/usr/bin/env python3
"""A fake OrbStack (`orb` and `orbctl`) for test_release_gate_linux_leg.sh. Symlink it as orb and orbctl in a dir on
PATH; it keeps its state in $FAKE_ORB_DIR (machines.json, calls.log, home/ as the machine user's home) and never runs a
VM. It acts out each command release_gate_linux_leg.sh sends, matched by its text:

- orbctl list -f json: machines.json ([] when absent); FAKE_LIST_RC fails it. orbctl start NAME: marks it running.
  orbctl info NAME -f json: its record, config.isolated and config.isolate_network from machines.json (default true).
- orb create ... DISTRO NAME: records a running machine (isolate_network only with --isolate-network); FAKE_CREATE_RC
  fails it.
- the lock step (`flock`): removes leftover home/tafk-gate/run-* dirs and prints FREE, or with FAKE_BUSY=1 "BUSY: run-x" until a reap has run.
- orb -m M -u root bash -c GUEST guest COMMAND ...: the guest helper (release_gate_linux_guest.sh), by COMMAND:
  open RUN prints CGROUP (SESSION with FAKE_NO_CGROUP=1); enter RUN CMD is provisioning (`bash -s`: reads stdin, exits
  FAKE_PROVISION_RC, default 0) or the inner run; stop RUN [DIR] removes DIR and prints STOPPED, FAKE_STOP_SLEEP seconds
  late (a loaded machine), or with FAKE_STOP_RC=1 prints LIVE and exits 1; live BASE and reap BASE follow FAKE_LIVE=1,
  a run whose processes do not hold the flock.
- the upload (`cat > up.tar`): stores stdin under home/RUNREL, prints its sha256, unpacks it, logs the bundle's heads.
- the inner run (inner.sh): logs its args and whether it is under env -i, checks the bundle holds SHA, writes out/rc
  (FAKE_SUITE_RC, default 0), packs out.tgz and prints OUT_SHA; FAKE_NO_OUTSHA=1 leaves that line out;
  FAKE_INNER_SLEEP=N sleeps N seconds first; FAKE_FLAKY="a b" writes out/part-3/flaky.txt with those names.
- the fetch (`cat ... out.tgz`): prints out.tgz; the first FAKE_TRUNCATE_FETCHES fetches lose their second half.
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


def guest(machine, cmd, arg, rest):
    """The guest helper; returns the user command of an `enter`, else None when the call is done."""
    reaped = os.path.join(D, "reaped")
    if cmd == "enter" and rest[:2] == ["bash", "-s"]:
        sys.stdin.buffer.read()
        log(f"provision m={machine} cg={arg} " + " ".join(rest))
        sys.exit(rc("FAKE_PROVISION_RC"))
    if cmd == "enter":
        log(f"enter m={machine} cg={arg} " + " ".join(rest[:6]))
        while rest[:2] != ["bash", "-c"]:
            rest = rest[1:]
        return ["bash", "-c", " ".join(["env -i" if "env" in sys.argv else "", rest[2]])] + rest[3:]
    if cmd == "open":
        log(f"open m={machine} cg={arg}")
        print("SESSION" if os.environ.get("FAKE_NO_CGROUP") == "1" else "CGROUP")
    elif cmd == "stop":
        d = rest[0] if rest else ""
        log(f"stopping m={machine} cg={arg} dir={d}")
        time.sleep(float(os.environ.get("FAKE_STOP_SLEEP", 0)))
        if rc("FAKE_STOP_RC"):
            print("LIVE 3")
            sys.exit(1)
        if d:
            shutil.rmtree(d, ignore_errors=True)
        log(f"stop m={machine} cg={arg} dir={d}")
        print("STOPPED")
    elif cmd == "live":
        if os.environ.get("FAKE_LIVE") == "1" and not os.path.exists(reaped):
            print("run-y")
    elif cmd == "reap":
        open(reaped, "w").close()
        log(f"reap m={machine} base={arg}")
        print("REAPED")
    else:
        sys.exit("fake orb: unknown guest command " + cmd)
    return None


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
        if args[:2] != ["bash", "-c"] or "release gate guest helper" not in args[2] or args[3] != "guest":
            sys.exit("fake orb: unexpected root call " + " ".join(args))
        args = guest(machine, args[4], args[5], args[6:])
        if args is None:
            return
        entered = True
    else:
        entered = False
    if args[:2] != ["bash", "-c"] or len(args) < 5:
        sys.exit("fake orb: unexpected " + " ".join(args))
    script, rest = args[2], args[4:]
    if rest == ["who"]:
        os.makedirs(HOME, exist_ok=True)
        print(f"tafk:501:{HOME}")
        return
    runrel = rest[0]
    run_dir = os.path.join(HOME, runrel)
    if "flock -n 9" in script:
        reaped = os.path.join(D, "reaped")
        if os.environ.get("FAKE_BUSY") == "1" and not os.path.exists(reaped):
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
        log(f"lock m={machine} -> {res}")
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
        log(f"inner m={machine} cgroup={entered} envi={'env -i' in script} setsid={'setsid -w' in script} args=" + " ".join(rest[1:]))
        log(f"inner-box-check-off {'FLEET_TEST_BOX_CHECK=off' in sys.argv[sys.argv.index('env'):sys.argv.index('_')]}")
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
        if os.environ.get("FAKE_FLAKY"):  # issue #941: a part's run_all --retry-failed leaves its flaky files here
            os.makedirs(os.path.join(out, "part-3"), exist_ok=True)
            with open(os.path.join(out, "part-3", "flaky.txt"), "w") as f:
                f.write("\n".join(os.environ["FAKE_FLAKY"].split()) + "\n")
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
    else:
        sys.exit("fake orb: unknown script " + script)


if __name__ == "__main__":
    for sig in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):  # a Python child would keep its parent's SIG_IGN
        signal.signal(sig, signal.SIG_DFL)
    if os.path.basename(sys.argv[0]) == "orbctl":
        orbctl(sys.argv[1:])
    else:
        run(sys.argv[1:])

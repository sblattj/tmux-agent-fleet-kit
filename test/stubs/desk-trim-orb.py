#!/usr/bin/env python3
"""A made-up OrbStack for test/test_desk_trim_vm.py, called as orb and as orbctl. No machine exists.

State in $FAKE_ORB: machines.json {name: {"id", "state", "config"}}, calls.jsonl (every call), homes/<name>/ (each
machine's home). A script for the ordinary user really runs, with that home; one for root never does. The in-machine agent
is answered here: play.json is a list of [side machine, step prefix, answer], each used once, and result.json per machine
is what finish hands back.
"""
import io
import json
import os
import subprocess
import sys
import tarfile

D = os.environ["FAKE_ORB"]


def load(name, default):
    try:
        with open(os.path.join(D, name)) as f:
            return json.load(f)
    except FileNotFoundError:
        return default


def save(name, v):
    with open(os.path.join(D, name + ".tmp%d" % os.getpid()), "w") as f:
        json.dump(v, f)
    os.replace(f.name, os.path.join(D, name))


def ctl(args):
    ms = load("machines.json", {})
    if args[0] == "list":
        print(json.dumps([{"name": n, "state": m["state"]} for n, m in ms.items()]))
    elif args[0] == "info":
        m = ms[args[1]]
        print(json.dumps({"record": dict(m, name=args[1]), "ip4": m.get("ip4", ""), "ip6": m.get("ip6", "")}))
    elif args[0] == "create":
        ms[args[-1]] = {"id": "ID-%d" % (len(ms) + 1), "state": "running", "ip4": "192.0.2.%d" % (len(ms) + 1),
                        "config": {"isolated": "--isolated" in args, "isolate_network": "--isolate-network" in args
                                   and not os.path.exists(os.path.join(D, "old-orb"))}}
        b = os.path.join(D, "homes", args[-1], ".local/bin")
        os.makedirs(b, exist_ok=True)
        for name, does in (("id", "echo tester"), ("sudo", "exit 1")):  # the machine's user, who has no way to root
            with open(os.path.join(b, name), "w") as f:
                f.write("#!/bin/sh\n%s\n" % does)
            os.chmod(os.path.join(b, name), 0o755)
        save("machines.json", ms)
    elif args[0] in ("start", "stop"):
        next(m for n, m in ms.items() if args[1] in (n, m["id"]))["state"] = "running" if args[0] == "start" else "stopped"
        save("machines.json", ms)
    elif args[0] == "delete":
        save("machines.json", {n: m for n, m in ms.items() if m["id"] != args[-1]})
    return 0


def agent(machine, args):
    step = "-".join([args[0]] + args[2:3])
    if args[0] == "finish":
        void = os.path.join(args[1], "void.json")
        res = dict({"status": "ok", "why": "", "rows": {"auth-log": []}, "vars": {}, "tokens": {
            "first": 100, "requests": 2, "input": 210, "fresh": 110, "output": 5}}, **load("result-%s.json" % machine, {}))
        if os.path.exists(void):
            with open(void) as f:
                res["status"], res["why"] = json.load(f)
        res.update(load("result-force-%s.json" % machine, {}))
        text = json.dumps(res).encode()
        with tarfile.open(os.path.join(args[1], "files.tar"), "w") as t:
            for name, link in (("result.json", None), ("../escape", None), ("odd.sh", None), ("link", "/etc/passwd")):
                i = tarfile.TarInfo(name)
                i.size = 0 if link else len(text)
                if link:
                    i.type, i.linkname = tarfile.SYMTYPE, link
                t.addfile(i, None if link else io.BytesIO(text))
        return {"finished": True}
    play = load("play-%s.json" % machine, [])
    for i, (want, answer) in enumerate(play):
        if step.startswith(want):
            save("play-%s.json" % machine, play[:i] + play[i + 1:])
            if answer == "DROP":
                return None
            if "void" in answer:
                with open(os.path.join(args[1], "void.json"), "w") as f:
                    json.dump([answer["void"], answer.get("why", "")], f)
            return answer
    return {"ok": True}


def main():
    me, args = os.path.basename(sys.argv[0]), sys.argv[1:]
    with open(os.path.join(D, "calls.jsonl"), "a") as f:
        f.write(json.dumps([me] + args) + "\n")
    if me == "orbctl":
        return ctl(args)
    machine, user, cmd = args[1], args[3], args[4:]
    home = os.path.join(D, "homes", machine)
    if user == "root":
        sys.stdin.buffer.read()
        print("\nRC 0")
        return 0
    script = cmd[cmd.index("-c") + 1].replace("sleep 0.5", ":").replace("sleep 1", ":")  # nothing here drops output
    if 'boxd.pyc" "$@"' in script:
        out = agent(machine, cmd[cmd.index("_") + 1:])
        if out is not None:
            print("STEP %s\n\nRC 0" % json.dumps(out))
        return 0
    if "desk_trim_isolation" in script or "ISOLATION $v" in script:
        print(load("isolation-%s.json" % machine, "PASS one\nPASS two\nISOLATION PASS 2 checks") + "\n\nRC 0")
        return 0
    canned = load("state-%s.json" % machine, None)
    if "signed-in" in script and canned is not None:
        import time
        print("\n".join("%s %s" % kv for kv in dict(canned, time=time.time()).items()) + "\n\nRC 0")
        return 0
    env = {"HOME": home, "PATH": os.path.join(D, "bin") + ":/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin", "LANG": "C.UTF-8"}
    return subprocess.run(["bash", "-c", script] + cmd[cmd.index("_"):], env=env, cwd=home).returncode


sys.exit(main())

#!/usr/bin/env python3
"""Issue #1075: the scenario behind test/live_restart_vm.sh. Not part of the suite.

  live_restart_vm.py VM OUTDIR [RUN ...]     on the Mac: each run is before -> a real restart of VM -> after
  live_restart_vm.py --guest before|after RUN     inside the machine

A RUN is KIND-HOW: KIND clean (restore once) or faults (a session that can't be resumed, and a restore killed halfway);
HOW wait (the goal lane reads the pause and waits) or cut (it does not, and prepare-restart is told to cut it).
"""
import glob
import json
import os
import shlex
import shutil
import signal
import subprocess
import sys
import time

RUNS = ["clean-wait", "clean-cut", "faults-wait", "faults-cut"]
HOME = os.path.expanduser("~")
STATE = os.path.join(HOME, ".local", "state", "fleet")
WORK = os.path.join(HOME, "work")
KEEP = os.path.join(HOME, "live-restart")
DESKS = ["ROUTE", "DECIDE"]
LANES = ["PLAIN", "GOALL"]
ALL = DESKS + LANES
FAILS = []


def check(label, ok, detail=""):
    print("%s %s%s" % ("PASS" if ok else "FAIL", label, "" if ok or not detail else " (%s)" % detail), flush=True)
    if not ok:
        FAILS.append(label)
    return ok


def say(text):
    print("  %s %s" % (time.strftime("%H:%M:%S"), text), flush=True)


def fleet(*args, timeout=1200):
    t = time.monotonic()
    p = subprocess.run([os.path.join(HOME, ".local", "bin", "fleet")] + list(args), stdin=subprocess.DEVNULL,
                       stdout=subprocess.PIPE, stderr=subprocess.STDOUT, universal_newlines=True, timeout=timeout)
    took = time.monotonic() - t
    say("fleet %s -> exit %d in %.0fs" % (" ".join(args), p.returncode, took))
    for line in p.stdout.splitlines():
        print("    | " + line)
    return p.returncode, p.stdout, took


def tmux(*args):
    return subprocess.run(["tmux", "-L", "fleet"] + list(args), stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                          universal_newlines=True).stdout


def wait(what, cond, timeout):
    end = time.monotonic() + timeout
    while True:
        got = cond()
        if got:
            return got
        if time.monotonic() >= end:
            say("gave up after %ds waiting for %s" % (timeout, what))
            return got
        time.sleep(1)


def roster():
    try:
        with open(os.path.join(STATE, "roster.json")) as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def transcript(sid):
    hit = glob.glob(os.path.join(HOME, ".claude", "projects", "*", sid + ".jsonl"))
    return hit[0] if hit else None


def entries(path):
    out = []
    with open(path, errors="replace") as f:
        for line in f:
            try:
                out.append(json.loads(line))
            except ValueError:
                pass
    return out


def blocks(e, kind):
    c = (e.get("message") or {}).get("content")
    if isinstance(c, str):
        return [c] if kind == "text" else []
    return [json.dumps(b.get("content")) if kind == "tool_result" else b.get("text", "")
            for b in c or [] if isinstance(b, dict) and b.get("type") == kind]


def replies(path, start=0):
    return [t for e in entries(path)[start:] if e.get("type") == "assistant" for t in blocks(e, "text")]


def arrivals(path, note):
    """times the note sent by `fleet send` was handed to the session: one per tool result (an inbox read) that holds it."""
    return sum(("Test %s:" % note) in t for e in entries(path) if e.get("type") == "user" for t in blocks(e, "tool_result"))


def goal_marks(path, start):
    """goal lines written from transcript entry `start` on: the goal typed again, or its stop hook judging a turn."""
    # not a failed goal, and not a bare `sentinel` line: compaction writes those
    return sum((e.get("attachment") or {}).get("type") == "goal_status" and e["attachment"].get("met") is False
               and not e["attachment"].get("failed") and not e["attachment"].get("sentinel")
               or e.get("type") == "user" and any(t.startswith(("<local-command-stdout>Goal set:", "Stop hook feedback:"))
                                                  for t in blocks(e, "text"))
               for e in entries(path)[start:])


def procs(sid):
    """pids of the claude processes on this session."""
    out = subprocess.run(["ps", "-eo", "pid=,comm=,args="], stdout=subprocess.PIPE, universal_newlines=True).stdout
    return [int(a[0]) for a in (ln.split(None, 2) for ln in out.splitlines()) if len(a) == 3 and a[1] == "claude" and sid in a[2]]


def type_in(name, text):
    pane = roster()[name]["pane"]
    tmux("send-keys", "-t", pane, "-l", text)
    time.sleep(1)
    tmux("send-keys", "-t", pane, "Enter")


def screen(name):
    return tmux("capture-pane", "-p", "-t", (roster().get(name) or {}).get("pane") or "none")


def ask(name, sid, text, want, timeout=240):
    path = wait("a transcript of " + name, lambda: transcript(sid), 120)
    start = len(entries(path)) if path else 0
    type_in(name, text)
    got = wait("%s to answer %s" % (name, want), lambda: transcript(sid) and any(
        want in r for r in replies(transcript(sid), start)), timeout)
    if not got:
        print(screen(name))
    return bool(got)


def windows():
    return [w for w in tmux("list-windows", "-a", "-F", "#{window_name}").split() if w]


def goal_now():
    p = subprocess.run([os.path.join(HOME, "fleet-kit", "bin", "fleet-lifecycle"), "all-facts"], stdout=subprocess.PIPE,
                       stderr=subprocess.DEVNULL, universal_newlines=True, timeout=120)
    try:
        return {x["name"]: x.get("goalState") for x in json.loads(p.stdout)}.get("GOALL")
    except ValueError:
        return None


def inbox_rows(name, tag):
    try:
        with open(os.path.join(STATE, "inbox", name + ".jsonl")) as f:
            return sum(tag in line for line in f)
    except OSError:
        return 0


def tokens(since):
    seen = {}
    for path in glob.glob(os.path.join(HOME, ".claude", "projects", "*", "*.jsonl")):
        if os.path.getmtime(path) < since:
            continue
        for e in entries(path):
            m = e.get("message") or {}
            if e.get("type") == "assistant" and m.get("usage"):
                seen[m.get("id")] = m["usage"]
    keys = ("input_tokens", "cache_creation_input_tokens", "cache_read_input_tokens", "output_tokens")
    return {k: sum(u.get(k) or 0 for u in seen.values()) for k in keys}


def sessions_left():
    return subprocess.run(["pgrep", "-af", "claude .* -n (%s)( |$)" % "|".join(ALL)], stdout=subprocess.PIPE,
                          universal_newlines=True).stdout.strip()[:600]


def reset():
    tmux("kill-server")  # the machine's own fleet server, by name
    began = time.monotonic()
    # a session in a turn outlives its server for a while, and a new lane is rightly refused its name until it is gone
    gone = wait("the last pass's sessions to exit", lambda: not sessions_left(), 180)
    print("  the last pass's sessions were gone after %ds" % (time.monotonic() - began), flush=True)
    check("the last pass's sessions are gone", gone, sessions_left())
    for p in (STATE, WORK, KEEP + "/aside"):
        shutil.rmtree(p, ignore_errors=True)
    for d in (WORK, KEEP, KEEP + "/aside", os.path.join(HOME, ".config", "fleet")):
        os.makedirs(d, exist_ok=True)
    with open(os.path.join(HOME, ".config", "fleet", "roles.toml"), "w") as f:
        f.write('desks = ["ROUTE", "DECIDE"]\nresume_dialog = "off"\n[model]\ndefault = "sonnet"\nroute = "sonnet"\ndecide = "sonnet"\n')


def before(run):
    how = run.split("-")[1]
    began, tag = time.time(), "%s%d" % (run.replace("-", ""), int(time.time()) % 100000)
    reset()
    rc, _, took_up = fleet("desks", "up", "--dir", WORK)
    check("desks up", rc == 0)
    goal, kit = os.path.join(WORK, "goal.json"), os.path.join(HOME, ".local", "bin", "fleet-goal")
    step = "run `sleep 45` with Bash in the foreground, then "
    if how == "wait":
        step += "call peer_inbox and do what a FLEET message there says, then "
    loop = ("Keep checking for the file %s/finish. Another program makes it; never make it yourself. Each turn: %srun `ls %s`, "
            "and end the turn with one short line. Do not run `fleet-goal wait` for the file: it comes by itself, so keep taking turns. Only a FLEET message that tells "
            "you to wait overrides that." % (WORK, step, WORK))
    subprocess.run([kit, "new", goal, "--goal", loop, "--report-to", "ROUTE"], check=True, stdout=subprocess.DEVNULL)
    with open(os.path.join(WORK, "cond.txt"), "w") as f:  # the kit's own condition, as a real goal lane gets it
        subprocess.run([kit, "condition", goal], check=True, stdout=f)
    with open(os.path.join(WORK, "prompt.txt"), "w") as f:
        f.write("You are a test lane. Reply with the one word READY and wait. Do only what a later message asks.\n")
    check("launch PLAIN", fleet("launch", "--dir", WORK, "PLAIN", "prompt", os.path.join(WORK, "prompt.txt"))[0] == 0)
    check("launch GOALL", fleet("launch", "--dir", WORK, "GOALL", "goal", os.path.join(WORK, "cond.txt"))[0] == 0)
    if FAILS:
        return
    r = roster()
    sids = {n: (r.get(n) or {}).get("session_id") for n in ALL}
    check("every session has an id", all(sids.values()), sids)
    words = {n: "%s-%s" % (w, tag) for n, w in zip(ALL, ["walnut", "harbor", "pencil", "meadow"])}
    for n in ALL:
        check("%s took the word" % n, ask(n, sids[n], "Remember this code word for later: %s. Reply with exactly: GOT %s"
                                          % (words[n], n), "GOT " + n))
    check("desks up dropped the placeholder window", "home" not in windows(), windows())
    check("the goal is active before", wait("an active goal", lambda: goal_now() == "active", 120), goal_now())
    order = windows()
    paths = {n: transcript(sids[n]) for n in ALL}
    say("windows: %s" % " ".join(order))
    args = ["prepare-restart", "--wait", "4m" if how == "wait" else "20s"]
    rc, out, took = fleet(*args)
    if how == "cut":
        check("an active goal lane is named as work left", rc == 3 and "GOALL" in out, "exit %d" % rc)
        rc, out, more = fleet(*args + ["--cut", "GOALL"])
        took += more
    check("prepare-restart says READY", rc == 0 and "READY:" in out, "exit %d" % rc)
    check("nothing runs after it", not any(procs(s) for s in sids.values() if s), {n: procs(s) for n, s in sids.items() if s})
    notes = {}
    for n in ["ROUTE"] + LANES:
        notes[n] = "note-%s-%s" % (n, tag)
        check("message to stopped %s" % n, fleet("send", n, "Test %s: reply with exactly SEEN-%s" % (notes[n], notes[n]))[0] == 0)
    with open(os.path.join(KEEP, run + ".json"), "w") as f:
        json.dump({"mark": len(entries(paths["GOALL"])), "began": began, "sids": sids, "words": words, "order": order, "paths": paths, "notes": notes,
                   "sizes": {n: os.path.getsize(p) for n, p in paths.items() if p},
                   "took": {"desks up": round(took_up), "prepare-restart": round(took)}}, f)


def killed_halfway(s):
    """Start a restore, kill its whole process group once the desks run and before the lanes do."""
    log = os.path.join(KEEP, "killed.log")
    with open(log, "w") as out:
        p = subprocess.Popen([os.path.join(HOME, ".local", "bin", "fleet"), "restore"], stdin=subprocess.DEVNULL,
                             stdout=out, stderr=subprocess.STDOUT, start_new_session=True)
    desks = wait("both desks", lambda: p.poll() is not None or all(procs(s["sids"][n]) for n in DESKS), 600)
    alive = p.poll() is None
    if alive:
        os.killpg(p.pid, signal.SIGKILL)
        p.wait()
    with open(log) as f:
        for line in f.read().splitlines():
            print("    | " + line)
    check("the restore was killed with the desks up", bool(desks) and alive)
    check("its record stays", os.path.exists(os.path.join(STATE, "restart", "record.json")))
    check("the fleet stays paused", os.path.exists(os.path.join(STATE, "pause.json")))
    say("running when killed: %s" % " ".join(n for n in ALL if procs(s["sids"][n])))


def after(run):
    kind, how = run.split("-")
    with open(os.path.join(KEEP, run + ".json")) as f:
        s = json.load(f)
    sids = s["sids"]
    check("nothing of the fleet runs after the restart", not tmux("list-sessions") and not any(procs(x) for x in sids.values()))
    if kind == "faults":
        hidden = os.path.join(KEEP, "aside", "PLAIN.jsonl")
        os.replace(s["paths"]["PLAIN"], hidden)
        killed_halfway(s)
        rc, out, _ = fleet("restore")
        check("a lane that can't be resumed makes restore fail", rc != 0, "exit %d" % rc)
        check("and it is named", any(w in out for w in ("FAIL PLAIN", "DIFFERS PLAIN")))
        check("the record stays for it", os.path.exists(os.path.join(STATE, "restart", "record.json")))
        check("the others run once each", all(len(procs(sids[n])) == 1 for n in ALL if n != "PLAIN"),
              {n: procs(sids[n]) for n in ALL})
        os.replace(hidden, s["paths"]["PLAIN"])
    rc, out, took = fleet("restore")
    s["took"]["restore"] = round(took)
    check("restore is OK", rc == 0 and "OK restore done" in out, "exit %d" % rc)
    check("the machine really restarted, says restore", "was not restarted since" not in out)
    now = roster()
    for n in ALL:
        check("%s is on the same session" % n, (now.get(n) or {}).get("session_id") == sids[n],
              "%s, was %s" % ((now.get(n) or {}).get("session_id"), sids[n]))
        check("%s runs once" % n, len(procs(sids[n])) == 1, procs(sids[n]))
    check("no placeholder window is left", "home" not in windows(), windows())
    check("windows are in order", windows() == s["order"], "%s, was %s" % (windows(), s["order"]))
    check("the goal is active again", wait("an active goal", lambda: goal_now() == "active", 240), goal_now())
    # the state above can come from a line written before the restart: ask for a new one, before anything is typed
    check("GOALL's goal runs again", wait("a goal line", lambda: goal_marks(s["paths"]["GOALL"], s["mark"]) > 0, 240))
    for n, note in s["notes"].items():
        path = s["paths"][n]
        check("%s got the message" % n, wait("%s to read %s" % (n, note), lambda: arrivals(path, note) > 0, 300))
    time.sleep(60)  # time for a late second read or answer to show up
    for n, note in s["notes"].items():
        path = s["paths"][n]
        read, answers = arrivals(path, note), sum("SEEN-" + note in r for r in replies(path))
        # whether the model answers a note is its own call (a goal lane may not take a mesh note as an order)
        check("%s got it once" % n, read == 1 and inbox_rows(n, note) == 1,
              "%d reads, %d answers, %d inbox rows" % (read, answers, inbox_rows(n, note)))
    for n in ALL:
        said = ask(n, sids[n], "What was the code word I gave you earlier? Reply with the word only.", s["words"][n])
        check("%s remembers the code word" % n, said)
        check("%s goes on in the same transcript" % n, os.path.getsize(s["paths"][n]) > s["sizes"][n])
    s["tokens"] = tokens(s["began"])
    print("MEASURE %s seconds=%s wall=%.0f tokens=%s" % (run, json.dumps(s["took"]), time.time() - s["began"], json.dumps(s["tokens"])))


def guest(phase, run):
    # it wipes the fleet it finds: only in a machine that live_restart_vm.sh set up, never on a computer someone uses
    if sys.platform != "linux" or not os.path.exists(os.path.join(HOME, ".fleet-live-restart-guest")):
        sys.exit("FAIL --guest runs only inside the test machine; start it with live_restart_vm.sh run")
    try:
        {"before": before, "after": after}[phase](run)
    except Exception as e:  # noqa: BLE001  a crash of the script is a FAIL line, with the screens
        import traceback
        traceback.print_exc()
        check("%s ran to the end" % phase, False, e)
    if FAILS:
        for n in ALL:
            print("---- %s's screen\n%s" % (n, screen(n)))
        for f in ("fleet.log", "goal-rearm.log"):
            try:
                with open(os.path.join(STATE, "log", f), errors="replace") as src:
                    print("---- %s, the end\n%s" % (f, "".join(src.readlines()[-200:])))
            except OSError as e:
                print("---- %s: %s" % (f, e))
        d = os.path.join(STATE, "goal-wait")
        for f in sorted(os.listdir(d) if os.path.isdir(d) else []):
            try:
                with open(os.path.join(d, f), errors="replace") as src:
                    print("---- goal-wait/%s\n%s" % (f, src.read()[:2000]))
            except OSError as e:  # a running re-arm may remove it between the listing and the read
                print("---- goal-wait/%s: %s" % (f, e))
    print("%s %s: %d FAIL" % (phase, run, len(FAILS)))
    return 1 if FAILS else 0


def host(vm, outdir, runs):
    if os.environ.get("FLEET_VM_CHECKED") != vm:
        sys.exit("FAIL start this with live_restart_vm.sh run: it checks that the machine is one it made")
    here = os.path.dirname(os.path.abspath(__file__))
    os.makedirs(outdir, exist_ok=True)
    report = os.path.join(outdir, "report.txt")

    def note(text):
        print(text, flush=True)
        with open(report, "a") as f:
            f.write(text + "\n")

    def inside(script, log, timeout=2400):
        cmd = ["orb", "-m", vm, "-u", "dev", "/usr/bin/env", "-i", "HOME=/home/dev", "USER=dev", "LOGNAME=dev",
               "LANG=C.UTF-8", "TERM=xterm-256color", "PATH=/home/dev/.local/bin:/usr/local/bin:/usr/bin:/bin",
               "/bin/bash", "-c", "cd; " + script]
        with open(log, "a") as f:
            f.write("$ %s\n" % script)
            f.flush()
            try:
                return subprocess.call(cmd, stdin=subprocess.DEVNULL, stdout=f, stderr=subprocess.STDOUT, timeout=timeout)
            except subprocess.TimeoutExpired:
                f.write("FAIL timed out after %ss\n" % timeout)
                return 124

    def started():
        p = subprocess.run(["orb", "-m", vm, "-u", "dev", "awk", "{print $22}", "/proc/1/stat"], stdin=subprocess.DEVNULL,
                           stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, universal_newlines=True, timeout=180)
        return p.stdout.strip()

    bad = 0
    head = subprocess.check_output(["git", "-C", here, "rev-parse", "HEAD"], universal_newlines=True).strip()
    kit = subprocess.check_output(["orb", "-m", vm, "-u", "dev", "cat", "/home/dev/kit-sha"], stdin=subprocess.DEVNULL,
                                  universal_newlines=True, timeout=60).strip()
    if kit != head:
        sys.exit("FAIL the machine has kit %s, this checkout is at %s: run live_restart_vm.sh kit first" % (kit[:8], head[:8]))
    sha = head[:8]
    open(report, "w").close()  # an OUTDIR used before: only this run's lines
    note("machine %s, kit %s, %s" % (vm, sha, time.strftime("%Y-%m-%d %H:%M %Z")))
    for run in runs:
        log = os.path.join(outdir, run + ".log")
        open(log, "w").close()  # an OUTDIR used before: its lines must not be read again
        say("run %s, log %s" % (run, log))
        guest_cmd = "python3 fleet-kit/test/live_restart_vm.py --guest %s " + shlex.quote(run)
        rc = inside("claude --version; " + guest_cmd % "before", log)
        if rc == 0:
            was = started()
            say("restarting the machine")
            subprocess.run(["orbctl", "restart", vm], check=True, timeout=300)
            now = wait("the machine", lambda: started(), 180)
            note("%s %s: the machine really restarted (first process %s, was %s)" % ("PASS" if now and now != was else "FAIL", run, now, was))
            iso = subprocess.call(["bash", os.path.join(here, "live_restart_vm.sh"), "isolation"], env=dict(os.environ, FLEET_VM=vm))
            rc = 1 if iso or not now or now == was else inside(guest_cmd % "after", log)
        with open(log) as f:
            for line in f:
                if line.startswith(("PASS ", "FAIL ", "MEASURE ")):
                    note("%s: %s" % (run, line.rstrip()))
        note("%s %s" % ("OK" if rc == 0 else "FAILED", run))
        bad += rc != 0
    return 1 if bad else 0


if __name__ == "__main__":
    if sys.argv[1:2] == ["--guest"]:
        sys.exit(guest(sys.argv[2], sys.argv[3]))
    sys.exit(host(sys.argv[1], sys.argv[2], sys.argv[3:] or RUNS))

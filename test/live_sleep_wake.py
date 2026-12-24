#!/usr/bin/env python3
"""Issue #1077 live check (not part of the suite: it starts real sessions on the subscription).

Claude lanes, launched the kit's way from this checkout on a tmux server and a FLEET_STATE of their own:
  big-1..3   a large context and a code word of its own; a message comes for each while the fleet sleeps
  big-watch  the same, and a background command, which --stop-wakers ends
  small      a small context: not worth a compact
  busy       in the middle of a long turn when the first sleep comes
With `--codex` a large Codex lane too. A sleep that can't get at `busy` (NOT SAFE), a second one (SAFE), a message to each
large lane, `fleet wake` killed halfway, `fleet wake` again. It prints what each session's last turn before the sleep and
first turn after the wake read, and one PASS or FAIL per claim.

Usage: python3 test/live_sleep_wake.py [--codex] [--keep]
The work dir is LIVE_WORKDIR (one the CLIs trust already); the lanes only read. Its own server and folder go at the end.
"""
import glob
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
REAL = {os.path.realpath(p) for p in (os.environ.get("FLEET_STATE"), os.path.expanduser("~/.local/state/fleet")) if p}
for k in list(os.environ):
    if k.startswith(("FLEET_", "TMUX", "CLAUDE")):
        del os.environ[k]
BOX = os.path.realpath(tempfile.mkdtemp(prefix="sleeplive."))
SOCK = "sleeplive-%d" % os.getpid()
WORK = os.environ.get("LIVE_WORKDIR") or os.path.expanduser("~/code/tmux-agent-fleet-kit")
os.environ.update(FLEET_TMUX_SOCKET=SOCK, FLEET_TMUX_SESSION=SOCK, FLEET_STATE=BOX + "/state", FLEET_NO_DESKS="1",
                  FLEET_CONFIG_DIR=BOX + "/config", FLEET_ROLES_FILE=BOX + "/config/roles.toml",
                  FLEET_LAUNCH_AGENTS_DIR=BOX + "/agents", FLEET_LAUNCHCTL="/usr/bin/true")
REAL_CODEX = shutil.which("codex")
if "--codex" in sys.argv:  # Codex's own config names the machine's real fleet state for the mesh, whatever the environment says
    os.makedirs(BOX + "/bin")
    with open(BOX + "/bin/codex", "w") as f:
        f.write("#!/bin/sh\n[ \"$1\" = queue ] && exec '%s' \"$@\"\n"  # the wake: it starts no mesh server, and Codex refuses overrides on it while its daemon runs
                "exec '%s' -c 'mcp_servers.fleet.env.FLEET_STATE=\"%s/state\"' "
                "-c 'mcp_servers.fleet.args=[\"%s/lib/fleet_mesh.py\",\"serve\"]' \"$@\"\n" % (REAL_CODEX, REAL_CODEX, BOX, ROOT))
    os.chmod(BOX + "/bin/codex", 0o755)
    os.environ["PATH"] = BOX + "/bin:" + os.environ["PATH"]
sys.path.insert(0, os.path.join(ROOT, "lib"))
import fleet_idle_compact as ic  # noqa: E402
import fleet_mesh as mesh  # noqa: E402
import fleet_sleep as fs  # noqa: E402

FAILED = []


def check(ok, what):
    print("%s %s" % ("PASS" if ok else "FAIL", what), flush=True)
    if not ok:
        FAILED.append(what)
    return ok


def run(*args, timeout=900, **env):
    p = subprocess.run([ROOT + "/bin/fleet"] + list(args), env=dict(os.environ, **env), stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, timeout=timeout)
    print("$ fleet %s   (exit %d)\n%s" % (" ".join(args), p.returncode, "".join("   " + x + "\n" for x in p.stdout.splitlines()[-40:])),
          flush=True)
    return p.returncode, p.stdout


def wait(cond, what, limit=300):
    end = time.monotonic() + limit
    while time.monotonic() < end:
        if cond():
            return True
        time.sleep(0.5)
    print("timed out: " + what, flush=True)
    return False


def ours():
    """{pid: command} of what this run started (its folder is in the command) and all below it. A session can outlive its tmux server."""
    out = subprocess.run(["ps", "-axo", "pid=,ppid=,command="], stdout=subprocess.PIPE, text=True).stdout
    rows = [ln.split(None, 2) for ln in out.splitlines() if len(ln.split(None, 2)) == 3]
    got = {int(r[0]) for r in rows if BOX + "/" in r[2]}
    while True:
        more = {int(r[0]) for r in rows if int(r[1]) in got} - got
        if not more:
            return {int(r[0]): r[2] for r in rows if int(r[0]) in got and int(r[0]) != os.getpid()}
        got |= more


def mesh_lanes(state):
    """The lanes whose mesh server wrote its record in this state folder."""
    got = set()
    for f in glob.glob(state + "/mesh/*.json"):
        try:
            with open(f, encoding="utf-8") as fh:
                got.add(json.load(fh).get("lane"))
        except (OSError, ValueError):
            pass  # a record goes when its server ends
    return got


def strays(names):
    """Traces of this run's lanes in the machine's real fleet state. Read only: must stay empty."""
    return sorted("%s: %s" % (d, n) for d in REAL for n in names
                  if n in mesh_lanes(d) or glob.glob(d + "/inbox/" + n + ".*"))


def codex_is_ours():
    """Codex started with no prompt: its mesh server must write in this run's folder, before any lane gets a prompt."""
    subprocess.run(["tmux", "-L", SOCK, "new-session", "-d", "-s", "probe", "-x", "120", "-y", "40", "-c", WORK, "-e", "FLEET_NAME=big-probe",
                    "exec '%s/bin/codex' --dangerously-bypass-approvals-and-sandbox -c check_for_update_on_startup=false "
                    "-c 'projects={\"%s\"={trust_level=\"trusted\"}}'" % (BOX, os.path.realpath(WORK))], check=True)  # both as the kit starts a lane
    ok = wait(lambda: "big-probe" in mesh_lanes(BOX + "/state"), "the probe's mesh record", 60)
    subprocess.run(["tmux", "-L", SOCK, "kill-session", "-t", "probe"], stderr=subprocess.DEVNULL)
    return ok


def path_of(name):
    return (ic.facts().get(name) or {}).get("file") or fs.transcript(mesh.load_roster()[name])


def count(name, text):
    with open(path_of(name), encoding="utf-8", errors="replace") as fh:
        return sum(text in ln for ln in fh)


def turns(name):
    """[(time, tokens read)] of each model call of a session, oldest first."""
    entry, path, out = mesh.load_roster()[name], path_of(name), {}
    if not path:
        return []
    with open(path, encoding="utf-8", errors="replace") as fh:
        for ln in fh:
            try:
                r = json.loads(ln)
            except ValueError:
                continue
            if entry["cli"] == "claude" and r.get("type") == "assistant" and not r.get("isSidechain"):
                u = r["message"].get("usage") or {}
                n = sum(u.get(k) or 0 for k in ("input_tokens", "cache_read_input_tokens", "cache_creation_input_tokens"))
                if n:
                    out[r["message"]["id"]] = (r["timestamp"], n)
            p = r.get("payload") or {}
            if entry["cli"] == "codex" and p.get("type") == "token_count" and p.get("info"):
                out[r["timestamp"]] = (r["timestamp"], p["info"]["last_token_usage"]["input_tokens"])
    return sorted(out.values())


def idle(name):
    f = ic.facts().get(name) or {}
    return f.get("turn") == "idle"


def screens():
    for n, e in mesh.load_roster().items():
        print("--- screen of %s" % n)
        print(subprocess.run(["tmux", "-L", SOCK, "capture-pane", "-p", "-t", e["pane"]], stdout=subprocess.PIPE, text=True).stdout)


def main():
    os.makedirs(BOX + "/state")
    os.makedirs(BOX + "/config")
    with open(ROOT + "/README.md", encoding="utf-8") as fh:
        text = fh.read().replace("#", "").replace("https://", "")  # an issue number in a prompt is a work item to fleet launch
    parts = []
    for i in range(5):
        parts.append("%s/part-%d.md" % (BOX, i))
        with open(parts[-1], "w", encoding="utf-8") as fh:
            fh.write(text[i * 50000:(i + 1) * 50000])
    read = "Read each of these files whole, one Read call per file: %s. " % " ".join(parts)
    words = {"big-1": "heron", "big-2": "maple", "big-3": "cobalt", "big-watch": "walnut"}
    code = "Your code word is %s. Then reply with just: ready"
    lanes = {n: ("claude", read + code % w) for n, w in words.items()}
    lanes["big-watch"] = ("claude", read + "Then start this as a background command (run_in_background): "
                          "while true; do sleep 5; done  " + code % words["big-watch"])
    if "--codex" in sys.argv:  # Codex cuts a long prompt and what a tool prints: many small files
        words["big-codex"] = "saffron"
        for i in range(30):
            with open("%s/bit-%02d.md" % (BOX, i), "w", encoding="utf-8") as fh:
                fh.write(text[i * 9000:(i + 1) * 9000])
        lanes["big-codex"] = ("codex", "Run cat on each file %s/bit-00.md to bit-29.md, one command per file, so that you have read every "
                              "line of all 30 yourself. No wc, head or loop. " % BOX + code % "saffron")
    lanes["small"] = ("claude", "Reply with just: ready")
    lanes["busy"] = ("claude", "Run this one command in the foreground, with a Bash timeout of 400000 ms: sleep 200\nThen reply with just: ready")
    if not check(not strays(list(lanes) + ["big-probe"]), "before: none of these lanes in the machine's real fleet state"):
        return
    if "big-codex" in lanes and not (check(codex_is_ours(), "Codex, before any prompt: its mesh server writes in this run's own state")
                                     and check(not strays(["big-probe"]), "and not in the real one")):
        return
    for n, (cli, prompt) in lanes.items():
        with open("%s/%s.txt" % (BOX, n), "w") as fh:
            fh.write(prompt)
        run(*(["launch", "--cli", cli] + (["--model", "sonnet"] if cli == "claude" else []) + [
            "--dir", WORK, n, "prompt", "%s/%s.txt" % (BOX, n)]))
    ids = {n: mesh.load_roster()[n]["session_id"] for n in lanes}
    for n in lanes:
        if n != "busy" and not check(wait(lambda: turns(n) and (idle(n) or n == "big-watch" and ic.facts()[n].get("shell")), n),
                                     n + " did its first turns"):
            return
    before = {n: turns(n) for n in words}
    code, out = run("sleep", "--wait", "45s", "--stop-wakers")
    check(code == 3 and "NOT SAFE: 1 session(s) were left as they are: busy" in out, "a lane in the middle of a turn: NOT SAFE, and it is named")
    for n in words:
        check("compacted %s:" % n in out, n + " is compacted, at once with the others")
    check("skipped   small:" in out, "small is skipped")
    check("stopped: background command" in out, "the background command was ended and named")
    check(not count("busy", '"/compact"'), "nothing was typed into busy")
    if not check(wait(lambda: idle("busy"), "the end of busy's turn"), "busy ended its turn in peace"):
        return
    code, out = run("sleep", "--wait", "5m")
    check(code == 0 and "\nSAFE:" in "\n" + out, "the second sleep says SAFE")
    check({n: count(n, '"compact_boundary"') for n in words if n != "big-codex"} == {n: 1 for n in words if n != "big-codex"},
          "each large Claude lane was compacted once, not twice")
    asleep = {n: len(turns(n)) for n in lanes}
    for n in words:
        mesh.deliver("ROUTE", n, "What is your code word? Say just that word, in your own pane. (This one is for %s.)" % n)
    slept = time.time()
    time.sleep(20)  # nothing to wait for: the claim is that nothing happens
    check({n: len(turns(n)) for n in lanes} == asleep, "no session had a turn in %d s asleep, with a message waiting" % (time.time() - slept))
    run("sleep", "--status")
    run("wake", FLEET_SLEEP_DIE_AFTER="lifted")
    code, out = run("wake")
    check(code == 0, "a wake that was killed halfway, run again, exits 0")
    for n in words:
        check(wait(lambda: len(turns(n)) > asleep[n] and (idle(n) or n == "big-watch") and count(n, words[n]), n), n + " goes on")
        check(count(n, "(This one is for %s.)" % n) and not any(count(n, "(This one is for %s.)" % x) for x in words if x != n),
              n + " got its own message and no other")
    time.sleep(20)  # again: a second pointer would come now
    for n in words:
        check(turns(n)[-1][1] and count(n, "run peer_inbox to read it (sent") >= 1, n + " was pointed at its inbox")
        with open(BOX + "/state/log/fleet.log") as fh:
            sent = sum("-> %s (inbox + wake" % n in ln or ("-> %s " % n in ln and "send-keys ok" in ln) for ln in fh)
        print("     pointers logged for %s: %d" % (n, sent))
    for n in ("small", "busy"):
        check(len(turns(n)) == asleep[n], n + " had no message, so no turn")
    check({n: mesh.load_roster()[n]["session_id"] for n in lanes} == ids, "each lane goes on in the same conversation")
    for n in words:
        if not check(len(turns(n)) > asleep[n], n + " had a turn after the wake"):
            continue
        b, a = before[n][-1][1], turns(n)[asleep[n]][1]
        check(a < b, "%s: last turn before the sleep read %d tokens, first turn after the wake %d (%d%% less)" % (n, b, a, 100 - 100 * a // b))
    out = run("sleep", "--status")[1]
    check(all("%s: 0 turn(s), 0 tokens" % n in out for n in words), "status: no turns and no tokens while asleep")


try:
    main()
    if FAILED:
        screens()
finally:
    print("processes of this run at its end:")
    mine = ours()
    for pid, cmd in sorted(mine.items()):
        print("   %d %s" % (pid, cmd[:110]))
    subprocess.run(["tmux", "-L", SOCK, "kill-server"], stderr=subprocess.DEVNULL)
    for pid in mine:
        if pid in ours():
            try:
                os.kill(pid, 15)
            except ProcessLookupError:
                pass  # it ended by itself just now
    check(wait(lambda: not ours(), "its processes to end", 30), "none of them is left")
    check(not [p for p in mine if subprocess.run(["ps", "-o", "command=", "-p", str(p)], stdout=subprocess.PIPE, text=True).stdout.strip() == mine[p].strip()],
          "none of them by its number either")
    check(not strays(["big-1", "big-2", "big-3", "big-watch", "big-codex", "big-probe", "small", "busy"]),
          "after: none of these lanes in the machine's real fleet state")
    if FAILED or "--keep" in sys.argv:
        print("kept " + BOX)
    else:
        shutil.rmtree(BOX, ignore_errors=True)
print("%d FAIL" % len(FAILED))
sys.exit(bool(FAILED))

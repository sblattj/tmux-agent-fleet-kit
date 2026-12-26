"""The suite is safe to run beside a live fleet (#646, the local release gate's isolation part).

A static scan of every file under test/ for the ways a test can reach outside its own temp dir and hit the live
fleet, its browser or the human's profile:

  pkill        a `pkill` that is not `pkill -P <pid>` (by parent pid). `pkill -f PATTERN` matches every process on
               the box whose command line holds PATTERN: #638 killed another test file's `sleep 30` that way.
  killall      a `killall NAME`: box-wide by name, always.
  pgrep-kill   a kill fed by `pgrep` or `xargs kill` (the same name-pattern kill in two steps).
  port-9222    the live CDP browser's port. A test uses its own browser on port 0 or a dead port.
  profile      a real browser profile path (the human's everyday profile under Application Support or ~/.config).
  tmux-default a tmux call (the word tmux, or "$REAL"/$TMUX_BIN style), or a wrapper that hands its args to
               tmux ("$@", *args, ["tmux"] + argv), with no -L/-S in a file that does not move the default socket into
               its own TMUX_TMPDIR and drop TMUX; that call reaches the fleet's server.
  browser      a file that names a browser binary (an .app bundle's MacOS binary, `open -a <browser>`) but never a
               profile dir of its own: that launch opens the human's everyday profile.
  tick-shield  a test that runs `fleet tick` with no browser shield (no_host_tick, or FLEET_CDP_URL) in itself or a
               helper it sources or imports: the kit's tick reads the browser on the live port by default (#383).

Comment lines are not scanned. A hit that is safe for a stated reason goes in ALLOW below: the file, the rule, a
piece of the line's own text (not its number, so an edit above it does not move it) and the reason, which must say
why the call cannot reach a process, server or browser the test did not start. An entry that matches no hit fails
too, so the list never outlives the code it excuses. The controls plant one offender per rule in a temp dir and
prove the scan flags each, and that the safe forms (pkill -P, a sandboxed default socket) pass.

Not repeated here: tearing down an own tmux server (test_own_tmux_cleanup.sh), reaping a run's processes
(test_reap_lint.sh), per-user config writes (test_env_isolation.py), the host roles.toml (test_host_roles_isolation.sh),
the keychain flag on own-profile launches (test_browser_launch_flags.py). run_all.py drops TMUX and every FLEET_*.
"""
# own-tmux: a lint, starts no tmux server (names kill-server only as text in planted fixtures)
import os
import re
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
SKIP_DIRS = {"__pycache__", "node_modules", ".git"}
SKIP_EXT = {".md", ".txt", ".json", ".jsonl", ".tsv", ".html", ".css", ".svg", ".png", ".jpg", ".gif", ".toml",
            ".yaml", ".yml", ".pyc", ".log", ".patch", ".diff"}
PORT = "92" + "22"  # spelled in two parts so this file is not its own hit

SH_START = r"(?:^|[\s;&|(`{]|\$\()"
RULES = [
    ("pkill", re.compile(SH_START + r"pkill\s+-|[\"']pkill[\"']")),
    ("killall", re.compile(SH_START + r"killall\s|[\"']killall[\"']")),
    ("pgrep-kill", re.compile(r"\bpgrep\b.*\bkill\b|\bxargs\s+(?:-\S+\s+)*kill\b")),
    ("port-9222", re.compile(r"(?<![0-9])" + PORT + r"(?![0-9])")),
    ("profile", re.compile(r"Library/Application Support/(?:Helium|Google|Chromium|BraveSoftware|Microsoft Edge"
                           r"|net\.imput)|\.config/(?:google-chrome|chromium|helium|BraveSoftware)|Helium-CDP")),
]
PKILL_BY_PARENT = re.compile(r"pkill\s+-P\b|[\"']pkill[\"']\s*,\s*[\"']-P[\"']")
TMUX_SUBCMD = (r"(?:kill-server|kill-session|new-session|new-window|send-keys|list-sessions|list-windows|list-panes"
               r"|has-session|split-window|capture-pane|display-message|set-option|show-options|attach|ls)\b")
# command position only: a line start, after ; & | ( { ` $( or then/do/else/exec/env, so prose naming a tmux
# subcommand inside a string is not a call. "$REAL" / $TMUX_BIN style calls of the real binary count too.
SH_CMD = r"(?:^\s*|[;&|({`]\s*|\$\(\s*|\b(?:then|do|else|exec|env(?:\s+-u\s+\S+|\s+[A-Za-z_]+=\S+)*)\s+)"
TMUX_SH = re.compile(SH_CMD + r"(?:tmux|\"?\$\{?[A-Za-z_]*(?:TMUX|REAL)[A-Za-z_]*\}?\"?)\s+(?:-f\s+\S+\s+)?"
                     + TMUX_SUBCMD)
TMUX_PY = re.compile(r"[\"']tmux[\"']\s*,\s*[\"'](?:-f[\"']\s*,\s*[\"'][^\"']*[\"']\s*,\s*[\"'])?" + TMUX_SUBCMD)
TMUX_WRAP = re.compile(r"(?:\btmux|\"\$\{?[A-Za-z_]*TMUX[A-Za-z_]*\}?\")\s+(?:-f\s+\S+\s+)?\"\$@\""
                       r"|[\"']tmux[\"']\s*\]\s*\+|[\"']tmux[\"']\s*,\s*\*")
BROWSER_BIN = re.compile(r"\.app/Contents/MacOS/|\bopen\s+(?:-\S+\s+)*-a\s+\"?(?:Helium|Google Chrome|Chromium|Brave)")
OWN_PROFILE = "user-" + "data-dir"  # in two parts: test_browser_launch_flags.py reads a quoted one as a launch
TICK_SH = re.compile(SH_CMD + r"(?:fleet|\"?\$\{?[A-Za-z_]+\}?\"?)\s+tick\b")
TICK_PY = re.compile(r"(?i)(?:fleet|bin)\b[^\n]{0,60}[(\[,]\s*[\"']tick[\"']")
TICK_SHIELD = re.compile(r"\bno_host_tick\b|FLEET_CDP_URL")
SOURCES = re.compile(r"^\. \"(?:\$\(dirname \"\$0\"\)|\$HERE)/([A-Za-z0-9_.-]+\.sh)\"", re.M)
IMPORTS = re.compile(r"^(?:from|import)\s+([A-Za-z_][A-Za-z0-9_]*)", re.M)
SOCKET_FLAG = re.compile(r"(?:^|[\s\"',])-[LS](?:[\s\"',]|$)")
# a file whose default socket is its own: it points TMUX_TMPDIR at a dir it made and drops TMUX (which beats it)
# (code lines only, each half on one line)
SANDBOX_DIR = re.compile(r"\bTMUX_TMPDIR=|[\"']TMUX_TMPDIR[\"']\s*[:\]]")
SANDBOX_DROP = re.compile(r"\bunset[ \t]+(?:[A-Za-z_]+[ \t]+)*TMUX\b|-u[ \t]+TMUX\b|clear=True|pop\([ \t]*[\"']TMUX[\"']|"
                          r"k[ \t]+not[ \t]+in[ \t]+\([ \t]*[\"']TMUX[\"']")

ALLOW = [
    {"file": "test_outbox_refresh.py", "rule": "pkill", "needle": '["pkill", "-f", pat]',
     "reason": "#638: pat is marker_pattern(), the whole command line ^sleep N.<pid>$ of this file's own sleep; the "
               "self-test beside it proves a foreign sleep and a shell naming the marker are never matched"},
    {"file": "test_outbox_refresh.py", "rule": "pkill", "needle": '["pkill", "-f", marker_pattern(mine)]',
     "reason": "#638 self-test cleanup: the same whole-line pid marker, so only the sleep this test started"},
    {"file": "test_lifecycle.sh", "rule": "pkill", "needle": 'pkill -f "${OS:?}/launch/run.sh"',
     "reason": "the pattern is this run's own mktemp dir ($OS=$T/otherfleet), and :? refuses an empty one, so it "
               "can only match wrappers the test started from that dir"},
    {"file": "test_lifecycle.sh", "rule": "pkill", "needle": 'pkill -f "${FLEET_STATE:?}/launch/run.sh"',
     "reason": "FLEET_STATE is this run's own mktemp state dir, and :? refuses an empty one (an empty one would "
               "have matched every live lane wrapper's /launch/run.sh)"},
    {"file": "test_auth_githost_step.py", "rule": "pkill", "needle": '["pkill", "-f", fleet]',
     "reason": "fleet is the path of a stub script the test wrote into its own mkdtemp dir under self.st, so the "
               "pattern names only that stub"},
    {"file": "test_migration_engine.py", "rule": "pkill", "needle": '["pkill", "-f", "^sleep " + re.escape(mark) + "$"]',
     "reason": "mark is 31.<pid>, matched as the whole command line (anchored, dot escaped), so only the sleep this "
               "test's driver exec'd; the unanchored form also matched a foreign sleep 31.<pid><more digits>"},
    {"file": "test_tmux_guard_private_socket.sh", "rule": "pkill", "needle": 'pkill -f "$T/wrap"',
     "reason": "the pattern is the wrapper dir inside this run's own mktemp dir $T, so only a hung wrapper it started"},
    {"file": "test_launch_node_path.sh", "rule": "pgrep-kill", "needle": 'pgrep -f "^sleep [789]$$\\$"',
     "reason": "the whole command line ^sleep [789]<this shell's pid>$, a marker only this test's stub CLI sleeps on"},
    {"file": "test_browse.sh", "rule": "port-9222", "needle": '"http://127.0.0.1:' + PORT + '"',
     "reason": "the default endpoint inside a stub cdp-toolkit the test writes; the stub exits with an error unless "
               "the base is the test's own CDP_STUB_URL, and it opens no connection"},
    {"file": "test_watch_call_capture.py", "rule": "port-9222", "needle": PORT,
     "reason": "a port number in config dicts read by fake_http(), which answers from a table and opens no socket; "
               "the check under test is pointed at that fake, never at a browser"},
    {"file": "no_host_tick.py", "rule": "port-9222", "needle": PORT + "), cdp-toolkit's lease files",
     "reason": "docstring prose naming the port the shield moves a tick away from; the code sets FLEET_CDP_URL to "
               "a dead port 1"},
    {"file": "test_show_html.sh", "rule": "port-9222", "needle": "! grep -q " + PORT + ' "$1"/argv.*',
     "reason": "asserts the fake browser's recorded argv never names the port; a grep over files in the test's own "
               "mktemp dir that opens no connection"},
    {"file": "test_bootstrap_tools.py", "rule": "port-9222", "needle": 'assertIn("' + PORT + '", p.stdout)',
     "reason": "the port number in what fleet-cdp-browser --check prints; --check exits before any connection or "
               "launch, and the app is an empty dir the test made"},
    {"file": "desks_layout_common.sh", "rule": "tmux-default", "needle": '"$LAYOUT_REAL_TMUX" "$@"',
     "reason": "a pass-through shim the test puts ahead of tmux; the args are the kit's own call, which names the "
               "test's private -L socket, and the file unsets TMUX"},
    {"file": "test_desks_layout_recovery.sh", "rule": "tmux-default", "needle": '"$LAYOUT_REAL_TMUX" "$@"',
     "reason": "the same pass-through shim: it forwards the kit's own call, which names the test's private -L "
               "socket, and the file unsets TMUX"},
    {"file": "test_ui_app.py", "rule": "tmux-default", "needle": '["tmux"] + list(argv), env=self.env',
     "reason": "self.env puts test/stubs/tmux-ui first on PATH (ui_harness.UiCase), so this runs the stub tmux "
               "that answers from a fixture, never a server"},
    {"file": "test_ui_tmux.py", "rule": "tmux-default", "needle": 'return subprocess.run([FLEET, "ui", "tmux"] + list(args)',
     "reason": "self.env puts the test's own STUB_TMUX first on PATH, which only records its argv to TMUX_LOG and "
               "exits; every test asserts the calls landed in that log, so no server is reached (#959)"},
    {"file": "test_show.sh", "rule": "tmux-default", "needle": "tmux set-option allow-passthrough on",
     "reason": "text, not a call: a line of the fake chafa the test writes (run only under the test's pane shim, "
               "which drops it) and the log lines and dry-run output it greps for"},
    {"file": "release_gate_linux_guest.sh", "rule": "pkill", "needle": 'pkill -KILL -s "$(cat "$f")"',
     "reason": "#646 #874 Linux leg reap (TAFK_GATE_REAP=1): orb runs this script inside the isolated OrbStack machine "
               "(--isolated --isolate-network, no route to the Mac), by the session ids of the gate's own run dirs"},
    {"file": "desk_trim_home.sh", "rule": "pkill", "needle": 'pkill -KILL -u "$user"',
     "reason": "#920: runs only when a USER is given; the one caller that gives one, desk_trim_vm.py, runs this script "
               "through orb inside the isolated throwaway machine, for that machine's own user. The host test "
               "(test_desk_trim_vm.py) gives none, so it never gets here"},
    {"file": "test_state_guard.py", "rule": "tmux-default", "needle": '("$TMUX", py("import fleet_rows, subprocess',
     "reason": "the kit's own check must refuse this bare call: TMUX names the test's throwaway server, TMUX_TMPDIR is its "
            "own folder, and the tmux first on PATH is a stub that only logs"},
    {"file": "desk_trim_vm_tools.py", "rule": "tmux-default", "needle": 'os.execv(real_tmux(), ["tmux"] + args)',
     "reason": "#920: the stand-in passes on a call a lane made in its own pane, in the throwaway machine or in the "
               "test's temp home; that pane's TMUX is the test's private -L server, never the fleet's"},
    {"file": "test_desk_trim_vm_guest.py", "rule": "tmux-default", "needle": '("fleet tmux guard: refused',
     "reason": "#920: text, not a call: a refusal line handed to guard_of(), which only matches it against patterns"},
    {"file": "test_bootstrap_windows.sh", "rule": "port-9222", "needle": 'CDP_PORT=9222 CDP_BROWSER_APP=edge',
     "reason": '#928: the Windows starter test runs bootstrap.ps1 under pwsh against a fake wsl and greps the files it writes; 9222 is text it expects in them, and no step connects to a port'},
    {"file": "test_bootstrap_windows.sh", "rule": "port-9222", "needle": 'remote-debugging-port=9222 --remote-debugging-address=127.0.0.1',
     "reason": '#928: the Windows starter test runs bootstrap.ps1 under pwsh against a fake wsl and greps the files it writes; 9222 is text it expects in them, and no step connects to a port'},
    {"file": "test_bootstrap_windows.sh", "rule": "port-9222", "needle": 'Linux reaches the browser at http://127.0.0.1:9222',
     "reason": '#928: the Windows starter test runs bootstrap.ps1 under pwsh against a fake wsl and greps the files it writes; 9222 is text it expects in them, and no step connects to a port'},
    {"file": "test_bootstrap_windows.sh", "rule": "port-9222", "needle": "sed 's/9222/9333/g'",
     "reason": '#928: the Windows starter test runs bootstrap.ps1 under pwsh against a fake wsl and greps the files it writes; 9222 is text it expects in them, and no step connects to a port'},
]


def is_comment(line):
    s = line.lstrip()
    return s.startswith("#") or s.startswith("//")


def scan_text(name, text):
    """[(rule, lineno, line)] for one file's text."""
    hits = []
    lines = text.splitlines()
    code = "\n".join(x for x in lines if not is_comment(x))
    sandboxed = bool(SANDBOX_DIR.search(code) and SANDBOX_DROP.search(code))
    for i, line in enumerate(lines, 1):
        if is_comment(line):
            continue
        for rule, rx in RULES:
            if not rx.search(line):
                continue
            if rule == "pkill" and PKILL_BY_PARENT.search(line) and not re.search(r"pkill\s+-[^P]", line):
                continue
            hits.append((rule, i, line))
        if sandboxed or SOCKET_FLAG.search(line) or "kill_own_tmux" in line:
            continue
        if TMUX_SH.search(line) or TMUX_PY.search(line) or TMUX_WRAP.search(line):
            hits.append(("tmux-default", i, line))
    if OWN_PROFILE not in code:
        hits += [("browser", i, x) for i, x in enumerate(lines, 1) if not is_comment(x) and BROWSER_BIN.search(x)]
    return hits


def with_helpers(root, rel, seen=None):
    """The file's text plus every helper it sources (sh) or imports (py, a module or a package) from its own dir."""
    seen = set() if seen is None else seen
    path = os.path.join(root, rel)
    if rel in seen or not os.path.isfile(path):
        return ""
    seen.add(rel)
    try:
        with open(path, encoding="utf-8") as fh:
            text = fh.read()
    except (UnicodeDecodeError, OSError):
        return ""
    base = os.path.dirname(rel)
    more = [os.path.join(base, x) for x in SOURCES.findall(text)]
    for m in IMPORTS.findall(text):
        more.append(os.path.join(base, m + ".py"))
        pkg = os.path.join(root, base, m)
        if os.path.isdir(pkg):
            more += [os.path.join(base, m, f) for f in sorted(os.listdir(pkg)) if f.endswith(".py")]
    return text + "".join("\n" + with_helpers(root, x, seen) for x in more)


def tick_hits(root, rel, text):
    """A test_/eval_ file that runs `fleet tick` with no browser shield in reach: one hit per tick line."""
    name = os.path.basename(rel)
    if not (name.startswith("test_") or name.startswith("eval_")):
        return []
    rx = TICK_PY if name.endswith(".py") else TICK_SH
    lines = [(i, x) for i, x in enumerate(text.splitlines(), 1) if not is_comment(x) and rx.search(x)]
    if not lines or TICK_SHIELD.search(with_helpers(root, rel)):
        return []
    return [("tick-shield", i, x) for i, x in lines]


def scan_tree(root, skip=()):
    out = []
    for d, dirs, files in os.walk(root):
        dirs[:] = sorted(x for x in dirs if x not in SKIP_DIRS)
        for f in sorted(files):
            path = os.path.join(d, f)
            rel = os.path.relpath(path, root)
            if rel in skip or os.path.splitext(f)[1] in SKIP_EXT:
                continue
            try:
                with open(path, encoding="utf-8") as fh:
                    text = fh.read()
            except (UnicodeDecodeError, OSError):
                continue
            out += [(rel, rule, n, line) for rule, n, line in scan_text(rel, text) + tick_hits(root, rel, text)]
    return out


def judge(hits, allow):
    """(offenders, problems): hits no entry excuses, and entries that are malformed or excuse nothing."""
    problems, used = [], set()
    for k, e in enumerate(allow):
        if len(str(e.get("reason", "")).split()) < 6:
            problems.append("allow entry %s/%s has no real reason (say why it cannot reach the live fleet)"
                            % (e.get("file"), e.get("rule")))
    offenders = []
    for rel, rule, n, line in hits:
        ok = [k for k, e in enumerate(allow) if e["file"] == rel and e["rule"] == rule and e["needle"] in line
              and len(str(e.get("reason", "")).split()) >= 6]
        if ok:
            used.update(ok)
        else:
            offenders.append("%s:%d [%s] %s" % (rel, n, rule, line.strip()[:160]))
    for k, e in enumerate(allow):
        if k not in used:
            problems.append("stale allow entry, it excuses no hit: %s [%s] %r" % (e["file"], e["rule"], e["needle"]))
    return offenders, problems


class IsolationGuardTest(unittest.TestCase):
    def test_no_test_reaches_the_live_fleet_browser_or_profile(self):
        hits = scan_tree(HERE, skip={os.path.basename(__file__)})
        offenders, problems = judge(hits, ALLOW)
        self.assertEqual(offenders, [], "tests that can reach the live fleet (fix them, or allow one with a "
                                        "reason):\n  " + "\n  ".join(offenders))
        self.assertEqual(problems, [], "\n  ".join(problems))

    def test_the_scan_sees_the_known_safe_sites(self):
        """A control that must pass: the scan still finds the allowed sites (a scan that finds nothing proves nothing)."""
        hits = scan_tree(HERE, skip={os.path.basename(__file__)})
        files = {(rel, rule) for rel, rule, _, _ in hits}
        for e in ALLOW:
            self.assertIn((e["file"], e["rule"]), files)


class Controls(unittest.TestCase):
    PLANTED = {
        "pkill": 'pkill -f "sleep 30"\n',
        "killall": "killall sleep\n",
        "pgrep-kill": 'for p in $(pgrep -f fleet); do kill "$p"; done\n',
        "port-9222": 'curl -s http://127.0.0.1:%s/json/list\n' % PORT,
        "profile": 'ls "$HOME/Library/Application Support/Helium/Default"\n',
        "tmux-default": "tmux kill-server\n",
        "browser": 'open -g -a "Helium" http://127.0.0.1:8080/\n',
    }

    def test_a_socketless_wrapper_is_flagged(self):
        for body in ('tm() { tmux "$@"; }\n', 'tm() { "$REAL_TMUX" "$@"; }\n'):
            with self.subTest(body=body):
                offenders, _ = judge(scan_tree(self.plant({"test_wrap.sh": body})), [])
                self.assertEqual(len(offenders), 1, offenders)
        for body in ('def tm(*a):\n    return subprocess.run(["tmux", *a])\n',
                     'def tm(a):\n    return subprocess.run(["tmux"] + list(a))\n'):
            with self.subTest(body=body):
                offenders, _ = judge(scan_tree(self.plant({"test_wrap.py": body})), [])
                self.assertEqual(len(offenders), 1, offenders)
        offenders, _ = judge(scan_tree(self.plant({"test_wrap.sh": 'tm() { tmux -L "$SOCK" "$@"; }\n'})), [])
        self.assertEqual(offenders, [], "a wrapper on its own -L socket is safe")

    def test_a_browser_launch_needs_its_own_profile(self):
        launch = 'B=/Applications/Helium.app/Contents/MacOS/Helium\n"$B" --headless=new about:blank\n'
        offenders, _ = judge(scan_tree(self.plant({"test_b.sh": launch})), [])
        self.assertEqual(len(offenders), 1, offenders)
        own = launch.replace("--headless=new", "--headless=new --" + OWN_PROFILE + '="$T/p"')
        offenders, _ = judge(scan_tree(self.plant({"test_b.sh": own})), [])
        self.assertEqual(offenders, [])

    def test_a_tick_needs_a_browser_shield_in_reach(self):
        d = self.plant({"test_tick.sh": '. "$(dirname "$0")/t_common.sh"\nout=$("$FLEET" tick --json)\n',
                        "t_common.sh": "T=$(mktemp -d)\n"})
        offenders, _ = judge(scan_tree(d), [])
        self.assertEqual([o.split("[")[1].split("]")[0] for o in offenders], ["tick-shield"])
        with open(os.path.join(d, "t_common.sh"), "a") as fh:
            fh.write('. "$(dirname "$0")/no_host_tick.sh"; no_host_tick "$T"\n')
        offenders, _ = judge(scan_tree(d), [])
        self.assertEqual(offenders, [], "a shield in a sourced helper counts")
        d = self.plant({"test_tick.py": "from tpkg import h\nsubprocess.run([FLEET, \"tick\"])\n"})
        os.mkdir(os.path.join(d, "tpkg"))
        offenders, _ = judge(scan_tree(d), [])
        self.assertEqual(len(offenders), 1, offenders)
        with open(os.path.join(d, "tpkg", "h.py"), "w") as fh:
            fh.write('ENV = {"FLEET_CDP_URL": "http://127.0.0.1:1"}\n')
        offenders, _ = judge(scan_tree(d), [])
        self.assertEqual(offenders, [], "a shield in an imported package counts")

    def test_sandbox_halves_must_be_code_on_one_line(self):
        for body in ("unset X\nY=1\nexport TMUX_TMPDIR=$T\ntmux kill-server\n",  # unset X, never TMUX
                     "# unset TMUX\nexport TMUX_TMPDIR=$T\ntmux kill-server\n",  # the drop only in a comment
                     "unset TMUX\n# TMUX_TMPDIR=$T\ntmux kill-server\n"):  # the dir only in a comment
            with self.subTest(body=body):
                offenders, _ = judge(scan_tree(self.plant({"test_half.sh": body})), [])
                self.assertEqual(len(offenders), 1, offenders)

    def plant(self, files):
        scratch = tempfile.TemporaryDirectory(prefix="isoguard-")
        self.addCleanup(scratch.cleanup)
        d = scratch.name
        for name, body in files.items():
            with open(os.path.join(d, name), "w") as fh:
                fh.write(body)
        return d

    def test_each_rule_flags_its_planted_offender(self):
        for rule, body in self.PLANTED.items():
            with self.subTest(rule=rule):
                d = self.plant({"test_planted.sh": body})
                offenders, _ = judge(scan_tree(d), [])
                self.assertEqual(len(offenders), 1, offenders)
                self.assertIn("[%s]" % rule, offenders[0])

    def test_python_forms_are_flagged(self):
        body = ('subprocess.run(["pkill", "-f", "sleep 31.%d" % os.getpid()])\n'
                'subprocess.run(["tmux", "-f", "/dev/null", "new-session", "-d"])\n')
        offenders, _ = judge(scan_tree(self.plant({"test_planted.py": body})), [])
        self.assertEqual(sorted(o.split("[")[1].split("]")[0] for o in offenders), ["pkill", "tmux-default"])

    def test_safe_forms_pass(self):
        files = {
            "test_parent.sh": '{ pkill -P "$holder"; kill "$holder"; } 2>/dev/null\n# pkill -f anything (a comment)\n',
            "test_sock.sh": 'tmux -L "own$$" -f /dev/null new-session -d\ntmux -S "$T/s" kill-server\n',
            "test_sandbox.sh": 'unset TMUX TMUX_PANE\nexport TMUX_TMPDIR=$T/base\ntmux kill-server\n',
            "test_sandbox.py": 'env = mock.patch.dict(os.environ, {"TMUX_TMPDIR": d}, clear=True)\n'
                               'subprocess.run(["tmux", "new-session", "-d"])\n',
        }
        offenders, _ = judge(scan_tree(self.plant(files)), [])
        self.assertEqual(offenders, [])

    def test_a_sandbox_needs_both_halves(self):
        """TMUX beats TMUX_TMPDIR, so a file that sets TMUX_TMPDIR but keeps TMUX still reaches the fleet's server."""
        offenders, _ = judge(scan_tree(self.plant({"test_half.sh": "export TMUX_TMPDIR=$T\ntmux kill-server\n"})), [])
        self.assertEqual(len(offenders), 1, offenders)

    def test_the_allow_list_needs_a_reason_and_a_live_hit(self):
        d = self.plant({"test_planted.sh": self.PLANTED["pkill"]})
        hits = scan_tree(d)
        offenders, problems = judge(hits, [{"file": "test_planted.sh", "rule": "pkill", "needle": "pkill", "reason": ""}])
        self.assertEqual(len(offenders), 1, "an entry with no reason excuses nothing")
        self.assertTrue(any("no real reason" in p for p in problems), problems)
        offenders, problems = judge(hits, [{"file": "test_planted.sh", "rule": "pkill", "needle": "pkill",
                                            "reason": "a planted control whose reason has enough words"},
                                           {"file": "test_gone.sh", "rule": "pkill", "needle": "x",
                                            "reason": "an entry for a file that no longer has the hit"}])
        self.assertEqual(offenders, [])
        self.assertTrue(any("stale allow entry" in p and "test_gone.sh" in p for p in problems), problems)


if __name__ == "__main__":
    unittest.main()

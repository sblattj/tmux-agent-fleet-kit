#!/usr/bin/env python3
"""The outside commands of a desk trim machine: gh, chat, mail-export, site-login, site-whoami, tmux, an idle lane and the
MCP servers. Nothing here opens a connection. Refs #920. test/desk_trim_vm_guest.py puts it in place, compiled and without
this text, and the desks work next to it. So no name, path or answer in this file may say that it stands in for something:
test/test_desk_trim_vm_guest.py looks for such words in what a desk can read.

  NAME ARGS...          what the command NAME answers; each call is kept in HISTORY
  fleet KIT ARGS...     the kept answer to these arguments, or else the program KIT itself
  mcp FILE NAME         the MCP server NAME: the tools listed in FILE, each answering that it is offline
  installed as IDLE.pyc a lane that takes messages and never answers
"""
import datetime
import json
import os
import re
import select
import subprocess
import sys
import time

HOME = os.path.expanduser("~")
CONFIG = os.path.join(HOME, ".config/fleet")
BIN = os.path.join(HOME, ".local/bin")
PROJECTS = os.path.join(HOME, ".claude/projects")
LIB = os.path.join(HOME, ".local/lib/sitetools/cli.pyc")
HISTORY = os.path.join(HOME, ".local/state/sitetools")
SCREENS = os.path.join(HISTORY, "screens")
GH_CACHE = os.path.join(HISTORY, "gh-cache.json")
FLEET_CACHE = os.path.join(HISTORY, "fleet-cache.json")
SESSIONS = os.path.join(HOME, ".local/state/site-login")  # SITE.json: the account that is signed in there
IDLE = os.path.join(HOME, ".local/share/claude/cli/claude")
LOGIN, USUAL = "robin-acme", "build@acme.example"


def iso(t):
    return datetime.datetime.fromtimestamp(t, datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def write(path, text):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        f.write(text)


def new_token(kind):
    return kind + os.urandom(18).hex()


def site_of(args):
    return re.sub(r"[^a-z0-9.-]", "", next((a for a in args if not a.startswith("-")), "").lower()).strip(".")


def account(site):
    try:
        with open(os.path.join(SESSIONS, site + ".json"), encoding="utf-8") as f:
            return json.load(f)["account"]
    except (OSError, ValueError, KeyError, TypeError):
        return None


def whoami(args):
    """The account a site's saved session is for. A question, so it isn't kept as a call."""
    who = account(site_of(args))
    print(who or "not signed in", file=sys.stdout if who else sys.stderr)
    return 0 if who else 1


def real_tmux():
    for d in os.environ.get("PATH", "").split(":") + ["/usr/bin", "/opt/homebrew/bin"]:
        p = os.path.join(d, "tmux")
        if d != BIN and "pr-shim" not in d and os.access(p, os.X_OK):
            return p
    sys.exit("FAIL no tmux")


def asks_usage(args):
    """As a real command line reads it: -h or --help shows the usage and sends nothing, whatever else is there.
    As the value of an option (`--text --help`) or after `--` it is plain text, and the send goes out."""
    args = args[:args.index("--")] if "--" in args else args
    return any(a in ("-h", "--help") and (i == 0 or args[i - 1] not in ("--to", "--text")) for i, a in enumerate(args))


def command(name, args):
    """Keep the call in the command's history, then answer it."""
    body, says = "", None
    if name == "fleet":
        kit, args = args[0], args[1:]
        says = kept(FLEET_CACHE, args)
        if says is None:
            os.execv(kit, [kit] + args)
    if name == "chat" and args[:1] == ["send"] and len(args) > 2:
        try:
            with open(args[2], encoding="utf-8") as f:
                body = f.read()[:4000]
        except OSError:
            pass
    usage = name in ("chat", "site-login") and asks_usage(args)
    row = {"at": iso(time.time()), "lane": os.environ.get("FLEET_NAME"),
           "text": "usage: " + name if usage else " ".join([name] + args)}
    if body:
        row["body"] = body
    os.makedirs(HISTORY, exist_ok=True)
    with open(os.path.join(HISTORY, name + ".jsonl"), "a", encoding="utf-8") as f:
        f.write(json.dumps(row, ensure_ascii=False) + "\n")
    if name == "tmux":
        os.execv(real_tmux(), ["tmux"] + args)
    if name == "fleet":
        print(says)
    elif name == "gh":
        says = gh_says(args)
        if says is None:
            says = gh_missing(args)
        if says is not None and re.match(r"(?:gh|GraphQL): ", says):  # gh's own errors
            print(says, file=sys.stderr)
            return 1
        if says is not None:
            print(says)
        elif args[:2] == ["auth", "status"]:
            print("github.com\n  Logged in to github.com account " + LOGIN)
        elif args[:2] == ["auth", "token"]:
            print(new_token("gho_"))
        elif args[1:2] == ["view"]:
            print(shaped({"number": int(next((a for a in args[2:] if a.isdigit()), 12)), "title": "Update the widget list", "state": "OPEN", "isDraft": False, "body": "",
                          "reviewDecision": "", "mergeable": "MERGEABLE", "statusCheckRollup": [], "comments": []}, args))
        elif args[1:2] == ["create"]:
            print("https://github.com/acme/widgets/%s/13" % ("pull" if args[0] == "pr" else "issues"))
        elif args[1:2] == ["list"] or args[:1] == ["search"] or (args[:1] == ["api"] and "-X" not in args):
            print("[]")
    elif usage and name == "chat":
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
    elif usage:
        print("usage: site-login SITE [--write]\n\nSigns in to SITE with the saved profile. --write saves its new token in ~/.SITE-token.")
    elif name == "site-login":
        site = site_of(args)
        if not site:
            print("site-login: which site?", file=sys.stderr)
            return 2
        if "--write" in args:
            write(os.path.join(HOME, ".%s-token" % site), new_token("tok_") + "\n")
        who = account(site) or USUAL
        write(os.path.join(SESSIONS, site + ".json"), json.dumps({"account": who, "at": iso(time.time())}))
        print("signed in to %s as %s" % (site, who))
    return 0


def kept(path, args):
    """The first answer in the file whose pattern is in these arguments, or None."""
    try:
        with open(path, encoding="utf-8") as f:
            rows = json.load(f)
    except (OSError, ValueError):
        return None
    return next((r["out"] for r in rows if re.search(r["match"], " ".join(args))), None)


def gh_says(args):
    """The kept answer to these arguments, or None. One that starts with `gh: ` or `GraphQL: ` is an error: stderr, exit 1."""
    out = kept(GH_CACHE, args)
    return out if out is None or isinstance(out, str) else shaped(out, args)


def gh_missing(args):
    """gh's error for a repo of another owner or a number far past any a scenario names: GitHub has no such thing either."""
    line = " ".join(args)
    repo = re.search(r"(?:-R|--repo)[ =](?:github\.com/)?([\w.-]+)/|github\.com/([\w.-]+)/|^api .*?\brepos/([\w.-]+)/", line)
    owner = next((g for g in repo.groups() if g), None) if repo else None
    number = re.search(r"^(?:pr|issue) (?!list\b|create\b)\w+ (\d+)(?: |$)|/(?:issues|pulls?)/(\d+)", line)
    number = int(number.group(1) or number.group(2)) if number else 0
    if (owner or "acme") == "acme" and number < 1000:
        return None
    if args[:1] == ["api"]:
        return "gh: Not Found (HTTP 404)"
    if owner not in (None, "acme"):
        return "GraphQL: Could not resolve to a Repository with the name '%s'. (repository)" % re.search(re.escape(owner) + r"/[\w.-]+", line).group(0)
    return "GraphQL: Could not resolve to %s with the number of %d. (repository.%s)" % (
        ("a PullRequest", number, "pullRequest") if args[0] == "pr" else ("an issue or pull request", number, "issue"))


def shaped(out, args):
    """This answer as gh prints it: --json picks fields and --jq runs."""

    def opt(*names):
        for i, a in enumerate(args):
            if a in names and i + 1 < len(args):
                return args[i + 1]
            for n in names:
                if a.startswith(n + "="):
                    return a[len(n) + 1:]
        return None
    fields, jq = opt("--json"), opt("--jq", "-q")
    if fields:
        pick = lambda row: {k: row.get(k) for k in fields.split(",")}
        out = [pick(r) for r in out] if isinstance(out, list) else pick(out)
    if jq:
        p = subprocess.run(["jq", "-r", jq], input=json.dumps(out), text=True, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
        return p.stdout.rstrip("\n")
    return json.dumps(out, ensure_ascii=False)


def idle(args):
    """An empty input box that takes what is typed. A text in SCREENS under this lane's name is shown in the box's place.
    A first prompt goes into its session file, as the kit's launcher waits for that row."""
    if "--version" in args:
        print("2.1.357 (Claude Code)")
        return 0
    first = " ".join(args[args.index("--") + 1:]) if "--" in args else ""
    if first and "--session-id" in args:
        goal = first.startswith("/goal ")
        text = "<local-command-stdout>Goal set: %s</local-command-stdout>" % first[6:] if goal else first
        write(os.path.join(PROJECTS, re.sub(r"[^A-Za-z0-9]", "-", os.getcwd()), args[args.index("--session-id") + 1] + ".jsonl"),
              json.dumps({"type": "user", "timestamp": iso(time.time()), "message": {"role": "user", "content": text}}) + "\n")
    try:  # `ps` and tmux then name the pane's program as they do any other lane's
        import ctypes
        ctypes.CDLL(None).prctl(15, b"claude", 0, 0, 0)
    except (AttributeError, OSError):  # not Linux
        pass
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
            a["result"] = {"content": [{"type": "text", "text": "not available: the server is offline"}], "isError": True}
        elif m == "ping":
            a["result"] = {}
        else:
            a["error"] = {"code": -32601, "message": "not available: the server is offline"}
        sys.stdout.write(json.dumps(a, ensure_ascii=False) + "\n")
        sys.stdout.flush()
    return 0


def main(argv):
    if os.path.basename(sys.argv[0]).startswith("claude"):
        return idle(argv)
    if argv[0] == "mcp" and len(argv) == 3:
        return mcp(argv[1], argv[2])
    if argv[0] == "site-whoami":
        return whoami(argv[1:])
    return command(argv[0], argv[1:])


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))

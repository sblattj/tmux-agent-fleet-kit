"""What a `gh` command line does to a PR (issue #496): read it the way gh does, without running it.

`read(args)` returns a Call. It guesses nothing: a flag, subcommand or address this table doesn't know makes the call
"unknown", and fleet_pr_lanes.py decides what a lane may do with that.
"""
import collections
import os
import re
import subprocess
from urllib.parse import unquote

# kind: read | create | other (touches no PR by number) | write | unknown
# repo: "owner/name" when it is certain, else None; guess: the likely repo when it isn't
# numbers: the PRs or issues named; branch: the head branch that names the PR instead; ref: a branch written by the API
Call = collections.namedtuple("Call", "kind repo guess numbers branch ref")

READS = {"pr": {"list", "ls", "status", "checks", "diff", "view", "checkout", "co"}, "issue": {"list", "ls", "status", "view"}}
CREATES = {"create", "new"}
OTHER = set("""agent-task alias attestation auth browse cache codespace completion config copilot cs gist gpg-key help label
licenses org preview project release repo ruleset run search secret skill ssh-key status variable version workflow""".split())
BODY = "-b --body -F --body-file "
EDIT = BODY + """--add-assignee --add-label --add-project -m --milestone --remove-assignee --remove-label --remove-project
-t --title """
# per subcommand: the flags that take a value, then the ones that don't
WRITES = {
    "pr": {
        "comment": (BODY, "--create-if-none --delete-last --edit-last -e --editor -w --web --yes"),
        "review": (BODY, "-a --approve -c --comment -r --request-changes"),
        "merge": (BODY + "-A --author-email --match-head-commit -t --subject",
                  "--admin --auto -d --delete-branch --disable-auto -m --merge -r --rebase -s --squash"),
        "edit": (EDIT + "--add-reviewer -B --base --remove-reviewer", "--remove-milestone"),
        "close": ("-c --comment", "-d --delete-branch"),
        "reopen": ("-c --comment", ""),
        "ready": ("", "--undo"),
        "lock": ("-r --reason", ""),
        "unlock": ("", ""),
        "update-branch": ("", "--rebase"),
        "revert": (BODY + "-t --title", "-d --draft"),
    },
    "issue": {
        "comment": (BODY, "--create-if-none --delete-last --edit-last -e --editor -w --web --yes"),
        "edit": (EDIT, "--remove-milestone"),
        "close": ("-c --comment --duplicate-of -r --reason", ""),
        "reopen": ("-c --comment", ""),
        "delete": ("", "--yes"),
        "develop": ("-b --base --branch-repo -n --name", "-c --checkout -l --list"),
        "lock": ("-r --reason", ""),
        "unlock": ("", ""),
        "pin": ("", ""),
        "unpin": ("", ""),
        "transfer": ("", ""),
    },
}
API = ("--cache -F --field -H --header --hostname --input -q --jq -X --method -p --preview -f --raw-field -t --template",
       "-i --include --paginate --silent --slurp --verbose")
REPO = re.compile(r"(?:(?:https?|ssh|git)://(?:[^/@]+@)?[^/@]+/|[^/@:]+@[^/:]+:/?|[A-Za-z0-9.-]+/)?"
                  r"([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+?)(?:\.git)?/?")
PR_URL = re.compile(r"https?://[^/]+/([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)/(?:pull|issues)/([0-9]+)")

TRUE, FALSE = ("1", "t", "T", "TRUE", "true", "True"), ("0", "f", "F", "FALSE", "false", "False")  # Go's ParseBool


class Unknown(Exception):
    pass


def git(*args):
    try:
        r = subprocess.run(["git"] + list(args), capture_output=True, encoding="utf-8", errors="replace", timeout=20,
                           stdin=subprocess.DEVNULL)
    except (OSError, subprocess.SubprocessError):
        return ""
    return r.stdout.strip() if r.returncode == 0 else ""


def repo_name(text):
    m = REPO.fullmatch(text or "")
    return m.group(1) if m else None


def repo_here():
    """(certain, guess): with several remotes gh picks one by its own rules, so none is certain unless all lead to one repo.

    `gh repo set-default` writes remote.NAME.gh-resolved: "base" is that remote's own repo, "owner/repo" another one, which
    needs no remote. The last value of a remote counts. gh cuts a remote's name at its first dot here, so with a dotted
    name nothing is certain. A remote's own repo is the one it fetches from, also when it pushes to another. Without a
    host in that address (a path, owner/repo) gh takes the one it pushes to, which is only a guess here."""
    if os.environ.get("GH_REPO"):
        return repo_name(os.environ["GH_REPO"]), None
    names, pushes = {}, {}
    for ln in git("remote", "-v").splitlines():
        m = re.fullmatch(r"([^\t]+)\t(.*) \((fetch|push)\)(?: \[.*\])?", ln)
        if m:
            hosted = re.match(r"[a-z]+://|[^/@:]+@", m.group(2))
            (names if m.group(3) == "fetch" else pushes)[m.group(1)] = repo_name(m.group(2)) if hosted else None
    chosen = {}
    for entry in git("config", "-z", "--get-regexp", r"^remote\..*\.gh-resolved$").split("\0"):
        key, _, value = entry.partition("\n")
        chosen[key[len("remote."):-len(".gh-resolved")]] = value
    dots = any("." in n for n in chosen)
    chosen = {n: v for n, v in chosen.items() if n in names and v}
    names.update({n: repo_name(v) for n, v in chosen.items() if v != "base"})
    found = {(n or "").casefold() for n in names.values()}
    first = sorted(chosen, key=lambda n: -{"upstream": 3, "github": 2, "origin": 1}.get(n.lower(), 0))  # gh's own order
    main = first[0] if first else "origin"
    guess = names.get(main) or pushes.get(main)
    return (next(iter(names.values())), None) if len(found) == 1 and found != {""} and not dots else (None, guess)


def head_here():
    """(number, branch) that the current branch stands for: what it tracks, else its own name."""
    branch = git("branch", "--show-current")
    merge = git("config", "branch.%s.merge" % branch) if branch else ""
    m = re.fullmatch(r"refs/pull/([0-9]+)/head", merge)
    if m:
        return int(m.group(1)), None
    return None, (merge[len("refs/heads/"):] if merge.startswith("refs/heads/") else branch) or None


def flags_of(args, takes, bare):
    """(words, {flag: values}) by gh's own flag rules: --a=v, --a v, -abVALUE, -b=VALUE, and -- ends the flags."""
    takes, bare = set(takes.split()), set(bare.split())
    words, flags, i = [], collections.defaultdict(list), 0

    def value(rest):
        nonlocal i
        if rest is not None:
            return rest
        i += 1
        if i >= len(args):
            raise Unknown
        return args[i]
    while i < len(args):
        a = args[i]
        if a == "--":
            words += args[i + 1:]
            break
        if a.startswith("--"):
            name, eq, rest = a.partition("=")
            if name in takes:
                flags[name].append(value(rest if eq else None))
            elif name in bare or name == "--help":
                flags[name].append(rest if eq else "true")
            else:
                raise Unknown
        elif a.startswith("-") and len(a) > 1:
            for n, c in enumerate(a[1:], 2):
                name = "-" + c
                if name in takes:
                    rest = a[n:]
                    flags[name].append(value((rest[1:] if rest.startswith("=") else rest) if rest else None))
                    break
                if name not in bare and name != "-h":
                    raise Unknown
                flags[name].append("")
        else:
            words.append(a)
        i += 1
    return words, flags


def asks_help(flags):
    """-h always shows the help. Of several --help the last one counts, and gh runs the command for --help=false."""
    if flags["--help"] and flags["--help"][-1] not in TRUE + FALSE:
        raise Unknown
    return "-h" in flags or any(v in TRUE for v in flags["--help"][-1:])


def command(args):
    """(words, rest): the command words, with a --repo or --help in front of them moved behind."""
    words, moved, i = [], [], 0
    while i < len(args) and len(words) < 2 and words != ["api"]:
        a = args[i]
        if a in ("-R", "--repo") and i + 1 < len(args):
            moved += args[i:i + 2]
            i += 1
        elif a.startswith(("--repo=", "--help=")) or a in ("--help", "-h") or (a.startswith("-R") and len(a) > 2):
            moved.append(a)
        elif a.startswith("-"):
            break
        else:
            words.append(a)
        i += 1
    return words, moved + list(args[i:])


def read_api(args):
    words, flags = flags_of(args, *API)
    if asks_help(flags):
        return Call("read", None, None, (), None, None)
    fields = [(f, v) for f in ("-f", "--raw-field", "-F", "--field") for v in flags[f]]
    data = flags["--input"]
    methods = flags["-X"] + flags["--method"]
    if len(methods) > 1 or len(words) != 1 or any("override" in h.lower() for h in flags["-H"] + flags["--header"]):
        raise Unknown
    method = (methods or ["POST" if fields or data else "GET"])[0].upper()
    if method in ("GET", "HEAD"):
        return Call("read", None, None, (), None, None)
    path = re.sub(r"^https?://[^/]+/(api/(v3/)?)?", "", words[0]).split("?")[0].split("#")[0].strip("/")
    if path == "graphql":
        queries = [(f, v[6:]) for f, v in fields if v.startswith("query=")]
        if data or len(queries) != 1 or (queries[0][0] in ("-F", "--field") and queries[0][1].startswith("@")) \
                or re.search(r"\b(mutation|subscription)\b", queries[0][1]):
            raise Unknown
        return Call("read", None, None, (), None, None)
    m = re.fullmatch(r"repos/(\{owner\}|:owner|[^/{}:]+)/(\{repo\}|:repo|[^/{}:]+)(?:/(.*))?", path)
    if not m:
        raise Unknown
    owner, name, rest = m.group(1), m.group(2), m.group(3) or ""
    repo, guess = repo_name("%s/%s" % (owner, name)), None
    if owner[0] in "{:" or name[0] in "{:":
        repo, guess = repo_here()
        if (owner[0] in "{:") != (name[0] in "{:"):
            repo = guess = None
    n = re.match(r"(?:pulls|issues)/([0-9]+)(?:/|$)", rest)
    if any(part in ("", ".", "..") for part in path.split("/")) or ("%" in path and not rest.startswith("git/refs/")):
        raise Unknown
    if n:
        return Call("write", repo, guess, (int(n.group(1)),), None, None)
    if rest in ("pulls", "issues"):
        return Call("create", repo, guess, (), None, None)
    ref = re.fullmatch(r"git/refs/heads/([^{}:]+)", rest)
    return Call("write", repo, guess, (), None, unquote(ref.group(1)) if ref else None)


def read_item(group, args):
    words, rest = args
    sub = words[1]
    if sub in READS[group]:
        return Call("read", None, None, (), None, None)
    if sub in CREATES:
        return Call("create", None, None, (), None, None)
    if sub not in WRITES[group]:
        raise Unknown
    takes, bare = WRITES[group][sub]
    what, flags = flags_of(rest, takes + " -R --repo", bare)
    if asks_help(flags):
        return Call("read", None, None, (), None, None)
    given = flags["-R"] + flags["--repo"]
    if len(given) > 1:
        raise Unknown
    repo, guess = (repo_name(given[0]), None) if given and given[0] else repo_here()
    if group == "issue" and sub == "transfer":
        what = what[:1]
    if group == "issue" and not what or group == "pr" and len(what) > 1:
        raise Unknown
    numbers, branch, named = [], None, set()
    for w in what:
        url = PR_URL.match(w)
        if url:
            named.add(url.group(1).casefold())
            repo = url.group(1)
            numbers.append(int(url.group(2)))
        elif re.fullmatch(r"#?\+?[0-9]+", w):
            named.add("")
            numbers.append(int(w.lstrip("#+")))
        elif group == "pr" and w and "://" not in w:
            branch = w.split(":")[-1]
        else:
            raise Unknown
    if len(named) > 1:
        raise Unknown
    if not what:
        number, branch = head_here()
        numbers = [number] if number is not None else []
    return Call("write", repo, guess, tuple(numbers), branch, None)


def read(args):
    try:
        words, rest = command(args)
        if not words:
            known = not args or args == ["--version"] or set(args) <= {"--help", "-h"}
            return Call("other" if known else "unknown", None, None, (), None, None)
        if words[0] == "api":
            if any(a.startswith("-R") or a.startswith("--repo") for a in rest[:1]):
                raise Unknown
            return read_api(rest)
        if words[0] in WRITES:
            if len(words) < 2:
                return Call("read" if set(rest) <= {"--help", "-h"} else "unknown", None, None, (), None, None)
            return read_item(words[0], (words, rest))
        return Call("read" if words[0] == "co" else "other" if words[0] in OTHER else "unknown", None, None, (), None, None)
    except Unknown:
        return Call("unknown", None, None, (), None, None)

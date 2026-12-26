"""roles.toml `pr_merge_check` (issue #1110, off by default): a PR lane needs the human's grant for a PR before it merges it.

lib/fleet_role_guard.py asks `look()` about each shell command of a worker lane, on Claude and Codex. On, a PR lane's
`gh pr merge` (with --admin or --auto too), the same through `gh api`, and a `git push` to the base branch of a PR it
owns are refused unless `fleet pr-grant` holds an active grant for that PR. Off or absent, nothing past the setting is read.

A PR lane is a shared PR lane or a lane on a pr-loop goal. A worker with a goal of its own, such as a release lane, is
never one, also when it owns a PR. A lane whose goal can't be read is one when it owns an open PR.

This is an accident guard: it reads the command's text (lib/fleet_shell_read.py). README "PR lanes" lists what it can't see.
"""
import contextlib
import functools
import json
import os
import re
import subprocess
import time

import fleet_pr_gh as gh
from fleet_shell_read import CLOSE, OPEN, TOKEN, commands

KEY = "pr_merge_check"
MARK = "built-in: %s is on" % KEY
UNKNOWN = "$"  # a branch or repo that the text doesn't say
EVERY = "*"  # every branch
# Claude stops this hook after 10 s. A grant read can wait about 5 s on a locked database, a gh lookup as long as we let it.
START, GRANT_BY, DONE_BY = time.monotonic(), 3.5, 8
MAYBE = re.compile(r"\bpush\b|merge|enqueue|refs?/|updateref", re.I)
MERGEISH = re.compile(r"merge|enqueue|refs?/|updateref", re.I)
TRUNKS = ("main", "master", "develop", "dev", "trunk")
GIT_VALUED = ("--git-dir", "--work-tree", "--namespace", "--exec-path", "-c")
PUSH_VALUED = ("-o", "--push-option", "--receive-pack", "--exec", "--repo")
PR_MUTATION = re.compile(r"mergePullRequest|enablePullRequestAutoMerge|enqueuePullRequest")
REF_MUTATION = re.compile(r"mergeBranch|updateRefs?\b")
PATCHES = ("log", "-p", "--no-merges", "--no-color", "--no-ext-diff", "--format=commit %H")
MERGE_VALUED = ("-m", "--message", "-F", "--file", "--strategy", "-X", "--strategy-option", "--into-name", "--onto", "--exec")
TOO_SLOW = "git took too long to answer; try again, or push in a command of its own"
WRITE_IT_OUT = "it can't tell which %s this is; write it out, as in `%s`"


class CantTell(Exception):
    pass


# ---------------------------------------------------------------- the setting and the lane

def setting():
    """(on, note): note says why a value that is there but wrong counts as off."""
    import fleet_roles as R
    try:
        with open(R.path(), encoding="utf-8") as f:
            values, findings, _ = R.read(f.read())
    except FileNotFoundError:
        return False, None
    except Exception as e:  # noqa: BLE001 - a hook that breaks blocks every command on Codex
        return False, "%s is off: roles.toml can't be read (%s)" % (KEY, e)
    on = values.get(KEY) == "on"
    bad = ["line %s: %s" % (e.line, e.why) for e in findings if KEY in str(e.key)]
    return on, "%s is %s: roles.toml %s (fleet roles check)" % (KEY, "on" if on else "off", "; ".join(bad)) if bad else None


def spent():
    return time.monotonic() - START


def run_git(*args, text=None):
    """git's CompletedProcess, inside the time this check has."""
    if spent() > DONE_BY:
        raise CantTell(TOO_SLOW)
    try:
        return subprocess.run(["git", *args], capture_output=True, encoding="utf-8", errors="replace",
                              timeout=max(0.1, DONE_BY - spent()), **({"input": text} if text else {"stdin": subprocess.DEVNULL}))
    except subprocess.TimeoutExpired:
        raise CantTell(TOO_SLOW)


def git(*args, text=None):
    """What git prints, "" when it fails."""
    r = run_git(*args, text=text)
    return r.stdout.strip() if r.returncode == 0 else ""


def ask_gh(*args):
    """gh's JSON answer, or None."""
    try:
        r = subprocess.run(["gh", *args], capture_output=True, text=True, timeout=max(0.1, min(6, DONE_BY - spent())),
                           stdin=subprocess.DEVNULL)
        return json.loads(r.stdout) if r.returncode == 0 else None
    except (OSError, subprocess.SubprocessError, ValueError):
        return None


class Lane:
    def __init__(self, name):
        import fleet_pr_lanes
        self.name, self.lanes, self.grants = name, fleet_pr_lanes, {}

    @functools.cached_property
    def rows(self):
        """The open GitHub PRs this lane owns. Only those can have a grant."""
        L = self.lanes
        try:
            rows = L.registry()["loops"]
        except L.Held as e:
            raise CantTell(str(e))
        return {k: r for k, r in rows.items() if r["lane"] == self.name and r.get("state") != "done"
                and L.call_host(r) == "github"}

    def is_pr_lane(self):
        if self.name in self.lanes.SHARED.values():
            return True
        own = self.lanes.own_goal(self.name)
        return bool(self.rows) if own is None else not own

    def grant(self, key):
        if key not in self.grants:
            if spent() > GRANT_BY:
                raise CantTell("reading the grants took too long; try again")
            self.grants[key] = self.lanes.grant_facts(key)["state"]
        return self.grants[key]


@functools.lru_cache(maxsize=None)
def open_prs(repo):
    """{number: (base, head)} from GitHub. The registry keeps no base branch."""
    found = ask_gh("pr", "list", "-R", repo, "--state", "open", "--limit", "1000", "--json", "number,baseRefName,headRefName")
    try:
        return {p["number"]: (p["baseRefName"], p["headRefName"]) for p in found}
    except (KeyError, TypeError):
        pass
    raise CantTell("it can't read which branch the open PRs of %s merge into (gh pr list failed); try again" % repo)


# ---------------------------------------------------------------- what a command does

@contextlib.contextmanager
def inside(place, repo=None):
    """Run in the command's directory. In "/" git finds no repo, so an unknown directory names none."""
    was = os.environ.get("GH_REPO")
    try:
        before = os.getcwd()
    except OSError:  # a lane that removed its own worktree
        before = "/"
    try:
        os.chdir(place or "/")
        if repo:
            os.environ["GH_REPO"] = repo
        yield
    finally:
        os.chdir(before)
        if repo:
            os.environ.pop("GH_REPO")
            if was is not None:
                os.environ["GH_REPO"] = was


class Dirs:
    """Where a command line is and which branch each worktree is on, as it goes. A `cd` ends with its subshell; a
    checkout doesn't."""

    def __init__(self, cwd):
        self.place, self.last, self.stack, self.outer = cwd, None, [], []
        self.heads, self.before = {}, {}  # worktree: the branch this line put it on, and the one before that
        self.made, self.tops = {}, {}  # a worktree this line adds: a directory of its repo that is there already
        self.new = set()  # directories this line makes

    def open(self):
        self.outer.append((self.place, self.last, list(self.stack)))

    def close(self):
        self.place, self.last, self.stack = self.outer.pop()

    def added(self, place):
        return next((m for m in self.made if place and (place + "/").startswith(m + "/")), None)

    def repo_dir(self, place):
        """A directory to run git in for PLACE."""
        place = self.made.get(self.added(place), place)
        while place and not os.path.isdir(place):
            place = os.path.dirname(place)
        return place

    def tree(self, place):
        if self.added(place):
            return self.added(place)
        if place not in self.tops:
            with inside(self.repo_dir(place)):
                top = git("rev-parse", "--show-toplevel") if place else None
            self.tops[place] = os.path.realpath(top) if top else place
        return self.tops[place]

    def head(self, place):
        """The branch PLACE is on, "" for none, `$` when that can't be known."""
        if place is None:
            return UNKNOWN
        if self.tree(place) in self.heads:
            return self.heads[self.tree(place)]
        with inside(self.repo_dir(place)):
            return git("branch", "--show-current") or ""

    def switch(self, place, branch):
        self.before[self.tree(place)], self.heads[self.tree(place)] = self.head(place), branch

    def path(self, place, to):
        """The directory TO names from PLACE, or None when the text doesn't say or it isn't there."""
        to = os.path.expanduser(to)
        if "$" in to or (place is None and not os.path.isabs(to)):
            return None
        new = os.path.normpath(os.path.join(place or "/", to))
        return new if os.path.isdir(new) or self.added(new) or new in self.new else None

    def cd(self, ws):
        to = next((w for w in ws[1:] if w == "-" or not w.startswith("-")), None)
        was = self.place
        if ws[0] == "popd" or (ws[0] == "pushd" and to is None):
            self.place = self.stack.pop() if self.stack else None
            if ws[0] == "pushd":
                self.stack.append(was)
        else:
            if ws[0] == "pushd":
                self.stack.append(was)
            self.place = self.last if to == "-" else self.path(was, to or "~")
        self.last = was


def git_words(raw, dirs):
    """(words from the git subcommand on, directory)."""
    place = dirs.place
    i = next((n for n, w in enumerate(raw) if os.path.basename(w) == "git"), len(raw)) + 1
    while i < len(raw) and raw[i].startswith("-"):
        if raw[i] == "-C" and i + 1 < len(raw):
            place = dirs.path(place, raw[i + 1])
        elif raw[i].startswith("--git-dir"):
            place = None
        i += 2 if raw[i] in GIT_VALUED + ("-C",) else 1
    return raw[i:], place


def checked_out(args, before):
    """The branch that `git checkout|switch ARGS` goes to, "" for none, or None when it only touches files."""
    if "--" in args:
        return None
    for i, a in enumerate(args):
        m = re.match(r"-[qftdlm]*[bBcC](.*)|--orphan$", a)
        if m and (m.group(1) or i + 1 < len(args)):
            return m.group(1) or args[i + 1]
    names = [a for a in args if a == "-" or not a.startswith("-")]
    if len(names) != 1:  # none, or files of another branch
        return None
    name = names[0]
    if name == "-":
        return before or git("rev-parse", "--abbrev-ref", "@{-1}") or UNKNOWN
    if name in ("HEAD", "@"):  # stays where it is
        return None
    if "$" in name:
        return UNKNOWN
    if "-t" in args or "--track" in args:
        return name.partition("/")[2] or name
    if git("for-each-ref", "--format=%(refname)", "refs/heads/" + name, "refs/remotes/*/" + name):
        return name
    if os.path.exists(name) or git("ls-files", "--", name):
        return None
    # a commit or tag is no branch; any other name is a branch this line fetches or makes first
    return "" if git("rev-parse", "-q", "--verify", name + "^{commit}") else name


def new_worktree(args, place):
    """(directory, branch) that `git worktree add ARGS` makes, or None."""
    names, branch, i = [], None, 0
    while i < len(args):
        if args[i] in ("-b", "-B", "--reason"):
            branch = args[i + 1] if args[i] != "--reason" and i + 1 < len(args) else branch
            i += 1
        elif not args[i].startswith("-"):
            names.append(args[i])
        i += 1
    if not names or place is None or "$" in names[0]:
        return None
    path = os.path.normpath(os.path.join(place, os.path.expanduser(names[0])))
    return path, branch or (names[1] if len(names) > 1 else os.path.basename(path))


def push_targets(args, here):
    """(remote or None, [(source, branch written)]) of a `git push`, or None when it writes no branch."""
    words, every, tags, delete, remote, i = [], False, False, False, None, 0
    while i < len(args):
        a = args[i]
        if a == "--":
            words += args[i + 1:]
            break
        if a == "--dry-run" or re.match(r"-[^-o]*n", a):
            return None
        every = every or a in ("--all", "--branches", "--mirror")
        tags = tags or a == "--tags"
        delete = delete or a == "--delete" or bool(re.match(r"-[^-o]*d", a))
        if a.startswith("--repo="):
            remote = a[len("--repo="):]
        elif a in PUSH_VALUED:
            i += 1
            remote = args[i] if a == "--repo" and i < len(args) else remote
        elif not a.startswith("-"):
            words.append(a)
        i += 1
    remote, specs = (words[0], words[1:]) if words else (remote, [])
    if every:
        return remote, [("", EVERY)]
    if not specs:
        if tags or not here:
            return None
        if here == UNKNOWN:
            return remote, [("", UNKNOWN)]
        usual = git("for-each-ref", "--format=%(push:remotename) %(push:lstrip=3)", "refs/heads/" + here).split(" ")
        same = len(usual) == 2 and usual[1] and remote in (None, usual[0])
        return remote, [(here, usual[1] if same else here)]
    out, skip = [], False
    for spec in specs:
        if skip or spec == "tag":  # `git push origin tag v1`
            skip = not skip
            continue
        spec = spec.lstrip("+")
        src, colon, dst = spec.partition(":")
        if spec == ":" or "*" in dst:
            out.append(("", EVERY))
            continue
        dst = dst if colon else src
        src = "" if delete else here if src in ("HEAD", "@") else src
        dst = re.sub(r"^refs/heads/|^heads/", "", dst)
        dst = here if dst in ("HEAD", "@") else dst
        if not dst.startswith("refs/"):
            out.append((src, UNKNOWN if not dst or "$" in dst else dst))
    return remote, out


def pushed_repo(remote, here):
    """owner/name on a host, None for a plain path, UNKNOWN when the text or the repo doesn't say."""
    if remote is None:
        remote = git("config", "branch.%s.pushRemote" % here) or git("config", "remote.pushDefault") \
            or git("config", "branch.%s.remote" % here) or "origin"
    if "$" in remote:
        return UNKNOWN
    url = remote if ":" in remote or "/" in remote else git("remote", "get-url", "--push", remote)
    if not url:
        return UNKNOWN
    if ":" not in url or url.startswith("file:"):
        return None
    path = re.sub(r"^(\w+://)?([^/@]*@)?[^/:]+(:\d+(?=/))?[:/]+", "", url).strip("/")
    if path.count("/") > 1:  # a GitHub repo is owner/name
        return None
    alias = re.fullmatch(r"[^/:@]+:/*([^/:]+/[^/:]+?)(\.git)?/*", url)  # a host name of ~/.ssh/config
    return gh.repo_name(url) or (alias.group(1) if alias else UNKNOWN)


def named_pr(call, branch, bare, lane):
    """The key of the PR a gh command names."""
    if call.repo and "$" not in call.repo:
        if bare and branch:  # the current branch, which this command line changed before
            call = call._replace(numbers=(), branch=branch)
        if len(call.numbers) == 1:
            return "%s#%d" % (call.repo, call.numbers[0])
        if call.branch and call.branch != UNKNOWN and "$" not in call.branch:
            mine = [k for k, r in lane.rows.items() if r.get("branch") == call.branch
                    and k.rsplit("#", 1)[0].casefold() == call.repo.casefold()]
            found = mine or ["%s#%d" % (call.repo, n) for n, (_, head) in open_prs(call.repo).items() if head == call.branch]
            if len(found) == 1:
                return found[0]
    raise CantTell(WRITE_IT_OUT % ("PR", "gh pr merge NUMBER -R OWNER/REPO"))


def pr_of_node(node):
    query = "query($i:ID!){node(id:$i){... on PullRequest{number repository{nameWithOwner}}}}"
    try:
        pr = ask_gh("api", "graphql", "-f", "query=" + query, "-f", "i=" + node)["data"]["node"]
        return "%s#%d" % (pr["repository"]["nameWithOwner"], pr["number"])
    except (KeyError, TypeError):
        raise CantTell(WRITE_IT_OUT % ("PR", "gh pr merge NUMBER -R OWNER/REPO"))


def gh_act(args, branch, lane):
    """("merge", PR key), ("write", repo, source, branch written) or None."""
    try:
        words, rest = gh.command(args)
        if words[:2] == ["pr", "merge"]:
            takes, bare = gh.WRITES["pr"]["merge"]
            named, flags = gh.flags_of(rest, takes + " -R --repo", bare)
            if gh.asks_help(flags) or flags["--disable-auto"]:
                return None
            return "merge", named_pr(gh.read(args), branch, not named, lane)
        if words[:1] != ["api"]:
            return None
        named, flags = gh.flags_of(rest, *gh.API)
        if gh.asks_help(flags) or not named:
            return None
    except gh.Unknown:
        raise CantTell(WRITE_IT_OUT % ("PR", "gh pr merge NUMBER -R OWNER/REPO"))
    fields = [v for f in ("-f", "--raw-field", "-F", "--field") for v in flags[f]]
    values = dict(v.split("=", 1) for v in fields if "=" in v)
    method = (flags["-X"] + flags["--method"] + ["POST" if fields or flags["--input"] else "GET"])[0].upper()
    path = re.sub(r"^https?://[^/]+/(api/(v3/)?)?", "", named[0]).split("?")[0].strip("/")
    if path == "graphql":
        text = values.get("query", "")
        text = re.sub(r'"(\\.|[^"\\])*"', '""', text)  # a comment that mentions a merge
        if not re.search(r"\bmutation\b", text):
            return None
        if PR_MUTATION.search(text):
            nodes = set(re.findall(r"\bPR_[A-Za-z0-9_-]+", " ".join(fields)))
            return "merge", pr_of_node(nodes.pop() if len(nodes) == 1 else "")
        return ("write", UNKNOWN, "", UNKNOWN) if REF_MUTATION.search(text) else None
    m = re.fullmatch(r"repos/(.+?)/(pulls/([^/]+)/merge|merges|git/refs/heads/(.+))", path)
    if not m or method in ("GET", "HEAD"):
        return None
    certain, _guess = gh.repo_here() if re.search(r"[{:]", m.group(1)) else (gh.repo_name(m.group(1)), None)
    if m.group(3):
        number = m.group(3)
        return "merge", named_pr(gh.Call("write", certain, None, (int(number),) if number.isdigit() else (), None, None),
                                 None, False, lane)
    target = gh.unquote(m.group(4)) if m.group(4) else values.get("base", UNKNOWN)
    return "write", certain or UNKNOWN, values.get("sha") or values.get("head") or "", UNKNOWN if "$" in target else target


# ---------------------------------------------------------------- the answer

def lands(row, src):
    """Does pushing SRC land this PR: its branch by name, or its last known commit is in it?"""
    if not src or "$" in src:
        return False
    head = row.get("headSha")
    if row.get("branch") == src:
        return True
    if not head:
        return False
    return run_git("merge-base", "--is-ancestor", head, src).returncode == 0


def named(row, src):
    return bool(row.get("branch")) and (src == row["branch"] or src.endswith("/" + row["branch"]))


def patch_ids(text):
    return {line.split()[0] for line in git("patch-id", "--stable", text=text).splitlines()} if text else set()


def base_ref(repo, target):
    """The remote branch TARGET of REPO, as last fetched, or ""."""
    for ref in git("for-each-ref", "--format=%(refname)", "refs/remotes/*/" + target).splitlines():
        if repo == UNKNOWN or (pushed_repo(ref[len("refs/remotes/"):-len(target) - 1], "") or "").casefold() == repo.casefold():
            return ref
    return ""


def commits(tip, base):
    """The patch ids of TIP's commits that BASE doesn't have. A squash or a pick keeps the change, not the commit's id."""
    return patch_ids(git(*PATCHES, tip, "--not", base))


def changes(row, base):
    """The patch ids of a PR: its commits, and all of it as one squash, as last seen and as they are here now."""
    b, found = row.get("branch"), set()
    refs = git("for-each-ref", "--format=%(objectname)", "refs/heads/" + b, "refs/remotes/*/" + b).splitlines() if b else []
    for tip in {row.get("headSha"), *refs} - {None}:
        found |= commits(tip, base) | patch_ids(git("diff", "--no-color", "--no-ext-diff", base + "..." + tip))
    return found


def merged_here(words):
    """What `git merge|cherry-pick|rebase|pull|reset --hard WORDS` brings into the branch."""
    names, i = [], 1
    while i < len(words):
        if words[i] in MERGE_VALUED or (words[i] in ("-s", "-x") and words[0] != "cherry-pick"):
            i += 1
        elif not words[i].startswith("-"):
            names.append(words[i])
        i += 1
    if words[0] == "pull":
        names = [n.split(":")[0].lstrip("+") for n in names[1:]]
    return [n.split("..")[-1].lstrip(".") or "HEAD" for n in names]


def ungranted_base(repo, src, target, lane, merged=()):
    """The PR of this lane whose base branch this writes without a grant, or None."""
    mine = {k: r for k, r in lane.rows.items()
            if repo == UNKNOWN or k.rsplit("#", 1)[0].casefold() == (repo or "").casefold()}
    if not mine:
        return None
    if target == UNKNOWN:
        raise CantTell(WRITE_IT_OUT % ("branch", "git push origin HEAD:BRANCH"))
    if target not in TRUNKS and any(r.get("branch") == target for r in mine.values()):
        return None  # its own branch, also when another PR is stacked on it
    if all([lane.grant(k) == "active" for k in mine]):  # a list: every grant is read before the slow lookup
        return None
    onto = {}
    for k, r in mine.items():
        name, number = k.rsplit("#", 1)
        base = open_prs(name).get(int(number), (None,))[0]
        if base and target in (base, EVERY):
            onto[k] = r
    left = [k for k in sorted(onto) if lane.grant(k) != "active"]
    if not left:
        return None
    sources = [src, *merged]
    landed = {k for k, r in onto.items() if any(named(r, s) or lands(r, s) for s in sources)}
    if landed.intersection(left):
        return next(k for k in left if k in landed)
    base = base_ref(repo, target) if len(left) < len(onto) else ""
    pushed = set().union(*(commits(s, base) for s in sources if s and "$" not in s)) if base else set()
    if pushed:  # every commit has to be from a PR with a grant
        rest = pushed.difference(*(changes(r, base) for k, r in onto.items() if k not in left))
        whose = next((k for k in left if rest & changes(onto[k], base)), None) if rest else None
        if whose:
            return whose
        if rest and landed:
            raise CantTell("this pushes %d commit(s) that it can't match to a PR with a grant; land that PR alone, as in "
                           "`gh pr merge NUMBER -R OWNER/REPO`" % len(rest))
        landed = landed or not rest
    if landed and any("$" in s or not (git("rev-parse", "-q", "--verify", s + "^{commit}") or any(named(r, s) for r in onto.values()))
                      for s in merged):
        raise CantTell(WRITE_IT_OUT % ("branch", "git merge BRANCH"))
    return None if landed else left[0]


def how_to_grant(key, state, lane):
    if state.startswith("unreadable"):
        return "fix that first (fleet pr-grant status %s)" % key
    if state in ("stopped", "closed"):
        return "the human ended it, so don't ask again; leave this merge to the human"
    row = next((r for k, r in lane.rows.items() if k.casefold() == key.casefold()), {"host": "github"})
    return ("only the human can grant it, for this one PR: ask DECIDE with decision_open and exactly %s. After the yes run "
            "`fleet pr-grant grant %s --call QN`, then this again" % (lane.lanes.grant_call(key, row), key))


def answer(ws, place, dirs):
    """What `$(git branch --show-current)`, `$(git rev-parse --show-toplevel)` or `$(pwd)` prints."""
    return (dirs.tree(place) if ws[-1] == "--show-toplevel" else place if ws[0] == "pwd" else dirs.head(place)) or UNKNOWN


def pr_branch(args, lane):
    """The branch that `gh pr checkout ARGS` goes to, when the lane's own row says."""
    named, repo, i = [], None, 0
    while i < len(args):
        if args[i] in ("-R", "--repo", "-b", "--branch"):
            if args[i] in ("-b", "--branch"):
                return args[i + 1] if i + 1 < len(args) else UNKNOWN
            repo = args[i + 1] if i + 1 < len(args) else None
            i += 1
        elif not args[i].startswith("-"):
            named.append(args[i])
        i += 1
    url = re.fullmatch(r"https?://[^/]+/([^/]+/[^/]+)/pull/(\d+)/?", named[0]) if len(named) == 1 else None
    repo, number = url.groups() if url else (repo or gh.repo_here()[0], named[0] if len(named) == 1 else None)
    if repo and number:
        for k, r in lane.rows.items():
            if k.casefold() == ("%s#%s" % (repo, number)).casefold():
                return r.get("branch") or UNKNOWN
    return UNKNOWN


def refusal(acts, cwd, lane):
    dirs, printed, merged, fetched, reset = Dirs(cwd), {}, [], [], None

    def fill(words):
        return [TOKEN.sub(lambda m: printed.get(m.group(), UNKNOWN), w) for w in words]

    for act in acts:
        if act in (OPEN, CLOSE):
            dirs.open() if act == OPEN else dirs.close()
            continue
        raw, ws = fill(act.raw), fill(act.ws)
        if ws[0] in ("cd", "pushd", "popd"):
            dirs.cd(ws)
        elif ws[0] == "git":
            words, place = git_words(raw, dirs)
            if act.token:
                printed[act.token] = answer(ws, place, dirs)
            with inside(dirs.repo_dir(place)):
                if words[:1] in (["checkout"], ["switch"]):
                    to = checked_out(words[1:], dirs.before.get(dirs.tree(place)))
                    if to is not None:
                        dirs.switch(place, to)
                added = new_worktree(words[2:], place) if words[:2] == ["worktree", "add"] else None
                if added:
                    dirs.made[added[0]] = dirs.repo_dir(place)
                    dirs.heads[added[0]] = added[1]
                if words[:1] == ["fetch"]:
                    fetched = [w.split(":")[0].lstrip("+") for w in words[1:] if not w.startswith("-")][1:]
                if words[:1] == ["reset"] and "--hard" in words:  # drops what the branch had
                    merged, reset = [], dirs.head(place)
                if words[:1] in (["merge"], ["cherry-pick"], ["rebase"], ["pull"]) or (words[:1] == ["reset"] and "--hard" in words):
                    for name in merged_here(words):
                        merged += (fetched or [UNKNOWN]) if name == "FETCH_HEAD" else [name]
                here = dirs.head(place) if words[:1] == ["push"] else None
                pushed = push_targets(words[1:], here) if words[:1] == ["push"] else None
                if pushed:
                    repo = pushed_repo(pushed[0], here)
                    for src, target in pushed[1]:
                        key = ungranted_base(repo, "" if merged and src == reset else src, target, lane, merged)
                        if key:
                            return key, "push to the branch %s merges into" % key
        elif ws[0] == "gh":
            with inside(dirs.repo_dir(dirs.place), fill([act.repo])[0] if act.repo else None):
                now = dirs.heads.get(dirs.tree(dirs.place))
                did = gh_act(ws[1:], UNKNOWN if now == "" else now, lane)
                if did and did[0] == "merge" and lane.grant(did[1]) != "active":
                    return did[1], "merge %s" % did[1]
                key = ungranted_base(*did[1:], lane) if did and did[0] == "write" else None
                if key:
                    return key, "write to the branch %s merges into" % key
                if ws[1:3] in (["pr", "checkout"], ["pr", "co"]):
                    dirs.switch(dirs.place, pr_branch(ws[3:], lane))
        elif ws[0] == "mkdir" and dirs.place:
            for w in ws[1:]:
                if not w.startswith("-") and "$" not in w:
                    made = os.path.normpath(os.path.join(dirs.place, os.path.expanduser(w)))
                    while made not in dirs.new and not os.path.isdir(made):  # -p makes the parents too
                        dirs.new.add(made)
                        made = os.path.dirname(made)
        elif act.token:
            printed[act.token] = answer(ws, dirs.place, dirs)
    return None


def look(command, cwd=None):
    """(why the calling lane may not run this command or None, a note about a bad setting or None)."""
    name = os.environ.get("FLEET_NAME")
    if not name or not MAYBE.search(command):
        return None, None
    on, note = setting()
    if not on and not note:
        return None, None
    try:
        acts = list(commands(command))
        if not any((a.ws[0] == "gh" and MERGEISH.search(" ".join(a.ws))) or (a.ws[0] == "git" and "push" in a.ws)
                   for a in acts if a not in (OPEN, CLOSE)):
            return None, None
        lane = Lane(name)
        if not lane.is_pr_lane():
            return None, None
        if not on:
            return None, note
        if not cwd:
            with contextlib.suppress(OSError):
                cwd = os.getcwd()
        gh.git = git  # its git calls share the time limit too
        hit = refusal(acts, cwd, lane)
        if not hit:
            return None, note
        state = lane.grant(hit[0])
        return "%s: a PR lane may not %s without the human's grant. Grant: %s; %s" % (
            MARK, hit[1], state, how_to_grant(hit[0], state, lane)), note
    except CantTell as e:
        return ("%s: refused, %s" % (MARK, e) if on else None), note
    except Exception as e:  # noqa: BLE001 - on, a check that broke must not read as a yes
        return ("%s: refused, the check failed (%s: %s)" % (MARK, type(e).__name__, e) if on else None), note

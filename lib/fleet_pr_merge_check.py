"""roles.toml `pr_merge_check` (issue #1110, off by default): a PR lane needs the human's grant for a PR before it merges it.

lib/fleet_role_guard.py asks `look()` about each shell command of a worker lane, on Claude and Codex. On, a PR lane's
`gh pr merge` (with --admin or --auto too), the same through `gh api`, and a `git push` to the base branch of a PR it
owns are refused unless `fleet pr-grant` holds an active grant for that PR. Off or absent, nothing past the setting is read.

A PR lane is a shared PR lane or a lane on a pr-loop goal. A worker with a goal of its own, such as a release lane, is
never one, also when it owns a PR. A lane whose goal can't be read is one when it owns an open PR.

This is an accident guard: it reads the command's text. README "PR lanes" lists what it can't see.
"""
import contextlib
import functools
import json
import os
import re
import subprocess

import fleet_pr_gh as gh

KEY = "pr_merge_check"
MARK = "built-in: %s is on" % KEY
UNKNOWN = "$"  # a branch or repo that the text doesn't say
EVERY = "*"  # every branch
MERGEISH = re.compile(r"merge|enqueue|refs?/|updateref", re.I)
TRUNKS = ("main", "master", "develop", "dev", "trunk")
GIT_VALUED = ("--git-dir", "--work-tree", "--namespace", "--exec-path", "-c")
PUSH_VALUED = ("-o", "--push-option", "--receive-pack", "--exec", "--repo")
PR_MUTATION = re.compile(r"mergePullRequest|enablePullRequestAutoMerge|enqueuePullRequest")
REF_MUTATION = re.compile(r"mergeBranch|updateRefs?\b")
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


class Lane:
    def __init__(self, name):
        import fleet_pr_lanes
        self.name, self.lanes = name, fleet_pr_lanes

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
        return self.lanes.grant_facts(key)["state"]


@functools.lru_cache(maxsize=None)
def open_prs(repo):
    """{number: (base, head)} from GitHub. The registry keeps no base branch."""
    try:
        r = subprocess.run(["gh", "pr", "list", "-R", repo, "--state", "open", "--limit", "1000", "--json",
                            "number,baseRefName,headRefName"], capture_output=True, text=True, timeout=6,
                           stdin=subprocess.DEVNULL)
        if r.returncode == 0:
            return {p["number"]: (p["baseRefName"], p["headRefName"]) for p in json.loads(r.stdout)}
    except (OSError, subprocess.SubprocessError, ValueError, KeyError, TypeError):
        pass
    raise CantTell("it can't read which branch the open PRs of %s merge into (gh pr list failed); try again" % repo)


# ---------------------------------------------------------------- what a command does

@contextlib.contextmanager
def inside(place, repo=None):
    """Run in the command's directory. In "/" git finds no repo, so an unknown directory names none."""
    before, was = os.getcwd(), os.environ.get("GH_REPO")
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


def moved(place, path):
    """The directory after `cd PATH`, or None when the text doesn't say or it isn't there yet."""
    if "$" in path or "`" in path or path == "-":
        return None
    path = os.path.expanduser(path)
    if not os.path.isabs(path):
        if place is None:
            return None
        path = os.path.join(place, path)
    return path if os.path.isdir(path) else None


def git_words(raw, place):
    """(words from the git subcommand on, directory)."""
    i = next((n for n, w in enumerate(raw) if os.path.basename(w) == "git"), len(raw)) + 1
    while i < len(raw) and raw[i].startswith("-"):
        if raw[i] == "-C" and i + 1 < len(raw):
            place = moved(place, raw[i + 1])
        elif raw[i].startswith("--git-dir"):
            place = None
        i += 2 if raw[i] in GIT_VALUED + ("-C",) else 1
    return raw[i:], place


def checked_out(args, now):
    """The branch after `git checkout|switch ARGS`; `now` when it only touches files."""
    if "--" in args:
        return now
    for i, a in enumerate(args):
        if a in ("-b", "-B", "-c", "-C") and i + 1 < len(args):
            return args[i + 1]
    name = next((a for a in args if a == "-" or not a.startswith("-")), None)
    if name is None:
        return now
    if name == "-" or "$" in name or "`" in name:
        return UNKNOWN
    known = gh.git("for-each-ref", "--format=%(refname)", "refs/heads/" + name, "refs/remotes/*/" + name)
    return name if known else now


def push_targets(args, branch):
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
    here = branch or gh.git("branch", "--show-current")
    if not specs:
        if tags or not here:
            return None
        if here == UNKNOWN:
            return remote, [("", UNKNOWN)]
        usual = gh.git("for-each-ref", "--format=%(push:remotename) %(push:lstrip=3)", "refs/heads/" + here).split(" ")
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
        dst = here if dst in ("HEAD", "@") else re.sub(r"^refs/heads/|^heads/", "", dst)
        if not dst.startswith("refs/"):
            out.append((src, UNKNOWN if not dst or "$" in dst or "`" in dst else dst))
    return remote, out


def pushed_repo(remote, branch):
    """owner/name on a host, None for a plain path, UNKNOWN when the text or the repo doesn't say."""
    if remote is None:
        here = branch or gh.git("branch", "--show-current")
        remote = gh.git("config", "branch.%s.pushRemote" % here) or gh.git("config", "remote.pushDefault") \
            or gh.git("config", "branch.%s.remote" % here) or "origin"
    if "$" in remote or "`" in remote:
        return UNKNOWN
    url = remote if ":" in remote or "/" in remote else gh.git("remote", "get-url", "--push", remote)
    if not url:
        return UNKNOWN
    return gh.repo_name(url) if ":" in url else None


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
        r = subprocess.run(["gh", "api", "graphql", "-f", "query=" + query, "-f", "i=" + node], capture_output=True,
                           text=True, timeout=6, stdin=subprocess.DEVNULL)
        pr = json.loads(r.stdout)["data"]["node"]
        return "%s#%d" % (pr["repository"]["nameWithOwner"], pr["number"])
    except (OSError, subprocess.SubprocessError, ValueError, KeyError, TypeError):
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
        text = " ".join(fields)
        if not re.search(r"\bmutation\b", text):
            return None
        if PR_MUTATION.search(text):
            nodes = set(re.findall(r"\bPR_[A-Za-z0-9_-]+", text))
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
    try:
        return subprocess.run(["git", "merge-base", "--is-ancestor", head, src], stdin=subprocess.DEVNULL, timeout=6,
                              stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL).returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


def ungranted_base(repo, src, target, lane):
    """The PR of this lane whose base branch this writes without a grant, or None."""
    mine = {k: r for k, r in lane.rows.items()
            if repo == UNKNOWN or k.rsplit("#", 1)[0].casefold() == (repo or "").casefold()}
    if not mine:
        return None
    if target == UNKNOWN:
        raise CantTell(WRITE_IT_OUT % ("branch", "git push origin HEAD:BRANCH"))
    if target not in TRUNKS and any(r.get("branch") == target for r in mine.values()):
        return None  # its own branch, also when another PR is stacked on it
    if all(lane.grant(k) == "active" for k in mine):
        return None
    onto = {}
    for k, r in mine.items():
        name, number = k.rsplit("#", 1)
        base = open_prs(name).get(int(number), (None,))[0]
        if base and target in (base, EVERY):
            onto[k] = r
    landed = [k for k, r in onto.items() if lands(r, src)]
    return next((k for k in sorted(landed or onto) if lane.grant(k) != "active"), None)


def how_to_grant(key, state, lane):
    if state.startswith("unreadable"):
        return "fix that first (fleet pr-grant status %s)" % key
    if state in ("stopped", "closed"):
        return "the human ended it, so don't ask again; leave this merge to the human"
    row = next((r for k, r in lane.rows.items() if k.casefold() == key.casefold()), {"host": "github"})
    return ("only the human can grant it, for this one PR: ask DECIDE with decision_open and exactly %s. After the yes run "
            "`fleet pr-grant grant %s --call QN`, then this again" % (lane.lanes.grant_call(key, row), key))


def refusal(acts, cwd, lane):
    place, branch = cwd, None
    for raw, ws in acts:
        if ws[0] == "cd":
            place, branch = moved(place, ws[1] if len(ws) > 1 else "~"), None
        elif ws[0] == "git":
            words, there = git_words(raw, place)
            now = branch if there == place else None
            with inside(there):
                if words[:1] in (["checkout"], ["switch"]) and there == place:
                    branch = checked_out(words[1:], branch)
                pushed = push_targets(words[1:], now) if words[:1] == ["push"] else None
                if pushed:
                    repo = pushed_repo(pushed[0], now)
                    for src, target in pushed[1]:
                        key = ungranted_base(repo, src, target, lane)
                        if key:
                            return key, "push to the branch %s merges into" % key
        elif ws[0] == "gh":
            env = [w[len("GH_REPO="):] for w in raw if w.startswith("GH_REPO=")]
            with inside(place, env[-1] if env else None):
                act = gh_act(ws[1:], branch, lane)
                if act and act[0] == "merge" and lane.grant(act[1]) != "active":
                    return act[1], "merge %s" % act[1]
                key = ungranted_base(*act[1:], lane) if act and act[0] == "write" else None
                if key:
                    return key, "write to the branch %s merges into" % key
            if ws[1:3] in (["pr", "checkout"], ["pr", "co"]):
                branch = UNKNOWN
    return None


def look(pairs, cwd=None):
    """(why the calling lane may not run this command or None, a note about a bad setting or None).

    pairs: (raw words, program words) of each simple command, in order."""
    name, pairs = os.environ.get("FLEET_NAME"), list(pairs)
    if not name or not any((ws[0] == "gh" and MERGEISH.search(" ".join(ws))) or (ws[0] == "git" and "push" in ws)
                           for _, ws in pairs):
        return None, None
    on, note = setting()
    if not on and not note:
        return None, None
    try:
        lane = Lane(name)
        if not lane.is_pr_lane():
            return None, None
        if not on:
            return None, note
        hit = refusal(pairs, cwd or os.getcwd(), lane)
        if not hit:
            return None, note
        state = lane.grant(hit[0])
        return "%s: a PR lane may not %s without the human's grant. Grant: %s; %s" % (
            MARK, hit[1], state, how_to_grant(hit[0], state, lane)), note
    except CantTell as e:
        return ("%s: refused, %s" % (MARK, e) if on else None), note
    except Exception as e:  # noqa: BLE001 - on, a check that broke must not read as a yes
        return ("%s: refused, the check failed (%s: %s)" % (MARK, type(e).__name__, e) if on else None), note

#!/usr/bin/env python3
"""A lane's approval, or request for changes, on a GitHub PR needs the human's recorded yes (issue #1192).

lib/pr-shim/gh runs this before a lane's `gh pr review` or a `gh api` call that can post a review:

  gate STDIN-FILE GH-ARGS...   exit 0 with nothing printed: not one of the two acts, or a standing grant is posting it
                               exit 0 with a call id printed: that call's yes covers it, and it is now marked as used
                               exit 3: refused, the reason on stderr. STDIN-FILE is what gh will read, or "" for none
  end CALL EXIT-CODE           what gh said; a post that failed gives the yes back

The yes is an answered call whose subject is this PR at its current commit and whose picked option has the act as its
`action`. One yes covers one post: $FLEET_STATE/pr-verdicts.jsonl holds what was used. Comments, replies, comment-only
reviews and pending reviews are not looked at any further than it takes to see what they are.
"""
import collections
import contextlib
import fcntl
import json
import os
import posixpath
import re
import shlex
import subprocess
import sys
from datetime import datetime, timezone
from urllib.parse import parse_qsl, unquote

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)
import fleet_state_guard  # noqa: E402,F401  only the installed kit uses the real records
import fleet_pr_gh as gh  # noqa: E402

ACTS = {"APPROVE": "approve", "REQUEST_CHANGES": "request-changes"}
SAYS = {"approve": "approve", "request-changes": "request changes on"}
HINT = re.compile(r"approve|request[-_ ]?changes", re.I)
REVIEWS = re.compile(r"(?:repos/([^/]+)/([^/]+)|repositories/[0-9]+)/pulls/([0-9]+)/reviews(?:/[0-9]+/events)?", re.I)
MUTATION = re.compile(r"\b(?:addPullRequestReview|submitPullRequestReview)\b")
STRINGS = re.compile(r'"""(?:\\"""|[\s\S])*?"""|"(?:\\.|[^"\\\n])*"|#[^\n]*')
MARKER = re.compile(r"<!-- fleet-pr-grant:([0-9a-f]{32}) -->\s*\Z")
PR_URL = re.compile(r"https://github\.com/([^/]+/[^/]+)/pull/([0-9]+)", re.I)
VIEW_SECONDS = 20

# acts: the acts the command posts; key: "owner/repo#12" when the command says it, else None; view: what names the PR for
# `gh pr view`; commit: the commit the command pins, or None; marker: the standing grant's mark in the body, or None
Post = collections.namedtuple("Post", "acts key view commit marker")


class CantTell(Exception):
    """The command may post one of the two acts, and the text doesn't say enough to check it."""


class Gone(Exception):
    """A file the command names isn't there, so gh posts nothing."""


# ---------------------------------------------------------------- what the command posts

class Input:
    """What gh reads from its stdin (saved by the shim) and from files."""

    def __init__(self, saved):
        self.saved = saved

    def read(self, name):
        if name in ("-", "/dev/stdin", "/dev/fd/0"):
            if not self.saved:
                raise CantTell("its input can't be read")
            name = self.saved
        if not os.path.lexists(name):
            raise Gone
        if not os.path.isfile(name):
            raise CantTell("its input is not a plain file; put it in a file, or pipe it in with --input -")
        try:
            with open(name, encoding="utf-8", errors="replace") as f:
                return f.read()
        except OSError as e:
            raise CantTell("its input can't be read (%s)" % e.strerror) from e


def is_on(flags, *names):
    return any(v not in gh.FALSE for n in names for v in flags[n])


def review_command(rest):
    """`gh pr review`: the act is a flag, and gh itself finds the PR from the number, URL, branch or checkout."""
    takes, bare = gh.WRITES["pr"]["review"]
    try:
        words, flags = gh.flags_of(rest, takes + " -R --repo", bare)
        if gh.asks_help(flags):
            return None
    except gh.Unknown:
        raise CantTell("its flags can't be read") from None
    acts = {act for act, names in (("approve", ("-a", "--approve")), ("request-changes", ("-r", "--request-changes")))
            if is_on(flags, *names)}
    if not acts:
        if is_on(flags, "-c", "--comment"):
            return None
        raise CantTell("it doesn't say which review it posts; add --comment, --approve or --request-changes")
    repos = flags["-R"] + flags["--repo"]
    key = None
    if len(words) == 1 and re.fullmatch(r"#?[0-9]+", words[0]) and repos and gh.repo_name(repos[-1]):
        key = "%s#%d" % (gh.repo_name(repos[-1]), int(words[0].lstrip("#")))
    return Post(acts, key, words[:1] + [a for r in repos[-1:] for a in ("-R", r)], None, None)


def json_pairs(text):
    """[(key, value)] of a JSON object, a repeated key included; [] for anything else that is valid."""
    out = []

    def keep(pairs):
        out[:] = pairs  # the outermost object is finished last
        return dict(pairs)
    try:
        doc = json.loads(text, object_pairs_hook=keep)
    except (ValueError, RecursionError):
        if HINT.search(text):
            raise CantTell("its input isn't valid JSON") from None
        return []
    return out if isinstance(doc, dict) else []


def field_pairs(flags, source, wanted):
    """[(key, value)] of -f and -F, with @FILE read for the keys in WANTED only. A `-f` value is taken as it is."""
    out = []
    for names, typed in ((("-f", "--raw-field"), False), (("-F", "--field"), True)):
        for item in (v for n in names for v in flags[n]):
            key, _, value = item.partition("=")
            if typed and value.startswith("@") and wanted(key):
                value = source.read(value[1:])
            out.append((key, value))
    return out


def api_command(rest, source):
    try:
        words, flags = gh.flags_of(rest, *gh.API)
        if gh.asks_help(flags):
            return None
    except gh.Unknown:
        if any(HINT.search(a) for a in rest):
            raise CantTell("its flags can't be read") from None
        return None
    if len(words) != 1:
        return None  # gh refuses it
    fields = flags["-f"] + flags["--raw-field"] + flags["-F"] + flags["--field"]
    method = ((flags["-X"] + flags["--method"])[-1:] or ["POST" if fields or flags["--input"] else "GET"])[0].upper()
    if method != "POST" and not any("override" in h.lower() for h in flags["-H"] + flags["--header"]):
        return None
    address = re.match(r"https?://([^/]+)/", words[0], re.I)
    path, _, query = words[0].partition("#")[0].partition("?")
    path = re.sub(r"^https?://[^/]+/", "", path, flags=re.I)
    path = posixpath.normpath("/" + unquote(path)).strip("/")
    path = re.sub(r"^api/(?:v3/)?", "", path)
    if path.lower() == "graphql":
        return graphql(flags, source)
    m = REVIEWS.fullmatch(path)
    if not m:
        return None
    pairs = field_pairs(flags, source, lambda k: k in ("event", "commit_id")) + parse_qsl(query, keep_blank_values=True)
    for name in flags["--input"]:
        pairs += json_pairs(source.read(name))
    acts = {ACTS[str(v).strip().upper()] for k, v in pairs if k == "event" and str(v).strip().upper() in ACTS}
    if not acts:
        return None
    if any(h.lower() != "github.com" for h in flags["--hostname"]) or (address and address[1].lower() != "api.github.com"):
        raise CantTell("a call can only name a PR on github.com")
    owner, name, number = m.groups()
    if owner in ("{owner}", ":owner") and name in ("{repo}", ":repo"):
        key, view = None, [number]
    elif not owner or owner[0] in "{:" or name[0] in "{:":
        raise CantTell("it doesn't name the repo; write repos/OWNER/REPO/pulls/NUMBER/reviews")
    else:
        key, view = "%s/%s#%d" % (owner, name, int(number)), [number, "-R", "%s/%s" % (owner, name)]
    commits = {str(v) for k, v in pairs if k == "commit_id" and v}
    if len(commits) > 1:
        raise CantTell("it names more than one commit")
    marks = [MARKER.search(v) for k, v in pairs if k == "body" and isinstance(v, str)]
    return Post(acts, key, view, next(iter(commits), None), marks[0][1] if len(marks) == 1 and marks[0] else None)


def graphql(flags, source):
    """A review through GraphQL names its PR by a node id, which no call holds, so the two acts are always refused."""
    pairs = field_pairs(flags, source, lambda k: True)
    for name in flags["--input"]:
        pairs += json_pairs(source.read(name))
    values = {}
    for k, v in pairs:
        values.update(v if k == "variables" and isinstance(v, dict) else {k: v})
    query = STRINGS.sub('""', " ".join(str(v) for k, v in pairs if k == "query"))
    if not MUTATION.search(query):
        return None

    def variable(name):
        if name in values:
            return values[name]
        default = re.search(r"\$%s\s*:\s*[\w!\[\]]+[\s,]*=[\s,]*(\w+)" % re.escape(name), query)
        return default[1] if default else "unknown"
    events = [variable(v[1:]) if v[0] == "$" else v for v in re.findall(r"(?<![$\w])event[\s,]*:[\s,]*(\$?\w+)", query)]
    for name in re.findall(r"(?<![$\w])input[\s,]*:[\s,]*\$(\w+)", query):
        whole = variable(name)
        events.append(whole.get("event") if isinstance(whole, dict) else values.get("%s[event]" % name, "unknown"))
    if all(e in (None, "COMMENT", "DISMISS") for e in events):
        return None
    raise CantTell("it names no PR that a call can be checked against; use `gh pr review NUMBER -R OWNER/REPO`, or "
                   "`gh api repos/OWNER/REPO/pulls/NUMBER/reviews` for inline comments")


def read(args, source):
    """The Post that these gh arguments make, or None when it is neither of the two acts."""
    words, rest = gh.command(args)
    try:
        if words[:2] == ["pr", "review"]:
            return review_command(rest)
        if words[:1] == ["api"]:
            return api_command(rest, source)
    except Gone:
        return None
    if words == ["pr"] and "review" in rest:
        raise CantTell("its flags can't be read; put them after `gh pr review`")
    return None


def aliases():
    """{name: what it stands for} from gh's own config; {} without one."""
    env = os.environ
    where = env.get("GH_CONFIG_DIR") or os.path.join(env.get("XDG_CONFIG_HOME") or os.path.expanduser("~/.config"), "gh")
    try:
        with open(os.path.join(where, "config.yml"), encoding="utf-8", errors="replace") as f:
            lines = f.read().splitlines()
    except OSError:
        return {}
    out, name, inside = {}, None, False
    for line in lines:
        if line[:1] not in ("", " ", "#"):
            inside = line.startswith("aliases:")
        elif inside and line.strip() and line[0] != "#":
            indent = len(line) - len(line.lstrip())
            m = re.match(r"""\s+(?:"([^"]+)"|'([^']+)'|([^\s:#]+))\s*:(?:\s+(.*))?$""", line)
            if m and (name is None or indent <= out[name][0]):
                name = m[1] or m[2] or m[3]
                out[name] = (indent, [m[4] or ""])
            elif name is not None:
                out[name][1].append(line.strip())
    return {k: plain(" ".join(v)) for k, (_, v) in out.items()}


def plain(value):
    """A YAML scalar as text: quoted, a block, or as it is."""
    value = re.sub(r"^[|>][-+0-9]*\s+", "", value.strip())
    if value[:1] == "'" and value[-1:] == "'":
        return value[1:-1].replace("''", "'")
    if value[:1] == '"' and value[-1:] == '"':
        try:
            return json.loads(value)
        except ValueError:
            return value[1:-1]
    return value


def alias_posts(args):
    """The name of the gh alias in ARGS that stands for one of the two acts, or None."""
    first = next((a for a in args if not a.startswith("-")), None)
    known, name = aliases(), first
    for _ in range(5):  # an alias can stand for another one
        if name not in known:
            return None
        text, rest = known[name], args[args.index(name) + 1:]
        if text.startswith("!"):
            whole = " ".join([text] + rest)
            review = re.search(r"\bpr\b.*\breview\b", whole, re.S) and re.search(
                r"--approve|--request-changes|(?<!\S)-[bc]*[ar]", whole)
            event = re.search(r"event\W+(?:APPROVE|REQUEST_CHANGES)\b", whole, re.I)
            return first if review or event else None
        try:
            words = shlex.split(text)
        except ValueError:
            words = text.split()
        used = {int(n) for w in words for n in re.findall(r"\$([1-9])", w)}
        args = [re.sub(r"\$([1-9])", lambda m: rest[int(m[1]) - 1] if int(m[1]) <= len(rest) else "", w) for w in words]
        args += [a for i, a in enumerate(rest, 1) if i not in used]
        try:
            if read(args, Input("")) is not None:
                return first
        except CantTell:
            return first
        name = next((a for a in args if not a.startswith("-")), None)
    return None


# ---------------------------------------------------------------- the PR as it is now

def pull_request(post):
    """(key, head) from the real gh, which finds the PR as the review itself would."""
    argv = ["gh", "pr", "view"] + post.view + ["--json", "headRefOid,url"]
    try:
        r = subprocess.run(argv, stdin=subprocess.DEVNULL, capture_output=True, encoding="utf-8", errors="replace",
                           timeout=VIEW_SECONDS)
    except (OSError, subprocess.SubprocessError) as e:
        raise CantTell("the PR can't be read from GitHub (%s)" % type(e).__name__) from e
    if r.returncode:
        raise CantTell("the PR can't be read from GitHub: %s" % (" ".join(r.stderr.split())[:300] or "gh failed"))
    try:
        doc = json.loads(r.stdout)
        url, head = PR_URL.fullmatch(doc["url"]), doc["headRefOid"]
    except (ValueError, KeyError, TypeError) as e:
        raise CantTell("GitHub's answer about the PR can't be read") from e
    if not url:
        raise CantTell("a call can only name a PR on github.com")
    if not isinstance(head, str) or not re.fullmatch(r"[0-9a-f]{40}", head):
        raise CantTell("GitHub gave no commit for the PR")
    return "%s#%s" % url.groups(), head


# ---------------------------------------------------------------- the record

def mesh():
    import fleet_mesh  # lazy: most commands never get this far
    return fleet_mesh


def calls():
    """(rows, how many lines can't be read). Raises OSError when the store can't be read at all."""
    m = mesh()
    return m._with_decisions(lambda rows, damaged: (rows, len(damaged)), write=False, with_damage=True, repair=False,
                             path=os.path.join(m.state_dir(), "decisions.jsonl"))


def offers(row, act):
    return any(o.get("action") == act for o in mesh().option_list(row))


def ref_of(row):
    subject = row.get("subject")
    ref = subject.get("ref") if isinstance(subject, dict) else None
    return ref.strip().casefold() if isinstance(ref, str) else ""


def answer_fault(row, act):
    """Why this call is no yes of the human's for ACT, or None. Raises OSError when the answer log can't tell."""
    m, status = mesh(), row.get("status")
    if status != "answered":
        return "is still open" if status == "open" else "is %s, not answered in DECIDE" % status
    if m.effective_answer_row(row).get("answerAmendment"):
        return "had its answer changed after it was given"
    rev = row.get("rev", 1)
    if row.get("answeredRev") != rev:
        return "was changed after it was answered"
    option = m._picked_option(row, row.get("answer"))
    if row.get("answerKind") != "pick" or option is None:
        return "was answered in words, not with one of its options"
    if option.get("action") != act:
        return "was answered with another option (%s)" % option["letter"]
    lines = [x for x in m.answer_log().rows if x.get("id") == row["id"] and not x.get("amend") and not x.get("action")]
    line, delivery = lines[-1] if lines else {}, row.get("answerDelivery")
    if (not isinstance(delivery, dict) or not delivery.get("key") or line.get("deliveryId") != delivery["key"]
            or line.get("by") != delivery.get("from") or line.get("verbatim") != row.get("answer")
            or line.get("human") is False or not m.answer_signed(line, row)):
        return "has no line in the answer log that shows the human answered it"
    return None


def subject_fault(row, head):
    import fleet_subject_host
    subject = row["subject"]
    try:
        kind = fleet_subject_host.where(subject["ref"], subject.get("host"))[0]
    except (RuntimeError, OSError, ValueError, TypeError) as e:
        return "names a host that can't be checked (%s)" % e
    if kind != "github":
        return "is about a PR on %s, not GitHub" % kind
    pinned = subject.get("headSha")
    if pinned != head:
        return "is about commit %s, and the PR is now at %s" % (str(pinned or "unknown")[:12], head[:12])
    return None


# ---------------------------------------------------------------- one yes, one post

def used_path():
    return os.path.join(mesh().state_dir(), "pr-verdicts.jsonl")


@contextlib.contextmanager
def used():
    """The open file and {call: its last state}, under the file's lock."""
    fd = os.open(used_path(), os.O_RDWR | os.O_CREAT | os.O_APPEND, 0o600)
    with os.fdopen(fd, "r+", encoding="utf-8") as f:
        fcntl.flock(f, fcntl.LOCK_EX)
        f.seek(0)
        states = {}
        for line in f:
            row = json.loads(line)
            states[row["call"]] = row["state"]
        yield f, states


def note(f, call, state, **more):
    row = dict(more, call=call, state=state, at=datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"))
    f.write(json.dumps(row) + "\n")
    f.flush()
    os.fsync(f.fileno())


def end(call, code):
    with used() as (f, states):
        if states.get(call) == "started":
            note(f, call, "posted" if code == "0" else "failed")


# ---------------------------------------------------------------- the decision

def grant_is_posting(post):
    """True while `fleet pr-grant run` sends this very review: its mark is in the body and its receipt is not settled."""
    if not post.marker or not post.key or not post.commit:
        return False
    import fleet_pr_grant as G
    if not G.receipt_path().exists():
        return False
    with contextlib.closing(G.connect()) as db:
        rows = db.execute("SELECT * FROM actions WHERE marker = ? AND outcome = 'started'", (post.marker,)).fetchall()
    return any(r["pr"] == post.key.lower() and r["head"] == post.commit and {ACTS.get(r["event"])} == post.acts for r in rows)


def ask(act, key, head):
    return "To ask: decision_open with subject {ref: \"%s\", headSha: \"%s\"} and an option whose action is \"%s\". Run this " \
        "again once the human picks that option" % (key or "OWNER/REPO#NUMBER", head or "the commit you reviewed", act)


def gate(args, saved):
    """(call id or None, why it is refused or None)."""
    alias = alias_posts(args)
    if alias:
        return None, "`gh %s` is an alias that approves a PR or requests changes on it. Run the command it stands for, so " \
            "that the human's recorded yes can be checked" % alias
    try:
        post = read(args, Input(saved))
    except CantTell as e:
        return None, "a lane approves a PR or requests changes only on the human's recorded yes, and this command can't be " \
            "checked: %s" % e
    if post is None:
        return None, None
    if len(post.acts) > 1:
        return None, "it asks for an approval and for changes at once"
    act = next(iter(post.acts))
    if grant_is_posting(post):
        return None, None
    try:
        rows, damaged = calls()
    except (OSError, ValueError) as e:
        return None, "the record of the human's answers can't be read (%s), so nothing shows a yes to %s this PR. Nothing " \
            "was posted. Tell ROUTE; it has to be repaired first" % (e, SAYS[act])
    lost = ". %d line%s of the record can't be read; the yes may be there. Tell ROUTE" % (
        damaged, "" if damaged == 1 else "s") if damaged else ""
    rows = [r for r in rows if offers(r, act) and ref_of(r) and (not post.key or ref_of(r) == post.key.casefold())]
    key, head = post.key, None
    if rows:
        try:
            key, head = pull_request(post)
        except CantTell as e:
            return None, "%s, so the human's yes can't be matched to it. Nothing was posted; try again" % e
        rows = [r for r in rows if ref_of(r) == key.casefold()]
    no = "no recorded yes from the human to %s %s%s" % (SAYS[act], key or "this PR", " at commit %s" % head[:12] if head else "")
    if post.commit and head and post.commit != head:
        return None, "it reviews commit %s, and %s is now at %s. Review that one. %s" % (
            post.commit[:12], key, head[:12], ask(act, key, head))
    whys = []
    try:
        with used() as (f, states):
            for row in reversed(rows):
                state = states.get(row["id"])
                why = answer_fault(row, act) or subject_fault(row, head) or {
                    "posted": "was already used for one review",
                    "started": "was used for a review whose end was not seen; look at the PR on GitHub before you ask again",
                }.get(state)
                if why is None:
                    note(f, row["id"], "started", pr=key, act=act, head=head, lane=os.environ.get("FLEET_NAME") or "")
                    return row["id"], None
                whys.append("%s %s" % (row["id"], why))
    except (OSError, ValueError, KeyError, TypeError) as e:
        return None, "the record of the human's answers can't be read (%s), so nothing shows a yes to %s %s. Nothing was " \
            "posted. Tell ROUTE; it has to be repaired first" % (e, SAYS[act], key)
    return None, "%s%s. %s%s" % (no, ": " + "; ".join(whys[:3]) if whys else "", ask(act, key, head), lost)


def main(argv):
    if argv[:1] == ["end"] and len(argv) == 3:
        try:
            end(argv[1], argv[2])
        except (OSError, ValueError, KeyError, TypeError) as e:
            sys.stderr.write("gh: fleet couldn't record that %s was used (%s); don't use that yes again\n" % (argv[1], e))
        return 0
    if argv[:1] != ["gate"] or len(argv) < 2:
        sys.stderr.write("usage: fleet_pr_verdict.py gate STDIN-FILE GH-ARGS... | end CALL EXIT-CODE\n")
        return 2
    try:
        call, why = gate(argv[2:], argv[1])
    except Exception as e:  # noqa: BLE001  a crash here must not read as a yes
        call, why = None, "the human's yes can't be checked (%s: %s)" % (type(e).__name__, e)
    if why:
        sys.stderr.write("gh: refused by fleet: %s.\n" % why.rstrip("."))
        return 3
    if call:
        print(call)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))

#!/usr/bin/env python3
"""The kit's own replies.jira reader: an issue's comments in the reply check's `fleet` format.

With jira.sender mcp or a box command the kit has no read of the issue of its own, so `sent N` can't find a comment the
human posted by hand and the card says that nothing checks for a new reply. This reader fills that gap with the same
REST calls the rest sender's check makes, so outbox.json needs only

  "replies": {"jira": {"command": ["fleet", "outbox", "jira-replies", "{thread}", "{since}"]}}

next to a jira block whose auth is usable (type basic or bearer, token keychain: or cmd:). It reads, never writes.

It prints one JSON object:
  {"chat": KEY, "as_of": UTC, "messages": [{"id", "at", "own", "text", "author", "updated"}]}
newest first, every comment created at or after SINCE, and at least the newest 50 when the issue has that many.
as_of is taken before the first GET, so the list is complete up to it. "own" is true when the comment's author is the
token's own account (/myself: the accountId on Cloud, the key or name on Server). "text" is the body as Jira keeps it:
an ADF doc on Cloud (REST v3), wiki markup on Server (REST v2). "updated" makes an edit change the message's hash.

The token is resolved from the reference in this process only and goes in the Authorization header and nowhere else.
Nothing Jira answers on an error is printed; only a fixed reason.

  exit 0  read: the JSON above on stdout
  exit 2  usage: no issue key, or SINCE names no zone
  exit 3  not read: one line `fleet outbox jira-replies: CODE: reason` on stderr; no-token and http-401 are AUTH's
          (`fleet auth ask`)

--api BASE reads through another base than jira.api, for its reads only: an https address that may carry a path, such
as the Atlassian API gateway's https://api.atlassian.com/ex/jira/<cloud id>, which is the only address a scoped Cloud API
token answers on. jira.api stays the site the card names; the sender never uses BASE. BASE gets the token, so it is
taken only when outbox.json itself names it: jira.api, or the --api of replies.jira.command.

usage: fleet outbox jira-replies [--api BASE] ISSUE [SINCE]
"""
import calendar
import json
import os
import re
import sys
import time
import urllib.parse

_LIB = os.path.dirname(os.path.abspath(__file__))
if _LIB not in sys.path:
    sys.path.insert(0, _LIB)

import fleet_jira_send as jira  # noqa: E402

KEEP = 50      # the reply check compares the newest 50; a read never gives fewer when the issue has them
PAGE = 50      # comments per GET
MOST = 1000    # comments since SINCE this reads at most; the newest ones, which are the ones compared
WHEN = re.compile(r"(\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d)(?:\.\d+)?(?:Z|([+-])(\d\d):?(\d\d))")
NOT_READ, USAGE = 3, 2
PROG = "fleet outbox jira-replies"


class Unread(Exception):
    """args[0] is a jira.REASONS code, or one of READ's."""


READ = {"settings": "the jira block of outbox.json can't be used for a read (api, and auth with type basic or bearer "
                    "and token keychain: or cmd:)",
        "partial": "Jira named only some of the issue's comments, so the newest can't be known",
        "malformed": "Jira named a comment without an id or a time with its zone",
        "base": "--api is neither jira.api nor the --api of replies.jira.command in outbox.json, so no token was sent there",
        # a read's own words for what jira.REASONS says about posting a comment
        "http-400": "Jira refused the read as malformed (400)",
        "http-403": "Jira says this account may not read that issue (403)",
        "http-413": "Jira refused the read as too large (413)",
        "http-429": "Jira is rate limiting this account (429)",
        "http-4xx": "Jira refused the read with a 4xx answer",
        "read-failed": "the Jira server answered the read with an error",
        "no-answer": "the Jira server couldn't be reached or didn't answer with comments",
        "failed": "the read failed"}


def epoch(at):
    """Seconds of an ISO time that names its zone (Z, +02:00 or Jira's -0600), else None."""
    got = WHEN.fullmatch(at) if isinstance(at, str) else None
    if not got:
        return None
    off = (int(got[3]) * 60 + int(got[4])) * 60 if got[2] else 0
    try:
        local = time.strptime(got[1], "%Y-%m-%dT%H:%M:%S")
    except ValueError:  # the shape of a time, but no such date
        return None
    return calendar.timegm(local) - (-off if got[2] == "-" else off)


def iso(t):
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(t))


def base_of(value):
    """(origin, path prefix) of a --api BASE: https only (plain http only to this machine), no user, query or fragment."""
    try:
        u = urllib.parse.urlsplit(value.strip())
        u.port
    except (AttributeError, ValueError):
        return None
    prefix = u.path.rstrip("/")
    if u.query or u.fragment or (prefix and not re.fullmatch(r"(/[A-Za-z0-9._~-]+)+", prefix)):
        return None
    origin = jira.api_of(urllib.parse.urlunsplit((u.scheme, u.netloc, "", "", "")))
    return (origin, prefix) if origin else None


def named_base():
    """The base_of the --api in outbox.json's replies.jira.command, else None."""
    try:
        with open(jira.config_path(), encoding="utf-8") as f:
            command = json.load(f)["replies"]["jira"]["command"]
        return base_of(command[command.index("--api") + 1])
    except (OSError, ValueError, KeyError, IndexError, TypeError, RecursionError):
        return None


def settings(block, base=None):
    """(api origin, path prefix, auth) for a read, or Unread. Unlike the sender, a read needs auth whatever jira.sender
    says."""
    if not isinstance(block, dict) or not jira.api_of(block.get("api")) or not jira.auth_ok(block.get("auth")):
        raise Unread("settings")
    own = (jira.api_of(block["api"]), "")
    if base and base != own and base != named_base():
        raise Unread("base")
    api, prefix = base or own
    return api, prefix, block["auth"]


def whoami(api, prefix, authorization):
    """(field, value) naming the token's own account in a comment's author, as fleet_jira_send.whoami, under prefix."""
    got = jira.get_json(api, prefix + "/rest/api/2/myself", authorization)
    for field in ("accountId", "key", "name"):
        if isinstance(got, dict) and isinstance(got.get(field), str) and got[field].strip():
            return field, got[field]
    raise jira.NotSent("read-failed")


def fetch(api, prefix, key, authorization, version, since):
    """Comment rows newest first: every one since `since` (all when None), at least the newest KEEP, at most MOST."""
    rows, start = [], 0
    while True:
        got = jira.get_json(api, prefix + "/rest/api/%d/issue/%s/comment?orderBy=-created&startAt=%d&maxResults=%d"
                            % (version, key, start, PAGE), authorization)
        page, total = (got.get("comments"), got.get("total")) if isinstance(got, dict) else (None, None)
        if type(total) is not int or not (isinstance(page, list) and all(isinstance(x, dict) for x in page)):
            raise jira.NotSent("no-answer")
        rows += page
        start += len(page)
        times = [epoch(x.get("created")) for x in rows]
        if None in times:
            raise Unread("malformed")
        if start >= total:
            break
        if not page:
            raise Unread("partial")
        if times == sorted(times, reverse=True):
            if len(rows) >= MOST or (len(rows) >= KEEP and (since is None or times[-1] < since)):
                return rows
        elif start >= 4 * MOST:  # orderBy wasn't honoured, so only a read of every comment tells the newest
            raise Unread("partial")
    return sorted(rows, key=lambda x: -epoch(x["created"]))


def read(block, key, since=None, base=None, now=time.time):
    """The fleet-format object for issue `key`. Raises Unread or jira.NotSent."""
    api, prefix, auth = settings(block, base)
    authorization = jira.header(auth, jira.token_of(auth))
    as_of = int(now())
    version = 3 if jira.cloud(block) else 2
    field, me = whoami(api, prefix, authorization)
    out, seen = [], set()
    for x in fetch(api, prefix, key, authorization, version, since):
        at = epoch(x.get("created"))
        cid = str(x.get("id")) if isinstance(x.get("id"), (str, int)) and not isinstance(x.get("id"), bool) else ""
        if not jira.COMMENT_ID.fullmatch(cid) or at is None:
            raise Unread("malformed")
        if cid in seen or (since is not None and at < since and len(out) >= KEEP):
            continue
        seen.add(cid)
        author = x.get("author") if isinstance(x.get("author"), dict) else {}
        out.append({"id": cid, "at": iso(at), "own": author.get(field) == me, "text": x.get("body"),
                    "author": author.get("displayName") if isinstance(author.get("displayName"), str) else None,
                    "updated": x.get("updated") if isinstance(x.get("updated"), str) else None})
    return {"chat": key, "as_of": iso(as_of), "messages": out}


def fail(code):
    why = READ.get(code) or jira.REASONS.get(code) or "the read failed"
    hint = "; ask AUTH: fleet auth ask --what \"%s\"" % jira.AUTH_ASK[code].replace("jira send", "jira-replies", 1) \
        if code in jira.AUTH_ASK else ""
    print("%s: %s: %s%s" % (PROG, code, why.split(";")[0], hint), file=sys.stderr)
    return NOT_READ


def main(argv):
    base = None
    if argv[:1] == ["--api"]:
        base = base_of(argv[1]) if len(argv) > 1 else None
        if not base:
            print("usage: %s --api BASE: an https address, which may carry a path, with no query" % PROG, file=sys.stderr)
            return USAGE
        argv = argv[2:]
    if not argv or len(argv) > 2 or not jira.KEY.fullmatch(argv[0]) or (len(argv) == 2 and epoch(argv[1]) is None):
        print("usage: %s ISSUE [SINCE]  (ISSUE like ABC-12, SINCE an ISO time with its zone)" % PROG, file=sys.stderr)
        return USAGE
    try:
        block = jira.read_block()
        got = read(block, argv[0], epoch(argv[1]) if len(argv) == 2 else None, base)
        print(json.dumps(got))
    except (Unread, jira.NotSent) as e:
        return fail(e.args[0])
    except Exception:  # never a traceback: it could carry a header or an answer
        return fail("failed")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))

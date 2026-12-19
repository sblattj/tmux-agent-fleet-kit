#!/usr/bin/env python3
"""Which host a decision call's pinned pull request is on, and one read of it there (issue #405).

A plain owner/repo#N names no host. where(ref, host) looks, in this order, and never asks a host to find out:
  1. `host` on the subject: a kind (github, bitbucket, gitlab, ado) or the `name` of a prSweep host entry
  2. the pr-loop registry ($FLEET_STATE/pr-loops.json): the loop for this PR, when its host is not github (github is
     also what a loop started by hand gets by default, so it proves nothing)
  3. the prSweep hosts in $FLEET_STATE/watch.json: an entry whose `repos` list names the repo, then a github entry
     whose `owners` names the owner, then a bitbucket entry on the "accepted" list
     (its own account's list, or any when there is no github entry: the default list is shared with GitHub). A repo listed on two hosts is
     refused, not guessed.
  4. a path of three or more parts is never GitHub: the ado entry for that org and project, else GitLab; refused
     when only the org fits and there is a gitlab entry too
  5. GitHub, as before #405

read(entry, ref) is one GET of the pull request with the entry's own credentials. Every failure is a RuntimeError that
names the host, since that is what each caller turns into a refusal. Python 3.9+ stdlib only.

A Jira issue key PROJ-12 (issue #945) is no pull request: jira_entry(host, key) picks the prSweep.tickets jira entry
(subject.host "jira" or the entry's name; with no host, the only one) and read_jira(entry, key) is one GET of the issue.
Jira is not in LABEL: LABEL is the PR hosts, and it filters prSweep.hosts here and in fleet_pr_grant.
"""
import os
import sys

_LIB = os.path.dirname(os.path.abspath(__file__))
if _LIB not in sys.path:
    sys.path.insert(0, _LIB)

LABEL = {"github": "GitHub", "bitbucket": "Bitbucket", "gitlab": "GitLab", "ado": "Azure DevOps"}
TICKET_LABEL = {"jira": "Jira"}  # ticket hosts a subject can be on (#945); prSweep.tickets, never prSweep.hosts


def _config():
    """(prSweep host entries, pr-loop registry); both empty on a box without them."""
    import fleet_pr_loop as prl
    try:
        cfg = prl.sweep_config()
    except (OSError, ValueError):
        cfg = None
    hosts = cfg.get("hosts") if isinstance(cfg, dict) else None
    return [h for h in hosts if isinstance(h, dict) and h.get("kind") in LABEL] if isinstance(hosts, list) else [], \
        prl._read()["loops"]


def _names(h, key, want):
    v = h.get(key)
    return isinstance(v, list) and want in {str(x).casefold() for x in v}


def _accepts(h, repo):
    """True when a bitbucket entry takes its repos from the "accepted" list and REPO is on it."""
    if h["kind"] != "bitbucket" or h.get("repos") not in ("accepted", "active"):
        return False
    import fleet_pr_hosts as H
    import fleet_pr_loop as prl
    return repo in {r.casefold() for r in H._repos(h, prl.state_dir())}


def _entry(kind, repo, hosts):
    """The entry of KIND that reads REPO (casefolded path): the one that names it, else the only one there is."""
    mine = [h for h in hosts if h["kind"] == kind]
    if kind == "ado":
        org, _, rest = repo.partition("/")
        mine = [h for h in mine if str(h.get("org") or "").casefold() == org]
        hit = [h for h in mine if str(h.get("project") or "").casefold() == rest.split("/")[0]]
    else:
        hit = [h for h in mine if _names(h, "repos", repo)] or [h for h in mine if _accepts(h, repo)]
    if hit or len(mine) == 1:
        return (hit or mine)[0]
    if mine:
        raise RuntimeError("%s: %d entries in prSweep.hosts of watch.json and none names %s; set subject.host to the "
                           "entry's name" % (LABEL[kind], len(mine), repo))
    raise RuntimeError("%s: no %s entry for %s in prSweep.hosts of watch.json, so there is no login to read it with"
                       % (LABEL[kind], kind, repo))


def where(ref, host=None):
    """(kind, entry, sure) for REF 'owner/repo#12'. entry is None for github (gh reads it). sure is False when nothing
    named a host and GitHub is only the default. RuntimeError when the host is known but has no usable entry."""
    repo = ref.strip().rsplit("#", 1)[0].casefold()
    hosts, loops = _config()
    if host:
        named = [h for h in hosts if h.get("name") == host]
        if host not in LABEL and not named:
            if host in TICKET_LABEL or any(t.get("name") == host for t in _jira_tickets()):
                raise RuntimeError("subject.host %r is a Jira ticket host: it reads a Jira key (PROJ-12), not %s" % (
                    host, ref.strip()))
            raise RuntimeError("subject.host %r is not %s, jira or the name of a prSweep.hosts or prSweep.tickets "
                               "entry" % (host, ", ".join(sorted(LABEL))))
        kind = host if host in LABEL else named[0]["kind"]
        if kind == "github":
            return kind, None, True
        return kind, (named[0] if host not in LABEL else _entry(kind, repo, hosts)), True
    for k, e in loops.items():
        if k.casefold() == ref.strip().casefold() and isinstance(e, dict) \
                and e.get("host") not in (None, "", "github", "github.com"):
            if e["host"] not in LABEL:
                raise RuntimeError("%s (the host of its PR loop): the kit can't read a pull request there; ask again "
                                   "without a subject" % e["host"])
            return e["host"], _entry(e["host"], repo, hosts), True
    if repo.count("/") > 1:
        org, project = repo.split("/")[:2]
        ado = [h for h in hosts if h["kind"] == "ado" and str(h.get("org") or "").casefold() == org
               and repo.count("/") == 2]
        sure = any(str(h.get("project") or "").casefold() == project for h in ado)
        lab = [h for h in hosts if h["kind"] == "gitlab"]
        if ado and not sure and lab and not any(_names(h, "repos", repo) for h in lab):
            raise RuntimeError("%s fits both the GitLab and the Azure DevOps entry in prSweep.hosts; set subject.host "
                               "to the one it is on" % repo)
        kind = "ado" if sure or (ado and not lab) else "gitlab"
        return kind, _entry(kind, repo, hosts), True
    hit = [h for h in hosts if h["kind"] != "ado" and _names(h, "repos", repo)]
    if len({h["kind"] for h in hit}) > 1:
        raise RuntimeError("prSweep.hosts lists %s on %s; set subject.host to the one it is on" % (
            repo, " and ".join(sorted({LABEL[h["kind"]] for h in hit}))))
    if not hit:
        hit = [h for h in hosts if h["kind"] == "github" and _names(h, "owners", repo.split("/")[0])]
    if not hit:
        # the default account's accepted list is GitHub's too: with a github entry it does not say which host
        gh = any(h["kind"] == "github" for h in hosts)
        hit = [h for h in hosts if (h.get("account") or not gh) and _accepts(h, repo)]
    if not hit:
        return "github", None, False
    return hit[0]["kind"], (None if hit[0]["kind"] == "github" else hit[0]), True


def read(entry, ref):
    """{ref, kind "pr", host, headSha, state, reviewDecision '', updatedAt} of REF on a non-GitHub ENTRY, one GET."""
    import fleet_pr_hosts as H
    import fleet_pr_loop as prl
    label = LABEL[entry["kind"]]
    ref = ref.strip()
    if {".", ".."} & set(ref.rsplit("#", 1)[0].split("/")):
        raise RuntimeError("%s: %s is not a repo path" % (label, ref))
    try:
        got = H.host_for(entry, state=prl.state_dir()).subject(ref)
    except Exception as e:  # noqa: BLE001  HostError, a bad entry, a bad answer: never a pass, never a crash
        raise RuntimeError("%s pull request %s: %s" % (label, ref, e if isinstance(e, (H.HostError, ValueError))
                                                       else type(e).__name__))
    if not got["state"] or (got["state"] == "open" and not got["headSha"]):
        raise RuntimeError("%s pull request %s: the answer has no %s" % (label, ref, "head commit" if got["state"]
                                                                         else "state"))
    return dict({"ref": ref, "kind": "pr", "host": entry["kind"], "reviewDecision": ""}, **got)


# ---------------------------------------------------------------- Jira issue keys (#945)

def _jira_tickets():
    """The jira entries of prSweep.tickets in $FLEET_STATE/watch.json; empty on a box without them."""
    import fleet_pr_loop as prl
    try:
        cfg = prl.sweep_config()
    except (OSError, ValueError):
        cfg = None
    tickets = cfg.get("tickets") if isinstance(cfg, dict) else None
    return [t for t in tickets if isinstance(t, dict) and t.get("kind") == "jira"] if isinstance(tickets, list) else []


def jira_entry(host, key):
    """The prSweep.tickets jira entry that reads KEY: the one named HOST, else (HOST None or "jira") the only one.
    RuntimeError naming the problem when there is none, several and none named, or HOST is no jira entry."""
    tickets = _jira_tickets()
    if host and host not in TICKET_LABEL:
        named = [t for t in tickets if t.get("name") == host]
        if len(named) == 1:
            return named[0]
        if named:
            raise RuntimeError("Jira: %d jira entries in prSweep.tickets of watch.json are named %r; give each its own "
                               "name to read %s" % (len(named), host, key))
        if host in LABEL:
            raise RuntimeError("subject.host %r is a pull request host; a Jira key (%s) is read on a prSweep.tickets "
                               "jira entry: set subject.host to jira or the entry's name" % (host, key))
        raise RuntimeError("subject.host %r is not jira or the name of a prSweep.tickets jira entry, so %s can't be "
                           "read" % (host, key))
    if len(tickets) == 1:
        return tickets[0]
    if tickets:
        raise RuntimeError("Jira: %d jira entries in prSweep.tickets of watch.json and subject.host names none; set "
                           "subject.host to the entry's name to read %s" % (len(tickets), key))
    raise RuntimeError("Jira: no jira entry in prSweep.tickets of watch.json, so there is no login to read %s" % key)


def read_jira(entry, key):
    """{ref, kind "issue", host "jira", headSha '', reviewDecision '', state, updatedAt} of Jira issue KEY, one GET
    (/rest/api/3 on Cloud, /rest/api/2 on Server / Data Center). state is closed when the status category is done,
    else open. Every failure is a RuntimeError naming Jira and the key; it never carries the credential."""
    import fleet_pr_hosts as H
    key = key.strip()
    try:
        api = str(entry.get("api") or "").rstrip("/")
        if not api:
            raise H.HostError("the prSweep.tickets jira entry has no api")
        ver = "3" if H.jira_deployment(entry) == "cloud" else "2"
        d = H._Http(api, entry.get("auth")).get("/rest/api/%s/issue/%s" % (ver, key), {"fields": "status,updated"})
    except Exception as e:  # noqa: BLE001  HostError, HostLimited, a bad entry: never a pass, never a crash
        raise RuntimeError("Jira issue %s: %s" % (key, e if isinstance(e, (H.HostError, ValueError))
                                                  else type(e).__name__))
    fields = d.get("fields") if isinstance(d, dict) else None
    status = fields.get("status") if isinstance(fields, dict) else None
    cat = status.get("statusCategory") if isinstance(status, dict) else None
    done = cat.get("key") if isinstance(cat, dict) else None
    if not isinstance(done, str) or not done:
        raise RuntimeError("Jira issue %s: the answer has no status category" % key)
    updated = ""
    if fields.get("updated"):
        from watch_sources import jira as jira_src
        try:
            updated = jira_src.iso(jira_src.parse_time(fields["updated"]))
        except (TypeError, ValueError, AttributeError):
            updated = ""
    return {"ref": key, "kind": "issue", "host": "jira", "headSha": "", "reviewDecision": "",
            "state": "closed" if done == "done" else "open", "updatedAt": updated}

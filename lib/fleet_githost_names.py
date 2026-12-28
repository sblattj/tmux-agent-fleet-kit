"""What a GitHub login, a git host and a token's scopes may look like, and whether gh has an account yet (#1179).

One place for the rules that `fleet auth restore git-host`, its step (bin/fleet-auth-githost) and the other readers of
GitHub logins share. A login or host that passes here can go into a URL path, a `security -i` line, a line of gh's
hosts.yml or an argv: it holds no space, quote, slash, backslash, newline, `$` or leading dash. Python stdlib only.
"""
import json
import re
import subprocess

# A GitHub login: letters, digits and dashes, 39 characters at most. A managed user's login also has one underscore,
# before the short code of the enterprise (mona-cat_octo, octo_admin):
# https://docs.github.com/en/enterprise-cloud@latest/admin/managing-iam/iam-configuration-reference/username-considerations-for-external-authentication
LOGIN = r"[A-Za-z0-9][A-Za-z0-9_-]{0,38}"
HOST = r"[A-Za-z0-9][A-Za-z0-9._-]{0,99}(?::[0-9]{1,5})?"

SCOPE = r"[a-z][a-z0-9_]*(?::[a-z][a-z0-9_]*)?"
SCOPE_CHARS = 39  # GitHub's longest is under 30; a pasted token is 40 or more
SCOPES_MAX = 50

# The scopes `fleet auth keys` needs to list SSH and GPG keys, each with the wider scopes that already include it. Every
# device flow asks for them, whatever --scopes lists, so a custom list can't mint a token short of them (#145).
KEY_SCOPES = (("read:public_key", ("write:public_key", "admin:public_key")),
              ("read:gpg_key", ("write:gpg_key", "admin:gpg_key")))
# What a wider scope includes. GitHub drops an included scope from what it says a token has:
# https://docs.github.com/en/apps/oauth-apps/building-oauth-apps/scopes-for-oauth-apps
INCLUDES = {
    "repo": ("repo:status", "repo_deployment", "public_repo", "repo:invite", "security_events"),
    "admin:repo_hook": ("write:repo_hook", "read:repo_hook"),
    "write:repo_hook": ("read:repo_hook",),
    "admin:org": ("write:org", "read:org"),
    "write:org": ("read:org",),
    "admin:public_key": ("write:public_key", "read:public_key"),
    "write:public_key": ("read:public_key",),
    "admin:gpg_key": ("write:gpg_key", "read:gpg_key"),
    "write:gpg_key": ("read:gpg_key",),
    "user": ("read:user", "user:email", "user:follow"),
    "project": ("read:project",),
    "write:packages": ("read:packages",),
    "write:discussion": ("read:discussion",),
    "admin:enterprise": ("manage_runners:enterprise", "manage_billing:enterprise", "read:enterprise"),
}
ORG_READ = ("read:org", "write:org", "admin:org")


def is_login(s):
    return isinstance(s, str) and re.fullmatch(LOGIN, s) is not None


def is_host(s):
    return isinstance(s, str) and re.fullmatch(HOST, s) is not None


def is_scope(s):
    """A scope name, and nothing that looks like a token."""
    return len(s) <= SCOPE_CHARS and re.fullmatch(SCOPE, s) is not None and not re.match(r"gh[a-z]_|github_pat_", s)


def granted_scopes(text):
    """The scopes a host says a token has, from its header or token answer. Anything that is no scope name is dropped:
    this text reaches the terminal and the auth log."""
    return [x for x in re.split(r"[ ,]+", text) if is_scope(x)]


def parse_scopes(text):
    """A comma or space separated list of scopes -> [scope], in order, each once. ValueError on an empty list or an item
    that is no scope name; the message never repeats the item, which may be a token pasted in the wrong place."""
    out = []
    for i, x in enumerate((x for x in re.split(r"[ ,]+", text or "") if x), 1):
        if not is_scope(x):
            raise ValueError("--scopes: item %d is not a scope name (give names like repo,read:org with a comma or a "
                             "space between them)" % i)
        if x not in out:
            out.append(x)
    if not out:
        raise ValueError("--scopes: the list is empty (give names like repo,read:org, or leave the option out)")
    if len(out) > SCOPES_MAX:
        raise ValueError("--scopes: more than %d scopes" % SCOPES_MAX)
    return out


def with_key_scopes(scopes):
    """scopes (space-separated) plus each key scope it lacks, in order: "repo delete_repo" ->
    "repo delete_repo read:public_key read:gpg_key". A wider scope that includes a key scope counts as having it."""
    have = scopes.replace(",", " ").split()
    for need, wider in KEY_SCOPES:
        if need not in have and not any(w in have for w in wider):
            have.append(need)
    return " ".join(have)


def _all(scopes):
    return set(scopes) | {x for s in scopes for x in INCLUDES.get(s, ())}


def missing(asked, granted):
    """The scopes of asked that granted lacks, a wider granted scope counting for the ones it includes."""
    return sorted(set(asked) - _all(granted))


def compare(asked, granted):
    """"" when a token with the scopes granted has the rights asked for, else one line naming the difference.
    granted None: the host named no scopes for the token."""
    if granted is None:
        return "the token names no rights, so they can't be compared with the scopes asked for"
    less, more = missing(asked, granted), missing(granted, asked)
    parts = (["it lacks %s" % " ".join(less)] if less else []) + (["it also has %s" % " ".join(more)] if more else [])
    return "the token has other rights than asked: %s" % "; ".join(parts) if parts else ""


def gh_refuses(scopes):
    """Why `gh auth login --with-token` would not save a token with these scopes, or "". gh asks for repo and one that
    reads organizations; the kit saves the token of gh's active account, and of its first one, that way."""
    lack = ([] if "repo" in scopes else ["repo"]) + ([] if set(scopes) & set(ORG_READ) else ["read:org"])
    if not lack:
        return ""
    return ("--scopes: gh only saves a token that has repo and read:org for its active account or its first one; "
            "add %s" % " and ".join(lack))


NO_ACCOUNT = re.compile(r"not logged into any|not found among authenticated", re.I)


def no_account(gh, env, host, timeout=20):
    """True only when gh itself says it has no account on host. False when it has one, active or not, and also when gh
    can't say (no answer, a hosts.yml it can't read), so a silent gh is never taken for an empty one."""
    def run(err, *args):
        return subprocess.run([gh, "auth", "status"] + list(args), stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                              stderr=err, env=env, timeout=timeout, universal_newlines=True)
    try:
        p = run(subprocess.DEVNULL, "--json", "hosts")
        if p.returncode == 0:
            try:
                hosts = json.loads(p.stdout)["hosts"]
                return isinstance(hosts, dict) and not any(v for k, v in hosts.items() if k.lower() == host.lower())
            except (ValueError, KeyError, TypeError):
                return False
        p = run(subprocess.STDOUT, "--hostname", host)  # a gh too old for --json
    except (OSError, subprocess.TimeoutExpired):
        return False
    return p.returncode != 0 and " account " not in p.stdout and NO_ACCOUNT.search(p.stdout) is not None

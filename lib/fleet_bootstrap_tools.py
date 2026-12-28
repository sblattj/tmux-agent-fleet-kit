#!/usr/bin/env python3
"""install/tools.sh: the tools half of the new-person bootstrap (issue #872). Python stdlib only.

    install/tools.sh [--dry-run] [--yes] [--browser NAME] [--only T,T] [--skip T,T] [--no-mcp] [--whosaid-full]

Installs the public tools the kit calls, each at the version pinned in deps/tools/<tool>.json, and only after the
registry shows that exact version was built from the pinned public repository:
  npm  (agentic-password-injector, macsub, ach): the repository field names the pinned repo, the publisher is a
       GitHub Actions trusted publisher, the registry's integrity equals the pin's, and the SLSA provenance attestation
       names a GitHub-hosted runner, a workflow in the pinned repo and the pin's digest. Installed by its exact tarball
       URL with --ignore-scripts and --before <now - min_age_days> (dependencies resolve only to versions that old)
       into its own prefix ($FLEET_TOOLS_HOME/<tool>/<version>); before it is kept, every
       third-party package in the resolved tree must be older than min_age_days (the pinned package and packages from
       the same owner with a trusted publisher are exempt). Bins are linked into $FLEET_TOOLS_BIN.
  pypi (whosaid): every file of the version has a PyPI provenance attestation from GitHub in the pinned repo, and its
       sha256 equals the pin's. Installed with `uv tool install`, dependencies held to min_age_days
       (--exclude-newer), the pinned package alone let through up to its own upload time.
  --whosaid-full (or FLEET_WHOSAID_FULL=1): whosaid's full install (live call listening, transcription), which the
       PyPI package does not run. It has no signed artifact, so it trusts a pinned commit instead: the public tag the pin
       names must resolve to the pin's commit SHA, both on the remote and in the clone, before its ./bootstrap.sh --yes
       runs (UV_EXCLUDE_NEWER holds what it resolves to min_age_days; it downloads models and ffmpeg, several GB). The
       checkout stays at $FLEET_TOOLS_HOME/whosaid-full/<tag> and ~/.local/bin/whosaid points into it; whosaid-mcp stays
       the PyPI one.
  git  (agent-chandlery): its pinned public tag must resolve to the pin's commit (the --whosaid-full check), then its
       own install command runs from the checkout ($FLEET_TOOLS_HOME/<tool>/<tag>): the agent-chandlery skills
       into ~/.claude/skills. No package manager runs.
Platforms: FLEET_BOOTSTRAP_OS (as bootstrap.sh reads it) or this machine; the same entry point runs inside WSL 2
(Ubuntu). A pin's `platforms` list skips it elsewhere, with a message only when no other pin of that tool fits
(whosaid.json is macOS only, as 1.75.3 needs MLX; whosaid-linux.json pins the Linux release);
--whosaid-full is usage error 2 on Linux; the Linux browser is a Windows app that cdp-toolkit's WSL mode starts, so
only CDP_BROWSER_APP=<choice> (edge, chrome, vivaldi, helium, arc) is written there.
Then each tool is checked by running it (--version, or an MCP initialize for the password injector), cdp-toolkit's
pinned copy is verified (install/claude.sh installs it), the CDP browser launch helper (bin/fleet-cdp-browser) is
linked and the browser the person picks is exported as CDP_BROWSER_APP in their shell rc (a marker block; a
symlinked rc is never edited, the line is printed), and the injector and whosaid MCP servers are registered with
`claude mcp add --scope user` when not registered yet.

Idempotent: a tool already installed at its pin is checked, not reinstalled. --dry-run reads the registries and
writes nothing. Prompts read /dev/tty only (curl | bash: stdin is the script); with --yes or no tty, no prompt.
Output: '    ok: <tool> <version>', '    warn: ...', '    [dry-run] would ...'; failures 'FAIL tools: ...' on stderr.
Exit 0 all ok or skipped, 1 a tool failed, 2 bad usage.
Env: FLEET_NPM_REGISTRY, FLEET_PYPI_URL (registries; tests use file://), FLEET_TOOLS_DEPS (pin dir),
FLEET_TOOLS_HOME (default ~/.local/lib/fleet-tools), FLEET_TOOLS_BIN (default ~/.local/bin), FLEET_BOOTSTRAP_BROWSER,
FLEET_BROWSER_APP_DIRS (default /Applications:~/Applications), FLEET_TOOLS_RC (the rc file), FLEET_TOOLS_TTY (the
prompt device, default /dev/tty), FLEET_GIT_BASE (default https://github.com; tests use file://), FLEET_WHOSAID_FULL,
FLEET_BOOTSTRAP_OS,
FLEET_NOW (ISO UTC clock; tests)."""
import base64
import datetime
import json
import os
import re
import select
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
sys.path += {os.path.dirname(os.path.realpath(__file__))}.difference(sys.path)  # this file may be loaded on its own
import fleet_state_guard  # noqa: E402,F401  only the installed kit uses the real records

HERE = os.path.dirname(os.path.realpath(__file__))
ROOT = os.path.dirname(HERE)
ALLOWED_OWNERS = ("sblattj",)
HOME = os.path.expanduser("~")
NPM = os.environ.get("FLEET_NPM_REGISTRY", "https://registry.npmjs.org").rstrip("/")
PYPI = os.environ.get("FLEET_PYPI_URL", "https://pypi.org").rstrip("/")
DEPS = os.environ.get("FLEET_TOOLS_DEPS") or os.path.join(ROOT, "deps", "tools")
TOOLS_HOME = os.environ.get("FLEET_TOOLS_HOME") or os.path.join(HOME, ".local", "lib", "fleet-tools")
TOOLS_BIN = os.environ.get("FLEET_TOOLS_BIN") or os.path.join(HOME, ".local", "bin")
TTY = os.environ.get("FLEET_TOOLS_TTY", "/dev/tty")
GIT_BASE = os.environ.get("FLEET_GIT_BASE", "https://github.com").rstrip("/")
# The browsers whose saved passwords agentic-password-injector reads (its defaultStoreOrder); any other choice leaves
# it the macOS Keychain only.
INJECTOR_STORES = ("Helium", "Vivaldi", "Arc")
WRAPPER_MARK = "# fleet-tools wrapper"
RC_BEGIN = "# >>> fleet cdp browser (tmux-agent-fleet-kit) >>>"
RC_END = "# <<< fleet cdp browser <<<"
# choice -> the app bundle name (also the CDP_BROWSER_APP value without .app). Chromium-family only: the kit's
# browser work and the password injector speak CDP.
BROWSERS = {
    "helium": "Helium", "vivaldi": "Vivaldi", "chrome": "Google Chrome", "brave": "Brave Browser",
    "arc": "Arc", "chromium": "Chromium", "edge": "Microsoft Edge",
}
# On Linux (WSL 2) the browser runs on the Windows side and cdp-toolkit's WSL launcher starts it by its lowercase
# choice name (`cdp browser-launch --browser <choice>`), so CDP_BROWSER_APP holds the choice, not an app name.
WSL_BROWSERS = ("edge", "chrome", "vivaldi", "brave", "helium", "arc")
TIMEOUT = 20


def os_name():
    """darwin or linux: FLEET_BOOTSTRAP_OS (uname -s style, as bootstrap.sh reads it) or this machine."""
    raw = (os.environ.get("FLEET_BOOTSTRAP_OS") or os.uname().sysname).lower()
    return "darwin" if raw.startswith("darwin") else "linux" if raw.startswith("linux") else raw


OS = os_name()


class Refused(Exception):
    pass


def out(msg):
    print("    " + msg, flush=True)


def fail(msg):
    print("FAIL tools: " + msg, file=sys.stderr, flush=True)


def now():
    v = os.environ.get("FLEET_NOW")
    if v:
        return datetime.datetime.fromisoformat(v.replace("Z", "+00:00"))
    return datetime.datetime.now(datetime.timezone.utc)


def parse_time(s):
    return datetime.datetime.fromisoformat(re.sub(r"\.\d+", "", s).replace("Z", "+00:00"))


def fetch_json(url, headers=None):
    req = urllib.request.Request(url, headers=dict(headers or {}, **{"User-Agent": "fleet-bootstrap-tools"}))
    try:
        with urllib.request.urlopen(req, timeout=TIMEOUT) as r:
            return json.load(r)
    except urllib.error.HTTPError as ex:
        if ex.code == 404:
            return None
        raise Refused("%s: HTTP %s" % (url, ex.code))
    except (urllib.error.URLError, FileNotFoundError) as ex:
        reason = getattr(ex, "reason", ex)
        if isinstance(reason, FileNotFoundError) or isinstance(ex, FileNotFoundError):
            return None
        raise Refused("%s: %s" % (url, reason))
    except ValueError as ex:
        raise Refused("%s: not JSON (%s)" % (url, ex))


def repo_of_url(url):
    m = re.search(r"github\.com[/:]([A-Za-z0-9_.-]+)/([A-Za-z0-9_.-]+?)(?:\.git)?/?$", url or "")
    return ("%s/%s" % (m.group(1), m.group(2))).lower() if m else ""


def owner_ok(pin):
    owner = pin["repository"].split("/")[0]
    if owner not in ALLOWED_OWNERS:
        raise Refused("pin repository %s: %s is not an allowed owner" % (pin["repository"], owner))


def repo_url(repo):
    return "%s/%s.git" % (GIT_BASE, repo)


# ------------------------------------------------------------------ npm
def npm_packument(name):
    return fetch_json("%s/%s" % (NPM, name.replace("/", "%2f")))


def npm_verify(pin):
    """Refused unless the pinned npm version is the pinned repo's own, trusted-published, attested build."""
    owner_ok(pin)
    pkg, ver, repo = pin["package"], pin["version"], pin["repository"].lower()
    doc = npm_packument(pkg)
    if not doc or ver not in (doc.get("versions") or {}):
        raise Refused("%s@%s is not on the registry" % (pkg, ver))
    m = doc["versions"][ver]
    got = repo_of_url((m.get("repository") or {}).get("url") if isinstance(m.get("repository"), dict) else m.get("repository"))
    if got != repo:
        raise Refused("%s@%s: repository is %s, the pin says %s" % (pkg, ver, got or "missing", repo))
    tp = (m.get("_npmUser") or {}).get("trustedPublisher") or {}
    if tp.get("id") != "github":
        raise Refused("%s@%s: not published by a GitHub Actions trusted publisher" % (pkg, ver))
    integ = (m.get("dist") or {}).get("integrity")
    if integ != pin["integrity"]:
        raise Refused("%s@%s: registry integrity %s differs from the pin's" % (pkg, ver, integ))
    att = fetch_json("%s/-/npm/v1/attestations/%s@%s" % (NPM, pkg.replace("/", "%2f"), ver))
    slsa = [a for a in (att or {}).get("attestations", []) if "slsa.dev/provenance" in a.get("predicateType", "")]
    if not slsa:
        raise Refused("%s@%s: no provenance attestation" % (pkg, ver))
    try:
        stmt = json.loads(base64.b64decode(slsa[0]["bundle"]["dsseEnvelope"]["payload"]))
        wf = stmt["predicate"]["buildDefinition"]["externalParameters"]["workflow"]
        builder = stmt["predicate"]["runDetails"]["builder"]["id"]
        digests = [s.get("digest", {}).get("sha512") for s in stmt.get("subject", [])]
    except (KeyError, ValueError, TypeError) as ex:
        raise Refused("%s@%s: unreadable provenance attestation (%s)" % (pkg, ver, ex))
    if repo_of_url(wf.get("repository")) != repo:
        raise Refused("%s@%s: built from %s, not %s" % (pkg, ver, wf.get("repository"), repo))
    if not str(builder).startswith("https://github.com/actions/runner/github-hosted"):
        raise Refused("%s@%s: built on %s, not a GitHub-hosted runner" % (pkg, ver, builder))
    want = base64.b64decode(pin["integrity"].split("-", 1)[1]).hex()
    if want not in digests:
        raise Refused("%s@%s: the attestation's digest is not the pinned integrity" % (pkg, ver))
    return doc


def own_trusted(name, ver):
    doc = npm_packument(name) or {}
    m = (doc.get("versions") or {}).get(ver) or {}
    r = m.get("repository")
    owner = repo_of_url(r.get("url") if isinstance(r, dict) else r).split("/")[0]
    return owner in ALLOWED_OWNERS and ((m.get("_npmUser") or {}).get("trustedPublisher") or {}).get("id") == "github"


def cutoff_iso(pin):
    """Dependencies resolve only to versions older than min_age_days (npm --before). The pinned package itself is
    installed by its exact tarball URL, so the cutoff never applies to it."""
    return (now() - datetime.timedelta(days=int(pin.get("min_age_days", 7)))).strftime("%Y-%m-%dT%H:%M:%SZ")


def npm_check_tree(pin, prefix):
    """Every third-party package in the resolved lock is older than min_age_days, and the root is the pinned build."""
    lock = json.load(open(os.path.join(prefix, "package-lock.json")))
    pk = {}
    for k, v in (lock.get("packages") or {}).items():  # npm can key them as ../../<abs>/node_modules/x
        i = k.find("node_modules/")
        if i >= 0:
            pk[k[i:]] = v
    root = pk.get("node_modules/" + pin["package"]) or {}
    if root.get("version") != pin["version"] or root.get("integrity") not in (None, pin["integrity"]):
        raise Refused("%s: installed %s (%s) is not the pinned build" % (pin["package"], root.get("version"), root.get("integrity")))
    days = int(pin.get("min_age_days", 7))
    cutoff = now() - datetime.timedelta(days=days)
    for path, meta in sorted(pk.items()):
        if path == "node_modules/" + pin["package"] or meta.get("link"):
            continue
        name = path.rsplit("node_modules/", 1)[-1]
        ver = meta.get("version")
        doc = npm_packument(name) or {}
        t = (doc.get("time") or {}).get(ver)
        if not t:
            raise Refused("%s: dependency %s@%s has no publish time" % (pin["package"], name, ver))
        if parse_time(t) > cutoff and not own_trusted(name, ver):
            raise Refused("%s: dependency %s@%s is younger than %d days (published %s)" % (pin["package"], name, ver, days, t))


def is_ours(path):
    """A bin in TOOLS_BIN this module put there: a link into TOOLS_HOME, a uv tool link, or our wrapper."""
    if os.path.islink(path):
        tgt = os.path.realpath(path)
        return tgt.startswith(os.path.realpath(TOOLS_HOME) + os.sep)
    try:
        with open(path) as f:
            return WRAPPER_MARK in f.read(400)
    except (OSError, UnicodeDecodeError):
        return False


def link(dst, src, tool):
    if os.path.lexists(dst):
        if os.path.islink(dst) and os.readlink(dst) == src:
            return True
        if not is_ours(dst):
            out("warn: %s: %s is not ours (another install), left alone" % (tool, dst))
            return False
        os.unlink(dst)
    os.symlink(src, dst)
    return True


def npm_install(pin, dry):
    tool, ver = pin["tool"], pin["version"]
    final = os.path.join(TOOLS_HOME, tool, ver)
    if os.path.exists(os.path.join(final, ".verified")):
        if not dry:
            npm_link(pin, final)
        return "kept"
    doc = npm_verify(pin)
    tarball = ((doc["versions"][ver].get("dist") or {}).get("tarball")
               or "%s/%s/-/%s-%s.tgz" % (NPM, pin["package"], pin["package"].split("/")[-1], ver))
    if dry:
        out("[dry-run] would install %s %s (npm %s, provenance checked) into %s" % (tool, ver, pin["package"], final))
        return "dry"
    if not shutil.which("npm"):
        raise Refused("npm is not on PATH")
    os.makedirs(os.path.join(TOOLS_HOME, tool), exist_ok=True)
    stage = os.path.realpath(tempfile.mkdtemp(prefix=".stage-", dir=os.path.join(TOOLS_HOME, tool)))
    try:
        with open(os.path.join(stage, "package.json"), "w") as f:
            f.write('{"private": true}\n')
        # An empty npmrc: the person's own min-release-age would clash with --before, and nothing in theirs may
        # change what resolves. The registry is the one the checks above read.
        empty = os.path.join(stage, ".npmrc-empty")
        open(empty, "w").close()
        gempty = os.path.join(stage, ".npmrc-empty-global")
        open(gempty, "w").close()
        reg = ["--registry", NPM + "/"] if NPM.startswith("http") else []
        p = subprocess.run(["npm", "install", "--userconfig", empty, "--globalconfig", gempty] + reg + ["--prefix", stage, "--ignore-scripts", "--no-audit", "--no-fund",
                            "--save-exact", "--before", cutoff_iso(pin), tarball],
                           capture_output=True, text=True, timeout=600, cwd=stage)
        if p.returncode != 0:
            raise Refused("npm install failed: %s" % (p.stderr.strip().splitlines() or ["?"])[-1])
        npm_check_tree(pin, stage)
        open(os.path.join(stage, ".verified"), "w").write(json.dumps({"verifiedAt": now().isoformat()}) + "\n")
        if os.path.exists(final):
            shutil.rmtree(final)
        os.rename(stage, final)
    finally:
        if os.path.isdir(stage):
            shutil.rmtree(stage)
        if not os.listdir(os.path.join(TOOLS_HOME, tool)):
            os.rmdir(os.path.join(TOOLS_HOME, tool))
    npm_link(pin, final)
    return "installed"


def npm_link(pin, final):
    os.makedirs(TOOLS_BIN, exist_ok=True)
    for b in pin.get("bins", []):
        link(os.path.join(TOOLS_BIN, b), os.path.join(final, "node_modules", ".bin", b), pin["tool"])
    for name, rel in (pin.get("wrappers") or {}).items():
        dst = os.path.join(TOOLS_BIN, name)
        src = os.path.join(final, "node_modules", pin["package"], rel)
        body = '#!/bin/sh\n%s %s\nexec bun "%s" "$@"\n' % (WRAPPER_MARK, pin["version"], src)
        if os.path.lexists(dst) and not is_ours(dst):
            out("warn: %s: %s is not ours (another install), left alone" % (pin["tool"], dst))
            continue
        cur = open(dst).read() if os.path.isfile(dst) and not os.path.islink(dst) else None
        if cur != body:
            if os.path.lexists(dst):
                os.unlink(dst)
            with open(dst, "w") as f:
                f.write(body)
            os.chmod(dst, 0o755)


# ------------------------------------------------------------------ pypi
def pypi_verify(pin):
    owner_ok(pin)
    pkg, ver, repo = pin["package"], pin["version"], pin["repository"].lower()
    doc = fetch_json("%s/pypi/%s/%s/json" % (PYPI, pkg, ver))
    if not doc:
        raise Refused("%s==%s is not on PyPI" % (pkg, ver))
    urls = [repo_of_url(u) for u in ((doc.get("info") or {}).get("project_urls") or {}).values()]
    if repo not in urls:
        raise Refused("%s==%s: project URLs do not name %s" % (pkg, ver, repo))
    files = doc.get("urls") or []
    if not files:
        raise Refused("%s==%s: no files" % (pkg, ver))
    want = pin.get("files") or {}
    last = None
    for f in files:
        fn = f["filename"]
        if fn not in want:
            raise Refused("%s==%s: file %s is not in the pin" % (pkg, ver, fn))
        if f.get("digests", {}).get("sha256") != want[fn]:
            raise Refused("%s==%s: %s sha256 differs from the pin's" % (pkg, ver, fn))
        prov = fetch_json("%s/integrity/%s/%s/%s/provenance" % (PYPI, pkg, ver, urllib.parse.quote(fn)),
                          {"Accept": "application/vnd.pypi.integrity.v1+json"})
        pubs = [b.get("publisher") or {} for b in (prov or {}).get("attestation_bundles", [])]
        if not pubs:
            raise Refused("%s==%s: %s has no provenance attestation" % (pkg, ver, fn))
        if not any(p.get("kind") == "GitHub" and (p.get("repository") or "").lower() == repo for p in pubs):
            raise Refused("%s==%s: %s was published from %s, not %s" % (pkg, ver, fn,
                          ", ".join("%s:%s" % (p.get("kind"), p.get("repository")) for p in pubs), repo))
        t = parse_time(f.get("upload_time_iso_8601") or "1970-01-01T00:00:00Z")
        last = t if last is None or t > last else last
    missing = set(want) - {f["filename"] for f in files}
    if missing:
        raise Refused("%s==%s: pinned file(s) %s not on PyPI" % (pkg, ver, ", ".join(sorted(missing))))
    return last


def pypi_install(pin, dry):
    tool, ver = pin["tool"], pin["version"]
    exe = os.path.join(TOOLS_BIN, pin["bins"][0])
    if os.path.lexists(exe):
        got = version_of(pin)
        if got == ver:
            return "kept"
        if not uv_owned(exe) and not is_ours(exe):
            out("warn: %s: %s is another install (%s), left alone" % (tool, exe, got or "no version"))
            return "foreign"
    last = pypi_verify(pin)
    if dry:
        out("[dry-run] would install %s %s (PyPI, provenance checked) with uv tool install" % (tool, ver))
        return "dry"
    if not shutil.which("uv"):
        raise Refused("uv is not on PATH")
    days = int(pin.get("min_age_days", 7))
    cutoff = (now() - datetime.timedelta(days=days)).strftime("%Y-%m-%dT%H:%M:%SZ")
    own = (last + datetime.timedelta(seconds=1)).strftime("%Y-%m-%dT%H:%M:%SZ")
    # One wheel at a time: on WSL 1, uv's parallel cache-to-venv copies run out of memory ("Cannot allocate memory
    # (os error 12)", 5 of 8 runs; 0 of 8 at one at a time). It costs a few seconds for one tool. An ENOMEM that
    # still happens is retried once; any other failure is not.
    env = dict(os.environ, UV_TOOL_BIN_DIR=TOOLS_BIN, UV_CONCURRENT_INSTALLS="1")
    argv = ["uv", "tool", "install", "--force", "--exclude-newer", cutoff,
            "--exclude-newer-package", "%s=%s" % (pin["package"], own), "%s==%s" % (pin["package"], ver)]
    for attempt in (1, 2):
        p = subprocess.run(argv, capture_output=True, text=True, timeout=900, env=env)
        if p.returncode == 0:
            return "installed"
        if attempt == 1 and "os error 12" in p.stderr:
            out("warn: %s: uv tool install ran out of memory (os error 12); retrying once" % tool)
            continue
        break
    raise Refused("uv tool install failed: %s" % (p.stderr.strip().splitlines() or ["?"])[-1])


def uv_owned(exe):
    if not shutil.which("uv"):
        return False
    try:
        d = subprocess.run(["uv", "tool", "dir"], capture_output=True, text=True, timeout=TIMEOUT).stdout.strip()
    except (OSError, subprocess.TimeoutExpired):
        return False
    return bool(d) and os.path.realpath(exe).startswith(os.path.realpath(d) + os.sep)


# ------------------------------------------------------------------ whosaid full install (git, pinned commit)
GIT_ENV = dict(os.environ, GIT_TERMINAL_PROMPT="0", GIT_ASKPASS="true")


def git(*args, cwd=None, timeout=300):
    p = subprocess.run(["git"] + list(args), capture_output=True, text=True, timeout=timeout, cwd=cwd, env=GIT_ENV,
                       stdin=subprocess.DEVNULL)
    if p.returncode != 0:
        raise Refused("git %s failed: %s" % (args[0], (p.stderr.strip().splitlines() or ["?"])[-1]))
    return p.stdout.strip()


def full_remote_commit(full):
    """The commit the pinned tag names on the remote (an annotated tag is peeled); Refused unless it is the pin's."""
    tag = full["tag"]
    lines = git("ls-remote", "--tags", repo_url(full["repository"]), "refs/tags/%s" % tag, "refs/tags/%s^{}" % tag).splitlines()
    refs = dict((l.split("\t")[1], l.split("\t")[0]) for l in lines if "\t" in l)
    got = refs.get("refs/tags/%s^{}" % tag) or refs.get("refs/tags/%s" % tag)
    if not got:
        raise Refused("%s has no tag %s" % (full["repository"], tag))
    if got != full["commit"]:
        raise Refused("tag %s of %s resolves to %s, the pin says %s" % (tag, full["repository"], got, full["commit"]))
    return got


def full_link(pin, dest):
    """~/.local/bin/whosaid -> the checkout's whosaid, replacing only a link we or uv made."""
    dst, src = os.path.join(TOOLS_BIN, pin["bins"][0]), os.path.join(dest, pin["bins"][0])
    if os.path.islink(dst) and os.path.realpath(dst) == os.path.realpath(src):
        return
    if os.path.lexists(dst) and not (os.path.islink(dst) and (is_ours(dst) or uv_owned(dst))):
        raise Refused("%s is another install, left alone" % dst)
    if os.path.lexists(dst):
        os.unlink(dst)
    os.symlink(src, dst)


def git_checkout(spec, base, dry, then):
    """A verified shallow clone of spec's public tag at $FLEET_TOOLS_HOME/<base>/<tag>: the tag must name the pinned
    commit on the remote and in the clone. Returns (state, dest): kept (a .verified checkout at the commit), dry, or
    fresh (cloned or already at the commit, not verified yet; the caller writes .verified after its install step)."""
    owner_ok(spec)
    tag, commit = spec["tag"], spec["commit"]
    root = os.path.join(TOOLS_HOME, base)
    dest = os.path.join(root, tag)
    at_pin = lambda: os.path.isdir(os.path.join(dest, ".git")) and git("rev-parse", "HEAD", cwd=dest) == commit
    if os.path.exists(os.path.join(dest, ".verified")) and at_pin():
        return "kept", dest
    if not shutil.which("git"):
        raise Refused("git is not on PATH (the bootstrap installs it)")
    full_remote_commit(spec)
    if dry:
        out("[dry-run] would clone %s %s (commit %s, checked) into %s and %s"
            % (spec["repository"], tag, commit[:12], dest, then))
        return "dry", dest
    os.makedirs(root, exist_ok=True)
    if not at_pin():
        stage = os.path.realpath(tempfile.mkdtemp(prefix=".stage-", dir=root))
        try:
            git("-c", "advice.detachedHead=false", "clone", "--quiet", "--depth", "1", "--branch", tag,
                repo_url(spec["repository"]), stage, timeout=900)
            head = git("rev-parse", "HEAD", cwd=stage)
            if head != commit:  # the tag moved between ls-remote and clone
                raise Refused("the clone of %s is at %s, the pin says %s" % (tag, head, commit))
            if os.path.exists(dest):
                shutil.rmtree(dest)
            os.rename(stage, dest)
        finally:
            if os.path.isdir(stage):
                shutil.rmtree(stage)
            if not os.listdir(root):
                os.rmdir(root)
    return "fresh", dest


def mark_verified(dest, commit):
    open(os.path.join(dest, ".verified"), "w").write(json.dumps({"commit": commit, "verifiedAt": now().isoformat()}) + "\n")


def full_install(pin, dry):
    full = pin.get("full")
    if not full:
        raise Refused("deps/tools/%s.json has no full pin (repository, tag, commit)" % pin["tool"])
    state, dest = git_checkout(full, "whosaid-full", dry, "run ./bootstrap.sh --yes")
    if state == "kept":
        if not dry:
            full_link(pin, dest)
        return "kept"
    if state == "dry":
        return "dry"
    # It runs from its final place: whosaid install links ~/.local/bin/whosaid to it and refuses a temp checkout.
    env = dict(os.environ, UV_EXCLUDE_NEWER=cutoff_iso(pin), WHOSAID_INSTALL_DIR=TOOLS_BIN)
    out("whosaid-full: running ./bootstrap.sh --yes in %s (models and ffmpeg, several GB on first run)" % dest)
    try:
        p = subprocess.run(["./bootstrap.sh", "--yes"], cwd=dest, env=env, stdin=subprocess.DEVNULL, timeout=3600)
    except subprocess.TimeoutExpired:
        raise Refused("./bootstrap.sh --yes ran past 3600s")
    if p.returncode != 0:
        raise Refused("./bootstrap.sh --yes exited %d (its output is above); rerun to retry" % p.returncode)
    full_link(pin, dest)
    mark_verified(dest, full["commit"])
    return "installed"


# ------------------------------------------------------------------ git channel (agent-chandlery skills)
def git_install(pin, dry):
    """A tool with no signed registry artifact: its pinned public tag and commit (git_checkout), then its own
    install command run from the checkout (agent-chandlery: `node bin/chandlery.mjs install --client claude
    --scope user`, the skills into ~/.claude/skills). No package manager runs, so nothing else is fetched."""
    cmd = pin["install"]
    state, dest = git_checkout(pin, pin["tool"], dry, "run " + " ".join(cmd))
    if state != "fresh":
        return state
    try:
        p = subprocess.run(cmd, cwd=dest, stdin=subprocess.DEVNULL, timeout=600)
    except subprocess.TimeoutExpired:
        raise Refused("%s ran past 600s" % " ".join(cmd))
    except OSError as ex:
        raise Refused("%s: %s" % (" ".join(cmd), ex))
    if p.returncode != 0:
        raise Refused("%s exited %d (its output is above); rerun to retry" % (" ".join(cmd), p.returncode))
    mark_verified(dest, pin["commit"])
    return "installed"


# ------------------------------------------------------------------ health
def version_of(pin):
    cmd = list((pin.get("health") or {}).get("version") or [])
    if not cmd:
        return None
    cwd = os.path.join(TOOLS_HOME, pin["tool"], pin["tag"]) if pin.get("channel") == "git" else None
    if cwd is None and os.path.exists(os.path.join(TOOLS_BIN, cmd[0])):
        cmd[0] = os.path.join(TOOLS_BIN, cmd[0])
    try:
        p = subprocess.run(cmd, capture_output=True, text=True, timeout=TIMEOUT, stdin=subprocess.DEVNULL, cwd=cwd)
    except (OSError, subprocess.TimeoutExpired):
        return None
    m = re.search(r"\d+\.\d+\.\d+", p.stdout + p.stderr)
    return m.group(0) if p.returncode == 0 and m else None


def mcp_health(cmd):
    """Start the MCP server, send initialize, expect a result with serverInfo within TIMEOUT seconds."""
    path = os.path.join(TOOLS_BIN, cmd)
    req = {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {
        "protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "fleet-bootstrap", "version": "1"}}}
    try:
        p = subprocess.Popen([path], stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True)
    except OSError as ex:
        return "could not start (%s)" % ex.strerror
    try:
        p.stdin.write(json.dumps(req) + "\n")
        p.stdin.flush()
        end = time.time() + TIMEOUT
        while time.time() < end:
            r, _, _ = select.select([p.stdout], [], [], max(0.1, end - time.time()))
            if not r:
                break
            line = p.stdout.readline()
            if not line:
                return "exited without answering initialize"
            try:
                msg = json.loads(line)
            except ValueError:
                continue
            if msg.get("id") == 1:
                return None if (msg.get("result") or {}).get("serverInfo") else "initialize returned no serverInfo"
        return "no answer to initialize in %ds" % TIMEOUT
    except (BrokenPipeError, OSError):
        return "exited without answering initialize"
    finally:
        try:
            p.kill()
        except OSError:
            pass
        p.wait()


def health(pin):
    h = pin.get("health") or {}
    if "mcp" in h:
        err = mcp_health(h["mcp"])
        if err:
            raise Refused("health check: MCP server %s %s" % (h["mcp"], err))
        return pin["version"]
    got = version_of(pin)
    if got != pin["version"]:
        raise Refused("health check: %s printed %s, want %s" % (" ".join(h.get("version") or []), got or "no version", pin["version"]))
    return got


# ------------------------------------------------------------------ mcp registration
def register_mcp(pin, dry):
    m = pin.get("mcp")
    if not m:
        return True
    cmd = os.path.join(TOOLS_BIN, m["command"])
    if not shutil.which("claude"):
        out("warn: mcp %s: no claude on PATH; register it later with: claude mcp add --scope user %s -- %s" % (m["name"], m["name"], cmd))
        return True
    got = subprocess.run(["claude", "mcp", "get", m["name"]], capture_output=True, text=True, timeout=60)
    if got.returncode == 0:
        out("ok: mcp %s already registered" % m["name"])
        return True
    if dry:
        out("[dry-run] would register mcp %s: claude mcp add --scope user %s -- %s" % (m["name"], m["name"], cmd))
        return True
    p = subprocess.run(["claude", "mcp", "add", "--scope", "user", m["name"], "--", cmd], capture_output=True, text=True, timeout=60)
    if p.returncode != 0:
        fail("mcp %s: claude mcp add failed: %s" % (m["name"], (p.stderr.strip().splitlines() or ["?"])[-1]))
        return False
    out("ok: mcp %s registered" % m["name"])
    return True


# ------------------------------------------------------------------ cdp-toolkit and the browser helper
def cdp_toolkit():
    helper = os.path.join(ROOT, "bin", "fleet-cdp-toolkit")
    try:
        ver = subprocess.run([helper, "version"], capture_output=True, text=True, timeout=TIMEOUT).stdout.strip()
        got = subprocess.run([helper, "path"], capture_output=True, text=True, timeout=TIMEOUT)
    except (OSError, subprocess.TimeoutExpired) as ex:
        out("warn: cdp-toolkit: could not run bin/fleet-cdp-toolkit (%s)" % ex)
        return
    if got.returncode == 0:
        out("ok: cdp-toolkit %s" % ver)
    else:
        out("warn: cdp-toolkit %s is not installed yet (install/claude.sh installs it: bin/fleet-cdp-toolkit install)" % ver)


def app_dirs():
    raw = os.environ.get("FLEET_BROWSER_APP_DIRS") or "/Applications:%s/Applications" % HOME
    return [d for d in raw.split(":") if d]


def installed_browsers():
    return [c for c, app in BROWSERS.items() if any(os.path.isdir(os.path.join(d, app + ".app")) for d in app_dirs())]


def rc_path():
    if os.environ.get("FLEET_TOOLS_RC"):
        return os.environ["FLEET_TOOLS_RC"]
    sh = os.path.basename(os.environ.get("SHELL") or ("zsh" if OS == "darwin" else "bash"))
    bash = ".bash_profile" if OS == "darwin" else ".bashrc"
    return os.path.join(HOME, {"zsh": ".zshrc", "bash": bash}.get(sh, ".profile"))


def current_choice(rc):
    try:
        text = open(rc).read()
    except OSError:
        return None
    m = re.search(re.escape(RC_BEGIN) + r'\nexport CDP_BROWSER_APP="([^"]*)"\n' + re.escape(RC_END), text)
    return m.group(1) if m else None


def ask_browser(found, label=None):
    try:
        fd, rd = open(TTY, "a"), open(TTY, "r")
    except OSError:
        return None
    with fd, rd:
        fd.write("    CDP browser for the kit's browser work (the browser the fleet drives over its debug port):\n")
        for i, c in enumerate(found, 1):
            fd.write("      %d) %s (%s)\n" % (i, c, label or BROWSERS[c]))
        fd.write("    pick a number, or Enter to skip: ")
        fd.flush()
        ans = rd.readline().strip()
    if ans.isdigit() and 1 <= int(ans) <= len(found):
        return found[int(ans) - 1]
    return None


def wsl_browsers_found():
    """The Windows browsers cdp-toolkit (3.17.0+) finds from inside WSL, in WSL_BROWSERS order (edge first); [] off
    WSL, when cdp-toolkit is not installed yet, or on any error. FLEET_CDP_BROWSER_LIST names another command (tests)."""
    argv = [os.environ["FLEET_CDP_BROWSER_LIST"]] if os.environ.get("FLEET_CDP_BROWSER_LIST") else None
    try:
        if not argv:
            helper = os.path.join(ROOT, "bin", "fleet-cdp-toolkit")
            if subprocess.run([helper, "path"], capture_output=True, text=True, timeout=TIMEOUT).returncode != 0:
                return []
            argv = [helper, "cli"]
        doc = json.loads(subprocess.run(argv + ["browser-list", "--json"], capture_output=True, text=True,
                                        timeout=TIMEOUT).stdout)
    except (OSError, subprocess.TimeoutExpired, ValueError):
        return []
    if not isinstance(doc, dict) or not doc.get("wsl"):
        return []
    have = {b.get("choice") for b in doc.get("browsers") or [] if isinstance(b, dict) and b.get("found")}
    return [c for c in WSL_BROWSERS if c in have]


def browser_linux(choice, yes, dry):
    """WSL 2: the browser is a Windows app that cdp-toolkit's WSL mode starts and reaches (it finds the Windows host
    itself, so no CDP_BASE is pinned here). Only CDP_BROWSER_APP=<choice> goes in the rc; no /Applications picker
    and no fleet-cdp-browser link (it starts macOS apps). With no choice yet, `cdp browser-list --json` says which
    Windows browsers are there: a terminal gets a picker, --yes takes edge when it is found."""
    rc = rc_path()
    have = current_choice(rc)
    if os.environ.get("CDP_BASE"):
        out("ok: CDP browser at CDP_BASE=%s" % os.environ["CDP_BASE"])
    found = []
    if not choice and not have:
        found = wsl_browsers_found()
        if found:
            out("Windows browsers found: %s" % ", ".join(found))
            if not yes:
                choice = ask_browser(found, "Windows")
            elif "edge" in found:
                choice = "edge"
    if choice:
        if have == choice:
            out("ok: CDP_BROWSER_APP=%s (in %s)" % (choice, rc))
        elif dry:
            out("[dry-run] would set CDP_BROWSER_APP=%s in %s" % (choice, rc))
        else:
            write_rc(rc, choice)
        return choice
    if have:
        out("ok: CDP_BROWSER_APP=%s (in %s)" % (have, rc))
    else:
        out("warn: CDP browser not chosen; rerun with --browser <%s> (edge is on every Windows PC) to set "
            "CDP_BROWSER_APP, the Windows browser cdp-toolkit starts" % "|".join(found or WSL_BROWSERS))
    return have


def browser(choice, yes, dry):
    if OS != "darwin":
        return browser_linux(choice, yes, dry)
    rc = rc_path()
    have = current_choice(rc)
    found = installed_browsers()
    app = have
    if not choice and have:
        out("ok: CDP_BROWSER_APP=%s (in %s)" % (have, rc))
    elif not choice:
        if not yes and found:
            out("installed browsers: %s" % ", ".join(found))
            choice = ask_browser(found)
        if not choice:
            out("warn: CDP browser not chosen; rerun with --browser <%s> to set CDP_BROWSER_APP" % "|".join(BROWSERS))
    if choice:
        app = BROWSERS[choice]
        if choice not in found:
            out("warn: %s.app is not in %s" % (app, " or ".join(app_dirs())))
        if have == app:
            out("ok: CDP_BROWSER_APP=%s (in %s)" % (app, rc))
        elif dry:
            out("[dry-run] would set CDP_BROWSER_APP=%s in %s" % (app, rc))
        else:
            write_rc(rc, app)
    helper_link(dry)
    return app


APINJ_STORE = ".local/share/agentic-password-injector/secrets.json"


def injector_note_linux():
    """On Linux (WSL 2) the injector (0.19.0+) reads its own encrypted file store, or libsecret when forced or when an
    unlocked keyring runs; browser saved passwords are macOS only. The person sets the store up with their own logins."""
    forced = os.environ.get("APINJ_SECRET_STORE", "")
    if forced and forced != "file":
        out("ok: agentic-password-injector uses %s (APINJ_SECRET_STORE); nothing is preloaded" % forced)
        return
    if os.path.exists(os.path.join(os.path.expanduser("~"), APINJ_STORE)):
        out("ok: agentic-password-injector reads its encrypted store at ~/%s (browser saved passwords are macOS "
            "only); nothing is preloaded" % APINJ_STORE)
        return
    out("warn: agentic-password-injector: no secret store here yet (browser saved passwords are macOS only); nothing is "
        "preloaded. Add your own: set APINJ_STORE_PASSPHRASE or write a chmod 600 "
        "~/.config/agentic-password-injector/passphrase, run `apinj-secret-store init`, then "
        "`apinj-secret-store add -s apinj:NAME -a USER -j ORIGIN` with the secret on stdin")


def injector_note(app):
    """Where the password injector will find logins. Nothing of anyone else's is put in: the person adds their own."""
    if OS != "darwin":
        injector_note_linux()
        return
    if not app:
        return
    if app in INJECTOR_STORES:
        out("ok: agentic-password-injector reads the logins saved in %s and the macOS Keychain; nothing is preloaded: "
            "add your own logins and TOTP seeds with its save_credential and save_totp tools" % app)
    else:
        out("warn: agentic-password-injector cannot read %s's saved passwords (it reads %s and the macOS Keychain); "
            "save your logins to the Keychain with its save_credential tool" % (app, ", ".join(INJECTOR_STORES)))


def write_rc(rc, app):
    block = '%s\nexport CDP_BROWSER_APP="%s"\n%s\n' % (RC_BEGIN, app, RC_END)
    if os.path.islink(rc):
        out("warn: %s is a symlink (managed elsewhere), not edited; add these lines to it:" % rc)
        for line in block.splitlines():
            out("  " + line)
        return
    text = open(rc).read() if os.path.exists(rc) else ""
    pat = re.compile(re.escape(RC_BEGIN) + r".*?" + re.escape(RC_END) + r"\n?", re.S)
    new = pat.sub(block, text) if pat.search(text) else text + ("" if not text or text.endswith("\n") else "\n") + block
    tmp = rc + ".fleet-tmp"
    with open(tmp, "w") as f:
        f.write(new)
    os.replace(tmp, rc)
    out("ok: CDP_BROWSER_APP=%s (in %s)" % (app, rc))


def helper_link(dry):
    src = os.path.join(ROOT, "bin", "fleet-cdp-browser")
    dst = os.path.join(TOOLS_BIN, "fleet-cdp-browser")
    if os.path.islink(dst) and os.readlink(dst) == src:
        out("ok: fleet-cdp-browser (launches CDP_BROWSER_APP with its debug port)")
        return
    if dry:
        out("[dry-run] would link %s -> %s" % (dst, src))
        return
    os.makedirs(TOOLS_BIN, exist_ok=True)
    if os.path.lexists(dst):
        if not os.path.islink(dst):
            out("warn: %s is not ours, left alone" % dst)
            return
        os.unlink(dst)
    os.symlink(src, dst)
    out("ok: fleet-cdp-browser (launches CDP_BROWSER_APP with its debug port)")


# ------------------------------------------------------------------ main
USAGE = ("usage: install/tools.sh [--dry-run] [--yes] [--browser %s] [--only T,T] [--skip T,T] [--no-mcp] [--whosaid-full]"
         % "|".join(BROWSERS))


def load_pins():
    pins = []
    for fn in sorted(os.listdir(DEPS)):
        if fn.endswith(".json"):
            with open(os.path.join(DEPS, fn)) as f:
                pins.append(json.load(f))
    return pins


def usage(msg):
    print("tools.sh: %s\n%s" % (msg, USAGE), file=sys.stderr)
    return 2


def main(argv):
    dry = yes = no_mcp = False
    whosaid_full = os.environ.get("FLEET_WHOSAID_FULL") == "1"
    choice = os.environ.get("FLEET_BOOTSTRAP_BROWSER") or None
    only = skip = None
    i = 0
    while i < len(argv):
        a = argv[i]
        if a in ("-h", "--help"):
            print(__doc__)
            return 0
        if a == "--dry-run":
            dry = True
        elif a == "--yes":
            yes = True
        elif a == "--no-mcp":
            no_mcp = True
        elif a == "--whosaid-full":
            whosaid_full = True
        elif a in ("--browser", "--only", "--skip"):
            if i + 1 >= len(argv) or argv[i + 1].startswith("--"):
                return usage("%s needs a value" % a)
            i += 1
            if a == "--browser":
                choice = argv[i]
            elif a == "--only":
                only = [x for x in argv[i].split(",") if x]
            else:
                skip = [x for x in argv[i].split(",") if x]
        else:
            return usage("unknown argument %s" % a)
        i += 1
    if choice is not None:
        choice = choice.lower()
        valid = BROWSERS if OS == "darwin" else WSL_BROWSERS
        if choice not in valid:
            return usage("--browser must be one of %s (got %s)" % ("|".join(valid), choice))
    if whosaid_full and OS != "darwin":
        return usage("--whosaid-full is macOS only (whosaid's own bootstrap.sh needs an Apple Silicon Mac)")
    pins = load_pins()
    names = [p["tool"] for p in pins]
    for x in (only or []) + (skip or []):
        if x not in names:
            return usage("no tool named %s (tools: %s)" % (x, ", ".join(names)))
    if whosaid_full and ((only and "whosaid" not in only) or (skip and "whosaid" in skip)):
        return usage("--whosaid-full needs whosaid (it is left out by --only or --skip)")
    if not sys.stdin.isatty() and not os.path.exists(TTY):
        yes = True
    print("tools%s:" % (" (dry run)" if dry else ""), flush=True)
    failed = 0
    # A tool can have one pin per platform (whosaid.json for macOS, whosaid-linux.json for Linux): the skip line is
    # only for a tool with no pin that fits this platform.
    fits = {p["tool"] for p in pins if not p.get("platforms") or OS in p["platforms"]}
    for pin in pins:
        tool = pin["tool"]
        if (only and tool not in only) or (skip and tool in skip):
            continue
        plats = pin.get("platforms")
        if plats and OS not in plats:
            if tool in fits:
                continue
            out("skip: %s is not available on %s yet (it is built for %s)" % (tool, "Linux" if OS == "linux" else OS,
                                                                            ", ".join("macOS" if p == "darwin" else p for p in plats)))
            continue
        try:
            if pin["channel"] == "git":
                need = pin.get("needs") or []
                state = git_install(pin, dry) if not missing(need) else None
            elif pin["channel"] == "npm":
                need = ["bun"] if pin.get("wrappers") else []
                state = npm_install(pin, dry) if not missing(need) else None
            elif pin["channel"] == "pypi":
                state = pypi_install(pin, dry)
            else:
                raise Refused("unknown channel %s" % pin["channel"])
            if state is None:
                raise Refused("%s is not on PATH (the bootstrap installs it)" % ", ".join(missing(need)))
            if state == "dry":
                if not no_mcp:
                    register_mcp(pin, dry)
                if whosaid_full and tool == "whosaid" and not run_full(pin, dry):
                    failed += 1
                continue
            if state == "foreign":
                continue
            if dry and state != "kept":
                continue
            ver = health(pin)
            out("ok: %s %s%s" % (tool, ver, " (commit %s)" % pin["commit"][:12] if pin["channel"] == "git" else ""))
            if not no_mcp and not register_mcp(pin, dry):
                failed += 1
        except Refused as ex:
            fail("%s: %s" % (tool, ex))
            failed += 1
            continue
        if whosaid_full and tool == "whosaid" and not run_full(pin, dry):
            failed += 1
    cdp_toolkit()
    app = browser(choice, yes, dry)
    if not (only and "agentic-password-injector" not in only) and not (skip and "agentic-password-injector" in skip):
        injector_note(app)
    return 1 if failed else 0


def run_full(pin, dry):
    """--whosaid-full after the PyPI step; False on a refusal (printed)."""
    try:
        if full_install(pin, dry) != "dry":
            health(pin)
            out("ok: whosaid-full %s (commit %s)" % (pin["full"]["tag"], pin["full"]["commit"][:12]))
        return True
    except Refused as ex:
        fail("whosaid-full: %s" % ex)
        return False


def missing(cmds):
    return [c for c in cmds if not shutil.which(c)]


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))

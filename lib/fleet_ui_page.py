#!/usr/bin/env python3
"""The Fleet UI page ready built, from the kit's own GitHub Release (#1021), so no one needs bun.

.github/workflows/ready-page.yml builds ui/ from the release tag's commit and puts two files on that release:
  fleet-page-X.Y.Z.json    {"schema": 1, "version", "source", "commit", "sha256", "size", "files": {path: sha256}}
  fleet-page-X.Y.Z.tar.gz  the built page (what `bun run build` writes to ui/dist)

install() takes the page for this kit's VERSION into ui/dist. It is used only when all of these hold:
  - the record names this version, and its "source" is the id of this kit's own ui/ (fleet_ui.page_inputs), so a
    checkout with changes in ui/ never gets it;
  - the archive has the record's sha256 and size, and holds exactly the files the record lists, each with its sha256;
  - the page's own built-from.txt names the same source.
The record stays beside the page as ui/dist/ready.json, so a page damaged later is noticed too (damaged()).

The checksums catch a damaged download. Both files come from the same release, so they can't show that someone swapped
both; the workflow's build provenance attestation does (gh attestation verify, docs/ui/release.md). The kit does not
check that one itself: it needs gh and a sign-in.

  python3 lib/fleet_ui_page.py pack --out DIR --commit SHA    write both files from ui/dist (the workflow runs this)
  python3 lib/fleet_ui_page.py check                          download this version's page and check it, install nothing
  fleet ui page                                              install() from a terminal or an installer; never builds

env: FLEET_UI_PAGES  where the releases are (default https://github.com/sblattj/tmux-agent-fleet-kit/releases/download;
     FLEET_UPDATE_REPO changes the repo; a file:// address works; "off" fetches nothing)
Python 3.9+ stdlib only, and curl.
"""
import argparse
import gzip
import hashlib
import io
import json
import os
import re
import shutil
import subprocess
import sys
import tarfile

HERE = os.path.dirname(os.path.realpath(__file__))
KIT = os.path.dirname(HERE)
READY = "ready.json"
MAX_BYTES = 20 * 1024 * 1024
CONNECT_WAIT, RECORD_WAIT, PAGE_WAIT = 4, 8, 25  # seconds: with no network, opening waits 4 at most; all of it stays
#                                                  under the 60 an updater gives `fleet info-pane --after-update`


class NoPage(Exception):
    """There is no ready page for this kit (not published, offline, or ui/ was changed)."""


class NotYet(NoPage):
    """The release is there and carries no ready page: its workflow needs some minutes after a release."""


class BadPage(Exception):
    """A ready page was there and was refused."""


def version(kit=None):
    try:
        with open(os.path.join(kit or KIT, "VERSION"), encoding="utf-8") as f:
            v = f.read().strip()
    except (OSError, ValueError):
        v = ""
    return v if re.fullmatch(r"\d+\.\d+\.\d+", v) else None


def base():
    repo = os.environ.get("FLEET_UPDATE_REPO") or "sblattj/tmux-agent-fleet-kit"
    return (os.environ.get("FLEET_UI_PAGES") or "https://github.com/%s/releases/download" % repo).rstrip("/")


def names(v):
    return "fleet-page-%s.json" % v, "fleet-page-%s.tar.gz" % v


def sha(data):
    return hashlib.sha256(data).hexdigest()


def get(url, wait):
    """The bytes at URL. curl, as in fleet-update: a Mac's own python3 may hold no certificates."""
    curl = shutil.which("curl") or "/usr/bin/curl"
    try:
        p = subprocess.run([curl, "-fsSL", "--connect-timeout", str(CONNECT_WAIT), "--max-time", str(wait), "--max-filesize",
                            str(MAX_BYTES), "--write-out", "%{stderr}\n%{http_code}", url], stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                           stderr=subprocess.PIPE, timeout=wait + 5)
    except (OSError, subprocess.SubprocessError) as e:
        raise NoPage("curl could not run (%s)" % type(e).__name__)
    # no such file, over http or file://. By the status too: some curls end a 404 over HTTP/2 with 56, not 22
    if p.returncode == 37 or (p.returncode and p.stderr.split()[-1:] in ([b"404"], [b"410"])):
        raise NotYet("this release has no ready page (yet)")
    if p.returncode:
        raise NoPage("the download failed (curl exit %d). Is this computer online?" % p.returncode)
    return p.stdout


def read_record(data, v, url):
    """The release's record, checked against the version it must be for."""
    try:
        r = json.loads(data.decode("utf-8"))
        ok = (r["schema"] == 1 and isinstance(r["files"], dict) and "index.html" in r["files"]
              and all(isinstance(r[k], str) for k in ("version", "source", "sha256")) and isinstance(r["size"], int))
    except (ValueError, KeyError, TypeError):
        ok = False
    if not ok:
        raise BadPage("the ready page was refused: %s is damaged" % url)
    if r["version"] != v:
        raise BadPage("the ready page was refused: %s is for v%s, this kit is v%s" % (url, r["version"], v))
    return r


def unpack(data, record, url):
    """{path: bytes} of the archive; every byte is checked before anything is written."""
    if len(data) != record["size"] or sha(data) != record["sha256"]:
        raise BadPage("the ready page was refused: %s has the wrong checksum (%s, expected %s)" % (
            url, sha(data)[:12], record["sha256"][:12]))
    out = {}
    try:
        with tarfile.open(fileobj=io.BytesIO(data), mode="r:gz") as t:
            for m in t:
                parts = m.name.split("/")
                if not m.isfile() or m.name.startswith("/") or "\\" in m.name or {"", ".", ".."} & set(parts):
                    raise BadPage("the ready page was refused: %s holds %r" % (url, m.name))
                if m.size > MAX_BYTES:
                    raise BadPage("the ready page was refused: %s holds a file that is too big" % url)
                out[m.name] = t.extractfile(m).read()
    except (tarfile.TarError, OSError, EOFError):
        raise BadPage("the ready page was refused: %s can't be unpacked" % url)
    if {n: sha(b) for n, b in out.items()} != record["files"]:
        raise BadPage("the ready page was refused: %s does not hold the files its record lists" % url)
    if out.get("built-from.txt", b"").decode("ascii", "replace").strip() != record["source"]:
        raise BadPage("the ready page was refused: %s was built from other source than its record says" % url)
    return out


def installed_record(dist):
    """The ready page's record in DIST; None for a page built here; {} when the record itself can't be read."""
    path = os.path.join(dist, READY)
    if not os.path.lexists(path):
        return None
    try:
        with open(path, encoding="utf-8") as f:
            r = json.load(f)
        return r if isinstance(r, dict) and isinstance(r.get("files"), dict) and r["files"] else {}
    except (OSError, ValueError):
        return {}


def damaged(dist):
    """A ready page in DIST whose files are not the ones the release carried. A page built here has no record."""
    r = installed_record(dist)
    if r is None:
        return False
    try:
        for name, want in r["files"].items():
            with open(os.path.join(dist, name), "rb") as f:
                if sha(f.read()) != want:
                    return True
    except (OSError, KeyError):
        return True
    return False


def fetch(v, source):
    """(record, {path: bytes}) of the ready page of version V built from SOURCE, downloaded and checked."""
    where = base()
    if where == "off":
        raise NoPage("FLEET_UI_PAGES is off")
    rec_url, page_url = ("%s/v%s/%s" % (where, v, n) for n in names(v))
    record = read_record(get(rec_url, RECORD_WAIT), v, rec_url)
    if record["source"] != source:
        raise NoPage("ui/ here is not the source of v%s, so its ready page does not fit" % v)
    return record, unpack(get(page_url, PAGE_WAIT), record, page_url)


def install(force=False):
    """Put the ready page for this kit in ui/dist. Returns "installed" or "current"; NoPage or BadPage says why not,
    and then ui/dist is as it was."""
    import fleet_ui as ui
    if os.environ.get("FLEET_UI_DIST"):
        raise NoPage("$FLEET_UI_DIST names a page of your own")
    v, source = version(), ui.page_inputs()
    if not v or not source:
        raise NoPage("this kit has no version or no ui/ source")
    dist = os.path.join(ui.UI_DIR, "dist")
    if not force and ui.client_built() and not ui.client_old():
        r = installed_record(dist)
        if r is None or r.get("version") == v:
            return "current"
    record, files = fetch(v, source)
    files[READY] = (json.dumps(record, indent=1, sort_keys=True) + "\n").encode()
    parent = os.path.join(ui.UI_DIR, "node_modules")  # ignored by git, the same disk as dist
    new = os.path.join(parent, ".fleet-page-%d" % os.getpid())
    try:
        for name, data in files.items():
            path = os.path.join(new, *name.split("/"))
            os.makedirs(os.path.dirname(path), exist_ok=True)
            with open(path, "wb") as f:
                f.write(data)
        ui._swap_page(new, dist)
    except (OSError, ValueError) as e:
        raise NoPage("can't put the page in %s (%s)" % (dist, e))
    finally:
        shutil.rmtree(new, ignore_errors=True)
        try:
            os.rmdir(parent)  # only when empty: made here for the swap
        except OSError:
            pass
    return "installed"


def pack(out, commit):
    """Both release files from ui/dist, which must be a fresh build of this very ui/."""
    import fleet_ui as ui
    dist, v, source = os.path.join(ui.UI_DIR, "dist"), version(), ui.page_inputs()
    files = {}
    for root, _, found in os.walk(dist):
        for n in found:
            path = os.path.join(root, n)
            with open(path, "rb") as f:
                files[os.path.relpath(path, dist).replace(os.sep, "/")] = f.read()
    if not v or "index.html" not in files or READY in files:
        raise SystemExit("FAIL ui/dist holds no page built here (or VERSION is not X.Y.Z)")
    if files.get("built-from.txt", b"").decode().strip() != source:
        raise SystemExit("FAIL ui/dist was not built from this ui/")
    buf = io.BytesIO()  # no times, names or order from the machine: the same build packs to the same bytes
    with gzip.GzipFile(fileobj=buf, mode="wb", mtime=0) as z, tarfile.open(fileobj=z, mode="w") as t:
        for name in sorted(files):
            m = tarfile.TarInfo(name)
            m.size, m.mode = len(files[name]), 0o644
            t.addfile(m, io.BytesIO(files[name]))
    data = buf.getvalue()
    record = {"schema": 1, "version": v, "source": source, "commit": commit, "sha256": sha(data), "size": len(data),
              "files": {n: sha(b) for n, b in files.items()}}
    rec_name, page_name = names(v)
    os.makedirs(out, exist_ok=True)
    with open(os.path.join(out, page_name), "wb") as f:
        f.write(data)
    with open(os.path.join(out, rec_name), "w", encoding="utf-8") as f:
        f.write(json.dumps(record, indent=1, sort_keys=True) + "\n")
    print("OK %s: %d bytes, sha256 %s, source %s" % (page_name, len(data), record["sha256"], source))


def check():
    """Download and check this version's page as an install would: the release is done only when this says OK."""
    import fleet_ui as ui
    v = version()
    try:
        record, files = fetch(v, ui.page_inputs())
    except (NoPage, BadPage) as e:
        print("FAIL the ready page of v%s: %s" % (v, e))
        return 1
    print("OK the ready page of v%s: %d files, sha256 %s, built from commit %s" % (
        v, len(files), record["sha256"], record.get("commit")))
    return 0


def command():
    """`fleet ui page`: 0 when the page for this kit is in place, else 1 with the reason. Never builds."""
    try:
        how = install()
    except (NoPage, BadPage) as e:
        print("Fleet UI: no ready page was installed: %s. Fleet UI gets or builds its page when you open it." % e)
        return 1
    print("OK fleet ui page: %s" % ("already here" if how == "current" else "the ready page of v%s" % version()))
    return 0


if __name__ == "__main__":
    sys.path.insert(0, HERE)
    ap = argparse.ArgumentParser(prog="fleet_ui_page.py")
    sub = ap.add_subparsers(dest="verb", required=True)
    p = sub.add_parser("pack")
    p.add_argument("--out", required=True)
    p.add_argument("--commit", required=True)
    sub.add_parser("check")
    a = ap.parse_args()
    sys.exit(check() if a.verb == "check" else pack(a.out, a.commit))
sys.path += {os.path.dirname(os.path.realpath(__file__))}.difference(sys.path)  # this file may be loaded on its own
import fleet_state_guard  # noqa: E402,F401  only the installed kit uses the real records

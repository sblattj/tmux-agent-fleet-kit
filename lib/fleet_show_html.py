#!/usr/bin/env python3
"""fleet_show_html: a whole-page PNG of an .html file or http(s) URL for `fleet show` (issue #912).

    python3 lib/fleet_show_html.py SOURCE OUTDIR [--section N]   writes OUTDIR/page.png
    python3 lib/fleet_show_html.py SOURCE --sections              prints N<TAB>page N<TAB>WxH per slice

stdout (capture): `page<TAB>WxH<TAB>SECTIONS`, `browser<TAB>PATH`, and `section<TAB>N` with --section; errors
`FAIL ...` on stderr, exit 2.

It starts a throwaway headless TEST browser, never the human's: `--headless=new --use-mock-keychain
--password-store=basic`, its own mkdtemp profile (under OUTDIR, or TMPDIR for --sections) and
`--remote-debugging-port=0` (the browser picks a free port and writes it to DevToolsActivePort; 9222, or CDP_BASE's
port, is refused). It lays the page out at FLEET_SHOW_HTML_WIDTH css px (default 1200) and takes one
Page.captureScreenshot with captureBeyondViewport and a clip: the whole page, or with --section N the Nth slice of
FLEET_SHOW_HTML_SECTION css px (default 900). The whole page is capped at MAX_H px (Chromium's texture limit); a
taller one is cut there with a note. Then the browser's process group is stopped (TERM, then KILL) and the profile
removed, on success, failure, a FLEET_SHOW_HTML_TIMEOUT (default 30 s) or a TERM/INT/HUP to this process.

The browser: FLEET_SHOW_BROWSER (a binary or a .app), else chromium/chromium-browser on PATH, else Chromium.app or
Google Chrome for Testing.app in FLEET_BROWSER_APP_DIRS (default /Applications:~/Applications), else Chrome for
Testing or Chromium in the Playwright cache (PLAYWRIGHT_BROWSERS_PATH, ~/Library/Caches/ms-playwright,
~/.cache/ms-playwright), else the binary of the box's CDP_BROWSER_APP. Never Google Chrome, even when named.
No dependency past the standard library: a small RFC 6455 client is enough for CDP.
"""
import base64
import json
import os
import plistlib
import re
import shutil
import signal
import socket
import struct
import subprocess
import sys
import tempfile
import time
import urllib.parse
import urllib.request
from pathlib import Path
sys.path += {os.path.dirname(os.path.realpath(__file__))}.difference(sys.path)  # this file may be loaded on its own
import fleet_state_guard  # noqa: E402,F401  only the installed kit uses the real records

MAX_H = 16384


class Fail(Exception):
    pass


class Timeout(Fail):
    pass


def env_int(name, default):
    v = os.environ.get(name, "")
    return int(v) if v.isdigit() and int(v) > 0 else default


# ---------------------------------------------------------------- which browser
def is_google_chrome(p):
    """Google Chrome itself (the app or its binary), never Google Chrome for Testing."""
    for q in {str(p), os.path.realpath(p)}:
        parts = Path(q).parts
        if "Google Chrome.app" in parts or Path(q).name.lower() in ("google chrome", "google-chrome",
                                                                     "google-chrome-stable"):
            return True
    return False


def app_binary(app):
    """A .app bundle -> its executable (CFBundleExecutable, else Contents/MacOS/<name>), or None."""
    app = Path(app)
    exe = None
    try:
        with open(app / "Contents" / "Info.plist", "rb") as f:
            exe = plistlib.load(f).get("CFBundleExecutable")
    except (OSError, ValueError, plistlib.InvalidFileException):
        pass
    for name in filter(None, (exe, app.name[:-4] if app.name.endswith(".app") else None)):
        b = app / "Contents" / "MacOS" / name
        if os.access(b, os.X_OK) and b.is_file():
            return str(b)
    return None


def app_dirs():
    raw = os.environ.get("FLEET_BROWSER_APP_DIRS") or "/Applications:%s/Applications" % os.path.expanduser("~")
    return [d for d in raw.split(":") if d]


def playwright_dirs():
    out = []
    if os.environ.get("PLAYWRIGHT_BROWSERS_PATH"):
        out.append(os.environ["PLAYWRIGHT_BROWSERS_PATH"])
    home = os.path.expanduser("~")
    out += [os.path.join(home, "Library", "Caches", "ms-playwright"), os.path.join(home, ".cache", "ms-playwright")]
    return out


def candidates():
    """(path, how) in the order they are tried, Google Chrome never among them."""
    for name in ("chromium", "chromium-browser"):
        p = shutil.which(name)
        if p:
            yield p, "%s on PATH" % name
    for d in app_dirs():
        for app in ("Chromium.app", "Google Chrome for Testing.app"):
            b = app_binary(os.path.join(d, app))
            if b:
                yield b, "%s in %s" % (app, d)
    for d in playwright_dirs():
        try:
            vers = sorted((e for e in os.listdir(d) if re.fullmatch(r"chromium-\d+", e)),
                          key=lambda e: int(e.split("-")[1]), reverse=True)
        except OSError:
            continue
        for v in vers:
            base = os.path.join(d, v)
            for sub in sorted(os.listdir(base)):
                root = os.path.join(base, sub)
                if not sub.startswith("chrome-") or not os.path.isdir(root):
                    continue
                for app in ("Google Chrome for Testing.app", "Chromium.app"):
                    b = app_binary(os.path.join(root, app))
                    if b:
                        yield b, "Playwright cache %s" % v
                linux = os.path.join(root, "chrome")
                if os.access(linux, os.X_OK) and os.path.isfile(linux):
                    yield linux, "Playwright cache %s" % v
    app = os.environ.get("CDP_BROWSER_APP", "")
    if app:
        bundles = [app] if app.startswith("/") else [os.path.join(d, app if app.endswith(".app") else app + ".app")
                                                     for d in app_dirs()]
        for bundle in bundles:
            b = app_binary(bundle)
            if b:
                yield b, "CDP_BROWSER_APP=%s" % app
                break


def find_browser():
    named = os.environ.get("FLEET_SHOW_BROWSER", "")
    if named:
        if is_google_chrome(named):
            raise Fail("FLEET_SHOW_BROWSER=%s: never Google Chrome; point it at Chromium or Chrome for Testing" % named)
        b = app_binary(named) if named.rstrip("/").endswith(".app") else named
        if not b or not os.access(b, os.X_OK) or not os.path.isfile(b):
            raise Fail("FLEET_SHOW_BROWSER=%s is not an executable browser binary or .app" % named)
        if is_google_chrome(b):
            raise Fail("FLEET_SHOW_BROWSER=%s: never Google Chrome; point it at Chromium or Chrome for Testing" % named)
        return b, "FLEET_SHOW_BROWSER"
    for b, how in candidates():
        if not is_google_chrome(b):
            return b, how
    raise Fail("no headless browser for an html page: set FLEET_SHOW_BROWSER to a Chromium or Chrome for Testing "
               "binary (looked for chromium on PATH, Chromium.app and Google Chrome for Testing.app in %s, the "
               "Playwright cache, and CDP_BROWSER_APP's binary; Google Chrome is never used)" % ":".join(app_dirs()))


# ---------------------------------------------------------------- CDP over a websocket
class WS:
    def __init__(self, url, deadline):
        self.deadline = deadline
        u = urllib.parse.urlsplit(url)
        self.s = socket.create_connection((u.hostname, u.port or 80), timeout=self.left())
        key = base64.b64encode(os.urandom(16)).decode()
        self.s.sendall(("GET %s HTTP/1.1\r\nHost: %s\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n"
                        "Sec-WebSocket-Key: %s\r\nSec-WebSocket-Version: 13\r\n\r\n"
                        % (u.path + ("?" + u.query if u.query else ""), u.netloc, key)).encode())
        head = b""
        while b"\r\n\r\n" not in head:
            c = self._recv(1)
            head += c
        if b" 101 " not in head.split(b"\r\n", 1)[0]:
            raise Fail("the browser refused the CDP websocket")
        self.next_id = 0
        self.events = []

    def left(self):
        t = self.deadline - time.monotonic()
        if t <= 0:
            raise Timeout("timed out")
        return t

    def _recv(self, n):
        b = b""
        while len(b) < n:
            self.s.settimeout(self.left())
            try:
                c = self.s.recv(n - len(b))
            except socket.timeout:
                raise Timeout("timed out") from None
            if not c:
                raise Fail("the browser closed the CDP websocket")
            b += c
        return b

    def _send(self, obj):
        data = json.dumps(obj).encode()
        n = len(data)
        if n < 126:
            hdr = bytes([0x81, 0x80 | n])
        elif n < 65536:
            hdr = bytes([0x81, 0x80 | 126]) + struct.pack(">H", n)
        else:
            hdr = bytes([0x81, 0x80 | 127]) + struct.pack(">Q", n)
        mask = os.urandom(4)
        self.s.sendall(hdr + mask + bytes(b ^ mask[i % 4] for i, b in enumerate(data)))

    def _message(self):
        msg = b""
        while True:
            b0, b1 = self._recv(2)
            n = b1 & 0x7F
            if n == 126:
                n = struct.unpack(">H", self._recv(2))[0]
            elif n == 127:
                n = struct.unpack(">Q", self._recv(8))[0]
            m = self._recv(4) if b1 & 0x80 else None
            payload = self._recv(n)
            if m:
                payload = bytes(b ^ m[i % 4] for i, b in enumerate(payload))
            op = b0 & 0x0F
            if op == 8:
                raise Fail("the browser closed the CDP websocket")
            if op in (9, 10):
                continue
            msg += payload
            if b0 & 0x80:
                return json.loads(msg.decode("utf-8", "replace"))

    def call(self, method, **params):
        self.next_id += 1
        mid = self.next_id
        self._send({"id": mid, "method": method, "params": params})
        while True:
            r = self._message()
            if r.get("id") == mid:
                if "error" in r:
                    raise Fail("%s: %s" % (method, (r["error"] or {}).get("message", r["error"])))
                return r.get("result") or {}
            if "method" in r:
                self.events.append(r["method"])

    def wait_event(self, name):
        while name not in self.events:
            r = self._message()
            if "method" in r:
                self.events.append(r["method"])

    def close(self):
        try:
            self.s.close()
        except OSError:
            pass


# ---------------------------------------------------------------- the browser's life
class Browser:
    def __init__(self, binary, profile_parent):
        self.binary = binary
        self.proc = None
        self.profile = tempfile.mkdtemp(prefix="browser-profile.", dir=profile_parent)

    def start(self, deadline, width, height):
        args = [self.binary, "--headless=new", "--use-mock-keychain", "--password-store=basic",
                "--user-data-dir=%s" % self.profile, "--remote-debugging-port=0", "--no-first-run",
                "--no-default-browser-check", "--disable-extensions", "--disable-sync",
                "--disable-background-networking", "--disable-component-update", "--hide-scrollbars",
                "--mute-audio", "--window-size=%d,%d" % (width, height), "about:blank"]
        self.proc = subprocess.Popen(args, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                     stderr=subprocess.DEVNULL, start_new_session=True)
        portfile = os.path.join(self.profile, "DevToolsActivePort")
        port = None
        while time.monotonic() < deadline:
            if self.proc.poll() is not None:
                raise Fail("the browser exited at start (exit %s): %s" % (self.proc.returncode, self.binary))
            try:
                with open(portfile) as f:
                    first = f.readline().strip()
                if first.isdigit():
                    port = int(first)
                    break
            except OSError:
                pass
            time.sleep(0.05)
        if port is None:
            raise Timeout("timed out waiting for the browser to open its debug port")
        banned = {9222}
        m = re.search(r":(\d+)", os.environ.get("CDP_BASE", "").split("//", 1)[-1])
        if m:
            banned.add(int(m.group(1)))
        if port in banned:
            raise Fail("the test browser came up on port %d, which belongs to the human's browser; refusing" % port)
        base = "http://127.0.0.1:%d" % port
        while True:
            try:
                with urllib.request.urlopen(base + "/json/list", timeout=max(0.2, min(2, deadline - time.monotonic()))) as r:
                    pages = [p for p in json.load(r) if p.get("type") == "page" and p.get("webSocketDebuggerUrl")]
                if pages:
                    return pages[0]["webSocketDebuggerUrl"]
            except (OSError, ValueError):
                pass
            if time.monotonic() >= deadline:
                raise Timeout("timed out waiting for the browser's first page")
            time.sleep(0.1)

    def stop(self):
        """TERM the browser's whole process group, KILL what is left after 5 s, then remove the profile."""
        for sig in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
            signal.signal(sig, signal.SIG_IGN)  # a second signal must not cut the cleanup short
        p, self.proc = self.proc, None
        if p is not None:
            for sig in (signal.SIGTERM, signal.SIGKILL):
                try:
                    os.killpg(p.pid, sig)
                except (ProcessLookupError, PermissionError):
                    break
                end = time.monotonic() + 5
                while time.monotonic() < end:
                    p.poll()  # reap the leader, so the group empties once its helpers exit
                    try:
                        os.killpg(p.pid, 0)
                    except (ProcessLookupError, PermissionError):
                        break
                    time.sleep(0.05)
                else:
                    continue
                break
            try:
                p.wait(timeout=5)
            except subprocess.TimeoutExpired:
                pass
        if self.profile:
            shutil.rmtree(self.profile, ignore_errors=True)
            self.profile = None


def page_url(src):
    if re.match(r"(?i)https?://", src):
        return src
    p = Path(src)
    if not p.is_file():
        raise Fail("no such page: %s" % src)
    return p.resolve().as_uri()


def slices(h, step):
    out, y = [], 0
    while y < h or not out:
        out.append((y, min(step, h - y) if h > y else max(h, 1)))
        y += step
    return out


def run(src, outdir, section, list_only):
    width = env_int("FLEET_SHOW_HTML_WIDTH", 1200)
    step = env_int("FLEET_SHOW_HTML_SECTION", 900)
    deadline = time.monotonic() + env_int("FLEET_SHOW_HTML_TIMEOUT", 30)
    url = page_url(src)
    binary, how = find_browser()
    br = Browser(binary, outdir or None)
    ws = None
    try:
        ws_url = br.start(deadline, width, step)
        ws = WS(ws_url, deadline)
        ws.call("Emulation.setDeviceMetricsOverride", width=width, height=step, deviceScaleFactor=1, mobile=False)
        ws.call("Page.enable")
        nav = ws.call("Page.navigate", url=url)
        if nav.get("errorText"):
            raise Fail("could not load %s: %s" % (url, nav["errorText"]))
        ws.wait_event("Page.loadEventFired")
        try:  # web fonts and one frame, so the layout is final
            ws.call("Runtime.evaluate", awaitPromise=True, returnByValue=True,
                    expression="document.fonts.ready.then(() => new Promise(r => requestAnimationFrame(() => r(true))))")
        except Fail:
            pass
        m = ws.call("Page.getLayoutMetrics")
        cs = m.get("cssContentSize") or m.get("contentSize") or {}
        w = max(1, int(round(cs.get("width", width))))
        h = max(1, int(round(cs.get("height", step))))
        parts = slices(h, step)
        if list_only:
            for i, (_, sh) in enumerate(parts, 1):
                print("%d\tpage %d\t%dx%d" % (i, i, w, sh))
            return
        note = ""
        if section is not None:
            n = section
            if n < 1 or n > len(parts):
                raise Fail("section %s: the page has %d section%s (--sections lists them)"
                           % (n, len(parts), "" if len(parts) == 1 else "s"))
            y, ch = parts[n - 1]
        else:
            y, ch = 0, h
            if ch > MAX_H:
                ch = MAX_H
                note = "first %d px of %d" % (MAX_H, h)
        shot = ws.call("Page.captureScreenshot", format="png", captureBeyondViewport=True, fromSurface=True,
                       clip={"x": 0, "y": y, "width": w, "height": ch, "scale": 1})
        data = base64.b64decode(shot.get("data") or "")
        if not data.startswith(b"\x89PNG"):
            raise Fail("the browser returned no PNG")
        with open(os.path.join(outdir, "page.png"), "wb") as f:
            f.write(data)
        print("page\t%dx%d\t%d" % (w, h, len(parts)))
        print("browser\t%s (%s)" % (binary, how))
        if section is not None:
            print("section\t%d" % section)
        if note:
            print("note\t%s" % note)
    finally:
        if ws:
            ws.close()
        br.stop()


def main(argv):
    def on_signal(sig, _frame):
        raise SystemExit(128 + sig)
    for s in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
        signal.signal(s, on_signal)
    a = list(argv)
    list_only = "--sections" in a
    if list_only:
        a.remove("--sections")
    section = None
    if "--section" in a:
        i = a.index("--section")
        if i + 1 >= len(a) or not a[i + 1].isdigit():
            raise Fail("--section takes a page section number (--sections lists them)")
        section = int(a[i + 1])
        del a[i:i + 2]
    if list_only and len(a) == 1:
        src, outdir = a[0], None
    elif not list_only and len(a) == 2:
        src, outdir = a
    else:
        raise Fail("usage: fleet_show_html.py SOURCE OUTDIR [--section N] | SOURCE --sections")
    try:
        run(src, outdir, section, list_only)
    except Timeout as e:
        raise Fail("%s after %d s with %s (FLEET_SHOW_HTML_TIMEOUT)"
                   % (e, env_int("FLEET_SHOW_HTML_TIMEOUT", 30), src)) from None


if __name__ == "__main__":
    try:
        main(sys.argv[1:])
    except Fail as e:
        print("FAIL fleet show: %s" % e, file=sys.stderr)
        sys.exit(2)

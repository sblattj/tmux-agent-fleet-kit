"""`fleet browse wake-tab`: a hidden tab the caller opened works by itself, before anyone asks the human to click it.
Python stdlib only.

  fleet browse wake-tab --target ID -- CMD [ARGS...]    run CMD while the tab is awake
  fleet browse wake-tab --target ID --hold SECS         keep it awake quietly for SECS (work through MCP tools meanwhile)

The order, always:
  1. quiet: focus emulation. The page reads visible and focused on every connection, and nothing moves on the screen. It
     lasts only as long as the connection that turned it on, so this process holds that connection while CMD runs, sends
     it again twice a second (another session that turns it on and closes takes the focus away), and turns it off after.
  2. front, only when the page itself still says hidden: the tab is activated for at most 5 s (FLEET_BROWSE_WAKE_SECS
     can only shorten it), under the one foreground lock of `fleet browse fg`. A second process puts the human's tab,
     a minimized window and the app back: after CMD, after 5 s when CMD still runs, or when this process dies.
  3. neither worked: exit 75 and one line that names the failed step. CMD did not run.

CMD runs at most once. What CMD itself does or returns never leads to another try: an unclear send stays unclear.
Exit: CMD's own code; 2 usage; 75 no way worked; 77 not this lane's tab (fleet_browse.own_tab). Lines go to stderr.
Limits: the front way needs a tab the human can see now to give the front back to, so it refuses when every window is
minimized or covered. A hidden target (Target.createTarget hidden: true) can only be woken quietly."""
import json
import math
import os
import re
import select
import signal
import subprocess
import sys
import threading
import time

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)
import fleet_browse as fb  # noqa: E402

USAGE = "usage: fleet browse wake-tab --target ID (-- CMD [ARGS...] | --hold SECS)"
CAP_SECS = 5.0  # the most the human's tab is ever out of the front
QUIET_SECS = 2.0  # how long the page may take to read visible once emulation is on
AGAIN_SECS = 0.5
MAX_HOLD = 3600.0
NO_WAY, NOT_YOURS = 75, 77
STATE_JS = "[document.visibilityState, document.hasFocus()]"


class Failed(Exception):
    def __init__(self, step, why):
        super().__init__(why)
        self.step = step


def note(line):
    print(line, file=sys.stderr, flush=True)


def cap_secs():
    try:
        v = float(os.environ.get("FLEET_BROWSE_WAKE_SECS") or CAP_SECS)
    except ValueError:
        return CAP_SECS
    return min(max(v, 0.5), CAP_SECS) if math.isfinite(v) else CAP_SECS


def state(target, timeout=1.5):
    """[visibility, focus] as any other connection reads it, or None when the page does not answer."""
    t = (fb.targets() or {}).get(target)
    try:
        v = fb.page_eval(t["webSocketDebuggerUrl"], STATE_JS, timeout) if t else None
    except (OSError, ValueError, KeyError):
        return None
    return v if isinstance(v, list) and len(v) == 2 else None


def visible(target, timeout=1.5):
    return (state(target, timeout) or [None])[0] == "visible"


def wait_visible(target, secs):
    end = time.monotonic() + secs
    while True:
        if visible(target, max(0.2, min(1.5, end - time.monotonic()))):
            return True
        if time.monotonic() >= end:
            return False
        time.sleep(0.1)


# ------------------------------------------------------------------ 1. quiet
class Quiet:
    """Focus emulation, held on one connection by a thread. `with` turns it off again, whatever happens inside."""

    def __init__(self, target):
        self.target, self.why, self.lost = target, "", False
        self.on, self.stop = threading.Event(), threading.Event()
        self.thread = threading.Thread(target=self._run, daemon=True)

    def _hold(self):
        t = (fb.targets() or {}).get(self.target)
        if not t:
            raise OSError("the tab is gone")
        with fb.Cdp(t["webSocketDebuggerUrl"]) as c:
            try:
                while not self.stop.is_set():
                    c.call("Emulation.setFocusEmulationEnabled", {"enabled": True})
                    self.lost = False
                    self.on.set()
                    self.stop.wait(AGAIN_SECS)
            finally:
                try:
                    c.call("Emulation.setFocusEmulationEnabled", {"enabled": False})
                except (OSError, ValueError):
                    pass  # closing the connection ends it too

    def _run(self):
        while not self.stop.is_set():
            try:
                self._hold()
            except (OSError, ValueError, KeyError) as e:
                self.why, self.lost = str(e) or type(e).__name__, True
                if not self.on.is_set():
                    self.on.set()
                    return
                self.stop.wait(AGAIN_SECS)  # it worked before: connect again while CMD still runs

    def __enter__(self):
        path = fb.awake_marker(self.target)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w") as f:
            json.dump({"pid": os.getpid()}, f)
        self.thread.start()
        return self

    def works(self):
        self.on.wait(QUIET_SECS + 2)
        if self.lost or not self.on.is_set():
            self.why = self.why or "the browser did not answer"
            return False
        if wait_visible(self.target, QUIET_SECS):
            return True
        self.why = "the page still says hidden"
        return False

    def __exit__(self, *exc):
        self.stop.set()
        self.thread.join(5)
        try:
            os.unlink(fb.awake_marker(self.target))
        except OSError:
            pass


# ------------------------------------------------------------------ 2. front
def front_app():
    """The pid of the app in front (macOS), else None. lsappinfo asks for no permission."""
    if sys.platform != "darwin":
        return None
    try:
        asn = subprocess.run(["lsappinfo", "front"], capture_output=True, text=True, timeout=2).stdout.strip()
        got = subprocess.run(["lsappinfo", "info", "-only", "pid", asn], capture_output=True, text=True,
                             timeout=2).stdout if asn else ""
    except (OSError, subprocess.SubprocessError):
        return None
    m = re.search(r'"?pid"?\s*=\s*(\d+)', got)
    return int(m.group(1)) if m else None


def raise_app(pid):
    try:
        subprocess.run(["osascript", "-e", 'tell application "System Events" to set frontmost of '
                        "(first process whose unix id is %d) to true" % pid], capture_output=True, timeout=3)
    except (OSError, subprocess.SubprocessError):
        pass


def browser_call():
    return fb.Cdp(json.loads(fb.http("/json/version"))["webSocketDebuggerUrl"], 3)


def look(target):
    """What the human has in front now, enough to put it back. Failed when it could not be put back."""
    tabs = fb.targets() or {}
    if (tabs.get(target) or {}).get("type") != "page":
        raise Failed("front", "it is a hidden target, which can't come to the front")
    others = [t for i, t in tabs.items() if t.get("type") == "page" and i != target]
    front = fb.front_tab(others)
    if not front or not visible(front):
        raise Failed("front", "the human has no visible tab to give the front back to")
    with browser_call() as c:
        mine = c.call("Browser.getWindowForTarget", {"targetId": target})
        beside = None  # the tab the human sees in this tab's own window, when that is not the front window
        if c.call("Browser.getWindowForTarget", {"targetId": front})["windowId"] != mine["windowId"]:
            for t in others:
                if not fb.held_awake(t["id"]) and visible(t["id"], 0.5) and c.call(
                        "Browser.getWindowForTarget", {"targetId": t["id"]})["windowId"] == mine["windowId"]:
                    beside = t["id"]
                    break
        app = front_app()
        browser = next((p["id"] for p in c.call("SystemInfo.getProcessInfo").get("processInfo") or []
                        if p.get("type") == "browser"), None) if app else None
    return {"target": target, "front": front, "beside": beside, "app": app, "browser": browser,
            "minimized": mine["windowId"] if mine["bounds"].get("windowState") == "minimized" else None}


def put_back(was):
    """The human's tab, window and app as `look` found them. '' when all is back, else what is not. When the human
    already moved on (another tab or another app in front), that stays."""
    bad = []
    if was["target"] not in (fb.targets() or {}) or visible(was["target"]):
        for _ in range(2):
            try:
                if was["beside"]:
                    fb.http("/json/activate/" + was["beside"])
                if was["minimized"] is not None:
                    with browser_call() as c:  # asked first: headless Chromium restores a window minimized twice
                        wid = {"windowId": was["minimized"]}
                        if c.call("Browser.getWindowBounds", wid)["bounds"].get("windowState") != "minimized":
                            c.call("Browser.setWindowBounds", dict(wid, bounds={"windowState": "minimized"}))
                fb.http("/json/activate/" + was["front"])
            except (OSError, ValueError, KeyError):
                pass
            if wait_visible(was["front"], 1.0):
                break
        else:
            bad.append("tab")
    if was["app"] and was["browser"] and was["app"] != was["browser"]:
        for _ in range(3):  # the browser may take the front a moment after the tab did
            if front_app() == was["browser"]:
                raise_app(was["app"])
            time.sleep(0.2)
        if front_app() == was["browser"]:
            bad.append("app")
    return " and ".join(bad)


def guard():
    """The process that puts things back, so a crash or a kill of the caller can't leave the human's tab behind.
    stdin: one JSON line, then nothing; its end means done or dead. stdout: 'ready', then the outcome."""
    for s in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
        signal.signal(s, signal.SIG_IGN)
    job = json.loads(sys.stdin.buffer.raw.readline())
    lock = fb.Lock("fg", 0)
    try:
        try:
            print("ready", flush=True)
            select.select([sys.stdin.buffer.raw], [], [], job["secs"])
        except OSError:
            pass  # the caller is gone already
        try:
            bad = put_back(job["was"])
        except Exception as e:  # noqa: BLE001 - say it, and still free the lock
            bad = "tab (%s)" % type(e).__name__
    finally:
        lock.release()
    try:
        print(json.dumps(bad), flush=True)
    except OSError:
        pass


class Front:
    """The tab in front for at most cap_secs(), then the human's things back, also after an error inside `with`."""

    def __init__(self, target):
        self.target, self.secs, self.proc, self.end = target, cap_secs(), None, 0.0

    def __enter__(self):
        lock = fb.Lock("fg", fb.env_secs("FLEET_BROWSE_LOCK_TTL", 120))
        end = time.monotonic() + self.secs
        while not lock.try_take():
            if time.monotonic() >= end:
                raise Failed("front", "another foreground job holds the browser (%s)" % lock.holder())
            time.sleep(0.2)
        try:
            was = look(self.target)
            self.proc = subprocess.Popen([sys.executable, os.path.abspath(__file__), "--guard"],
                                         stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                         start_new_session=True)
            self.proc.stdin.write((json.dumps({"was": was, "secs": self.secs}) + "\n").encode())
            self.proc.stdin.flush()
            if self.proc.stdout.readline().strip() != b"ready":
                raise Failed("front", "the process that puts the human's tab back did not start")
        except BaseException as e:
            if self.proc:
                self.proc.kill()
                self.proc.communicate()
            lock.release()
            if isinstance(e, (OSError, ValueError, KeyError)):
                raise Failed("front", str(e) or type(e).__name__) from e
            raise
        self.end = time.monotonic() + self.secs  # from here the guard owns the put-back and the lock
        try:
            try:
                fb.http("/json/activate/" + self.target)
            except (OSError, ValueError) as e:
                raise Failed("front", "the browser did not bring the tab forward: %s" % e) from e
            if not wait_visible(self.target, min(2.0, self.secs / 2)):
                raise Failed("front", "the page still says hidden in front")
        except BaseException:
            self.__exit__()
            raise
        return self

    def __exit__(self, *exc):
        out, _ = self.proc.communicate()  # closes its stdin: put back now
        try:
            bad = json.loads(out.decode().strip() or '"tab"')
        except ValueError:
            bad = "tab"
        if bad:
            note("WARN failed step: put-back: the human's %s did not come back to the front" % bad)


# ------------------------------------------------------------------ the command
def run(cmd, secs=None):
    """CMD's exit code. After `secs` it goes on, and one line says that the front is given back already."""
    try:
        p = subprocess.Popen(cmd)
    except OSError as e:
        note("FAIL cannot run %s: %s" % (cmd[0], e.strerror or e))
        return 127 if isinstance(e, FileNotFoundError) else 126
    try:
        if secs is not None:
            try:
                rc = p.wait(max(secs, 0))
                return rc if rc >= 0 else 128 - rc
            except subprocess.TimeoutExpired:
                note("WARN the command still ran after its time in front; the human's tab gets the front back now, and "
                     "the command goes on in a hidden tab")
        rc = p.wait()
        return rc if rc >= 0 else 128 - rc
    except BaseException:
        p.terminate()  # this process was told to stop: so is CMD
        raise


def parse(a):
    target = hold = None
    while a and a[0] in ("--target", "--hold"):
        if len(a) < 2:
            return None
        if a[0] == "--target":
            target = a[1]
        else:
            try:
                hold = float(a[1])
            except ValueError:
                return None
            if not 0 < hold <= MAX_HOLD:  # nan fails this too
                return None
        a = a[2:]
    cmd = a[1:] if a[:1] == ["--"] else []
    if not target or not re.fullmatch(r"[A-Za-z0-9_-]+", target) or (a and a[0] != "--") or bool(cmd) == (hold is not None):
        return None
    return target, hold, cmd


def wake(target, hold, cmd):
    now = state(target)
    if now is None:
        raise Failed("read", "the tab is not open, or its page does not answer")
    with Quiet(target) as q:
        quiet = q.works()
        if quiet or now[0] == "visible":
            note("OK the tab is awake (way: %s)" % ("quiet" if quiet else "visible"))
            if hold is not None:
                time.sleep(hold)
                rc = 0
            else:
                rc = run(cmd)
            if quiet and q.lost:
                note("WARN the quiet way was lost while the command ran: %s" % q.why)
            return rc
    if hold is not None:
        raise Failed("quiet", "%s; --hold never takes the front, `-- CMD` may" % q.why)
    note("the quiet way failed (%s); trying the front for at most %gs" % (q.why, cap_secs()))
    with Front(target) as f:
        note("OK the tab is awake (way: front)")
        return run(cmd, f.end - time.monotonic())


def main(a):
    if a[:1] and a[0] in ("-h", "--help"):
        print(__doc__.strip())
        return 0
    got = parse(list(a))
    if not got:
        note(USAGE)
        return 2
    target, hold, cmd = got
    lane = os.environ.get("FLEET_NAME")
    try:
        if not lane:
            raise ValueError("FLEET_NAME is not set, so no lane owns it")
        fb.own_tab(lane, target)
    except (OSError, ValueError, RuntimeError) as e:
        note("REFUSED tab %s is not this lane's to wake: %s" % (target, e))
        return NOT_YOURS

    def stop(sig, _frame):
        raise SystemExit(128 + sig)
    for s in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
        signal.signal(s, stop)
    try:
        return wake(target, hold, cmd)
    except Failed as e:
        note("FAIL the tab stayed hidden (failed step: %s): %s. %s" % (
            e.step, e, "The command did not run" if cmd else "Nothing was done"))
        return NO_WAY


if __name__ == "__main__":
    sys.exit(guard() if sys.argv[1:] == ["--guard"] else main(sys.argv[1:]))

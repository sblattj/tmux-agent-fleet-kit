"""`fleet browse wake-tab`: a hidden tab the caller opened works by itself, before anyone asks the human to click it.
Python stdlib only.

  fleet browse wake-tab --target ID -- CMD [ARGS...]    run CMD while the tab is awake
  fleet browse wake-tab --target ID --hold SECS         keep it awake quietly for SECS (work through MCP tools meanwhile)

The order, always:
  1. quiet: focus emulation. The page reads visible and focused on every connection, and nothing moves on the screen. It
     lasts only as long as the connection that turned it on, so this process holds that connection while CMD runs, sends
     it again twice a second (another session that turns it on and closes takes the focus away), and turns it off after.
  2. front, only when the page itself still says hidden (a page that does not answer is not brought forward): the tab is
     activated for at most 5 s (FLEET_BROWSE_WAKE_SECS can only shorten it), under the one foreground lock of
     `fleet browse fg`. Keys typed meanwhile would land in it, so it first waits for 2 s without keyboard or mouse input,
     at most 30 s (FLEET_BROWSE_WAKE_IDLE_WAIT can only shorten it), and gives up when the human keeps typing. Where the
     idle time can't be read (not macOS) it says so and does not wait. A second process puts the human's tab and app
     back: after CMD, after 5 s when CMD still runs, or when this process dies. Only a human who went on to another tab
     or app meanwhile is left there.
  3. neither worked: exit 75 and one line that names the failed step. CMD did not run.

CMD runs at most once. What CMD itself does or returns never leads to another try: an unclear send stays unclear.
Exit: CMD's own code; 2 usage; 75 no way worked; 77 not this lane's tab (fleet_browse.own_tab). Lines go to stderr.
Limits: the front way refuses when it could not put things back: the human sees no tab now, or this tab is in a minimized
or covered window (which tab was selected there can't be read). Typing that starts while the tab is already in front is
not seen. A hidden target (Target.createTarget hidden: true) can only be woken quietly."""
import concurrent.futures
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
IDLE_SECS = 2.0  # no keyboard or mouse input for this long before the front is taken
IDLE_WAIT = 30.0  # and the most it waits for that
MAX_HOLD = 3600.0
NO_WAY, NOT_YOURS = 75, 77
STATE_JS = "[document.visibilityState, document.hasFocus()]"


class Failed(Exception):
    def __init__(self, step, why):
        super().__init__(why)
        self.step = step


def note(line):
    print(line, file=sys.stderr, flush=True)


def shorter(name, most):
    """The seconds in env `name`, from 0.5 to `most`: it can shorten a limit, never raise it."""
    try:
        v = float(os.environ.get(name) or most)
    except ValueError:
        return most
    return min(max(v, 0.5), most) if math.isfinite(v) else most


def cap_secs():
    return shorter("FLEET_BROWSE_WAKE_SECS", CAP_SECS)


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
        path = fb.awake_marker(self.target, os.getpid())  # one per holder: two may hold the same tab
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w") as f:
            json.dump({"pid": os.getpid(), "start": fb.pid_start(os.getpid())}, f)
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
            os.unlink(fb.awake_marker(self.target, os.getpid()))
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


def idle_secs():
    """Seconds since the last keyboard or mouse input on this Mac, else None. CDP input does not count as input."""
    if sys.platform != "darwin":
        return None
    try:
        out = subprocess.run(["ioreg", "-c", "IOHIDSystem", "-r", "-k", "HIDIdleTime", "-d", "1"], capture_output=True,
                             text=True, timeout=2).stdout
    except (OSError, ValueError, subprocess.SubprocessError):
        return None
    m = re.search(r'"HIDIdleTime"\s*=\s*(\d+)', out)
    return int(m.group(1)) / 1e9 if m else None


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
    at = time.time()
    tabs = fb.targets() or {}
    if (tabs.get(target) or {}).get("type") != "page":
        raise Failed("front", "it is a hidden target, which can't come to the front")
    others = [i for i, t in tabs.items() if t.get("type") == "page" and i != target]
    front = fb.front_tab([tabs[i] for i in others])
    seen = states(others)
    if not front or fb.held_awake(front) or (seen[front] or [None])[0] != "visible":
        raise Failed("front", "the human has no visible tab to give the front back to")
    with browser_call() as c:
        def window(tab):
            return c.call("Browser.getWindowForTarget", {"targetId": tab})
        mine = window(target)
        if mine["bounds"].get("windowState") == "minimized":
            raise Failed("front", "its window is minimized, and that stays so")
        beside = None  # the tab the human sees in this tab's own window, when that is not the front window
        if window(front)["windowId"] != mine["windowId"]:
            near = [i for i in others if window(i)["windowId"] == mine["windowId"]]
            beside = next((i for i in near if (seen[i] or [None])[0] == "visible" and not fb.held_awake(i)), None)
            if near and not beside:
                raise Failed("front", "its window is covered, and which tab was selected there can't be read")
        app = front_app()
        browser = next((p["id"] for p in c.call("SystemInfo.getProcessInfo").get("processInfo") or []
                        if p.get("type") == "browser"), None) if app else None
    return {"target": target, "front": front, "beside": beside, "app": app, "browser": browser, "seen": seen, "at": at}


def states(ids):
    with concurrent.futures.ThreadPoolExecutor(16) as ex:
        return dict(zip(ids, ex.map(state, ids)))


def moved_on(was):
    """True only on proof that the human went to another tab after `look`: a tab that is visible now and was not, or has
    the focus now and had not. Never proof: no keyboard or mouse input since then, a page that did not answer, and a tab
    this tab's page or an agent opened."""
    idle = idle_secs()
    if idle is not None and idle >= time.time() - was["at"]:
        return False
    tabs = fb.targets() or {}
    if idle is None and was["target"] not in tabs:
        return False  # it closed, and the browser picked the next tab
    now = states([i for i, t in tabs.items() if t.get("type") == "page" and i not in (was["target"], was["front"])])
    with browser_call() as c:
        opener = {t["targetId"]: t.get("openerId") for t in c.call("Target.getTargets")["targetInfos"]}
    for i, s in now.items():
        if not s or s[0] != "visible" or fb.held_awake(i):
            continue
        if i in was["seen"]:
            before = was["seen"][i]
            if before and (before[0] != "visible" or (s[1] and not before[1])):
                return True
        elif idle is not None and opener.get(i) != was["target"] and not fb.tab_origin(i):
            return True
    return False


def put_back(was):
    """The human's tab and app as `look` found them. '' when all is back, else what is not. A human who went on to
    another tab or another app meanwhile stays there."""
    bad = []
    app = front_app() if was["app"] else None
    if app in (None, was["browser"]):
        app = was["app"]
    try:
        stay = moved_on(was)
    except (OSError, ValueError, KeyError):
        stay = False
    if not stay:
        for _ in range(2):
            for tab in (was["beside"], was["front"]):  # the front tab last, and also when the other one is gone
                try:
                    if tab:
                        fb.http("/json/activate/" + tab)
                except (OSError, ValueError):
                    pass
            if wait_visible(was["front"], 1.0):
                break
        else:
            bad.append("tab")
    if app and was["browser"] and app != was["browser"]:
        for _ in range(3):  # the browser may take the front a moment after the tab did
            if front_app() == was["browser"]:
                raise_app(app)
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

    def _take(self):
        """(the lock, held, and what `look` found), at a moment when the human is not typing. The wait for that pause
        is outside the lock, so other foreground jobs go on."""
        lock = fb.Lock("fg", fb.env_secs("FLEET_BROWSE_LOCK_TTL", 120))
        give_up = time.monotonic() + shorter("FLEET_BROWSE_WAKE_IDLE_WAIT", IDLE_WAIT)
        while True:
            while (idle := idle_secs()) is not None and idle < IDLE_SECS:
                if time.monotonic() >= give_up:
                    raise Failed("front", "not brought forward, the keyboard or mouse was in use")
                time.sleep(min(0.25, IDLE_SECS - idle))
            end = time.monotonic() + self.secs
            while not lock.try_take():
                if time.monotonic() >= end:
                    raise Failed("front", "another foreground job holds the browser (%s)" % lock.holder())
                time.sleep(0.2)
            try:
                was = look(self.target)
                idle = idle_secs()  # once more: a key may have come while it looked
            except BaseException:
                lock.release()
                raise
            if idle is None:
                note("WARN the idle time could not be read, so it did not wait for a pause in typing")
            if idle is None or idle >= IDLE_SECS:
                return lock, was
            lock.release()

    def __enter__(self):
        try:
            lock, was = self._take()
        except (OSError, ValueError, KeyError) as e:
            raise Failed("front", str(e) or type(e).__name__) from e
        try:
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
    if state(target) is None:
        raise Failed("read", "the tab is not open, or its page does not answer")
    with Quiet(target) as q:
        quiet = q.works()
        now = None if quiet else state(target)
        if quiet or (now and now[0] == "visible"):
            note("OK the tab is awake (way: %s)" % ("quiet" if quiet else "visible"))
            if hold is not None:
                time.sleep(hold)
                rc = 0
            else:
                rc = run(cmd)
            if quiet and q.lost:
                note("WARN the quiet way was lost while the command ran: %s" % q.why)
            return rc
    if now is None:
        raise Failed("quiet", "%s, and the page does not answer, so it was not brought forward" % q.why)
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

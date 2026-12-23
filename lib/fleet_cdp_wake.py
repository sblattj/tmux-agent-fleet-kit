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
     back: after CMD, after 5 s when CMD still runs (the last second is for the check whether the human went on to
     another tab or app: then they stay there), or when this process dies. When CMD ends early and that check gets no
     answer, it is asked again in the time that is left of the 5 s.
  3. neither worked: exit 75 and one line that names the failed step. CMD did not run.

CMD runs at most once. What CMD itself does or returns never leads to another try: an unclear send stays unclear.
Exit: CMD's own code; 2 usage; 75 no way worked; 77 not this lane's tab (fleet_browse.own_tab). Lines go to
stderr and start with "wake-tab: ".
Limits: the front way refuses when it could not put things back: the human sees no tab now, this tab is in a minimized or
covered window (which tab was selected there can't be read), or another agent's focus emulation or a page that does not
answer hides which one they see. A human who goes to another window while the tab is in front finds it still selected in
the window they left. Typing that starts while the tab is already in front is not seen. A hidden target (Target.createTarget hidden: true) can only be woken quietly."""
import concurrent.futures
import json
import math
import os
import re
import select
import signal
import socket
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
CHECK_SECS = 1.0  # the part of that kept for asking, before the put-back, whether the human went elsewhere; when CMD
# ends early and no answer comes, it is asked again in the time CMD left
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
    print("wake-tab: " + line, file=sys.stderr, flush=True)  # CMD writes to stderr too, so ours say whose they are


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
        self.target, self.why, self.lost, self.dropped = target, "", False, False
        self.on, self.stop = threading.Event(), threading.Event()
        self.thread = threading.Thread(target=self._run, daemon=True)

    def _hold(self):
        t = (fb.targets() or {}).get(self.target)
        if not t:
            raise OSError("the tab is gone")
        with fb.Cdp(t["webSocketDebuggerUrl"]) as c:
            try:
                while not self.stop.is_set():
                    try:
                        c.call("Emulation.setFocusEmulationEnabled", {"enabled": True})
                    except socket.timeout:
                        if not self.on.is_set():
                            raise
                        continue  # the page is busy; closing this connection would end the emulation it still holds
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
                self.dropped = True
                self.stop.wait(AGAIN_SECS)  # it worked before: connect again while CMD still runs

    def __enter__(self):
        path = fb.awake_marker(self.target, os.getpid())  # one per holder: two may hold the same tab
        try:
            os.makedirs(os.path.dirname(path), exist_ok=True)
            with open(path, "w") as f:
                json.dump({"pid": os.getpid(), "start": fb.pid_start(os.getpid())}, f)
        except OSError as e:
            raise Failed("quiet", "its marker can't be written: %s" % e) from e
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
def front_app(timeout=2):
    """The pid of the app in front (macOS), else None. lsappinfo asks for no permission."""
    if sys.platform != "darwin":
        return None
    try:
        asn = subprocess.run(["lsappinfo", "front"], capture_output=True, text=True, timeout=timeout).stdout.strip()
        got = subprocess.run(["lsappinfo", "info", "-only", "pid", asn], capture_output=True, text=True,
                             timeout=timeout).stdout if asn else ""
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


def driven(tab):
    """True when an agent may work in this tab: held awake, or cdp-toolkit has an origin or lease record for it. An agent
    can turn focus emulation on there, so "visible" from such a tab does not prove that the human sees it."""
    return bool(fb.held_awake(tab) or fb.read_record("origin", "chrome", tab) or fb.read_record("lease", "chrome", tab))


def on_screen(seen, window):
    """({window: the tab the human sees in it}, the tab in front). Failed when an agent's focus emulation or a page that
    does not answer leaves more than one answer: a guess would give the front to the wrong tab. window: {tab: its window},
    the caller's own tab too."""
    def unsure(why="an agent keeps another tab awake"):
        return Failed("front", "which tab the human sees can't be told: " + why)
    shown, silent = {}, False
    for w in set(window.values()):
        tabs = [i for i in seen if window.get(i) == w]
        up = [i for i in tabs if (seen[i] or [None])[0] == "visible"]
        own = [i for i in up if not driven(i)]
        up = own or up
        if len(own) > 1:
            raise unsure("two tabs in one window say they are visible")
        # focus emulation reads visible, and in a covered window the tab the human selected reads hidden
        if up and not own and list(window.values()).count(w) > 1:
            raise unsure("the visible tab in a window is an agent's")
        if up:
            shown[w] = up[0]
        elif any(seen[i] is None for i in tabs):
            silent = True  # the human may be looking at that one
    each = sorted(shown.values(), key=list(seen).index)  # the browser lists the tab used last first
    own = [i for i in each if not driven(i)]
    if each and not own:  # the windows may all be covered, with the human's tab in one of them
        raise unsure("only agents' tabs say they are visible")
    focused = [i for i in each if seen[i][1]]
    best = [i for i in focused if i in own]
    if len(best) > 1 or (not best and len(each) > 1 and (focused or each[0] not in own)):
        raise unsure()  # only one tab can really have the focus
    if silent and each and not best:
        raise unsure("a page in another window does not answer")
    return shown, (best or each or [None])[0]


def look(target):
    """What the human has in front now, enough to put it back. Failed when it could not be put back."""
    at = time.time()
    tabs = fb.targets() or {}
    if (tabs.get(target) or {}).get("type") != "page":
        raise Failed("front", "it is a hidden target, which can't come to the front")
    others = [i for i, t in tabs.items() if t.get("type") == "page" and i != target]
    seen = states(tabs, others)
    with browser_call() as c:
        mine = c.call("Browser.getWindowForTarget", {"targetId": target})
        if mine["bounds"].get("windowState") == "minimized":
            raise Failed("front", "its window is minimized, and that stays so")
        window = {}
        for i in others:
            try:
                w = c.call("Browser.getWindowForTarget", {"targetId": i})
            except fb.CdpError:
                continue  # closed meanwhile, or a hidden target: it is in no window
            if w["bounds"].get("windowState") != "minimized":  # nobody sees a tab in there
                window[i] = w["windowId"]
        shown, front = on_screen(seen, dict(window, **{target: mine["windowId"]}))
        if not front:
            raise Failed("front", "the human has no visible tab to give the front back to")
        beside = None  # the tab the human sees in this tab's own window, when that is not the front window
        if window[front] != mine["windowId"]:
            beside = shown.get(mine["windowId"])
            if not beside and mine["windowId"] in window.values():
                raise Failed("front", "its window is covered, and which tab was selected there can't be read")
        app = front_app()
        browser = next((p["id"] for p in c.call("SystemInfo.getProcessInfo").get("processInfo") or []
                        if p.get("type") == "browser"), None) if app else None
    return {"target": target, "front": front, "beside": beside, "app": app, "browser": browser, "seen": seen, "at": at,
            "apart": window[front] != mine["windowId"]}


def states(tabs, ids, timeout=1.5):
    def ask(i):
        try:
            v = fb.page_eval(tabs[i]["webSocketDebuggerUrl"], STATE_JS, timeout)
        except (OSError, ValueError, KeyError):
            return None
        return v if isinstance(v, list) and len(v) == 2 else None
    with concurrent.futures.ThreadPoolExecutor(16) as ex:
        return dict(zip(ids, ex.map(ask, ids)))


def window_of(c, tab):
    """The window a human can see `tab` in, or None."""
    try:
        w = c.call("Browser.getWindowForTarget", {"targetId": tab})
    except fb.CdpError:
        return None  # closed meanwhile, or in no window
    return None if w.get("bounds", {}).get("windowState") == "minimized" else w["windowId"]


def moved_on(was, timeout=0.6):
    """True on proof that the human went to another tab after `look`, None when that can't be told yet: the browser, a
    page that answered before, a tab opened since then, or this tab's page beside a tab that became visible did not
    answer, or the answers are not from one moment. A silent page in the window where this tab is visible is no reason
    for doubt: nobody sees it. Proof is: this tab went out of sight (or lost the focus to another window), and a tab
    that is visible now was not, or has the focus now and had not. Never proof: no keyboard or mouse input since then,
    this tab closed (the browser picks the next one), a page that did not answer, now or in `look`, the human's old tab,
    a tab an agent drives (`driven`), a tab this tab's page opened, and any tab opened since `look` when the idle time
    can't be read."""
    idle = idle_secs()
    if idle is not None and idle >= time.time() - was["at"]:
        return False
    tabs = fb.targets()
    if tabs is None:
        return None
    if was["target"] not in tabs:
        return False
    # only pages that can be proof are worth the wait: not the human's old tab, one silent in `look` or an agent's
    ids = [i for i, t in tabs.items() if i == was["target"] or (
        t.get("type") == "page" and i != was["front"] and was["seen"].get(i, True) and not driven(i))]
    begin = time.monotonic()
    now = states(tabs, ids, timeout)
    mine = now[was["target"]]
    went = proof(was, now, idle)
    if went is False and ((mine and mine[0] != "visible") or None in now.values() or time.monotonic() - begin > 0.1):
        # They may have switched while the pages were asked: this tab is out of sight and no page says it is in sight,
        # or the wait for a slow page made the other answers old. "No" counts when all that answered say the same again.
        heard = {i: s for i, s in now.items() if s}
        if states(tabs, list(heard), timeout) != heard:
            return None
        # That round may have waited for a slow page too, so ask a last time, and wait for nobody.
        last = states(tabs, list(heard), min(timeout, 0.1))
        if any(s and s != heard[i] for i, s in last.items()):
            return None
    return went


def proof(was, now, idle):
    """What `moved_on` says about the answers in `now`: {tab: its state, None when it is silent}. The human's old tab
    must not be among them: the focus it gets back would count."""
    now = dict(now)
    mine = now.pop(was["target"], None)
    if mine == ["visible", True]:
        return False
    with browser_call() as c:
        opener = {t["targetId"]: t.get("openerId") for t in c.call("Target.getTargets")["targetInfos"]}
        if mine and mine[0] == "visible" and None in now.values():
            here = window_of(c, was["target"])
            now = {i: s for i, s in now.items() if s or window_of(c, i) not in (None, here)}
    unsure = False
    for i, s in now.items():
        if (s and (s[0] != "visible" or (mine and mine[0] == "visible" and not s[1]))) or driven(i):
            continue
        if i in was["seen"]:
            before = was["seen"][i]
            went = before and (not s or before[0] != "visible" or (s[1] and not before[1]))
        else:
            went = idle is not None and opener.get(i) != was["target"]
        if went and s and mine:
            return True
        unsure = unsure or bool(went)
    return None if unsure else False


def app_back(was, during, last):
    """The app that belongs in front: the one the human went to, by the last answer that names another one than the
    browser, else the one from before. during, last: the app in front during the check and right after it, or None."""
    if last == was["browser"] == was["app"]:
        return last  # they were in the browser and are there again
    return next((a for a in (last, during) if a not in (None, was["browser"])), was["app"])


def put_back(was, deadline):
    """The human's tab and app as `look` found them. '' when all is back, else what is not. A human who went on to
    another tab or another app meanwhile stays there. Whether they did is asked again until `deadline` (monotonic) while
    it can't be told; no answer by then is no proof."""
    found, start = {}, time.monotonic()
    left = max(deadline - start, 0)
    until = start + left - min(0.3, 0.3 * left)  # the rest is for the put-back itself
    told = threading.Event()

    def app_now():
        while was["app"]:  # again as long as the check goes on: they may go to another app meanwhile
            app = front_app()
            if app and (was["browser"] in (was["app"], None) or app != was["browser"] or not found.get("app")):
                found["app"] = app
            if told.wait(0.1) or time.monotonic() >= until:
                return

    def check():
        while True:
            try:
                found["stay"] = moved_on(was, min(0.6, max(0.1, 0.4 * (deadline - time.monotonic()))))
            except Exception:  # noqa: BLE001 - whatever went wrong, it is no answer
                found["stay"] = None
            if found["stay"] is not None or time.monotonic() >= until:
                return told.set()
            time.sleep(0.1)
    # each on its own: a slow answer about the app must not use up the time of the check
    asks = [threading.Thread(target=f, daemon=True) for f in (check, app_now)]
    for t in asks:
        t.start()
    for t, end in zip(asks, (until, min(until, start + CHECK_SECS - 0.3))):  # the app alone is not worth more time
        t.join(max(0, end - time.monotonic()))
        if found.get("stay"):
            return ""
    bad = []
    last = front_app(0.15) if was["app"] else None
    if found.get("stay"):  # it came during that last question, and nothing has changed yet
        return ""
    app = app_back(was, found.get("app"), last) if was["app"] else None
    for _ in range(2):
        done = False
        for tab in (was["beside"], was["front"]):  # the front tab last, and also when the other one is gone
            try:
                if tab:
                    fb.http("/json/activate/" + tab)
                    done = tab == was["front"]
            except (OSError, ValueError):
                pass
        end = time.monotonic() + 1.0
        while (now := state(was["front"], max(0.2, end - time.monotonic()))) is None or now[0] != "visible":
            if time.monotonic() >= end:
                break
            time.sleep(0.1)
        # Again only when it did not work. A page that is busy once it is shown is back, and when neither tab is visible
        # the human chose another one since: a second try would pull them off it.
        # In a window of its own the human's tab reads visible all along, so there only the answer to the call counts.
        if now and now[0] == "visible" and (done or not was["apart"]) or done and not now:
            break
        agents = state(was["target"], 0.3) if done else None
        if done and (not agents or agents[0] != "visible"):
            if not agents and was["target"] in (fb.targets() or [was["target"]]):
                bad.append("tab")  # it is open and silent: no proof of either, so say it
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
        end = time.monotonic() + job["secs"] + job["check"]
        try:
            print("ready", flush=True)
            select.select([sys.stdin.buffer.raw], [], [], job["secs"])  # CMD's part; the check has the rest
        except OSError:
            pass  # the caller is gone already
        try:
            bad = put_back(job["was"], max(end, time.monotonic() + job["check"]))
        except Exception as e:  # noqa: BLE001 - say it, and still free the lock
            bad = "tab (%s)" % type(e).__name__
    finally:
        lock.release()
    try:
        print(json.dumps(bad), flush=True)
    except OSError:
        pass
    os._exit(0)  # a page that is still being asked must not keep the caller waiting


class Front:
    """The tab in front for at most cap_secs(), then the human's things back, also after an error inside `with`."""

    def __init__(self, target):
        self.target, self.secs, self.proc, self.end = target, cap_secs(), None, None
        self.check = min(CHECK_SECS, max(0.5, self.secs / 4), self.secs / 2)

    def _take(self):
        """(the lock, held, and what `look` found), at a moment when the human is not typing. The wait for that pause
        is outside the lock, so other foreground jobs go on. None when the tab is visible by now: the human opened it."""
        lock = fb.Lock("fg", fb.env_secs("FLEET_BROWSE_LOCK_TTL", 120))
        give_up = time.monotonic() + shorter("FLEET_BROWSE_WAKE_IDLE_WAIT", IDLE_WAIT)
        tries = 0
        while True:
            tries += 1
            if tries > 1 and time.monotonic() >= give_up:
                raise Failed("front", "not brought forward, the keyboard or mouse was in use")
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
                was = None if self._up() else look(self.target)
                idle = idle_secs()  # once more: a key may have come while it looked
                if was is None or self._up():
                    lock.release()
                    return None
            except BaseException:
                lock.release()
                raise
            if idle is None:
                note("WARN the idle time could not be read, so it did not wait for a pause in typing")
            if idle is None or idle >= max(IDLE_SECS, time.time() - was["at"]):  # no input since `look` began
                return lock, was
            lock.release()

    def _up(self):
        now = state(self.target)
        if now is None:
            raise Failed("front", "the page does not answer any more, so it was not brought forward")
        return now[0] == "visible"

    def __enter__(self):
        """Its `end` is None when nothing had to come forward."""
        try:
            got = self._take()
        except (OSError, ValueError, KeyError) as e:
            raise Failed("front", str(e) or type(e).__name__) from e
        if not got:
            return self
        lock, was = got
        if sys.platform == "darwin" and not (was["app"] and was["browser"]):
            note("WARN the app in front could not be read, so only the tab is put back")
        try:
            self.proc = subprocess.Popen([sys.executable, os.path.abspath(__file__), "--guard"],
                                         stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                         start_new_session=True)
            self.proc.stdin.write((json.dumps({"was": was, "secs": self.secs - self.check, "check": self.check}) + "\n").encode())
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
        self.end = time.monotonic() + self.secs - self.check  # from here the guard owns the put-back and the lock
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
        if not self.proc:
            return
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
            if quiet and q.dropped:
                note("WARN the quiet way was lost while the command ran: %s" % q.why)
            return rc
    if now is None:
        raise Failed("quiet", "%s, and the page does not answer, so it was not brought forward" % q.why)
    if hold is not None:
        raise Failed("quiet", "%s; --hold never takes the front, `-- CMD` may" % q.why)
    note("the quiet way failed (%s); trying the front for at most %gs" % (q.why, cap_secs()))
    with Front(target) as f:
        note("OK the tab is awake (way: %s)" % ("visible" if f.end is None else "front"))
        return run(cmd, None if f.end is None else f.end - time.monotonic())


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

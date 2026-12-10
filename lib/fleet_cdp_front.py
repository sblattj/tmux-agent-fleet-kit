"""Bring a sign-in page that draws nothing while its tab is hidden to the front, briefly. Python stdlib only.

Some identity-provider login pages only build their form once the tab is visible (they wait for
document.visibilityState == "visible"), so a sign-in step that reads them in a background tab sees an empty page and
gives up. A browser step that reads a sign-in page in a background tab (bin/fleet-auth-claude-cdp whoami) calls
Fronter.check on every poll:

  - it fronts only a page that is http(s), fully loaded (readyState complete), hidden, and still empty for
    EMPTY_GRACE_SECS across polls, so a page that is about to draw is left alone. Empty means no visible input and
    either no text at all or an empty sign-in container (an element whose id or class says sign-in or login, with no
    text and no form inside): a device-trust provider's page draws its header and footer at once but fills its
    sign-in widget only when visible;
  - once per origin + path per step, never in a loop;
  - while holding the browser's one foreground lock (`fleet browse fg`'s), so two foreground jobs never fight;
  - for at most FLEET_AUTH_FRONT_SECS seconds (default and ceiling 5): the tab is activated, the page is polled until
    it draws, then the tab the human had in front (fleet_browse.front_tab) is activated again, in a finally;
  - each time leaves one record in Fronter.records: {idp: scheme://host[:port] only, result: rendered|still-empty|
    busy|failed, secs, restored}. The step prints them in its result line ("fronted") and the kit logs one
    `idp-front` row per record in the auth log. Never a path, query, cookie or page text.

Only a real tab can be fronted: a hidden target (Target.createTarget hidden: true) stays hidden when activated. The
git-host step needs none of this: its hidden target turns on focus emulation, which makes the page visible, and its
fallback tab (/json/new) opens in front. Any other helper that opens a sign-in page in a background tab can use it:

    front = fleet_cdp_front.Fronter(cdp_base)        # once per run; front.records collects what happened
    if front.check(target_id, evaluate):            # on every poll; a page that draws costs one evaluate
        ...read the page again..."""
import json
import os
import sys
import time
import urllib.parse
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)
import fleet_browse  # noqa: E402  front_tab, page_eval and the foreground Lock

CAP_SECS = 5.0  # the most a step ever holds the human's front tab
EMPTY_GRACE_SECS = 1.0  # an empty hidden page must stay empty this long before it is fronted
POLL_SECS = 0.2

PROBE_JS = r"""/*fleet:front-probe*/(() => {
  const vis = e => !!(e && e.offsetParent !== null);
  const text = (document.body ? document.body.innerText : '').replace(/\s+/g, '');
  const inputs = [...document.querySelectorAll('input:not([type=hidden]), button, select, textarea')].filter(vis);
  const box = /sign-?in|log-?in/i;  // a sign-in widget's container, filled only once the tab is visible
  const gated = [...document.querySelectorAll('[id], [class]')].some(e =>
    box.test(e.id + ' ' + (typeof e.className === 'string' ? e.className : '')) &&
    !(e.innerText || '').trim() && !e.querySelector('input, button, select, textarea, iframe'));
  return {vis: document.visibilityState, ready: document.readyState, http: /^https?:$/.test(location.protocol),
          origin: location.origin, path: location.pathname, empty: !inputs.length && (!text || gated)};
})()"""


def cap_secs():
    try:
        v = float(os.environ.get("FLEET_AUTH_FRONT_SECS") or CAP_SECS)
    except ValueError:
        return CAP_SECS
    return min(max(v, 0.5), CAP_SECS)


def origin_of(url):
    """scheme://host[:port] of a URL, never its userinfo, path or query."""
    try:
        u = urllib.parse.urlsplit(url or "")
        if u.scheme not in ("http", "https") or not u.hostname:
            return ""
        return "%s://%s%s" % (u.scheme, u.hostname, (":%d" % u.port) if u.port else "")
    except ValueError:  # a port that is not a number, or out of range
        return ""


def _http(base, path):
    with urllib.request.urlopen(urllib.request.Request(base + path), timeout=5) as r:
        return r.read().decode("utf-8", "replace")  # /json/activate answers plain text, not JSON


def _pages(base):
    """The browser's page targets, or None when the list can't be read."""
    try:
        d = json.loads(_http(base, "/json/list"))
    except (OSError, ValueError):
        return None
    return [t for t in d if isinstance(t, dict) and t.get("type") == "page"] if isinstance(d, list) else None


RESULTS = ("rendered", "still-empty", "busy", "failed")  # secs: from the front taken to the front given back (busy:
# the lock wait); restored: the human's tab reads visible again


def clean_records(res):
    """The `fronted` records from a step's result line, rebuilt field by field for the auth log: idp is cut to its
    origin again, result must be a known word, secs a number, restored a bool. Anything else is dropped."""
    rows = []
    got = res.get("fronted") if isinstance(res, dict) else None
    for r in got if isinstance(got, list) else []:
        if not isinstance(r, dict) or r.get("result") not in RESULTS:
            continue
        try:
            secs = round(min(max(float(r.get("secs") or 0), 0.0), 60.0), 2)
        except (TypeError, ValueError):
            secs = 0.0
        rows.append({"idp": origin_of(str(r.get("idp") or "")) or "?", "result": r["result"], "secs": secs,
                     "restored": r.get("restored") is True})
    return rows[:10]


class Fronter:
    """One per step run. check() is cheap when the page is fine: one Runtime.evaluate and nothing else."""

    def __init__(self, base, log=None, records=None):
        self.base = base.rstrip("/")
        self.records = records if records is not None else []
        self._done = set()
        self._first_empty = {}
        self._log = log or (lambda msg: sys.stderr.write("fleet-auth: %s\n" % msg))

    @staticmethod
    def _probe(evaluate):
        try:
            st = evaluate(PROBE_JS)
        except Exception:  # noqa: BLE001 - a page mid-navigation; the next poll asks again
            return None
        return st if isinstance(st, dict) else None

    @staticmethod
    def _candidate(st):
        return bool(st.get("http") and st.get("ready") == "complete" and st.get("vis") == "hidden" and st.get("empty"))

    @staticmethod
    def _key(st):
        return (st.get("origin") or "", st.get("path") or "")

    def check(self, target_id, evaluate):
        """Front the page once if it qualifies. evaluate(expr) -> value runs in the step's tab (target_id). Returns
        True when the page was fronted and now draws something."""
        st = self._probe(evaluate)
        if not st or not self._candidate(st):
            if st:
                self._first_empty.pop(self._key(st), None)
            return False
        key = self._key(st)
        if key in self._done:
            return False
        first = self._first_empty.setdefault(key, time.monotonic())
        if time.monotonic() - first < EMPTY_GRACE_SECS:
            return False
        self._done.add(key)
        rec = {"idp": origin_of(st.get("origin")), "result": "failed", "secs": 0.0, "restored": False}
        self.records.append(rec)
        prev, took, lock = None, False, None
        t0 = time.monotonic()
        try:
            lock = fleet_browse.Lock("fg", fleet_browse.env_secs("FLEET_BROWSE_LOCK_TTL", 120))  # fg's own TTL
            wait_end = t0 + cap_secs()
            while not lock.try_take():
                if time.monotonic() >= wait_end:
                    rec["result"] = "busy"
                    break
                time.sleep(POLL_SECS)
            else:
                took = True
            if took:
                pages = _pages(self.base)
                me = next((t for t in pages or [] if t.get("id") == target_id), None)
                prev = fleet_browse.front_tab([t for t in pages or [] if t.get("id") != target_id])
                if not (me and prev):  # no tab to give the front back to (or no list): never take it
                    rec["why"] = "no front tab to restore" if me else "step tab not listed"
                    prev = None
                else:
                    _http(self.base, "/json/activate/" + target_id)
                    t0 = time.monotonic()  # the cap (and secs) count from the moment the human's tab lost the front
                    end = t0 + cap_secs()
                    rec["result"] = "still-empty"
                    while True:
                        left = end - time.monotonic()
                        if left <= 0:
                            break
                        try:  # its own socket and a timeout inside the cap: a hung renderer can't stretch it
                            now = fleet_browse.page_eval(me["webSocketDebuggerUrl"], PROBE_JS,
                                                         timeout=max(0.2, min(1.5, left)))
                        except Exception:  # noqa: BLE001
                            now = None
                        if isinstance(now, dict) and not now.get("empty"):
                            rec["result"] = "rendered"
                            break
                        time.sleep(min(POLL_SECS, max(0.0, end - time.monotonic())))
        except Exception as ex:  # noqa: BLE001 - fronting is a best effort; the step goes on and reports what it saw
            rec["result"] = "failed"
            rec["why"] = type(ex).__name__
        finally:
            rec["secs"] = round(time.monotonic() - t0, 2)
            if prev:
                rec["restored"] = self._give_back(prev)
            if took:
                lock.release()
        if rec["result"] == "busy":
            self._log("%s draws nothing while hidden; another foreground job holds the browser, not fronted"
                      % rec["idp"])
        elif not prev:
            self._log("%s draws nothing while hidden; not fronted (%s)" % (rec["idp"], rec.get("why") or "failed"))
        else:
            self._log("%s drew nothing while hidden: brought to the front for %.1fs (%s), front tab %s" % (
                rec["idp"], rec["secs"], rec["result"],
                "restored" if rec["restored"] else "not restored"))
        return rec["result"] == "rendered"

    def _give_back(self, prev):
        """Activate the human's tab again and wait (at most 1 s) until it reads visible."""
        try:
            _http(self.base, "/json/activate/" + prev)
        except Exception:  # noqa: BLE001
            return False
        end = time.monotonic() + 1.0
        while True:
            t = next((p for p in _pages(self.base) or [] if p.get("id") == prev), None)
            try:
                if t and fleet_browse.page_eval(t["webSocketDebuggerUrl"], "document.visibilityState") == "visible":
                    return True
            except Exception:  # noqa: BLE001
                pass
            if time.monotonic() >= end:
                return False
            time.sleep(0.1)

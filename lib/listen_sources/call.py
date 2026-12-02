"""LISTEN `call` source (docs/design/four-desks.md 3.2; WATCH's until issue #230): the live call transcript, as today's `fleet listen` file source.

Config: {"name": "call", "kind": "call", "file": "/path/transcript.txt"}
    or  {"name": "call", "kind": "call", "listener": "$FLEET_STATE/listener.json"}  (uses that config's source.path
        when its source.kind is file or replay)
    or  {"name": "call", "kind": "call", "dir": "/path/calls", "glob": "*.md", "staleSecs": 120}
        (dir mode: each poll follows the newest matching file by mtime; staleSecs, off by default, emits one
        capture_stalled event per stalled file and sets health.stalled)
    Capture options (docs/watch-call-capture.md, dir mode):
        "groupOnly": true (default in dir mode): skip a transcript whose header declares `participants: N` (N < 3)
            or `group: false`, unless `<file>.allow` exists; a file that declares nothing is read (health.group "unknown")
        "cdpPorts": {"label": port}: when capture_stalled fires, probe http://127.0.0.1:<port>/json/list and add
            fields cause (port-down | no-call-target | target-open-not-captured), hint and ports
        "callUrlPattern": regex matched against a page target's url or title (default DEFAULT_CALL_URL)
Cursor: file/listener: the byte offset already read. Each complete new line that parses as an utterance
(fleet_listen.parse_utterance, "[mm:ss] Speaker: text") becomes one Event: type "utterance", origin "call",
ref = the transcript's base name, actor = the speaker, quote = the text. A shrunk file (rewritten) restarts at 0.
Dir mode cursor: {"active": name, "off": {name: offset}, "stalled": {name, mtime} | null}.
"""
import datetime
import fnmatch
import importlib.util
import json
import os
import re
import sys
import time
import urllib.request

_LIB = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _LIB not in sys.path:
    sys.path.insert(0, _LIB)

import fleet_watch_contract as C  # noqa: E402

_listen = None


def _listen_mod():
    global _listen
    if _listen is None:
        spec = importlib.util.spec_from_file_location("fleet_listen", os.path.join(_LIB, "fleet_listen.py"))
        _listen = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(_listen)
    return _listen


DEFAULT_CALL_URL = r"(?i)\b(meet|meeting|meetings|call|calls)\b"
PROBE_TIMEOUT = 2
LIVE_ADVANCE_SECS = 120  # `check --live`: "advancing" window when staleSecs is unset
HINTS = {
    "port-down": "no configured CDP port answers: relaunch the CDP browser or the desktop meeting app with its debug port",
    "no-call-target": "a CDP port is up but no call page is open on any configured port: join the call in that browser or app",
    "target-open-not-captured": "a call page is open but nothing is captured: check the recorder is running and the mic is not muted out",
}


def urllib_http(url, timeout):
    """Default HTTP layer for the CDP port probe: (status, body bytes). Network errors raise OSError."""
    with urllib.request.urlopen(urllib.request.Request(url), timeout=timeout) as r:
        return r.status, r.read()


def _iso_now():
    return datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _expand(p):
    st = os.environ.get("FLEET_STATE") or ""
    return os.path.expanduser(p.replace("$FLEET_STATE", st).replace("${FLEET_STATE}", st))


class CallSource(C.Source):
    kind = "call"

    def __init__(self, cfg, creds, state):
        super().__init__(cfg, creds, state)
        self._health = {"lastOk": None, "lastError": None, "failStreak": 0, "rateRemaining": None}

    def path(self):
        if self.cfg.get("file"):
            return _expand(self.cfg["file"])
        lp = self.cfg.get("listener")
        if not lp:
            raise C.SourceError("call source needs file or listener")
        try:
            with open(_expand(lp)) as f:
                lc = json.loads(C.strip_jsonc(f.read()))
        except (OSError, ValueError) as e:
            raise C.SourceError("cannot read listener config: %s" % (getattr(e, "strerror", None) or e))
        src = lc.get("source") or {}
        if src.get("kind") not in ("file", "replay") or not src.get("path"):
            raise C.SourceError("listener source must be kind file or replay with a path")
        return _expand(src["path"])

    def _read_events(self, path, off, cap):
        """Complete utterance lines of `path` from byte `off`, at most `cap` events. Returns (events, new_off)."""
        with open(path, "rb") as f:
            data = f.read()
        if off > len(data):
            off = 0
        end = data.rfind(b"\n", off) + 1  # only complete lines
        if end <= off:
            return [], off
        name = self.cfg.get("name") or "call"
        ref = os.path.basename(path)
        events, pos = [], off
        for raw in data[off:end].split(b"\n")[:-1]:
            line_at = pos
            pos += len(raw) + 1
            u = _listen_mod().parse_utterance(raw.decode("utf-8", "replace"))
            if not u:
                continue
            if len(events) >= cap:
                pos = line_at  # resume here next poll
                break
            at = _iso_now()
            events.append(C.Event(
                eid=C.make_eid(self.kind, name, ref, "%d" % line_at, "utterance"), source=name, sourceKind=self.kind,
                at=at, type="utterance", ref=ref, actor=u["speaker"], quote=u["text"],
                fields={"clock": u["clock"], "offset": line_at}, origin="call"))
        return events, pos

    # ---- group guard (dir mode) ---------------------------------------------------------------------------
    @staticmethod
    def group_status(path):
        """Header of a transcript: `key: value` lines (optionally between `---` fences) before the first utterance.
        Returns "solo" (participants < 3 or group: false), "group" (participants >= 3 or group: true) or "unknown"."""
        try:
            with open(path, "rb") as f:
                head = f.read(8192).decode("utf-8", "replace")
        except OSError:
            return "unknown"
        parse = _listen_mod().parse_utterance
        solo = group = False
        for line in head.splitlines()[:60]:
            if parse(line):
                break
            m = re.match(r"^\s*(participants|group)\s*:\s*(\S+)\s*$", line, re.I)
            if not m:
                continue
            key, val = m.group(1).lower(), m.group(2).strip("\"'").lower()
            if key == "participants" and val.isdigit():
                solo, group = solo or int(val) < 3, group or int(val) >= 3
            elif key == "group" and val in ("false", "no", "0"):
                solo = True
            elif key == "group" and val in ("true", "yes", "1"):
                group = True
        return "solo" if solo else "group" if group else "unknown"

    # ---- CDP route probe ----------------------------------------------------------------------------------
    http = staticmethod(urllib_http)

    @staticmethod
    def config_errors(cfg):
        errs = []
        w = "sources[%s]" % (cfg.get("name") or "?")
        ports = cfg.get("cdpPorts")
        if ports is not None and not (isinstance(ports, dict) and all(
                isinstance(k, str) and isinstance(v, int) and not isinstance(v, bool) and 0 < v < 65536
                for k, v in ports.items())):
            errs.append("%s.cdpPorts must be {label: port}" % w)
        pat = cfg.get("callUrlPattern")
        if pat is not None:
            try:
                re.compile(pat)
            except (re.error, TypeError):
                errs.append("%s.callUrlPattern is not a valid regex" % w)
        if cfg.get("groupOnly") is not None and not isinstance(cfg["groupOnly"], bool):
            errs.append("%s.groupOnly must be true or false" % w)
        return errs

    def probe_ports(self):
        """{label: {"port", "up", "callPage"}} for each configured cdpPorts entry."""
        pat = re.compile(self.cfg.get("callUrlPattern") or DEFAULT_CALL_URL)
        out = {}
        for label, port in (self.cfg.get("cdpPorts") or {}).items():
            row = {"port": port, "up": False, "callPage": False}
            try:
                status, body = self.http("http://127.0.0.1:%d/json/list" % port, PROBE_TIMEOUT)
                targets = json.loads(body.decode("utf-8", "replace")) if status == 200 else None
                if isinstance(targets, list):
                    row["up"] = True
                    row["callPage"] = any(
                        isinstance(t, dict) and t.get("type") == "page"
                        and (pat.search(str(t.get("url") or "")) or pat.search(str(t.get("title") or "")))
                        for t in targets)
            except (OSError, ValueError):
                pass
            out[label] = row
        return out

    @staticmethod
    def cause_of(rows):
        if any(r["callPage"] for r in rows.values()):
            return "target-open-not-captured"
        return "no-call-target" if any(r["up"] for r in rows.values()) else "port-down"

    def live(self):
        """What `fleet watch check --live` prints for this source: {transcript, ageSecs, advancing, group, routes, liveRoute}."""
        info = {"transcript": None, "ageSecs": None, "advancing": False, "group": None, "routes": {}, "liveRoute": None}
        try:
            if self.cfg.get("dir"):
                d, files = self._newest()
                path = os.path.join(d, files[-1][1]) if files else None
            else:
                path = self.path()
            if path and os.path.isfile(path):
                age = max(0, int(self._now() - os.stat(path).st_mtime))
                info.update(transcript=os.path.basename(path), ageSecs=age,
                            advancing=age <= (self.cfg.get("staleSecs") or LIVE_ADVANCE_SECS))
                if self.cfg.get("dir"):
                    info["group"] = self.group_status(path)
        except (C.SourceError, OSError) as e:
            info["error"] = str(e)
        info["routes"] = self.probe_ports()
        for label, r in info["routes"].items():
            if r["callPage"]:
                info["liveRoute"] = label
                break
        return info

    def _fail(self, msg):
        self._health.update(lastError=msg, failStreak=self._health["failStreak"] + 1)

    def poll(self, cursor):
        if self.cfg.get("dir"):
            return self._poll_dir(cursor)
        try:
            path = self.path()
            with open(path, "rb"):
                pass
        except C.SourceError as e:
            self._fail(str(e))
            raise
        except OSError as e:
            self._fail(e.strerror or str(e))
            raise C.SourceError("cannot read transcript: %s" % (e.strerror or e))
        cap = self.cfg.get("maxEventsPerPoll") or C.DEFAULTS["maxEventsPerPoll"]
        events, pos = self._read_events(path, int(cursor or 0), cap)
        self._health.update(lastOk=_iso_now(), lastError=None, failStreak=0)
        return events, pos, None

    # ---- dir mode: follow the newest transcript matching dir/glob ---------------------------------------------
    def _newest(self):
        d = _expand(self.cfg["dir"])
        pat = self.cfg.get("glob") or "*.md"
        try:
            names = [n for n in os.listdir(d) if fnmatch.fnmatch(n, pat) and os.path.isfile(os.path.join(d, n))]
            return d, sorted(((os.stat(os.path.join(d, n)).st_mtime, n) for n in names))
        except OSError as e:
            raise C.SourceError("cannot read transcript dir: %s" % (e.strerror or e))

    @staticmethod
    def _dir_cursor(cursor):
        if isinstance(cursor, str):
            try:
                cursor = json.loads(cursor)
            except ValueError:
                cursor = None
        if not isinstance(cursor, dict):  # None or an old integer offset: nothing known about any file
            return {"active": None, "off": {}, "stalled": None}
        off = cursor.get("off") if isinstance(cursor.get("off"), dict) else {}
        return {"active": cursor.get("active"), "off": dict(off), "stalled": cursor.get("stalled")}

    def _poll_dir(self, cursor):
        try:
            d, files = self._newest()
        except C.SourceError as e:
            self._fail(str(e))
            raise
        cur = self._dir_cursor(cursor)
        off, active = cur["off"], cur["active"]
        cap = self.cfg.get("maxEventsPerPoll") or C.DEFAULTS["maxEventsPerPoll"]
        events = []
        guard = self.cfg.get("groupOnly", True)
        skipped = None
        group = None
        try:
            if files:
                newest = files[-1][1]
                order = []
                # finish the file we were on before moving to a newer one, so no line is lost at the switch
                if active and active != newest and any(n == active for _, n in files):
                    order.append(active)
                order.append(newest)
                for name in order:
                    path = os.path.join(d, name)
                    if guard:
                        group = self.group_status(path)
                        if group == "solo":
                            if os.path.exists(path + ".allow"):
                                group = "allowed"
                            else:  # leave the offset alone: an allow marker later lets the whole file through
                                group = "skipped"
                                active = name
                                if name == newest:
                                    skipped = name
                                continue
                    got, off[name] = self._read_events(path, int(off.get(name) or 0), cap - len(events))
                    events.extend(got)
                    active = name
                    if len(events) >= cap:
                        break
        except OSError as e:
            self._fail(e.strerror or str(e))
            raise C.SourceError("cannot read transcript: %s" % (e.strerror or e))
        live = set(n for _, n in files)
        off = {n: v for n, v in off.items() if n in live}
        stalled = None if skipped else self._stall(d, active, cur["stalled"], events, files)
        if stalled and stalled.get("emit"):
            ref = active
            events.append(C.Event(
                eid=C.make_eid(self.kind, self.cfg.get("name") or "call", ref, "%d" % int(stalled["mtime"]),
                               "capture_stalled"),
                source=self.cfg.get("name") or "call", sourceKind=self.kind, at=_iso_now(), type="capture_stalled",
                ref=ref, actor="", quote="transcript %s has not grown for %ds" % (ref, int(self.cfg["staleSecs"])),
                fields=self._stall_fields(), origin="call"))
        if stalled:
            stalled = {"name": stalled["name"], "mtime": stalled["mtime"]}
        if guard:
            self._health["group"] = group or "unknown"
        self._health.update(lastOk=_iso_now(), failStreak=0, stalled=bool(stalled), lastError=(
            "transcript stalled: %s has not grown for %ss" % (active, self.cfg["staleSecs"]) if stalled else None))
        return events, {"active": active, "off": off, "stalled": stalled}, None

    def _stall_fields(self):
        fields = {"staleSecs": self.cfg["staleSecs"]}
        if self.cfg.get("cdpPorts"):
            rows = self.probe_ports()
            cause = self.cause_of(rows)
            fields.update(cause=cause, hint=HINTS[cause],
                          ports={k: "call-page" if r["callPage"] else "up" if r["up"] else "down" for k, r in rows.items()})
        return fields

    def _stall(self, d, active, armed, events, files):
        """The stall record {name, mtime[, emit]} while the active file is stale, else None. `armed` is the record
        already reported (kept in the cursor); a changed mtime or a different file re-arms."""
        secs = self.cfg.get("staleSecs")
        if not secs or not active:
            return None
        try:
            mtime = os.stat(os.path.join(d, active)).st_mtime
        except OSError:
            return None
        if events or self._now() - mtime < secs:
            return None
        if armed and armed.get("name") == active and armed.get("mtime") == mtime:
            return dict(armed)
        return {"name": active, "mtime": mtime, "emit": True}

    _now = staticmethod(time.time)

    def health(self):
        return dict(self._health)

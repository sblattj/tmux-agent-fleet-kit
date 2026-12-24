#!/usr/bin/env python3
"""fleet ui /api/v1: the JSON API the fleet UI client (ui/) reads (docs/ui/api-v1.md, refs #124).

The hub (lib/fleet_ui.py) has already checked Host, token and Origin before it calls handle(). This module only
routes: (method, path) -> a function in one of the owner modules, plus ETag/304 and JSON errors. Each owner module
keeps its function signature. A function named in its module's STUBS tuple raises NotImplementedError, answers 501, and is left out of
/health's features list.

  fleet_ui_lanes.lanes(ctx)                                  GET  /api/v1/lanes
  fleet_ui_transcript.transcript(ctx, name, after, limit)    GET  /api/v1/lanes/<name>/transcript
  fleet_ui_input.screen(ctx, name, lines)                    GET  /api/v1/lanes/<name>/screen
  fleet_ui_input.type_input(ctx, name, text, submit, images) POST /api/v1/lanes/<name>/input
  fleet_ui_input.keys(ctx, name, keys)                       POST /api/v1/lanes/<name>/keys
  fleet_ui_input.tell(ctx, lane, text)                       POST /api/v1/tell
  fleet_ui_calls.calls(ctx)                                  GET  /api/v1/calls
  fleet_ui_calls.answer(ctx, cid, letter, text)              POST /api/v1/calls/<id>/answer
  fleet_ui_hold.entries(ctx)                                 GET  /api/v1/answers
  fleet_ui_hold.put(ctx, body)                               POST /api/v1/answers
  fleet_ui_hold.undo(ctx, id), settle(ctx, id)               POST /api/v1/answers/<id>/undo, .../settle
  fleet_ui_authbanner.auth(ctx)                              GET  /api/v1/auth
  fleet_ui_auto.auto(ctx)                                    GET  /api/v1/auto
  fleet_ui_auto.set_auto(ctx, body)                          POST /api/v1/auto
  fleet_ui_panels.burn(ctx)                                  GET  /api/v1/burn
  fleet_ui_panels.outbox(ctx)                                GET  /api/v1/outbox
  fleet_ui_panels.draft_text(ctx, mid)                       GET  /api/v1/outbox/<id>/text
  fleet_ui_panels.decisions_recent(ctx, limit)               GET  /api/v1/decisions/recent
  fleet_ui_panels.relay_messages(ctx, limit)                 GET  /api/v1/relay/messages
  fleet_ui_panels.desks(ctx)                                 GET  /api/v1/desks
  fleet_ui_decide_chat.chat(ctx, after, before, limit)       GET  /api/v1/decide/chat

A routed module that is not in lib/ yet counts as a stub too: 501, and no feature (refs #989).

Each function returns (status, body dict). ApiError(status, code, detail) is the way to refuse. ctx is a Ctx: the
state dir and helpers, so tests and modules never read the live fleet by accident. Python 3.9+ stdlib only.
"""
import hashlib
import inspect
import json
import os
import re
import sys

HERE = os.path.dirname(os.path.realpath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)

API = 1
PREFIX = "/api/v1"
MAX_BODY = 64 * 1024
MAX_INPUT_BODY = 28 * 1024 * 1024  # /input only: 20 MB of pictures (fleet_images.py) as base64, and the text (#1018)
import fleet_names  # noqa: E402
_NAME = r"(%s)" % fleet_names.LANE_NAME_RX  # #737: every lane the launcher takes


class ApiError(Exception):
    left = False  # True when text this request typed may still stand in the lane's input box (#1078)

    def __init__(self, status, code, detail=""):
        Exception.__init__(self, detail or code)
        self.status, self.code, self.detail = status, code, detail


class Ctx(object):
    """What a module may read: the fleet state dir and the Claude projects root, resolved once per request."""

    def __init__(self, state_dir=None, projects=None):
        import fleet_mesh as mesh
        self.mesh = mesh
        self.state = state_dir or mesh.state_dir()
        self.projects = projects or os.environ.get("FLEET_UI_CLAUDE_PROJECTS") or os.path.join(
            os.path.expanduser("~"), ".claude", "projects")

    def path(self, *parts):
        return os.path.join(self.state, *parts)


def kit_version():
    try:
        with open(os.path.join(os.path.dirname(HERE), "VERSION")) as f:
            return f.read().strip()
    except OSError:
        return None


def _mod(name):
    return __import__(name)


# (method, regex, feature, module, function, argument builder)
ROUTES = [
    ("GET", r"/lanes", "lanes", "fleet_ui_lanes", "lanes", lambda m, q, b: ()),
    ("GET", r"/lanes/%s/transcript" % _NAME, "transcript", "fleet_ui_transcript", "transcript",
     lambda m, q, b: (m.group(1), q.get("after"), _int(q.get("limit"), 200, 1, 1000))),
    ("GET", r"/lanes/%s/screen" % _NAME, "screen", "fleet_ui_input", "screen",
     lambda m, q, b: (m.group(1), _int(q.get("lines"), 200, 1, 2000))),
    ("POST", r"/lanes/%s/input" % _NAME, "input", "fleet_ui_input", "type_input",
     lambda m, q, b: (m.group(1), _str(b, "text"), bool(b.get("submit", True)), b.get("images"))),
    ("POST", r"/lanes/%s/keys" % _NAME, "keys", "fleet_ui_input", "keys",
     lambda m, q, b: (m.group(1), b.get("keys"))),
    ("POST", r"/tell", "tell", "fleet_ui_input", "tell", lambda m, q, b: (b.get("lane"), _str(b, "text"))),
    ("GET", r"/calls", "calls", "fleet_ui_calls", "calls", lambda m, q, b: ()),
    ("POST", r"/calls/(Q\d+)/answer", "answer", "fleet_ui_calls", "answer",
     lambda m, q, b: (m.group(1), b.get("letter"), b.get("text"), b.get("version"))),
    # refs #1078: an answer waits in the hub before it leaves, so it can be undone
    ("GET", r"/answers", "answers", "fleet_ui_hold", "entries", lambda m, q, b: ()),
    ("POST", r"/answers", "answers", "fleet_ui_hold", "put", lambda m, q, b: (b,)),
    ("POST", r"/answers/([0-9a-f]{4,32})/undo", "answers", "fleet_ui_hold", "undo", lambda m, q, b: (m.group(1),)),
    ("POST", r"/answers/([0-9a-f]{4,32})/settle", "answers", "fleet_ui_hold", "settle", lambda m, q, b: (m.group(1),)),
    ("GET", r"/auth", "auth", "fleet_ui_authbanner", "auth", lambda m, q, b: ()),
    ("GET", r"/auto", "auto", "fleet_ui_auto", "auto", lambda m, q, b: ()),
    ("POST", r"/auto", "auto", "fleet_ui_auto", "set_auto", lambda m, q, b: (b,)),
    # refs #989: the read routes behind the three-column main screen
    ("GET", r"/burn", "burn", "fleet_ui_panels", "burn", lambda m, q, b: ()),
    ("GET", r"/outbox", "outbox", "fleet_ui_panels", "outbox", lambda m, q, b: ()),
    ("GET", r"/outbox/([A-Za-z0-9._:@-]{1,128})/text", "outbox-text", "fleet_ui_panels", "draft_text", lambda m, q, b: (m.group(1),)),
    ("POST", r"/outbox/([A-Za-z0-9._:@-]{1,128})/snooze", "outbox-snooze", "fleet_ui_panels", "snooze_draft",
     lambda m, q, b: (m.group(1), _str(b, "when"))),
    ("GET", r"/decisions/recent", "decisions-recent", "fleet_ui_panels", "decisions_recent",
     lambda m, q, b: (_int(q.get("limit"), 20, 1, 200),)),
    ("GET", r"/relay/messages", "relay-messages", "fleet_ui_panels", "relay_messages",
     lambda m, q, b: (_int(q.get("limit"), 50, 1, 200),)),
    ("GET", r"/desks", "desks", "fleet_ui_panels", "desks", lambda m, q, b: ()),
    ("GET", r"/decide/chat", "decide-chat", "fleet_ui_decide_chat", "chat",
     lambda m, q, b: (q.get("after"), q.get("before"), _int(q.get("limit"), 60, 1, 500))),
]
_COMPILED = [(meth, re.compile("^" + rx + "/?$"), feat, mod, fn, args) for meth, rx, feat, mod, fn, args in ROUTES]


def _int(v, default, lo, hi):
    try:
        return max(lo, min(hi, int(v)))
    except (TypeError, ValueError):
        return default


def _str(body, key):
    v = body.get(key)
    if v is not None and not isinstance(v, str):
        raise ApiError(400, "bad_body", "%s must be a string" % key)
    return v


def features():
    """The features whose module function exists and is not a stub (not named in its module's STUBS tuple)."""
    out = []
    for _, _, feat, mod, fn, _ in _COMPILED:
        try:
            m = _mod(mod)
        except ImportError:
            continue
        if hasattr(m, fn) and fn not in getattr(m, "STUBS", ()) and feat not in out:
            out.append(feat)
            # #989: the answer route checks the call's version, so a client may rely on the 409
            if feat == "answer" and "version" in inspect.signature(getattr(m, fn)).parameters:
                out.append("answer-version")
            # #1018: an older hub drops `images` without a word, so a client offers pictures only with this
            if feat == "input" and "images" in inspect.signature(getattr(m, fn)).parameters:
                out.append("input-images")
    return out


def health(ctx):
    return 200, {"ok": True, "api": API, "hub": "fleet-ui", "kit": kit_version(), "features": features()}


def rev_of(body):
    return hashlib.sha1(json.dumps(body, sort_keys=True, default=str).encode("utf-8")).hexdigest()[:16]


def dispatch(method, path, query, body, ctx=None):
    """(status, body, etag or None). path is the part after /api/v1."""
    ctx = ctx or Ctx()
    if method == "GET" and path.rstrip("/") == "/health":
        return health(ctx) + (None,)
    allowed = False
    for meth, rx, feat, mod, fn, argf in _COMPILED:
        m = rx.match(path)
        if not m:
            continue
        if meth != method:
            allowed = True
            continue
        try:
            func = getattr(_mod(mod), fn)
            status, out = func(ctx, *argf(m, query, body or {}))
        except ApiError as e:
            return e.status, {"error": e.code, "detail": e.detail}, None
        except NotImplementedError:
            return 501, {"error": "not_implemented", "detail": "%s.%s is a scaffold stub" % (mod, fn)}, None
        except ModuleNotFoundError as e:
            if e.name != mod:  # a module that is there but misses an import of its own is a real failure
                raise
            return 501, {"error": "not_implemented", "detail": "%s is not built yet" % mod}, None
        etag = None
        if method == "GET" and isinstance(out, dict) and status == 200:
            out.setdefault("rev", rev_of(out))
            etag = out["rev"]
        return status, out, etag
    if allowed:
        return 405, {"error": "method_not_allowed", "detail": "%s %s" % (method, path)}, None
    return 404, {"error": "not_found", "detail": path}, None


def handle(req, method):
    """Called by the hub's handler for any path under /api/v1. req is the BaseHTTPRequestHandler."""
    import urllib.parse
    u = urllib.parse.urlsplit(req.path)
    path = u.path[len(PREFIX):] or "/"
    # The UI encodes each draft id as one path part. Decode once before the route validates it.
    draft = re.fullmatch(r"/outbox/([^/]+)/(text|snooze)/?", path)
    if draft:
        mid = urllib.parse.unquote(draft[1])
        if "/" in mid:
            return req._send(404, {"error": "not_found", "detail": path})
        path = "/outbox/%s/%s" % (mid, draft[2])
    query = {k: v[0] for k, v in urllib.parse.parse_qs(u.query).items() if k != "t"}
    body = {}
    if method == "POST":
        n = int(req.headers.get("Content-Length") or 0)
        most = MAX_INPUT_BODY if re.match(r"/lanes/%s/input/?$" % _NAME, path) else MAX_BODY
        if n > most:
            req.close_connection = True  # the body is not read
            return req._send(413, {"error": "too_large", "detail": "body over %d bytes" % most})
        raw = req.rfile.read(n) if n else b""
        try:
            body = json.loads(raw.decode("utf-8") or "{}")
        except ValueError:
            return req._send(400, {"error": "bad_json", "detail": "the body is not JSON"})
        if not isinstance(body, dict):
            return req._send(400, {"error": "bad_json", "detail": "the body must be a JSON object"})
    status, out, etag = dispatch(method, path, query, body)
    if etag:
        tag = '"%s"' % etag
        if req.headers.get("If-None-Match") == tag:
            req.send_response(304)
            req.send_header("ETag", tag)
            req.send_header("Content-Length", "0")
            req.end_headers()
            return None
        return req._send(status, out, extra=(("ETag", tag),))
    return req._send(status, out)

#!/usr/bin/env python3
"""fleet probe hear: WATCH asks DECIDE for a probe when a live call names a PR, ticket, build or repo (issue #86).

  whosaid live follow --agent --cursor-file F | fleet probe hear [--config FILE] [--plain]

Reads call lines on stdin: `whosaid live follow --agent` events (only `utterance` events count; call_started and
call_ended start and end a call), or any line `fleet listen` parses ({"clock","speaker","text"} JSON, or
"[hh:mm:ss] Speaker: text"). For a line that names a repo target it sends DECIDE one mesh line:

  PROBE-ASK <owner/repo> "<the line>" (<speaker>, <clock>)

DECIDE's `fleet decisions intake` turns it into `fleet probe start <owner/repo> --what "<the line>"`, and the
probe's report comes back as a yes / no / nuke call. `fleet listen` (the WATCH UI) runs the same filter on its
routable lines.

Mentions (a line may name several):
  forge URL     https://github.com/<o>/<r>[/pull/N|/issues/N|/actions/runs/N|/commit/SHA|...]
  ref           <o>/<r>#N
  alias         a word in probe.aliases (case-insensitive): a ticket prefix ("WID" also matches WID-42),
                a repo nickname ("widget"); "default" is the repo for a bare "PR 12", "build 3401", "#12"
  An unmapped ticket, or a bare number with no default, is not probed.
Filter, per call: one ask per target (dedup); at most probe.maxPerCall asks (default 5); at least probe.minGapSec
seconds between asks (default 60). A target dropped by the cap or the gap is noted once and not queued for later.
Lines that look like secrets are never sent. It only sends a message: nothing is written to a source system.

Config: the "probe" object of listener.json ($FLEET_STATE/listener.json, or --config FILE):
  {"probe": {"enabled": true, "aliases": {"WID": "acme/widget", "default": "acme/widget"},
             "maxPerCall": 5, "minGapSec": 60}}
"""
import argparse
import json
import os
import re
import sys
import time

LIB = os.path.dirname(os.path.abspath(__file__))
if LIB not in sys.path:
    sys.path.insert(0, LIB)

import fleet_mesh as mesh  # noqa: E402

_REPO = r"[A-Za-z0-9][A-Za-z0-9._-]{0,99}/[A-Za-z0-9._-]{1,100}"
_TARGET = re.compile(r"^%s$" % _REPO)
R_URL = re.compile(r"https?://(?:www\.)?github\.com/([A-Za-z0-9][A-Za-z0-9-]{0,38})/([A-Za-z0-9._-]{1,100})", re.I)
R_REF = re.compile(r"(?<![\w./-])([A-Za-z0-9][A-Za-z0-9._-]{0,99})/([A-Za-z0-9._-]{1,100})#(\d+)\b")
R_BARE = re.compile(r"\b(?:pr|pull request|merge request|mr|build|run|pipeline|issue|ticket)\s*#?\s*(\d+)\b|(?<![\w/])#(\d+)\b",
                    re.I)
DEFAULTS = {"enabled": True, "aliases": {}, "maxPerCall": 5, "minGapSec": 60}


def config(raw):
    """listener.json's "probe" object with defaults filled in. Bad alias values (not owner/repo) are dropped."""
    c = dict(DEFAULTS)
    c.update(dict(raw or {}))
    c["aliases"] = {str(k): str(v) for k, v in dict(c.get("aliases") or {}).items() if valid_target(str(v))}
    c["maxPerCall"] = int(c.get("maxPerCall", 5))
    c["minGapSec"] = float(c.get("minGapSec", 60))
    return c


def valid_target(t):
    return bool(_TARGET.match(t or "")) and ".." not in t


def _clean_repo(r):
    r = re.sub(r"\.git$", "", r).rstrip(".,;:!?)")
    return r


def mentions(text, aliases):
    """Repo targets a line names, in order of first appearance, deduped."""
    found = []
    for m in R_URL.finditer(text):
        found.append((m.start(), "%s/%s" % (m.group(1), _clean_repo(m.group(2)))))
    for m in R_REF.finditer(text):
        found.append((m.start(), "%s/%s" % (m.group(1), m.group(2))))
    for k, v in aliases.items():
        if k == "default":
            continue
        m = re.search(r"(?<![\w/])%s(?![\w/])" % re.escape(k), text, re.I)
        if m:
            found.append((m.start(), v))
    if not found and aliases.get("default"):
        m = R_BARE.search(text)
        if m:
            found.append((m.start(), aliases["default"]))
    out = []
    for _, t in sorted(found, key=lambda x: x[0]):
        if valid_target(t) and t not in out:
            out.append(t)
    return out


def ask_line(target, text, speaker, clock):
    quote = " ".join(text.replace('"', "'").split())[:300]
    return 'PROBE-ASK %s "%s" (%s, %s)' % (target, quote, speaker or "?", clock or "?")


class ProbeAsks:
    """Per-call filter and sender. send(line) delivers one line to DECIDE; note(text) shows a pane note."""

    def __init__(self, cfg, send, note=None, now=time.time, is_secret=None):
        self.cfg = config(cfg)
        self.send = send
        self.note = note or (lambda s: None)
        self.now = now
        self.is_secret = is_secret or (lambda s: False)
        self.new_call(None)

    def new_call(self, call_id):
        self.call = call_id
        self.asked = {}  # target -> clock of the ask
        self.dropped = set()
        self.last = None

    def hear(self, text, speaker="", clock="", call_id=None):
        """One final line of the call. Returns the PROBE-ASK lines sent for it."""
        if call_id is not None and call_id != self.call:
            self.new_call(call_id)
        if not self.cfg["enabled"] or not text or self.is_secret(text):
            return []
        sent = []
        for target in mentions(text, self.cfg["aliases"]):
            if target in self.asked:
                continue  # dedup: one ask per target per call
            why = None
            if len(self.asked) >= self.cfg["maxPerCall"]:
                why = "the cap of %d probe asks this call" % self.cfg["maxPerCall"]
            elif self.last is not None and self.now() - self.last < self.cfg["minGapSec"]:
                why = "the %gs gap between probe asks" % self.cfg["minGapSec"]
            if why:
                if target not in self.dropped:
                    self.dropped.add(target)
                    self.note("probe ask for %s not sent (%s)" % (target, why))
                continue
            line = ask_line(target, text, speaker, clock)
            self.send(line)
            self.asked[target] = clock
            self.last = self.now()
            sent.append(line)
        return sent


# ---------------------------------------------------------------- CLI: fleet probe hear

def _load_listen():
    import importlib.util
    spec = importlib.util.spec_from_file_location("fleet_listen", os.path.join(LIB, "fleet_listen.py"))
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m


def read_cfg(path):
    p = path or os.path.join(mesh.state_dir(), "listener.json")
    if not os.path.exists(p):
        if path:
            raise ValueError("no config at %s" % path)
        return {}
    with open(p) as f:
        text = "\n".join(ln for ln in f.read().split("\n") if not ln.lstrip().startswith("//"))
    return json.loads(text) if text.strip() else {}


def run(stream, cfg, send, note, is_secret, parse):
    """Drive ProbeAsks from a line stream. Returns the count of asks sent."""
    pa = ProbeAsks(cfg, send, note, is_secret=is_secret)
    n = ended = 0
    for raw in stream:
        line = raw.strip()
        if not line:
            continue
        call = None
        if line.startswith("{"):
            try:
                d = json.loads(line)
            except ValueError:
                continue
            if isinstance(d, dict) and "event" in d:
                ev = d.get("event")
                if ev == "call_started":
                    pa.new_call(d.get("session") or "call-%d" % ended)
                    continue
                if ev == "call_ended":
                    ended += 1
                    pa.new_call("ended-%d" % ended)  # a next call starts clean even if it reuses no session id
                    continue
                if ev != "utterance":
                    continue  # for_me, decision, topic_revisit repeat an utterance's text; alive is a heartbeat
                call = d.get("session") or None
        u = parse(line)
        if not u or not u.get("final", True):
            continue
        n += len(pa.hear(u["text"], u.get("speaker", ""), u.get("clock", ""), call_id=call))
    return n


def main(argv):
    ap = argparse.ArgumentParser(prog="fleet probe hear", description=__doc__.split("\n\n")[0])
    ap.add_argument("--config", help="listener.json with a probe object (default $FLEET_STATE/listener.json)")
    ap.add_argument("--plain", action="store_true", help="print each PROBE-ASK and note on stdout too")
    a = ap.parse_args(argv)
    try:
        raw = read_cfg(a.config)
    except (OSError, ValueError) as e:
        sys.stderr.write("FAIL bad config: %s\n" % e)
        return 1
    L = _load_listen()
    name = os.environ.get("FLEET_NAME") or "WATCH"
    desk = mesh.desk_name()
    aliases = (raw.get("speakerAliases") or {}) if isinstance(raw, dict) else {}

    def send(line):
        mesh.deliver(name, desk, line)
        if a.plain:
            print(line, flush=True)

    def note(s):
        if a.plain:
            print("NOTE " + s, flush=True)

    n = run(sys.stdin, (raw or {}).get("probe") or {}, send, note, L.is_secret,
            lambda line: L.parse_utterance(line, aliases))
    if a.plain:
        print("DONE %d probe asks" % n, flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))

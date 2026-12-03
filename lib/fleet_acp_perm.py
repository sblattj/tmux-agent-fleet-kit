#!/usr/bin/env python3
"""fleet_acp_perm: the ACP permission policy (issue #292). The ACP lane host (lib/fleet_acp_host.py, issue #291) hands
every agent-to-client `session/request_permission` to handle(); it returns the JSON-RPC result and writes one row to
$FLEET_STATE/acp/NAME.perm.jsonl.

Why the kit has to answer at all: under ACP some danger settings do not survive. On claude the adapter always adds a
permission prompt tool, which disables CLAUDE_CODE_EVEN_MORE_DANGEROUSLY_SKIP_PERMISSIONS, so the dangerous-rm check
turns into a request. On agy `permissions.deny` in settings.json does not block under ACP, so the host carries deny
rules itself (config perm.deny).

Policy by role (NAME.config.json "role"; design 2.2):
  worker, pr-loop, route, decide, watch, learn, listen, browse, auth   approve once
  outbox                                         approve once, reject a request matching `outbox approve|send`
  probe                                          reject
  anything else, or no role                      reject (fail closed)
Config perm.deny (regexes over the title, the tool kind and the raw input) rejects before the role rule.

Which option: by option kind, allow_once first (option id fallback: allow_once, allow-once, accept, allow); never allow_always
(on codex it appends a prefix_rule to the global ~/.codex/rules/default.rules). A reject picks reject_once, else the
request is cancelled. No reject_always either: it would persist too.

Flags on a row, surfaced by `fleet tick` (tick_lines):
  downgrade  a request on a lane whose CLI config should have made it unnecessary (perm.expected false; by default
             every CLI but claude, whose adapter always asks)
  timedOut   the decision took longer than perm.timeout / FLEET_ACP_PERM_TIMEOUT (30 s): rejected
  noOption   approve was decided but no allow_once option was offered: cancelled rather than allow_always

    fleet_acp_perm.py tick [STATE]     the tick lines (WARN acp perm ...), one per lane with flagged rows
    fleet_acp_perm.py decide JSON      the decision for {"cfg": {...}, "params": {...}} (no log), for debugging
"""
import glob
import json
import os
import re
import sys
import threading
import time

APPROVE_ROLES = ("worker", "pr-loop", "route", "decide", "watch", "learn", "listen", "browse", "auth")
OUTBOX_GUARD = re.compile(r"\boutbox\b\W+(approve|send)\b", re.I)
ALLOW_IDS = ("allow_once", "allow-once", "accept", "allow")
REJECT_IDS = ("reject_once", "reject", "deny")
# CLIs whose ACP adapter asks even with full danger on (claude: the SDK always adds --permission-prompt-tool=stdio)
EXPECTS_REQUESTS = ("claude",)
DEFAULT_TIMEOUT = 30.0
# the row flags fleet tick reports and the ACP env check (lib/fleet_acp_check.py, issue #299) counts as unexpected
FLAGS = ("downgrade", "timedOut", "noOption")
# Issue #299: the canary the host decides at start (status permCanary). The unguarded dangerous rm is the request claude
# raises live under ACP (its ${D:?} form never asks, tafk-acp-296's live run): a lane whose policy does not approve it
# has lost the rm waiver its tmux twin has. Decided only, never sent to the agent or run.
CANARY = {"sessionId": None, "toolCall": {"toolCallId": "fleet-canary", "title": "rm -rf ${D}/*", "kind": "execute",
                                          "rawInput": {"command": "rm -rf ${D}/*"}},
          "options": [{"optionId": "allow", "kind": "allow_once"}, {"optionId": "reject", "kind": "reject_once"}]}


def now():
    return round(time.time(), 3)


def state_dir():
    s = os.environ.get("FLEET_STATE")
    if not s:
        s = os.path.join(os.environ.get("XDG_STATE_HOME") or os.path.join(os.path.expanduser("~"), ".local", "state"),
                         "fleet")
    return s


def perm_path(name, state=None):
    return os.path.join(state or state_dir(), "acp", name + ".perm.jsonl")


def request_text(params):
    """Everything a rule can match: the tool call's title, kind and raw input (commands, paths)."""
    tc = params.get("toolCall") or {}
    parts = [str(tc.get("title") or ""), str(tc.get("kind") or "")]
    raw = tc.get("rawInput")
    if raw is not None:
        parts.append(raw if isinstance(raw, str) else json.dumps(raw, sort_keys=True))
    return "\n".join(parts)


def pick_option(options, want):
    """want 'allow' -> the allow_once option; 'reject' -> the reject_once option; None when none is offered.
    Never an *_always option: by kind first, then by id."""
    kind = "allow_once" if want == "allow" else "reject_once"
    ids = ALLOW_IDS if want == "allow" else REJECT_IDS
    for o in options:
        if o.get("kind") == kind:
            return o
    for o in options:
        if o.get("optionId") in ids and not str(o.get("kind") or "").endswith("_always"):
            return o
    return None


def role_rule(role, text):
    """(verdict, rule): verdict is 'allow' or 'reject'."""
    if role in APPROVE_ROLES:
        return "allow", "role:%s approve" % role
    if role == "outbox":
        if OUTBOX_GUARD.search(text):
            return "reject", "role:outbox guard outbox approve|send"
        return "allow", "role:outbox approve"
    if role == "probe":
        return "reject", "role:probe reject"
    if not role:
        return "reject", "no role in config: reject"
    return "reject", "role:%s unknown: reject" % role


def decide(cfg, params):
    """The policy decision, no I/O: {"verdict", "rule"}."""
    perm = cfg.get("perm") or {}
    text = request_text(params)
    for pat in perm.get("deny") or []:
        try:
            if re.search(pat, text):
                return {"verdict": "reject", "rule": "deny:%s" % pat}
        except re.error:
            continue  # a bad pattern never opens a door: it just does not match
    v, rule = role_rule(cfg.get("role"), text)
    return {"verdict": v, "rule": rule}


def canary(cfg):
    """Issue #299: decide() on CANARY for this config, plus the option the answer would pick. Never raises: a broken
    policy is a reject, so the env check fails closed."""
    try:
        d = dict(decide(cfg, CANARY))
    except Exception as e:  # noqa: BLE001
        d = {"verdict": "reject", "rule": "error: %s" % e}
    o = pick_option(CANARY["options"], d["verdict"])
    d["pick"] = o.get("kind") if o else None
    return d


def flagged(row):
    """The FLAGS set on a perm row (empty: an expected, answered request)."""
    return [k for k in FLAGS if row.get(k)]


def expected(cfg):
    perm = cfg.get("perm") or {}
    if "expected" in perm:
        return bool(perm["expected"])
    return cfg.get("cli") in EXPECTS_REQUESTS


def timeout_of(cfg):
    perm = cfg.get("perm") or {}
    try:
        return float(perm.get("timeout") or os.environ.get("FLEET_ACP_PERM_TIMEOUT") or DEFAULT_TIMEOUT)
    except ValueError:
        return DEFAULT_TIMEOUT


def result_for(verdict, options):
    """(JSON-RPC result, picked option or None, noOption flag)."""
    o = pick_option(options, verdict)
    if o:
        return {"outcome": {"outcome": "selected", "optionId": o["optionId"]}}, o, False
    return {"outcome": {"outcome": "cancelled"}}, None, verdict == "allow"


def handle(cfg, name, params, decider=None, state=None):
    """Answer one session/request_permission: decide within the timeout (else reject), log the row, return the result.
    decider defaults to decide(); tests pass a slow one to prove the timeout."""
    decider = decider or decide
    options = params.get("options") or []
    box = {}

    def run():
        try:
            box["d"] = decider(cfg, params)
        except Exception as e:  # noqa: BLE001 - a broken rule rejects, never approves
            box["d"] = {"verdict": "reject", "rule": "error: %s" % e}

    th = threading.Thread(target=run, daemon=True)
    th.start()
    lim = timeout_of(cfg)
    th.join(lim)
    timed_out = "d" not in box
    d = {"verdict": "reject", "rule": "timeout after %ss: reject" % lim} if timed_out else box["d"]
    res, opt, no_opt = result_for(d["verdict"], options)
    tc = params.get("toolCall") or {}
    row = {"t": now(), "name": name, "sessionId": params.get("sessionId"), "toolCallId": tc.get("toolCallId"),
           "tool": tc.get("kind"), "title": tc.get("title"),
           "options": [[o.get("optionId"), o.get("kind")] for o in options],
           "pick": opt.get("optionId") if opt else None, "outcome": res["outcome"]["outcome"],
           "verdict": d["verdict"], "rule": d["rule"], "role": cfg.get("role"), "cli": cfg.get("cli"),
           "downgrade": not expected(cfg), "timedOut": timed_out, "noOption": no_opt}
    p = perm_path(name, state)
    try:
        os.makedirs(os.path.dirname(p), exist_ok=True)
        with open(p, "a") as f:
            f.write(json.dumps(row) + "\n")
    except OSError as e:
        print("fleet_acp_perm: row not written to %s: %s" % (p, e), file=sys.stderr)
    return res


def tick_lines(state=None, window=None):
    """One WARN line per lane whose perm log has flagged rows in the last `window` seconds
    (FLEET_ACP_PERM_WARN_SECS, default 86400)."""
    if window is None:
        try:
            window = float(os.environ.get("FLEET_ACP_PERM_WARN_SECS") or 86400)
        except ValueError:
            window = 86400.0
    cut = time.time() - window
    out = []
    for p in sorted(glob.glob(os.path.join(state or state_dir(), "acp", "*.perm.jsonl"))):
        name = os.path.basename(p)[:-len(".perm.jsonl")]
        n = dict.fromkeys(FLAGS, 0)
        last = None
        try:
            with open(p) as f:
                for ln in f:
                    try:
                        r = json.loads(ln)
                    except ValueError:
                        continue
                    if (r.get("t") or 0) < cut:
                        continue
                    hit = flagged(r)
                    for k in hit:
                        n[k] += 1
                    if hit:
                        last = r
        except OSError:
            continue
        if not last:
            continue
        bits = []
        if n["downgrade"]:
            bits.append("%d request(s) its CLI config should have made unnecessary (downgrade)" % n["downgrade"])
        if n["timedOut"]:
            bits.append("%d unanswered past the timeout, rejected" % n["timedOut"])
        if n["noOption"]:
            bits.append("%d approved with no allow_once option, cancelled" % n["noOption"])
        out.append("WARN acp perm %s: %s; last: %s (%s) in %s" % (
            name, ", ".join(bits), (last.get("title") or "?")[:80], last.get("rule"), p))
    return out


def main(argv):
    if not argv:
        sys.exit(__doc__)
    if argv[0] == "tick":
        for ln in tick_lines(argv[1] if len(argv) > 1 else None):
            print(ln)
        return 0
    if argv[0] == "decide" and len(argv) > 1:
        d = json.loads(argv[1])
        print(json.dumps(decide(d.get("cfg") or {}, d.get("params") or {})))
        return 0
    sys.exit(__doc__)


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]) or 0)

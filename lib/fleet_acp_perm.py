#!/usr/bin/env python3
"""fleet_acp_perm: the ACP permission policy (issue #292). The ACP lane host (lib/fleet_acp_host.py, issue #291) hands
every agent-to-client `session/request_permission` to handle(); it returns the JSON-RPC result and writes one row to
$FLEET_STATE/acp/NAME.perm.jsonl.

Why the kit has to answer at all: under ACP some danger settings do not survive. On claude the adapter always adds a
permission prompt tool, which disables CLAUDE_CODE_EVEN_MORE_DANGEROUSLY_SKIP_PERMISSIONS, so the dangerous-rm check
turns into a request. On agy `permissions.deny` in settings.json does not block under ACP, so the host carries deny
rules itself: config perm.agyDeny (issue #320) holds roles/<role>.agy.json's rules, matched on agy's own request shape.

Policy by role (NAME.config.json "role"; design 2.2):
  worker, pr-loop, route, decide, watch, learn, listen, browse, auth, outbox, inbox   approve once, but reject the
                                                 `fleet|tafk outbox` verbs the role may not run (issue #503): `send`
                                                 for decide, `preview|approve|mark-sent` for outbox, all four for others;
                                                 inbox also `stage` and `whosaid drafts send|stage` (#345, Q731)
  probe                                          reject
  anything else, or no role                      reject (fail closed)
Config perm.deny (regexes over the title, the tool kind and the raw input) rejects before the role rule.
Config perm.agyDeny (issue #320, agy's own rule forms from roles/<role>.agy.json) rejects next:
  command(X Y)   an execute request whose command has the words X Y in it anywhere (`cd d && X Y`, `/abs/X  Y`)
  command(*)     every execute request
  TOOL(*)        a request for agy's tool TOOL by name (write_file, edit_file)
A command rule matches only execute requests (kind execute, agy's run_command, or a rawInput.CommandLine), never
file content. A rule form this list does not know rejects every request (fail closed); fleet launch checks the role
file first (`agy-rules`), so such a lane never starts.

Which option: by option kind, allow_once first (option id fallback: allow_once, allow-once, accept, allow); never allow_always
(on codex it appends a prefix_rule to the global ~/.codex/rules/default.rules). A reject picks reject_once, else the
request is cancelled. No reject_always either: it would persist too.

Flags on a row, surfaced by `fleet tick` (tick_lines):
  downgrade  a request on a lane whose CLI config should have made it unnecessary (perm.expected false; by default
             every CLI but claude, whose adapter always asks)
  timedOut   the decision took longer than perm.timeout / FLEET_ACP_PERM_TIMEOUT (30 s): rejected
  noOption   approve was decided but no allow_once option was offered: cancelled rather than allow_always
  unasked    (perm.watchUnasked, set on agy lanes, issue #320) a tool call that ran without a permission request: the
             host policy was not asked, so the deny rules never saw it (a danger flag or toolPermission
             always-proceed came back). The host writes the row from the tool call updates (unasked_row).

    fleet_acp_perm.py tick [STATE]     the tick lines (WARN acp perm ...), one per lane with flagged rows
    fleet_acp_perm.py decide JSON      the decision for {"cfg": {...}, "params": {...}} (no log), for debugging
    fleet_acp_perm.py agy-rules FILE   roles/<role>.agy.json's deny list as JSON; exit 1 naming any rule form the
                                       policy does not know, or a permissions key other than deny
"""
import glob
import json
import os
import re
import sys
import threading
import time
sys.path += {os.path.dirname(os.path.realpath(__file__))}.difference(sys.path)  # this file may be loaded on its own
import fleet_state_guard  # noqa: E402,F401  only the installed kit uses the real records

APPROVE_ROLES = ("worker", "pr-loop", "route", "decide", "watch", "learn", "listen", "browse", "auth", "outbox", "inbox")
OUTBOX_ALL = ("preview", "cards", "approve", "mark-sent", "send")
# denied; any other role: all four. roles/<role>.{guard,kiro,opencode,agy}.json carry the same sets
# (test/test_role_rule_sets_agree.py).
OUTBOX_VERBS = {"decide": ("send",), "outbox": ("preview", "cards", "approve", "mark-sent"), "inbox": OUTBOX_ALL + ("stage",)}
# issue #1135: only ROUTE answers a lane that asks for a tool. An accident guard: fleet tools checks who really calls
TOOLS_ANSWER = r"\b(?:fleet|tafk)\W+tools\W+(?:add|deny)(?![\w-])"
# other commands a role may not run: INBOX never stages or sends a whosaid draft (issue #345)
ROLE_DENY = {"inbox": (r"(?:^|[^\w.-])whosaid\W+drafts\W+(?:send|stage)(?![\w-])",)}
ALLOW_IDS = ("allow_once", "allow-once", "accept", "allow")
REJECT_IDS = ("reject_once", "reject", "deny")
# CLIs whose ACP adapter asks even with full danger on (claude: the SDK always adds --permission-prompt-tool=stdio)
# agy (issue #320): its ACP lane runs with no danger flag on purpose, so every tool call is a request the policy answers
EXPECTS_REQUESTS = ("claude", "agy")
DEFAULT_TIMEOUT = 30.0
# the row flags fleet tick reports and the ACP env check (lib/fleet_acp_check.py, issue #299) counts as unexpected
FLAGS = ("downgrade", "timedOut", "noOption", "unasked")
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


def role_rule(role, command):
    """(verdict, rule): verdict is 'allow' or 'reject'. command is None for a request that runs none, so text in a file
    or a message never matches."""
    if role in APPROVE_ROLES:
        verbs = "|".join(OUTBOX_VERBS.get(role, OUTBOX_ALL))
        if re.search(r"\b(?:fleet|tafk)\W+outbox\W+(?:%s)(?![\w-])" % verbs, command or "", re.I):
            return "reject", "role:%s guard outbox %s" % (role, verbs)
        for pat in ROLE_DENY.get(role, ()) + (() if role == "route" else (TOOLS_ANSWER,)):
            if re.search(pat, command or "", re.I):
                return "reject", "role:%s guard %s" % (role, pat)
        return "allow", "role:%s approve" % role
    if role == "probe":
        return "reject", "role:probe reject"
    if not role:
        return "reject", "no role in config: reject"
    return "reject", "role:%s unknown: reject" % role


AGY_RULE = re.compile(r"^([a-z_]+)\((.*)\)$")
AGY_TOOLS = ("write_file", "edit_file")
# the tool kinds that change something: a call of one of these that ran unasked is an `unasked` row (issue #320)
GUARDED_KINDS = ("execute", "edit", "delete", "move")


def parse_agy_rule(rule):
    """('command', None) for command(*), ('command', [words]) for command(X Y), ('tool', name) for TOOL(*).
    ValueError for any other form: the caller fails closed."""
    m = AGY_RULE.match(str(rule).strip())
    if not m:
        raise ValueError("unknown agy deny rule %r" % rule)
    tool, arg = m.group(1), m.group(2).strip()
    if tool == "command":
        if arg == "*":
            return "command", None
        words = arg.split()
        if not words or any(c in arg for c in "*?()[]"):
            raise ValueError("unknown agy deny rule %r" % rule)
        return "command", words
    if tool in AGY_TOOLS and arg == "*":
        return "tool", tool
    raise ValueError("unknown agy deny rule %r" % rule)


def command_of(params):
    """The command an execute request runs (agy: rawInput.CommandLine, else rawInput.command, else the title of a
    run_command or unnamed execute call), or None for a request that is not a command. agy sends an MCP tool call as
    kind execute too (name call_mcp_tool, title `MCP Tool <tool>`, live 1.5.22): that is not a command."""
    tc = params.get("toolCall") or {}
    raw = tc.get("rawInput") if isinstance(tc.get("rawInput"), dict) else {}
    cmd = raw.get("CommandLine") or raw.get("command")
    if cmd is None and (tc.get("name") == "run_command" or (tc.get("kind") == "execute" and not tc.get("name"))):
        cmd = tc.get("title") or ""
    if cmd is None:
        return None
    return " ".join(str(c) for c in cmd) if isinstance(cmd, list) else str(cmd)


def agy_match(rule, params):
    """True when agy deny rule `rule` covers this request. Raises ValueError on an unknown form."""
    form, arg = parse_agy_rule(rule)
    tc = params.get("toolCall") or {}
    if form == "tool":
        return tc.get("name") == arg
    cmd = command_of(params)
    if cmd is None:
        return False
    if arg is None:
        return True
    # the words in order, each whole: a path, quote or `VAR=x ` may come before the first, any space between them
    pat = r"(?:^|[^\w.-])" + r"\s+".join(re.escape(w) for w in arg) + r"(?![\w.-])"
    return re.search(pat, cmd) is not None


def agy_rules_of(path):
    """roles/<role>.agy.json -> its deny list. ValueError naming every rule form the policy does not know."""
    with open(path) as f:
        d = json.load(f)
    perms = d.get("permissions") or {}
    bad = ["permissions.%s (only deny is carried over ACP)" % k for k in perms if k != "deny"]
    rules = perms.get("deny") or []
    for r in rules:
        try:
            parse_agy_rule(r)
        except ValueError:
            bad.append(str(r))
    if bad:
        raise ValueError("%s: not enforceable over ACP: %s" % (path, ", ".join(bad)))
    return rules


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
    for rule in perm.get("agyDeny") or []:
        try:
            if agy_match(rule, params):
                return {"verdict": "reject", "rule": "agy-deny:%s" % rule}
        except ValueError as e:  # unlike a bad regex, a rule we can't read rejects: it may be the one that matters
            return {"verdict": "reject", "rule": "%s: reject" % e}
    v, rule = role_rule(cfg.get("role"), command_of(params))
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


def add_row(p, row):
    """Append one row, on a line of its own also when a full disk cut the last one short."""
    os.makedirs(os.path.dirname(p), exist_ok=True)
    with open(p, "ab+") as f:
        line = json.dumps(row).encode() + b"\n"
        if f.tell():
            f.seek(-1, os.SEEK_END)
            if f.read(1) != b"\n":
                line = b"\n" + line
        f.write(line)


def row_lost(p, e):
    """Say so on stderr, which for a host is a file on the same disk. Never raises: that would change the answer in
    handle(), and end the host's reader in unasked_row()."""
    try:
        print("fleet_acp_perm: row not written to %s: %s" % (p, e), file=sys.stderr)
    except (OSError, ValueError):
        pass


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
        add_row(p, row)
    except OSError as e:
        row_lost(p, e)
    return res


def unasked_row(cfg, name, sid, tc, state=None):
    """Issue #320: log a guarded tool call that ran with no permission request (flag unasked). Never raises."""
    row = {"t": now(), "name": name, "sessionId": sid, "toolCallId": tc.get("toolCallId"), "tool": tc.get("kind"),
           "title": tc.get("title"), "options": [], "pick": None, "outcome": "ran-unasked", "verdict": None,
           "rule": "unasked: ran without a permission request", "role": cfg.get("role"), "cli": cfg.get("cli"),
           "downgrade": False, "timedOut": False, "noOption": False, "unasked": True}
    p = perm_path(name, state)
    try:
        add_row(p, row)
    except OSError as e:
        row_lost(p, e)
    return row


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
        if n["unasked"]:
            bits.append("%d tool call(s) ran without asking, so the role deny rules never saw them (unasked)" % n["unasked"])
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
    if argv[0] == "agy-rules" and len(argv) > 1:
        try:
            print(json.dumps(agy_rules_of(argv[1])))
        except (OSError, ValueError) as e:
            print("FAIL %s" % e, file=sys.stderr)
            return 1
        return 0
    if argv[0] == "decide" and len(argv) > 1:
        d = json.loads(argv[1])
        print(json.dumps(decide(d.get("cfg") or {}, d.get("params") or {})))
        return 0
    sys.exit(__doc__)


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]) or 0)

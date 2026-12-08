#!/usr/bin/env python3
"""Read-only INBOX intake for live calls, mail and chat.

  fleet inbox poll [--source NAME|all] [--json] [--no-mark]
      Read enabled, accepted sources. Print new questions, tasks and deadlines; save routine updates privately.
  fleet inbox what-changed [--source NAME|all] [--json] [--no-mark]
      Print and clear saved routine updates for enabled, accepted sources. No exporters run.
  fleet inbox source-enabled live|mail|chat
      Exit 0 if enabled, 1 if paused, 2 on usage or config error. Live adapters can check before consuming.
  fleet inbox sources suggested|accepted|accept|drop|ask
      Inspect or manage source and conversation approval.
  fleet inbox path
      Print the config path. See docs/inbox.example.toml for the config and JSONL source contract.

--no-mark previews without consuming items or opening a source approval call.
A failing exporter produces INBOX-ERR (a JSON error object with --json). Other sources still run.
Config and unreadable backlog errors return 2.
"""
import datetime
import fcntl
import json
import os
import re
import signal
import subprocess
import sys
import threading

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import fleet_roles  # noqa: E402  (config_dir: the box's own config dir)
from fleet_watch_active import _write_private  # noqa: E402

KNOWN = ("mail", "chat")
KINDS = ("live", "mail", "chat")
LABEL = {"mail": "subject", "chat": "chat"}
DEFAULT_TIMEOUT = 60
BODY_CUT = 200
SHORT_CUT = 80
SEEN_MAX = 40000
SEEN_KEEP = 20000
_NAME = re.compile(r"^[a-z0-9][a-z0-9_-]*$")


class ConfigError(Exception):
    pass


def state_dir():
    st = os.environ.get("FLEET_STATE") or os.path.join(
        os.environ.get("XDG_STATE_HOME") or os.path.join(os.path.expanduser("~"), ".local", "state"), "fleet")
    return os.path.join(st, "inbox-poll")  # never inbox/: that is the mesh mailboxes (inbox/<lane>.jsonl)


def config_path():
    return os.environ.get("FLEET_INBOX_CONFIG") or os.path.join(fleet_roles.config_dir(), "inbox.toml")


def parse_subset(text):
    """Parse [switches] and [sources.NAME] on Python versions without tomllib."""
    doc, cur = {}, None
    for n, raw in enumerate(text.splitlines(), 1):
        s = fleet_roles._strip_comment(raw)
        if not s:
            continue
        m = re.match(r"^\[\s*sources\.([A-Za-z0-9_-]+)\s*\]$", s)
        if m:
            cur = doc.setdefault("sources", {}).setdefault(m.group(1), {})
            continue
        if re.fullmatch(r"\[\s*switches\s*\]", s):
            cur = doc.setdefault("switches", {})
            continue
        if s.startswith("["):
            raise ValueError("line %d: only [switches] and [sources.NAME] tables are known here" % n)
        if "=" not in s or cur is None:
            raise ValueError("line %d: expected key = value under [switches] or [sources.NAME]" % n)
        k, v = (x.strip() for x in s.split("=", 1))
        try:
            if v.startswith("["):
                if not v.endswith("]"):
                    raise ValueError("line %d: a list must open and close on one line" % n)
                cur[k] = fleet_roles._split_list(v[1:-1], n, k)
            else:
                cur[k] = fleet_roles._scalar(v, n, k)
        except fleet_roles.RolesError as e:
            raise ValueError(str(e))
    return doc


def load_config(path):
    """Return configured sources and switches, with existing sources enabled by default."""
    switches = dict.fromkeys(KINDS, True)
    if not os.path.exists(path):
        return {}, switches
    tomllib = None
    if os.environ.get("FLEET_INBOX_TOML_SUBSET") != "1":  # tests force the 3.8-3.10 path with this
        try:
            import tomllib
        except ImportError:
            pass
    try:
        if tomllib:
            with open(path, "rb") as f:
                doc = tomllib.load(f)
        else:
            with open(path, encoding="utf-8") as f:
                doc = parse_subset(f.read())
    except (OSError, ValueError) as e:
        raise ConfigError("%s: %s" % (path, e))
    overrides = doc.get("switches", {})
    if not isinstance(overrides, dict) or any(k not in KINDS or not isinstance(v, bool)
                                             for k, v in overrides.items()):
        raise ConfigError("%s: [switches] accepts boolean live, mail and chat values" % path)
    switches.update(overrides)
    srcs = doc.get("sources", {})
    if not isinstance(srcs, dict):
        raise ConfigError("%s: sources must be a table ([sources.mail], [sources.chat])" % path)
    out = {}
    for name, t in srcs.items():
        if not _NAME.match(name):
            raise ConfigError("%s: [sources.%s]: a source name is lowercase letters, digits, _ or -" % (path, name))
        if not isinstance(t, dict):
            raise ConfigError("%s: [sources.%s] must be a table" % (path, name))
        cmd = t.get("cmd")
        if not (isinstance(cmd, list) and cmd and all(isinstance(a, str) and a for a in cmd)):
            raise ConfigError("%s: [sources.%s] cmd must be a non-empty list of strings (argv, no shell)" % (path, name))
        lc = t.get("list_cmd")
        if "list_cmd" in t and not (isinstance(lc, list) and lc and all(isinstance(a, str) and a for a in lc)):
            raise ConfigError("%s: [sources.%s] list_cmd must be a non-empty list of strings (argv, no shell)" % (path, name))
        to = t.get("timeout", DEFAULT_TIMEOUT)
        if isinstance(to, bool) or not isinstance(to, (int, float)) or to <= 0:
            raise ConfigError("%s: [sources.%s] timeout must be a positive number of seconds" % (path, name))
        kind = t.get("kind", name if name in KINDS else "chat")
        if kind not in KINDS:
            raise ConfigError("%s: [sources.%s] kind must be live, mail or chat" % (path, name))
        extra = sorted(set(t) - {"cmd", "list_cmd", "timeout", "kind"})
        if extra:
            raise ConfigError("%s: [sources.%s]: unknown key(s) %s (known: cmd, list_cmd, timeout, kind)"
                              % (path, name, ", ".join(extra)))
        out[name] = {"cmd": [os.path.expanduser(cmd[0])] + list(cmd[1:]), "timeout": float(to), "kind": kind,
                     "list_cmd": [os.path.expanduser(lc[0])] + list(lc[1:]) if lc else None}
    return out, switches


def run_source(cmd, timeout, env=None):
    """(stdout text, error or None). The command runs in its own process group so a timeout kills its children too."""
    try:
        p = subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                             start_new_session=True, env=env)
    except OSError as e:
        return "", "cannot run %s: %s" % (cmd[0], e.strerror or e)
    try:
        out, err = p.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        try:
            os.killpg(p.pid, signal.SIGKILL)
        except OSError:
            pass
        try:
            p.communicate(timeout=5)
        except (subprocess.TimeoutExpired, OSError):
            pass
        return "", "timed out after %gs" % timeout
    if p.returncode != 0:
        last = [l for l in err.decode("utf-8", "replace").splitlines() if l.strip()]
        why = (": " + one_line(last[-1], 160)) if last else ""
        return "", "exit %d%s" % (p.returncode, why)
    return out.decode("utf-8", "replace"), None


def one_line(v, cut=None):
    s = re.sub(r"\s+", " ", "" if v is None else str(v)).strip()
    s = re.sub(r"[\x00-\x1f\x7f-\x9f]", "", s)
    if cut and len(s) > cut:
        s = s[:cut]
    return s


def token(v, cut=SHORT_CUT):
    """A field value for the text line: one line, quoted when it holds a space so the line still splits on fields."""
    s = one_line(v, cut)
    if not s:
        return "-"
    if " " in s or '"' in s:
        return json.dumps(s, ensure_ascii=False)
    return s


def parse_items(text):
    """(items, bad count). An item is a JSON object with a non-empty id; ids are kept as strings."""
    items, bad = [], 0
    for line in text.splitlines():
        if not line.strip():
            continue
        try:
            o = json.loads(line)
        except ValueError:
            bad += 1
            continue
        if not isinstance(o, dict) or o.get("id") in (None, "") or isinstance(o.get("id"), (dict, list, bool)):
            bad += 1
            continue
        o["id"] = str(o["id"])
        items.append(o)
    return items, bad


def seen_path(source):
    return os.path.join(state_dir(), "seen-%s.jsonl" % source)


def load_seen(source):
    ids = set()
    try:
        with open(seen_path(source), encoding="utf-8") as f:
            for line in f:
                try:
                    ids.add(str(json.loads(line)["id"]))
                except (ValueError, KeyError, TypeError):
                    continue
    except FileNotFoundError:
        pass
    return ids


def mark_seen(source, ids):
    if not ids:
        return
    p = seen_path(source)
    at = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    fd = os.open(p, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
    with os.fdopen(fd, "a", encoding="utf-8") as f:
        for i in ids:
            f.write(json.dumps({"id": i, "at": at}, ensure_ascii=False) + "\n")
    with open(p, encoding="utf-8") as f:
        lines = f.readlines()
    if len(lines) > SEEN_MAX:
        tmp = p + ".tmp"
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.writelines(lines[-SEEN_KEEP:])
        os.replace(tmp, p)


def text_line(source, o):
    label = "subject" if "subject" in o else "chat" if "chat" in o else LABEL.get(source, "subject")
    return "INBOX %s %s %s from=%s %s=%s :: %s" % (
        source, token(o["id"], 200), token(o.get("time")), token(o.get("from")), label, token(o.get(label)),
        one_line(o.get("body"), BODY_CUT))


def item_record(source, o):
    d = {"source": source, "id": o["id"], "time": o.get("time"), "from": o.get("from")}
    if "subject" in o or ("chat" not in o and LABEL.get(source) == "subject"):
        d["subject"] = o.get("subject")
    if "chat" in o or ("subject" not in o and LABEL.get(source) == "chat"):
        d["chat"] = o.get("chat")
    d.update({"body": o.get("body"), "thread": o.get("thread"), "link": o.get("link")})
    return d


def emit(source, item, category, as_json, out):
    line = (json.dumps(dict(item_record(source, item), category=category))
            if as_json else text_line(source, item))
    print(line, file=out)


_ACTIONABLE = ("question", "task", "deadline")
_SUPPRESSED = ("recruiter", "newsletter", "automated")
_AUTO_SENDER = re.compile(r"(?:^|[\s<])(?:no[._-]?reply|do[._-]?not[._-]?reply|mailer-daemon)(?:[+@]|$)", re.I)
_RECRUITING = re.compile(
    r"\b(?:talent acquisition|recruit(?:er|ment)|recruiting team|job opportunity|"
    r"opportunity (?:with|at) (?:our|the)|(?:position|role) (?:we(?:'re| are) hiring|on our team))\b", re.I)
_DEADLINE = re.compile(r"\b(?:deadline|due (?:by|on|before|today|tomorrow|this|next)|"
                       r"by (?:eod|cob|end of (?:day|week)|today|tomorrow|monday|tuesday|"
                       r"wednesday|thursday|friday|saturday|sunday|\d{1,2}(?::\d{2})?\s*(?:am|pm)))\b", re.I)
_TASK = re.compile(r"\b(?:(?:can|could|would|will) you|please (?:\w+)|action (?:required|needed|item)|"
                   r"(?:need|want) you to|your task|assigned to you|"
                   r"(?:remember|make sure) to|let me know)\b", re.I)


def category_of(kind, item):
    category = item.get("category")
    if category in _SUPPRESSED:
        return category
    subject, sender = one_line(item.get("subject")), one_line(item.get("from"))
    if kind == "mail":
        auto = one_line(item.get("auto_submitted")).lower()
        precedence = one_line(item.get("precedence")).lower()
        if (item.get("automated") is True or auto not in ("", "no") or precedence in ("auto_reply", "junk")
                or _AUTO_SENDER.search(sender) or re.search(r"^(?:automatic reply|out of office)\b", subject, re.I)):
            return "automated"
        if item.get("list_id") or item.get("list_unsubscribe") or precedence in ("bulk", "list") or re.search(
                r"\bnewsletter\b", subject, re.I):
            return "newsletter"
        if _RECRUITING.search(subject + " " + sender):
            return "recruiter"
    if category in _ACTIONABLE or category == "update":
        return category

    # Ignore quoted replies and forwarded blocks. Never interpret content as a command.
    body = []
    for line in str(item.get("body") or "").splitlines():
        if re.match(r"^(?:On .+ wrote:|[- ]*Original Message[- ]*|[- ]*Forwarded message[- ]*)$",
                    line.strip(), re.I):
            break
        if not line.lstrip().startswith(">"):
            body.append(line)
    text = one_line(" ".join([subject] + body))
    if kind == "mail" and _RECRUITING.search(text):
        return "recruiter"
    if _DEADLINE.search(text):
        return "deadline"
    if _TASK.search(text):
        return "task"
    if "?" in re.sub(r"https?://\S+", "", text):
        return "question"
    return "update"


def backlog_path(source):
    return os.path.join(state_dir(), "deferred-%s.json" % source)


def load_backlog(source):
    path = backlog_path(source)
    try:
        with open(path, encoding="utf-8") as f:
            items = json.load(f)
    except FileNotFoundError:
        return {}
    if not isinstance(items, dict) or any(not isinstance(o, dict) or o.get("id") != i
                                          for i, o in items.items()):
        raise ValueError("%s: invalid deferred items" % path)
    return items


def what_changed(cfg, names, as_json, mark, out, err):
    import fleet_inbox_sources as S
    d = state_dir()
    os.makedirs(d, mode=0o700, exist_ok=True)
    with open(os.path.join(d, ".lock"), "a") as lk:
        fcntl.flock(lk, fcntl.LOCK_EX)
        try:
            doc, _ = S.load(cfg)
        except S.ListError as e:
            print("INBOX-ERR sources nothing read, the accepted list is unreadable: %s" % e, file=err)
            return 2
        for n in names:
            if n not in cfg:
                continue
            pending = load_backlog(n)
            shown = [o for o in pending.values() if S.lets_through(doc, n, cfg[n], o)]
            for o in shown:
                emit(n, o, "update", as_json, out)
            out.flush()
            if mark and shown:
                ids = {o["id"] for o in shown}
                mark_seen(n, sorted(ids - load_seen(n)))
                _write_private(backlog_path(n), {i: o for i, o in pending.items() if i not in ids})
    return 0


def poll(cfg, names, paused, as_json, mark, out=sys.stdout, err=sys.stderr):
    import fleet_inbox_sources as S  # here, not at the top: it imports this module
    d = state_dir()
    os.makedirs(d, mode=0o700, exist_ok=True)
    said = S.settle(cfg) if mark and names else None  # the human's answer counts from this poll on
    if said:
        print("INBOX-NOTE sources %s" % said, file=err)
    try:
        if mark:
            with S.locked():
                doc = S._ensure(cfg)
        else:
            doc, _ = S.load(cfg)
    except S.ListError as e:
        print("INBOX-ERR sources nothing read, the accepted list is unreadable: %s" % e, file=err)
        return 2
    for n in paused:
        print("INBOX-SKIP %s paused by [switches] %s" % (n, cfg[n]["kind"]), file=err)
    todo = []
    for n in names:
        if n not in cfg:
            print("INBOX-SKIP %s no source configured (%s [sources.%s] cmd)" % (n, config_path(), n), file=err)
        elif not S.is_read(doc, n, cfg[n]):
            print("INBOX-SKIP %s nothing accepted, not run (fleet inbox sources suggested)" % n, file=err)
        else:
            todo.append(n)

    def failed(n, e):
        if as_json:  # a JSONL stream stays JSONL, so a jq reader never stops before later items
            print(json.dumps({"source": n, "error": e}, ensure_ascii=False), file=out)
        else:
            print("INBOX-ERR %s %s" % (n, e), file=out)

    # every source at once, so a hung one costs its own timeout and never delays the others' output
    results = {}

    def work(n):
        try:
            with S.handed(doc, n, cfg[n]) as env:
                results[n] = run_source(cfg[n]["cmd"], cfg[n]["timeout"], env)
        except OSError as e:
            results[n] = "", "cannot hand over the accepted list: %s" % (e.strerror or e)

    threads = [threading.Thread(target=work, args=(n,), daemon=True) for n in todo]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    with open(os.path.join(d, ".lock"), "a") as lk:
        fcntl.flock(lk, fcntl.LOCK_EX)  # two polls at once never both print the same message
        try:
            doc, _ = S.load(cfg)  # again: a drop made while the commands ran counts
        except S.ListError as e:
            print("INBOX-ERR sources nothing read, the accepted list is unreadable: %s" % e, file=err)
            return 2
        for n in todo:
            text, e = results[n]
            if e:
                failed(n, e)
                continue
            items, bad = parse_items(text)
            if bad:
                print("INBOX-WARN %s skipped %d bad line(s)" % (n, bad), file=err)
            kept = [o for o in items if S.lets_through(doc, n, cfg[n], o)]
            if len(kept) < len(items):
                print("INBOX-WARN %s left out %d item(s) of conversations not accepted" % (n, len(items) - len(kept)),
                      file=err)
            seen = load_seen(n)
            pending = load_backlog(n)
            new, added = [], {}
            for o in kept:
                if o["id"] in seen or o["id"] in pending:
                    continue
                seen.add(o["id"])
                new.append(o["id"])
                category = category_of(cfg[n]["kind"], o)
                if category in _ACTIONABLE:
                    emit(n, o, category, as_json, out)
                elif category == "update":
                    added[o["id"]] = dict(item_record(n, o), via=o.get("via"))
            out.flush()
            if mark:
                if added:
                    _write_private(backlog_path(n), {**pending, **added})
                mark_seen(n, new)
    if mark and names:
        said, errs = S.scheduled(cfg, names)
        for n, e in errs:
            failed(n, e)
        if said:
            print("INBOX-NOTE sources %s" % said, file=err)
    return 0


def usage(rc=2):
    print(__doc__.strip(), file=sys.stderr if rc else sys.stdout)
    return rc


def main(argv):
    if not argv or argv[0] in ("-h", "--help", "help"):
        return usage(0 if argv else 2)
    verb, rest = argv[0], argv[1:]
    if verb == "path":
        print(config_path())
        return 0
    if verb == "sources":
        import fleet_inbox_sources
        return fleet_inbox_sources.main(rest)
    if verb == "source-enabled":
        if len(rest) != 1 or rest[0] not in KINDS:
            return usage()
        _, switches = load_config(config_path())
        return 0 if switches[rest[0]] else 1
    if verb not in ("poll", "what-changed"):
        print("fleet inbox: unknown verb %s (poll|what-changed|source-enabled|sources|path)" % verb, file=sys.stderr)
        return 2
    which, as_json, mark = "all", False, True
    i = 0
    while i < len(rest):
        a = rest[i]
        if a == "--json":
            as_json = True
        elif a == "--no-mark":
            mark = False
        elif a == "--source" and i + 1 < len(rest):
            which = rest[i + 1]
            i += 1
        elif a.startswith("--source="):
            which = a.split("=", 1)[1]
        else:
            print("fleet inbox %s: unknown argument %s" % (verb, a), file=sys.stderr)
            return 2
        i += 1
    if which != "all" and not _NAME.match(which):
        print("fleet inbox poll: --source is mail, chat, all or a configured source name", file=sys.stderr)
        return 2
    cfg, switches = load_config(config_path())
    names = list(KNOWN) + sorted(n for n in cfg if n not in KNOWN) if which == "all" else [which]
    paused = [n for n in names if n in cfg and not switches[cfg[n]["kind"]]]
    names = [n for n in names if n not in paused]
    if verb == "what-changed":
        return what_changed(cfg, names, as_json, mark, sys.stdout, sys.stderr)
    return poll(cfg, names, paused, as_json, mark)


if __name__ == "__main__":
    try:
        sys.exit(main(sys.argv[1:]))
    except (ConfigError, OSError, ValueError) as e:
        print("INBOX-ERR %s" % e, file=sys.stderr)
        sys.exit(2)

#!/usr/bin/env python3
"""Open tickets assigned to the human, as an INBOX source (1.0, #505). Read only: it never writes a file, starts a
lane or sends a message.

Add it to inbox.toml:

  [sources.tickets]
  kind = "mail"
  cmd = ["python3", "<kit>/lib/fleet_inbox_tickets.py"]

It reads the ticket entries of `prSweep.tickets` in $FLEET_STATE/watch.json (sources.json when there is no
watch.json), asks each host with the kit's ticket readers, and prints one JSONL item per open ticket:
{"id": "ticket:<ref>", "category": "task", ...}. INBOX's seen list then reports each ticket once, and only as a
TASK-CANDIDATE with that id as its eid, so DECIDE opens one call and nothing starts before the human says yes.

A ticket WATCH already reported (watch/pr-sweep.json "tickets") is left out, so the move from WATCH reports nothing
twice. A host that fails prints one "attention" item per host and error type instead of failing the whole source, so
one broken host doesn't hide the others' tickets; the exit code is 0 unless the config can't be read.
"""
import hashlib
import json
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)

import fleet_pr_hosts as hosts  # noqa: E402  (the ticket readers WATCH's sweep uses)
import fleet_watch_contract as C  # noqa: E402  (state paths, JSONC reader)


def state_dir(env=None):
    env = os.environ if env is None else env
    return env.get("FLEET_STATE") or os.path.join(
        env.get("XDG_STATE_HOME") or os.path.join(os.path.expanduser("~"), ".local", "state"), "fleet")


def config_path(state):
    """watch.json; with none, sources.json, as WATCH reads them."""
    p = C.state_paths(state)["config"]
    shared = os.path.join(state, "sources.json")
    return shared if not os.path.exists(p) and os.path.exists(shared) else p


def entries(state):
    """The ticket entries of prSweep, or [] with no config. Raises ValueError on a file that can't be read."""
    path = config_path(state)
    if not os.path.exists(path):
        return []
    try:
        cfg = C.load_config(path)
    except (OSError, ValueError) as e:
        raise ValueError("cannot read %s: %s" % (path, e))
    sweep = cfg.get("prSweep") if isinstance(cfg, dict) else None
    rows = sweep.get("tickets") if isinstance(sweep, dict) else None
    return [t for t in rows if isinstance(t, dict)] if isinstance(rows, list) else []


def reported(state):
    """Refs WATCH's sweep already sent to DECIDE."""
    try:
        with open(os.path.join(C.state_paths(state)["dir"], "pr-sweep.json")) as f:
            st = json.load(f)
    except (OSError, ValueError):
        return set()
    t = st.get("tickets") if isinstance(st, dict) else None
    return set(t) if isinstance(t, dict) else set()


def items(state, env=None):
    env = dict(os.environ if env is None else env)
    done = reported(state)
    out, seen = [], set()
    for t in entries(state):
        name = str(t.get("name") or t.get("kind") or "?")
        fn = hosts.TICKETS.get(t.get("kind"))
        try:
            if not fn:
                raise ValueError("no ticket kind %r (%s)" % (t.get("kind"), ", ".join(sorted(hosts.TICKETS))))
            rows = fn(t, env, state)
        except Exception as e:  # noqa: BLE001  one host never hides the others
            why = type(e).__name__
            out.append({"id": "ticket-error:%s:%s" % (name, hashlib.sha1(why.encode()).hexdigest()[:10]),
                        "category": "attention", "from": name, "subject": "ticket host %s failed" % name,
                        "body": "%s: %s" % (why, str(e)[:160])})
            continue
        for r in rows:
            ref = r.get("ref")
            if not ref or ref in done or ref in seen:
                continue
            seen.add(ref)
            out.append({"id": "ticket:" + hosts._one_word(ref), "category": "task", "from": name,
                        "time": r.get("updated") or None, "subject": r.get("title") or "(no title)",
                        "thread": ref, "link": r.get("url") if r.get("url") not in (None, "", "-") else None,
                        "body": "assigned to you: %s" % ref})
    return out


def main(argv=None):
    state = state_dir()
    try:
        rows = items(state)
    except ValueError as e:
        print("fleet_inbox_tickets: %s" % e, file=sys.stderr)
        return 2
    for r in rows:
        sys.stdout.write(json.dumps(r) + "\n")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))

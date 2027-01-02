"""Kiro auto-compaction at the fleet's token threshold (issue #571, the Kiro part of Q844).

Kiro compacts by a percent of the model's context window, not by tokens: `compaction.autoCompactionThreshold`
in ${KIRO_HOME}/settings/cli.json, 0..80 (default 80; the v3 engine's ACP initialize advertises
{"min":0,"max":80,"default":80}). The fleet's setting is tokens: roles.toml `[compact] threshold` (default 175000, capped at 200000
whatever roles.toml says, lib/fleet_roles.py COMPACT_CAP) with a per-CLI override `[compact.kiro] threshold`.
So at launch this turns tokens into a percent of the lane model's window (`kiro-cli chat --list-models --format
json`, field context_window_tokens) and writes it into the lane's own KIRO_HOME. It never writes the human's ~/.kiro.
  - Unknown window (the list fails or lacks the model): assume FALLBACK_WINDOW (1000000), write that percent and
    warn. A smaller real window then compacts earlier than the threshold, never later; the lane never keeps kiro's 80%.
  - The user's own percent: a numeric compaction.autoCompactionThreshold already in the lane's cli.json (a tmux
    overlay copies the human's cli.json in on every launch; an ACP lane home is seeded from it once) is kept when it
    is LOWER than the kit's percent, so a setting only ever lowers the threshold. A percent this module wrote itself
    (recorded in .fleet-compact-percent beside settings/) is not the user's and is replaced.

  fleet_kiro_compact.py apply --home H --bin B [--model M] [--desk-limit N] [--desk-record FILE]
      write the percent into H/settings/cli.json; prints `kiro compact: threshold=T window=W model=M percent=P file=F`
      --desk-limit (issue #1230, lib/fleet_compact_desk.py): a standing desk's own limit in place of the threshold, when it
      is at most 80% of the window; else the threshold, and a line says so. FILE then notes what the lane really got.
  fleet_kiro_compact.py overlay --lane-home LH --source SRC --role ROLE
      build a tmux lane's overlay home: SRC with its own settings/ and hooks/ (SRC's hook files plus ROLE's role
      guard, issue #436). Every other entry of SRC (agents, steering,
      sessions, ...) is a symlink, and settings/ holds copies of SRC's settings files made on every launch. So the
      lane runs with the human's agents, MCP servers and steering as before, a reopen, a move or a desk that
      already ran in SRC keeps its sessions, and only the lane's cli.json differs. Prints the lane home.
  fleet_kiro_compact.py source H
      the real home behind H (an overlay names its source in .fleet-kiro-source).

Env: FLEET_KIRO_LIST_TIMEOUT (20 s).
"""
import json
import os
import shutil
import subprocess
import sys
sys.path += {os.path.dirname(os.path.realpath(__file__))}.difference(sys.path)  # this file may be loaded on its own
import fleet_state_guard  # noqa: E402,F401  only the installed kit uses the real records

import fleet_compact_desk
import fleet_role_guard

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DEFAULT_THRESHOLD = 175000  # lib/fleet_roles.py KIT_COMPACT_THRESHOLD
# the largest kiro model window the kit knows; used when the real one cannot be read
FALLBACK_WINDOW = 1000000
WROTE = ".fleet-compact-percent"  # beside settings/: the percent apply last wrote, so a later run can tell it from the user's
KIRO_MAX_PERCENT = 80  # acp-server.js: z9e=80, the schema's max and the default
KEY = "compaction.autoCompactionThreshold"
# kiro's session state (sessions are home-scoped: `--resume-id` from another home says "Session not found")
STATE_DIRS = ("sessions", "session-index", "session-leases", "session-relationships", "workspace-roots")


def warn(msg):
    print(f"warn: kiro compact: {msg}", file=sys.stderr)


def threshold(cli="kiro"):
    """(tokens, source) from the one reader, `fleet roles get compact threshold --cli kiro` (lib/fleet_roles.py):
    [compact.kiro] over [compact] over 175000, capped at 200000. A roles.toml the roles check rejects is ignored kit-wide; the
    reader's warning goes through to the launch log and the default applies."""
    try:
        r = subprocess.run([os.path.join(ROOT, "bin", "fleet"), "roles", "get", "compact", "threshold", "--cli", cli],
                           capture_output=True, text=True, timeout=20)
    except (OSError, subprocess.TimeoutExpired) as e:
        warn(f"the roles reader did not answer ({e}); using {DEFAULT_THRESHOLD}")
        return DEFAULT_THRESHOLD, "default"
    if r.stderr:
        sys.stderr.write(r.stderr)
    out = r.stdout.strip()
    if r.returncode == 0 and out.isdigit() and int(out) > 0:
        return int(out), "fleet roles get"
    return DEFAULT_THRESHOLD, "default"


def percent(tokens, window):
    """floor(tokens*100/window) clamped to 1..80 (kiro's own range). (percent, note)"""
    p = tokens * 100 // window
    if p > KIRO_MAX_PERCENT:
        return KIRO_MAX_PERCENT, f"capped at kiro's max {KIRO_MAX_PERCENT}% ({tokens} is {p}% of {window})"
    if p < 1:
        return 1, f"raised to 1% ({tokens} is under 1% of {window})"
    return p, ""


def read_json(path):
    try:
        with open(path) as f:
            v = json.load(f)
        return v if isinstance(v, dict) else {}
    except (OSError, ValueError):
        return {}


def write_json(path, obj):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = f"{path}.tmp.{os.getpid()}"
    with open(tmp, "w") as f:
        json.dump(obj, f, indent=2)
        f.write("\n")
    os.replace(tmp, path)


def window(kbin, home, model):
    """(model, context_window_tokens) for the lane's model from the CLI's own model list, run under the lane home."""
    env = dict(os.environ, KIRO_HOME=home)
    env.pop("KIRO_API_KEY", None)
    r = subprocess.run([kbin, "chat", "--list-models", "--format", "json"], capture_output=True, text=True, env=env,
                       timeout=float(os.environ.get("FLEET_KIRO_LIST_TIMEOUT", "20")))
    if r.returncode != 0:
        raise RuntimeError(f"`{kbin} chat --list-models` exited {r.returncode}: {(r.stderr or r.stdout).strip()[:200]}")
    d = json.loads(r.stdout)
    models = {m.get("model_id"): m for m in d.get("models") or [] if isinstance(m, dict)}
    name = model or read_json(os.path.join(home, "settings", "cli.json")).get("chat.defaultModel") \
        or d.get("default_model")
    m = models.get(name)
    if not m or not isinstance(m.get("context_window_tokens"), int) or m["context_window_tokens"] <= 0:
        raise RuntimeError(f"model {name!r} has no context_window_tokens in `--list-models` "
                           f"(known: {', '.join(sorted(k for k in models if k))})")
    return name, m["context_window_tokens"]


def apply(home, kbin, model="", desk=None, record=None):
    cfg = os.path.join(home, "settings", "cli.json")
    wsrc = ""
    try:
        name, win = window(kbin, home, model)
    except (OSError, ValueError, RuntimeError, subprocess.TimeoutExpired) as e:
        name, win, wsrc = model or "unknown", FALLBACK_WINDOW, " (assumed)"
        warn(f"window unknown ({e}); the percent assumes a {FALLBACK_WINDOW} window, so a smaller window compacts earlier")
    why = None
    if desk and desk * 100 > win * KIRO_MAX_PERCENT:
        why = f"kiro compacts {name} at {win * KIRO_MAX_PERCENT // 100} at the latest, {KIRO_MAX_PERCENT}% of its window of {win}"
        fleet_compact_desk.warn(fleet_compact_desk.fallback_line(desk, why))
        desk = None
    elif desk and wsrc:
        why = f"the window of {name} is not known, {win} is assumed; a smaller one compacts earlier"
    tokens, src = (desk, "the desk's own limit") if desk else threshold()
    p, note = percent(tokens, win)
    if note:
        warn(note)
    obj = read_json(cfg)
    kit, psrc = p, ""
    cur = obj.get(KEY)
    wrote = _read_text(os.path.join(home, WROTE))
    if isinstance(cur, (int, float)) and not isinstance(cur, bool) and str(cur) != wrote and cur < p:
        p, psrc = cur, f" (user percent kept, kit would be {kit})"
    obj[KEY] = p
    if obj.get("chat.disableAutoCompaction"):
        warn("chat.disableAutoCompaction was on in the lane settings; turned off for this lane")
    obj["chat.disableAutoCompaction"] = False
    try:
        write_json(cfg, obj)
        with open(os.path.join(home, WROTE), "w") as f:
            f.write(str(p) if not psrc else "")
    except OSError as e:
        warn(f"NOT APPLIED, the lane keeps kiro's default {KIRO_MAX_PERCENT}%: {e}")
        if record:
            fleet_compact_desk.used(record, win * KIRO_MAX_PERCENT // 100, "its kiro settings could not be written")
        return 1
    if record:
        real = int(win * p // 100)
        if why is None and p == kit and real != desk:
            why = "kiro takes whole percents of the window"
        fleet_compact_desk.used(record, real, why)
    print(f"kiro compact: threshold={tokens} ({src}) window={win}{wsrc} model={name} percent={p}{psrc} file={cfg}")
    return 0


def _read_text(path):
    try:
        with open(path) as f:
            return f.read().strip()
    except OSError:
        return ""


MARKER = ".fleet-kiro-source"


def real_source(home):
    """The home an overlay was built over. A launch from inside a kiro lane's pane inherits the overlay as KIRO_HOME
    (a desk restarting itself, a kiro ROUTE launching a worker): follow the overlay's marker back to the real home,
    so an overlay is never built over another overlay or over itself."""
    home = os.path.abspath(home)
    for _ in range(8):
        try:
            with open(os.path.join(home, MARKER)) as f:
                nxt = f.read().strip()
        except OSError:
            return home
        if not nxt or os.path.abspath(nxt) == home:
            return home
        home = os.path.abspath(nxt)
    return home


def overlay(lh, source, role=""):
    """A tmux lane's KIRO_HOME that IS the source home except for its settings and hooks (_hooks): every top-level entry of the source
    (agents, steering, sessions and the rest of kiro's state) is a symlink into it, and settings/ holds copies of the
    source's settings files, re-seeded on every launch, so `apply` can set this lane's compaction percent without
    touching the source. The lane sees the human's own agents, MCP servers, steering and permissions, as it did
    when it ran in the source home. The marker records the source (real_source)."""
    lh, source = os.path.abspath(lh), real_source(source)
    if lh == source:
        raise SystemExit(f"FAIL kiro overlay: the lane home is the source home ({lh})")
    for d in STATE_DIRS:  # kiro makes these on first use; made in the source first, so the lane's land there
        os.makedirs(os.path.join(source, d), exist_ok=True)
    sset, lset = os.path.join(source, "settings"), os.path.join(lh, "settings")
    if os.path.islink(lset):
        os.unlink(lset)
    os.makedirs(lset, exist_ok=True)
    try:  # the copy below is the human's own cli.json again, so no percent in it is the kit's
        os.unlink(os.path.join(lh, WROTE))
    except OSError:
        pass
    names = set(os.listdir(sset)) if os.path.isdir(sset) else set()
    for n in names:
        sp, lp = os.path.join(sset, n), os.path.join(lset, n)
        if os.path.isfile(sp):
            if os.path.islink(lp):
                os.unlink(lp)
            shutil.copy2(sp, lp)
        else:
            _link(sp, lp)
    for n in os.listdir(lset):  # a settings file the source dropped since the last launch goes too
        if n not in names:
            lp = os.path.join(lset, n)
            if os.path.isdir(lp) and not os.path.islink(lp):
                shutil.rmtree(lp)
            else:
                os.unlink(lp)
    _hooks(source, lh, role)
    for n in os.listdir(source):
        if n in ("settings", "hooks", MARKER):
            continue
        _link(os.path.join(source, n), os.path.join(lh, n))
    with open(os.path.join(lh, MARKER), "w") as f:
        f.write(source + "\n")
    print(lh)
    return 0


def _hooks(source, lh, role):
    """The lane's own hooks/: copies of the source's hook files, links to its subfolders (scripts a hook calls), plus the
    role guard (issue #436). Never a link to the source's hooks/: the guard would land in the human's home. Made again on
    every launch. A hook that can't be copied is named in a warning, and the lane still starts."""
    src, dst = os.path.join(source, "hooks"), os.path.join(lh, "hooks")
    if os.path.islink(dst):
        os.unlink(dst)
    os.makedirs(dst, exist_ok=True)
    for n in os.listdir(dst):  # out first: a copy keeps the source's mode, so a read-only one can't be written again
        p = os.path.join(dst, n)
        if n != fleet_role_guard.KIRO_HOME_FILE and (os.path.islink(p) or os.path.isfile(p)):
            os.unlink(p)
    try:
        names = os.listdir(src) if os.path.isdir(src) else []
    except OSError as e:
        warn(f"can't read your Kiro hooks, so this lane runs without them: {e}")
        names = []
    for n in names:
        sp, dp = os.path.join(src, n), os.path.join(dst, n)
        if n == fleet_role_guard.KIRO_HOME_FILE:  # the kit's own name
            continue
        if not os.path.isfile(sp):
            _link(sp, dp)
            continue
        try:
            shutil.copy2(sp, dp)
        except OSError as e:
            warn(f"can't copy your Kiro hook {n}, so this lane runs without it: {e}")
    fleet_role_guard.kiro_home(role, lh)


def _link(target, link):
    """link -> target; a wrong link is re-pointed, a real file or dir the lane made itself is kept."""
    if os.path.islink(link):
        if os.readlink(link) == target:
            return
        os.unlink(link)
    elif os.path.exists(link):
        warn(f"{link} is not a link to {target}; kept")
        return
    os.symlink(target, link)


def main(argv):
    import argparse
    ap = argparse.ArgumentParser(prog="fleet_kiro_compact.py")
    sub = ap.add_subparsers(dest="cmd", required=True)
    a = sub.add_parser("apply")
    a.add_argument("--home", required=True)
    a.add_argument("--bin", default=os.environ.get("FLEET_KIRO_BIN") or "kiro-cli")
    a.add_argument("--model", default="")
    a.add_argument("--desk-limit", type=lambda v: int(v) if v else None)
    a.add_argument("--desk-record")
    o = sub.add_parser("overlay")
    o.add_argument("--lane-home", required=True)
    o.add_argument("--source", required=True)
    o.add_argument("--role", default="")
    r = sub.add_parser("source")
    r.add_argument("home")
    t = sub.add_parser("threshold")
    t.add_argument("--cli", default="kiro")
    args = ap.parse_args(argv)
    if args.cmd == "apply":
        return apply(args.home, args.bin, args.model, args.desk_limit, args.desk_record)
    if args.cmd == "overlay":
        return overlay(args.lane_home, args.source, args.role)
    if args.cmd == "source":
        print(real_source(args.home))
        return 0
    tokens, src = threshold(args.cli)
    print(f"{tokens}\t{src}")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))

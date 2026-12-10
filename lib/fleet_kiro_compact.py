"""Kiro auto-compaction at the fleet's token threshold (issue #571, the Kiro part of Q844).

Kiro compacts by a percent of the model's context window, not by tokens: `compaction.autoCompactionThreshold`
in ${KIRO_HOME}/settings/cli.json, 0..80 (default 80; the v3 engine's ACP initialize advertises
{"min":0,"max":80,"default":80}). The fleet's setting is tokens: roles.toml `[compact] threshold` (default 200000)
with a per-CLI override `[compact.kiro] threshold`. So at launch this turns tokens into a percent of the lane
model's window (`kiro-cli chat --list-models --format json`, field context_window_tokens) and writes it into the
lane's own KIRO_HOME. It never writes the human's ~/.kiro.

  fleet_kiro_compact.py apply --home H --bin B [--model M]
      write the percent into H/settings/cli.json; prints `kiro compact: threshold=T window=W model=M percent=P file=F`
  fleet_kiro_compact.py overlay --lane-home LH --source SRC
      build a tmux lane's overlay home: SRC with its own settings/. Every other entry of SRC (agents, steering,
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

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DEFAULT_THRESHOLD = 200000
KIRO_MAX_PERCENT = 80  # acp-server.js: z9e=80, the schema's max and the default
KEY = "compaction.autoCompactionThreshold"
# kiro's session state (sessions are home-scoped: `--resume-id` from another home says "Session not found")
STATE_DIRS = ("sessions", "session-index", "session-leases", "session-relationships", "workspace-roots")


def warn(msg):
    print(f"warn: kiro compact: {msg}", file=sys.stderr)


MIN_THRESHOLD = 10000  # the core reader's floor (lib/fleet_roles.py on the #571 core branch)


def _int(v):
    """Digits only, at least MIN_THRESHOLD: the same values the core reader accepts (it refuses 150_000 and 9)."""
    if not v.isdigit() or int(v) < MIN_THRESHOLD:
        raise ValueError(f"threshold must be a whole number of tokens, at least {MIN_THRESHOLD}, got {v!r}")
    return int(v)


def parse_compact(text):
    """{'': base, 'kiro': ...} thresholds from roles.toml's [compact] and [compact.<cli>] tables only."""
    out, table = {}, None
    for raw in text.splitlines():
        line = raw.split("#", 1)[0].strip()
        if not line:
            continue
        if line.startswith("["):
            name = line.strip("[]").strip().strip('"')
            table = "" if name == "compact" else name[len("compact."):] if name.startswith("compact.") else None
            continue
        if table is None or "=" not in line:
            continue
        k, v = (s.strip() for s in line.split("=", 1))
        if k == "threshold":
            out[table] = _int(v)
    return out


def roles_file():
    if os.environ.get("FLEET_ROLES_FILE"):
        return os.environ["FLEET_ROLES_FILE"]
    base = os.environ.get("FLEET_CONFIG_DIR") or os.path.join(
        os.environ.get("XDG_CONFIG_HOME") or os.path.expanduser("~/.config"), "fleet")
    return os.path.join(base, "roles.toml")


def threshold(cli="kiro"):
    """(tokens, source). The core reader `fleet roles get compact threshold --cli kiro` first; until it is on this
    box, the same rule read here: [compact.kiro] over [compact] over 200000."""
    try:
        r = subprocess.run([os.path.join(ROOT, "bin", "fleet"), "roles", "get", "compact", "threshold", "--cli", cli],
                           capture_output=True, text=True, timeout=20)
        if r.returncode == 0 and r.stdout.strip().isdigit():
            return int(r.stdout.strip()), "fleet roles get"
    except (OSError, subprocess.TimeoutExpired):
        pass
    path = roles_file()
    try:
        with open(path) as f:
            t = parse_compact(f.read())
    except FileNotFoundError:
        return DEFAULT_THRESHOLD, "default"
    except ValueError as e:
        warn(f"{path}: {e}; using {DEFAULT_THRESHOLD}")
        return DEFAULT_THRESHOLD, "default"
    if cli in t:
        return t[cli], f"{path} [compact.{cli}]"
    if "" in t:
        return t[""], f"{path} [compact]"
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


def apply(home, kbin, model=""):
    tokens, src = threshold()
    cfg = os.path.join(home, "settings", "cli.json")
    try:
        name, win = window(kbin, home, model)
    except (OSError, ValueError, RuntimeError, subprocess.TimeoutExpired) as e:
        warn(f"NOT APPLIED, the lane keeps kiro's default {KIRO_MAX_PERCENT}%: {e}")
        return 1
    p, note = percent(tokens, win)
    if note:
        warn(note)
    obj = read_json(cfg)
    obj[KEY] = p
    if obj.get("chat.disableAutoCompaction"):
        warn("chat.disableAutoCompaction was on in the lane settings; turned off for this lane")
    obj["chat.disableAutoCompaction"] = False
    write_json(cfg, obj)
    print(f"kiro compact: threshold={tokens} ({src}) window={win} model={name} percent={p} file={cfg}")
    return 0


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
    """A tmux lane's KIRO_HOME that IS the source home except for its settings: every top-level entry of the source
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
    for n in os.listdir(source):
        if n in ("settings", MARKER):
            continue
        _link(os.path.join(source, n), os.path.join(lh, n))
    with open(os.path.join(lh, MARKER), "w") as f:
        f.write(source + "\n")
    print(lh)
    return 0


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
        return apply(args.home, args.bin, args.model)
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

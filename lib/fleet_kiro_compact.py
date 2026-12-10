"""Kiro auto-compaction at the fleet's token threshold (issue #571, the Kiro part of Q844).

Kiro compacts by a percent of the model's context window, not by tokens: `compaction.autoCompactionThreshold`
in ${KIRO_HOME}/settings/cli.json, 0..80 (default 80; the v3 engine's ACP initialize advertises
{"min":0,"max":80,"default":80}). The fleet's setting is tokens: roles.toml `[compact] threshold` (default 200000)
with a per-CLI override `[compact.kiro] threshold`. So at launch this turns tokens into a percent of the lane
model's window (`kiro-cli chat --list-models --format json`, field context_window_tokens) and writes it into the
lane's own KIRO_HOME. It never writes the human's ~/.kiro.

  fleet_kiro_compact.py apply --home H --bin B [--model M]
      write the percent into H/settings/cli.json; prints `kiro compact: threshold=T window=W model=M percent=P file=F`
  fleet_kiro_compact.py overlay --lane-home LH --source SRC --role R
      build a tmux lane's overlay home: settings/ seeded from SRC on every launch, the fleet agents and MCP
      (install/kiro-lane-home.sh), and SRC's session, power and extension dirs linked in, so a reopen, a move or a
      desk that already ran in SRC keeps its sessions. Prints the lane home.

Env: FLEET_KIRO_LIST_TIMEOUT (20 s).
"""
import json
import os
import subprocess
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DEFAULT_THRESHOLD = 200000
KIRO_MAX_PERCENT = 80  # acp-server.js: z9e=80, the schema's max and the default
KEY = "compaction.autoCompactionThreshold"
# Dirs a kiro home keeps state in that a lane must share with its source home (sessions are home-scoped:
# `--resume-id` from another home says "Session not found").
SHARED = ("sessions", "session-index", "session-leases", "session-relationships", "workspace-roots",
          "powers", "extensions")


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


def overlay(lh, source, role):
    lh, source = os.path.abspath(lh), real_source(source)
    if lh == source:
        raise SystemExit(f"FAIL kiro overlay: the lane home is the source home ({lh})")
    os.makedirs(os.path.join(lh, "settings"), exist_ok=True)
    # settings follow the source on every launch (the human's MCP servers, model, trust); the lane's own keys go on top
    for f in ("cli.json", "mcp.json"):
        s = read_json(os.path.join(source, "settings", f))
        write_json(os.path.join(lh, "settings", f), s)
    r = subprocess.run(["bash", os.path.join(ROOT, "install", "kiro-lane-home.sh"), lh, role, source],
                       capture_output=True, text=True)
    if r.returncode != 0:
        raise SystemExit(f"FAIL kiro lane home: {(r.stderr + r.stdout).strip()}")
    for d in SHARED:
        target, link = os.path.join(source, d), os.path.join(lh, d)
        if not os.path.isdir(target):
            continue
        if os.path.islink(link):
            if os.readlink(link) == target:
                continue
            os.unlink(link)
        elif os.path.exists(link):
            continue  # made before the source had it (kiro creates these on first use): the lane's sessions stay put
        os.symlink(target, link)
    with open(os.path.join(lh, MARKER), "w") as f:
        f.write(source + "\n")
    print(lh)
    return 0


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
    o.add_argument("--role", required=True)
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

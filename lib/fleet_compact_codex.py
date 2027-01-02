#!/usr/bin/env python3
"""Codex compaction threshold for kit-launched lanes and desks (Q844, codex part; issue #700).

  fleet_compact_codex.py threshold [--codex-home H] [--profile P] [--source]
                                        the token count a codex start ends up with, after the 200000 cap (one line;
                                        --source adds a tab and roles:[compact.codex] | codex:<file> | roles:[compact]
                                        | kit)
  fleet_compact_codex.py args [--codex-home H] [--profile P]
                                        NUL-separated codex argv: -c model_auto_compact_token_limit=N
                                        -c model_auto_compact_token_limit_scope="total"
  fleet_compact_codex.py merge-json [--codex-home H] [--profile P]
                                        stdin a CODEX_CONFIG JSON object, stdout it with both keys set (ACP: codex-acp
                                        has no -c passthrough)

Precedence (issue #700, Q995), highest first; the winner is then capped at 200000 (Q996: no lane is
told to compact later, a setting can only go lower):
  1. roles.toml [compact.codex] threshold          the box's codex-only choice
  2. the user's own codex config                   model_auto_compact_token_limit in the selected profile file
                                                   (<codex home>/<profile>.config.toml), <codex home>/config.toml or
                                                   /etc/codex/config.toml
  3. roles.toml [compact] threshold                the box's cross-CLI number
  4. 175000                                        the codex kit default (DEFAULT)
A standing desk's own limit (issue #1230, lib/fleet_compact_desk.py, which checked that the model's window holds it) comes
in as --desk-limit N and ranks above all four, uncapped. In merge-json a limit already in the JSON still lowers it.
The result always goes to codex with -c (ACP: in CODEX_CONFIG), which codex stacks as its SessionFlags layer above
the user, profile and project layers (codex-rs/config/src/loader/mod.rs, rust-v0.174.0). So a user's own limit under
the cap is passed back as the same number, a limit above it becomes 200000 (a warning on stderr, the launch log), and
a trusted project .codex/config.toml can't lift it either. The project file is not read: codex only loads it for a
trusted project. The scope is always pinned to "total": a user's "body_after_prefix" counts only the tokens after
the first prompt prefix (context_window.rs), which would let the whole context pass the cap.

Why these keys: codex (0.174.0) auto-compacts once the whole context reaches model_auto_compact_token_limit, taken as
min(limit, 90% of the model's window) (codex-rs/protocol/src/openai_models.rs ModelInfo::auto_compact_token_limit),
counted over the full context when model_auto_compact_token_limit_scope is "total" (codex's default; pinned with the
kit's own limit so a scope of "body_after_prefix" can't stretch it). Codex compares the last reported token usage with
the limit before and after each model step (codex-rs/core/src/session/context_window.rs
context_window_token_status, called from session/turn.rs run_pre_sampling_compact and after sampling), so the tool
output and input of one step land before the next check and can carry a lane past it; 175000 leaves room under
200000 for that. Each tool output is already cut to the model's truncation policy (tool_output_token_limit,
codex-rs/models-manager/src/model_info.rs). Passed per launch,
never written to ~/.codex/config.toml.
"""
import json
import os
import re
import subprocess
import sys
sys.path += {os.path.dirname(os.path.realpath(__file__))}.difference(sys.path)  # this file may be loaded on its own
import fleet_state_guard  # noqa: E402,F401  only the installed kit uses the real records

HERE = os.path.dirname(os.path.abspath(__file__))
DEFAULT = 175000
CAP = 200000  # lib/fleet_roles.py COMPACT_CAP
CLI = "codex"
LIMIT_KEY = "model_auto_compact_token_limit"
SCOPE_KEY = "model_auto_compact_token_limit_scope"
SYSTEM_CONFIG = "/etc/codex/config.toml"


def warn(msg):
    sys.stderr.write("fleet compact: %s\n" % msg)


def _valid(v):
    return isinstance(v, int) and not isinstance(v, bool) and v > 0


def _from_roles_cli():
    """(tokens, why) from the shared reader: why is "[compact.codex]" or "[compact]"; (None, "") when the file sets
    neither (the reader's kit default is not ours to use), or on an error."""
    try:
        r = subprocess.run([sys.executable, os.path.join(HERE, "fleet_roles.py"), "get", "compact", "threshold",
                            "--cli", CLI, "--source", "--why"], capture_output=True, text=True, timeout=20)
    except (OSError, subprocess.SubprocessError):
        return None, ""
    if r.stderr:  # the shared reader's warning (a bad roles.toml) reaches the launch log
        sys.stderr.write(r.stderr)
    parts = r.stdout.rstrip("\n").split("\t")
    if r.returncode != 0 or len(parts) < 2 or parts[1] != "file" or not re.fullmatch(r"[0-9]+", parts[0]):
        return None, ""
    n = int(parts[0])
    return (n, parts[2] if len(parts) > 2 else "[compact]") if n > 0 else (None, "")


_TOP_KEY = re.compile(r"^\s*%s\s*=\s*([0-9_]+)\s*(#.*)?$" % LIMIT_KEY)


def _limit_in(path):
    """The top-level model_auto_compact_token_limit a codex config file sets, else None. A file that can't be read or
    parsed sets nothing here (codex reports its own config errors)."""
    try:
        with open(path, "rb") as f:
            raw = f.read()
    except OSError:
        return None
    try:
        import tomllib
    except ImportError:  # Python 3.9/3.10: top-level keys only, before the first [table]
        for line in raw.decode("utf-8", "replace").splitlines():
            if line.lstrip().startswith("["):
                break
            m = _TOP_KEY.match(line)
            if m:
                return int(m.group(1).replace("_", "")) or None
        return None
    try:
        v = tomllib.loads(raw.decode("utf-8", "replace")).get(LIMIT_KEY)
    except (tomllib.TOMLDecodeError, ValueError):
        return None
    return v if _valid(v) else None


def user_layers(codex_home, profile):
    """The user's codex config files that can set the limit, codex's precedence order, highest first."""
    home = codex_home or os.environ.get("CODEX_HOME") or os.path.join(os.path.expanduser("~"), ".codex")
    out = []
    if profile:
        out.append(os.path.join(home, "%s.config.toml" % profile))
    out.append(os.path.join(home, "config.toml"))
    out.append(os.environ.get("FLEET_CODEX_SYSTEM_CONFIG", SYSTEM_CONFIG))
    return out


def user_limit(codex_home, profile):
    """(tokens, file) of the user's own codex limit, else (None, None)."""
    for path in user_layers(codex_home, profile):
        v = _limit_in(path)
        if _valid(v):
            return v, path
    return None, None


def resolve(codex_home=None, profile=None):
    """(tokens, source, raw): the Q995 winner capped at CAP; raw is the winner before the cap."""
    v, why = _from_roles_cli()
    if _valid(v) and why == "[compact.codex]":
        raw, source = v, "roles:[compact.codex]"
    else:
        u, path = user_limit(codex_home, profile)
        if _valid(u):
            raw, source = u, "codex:%s" % path
        elif _valid(v):
            raw, source = v, "roles:%s" % (why or "[compact]")
        else:
            raw, source = DEFAULT, "kit"
    return min(raw, CAP), source, raw


def report(n, source, raw):
    """stderr lines for the launch log: a note when the user's codex config sets the limit (the kit's own limit is
    silent), and a warning when the user's limit was above CAP and the kit lowered it. A roles.toml value above the
    cap is lowered by the shared reader, which warns itself."""
    if source.startswith("codex:"):
        where = source[len("codex:"):]
        if raw > CAP:
            warn("WARNING: codex limit %d in your codex config %s is above the %d cap; this lane compacts at %d "
                 "(#700)" % (raw, where, CAP, n))
        else:
            warn("codex limit %d from your codex config %s" % (n, where))


def desk(limit, config=None):
    """issue #1230: the (tokens, source, raw) of a desk's own limit; one already in CODEX_CONFIG may only lower it."""
    own = (config or {}).get(LIMIT_KEY)
    return (own, "desk", own) if _valid(own) and own < limit else (limit, "desk", limit)


def args(n):
    return ["-c", "%s=%d" % (LIMIT_KEY, n), "-c", '%s="total"' % SCOPE_KEY]


def _opts(argv):
    o = {"codex_home": None, "profile": None, "source": False, "desk_limit": None}
    i = 0
    while i < len(argv):
        a = argv[i]
        if a in ("--codex-home", "--profile") and i + 1 < len(argv):
            o[a[2:].replace("-", "_")] = argv[i + 1] or None
            i += 2
        elif a == "--desk-limit" and i + 1 < len(argv):
            o["desk_limit"] = int(argv[i + 1]) if argv[i + 1] else None  # a ValueError is the caller's "unknown" too
            i += 2
        elif a == "--source":
            o["source"] = True
            i += 1
        else:
            raise ValueError("unknown argument %s" % a)
    return o


def main(argv):
    cmd = argv[1] if len(argv) > 1 else ""
    try:
        o = _opts(argv[2:])
    except ValueError as e:
        warn(str(e))
        return 2
    if cmd == "threshold":
        n, source, _ = resolve(o["codex_home"], o["profile"])
        print("%d\t%s" % (n, source) if o["source"] else n)
    elif cmd == "args":
        n, source, raw = desk(o["desk_limit"]) if o["desk_limit"] else resolve(o["codex_home"], o["profile"])
        report(n, source, raw)
        sys.stdout.write("\0".join(args(n)) + "\0")
    elif cmd == "merge-json":
        d = json.load(sys.stdin)
        if not isinstance(d, dict):
            warn("merge-json: stdin is not a JSON object")
            return 2
        n, source, raw = desk(o["desk_limit"], d) if o["desk_limit"] else resolve(o["codex_home"], o["profile"])
        if source not in ("desk", "roles:[compact.codex]") and not source.startswith("codex:") and _valid(d.get(LIMIT_KEY)):
            # the role profile already merged into CODEX_CONFIG is the user's profile file: its limit ranks as theirs
            raw = d[LIMIT_KEY]
            n, source = min(raw, CAP), "codex:CODEX_CONFIG profile"
        report(n, source, raw)
        d[LIMIT_KEY] = n
        d[SCOPE_KEY] = "total"
        print(json.dumps(d, separators=(",", ":")))
    else:
        sys.stderr.write(__doc__)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))

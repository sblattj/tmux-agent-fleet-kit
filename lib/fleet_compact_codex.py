#!/usr/bin/env python3
"""Codex compaction threshold for kit-launched lanes and desks (Q844, codex part).

  fleet_compact_codex.py threshold      the token count (one line)
  fleet_compact_codex.py args           NUL-separated codex argv: -c model_auto_compact_token_limit=N
                                        -c model_auto_compact_token_limit_scope="total"
  fleet_compact_codex.py merge-json     stdin a CODEX_CONFIG JSON object, stdout it with both keys set (ACP:
                                        codex-acp has no -c passthrough)

The setting is roles.toml `[compact] threshold = <tokens>`, with a per-CLI override `[compact.codex] threshold`,
200000 when neither is set. `fleet roles get compact threshold --cli codex` answers first; while that reader does not
exist yet (it exits 2 on an unknown setting) this file reads the two tables itself with the same rule.

Why these keys: codex (0.174.0) auto-compacts once the whole context reaches model_auto_compact_token_limit, taken as
min(limit, 90% of the model's window) (codex-rs/protocol/src/openai_models.rs ModelInfo::auto_compact_token_limit),
counted over the full context when model_auto_compact_token_limit_scope is "total" (codex's default; pinned here so a
user's config can't turn it into "body_after_prefix"). Passed per launch, never written to ~/.codex/config.toml.
"""
import json
import os
import re
import subprocess
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
DEFAULT = 200000
CLI = "codex"
LIMIT_KEY = "model_auto_compact_token_limit"
SCOPE_KEY = "model_auto_compact_token_limit_scope"


def warn(msg):
    sys.stderr.write("fleet compact: %s\n" % msg)


def _valid(v):
    return isinstance(v, int) and not isinstance(v, bool) and v > 0


def _from_roles_cli():
    """The shared reader's answer, or None when it can't give one (not implemented yet, unset, or an error)."""
    try:
        r = subprocess.run([sys.executable, os.path.join(HERE, "fleet_roles.py"), "get", "compact", "threshold",
                            "--cli", CLI], capture_output=True, text=True, timeout=20)
    except (OSError, subprocess.SubprocessError):
        return None
    out = r.stdout.strip()
    if r.returncode == 0 and re.fullmatch(r"[0-9]+", out) and int(out) > 0:
        return int(out)
    return None


def _roles_path():
    sys.path.insert(0, HERE)
    try:
        import fleet_roles
        return fleet_roles.path()
    finally:
        sys.path.pop(0)


def _strip_comment(s):
    out, q = [], None
    for ch in s:
        if q:
            out.append(ch)
            if ch == q:
                q = None
        elif ch in "\"'":
            q = ch
            out.append(ch)
        elif ch == "#":
            break
        else:
            out.append(ch)
    return "".join(out).strip()


def _from_file(path):
    """[compact.codex] threshold, else [compact] threshold, else None; a bad value warns and counts as unset."""
    try:
        with open(path, encoding="utf-8") as f:
            text = f.read()
    except FileNotFoundError:
        return None
    except (OSError, UnicodeDecodeError) as e:
        warn("%s: can't read (%s); compact threshold %d" % (path, e, DEFAULT))
        return None
    table, found = None, {}
    for n, raw in enumerate(text.splitlines(), 1):
        s = _strip_comment(raw)
        if not s:
            continue
        m = re.match(r"^\[\s*([A-Za-z0-9_.-]+)\s*\]$", s)
        if m:
            table = m.group(1)
            continue
        if table not in ("compact", "compact." + CLI) or "=" not in s:
            continue
        k, v = (x.strip() for x in s.split("=", 1))
        if k.strip('"') != "threshold":
            continue
        if re.fullmatch(r"[0-9][0-9_]*", v) and int(v.replace("_", "")) > 0:
            found[table] = int(v.replace("_", ""))
        else:
            warn("%s:%d: [%s] threshold must be a positive token count, got %s; ignored" % (path, n, table, v))
    return found.get("compact." + CLI, found.get("compact"))


def threshold():
    v = _from_roles_cli()
    if v is None:
        v = _from_file(_roles_path())
    return v if _valid(v) else DEFAULT


def args(n):
    return ["-c", "%s=%d" % (LIMIT_KEY, n), "-c", '%s="total"' % SCOPE_KEY]


def main(argv):
    cmd = argv[1] if len(argv) > 1 else ""
    if cmd == "threshold":
        print(threshold())
    elif cmd == "args":
        sys.stdout.write("\0".join(args(threshold())) + "\0")
    elif cmd == "merge-json":
        d = json.load(sys.stdin)
        if not isinstance(d, dict):
            warn("merge-json: stdin is not a JSON object")
            return 2
        d[LIMIT_KEY] = threshold()
        d[SCOPE_KEY] = "total"
        print(json.dumps(d, separators=(",", ":")))
    else:
        sys.stderr.write(__doc__)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))

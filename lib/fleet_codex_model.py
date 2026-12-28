#!/usr/bin/env python3
"""Issue #669: is the codex CLI new enough for the model a lane is about to run on?

An older codex-cli refuses a newer model at the first turn ("... not supported when using Codex with a ChatGPT
account") that a newer codex-cli accepts. `codex debug models` prints the catalog this binary offers (the server's list
for this client version, else the one it ships with): no turn, no tokens. A model missing from it is the warning.

  fleet_codex_model.py check --bin B --model M [--codex-home H] [--json]
      One line naming the binary, its version and the model. Exit 0 when the model is listed or the check could not
      tell (no `debug models`, a timeout, bad JSON: it fails open), 3 when the catalog lacks the model.
  fleet_codex_model.py desks --bin B --model M [--model M...] [--codex-home H]
      The same for each distinct model, prefixed for fleet desks up; exit 3 when any is missing.

It warns and never refuses: an unlisted model can still be right under an API key or another model provider, where
this catalog does not apply. Callers (fleet launch, fleet desks up, fleet doctor install) print the line and go on.
Env: FLEET_CODEX_MODEL_CHECK=0 skips the check (prints nothing, exit 0)
     FLEET_CODEX_VERSION_TIMEOUT (3 seconds)  FLEET_CODEX_MODELS_TIMEOUT (15 seconds)
"""
import json
import os
import re
import subprocess
import sys
sys.path += {os.path.dirname(os.path.realpath(__file__))}.difference(sys.path)  # this file may be loaded on its own
import fleet_state_guard  # noqa: E402,F401  only the installed kit uses the real records

OK, ABSENT, UNKNOWN = "ok", "absent", "unknown"
VERSION_RE = re.compile(r"^codex-cli\s+(\S+)\s*$")


def _secs(var, default):
    try:
        v = float(os.environ.get(var, ""))
        return v if v > 0 else default
    except ValueError:
        return default


def _run(argv, timeout, codex_home):
    env = dict(os.environ)
    if codex_home:
        env["CODEX_HOME"] = codex_home
    try:
        p = subprocess.run(argv, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                           timeout=timeout, env=env)
    except subprocess.TimeoutExpired:
        return None, "timed out after %gs" % timeout
    except OSError as e:
        return None, "could not run (%s)" % (e.strerror or e)
    if p.returncode != 0:
        err = p.stderr.decode("utf-8", "replace").strip().splitlines()
        return None, "exit %d%s" % (p.returncode, (": " + err[-1][:160]) if err else "")
    return p.stdout.decode("utf-8", "replace"), ""


def version(binary, codex_home=None):
    """(version or None, why). Only a `codex-cli X` line counts: anything else is not a codex we can ask."""
    out, why = _run([binary, "--version"], _secs("FLEET_CODEX_VERSION_TIMEOUT", 3), codex_home)
    if out is None:
        return None, "--version " + why
    for line in out.splitlines():
        m = VERSION_RE.match(line.strip())
        if m:
            return m.group(1), ""
    return None, "--version printed no codex-cli line"


def catalog(binary, codex_home=None):
    """(list of model slugs or None, why)."""
    out, why = _run([binary, "debug", "models"], _secs("FLEET_CODEX_MODELS_TIMEOUT", 15), codex_home)
    if out is None:
        return None, "debug models " + why
    try:
        doc = json.loads(out)
        slugs = [m["slug"] for m in doc["models"] if isinstance(m, dict) and isinstance(m.get("slug"), str)]
    except (ValueError, KeyError, TypeError):
        return None, "debug models printed no model catalog"
    return (slugs, "") if slugs else (None, "debug models listed no models")


def probe(binary, model, codex_home=None):
    """{bin, version, model, verdict (ok|absent|unknown), detail, models}."""
    r = {"bin": binary, "version": None, "model": model, "verdict": UNKNOWN, "detail": "", "models": None}
    if not model:
        r["detail"] = "no model to check (codex uses its own default)"
        return r
    ver, why = version(binary, codex_home)
    r["version"] = ver
    if ver is None:
        r["detail"] = why
        return r
    slugs, why = catalog(binary, codex_home)
    if slugs is None:
        r["detail"] = why
        return r
    r["models"] = slugs
    r["verdict"] = OK if model in slugs else ABSENT
    return r


def line(r):
    who = "codex-cli %s (%s)" % (r["version"], r["bin"]) if r["version"] else r["bin"]
    if r["verdict"] == OK:
        return "%s lists model %s" % (who, r["model"])
    if r["verdict"] == ABSENT:
        return ("%s does not list model %s in its catalog (codex debug models), so a lane on it may fail its first "
                "turn with 'not supported when using Codex with a ChatGPT account'. Update codex (codex update, or "
                "point FLEET_CODEX_BIN at a newer one) or pick a listed model in roles.toml [model.codex]; under an "
                "API key or another provider this catalog may not apply" % (who, r["model"]))
    return "%s: model %s not checked (%s)" % (who, r["model"] or "(none)", r["detail"])


def _args(argv):
    o = {"bin": None, "models": [], "home": None, "json": False}
    i = 0
    while i < len(argv):
        a = argv[i]
        if a == "--json":
            o["json"] = True
            i += 1
            continue
        if a not in ("--bin", "--model", "--codex-home") or i + 1 >= len(argv):
            raise SystemExit("fleet_codex_model: bad argument %s" % a)
        v = argv[i + 1]
        if a == "--bin":
            o["bin"] = v
        elif a == "--model":
            o["models"].append(v)
        else:
            o["home"] = v or None
        i += 2
    if not o["bin"]:
        raise SystemExit("fleet_codex_model: --bin is required")
    return o


def main(argv):
    if not argv or argv[0] in ("-h", "--help"):
        sys.stdout.write(__doc__)
        return 0 if argv else 2
    cmd, o = argv[0], _args(argv[1:])
    if os.environ.get("FLEET_CODEX_MODEL_CHECK", "1") == "0":
        return 0
    if cmd == "check":
        r = probe(o["bin"], o["models"][-1] if o["models"] else "", o["home"])
        if o["json"]:
            print(json.dumps({k: v for k, v in r.items() if k != "models"}))
        elif r["verdict"] == ABSENT:
            print("fleet: WARN " + line(r), file=sys.stderr)
        return 3 if r["verdict"] == ABSENT else 0
    if cmd == "desks":
        rc = 0
        for m in dict.fromkeys(x for x in o["models"] if x):
            r = probe(o["bin"], m, o["home"])
            if r["verdict"] == ABSENT:
                print("WARN codex desks: " + line(r))
                rc = 3
        return rc
    sys.stderr.write("usage: fleet_codex_model.py check|desks --bin B --model M [--codex-home H] [--json]\n")
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))

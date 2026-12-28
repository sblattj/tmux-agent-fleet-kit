#!/usr/bin/env python3
"""The kit's pinned ACP adapters and the npm release-age gate (issue #300).

Pins live in one place, lib/acp-adapters.json: an exact version per adapter (claude-agent-acp, codex-acp).

  fleet doctor adapters [--json]   per adapter: pinned vs newest vs the date each newer version clears the gate,
                                   e.g. "1.2.1 installable, 1.3.0 clears in 4 days"; and a warning when the
                                   adapter's bundled CLI is older than the installed one while CLAUDE_CODE_EXECUTABLE
                                   (claude) or CODEX_PATH (codex) is unset. Read-only. Exit 0 clean, 1 with findings
                                   (bundled CLI older, the pin itself not yet past the gate, an installed adapter
                                   that is not the pin), 2 on bad usage. A newer version is never a finding.
  python3 lib/fleet_acp_adapters.py pin [CLI]      print `CLI package@version bin` per pinned adapter
  python3 lib/fleet_acp_adapters.py prefix         print the install prefix
  python3 lib/fleet_acp_adapters.py install [CLI] [--prefix DIR]
                                   npm install the exact pins into the prefix (never global). npm's own gate applies:
                                   a pin younger than min-release-age fails to install, by design.

The gate: min-release-age=<days> from the user npmrc (NPM_CONFIG_USERCONFIG or ~/.npmrc; only that key is read; npm
11 turns it into `before`, so `npm config get min-release-age` prints null), or NPM_CONFIG_MIN_RELEASE_AGE, else
FLEET_ADAPTER_MIN_AGE_DAYS, else the kit's 7. Publish dates come from `npm view <pkg> time --json`; preview builds
(any version with a `-`) are ignored.
Env: FLEET_ACP_PREFIX (default $FLEET_PREFIX/lib/fleet-acp, FLEET_PREFIX default ~/.local)  FLEET_NPM (npm)
     FLEET_NOW (epoch seconds, tests)  FLEET_ACP_PINS (another pin file, tests)
"""
import json
import math
import os
import re
import shutil
import subprocess
import sys
import time
from datetime import datetime, timezone
sys.path += {os.path.dirname(os.path.realpath(__file__))}.difference(sys.path)  # this file may be loaded on its own
import fleet_state_guard  # noqa: E402,F401  only the installed kit uses the real records

HERE = os.path.dirname(os.path.abspath(__file__))
KIT_GATE_DAYS = 7
NPM_TIMEOUT = 30
DAY = 86400


def pins_path():
    return os.environ.get("FLEET_ACP_PINS") or os.path.join(HERE, "acp-adapters.json")


def pins():
    """{cli: {package, version, bin, cli, cli_env, bundled}} from the pin file (keys starting with _ skipped)."""
    with open(pins_path()) as f:
        data = json.load(f)
    return {k: v for k, v in data.items() if not k.startswith("_")}


def pin(cli):
    return pins()[cli]


def prefix():
    p = os.environ.get("FLEET_ACP_PREFIX")
    if p:
        return p
    base = os.environ.get("FLEET_PREFIX") or os.path.join(os.path.expanduser("~"), ".local")
    return os.path.join(base, "lib", "fleet-acp")


def adapter_bin(cli, pfx=None):
    """Path of the pinned adapter's executable in the prefix (it may not exist yet)."""
    return os.path.join(pfx or prefix(), "node_modules", ".bin", pin(cli)["bin"])


def now():
    v = os.environ.get("FLEET_NOW")
    return float(v) if v else time.time()


def vkey(v):
    """Numeric sort key for X.Y.Z; None for previews or anything that is not plain dotted digits."""
    if not re.fullmatch(r"\d+(\.\d+)*", v or ""):
        return None
    return tuple(int(x) for x in v.split("."))


def parse_ts(s):
    """npm's ISO time (2026-11-24T18:16:52.662Z) to epoch seconds, without fromisoformat's Z (python < 3.11)."""
    s = s.strip()
    if s.endswith("Z"):
        s = s[:-1] + "+00:00"
    s = re.sub(r"\.(\d{6})\d+", r".\1", s)
    return datetime.fromisoformat(s).timestamp()


def day(ts):
    return datetime.fromtimestamp(ts, timezone.utc).strftime("%Y-%m-%d")


def gate():
    """(days, source). Reads only the min-release-age key; never prints any other npmrc line."""
    for k in ("NPM_CONFIG_MIN_RELEASE_AGE", "npm_config_min_release_age"):
        v = os.environ.get(k, "").strip()
        if v.isdigit():
            return int(v), k
    rc = os.environ.get("NPM_CONFIG_USERCONFIG") or os.environ.get("npm_config_userconfig") \
        or os.path.join(os.path.expanduser("~"), ".npmrc")
    try:
        with open(rc) as f:
            for line in f:
                m = re.match(r"\s*min-release-age\s*=\s*(\d+)\s*$", line)
                if m:
                    return int(m.group(1)), rc
    except OSError:
        pass
    v = os.environ.get("FLEET_ADAPTER_MIN_AGE_DAYS", "").strip()
    if v.isdigit():
        return int(v), "FLEET_ADAPTER_MIN_AGE_DAYS"
    return KIT_GATE_DAYS, "kit default"


def npm_bin():
    return os.environ.get("FLEET_NPM") or shutil.which("npm")


def npm_view(args):
    """(json value or None, error or None). Bounded; never raises."""
    npm = npm_bin()
    if not npm:
        return None, "npm not found"
    try:
        r = subprocess.run([npm, "view"] + args + ["--json"], capture_output=True, text=True, timeout=NPM_TIMEOUT,
                           cwd=os.path.expanduser("~"))
    except subprocess.TimeoutExpired:
        return None, "npm view timed out after %ds" % NPM_TIMEOUT
    except OSError as e:
        return None, "npm failed: %s" % e
    if r.returncode != 0:
        msg = (r.stderr or r.stdout).strip().splitlines()
        return None, "npm view %s failed: %s" % (" ".join(args), msg[-1] if msg else "exit %d" % r.returncode)
    out = r.stdout.strip()
    if not out:
        return None, None
    try:
        return json.loads(out), None
    except ValueError:
        return None, "npm view %s: output is not JSON" % " ".join(args)


def versions_report(pinned, times, gate_days, t_now):
    """The pure part: pinned vs newest vs when each newer release clears the gate.
    times: {version: iso} as `npm view PKG time --json` prints it (created/modified and previews are dropped)."""
    rel = {}
    for v, ts in (times or {}).items():
        if vkey(v) is None:
            continue
        try:
            rel[v] = parse_ts(ts)
        except (ValueError, TypeError, AttributeError):
            continue
    pk = vkey(pinned)
    cutoff = t_now - gate_days * DAY
    newer = []
    for v in sorted((v for v in rel if vkey(v) > pk), key=vkey):
        pub = rel[v]
        clears = pub + gate_days * DAY
        ok = pub <= cutoff
        newer.append({"version": v, "published": day(pub), "clears": day(clears), "installable": ok,
                      "clears_in_days": 0 if ok else int(math.ceil((clears - t_now) / DAY))})
    newest = max(rel, key=vkey) if rel else None
    installable = [n for n in newer if n["installable"]]
    waiting = [n for n in newer if not n["installable"]]
    parts = []
    if installable:
        parts.append("%s installable" % installable[-1]["version"])
    for n in waiting:
        parts.append("%s clears in %d day%s (%s)" % (n["version"], n["clears_in_days"],
                                                   "" if n["clears_in_days"] == 1 else "s", n["clears"]))
    pinned_pub = rel.get(pinned)
    return {
        "pinned": pinned,
        "pinned_published": day(pinned_pub) if pinned_pub else None,
        "pinned_installable": None if pinned_pub is None else pinned_pub <= cutoff,
        "newest": newest,
        "newer": newer,
        "summary": ", ".join(parts) if parts else "pin %s is the newest release" % pinned,
    }


def first_semver(s):
    m = re.search(r"\d+\.\d+\.\d+", s or "")
    return m.group(0) if m else None


def installed_cli(cli):
    """(version, path) of the CLI on PATH, or (None, why)."""
    path = shutil.which(cli)
    if not path:
        return None, "%s not on PATH" % cli
    try:
        r = subprocess.run([path, "--version"], capture_output=True, text=True, timeout=20)
    except (subprocess.TimeoutExpired, OSError) as e:
        return None, "%s --version failed: %s" % (cli, e)
    v = first_semver(r.stdout) or first_semver(r.stderr)
    return (v, path) if v else (None, "%s --version printed no version" % cli)


def read_pkg(path):
    try:
        with open(path) as f:
            return json.load(f)
    except (OSError, ValueError):
        return None


def installed_adapter(p, pfx):
    """The adapter's package.json in the prefix, or None."""
    return read_pkg(os.path.join(pfx, "node_modules", p["package"], "package.json"))


def bundled_cli(p, pfx):
    """(version, how) of the CLI build the pinned adapter carries. From the prefix when the adapter is installed
    there (exact); else from the registry: the adapter's dependency spec, exact for claude (the SDK's
    claudeCodeVersion), a range floor for codex (^0.171.0 -> 0.171.0, said so)."""
    b = p["bundled"]
    if installed_adapter(p, pfx):
        for cand in (os.path.join(pfx, "node_modules", p["package"], "node_modules", b["package"], "package.json"),
                     os.path.join(pfx, "node_modules", b["package"], "package.json")):
            pj = read_pkg(cand)
            if pj and pj.get(b["field"]):
                return pj[b["field"]], "installed in %s" % pfx
    deps, err = npm_view(["%s@%s" % (p["package"], p["version"]), "dependencies"])
    if err or not isinstance(deps, dict) or b["package"] not in deps:
        return None, err or "%s@%s does not depend on %s" % (p["package"], p["version"], b["package"])
    spec = deps[b["package"]]
    exact = vkey(spec) is not None
    floor = first_semver(spec)
    if b["field"] == "version":
        return floor, "registry: %s %s%s" % (b["package"], spec, "" if exact else " (range floor)")
    if not exact:
        return None, "registry: %s %s is a range; install the adapter to read %s" % (b["package"], spec, b["field"])
    v, err = npm_view(["%s@%s" % (b["package"], spec), b["field"]])
    if err or not v:
        return None, err or "%s@%s has no %s" % (b["package"], spec, b["field"])
    return v, "registry: %s@%s %s" % (b["package"], spec, b["field"])


def check(cli, p, gate_days, t_now, pfx):
    """One adapter's doctor row: a dict with findings (list of {what, fix}) and notes."""
    row = {"cli": cli, "package": p["package"], "pinned": p["version"], "findings": [], "notes": []}
    times, err = npm_view([p["package"], "time"])
    if err or not isinstance(times, dict):
        row["notes"].append("registry: %s" % (err or "no publish times"))
        row["versions"] = None
    else:
        rep = versions_report(p["version"], times, gate_days, t_now)
        row["versions"] = rep
        if rep["pinned_published"] is None:
            row["findings"].append({"what": "pin %s is not a published release of %s" % (p["version"], p["package"]),
                                    "fix": "set a published version in %s" % pins_path()})
        elif not rep["pinned_installable"]:
            row["findings"].append({"what": "pin %s (published %s) has not cleared the %d-day gate; npm will refuse it"
                                    % (p["version"], rep["pinned_published"], gate_days),
                                    "fix": "pin an installable version in %s" % pins_path()})
    inst = installed_adapter(p, pfx)
    row["installed_adapter"] = inst.get("version") if inst else None
    if inst and inst.get("version") != p["version"]:
        row["findings"].append({"what": "installed %s %s is not the pin %s" % (p["package"], inst.get("version"),
                                                                               p["version"]),
                                "fix": "python3 %s install %s" % (os.path.join(HERE, "fleet_acp_adapters.py"), cli)})
    bv, how = bundled_cli(p, pfx)
    cv, cpath = installed_cli(p["cli"])
    env = p["cli_env"]
    row.update({"bundled_cli": bv, "bundled_from": how, "installed_cli": cv,
                "cli_env": env, "cli_env_set": bool(os.environ.get(env))})
    if bv is None:
        row["notes"].append("bundled %s: unknown (%s)" % (p["cli"], how))
    if cv is None:
        row["notes"].append("installed %s: unknown (%s)" % (p["cli"], cpath))
    if bv and cv and vkey(bv) and vkey(cv) and vkey(bv) < vkey(cv):
        if os.environ.get(env):
            row["notes"].append("bundled %s %s is older than installed %s, but %s is set, so the adapter runs %s"
                                % (p["cli"], bv, cv, env, os.environ[env]))
        else:
            row["findings"].append({"what": "bundled %s %s is older than installed %s and %s is unset, so the adapter "
                                    "runs its own older build" % (p["cli"], bv, cv, env),
                                    "fix": "export %s=%s" % (env, cpath)})
    return row


def doctor_rows(only=None):
    gd, src = gate()
    t = now()
    pfx = prefix()
    rows = [check(c, p, gd, t, pfx) for c, p in sorted(pins().items()) if not only or c == only]
    return {"gate_days": gd, "gate_source": src, "prefix": pfx, "pins": pins_path(), "adapters": rows}


def doctor_main(rest):
    bad = [a for a in rest if a != "--json"]
    if bad:
        sys.stderr.write("fleet doctor adapters: unknown argument %s\n" % bad[0])
        return 2
    rep = doctor_rows()
    n = sum(len(r["findings"]) for r in rep["adapters"])
    rep["ok"], rep["findings"] = n == 0, n
    if "--json" in rest:
        print(json.dumps(rep, indent=2))
        return 0 if n == 0 else 1
    print("gate: %d days (%s); pins: %s; prefix: %s" % (rep["gate_days"], rep["gate_source"], rep["pins"],
                                                       rep["prefix"]))
    for r in rep["adapters"]:
        print("%-8s %s" % (r["cli"], r["package"]))
        v = r["versions"]
        if v:
            print("         pinned %s (%s), newest %s" % (r["pinned"], v["pinned_published"] or "unpublished",
                                                         v["newest"]))
            print("         %s" % v["summary"])
            for x in v["newer"]:
                print("           %-10s published %s, %s" % (x["version"], x["published"],
                                                            "installable" if x["installable"]
                                                            else "clears %s" % x["clears"]))
        else:
            print("         pinned %s" % r["pinned"])
        if r["installed_adapter"]:
            print("         installed adapter %s" % r["installed_adapter"])
        if r["bundled_cli"] or r["installed_cli"]:
            print("         %s: bundled %s (%s), installed %s, %s %s" % (
                r["cli"], r["bundled_cli"] or "?", r["bundled_from"], r["installed_cli"] or "?", r["cli_env"],
                "set" if r["cli_env_set"] else "unset"))
        for x in r["notes"]:
            print("         note: %s" % x)
        for f in r["findings"]:
            print("warn     %s" % f["what"])
            print("         fix: %s" % f["fix"])
    print("doctor adapters: %s" % ("clean" if n == 0 else "%d finding(s)" % n))
    return 0 if n == 0 else 1


def install_main(rest):
    pfx, clis, i = prefix(), [], 0
    while i < len(rest):
        if rest[i] == "--prefix" and i + 1 < len(rest):
            pfx, i = rest[i + 1], i + 2
            continue
        clis.append(rest[i])
        i += 1
    ps = pins()
    unknown = [c for c in clis if c not in ps]
    if unknown:
        sys.stderr.write("install: unknown adapter %s (have %s)\n" % (unknown[0], " ".join(sorted(ps))))
        return 2
    npm = npm_bin()
    if not npm:
        sys.stderr.write("install: npm not found\n")
        return 1
    specs = ["%s@%s" % (ps[c]["package"], ps[c]["version"]) for c in (clis or sorted(ps))]
    os.makedirs(pfx, exist_ok=True)
    r = subprocess.run([npm, "install", "--prefix", pfx, "--save-exact", "--no-fund", "--no-audit"] + specs)
    return r.returncode


def main(argv):
    args = argv[1:]
    if not args or args[0] in ("-h", "--help", "help"):
        sys.stdout.write(__doc__)
        return 0 if args else 2
    cmd, rest = args[0], args[1:]
    if cmd == "doctor":
        return doctor_main(rest)
    if cmd == "pin":
        ps = pins()
        for c in (rest or sorted(ps)):
            if c not in ps:
                sys.stderr.write("pin: unknown adapter %s\n" % c)
                return 2
            print("%s %s@%s %s" % (c, ps[c]["package"], ps[c]["version"], ps[c]["bin"]))
        return 0
    if cmd == "prefix":
        print(prefix())
        return 0
    if cmd == "install":
        return install_main(rest)
    sys.stderr.write("usage: fleet_acp_adapters.py doctor|pin|prefix|install\n")
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv))

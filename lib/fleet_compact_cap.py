#!/usr/bin/env python3
"""The 200000-token compaction cap for per-launch env values (issue #700, Q996).

No kit-launched lane is told to compact later than COMPACT_CAP (the check runs between model steps, so one step can
carry a lane past it, #1099): roles.toml values are capped by lib/fleet_roles.py, each CLI's
own config by its helper, and this caps the compaction env a lane gets from `fleet launch --env`, the stored launch
env of a reopen, or FLEET_PRELAUNCH_HOOK, which beat the kit's own export:

  CLAUDE_CODE_AUTO_COMPACT_WINDOW   a window; Claude compacts CLAUDE_AUTOCOMPACT_BUFFER (33000) under it, so the
                                    window is capped at 200000 + 33000
  AGY_CLI_AUTO_COMPACT_OVERRIDE     a token count, a K or M shorthand (800K, 0.5M) or a percent of the model window
                                    (80%). A count above 200000 becomes 200000. A percent can't be checked without
                                    the model's window, so it is replaced by the kit's agy threshold.

Issue #704: the same sources could also switch a lane's compaction off or drop the piece that does it. For the
lane's CLI (--cli), these are refused (exit 3, one `fleet compact: refused:` line naming the variable):

  DISABLE_AUTO_COMPACT, DISABLE_COMPACT   claude: a true value (1, true, yes, on) turns Claude Code's compaction off
  OPENCODE_PURE                           opencode: a true value skips every external plugin, the compact plugin
                                          included
and this one is rewritten:
  OPENCODE_CONFIG_CONTENT                 opencode: the value replaces the kit's lane config, so the compact plugin
                                          entry is merged back into it (lib/fleet_opencode_compact.py merge; a lower
                                          limit in it is kept). Not a JSON object, or no plugin installed: refused.

Claude Code's managed settings rank above the per-lane --settings file the kit writes (bin/fleet), so one that
switches compaction off or sets a window above the cap can't be overridden for the lane; such a launch is refused:

  fleet_compact_cap.py claude-managed
      reads managed-settings.json and managed-settings.d/*.json under /Library/Application Support/ClaudeCode and
      /etc/claude-code (FLEET_CLAUDE_MANAGED_DIRS, colon-separated, replaces the list); exit 3 with one `refused:`
      line when one sets autoCompactEnabled false, a true DISABLE_AUTO_COMPACT or DISABLE_COMPACT in env, or an env
      CLAUDE_CODE_AUTO_COMPACT_WINDOW or autoCompactWindow above 200000 + 33000; else exit 0. An MDM profile,
      registry policy or server-managed policy is not read.

  fleet_compact_cap.py env KEY [VALUE] [--agy-default N] [--cli C]
      VALUE is read from stdin when it is left out; the launch does that, so no value is on a command line (#1024).
      prints the value the lane gets (VALUE itself when it is under the cap or KEY is another variable); a lowered
      value prints a `fleet compact:` warning on stderr (the launch log). Exit 0, or 3 for a refused value.
"""
import os
import re
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
from fleet_roles import CLAUDE_AUTOCOMPACT_BUFFER, COMPACT_CAP  # noqa: E402

CLAUDE_KEY = "CLAUDE_CODE_AUTO_COMPACT_WINDOW"
AGY_KEY = "AGY_CLI_AUTO_COMPACT_OVERRIDE"
_AGY = re.compile(r"^\s*([0-9]+(?:\.[0-9]+)?)\s*([kKmM]?)\s*$")


def warn(msg):
    sys.stderr.write("fleet compact: %s\n" % msg)


def agy_tokens(v):
    """Tokens for an agy count or K/M shorthand, None for a percent or anything else."""
    m = _AGY.match(v)
    if not m:
        return None
    mult = {"": 1, "k": 1000, "m": 1000000}[m.group(2).lower()]
    return int(float(m.group(1)) * mult)


CLAUDE_OFF_KEYS = ("DISABLE_AUTO_COMPACT", "DISABLE_COMPACT")
OC_PURE_KEY = "OPENCODE_PURE"
OC_CONTENT_KEY = "OPENCODE_CONFIG_CONTENT"


class Refused(Exception):
    pass


def truthy(v):
    """The values Claude Code and OpenCode read as on (isEnvTruthy: 1, true, yes, on, any case)."""
    return v.strip().lower() in ("1", "true", "yes", "on")


def guard(key, value, cli):
    """#704: a value that switches the lane's compaction off is refused; an OpenCode config gets the plugin back."""
    if cli == "claude" and key in CLAUDE_OFF_KEYS and truthy(value):
        raise Refused("%s=%s turns Claude Code's compaction off, so this lane would grow past the %d cap; drop it "
                      "(#704)" % (key, value, COMPACT_CAP))
    if cli == "opencode" and key == OC_PURE_KEY and truthy(value):
        raise Refused("%s=%s skips OpenCode's external plugins, the compact plugin that caps this lane at %d "
                      "included; drop it (#704)" % (key, value, COMPACT_CAP))
    if cli == "opencode" and key == OC_CONTENT_KEY:
        import subprocess
        r = subprocess.run([sys.executable, os.path.join(HERE, "fleet_opencode_compact.py"), "merge"], input=value,
                           capture_output=True, text=True, timeout=60)
        err = "".join(l for l in r.stderr.splitlines(True) if not l.startswith("refused:"))
        if err:
            sys.stderr.write(err)
        if r.returncode != 0:
            why = [l[len("refused: "):] for l in r.stderr.splitlines() if l.startswith("refused:")]
            raise Refused("%s from --env: %s" % (key, why[0] if why else "the compact plugin could not be added"))
        new = r.stdout.strip()
        if new != value.strip():
            warn("%s from --env replaces the kit's lane config; the compact plugin entry (capped at %d) is merged "
                 "back into it (#704)" % (key, COMPACT_CAP))
        return new
    return value


def cap(key, value, agy_default=None):
    if key == CLAUDE_KEY:
        top = COMPACT_CAP + CLAUDE_AUTOCOMPACT_BUFFER
        n = agy_tokens(value)  # Claude Code reads a count or a k/M shorthand (500k, 1M), #704
        if n is None:
            from fleet_roles import claude_compact_window
            new = min(claude_compact_window(), top)
            warn("WARNING: %s=%s is not a token count the kit can check against the %d cap; this lane gets %d (#704)"
                 % (key, value, COMPACT_CAP, new))
            return str(new)
        if n > top:
            warn("WARNING: %s=%s compacts above the %d cap; this lane gets %d (#700)" % (key, value, COMPACT_CAP, top))
            return str(top)
        return value
    if key == AGY_KEY:
        n = agy_tokens(value)
        if n is not None and n <= COMPACT_CAP:
            return value
        if not agy_default:
            import fleet_agy_compact
            agy_default = fleet_agy_compact.threshold()
        new = agy_default
        if n is None:
            new = min(int(new), COMPACT_CAP)
            warn("WARNING: %s=%s is not a token count the kit can check against the %d cap; this lane gets %d (#700)"
                 % (key, value, COMPACT_CAP, new))
            return str(new)
        warn("WARNING: %s=%s is above the %d cap; this lane gets %d (#700)" % (key, value, COMPACT_CAP, COMPACT_CAP))
        return str(COMPACT_CAP)
    return value


MANAGED_DIRS = ("/Library/Application Support/ClaudeCode", "/etc/claude-code")


def managed_files():
    dirs = os.environ.get("FLEET_CLAUDE_MANAGED_DIRS")
    dirs = [d for d in dirs.split(":") if d] if dirs is not None else MANAGED_DIRS
    out = []
    for d in dirs:
        f = os.path.join(d, "managed-settings.json")
        if os.path.isfile(f):
            out.append(f)
        dd = os.path.join(d, "managed-settings.d")
        if os.path.isdir(dd):
            out.extend(os.path.join(dd, n) for n in sorted(os.listdir(dd)) if n.endswith(".json"))
    return out


def managed_lift(doc):
    """Why this managed settings document lifts the cap, or None."""
    if not isinstance(doc, dict):
        return None
    top = COMPACT_CAP + CLAUDE_AUTOCOMPACT_BUFFER
    if doc.get("autoCompactEnabled") is False or str(doc.get("autoCompactEnabled")).lower() == "false":
        return "autoCompactEnabled is false"
    env = doc.get("env") if isinstance(doc.get("env"), dict) else {}
    for k in CLAUDE_OFF_KEYS:
        if k in env and truthy(str(env[k])):
            return "env %s=%s" % (k, env[k])
    for where, v in (("env " + CLAUDE_KEY, env.get(CLAUDE_KEY)), ("autoCompactWindow", doc.get("autoCompactWindow"))):
        if v is None:
            continue
        n = agy_tokens(str(v))
        if n is not None and n > top:
            return "%s=%s (above %d)" % (where, v, top)
    return None


def claude_managed():
    import json
    for f in managed_files():
        try:
            with open(f) as fh:
                doc = json.load(fh)
        except (OSError, ValueError) as e:
            warn("note: could not read Claude managed settings %s (%s); not checked" % (f, e))
            continue
        why = managed_lift(doc)
        if why:
            warn("refused: Claude Code managed settings %s set %s, which lifts this lane's %d-token compaction cap and "
                 "ranks above the lane's own --settings (#704); remove it there" % (f, why, COMPACT_CAP))
            return 3
    return 0


def main(argv):
    a = argv[1:]
    if a == ["claude-managed"]:
        return claude_managed()
    agy_default = cli = None
    for flag in ("--agy-default", "--cli"):
        if flag in a:
            i = a.index(flag)
            v = a[i + 1] if i + 1 < len(a) else None
            del a[i:i + 2]
            if flag == "--cli":
                cli = v
            else:
                agy_default = v
    if len(a) == 2 and a[0] == "env":  # issue #1024: the launch pipes the value in, so it is not on a command line
        a.append(sys.stdin.read())
    if len(a) != 3 or a[0] != "env":
        sys.stderr.write(__doc__)
        return 2
    try:
        value = guard(a[1], a[2], cli)
    except Refused as e:
        warn("refused: %s" % e)
        return 3
    print(cap(a[1], value, agy_default))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))

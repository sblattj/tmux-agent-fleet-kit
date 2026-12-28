#!/usr/bin/env python3
"""fleet_skill_local.py: per-skill local add-ons (issue #82).

An add-on is ${FLEET_CONFIG_DIR:-${XDG_CONFIG_HOME:-~/.config}/fleet}/skills/<name>.local.md. It is read on top of
the skill's own text, and where the two conflict the add-on wins. Nothing in the kit (installers, `fleet update`,
`fleet uninstall`) writes or deletes files there; this module only reads.

  fleet skills local <name>     print the add-on (with a one-line header), or nothing; exit 0 either way
  fleet skills path <name>      print the add-on path for <name> (whether or not it exists)
  fleet skills show <name>      print the kit's own SKILL.md for <name>, for a CLI the kit installs no skills into
                                (codex, kiro, opencode); exit 1 when the kit has no such skill
  fleet skills show <name> <f>  print another file of that skill instead (issue #920: the desk skill's rare-cases.md):
                                a plain basename ending in .md in the skill's own dir; a path or a missing file exits 1
  fleet skills local --hook     Claude Code PostToolUse hook (matcher "Skill"): read the hook JSON on stdin, and when
                                the loaded skill has an add-on, print it as hookSpecificOutput.additionalContext.
                                Prints nothing otherwise, and always exits 0 so a broken add-on never blocks a session.

Skill names: a plugin skill arrives as "<plugin>:<name>" (fleet:running-the-decisions-desk). The exact name is tried
first (a file named "<plugin>:<name>.local.md"), then the part after the last ":". This also covers skills shipped by
other packages, since the hook sees every skill load.
"""
import json
import os
import sys
sys.path += {os.path.dirname(os.path.realpath(__file__))}.difference(sys.path)  # this file may be loaded on its own
import fleet_state_guard  # noqa: E402,F401  only the installed kit uses the real records

MAX_BYTES = 64 * 1024


def config_dir():
    d = os.environ.get("FLEET_CONFIG_DIR")
    if d:
        return d
    xdg = os.environ.get("XDG_CONFIG_HOME") or os.path.join(os.path.expanduser("~"), ".config")
    return os.path.join(xdg, "fleet")


def addon_dir():
    return os.path.join(config_dir(), "skills")


def safe(name):
    # a skill name is one path segment; refuse anything that could leave the add-on dir
    return bool(name) and "/" not in name and "\\" not in name and name not in (".", "..") and "\0" not in name


def candidates(skill):
    skill = (skill or "").strip().lstrip("/")
    out = []
    if safe(skill):
        out.append(skill)
    if ":" in skill:
        short = skill.rsplit(":", 1)[1]
        if safe(short) and short not in out:
            out.append(short)
    return out


def addon_path(name):
    return os.path.join(addon_dir(), name + ".local.md")


def find(skill):
    """(name, path, text) of the first add-on that exists for skill, or None."""
    for n in candidates(skill):
        p = addon_path(n)
        if os.path.isfile(p):
            try:
                with open(p, "rb") as f:
                    raw = f.read(MAX_BYTES + 1)
            except OSError:
                continue
            text = raw[:MAX_BYTES].decode("utf-8", "replace")
            if len(raw) > MAX_BYTES:
                text += "\n[add-on truncated at %d bytes]\n" % MAX_BYTES
            if text.strip():
                return n, p, text
    return None


def show(skill, name="SKILL.md"):
    """Refs #527: role texts point at kit skills, and codex, kiro and opencode have no copy of them to load.
    Refs #920: name picks another .md file of the skill's own dir (rare-cases.md), never a path."""
    root = os.path.join(os.path.dirname(os.path.dirname(os.path.realpath(__file__))), "skills")
    if not (safe(name) and name.endswith(".md") and len(name) > 3):
        sys.stderr.write("fleet skills show: %r is not a file name ending in .md (no path, no ..)\n" % name)
        return 1
    for n in candidates(skill):
        if not os.path.isfile(os.path.join(root, n, "SKILL.md")):
            continue
        p = os.path.join(root, n, name)
        if not os.path.isfile(p):
            sys.stderr.write("fleet skills show: the kit's %s skill has no %s; it has: %s\n" % (n, name, ", ".join(
                sorted(f for f in os.listdir(os.path.join(root, n)) if f.endswith(".md")))))
            return 1
        with open(p, encoding="utf-8") as f:
            sys.stdout.write(f.read())
        return 0
    sys.stderr.write("fleet skills show: the kit has no skill %s; it has: %s\n" % (skill, ", ".join(
        sorted(d for d in os.listdir(root) if os.path.isfile(os.path.join(root, d, "SKILL.md"))))))
    return 1


def render(skill, hit):
    n, p, text = hit
    head = ("Local add-on for the %s skill, from %s. Follow it as part of that skill; where it conflicts "
            "with the skill's own text, this add-on wins." % (skill, p))
    return head + "\n\n" + text.rstrip("\n") + "\n"


def hook():
    try:
        data = json.load(sys.stdin)
    except Exception:
        return 0
    if not isinstance(data, dict) or data.get("tool_name") != "Skill":
        return 0
    ti = data.get("tool_input") or {}
    skill = ti.get("skill") if isinstance(ti, dict) else None
    if not isinstance(skill, str):
        return 0
    hit = find(skill)
    if not hit:
        return 0
    event = data.get("hook_event_name") or "PostToolUse"
    sys.stdout.write(json.dumps({"hookSpecificOutput": {"hookEventName": event,
                                                        "additionalContext": render(skill, hit)}}))
    return 0


def usage():
    sys.stderr.write("usage: fleet skills local <name> | fleet skills local --hook | fleet skills path|show <name> | fleet skills show <name> <file>.md\n")
    return 2


def main(argv):
    if not argv or argv[0] in ("-h", "--help"):
        sys.stdout.write(__doc__)
        return 0 if argv else 2
    verb, rest = argv[0], argv[1:]
    if verb == "local" and rest == ["--hook"]:
        try:
            return hook()
        except Exception:
            return 0
    if verb == "show" and len(rest) in (1, 2) and not any(a.startswith("-") for a in rest):
        return show(*rest)
    if verb in ("local", "path") and len(rest) == 1 and not rest[0].startswith("-"):
        if verb == "path":
            c = candidates(rest[0])
            if not c:
                return usage()
            print(addon_path(c[-1]))
            return 0
        hit = find(rest[0])
        if hit:
            sys.stdout.write(render(rest[0], hit))
        return 0
    return usage()


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))

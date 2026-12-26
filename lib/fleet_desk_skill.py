#!/usr/bin/env python3
"""fleet_desk_skill: does a resumed Claude desk hold the current text of its desk skill? (issue #970, part of #920)

Claude Code keeps the text a skill had when the session invoked it. A load is a meta user record whose text is
"Base directory for this skill: DIR\\n\\n<the SKILL.md body without its frontmatter>"; every compaction re-attaches
that stored copy as an `invoked_skills` attachment, never a fresh read of the file. A resume (`fleet desks restart`)
loads nothing either, so a desk runs on the text of its first load until it invokes the skill again.

`check` reads the transcript for the last copy of the desk's skill the session holds (a load or a re-attach, in file
order) and compares it with the file now: DIR/SKILL.md from that copy's base directory when it is still there, else
the kit's skills/<name>/SKILL.md. It prints one line, STATUS|SKILL|DETAIL:

  current   the copy the session holds is the file's body now
  changed   it differs (the resume prompt should make the desk invoke the skill again)
  never     the session never loaded the skill (likewise)
  none      nothing to check: the desk has no desk skill, the transcript or the skill file is missing

  fleet_desk_skill.py check --desk D --transcript F [--root KIT]
  fleet_desk_skill.py prompt --desk D --status changed|never [--root KIT]   the resume prompt line (empty otherwise)

A transcript line that is not JSON is skipped. Exit 0 always on a check; 2 on a usage error.
"""
import argparse
import hashlib
import json
import os
import re
import sys
sys.path += {os.path.dirname(os.path.realpath(__file__))}.difference(sys.path)  # this file may be loaded on its own
import fleet_state_guard  # noqa: E402,F401  only the installed kit uses the real records

# the desk -> its desk skill (the one its brief tells it to load, bin/fleet-desks brief_<DESK>)
DESK_SKILLS = {"DECIDE": "running-the-decisions-desk"}
PREFIX = "Base directory for this skill:"
FRONT = re.compile(r"^---\n.*?\n---\n", re.S)


def body(text):
    """SKILL.md text -> the body Claude Code loads: no frontmatter, outer whitespace stripped."""
    m = FRONT.match(text)
    return (text[m.end():] if m else text).strip()


def split_copy(text):
    """A loaded copy "Base directory for this skill: DIR\\n\\nBODY" -> (DIR, BODY stripped)."""
    head, _, rest = text.partition("\n")
    return head[len(PREFIX):].strip(), rest.strip()


def copies(path, name):
    """Every copy of skill `name` the session got, in file order: (timestamp, dir, body)."""
    out = []
    with open(path, encoding="utf-8", errors="replace") as f:
        for line in f:
            if PREFIX not in line or name not in line:
                continue
            try:
                rec = json.loads(line)
            except ValueError:
                continue
            ts = rec.get("timestamp") or ""
            texts = []
            if rec.get("type") == "user":  # the load itself (api-request-blob replays carry no timestamp: skipped)
                c = (rec.get("message") or {}).get("content")
                if isinstance(c, str):
                    texts.append(c)
                elif isinstance(c, list):
                    texts += [b.get("text", "") for b in c if isinstance(b, dict) and b.get("type") == "text"]
            elif rec.get("type") == "attachment":  # a compaction's re-attach of the stored copy
                a = rec.get("attachment") or {}
                if a.get("type") == "invoked_skills":
                    texts += [s.get("content", "") for s in a.get("skills") or []
                              if isinstance(s, dict) and str(s.get("name", "")).split(":")[-1] == name]
            for t in texts:
                if not t.startswith(PREFIX):
                    continue
                d, b = split_copy(t)
                if os.path.basename(d.rstrip("/")) == name:
                    out.append((ts, d, b))
    return out


def digest(text):
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:12]


def check(desk, transcript, root):
    name = DESK_SKILLS.get(desk.upper())
    if not name:
        return "none", "", "%s has no desk skill" % desk
    skill = "fleet:" + name
    if not transcript or not os.path.isfile(transcript):
        return "none", skill, "no transcript"
    got = copies(transcript, name)
    kit_file = os.path.join(root, "skills", name, "SKILL.md")
    src = kit_file
    if got and os.path.isfile(os.path.join(got[-1][1], "SKILL.md")):
        src = os.path.join(got[-1][1], "SKILL.md")
    if not os.path.isfile(src):
        return "none", skill, "no skill file %s" % src
    with open(src, encoding="utf-8", errors="replace") as f:
        now = body(f.read())
    if not got:
        return "never", skill, "no load of it in this session; %s is %d chars, sha %s" % (src, len(now), digest(now))
    ts, _, held = got[-1]
    detail = "the copy it holds (loaded or re-attached %s) is %d chars, sha %s; %s is %d chars, sha %s" % (
        ts or "at an unknown time", len(held), digest(held), src, len(now), digest(now))
    return ("current" if held == now else "changed"), skill, detail


def prompt(desk, status, root):
    name = DESK_SKILLS.get(desk.upper())
    if not name or status not in ("changed", "never"):
        return ""
    why = ("the text of your desk skill changed since this session last loaded it, and a resume or a compaction only"
           " brings back the old copy" if status == "changed" else "this session never loaded your desk skill")
    return ("[fleet] desk restart of %s (fleet desks restart, issue #970): %s. Before you carry on with your role,"
            " invoke it again with the Skill tool: fleet:%s (with no such skill, read it with: fleet skills show %s)."
            " Its new text replaces the copy you hold; where they differ, the new text wins.\n" % (desk, why, name, name))


def main(argv):
    ap = argparse.ArgumentParser(prog="fleet_desk_skill.py")
    sub = ap.add_subparsers(dest="cmd", required=True)
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    a = sub.add_parser("check")
    a.add_argument("--desk", required=True)
    a.add_argument("--transcript", default="")
    a.add_argument("--root", default=root)
    b = sub.add_parser("prompt")
    b.add_argument("--desk", required=True)
    b.add_argument("--status", required=True)
    b.add_argument("--root", default=root)
    o = ap.parse_args(argv)
    if o.cmd == "check":
        try:
            st, skill, detail = check(o.desk, o.transcript, o.root)
        except OSError as e:
            st, skill, detail = "none", "fleet:" + DESK_SKILLS.get(o.desk.upper(), ""), "could not read: %s" % e
        print("%s|%s|%s" % (st, skill, detail))
    else:
        sys.stdout.write(prompt(o.desk, o.status, o.root))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))

#!/usr/bin/env python3
"""fleet doctor install [--json]: how this kit is installed on this host (issue #83). Read-only: writes nothing.

One line per kit file the installers place, with a verdict:
  linked    a symlink into this kit checkout (always current)
  copied    a copy identical to this kit
  stale     a copy identical to an older kit release (vX.Y.Z)
  edited    a copy that matches neither this kit nor any release
  missing   not installed
  foreign   a symlink, file or MCP entry that points at something else, or a desk.sh that is not the kit's
  ok        present and current (the CLAUDE.md import, the desk goal file)
  optional  not installed and not required (the fleet MCP entry: install --mesh)
Items: the kit skills in each installed CLI's skills dir (~/.claude/skills; the Antigravity config skills dir),
any other desk.sh under those dirs, the rendered rules (AGENTS.fleet.md), the ~/.claude/CLAUDE.md import, the bin
links, the fleet MCP entry in ~/.claude.json, and the desk goal file the DECISIONS page and `fleet decisions desk`
use. Exit 0 when nothing needs a fix, 1 with findings (each names the file and a fix command), 2 on bad usage.
Env: FLEET_PREFIX (~/.local)  FLEET_CONFIG_DIR / XDG_CONFIG_HOME  FLEET_STATE  FLEET_DESK_GOAL  FLEET_AGY_HOME (~/.gemini)
"""
import json
import os
import shlex
import subprocess
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.realpath(os.path.dirname(HERE))
KIT_SKILLS = os.path.join(ROOT, "skills")
KIT_DESK = os.path.join(KIT_SKILLS, "running-the-decisions-desk", "desk.sh")
IGNORE = {".DS_Store", "__pycache__"}
FINDINGS = {"stale", "edited", "missing", "foreign"}


def home():
    return os.path.expanduser("~")


def tilde(p):
    h = home()
    return "~/" + p[len(h) + 1:] if p.startswith(h + "/") else p


def kit_version():
    try:
        with open(os.path.join(ROOT, "VERSION")) as f:
            return f.read().strip()
    except OSError:
        return "unknown"


def files_under(d):
    """{relative path: absolute path} of the regular files under d, following links, skipping IGNORE and backups."""
    out = {}
    for base, dirs, names in os.walk(d, followlinks=True):
        dirs[:] = sorted(x for x in dirs if x not in IGNORE)
        for n in names:
            if n in IGNORE or ".fleet-bak." in n or n.endswith(".pyc"):
                continue
            full = os.path.join(base, n)
            out[os.path.relpath(full, d)] = full
    return out


def same_tree(a, b):
    fa, fb = files_under(a), files_under(b)
    if set(fa) != set(fb):
        return False
    for rel in fa:
        with open(fa[rel], "rb") as x, open(fb[rel], "rb") as y:
            if x.read() != y.read():
                return False
    return True


def git(*args, inp=None):
    try:
        p = subprocess.run(["git", "-C", ROOT] + list(args), input=inp, stdout=subprocess.PIPE,
                           stderr=subprocess.DEVNULL, universal_newlines=True, timeout=30)
    except (OSError, subprocess.TimeoutExpired):
        return None
    return p.stdout if p.returncode == 0 else None


def git_root(path):
    """The top of the git work tree holding path (its nearest existing dir), or "" (issue #80)."""
    d = path
    while d and not os.path.isdir(d):
        d = os.path.dirname(d)
    try:
        p = subprocess.run(["git", "-C", d or "/", "rev-parse", "--show-toplevel"], stdin=subprocess.DEVNULL,
                           stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, universal_newlines=True, timeout=10)
    except (OSError, subprocess.TimeoutExpired):
        return ""
    return p.stdout.strip() if p.returncode == 0 else ""


_TAGS = None


def release_tags():
    """vX.Y.Z tags of this checkout, newest first; [] for a copied tree (no .git) or no git."""
    global _TAGS
    if _TAGS is None:
        if git("rev-parse", "--git-dir") is None:
            _TAGS = []
        else:
            out = git("tag", "--list", "v[0-9]*.[0-9]*.[0-9]*", "--sort=-v:refname") or ""
            _TAGS = [t for t in out.split() if "-" not in t]
    return _TAGS


def blob_ids(paths):
    """git blob ids of the given files (git hash-object, which writes nothing without -w)."""
    if not paths:
        return []
    out = git("hash-object", "--stdin-paths", inp="\n".join(paths) + "\n")
    return out.split() if out else None


def stale_release(name, installed):
    """The newest release tag whose skills/<name>/ tree equals the installed copy, else None."""
    fi = files_under(installed)
    rels = sorted(fi)
    ids = blob_ids([fi[r] for r in rels])
    if ids is None or len(ids) != len(rels):
        return None
    mine = dict(zip(rels, ids))
    for tag in release_tags():
        out = git("ls-tree", "-r", tag, "--", "skills/%s/" % name)
        if not out:
            continue
        theirs = {}
        for line in out.splitlines():
            meta, path = line.split("\t", 1)
            rel = path[len("skills/%s/" % name):]
            if os.path.basename(rel) in IGNORE or rel.endswith(".pyc"):
                continue
            theirs[rel] = meta.split()[2]
        if theirs == mine:
            return tag
    return None


def item(kind, name, path, verdict, fix=None, detail=None):
    return {"kind": kind, "name": name, "path": path, "verdict": verdict, "finding": verdict in FINDINGS,
            "fix": fix, "detail": detail}


def skill_targets():
    """(cli, skills dir, install command) for each CLI whose config dir exists here."""
    t = []
    if os.path.isdir(os.path.join(home(), ".claude")):
        t.append(("claude", os.path.join(home(), ".claude", "skills"), "fleet install claude"))
    agy = os.path.join(os.environ.get("FLEET_AGY_HOME") or os.path.join(home(), ".gemini"), "config")
    if os.path.isdir(agy):
        t.append(("agy", os.path.join(agy, "skills"), "fleet install agy"))
    return t


def check_skills():
    items = []
    kit = sorted(n for n in os.listdir(KIT_SKILLS) if os.path.isdir(os.path.join(KIT_SKILLS, n)))
    for cli, sdir, inst in skill_targets():
        for n in kit:
            src, dst = os.path.join(KIT_SKILLS, n), os.path.join(sdir, n)
            label = "%s skill %s" % (cli, n)
            if os.path.islink(dst):
                real = os.path.realpath(dst)
                if real == os.path.realpath(src):
                    items.append(item("skill", label, dst, "linked"))
                else:
                    items.append(item("skill", label, dst, "foreign", "rm %s && %s" % (shlex.quote(dst), inst),
                                      "a symlink to %s, not this kit" % real))
            elif not os.path.exists(dst):
                items.append(item("skill", label, dst, "missing", inst))
            elif not os.path.isdir(dst):
                items.append(item("skill", label, dst, "foreign", "move %s aside, then %s" % (dst, inst),
                                  "not a directory"))
            elif same_tree(src, dst):
                items.append(item("skill", label, dst, "copied"))
            else:
                tag = stale_release(n, dst)
                if tag:
                    items.append(item("skill", label, dst, "stale", inst, "identical to the %s release" % tag))
                else:
                    why = "differs from this kit (v%s) and from every release" % kit_version()
                    if not release_tags():
                        why = "differs from this kit (v%s); no release history to compare (not a git checkout)" % kit_version()
                    items.append(item("skill", label, dst, "edited",
                                      "diff -r %s %s, keep your changes elsewhere, then %s" % (src, dst, inst), why))
        items.extend(check_foreign_desks(cli, sdir, kit))
    return items


def check_foreign_desks(cli, sdir, kit):
    """A desk.sh in a non-kit skill dir: a session that loads that skill runs another desk helper than the page."""
    out = []
    if not os.path.isdir(sdir):
        return out
    kit_real = os.path.realpath(KIT_DESK)
    for n in sorted(os.listdir(sdir)):
        if n in kit:
            continue
        d = os.path.join(sdir, n, "desk.sh")
        if os.path.isfile(d) and os.path.realpath(d) != kit_real:
            out.append(item("desk.sh", "%s skill %s" % (cli, n), d, "foreign",
                            "point that skill at `fleet decisions desk <verb>` (%s), or remove it" % KIT_DESK,
                            "a desk.sh outside the kit: a session that loads this skill runs a different desk "
                            "helper, and maybe a different desk goal file, than the DECISIONS page"))
    return out


def config_dir():
    return os.environ.get("FLEET_CONFIG_DIR") or os.path.join(
        os.environ.get("XDG_CONFIG_HOME") or os.path.join(home(), ".config"), "fleet")


def rules_values(cfg):
    vals = {"FLEET_HUMAN": os.environ.get("FLEET_HUMAN") or "the human",
            "FLEET_DECIDE": os.environ.get("FLEET_DECIDE") or "DECIDE",
            "FLEET_ROUTE": os.environ.get("FLEET_ROUTE") or "ROUTE"}
    try:
        with open(os.path.join(cfg, "rules.env")) as f:
            for line in f:
                k, _, v = line.strip().partition("=")
                if k in vals and not os.environ.get(k):
                    vals[k] = " ".join(shlex.split(v)) if v else ""
    except OSError:
        pass
    return vals


def render_rules(cfg):
    """The same text fc_render_rules (install/common.sh) writes, rendered in memory."""
    with open(os.path.join(ROOT, "rules", "AGENTS.fleet.md")) as f:
        body = f.read()
    v = rules_values(cfg)
    body = body.replace("{{HUMAN}}", v["FLEET_HUMAN"]).replace("{{DECIDE}}", v["FLEET_DECIDE"]) \
        .replace("{{ROUTE}}", v["FLEET_ROUTE"])
    return ("<!-- AGENTS.fleet.md v%s, generated by the fleet kit from rules/AGENTS.fleet.md; edit the kit, not "
            "this copy -->\n" % kit_version()) + body


def check_rules():
    cfg = config_dir()
    md = os.path.join(cfg, "AGENTS.fleet.md")
    items = []
    if not os.path.isfile(md):
        items.append(item("rules", "AGENTS.fleet.md", md, "missing", "fleet rules refresh (or fleet install claude)"))
    else:
        with open(md) as f:
            have = f.read()
        if have == render_rules(cfg):
            items.append(item("rules", "AGENTS.fleet.md", md, "copied"))
        else:
            first = have.split("\n", 1)[0]
            cur = "v%s," % kit_version()
            if first.startswith("<!-- AGENTS.fleet.md v") and cur not in first:
                items.append(item("rules", "AGENTS.fleet.md", md, "stale", "fleet rules refresh",
                                  first.split()[2].rstrip(",") + " rendered; this kit is v" + kit_version()))
            else:
                items.append(item("rules", "AGENTS.fleet.md", md, "edited",
                                  "fleet rules refresh (edit rules/AGENTS.fleet.md in the kit, not this copy)"))
    if os.path.isdir(os.path.join(home(), ".claude")):
        cm = os.path.join(home(), ".claude", "CLAUDE.md")
        line = "@" + tilde(md)
        text = ""
        if os.path.isfile(cm):
            with open(cm) as f:
                text = f.read()
        # issue #80: a symlinked or git-tracked CLAUDE.md is the user's to edit; the one line may sit there bare
        managed = os.path.islink(cm) or git_root(os.path.realpath(cm)) != ""
        bare = line in [l.strip() for l in text.splitlines()]
        if "<!-- fleet-rules:begin -->" not in text and bare:
            items.append(item("import", "CLAUDE.md fleet rules import", cm, "ok", detail=line + " (added by hand)"))
        elif "<!-- fleet-rules:begin -->" not in text and managed:
            items.append(item("import", "CLAUDE.md fleet rules import", cm, "missing",
                              "add the line %s to %s (the installer leaves a symlinked or git-tracked CLAUDE.md alone)"
                              % (line, os.path.realpath(cm))))
        elif "<!-- fleet-rules:begin -->" not in text:
            items.append(item("import", "CLAUDE.md fleet rules import", cm, "missing", "fleet install claude"))
        else:
            block = text.split("<!-- fleet-rules:begin -->", 1)[1].split("<!-- fleet-rules:end -->", 1)[0]
            if block.strip() == line:
                items.append(item("import", "CLAUDE.md fleet rules import", cm, "ok", detail=line))
            else:
                items.append(item("import", "CLAUDE.md fleet rules import", cm, "stale", "fleet install claude",
                                  "the fleet-rules block is not the one line %s (an old inline block?)" % line))
    return items


def check_bins():
    pb = os.path.join(os.environ.get("FLEET_PREFIX") or os.path.join(home(), ".local"), "bin")
    items = []
    for b in ("fleet", "fleet-goal", "tafk"):
        link, want = os.path.join(pb, b), os.path.join(ROOT, "bin", b)
        if os.path.islink(link):
            if os.path.realpath(link) == os.path.realpath(want):
                items.append(item("bin", b, link, "linked"))
            else:
                items.append(item("bin", b, link, "foreign", "ln -sfn %s %s" % (want, link),
                                  "points at %s" % os.path.realpath(link)))
        elif os.path.exists(link):
            items.append(item("bin", b, link, "foreign", "move %s aside, then fleet install claude" % link,
                              "not a symlink"))
        else:
            items.append(item("bin", b, link, "missing", "fleet install claude"))
    return items


def check_mcp():
    cj = os.path.join(home(), ".claude.json")
    if not os.path.isfile(cj):
        return []
    try:
        with open(cj) as f:
            srv = (json.load(f).get("mcpServers") or {}).get("fleet")
    except (OSError, ValueError):
        return [item("mcp", "fleet MCP entry", cj, "foreign", None, "~/.claude.json is not plain JSON")]
    if not srv:
        return [item("mcp", "fleet MCP entry", cj, "optional", None, "not registered user-wide; lanes get it from fleet launch (--mcp-config). Add it for plain sessions: fleet install claude --mesh")]
    want = os.path.join(ROOT, "lib", "fleet_mesh.py")
    args = [os.path.realpath(a) if os.path.isabs(a) else a for a in (srv.get("args") or [])]
    if os.path.realpath(want) in args:
        return [item("mcp", "fleet MCP entry", cj, "linked", detail="python3 %s serve" % want)]
    return [item("mcp", "fleet MCP entry", cj, "foreign",
                 "claude mcp remove --scope user fleet && fleet install claude --mesh",
                 "runs %s, not this kit" % " ".join([srv.get("command") or ""] + (srv.get("args") or [])))]


def check_desk_goal():
    st = os.environ.get("FLEET_STATE") or os.path.join(
        os.environ.get("XDG_STATE_HOME") or os.path.join(home(), ".local", "state"), "fleet")
    g = os.environ.get("FLEET_DESK_GOAL") or os.path.join(st, "desk.goal.json")
    if os.path.isfile(g):
        return [item("desk-goal", "desk goal file", g, "ok")]
    return [item("desk-goal", "desk goal file", g, "missing",
                 'fleet-goal new %s --goal "Run the decisions desk" --report-to ROUTE' % g,
                 "the DECISIONS page and `fleet decisions desk` use this file; a desk on another goal file is "
                 "invisible to the page")]


def doctor():
    return check_skills() + check_rules() + check_bins() + check_mcp() + check_desk_goal()


def main(argv):
    args = argv[1:]
    if not args or args[0] in ("-h", "--help", "help"):
        sys.stdout.write(__doc__)
        return 0 if args else 2
    if args[0] != "install":
        sys.stderr.write("usage: fleet doctor install [--json]\n")
        return 2
    rest = args[1:]
    bad = [a for a in rest if a != "--json"]
    if bad:
        sys.stderr.write("fleet doctor install: unknown argument %s\n" % bad[0])
        return 2
    items = doctor()
    n = sum(1 for i in items if i["finding"])
    if "--json" in rest:
        print(json.dumps({"kit": ROOT, "version": kit_version(), "ok": n == 0, "findings": n, "items": items},
                         indent=2))
    else:
        print("kit: %s (v%s)" % (ROOT, kit_version()))
        for i in items:
            print("%-8s %-10s %s  %s" % (i["verdict"], i["kind"], i["name"], i["path"]))
            if i["detail"]:
                print("         %s" % i["detail"])
            if i["finding"] and i["fix"]:
                print("         fix: %s" % i["fix"])
        print("doctor install: %s" % ("clean" if n == 0 else "%d finding(s)" % n))
    return 0 if n == 0 else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv))

#!/usr/bin/env python3
"""fleet doctor install [--json]: how this kit is installed on this host (issue #83). Read-only: writes nothing.
fleet doctor roles [--json]: validate the box's roles.toml (issue #143): exit 1 with `roles.toml:LINE: key K: why`,
then the resolved setting per role and where it came from (file or kit). `doctor install` lists it as one item.
fleet doctor adapters [--json]: the pinned ACP adapters (issue #300, lib/acp-adapters.json): pinned vs newest vs the
date each newer version clears the npm release-age gate, and a warning when an adapter's bundled CLI is older than the
installed one while CLAUDE_CODE_EXECUTABLE / CODEX_PATH is unset. Asks the npm registry; lib/fleet_acp_adapters.py.

One line per kit file the installers place, with a verdict:
  linked    a symlink into this kit checkout (always current)
  copied    a copy identical to this kit
  stale     a copy identical to an older kit release (vX.Y.Z or an rc), a CLI whose kit files an older kit wrote
            last (cli-files, issue #542: fleet update could not refresh it; fix with fleet install CLI), a codex CLI whose catalog lacks the model a
            codex lane would get (issue #669), or a live desk running role text older than the
            kit's roles/<role>.md (issue #590: fix with fleet desks restart NAME), or a whosaid older than the
            version outbox.json needs (issue #599: 1.64.0 for send --approval-file, 1.65.0 for drafts stage-file or
            send --snapshot, 1.66.0 for adapter.posted)
  edited    a copy that matches neither this kit nor any release
  missing   not installed, or (outbox-replies, issue #890) an app whose drafts go out from here has no replies.APP
            setting in outbox.json, so the kit can't look for a new reply and sends nothing: the fix is the exact line,
            the detail the read-check command that proves it;
            with sending switched off it is only optional
  foreign   a symlink, file or MCP entry that points at something else, or a desk.sh that is not the kit's
  ok        present and current (the CLAUDE.md import, the desk goal file, the Claude Code plugin, a live desk's
            role text)
  optional  not installed and not required (the fleet MCP entry: install --mesh; a desk goal file nothing needs yet,
            issue #472), or a CLI the kit is not in use for
  invalid   a roles.toml that fails `fleet roles check` (issue #143; each bad key is ignored until fixed, the rest of
            the file applies, issue #676), or a desk goal file
            the desk can't use, one that lacks an open desk call, or a call store that can't be read (issue #472), or
            an installed Kiro role file whose role block is missing or broken (kiro-role, issue #436; an open Kiro lane
            without the guard in its own home, or a Kiro too old to read it there, is stale)
  hint      not a finding, a note: an agy or kiro DECIDE wakes only by a typed pointer (issue #663), the plugin is on and the user scope has its own cdp-toolkit, so restart sessions
            that were open when the plugin was turned on (issue #95), or the call store is busy, so its open calls were
            not checked (issue #472), or whosaid printed no version or outbox.json can't be read (issue #599), or
            agy's config/mcp_config.json has no enabled fleet server (agy-mesh, issue #666: kit lanes then get the
            mesh from their per-lane launch agent; fix with fleet install agy)
  blocks    the role guard hook of agy lanes giving a wrong answer or none (agy-guard, issue #436; a live agy lane started
            without the hook is stale), or a Claude settings file with a rule that turns off the dangerous-rm waiver, so bypass lanes stop on
            Claude's rm safety prompt (issue #88: any deny/ask rule on Bash, Edit or Read, a PermissionRequest
            hook, or blockReadsOutsideWorkingDirectories), CLAUDE_CODE_DISABLE_DANGEROUS_RM_TIMEOUT set in a
            settings env block or this shell (the prompt then never times out), or a malformed/non-object
            antigravity-cli/settings.json that freezes agy lanes at 'Settings Error' on startup, or (desk-pane, issue
            #824) a DECIDE or OUTBOX desk whose live session runs in a pane the roster does not register, so its
            outbox previews and its peer_send are refused (fix with fleet desks adopt NAME)
Items: the Claude Code plugin `fleet` (issue #79: the settings keys in ~/.claude/settings.json that make claude load
it from this checkout; the kit skills are fleet:<name>), any old kit skill copy or link left in ~/.claude/skills
(stale: the plugin serves it now), the kit skills in the Antigravity config skills dir and antigravity-cli/settings.json
JSON validity, any other desk.sh under
those dirs, the rendered rules (AGENTS.fleet.md), the ~/.claude/CLAUDE.md import, the bin
links, the fleet MCP entry in ~/.claude.json, the Claude user and managed settings that lanes inherit (rm waiver,
issue #88), the desk goal file the DECISIONS page and `fleet decisions desk`
use, roles.toml (invalid: it fails `fleet roles check`), and each live desk's role text against the kit's
roles/<role>.md (desk-role, issue #590: the guard is read live on every call, the role prompt only at launch), and
how each live DECIDE wakes when an ask lands (doorbell, issue #663: ok for a Claude hook or a codex/opencode channel,
a hint for agy and kiro, which only have the guarded typed pointer), and
the installed whosaid against the minimum the box's outbox.json needs (whosaid, issue #599: `whosaid --version` runs
once with a timeout; no outbox.json, no whosaid command in it, or no whosaid on PATH is optional), and the lane
login shells (tmux-guard, issue #673: a `zsh -lc` and a `bash -lc` with the lane's PATH, ZDOTDIR and BASH_ENV and
your own profile must find lib/pr-shim/tmux; a profile that puts another tmux first blocks), and the tmux socket (tmux-socket, issue
#680: ok on the fleet's own tmux -L socket, where a full-path, env -i and /bin/sh -l tmux with a lane's env each
miss the fleet session; hint on an old default-socket fleet; blocks when both servers hold the session), and the
running info pane (info-pane, issue #813: $FLEET_STATE/info-pane.json, which the pane writes; stale when its pid is
live and it runs an older version than VERSION, ok when it runs this one, no item without a live pane)), and static
credentials (cred-env, issue #875: CLAUDE_CODE_OAUTH_TOKEN in the fleet tmux server's env, or a static credential in
a live lane's process env, blocks, named but never printed). Issue #669: on a box that runs codex lanes,
one codex item per model a codex lane would get, from that codex binary's own catalog (`codex debug models`, no turn,
lib/fleet_codex_model.py): ok when it lists the model, stale when it does not (an older codex-cli refuses a newer
model at the first turn), hint when it could not tell (FLEET_CODEX_MODEL_CHECK=0 skips it). Exit 0 when nothing needs a fix, 1 with findings (each names the file and a fix command), 2 on bad usage.
Issue #284: the Claude and agy items appear only for a CLI the kit is in use for: listed in FLEET_CLIS (env or
rules.env; when set it is the whole answer), else an install marker ($FLEET_CONFIG_DIR/installed/<cli>), a roster lane
with that cli, or the kit's own files in its config. Any other CLI with a config dir here is one `optional` cli item.
Env: FLEET_PREFIX (~/.local)  FLEET_CONFIG_DIR / XDG_CONFIG_HOME  FLEET_STATE  FLEET_DESK_GOAL  FLEET_AGY_HOME (~/.gemini)
     FLEET_CLIS  FLEET_OUTBOX_CONFIG  FLEET_WHOSAID_VERSION_TIMEOUT (5 seconds)
"""
import contextlib
import fcntl
import glob
import io
import json
import os
import re
import shlex
import shutil
import stat
import subprocess
import sys
import tempfile
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import fleet_rules_env  # noqa: E402
import fleet_rows  # noqa: E402

ROOT = os.path.realpath(os.path.dirname(HERE))
KIT_SKILLS = os.path.join(ROOT, "skills")
KIT_DESK = os.path.join(KIT_SKILLS, "running-the-decisions-desk", "desk.sh")
IGNORE = {".DS_Store", "__pycache__"}
FINDINGS = {"stale", "edited", "missing", "foreign", "blocks", "invalid"}
RUN_TS = time.strftime("%Y%m%d%H%M%S")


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
    """Every version tag the kit ships (vX.Y.Z and its pre-releases such as vX.Y.Z-rc.N), newest first, with a final
    release ahead of its own rcs, so a tree the same in v1.0.0 and v1.0.0-rc.17 is named v1.0.0 (issue #624: an
    old-rc copy reads as stale, named for its rc, not as edited); [] for a copied tree (no .git) or no git."""
    global _TAGS
    if _TAGS is None:
        if git("rev-parse", "--git-dir") is None:
            _TAGS = []
        else:
            # versionsort.suffix=- sorts vX.Y.Z-anything before vX.Y.Z, whatever the user's git config says
            out = git("-c", "versionsort.suffix=-", "tag", "--list", "v[0-9]*.[0-9]*.[0-9]*", "--sort=-v:refname") or ""
            _TAGS = out.split()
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


def state_dir():
    return os.environ.get("FLEET_STATE") or os.path.join(
        os.environ.get("XDG_STATE_HOME") or os.path.join(home(), ".local", "state"), "fleet")


def agy_config():
    return os.path.join(os.environ.get("FLEET_AGY_HOME") or os.path.join(home(), ".gemini"), "config")


def claude_dir():
    return os.environ.get("CLAUDE_CONFIG_DIR") or os.path.join(home(), ".claude")


def kit_skill_names():
    return sorted(n for n in os.listdir(KIT_SKILLS) if os.path.isdir(os.path.join(KIT_SKILLS, n)))


# ---- issue #284: which CLIs the kit is in use for. A CLI's config dir or binary alone is not enough (agy's config dir
# exists wherever agy ran, with or without the kit), so a CLI is checked only when one of these says so:
#   FLEET_CLIS (env, else rules.env)   the list, when set, is the whole answer ("claude codex", commas or spaces)
#   an install marker                  $FLEET_CONFIG_DIR/installed/<cli>, written by install/<cli>.sh
#   a roster lane                      any $FLEET_STATE/roster.json entry with that cli
#   the kit's own files in its config  installs from before the marker (plugin keys, the rules import, kit skills...)
def setting_clis():
    v = os.environ.get("FLEET_CLIS")
    if v is None:
        try:
            with open(os.path.join(config_dir(), "rules.env"), encoding="utf-8", errors="surrogateescape") as f:
                for line in f:
                    k, _, val = line.strip().partition("=")
                    if k == "FLEET_CLIS":
                        v = " ".join(shlex.split(val)) if val else ""
        except (OSError, ValueError):
            pass
    if v is None or not v.strip():
        return None
    return set(x for x in re.split(r"[,\s]+", v.strip()) if x)


def roster_clis():
    try:
        with open(os.path.join(state_dir(), "roster.json")) as f:
            r = json.load(f)
    except (OSError, ValueError):
        return set()
    rows = r.values() if isinstance(r, dict) else (r if isinstance(r, list) else [])
    return set(e.get("cli") for e in rows if isinstance(e, dict) and e.get("cli"))


def claude_footprint():
    """The kit's own files in the Claude config: plugin keys, the rules import, an old kit skill, the fleet MCP entry."""
    cdir = claude_dir()
    try:
        with open(os.path.join(cdir, "settings.json")) as f:
            st = json.load(f)
        if (st.get("extraKnownMarketplaces") or {}).get(MARKETPLACE) or PLUGIN_ID in (st.get("enabledPlugins") or {}):
            return "the fleet plugin keys in settings.json"
    except (OSError, ValueError, AttributeError):
        pass
    chain = claude_md_chain(os.path.join(home(), ".claude", "CLAUDE.md"))
    p = next((p for p, t in chain if "<!-- fleet-rules:begin -->" in t), None) or \
        imports_file(chain, os.path.join(config_dir(), "AGENTS.fleet.md"))
    if p:
        return "the fleet rules import in %s" % tilde(p)
    sd = os.path.join(home(), ".claude", "skills")
    if any(os.path.lexists(os.path.join(sd, n)) for n in kit_skill_names()):
        return "an old kit skill in ~/.claude/skills"
    try:
        with open(os.path.join(home(), ".claude.json")) as f:
            if (json.load(f).get("mcpServers") or {}).get("fleet"):
                return "the fleet MCP entry in ~/.claude.json"
    except (OSError, ValueError, AttributeError):
        pass
    return None


def agy_footprint():
    cfg = agy_config()
    if os.path.isfile(os.path.join(cfg, "rules", "fleet-rules.md")):
        return "rules/fleet-rules.md"
    if glob.glob(os.path.join(cfg, "agents", "fleet-*.md")):
        return "the fleet agents"
    try:
        with open(os.path.join(cfg, "mcp_config.json")) as f:
            if (json.load(f).get("mcpServers") or {}).get("fleet"):
                return "the fleet MCP entry"
    except (OSError, ValueError, AttributeError):
        pass
    sd = os.path.join(cfg, "skills")
    if any(os.path.lexists(os.path.join(sd, n)) for n in kit_skill_names()):
        return "kit skills"
    return None


def cli_in_use(cli):
    """(in use?, why) for claude or agy (issue #284)."""
    listed = setting_clis()
    if listed is not None:
        return (cli in listed, "%s FLEET_CLIS (%s)" % ("listed in" if cli in listed else "not in",
                                                       " ".join(sorted(listed))))
    if os.path.exists(os.path.join(config_dir(), "installed", cli)):
        return True, "installed by install/%s.sh" % cli
    if cli in roster_clis():
        return True, "a %s lane in the roster" % cli
    fp = claude_footprint() if cli == "claude" else agy_footprint() if cli == "agy" else None
    if fp:
        return True, "kit files found: " + fp
    return False, "no install marker, no %s lane in the roster, no kit files in its config" % cli


def check_cli_files():
    """Issue #542: a CLI whose kit files were last written by an older kit than this one. The installers and every
    refresh (install/rules.sh) write that version to installed/<cli>; a marker with no version says nothing."""
    out, listed, kit = [], setting_clis(), version_tuple(kit_version())
    for cli in ("claude", "codex", "opencode", "kiro", "agy"):
        path = os.path.join(config_dir(), "installed", cli)
        if listed is not None and cli not in listed:
            continue
        try:
            with open(path, encoding="utf-8", errors="replace") as f:
                have = (f.read().split() or [""])[0]
        except OSError:
            continue
        if kit and version_tuple(have) and version_tuple(have) < kit and cli_bin(cli):  # a removed CLI needs nothing
            fix = "fleet install %s --no-desks" % cli
            if cli == "agy" and git_root(os.path.join(agy_config(), "skills")):
                fix += " --allow-git-dir"  # the installer refuses a git repo without it (issue #81)
            skills = os.path.join(agy_config(), "skills")
            have_skills = [n for n in os.listdir(KIT_SKILLS) if os.path.lexists(os.path.join(skills, n))]
            linked = [n for n in have_skills if os.path.islink(os.path.join(skills, n))]
            if cli == "agy" and linked == have_skills and any(
                    os.path.realpath(os.path.join(skills, n)) == os.path.realpath(os.path.join(KIT_SKILLS, n)) for n in linked):
                fix += " --link"  # without it linked skills turn into copies; with copies among them it replaces those
            out.append(item("cli-files", "%s files" % cli, path, "stale", fix,
                            "last written by %s; this kit is v%s%s" % (have, kit_version(), role_files_elsewhere(cli))))
    return out


def role_files_elsewhere(cli):
    """A hint for a CLI with a marker but no role files where the kit looks: the fix would install a second set there."""
    var, default, pattern = {
        "codex": ("CODEX_HOME", ".codex", "fleet-*.config.toml"),
        "kiro": ("KIRO_HOME", ".kiro", "agents/fleet-*.json"),
        "agy": ("FLEET_AGY_HOME", ".gemini", "config/agents/fleet-*.md"),
        "opencode": ("FLEET_OC_CONFIG_DIR", "", "opencode.json"),
    }.get(cli, (None, None, None))
    if not var:
        return ""
    root = os.environ.get(var) or os.path.join(home(), default)
    if cli == "opencode" and not os.environ.get(var):
        root = os.path.join(os.environ.get("XDG_CONFIG_HOME") or os.path.join(home(), ".config"), "opencode")
    found = glob.glob(os.path.join(glob.escape(root), pattern))
    if cli == "opencode" and found:
        try:
            with open(found[0], encoding="utf-8", errors="replace") as f:
                found = '"fleet-' in f.read()
        except OSError:
            pass
    if found:
        return ""
    return "; no role files in %s: if they are in another folder, set %s to it first" % (root, var)


def version_tuple(v):
    m = re.fullmatch(r"v?(\d+)\.(\d+)\.(\d+)", v)
    return tuple(int(x) for x in m.groups()) if m else None


def unused_item(cli, path, why):
    return item("cli", cli, path, "optional", None,
                "the kit is not in use for %s here (%s); not checked. To use it: fleet install %s, or list it in "
                "FLEET_CLIS in rules.env" % (cli, why, cli))


def skill_targets():
    """(cli, skills dir, install command) for each CLI whose config dir exists here and that the kit is in use for."""
    t = []
    agy = agy_config()
    if os.path.isdir(agy) and cli_in_use("agy")[0]:
        t.append(("agy", os.path.join(agy, "skills"), "fleet install agy"))
    return t


def check_skills():
    items = []
    kit = kit_skill_names()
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


PLUGIN_ID, MARKETPLACE = "fleet@fleet-kit", "fleet-kit"


def check_plugin():
    """issue #79: claude loads the kit as the plugin fleet@fleet-kit, from the marketplace dir in settings.json.
    The settings keys are the whole install (claude installs and loads the plugin from them at start)."""
    cdir = claude_dir()
    if not os.path.isdir(cdir):
        return []
    sp = os.path.join(cdir, "settings.json")
    label = "claude plugin %s" % PLUGIN_ID
    try:
        with open(sp) as f:
            st = json.load(f)
    except FileNotFoundError:
        st = {}
    except (OSError, ValueError):
        return [item("plugin", label, sp, "foreign", None, "~/.claude/settings.json is not plain JSON")]
    src = (((st.get("extraKnownMarketplaces") or {}).get(MARKETPLACE) or {}).get("source") or {})
    on = (st.get("enabledPlugins") or {}).get(PLUGIN_ID)
    path = src.get("path") if src.get("source") == "directory" else None
    if not src and not on:
        return [item("plugin", label, sp, "missing", "fleet install claude",
                     "the fleet skills (fleet:<name>) and the plugin's MCP servers do not load in your own sessions; "
                     "lanes still get them (fleet launch passes --plugin-dir)")]
    if path and not os.path.isdir(path):
        # issue #284: the checkout was moved or deleted; claude keeps serving its cached copy. The installer re-points
        # a gone marketplace dir in place (`marketplace add` over the name), so no `marketplace remove` step, which
        # can fail with "not found" and stop an && chain; --no-desks because a plain install ends with desks up
        return [item("plugin", label, sp, "foreign", "fleet install claude --no-desks",
                     "marketplace %s is %s, which no longer exists (moved or deleted checkout); claude keeps serving "
                     "its cached copy of the old plugin" % (MARKETPLACE, path))]
    if not path or os.path.realpath(path) != ROOT:
        return [item("plugin", label, sp, "foreign", "claude plugin marketplace add %s" % shlex.quote(ROOT),
                     "marketplace %s is %s, not this kit; `marketplace add` re-points it here in place"
                     % (MARKETPLACE, path or json.dumps(src)))]
    if on is not True:
        return [item("plugin", label, sp, "missing", "claude plugin enable %s" % PLUGIN_ID,
                     "the marketplace points at this kit but the plugin is not enabled")]
    return [item("plugin", label, sp, "ok", detail="loads from %s" % ROOT)] + cdp_toolkit_hint(cdir, st)


def cdp_toolkit_hint(cdir, st):
    """issue #95: the plugin is on and the user scope has its own cdp-toolkit. A session that was open when the plugin
    was turned on can show a failed cdp-toolkit (ENOENT) or the plugin's in place of yours until restarted; a fresh
    session is fine. A hint, not a finding."""
    cj = os.path.join(cdir, ".claude.json") if os.environ.get("CLAUDE_CONFIG_DIR") else os.path.join(home(), ".claude.json")
    try:
        with open(cj) as f:
            user = (json.load(f).get("mcpServers") or {}).get("cdp-toolkit")
    except (OSError, ValueError):
        return []
    if not user:
        return []
    deny = "plugin:fleet:cdp-toolkit"
    denied = any(isinstance(d, dict) and d.get("serverName") == deny for d in (st.get("deniedMcpServers") or []))
    keep = ("your deny of %s keeps it at the next start" % deny if denied else
            "a new session loads both it and %s; to keep only yours add {\"serverName\": \"%s\"} to deniedMcpServers"
            % (deny, deny))
    return [item("plugin", "cdp-toolkit in the user scope and the plugin", cj, "hint", None,
                 "restart Claude sessions that were open when the plugin was turned on: until restarted they may show the "
                 "plugin's cdp-toolkit, or a failed one (ENOENT), in place of yours (#95); %s" % keep)]


def check_old_claude_skills():
    """Kit skills an install before the plugin copied or linked into ~/.claude/skills: they still load, under the
    bare name, next to fleet:<name>, and a copy never updates."""
    sdir = os.path.join(home(), ".claude", "skills")
    if not os.path.isdir(sdir):
        return []
    kit = sorted(n for n in os.listdir(KIT_SKILLS) if os.path.isdir(os.path.join(KIT_SKILLS, n)))
    out = []
    for n in kit:
        src, dst = os.path.join(KIT_SKILLS, n), os.path.join(sdir, n)
        label = "claude skill %s" % n
        if os.path.islink(dst) and os.path.realpath(dst) == os.path.realpath(src):
            out.append(item("skill", label, dst, "stale", "rm %s" % shlex.quote(dst),
                            "an old link to this kit: the plugin serves it as fleet:%s, so it loads twice" % n))
        elif os.path.islink(dst):
            continue  # the user's own skill under that name: not the kit's to judge
        elif os.path.isdir(dst) and same_tree(src, dst):
            out.append(item("skill", label, dst, "stale", "rm -rf %s" % shlex.quote(dst),
                            "an old copy, the same as this kit (v%s): the plugin serves it as fleet:%s; this copy "
                            "never updates" % (kit_version(), n)))
        elif os.path.isdir(dst) and stale_release(n, dst):
            out.append(item("skill", label, dst, "stale", "rm -rf %s" % shlex.quote(dst),
                            "an old copy, the same as the %s release: the plugin serves it as fleet:%s; this copy "
                            "never updates" % (stale_release(n, dst), n)))
        elif os.path.exists(dst):
            # issue #284: lines no kit release has may be local edits, so a move to a backup dir, never rm -rf
            bak = os.path.join(state_dir(), "install-backups", "claude-skills")
            addon = os.path.join(config_dir(), "skills", n + ".local.md")
            why = "matches neither this kit (v%s) nor any release" % kit_version()
            if not release_tags():
                why = "differs from this kit (v%s); no release history to compare (not a git checkout)" % kit_version()
            out.append(item("skill", label, dst, "edited",
                            "mkdir -p %s && mv %s %s" % (shlex.quote(bak), shlex.quote(dst),
                                                         shlex.quote(os.path.join(bak, n + "." + RUN_TS))),
                            "an old copy that %s, so it may hold local edits (diff -r %s %s); keep those lines in "
                            "%s (the per-skill add-on), then move the copy aside; the plugin serves it as fleet:%s"
                            % (why, src, dst, tilde(addon), n)))
    return out + check_foreign_desks("claude", sdir, kit)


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


NAME_KEYS = ("FLEET_HUMAN", "FLEET_DECIDE", "FLEET_ROUTE")


def rules_values(cfg):
    """(values, env_differs): the names the rules copy was rendered with and the rules scope. Raises
    fleet_rules_env.Bad for a line the installers refuse.

    Issue #822: the names come from rules.env first, as every installer, fleet rules refresh and fleet update render
    them (#540); the environment fills only a name rules.env lacks. So a pane whose environment holds another name (a
    stale one in the fleet tmux server, or the first word of a two-word name) does not make an untouched copy look
    edited. env_differs lists the name keys whose environment value differs from the saved one, so the detail can say
    that name was not used and how to rename. The scope keeps the environment first, as bin/fleet reads it."""
    path = os.path.join(cfg, "rules.env")
    env_first = fleet_rules_env.read(path, keep_saved=False)
    saved = fleet_rules_env.read(path, keep_saved=True)
    values = dict(env_first, **{k: saved[k] for k in NAME_KEYS})
    return values, [k for k in NAME_KEYS if env_first[k] != saved[k]]


# issue #578: Claude Code's memory docs: "Imported files can recursively import other files, with a maximum depth of
# four hops." CLAUDE.md -> a.md is one hop, so a.md's own @ lines load files at hop two, and so on.
IMPORT_HOPS = 4
IMPORT_RE = re.compile(r"(?:^|(?<=\s))@((?:\\ |[^\s])+)")


def import_targets(path, text):
    """The files the @path imports in text name, parsed the way Claude Code's docs say: anywhere in a line, a
    backslash before each space in a path, not inside a code span or a fenced code block, not a quoted path. A relative
    path is taken from the file that holds it (and, for a symlinked file, from where the link points too)."""
    out, fence = [], None
    for l in text.splitlines():
        m = re.match(r"\s*(`{3,}|~{3,})", l)
        if m:
            if fence is None:
                fence = m.group(1)
            elif m.group(1)[0] == fence[0] and len(m.group(1)) >= len(fence) and not l.strip()[len(m.group(1)):]:
                fence = None
            continue
        if fence is not None:
            continue
        l = re.sub(r"(`+).*?\1", " ", l)
        for raw in IMPORT_RE.findall(l):
            if raw[0] in "\"'":
                continue
            p = os.path.expanduser(raw.replace("\\ ", " "))
            if os.path.isabs(p):
                out.append(os.path.normpath(p))
                continue
            for d in dict.fromkeys([os.path.dirname(path), os.path.dirname(os.path.realpath(path))]):
                out.append(os.path.normpath(os.path.join(d, p)))
    return out


def claude_md_chain(cm, hops=IMPORT_HOPS):
    """CLAUDE.md and every file it imports whose own imports Claude Code still follows within hops (so a file that
    one of these imports is loaded): [(path, text)], each file once (a cycle ends), a missing, unreadable or
    not-regular file skipped (issue #578)."""
    out, seen, level = [], set(), [cm]
    for _ in range(hops):
        nxt = []
        for p in level:
            real = os.path.realpath(p)
            if real in seen or not os.path.isfile(p):
                continue
            seen.add(real)
            try:
                with open(p, encoding="utf-8", errors="surrogateescape") as f:
                    text = f.read()
            except (OSError, ValueError):
                continue
            out.append((p, text))
            nxt += import_targets(p, text)
        level = nxt
    return out


def imports_file(chain, target):
    """The first file in chain that imports target, or None."""
    want = {os.path.normpath(target), os.path.realpath(target)}
    for p, t in chain:
        if any(q in want or os.path.realpath(q) in want for q in import_targets(p, t)):
            return p
    return None


def render_rules(v):
    """The same text fc_render_rules (install/common.sh) writes, rendered in memory."""
    with open(os.path.join(ROOT, "rules", "AGENTS.fleet.md"), encoding="utf-8") as f:
        body = f.read()
    body = body.replace("{{HUMAN}}", v["FLEET_HUMAN"]).replace("{{DECIDE}}", v["FLEET_DECIDE"]) \
        .replace("{{ROUTE}}", v["FLEET_ROUTE"])
    return ("<!-- AGENTS.fleet.md v%s, generated by the fleet kit from rules/AGENTS.fleet.md; edit the kit, not "
            "this copy -->\n" % kit_version()) + body


def check_rules(claude=True):
    cfg = config_dir()
    md = os.path.join(cfg, "AGENTS.fleet.md")
    items, values, env_differs = [], None, []
    try:
        values, env_differs = rules_values(cfg)
    except (fleet_rules_env.Bad, OSError) as e:
        items.append(item("rules", "rules.env", os.path.join(cfg, "rules.env"), "invalid",
                          "correct the line, then: fleet rules refresh", str(e)))
    if not os.path.isfile(md):
        items.append(item("rules", "AGENTS.fleet.md", md, "missing", "fleet rules refresh (or fleet install claude)"))
    elif values:
        with open(md, encoding="utf-8", errors="surrogateescape") as f:
            have = f.read()
        note = None
        if env_differs:
            note = ("%s in this shell's environment %s from rules.env; the copy is checked against rules.env, and "
                    "installs and fleet rules refresh keep rules.env too. To rename, run one with %s"
                    % (" and ".join(env_differs), "differ" if len(env_differs) > 1 else "differs",
                       " ".join("%s NAME" % fleet_rules_env.FLAGS[k] for k in env_differs)))
        if have == render_rules(values):
            items.append(item("rules", "AGENTS.fleet.md", md, "copied", detail=note))
        else:
            first = have.split("\n", 1)[0]
            cur = "v%s," % kit_version()
            if first.startswith("<!-- AGENTS.fleet.md v") and cur not in first:
                items.append(item("rules", "AGENTS.fleet.md", md, "stale", "fleet rules refresh",
                                  "; ".join(filter(None, [first.split()[2].rstrip(",") + " rendered; this kit is v"
                                                          + kit_version(), note]))))
            else:
                items.append(item("rules", "AGENTS.fleet.md", md, "edited",
                                  "fleet rules refresh (edit rules/AGENTS.fleet.md in the kit, not this copy)", note))
    if not claude or not values:
        pass  # issue #284: the kit is not in use for Claude Code here, so no CLAUDE.md check; nor without a known scope
    elif os.path.isdir(os.path.join(home(), ".claude")) and values["FLEET_RULES_SCOPE"] == "lanes":
        # issue #94: no home import wanted; fleet launch passes the rules with each lane's role prompt
        cm = os.path.join(home(), ".claude", "CLAUDE.md")
        line = "@" + tilde(md)
        chain = claude_md_chain(cm)
        left = [p for p in [next((p for p, t in chain if "<!-- fleet-rules:begin -->" in t), None),
                            imports_file(chain, md)] if p]
        if left:
            items.append(item("import", "CLAUDE.md fleet rules import", left[0], "stale",
                              "remove the fleet-rules block or the line %s from %s" % (line, os.path.realpath(left[0])),
                              "rules scope is lanes, but a home Claude file still loads the fleet rules"))
        else:
            items.append(item("import", "CLAUDE.md fleet rules import", cm, "ok",
                              detail="rules scope lanes: fleet launch passes the rules per lane"))
    elif os.path.isdir(os.path.join(home(), ".claude")):
        cm = os.path.join(home(), ".claude", "CLAUDE.md")
        line = "@" + tilde(md)
        text = ""
        if os.path.isfile(cm):
            with open(cm, encoding="utf-8", errors="surrogateescape") as f:
                text = f.read()
        # issue #80: a symlinked or git-tracked CLAUDE.md is the user's to edit; the one line may sit there bare
        managed = os.path.islink(cm) or git_root(os.path.realpath(cm)) != ""
        # issue #578: the line may sit in a file CLAUDE.md imports, within the hops Claude Code follows
        bare = imports_file(claude_md_chain(cm), md)
        if "<!-- fleet-rules:begin -->" not in text and bare:
            items.append(item("import", "CLAUDE.md fleet rules import", cm, "ok",
                              detail=line + " (added by hand%s)" % ("" if bare == cm else " in " + tilde(bare))))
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
        return [item("mcp", "fleet MCP entry", cj, "optional", None, "not registered user-wide; the fleet plugin serves it (plugin:fleet:fleet) in lanes too (they get --plugin-dir, #756). A user-wide entry next to the plugin loads it twice")]
    want = os.path.join(ROOT, "lib", "fleet_mesh.py")
    small = os.path.join(ROOT, "lib", "fleet_mesh_serve.py")  # what it hands over to (#1183)
    args = [os.path.realpath(a) if os.path.isabs(a) else a for a in (srv.get("args") or [])]
    twice = mesh_twice_user()
    if twice:  # issue #756: the plugin serves the mesh too, so every session of yours lists each tool twice
        return [item("mcp", "fleet MCP entry", cj, "foreign", "claude mcp remove --scope user fleet", twice)]
    for path in (want, small):
        if os.path.realpath(path) in args:
            return [item("mcp", "fleet MCP entry", cj, "linked", detail="python3 %s serve" % path)]
    return [item("mcp", "fleet MCP entry", cj, "foreign",
                 "claude mcp remove --scope user fleet && fleet install claude --mesh",
                 "runs %s, not this kit" % " ".join([srv.get("command") or ""] + (srv.get("args") or [])))]


def mesh_twice_user():
    """issue #756: why the user-scope fleet entry loads the mesh a second time, or None. With fleet@fleet-kit enabled
    the plugin serves it as plugin:fleet:fleet; unless a settings scope blocks that one, both load."""
    sp = os.path.join(claude_dir(), "settings.json")
    try:
        with open(sp) as f:
            on = (json.load(f).get("enabledPlugins") or {}).get(PLUGIN_ID) is True
    except (OSError, ValueError, AttributeError):
        return None
    if not on:
        return None
    if HERE not in sys.path:
        sys.path.insert(0, HERE)
    import fleet_claude_mesh
    verdict, _ = fleet_claude_mesh.launcher_entry(None)
    if verdict != "plugin":
        return None
    return ("the plugin %s already serves the mesh (plugin:fleet:fleet), so every Claude session loads it twice and lists "
            "each tool as mcp__fleet__* and mcp__plugin_fleet_fleet__* (#756); remove this entry, or keep it and deny "
            "the plugin's with {\"serverName\": \"plugin:fleet:fleet\"} in deniedMcpServers" % PLUGIN_ID)


def check_mesh_twice():
    """issue #756: a live lane launched before the fix loads the mesh twice (the launcher's fleet entry next to the
    plugin). Only live roster lanes count: a parked or done lane's record is rewritten when it reopens, and a record
    with no roster row (a forgotten lane) has nothing to fix. A standing desk restarts; other lanes park and reopen."""
    if HERE not in sys.path:
        sys.path.insert(0, HERE)
    import fleet_claude_mesh
    try:
        with open(os.path.join(state_dir(), "roster.json")) as f:
            roster = json.load(f)
    except (OSError, ValueError):
        roster = {}
    if not isinstance(roster, dict):
        roster = {}
    items = []
    for name, path in fleet_claude_mesh.twice(state_dir()):
        e = roster.get(name)
        if not isinstance(e, dict) or e.get("status") != "live":
            continue
        if e.get("role") in ("route", "decide", "auth", "outbox", "inbox"):
            fix, how = "%s %s" % ("fleet desks restart", name), "a desk restart launches it with one"
        else:
            fix, how = "%s {0} && %s {0}".format(name) % ("fleet park", "fleet reopen"), "a park and reopen launch it with one"
        items.append(item("mesh", "lane %s" % name, path, "stale", fix,
                          "loads the fleet mesh twice: the launcher's fleet --mcp-config entry and the plugin's "
                          "plugin:fleet:fleet (#756); " + how))
    return items


def lane_shell_env(base=None):
    """issue #673: the environment fleet launch gives a lane's shells: lib/pr-shim first on PATH, the zsh and bash
    login hooks (ZDOTDIR, BASH_ENV, the user's own kept in FLEET_USER_*) and a private TMUX_TMPDIR. TMUX is dropped:
    the check only resolves a name, it never talks to a server."""
    env = dict(os.environ if base is None else base)
    shim = os.path.join(ROOT, "lib", "pr-shim")
    rest = [d for d in env.get("PATH", "").split(os.pathsep)
            if d and os.path.realpath(d) != os.path.realpath(shim)]
    env["PATH"] = os.pathsep.join([shim] + rest)
    zd, be = os.path.join(shim, "zdotdir"), os.path.join(shim, "bash-env.sh")
    # issue #687: another kit's shims (a doctor run from that kit's lane) are never the user's own, as in bin/fleet
    if env.get("ZDOTDIR") and env["ZDOTDIR"] != zd and not env["ZDOTDIR"].endswith("/lib/pr-shim/zdotdir"):
        env["FLEET_USER_ZDOTDIR"] = env["ZDOTDIR"]
    if env.get("BASH_ENV") and env["BASH_ENV"] != be and not env["BASH_ENV"].endswith("/lib/pr-shim/bash-env.sh"):
        env["FLEET_USER_BASH_ENV"] = env["BASH_ENV"]
    env.update(ZDOTDIR=zd, BASH_ENV=be)
    for k in ("TMUX", "TMUX_PANE", "FLEET_PR_SHIM", "FLEET_TMUX_GUARD"):
        env.pop(k, None)
    return env


def check_tmux_guard_login():
    """issue #673: a login shell built like a lane's (zsh -lc, bash -lc, with the user's own profile) must find the
    kit's tmux guard first, not a tmux the profile puts ahead of it. FLEET_TMUX_GUARD=0 here skips it."""
    if os.environ.get("FLEET_TMUX_GUARD", "1") == "0":
        return [item("tmux-guard", "lane login shells find the tmux guard", "environment", "optional",
                     detail="FLEET_TMUX_GUARD=0: the guard is off")]
    guard = os.path.join(ROOT, "lib", "pr-shim", "tmux")
    env = lane_shell_env()
    out = []
    for sh in ("zsh", "bash"):
        exe = None
        for d in env["PATH"].split(os.pathsep)[1:]:
            c = os.path.join(d, sh)
            if os.path.isfile(c) and os.access(c, os.X_OK):
                exe = c
                break
        name = "%s -lc finds the tmux guard" % sh
        if not exe:
            out.append(item("tmux-guard", name, sh, "optional", detail="no %s on PATH" % sh))
            continue
        try:
            r = subprocess.run([exe, "-lc", "command -v tmux"], env=env, stdin=subprocess.DEVNULL,
                               capture_output=True, text=True, timeout=20)
            got = (r.stdout.strip().splitlines() or [""])[-1]
        except (OSError, subprocess.TimeoutExpired) as e:
            out.append(item("tmux-guard", name, exe, "hint", detail="could not run it: %s" % e))
            continue
        if got and os.path.realpath(got) == os.path.realpath(guard):
            out.append(item("tmux-guard", name, exe, "ok"))
        else:
            out.append(item("tmux-guard", name, exe, "blocks",
                            "file an issue on the kit with this line: a lane's %s -lc would bypass the guard" % sh,
                            "found %s, not the guard %s" % (got or "no tmux", tilde(guard))))
    return out


def check_info_pane():
    """Issue #813: the info pane (fleet info-pane --watch) draws with the kit it started on until it restarts. Its
    $FLEET_STATE/info-pane.json says which; no file, an unreadable one or a pane no longer running is no item."""
    import fleet_info_pane_reexec as reexec
    path = os.path.join(state_dir(), reexec.STATE_FILE)
    got = reexec.read_state(path)
    if not got or not reexec.pid_alive(got.get("pid")):
        return []
    ran, kit = reexec.version_tuple(got.get("version")), reexec.version_tuple(kit_version())
    where = "pane %s, pid %s" % (got.get("pane") or "?", got.get("pid"))
    if ran is not None and kit is not None and ran < kit:
        return [item("info-pane", "info pane", path, "stale", "fleet info-pane --restart",
                     "%s runs v%s, the kit is v%s" % (where, got.get("version"), kit_version()))]
    return [item("info-pane", "info pane", path, "ok", detail="%s runs v%s" % (where, got.get("version")))]


def check_tmux_socket():
    """issue #680: the fleet's tmux server is on its own socket (tmux -L fleet), so a lane's decoy TMUX leaves a
    full-path tmux, an env -i or env -u TMUX_TMPDIR tmux and a /bin/sh -l tmux nothing to reach. ok on its own socket
    (and each of the three, run with a lane's env, misses the fleet session); hint on an old default-socket fleet (it
    moves the next time its server starts); blocks when both servers hold the session (bin/fleet refuses then)."""
    sys.path.insert(0, HERE)
    import fleet_tmux_socket
    sess = os.environ.get("FLEET_TMUX_SESSION") or "fleet"
    name = "the fleet tmux server is on its own socket"
    # before any tmux call: tmux silently uses /tmp when TMUX_TMPDIR is not a directory, and cannot use a socket path
    # past sun_path (104 bytes on macOS, 108 on Linux, the NUL included)
    base = os.environ.get("FLEET_SERVER_TMUX_TMPDIR") or os.environ.get("TMUX_TMPDIR") or "/tmp"
    if not os.path.isdir(base):
        return [item("tmux-socket", name, base, "blocks", "mkdir -p it, or unset TMUX_TMPDIR",
                     "TMUX_TMPDIR is not a directory, so tmux falls back to /tmp without a word")]
    want = os.environ.get("FLEET_TMUX_SOCKET") or ""
    want = os.environ.get("FLEET_TMUX_SOCKET_NAME") or "fleet" if want in ("", "default") else want
    for cand in sorted({want, "default"}):
        spath = os.path.join(base, "tmux-%d" % os.getuid(), cand)
        if len(spath.encode()) > 103:
            return [item("tmux-socket", name, spath, "blocks", "set a shorter TMUX_TMPDIR (or FLEET_TMUX_SOCKET_NAME)",
                         "the socket path is %d bytes; macOS allows 103, so tmux cannot start or reach the server there"
                         % len(spath.encode()))]
    sock, err = fleet_tmux_socket.pick()
    if err:
        return [item("tmux-socket", name, "tmux", "blocks", "fleet tmux-socket (then stop the server you do not want)",
                     err.replace("FAIL tmux socket: ", ""))]
    if not sock or sock == "default":
        return [item("tmux-socket", name, "tmux -L default", "hint",
                     "fleet tmux-socket move --apply, from a terminal outside tmux (steps: move --dry-run)",
                     "an old fleet on the default socket: it moves to tmux -L %s the next time its server starts; "
                     "until then a full-path, env -i or /bin/sh -l tmux in a lane can still reach it"
                     % (os.environ.get("FLEET_TMUX_SOCKET_NAME") or "fleet"))]
    if not fleet_tmux_socket._has(sock, sess):
        return [item("tmux-socket", name, "tmux -L " + sock, "optional",
                     detail="no server yet; the next fleet desks up starts it there")]
    out = [item("tmux-socket", name, "tmux -L " + sock, "ok")]
    real = shutil.which("tmux", path=os.pathsep.join(d for d in os.environ.get("PATH", "").split(os.pathsep)
                                                     if "pr-shim" not in d)) or "tmux"
    tmp = tempfile.mkdtemp(prefix="fleet-doctor-tmux-")
    try:
        env = lane_shell_env()
        env["TMUX"] = os.path.join(tmp, "no-fleet-server") + ",1,0"
        # env -i: a stripped env lands on the default socket; the one in the fleet's own TMUX_TMPDIR is the strict
        # case (it is /tmp's unless the server runs with another), and a test's private dir keeps the probe there
        probes = (("a full-path tmux", [real, "has-session", "-t", "=" + sess], env),
                  ("env -i tmux", ["env", "-i", "PATH=" + env["PATH"], "TMUX_TMPDIR=" + base, real, "has-session",
                                   "-t", "=" + sess], env),
                  ("/bin/sh -l tmux", ["/bin/sh", "-lc", 'tmux has-session -t "=$1"', "sh", sess], env))
        for label, argv, e in probes:
            pname = "%s in a lane misses the fleet server" % label
            try:
                rc = subprocess.run(argv, env=e, stdin=subprocess.DEVNULL, capture_output=True,
                                    timeout=20).returncode
            except (OSError, subprocess.TimeoutExpired) as ex:
                out.append(item("tmux-socket", pname, argv[0], "hint", detail="could not run it: %s" % ex))
                continue
            if rc == 0:
                out.append(item("tmux-socket", pname, argv[0], "blocks",
                                "file an issue on the kit with this line: %s with a lane's env reached the fleet "
                                "session %s" % (label, sess), "reached the fleet session %s" % sess))
            else:
                out.append(item("tmux-socket", pname, argv[0], "ok"))
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    return out


def claude_settings_paths():
    """The user and managed Claude settings files every lane inherits."""
    sys.path.insert(0, HERE)
    import fleet_role_guard  # one list with fleet_role_guard.py waiver, which adds the repo scopes (#370)
    return fleet_role_guard.user_scopes(os.environ.get("CLAUDE_CONFIG_DIR") or os.path.join(home(), ".claude"))


def check_rm_waiver():
    """issue #88: lanes inherit the user and managed Claude settings; one Bash/Edit/Read deny or ask rule there turns
    off CLAUDE_CODE_EVEN_MORE_DANGEROUSLY_SKIP_PERMISSIONS's dangerous-rm waiver in every lane."""
    sys.path.insert(0, HERE)
    import fleet_role_guard
    out = []
    for p in claude_settings_paths():
        if not os.path.isfile(p):
            continue
        bad = fleet_role_guard.waiver_breakers(p)
        if bad:
            out.append(item("rm-waiver", "Claude settings keep the dangerous-rm waiver", p, "blocks",
                            "remove these from %s (enforce them with a PreToolUse hook that only denies)" % tilde(p),
                            "; ".join(bad)))
        else:
            out.append(item("rm-waiver", "Claude settings keep the dangerous-rm waiver", p, "ok"))
    return out


RM_TIMEOUT_VAR = "CLAUDE_CODE_DISABLE_DANGEROUS_RM_TIMEOUT"


def check_rm_timeout():
    """Issue #376: RM_TIMEOUT_VAR turns off the 2-minute auto-block on Claude's rm safety prompt, so a lane that meets the prompt
    waits forever. Looks in the settings env blocks lanes inherit and in this process's environment."""
    def on(v):
        return str("" if v is None else v).strip().lower() not in ("", "0", "false", "no", "off")
    name = "Claude's rm safety prompt times out"
    why = "%s is set: the prompt never auto-blocks, so a lane that meets it waits forever" % RM_TIMEOUT_VAR
    out = []
    for p in claude_settings_paths():
        try:
            with open(p) as f:
                env = json.load(f).get("env") or {}
            bad = on(env.get(RM_TIMEOUT_VAR))
        except (OSError, ValueError, AttributeError):
            continue
        if bad:
            out.append(item("rm-timeout", name, p, "blocks",
                            "remove %s from env in %s, then restart the lanes" % (RM_TIMEOUT_VAR, tilde(p)), why))
    if on(os.environ.get(RM_TIMEOUT_VAR)):
        out.append(item("rm-timeout", name, "environment", "blocks",
                        "remove the export of %s from your shell startup files, then open a new shell" % RM_TIMEOUT_VAR,
                        why))
    return out or [item("rm-timeout", name, "environment", "ok")]


def no_access(path):
    """(fix, what) for a path this user may not read: the directory that blocks it, else the file. The fix is None when
    the blocker belongs to someone else, since chmod would fail."""
    real = os.path.realpath(path)  # a link: chmod on the link's own path fails when the target's directory is closed
    up, d = [], os.path.dirname(real)
    while d not in up:
        up.append(d)
        d = os.path.dirname(d)
    blocker, mode = real, "u+rw"
    for d in reversed(up):
        if os.path.isdir(d) and not os.access(d, os.X_OK):
            blocker, mode = d, "u+rwx"
            break
    try:
        mine = os.stat(blocker).st_uid == os.geteuid()
    except OSError:
        mine = False
    if mine:
        return "chmod %s %s" % (mode, shlex.quote(blocker)), "cannot read: no permission on %s" % blocker
    return None, "cannot read: no permission on %s, which another user owns; look at its owner and mode" % blocker


LOCK_WAIT = 5  # seconds to wait for the call store's lock
SETTLE = 2  # seconds between the two looks at a missing call: desk.sh writes the store first, then the desk file
BUSY = "another command has held its lock for %d seconds" % LOCK_WAIT


def shared_lock(f):
    """True once f has the shared lock (or its filesystem has none), False when a writer still holds it after LOCK_WAIT."""
    end = time.monotonic() + LOCK_WAIT
    while True:
        try:
            fcntl.flock(f.fileno(), fcntl.LOCK_SH | fcntl.LOCK_NB)
            return True
        except BlockingIOError:
            if time.monotonic() >= end:
                return False
            time.sleep(0.05)
        except OSError:
            return True


def read_calls():
    """(rows, why, fix) of decisions.jsonl. `why` is set when any of it can't be read: a line nobody can parse may be an
    open call. `fleet decisions doctor --apply` preserves the unreadable line for repair."""
    p = os.path.join(state_dir(), "decisions.jsonl")
    try:
        os.lstat(p)
    except (FileNotFoundError, NotADirectoryError):
        return [], None, None
    except OSError:
        pass  # os.stat below says why
    try:
        if not stat.S_ISREG(os.stat(p).st_mode):  # never open a named pipe
            return [], "not a regular file", None
        with open(p, "rb") as f:
            if not shared_lock(f):  # writers rewrite it in place under LOCK_EX (issue #307)
                return [], BUSY, None
            from fleet_decision_store import recover
            data = recover(f, p, repair=False, report=None)
    except PermissionError:
        fix, why = no_access(p)
        return [], why, fix
    except OSError as e:
        return [], "cannot read: %s" % e.strerror, None
    rows = []
    for n, ln in enumerate(data.split(b"\n"), 1):
        if not ln.strip():
            continue
        try:
            r = json.loads(ln.decode("utf-8"))
            json.dumps(r)  # Python can read deeper JSON than it can write back, and --apply writes every row
        except UnicodeDecodeError:
            return rows, "line %d is not valid UTF-8" % n, None
        except ValueError:
            return rows, "line %d is not valid JSON" % n, None
        except RecursionError:
            return rows, "line %d is JSON nested too deeply" % n, None
        if not isinstance(r, dict) or not isinstance(r.get("id"), str):
            return rows, "line %d is not a call" % n, None
        rows.append(r)
    return rows, None, None


def jq_refuses(path):
    """Why desk.sh's own tool can't rewrite this file, else None. Its depth limit differs per jq version, so ask jq."""
    try:
        p = subprocess.run(["jq", ".", path], stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    except OSError:
        return None  # no jq: desk.sh says so itself
    if p.returncode:
        err = p.stderr.decode("utf-8", "replace").strip().splitlines()
        return "the desk can't use it: %s" % (err[0] if err else "jq exit %d" % p.returncode)
    try:
        json.loads(p.stdout.decode("utf-8"))
    except (ValueError, RecursionError):  # a jq that reads deeper than it prints
        return "the desk can't use it: jq does not write it back as JSON"
    return None


def read_desk_goal(g):
    """(state, why, fix, goal): state is absent, ok, replace (nothing can use the file), field (fails fleet-goal check on
    a field) or access (permission)."""
    try:
        os.lstat(g)
    except (FileNotFoundError, NotADirectoryError):
        return "absent", None, None, None
    except OSError:
        pass  # os.stat below says why
    try:
        if not stat.S_ISREG(os.stat(g).st_mode):  # never open a named pipe: that waits for a writer
            return "replace", "not a regular file", None, None
        with open(g) as f:
            goal = json.load(f)
    except PermissionError:
        fix, why = no_access(g)
        return "access", why, fix, None
    except OSError as e:
        return "replace", "cannot read: %s" % e.strerror, None, None
    except ValueError as e:
        return "replace", "not valid JSON: %s" % e, None, None
    except RecursionError:
        return "replace", "JSON nested too deeply", None, None
    if not isinstance(goal, dict):
        return "replace", "top level must be an object", None, None
    why = jq_refuses(g)
    if why:
        return "replace", why, None, None
    p = subprocess.run([os.path.join(ROOT, "bin", "fleet-goal"), "check", g], stdout=subprocess.PIPE,
                       stderr=subprocess.STDOUT, universal_newlines=True)
    if p.returncode:
        why = (p.stdout.strip().splitlines() or ["fleet-goal check failed"])[0]
        if why.endswith("JSON nested too deeply"):
            return "replace", why, None, None
        return "field", "%s. Fix that field in the file" % why, "fleet-goal check %s" % shlex.quote(g), None
    return "ok", None, None, goal


def off_desk(rows, goal):
    """(ids, why): the open calls that are not in the desk file, or what in either file can't be compared."""
    if HERE not in sys.path:
        sys.path.insert(0, HERE)
    import fleet_decisions_doctor as dd
    key = next((k for k in dd.KEYS if k in goal), dd.KEYS[0])

    def fails(some_rows, items):
        try:
            dd.scan(some_rows, {key: items}, key)
        except Exception as e:  # a hand-edited field of any type
            return "%s: %s" % (type(e).__name__, e)

    try:
        return set(d["id"] for d in dd.scan(rows, goal, key)["dropped"]), None
    except Exception as e:
        why = "%s: %s" % (type(e).__name__, e)
    for r in rows:
        err = fails([r], [])
        if err:
            return set(), "call %s in decisions.jsonl has a field of the wrong type (%s)" % (r["id"], err)
    items = goal.get(key)
    for n, it in enumerate(items if isinstance(items, list) else []):
        err = fails(rows, [it])
        if err:
            label = it.get("id") if isinstance(it, dict) else None
            return set(), "%s[%d] (id %s) in this file, or the call it names, has a field of the wrong type (%s)" % (
                key, n, json.dumps(label)[:80], err)
    return set(), "%s in this file can't be compared with decisions.jsonl (%s)" % (key, why)


def check_desk_goal():
    """A call is missing from the desk file only when two looks at both files, SETTLE apart, say so: `fleet decisions
    desk add` may be between its two writes."""
    items, gone = look_at_desk_goal()
    if gone:
        time.sleep(SETTLE)
        items, _ = look_at_desk_goal(gone)
    return items


def look_at_desk_goal(only=None):
    """([item], ids of open desk calls missing from a good desk file); `only` limits those ids to an earlier look's.

    Issue #472: no installer makes this file and the page, `ll` and picks work without it; only desk.sh's write verbs
    need it, and they print the command that makes it. So absent is a finding only when something here needs the file.
    A file that is there must be one desk.sh can use, and hold every open call desk.sh wrote (origin "desk"). A lane's
    call has no origin, taken or not, so one that is not on the desk is normal. Every fix runs as printed."""
    named = os.environ.get("FLEET_DESK_GOAL")
    g = named or os.path.join(state_dir(), "desk.goal.json")
    name, q = "desk goal file", shlex.quote(g)
    new = 'fleet-goal new %s --goal "Run the decisions desk" --report-to ROUTE' % q
    retake = "fleet decisions doctor --apply"  # puts the store's open calls back on the desk
    state, why, fix, goal = read_desk_goal(g)
    rows, lost, store_fix = read_calls()
    if lost == BUSY:  # nothing is known to be wrong with the store; print no command that writes it
        detail = "the call store %s is busy: %s, so its open calls were not checked. Run this again" % (
            os.path.join(state_dir(), "decisions.jsonl"), lost)
        if state == "absent" and named:
            return [item("desk-goal", name, g, "missing", None, "FLEET_DESK_GOAL names this file; %s" % detail)], []
        if state in ("absent", "ok"):
            return [item("desk-goal", name, g, "hint", None, detail)], []
        return [item("desk-goal", name, g, "invalid", fix, "%s; %s" % (why, detail))], []
    if lost:
        detail = "the call store %s can't be read: %s. Its open calls are unknown, so repair that file first, by hand " \
                 "and on a copy; don't replace or delete it" % (os.path.join(state_dir(), "decisions.jsonl"), lost)
        if store_fix:
            detail = "the call store %s can't be read: %s" % (os.path.join(state_dir(), "decisions.jsonl"), lost)
        if why:
            detail += ". The desk goal file has a problem too: %s" % why
        return [item("desk-goal", name, g, "invalid", store_fix, detail)], []
    calls = [r for r in rows if r.get("status") == "open"]
    desk = [r["id"] for r in calls if r.get("origin") == "desk"]
    if state == "absent":
        make = "%s && %s" % (new, retake) if calls else new
        if desk:
            return [item("desk-goal", name, g, "missing", make,
                         "%s is open on the desk, and `fleet decisions desk` can't answer it without this file"
                         % desk[0])], []
        if named:
            return [item("desk-goal", name, g, "missing", make, "FLEET_DESK_GOAL names this file")], []
        return [item("desk-goal", name, g, "optional", None,
                     "absent: only `fleet decisions desk` needs it, to take calls onto the desk. To make it: %s" % make)], []
    if state == "replace":
        fix = "mv %s %s && %s && %s" % (q, shlex.quote("%s.broken.%s" % (g, RUN_TS)), new, retake)
    if state != "ok":
        return [item("desk-goal", name, g, "invalid", fix, why)], []
    if desk:
        off, why = off_desk(rows, goal)
        if why:
            return [item("desk-goal", name, g, "invalid", None, "%s. Fix it by hand, on a copy first" % why)], []
        gone = [i for i in desk if i in off and (only is None or i in only)]
        if gone:
            return [item("desk-goal", name, g, "invalid", retake,
                         "open desk calls are not in this file, so `fleet decisions desk` can't answer them: %s"
                         % ", ".join(gone))], gone
    return [item("desk-goal", name, g, "ok")], []


def check_roles():
    """Issue #143: the box's roles.toml. No file is ok (the kit defaults); a file that fails the check is invalid."""
    if HERE not in sys.path:
        sys.path.insert(0, HERE)
    import fleet_roles
    ok, lines = fleet_roles.check()
    p = fleet_roles.path()
    if not os.path.exists(p):
        return [item("roles", "roles.toml", p, "ok", detail="absent: the kit defaults apply")]
    if ok:
        return [item("roles", "roles.toml", p, "ok")]
    bad = [ln for ln in lines if ": WARN " not in ln] or lines[:1]
    if any(": can't read: " in ln for ln in bad):
        return [item("roles", "roles.toml", p, "invalid", "fleet roles check", "%s. Fix the file; until then the kit "
                     "defaults apply" % bad[0])]
    return [item("roles", "roles.toml", p, "invalid", "fleet roles check", "%s. Fix %s in the file; until then %s "
                 "ignored and the rest of the file applies" % ("; ".join(bad), "that line" if len(bad) == 1 else
                                                               "those lines", "it is" if len(bad) == 1 else "they are"))]


def check_kiro_roles():
    """Issue #436: every installed Kiro role file (${KIRO_HOME:-~/.kiro}/agents/fleet-<role>.json) must run the role
    guard. One ok item when they all do, else one invalid item per file; none when no kit role file is there."""
    if HERE not in sys.path:
        sys.path.insert(0, HERE)
    import fleet_role_guard
    agents = os.path.join(os.environ.get("KIRO_HOME") or os.path.expanduser("~/.kiro"), "agents")
    files = sorted(glob.glob(os.path.join(glob.escape(agents), "fleet-*.json")))
    if not files:
        return check_kiro_lanes(fleet_role_guard)
    bad = [(f, why) for f, why in ((f, fleet_role_guard.kiro_problem(f)) for f in files) if why]
    lanes = check_kiro_lanes(fleet_role_guard)
    return [item("kiro-role", os.path.basename(f)[:-5], f, "invalid", "fleet install kiro --no-desks", why)
            for f, why in bad] + lanes or [item("kiro-role", "role blocks", agents, "ok")]


def check_kiro_lanes(guard):
    """Issue #436: what keeps open Kiro lanes from the whole role guard: a Kiro too old to read the hooks of a lane's own
    home, and each live lane whose home has no current guard (it started before the kit wrote one)."""
    name = os.environ.get("FLEET_KIRO_BIN") or "kiro-cli"
    dirs = [] if os.sep in name else [os.path.expanduser(d) for d in ("~/.kiro/bin", "~/.local/bin")]
    kiro = shutil.which(name) or shutil.which(name, path=os.pathsep.join(dirs))  # the order of lib/fleet_cli_bin.sh
    why = guard.kiro_weaker(kiro) if kiro and cli_in_use("kiro")[0] else None
    out = [item("kiro-role", "Kiro version", kiro, "stale", "kiro-cli update", why)] if why else []
    try:
        with open(os.path.join(state_dir(), "roster.json")) as f:
            roster = json.load(f)
    except (OSError, ValueError):
        roster = {}
    for lane, e in sorted(roster.items() if isinstance(roster, dict) else []):
        if not isinstance(e, dict) or e.get("cli") != "kiro" or e.get("status") != "live":
            continue
        kh = e.get("kiroHome") or os.environ.get("KIRO_HOME") or os.path.expanduser("~/.kiro")
        why = guard.kiro_home_problem(e.get("role") or "worker", kh)
        if why:
            out.append(item("kiro-role", "role guard in %s" % lane, os.path.join(kh, "hooks", guard.KIRO_HOME_FILE), "stale",
                            "restart %s (ROUTE: park, then reopen)" % lane, why))
    return out


SERVER_CRED_VARS = ("CLAUDE_CODE_OAUTH_TOKEN",)  # bin/fleet SERVER_CRED_STRIP: every lane drops it
CLAUDE_CRED_VARS = ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN")  # bin/fleet CLAUDE_CRED_STRIP: claude lanes drop these


def _process_rows():
    """{pid: (ppid, command line)} of every process, {} when ps does not answer."""
    try:
        ps = fleet_rows.run(["ps", "-axww", "-o", "pid=,ppid=,command="], capture_output=True, timeout=5,
                            stdin=subprocess.DEVNULL).stdout
    except (OSError, subprocess.SubprocessError):
        return {}
    rows = [r for r in (line.split(None, 2) for line in fleet_rows.split(ps)) if len(r) == 3]
    return {int(r[0]): (int(r[1]), r[2].strip()) for r in rows if r[0].isdigit() and r[1].isdigit()}


def check_cred_env():
    """Issue #875: CLAUDE_CODE_OAUTH_TOKEN in the fleet tmux server's env (global or the fleet session's) reaches every
    pane the kit does not start, and a static credential in a live lane's process env (that token, or ANTHROPIC_API_KEY
    / ANTHROPIC_AUTH_TOKEN in a claude lane) pins the lane to one account over the keychain account Claude Code would
    use. blocks for each, naming the variable only, never its value. A lane whose env the OS will not show (macOS ps -E
    prints none for /bin/bash and some other system binaries) is a hint, never ok."""
    socket = os.environ.get("FLEET_TMUX_SOCKET")
    if socket is None:
        if HERE not in sys.path:
            sys.path.insert(0, HERE)
        import fleet_tmux_socket
        socket, _err = fleet_tmux_socket.pick()  # a split socket is check_tmux_socket's finding
    session = os.environ.get("FLEET_TMUX_SESSION") or "fleet"
    tmux = ["tmux", *(["-L", socket] if socket and socket != "default" else [])]
    env = {k: v for k, v in os.environ.items() if k != "TMUX"}
    out = []
    held = []
    try:
        for scope, args in (("global", ["-g"]), ("session " + session, ["-t", "=" + session])):
            for k in SERVER_CRED_VARS:  # the API-key twins may be another CLI's own key: lanes drop them
                r = fleet_rows.run(tmux + ["show-environment", *args, k], capture_output=True, timeout=5,
                                   env=env, stdin=subprocess.DEVNULL)
                if r.returncode == 0 and r.stdout.startswith(k + "="):
                    held.append((scope, k))
        reachable = True
    except (OSError, subprocess.SubprocessError):
        reachable = False
    name = "the fleet tmux server env holds no static credential"
    where = "tmux " + (("-L " + socket) if socket else "default socket")
    if not reachable:
        out.append(item("cred-env", name, where, "ok", detail="tmux not reachable: nothing to check"))
    elif not held:
        out.append(item("cred-env", name, where, "ok"))
    for scope, k in held:
        flag = "-gu" if scope == "global" else "-t =%s -u" % session
        out.append(item("cred-env", "%s is set in the fleet tmux server's %s env" % (k, scope), where, "blocks",
                        "tmux %s set-environment %s %s (then unset it in the shell file that exports it)"
                        % (" ".join(tmux[1:]), flag, k),
                        "every pane the server starts inherits it, so the account it names wins over the keychain "
                        "account; a fleet launch clears %s and lanes unset it, a hand-opened pane keeps it"
                        % "/".join(SERVER_CRED_VARS)))
    try:
        with open(os.path.join(state_dir(), "roster.json")) as f:
            roster = json.load(f)
    except (OSError, ValueError):
        roster = {}
    lanes = []
    for lane, row in (roster.items() if isinstance(roster, dict) else []):
        pid = row.get("pid") if isinstance(row, dict) else None
        if not isinstance(pid, int) or pid <= 1:
            continue
        try:
            os.kill(pid, 0)
        except PermissionError:
            pass
        except OSError:
            continue  # not live
        lanes.append((lane, pid, row.get("cli") or "claude"))
    if not lanes:
        return out
    if HERE not in sys.path:
        sys.path.insert(0, HERE)
    import fleet_outbox  # its _launch_envs: /proc/<pid>/environ on Linux, else ps -E
    procs = _process_rows()
    for lane, pid, cli in lanes:
        # a pane lane's pid is the bash running its window script. The OS shows the env a process started with, so that
        # bash still shows what its own unset line dropped: the CLI it runs is the one to read
        pids = [pid]
        if ("/launch/%s.sh" % lane) in procs.get(pid, (0, ""))[1]:
            pids = [p for p, (ppid, _cmd) in procs.items() if ppid == pid]
        try:
            envs = fleet_outbox._launch_envs(pids)
        except OSError:
            continue  # it ended while we looked
        parts = []
        for p, env in envs.items():  # ps -E prints the command first, and a prompt there may name a variable
            cmd = procs.get(p, (0, ""))[1]
            parts.append(env[len(cmd):] if cmd and env.startswith(cmd) else env)
        text = "\n".join(parts)
        if not re.search(r"(^|\s)PATH=", text):
            out.append(item("cred-env", "lane %s env" % lane, "pid %d" % pid, "hint",
                            detail="this OS shows no env for that process, so a static credential there can't be ruled out"))
            continue
        bad = [k for k in SERVER_CRED_VARS + (CLAUDE_CRED_VARS if cli == "claude" else ())
               if re.search(r"(^|\s)%s=" % re.escape(k), text)]
        if not bad:
            out.append(item("cred-env", "lane %s env" % lane, "pid %d" % pid, "ok"))
            continue
        for k in bad:
            out.append(item("cred-env", "lane %s runs with %s set" % (lane, k), "pid %d" % pid, "blocks",
                            "fleet park %s, then fleet reopen %s (this kit's launch drops it; an --env that sets it "
                            "puts it back)" % (lane, lane),
                            "the lane uses the account that credential names, not the keychain account"))
    return out


def check_desk_layout():
    """Issue #674: roles.toml deska_burn_pane = "on" needs the adaptive desk layout, which lives in tmux session options
    that die with the server. A fleet session without @fleet-desk-layout is a finding; no tmux server, no fleet session
    or a switch that is off is fine."""
    if HERE not in sys.path:
        sys.path.insert(0, HERE)
    import fleet_roles
    try:
        if fleet_roles.resolve("deska_burn_pane")[0] != "on":
            return []
    except Exception:  # an unreadable roles.toml is check_roles' finding
        return []
    socket = os.environ.get("FLEET_TMUX_SOCKET")
    session = os.environ.get("FLEET_TMUX_SESSION") or "fleet"
    tmux = ["tmux", *(["-L", socket] if socket else [])]
    try:  # show-options -q hides a missing session, so ask has-session first
        has = subprocess.run(tmux + ["has-session", "-t", "=" + session], capture_output=True, timeout=5)
        r = subprocess.run(tmux + ["show-options", "-qv", "-t", "=" + session + ":", "@fleet-desk-layout"],
                           capture_output=True, text=True, timeout=5)
    except (OSError, subprocess.SubprocessError):
        return [item("desk-layout", "deska_burn_pane", session, "ok", detail="tmux not reachable: nothing to check")]
    if has.returncode != 0 or r.returncode != 0:
        return [item("desk-layout", "deska_burn_pane", session, "ok", detail="no fleet tmux session: nothing to check")]
    if r.stdout.strip() == "1":
        return [item("desk-layout", "deska_burn_pane", session, "ok")]
    if r.stdout.strip() in ("0", "disabling"):  # the human's fleet desks layout disable
        return [item("desk-layout", "deska_burn_pane", session, "ok", detail="layout turned off with fleet desks layout disable")]
    return [item("desk-layout", "deska_burn_pane", session, "stale", "fleet desks layout enable",
                 'roles.toml deska_burn_pane = "on" but tmux session %s has no @fleet-desk-layout (a new tmux '
                 "server?): no burn pane, hidden-route or prefix R until it is on" % session)]


def codex_bin():
    return cli_bin("codex")


def cli_bin(cli):
    """The binary a lane of cli would run (lib/fleet_cli_bin.sh order): FLEET_<CLI>_BIN, PATH, ~/.<cli>/bin, ~/.local/bin."""
    import shutil
    name = os.environ.get("FLEET_%s_BIN" % cli.upper()) or ("kiro-cli" if cli == "kiro" else cli)
    hit = shutil.which(name, path=os.pathsep.join(
        d for d in os.environ.get("PATH", "").split(os.pathsep) if not d.rstrip("/").endswith("/lib/pr-shim")))
    if hit or "/" in name:
        return hit
    for d in (os.path.join(home(), "." + cli, "bin"), os.path.join(home(), ".local", "bin")):
        f = os.path.join(d, name)
        if os.path.isfile(f) and os.access(f, os.X_OK):
            return f
    return None


def check_codex_model():
    """Issue #669: for a box that runs codex lanes (a role resolves to codex, FLEET_CLIS lists it, or with no FLEET_CLIS
    a codex lane is in the roster), one item per model a codex lane would get: ok when `codex debug models` lists it, stale when it does
    not (an older codex-cli refuses that model at the first turn), hint when it could not tell. Nothing otherwise."""
    if os.environ.get("FLEET_CODEX_MODEL_CHECK", "1") == "0":
        return []
    import fleet_roles
    import fleet_codex_model
    try:
        rows = fleet_roles.show()["roles"]  # issue #676: a bad key drops only itself, so this is what lanes get
        on_codex = [r for r in rows if (r.get("cli") or {}).get("value") == "codex"]
        listed = setting_clis()  # issue #284: FLEET_CLIS, when set, is the whole answer; else the roster
        in_use = ("codex" in listed) if listed is not None else ("codex" in roster_clis())
        if not on_codex and not in_use:
            return []
        if not on_codex:  # codex is in use but no role defaults to it: the model a --cli codex launch gets
            on_codex = fleet_roles.show(cli="codex")["roles"]
        models = list(dict.fromkeys(m for m in ((r.get("model") or {}).get("value") for r in on_codex) if m))
    except Exception as e:  # never let this check break doctor install
        return [item("codex", "model", "roles.toml", "hint", detail="codex models not resolved (%s)" % e)]
    if not models:
        return []
    b = codex_bin()
    if not b:
        return [item("codex", "model", os.environ.get("FLEET_CODEX_BIN") or "codex", "hint",
                     detail="no codex binary found, so %s not checked" % ", ".join(models))]
    out = []
    for m in models:
        r = fleet_codex_model.probe(b, m)
        verdict = {"ok": "ok", "absent": "stale"}.get(r["verdict"], "hint")
        out.append(item("codex", "model %s" % m, b, verdict,
                        "codex update (or set FLEET_CODEX_BIN to a newer codex)" if verdict == "stale" else None,
                        fleet_codex_model.line(r)))
    return out


def launch_prompt_file(sh):
    """The --append-system-prompt-file a Claude launch script passes (it holds the path %q-quoted), else None."""
    try:
        with open(sh, encoding="utf-8", errors="replace") as f:
            text = f.read()
    except OSError:
        return None
    for line in text.splitlines():
        if "--append-system-prompt-file" not in line:
            continue
        try:
            words = shlex.split(line)
        except ValueError:
            continue
        for i, w in enumerate(words[:-1]):
            if w == "--append-system-prompt-file":
                return words[i + 1]
    return None


def starts_with_file(text, path):
    try:
        with open(path, encoding="utf-8") as f:
            want = f.read()
    except OSError:
        return False
    return text.startswith(want)


def check_desk_start():
    """Issue #1050: a desk on Claude Code's first-start or sign-in screen has a live pane but never got its first
    prompt. The one rule is lib/fleet_first_prompt.py."""
    if HERE not in sys.path:
        sys.path.insert(0, HERE)
    import fleet_first_prompt
    roster = fleet_first_prompt.panes._roster()
    return [item("desk-start", name, "pane %s" % roster[name].get("pane"), "stale",
                 "run claude and sign in if you have not, then fleet desks up",
                 "its first prompt was never submitted, so the desk is stuck, not running")
            for name in fleet_first_prompt.stuck_now() if roster.get(name, {}).get("mode") == "desk"]


def check_desk_roles():
    """Issue #590: a live desk keeps the role text it was launched with, while its guard (roles/<role>.guard.json) is
    read live from the kit on every tool call. After a kit update the two can disagree until the desk restarts, so each
    live desk is stale when the kit's roles/<role>.md changed after its launch script was written (the launcher
    rewrites $FLEET_STATE/launch/<name>.sh on every launch and resume), when its role prompt snapshot (rules scope
    lanes) does not start with that text, or when its CLI's role install (codex, kiro, agy, opencode) holds older text.
    The check `fleet desks restart` makes as ROLE-CURRENT after a restart (issue #172), made before anyone notices."""
    try:
        with open(os.path.join(state_dir(), "roster.json")) as f:
            r = json.load(f)
    except (OSError, ValueError):
        return []
    rows = list(r.values()) if isinstance(r, dict) else (r if isinstance(r, list) else [])
    out = []
    for e in rows:
        if not isinstance(e, dict) or e.get("status") != "live" or e.get("mode") != "desk":
            continue
        name, role, cli = e.get("name"), e.get("role"), e.get("cli") or "claude"
        if not name or not role or not re.fullmatch(r"[A-Za-z0-9_.-]+", str(role)):
            continue
        want = os.path.join(ROOT, "roles", "%s.md" % role)
        if not os.path.isfile(want):
            continue
        sh = os.path.join(state_dir(), "launch", "%s.sh" % name)
        fix = "fleet desks restart %s" % name
        if not os.path.isfile(sh):
            out.append(item("desk-role", name, sh, "hint", None,
                            "no launch script, so its role text can't be checked; %s starts it on the current text" % fix))
            continue
        why = None
        if os.path.getmtime(want) > os.path.getmtime(sh):
            why = "launched before the kit's roles/%s.md changed, so it still runs on the old text" % role
        elif cli == "claude":
            rf = launch_prompt_file(sh)
            if rf and os.path.realpath(rf) != os.path.realpath(want):
                try:
                    with open(rf, encoding="utf-8") as f:
                        got = f.read()
                except OSError:
                    got = None
                if got is None or not starts_with_file(got, want):
                    why = "its role prompt %s does not start with the kit's current roles/%s.md" % (tilde(rf), role)
        else:
            if HERE not in sys.path:
                sys.path.insert(0, HERE)
            import fleet_role_text
            try:
                src, got = fleet_role_text.role_text(cli, role)
            except fleet_role_text.NoText as x:
                src, got = str(x), None
            if got is None or not starts_with_file(got, want):
                why = "its %s role install (%s) does not hold the kit's current roles/%s.md" % (cli, src, role)
                fix = "install/%s.sh, then %s" % (cli, fix)
        if why:
            out.append(item("desk-role", name, sh, "stale", fix, why))
        else:
            out.append(item("desk-role", name, sh, "ok"))
    return out


def check_desk_registration():
    """Issue #824: a DECIDE or OUTBOX desk whose live session runs in a pane the roster does not register (resumed or
    started outside fleet desks up): its outbox previews or sends and its peer_send are refused until it is adopted."""
    if HERE not in sys.path:
        sys.path.insert(0, HERE)
    try:
        import fleet_desk_adopt
        lines = fleet_desk_adopt.warn_lines()
    except Exception:  # never break doctor on the check
        return []
    roster = os.path.join(state_dir(), "roster.json")
    return [item("desk-pane", ln.split(None, 2)[1].rstrip(":"), roster, "blocks",
                 "fleet desks adopt %s" % ln.split(None, 2)[1].rstrip(":"), ln) for ln in lines]


def check_desk_doorbell():
    """Issue #663: how each live no-type desk (DECIDE) wakes when an ask lands. Claude has its asyncRewake hook,
    codex and opencode a channel that types nothing; agy and kiro have no background hook, so they get the guarded
    typed pointer (a hint saying so), or nothing at all when FLEET_DESK_TYPED_DOORBELL leaves the CLI out (a hint with
    the fix). Never a finding: it is how the CLI works, said plainly instead of failing silently."""
    try:
        with open(os.path.join(state_dir(), "roster.json")) as f:
            r = json.load(f)
    except (OSError, ValueError):
        return []
    rows = list(r.values()) if isinstance(r, dict) else (r if isinstance(r, list) else [])
    if HERE not in sys.path:
        sys.path.insert(0, HERE)
    import fleet_mesh
    out = []
    for e in rows:
        if not isinstance(e, dict) or e.get("status") != "live" or not fleet_mesh.no_type(e) or not e.get("name"):
            continue
        kind, line = fleet_mesh.desk_doorbell(e.get("cli") or "claude", e.get("transport"))
        sh = os.path.join(state_dir(), "launch", "%s.sh" % e["name"])
        if kind in ("hook", "channel"):
            out.append(item("doorbell", e["name"], sh, "ok", None, line))
        else:
            out.append(item("doorbell", e["name"], sh, "hint", None, line + (
                "; fix: unset FLEET_DESK_TYPED_DOORBELL, or run the desk on claude" if kind == "none" else "")))
    return out


def check_agy_settings():
    """A malformed antigravity-cli/settings.json freezes every agy lane at 'Settings Error' on startup, even when
    fleet launch passes --settings <lane>.agy-settings.json."""
    st = os.path.join(os.path.dirname(agy_config()), "antigravity-cli", "settings.json")
    if not os.path.isfile(st):
        return []
    try:
        with open(st) as f:
            d = json.load(f)
    except (OSError, ValueError) as e:
        return [item("agy-settings", "agy settings.json parses cleanly", st, "blocks",
                     "fix JSON syntax in %s (agy stops at Settings Error on malformed JSON)" % tilde(st), str(e))]
    if not isinstance(d, dict):
        return [item("agy-settings", "agy settings.json parses cleanly", st, "blocks",
                     "replace %s with a JSON object" % tilde(st), "top-level value is not a JSON object")]
    return [item("agy-settings", "agy settings.json parses cleanly", st, "ok")]


def check_agy_auth_totp():
    """Issue #664: an AUTH desk on agy gets only agy's own MCP config, and mcp.json's roles.auth servers are not
    attached on agy, so its stored-TOTP sign-in has no fill_totp unless that config lists the injector. Said plainly
    here instead of AUTH finding out mid sign-in. Only for an AUTH row in the roster that runs on agy."""
    try:
        with open(os.path.join(state_dir(), "roster.json")) as f:
            r = json.load(f)
    except (OSError, ValueError):
        return []
    rows = list(r.values()) if isinstance(r, dict) else (r if isinstance(r, list) else [])
    out = []
    for e in rows:
        if not isinstance(e, dict) or e.get("role") != "auth" or e.get("cli") != "agy":
            continue
        if HERE not in sys.path:
            sys.path.insert(0, HERE)
        import fleet_auth_totp
        ok, detail = fleet_auth_totp.check(workdir=e.get("dir") or None, lane=e.get("name") or "AUTH")
        label = "%s on agy can reach fill_totp" % (e.get("name") or "AUTH")
        out.append(item("auth-totp", label, agy_config(), "ok" if ok else "missing",
                        None if ok else fleet_auth_totp.FIX, ("via %s" % detail) if ok else detail))
    return out


def check_agy_quota():
    """Issue #662: whether agy shows its account quota (agy usage), which fleet burn and limit_resume read."""
    if HERE not in sys.path:
        sys.path.insert(0, HERE)
    import fleet_agy_quota as q
    ok, why = q.doctor_line()
    return [item("agy-quota", "agy quota for fleet burn and limit_resume", q._path(), "ok" if ok else "hint", None,
                 why)]


def check_codex_limit():
    """Issue #662: what limit_resume does for codex lanes, and that the account dialog watcher stays Claude-only."""
    if HERE not in sys.path:
        sys.path.insert(0, HERE)
    import fleet_codex_limit as c
    ok, why = c.doctor_line()
    return [item("codex-limit", "codex usage-limit resume; account dialog Claude-only",
                 os.path.join(HERE, "fleet_codex_limit.py"), "ok" if ok else "hint", None, why)]


def check_agy_mesh():
    """Issue #666: the fleet mesh server in agy's config/mcp_config.json (install/agy.sh writes it). agy has no
    per-launch MCP flag, so without it a kit lane gets the mesh only from its per-lane launch agent, and an agy
    session the kit did not start gets none. A hint, not a finding: fleet launch covers its own lanes."""
    p = os.path.join(agy_config(), "mcp_config.json")
    name = "fleet mesh in agy mcp_config.json"
    try:
        with open(p) as f:
            d = json.load(f)
        s = (d.get("mcpServers") or {}).get("fleet") if isinstance(d, dict) else None
    except FileNotFoundError:
        s = None
    except (OSError, ValueError) as e:
        return [item("agy-mesh", name, p, "hint", "fleet install agy", "not readable JSON (%s); agy lanes get "
                     "the mesh from their launch agent" % e)]
    if isinstance(s, dict) and s.get("disabled") is not True:
        return [item("agy-mesh", name, p, "ok")]
    return [item("agy-mesh", name, p, "hint", "fleet install agy",
                 "no enabled fleet server; kit lanes get the mesh from their launch agent, other agy sessions get none")]


def check_agy_guard():
    """Issue #436: agy lanes run the role guard as a hook, and agy lets a call through when a hook fails, so run the
    hook of every role here, and name each live tmux lane whose own hook is missing (started before the kit had it) or wrong."""
    import fleet_agy_guard as g
    p = os.path.join(HERE, "fleet_agy_guard.py")
    name = "role guard in agy lanes"
    try:
        with open(os.path.join(state_dir(), "roster.json")) as f:
            r = json.load(f)
    except (OSError, ValueError):
        r = None
    live = [e for e in (r.values() if isinstance(r, dict) else r if isinstance(r, list) else [])
            if isinstance(e, dict) and e.get("cli") == "agy" and e.get("status") == "live" and e.get("transport") != "acp"
            and e.get("role") != "probe" and isinstance(e.get("name"), str) and e["name"]]
    names = sorted(set(g.roles()) | {str(e.get("role") or "worker") for e in live})  # a live lane's role, its file gone or not
    bad = ["%s: %s" % (n, why) for n in names for why in [g.check(n)] if why]
    out = [item("agy-guard", name, p, "blocks", "check that python3 runs and that the kit's roles/*.guard.json files are "
                "there and whole", "; ".join(bad))
           if bad else item("agy-guard", name, p, "ok")]
    for e in live:
        lane = e["name"]
        h = os.path.join(state_dir(), "launch", lane + ".agy-agent", ".agents", "hooks.json")
        why = g.lane_hook_fault(h, e.get("role") or "worker")
        if why:
            fix = "fleet desks restart %s" % lane if e.get("mode") == "desk" else "restart %s (ROUTE: park, then reopen)" % lane
            out.append(item("agy-guard", "role guard in %s" % lane, h, "stale", fix, why))
    return out


def check_whosaid():
    """Issue #599: the installed whosaid against the minimum the box's outbox.json needs. Only an older one is a finding."""
    import fleet_whosaid_version as wv
    c = wv.check()
    verdict = {"old": "stale", "ok": "ok", "unknown": "hint", "unreadable": "hint"}.get(c["status"], "optional")
    return [item("whosaid", "whosaid version for outbox.json", c["path"] or c["config"], verdict,
                 wv.fix(c) if verdict == "stale" else None, c["reason"])]


def check_inbox_reads():
    """Issue #1070: an INBOX source set to read every chat whose exporter has shown only accepted ones."""
    try:
        import fleet_inbox
        import fleet_inbox_sources as sources
        path = fleet_inbox.config_path()
        cfg, switches = fleet_inbox.load_config(path)
        doc, _ = sources.load(cfg)
        on = {n: s for n, s in cfg.items() if fleet_inbox.switch_status(s, switches)[0]}
        rows = sources.unproven(on, doc)
    except (Exception, SystemExit):
        return []  # a config or list that can't be read is the poll's own error
    return [item("inbox-reads", "INBOX %s reads every chat" % name, path, "hint", None,
                 text + " Check what it prints: fleet inbox sources accepted") for name, _, text in rows]


def check_outbox_replies():
    """Issue #890: a send stops when its chat can't be read again, so a box that sends needs replies.APP in outbox.json.
    Missing is a finding only where that app is sent from here; with sending off it is a note. Issue #904: each
    configured replies.APP status command is run once, and one that fails is a finding."""
    if HERE not in sys.path:
        sys.path.insert(0, HERE)
    import fleet_outbox
    try:
        with contextlib.redirect_stderr(io.StringIO()), contextlib.redirect_stdout(io.StringIO()):
            cfg = fleet_outbox.load_config()
            rows = fleet_outbox.replies.unset(cfg) if os.path.exists(cfg["path"]) else []
            broken = fleet_outbox.replies.probe(cfg) if os.path.exists(cfg["path"]) else []
    except (Exception, SystemExit):
        return []  # an outbox.json that can't be read is the whosaid item's finding
    out = []
    for app, way, fix in rows:
        name = "outbox.json reads %s chats before a send" % app
        if way == "send":
            out.append(item("outbox-replies", name, cfg["path"], "missing", fix,
                            "no replies.%s: every %s send stops until it is there; then check it, it sends nothing: "
                            "fleet outbox read-check --app %s --thread THREAD-ID" % (app, app, app)))
        else:
            out.append(item("outbox-replies", name, cfg["path"], "optional", None,
                            "%s sending is off on this box, so nothing needs it; before turning it on, %s" % (app, fix)))
    for app, why in broken:  # issue #904: v1.0.33 suggested `whosaid teams status`, which exits 2
        spec = cfg["replies"][app]
        fix = None
        if spec["format"] == "whosaid" and app == "teams":
            good = fleet_outbox.replies.whosaid_status(spec["status"])
            if spec["status"] != good:
                fix = 'set replies.teams.status in %s to this: "status": %s' % (cfg["path"], json.dumps(good))
        out.append(item("outbox-replies", "outbox.json replies.%s.status command runs" % app, cfg["path"], "invalid", fix,
                        "replies.%s.status (%s) was run once and %s; every %s send stops while it fails; then check it, "
                        "it sends nothing: fleet outbox read-check --app %s --thread THREAD-ID"
                        % (app, " ".join(spec["status"]), why, app, app)))
    return out


def doctor():
    """Issue #284: the Claude and agy items only for a CLI the kit is in use for; any other CLI whose config dir is
    here gets one `optional` cli item instead (never a finding)."""
    items = []
    claude, why = cli_in_use("claude")
    if claude:
        items += check_plugin() + check_old_claude_skills()
    elif os.path.isdir(claude_dir()):
        items.append(unused_item("claude", claude_dir(), why))
    agy, why = cli_in_use("agy")
    if not agy and os.path.isdir(agy_config()):
        items.append(unused_item("agy", agy_config(), why))
    items += check_cli_files() + check_skills() + check_rules(claude) + check_bins()
    items += check_desk_layout()  # issue #674
    items += check_cred_env()  # issue #875
    if claude:
        items += check_mcp() + check_mesh_twice() + check_rm_waiver() + check_rm_timeout()
    if agy:
        items += check_agy_settings() + check_agy_auth_totp() + check_agy_quota() + check_agy_mesh() + check_agy_guard()
    if cli_in_use("codex")[0]:
        items += check_codex_limit()
    return items + check_tmux_guard_login() + check_tmux_socket() + check_info_pane() + check_desk_goal() + check_roles() + check_kiro_roles() + check_codex_model() + check_desk_roles() + check_desk_start() + check_desk_registration() + check_desk_doorbell() + check_whosaid() + check_outbox_replies() + check_inbox_reads()


def roles_main(rest):
    """fleet doctor roles [--json]: validate roles.toml and print the resolved setting per role (issue #143)."""
    if HERE not in sys.path:
        sys.path.insert(0, HERE)
    import fleet_roles
    bad = [a for a in rest if a != "--json"]
    if bad:
        sys.stderr.write("fleet doctor roles: unknown argument %s\n" % bad[0])
        return 2
    fleet_roles._WARNED.append(1)  # the check line below says it once
    ok, lines = fleet_roles.check()
    if "--json" in rest:
        out = fleet_roles.show()  # issue #676: a bad key drops only itself, so show what applies
        out.update({"ok": ok, "check": lines})
        print(json.dumps(out, indent=2))
        return 0 if ok else 1
    bad_lines = [ln for ln in lines if not ok and ": WARN " not in ln]
    unreadable = any(": can't read: " in ln for ln in bad_lines)
    for ln in lines:
        print(("invalid  " if ln in bad_lines else "") + ln)
    if unreadable:
        print("doctor roles: the file above can't be read, so the kit defaults apply until it is fixed; resolved now:")
    elif not ok:  # issue #676: only the keys above are ignored; every other setting in the file applies
        print("doctor roles: the %s above %s ignored until fixed, the rest of the file applies; resolved now:"
              % ("key" if len(bad_lines) == 1 else "keys", "is" if len(bad_lines) == 1 else "are"))
    fleet_roles.main(["show"])
    n = len(bad_lines) or (0 if ok else 1)
    print("doctor roles: %s" % ("clean" if ok else "%d finding%s" % (n, "" if n == 1 else "s")))
    return 0 if ok else 1


def main(argv):
    args = argv[1:]
    if not args or args[0] in ("-h", "--help", "help"):
        sys.stdout.write(__doc__)
        return 0 if args else 2
    if args[0] == "roles":
        return roles_main(args[1:])
    if args[0] == "adapters":
        if HERE not in sys.path:
            sys.path.insert(0, HERE)
        import fleet_acp_adapters
        return fleet_acp_adapters.doctor_main(args[1:])
    if args[0] != "install":
        sys.stderr.write("usage: fleet doctor install|roles|adapters [--json]\n")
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

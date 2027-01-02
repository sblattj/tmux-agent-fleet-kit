#!/usr/bin/env python3
"""A standing desk's own compaction limit (issue #1230): roles.toml [compact] route, decide, auth, outbox, inbox.

  fleet_compact_desk.py limit --name NAME --role ROLE --cli CLI [--model M] [--codex-home H] [--dir D] [--record FILE]
                              [--local 1]
      prints the tokens NAME compacts at by its own entry, or nothing: no entry, or one its model can't hold (one
      `fleet compact:` line on stderr then says why, and the desk starts on the normal limit).
  fleet_compact_desk.py used --record FILE (--tokens N | --window W) [--why TEXT]
      notes what the start really got, when something else lowered it. W is a Claude window, 183000 or 150k: Claude raises
      one under 100000, puts the variable of its managed settings above it, and compacts 33000 tokens under what it ends up with.

The launcher (bin/fleet cmd_launch) asks once per launch, with the name and role of the launch itself, and hands the
answer to each CLI's helper as --desk-limit N. Nothing reads it from the environment, so no --env, stored launch env or
shell of another desk can lift the 200000 cap (#700) for a lane without an entry. NAME has to be the desk's own (ROUTE
for route), so a worker started with a desk's role, or a lane that took a desk's name with another role, keeps the
normal limit. So does a desk renamed with FLEET_ROUTE or FLEET_DECIDE.

Does it fit? Only a window known to be too small falls back; every CLI caps its limit at the model's window by itself.
  claude    needs the limit plus Claude's 33000 buffer. Models up to Opus 4.6, Sonnet 4.6 and Haiku 4.5 have 200000
            without the [1m] suffix, and CLAUDE_CODE_DISABLE_1M_CONTEXT gives every model 200000.
  codex     compacts at 90% of the model's window at the latest; the window is in <codex home>/models_cache.json, and a
            model_context_window in the codex config goes before it, up to the model's maximum. One the kit can't read counts as the usual 272000.
  kiro      compacts at 80% of the window at the latest (lib/fleet_kiro_compact.py asks the CLI, and decides there).
  opencode, agy   the kit does not know their windows; a smaller model compacts earlier by itself.
  a local model (--local 1) has a limit of its own, so the desk's is not used.

The record ($FLEET_STATE/launch/<DESK>.compact.json: asked, used, why, top, cli, model, at) is what the desk's last start
really got. `fleet roles show` prints it.
"""
import datetime
import json
import os
import re
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import fleet_state_guard  # noqa: E402,F401  only the installed kit uses the real records
import fleet_roles  # noqa: E402

SMALL_CLAUDE = 200000
CODEX_PERCENT = 90
CODEX_USUAL = 272000
NO_1M = "CLAUDE_CODE_DISABLE_1M_CONTEXT"
_CLAUDE_ID = re.compile(r"claude-(?:(opus|sonnet|haiku)-)?(\d)(?:[-.](\d{1,2}))?(?!\d)")


def warn(msg):
    sys.stderr.write("fleet compact: %s\n" % msg)


def truthy(v):
    return str(v or "").strip().lower() in ("1", "true", "yes", "on")


def managed_docs():
    """Claude's managed settings files, strongest first. Nothing the kit writes ranks above them."""
    import fleet_compact_cap
    docs = [read(f) for f in fleet_compact_cap.managed_files()]
    return docs[::-1]


def claude_window(model, env, cwd=None):
    """200000 for a model known to have no more, else None (1000000, or not known: Claude caps it itself)."""
    import fleet_claude_defaults  # a settings file's env block beats the process environment in Claude Code
    docs = managed_docs() + fleet_claude_defaults.settings_docs(cwd or os.getcwd(), env)
    blocks = [d["env"] for d in docs if isinstance(d.get("env"), dict)] + [env]
    if truthy(next((b[NO_1M] for b in blocks if b.get(NO_1M) not in (None, "")), "")):
        return SMALL_CLAUDE
    m = (model or "").strip().lower()
    alias = "ANTHROPIC_DEFAULT_%s_MODEL" % m.replace("[1m]", "").upper()
    if m.replace("[1m]", "") in ("opus", "sonnet", "haiku"):  # the person can point an alias at another model
        m = str(next((b[alias] for b in blocks if b.get(alias)), m)).strip().lower() + ("[1m]" if m.endswith("[1m]") else "")
    if m.endswith("[1m]"):
        return None
    if m == "haiku" and any(truthy(env.get("CLAUDE_CODE_USE_" + p)) for p in ("BEDROCK", "VERTEX", "FOUNDRY")):
        return SMALL_CLAUDE  # Haiku 4.5 there
    got = _CLAUDE_ID.search(m)
    if not got:
        return None
    family, major, minor = got.group(1), int(got.group(2)), int(got.group(3) or 0)
    return SMALL_CLAUDE if major < 4 or (major == 4 and not (family == "opus" and minor >= 7)) else None


def codex_key(home, role, key):
    """A top-level key of the codex config this start reads: the role profile's, else the user's config.toml's, else None."""
    import fleet_compact_codex
    for path in fleet_compact_codex.user_layers(home, "fleet-%s" % role):
        try:
            with open(path, encoding="utf-8", errors="replace") as f:
                for line in f:
                    if line.lstrip().startswith("["):
                        break  # top-level keys only
                    got = re.match(r"""\s*%s\s*=\s*["']?([^"'#\s]+)""" % key, line)
                    if got:
                        return got.group(1)
        except OSError:
            continue
    return None


def codex_window(model, home, own=None):
    """The window of MODEL in tokens, or None. OWN, the config's model_context_window, goes before the model's own, up to
    its max_context_window (codex-rs/models-manager/src/model_info.rs; CODEX_USUAL for a model it has no entry for)."""
    home = home or os.environ.get("CODEX_HOME") or os.path.join(os.path.expanduser("~"), ".codex")
    try:
        with open(os.path.join(home, "models_cache.json"), encoding="utf-8") as f:
            models = json.load(f).get("models")
        row = next((m for m in models if isinstance(m, dict) and m.get("slug") == model), {})
    except (OSError, ValueError, AttributeError, TypeError):
        row = {}
    n, top = [v if isinstance(v, int) and not isinstance(v, bool) and v > 0 else None
              for v in (row.get("context_window"), row.get("max_context_window"))]
    if own:
        return min(own, top or n or CODEX_USUAL)
    return n


def too_small(limit, cli, model, role, home, env, cwd=None):
    """(why a desk on CLI and MODEL can't compact at LIMIT, the latest it can), or (None, None)."""
    if cli == "claude":
        win = claude_window(model, env, cwd)
        need = limit + fleet_roles.CLAUDE_AUTOCOMPACT_BUFFER
        if win and win < need:
            return ("%s has a window of %d and this needs %d" % (model or "its model", win, need),
                    win - fleet_roles.CLAUDE_AUTOCOMPACT_BUFFER)
    elif cli == "codex":
        model = model or codex_key(home, role, "model")
        own = (codex_key(home, role, "model_context_window") or "").replace("_", "")
        win = codex_window(model, home, int(own) if own.isdigit() else None)
        top = (win or CODEX_USUAL) * CODEX_PERCENT // 100
        if top < limit and win is None:
            return ("the window of %s is not known here, and the usual codex window is %d"
                    % (model or "codex's own default model", CODEX_USUAL), None)
        if top < limit:
            return ("codex compacts %s at %d at the latest, %d%% of its window of %d" % (model, top, CODEX_PERCENT, win),
                    top)
    return None, None


def fallback_line(asked, why):
    return "this desk's own limit of %d can't be used: %s. It starts on the normal limit (#1230)" % (asked, why)


def read(path):
    try:
        with open(path, encoding="utf-8") as f:
            row = json.load(f)
        return row if isinstance(row, dict) else {}
    except (OSError, ValueError):
        return {}


def write(path, row):
    """The record only feeds `fleet roles show`, so a failure never stops a start."""
    if not path:
        return
    tmp = "%s.tmp.%d" % (path, os.getpid())
    try:
        os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(row, f)
            f.write("\n")
        os.replace(tmp, path)
    except OSError as e:
        warn("could not write %s (%s); only fleet roles show misses it" % (path, e))


def window_tokens(text):
    """(the tokens Claude compacts at for the window TEXT the kit gives it, why it is another one or None)."""
    from fleet_compact_cap import CLAUDE_KEY, agy_tokens
    n, why = agy_tokens(str(text)), None
    for v in [d["env"].get(CLAUDE_KEY) for d in managed_docs() if isinstance(d.get("env"), dict)]:
        m = agy_tokens(str(v)) if v is not None else None
        if m:
            if m != n:
                n, why = m, "Claude's managed settings set a window of %d" % m
            break
    return (max(n, fleet_roles.CLAUDE_WINDOW_MIN) - fleet_roles.CLAUDE_AUTOCOMPACT_BUFFER if n else None), why


def used(path, tokens, why=None, window=None):
    """What the start really got. WHY None keeps the reason already there. WINDOW: the Claude window text it was given."""
    row = read(path) if path else {}
    if row:
        if str(tokens).isdigit():
            tokens = min(int(tokens), row.get("top") or int(tokens))  # the CLI caps itself at its model's window
        row["used"] = tokens
        if window is not None:
            row["window"] = window
        if why is not None:
            row["why"] = why
        elif tokens != row.get("asked") and not row.get("why"):
            row["why"] = "a lower limit of your own, or an --env value, applies"
        write(path, row)


def limit(name, role, cli, model=None, home=None, path=None, env=None, cwd=None, local=False):
    """The tokens, or None for the normal limit. A bad line in roles.toml is the launcher's to report, not ours."""
    asked = fleet_roles.desk_compact(role, fleet_roles.load(warn=False)[0]) if role and name == role.upper() else None
    if asked is None:
        if path and os.path.exists(path):
            os.unlink(path)  # its entry left roles.toml: this start has none
        return None
    why, top = ("a local model has a limit of its own", None) if local else too_small(asked, cli, model, role, home, os.environ if env is None else env, cwd)
    write(path, {"asked": asked, "used": None if why else asked, "why": why or "", "top": top, "cli": cli, "model": model or "",
                 "at": datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")})
    if why:
        warn(fallback_line(asked, why))
        return None
    return asked


def is_last_start(name, row, state):
    """Whether ROW is about NAME's last start: every kit writes the window of a Claude start to its settings file, so a
    start by an older kit, or under another role, shows there. Nothing to hold it against on another CLI: True."""
    env = read(os.path.join(state, "launch", name + ".settings.json")).get("env")
    return row.get("cli") != "claude" or (isinstance(env, dict) and env.get("CLAUDE_CODE_AUTO_COMPACT_WINDOW") == row.get("window"))


def in_use(name, state):
    """The tokens the Claude desk NAME really compacts at since its last start, or None without an entry of its own then."""
    row = read(os.path.join(state, "launch", name + ".compact.json"))
    n = row.get("used") if row.get("cli") == "claude" and is_last_start(name, row, state) else None
    return n if isinstance(n, int) and not isinstance(n, bool) and n > 0 else None


def status(role, asked, state):
    """What `fleet roles show` says about a desk's entry: {value, used, why, cli, model, at}."""
    row = read(os.path.join(state, "launch", role.upper() + ".compact.json"))
    out = {"value": asked, "used": row.get("used"), "why": row.get("why") or "", "cli": row.get("cli"),
           "model": row.get("model"), "at": row.get("at")}
    if not row:
        out["why"] = "%s has not started since this was set" % role.upper()
    elif not is_last_start(role.upper(), row, state):
        out["used"], out["why"] = None, "%s last started without it" % role.upper()
    elif row.get("asked") != asked:
        out["why"] = "it was %s when %s last started" % (row.get("asked"), role.upper())
    return out


def status_line(role, s):
    head = "compact limit of %s: %d (file)" % (role.upper(), s["value"])
    if s["used"] is None:
        return "%s; not in use%s: %s" % (head, "" if s["at"] else " yet", s["why"])
    on = " ".join(x for x in (s["cli"], s["model"]) if x)
    return "%s; in use: %s on %s since %s%s" % (head, s["used"], on, s["at"], "; " + s["why"] if s["why"] else "")


def main(argv):
    a = argv[1:]
    takes = {"limit": ("--name", "--role", "--cli", "--model", "--codex-home", "--record", "--dir", "--local"),
             "used": ("--record", "--tokens", "--window", "--why")}.get(a[0] if a else "", ())
    if not takes or len(a) % 2 != 1 or any(k not in takes for k in a[1::2]):
        sys.stderr.write(__doc__)
        return 2
    o = dict(zip(a[1::2], a[2::2]))
    if a[0] == "used":
        tokens, why = window_tokens(o["--window"]) if "--window" in o else (o.get("--tokens"), None)
        if tokens is not None:
            used(o.get("--record"), tokens, o.get("--why") or why, o.get("--window"))
        return 0
    n = limit(o.get("--name"), o.get("--role"), o.get("--cli"), o.get("--model"), o.get("--codex-home"), o.get("--record"),
              cwd=o.get("--dir"), local=bool(o.get("--local")))
    if n is not None:
        print(n)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))

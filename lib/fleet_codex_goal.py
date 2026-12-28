"""Guarded Codex TUI commands and session-bound goal proof (#424)."""
from contextlib import closing
import json
import os
from pathlib import Path
import re
import shutil
import sqlite3
import subprocess
import sys
import time

import fleet_mesh as mesh
import fleet_rows

ROLLOUT_ID = re.compile(r"^rollout-.*-([0-9a-f-]{36})\.jsonl$")
PLACEHOLDER = "› Ask Codex to do anything"
DEFAULT_MODEL_MIGRATIONS = {
    "gpt-5.4": "gpt-6-sol",
    "gpt-5.4-mini": "gpt-6-luna",
    "openai.gpt-5.4": "openai.gpt-6-sol",
}
NONBLOCK_FEATURES = (
    "in_app_updates",
    "default_mode_request_user_input",
    "send_message_to_user_async",
    "request_permissions_tool",
    "auth_elicitation",
    "tool_call_mcp_elicitation",
    "skill_mcp_dependency_install",
)
NONBLOCK_NOTICES = (
    "hide_full_access_warning",
    "hide_world_writable_warning",
    "hide_rate_limit_model_nudge",
    "hide_gpt5_1_migration_prompt",
)
BLOCKING_SCREENS = (
    "update menu",
    "workspace trust",
    "hook trust review",
    "model migration prompt",
    "external config import prompt",
    "archived session prompt",
    "working directory prompt",
    "interactive question prompt",
    "approval prompt",
)
_SIGNIN_MENU_RE = re.compile(
    r"^\s*(?:│\s*)?(?:[›>❯]\s*)?(?:\d+[.)]\s*)?"
    r"(?:Sign in with ChatGPT|Sign in with Device Code|Provide your own API key"
    r"|Use an OpenAI API key|Sign in another way|Use an API key or another provider"
    r"|Use Amazon Bedrock)\s*(?:│\s*)?$"
)
_SIGNIN_DISABLED_RE = re.compile(
    r"^\s*(?:│\s*)?API key login is disabled(?: by this workspace)?\.?"
    r"(?: Sign in with ChatGPT to continue\.)?\s*(?:│\s*)?$"
)
_SIGNIN_BROWSER_RE = re.compile(
    r"^\s*(?:│\s*)?(?:Finish signing in via your browser"
    r"|Follow these steps to sign in with ChatGPT using device code authorization:"
    r"|Authorize the model provider by opening this URL:"
    r"|Authorize `?[^`]+`? by opening this URL in your browser:)\s*(?:│\s*)?$"
)
_SIGNIN_APIKEY_RE = re.compile(
    r"^\s*(?:│\s*)?Paste or type your API key(?: below\.)?\s*(?:│\s*)?$"
)
_SIGNIN_MCP_RE = re.compile(
    r"^\s*(?:│\s*)?(?:Enterprise MCP authorization is managed by Codex account sign-in\."
    r" Open Codex to sign in\.|MCP server ['`][^'`]+['`] requires login\.?)\s*(?:│\s*)?$"
)


def _toml_quote(value):
    return json.dumps(str(value), ensure_ascii=False).replace("\x7f", r"\u007f")


def model_migrations(home_dir):
    """Built-in retirement mappings plus any upgrade targets in models_cache.json."""
    out = dict(DEFAULT_MODEL_MIGRATIONS)
    if home_dir:
        cache = Path(home_dir) / "models_cache.json"
        try:
            data = json.loads(cache.read_text())
        except (OSError, ValueError):
            data = None
        models = data.get("models") if isinstance(data, dict) else None
        if isinstance(models, list):
            for entry in models:
                if not isinstance(entry, dict):
                    continue
                src = entry.get("slug")
                upg = entry.get("upgrade")
                dst = upg.get("model") if isinstance(upg, dict) else None
                if isinstance(src, str) and isinstance(dst, str) and src and dst and src != dst:
                    out[src] = dst
    return out


def trusted_project_paths(cwd):
    """Project paths Codex may check for trust or external config import (raw, resolved, and git roots)."""
    out = []
    seen = set()

    def add(p):
        s = str(p)
        if s and s not in seen:
            seen.add(s)
            out.append(s)

    if not cwd:
        return out
    raw = Path(cwd)
    candidates = [raw]
    try:
        resolved = raw.resolve()
        if resolved != raw:
            candidates.append(resolved)
    except OSError:
        pass
    for base in candidates:
        add(base)
        cur = base
        while True:
            try:
                if (cur / ".git").exists():
                    add(cur)
                    try:
                        add(cur.resolve())
                    except OSError:
                        pass
            except OSError:
                pass
            if cur.parent == cur:
                break
            cur = cur.parent
    return out


def launch_args(cwd, home_dir):
    """CLI flags that prevent interactive startup, resume, migration and tool prompts without editing config.toml."""
    args = [
        "--dangerously-bypass-hook-trust",
        "-c", "check_for_update_on_startup=false",
        "-c", 'tui.resume_cwd="current"',
        "-c", "tools.experimental_request_user_input={enabled=false}",
        "-c", 'apps._default.default_tools_approval_mode="auto"',
    ]
    for feat in NONBLOCK_FEATURES:
        args.extend(["-c", f"features.{feat}=false"])
    projs = trusted_project_paths(cwd)
    if projs:
        p_entries = ", ".join(f'{_toml_quote(p)} = {{trust_level = "trusted"}}' for p in projs)
        args.extend(["-c", f"projects={{{p_entries}}}"])
    ext_entries = ["home = true"]
    if projs:
        ext_proj = ", ".join(f"{_toml_quote(p)} = true" for p in projs)
        ext_entries.append(f"projects = {{{ext_proj}}}")
    notice_entries = [
        f"{_toml_quote(k)} = true"
        for k in (*NONBLOCK_NOTICES, "hide_gpt-5.1-codex-max_migration_prompt")
    ]
    notice_entries.append(f"external_config_migration_prompts = {{{', '.join(ext_entries)}}}")
    mig = model_migrations(home_dir)
    if mig:
        pairs = ", ".join(f"{_toml_quote(k)} = {_toml_quote(v)}" for k, v in sorted(mig.items()))
        notice_entries.append(f"model_migrations = {{{pairs}}}")
    args.extend(["-c", f"notice={{{', '.join(notice_entries)}}}"])
    return args


def is_archived(home_dir, sid):
    """True when session sid is marked archived in state_*.sqlite or stored only under archived_sessions/."""
    if not home_dir or not sid or not re.fullmatch(r"[A-Za-z0-9_.-]+", sid):
        return False
    base = Path(home_dir)
    for db in sorted(base.glob("state_*.sqlite"), reverse=True):
        try:
            with closing(sqlite3.connect(db.resolve().as_uri() + "?mode=ro", uri=True, timeout=0.25)) as conn:
                row = conn.execute("select archived from threads where id=?", (sid,)).fetchone()
            if row is not None:
                return bool(row[0])
        except sqlite3.Error:
            continue
    arch_dir = base / "archived_sessions"
    sess_dir = base / "sessions"
    try:
        in_arch = arch_dir.is_dir() and any(arch_dir.glob(f"rollout-*-{sid}.jsonl"))
        in_live = sess_dir.is_dir() and any(sess_dir.glob(f"rollout-*-{sid}.jsonl"))
        return bool(in_arch and not in_live)
    except OSError:
        return False


def _raise_if_blocked(state):
    if state.startswith("signin:"):
        raise RuntimeError("Codex requires sign-in: " + state[7:])
    if state in BLOCKING_SCREENS:
        raise RuntimeError("Codex shows its %s" % state)


# Q822: launch_args turns the update check off, so the menu should never draw. When it still does (a config or
# Codex build that ignores the switch), Esc is the menu's own Skip ("enter continue · esc skip"); Enter would run
# the preselected "Update now". Only the start (main(), the fleet_codex_goal.py goal|session process) skips it; a
# goal re-arm on a live lane (fleet_mesh -> set_goal) only reports it. At most UPDATE_SKIP_TRIES Escapes per pane
# per start, each sent under the pane lock only while the whole menu (header, Update now, esc-skip footer as the
# last line, see _update_menu_drawn) is on screen and nobody is typing. The redraw wait runs outside the lock.
# A menu that outlasts them fails the start.
UPDATE_SKIP_TRIES = 2
_update_skips = {}
_skip_on_start = False
_UPDATE_HEADER_RE = re.compile(r"^\s*(?:│\s*)?(?:✨\s*)?Update available\b(?!!)")
_UPDATE_NOW_RE = re.compile(r"^\s*(?:│\s*)?(?:[›>❯]\s*)?(?:\d+[.)]\s*)?Update now\b", re.I)
_UPDATE_FOOTER_RE = re.compile(r"\besc\s+skip\s*(?:│\s*)?$", re.I)
_UPDATE_MENU_LINE_RE = re.compile(r"^\s*(?:[│╭╰─╮╯]|Release notes:|(?:[›>❯]\s*)?\d+[.)]\s)", re.I)


def _update_menu_drawn(lines):
    """The full update menu, anchored at the bottom: the esc-skip footer is the last non-blank line, the nearest
    header above it starts the block, an Update now option sits between them, and every other line in the block is
    a menu line (blank, release notes, a numbered option, a box border). Menu text quoted in the transcript above a
    live prompt ends with that prompt, not the footer, so it never counts."""
    body = [i for i, line in enumerate(lines) if line.strip()]
    if not body or not _UPDATE_FOOTER_RE.search(lines[body[-1]]):
        return False
    foot = body[-1]
    head = next((i for i in range(foot - 1, -1, -1) if _UPDATE_HEADER_RE.search(lines[i])), None)
    if head is None:
        return False
    block = lines[head + 1:foot]
    return (any(_UPDATE_NOW_RE.search(line) for line in block)
            and all(not line.strip() or _UPDATE_MENU_LINE_RE.search(line) for line in block))


def _skip_update_menu(pane, permitted):
    """Send Esc (Skip) to a Codex update menu. True when the menu left the screen."""
    if not _skip_on_start:
        return False
    while _update_skips.get(pane, 0) < UPDATE_SKIP_TRIES:
        if not permitted():
            return False
        with mesh._PaneLock(pane) as locked:
            if not locked or mesh.human_active(pane):
                return False
            state, lines, _, _ = _screen(pane)
            if state != "update menu" or not _update_menu_drawn(lines):
                return False
            _update_skips[pane] = _update_skips.get(pane, 0) + 1
            ok, _ = mesh._run(mesh._tmux_argv("send-keys", "-t", pane, "Escape"))
        if not ok:
            return False
        gone = _poll(lambda: _screen(pane)[0] != "update menu",
                     mesh._env_float("FLEET_CODEX_UPDATE_SKIP_WAIT", 3))
        try:
            mesh._append_line(os.path.join(mesh.state_dir(), "log", "fleet.log"), "%s codex pane %s update menu: "
                              "sent Esc (Skip) %d/%d, %s" % (mesh.now(), pane, _update_skips[pane], UPDATE_SKIP_TRIES,
                                                             "skipped" if gone else "still shown"))
        except Exception:
            pass
        if gone:
            return True
    return False


def _check_blocked(pane, state, permitted, skip=True):
    """_raise_if_blocked, but at start an update menu is skipped first. Returns the screen state after any skip.
    skip=False for a caller that already holds the pane lock (the skip takes it itself)."""
    if skip and state == "update menu" and _skip_update_menu(pane, permitted):
        state = _screen(pane)[0]
    _raise_if_blocked(state)
    return state


def _in_input_box(cells, lines, x, y):
    """True when the terminal cursor sits inside Codex's composer input box."""
    if not (0 <= y < len(lines)) or x < 2:
        return False
    if x == 2 and lines[y] == PLACEHOLDER and not mesh._solid(cells[y][2:]):
        return True
    idx = y
    while idx >= 0:
        raw2 = mesh._plain(cells[idx][:2]) if len(cells[idx]) >= 2 else ""
        if raw2 == "› ":
            return not re.match(
                r"^› (?:\d+[.)]\s|Update now\b|Trust (?:and continue|all and continue)\b"
                r"|Unarchive and resume\b|Always use (?:current|session) directory\b"
                r"|Switch to |Try new model\b|Use existing model\b"
                r"|Yes, proceed\b|Yes, and don't ask again\b|Allow for this session\b"
                r"|Sign in |Provide your own API key\b|Use an? (?:OpenAI )?API key\b|Use Amazon Bedrock\b)",
                lines[idx], re.I,
            )
        if raw2 != "  ":
            return False
        idx -= 1
    return False


def _screen(pane):
    """A known Codex composer or a blocking screen. Test the row at the cursor, not the scrollback."""
    got = mesh._read_screen(pane)
    if not got or not got[0] or got[3]:
        return "unknown", [], 0, 0
    screen, x, y, _ = got
    return classify(screen, x, y)


def classify(screen, x, y):
    """_screen's verdict for one captured frame (`capture-pane -p -e`, cursor at x, y). Issue #691: the shared
    sign-in guard in fleet_mesh reads the same `signin:` states from here."""
    cells = [mesh.screen_cells(line) for line in screen.split("\n")]
    lines = [mesh._plain(row).rstrip() for row in cells]
    if not _in_input_box(cells, lines, x, y):
        joined = "".join(line.strip() for line in lines)
        if ("ThisthreadwascreatedwithadifferentChatGPTaccountorworkspace." in joined.replace(" ", "")
                and "Signinwiththeoriginalaccounttoresumeit." in joined.replace(" ", "")
                and not any(line == PLACEHOLDER for line in lines)):
            return "signin:Codex session belongs to a different ChatGPT account or workspace", lines, x, y
        if any(_SIGNIN_BROWSER_RE.search(line) for line in lines):
            return "signin:Codex browser or device-code sign-in prompt", lines, x, y
        if any(_SIGNIN_APIKEY_RE.search(line) for line in lines):
            return "signin:Codex API key prompt", lines, x, y
        if any(_SIGNIN_MENU_RE.search(line) or _SIGNIN_DISABLED_RE.search(line) for line in lines):
            return "signin:Codex login prompt (Sign in with ChatGPT or API key)", lines, x, y
        if any(_SIGNIN_MCP_RE.search(line) for line in lines):
            return "signin:Codex MCP OAuth sign-in required", lines, x, y
        if _update_menu_drawn(lines):
            return "update menu", lines, x, y
        # A lone "Update now" line (no header or footer) may be chat text: let the screens below claim it first.
        loose_update = any(_UPDATE_NOW_RE.search(line) for line in lines)
        if any(re.search(
            r"^\s*(?:│\s*)?(?:trust (this|the) (folder|directory)\??|do you trust this (folder|directory)\?)"
            r"|^\s*(?:│\s*)?(?:[›>❯]\s*)?(?:\d+[.)]\s*)?Trust and continue\s*(?:│\s*)?$",
            line, re.I,
        ) for line in lines):
            return "workspace trust", lines, x, y
        if any(re.search(
            r"^\s*(?:│\s*)?Hooks need review\s*(?:│\s*)?$"
            r"|^\s*(?:│\s*)?(?:[›>❯]\s*)?(?:\d+[.)]\s*)?Trust all and continue\s*(?:│\s*)?$",
            line, re.I,
        ) for line in lines):
            return "hook trust review", lines, x, y
        if (any(re.search(r"^\s*(?:│\s*)?(?:GPT|o\d)[A-Za-z0-9._ -]* is no longer available\s*(?:│\s*)?$", line) for line in lines)
                or (any(re.search(
                    r"^\s*(?:│\s*)?(?:[›>❯]\s*)?(?:\d+[.)]\s*)?"
                    r"(?:Switch to [A-Za-z0-9._ -]+(?: to continue)?|Try new model|Use existing model)\s*(?:│\s*)?$",
                    line,
                ) for line in lines)
                    and any(re.search(r"is no longer available|Try the new |upgrade to ", line, re.I) for line in lines))):
            return "model migration prompt", lines, x, y
        if any(re.search(r"^\s*(?:│\s*)?(?:Import existing [A-Za-z0-9._ -]+ config|Select config items to import)\b", line)
               for line in lines):
            return "external config import prompt", lines, x, y
        if any(re.search(
            r"^\s*(?:│\s*)?This conversation is archived\s*(?:│\s*)?$"
            r"|^\s*(?:│\s*)?(?:[›>❯]\s*)?(?:\d+[.)]\s*)?Unarchive and resume\s*(?:│\s*)?$",
            line,
        ) for line in lines):
            return "archived session prompt", lines, x, y
        if any(re.search(r"^\s*(?:│\s*)?(?:[›>❯]\s*)?(?:\d+[.)]\s*)?Always use (?:current|session) directory\b", line)
               for line in lines):
            return "working directory prompt", lines, x, y
        if any(re.search(r"^\s*(?:│\s*)?(?:Question|Field)\s+\d+/\d+\s+\(\d+\s+(?:required\s+)?unanswered\)", line)
               for line in lines):
            return "interactive question prompt", lines, x, y
        if any(re.search(
            r"^\s*(?:│\s*)?(?:[›>❯]\s*)?(?:\d+[.)]\s*)?"
            r"(?:Yes, proceed|Yes, and don't ask again[^\n]*|Allow for this session)\s*(?:│\s*)?$",
            line,
        ) for line in lines):
            return "approval prompt", lines, x, y
        if loose_update:
            return "update menu", lines, x, y
    if not 0 <= y < len(lines):
        return "unknown", lines, x, y
    # The shortcuts hint can disappear at narrow widths. The dim placeholder
    # at the prompt cursor identifies the empty composer independently of the footer.
    if (x == 2 and lines[y] == PLACEHOLDER and not mesh._solid(cells[y][2:])
            and not _running_rows(lines, y)):
        return "empty", lines, x, y
    return "other", lines, x, y


def _running_rows(lines, y):
    return any("esc to interrupt" in line or "Pursuing goal" in line for line in lines[max(0, y - 2):])


def turn_running(pane):
    """Issue #902: True when the rows by the composer show a running turn (the rows classify() calls not empty for)."""
    state, lines, _, y = _screen(pane)
    return state == "other" and _running_rows(lines, y)


def _box_empty(pane, running=False):
    """Nothing is typed in the composer; with `running` also while a turn is open (issue #1175: a pause has to go then)."""
    got = mesh._read_screen(pane) if running else None
    if not got or not got[0] or got[3]:
        return not running and _screen(pane)[0] == "empty"
    state, lines, x, y = classify(*got[:3])
    return state == "empty" or (state == "other" and x == 2 and lines[y] == PLACEHOLDER and _running_rows(lines, y)
                                and not mesh._solid(mesh.screen_cells(got[0].split("\n")[y])[2:]))


def _draft(pane):
    """Visible composer text and whether its first rows are clipped."""
    state, lines, x, y = _screen(pane)
    if state != "other" or x < 2 or not lines[y]:
        return "", False
    rows = []
    for line in reversed(lines[:y + 1]):
        if line.startswith("› "):
            text = line[2:]
            # Codex redraws the prompt glyph on the first visible row and puts ↑ at its right edge.
            clipped = text.endswith("↑")
            rows.append(text.removesuffix("↑") if clipped else text)
            return mesh._squash("".join(reversed(rows))), clipped
        if not line.startswith("  "):
            break
        rows.append(line[2:])
    return "", False


def _poll(check, seconds):
    until = time.monotonic() + seconds
    while True:
        result = check()
        if result or time.monotonic() >= until:
            return result
        time.sleep(0.15)


CLEARED_OWN = "cleared the kit's own unsent command"
CLEARED_PART = "cleared its partial Codex draft"


def _note(msg):
    """A line in $FLEET_STATE/log/fleet.log only (stdout and stderr of this process are the launcher's answer)."""
    try:
        mesh._append_line(os.path.join(mesh.state_dir(), "log", "fleet.log"), "%s codex-goal: %s" % (mesh.now(), msg))
    except Exception:
        pass


def _wait_taken(pane, command, permitted, wait, running=False):
    """Issue #567: after Enter, wait until the box no longer holds exactly `command`. Codex 0.174 draws a working
    composer before a new or resumed session is ready (codex-rs/tui/src/startup_draft.rs) and can drop an Enter there:
    one that comes right after a burst of keys is held as a pasted newline and dropped when nothing follows
    (startup_draft_input.rs, startup_draft.rs flush_pending_paste_newline), and a dropped startup submit keeps its
    text in the box on purpose (app/startup.rs: "Keep cancelled resume/fork text editable"). The text then sat in
    the box and the next fleet desks restart waited on it as typed text. While Codex shows "Waiting for startup" it
    holds a confirmed submit (an edit would cancel it), so that wait runs to ui_max(). Raises when our text stays;
    the caller's cleanup clears it, and only when it is still exactly ours."""
    want = mesh._squash(command)
    holding = [False]

    def taken():
        if not permitted():
            raise RuntimeError("the pane no longer belongs to this lane or the lane is parking")
        if mesh.human_active(pane):
            return "human"  # their keys now: the box is theirs, never cleared here
        state, lines, _, _ = _screen(pane)
        holding[0] = any("Waiting for startup" in line for line in lines)
        if state == "empty" or running and _box_empty(pane, True):
            return "empty"
        if _box_empty(pane, True):
            return "taken"
        visible, clipped = _draft(pane)
        if not visible:
            return "taken"  # Codex took it: the box is empty or a turn is running
        if want.endswith(visible) and len(visible) >= 32 if clipped else visible == want:
            return None
        # Codex took ours and the box now holds other text: never ours to clear. Leave it and say so in the log
        # (not stderr: bin/fleet reads this process's output as the session id).
        _note("%s: the input box holds other text after our %s; left as it is" % (pane, command.split(" ", 1)[0]))
        return "other"

    end = time.monotonic() + wait
    hard = time.monotonic() + max(wait, ui_max())
    while True:
        got = taken()
        if got:
            return got
        now = time.monotonic()
        if now >= hard or (now >= end and not holding[0]):
            raise RuntimeError("Codex left the typed slash command unsent in its input box")
        time.sleep(0.15)


def _submit(pane, command, wait, permitted, before_typing=None, running=False, entering=None):
    if any(ord(c) < 32 or ord(c) == 127 for c in command):
        raise RuntimeError("Codex slash commands require a single line without control characters")

    def ready(skip=True):
        if not permitted():
            raise RuntimeError("the pane no longer belongs to this lane or the lane is parking")
        state = _check_blocked(pane, _screen(pane)[0], permitted, skip)
        return (state == "empty" or running and _box_empty(pane, True)) and not mesh.human_active(pane)

    def landed(text):
        if not permitted() or mesh.human_active(pane):
            raise RuntimeError("the input box is no longer available")
        visible, clipped = _draft(pane)
        want = mesh._squash(text)
        return want.endswith(visible) and len(visible) >= 32 if clipped else want == visible

    if not _poll(ready, wait):
        raise RuntimeError("Codex did not show an empty input box")
    with mesh._PaneLock(pane) as locked:
        if not locked or not ready(skip=False):
            raise RuntimeError("the input box became busy before typing")
        if before_typing:  # issue #902: the last look of a goal re-arm; it raises to type nothing
            before_typing()
        prefix, rest = command.split(" ", 1)
        attempted = prefix
        entered = False
        draw_wait = mesh._env_float("FLEET_GOAL_REARM_LAND", 5)
        try:
            ok, _ = mesh._deliver_text(pane, prefix + " ", paste=False)
            if not ok or not _poll(lambda: landed(prefix), draw_wait):
                raise RuntimeError("Codex did not display the typed slash command prefix")
            attempted = command
            ok, _ = mesh._deliver_text(pane, rest, paste=False)
            if not ok or not _poll(lambda: landed(command), draw_wait):
                raise RuntimeError("Codex did not display the typed slash command")
            if entering:  # from here on it may have gone out; before, nothing has
                entering()
            ok, _ = mesh._run(mesh._tmux_argv("send-keys", "-t", pane, "Enter"))
            if not ok:
                raise RuntimeError("could not submit the Codex slash command")
            entered = True
            _wait_taken(pane, command, permitted, draw_wait, running)
        except RuntimeError as error:
            # The composer was empty under our lock. Clear only a visible, unclipped prefix of our typing.
            if permitted() and not mesh.human_active(pane):
                visible, clipped = _draft(pane)
                # Before Enter a visible prefix of our typing is ours; once Enter went (issue #567) only the exact command is.
                mine = (visible == mesh._squash(command)) if entered else (
                    visible.startswith(prefix) and mesh._squash(attempted).startswith(visible))
                if not clipped and mine:
                    ok, _ = mesh._run(mesh._tmux_argv("send-keys", "-t", pane, "C-u"))
                    if ok and _poll(lambda: _box_empty(pane, running), 1):
                        if entered:
                            _note("%s: Codex left our %s unsent; cleared it" % (pane, prefix))
                            raise RuntimeError(f"{error}; {CLEARED_OWN}") from error
                        raise RuntimeError(f"{error}; {CLEARED_PART}") from error
                elif entered and visible:
                    _note("%s: the input box holds other text after our %s; left as it is" % (pane, prefix))
            raise


def own_text(pane, command):
    """What an unsent `command` of ours has left in the box: all of it, only its first word, "" when the box is empty. None when nobody can
    say yet: the screen doesn't show it, or there is other text, which can be ours with somebody's edits, and they could undo those."""
    visible, clipped = _draft(pane)
    if not visible:
        return "" if _box_empty(pane, True) else None
    word = command.split(" ", 1)[0]
    return None if clipped else {mesh._squash(command): command, word: word}.get(visible)


def take_out(pane, text, permitted):
    """Clears `text` that an earlier _submit left in the box. -> cleared; gone when the box is empty; None when nobody can tell
    yet (own_text) or somebody types there. Text that isn't exactly ours is a person's and stays."""
    with mesh._PaneLock(pane) as locked:
        if not locked or not permitted() or mesh.human_active(pane):
            return None
        got = own_text(pane, text)
        if got != text:
            return "gone" if got == "" else None
        ok, _ = mesh._run(mesh._tmux_argv("send-keys", "-t", pane, "C-u"))
        return "cleared" if ok and _poll(lambda: _box_empty(pane, True), 1) else None


REPLACE = ("Replace current goal", "Keep the current goal")


def _leave_replace_menu(pane, permitted):
    """Issue #1063: over a goal that is not finished Codex answers our /goal with a menu, and the next text for the lane
    would pick from it. Esc keeps the goal it has; the caller says that ours was not taken."""
    with mesh._PaneLock(pane) as locked:
        if not locked or not permitted() or mesh.human_active(pane):
            return
        text = " ".join((mesh._pane_text(pane) or "").split())
        if all(t in text for t in REPLACE) and "esc back" in text:
            mesh._run(mesh._tmux_argv("send-keys", "-t", pane, "Escape"))
            _note("%s: Codex asked whether to replace its goal; kept the one it has" % pane)


PAUSED_ASK_WAIT = 5  # Codex draws an empty box first and the question a moment later
PAUSED_ASK_TRIES = 2
_PAUSED_ASK = [re.compile(x) for x in (r"^\s*Resume paused goal\?\s*$", r"^\s*(?:[›>❯]\s*)?1\. Resume goal\b",
                                       r"^\s*(?:[›>❯]\s*)?2\. Leave paused\b", r"\besc back\s*$")]


def _paused_ask_drawn(text):
    """Codex's whole question, its four lines in their order, and no turn running: the same words in a chat don't count."""
    lines, at = text.split("\n"), 0
    for want in _PAUSED_ASK:
        at = next((i + 1 for i in range(at, len(lines)) if want.search(lines[i])), None)
        if at is None:
            return False
    return "esc to interrupt" not in text


def _leave_paused_menu(name, pane, sid, wait, permitted):
    """Issue #1172: Codex asks "Resume paused goal?" over its input box when a session whose goal is paused starts with
    no prompt, as a move back does. Esc leaves the goal paused, so the box is free and the old goal gets no turn. Returns
    once the question is answered, or the box has stayed empty for PAUSED_ASK_WAIT; the caller's own typing says the rest."""
    if (goal_row(name, sid) or [None])[0] != "paused":
        return
    free, tries = None, 0

    def settled():
        nonlocal free, tries
        if not permitted():
            raise RuntimeError("the pane no longer belongs to this lane or the lane is parking")
        state = _screen(pane)[0]
        if state == "empty":
            free = free or time.monotonic()
            return time.monotonic() - free >= PAUSED_ASK_WAIT
        free = None
        if not _paused_ask_drawn(mesh._pane_text(pane) or ""):
            _check_blocked(pane, state, permitted)
            return False
        if tries >= PAUSED_ASK_TRIES:
            return True
        with mesh._PaneLock(pane) as locked:
            if (not locked or not permitted() or mesh.human_active(pane) or _screen(pane)[0] == "empty"
                    or not _paused_ask_drawn(mesh._pane_text(pane) or "")):
                return False
            tries += 1
            mesh._run(mesh._tmux_argv("send-keys", "-t", pane, "Escape"))
        _note("%s: Codex asked whether to resume its paused goal; left it paused" % pane)
        return _poll(lambda: _screen(pane)[0] == "empty", 3)

    _poll(settled, max(wait, PAUSED_ASK_WAIT + 1))


def codex_home(name):
    try:
        with open(os.path.join(mesh.state_dir(), "launch", name + ".launch.json")) as f:
            override = (json.load(f).get("env") or {}).get("CODEX_HOME")
    except (OSError, ValueError):
        override = None
    return Path(override or os.environ.get("CODEX_HOME") or Path.home() / ".codex").resolve()


def read_goal_row(db, sid, unread=None):
    try:
        with closing(sqlite3.connect(db.resolve().as_uri() + "?mode=ro", uri=True, timeout=0.25)) as conn:
            return conn.execute("select status, objective, goal_id from thread_goals where thread_id=?", (sid,)).fetchone()
    except sqlite3.Error:
        return unread


def goal_row(name, sid, unread=None):
    return read_goal_row(codex_home(name) / "goals_1.sqlite", sid, unread)


def _processes(root):
    rows = subprocess.check_output(["ps", "-axo", "pid=,ppid="], text=True, timeout=3)
    children = {}
    for row in rows.splitlines():
        pid, parent = map(int, row.split())
        children.setdefault(parent, []).append(pid)
    pids = [root]
    for pid in pids:
        pids.extend(children.get(pid, ()))
    return pids


def _open_files(root):
    pids = _processes(root)
    if Path("/proc/self/fd").is_dir():
        for pid in pids:
            try:
                for fd in Path("/proc", str(pid), "fd").iterdir():
                    try:
                        info = fd.parent.parent / "fdinfo" / fd.name
                        flags = next(line.split()[1] for line in info.read_text().splitlines()
                                     if line.startswith("flags:"))
                        if (int(flags, 8) & os.O_ACCMODE) in (os.O_WRONLY, os.O_RDWR):
                            yield os.readlink(fd)
                    except (OSError, StopIteration):
                        continue
            except OSError:
                continue
    else:
        if not shutil.which("lsof"):
            raise RuntimeError("lsof is required to identify the Codex session on this host")
        out = fleet_rows.run(["lsof", "-nP", "-Ffan", "-p", ",".join(map(str, pids))],
                             capture_output=True, timeout=4).stdout
        writable = False
        for line in fleet_rows.split(out):
            if line.startswith(("f", "p")):
                writable = False
            elif line.startswith("a"):
                writable = line[1:] in ("w", "u")
            elif line.startswith("n") and writable:
                yield line[1:]


def _subagent_roots(path):
    """Issue #871: the threads a subagent rollout hangs off (its root, its parent), from its session_meta line.
    Empty for a root thread or a rollout with no readable meta."""
    try:
        with open(path, encoding="utf-8") as f:
            payload = json.loads(f.readline()).get("payload") or {}
        if payload.get("thread_source") != "subagent" and not payload.get("parent_thread_id"):
            return set()
        return {payload.get("session_id"), payload.get("parent_thread_id")} - {None, payload.get("id")}
    except (OSError, ValueError, AttributeError):
        return set()


def pane_session(name, pane):
    """Use the writable rollout in this pane's tree. Readers and other panes cannot establish its session ID.
    A subagent thread's rollout, written by the same Codex process, belongs to its root when that root is open
    here too (issue #871); two unrelated roots still prove nothing."""
    root = mesh._tmux_out("display-message", "-p", "-t", pane, "#{pane_pid}")
    if not root or not root.strip().isdigit():
        return None
    home = codex_home(name) / "sessions"
    found = {}
    for raw in _open_files(int(root)):
        path = Path(raw)
        match = ROLLOUT_ID.fullmatch(path.name)
        if path.is_absolute() and match and home in path.parents:
            found.setdefault(match[1], path)
    owners = {sid for sid, path in found.items() if not _subagent_roots(path) & found.keys()}
    return next(iter(owners)) if len(owners) == 1 else None


def _type_clear(name, pane, sid, wait, confirm, permitted, mid_turn=False):
    try:
        _submit(pane, "/goal clear", wait, permitted, running=mid_turn)
    except RuntimeError as err:  # issue #701: first submit of a named resume, as in set_goal
        if CLEARED_OWN not in str(err):
            raise
        _submit(pane, "/goal clear", wait, permitted, running=mid_turn)
    if not _poll(lambda: goal_row(name, sid) is None, confirm):
        raise RuntimeError("the Codex session did not clear its prior goal")


def clear_goal(name, pane, sid, wait, permitted):
    """True when the session held a goal and it was cleared; False when it held none (issue #1125: a desk's)."""
    if not goal_row(name, sid):
        return False
    if _poll(lambda: pane_session(name, pane), min(wait, 5)) != sid or not permitted():
        raise RuntimeError("the Codex pane does not own the roster session")
    _type_clear(name, pane, sid, wait, wait, permitted, mid_turn=True)
    return True


def set_goal(name, pane, condition, wait, confirm, permitted, expected_sid=None, moving=False,
             before_typing=None):
    # Codex accepts /goal as a slash command in the composer, but treats a startup /goal as ordinary text.
    command = " ".join(condition.strip().splitlines())
    if not command.startswith("/goal "):
        raise RuntimeError("the Codex goal condition must start with /goal")
    objective = command[6:].strip()
    if not permitted():
        raise RuntimeError("the pane no longer belongs to this lane or the lane is parking")
    previous = None
    if expected_sid:
        claimed = _poll(lambda: pane_session(name, pane), min(wait, 5))
        if claimed != expected_sid:
            raise RuntimeError("the Codex pane does not own the roster session")
        previous = goal_row(name, expected_sid)
        if previous and (previous[0] == "active" or moving and previous[0] == "paused"):  # paused: it waited when it was moved away (issue #1172)
            if previous[:2] == ("active", objective):
                return expected_sid
            if not moving:
                raise RuntimeError("the session already has a different active goal")
            _type_clear(name, pane, expected_sid, wait, confirm, permitted)

    # A queued wake can start a turn while the native goal stays blocked. Resume that same objective in place.
    # A start asks for its goal, also one that is paused; a re-arm (before_typing) leaves a paused one to whoever paused it.
    resume_existing = bool(previous and previous[1] == objective and (
        previous[0] == "blocked" or previous[0] == "paused" and not moving and not before_typing))
    if resume_existing:
        command = "/goal resume"

    def same_session():
        return permitted() and (not expected_sid or pane_session(name, pane) == expected_sid)

    hook = {"before_typing": before_typing} if before_typing else {}
    try:
        try:
            _submit(pane, command, wait, same_session, **hook)
        except RuntimeError as err:
            # Issue #701: a resume whose thread already has its name types no /rename, so /goal can be the first
            # submit into Codex's startup composer and meet the dropped Enter #567 found. _submit cleared exactly our
            # own command (CLEARED_OWN), so Codex has not taken it: type it once more.
            if CLEARED_OWN not in str(err):
                raise
            _submit(pane, command, wait, same_session, **hook)
    except RuntimeError as error:
        if expected_sid and permitted() and pane_session(name, pane) != expected_sid:
            raise RuntimeError("the Codex pane switched away from the roster session during re-arm") from error
        raise

    def confirmed():
        if not permitted():
            raise RuntimeError("the pane changed before the Codex goal was confirmed")
        sid = pane_session(name, pane)
        if not sid or (expected_sid and sid != expected_sid):
            return None
        row = goal_row(name, sid)
        if row and (row[0] == "active" or not moving and row[0] == "complete") and row[1] == objective:
            # Resume proves a status transition from blocked. Setting a new goal proves a new row identity.
            if resume_existing or not previous or row[2] != previous[2]:
                return sid
        return None

    sid = _poll(confirmed, confirm)
    if not sid:
        _leave_replace_menu(pane, permitted)
        raise RuntimeError("the intended goal was not recorded in the pane session's database")
    return sid


# Issue #679: lines that show Codex is still starting (MCP servers, a resumed thread loading), not stuck.
_STARTING_RE = re.compile(r"Waiting for startup|Booting MCP|Starting MCP|MCP servers? (?:are )?starting|Loading", re.I)
UI_MAX_DEFAULT = 120


def ui_max():
    """Issue #679: the hard bound in seconds on a Codex start that keeps showing startup progress
    (FLEET_CODEX_UI_MAX, default 120)."""
    return max(0.0, mesh._env_float("FLEET_CODEX_UI_MAX", UI_MAX_DEFAULT))


SCREEN_KEEP = 5
_EMAIL_RE = re.compile(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+")


def save_stuck_screen(name, lines, why):
    """Issue #679: a Codex start that never drew leaves its last screen for diagnosis, scrubbed (the home dir as ~,
    emails and secret-looking lines replaced), in $FLEET_STATE/log/codex-start/<name>.<UTC>.screen.txt; the newest
    SCREEN_KEEP per lane are kept. Returns the path, or None when it could not be written."""
    if not name or not re.fullmatch(r"[A-Za-z0-9._-]+", name):
        return None
    try:
        import fleet_listen
        secret = fleet_listen.is_secret
    except Exception:  # the screen is still worth having; a line that looks like a key is then dropped by length
        secret = lambda text: bool(re.search(r"[A-Za-z0-9_\-]{32,}", text))  # noqa: E731
    home = os.path.expanduser("~")
    out = []
    for line in lines or []:
        if home and home != "/":
            line = line.replace(home, "~")
        line = _EMAIL_RE.sub("<email>", line)
        out.append("(redacted: looked like a secret)" if secret(line) else line)
    while out and not out[-1].strip():
        out.pop()
    folder = Path(mesh.state_dir()) / "log" / "codex-start"
    stamp = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime())
    path = folder / ("%s.%s.screen.txt" % (name, stamp))
    try:
        folder.mkdir(parents=True, exist_ok=True)
        path.write_text("# %s\n# %s\n%s\n" % (stamp, why, "\n".join(out)))
        for old in sorted(folder.glob(name + ".*.screen.txt"))[:-SCREEN_KEEP]:
            old.unlink()
    except OSError:
        return None
    return path


def _reported_ui(pane, owned, wait, hard=None, name=None):
    """Wait up to `wait` seconds for the Codex UI to draw. Issue #679: while the screen still shows startup progress
    ("Waiting for startup", MCP servers booting, loading), keep waiting past `wait` up to `hard` seconds
    (default ui_max()); a screen with no progress fails at `wait` as before. wait 0 is a single look."""
    progress = [False]
    last = [[]]

    def drawn():
        if not owned():
            raise RuntimeError("Codex UI did not start in a live pane")
        state, lines, _, y = _screen(pane)
        last[0] = lines
        progress[0] = any(_STARTING_RE.search(line) for line in lines)
        if state == "update menu":
            _check_blocked(pane, state, owned)
            return None
        _raise_if_blocked(state)
        if state == "empty":
            return "empty"
        if any("Waiting for startup" in line for line in lines):
            return None
        if 0 <= y < len(lines) and lines[y].startswith("› "):
            return "busy"
        if any(line.startswith("  >_ OpenAI Codex") or "? for shortcuts" in line for line in lines):
            return "busy"
        return None

    hard = max(wait, ui_max() if hard is None else hard) if wait > 0 else 0
    start = time.monotonic()
    while True:
        state = drawn()
        if state:
            return state
        spent = time.monotonic() - start
        if spent >= hard or (spent >= wait and not progress[0]):
            break
        time.sleep(0.15)
    if progress[0] and hard > wait:
        why = ("Codex UI did not draw before the startup deadline: still starting after the %ds hard bound "
               "(FLEET_CODEX_UI_MAX)" % hard)
    else:
        why = "Codex UI did not draw before the startup deadline"
    saved = save_stuck_screen(name, last[0], why) if wait > 0 else None
    raise RuntimeError(why + ("; last screen in %s" % saved if saved else ""))


def _db_names(name, sid):
    """(name, title) of thread `sid` in Codex's state db, or None when it has no row or can't be read. Read only."""
    db = codex_home(name) / "state_5.sqlite"
    if not db.exists():
        return None
    try:
        with closing(sqlite3.connect(db.resolve().as_uri() + "?mode=ro", uri=True, timeout=0.25)) as conn:
            row = conn.execute("select name, title from threads where id=?", (sid,)).fetchone()
    except sqlite3.Error:
        return None
    return tuple(str(v or "").strip() for v in row) if row else None


def indexed_name(name, sid):
    """Newest non-empty name for thread `sid` in $CODEX_HOME/session_index.jsonl, or None. Read only."""
    try:
        lines = (codex_home(name) / "session_index.jsonl").read_text(errors="replace").splitlines()
    except OSError:
        return None
    for line in reversed(lines):
        try:
            entry = json.loads(line)
        except ValueError:
            continue
        if isinstance(entry, dict) and entry.get("id") == sid:
            got = str(entry.get("thread_name") or "").strip()
            if got:
                return got
    return None


def already_named(name, sid):
    """Issue #701: True when Codex already has thread `sid` named `name`, so a resume by id needs no /rename. Codex
    keeps names per thread id, not per process. /rename (trimmed, codex-rs/tui/src/chatwidget.rs normalize_thread_name)
    writes the state db's threads row (`name`, or `title` for a legacy thread) and appends {id, thread_name,
    updated_at} to session_index.jsonl (codex-rs/thread-store/src/local/update_thread_metadata.rs, rollout/src/
    session_index.rs append_thread_name). A resume reads the db row first and the index only when the row has no name (thread-store
    read_thread.rs thread_name_from_metadata, read_thread_from_rollout_path), so this checks in that order. Any doubt
    is False: the kit types /rename as before."""
    want = name.strip()
    if not sid or not want:
        return False
    row = _db_names(name, sid)
    if row and any(row):
        return want in row
    return indexed_name(name, sid) == want


def _rename(pane, name, wait, retry_wait, owned, sid=None):
    """Type /rename NAME, unless thread `sid` already has that name (issue #701: a resume by id keeps its name, so it
    types nothing into a box the person may be using). Issue #567: when Codex leaves it unsent, _submit clears it (it
    is exactly ours) and it is typed once more, waiting up to retry_wait for the box (by then Codex's startup composer
    has handed over). A second miss is cleared the same way and raises."""
    if already_named(name, sid):
        _note("%s: session %s already named %s; no /rename typed" % (pane, sid, name))
        return False
    try:
        _submit(pane, "/rename " + name, wait, owned)
    except RuntimeError as err:
        if CLEARED_OWN not in str(err):
            raise
        _submit(pane, "/rename " + name, retry_wait, owned)
    return True


def _check_named(pane, name, sid, wait):
    """After a /rename the box took, check Codex recorded the name for `sid` (already_named). Log only: the name is
    cosmetic, and stdout and stderr are the launcher's answer."""
    if sid and not _poll(lambda: already_named(name, sid), wait):
        _note("%s: Codex took /rename %s but session %s does not have that name" % (pane, name, sid))


def main(argv):
    if argv[0] == "check-db":
        row = read_goal_row(Path(argv[1]), argv[2])
        return 0 if row and row[0] in ("active", "complete") else 1
    if argv[0] == "launch-args":
        cwd = argv[1] if len(argv) > 1 else ""
        home_dir = argv[2] if len(argv) > 2 else ""
        for item in launch_args(cwd, home_dir):
            sys.stdout.write(item + "\0")
        return 0
    if argv[0] == "is-archived":
        home_dir = argv[1] if len(argv) > 1 else ""
        sid = argv[2] if len(argv) > 2 else ""
        return 0 if is_archived(home_dir, sid) else 1

    action, name, pane, wait, *extra = argv
    global _skip_on_start
    _skip_on_start = True
    stage = os.environ.get("FLEET_MOVE_STAGE")

    def owned():
        rows = json.loads(Path(stage).read_text()) if stage else mesh.load_roster()
        entry = rows.get(name) or {}
        po = mesh.pane_owner()
        return entry.get("pane") == pane and po.entry_state(name, entry, no_dead=True) == po.OWN

    try:
        if action == "session":
            # issue #701: a resume passes the session id it asked for; a resume whose thread already has the name
            # types nothing
            resumed = extra[0] if extra and extra[0] else None
            typed = False
            if _reported_ui(pane, owned, float(wait), name=name) == "empty":
                try:
                    typed = _rename(pane, name, 0, float(wait), owned, sid=resumed)
                except RuntimeError as err:
                    if str(err).startswith(("Codex requires sign-in:", "Codex shows its ")):
                        raise
                    _reported_ui(pane, owned, 0)

            def find_sid():
                if not owned():
                    return None
                _check_blocked(pane, _screen(pane)[0], owned)
                return pane_session(name, pane)

            sid = _poll(find_sid, float(wait))
            if not owned():
                raise RuntimeError("Codex UI exited before session discovery finished")
            _check_blocked(pane, _screen(pane)[0], owned)
            if sid:
                if typed:
                    _check_named(pane, name, sid, 2)
                print(sid)
        elif action == "clear":
            if clear_goal(name, pane, extra[0], float(wait), owned):
                print("cleared")
        else:
            condition_file, confirm, *saved = extra
            expected = saved[0] if saved and saved[0] else None
            if expected:
                _leave_paused_menu(name, pane, expected, float(wait), owned)
            if _rename(pane, name, float(wait), float(wait), owned, sid=expected) and expected:
                _check_named(pane, name, expected, 2)
            print(set_goal(name, pane, Path(condition_file).read_text(), float(wait), float(confirm), owned,
                           expected_sid=expected, moving=bool(stage)))
    except (OSError, RuntimeError, subprocess.SubprocessError) as e:
        print(str(e), file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))

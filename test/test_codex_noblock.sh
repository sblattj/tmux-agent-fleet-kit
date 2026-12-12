#!/usr/bin/env bash
# Non-blocking Codex launches and AUTH routing for sign-in-only states.
# Verifies:
#   1. launch-args dot-safe TOML inline tables (projects, notice, model_migrations from models_cache.json,
#      hook trust bypass, update checks off, resume_cwd="current", request_user_input disabled, MCP elicitation off).
#   2. roles/*.codex.toml and fleet_acp_codex.py carry the non-blocking settings with no mode-fighting keys.
#   3. _screen and _reported_ui classify all sign-in screens and blocking modals without false positives on prose,
#      and wait past frame-1 "Waiting for startup" splash screens.
#   4. Stalled non-auth modals in goal, prompt and resume close the pane cleanly with zero keys sent and no AUTH ask;
#      sign-in-only screens close the pane with zero keys sent and route an ask (A<n>) to AUTH (except role auth).
#   5. Archived sessions are detected and unarchived automatically before resume. A resumed lane whose history quotes
#      sign-in rows stays live even when its first frame lands between a cursor read and a screen read (issue #637).
#   6. When a real codex binary is installed, validates launch-args under --strict-config and confirms
#      request_user_input / request_user_input_async are omitted from debug prompt-input (zero network/token spend).
set -eu
HERE=$(cd "$(dirname "$0")" && pwd -P)
ROOT=$(cd "$HERE/.." && pwd -P)
. "$HERE/scrub_secret_env.sh"
unset TMUX TMUX_PANE
for v in $(env | sed -n 's/^\(FLEET_[A-Za-z0-9_]*\)=.*/\1/p'); do unset "$v"; done
. "$HERE/no_host_roles.sh"

T=$(mktemp -d "${TMPDIR:-/tmp}/codex-noblock.XXXXXX")
. "$(dirname "$0")/reap_run_procs.sh"
export FLEET_TMUX_SOCKET=codex-noblock-$$ FLEET_TMUX_SESSION=cxnb
cleanup() {
  local rc=$?
  kill_own_tmux "$FLEET_TMUX_SOCKET" || rc=1
  reap_run_procs "$T"
  rm -rf "${T:?}"
  exit "$rc"
}
trap cleanup EXIT

export FLEET_STATE=$T/state FLEET_CONFIG_DIR=$T/config CODEX_HOME=$T/codex
export FLEET_NO_DESKS=1 FLEET_PROOF_TIMEOUT=5 FLEET_WAKE_QUIET=0 FLEET_STOP_WAIT=0 FLEET_ACP_STOP_WAIT=1
export FLEET_GOAL_REARM_NOW_WAIT=4 FLEET_GOAL_REARM_CONFIRM=4 FLEET_GOAL_REARM_LAND=2 FLEET_GOAL_REARM_WAIT=4
export FLEET_ROLES_FILE=$T/roles.toml
FLEET=$ROOT/bin/fleet
FLEET_GOAL=$ROOT/bin/fleet-goal
mkdir -p "$CODEX_HOME" "$FLEET_STATE" "$FLEET_CONFIG_DIR" "$T/.wt/my.repo/sub.dir"
git -C "$T/.wt/my.repo" init -q

fails=0
verdict() {
  local label=$1
  shift
  if "$@"; then printf 'PASS %s\n' "$label"
  else printf 'FAIL %s\n' "$label"; fails=$((fails + 1)); fi
}

profile_python=
while IFS= read -r candidate; do
  if [ -x "$candidate" ] && "$candidate" -c 'import tomllib' >/dev/null 2>&1; then
    profile_python=$candidate
    break
  fi
done < <(type -aP python3; printf '%s\n' /opt/homebrew/bin/python3 /usr/local/bin/python3)

# ---- (1) launch-args, models_cache.json, and dot-safe TOML inline tables
cat > "$CODEX_HOME/models_cache.json" <<'EOF'
{"models":[{"slug":"gpt-5.6-sol","upgrade":{"model":"gpt-6.2-sol"}},{"slug":"gpt-6.2-sol","upgrade":null}]}
EOF

verdict 'launch-args emits dot-safe TOML inline tables for nested git paths and dynamic model migrations' \
  env PYTHONPATH="$ROOT/lib" "${profile_python:-python3}" - "$T/.wt/my.repo/sub.dir" "$CODEX_HOME" <<'PY'
import os, pathlib, sys
import fleet_codex_goal as goal

cwd, chome = sys.argv[1], sys.argv[2]
args = goal.launch_args(cwd, chome)
assert "--dangerously-bypass-hook-trust" in args
pairs = [args[i + 1] for i in range(len(args) - 1) if args[i] == "-c"]
assert "check_for_update_on_startup=false" in pairs
assert 'tui.resume_cwd="current"' in pairs
assert "tools.experimental_request_user_input={enabled=false}" in pairs
assert 'apps._default.default_tools_approval_mode="auto"' in pairs
for feat in goal.NONBLOCK_FEATURES:
    assert f"features.{feat}=false" in pairs, feat
# Every -c override with dotted map keys must keep dots on the RHS of '=' so Codex's dotted key splitter cannot split paths.
for item in pairs:
    lhs, rhs = item.split("=", 1)
    assert '"' not in lhs, f"quoted key on LHS of -c would split on dots: {item}"
try:
    import tomllib
except ImportError:
    tomllib = None
if tomllib:
    proj_arg = next(p for p in pairs if p.startswith("projects="))
    notice_arg = next(p for p in pairs if p.startswith("notice="))
    p_doc = tomllib.loads(proj_arg)
    n_doc = tomllib.loads(notice_arg)
    sub_real = str(pathlib.Path(cwd).resolve())
    root_real = str(pathlib.Path(cwd).resolve().parent)
    assert p_doc["projects"][sub_real]["trust_level"] == "trusted"
    assert p_doc["projects"][root_real]["trust_level"] == "trusted"
    ext = n_doc["notice"]["external_config_migration_prompts"]
    assert ext["home"] is True
    assert ext["projects"][sub_real] is True
    assert ext["projects"][root_real] is True
    mig = n_doc["notice"]["model_migrations"]
    assert mig["gpt-5.4"] == "gpt-6-sol"
    assert mig["gpt-5.6-sol"] == "gpt-6.2-sol"
    assert n_doc["notice"]["hide_gpt-5.1-codex-max_migration_prompt"] is True
PY

# ---- (2) roles/*.codex.toml and fleet_acp_codex.py non-blocking settings
if [ -n "$profile_python" ]; then
  verdict 'every roles/*.codex.toml parses and carries non-blocking settings without mode-fighting keys' \
    env PYTHONPATH="$ROOT/lib" "$profile_python" - "$ROOT/roles" <<'PY'
import glob, os, sys, tomllib
import fleet_acp_codex as acp
import fleet_codex_goal as goal

for path in sorted(glob.glob(os.path.join(sys.argv[1], "*.codex.toml"))):
    with open(path, "rb") as f:
        d = tomllib.load(f)
    for bad in acp.FIGHTS_MODE:
        assert bad not in d, (path, bad)
    assert d.get("check_for_update_on_startup") is False, path
    assert d.get("tui", {}).get("resume_cwd") == "current", path
    assert d.get("tools", {}).get("experimental_request_user_input", {}).get("enabled") is False, path
    assert d.get("apps", {}).get("_default", {}).get("default_tools_approval_mode") == "auto", path
    feats = d.get("features", {})
    for feat in goal.NONBLOCK_FEATURES:
        assert feats.get(feat) is False, (path, feat)
    notice = d.get("notice", {})
    assert notice.get("external_config_migration_prompts", {}).get("home") is True, path
    assert notice.get("model_migrations", {}).get("gpt-5.4") == "gpt-6-sol", path
PY

  # Even an older installed fleet-worker.config.toml gets non-blocking keys + project trust injected on ACP.
  cat > "$CODEX_HOME/fleet-worker.config.toml" <<'EOF'
developer_instructions = "LEGACY INSTALLED WORKER"
[mcp_servers.fleet]
enabled_tools = ["peer_list"]
EOF
  verdict 'fleet_acp_codex injects project trust and non-blocking defaults onto legacy installed profile' \
    "$profile_python" - "$ROOT/lib/fleet_acp_codex.py" "$T/.wt/my.repo/sub.dir" "$CODEX_HOME" "$ROOT/lib/fleet_mesh.py" <<'PY'
import json, pathlib, subprocess, sys
cc, cwd, chome, mesh = sys.argv[1:]
raw = subprocess.check_output([
    sys.executable, cc, "config", "--role", "worker", "--name", "w1",
    "--state", "/st", "--mesh", mesh, "--cwd", cwd, "--codex-home", chome,
], text=True)
d = json.loads(raw)
sub_real = str(pathlib.Path(cwd).resolve())
root_real = str(pathlib.Path(cwd).resolve().parent)
assert d["developer_instructions"] == "LEGACY INSTALLED WORKER"
assert d["check_for_update_on_startup"] is False
assert d["tools"]["experimental_request_user_input"]["enabled"] is False
assert d["projects"][sub_real]["trust_level"] == "trusted"
assert d["projects"][root_real]["trust_level"] == "trusted"
assert d["notice"]["model_migrations"]["gpt-5.6-sol"] == "gpt-6.2-sol"
PY
  rm -f "$CODEX_HOME/fleet-worker.config.toml"
fi

# ---- (3) Screen classifier: all sign-in screens, all modals, startup splash, and zero prose false positives
verdict 'screen classifier separates sign-in prompts, blocking modals, startup splash and quoted prose' \
  env PYTHONPATH="$ROOT/lib" python3 - <<'PY'
from unittest.mock import patch
import fleet_codex_goal as goal

placeholder = "› \x1b[2mAsk Codex to do anything\x1b[0m"
footer = "\n\n  GPT-6.2-Sol default · /tmp/work\n  ? for shortcuts"

blocked_cases = [
    ("login menu", "Welcome to Codex\n> 1. Sign in with ChatGPT\n  2. Sign in with Device Code",
     "Codex requires sign-in: Codex login prompt"),
    ("api key disabled", "Welcome to Codex\n  API key login is disabled by this workspace. Sign in with ChatGPT to continue.",
     "Codex requires sign-in: Codex login prompt"),
    ("device code url", "Welcome to Codex\n  Follow these steps to sign in with ChatGPT using device code authorization:",
     "Codex requires sign-in: Codex browser or device-code sign-in prompt"),
    ("browser finish", "  Finish signing in via your browser",
     "Codex requires sign-in: Codex browser or device-code sign-in prompt"),
    ("provider oauth", "  Authorize the model provider by opening this URL:",
     "Codex requires sign-in: Codex browser or device-code sign-in prompt"),
    ("mcp oauth", "  Enterprise MCP authorization is managed by Codex account sign-in. Open Codex to sign in.",
     "Codex requires sign-in: Codex MCP OAuth sign-in required"),
    ("paste api key", "  Paste or type your API key below.",
     "Codex requires sign-in: Codex API key prompt"),
    ("account mismatch", "Error: This thread was created with a different ChatGPT account or workspace. Sign in with the original account to resume it.",
     "Codex requires sign-in: Codex session belongs to a different ChatGPT account or workspace"),
    ("update modal", ">_ OpenAI Codex\n  › 1. Update now (runs brew upgrade)\n    2. Skip",
     "Codex shows its update menu"),
    ("workspace trust", "Folder access\n  Trust this folder?\n  › 1. Trust and continue",
     "Codex shows its workspace trust"),
    ("hook review", "  Hooks need review\n  › 1. Review hooks\n    2. Trust all and continue",
     "Codex shows its hook trust review"),
    ("model migration", "  GPT-5.4 is no longer available\n  › 1. Switch to GPT-6 Sol to continue",
     "Codex shows its model migration prompt"),
    ("external config", "  Import existing Claude config\n  Select config items to import",
     "Codex shows its external config import prompt"),
    ("archived prompt", "  This conversation is archived\n  › 1. Unarchive and resume",
     "Codex shows its archived session prompt"),
    ("cwd prompt", "  Choose working directory\n  › 1. Always use current directory",
     "Codex shows its working directory prompt"),
    ("question overlay", "  Question 1/1 (1 unanswered)\n  › 1. Option A",
     "Codex shows its interactive question prompt"),
    ("elicitation overlay", "  Field 1/2 (2 required unanswered)",
     "Codex shows its interactive question prompt"),
    ("approval overlay", "  Allow command?\n  › 1. Yes, proceed\n    2. No",
     "Codex shows its approval prompt"),
]

for label, scr, want_err in blocked_cases:
    with patch.object(goal.mesh, "_read_screen", return_value=(scr, 2, 1, False)):
        try:
            goal._reported_ui("%t", lambda: True, 0)
        except RuntimeError as exc:
            assert want_err in str(exc), f"{label}: got {exc!r}, wanted {want_err!r}"
        else:
            raise AssertionError(f"{label}: did not raise")

# Frame-1 startup splash waits instead of reporting busy prematurely.
splash = "  >_ OpenAI Codex (v0.169.0)\n\n  Waiting for startup"
with patch.object(goal.mesh, "_read_screen", return_value=(splash, 0, 0, False)):
    try:
        goal._reported_ui("%t", lambda: True, 0)
    except RuntimeError as exc:
        assert "did not draw before the startup deadline" in str(exc), exc
    else:
        raise AssertionError("startup splash should not report ready/busy")

# Control: conversation prose quoting prompt phrases above the idle composer must NOT false-positive.
prose = (
    "• Audited prompts: \"Sign in with ChatGPT\", \"Trust this folder?\", \"Hooks need review\",\n"
    "  \"Update now\", \"This conversation is archived\", and \"Paste or type your API key\".\n"
    + placeholder + footer
)
with patch.object(goal.mesh, "_read_screen", return_value=(prose, 2, 2, False)):
    assert goal._screen("%t")[0] == "empty"
    assert goal._reported_ui("%t", lambda: True, 0) == "empty"

# Whole-line history rows above the composer (idle, occupied draft, wrapped draft, or running turn)
# must NOT be misclassified as active sign-in or modal prompts when the cursor sits in the input box.
history_rows = "\n".join([
    "  >_ OpenAI Codex",
    "  1. Sign in with ChatGPT",
    "  2. Sign in with Device Code",
    "  API key login is disabled by this workspace. Sign in with ChatGPT to continue.",
    "  Finish signing in via your browser",
    "  Paste or type your API key below.",
    "  MCP server 'github' requires login.",
    "  This thread was created with a different ChatGPT account or workspace.",
    "  Sign in with the original account to resume it.",
    "  1. Update now",
    "  Trust this folder?",
    "  1. Trust and continue",
    "  Hooks need review",
    "  GPT-5.4 is no longer available",
    "  Import existing Claude config",
    "  This conversation is archived",
    "  1. Always use current directory",
    "  Question 1/1 (1 unanswered)",
    "  Yes, proceed",
])
hist_count = history_rows.count("\n") + 1

idle_with_history = history_rows + "\n" + placeholder + footer
with patch.object(goal.mesh, "_read_screen", return_value=(idle_with_history, 2, hist_count, False)):
    assert goal._screen("%t")[0] == "empty", goal._screen("%t")[0]
    assert goal._reported_ui("%t", lambda: True, 0) == "empty"

draft_with_history = history_rows + "\n› /rename my-lane" + footer
with patch.object(goal.mesh, "_read_screen", return_value=(draft_with_history, 17, hist_count, False)):
    assert goal._screen("%t")[0] == "other", goal._screen("%t")[0]
    assert goal._draft("%t") == (goal.mesh._squash("/rename my-lane"), False)

wrapped_with_history = history_rows + "\n› /goal Work the goal\n  across two rows" + footer
with patch.object(goal.mesh, "_read_screen", return_value=(wrapped_with_history, 17, hist_count + 1, False)):
    assert goal._screen("%t")[0] == "other", goal._screen("%t")[0]
    assert goal._draft("%t") == (goal.mesh._squash("/goal Work the goal across two rows"), False)

busy_with_history = history_rows + "\n  Working (esc to interrupt)\n" + placeholder + footer
with patch.object(goal.mesh, "_read_screen", return_value=(busy_with_history, 2, hist_count + 1, False)):
    assert goal._screen("%t")[0] == "other", goal._screen("%t")[0]
    assert goal._reported_ui("%t", lambda: True, 0) == "busy"

# Negative control: if a modal option starting with › is itself at the cursor row, it still blocks.
for modal_scr, want_prefix in [
    ("Welcome to Codex\n› 1. Sign in with ChatGPT", "signin:"),
    ("Allow command?\n› 1. Yes, proceed", "approval prompt"),
    (">_ OpenAI Codex\n› Update now", "update menu"),
]:
    with patch.object(goal.mesh, "_read_screen", return_value=(modal_scr, 2, 1, False)):
        got_state = goal._screen("%t")[0]
        assert got_state.startswith(want_prefix), (modal_scr, got_state)
PY

# ---- (4) End-to-end stub launches: AUTH routing, pane closure, zero keys, archived resume, ACP auth
STUB="$T/codex-noblock-stub"
cat > "$STUB" <<'PY'
#!/usr/bin/env python3
import codecs, json, os, pathlib, re, sqlite3, sys, time, tty, uuid

state = pathlib.Path(os.environ["FLEET_STATE"])
home = pathlib.Path(os.environ["CODEX_HOME"])
argv = sys.argv[1:]
if argv[:1] == ["queue"]:
    sys.exit(0)
if "unarchive" in argv:
    idx = argv.index("unarchive")
    target = argv[idx + 1]
    (state / "unarchived.log").open("a").write(target + "\n")
    for db in home.glob("state_*.sqlite"):
        with sqlite3.connect(db) as conn:
            conn.execute("update threads set archived=0 where id=?", (target,))
    arch = home / "archived_sessions" / f"rollout-2026-12-09T00-00-00-{target}.jsonl"
    if arch.exists():
        (home / "sessions").mkdir(parents=True, exist_ok=True)
        arch.rename(home / "sessions" / arch.name)
    sys.exit(0)

name = os.environ["FLEET_NAME"]
(state / f"{name}.argv.json").write_text(json.dumps(argv))
is_resume = len(argv) >= 2 and argv[-2] == "resume"
sid = argv[-1] if is_resume else str(uuid.uuid4())
(state / f"{name}.sid").write_text(sid)

mode = os.environ.get("STUB_CX_SCREEN", "ok")
if os.environ.get("STUB_CX_SPLASH") == "1":
    print("\x1b[2J\x1b[H  >_ OpenAI Codex (v0.169.0)\r\n\r\n  Waiting for startup", end="", flush=True)
    time.sleep(0.35)

# Archived check: if still archived in DB or archived_sessions, draw Codex's archived modal!
still_archived = False
for db in home.glob("state_*.sqlite"):
    with sqlite3.connect(db) as conn:
        row = conn.execute("select archived from threads where id=?", (sid,)).fetchone()
        if row and row[0]:
            still_archived = True
if (home / "archived_sessions" / f"rollout-2026-12-09T00-00-00-{sid}.jsonl").exists():
    still_archived = True
if still_archived:
    mode = "archived"

rollout = None
if mode == "ok":
    p = home / "sessions" / f"rollout-2026-12-09T00-00-00-{sid}.jsonl"
    p.parent.mkdir(parents=True, exist_ok=True)
    rollout = p.open("a")
    rollout.write(json.dumps({"type": "session_meta", "payload": {"id": sid, "cwd": os.getcwd()}}) + "\n")
    rollout.flush()

tty.setraw(sys.stdin.fileno())
screens = {
    "login": "\x1b[2J\x1b[HWelcome to Codex\r\n> 1. Sign in with ChatGPT\r\n  2. Sign in with Device Code\x1b[2;3H",
    "mismatch": "\x1b[2J\x1b[HError: This thread was created with a different ChatGPT account or workspace. Sign in with the original account to resume it.\r\n",
    "hooks": "\x1b[2J\x1b[H  Hooks need review\r\n  › 1. Review hooks\r\n    2. Trust all and continue\x1b[2;5H",
    "modmig": "\x1b[2J\x1b[H  GPT-5.4 is no longer available\r\n  › 1. Switch to GPT-6 Sol to continue\x1b[2;5H",
    "archived": "\x1b[2J\x1b[H  This conversation is archived\r\n  › 1. Unarchive and resume\x1b[2;5H",
}

draft = ""
def draw():
    if mode in screens:
        print(screens[mode], end="", flush=True)
        return
    header = ["  >_ OpenAI Codex"]
    if os.environ.get("STUB_CX_HISTORY") == "1":
        header.extend(["  1. Sign in with ChatGPT", "  Yes, proceed"])
    size = os.get_terminal_size()
    width = max(20, size.columns - 3)
    if draft:
        chunks = [draft[i:i + width] for i in range(0, len(draft), width)]
        max_rows = max(2, size.lines - len(header) - 1)
        if len(chunks) > max_rows:
            clipped = chunks[-max_rows:]
            comp = ["› " + clipped[0] + "↑", *["  " + c for c in clipped[1:]]]
        else:
            comp = ["› " + chunks[0], *["  " + c for c in chunks[1:]]]
        cur_x = len(chunks[-1]) + 3
    else:
        comp = ["› \x1b[2mAsk Codex to do anything\x1b[0m"]
        cur_x = 3
    cur_y = len(header) + len(comp)
    visible = [*header, *comp, "  ? for shortcuts"]
    print("\x1b[2J\x1b[H" + "\r\n".join(visible) + f"\x1b[{cur_y};{cur_x}H", end="", flush=True)

# 4i (issue #637): hold the first frame until the tmux stall shim has answered a cursor read of this blank pane.
gate = os.environ.get("STUB_CX_DRAW_GATE")
if gate:
    until = time.monotonic() + 10
    while not os.path.exists(gate) and time.monotonic() < until:
        time.sleep(0.02)
draw()
dec = codecs.getincrementaldecoder("utf-8")()
while True:
    raw = os.read(sys.stdin.fileno(), 4096)
    if not raw:
        break
    data = dec.decode(raw)
    with (state / f"{name}.keys").open("a") as kf:
        kf.write(data)
    if mode in screens:
        continue
    for part in re.split(r"(\r|\x15)", data):
        if part == "\x15":
            draft = ""
        elif part != "\r":
            draft += part
        else:
            if draft.startswith("/goal "):
                with sqlite3.connect(home / "goals_1.sqlite") as db:
                    db.execute("create table if not exists thread_goals (thread_id text primary key, status text, objective text, goal_id text)")
                    if draft == "/goal resume":
                        db.execute("update thread_goals set status='active' where thread_id=? and status='blocked'", (sid,))
                    else:
                        db.execute("insert or replace into thread_goals values (?, 'active', ?, ?)", (sid, draft[6:], str(uuid.uuid4())))
            draft = ""
    draw()
PY
chmod +x "$STUB"
export FLEET_CODEX_BIN="$STUB"

goal="$T/nb.goal.json"
"$FLEET_GOAL" new "$goal" --goal 'Codex non-blocking test' --report-to ROUTE >/dev/null
"$FLEET_GOAL" condition "$goal" > "$T/cond.txt"

no_live_pane() {
  local pane listing
  pane=$(jq -r --arg lane "$1" '.[$lane].pane // empty' "$FLEET_STATE/roster.json")
  [ -n "$pane" ] || return 1
  listing=$(tmux -L "$FLEET_TMUX_SOCKET" list-panes -a -F '#{pane_id}' 2>/dev/null || true)
  ! grep -qxF -- "$pane" <<< "$listing"
}

# 4a: Sign-in prompt in goal mode -> routes A1 to AUTH, sends 0 keys, closes pane
rc=0
out=$("$FLEET" launch --cli codex --env STUB_CX_SCREEN=login --env STUB_CX_SPLASH=1 --dir "$T/.wt/my.repo/sub.dir" NBGOALAUTH goal "$T/cond.txt" 2>&1) || rc=$?
verdict 'sign-in prompt in goal mode fails fast with A1 routed to AUTH' \
  bash -c '[ "$1" -ne 0 ] && grep -q "^FAIL codex goal for NBGOALAUTH failed: Codex requires sign-in: .*; routed to AUTH (A1); pane .* was closed$" <<< "$2"' _ "$rc" "$out"
verdict 'sign-in prompt in goal mode receives zero typed keys' test ! -s "$FLEET_STATE/NBGOALAUTH.keys"
verdict 'sign-in prompt in goal mode leaves no live pane' no_live_pane NBGOALAUTH

# 4b: Sign-in prompt in prompt mode (after frame-1 splash) -> routes A2 to AUTH, sends 0 keys, closes pane
rc=0
out=$("$FLEET" launch --cli codex --env STUB_CX_SCREEN=login --env STUB_CX_SPLASH=1 --dir "$T/.wt/my.repo/sub.dir" NBPROMPTAUTH prompt "Say hi" 2>&1) || rc=$?
verdict 'sign-in prompt in prompt mode fails fast with A2 routed to AUTH and closes pane' \
  bash -c '[ "$1" -ne 0 ] && grep -q "^FAIL codex prompt for NBPROMPTAUTH failed: Codex requires sign-in: .*; routed to AUTH (A2); pane .* was closed$" <<< "$2"' _ "$rc" "$out"
verdict 'sign-in prompt in prompt mode receives zero typed keys' test ! -s "$FLEET_STATE/NBPROMPTAUTH.keys"
verdict 'sign-in prompt in prompt mode leaves no live pane' no_live_pane NBPROMPTAUTH

# 4c: Account mismatch on resume -> routes A3 to AUTH, sends 0 keys, closes pane
rc=0
out=$("$FLEET" launch --cli codex --env STUB_CX_SCREEN=mismatch --dir "$T/.wt/my.repo/sub.dir" NBRESAUTH resume 00000000-0000-4000-8000-000000000111 2>&1) || rc=$?
verdict 'account mismatch on resume routes A3 to AUTH and closes pane' \
  bash -c '[ "$1" -ne 0 ] && grep -q "different ChatGPT account or workspace; routed to AUTH (A3); pane .* was closed$" <<< "$2"' _ "$rc" "$out"
verdict 'account mismatch receives zero typed keys' test ! -s "$FLEET_STATE/NBRESAUTH.keys"
verdict 'account mismatch leaves no live pane' no_live_pane NBRESAUTH

# 4d: AUTH role itself hitting sign-in does NOT file a self-ask
rc=0
out=$("$FLEET" launch --cli codex --role auth --env STUB_CX_SCREEN=login --dir "$T/.wt/my.repo/sub.dir" AUTH desk "You are AUTH" 2>&1) || rc=$?
verdict 'AUTH desk sign-in failure does not ask itself' \
  bash -c '[ "$1" -ne 0 ] && grep -q "AUTH does not ask itself" <<< "$2"' _ "$rc" "$out"
verdict 'exactly 3 open asks recorded in fleet auth status (none from AUTH)' \
  bash -c '[ "$("$1" auth status --json | jq ".openAsks | length")" = 3 ]' _ "$FLEET"
verdict 'AUTH inbox holds AUTH-ASK A1, A2, and A3' \
  bash -c 'grep -q "AUTH-ASK A1 from NBGOALAUTH:" "$1" && grep -q "AUTH-ASK A2 from NBPROMPTAUTH:" "$1" && grep -q "AUTH-ASK A3 from NBRESAUTH:" "$1"' _ "$FLEET_STATE/inbox/AUTH.jsonl"

# 4e: Non-auth modal after frame-1 splash in prompt mode fails fast, closes pane, sends 0 keys, and files NO AUTH ask
rc=0
out=$("$FLEET" launch --cli codex --env STUB_CX_SCREEN=hooks --env STUB_CX_SPLASH=1 --dir "$T/.wt/my.repo/sub.dir" NBHOOKS prompt "Say hi" 2>&1) || rc=$?
verdict 'post-splash hook review modal in prompt mode fails and closes pane' \
  bash -c '[ "$1" -ne 0 ] && grep -q "^FAIL codex prompt for NBHOOKS failed: Codex shows its hook trust review; pane .* was closed$" <<< "$2"' _ "$rc" "$out"
verdict 'hook review modal receives zero typed keys' test ! -s "$FLEET_STATE/NBHOOKS.keys"
verdict 'hook review modal leaves no live pane' no_live_pane NBHOOKS
verdict 'non-auth modal files no AUTH ask (openAsks stays 3)' \
  bash -c '[ "$("$1" auth status --json | jq ".openAsks | length")" = 3 ]' _ "$FLEET"

# 4f: Archived session auto-unarchive before resume (both state_5.sqlite and archived_sessions/)
SID_DB="00000000-0000-4000-8000-000000000222"
SID_FS="00000000-0000-4000-8000-000000000333"
SID_LIVE="00000000-0000-4000-8000-000000000444"
python3 - "$CODEX_HOME/state_5.sqlite" "$SID_DB" "$SID_LIVE" <<'PY'
import sqlite3, sys
with sqlite3.connect(sys.argv[1]) as db:
    db.execute("create table threads (id text primary key, archived integer)")
    db.execute("insert into threads values (?, 1)", (sys.argv[2],))
    db.execute("insert into threads values (?, 0)", (sys.argv[3],))
PY
mkdir -p "$CODEX_HOME/archived_sessions"
printf '{"type":"session_meta","payload":{"id":"%s"}}\n' "$SID_FS" > "$CODEX_HOME/archived_sessions/rollout-2026-12-09T00-00-00-$SID_FS.jsonl"

out=$("$FLEET" launch --cli codex --dir "$T/.wt/my.repo/sub.dir" NBARCHDB resume "$SID_DB" 2>&1) || true
verdict 'sqlite-archived session is unarchived and resumed cleanly' \
  grep -q "^OK NBARCHDB .*session=$SID_DB " <<< "$out"
verdict 'codex unarchive ran for sqlite-archived session' grep -qxF "$SID_DB" "$FLEET_STATE/unarchived.log"
"$FLEET" stop NBARCHDB >/dev/null 2>&1 || true

out=$("$FLEET" launch --cli codex --dir "$T/.wt/my.repo/sub.dir" NBARCHFS resume "$SID_FS" 2>&1) || true
verdict 'archived_sessions rollout is unarchived and resumed cleanly' \
  grep -q "^OK NBARCHFS .*session=$SID_FS " <<< "$out"
verdict 'codex unarchive ran for archived_sessions rollout' grep -qxF "$SID_FS" "$FLEET_STATE/unarchived.log"
"$FLEET" stop NBARCHFS >/dev/null 2>&1 || true

rm -f "$FLEET_STATE/unarchived.log"
out=$("$FLEET" launch --cli codex --dir "$T/.wt/my.repo/sub.dir" NBLIVERES resume "$SID_LIVE" 2>&1) || true
verdict 'non-archived session resumes without calling codex unarchive' \
  bash -c 'grep -q "^OK NBLIVERES .*session=$2 " <<< "$1" && [ ! -e "$3" ]' _ "$out" "$SID_LIVE" "$FLEET_STATE/unarchived.log"
"$FLEET" stop NBLIVERES >/dev/null 2>&1 || true

# 4g: ACP Codex authentication failure routes ask to AUTH
expected_asks=3
if [ -n "$profile_python" ]; then
  ACP_AUTH_STUB="$T/acp-auth-fail.py"
  cat > "$ACP_AUTH_STUB" <<'PY'
import json, sys
for line in sys.stdin:
    msg = json.loads(line)
    mid = msg.get("id")
    m = msg.get("method")
    if m == "initialize":
        sys.stdout.write(json.dumps({"jsonrpc": "2.0", "id": mid, "result": {"protocolVersion": 1}}) + "\n")
        sys.stdout.flush()
    elif m == "session/new":
        sys.stdout.write(json.dumps({"jsonrpc": "2.0", "id": mid, "error": {"code": -32000, "message": "Authentication required: Sign in with ChatGPT"}}) + "\n")
        sys.stdout.flush()
PY
  rc=0
  out=$(FLEET_ACP_AGENT_CMD="python3 $ACP_AUTH_STUB" "$FLEET" launch --no-proof --transport acp --cli codex --dir "$T/.wt/my.repo/sub.dir" NBACPAUTH prompt "Say hi" 2>&1) || rc=$?
  verdict 'ACP Codex auth failure routes A4 to AUTH' \
    bash -c '[ "$1" -ne 0 ] && grep -q "routed to AUTH (A4)" <<< "$2"' _ "$rc" "$out"
  expected_asks=4
fi

# 4h: Resumed and goal lanes whose history contains whole-line "  1. Sign in with ChatGPT" / "  Yes, proceed"
# succeed, stay alive across wakes, and file zero bogus AUTH asks.
SID_HIST="00000000-0000-4000-8000-000000000555"
out=$("$FLEET" launch --cli codex --env STUB_CX_HISTORY=1 --dir "$T/.wt/my.repo/sub.dir" NBHISTRES resume "$SID_HIST" 2>&1) || true
hist_res_live_and_clean() {
  ! no_live_pane NBHISTRES && [ "$("$FLEET" auth status --json | jq '.openAsks | length')" = "$expected_asks" ]
}
hist_wake_clean() {
  [ ! -e "$FLEET_STATE/goal-wait/NBHISTGOAL.json" ] \
    && ! no_live_pane NBHISTGOAL \
    && [ "$("$FLEET" auth status --json | jq '.openAsks | length')" = "$expected_asks" ] \
    && grep -q '/goal resume' "$FLEET_STATE/NBHISTGOAL.keys"
}
verdict 'resumed lane with whole-line sign-in/approval history rows succeeds' \
  grep -q "^OK NBHISTRES .*session=$SID_HIST " <<< "$out"
verdict 'resumed lane with history rows stays live and files no AUTH ask' hist_res_live_and_clean
"$FLEET" stop NBHISTRES >/dev/null 2>&1 || true

out=$("$FLEET" launch --cli codex --env STUB_CX_HISTORY=1 --dir "$T/.wt/my.repo/sub.dir" NBHISTGOAL goal "$T/cond.txt" 2>&1) || true
verdict 'goal lane with whole-line sign-in/approval history rows activates goal' \
  grep -q "^OK NBHISTGOAL .*goal=active$" <<< "$out"
if [ -s "$FLEET_STATE/NBHISTGOAL.sid" ] && ! no_live_pane NBHISTGOAL; then
  hist_sid=$(cat "$FLEET_STATE/NBHISTGOAL.sid")
  python3 - "$CODEX_HOME/goals_1.sqlite" "$hist_sid" <<'PY'
import sqlite3, sys
with sqlite3.connect(sys.argv[1]) as db:
    db.execute("update thread_goals set status='blocked' where thread_id=?", (sys.argv[2],))
PY
  FLEET_NAME=NBHISTGOAL "$FLEET_GOAL" wait "$goal" --on ROUTE --reason "PUBLISH GO" >/dev/null
  FLEET_NAME=ROUTE "$FLEET" send NBHISTGOAL "PUBLISH GO" >/dev/null
  for ((i=0; i<50; i++)); do
    [ -e "$FLEET_STATE/goal-wait/NBHISTGOAL.json" ] || break
    sleep 0.1
  done
fi
verdict 'wake on goal lane with whole-line history rows re-arms without closing pane or asking AUTH' hist_wake_clean
"$FLEET" stop NBHISTGOAL >/dev/null 2>&1 || true

# 4i (issue #637): the same resume, with its first frame forced to land between the cursor read and the screen read.
# A tmux shim answers the first cursor read of the lane's still-blank pane, then opens the stub's draw gate and holds
# that answer until the frame is on screen. A reader that takes the cursor and the screen from two tmux calls then
# pairs the blank pane's cursor (outside the composer) with the drawn history rows and reports a sign-in screen; one
# call takes both from the same frame. The shim's log proves the frame did land mid-read.
STALL_DIR="$T/stall-shim"
mkdir -p "$STALL_DIR"
cat > "$STALL_DIR/tmux" <<'PY'
#!/usr/bin/env python3
import json, os, subprocess, sys, time

real, lane, gate, log = (os.environ[k] for k in ("STALL_REAL_TMUX", "STALL_LANE", "STALL_GATE", "STALL_LOG"))
if not os.path.isabs(real) or os.path.samefile(real, __file__):
    sys.exit("stall shim: STALL_REAL_TMUX must be the real tmux, not this shim")
argv = sys.argv[1:]
got = subprocess.run([real, *argv], capture_output=True)
if (got.returncode == 0 and "display-message" in argv and any("#{cursor_x}" in a for a in argv)
        and not os.path.exists(gate)):
    pane = argv[argv.index("-t") + 1]
    sock = argv[:argv.index("display-message")]
    try:
        with open(os.path.join(os.environ["FLEET_STATE"], "roster.json")) as f:
            mine = (json.load(f).get(lane) or {}).get("pane") == pane
    except (OSError, ValueError):
        mine = False

    def drawn():
        cap = subprocess.run([real, *sock, "capture-pane", "-p", "-t", pane], capture_output=True, text=True)
        return ">_ OpenAI Codex" in cap.stdout

    if mine and not drawn():
        open(gate, "w").close()
        until = time.monotonic() + 5
        while not drawn() and time.monotonic() < until:
            time.sleep(0.02)
        with open(log, "a") as f:
            f.write("stalled %s drawn=%d\n" % (pane, drawn()))
sys.stdout.buffer.write(got.stdout)
sys.stderr.buffer.write(got.stderr)
sys.exit(got.returncode)
PY
chmod +x "$STALL_DIR/tmux"
SID_STALL="00000000-0000-4000-8000-000000000666"
REAL_TMUX=$(command -v tmux)  # looked up before PATH puts the shim first
out=$(PATH="$STALL_DIR:$PATH" STALL_REAL_TMUX="$REAL_TMUX" STALL_LANE=NBHISTSTALL \
  STALL_GATE="$T/stall.gate" STALL_LOG="$T/stall.log" \
  "$FLEET" launch --cli codex --env STUB_CX_HISTORY=1 --env STUB_CX_DRAW_GATE="$T/stall.gate" \
  --dir "$T/.wt/my.repo/sub.dir" NBHISTSTALL resume "$SID_STALL" 2>&1) || true
verdict 'forced: the resumed pane drew its first frame between a cursor read and the next read' \
  grep -q '^stalled .* drawn=1$' "$T/stall.log"
verdict 'forced: resumed lane with history rows succeeds when its first frame lands mid-read' \
  grep -q "^OK NBHISTSTALL .*session=$SID_STALL " <<< "$out"
grep -q "^OK NBHISTSTALL " <<< "$out" || sed 's/^/  launch: /' <<< "$out"
stall_live_and_clean() {
  ! no_live_pane NBHISTSTALL && [ "$("$FLEET" auth status --json | jq '.openAsks | length')" = "$expected_asks" ]
}
verdict 'forced: that lane stays live and files no AUTH ask' stall_live_and_clean
"$FLEET" stop NBHISTSTALL >/dev/null 2>&1 || true

# ---- (5) Zero-token real codex binary check (strict-config + tool stripping), skipped when codex is absent
REAL_CODEX=$(PATH="${PATH}" command -v codex 2>/dev/null || true)
if [ -n "$REAL_CODEX" ] && [ -x "$REAL_CODEX" ] && [ "$REAL_CODEX" != "$STUB" ]; then
  verdict 'real codex accepts launch-args under --strict-config and strips request_user_input tools' \
    python3 - "$REAL_CODEX" "$ROOT/lib/fleet_codex_goal.py" "$T/.wt/my.repo/sub.dir" "$T/real-check-home" <<'PY'
import json, os, re, subprocess, sys
codex_bin, goal_py, cwd, chome = sys.argv[1:]
os.makedirs(chome, exist_ok=True)
with open(os.path.join(chome, "models_cache.json"), "w") as f:
    json.dump({"models": [{"slug": "gpt-5.6-sol", "upgrade": {"model": "gpt-6.2-sol"}}]}, f)
raw = subprocess.check_output([sys.executable, goal_py, "launch-args", cwd, chome])
args = [x.decode() for x in raw.split(b"\0")[:-1]]
env = dict(os.environ, CODEX_HOME=chome)
req = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"clientInfo": {"name": "t", "version": "1"}}}) + "\n"
p1 = subprocess.run([codex_bin, "--strict-config", *args, "app-server"], input=req, env=env, capture_output=True, text=True, timeout=10)
assert p1.returncode == 0, p1.stderr
p2 = subprocess.run([codex_bin, *args, "debug", "prompt-input"], env=env, capture_output=True, text=True, timeout=10)
assert p2.returncode == 0, p2.stderr
names = set(re.findall(r'"name"\s*:\s*"([^"]+)"', p2.stdout))
assert "request_user_input" not in names, names
assert "request_user_input_async" not in names, names
assert "request_permissions" not in names, names
PY
else
  printf 'SKIP real codex binary check: codex not found on PATH\n'
fi

[ "$fails" -eq 0 ]

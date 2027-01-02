"""fleet roles (issue #143): the box's per-role settings file, roles.toml, over the kit's defaults.

  fleet roles path                      where the file is read from
  fleet roles show [--json] [--cli C]             the resolved setting per role, and where each came from (file|kit)
  fleet roles get SETTING ROLE [--cli C] [--goal FILE] [--source] [--why]
                                        one resolved value (empty line when unset); --source adds a tab and
                                        file|cost-mode|kit|unsupported; --why adds a tab and the reason (empty when none);
                                        --goal FILE: a worker's goal JSON, whose integer `complexity` the cost
                                        mode reads (issue #147)
  fleet roles get compact threshold [--cli C]
                                        the token count a kit-launched lane compacts at (Q844): [compact.C] threshold,
                                        else [compact] threshold, capped at 200000 (#700), else 175000,
                                        Claude 200000 (#1099) (codex: the user's own codex limit ranks above [compact]:
                                        lib/fleet_compact_codex.py)
  fleet roles get cache ROLE [--cli C] [--goal FILE]
                                        the prompt-cache TTL a Claude lane of ROLE runs with (issue #850): the goal's
                                        cacheTtl, else [cache] ROLE, else desks or worker, else the kit's 1h for
                                        route, decide, inbox and a worker whose goal waits (#920), else auto (nothing exported;
                                        with CLAUDE_CODE_USE_BEDROCK set auto picks 1h for a desk, 5m for a worker,
                                        source "auto", --why says why; --ttl V starts from a --cache-ttl value)
  fleet roles claude-window             the CLAUDE_CODE_AUTO_COMPACT_WINDOW a Claude launch exports (issue #603): the
                                        Claude threshold plus Claude's 33000 autocompact buffer, so the lane compacts
                                        at the threshold (on a model whose window is smaller, at its window minus 33000)
  fleet roles mcp-deny ROLE             the JSON list of MCP server names [mcp_deny] leaves out of ROLE's lanes
                                        (issue #920; [] when none); the launcher merges it as deniedMcpServers
  fleet roles keep-tools ROLE           the JSON list of what [keep_tools] brings back for a Claude desk (issue #920;
                                        [] when none); the launcher then doesn't turn those off
  fleet roles mcp-deny --strict ROLE    the same list for a worker or a probe, but a file that can't be read or a mistake
                                        that could hide a [mcp_deny] entry is an error: exit 1, nothing on stdout, one
                                        `roles.toml:LINE: key K: why` line each. It also takes the key `probe`
  fleet roles check [--json]            validate the file: exit 0 valid or no file, 1 with one
                                        `roles.toml:LINE: key K: why` line per bad key (issue #676)
  (`fleet doctor roles` runs the same check next to the install findings.)

File: $FLEET_ROLES_FILE, else ${FLEET_CONFIG_DIR:-${XDG_CONFIG_HOME:-~/.config}/fleet}/roles.toml. Example:

  desks = ["ROUTE", "DECIDE", "AUTH", "WATCH"]   # what `fleet desks up` starts (ROUTE and DECIDE required)
  cost_tag = "acme-ops"                          # FLEET_COST_TAG for desks; a worker's goal file costTag wins for it
  # [cache] (issue #850): desks = "1h", worker = "5m", inbox = "1h"; 5m | 1h | auto, Claude lanes only
  # cost mode (issue #147, `fleet cost-mode on|off|status`): top-level keys, before any [table]
  cost_worker_top_model_min_complexity = 4       # 1..10: a worker goal this complex gets opus under the mode
  cost_fresh_context_tokens = 120000             # >= 1000: past this, a reopen starts fresh from a handoff
  cost_cap = 80                                  # > 0: the soft daily spend cap, in cost_source's units
  cost_source = "acme-spend --today"             # sh -c; line 1 today's total, then optional `<lane> <n>` lines

  account_dialog = "continue"                    # issue #374: off (kit default) | fresh | copy | continue: fleet account-dialog
  limit_resume = "on"                            # issue #378: off (kit default) | on: lanes stopped on the usage limit go on
  account_rollover = "on"                        # issue #862: off (kit default) | dry-run | on: next account before the limit
  account_rollover_at = 98                       # issue #862: the active account's percent that starts it (kit default 98)
  resume_dialog = "off"                          # issue #784: full (kit default) | off: Claude's resume-size dialog gets
                                                 # Resume full session as-is (never the summary, never Don't ask again)
  deska_info_pane = "on"                         # issue #644, #659: off (kit default) | on: the info pane sits in ROUTE's
                                                 # deskA spot, ROUTE in window hidden-route (fleet desks layout swap-route);
                                                 # deska_burn_pane is its old name and still works (this one wins)
  info_pieces_off = ["sandbox"]                  # issue #659: info pane pieces to leave out (fleet roles check
                                                 # lists them); default: none, every piece shows
  info_lane_order = "waiting-first"              # issue #898, #932: working-first (kit default) | waiting-first: which
                                                 # lanes lead the info pane's view 1, the ranked ones or WAITING ON SOMEONE
  tmux_prefix2 = "off"                           # issue #647: ` (kit default) | off: the fleet server's second tmux
                                                 # prefix, backtick (twice types a literal backtick); C-b stays the prefix
  tmux_ctrl_z = "off"                            # issue #796: block (kit default) | off: Ctrl+Z is off in fleet panes
                                                 # (prefix + Ctrl+Z sends it), on a fleet tmux server of its own only
  artifact_tool = "on"                           # issue #976: off (kit default) | on: Claude lanes and desks load the
                                                 # Artifact tool (about 8k tokens a session); fleet artifact-tool writes it
  decide_was_this_you = "off"                    # issue #1093: on (kit default) | off: DECIDE asks once, was this you?,
                                                 # in one more doubtful case
  pr_merge_check = "on"                          # issue #1110: off (kit default) | on: a PR lane needs your grant for a PR
                                                 # before it merges it or pushes to its base branch
  reground_check = "off"                         # issue #1195: on (kit default) | off: INBOX, AUTH and OUTBOX need a
                                                 # `fleet reground` of the last hour to open a call with a rec
  tmux_mouse = "keep"                            # issue #1071: off (kit default) | on | keep: tmux's mouse option on a
                                                 # fleet tmux server of its own; keep leaves it alone
  claude_fullscreen = "off"                      # issue #1071: on (kit default) | off: Claude lanes and desks start in
                                                 # Claude Code's fullscreen mode; off: as your own settings say
  claude_background_ms = 60000                   # issue #1099: 2000 (kit default) | milliseconds from 2000 | "off": a
                                                 # Claude lane moves a longer shell command to the background
  claude_background_tasks = "off"                # issue #1099: on (kit default) | off: the same for a subagent; off for
                                                 # either: as your own settings say
  lean_probe = "off"                             # issue #1130: on (kit default) | off: probes start on short rules, not
                                                 # the home files, once <config dir>/probe-rules.md exists
  tmux_rgb = "on"                                # issue #855: off (kit default) | on: 24-bit color for xterm-256color
                                                 # viewers (mosh, Blink): terminal-features xterm-256color:RGB, on a
                                                 # fleet tmux server of its own only
  info_pane_tint = "#2b2b3a"                     # issue #726: the info pane's background while it has focus: "#18202e"
                                                 # (kit default), a tmux colour name, colourN (0-255), "#rrggbb" (quoted:
                                                 # # starts a comment), or off/none for no tint; fleet desks layout refresh
                                                 # applies a change

  [model]                # existing Claude role keys, plus CLI-wide defaults
  default = "sonnet"     # every role without its own line
  route = "opus"
  codex = "gpt-6.2-sol"

  [model.agy]            # per role on one CLI other than Claude (codex, opencode, kiro, agy); instead of [model] agy
  default = "gemini-4-hydrogen"
  route = "gemini-4-carbon"

  [effort]               # CLI-wide effort defaults; --effort overrides
  codex = "medium"

  [effort.agy]           # per role on one CLI (claude, codex, kiro, agy); instead of [effort] agy
  route = "medium"

  [wake]                 # event | cron:30m | expiry (auth only); unset = today's role-file duties (inbox: cron:15m)
  watch = "event"
  auth = "expiry"

  [idle_park]            # a duration or "off" (kit default); auth, watch, learn, browse, outbox, inbox only
  auth = "15m"

  [register_renew]       # a hook `fleet tick` runs when due
  every = "30m"
  run = "~/bin/acme-register --renew"

  [compact]              # Q844: every lane and desk the kit launches compacts at this many tokens (kit default 175000,
                         # Claude 200000, #1099; capped at 200000, #700)
  threshold = 200000     # whole tokens; Claude needs at least 67000 (the kit exports it plus Claude's 33000 buffer)
  route = 250000         # issue #1230: one standing desk's own limit, on whatever CLI it runs, 67000 to 267000; also
                         # decide, auth, outbox, inbox; no worker lane has one (lib/fleet_compact_desk.py)

  [compact.codex]        # per-CLI override (claude, codex, opencode, kiro, agy); wins over [compact] for that CLI
  threshold = 150000

  [secret_env]           # issue #1209: variables every session starts without, in each shell it opens too (fleet keys)
  files = ["~/.config/acme/keys.sh"]             # each variable these export is one; read at every launch, names only
  names = ["ACME_API_KEY"]                       # more names
  keep = ["ACME_WORD_LIST"]                      # exported there, but not secret
  mode = "on"                                    # on (the default once the table is there) | off: as without the table
  [secret_env_give]      # issue #1209: who gets one: a role, default, or a folder (sessions started in or under it)
  auth = ["ACME_LOGIN_SEED"]
  "~/work/shop" = ["ACME_API_KEY"]
  [mcp_deny]             # issue #920: MCP servers this box leaves out of a role's lanes (merged into the lane's
  decide = ["oss-search"]  # --settings as deniedMcpServers); a role key or default; the fleet server can't be listed

  [keep_tools]           # issue #920: tools the kit turns off for a Claude desk that this box wants back there; a desk
  outbox = ["Agent"]     # key (route, decide, auth, outbox, inbox) or default. Workflow, ScheduleWakeup, ListAgents,
                         # Agent, advisor, or skills (the full skills listing, not the short one)

  [local_models]         # issue #760: OpenCode lanes on a model served on the box (off by default; --model local[:NAME])
  enabled = true         # kit default false
  endpoint = "http://127.0.0.1:8090/v1"   # an OpenAI-compatible base URL
  default = "local-a"    # what --model local picks; models = ["local-a", "local-b"] is an optional allow list
  window = 65536         # optional: the server's context window; the cap is at most 70% of it
  context_cap = 75000    # kit default 75000, or "auto" (RAM GiB x 1000, 16000..128000); api_key_env = "NAME" optional
  mcp = []               # your OpenCode MCP servers a local lane keeps on (kit default: only fleet); skills = false
  # issue #765: an endpoint on another LAN machine (any fleet; the host is on lan)
  lan = ["192.168.1.0/24", "gw.local"]   # hosts a non-loopback endpoint may name: private CIDRs or exact names
  api_key_from = "ferry-client"          # optional, or "keychain:SERVICE": the device key, read at lane start

  [burn]                 # issue #915: a dollar estimate in fleet burn (off by default; tokens only without it)
  dollars = true         # kit default false
  price_multiplier = 1.0 # > 0, times the list prices in lib/fleet_burn_prices.py
  daily_cap_usd = 50     # >= 0, 0 = none: past it fleet burn prints a WARN line; it never blocks anything

  [compact_loop]         # issue #975: a lane that compacts again and again with no progress
  limit = 3              # kit default 3; >= 2, 0 = off: that many in a row stop it and tell ROUTE and DECIDE
  repeats = 4            # issue #982: kit default 4; >= 3, 0 = off: the same call with the same result that many times
                         # in a row and no file change tells ROUTE and DECIDE; it never stops the lane

  [idle_compact]         # issue #1062: compact a session once after it sat idle this long; a role not named is off
  worker = "50m"         # all lanes (or a desk by its role, not recommended); 5m to 55m, or "off"

  [idle_compact_min_context]  # the smallest context worth it, in tokens: a role, worker, or default
  default = 100000       # kit default 100000; at least 10000

  [keep_warm]            # issue #1076: a Claude session idle this long gets its prompt cache read once, by a throwaway
                         # copy, so its next turn does not pay for the whole context again; a role not named is off
  decide = "50m"         # a desk by its role; worker = all lanes; 5m to 55m, or "off"

  [keep_warm_turns]      # how many times in a row, until the session works again: a role, worker, or default
  decide = 6             # kit default 6 for a desk, 3 for lanes; 1 to 24

  [cli]
  desks = "claude"       # default CLI for the desks and, if worker is unset, lanes
  worker = "codex"       # optional override; --cli wins; --needs monitor forces Claude
                         # --needs browser checks cdp-toolkit on the selected CLI
  outbox = "claude"      # one desk's own CLI (auth, route, decide, outbox, inbox); beats desks (issue #676)

Precedence: a CLI flag beats the file, the file beats the cost-mode preset (only while `fleet cost-mode` is on), the
preset beats the kit default (a resumed kit lane skips the file's model, but a [model] key naming its role still
keeps the model preset off it, issue #920, and a desk takes the model of the line that names it, issue #1008). No file and the mode off means today's behavior. A bad key or line in the file is
ignored on its own, with one warning on stderr naming each (issue #676): every other setting still applies, so a typo
never stops a launch and never throws the rest of the file away. `check` lists every one and exits 1.
Cost-mode preset (COST_PRESET), in parts (issue #267): model (sonnet for every Claude role; a worker whose goal
complexity is at least cost_worker_top_model_min_complexity gets opus), wake (event for the desks but auth, expiry),
idle_park (15m for auth, watch, learn and browse, 10m for inbox so it parks between its cron:15m wakes, issue #789; never listen: LISTEN is never parked, issue #230) and auto (WATCH,
LEARN and LISTEN automated ticks off, done by fleet cost-mode). Only the parts that are on apply; the default set is
COST_DEFAULT_PARTS (every part but model, so the mode never changes a model unless asked: `fleet cost-mode on model`
or `on all`). The mode is $FLEET_COST_MODE (on|off) with $FLEET_COST_MODE_PARTS (a comma list or all; unset: the
default set), else $FLEET_STATE/cost-mode.json {"on": true, "parts": [...]} (no parts: the default set).
The parser reads the TOML subset above (tables, strings, a string list, comments) on any python3, no tomllib needed.
"""
import json
import os
import re
import stat
import sys
sys.path += {os.path.dirname(os.path.realpath(__file__))}.difference(sys.path)  # this file may be loaded on its own
import fleet_state_guard  # noqa: E402,F401  only the installed kit uses the real records

ROLES = ("route", "decide", "auth", "watch", "learn", "browse", "listen", "outbox", "inbox", "worker")
MODEL_ROLES = ROLES + ("probe",)  # [model] also takes probe (a probe lane resolves its model like any role)
DESKS = ("ROUTE", "DECIDE", "AUTH", "WATCH", "LEARN", "BROWSE", "LISTEN", "OUTBOX", "INBOX")
# issue #230: OUTBOX is a default desk now (it was opt-in under #151); a roles.toml desks line still picks the set.
# issue #345: INBOX (mail and chat) is opt-in: only a desks line or `fleet desks up --only INBOX` starts it
OPT_IN_DESKS = ("INBOX",)  # 0.x only: on 1.x INBOX is a default desk (bin/fleet-desks wanted)
# issue #587: the kit default is the 1.x desks, what `fleet desks up` starts with no desks line. Only a desks line in
# roles.toml changes what starts (bin/fleet-desks and bin/fleet-lifecycle read the file's line, never this default).
KIT_DESKS = ("ROUTE", "DECIDE", "AUTH", "OUTBOX", "INBOX")
REQUIRED_DESKS = ("ROUTE", "DECIDE")
# ROUTE runs the tick, DECIDE is where the human answers, and LISTEN (issue #230) follows live calls: never parked
PARKABLE = ("auth", "watch", "learn", "browse", "outbox", "inbox")
NEVER_PARKED = {"route": "ROUTE runs the tick", "decide": "DECIDE is where answers are typed",
                "listen": "LISTEN follows live calls as they happen"}
KIT_MODEL = {"claude": "opus"}
# issue #345: the kit's own wake per role (unset for the rest: today's role-file duties). INBOX polls, so it needs a
# timer; the cost-mode wake preset never names it, so the mode never turns its poll into event
KIT_WAKE = {"inbox": "cron:15m"}
TABLES = ("model", "effort", "wake", "idle_park", "register_renew", "cli", "compact", "local_models", "cache", "burn",
          "mcp_deny", "keep_tools", "compact_loop", "idle_compact", "idle_compact_min_context", "keep_warm",
          "keep_warm_turns", "secret_env", "secret_env_give")
IDLE_COMPACT_LEAST = 300          # issue #1062: seconds; under it a lane between two messages would be compacted
IDLE_COMPACT_MOST = 3300
KIT_IDLE_COMPACT_CONTEXT = 100000 # tokens
KEEP_WARM_LEAST, KEEP_WARM_MOST = 300, 3300  # issue #1076: seconds; the cache is gone after an hour
KIT_KEEP_WARM_TURNS = (6, 3)      # in a row: a desk, a lane
KEEP_WARM_TURNS_MOST = 24
# issue #915: [burn], fleet burn's opt-in dollar estimate (off by default: tokens only). lib/fleet_burn.py reads it
BURN_KEYS = ("dollars", "price_multiplier", "daily_cap_usd")
KIT_BURN = {"dollars": False, "price_multiplier": 1.0, "daily_cap_usd": 0}
# issue #975: compactions in a row with no progress before a lane is stopped and told about (lib/fleet_compact_loop.py)
KIT_COMPACT_LOOP = 3
# issue #982: the same tool call with the same result in a row before ROUTE and DECIDE hear of it
KIT_REPEATS = 4
COMPACT_LOOP_KEYS = {"limit": (KIT_COMPACT_LOOP, 2, "compactions"), "repeats": (KIT_REPEATS, 3, "calls")}  # kit, least, unit
# issue #920: [mcp_deny] names MCP servers by their configured name; the kit's own server carries the mesh, never left out
_MCP_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:@/-]*$")
MCP_KEEP = ("fleet", "plugin:fleet:fleet")
# issue #920: [keep_tools], per Claude desk: what the kit's own trim (bin/fleet DESK_BLOCK and DECIDE_BLOCK, the env and
# permissions.deny of roles/<desk>.claude.json) may be told to leave on. A worker has keepTools in its goal file
KEEP_TOOLS = ("Workflow", "ScheduleWakeup", "ListAgents", "Agent", "advisor", "skills")
KEEP_TOOLS_ROLES = ("route", "decide", "auth", "outbox", "inbox")
CLIS = ("claude", "codex", "opencode", "kiro", "agy")
# Q844: [compact] threshold and [compact.CLI] threshold, the token count kit-launched lanes and desks compact at
COMPACT_TABLES = tuple("compact.%s" % c for c in CLIS)
COMPACT_KEYS = ("threshold",)
# issue #760: [local_models], OpenCode lanes on a model served on the box itself (off by default; lib/fleet_local_model.py)
LOCAL_MODEL_KEYS = ("enabled", "endpoint", "default", "models", "window", "context_cap", "api_key_env", "mcp", "skills",
                    "lan", "api_key_from")
_LAN_HOST = re.compile(r"^[A-Za-z0-9]([A-Za-z0-9-]*[A-Za-z0-9])?(\.[A-Za-z0-9]([A-Za-z0-9-]*[A-Za-z0-9])?)*$")
_KEY_FROM = re.compile(r"^(ferry-client|keychain:[A-Za-z0-9._-]+)$")
_LOCAL_NAME = re.compile(r"^[A-Za-z0-9._/-]+$")
_ENV_NAME = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
KIT_COMPACT_THRESHOLD = 175000
# issue #700, Q996: no kit-launched lane is told to compact later than COMPACT_CAP. Every CLI checks its limit between
# model steps, so one step can carry a lane past it; the kit default for those CLIs leaves room under the cap (Q998).
# Claude's is the cap itself (#1099): real opus lanes compacted at 210,700 to 212,300 tokens.
# A [compact] or [compact.CLI] value above the cap is lowered to it (a warning on stderr from `get`), and each CLI's own user setting may only go lower (lib/fleet_compact_codex.py,
# lib/fleet_kiro_compact.py, lib/fleet_opencode_compact.py, lib/fleet_compact_cap.py for --env values).
COMPACT_CAP = 200000
KIT_CLI_COMPACT_THRESHOLD = {"claude": 200000}  # issue #1099: per-CLI kit defaults; the rest KIT_COMPACT_THRESHOLD
LOCAL_KIT_CAP = 75000           # issue #760: a local-model lane's context cap when [local_models] context_cap is unset
COMPACT_MIN = 10000              # below this a lane would spend its turns compacting
# issue #603: Claude Code reads CLAUDE_CODE_AUTO_COMPACT_WINDOW as a context window and compacts at that window minus a
# fixed autocompact buffer. Measured on Claude Code 2.1.345 with `claude -p /context`: "Autocompact buffer 33k" at
# windows 100000 (33.0%), 133000, 200000 (16.5%), 233000 and 300000 (11.0%), the same on opus, sonnet and haiku. So the
# kit exports threshold + buffer, and the lane compacts at the threshold. Claude raises a window under 100000 to
# 100000 (90000 shows "/ 100k") and caps one above the model's real window at that window.
CLAUDE_AUTOCOMPACT_BUFFER = 33000
CLAUDE_WINDOW_MIN = 100000
# the floor is on the window Claude reads, so the lowest threshold whose window clears it is 100000 - 33000
CLI_COMPACT_MIN = {"claude": CLAUDE_WINDOW_MIN - CLAUDE_AUTOCOMPACT_BUFFER}
# issue #676: desks and worker are the defaults; a desk's own key beats desks for that desk
CLI_DESK_ROLES = ("auth", "route", "decide", "outbox", "inbox")
# issue #1230: [compact] route = N, one standing desk's own limit (lib/fleet_compact_desk.py). The one thing that goes
# above COMPACT_CAP, so it has a top of its own: Claude's 33000 buffer was measured up to a window of 300000 (above), and
# 300000 - 33000 is the latest compaction the kit knows it gets right. A desk also reads its whole context again at every
# step, so each token above the cap is paid for many times. The floor is Claude's, as a desk can move to any CLI.
COMPACT_DESK_MAX = 300000 - CLAUDE_AUTOCOMPACT_BUFFER
COMPACT_DESK_MIN = CLI_COMPACT_MIN["claude"]
CLI_ROLES = ("desks", "worker") + CLI_DESK_ROLES
EFFORT_CLIS = ("claude", "codex", "kiro", "agy")
# issue #850: [cache], the prompt-cache TTL per role. Claude Code takes "5m" or "1h" for the main conversation in
# CLAUDE_CODE_PROMPT_CACHE_TTL (v2.1.242+; the env beats the promptCacheTtl setting and ENABLE_PROMPT_CACHING_1H, and
# FORCE_PROMPT_CACHING_5M beats them all). "auto" (the kit default) exports nothing, so Claude picks: 1h for the main
# conversation on a subscription within its plan usage, 5m on an API key, Bedrock, Vertex or Foundry (or past the
# plan's limit). Q849: with CLAUDE_CODE_USE_BEDROCK set, auto picks for Claude instead (auto_pick): 1h for a standing
# desk, which wakes every 5-60 min, so the 1h write cost pays back on the next wake, exported, and 5m for a worker,
# which is Claude's own Bedrock default, so the launcher exports nothing for it (a user's promptCacheTtl still applies).
# desks and worker are the defaults, a desk's own key beats desks; a lane's --cache-ttl or its goal
# file's cacheTtl beats the file. Only Claude has the knob; other CLIs get a note and nothing exported.
# Issue #920 (Q1349): with no [cache] key the kit default is an explicit 1h for ROUTE, DECIDE and INBOX (KIT_CACHE_ROLE)
# and for a worker whose goal waits (goal_waits: an open call or hold, or a PR loop), on the subscription and on Bedrock
# alike, since auto silently drops to 5m past the plan's usage limit and on a cloud provider. Measured on a 24h fleet
# sample (155 sessions, 13,594 requests): a 5m cache would have cost about a third more on the input side, and 1h won
# for INBOX, DECIDE and ROUTE; AUTH was a wash and OUTBOX the one desk cheaper on 5m, so they stay auto.
CACHE_TTLS = ("5m", "1h", "auto")
CACHE_KEYS = ("desks", "worker", "auth", "route", "decide", "outbox", "inbox")
KIT_CACHE = "auto"
KIT_CACHE_ROLE = {"route": "1h", "decide": "1h", "inbox": "1h"}
KIT_CACHE_WAIT = "1h"
CACHE_SECS = {"5m": 300, "1h": 3600}
CACHE_CLIS = ("claude",)
CLAUDE_CACHE_ENV = "CLAUDE_CODE_PROMPT_CACHE_TTL"
# env that puts Claude Code on the 5-minute automatic TTL: an API key or a cloud provider (docs: prompt-caching)
CACHE_5M_ENV = ("ANTHROPIC_API_KEY", "CLAUDE_CODE_USE_BEDROCK", "CLAUDE_CODE_USE_VERTEX", "CLAUDE_CODE_USE_FOUNDRY")
_KIRO_AGY_EFFORT = ("low", "medium", "high", "xhigh", "max")
# [model.CLI] and [effort.CLI]: role or default keys for one CLI. Claude's per-role models are [model]'s own role keys.
CLI_TABLES = tuple("model.%s" % c for c in CLIS if c != "claude") + tuple("effort.%s" % c for c in EFFORT_CLIS)
_EFFORT = re.compile(r"^[a-z][a-z0-9_-]*$")
KIT_CLI = "claude"
TOP = ("desks", "cost_tag", "cost_worker_top_model_min_complexity", "cost_fresh_context_tokens", "cost_cap",
       "cost_source", "night_desks", "night_lane_idle", "account_dialog", "limit_resume", "resume_dialog", "account_rollover",
       "account_rollover_at",
       "deska_burn_pane", "deska_info_pane", "info_pieces_off", "tmux_prefix2", "tmux_ctrl_z", "tmux_rgb", "tmux_mouse",
       "claude_fullscreen", "claude_background_ms", "claude_background_tasks", "info_pane_tint", "info_lane_order",
       "artifact_tool", "decide_was_this_you", "pr_merge_check", "reground_check",
       "lean_probe")
# issue #269: fleet night. These desks are never night desks (ROUTE runs the tick, DECIDE takes answers, AUTH sign-ins)
NIGHT_NEVER = ("ROUTE", "DECIDE", "AUTH")
# issue #587: OUTBOX, the 1.x night desk. The retired WATCH, LEARN and LISTEN were in it; INBOX runs through the night
KIT_NIGHT_DESKS = ["OUTBOX"]
# issue #147: the cost-mode preset, the layer between roles.toml and the kit. Only these keys; never cost_tag, desks
# or register_renew. Model is Claude only, as [model] is.
COST_PRESET = {
    "model": {r: "sonnet" for r in MODEL_ROLES},
    "wake": {"route": "event", "decide": "event", "watch": "event", "learn": "event", "browse": "event", "listen": "event",
             "outbox": "event",
             "auth": "expiry"},
    "idle_park": {"auth": "15m", "watch": "15m", "learn": "15m", "browse": "15m",
                  "inbox": "10m"},  # never listen (#230); inbox under its cron:15m wake so it parks between wakes (#789)
}
COST_TOP_MODEL = "opus"
# issue #267: the preset's parts, each its own switch. model is off unless asked for, so cost mode never forces sonnet
COST_PARTS = ("model", "wake", "idle_park", "auto")
COST_DEFAULT_PARTS = ("wake", "idle_park", "auto")
COST_PART_ALIASES = {"idle-park": "idle_park", "loops": "auto"}
KIT_TOP = {"cost_worker_top_model_min_complexity": 4, "cost_fresh_context_tokens": 120000, "cost_cap": None,
           "cost_source": None, "night_desks": KIT_NIGHT_DESKS, "night_lane_idle": "15m",
           "account_dialog": "off", "limit_resume": "off", "resume_dialog": "full", "account_rollover": "off",
           "account_rollover_at": 98, "deska_burn_pane": "off",
           "deska_info_pane": "off", "info_pieces_off": [], "tmux_prefix2": "`", "tmux_ctrl_z": "block",
            "tmux_rgb": "off", "tmux_mouse": "off", "claude_fullscreen": "on", "claude_background_ms": 2000,
            "claude_background_tasks": "on", "info_pane_tint": "#18202e", "info_lane_order": "working-first",
            "artifact_tool": "off", "decide_was_this_you": "on", "pr_merge_check": "off",
            "reground_check": "on", "lean_probe": "on"}
# issue #726: info_pane_tint, the colours tmux takes for the info pane's focus background (lowercased; none is off)
TINT_NAMES = tuple(b + c for b in ("", "bright") for c in ("black", "red", "green", "yellow", "blue", "magenta", "cyan",
                                                            "white"))
_TINT = re.compile(r"^(colou?r([0-9]|[1-9][0-9]|1[0-9][0-9]|2[0-4][0-9]|25[0-5])|#[0-9a-f]{6})$")


def tint_value(v):
    """issue #726: the normalised info_pane_tint value ("off", a colour name, colourN or #rrggbb), or None if bad."""
    if not isinstance(v, str):
        return None
    v = v.strip().lower()
    if v in ("off", "none"):
        return "off"
    return v if v in TINT_NAMES or _TINT.match(v) else None


_DUR = re.compile(r"^([1-9][0-9]*)([mhd])$")
_KEY = re.compile(r"^[A-Za-z0-9_-]+$")
_MODEL = re.compile(r"^[A-Za-z0-9._:/\[\]@-]+$")


class RolesError(Exception):
    def __init__(self, line, key, why):
        Exception.__init__(self, "line %s: key %s: %s" % (line, key, why))
        self.line, self.key, self.why = line, key, why


def duration_secs(v):
    """'15m', '2h', '1d' -> seconds; None for anything else."""
    m = _DUR.match(v) if isinstance(v, str) else None
    if not m:
        return None
    return int(m.group(1)) * {"m": 60, "h": 3600, "d": 86400}[m.group(2)]


def config_dir():
    d = os.environ.get("FLEET_CONFIG_DIR")
    if d:
        return d
    base = os.environ.get("XDG_CONFIG_HOME") or os.path.join(os.path.expanduser("~"), ".config")
    return os.path.join(base, "fleet")


def path():
    return os.environ.get("FLEET_ROLES_FILE") or os.path.join(config_dir(), "roles.toml")


# ---- parser: the TOML subset the file needs ----------------------------------------------------------------------

def _strip_comment(s):
    out, q = [], None
    i = 0
    while i < len(s):
        c = s[i]
        if q:
            out.append(c)
            if c == "\\" and q == '"' and i + 1 < len(s):
                out.append(s[i + 1])
                i += 2
                continue
            if c == q:
                q = None
        elif c in "\"'":
            q = c
            out.append(c)
        elif c == "#":
            break
        else:
            out.append(c)
        i += 1
    return "".join(out).strip()


def _scalar(tok, line, key):
    tok = tok.strip()
    if len(tok) >= 2 and tok[0] == tok[-1] == '"':
        body = tok[1:-1]
        try:
            return json.loads('"%s"' % body)
        except ValueError:
            raise RolesError(line, key, "bad string %s" % tok)
    if len(tok) >= 2 and tok[0] == tok[-1] == "'":
        return tok[1:-1]
    if tok in ("true", "false"):
        return tok == "true"
    if re.match(r"^-?[0-9]+(_[0-9]+)*$", tok):  # TOML allows digit separators: 180_000
        return int(tok.replace("_", ""))
    if re.match(r"^-?[0-9]+\.[0-9]+$", tok):
        return float(tok)
    raise RolesError(line, key, "value %s is not a quoted string, a number, true/false or a list" % (tok or "(empty)"))


def _split_list(body, line, key):
    items, cur, q = [], [], None
    for c in body:
        if q:
            cur.append(c)
            if c == q:
                q = None
        elif c in "\"'":
            q = c
            cur.append(c)
        elif c == ",":
            items.append("".join(cur))
            cur = []
        else:
            cur.append(c)
    if q:
        raise RolesError(line, key, "unclosed quote in the list")
    items.append("".join(cur))
    items = [x for x in (i.strip() for i in items)]
    if items and items[-1] == "":
        items.pop()  # a trailing comma
    return [_scalar(x, line, key) for x in items]


def parse(text, findings=None):
    """{"top": {key: (value, line)}, "<table>": {key: (value, line)}}; raises RolesError with the line and key.
    With a findings list (issue #676) it raises nothing: each bad line is appended there and skipped, and a bad or
    unknown table header skips every key up to the next header."""
    out = {"top": {}}
    table = "top"
    for n, raw in enumerate(text.splitlines(), 1):
        try:
            s = _strip_comment(raw)
            if not s:
                continue
            if s.startswith("["):
                table = None  # until the header checks out, its keys go nowhere
                m = re.match(r"^\[\s*([A-Za-z0-9_-]+(?:\.[A-Za-z0-9_-]+)?)\s*\]$", s)
                if not m:
                    raise RolesError(n, s, "a table header is [name]")
                name = m.group(1)
                if name not in TABLES + CLI_TABLES + COMPACT_TABLES:
                    raise RolesError(n, "[%s]" % name, "unknown table (known: %s)" % ", ".join(
                        TABLES + CLI_TABLES + COMPACT_TABLES))
                if name in out:
                    raise RolesError(n, "[%s]" % name, "table defined twice")
                table = name
                out[table] = {}
                continue
            if table is None:
                continue  # a key under a header that was already reported
            if "=" not in s:
                raise RolesError(n, s, "expected key = value")
            k, v = s.split("=", 1)
            k, v = k.strip().strip('"'), v.strip()
            full = k if table == "top" else "%s.%s" % (table, k)
            if not _KEY.match(k) and not (table == "secret_env_give" and k[:1] in ("~", "/")):  # a folder (issue #1209)
                raise RolesError(n, full, "bad key name")
            if k in out[table]:
                raise RolesError(n, full, "key set twice")
            if v.startswith("["):
                if not v.endswith("]"):
                    raise RolesError(n, full, "a list must open and close on one line")
                val = _split_list(v[1:-1], n, full)
            else:
                val = _scalar(v, n, full)
            out[table][k] = (val, n)
        except RolesError:
            if findings is None:
                raise
            findings.append(sys.exc_info()[1])
    return out


# ---- validation ----------------------------------------------------------------------------------------------------

def _role_keys(t, name, allowed):
    for k, (_, n) in t.items():
        if k != "default" and k not in allowed:
            raise RolesError(n, "%s.%s" % (name, k), "unknown role (roles: %s, or default)" % ", ".join(allowed))


def _is_int(v):
    return isinstance(v, int) and not isinstance(v, bool)


_ENV_NAME = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")


def _validate_secret_env(doc, s):
    """issue #1209: which variables a session starts without, and who gets one (lib/fleet_secret_env.py reads both)."""
    if "secret_env" in doc:
        for k, (v, n) in doc["secret_env"].items():
            full = "secret_env.%s" % k
            if k == "mode":
                if v not in ("on", "off"):
                    raise RolesError(n, full, "\"on\" or \"off\"")
            elif k == "files":
                if not isinstance(v, list) or not all(isinstance(x, str) and x[:1] in ("~", "/") for x in v):
                    raise RolesError(n, full, "a list of files, each from ~ or /, e.g. [\"~/.config/acme/keys.sh\"]")
            elif k in ("names", "keep"):
                if not isinstance(v, list) or not all(isinstance(x, str) and _ENV_NAME.match(x) for x in v):
                    raise RolesError(n, full, "a list of variable names, e.g. [\"ACME_API_KEY\"]")
            else:
                raise RolesError(n, full, "unknown key (keys: files, names, keep, mode)")
        s["secret_env"] = {k: v for k, (v, _) in doc["secret_env"].items()}
    if "secret_env_give" in doc:
        t = doc["secret_env_give"]
        for k, (v, n) in t.items():
            full = "secret_env_give.%s" % k
            if k[:1] not in ("~", "/") and k != "default" and k not in ROLES + ("probe",):
                raise RolesError(n, full, "a role (%s), default, or a folder from ~ or /" % ", ".join(ROLES + ("probe",)))
            if not isinstance(v, list) or not all(isinstance(x, str) and _ENV_NAME.match(x) for x in v):
                raise RolesError(n, full, "a list of variable names, e.g. [\"ACME_API_KEY\"]")
        s["secret_env_give"] = {k: v for k, (v, _) in t.items()}


def _validate_cost_keys(top, s):
    """issue #147: the cost-mode top-level keys."""
    k = "cost_worker_top_model_min_complexity"
    if k in top:
        v, n = top[k]
        if not _is_int(v) or not 1 <= v <= 10:
            raise RolesError(n, k, "a whole number from 1 to 10 (a worker goal this complex gets the top model)")
        s[k] = v
    k = "cost_fresh_context_tokens"
    if k in top:
        v, n = top[k]
        if not _is_int(v) or v < 1000:
            raise RolesError(n, k, "a whole number of tokens, at least 1000")
        s[k] = v
    k = "cost_cap"
    if k in top:
        v, n = top[k]
        if not (_is_int(v) or isinstance(v, float)) or v <= 0:
            raise RolesError(n, k, "a number above 0 (today's soft spend cap, in cost_source's units)")
        s[k] = v
    k = "cost_source"
    if k in top:
        v, n = top[k]
        if not isinstance(v, str) or not v.strip():
            raise RolesError(n, k, "the command that prints today's spend, as a non-empty string")
        s[k] = v


def _validate_night_keys(top, s):
    """issue #269: fleet night's top-level keys; issue #374: account_dialog; issue #378: limit_resume; issue #784:
    resume_dialog; issue #644:
    deska_burn_pane (issue #659: deska_info_pane, its new name, and info_pieces_off); issue #647: tmux_prefix2; issue
    #796: tmux_ctrl_z; issue #855: tmux_rgb; issue #726: info_pane_tint; issue #898: info_lane_order;
    issue #976: artifact_tool; issue #1093: decide_was_this_you; issue #1071: tmux_mouse, claude_fullscreen;
    issue #1099: claude_background_ms, claude_background_tasks; issue #1110: pr_merge_check;
    issue #1195: reground_check; issue #1130: lean_probe."""
    k = "tmux_prefix2"
    if k in top:
        v, n = top[k]
        if v not in ("`", "off"):
            raise RolesError(n, k, "` or off (the fleet tmux server's second prefix: backtick, or none from the kit)")
        s[k] = v
    k = "tmux_ctrl_z"  # issue #796
    if k in top:
        v, n = top[k]
        if v not in ("block", "off"):
            raise RolesError(n, k, "block or off (Ctrl+Z off in fleet panes, prefix + Ctrl+Z sends it; or no binding)")
        s[k] = v
    k = "artifact_tool"  # issue #976
    if k in top:
        v, n = top[k]
        if v not in ("on", "off"):
            raise RolesError(n, k, "on or off (Claude lanes and desks load the Artifact tool, or start without it)")
        s[k] = v
    k = "decide_was_this_you"  # issue #1093
    if k in top:
        v, n = top[k]
        if v not in ("on", "off"):
            raise RolesError(n, k, "on or off (DECIDE asks once, was this you?, in one more doubtful case, or not)")
        s[k] = v
    k = "pr_merge_check"  # issue #1110
    if k in top:
        v, n = top[k]
        if v not in ("on", "off"):
            raise RolesError(n, k, "on or off (a PR lane needs your grant for a PR before it merges it, or no check)")
        s[k] = v
    k = "reground_check"  # issue #1195
    if k in top:
        v, n = top[k]
        if v not in ("on", "off"):
            raise RolesError(n, k, "on or off (INBOX, AUTH and OUTBOX need a fleet reground of the last hour to open a "
                                   "call with a rec, or no check)")
        s[k] = v
    k = "tmux_mouse"  # issue #1071
    if k in top:
        v, n = top[k]
        if v not in ("on", "off", "keep"):
            raise RolesError(n, k, "on, off or keep (tmux's mouse option on the fleet server; keep: the kit leaves it alone)")
        s[k] = v
    k = "claude_fullscreen"  # issue #1071
    if k in top:
        v, n = top[k]
        if v not in ("on", "off"):
            raise RolesError(n, k, "on or off (Claude lanes and desks start in Claude Code's fullscreen mode, or as your "
                                   "own Claude settings say)")
        s[k] = v
    k = "claude_background_ms"  # issue #1099; Claude Code takes no less than 2000
    if k in top:
        v, n = top[k]
        if v != "off" and (isinstance(v, bool) or not isinstance(v, int) or v < 2000):
            raise RolesError(n, k, "whole milliseconds, 2000 or more, or \"off\" (a Claude lane moves a longer shell "
                                   "command to the background; off: as your own Claude settings say)")
        s[k] = v
    k = "claude_background_tasks"  # issue #1099
    if k in top:
        v, n = top[k]
        if v not in ("on", "off"):
            raise RolesError(n, k, "on or off (a Claude lane moves a long subagent to the background, or as your own "
                                   "Claude settings say)")
        s[k] = v
    k = "lean_probe"  # issue #1130
    if k in top:
        v, n = top[k]
        if v not in ("on", "off"):
            raise RolesError(n, k, "on or off (probes start on short rules instead of the home files, or with all of them)")
        s[k] = v
    k = "tmux_rgb"  # issue #855
    if k in top:
        v, n = top[k]
        if v not in ("on", "off"):
            raise RolesError(n, k, "on or off (terminal-features xterm-256color:RGB on the fleet server: 24-bit color "
                                   "for mosh and Blink viewers; or none from the kit)")
        s[k] = v
    for k in ("deska_burn_pane", "deska_info_pane"):  # issue #659: the info pane's key; the burn pane's is its alias
        if k in top:
            v, n = top[k]
            if v not in ("off", "on"):
                raise RolesError(n, k, "off or on (the info pane takes ROUTE's place in deskA, ROUTE its own window)")
            s[k] = v
    if "deska_info_pane" in s or "deska_burn_pane" in s:
        s["deska_info_pane"] = s["deska_burn_pane"] = s.get("deska_info_pane", s.get("deska_burn_pane"))
    k = "info_pane_tint"
    if k in top:
        v, n = top[k]
        t = tint_value(v)
        if t is None:
            raise RolesError(n, k, "a tmux colour: a name (blue, brightblack), colourN (0-255) or \"#rrggbb\" in quotes, "
                                   "or off/none (the info pane's focus background; kit default %s)"
                             % KIT_TOP["info_pane_tint"])
        s[k] = t
    k = "info_lane_order"  # issue #898
    if k in top:
        v, n = top[k]
        if v not in ("waiting-first", "working-first"):
            raise RolesError(n, k, "waiting-first or working-first (which lanes lead the info pane's view 1: WAITING ON "
                                   "SOMEONE, or the working ones)")
        s[k] = v
    k = "info_pieces_off"
    if k in top:
        v, n = top[k]
        import fleet_info_pieces
        if not isinstance(v, list) or not all(isinstance(x, str) for x in v):
            raise RolesError(n, k, "a list of info pane pieces, e.g. [\"sandbox\", \"accounts\"]")
        bad = [x for x in v if x not in fleet_info_pieces.ALL]
        if bad:
            raise RolesError(n, k, "unknown piece %s (pieces: %s)" % (bad[0], " ".join(fleet_info_pieces.ALL)))
        s[k] = list(v)
    k = "limit_resume"
    if k in top:
        v, n = top[k]
        if v not in ("off", "on"):
            raise RolesError(n, k, "off or on (lanes that stopped on Claude's usage limit go on by themselves)")
        s[k] = v
    k = "account_rollover"  # issue #862
    if k in top:
        v, n = top[k]
        if v not in ("off", "dry-run", "on"):
            raise RolesError(n, k, "off, dry-run or on (move the fleet to the next Claude account before the limit)")
        s[k] = v
    k = "account_rollover_at"
    if k in top:
        v, n = top[k]
        if isinstance(v, bool) or not isinstance(v, int) or not 50 <= v <= 100:
            raise RolesError(n, k, "a whole percent from 50 to 100 (the active account's share that starts a rollover)")
        s[k] = v
    k = "resume_dialog"
    if k in top:
        v, n = top[k]
        if v not in ("full", "off"):
            raise RolesError(n, k, "full or off (what the kit picks at Claude's resume-size dialog: Resume full session "
                                   "as-is, or nothing)")
        s[k] = v
    k = "account_dialog"
    if k in top:
        v, n = top[k]
        if v not in ("off", "fresh", "copy", "continue"):
            raise RolesError(n, k, "off, fresh, copy or continue (what the kit does at Claude's account dialog)")
        s[k] = v
    k = "night_desks"
    if k in top:
        v, n = top[k]
        if not isinstance(v, list) or not all(isinstance(x, str) for x in v):
            raise RolesError(n, k, "a list of desk names, e.g. [\"OUTBOX\", \"INBOX\"]")
        up = [x.upper() for x in v]
        for x in up:
            if x not in DESKS:
                raise RolesError(n, k, "unknown desk %s (desks: %s)" % (x, " ".join(DESKS)))
            if x in NIGHT_NEVER:
                raise RolesError(n, k, "%s is never a night desk (ROUTE, DECIDE and AUTH stay up)" % x)
        if len(set(up)) != len(up):
            raise RolesError(n, k, "a desk is listed twice")
        s[k] = up
    k = "night_lane_idle"
    if k in top:
        v, n = top[k]
        if not duration_secs(v):
            raise RolesError(n, k, "a duration such as \"15m\", \"1h\" (a pr-loop lane quiet this long is parked)")
        s[k] = v


def agy_tier(model):
    """The effort an agy model id ends in (gemini-4-carbon-medium -> medium), or None (gemini-4-carbon)."""
    t = (model or "").rsplit("-", 1)
    return t[1] if len(t) == 2 and t[1] in _KIRO_AGY_EFFORT else None


def _check_effort(cli, v, n, key):
    if not isinstance(v, str) or not _EFFORT.fullmatch(v):
        raise RolesError(n, key, 'an effort level such as "medium"')
    if cli in ("kiro", "agy") and v not in _KIRO_AGY_EFFORT:
        raise RolesError(n, key, "one of %s" % ", ".join(_KIRO_AGY_EFFORT))


def _validate_cli_tables(doc, s):
    """[model.CLI] and [effort.CLI]: per-role values for one CLI."""
    for name in CLI_TABLES:
        if name not in doc:
            continue
        setting, cli = name.split(".")
        t = doc[name]
        if cli in doc.get(setting, {}):
            raise RolesError(doc[setting][cli][1], "%s.%s" % (setting, cli),
                             "set it here or in [%s] (its default key), not both" % name)
        _role_keys(t, name, MODEL_ROLES)
        for k, (v, n) in t.items():
            if setting == "effort":
                _check_effort(cli, v, n, "%s.%s" % (name, k))
            elif not isinstance(v, str) or not _MODEL.match(v):
                raise RolesError(n, "%s.%s" % (name, k), "a model name")
        s[name] = {k: v for k, (v, _) in t.items()}


def _check_agy_tiers(doc, s):
    """agy refuses a model id that ends in one effort next to a different --effort, so the file may not pair them."""
    def line(setting, role):
        t = doc.get("%s.agy" % setting, {})
        return (t.get(role) or t.get("default") or doc.get(setting, {}).get("agy") or (None, 0))[1]
    for role in MODEL_ROLES:
        model, effort = _cli_value(s, "model", role, "agy"), _cli_value(s, "effort", role, "agy")
        if effort and agy_tier(model) not in (None, effort):
            raise RolesError(line("effort", role), "effort.agy",
                             "%s would get effort %s with model %s (line %d), which agy refuses; use the same effort "
                             "or a model id without one" % (role, effort, model, line("model", role)))


def _validate_compact(doc, s):
    """Q844: [compact] and [compact.CLI] hold threshold, a whole token count; [compact] also a standing desk's own (#1230). The value each CLI ends up
    with must clear that CLI's floor (Claude: 67000, whose window of 100000 is Claude Code's own minimum), so a low
    [compact] needs a [compact.claude] of its own."""
    for name in ("compact",) + COMPACT_TABLES:
        if name not in doc:
            continue
        for k, (v, n) in doc[name].items():
            if name == "compact" and k in CLI_DESK_ROLES:
                if not _is_int(v) or not COMPACT_DESK_MIN <= v <= COMPACT_DESK_MAX:
                    raise RolesError(n, "%s.%s" % (name, k), "a whole number of tokens from %d to %d (e.g. 250000)"
                                     % (COMPACT_DESK_MIN, COMPACT_DESK_MAX))
                continue
            if k not in COMPACT_KEYS:
                why = ""
                if name == "compact":
                    why = ("; only a standing desk can have a limit of its own here (%s), a worker lane can't"
                           % ", ".join(CLI_DESK_ROLES))
                elif k in CLI_DESK_ROLES:
                    why = "; a desk's own limit goes in [compact]"
                raise RolesError(n, "%s.%s" % (name, k), "unknown key (%s)%s" % (", ".join(COMPACT_KEYS), why))
            if not _is_int(v) or v < COMPACT_MIN:
                raise RolesError(n, "%s.%s" % (name, k), "a whole number of tokens, at least %d (e.g. 200000)"
                                 % COMPACT_MIN)
        s[name] = {k: v for k, (v, _) in doc[name].items()}
    for cli, floor in sorted(CLI_COMPACT_MIN.items()):
        name = "compact.%s" % cli if "threshold" in doc.get("compact.%s" % cli, {}) else "compact"
        v, n = doc.get(name, {}).get("threshold", (None, 0))
        if v is not None and v < floor:
            raise RolesError(n, "%s.threshold" % name, "%s needs at least %d; %s" % (
                cli, floor, "raise it" if name != "compact" else "raise it or add [compact.%s] threshold" % cli))


def _lan_entry_ok(x):
    """issue #765: a [local_models] lan entry is a private IP or CIDR, or an exact host name (never a public range)."""
    import ipaddress
    try:
        return ipaddress.ip_network(x, strict=False).is_private
    except ValueError:
        return bool(_LAN_HOST.match(x)) and not re.match(r"^[0-9.]+$", x)


def _validate_local_models(doc, s):
    """issue #760: [local_models] keys, each checked on its own so one bad key costs only itself."""
    if "local_models" not in doc:
        return
    t = doc["local_models"]
    for k, (v, n) in t.items():
        key = "local_models.%s" % k
        if k not in LOCAL_MODEL_KEYS:
            raise RolesError(n, key, "unknown key (%s)" % ", ".join(LOCAL_MODEL_KEYS))
        if k == "enabled" and not isinstance(v, bool):
            raise RolesError(n, key, "true or false (kit default false)")
        if k == "endpoint" and not (isinstance(v, str) and re.match(r"^https?://[^\s]+$", v)):
            raise RolesError(n, key, "an http(s) base URL of an OpenAI-compatible server, e.g. \"http://127.0.0.1:8090/v1\"")
        if k == "default" and not (isinstance(v, str) and _LOCAL_NAME.match(v)):
            raise RolesError(n, key, "a model name the endpoint serves, e.g. \"local-a\"")
        if k == "models" and not (isinstance(v, list) and v and all(isinstance(x, str) and _LOCAL_NAME.match(x) for x in v)):
            raise RolesError(n, key, "a list of model names, e.g. [\"local-a\", \"local-b\"]")
        if k == "window" and not (_is_int(v) and v >= 16000):
            raise RolesError(n, key, "the server's context window in whole tokens, at least 16000")
        if k == "context_cap" and not (v == "auto" or (_is_int(v) and COMPACT_MIN <= v <= COMPACT_CAP)):
            raise RolesError(n, key, "\"auto\" or whole tokens from %d to %d (kit default %d)"
                             % (COMPACT_MIN, COMPACT_CAP, LOCAL_KIT_CAP))
        if k == "api_key_env" and not (isinstance(v, str) and _ENV_NAME.match(v)):
            raise RolesError(n, key, "the name of an env var holding the key (never the key itself)")
        if k == "mcp" and not (isinstance(v, list) and all(isinstance(x, str) and _LOCAL_NAME.match(x) for x in v)):
            raise RolesError(n, key, "a list of your OpenCode MCP server names a local lane keeps on, e.g. [\"tools\"] "
                             "(kit default []: only the fleet server)")
        if k == "skills" and not isinstance(v, bool):
            raise RolesError(n, key, "true or false (kit default false: no skills listing on a local lane)")
        if k == "lan" and not (isinstance(v, list) and v and all(isinstance(x, str) and _lan_entry_ok(x) for x in v)):
            raise RolesError(n, key, "a list of private CIDRs or exact host names a non-loopback endpoint may name, "
                             "e.g. [\"192.168.1.0/24\", \"gw.local\"] (public ranges are refused, #765)")
        if k == "api_key_from" and not (isinstance(v, str) and _KEY_FROM.match(v)):
            raise RolesError(n, key, "\"ferry-client\" (the ferry client profile's per-device api_key) or "
                             "\"keychain:SERVICE\" (#765); never the key itself")
    s["local_models"] = {k: v for k, (v, _) in t.items()}


def _is_num(v):
    return isinstance(v, (int, float)) and not isinstance(v, bool) and v == v and v not in (float("inf"), float("-inf"))


def _validate_burn(doc, s):
    """issue #915: [burn] keys, each checked on its own so one bad key costs only itself (the kit default stays)."""
    if "burn" not in doc:
        return
    for k, (v, n) in doc["burn"].items():
        key = "burn.%s" % k
        if k not in BURN_KEYS:
            raise RolesError(n, key, "unknown key (%s)" % ", ".join(BURN_KEYS))
        if k == "dollars" and not isinstance(v, bool):
            raise RolesError(n, key, "true or false (kit default false: fleet burn shows tokens only)")
        if k == "price_multiplier" and not (_is_num(v) and v > 0):
            raise RolesError(n, key, "a number above 0, list price times this (kit default 1.0)")
        if k == "daily_cap_usd" and not (_is_num(v) and v >= 0):
            raise RolesError(n, key, "dollars, 0 or more; 0 is no cap line (kit default 0)")
    s["burn"] = {k: v for k, (v, _) in doc["burn"].items()}


def burn_settings(settings=None):
    """issue #915: the resolved [burn] keys over KIT_BURN. Reads the file quietly: fleet burn's output with the setting
    off stays what it was, with no new stderr line."""
    s = load(warn=False)[0] if settings is None else settings
    out = dict(KIT_BURN)
    out.update(s.get("burn") or {})
    return out


def _validate_compact_loop(doc, s):
    """issues #975, #982: [compact_loop] limit (from 2) and repeats (from 3), whole numbers, 0 for off."""
    if "compact_loop" not in doc:
        return
    for k, (v, n) in doc["compact_loop"].items():
        if k not in COMPACT_LOOP_KEYS:
            raise RolesError(n, "compact_loop.%s" % k, "unknown key (%s)" % ", ".join(COMPACT_LOOP_KEYS))
        kit, least, unit = COMPACT_LOOP_KEYS[k]
        if not _is_int(v) or (v != 0 and v < least):
            raise RolesError(n, "compact_loop.%s" % k, "a whole number of %s, at least %d, or 0 for off (kit default %d)"
                             % (unit, least, kit))
    s["compact_loop"] = {k: v for k, (v, _) in doc["compact_loop"].items()}


def compact_loop_limit(settings=None, key="limit"):
    """issues #975, #982: the resolved [compact_loop] limit (or repeats); 0 is off."""
    s = load(warn=False)[0] if settings is None else settings
    return (s.get("compact_loop") or {}).get(key, COMPACT_LOOP_KEYS[key][0])


def _validate_idle_compact(doc, s):
    """issue #1062: [idle_compact] ROLE = a duration from 5m to 55m, or "off"; [idle_compact_min_context] ROLE|default = tokens."""
    if "idle_compact" in doc:
        t = doc["idle_compact"]
        _role_keys(t, "idle_compact", ROLES)
        if "default" in t:  # each role is switched on by name
            raise RolesError(t["default"][1], "idle_compact.default", "a role name (there is no default: name each role)")
        for k, (v, n) in t.items():
            if v != "off" and not IDLE_COMPACT_LEAST <= (duration_secs(v) or 0) <= IDLE_COMPACT_MOST:
                raise RolesError(n, "idle_compact.%s" % k, "a duration from 5m to 55m (50m is a good one; a prompt cache is "
                                 "gone after an hour at best, and a compact after that costs more than it saves) or \"off\"")
        s["idle_compact"] = {k: v for k, (v, _) in t.items()}
    if "idle_compact_min_context" in doc:
        t = doc["idle_compact_min_context"]
        _role_keys(t, "idle_compact_min_context", ROLES + ("default",))
        for k, (v, n) in t.items():
            if not _is_int(v) or v < COMPACT_MIN:
                raise RolesError(n, "idle_compact_min_context.%s" % k, "a whole number of tokens, at least %d" % COMPACT_MIN)
        s["idle_compact_min_context"] = {k: v for k, (v, _) in t.items()}


def idle_compact(role, settings=None):
    """issue #1062: (idle seconds, smallest context) for ROLE, or None: off. There is no kit default and no `default`
    key for the time, so only a role the file names is ever compacted."""
    s = load(warn=False)[0] if settings is None else settings
    after = duration_secs((s.get("idle_compact") or {}).get(role) or "off")
    if not after:
        return None
    least = s.get("idle_compact_min_context") or {}
    return after, least.get(role, least.get("default", KIT_IDLE_COMPACT_CONTEXT))


def idle_compact_roles(settings=None):
    """The roles [idle_compact] turns on. Empty with no file, no table or only "off"."""
    s = load(warn=False)[0] if settings is None else settings
    return [r for r in (s.get("idle_compact") or {}) if idle_compact(r, s)]


def _validate_keep_warm(doc, s):
    """issue #1076: [keep_warm] ROLE = a duration from 5m to 55m, or "off"; [keep_warm_turns] ROLE|default = 1 to 24."""
    if "keep_warm" in doc:
        t = doc["keep_warm"]
        _role_keys(t, "keep_warm", ROLES)
        if "default" in t:  # each role is switched on by name
            raise RolesError(t["default"][1], "keep_warm.default", "a role name (there is no default: name each role)")
        for k, (v, n) in t.items():
            if v != "off" and not KEEP_WARM_LEAST <= (duration_secs(v) or 0) <= KEEP_WARM_MOST:
                raise RolesError(n, "keep_warm.%s" % k, "a duration from 5m to 55m (50m is a good one; the cache is gone "
                                 "after an hour) or \"off\"")
        s["keep_warm"] = {k: v for k, (v, _) in t.items()}
    if "keep_warm_turns" in doc:
        t = doc["keep_warm_turns"]
        _role_keys(t, "keep_warm_turns", ROLES + ("default",))
        for k, (v, n) in t.items():
            if not _is_int(v) or not 1 <= v <= KEEP_WARM_TURNS_MOST:
                for r, (_, at) in (doc.get("keep_warm") or {}).items():
                    if k in (r, "default"):  # a bad count switches the role off, it does not fall back to the kit's
                        raise RolesError(at, "keep_warm.%s" % r, "a good keep_warm_turns.%s with it (off until then)" % k)
                raise RolesError(n, "keep_warm_turns.%s" % k, "a whole number from 1 to %d" % KEEP_WARM_TURNS_MOST)
        s["keep_warm_turns"] = {k: v for k, (v, _) in t.items()}


def keep_warm(role, settings=None):
    """issue #1076: (idle seconds, most in a row) for ROLE, or None: off. Only a role the file names is ever on."""
    s = load(warn=False)[0] if settings is None else settings
    after = duration_secs((s.get("keep_warm") or {}).get(role) or "off")
    if not after:
        return None
    most = s.get("keep_warm_turns") or {}
    return after, most.get(role, most.get("default", KIT_KEEP_WARM_TURNS[role == "worker"]))


def keep_warm_roles(settings=None):
    """The roles [keep_warm] turns on. Empty with no file, no table or only "off"."""
    s = load(warn=False)[0] if settings is None else settings
    return [r for r in (s.get("keep_warm") or {}) if keep_warm(r, s)]


def compact_file_threshold(cli=None, settings=None):
    """The raw roles.toml value for CLI ([compact.CLI], else [compact]), uncapped, or None."""
    s = load()[0] if settings is None else settings
    if cli and "threshold" in (s.get("compact.%s" % cli) or {}):
        return s["compact.%s" % cli]["threshold"]
    if "threshold" in (s.get("compact") or {}):
        return s["compact"]["threshold"]
    return None


def compact_threshold(cli=None, settings=None):
    """(tokens, source): [compact.CLI] threshold, else [compact] threshold (source file), capped at COMPACT_CAP
    (Q996), else the kit default: 175000 (issue #700, Q998), 200000 on Claude (#1099)."""
    v = compact_file_threshold(cli, settings)
    if v is not None:
        return min(v, COMPACT_CAP), "file"
    return KIT_CLI_COMPACT_THRESHOLD.get(cli, KIT_COMPACT_THRESHOLD), "kit"


def desk_compact(role, settings=None):
    """issue #1230: [compact] ROLE, a standing desk's own limit, or None. Who gets it: fleet_compact_desk.limit()."""
    s = load()[0] if settings is None else settings
    return (s.get("compact") or {}).get(role) if role in CLI_DESK_ROLES else None


def compact_cap_warning(cli=None, settings=None):
    """The stderr line for a roles.toml threshold above COMPACT_CAP, or ""."""
    v = compact_file_threshold(cli, settings)
    if v is None or v <= COMPACT_CAP:
        return ""
    return ("fleet roles: compact threshold %d for %s is above the %d cap; %s lanes compact at %d (#700)\n"
            % (v, cli or "every CLI", COMPACT_CAP, cli or "kit-launched", COMPACT_CAP))


def claude_compact_window(settings=None):
    """issue #603: the window a Claude launch exports, the Claude threshold plus Claude Code's autocompact buffer."""
    return compact_threshold("claude", settings=settings)[0] + CLAUDE_AUTOCOMPACT_BUFFER


def validate(doc):
    """The checked settings dict, or RolesError naming the first bad line and key."""
    s = {}
    top = doc.get("top", {})
    for k, (v, n) in top.items():
        if k not in TOP:
            raise RolesError(n, k, "unknown key (top-level keys: %s; tables: %s)" % (", ".join(TOP), ", ".join(TABLES)))
    if "desks" in top:
        v, n = top["desks"]
        if not isinstance(v, list) or not all(isinstance(x, str) for x in v):
            raise RolesError(n, "desks", "a list of desk names, e.g. [\"ROUTE\", \"DECIDE\", \"AUTH\"]")
        up = [x.upper() for x in v]
        for x in up:
            if x not in DESKS:
                raise RolesError(n, "desks", "unknown desk %s (desks: %s)" % (x, " ".join(DESKS)))
        if len(set(up)) != len(up):
            raise RolesError(n, "desks", "a desk is listed twice")
        for r in REQUIRED_DESKS:
            if r not in up:
                raise RolesError(n, "desks", "%s is required (ROUTE and DECIDE are always up)" % r)
        s["desks"] = [d for d in DESKS if d in up]
    if "cost_tag" in top:
        v, n = top["cost_tag"]
        if not isinstance(v, str) or not v.strip() or not re.match(r"^[A-Za-z0-9._:/#-]+$", v):
            raise RolesError(n, "cost_tag", "a non-empty tag of letters, digits and ._:/#- (no spaces)")
        s["cost_tag"] = v
    _validate_cost_keys(top, s)
    _validate_night_keys(top, s)
    if "model" in doc:
        t = doc["model"]
        _role_keys(t, "model", MODEL_ROLES + CLIS)
        for k, (v, n) in t.items():
            if not isinstance(v, str) or not _MODEL.match(v):
                raise RolesError(n, "model.%s" % k, "a model name such as \"sonnet\"")
        s["model"] = {k: v for k, (v, _) in t.items()}
    if "effort" in doc:
        t = doc["effort"]
        for k, (v, n) in t.items():
            if k not in CLIS:
                raise RolesError(n, "effort.%s" % k, "one of %s" % ", ".join(CLIS))
            if k not in EFFORT_CLIS:
                raise RolesError(n, "effort.%s" % k, "%s does not support a launch effort setting" % k)
            _check_effort(k, v, n, "effort.%s" % k)
        s["effort"] = {k: v for k, (v, _) in t.items()}
    _validate_cli_tables(doc, s)
    _check_agy_tiers(doc, s)
    _validate_compact(doc, s)
    _validate_local_models(doc, s)
    _validate_burn(doc, s)
    _validate_compact_loop(doc, s)
    _validate_idle_compact(doc, s)
    _validate_keep_warm(doc, s)
    if "wake" in doc:
        t = doc["wake"]
        _role_keys(t, "wake", ROLES)
        for k, (v, n) in t.items():
            ok = isinstance(v, str) and (v == "event" or v == "expiry" or
                                          (v.startswith("cron:") and duration_secs(v[5:])))
            if not ok:
                raise RolesError(n, "wake.%s" % k, "event, cron:<duration> (e.g. cron:30m) or expiry")
            if v == "expiry" and k != "auth":
                raise RolesError(n, "wake.%s" % k, "expiry is for auth only (it wakes AUTH before a sign-in lapses)")
        s["wake"] = {k: v for k, (v, _) in t.items()}
    if "idle_park" in doc:
        t = doc["idle_park"]
        for k, (v, n) in t.items():
            if k in NEVER_PARKED:
                raise RolesError(n, "idle_park.%s" % k, "%s is never parked (%s)" % (k.upper(), NEVER_PARKED[k]))
            if k == "worker":
                raise RolesError(n, "idle_park.worker", "workers park by their goal (fleet tick), not by idle_park")
        _role_keys(t, "idle_park", PARKABLE)
        for k, (v, n) in t.items():
            if not (v == "off" or duration_secs(v)):
                raise RolesError(n, "idle_park.%s" % k, "a duration (15m, 2h, 1d) or \"off\"")
        s["idle_park"] = {k: v for k, (v, _) in t.items()}
    if "register_renew" in doc:
        t = doc["register_renew"]
        for k, (v, n) in t.items():
            if k not in ("every", "run", "timeout"):
                raise RolesError(n, "register_renew.%s" % k, "unknown key (every, run, timeout)")
            if k in ("every", "timeout") and not duration_secs(v):
                raise RolesError(n, "register_renew.%s" % k, "a duration such as 30m")
            if k == "run" and (not isinstance(v, str) or not v.strip()):
                raise RolesError(n, "register_renew.run", "the command to run, as a string")
        if "every" not in t or "run" not in t:
            n = min([x[1] for x in t.values()] or [0])
            raise RolesError(n, "register_renew", "needs both every and run")
        s["register_renew"] = {k: v for k, (v, _) in t.items()}
    if "cache" in doc:
        t = doc["cache"]
        for k, (v, n) in t.items():
            if k not in CACHE_KEYS:
                raise RolesError(n, "cache.%s" % k, "unknown key (keys: %s)" % ", ".join(CACHE_KEYS))
            if v not in CACHE_TTLS:
                raise RolesError(n, "cache.%s" % k, "\"5m\", \"1h\" or \"auto\" (Claude Code takes only 5m or 1h)")
        s["cache"] = {k: v for k, (v, _) in t.items()}
    if "mcp_deny" in doc:
        t = doc["mcp_deny"]
        _role_keys(t, "mcp_deny", ROLES + ("probe",))
        for k, (v, n) in t.items():
            if not isinstance(v, list) or not all(isinstance(x, str) and _MCP_NAME.match(x) for x in v):
                raise RolesError(n, "mcp_deny.%s" % k, "a list of MCP server names, e.g. [\"oss-search\"]")
            for x in v:
                if x in MCP_KEEP:
                    raise RolesError(n, "mcp_deny.%s" % k, "%s is the fleet's own server (the mesh); it stays on" % x)
        s["mcp_deny"] = {k: v for k, (v, _) in t.items()}
    _validate_secret_env(doc, s)
    if "keep_tools" in doc:
        t = doc["keep_tools"]
        _role_keys(t, "keep_tools", KEEP_TOOLS_ROLES)
        for k, (v, n) in t.items():
            if not isinstance(v, list) or not all(x in KEEP_TOOLS for x in v):
                raise RolesError(n, "keep_tools.%s" % k, "a list of %s" % ", ".join(KEEP_TOOLS))
        s["keep_tools"] = {k: v for k, (v, _) in t.items()}
    if "cli" in doc:
        t = doc["cli"]
        for k, (v, n) in t.items():
            if k not in CLI_ROLES:
                raise RolesError(n, "cli.%s" % k, "unknown key (keys: %s)" % ", ".join(CLI_ROLES))
            if v not in CLIS:
                raise RolesError(n, "cli.%s" % k, "one of %s" % ", ".join(CLIS))
        s["cli"] = {k: v for k, (v, _) in t.items()}
    return s


def _drop(doc, e):
    """Issue #676: take the entry (or table) a RolesError names out of a parsed doc. True when something went."""
    entries = [(t, k, n, k if t == "top" else "%s.%s" % (t, k)) for t, kv in doc.items() for k, (_, n) in kv.items()]
    tname = e.key[1:-1] if e.key.startswith("[") and e.key.endswith("]") else e.key
    def entry(match):
        for t, k, n, full in entries:
            if match(n, full):
                del doc[t][k]
                return True
        return False
    if entry(lambda n, full: n == e.line and full == e.key):
        return True
    in_line = lambda n, full: n == e.line and full.startswith(tname + ".")
    # a bare table ([register_renew] needs both every and run) goes whole; a dotted one ([effort.agy]) only the line
    if "." in tname and entry(in_line):
        return True
    if tname != "top" and tname in doc:
        del doc[tname]
        return True
    return entry(in_line) or entry(lambda n, full: full == e.key) or entry(lambda n, full: n == e.line)


def validate_lenient(doc):
    """(settings, findings): validate() over DOC with each bad key dropped in turn (issue #676), so one bad key costs
    only itself. findings is every RolesError, in the order found."""
    findings = []
    for _ in range(sum(len(t) for t in doc.values()) + len(doc) + 1):
        try:
            return validate(doc), findings
        except RolesError as e:
            findings.append(e)
            if not _drop(doc, e):
                break
    return {}, findings  # nothing left to drop and still bad: the kit defaults, as before


def read(text):
    """(settings, findings, doc): the lenient parse then the lenient check of one file's text."""
    findings = []
    doc = parse(text, findings)
    s, more = validate_lenient(doc)
    findings = sorted(findings + more, key=lambda e: e.line)
    return s, findings, doc


_WARNED = []


def load(warn=True):
    """(settings, path, error): settings {} when there is no file or it can't be read. A bad key or line drops only
    itself (issue #676): settings keeps every valid one, and error names each bad one ("; " between them)."""
    p = path()
    try:
        with open(p) as f:
            text = f.read()
    except FileNotFoundError:
        return {}, p, None
    except (OSError, UnicodeDecodeError) as e:  # not UTF-8 is a bad file too: warn, kit defaults
        err = "can't read: %s" % e
        if warn and not _WARNED:
            _WARNED.append(1)
            sys.stderr.write("fleet: %s: %s; using the kit defaults (fleet roles check)\n" % (p, err))
        return {}, p, err
    s, findings, _ = read(text)
    if not findings:
        return s, p, None
    err = "; ".join(str(e) for e in findings)
    if warn and not _WARNED:
        _WARNED.append(1)
        sys.stderr.write("fleet: %s: WARN %d bad %s ignored, the rest of the file applies (fleet roles check): %s\n"
                         % (p, len(findings), "key" if len(findings) == 1 else "keys", err))
    return s, p, err


# ---- resolution ----------------------------------------------------------------------------------------------------

def _per_role(s, setting, role):
    t = s.get(setting) or {}
    if role in t:
        return t[role]
    if "default" in t and not (setting == "idle_park" and role not in PARKABLE):
        if setting == "wake" and t["default"] == "expiry" and role != "auth":
            return None
        return t["default"]
    return None


def mcp_deny(role, settings=None):
    """Issue #920: the MCP server names [mcp_deny] leaves out of ROLE's lanes (role key, else default), [] when
    none. Deduped, file order kept."""
    s = load(warn=False)[0] if settings is None else settings
    v = _per_role(s, "mcp_deny", role) or []
    return list(dict.fromkeys(v))


def keep_tools(role, settings=None):
    """Issue #920: what [keep_tools] brings back for a Claude desk (its key, else default), [] when none."""
    s = load(warn=False)[0] if settings is None else settings
    return list(dict.fromkeys(_per_role(s, "keep_tools", role) or [])) if role in KEEP_TOOLS_ROLES else []


STRICT_ROLES = ("worker", "probe")
STRICT_KEEP = MCP_KEEP + ("fleet-probe",)  # the fleet's own servers, in any spelling
_MENTIONS_DENY = re.compile(r"mcp[^A-Za-z0-9]*deny", re.I)
# Not allowed in the file at all: control characters (a UTF-16 file is full of them), and what str.splitlines takes for
# the end of a line where TOML doesn't.
_ODD_CHARS = re.compile("[\x00-\x08\x0b\x0c\x0e-\x1f\x7f-\x9f\u2028\u2029]|\r(?!\n)")
_QUOTED = re.compile(r'"(?:[^"\\]|\\.)*"|' + r"'[^']*'")
# A line, its quoted strings emptied: `key = value`, where only one whole list has brackets.
_STRICT_LINE = re.compile(r'(?:[A-Za-z0-9_.-]+|"")\s*=(?:[^\[\]]*|\s*\[[^\[\]]*\])')


def norm_server(name):
    """Server names are compared like this: Claude and OpenCode both rewrite the odd characters of a name."""
    return re.sub(r"[^a-z0-9]", "_", name.lower())


class McpDenyError(Exception):
    """mcp_deny_strict can't vouch for the list. findings: the RolesErrors, or one string when the file can't be read."""

    def __init__(self, file, findings):
        self.file, self.findings = file, findings
        Exception.__init__(self, "\n".join(
            "%s:%s: key %s: %s" % (file, e.line, e.key, e.why) if isinstance(e, RolesError) else "%s: %s" % (file, e)
            for e in findings))


def _read_strict(p):
    """The text of roles.toml, "" when there is none. A link to nowhere is not "none": the human meant a file."""
    try:
        if stat.S_ISFIFO(os.stat(p).st_mode):
            raise McpDenyError(p, ["can't read: it is a pipe"])
        with open(p, encoding="utf-8", newline="") as f:
            return f.read()
    except FileNotFoundError:
        d = os.path.abspath(p)
        while d != os.path.dirname(d):
            if os.path.islink(d) and not os.path.exists(d):
                raise McpDenyError(p, ["can't read: %s is a link to a file that is gone" % d])
            d = os.path.dirname(d)
        return ""
    except (OSError, ValueError) as e:  # not UTF-8 is a ValueError
        raise McpDenyError(p, ["can't read: %s" % e])


def _about_keep_tools(value):
    """Does this list name something [keep_tools] takes? Then it is a mistake there, not [mcp_deny]'s list."""
    return any(x.strip(" \t\"'") in KEEP_TOOLS for x in value.strip("[] \t").split(","))


_KEY_NAMES = re.compile(r"\[[\s,]*(?:(?:\"[A-Z_][A-Z0-9_]*\"|'[A-Z_][A-Z0-9_]*')[\s,]*)+\]")


def _gives_keys(table, value):
    """Issue #1209: a row of [secret_env_give], whose keys are roles and folders, holding variable names. A list of anything
    else there may still be [mcp_deny]'s."""
    return table == "secret_env_give" and bool(_KEY_NAMES.fullmatch(value))


def _mcp_deny_findings(text, role=None):
    """(the raw [mcp_deny] table, every RolesError that could hide or change one of its entries).

    Its own check, not a filter over validate_lenient, which drops what it can't use. A bad header anywhere counts: its
    keys go nowhere, and it may be the misspelled [mcp_deny]. So does any line that is neither a header nor one whole
    `key = value`, any mention of the name outside its table, and any line that may be the table under a wrong name with
    no header: a dotted key, a `{...}` value, and above the first header a role's key or an unknown key with a list.
    Under another good table it is a worker's, a probe's or the default list that isn't about [keep_tools] tools: no
    table but these two takes a list per role."""
    odd = _ODD_CHARS.search(text)
    if odd:
        return {}, [RolesError(text.count("\n", 0, odd.start()) + 1, ascii(odd.group()),
                               "this character can't be in the file: it can hide a line")]
    found = []
    doc = parse(text, found)
    listed = doc.get("mcp_deny", {})
    # a stray `default` list hides nothing from a role with a list of its own; without a role, from any of the two
    has_deny = "default" in listed or all(r in listed for r in ((role,) if role else STRICT_ROLES))
    lines, table, bad = [_strip_comment(raw) for raw in text.splitlines()], None, []
    for n, s in enumerate(lines, 1):
        errors = [e for e in found if e.line == n]
        header = s.startswith("[")
        if header:
            table = None if errors else s.strip("[] \t")
        if errors and (header or table == "mcp_deny" or _MENTIONS_DENY.search(s)):
            bad += errors
        elif s and not header and ('"""' in s or "'''" in s or "\\" in s.split("=", 1)[0]
                                   or not _STRICT_LINE.fullmatch(_QUOTED.sub('""', s))):
            bad.append(RolesError(n, s, "not one whole `key = value` line, so it may be a broken table header"))
        elif s and not header:
            key, _, value = (x.strip() for x in s.partition("="))
            bare = key.strip("\"'")
            if _gives_keys(table, value):
                continue
            if "." in key or value.startswith("{") or (table is None and bare not in TOP and (
                    value.startswith("[") or bare in ROLES + ("probe", "default"))):
                bad.append(RolesError(n, key, "this may be a misspelled [mcp_deny]: the list goes in that table, one "
                                              "key per role"))
            elif table not in (None, "mcp_deny") and value.startswith("[") and value.strip("[], \t") and (
                    bare in STRICT_ROLES or (bare == "default" and not has_deny)) and not _about_keep_tools(value):
                bad.append(RolesError(n, "%s.%s" % (table, bare), "this may be [mcp_deny]'s list without its header: "
                                                                  "the list goes in that table, one key per role"))
    for t, keys in doc.items():
        for k, (_, n) in keys.items():
            if t != "mcp_deny" and _MENTIONS_DENY.search(k):
                bad.append(RolesError(n, k, "the list goes in a [mcp_deny] table, one key per role"))
    deny = doc.get("mcp_deny", {})
    keep = [norm_server(x) for x in STRICT_KEEP]
    for k, (v, n) in deny.items():
        if k not in ROLES + ("probe", "default"):
            why = "unknown role (roles: %s, or default)" % ", ".join(ROLES + ("probe",))
        elif not isinstance(v, list) or not all(
                isinstance(x, str) and _MCP_NAME.fullmatch(x) and not x.lower().startswith("mcp:") for x in v):
            why = "a list of MCP server names, e.g. [\"oss-search\"], without mcp: in front"
        elif any(norm_server(x) in keep for x in v):
            why = "the fleet's own server (the mesh) stays on"
        else:
            continue
        bad.append(RolesError(n, "mcp_deny.%s" % k, why))
    return deny, sorted(bad, key=lambda e: e.line)


def mcp_deny_strict(role):
    """mcp_deny for a worker or a probe that fails closed: McpDenyError when the file can't be read or parsed, or when a
    mistake could hide a [mcp_deny] entry. A mistake elsewhere in the file is not an error here."""
    if role not in STRICT_ROLES:
        raise ValueError("--strict is for %s" % " and ".join(STRICT_ROLES))
    p = path()
    text = _read_strict(p)
    try:
        deny, bad = _mcp_deny_findings(text, role)
    except ValueError as e:  # e.g. a number too long to read
        raise McpDenyError(p, ["can't read: %s" % e])
    if bad:
        raise McpDenyError(p, bad)
    return list(dict.fromkeys((deny.get(role) or deny.get("default") or ([], 0))[0]))


def _cli_value(s, setting, role, cli):
    """The file's model or effort for a role on one CLI: [SETTING.CLI] role, its default, then [SETTING] CLI."""
    return _per_role(s, "%s.%s" % (setting, cli), role) or (s.get(setting) or {}).get(cli)


# ---- cost mode (issue #147): is the preset on? -------------------------------------------------------------------

def state_dir():
    """$FLEET_STATE, else the same default as lib/fleet_mesh.py state_dir()."""
    s = os.environ.get("FLEET_STATE")
    if s:
        return s
    base = os.environ.get("XDG_STATE_HOME") or os.path.join(os.path.expanduser("~"), ".local", "state")
    return os.path.join(base, "fleet")


def cost_mode_path():
    return os.path.join(state_dir(), "cost-mode.json")


def parse_parts(words):
    """(parts tuple in COST_PARTS order, bad words). words: a list, or a comma/space string. "all" is every part;
    aliases idle-park and loops (= auto). An empty list gives the default set."""
    if isinstance(words, str):
        words = words.replace(",", " ").split()
    got, bad = set(), []
    for w in words or []:
        w = COST_PART_ALIASES.get(w.strip().lower(), w.strip().lower())
        if w == "all":
            got.update(COST_PARTS)
        elif w in COST_PARTS:
            got.add(w)
        elif w:
            bad.append(w)
    if not got and not bad:
        got = set(COST_DEFAULT_PARTS)
    return tuple(p for p in COST_PARTS if p in got), bad


def mode_parts(mode):
    """The parts a cost_mode() dict turns on (a hand-built dict without "parts" gets the default set)."""
    p = mode.get("parts") if isinstance(mode, dict) else None
    return tuple(p) if isinstance(p, (list, tuple)) else COST_DEFAULT_PARTS


def part_on(part, mode=None):
    """True when the cost mode is on and this part of it applies."""
    m = cost_mode() if mode is None else mode
    return bool(m.get("on")) and part in mode_parts(m)


def cost_mode():
    """{"on", "source", "since", "by", "parts"}: source "env" ($FLEET_COST_MODE on|off beats the file;
    $FLEET_COST_MODE_PARTS picks the parts), "state" ($FLEET_STATE/cost-mode.json) or "default" (neither: off).
    An unreadable or wrong-shaped file reads as off; a file without a valid parts list reads as the default set."""
    st = {}
    try:
        with open(cost_mode_path()) as f:
            d = json.load(f)
        st = d if isinstance(d, dict) else {}
    except (OSError, ValueError):
        st = {}
    env = (os.environ.get("FLEET_COST_MODE") or "").strip().lower()
    if env in ("on", "off"):
        parts, bad = parse_parts(os.environ.get("FLEET_COST_MODE_PARTS") or "")
        return {"on": env == "on", "source": "env", "since": None, "by": None,
                "parts": parts if not bad else COST_DEFAULT_PARTS}
    if "on" in st:
        raw = st.get("parts")
        parts = COST_DEFAULT_PARTS
        if isinstance(raw, list) and all(isinstance(x, str) for x in raw):
            p, bad = parse_parts(raw)
            if not bad and raw:
                parts = p
        return {"on": st.get("on") is True, "source": "state", "since": st.get("since"), "by": st.get("by"),
                "parts": parts}
    return {"on": False, "source": "default", "since": None, "by": None, "parts": COST_DEFAULT_PARTS}


def goal_complexity(goal):
    """The goal JSON's integer `complexity`, or None (no file, not JSON, missing, or not a whole number)."""
    if not goal:
        return None
    try:
        with open(goal) as f:
            d = json.load(f)
    except (OSError, ValueError):
        return None
    v = d.get("complexity") if isinstance(d, dict) else None
    return v if _is_int(v) else None


def preset(setting, role, cli="claude", settings=None, goal=None):
    """(value, why) the cost-mode preset gives this key, whether or not the mode is on; (None, "") for none."""
    role = (role or "worker").lower()
    if setting == "model":
        if cli != "claude" or role not in COST_PRESET["model"]:
            return None, ""
        if role == "worker":
            s = settings or {}
            top = s.get("cost_worker_top_model_min_complexity") or KIT_TOP["cost_worker_top_model_min_complexity"]
            c = goal_complexity(goal)
            if c is None:
                return "sonnet", "cost mode: the goal has no complexity, so the cheaper model (complexity >= %d " \
                                 "gets %s)" % (top, COST_TOP_MODEL)
            if c >= top:
                return COST_TOP_MODEL, "cost mode: goal complexity %d >= %d gets %s" % (c, top, COST_TOP_MODEL)
            return "sonnet", "cost mode: goal complexity %d < %d" % (c, top)
        return COST_PRESET["model"][role], "cost mode preset"
    t = COST_PRESET.get(setting)
    if t and role in t:
        return t[role], "cost mode preset"
    return None, ""


# ---- prompt-cache TTL (issue #850) ---------------------------------------------------------------------------------

def goal_cache_ttl(goal):
    """The goal JSON's cacheTtl ("5m", "1h" or "auto"), or None (no file, not JSON, missing or not one of those)."""
    if not goal:
        return None
    try:
        with open(goal) as f:
            d = json.load(f)
    except (OSError, ValueError):
        return None
    v = d.get("cacheTtl") if isinstance(d, dict) else None
    return v if v in CACHE_TTLS else None


def goal_waits(goal):
    """Issue #920: (True, why) when the goal JSON says its lane waits: an openCalls item with status open (a DECIDE
    call, an AUTH ask or a ROUTE hold) or a prLoop / prLanes marker (a PR loop that waits on reviews). Such a lane
    sits idle until an answer reopens it, so a 1h cache is still warm for the reopen; else (False, "")."""
    if not goal:
        return False, ""
    try:
        with open(goal) as f:
            d = json.load(f)
    except (OSError, ValueError):
        return False, ""
    if not isinstance(d, dict):
        return False, ""
    if d.get("prLoop") or d.get("prLanes"):
        return True, "kit: the goal is a PR loop's, which waits on reviews, so a 1h cache (issue #920)"
    calls = d.get("openCalls")
    ids = [str(c.get("id")) for c in calls if isinstance(c, dict) and c.get("status") == "open"] \
        if isinstance(calls, list) else []
    if ids:
        return True, "kit: the goal waits on %s, so a 1h cache outlives the wait (issue #920)" % " ".join(ids)
    return False, ""


def kit_cache(role, goal=None):
    """Issue #920 (Q1349): (value, why) the kit default for ROLE with no [cache] key: 1h for ROUTE, DECIDE and INBOX
    and for a worker whose goal waits (goal_waits), else auto."""
    if role in KIT_CACHE_ROLE:
        return KIT_CACHE_ROLE[role], ("kit: %s idles between wakes, and auto drops to 5m past the plan's usage limit and "
                                      "on a cloud provider (issue #920)" % role.upper())
    if role.upper() not in DESKS:
        w, why = goal_waits(goal)
        if w:
            return KIT_CACHE_WAIT, why
    return KIT_CACHE, ""


def _truthy_env(env, k):
    return (env.get(k) or "").strip().lower() not in ("", "0", "false", "no", "off")


def auto_pick(role, env=None):
    """Q849 (issue #850): (value, why) auto picks for a Claude lane of ROLE, or (None, "") to export nothing and let
    Claude Code pick. Only with CLAUDE_CODE_USE_BEDROCK set: a standing desk (ROUTE, DECIDE, AUTH, OUTBOX, INBOX) gets
    1h, since it wakes every 5-60 min and a 5m cache would be gone by each wake, so 1h's higher write cost pays back;
    a worker gets 5m (its turns run minutes apart), unless ENABLE_PROMPT_CACHING_1H asks Claude for 1h. Claude's
    FORCE_PROMPT_CACHING_5M beats every TTL, so it picks 5m."""
    env = os.environ if env is None else env
    if not _truthy_env(env, "CLAUDE_CODE_USE_BEDROCK"):
        return None, ""
    if _truthy_env(env, "FORCE_PROMPT_CACHING_5M"):
        return "5m", "auto: FORCE_PROMPT_CACHING_5M is set, which beats every TTL"
    if (role or "worker").upper() in DESKS:
        return "1h", ("auto: CLAUDE_CODE_USE_BEDROCK is set and a standing desk wakes every 5-60 min, so a 1h cache "
                      "outlives each wake and pays back its higher write cost")
    if _truthy_env(env, "ENABLE_PROMPT_CACHING_1H"):
        return None, ""
    return "5m", ("auto: CLAUDE_CODE_USE_BEDROCK is set and a worker's turns run minutes apart, so it keeps Claude's "
                  "5m cache")


def cache_secs(value, env=None, role=None):
    """(seconds, why): how long a Claude lane on this [cache] value keeps its prompt cache. auto reads the env the way
    Claude Code does: FORCE_PROMPT_CACHING_5M, then an API key or a cloud provider, is 5 minutes; else the subscription's
    1 hour for the main conversation (past the plan's usage limit Claude drops to 5 minutes, which the kit can't see).
    With CLAUDE_CODE_USE_BEDROCK set, auto is the kit's own pick for ROLE (auto_pick, Q849)."""
    env = os.environ if env is None else env
    if _truthy_env(env, "FORCE_PROMPT_CACHING_5M"):
        return 300, "FORCE_PROMPT_CACHING_5M is set"
    if value in CACHE_SECS:
        return CACHE_SECS[value], ""
    v, why = auto_pick(role, env)
    if v:
        return CACHE_SECS[v], why
    if _truthy_env(env, "ENABLE_PROMPT_CACHING_1H"):
        return 3600, "auto: ENABLE_PROMPT_CACHING_1H is set, so Claude uses 1h"
    hit = [k for k in CACHE_5M_ENV if _truthy_env(env, k)]
    if hit:
        return 300, "auto: %s is set, so Claude uses 5m" % hit[0]
    return 3600, "auto: no API key or cloud provider in the env, so a subscription's 1h"


def cache_auto(v, src, why, role, cli=None, env=None):
    """(value, source, why) for a cache value V from SRC: an auto that auto_pick fills for a Claude lane of ROLE comes
    back as the picked 5m or 1h with source "auto" and the reason; anything else as given."""
    if v == "auto" and cli in (None,) + CACHE_CLIS:
        p, pwhy = auto_pick(role, env)
        if p:
            return p, "auto", pwhy
    return v, src, why


def wake_cache_warning(role, wake, wake_src, ttl, ttl_src, env=None):
    """Issue #850: one WARN line when ROLE's cron wake is longer than its prompt cache, else "". Each wake of an idle desk
    then finds its cache gone and writes its whole context again at the cache-write rate."""
    if not (isinstance(wake, str) and wake.startswith("cron:")):
        return ""
    d = duration_secs(wake[5:])
    secs, why = cache_secs(ttl, env, role)
    if not d or d <= secs:
        return ""
    shown = ttl if ttl in CACHE_SECS else "auto=%s" % ("1h" if secs == 3600 else "5m")
    return ("WARN wake.%s %s (%s) is longer than its prompt cache %s ([cache], %s%s): every wake of an idle %s writes "
            "its whole context again at the cache-write rate; set [cache] %s = \"1h\" or a wake of %s or less"
            % (role, wake, wake_src, shown, ttl_src, "; " + why if why else "", role.upper(), role,
               "1h" if secs == 3600 else "5m"))


def wake_cache_warnings(settings=None, mode=None, env=None, roles=None):
    """The wake_cache_warning lines for every desk role (ROLES but worker, or ROLES given)."""
    s = load()[0] if settings is None else settings
    out = []
    for r in roles if roles is not None else [x for x in ROLES if x != "worker"]:
        w, wsrc = resolve("wake", r, settings=s, mode=mode)
        t, tsrc = resolve("cache", r, settings=s)
        line = wake_cache_warning(r, w, wsrc, t, tsrc, env)
        if line:
            out.append(line)
    return out


# ---- resolution ----------------------------------------------------------------------------------------------------

def explain(setting, role=None, cli=None, settings=None, goal=None, mode=None, file_model=True):
    """(value, source, why): the one choke point every reader goes through. source identifies the resolution layer or unsupported capability.
    value None means unset; why provides optional detail. mode: a cost_mode() dict (default: read it)."""
    s = load()[0] if settings is None else settings
    if setting == "compact_loop":  # issues #975, #982: `get compact_loop limit|repeats`
        key = role or "limit"
        if key not in COMPACT_LOOP_KEYS:
            raise ValueError("unknown compact_loop key %s (%s)" % (role, ", ".join(COMPACT_LOOP_KEYS)))
        return compact_loop_limit(s, key), "file" if key in (s.get("compact_loop") or {}) else "kit", ""
    if setting == "compact":  # Q844: `get compact threshold --cli C`; the second word is the key, not a role
        if (role or "threshold") not in COMPACT_KEYS:
            raise ValueError("unknown compact key %s (%s)" % (role, ", ".join(COMPACT_KEYS)))
        if cli is not None and cli not in CLIS:
            raise ValueError("unknown cli %s (%s)" % (cli, ", ".join(CLIS)))
        sys.stderr.write(compact_cap_warning(cli, settings=s))
        v, src = compact_threshold(cli, settings=s)
        return v, src, ("[compact.%s]" % cli if src == "file" and "threshold" in (s.get("compact.%s" % cli) or {})
                        else "[compact]" if src == "file" else "")
    role = (role or "worker").lower()
    if setting in ("idle_compact", "idle_compact_min_context"):  # issue #1062
        t = s.get(setting) or {}
        if setting == "idle_compact":
            return (t[role], "file", "") if role in t else ("off", "kit", "")
        key = role if role in t else "default"
        return (t[key], "file", "") if key in t else (KIT_IDLE_COMPACT_CONTEXT, "kit", "")
    if setting in ("keep_warm", "keep_warm_turns"):  # issue #1076
        t = s.get(setting) or {}
        if setting == "keep_warm":
            return (t[role], "file", "") if role in t else ("off", "kit", "")
        key = role if role in t else "default"
        return (t[key], "file", "") if key in t else (KIT_KEEP_WARM_TURNS[role == "worker"], "kit", "")
    if setting == "cache":  # issue #850: goal cacheTtl, then [cache] ROLE, then desks or worker, then auto
        g = goal_cache_ttl(goal)
        if g:
            return cache_auto(g, "goal", "the goal file's cacheTtl", role, cli)
        t = s.get("cache") or {}
        key = role if role in t else ("desks" if role.upper() in DESKS else "worker")
        if key in t:
            v, why = t[key], "[cache] %s" % key
        else:
            v, why = kit_cache(role, goal)
            if cli is not None and cli not in CACHE_CLIS:  # issue #920: the kit's 1h is Claude-only, no note
                v, why = KIT_CACHE, ""
        if cli is not None and cli not in CACHE_CLIS and v != "auto":
            return v, "unsupported", "%s has no prompt-cache TTL setting; nothing is exported" % cli
        return cache_auto(v, ("file" if key in t else "kit"), why, role, cli)
    if cli is None and setting in ("model", "effort"):
        cli = resolve("cli", role, settings=s)[0]
    if setting == "effort":
        if cli not in EFFORT_CLIS:
            return None, "unsupported", "%s does not support a launch effort setting" % cli
        v = _cli_value(s, "effort", role, cli)
        if v:
            return v, "file", ""
        return ("medium" if cli == "codex" and role == "worker" else None), "kit", ""
    if setting in ("model", "wake", "idle_park"):
        if setting != "model" or (file_model and cli == "claude"):
            v = _per_role(s, setting, role)
            if v:
                return v, "file", ""
        if setting == "model" and file_model:
            v = _cli_value(s, "model", role, cli)
            if v:
                return v, "file", ""
        if setting == "model" and not file_model and role.upper() in DESKS:
            # issue #1008: a desk coming back takes the line that names it; a `default` or CLI-wide line does not move it
            v = (s.get("model" if cli == "claude" else "model.%s" % cli) or {}).get(role)
            if v:
                return v, "file", ""
        # issue #920: a resumed kit or cost-mode Claude worker skips the file's model (#418: a changed file applies to
        # new launches), but a [model] key naming its role still keeps the preset off it, as it does on a fresh launch;
        # it keeps the kit model. A file `default` is no pin.
        pinned = setting == "model" and not file_model and cli == "claude" and role in (s.get("model") or {})
        if part_on(setting, mode) and not pinned:  # issue #267: only the parts of the preset that are on
            v, why = preset(setting, role, cli=cli, settings=s, goal=goal)
            if v:
                return v, "cost-mode", why
        if setting == "model":
            return ("gpt-6.2-sol" if cli == "codex" and role == "worker" else KIT_MODEL.get(cli)), "kit", ""
        return (KIT_WAKE.get(role), "kit", "") if setting == "wake" else ("off", "kit", "")
    if setting in KIT_TOP:
        return (s[setting], "file", "") if setting in s else (KIT_TOP[setting], "kit", "")
    v, src = resolve(setting, role, cli=cli, settings=s)
    why = ""
    if setting == "cli" and src != "flag" and role not in ("desks", "probe") and role.upper() not in DESKS:
        why = "[cli] worker" if "worker" in s.get("cli", {}) else "inherits desks CLI"
    elif setting == "cli" and src == "file":
        why = "[cli] %s" % (role if role in s.get("cli", {}) else "desks")
    return v, src, why


def resolve(setting, role=None, cli=None, settings=None, goal=None, mode=None):
    """(value, source): source is "file", "cost-mode" or "kit". value None means unset."""
    s = load()[0] if settings is None else settings
    if setting in ("compact", "compact_loop", "idle_compact", "idle_compact_min_context", "keep_warm", "keep_warm_turns"):
        return explain(setting, role, cli=cli, settings=s)[:2]
    role = (role or "worker").lower()
    if setting in ("model", "effort", "wake", "idle_park", "cache") or setting in KIT_TOP:
        return explain(setting, role, cli=cli, settings=s, goal=goal, mode=mode)[:2]
    if setting == "cost_tag":
        return (s["cost_tag"], "file") if s.get("cost_tag") else (None, "kit")
    if setting == "desks":
        return (list(s["desks"]), "file") if s.get("desks") else (list(KIT_DESKS), "kit")
    if setting == "register_renew":
        return (dict(s["register_renew"]), "file") if s.get("register_renew") else (None, "kit")
    if setting == "cli":
        if cli is not None:
            return cli, "flag"
        if role == "probe":
            return KIT_CLI, "kit"  # probes keep the separate, verified tooling defaults
        t = s.get("cli", {})
        if role in t:  # issue #676: a desk's own key (or desks, worker themselves)
            return t[role], "file"
        if role != "desks" and role.upper() not in DESKS and "worker" in t:
            return t["worker"], "file"
        return (t["desks"], "file") if "desks" in t else (KIT_CLI, "kit")
    raise ValueError("unknown setting %s (model, wake, idle_park, cost_tag, desks, register_renew, cli, effort)" % setting)


def idle_park_secs(role, settings=None, mode=None):
    """Seconds after which an idle desk of this role is parked, or None (off)."""
    v, _ = resolve("idle_park", role, settings=settings, mode=mode)
    return duration_secs(v) if v and v != "off" else None


def show(settings=None, mode=None, cli=None):
    s = load()[0] if settings is None else settings
    mode = cost_mode() if mode is None else mode
    rows = []
    for r in MODEL_ROLES:
        row = {"role": r}
        for k in ("cli", "model", "effort", "wake", "idle_park", "cache"):
            v, src = resolve(k, r, cli=cli, settings=s, mode=mode)
            row[k] = {"value": v, "source": src}
        secs, why = cache_secs(row["cache"]["value"], role=r)
        if row["cache"]["source"] == "auto":  # Q849: auto's own pick, with its reason
            why = explain("cache", r, cli=cli, settings=s)[2]
        row["cache"]["seconds"], row["cache"]["why"] = secs, why  # issue #850: what auto means on this box's env
        rows.append(row)
    gone = gone_roles()
    for row in rows:
        if row["role"] in gone:
            row["retired"] = True  # issue #653: kept for readers of .roles[], left out of the table
    out = {"path": path(), "exists": os.path.exists(path()), "roles": rows, "rolesRetired": gone}
    for k in ("cost_tag", "desks", "register_renew") + tuple(KIT_TOP):
        v, src = resolve(k, settings=s)
        out[k] = {"value": v, "source": src}
    out["desksRetired"] = retired_desks(out["desks"]["value"]) if out["desks"]["source"] == "file" else []
    out["cli"] = {}
    for role in CLI_ROLES:
        v, src, why = explain("cli", role, settings=s)
        out["cli"][role] = {"value": v, "source": src, "why": why}
    out["cliDefaults"] = {}
    for name in CLIS:
        out["cliDefaults"][name] = {}
        for role, key in (("desks", "desk"), ("worker", "worker")):
            defaults = out["cliDefaults"][name][key] = {}
            for setting in ("model", "effort"):
                v, src, why = explain(setting, role, cli=name, settings=s, mode=mode)
                defaults[setting] = {"value": v, "source": src, "why": why}
    out["compact"] = {}
    for name in CLIS:
        v, src = compact_threshold(name, settings=s)
        out["compact"][name] = {"value": v, "source": src}
    own = {r: desk_compact(r, s) for r in CLI_DESK_ROLES}
    if any(own.values()):  # issue #1230: nothing about it while no desk has a limit of its own
        import fleet_compact_desk
        out["compactDesks"] = {r: fleet_compact_desk.status(r, v, state_dir()) for r, v in own.items() if v}
    v, src = resolve("compact_loop", settings=s)
    out["compactLoop"] = {"value": v, "source": src}
    v, src = resolve("compact_loop", "repeats", settings=s)
    out["compactLoop"]["repeats"] = {"value": v, "source": src}
    if idle_compact_roles(s):  # issue #1062: nothing about it while it is off
        out["idleCompact"] = {r: dict(zip(("afterSec", "minContext"), idle_compact(r, s))) for r in idle_compact_roles(s)}
    if keep_warm_roles(s):  # issue #1076: nothing about it while it is off
        out["keepWarm"] = {r: dict(zip(("afterSec", "turns"), keep_warm(r, s))) for r in keep_warm_roles(s)}
    out["cacheWarnings"] = wake_cache_warnings(s, mode=mode, roles=[r["role"] for r in rows
                                                                     if r["role"] not in ("worker", "probe")
                                                                     and not r.get("retired")])
    out["costMode"] = {"on": mode["on"], "source": mode["source"], "since": mode["since"], "by": mode["by"],
                       "parts": list(mode_parts(mode))}
    return out


RETIRED_DESKS = ("WATCH", "LEARN", "BROWSE", "LISTEN")  # fleet_desks_retired.RETIRED, without its imports


def gone_roles():
    """Issue #653: the roles of the 1.0 desks that are gone (fleet_desks_retired.gone: retired by fleet update, or never
    run by this fleet on a 1.x kit), lowercase. While desks-off.json can't be read nothing starts them, so all four.
    Imported here only, so the launch paths that read this module never load the mesh."""
    try:
        import fleet_desks_retired
        return [d.lower() for d in RETIRED_DESKS if fleet_desks_retired.gone(d)]
    except (OSError, ValueError):  # fleet_desks_retired.Unreadable is both
        return [d.lower() for d in RETIRED_DESKS]


def retired_desks(desks):
    """Issue #620: the desks of a roles.toml desks line that 1.0 retired. Nothing starts them."""
    return [d for d in desks if d in RETIRED_DESKS]


TAKEN_OVER = {"WATCH": "pr-loop lanes follow PRs, INBOX reads mail and chat", "LEARN": "DECIDE keeps the lessons of "
              "answered calls", "LISTEN": "INBOX watches live calls", "BROWSE": "worker lanes with --needs browser, or "
              "fleet browser-job request, do browser work"}  # README "Roles"


def retired_warnings(p, doc):
    """Issue #587: one `roles.toml:LINE: key K: WARN ...` line per retired desk in the desks or night_desks line. A
    warning, never invalid: nothing starts a retired desk, so the file still means what it says for every other desk."""
    out = []
    for key in ("desks", "night_desks"):
        v, n = doc["top"].get(key, (None, 0))
        for d in retired_desks([str(x).upper() for x in v] if isinstance(v, list) else []):
            out.append("%s:%s: key %s: WARN %s is retired in 1.0 (%s); take it out of the line (fleet update does it "
                       "once)" % (p, n, key, d, TAKEN_OVER[d]))
    return out


def retired_line(names, desks):
    """The `fleet roles show` line for a desks line DESKS that still names the retired NAMES."""
    inbox = [d for d in names if d in ("WATCH", "LISTEN")] if "INBOX" not in desks else []
    more = ("; while the line names %s and not INBOX, INBOX starts in their place, so put INBOX in when you take them "
            "out" % " or ".join(inbox)) if inbox else ""
    return ("desks: RETIRED %s: retired in 1.0, nothing starts them; take them out of the desks line (fleet update "
            "does it once)%s" % (", ".join(names), more))


def check():
    """(ok, lines): lines name the file, then each finding as `roles.toml:LINE: key K: why`."""
    p = path()
    stops, who = [], {}  # first what stops worker and probe starts (mcp_deny_strict), then the rest
    for role in STRICT_ROLES:
        try:
            mcp_deny_strict(role)
        except McpDenyError as e:
            if not isinstance(e.findings[0], RolesError):
                return False, str(e).splitlines() + ["no worker or probe starts until this is mended"]
            for x in e.findings:
                if (x.line, x.key, x.why) not in who:
                    stops.append(x)
                who.setdefault((x.line, x.key, x.why), []).append(role)
    stops.sort(key=lambda x: x.line)
    if not os.path.exists(p):
        return True, ["no %s: the kit defaults apply" % p]
    try:
        with open(p) as f:
            _, findings, doc = read(f.read())
    except (OSError, ValueError) as e:
        return False, ["%s: can't read: %s" % (p, e)]
    if stops or findings:  # issue #676: every bad key, each ignored on its own while the rest of the file applies
        lines = ["%s:%s: key %s: %s; no %s starts until this is mended" % (
            p, e.line, e.key, e.why, " or ".join(who[(e.line, e.key, e.why)])) for e in stops]
        seen = {e.line for e in stops}
        lines += ["%s:%s: key %s: %s" % (p, e.line, e.key, e.why) for e in findings if e.line not in seen]
        return False, lines + retired_warnings(p, doc)
    return True, ["%s: valid" % p] + retired_warnings(p, doc) + _cache_warnings_safe()


def _cache_warnings_safe():
    """Issue #850: the wake-vs-cache WARN lines for `roles check`; a WARN never fails the check."""
    try:
        return wake_cache_warnings(mode=cost_mode())
    except Exception:  # noqa: BLE001
        return []


def _fmt(v):
    if v is None:
        return "-"
    if isinstance(v, list):
        return ",".join(v)
    if isinstance(v, dict):
        return " ".join("%s=%s" % kv for kv in sorted(v.items()))
    return str(v)


def main(argv):
    args = list(argv)
    if not args or args[0] in ("-h", "--help", "help"):
        sys.stdout.write(__doc__)
        return 0 if args else 2
    verb, rest = args[0], args[1:]
    as_json = "--json" in rest
    rest = [a for a in rest if a != "--json"]
    if verb == "path":
        print(path())
        return 0
    if verb == "claude-window":
        sys.stderr.write(compact_cap_warning("claude"))
        print(claude_compact_window())
        return 0
    if verb == "check":
        ok, lines = check()
        if as_json:
            print(json.dumps({"ok": ok, "path": path(), "lines": lines}))
        else:
            print("\n".join(lines))
        return 0 if ok else 1
    if verb == "show":
        if rest and (len(rest) != 2 or rest[0] != "--cli" or rest[1] not in CLIS):
            sys.stderr.write("usage: fleet roles show [--json] [--cli C]\n")
            return 2
        out = show(cli=rest[1] if rest else None)
        if as_json:
            print(json.dumps(out, indent=1))
            return 0
        print("%s (%s)" % (out["path"], "read" if out["exists"] else "absent: kit defaults"))
        keys = ("model", "cli", "effort", "idle_park", "wake", "cache")
        fmt = "%-7s %-24s %-16s %-20s %-17s %-20s %s"
        print(fmt % (("ROLE",) + tuple(k.upper() for k in keys)))
        for r in out["roles"]:
            if r.get("retired"):
                continue
            cells = tuple("%s (%s)" % (_fmt(r[k]["value"]), r[k]["source"]) for k in keys)
            print(fmt % ((r["role"],) + cells))
        if out["rolesRetired"]:
            print("retired in 1.0, nothing starts them: %s" % ", ".join(out["rolesRetired"]))
        for k in CLI_ROLES:
            row = out["cli"][k]
            if k in CLI_DESK_ROLES and row["why"] != "[cli] %s" % k:
                continue  # a desk's own row only when the file sets it
            print("cli %s: %s (%s)%s" % (k, row["value"], row["source"], " " + row["why"] if row["why"] else ""))
        for name, defaults in out["cliDefaults"].items():
            for target, values in defaults.items():
                print("%s %s: %s" % (name, target, ", ".join(
                    "%s %s (%s)" % (k, _fmt(row["value"]), row["source"]) for k, row in values.items())))
        for k in ("cost_tag", "desks", "register_renew") + tuple(KIT_TOP):
            print("%s: %s (%s)" % (k, _fmt(out[k]["value"]), out[k]["source"]))
            if k == "desks" and out["desksRetired"]:
                print(retired_line(out["desksRetired"], out["desks"]["value"]))
        picks = {}  # Q849: which value auto picked for which roles, and why
        for r in out["roles"]:
            c = r["cache"]
            if c["source"] == "auto" and not r.get("retired"):
                picks.setdefault((c["value"], c["why"]), []).append(r["role"])
        for (v, why), rs in picks.items():
            print("cache auto: %s for %s (%s)" % (v, ", ".join(rs), why[len("auto: "):] if why.startswith("auto: ")
                                                    else why))
        for line in out["cacheWarnings"]:
            print(line)
        print("compact threshold: %s" % ", ".join(
            "%s %s (%s)" % (c, r["value"], r["source"]) for c, r in out["compact"].items()))
        for r, v in (out.get("compactDesks") or {}).items():
            import fleet_compact_desk
            print(fleet_compact_desk.status_line(r, v))
        print("compact loop limit: %s (%s)" % (out["compactLoop"]["value"] or "0, off", out["compactLoop"]["source"]))
        for r, v in (out.get("idleCompact") or {}).items():
            print("idle compact: %s after %dm idle from %d tokens (file)" % (r, v["afterSec"] // 60, v["minContext"]))
        for r, v in (out.get("keepWarm") or {}).items():
            print("keep warm: %s after %dm idle, at most %d in a row (file)" % (r, v["afterSec"] // 60, v["turns"]))
        cm = out["costMode"]
        print("cost mode: %s (%s; fleet cost-mode status)" % (
            "on, parts %s" % " ".join(cm["parts"]) if cm["on"] else "off",
            {"env": "FLEET_COST_MODE", "state": "cost-mode.json", "default": "never switched"}[cm["source"]]))
        return 0
    if verb == "get":
        cli, source, why, goal, file_model, ttl = None, False, False, None, True, None
        pos = []
        i = 0
        while i < len(rest):
            if rest[i] == "--cli" and i + 1 < len(rest):
                cli, i = rest[i + 1], i + 2
                if cli not in CLIS:
                    sys.stderr.write("fleet roles: unknown --cli %s (%s)\n" % (cli, ", ".join(CLIS)))
                    return 2
            elif rest[i] == "--goal" and i + 1 < len(rest):
                goal, i = rest[i + 1], i + 2
            elif rest[i] == "--ttl" and i + 1 < len(rest) and rest[i + 1] in CACHE_TTLS:  # Q849: a --cache-ttl value
                ttl, i = rest[i + 1], i + 2
            elif rest[i] == "--skip-file-model":  # a resumed lane: only a line naming the desk counts (#1008)
                file_model, i = False, i + 1
            elif rest[i] == "--source":
                source, i = True, i + 1
            elif rest[i] == "--why":
                why, i = True, i + 1
            elif rest[i].startswith("-"):
                sys.stderr.write("fleet roles: unknown option %s\n" % rest[i])
                return 2
            else:
                pos.append(rest[i])
                i += 1
        if not pos or len(pos) > 2:
            sys.stderr.write("usage: fleet roles get SETTING [ROLE] [--cli C] [--goal FILE] [--source] [--why]\n")
            return 2
        try:
            if ttl and pos[0] == "cache":  # Q849: the launcher's --cache-ttl (or a reopen's recorded) value, auto filled
                v, src, reason = cache_auto(ttl, "flag", "--cache-ttl", (pos[1] if len(pos) > 1 else "worker").lower(),
                                            cli)
            else:
                v, src, reason = explain(pos[0], pos[1] if len(pos) > 1 else None, cli=cli, goal=goal,
                                         file_model=file_model)
        except ValueError as e:
            sys.stderr.write("fleet roles: %s\n" % e)
            return 2
        val = "" if v is None else (" ".join(v) if isinstance(v, list) else
                                    json.dumps(v, sort_keys=True) if isinstance(v, dict) else str(v))
        # Q849: an auto pick says why under --source alone too (the launcher reads only the first two columns)
        cols = [val] + ([src] if source else []) + ([reason] if why or (source and src == "auto") else [])
        print("\t".join(cols))
        return 0
    if verb == "mcp-deny":  # issue #920: the JSON list the launcher merges into a Claude lane's deniedMcpServers
        strict = "--strict" in rest
        rest = [a for a in rest if a != "--strict"] if strict else rest
        if len(rest) != 1 or (strict and rest[0].lower() not in STRICT_ROLES):
            sys.stderr.write("usage: fleet roles mcp-deny %s\n" % ("--strict worker|probe" if strict else "ROLE"))
            return 2
        if strict:
            try:
                print(json.dumps(mcp_deny_strict(rest[0].lower())))
                return 0
            except McpDenyError as e:
                sys.stderr.write("%s\n" % e)
                return 1
        s, _, _ = load()
        print(json.dumps(mcp_deny(rest[0].lower(), s)))
        return 0
    if verb == "keep-tools":  # issue #920: the JSON list of what the launcher leaves on for a Claude desk
        if len(rest) != 1:
            sys.stderr.write("usage: fleet roles keep-tools ROLE\n")
            return 2
        s, _, _ = load()
        print(json.dumps(keep_tools(rest[0].lower(), s)))
        return 0
    sys.stderr.write("fleet roles: unknown verb %s (path|show|get|check|mcp-deny|keep-tools)\n" % verb)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))

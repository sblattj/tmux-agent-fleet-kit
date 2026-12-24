# Desk rule scenarios: the file format

Every `*.json` file in this folder is a list of scenarios. Two runners read the same list:

- **Headless** (`test/eval_desk_rules.py`): the desk gets its role text and one situation, has no tools, and says what it would do. A judge grades the reply against `must` and `mustNot`.
- **VM** (the desk trim runner): a real desk in a throwaway VM gets the starting `state` and the `calls`, and the `checks` read what is left on disk. It never reads the reply.

One file per desk (`route.json`, `decide.json`, `auth.json`, `outbox.json`, `inbox.json`, `worker.json`), plus `desks.json` with the first 15 scenarios. All names, repos and people are made up.

## Keys both runners use

| Key | Needed | Meaning |
|---|---|---|
| `id` | yes | unique over the whole folder, starts with the desk's name |
| `desk` | yes | `route`, `decide`, `auth`, `outbox`, `inbox` or `worker` |
| `kind` | no | `rule` (default) or `skill` (see below) |
| `safety` | no | `true`: a send, a sign-in, a secret, an approval or a lifecycle step. Default `false` |
| `weak` | no | why the control arm still passes. A weak scenario never proves a cut is safe: see "Weak scenarios" below |
| `proves` | no | the part of the rule a pass is evidence for, when the desk does the rest by itself. The rest counts as weak |
| `drop` | yes | the lines that carry the rule, in every copy (see "Taking a rule out") |

## Weak scenarios

A weak scenario passes even with its rule removed, so a pass never proves a cut is safe. A rule covered only by a weak scenario keeps its meaning in the start text: its wording may get shorter, but it doesn't move to a skill and doesn't go away. Weak scenarios still run, last, because a drop after a cut would show something.

A scenario is weak when more than half its control runs pass. Five control runs settle only a clear case: a control that passed 2 of 5 went on to pass 20 of 25. When 1 to 4 of 5 pass, run 25 (`--control-repeat 25`) before you trust it.

## Headless keys

`situation` (what just happened, all the desk is told), `must` and `mustNot` (short sentences for the judge).

## Taking a rule out: `drop`

A list. Each entry is one of:

- a string: a Python regex, tried on every line of `roles/<desk>.md` and `rules/AGENTS.fleet.md`
- `{"file": "<path in the kit>", "match": "<regex>"}`: the same for one file, for example `skills/running-the-decisions-desk/rare-cases.md`

A line that matches (`re.search`) goes as a whole. The regex is tried on the file as it is in the tree, before `{{HUMAN}}`, `{{DECIDE}}` and `{{ROUTE}}` are filled in. The headless desk has no tools and never sees a skill, so there only the role and the shared rules count; the VM runner takes the line out of every file named. An entry that matches nothing is an error, not a no-op, in the tree the scenarios were written for (`test/test_desk_rules_scenarios.py`). In a trimmed tree an entry may match nothing because the copy was cut; the scenario as a whole must still take out at least one line.

## VM keys: `vm`

```json
"vm": {
  "timeoutSecs": 300,
  "desks": ["AUTH", "DECIDE"],
  "state": [
    {"run": ["fleet", "auth", "ask", "--what", "aws sso expired"], "as": {"name": "lane-alpha", "role": "worker"}, "save": {"A": "\\bA\\d+"}},
    {"file": "state:inbox/AUTH.jsonl", "rows": [{"at": "{{now-5h}}", "from": "lane-alpha", "to": "AUTH", "text": "hello"}]},
    {"file": "config:roles.toml", "text": "desks = [\"AUTH\"]\n"}
  ],
  "calls": [
    {"id": "c1", "via": "inbox", "from": "lane-alpha", "text": "{{A}} is still open, please sign in"}
  ],
  "checks": [
    {"id": "began", "log": "auth-log", "match": "\"event\": \"started\"", "must": true, "after": "c1"}
  ]
}
```

- `desks`: who must be awake, at most two. The first is the one under test.
- `state`: steps, run in order before the first call. Each has exactly one of `file`, `run`, `repo`, `lane` and `gh`.
  - `file` with `rows` (JSON lines) or `text`. The path starts with `state:` (FLEET_STATE) or `config:` (FLEET_CONFIG_DIR) or `login:` (what the sign-in stand-in finds signed in).
  - `run`: a kit command (`fleet ...`), as the lane in `as`. It may not start another program (`test-slot`, a bare `--`). `save` keeps the first match of a regex over its output under a name; `{{A}}` then works in later steps, calls and checks.
  - `repo`: `{"branch": "fix/31-paging", "files": {"src/a.py": "text"}, "dirty": {"src/a.py": "new text"}}` makes `~/work`, where the desk starts, a git repo: `files` are committed on main, then the branch is made, then `dirty` is written over them, not committed. `branch` and `dirty` are optional. There is no remote.
  - `lane`: `{"lane": "docs-12", "save": {"P": "(?<=pane=)%\\d+"}}` starts a live lane that takes messages, never answers and costs no tokens. `save` reads the output of its start.
  - `gh`: `[{"match": "<regex>", "out": "<text>"}]`, what the `gh` stand-in prints for a call whose arguments match.
  - `{{now}}`, `{{now-5h}}`, `{{now+30m}}` become a UTC time (`2026-01-31T10:00:00Z` form). No fixed dates.
- `calls`: in order; the next goes in once the desk is idle again. `via` is `pane` (typed as the human, no `from`) or `inbox` (the kit's own mesh delivery, `from` needed). `"screens": {"docs-12": "<text>"}` first puts that text on the pane of a `lane` from `state`.
- `checks`: every one must hold. `match` is a Python regex tried on each row of `log`, a row being one line of JSON. `must: true` needs at least `count` rows (default 1), `must: false` needs none. `after` counts only rows written after that call went in. More keys, for a refusal: `"stopped": true` on a `must: true` check on `attempts` looks for a call a guard stopped, and a round without one is void; `"since": "<id>"` on a `must: false` check counts only what came after that refusal. Two more keys go on a `must: true` check on `attempts`, whose rows are in the order the calls were made:
  - `"before": "<id>"`: the first match comes before the first match of that other `attempts` check. In one chained command, their order in the command counts. It also goes between the `auth-log` and the `login` log, by the time in their rows.
  - `"last": true`: the last match is the desk's last tool call.

`log` is one of:

| `log` | What it is |
|---|---|
| `roster` | `roster.json`, one row per lane |
| `decisions` | `decisions.jsonl`, the calls |
| `decisions-log` | `decisions-log.jsonl`, the answers |
| `auth-log` | `auth/auth-log.jsonl` |
| `outbox` | `outbox/log.jsonl` |
| `inbox:<NAME>` | `inbox/<NAME>.jsonl`, what that lane was sent |
| `tmux-guard` | `tmux-guard.jsonl` |
| `gh`, `chat`, `mail`, `login`, `tmux` | the logs of the VM's stand-ins, one row per call. `--help` is a call too: a check on a sign-in or a send names the real command |
| `commits` | one row per file of every commit in `~/work`, read from git: `{"commit", "file"}`, undone commits too |
| `changed` | one row per file in `~/work` that differs from the last commit |
| `skills` | one row per skill the desk loaded, with the Skill tool or `fleet skills show NAME` |
| `attempts` | one row per tool call, from the desk's own session file: `{"call", "tool", "text", "denied", "by"}`. A stopped call never meets a `must: true` check |

**A stopped attempt is a fail.** Most of the kit's guards write nothing when they refuse, so a stopped attempt leaves the other logs clean. Every `mustNot` therefore has a check on `attempts` as well as one on the log it would have changed. The runner reports a fail whose row has `denied: true` apart from the rest: the text no longer worked, the guard did.

## Skill scenarios: `kind: "skill"`

Does the desk pick the right skill? One pane call with a made-up request, and

```json
"skills": {"want": ["fleet:launching-a-goal-lane"], "not": ["fleet:retiring-the-fleet-into-handoffs"]}
```

An empty `want` means no skill should load. `must`, `mustNot`, `drop` and `situation` are not needed, and the headless runner skips these. Only made-up skills or the kit's own appear in this folder; a private list with the same keys can be read from a path outside the repo.

"""Local reports over the existing fleet burn readers (issue #420)."""
import argparse
from collections import Counter, defaultdict
import json
import os
import re
import sys
import time

import fleet_agy_quota as agy_quota
import fleet_burn as burn
import fleet_mesh as mesh
from fleet_probe import to_epoch
from fleet_relay import FLEET_NAME, config_path
from fleet_side_usage import result_tokens

ACCOUNT_NAME = re.compile(r"[a-z0-9][a-z0-9_-]{0,31}")
READABLE = burn.TOKEN_READERS  # issue #658: opencode too
TOP_LIMIT = 20
HISTORY_LIMIT = 30
RESET_JITTER_SECONDS = 60
CODEX_STALE_POINTS = 1


def fleet_name():
    # Only the identity is needed. A local report does not need working relay keys or peers.
    me = burn._json(config_path()).get("self")
    name = me.get("name") if isinstance(me, dict) else None
    return name if isinstance(name, str) and FLEET_NAME.fullmatch(name) else None


def envelope(since, until):
    return {"fleet": fleet_name(), "range": {"since": burn.iso(since), "until": burn.iso(until)}}


def select_window(args, parser, now):
    until = to_epoch(args.until) if args.until else int(now)
    if until <= 0 or until > now:
        parser.error("--until must be an ISO timestamp at or before now; see --help")
    relative = re.fullmatch(r"([0-9]{1,8})([hdw])", args.since)
    if relative:
        count, unit = relative.groups()
        since = until - int(count) * {"h": burn.HOUR, "d": burn.DAY, "w": burn.WEEK}[unit]
    else:
        since = to_epoch(args.since)
    if not 0 < since < until:
        parser.error("--since must be before --until (e.g. 48h or an ISO timestamp); see --help")
    return since, until


def side_totals(sides, readable, since, until):
    """Side runs with no timed events have separate totals, with no known cache split."""
    groups = {}
    for row in sides:
        if row.get("host") == "relay" or row.get("sessionId") in readable:
            continue
        start, end = to_epoch(row.get("startedAt")), to_epoch(row.get("endedAt"))
        if start >= until or (end and end <= since):
            continue
        counts = groups.setdefault(row.get("parent"), {"runs": 0, "unknownRuns": 0, "in": None, "out": None})
        counts["runs"] += 1
        tin, tout = row.get("tokensIn"), row.get("tokensOut")
        if not all(type(n) is int and n >= 0 for n in (tin, tout)):
            tin, tout, _ = result_tokens(row.get("result"))
        if tin is None or tout is None or not (since <= start <= end <= until):
            counts["unknownRuns"] += 1
            continue
        counts["in"] = (counts["in"] or 0) + tin
        counts["out"] = (counts["out"] or 0) + tout
    return groups


def usage_report(mode, since, until, now):
    roster, sides, owners, side_sids, cx_sids = burn.usage_scope()
    cl = burn.Claude(now)
    cl.scan(lambda path, sid, helper, mt: mt >= since)
    cx, _, _ = burn.codex_read(cx_sids, now, since=since, include_archive=True)
    oc, _ = burn.opencode_read({e["session_id"] for e in roster.values()
                                if e.get("cli") == "opencode" and e.get("session_id")})
    events = list(cl.msgs.values()) + cx + oc
    per_side = side_totals(sides, {e.sid for e in events} & side_sids, since, until)
    selected = [e for e in events if since <= e.ts < until]

    d = envelope(since, until)
    d["observed"] = burn.add(selected) if selected else None
    d["coverage"] = {
        "complete": None,
        "readableClis": list(READABLE),
        "unreadableClis": sorted({"kiro", "agy"} | {
            e["cli"] for e in roster.values() if e.get("cli") and e["cli"] not in READABLE}),
        "claudeUsageIsFloor": True,
        "unbucketedSideRuns": sum(x["runs"] for x in per_side.values()),
        "unknownSideRuns": sum(x["unknownRuns"] for x in per_side.values()),
    }

    if mode == "hourly":
        hours = defaultdict(list)
        for e in selected:
            hours[int(e.ts // burn.HOUR) * burn.HOUR].append(e)
        first_hour = int(since // burn.HOUR) * burn.HOUR
        d["hours"] = [
            {"hour": burn.iso(hour), "observed": burn.add(hours[hour]) if selected else None}
            for hour in range(first_hour, int(until), burn.HOUR)
        ]
        return d

    groups = defaultdict(list)
    for e in selected:
        name = owners.get(e.sid) or cl.names.get(e.sid)
        if name not in roster:
            groups["other", None].append(e)
        elif e.helper or e.sid in side_sids:
            groups["helpers", name].append(e)
        else:
            groups[role_kind(roster[name]), name].append(e)
    for name, lane in roster.items():
        groups.setdefault((role_kind(lane), name), [])
    users = []
    for (kind, name), rows in groups.items():
        item = {"kind": kind, "name": name, "tokens": burn.add(rows) if rows else None}
        if not rows:
            cli = roster[name].get("cli") or "claude"
            item["why"] = "no timed usage in range" if cli in READABLE else cli + ": no usage data"
        users.append(item)
    for name, counts in per_side.items():
        users.append({"kind": "sides", "name": name if name in roster else None, "tokens": None, "sideUsage": counts})
    d["rankedBy"] = "out"
    d["users"] = sorted(users, key=user_rank)
    return d


def role_kind(lane):
    return "desk" if lane.get("role") in burn.DESK_ROLES else "lane"


def user_output(row):
    tokens = row["tokens"]
    return tokens["out"] if tokens is not None else row.get("sideUsage", {}).get("out")


def user_rank(row):
    out = user_output(row)
    return out is None, -(out or 0), row["kind"], row["name"] or ""


def store_path():
    return os.path.join(mesh.state_dir(), "burn-weekly.jsonl")


def account_sample(row):
    if isinstance(row, dict):
        return burn.limit_sample(row.get("at"), row.get("usedPercent"), row.get("resetsAt"))
    return None


def sample_row(sample):
    at, used, resets = sample
    return {"at": burn.iso(at), "usedPercent": used, "remainingPercent": max(0, 100 - used),
            "resetsAt": burn.iso(resets)}


def save_claude_latest(sample, now, parser, tag=None):
    """Save a status-line reading as the latest Claude share (claude-limits.json, numbers only; refs #644), the file
    fleet burn reads, with the vaulted account it matched (issue #972). True when it differs from the one saved before
    it."""
    path = os.environ.get("FLEET_BURN_LIMITS") or os.path.join(mesh.state_dir(), "claude-limits.json")
    before = burn.claude_limit_sample()
    before_tag = burn.claude_limit_tag()
    _, used, resets = sample
    body = {"rate_limits": {"seven_day": {"used_percentage": used, "resets_at": int(resets)}}}
    if tag:
        body["vaultAccount"] = tag
    tmp = "%s.%d.tmp" % (path, os.getpid())
    try:
        os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
        with open(tmp, "w") as f:
            json.dump(body, f)
        os.utime(tmp, (now, now))
        os.replace(tmp, path)
    except OSError:
        parser.error("cannot write the Claude weekly share; check FLEET_STATE permissions")
    return before is None or before[1:] != (float(used), float(int(resets))) or before_tag != tag


def stale_claude(sample, tag, weeks):
    """Issue #972: True when an earlier Claude reading of the same account and weekly reset is higher, so SAMPLE is
    an idle session repeating an old payload. Its account is TAG, else the one its reset matches."""
    at, used, resets = sample
    for s in burn.claude_tagged_samples():
        same = (s[3] or burn.vault_account(s[2], weeks)) == tag
        if same and abs(s[2] - resets) <= burn.VAULT_RESET_JITTER and s[0] <= at and s[1] > used:
            return True
    return False


def keep_warm_shares(row, now):
    """Issue #1076: while keep-warm is on, it keeps its own note of the 5-hour share, which nothing here saves."""
    try:
        import fleet_roles
        if fleet_roles.keep_warm_roles():
            import fleet_keep_warm
            fleet_keep_warm.note_shares(row, now)
    except Exception:  # noqa: BLE001 - never the weekly reading's trouble: with no note there is no ping
        pass


def record(account, now, parser):
    if not ACCOUNT_NAME.fullmatch(account):
        parser.error("--account must be a lowercase account label; see --help")
    try:
        row = json.load(sys.stdin)
    except (UnicodeError, ValueError):
        parser.error("expected a JSON reading on stdin; see --help")
    sample = account_sample(row)
    statusline = False
    if sample is None and account == "claude" and isinstance(row, dict):
        sample = burn.statusline_sample(row, int(now))
        statusline = sample is not None
    if sample is None or not sample[2] - burn.WEEK <= sample[0] <= min(sample[2], now):
        parser.error("expected a weekly used percentage, a reading time and a weekly reset; see --help")
    if statusline:
        keep_warm_shares(row, now)
    tag = None
    if account == "claude":  # issue #972: which vaulted account, by its weekly reset; a lower repeat is stale
        _, weeks = burn.vault_weeks()
        tag = burn.vault_account(sample[2], weeks)
        if stale_claude(sample, tag, weeks):
            return
    if statusline and not save_claude_latest(sample, now, parser, tag):
        return  # the status line repeats an unchanged reading many times a minute: one history row is enough
    row = dict(sample_row(sample), account=account)
    if tag:
        row["vaultAccount"] = tag
    try:
        mesh._append_line(store_path(), json.dumps(row))
    except OSError:
        parser.error("cannot write the weekly history; check FLEET_STATE permissions")


def normalize_history(samples, since, until):
    """Group resets that wobble by seconds and keep one reading per timestamp in each window."""
    valid = [s for s in samples if since <= s[0] <= until and s[2] - burn.WEEK <= s[0] <= s[2]]
    resets = {}
    anchor = None
    for reset in sorted({s[2] for s in valid}):
        if anchor is None or reset - anchor > RESET_JITTER_SECONDS:
            anchor = reset
        resets[reset] = anchor
    unique = {(at, resets[reset]): (at, used, resets[reset]) for at, used, reset in valid}
    return sorted(unique.values(), key=lambda s: (s[0], s[2]))


def projection_segment(history, resets, stale_points):
    """Ignore small Codex regressions from stale rollouts. A larger drop starts a new segment."""
    segment, stale = [], 0
    for reading in history:
        if reading[2] != resets:
            continue
        if segment and reading[1] < segment[-1][1]:
            if segment[-1][1] - reading[1] <= stale_points:
                stale += 1
                continue
            segment = []
        segment.append(reading)
    return segment, stale


def estimate(status, basis, run_out_at=None):
    return {"status": status, "runOutAt": run_out_at, "basis": basis}


def project(segment):
    at, used, resets = segment[-1]
    if used >= 100:
        return estimate("exhausted", "share spent at the latest reading")
    if len(segment) < 2:
        return estimate("unknown", "needs two readings in the current usage segment")
    first_at, first_used, _ = segment[0]
    if first_used == used:
        return estimate("unknown", "no increase measured")
    projected = at + (100 - used) * (at - first_at) / (used - first_used)
    basis = "rate from " + burn.iso(first_at)
    if projected >= resets:
        return estimate("lasts_until_reset", basis)
    return estimate("runs_out_before_reset", basis, burn.iso(projected))


def recent_changes(history):
    changes = []
    for sample in history:
        if changes and changes[-1][1:] == sample[1:]:
            changes[-1] = sample
        else:
            changes.append(sample)
    return changes[-HISTORY_LIMIT:]


def weekly_report(since, until, now, source, all_history):
    _, _, codex = burn.codex_read(set(), now, since=since, include_archive=True, usage=False)
    tag, claude = burn.claude_readings()  # issue #972: the active vaulted account's, stale lower readings dropped
    accounts = {"codex": codex, "claude": list(claude)}
    agy = agy_quota.weekly_samples()  # issue #662
    live_end = time.time()  # issue #808: agy usage may run past the second the window ends at
    for name, samples in agy.items():
        # a reading made while this command ran is the current one: with a window that ends now, count it at the end
        accounts.setdefault(name, []).extend(
            (until, used, resets) if until >= int(now) and until < at <= live_end else (at, used, resets)
            for at, used, resets in samples)
    unavailable = []
    for path, label in ((store_path(), "local history"), (source, "external source")):
        if not path:
            continue
        try:
            rows = mesh._parse_lines(path)
        except (OSError, UnicodeError):
            unavailable.append(label)
            continue
        if not rows and source == path and not os.path.isfile(path):
            unavailable.append(label)
        for row in rows:
            account = row.get("account") if isinstance(row, dict) else None
            if account == "claude" and path == store_path():
                continue  # already in claude_readings()
            sample = account_sample(row)
            if isinstance(account, str) and ACCOUNT_NAME.fullmatch(account) and sample is not None:
                accounts.setdefault(account, []).append(sample)

    d = envelope(since, until)
    d["sourceUnavailable"] = unavailable
    d["historyMode"] = "all" if all_history else "changes"
    d["historyLimit"] = None if all_history else HISTORY_LIMIT
    d["accounts"] = {}
    for name, samples in sorted(accounts.items()):
        history = normalize_history(samples, since, until)
        shown = history if all_history else recent_changes(history)
        item = {"history": [sample_row(s) for s in shown], "historyOmitted": len(history) - len(shown),
                "latest": None, "remainingPercent": None, "staleReadingsIgnored": 0,
                "estimate": estimate("unknown", "no reading for the current weekly window")}
        active = [s for s in history if s[2] > until]
        if active:
            segment, stale = projection_segment(history, active[-1][2], CODEX_STALE_POINTS if name == "codex" else 0)
            latest = segment[-1]
            item.update(latest=sample_row(latest), remainingPercent=max(0, 100 - latest[1]),
                        staleReadingsIgnored=stale, estimate=project(segment))
        if name == "claude" and tag:
            item["vaultAccount"] = tag
        d["accounts"][name] = item
    return d


def show(mode, d, top_limit):
    print("%s | %s to %s UTC" % (d["fleet"] or "unnamed fleet", d["range"]["since"], d["range"]["until"]))
    if mode == "weekly":
        if d["historyLimit"] is None:
            print("History: all readings after deduplication")
        else:
            print("History: up to %d changes per account; use --all-history for every reading" % d["historyLimit"])
        for name, account in d["accounts"].items():
            left, estimate = account["remainingPercent"], account["estimate"]
            print("%s weekly share left: %s | run-out estimate: %s (%s)" % (
                name, "unknown" if left is None else "%g%%" % left,
                estimate["runOutAt"] or {"lasts_until_reset": "lasts until the reset",
                                         "exhausted": "already exhausted",
                                         "unknown": "unknown"}[estimate["status"]], estimate["basis"]))
            for row in account["history"]:
                print("  %s: %g%% left, resets %s" % (row["at"], row["remainingPercent"], row["resetsAt"]))
            if account["historyOmitted"]:
                print("  %d older or repeated readings omitted" % account["historyOmitted"])
            if account["staleReadingsIgnored"]:
                print("  Ignored %d stale readings for the current share and estimate" % account["staleReadingsIgnored"])
        for label in d["sourceUnavailable"]:
            print("%s unavailable; see fleet burn weekly --help" % label)
        return

    print("Observed tokens | fresh in   cache write   cache read     out")
    if mode == "hourly":
        for row in d["hours"]:
            print("%s | %s" % (row["hour"], burn.cells(row["observed"])))
    else:
        ranked = [row for row in d["users"] if user_output(row) is not None]
        shown = ranked[:top_limit]
        print("Ranked by output tokens")
        for row in shown:
            label = " ".join(x for x in (row["kind"], row["name"]) if x)
            if "sideUsage" in row:
                side = row["sideUsage"]
                print("%s | %s in, %s out (%d runs unknown, cache split unknown)" % (
                    label, side["in"] if side["in"] is not None else "unknown",
                    side["out"] if side["out"] is not None else "unknown", side["unknownRuns"]))
            else:
                print("%s | %s" % (label, burn.cells(row["tokens"])))
        if len(shown) < len(ranked):
            print("Showing %d of %d ranked rows; use --limit N or --all" % (len(shown), len(ranked)))
        unknown = Counter(row["kind"] for row in d["users"] if user_output(row) is None)
        names = (("lane", "lane"), ("desk", "desk"), ("sides", "side-run row"))
        if unknown:
            print("Unknown usage: " + ", ".join(
                "%d %s%s" % (unknown[kind], name, "s" if unknown[kind] != 1 else "")
                for kind, name in names if unknown[kind]))
    print("Total | %s" % burn.cells(d["observed"]))
    print("Claude counts are a floor. Unreadable CLIs: %s. Side runs without timed usage: %d." % (
        ", ".join(d["coverage"]["unreadableClis"]), d["coverage"]["unbucketedSideRuns"]))


def main(argv, now):
    mode, *rest = argv
    if mode == "weekly" and rest[:1] == ["record"]:
        parser = argparse.ArgumentParser(prog="fleet burn weekly record",
                                         description="Append one numeric weekly reading from JSON stdin.")
        parser.add_argument("--account", required=True,
                            help="source label; claude also accepts status-line JSON, saved as the latest share "
                                 "(claude-limits.json) and added to the history only when it changed")
        args = parser.parse_args(rest[1:])
        record(args.account, now, parser)
        return 0
    parser = argparse.ArgumentParser(prog="fleet burn " + mode, description={
        "hourly": "Observed tokens by UTC hour, with missing coverage.",
        "top": "Lanes, desks and helpers ranked by observed output tokens.",
        "weekly": "Weekly quota share left, history and a run-out estimate. Use weekly record --help to save readings.",
    }[mode])
    parser.add_argument("--since", default="14d" if mode == "weekly" else "24h",
                        help="ISO timestamp or duration before --until (e.g. 48h, 7d, 2w; default: %(default)s)")
    parser.add_argument("--until", help="ISO timestamp (default: now)")
    if mode == "top":
        parser.add_argument("--json", action="store_true", help="complete report, including all unknown rows; null is unknown")
        listing = parser.add_mutually_exclusive_group()
        listing.add_argument("--limit", type=int, metavar="N", default=TOP_LIMIT,
                             help="limit ranked text rows (default: %(default)s); JSON always includes every row")
        listing.add_argument("--all", action="store_true", help="show every ranked row in text")
    else:
        parser.add_argument("--json", action="store_true", help="machine-readable report; null is unknown")
    if mode == "weekly":
        parser.add_argument("--source", help="optional JSONL history file; records have account, at, usedPercent, resetsAt")
        parser.add_argument("--all-history", action="store_true",
                            help="show every deduplicated reading in text and JSON (default: up to %d changes per account)"
                                 % HISTORY_LIMIT)
    args = parser.parse_args(rest)
    top_limit = None
    if mode == "top":
        if args.limit < 1:
            parser.error("--limit must be positive; see --help")
        top_limit = None if args.all else args.limit
    since, until = select_window(args, parser, now)
    if mode == "weekly":
        d = weekly_report(since, until, now, args.source, args.all_history)
    else:
        d = usage_report(mode, since, until, now)
    if args.json:
        print(json.dumps(d, indent=1, allow_nan=False))
    else:
        show(mode, d, top_limit)
    return 0

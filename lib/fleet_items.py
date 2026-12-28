#!/usr/bin/env python3
"""Work-item references in a lane's goal (issue #152): one lane per independent item, enforced.

A goal statement or launch note that names more than one issue or PR is a bundle. `fleet launch` refuses a worker
bundle without a reason (`--bundle-reason "<shared files or fixed order>"`, or the goal JSON's `bundleReason`),
records the items and the reason in the roster and in $FLEET_STATE/routing-log.jsonl, and `fleet ls` / `fleet tick`
flag a live lane whose current goal names several items with no reason.

A reference is one of:
  - an issue or PR URL: https://<host>/<owner>/<repo>/(issues|pull|pulls)/N, or .../-/(issues|merge_requests)/N
  - owner/repo#N (a cross-repo reference)
  - #N (a bare reference; folded into an owner/repo#N with the same number when one is present)
Anchors such as #issuecomment-123 or #L10 are not references. Keys are lowercased, so a URL and owner/repo#N of the
same item count once.

Only the goal statement counts (the goal string, or an object goal's title and objective), not phases or notes; a
prompt-mode launch counts the prompt text.

CLI (stdlib only; FLEET_STATE for state files):
  fleet_items.py refs [TEXT|-]                     one key per line
  fleet_items.py check (--goal FILE | --text FILE | --condition FILE) [--bundle-reason R] [--name NAME]
                                                   JSON {items, bundleReason, complexity, parent} on stdout, exit 0;
                                                   a bundle with no reason: "FAIL bundle: ..." on stderr, exit 1
  fleet_items.py log NAME JSON|-                   append a routing-log row (the check's JSON, - for stdin, plus name and at)
  fleet_items.py ls                                "<name>\\t<tag>" per roster lane whose goal names 2+ items
  fleet_items.py tick                              one "bundled: ..." line per live worker lane with no reason
"""
import datetime
import json
import os
import re
import sys
sys.path += {os.path.dirname(os.path.realpath(__file__))}.difference(sys.path)  # this file may be loaded on its own
import fleet_state_guard  # noqa: E402,F401  only the installed kit uses the real records

URL = re.compile(r'https?://[^\s/]+/((?:[A-Za-z0-9_.-]+/)+?[A-Za-z0-9_.-]+)/(?:-/)?'
                 r'(?:issues|pull|pulls|merge_requests)/(\d+)\b[^\s)\]>"\']*')
QUAL = re.compile(r'(?<![\w/.-])([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)#(\d+)(?![\w-])')
BARE = re.compile(r'(?<![\w/&#])#(\d+)(?![\w-])')
SPLIT_ABOVE = 5  # route.md: rate each item 1..10 and split anything above this into sub-lanes


def refs(text):
    """Distinct item keys in TEXT, in first-seen order: 'owner/repo#N' or '#N'."""
    text = text or ""
    keys = []

    def add(k):
        if k not in keys:
            keys.append(k)

    for m in URL.finditer(text):
        add('%s#%s' % (m.group(1).lower(), int(m.group(2))))
    text = URL.sub(' ', text)
    for m in QUAL.finditer(text):
        add('%s#%s' % (m.group(1).lower(), int(m.group(2))))
    text = QUAL.sub(' ', text)
    nums = set(k.rsplit('#', 1)[1] for k in keys)
    for m in BARE.finditer(text):
        n = str(int(m.group(1)))
        if n not in nums:
            add('#' + n)
            nums.add(n)
    return keys


def goal_statement(d):
    """The text a goal JSON states as its goal: the string, or an object's title and objective."""
    g = d.get('goal') if isinstance(d, dict) else None
    if isinstance(g, dict):
        return '\n'.join(str(g.get(k)) for k in ('title', 'objective') if isinstance(g.get(k), str))
    return g if isinstance(g, str) else ''


def load_goal(path):
    try:
        with open(path) as fh:
            d = json.load(fh)
        return d if isinstance(d, dict) else None
    except (IOError, OSError, ValueError):
        return None


def condition_goal(text):
    """Resolve the generated header (including spaces), or the first existing path in handwritten text."""
    text = text or ''
    generated = re.match(r'^/goal (?:--max [0-9]+ )?Work the living goal file (/[^\n]*?\.json)\. Read it\b', text)
    if generated:
        return generated.group(1)
    for m in re.finditer(r'(/[^\s\'"`]+\.json)\b', text):
        if os.path.isfile(m.group(1)):
            return m.group(1)
    return None


def _str(v):
    return v.strip() if isinstance(v, str) and v.strip() else ''


def assess(goal=None, text=None, reason=''):
    """{items, bundleReason, complexity, parent} for a goal JSON path or a plain text (prompt, condition)."""
    d = load_goal(goal) if goal else None
    if d is not None:
        items = refs(goal_statement(d))
        reason = _str(reason) or _str(d.get('bundleReason'))
        cx = d.get('complexity')
        cx = cx if isinstance(cx, int) and not isinstance(cx, bool) else None
        parent = _str(d.get('parent')) or None
        if not items and parent:  # a split sub-lane works part of its parent item: that is its one item
            items = refs(parent) or [parent]
    else:
        items, reason, cx, parent = refs(text or ''), _str(reason), None, None
    return {'items': items, 'bundleReason': reason or None, 'complexity': cx, 'parent': parent}


def refusal(name, a):
    n = len(a['items'])
    return ('bundle: %s names %d items (%s): one lane per independent item, so launch one lane per item; to bundle '
            'them, pass --bundle-reason "<shared files or fixed order>" (or set bundleReason in the goal file). '
            '(issue #152)' % (name or 'this lane', n, ', '.join(a['items'])))


def now():
    return datetime.datetime.now(datetime.timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')


def state_dir():
    return os.environ.get('FLEET_STATE') or os.path.expanduser('~/.local/state/fleet')


def log_row(name, a):
    row = dict(a)
    row.update({'at': now(), 'name': name, 'itemCount': len(a.get('items') or [])})
    cx = row.get('complexity')
    row['split'] = 'sub-lane of %s' % row['parent'] if row.get('parent') else (
        'needs split (rated %d > %d)' % (cx, SPLIT_ABOVE) if isinstance(cx, int) and cx > SPLIT_ABOVE else 'whole')
    p = os.path.join(state_dir(), 'routing-log.jsonl')
    os.makedirs(os.path.dirname(p), exist_ok=True)
    with open(p, 'a') as fh:
        fh.write(json.dumps(row, sort_keys=True) + '\n')


def lane_state(row):
    """(items, reason) for a roster row: re-read from its current goal file when there is one, else the row's."""
    gf = row.get('goalFile')
    if isinstance(gf, str) and gf and load_goal(gf) is not None:
        a = assess(goal=gf, reason=row.get('bundleReason') or '')
        return a['items'], a['bundleReason'] or ''
    items = row.get('items') if isinstance(row.get('items'), list) else []
    return items, _str(row.get('bundleReason'))


def load_roster():
    try:
        with open(os.path.join(state_dir(), 'roster.json')) as fh:
            r = json.load(fh)
        return r if isinstance(r, dict) else {}
    except (IOError, OSError, ValueError):
        return {}


def ls_tags(roster):
    out = []
    for n in sorted(roster):
        row = roster[n]
        if not isinstance(row, dict):
            continue
        items, reason = lane_state(row)
        if len(items) < 2:
            continue
        out.append((n, 'items=%d %s' % (len(items), ('bundle=%s' % json.dumps(reason)) if reason
                                         else 'BUNDLED-NO-REASON')))
    return out


def tick_lines(roster, live=None):
    """One line per live worker lane whose goal names 2+ items with no bundle reason. LIVE: names with a live pane
    (None: every roster row whose status is live or unset)."""
    out = []
    for n in sorted(roster):
        row = roster[n]
        if not isinstance(row, dict) or (row.get('role') or 'worker') != 'worker':
            continue
        if row.get('status') not in (None, 'live'):
            continue
        if live is not None and n not in live:
            continue
        items, reason = lane_state(row)
        if len(items) >= 2 and not reason:
            out.append('bundled: %s goal names %d items (%s) with no bundle reason; one lane per item, or set '
                       'bundleReason in its goal file (issue #152)' % (n, len(items), ', '.join(items)))
    return out


def _read(path):
    with open(path) as fh:
        return fh.read()


def main(argv):
    if not argv:
        sys.stderr.write(__doc__)
        return 2
    cmd, rest = argv[0], argv[1:]
    if cmd == 'condition-path':
        path = condition_goal(sys.stdin.read())
        if path:
            print(path)
        return 0
    if cmd == 'refs':
        t = sys.stdin.read() if not rest or rest[0] == '-' else ' '.join(rest)
        for k in refs(t):
            print(k)
        return 0
    if cmd == 'check':
        fl, i = {}, 0
        while i < len(rest):
            if rest[i] in ('--goal', '--text', '--condition', '--bundle-reason', '--name') and i + 1 < len(rest):
                fl[rest[i]] = rest[i + 1]
                i += 2
            else:
                sys.stderr.write('FAIL unknown arg %s\n' % rest[i])
                return 2
        reason = fl.get('--bundle-reason', '')
        if '--goal' in fl:
            a = assess(goal=fl['--goal'], reason=reason)
        elif '--condition' in fl:
            ct = _read(fl['--condition'])
            g = condition_goal(ct)  # a hand-written condition (no fleet-goal prefix) still counts its goal file
            a = assess(goal=g, reason=reason) if g and load_goal(g) is not None else assess(text=ct, reason=reason)
        elif '--text' in fl:
            a = assess(text=_read(fl['--text']), reason=reason)
        else:
            sys.stderr.write('FAIL check needs --goal, --text or --condition\n')
            return 2
        print(json.dumps(a))
        g = fl.get('--goal') or (condition_goal(_read(fl['--condition'])) if '--condition' in fl else None)
        if g and (load_goal(g) or {}).get('prLanes') is not None:  # issue #496: the shared PR lanes, and no other lane
            import fleet_pr_lanes
            why = fleet_pr_lanes.bundle_refusal(g, fl.get('--name'))
            if why:
                sys.stderr.write('FAIL %s\n' % why)
                return 1
        if len(a['items']) >= 2 and not a['bundleReason']:
            sys.stderr.write('FAIL %s\n' % refusal(fl.get('--name'), a))
            return 1
        return 0
    if cmd == 'log':
        log_row(rest[0], json.loads(sys.stdin.read() if rest[1] == '-' else rest[1]))  # '-': any length (#498)
        return 0
    if cmd == 'ls':
        for n, tag in ls_tags(load_roster()):
            print('%s\t%s' % (n, tag))
        return 0
    if cmd == 'tick':
        for ln in tick_lines(load_roster()):
            print(ln)
        return 0
    sys.stderr.write('FAIL unknown command %s\n' % cmd)
    return 2


if __name__ == '__main__':
    sys.exit(main(sys.argv[1:]))

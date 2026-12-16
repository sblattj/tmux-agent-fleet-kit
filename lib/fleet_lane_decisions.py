#!/usr/bin/env python3
"""Which decision-desk call authorized a lane (issue #854): Qn ids on the roster row, a Qn-to-lanes lookup, a backfill.

`fleet launch` records the call ids that authorized a lane, so the info pane can show "Q123 -> lane-a, lane-b" and
`fleet ls` can say why a lane exists. Where the ids come from, first hit wins:
  flag        `fleet launch --decision Qn[,Qn]`
  goal-field  the goal JSON's `authorizedBy` list (`fleet-goal new --decision Qn[,Qn]`). Not the goal's `decisions`
              list: that holds the lane's own answered calls, which never authorized the lane.
  task-line   a `TASK ... by human:Qn` line in the launch text (what a yes on a task call forwards to ROUTE)
  goal-text   the Qn refs in the goal statement (string, or an object's title and objective) and its `parent`
A prompt-mode launch has no goal: only the flag and TASK lines count, never a Qn mentioned in passing.

A call id is a capital Q and digits ("Q123"); a flag value may drop the Q ("123"). A lowercase q (a lane name such
as kit-x-q123) is not an id.

The roster row gets `decisionIds` (list) and `decisionSource` (one of the names above, or `backfill`); a launch with
no ids leaves the row as it was, so a relaunch keeps what the first launch recorded. Each recorded launch also appends
`{at, name, kind: "decisions", decisionIds, decisionSource}` to $FLEET_STATE/routing-log.jsonl.

API (the info pane imports this; stdlib only, reads need no lock):
  lanes_by_decision(roster=None) -> {qid: [lane names]} over every roster row (live, parked and done alike)
  decisions_of(lane, roster=None) -> the lane's decisionIds (a list, possibly empty; [] for an unknown lane)
  lanes_for(qid, roster=None)  -> [{name, status, role, decisionSource}] of every roster row naming qid, by name
  index(roster=None)           -> the same as lanes_by_decision
  row_ids(row)                 -> the decisionIds of one roster row (a list, possibly empty)

CLI:
  fleet_lane_decisions.py assess (--goal FILE | --text FILE | --condition FILE) [--decision LIST]
                                       JSON {decisionIds, decisionSource} (decisionSource null when none), exit 0;
                                       a malformed --decision: FAIL on stderr, exit 2
  fleet_lane_decisions.py record NAME JSON|-     merge into the roster row and append a routing-log row (no-op when
                                                 decisionIds is empty)
  fleet_lane_decisions.py lanes QID [--json]     one "<name>\\t<status>\\t<role>" per lane, or a JSON list
  fleet_lane_decisions.py map [--json]           "<qid>\\t<lane>,<lane>" per call, or a JSON object
  fleet_lane_decisions.py ls                     "<name>\\tdecisions=Q1,Q2" per roster lane with ids (for fleet ls)
  fleet_lane_decisions.py backfill [--apply] [--json]
                                       rows with no decisionIds whose goal file names a Qn (goal-field, then
                                       goal-text): dry run prints "would set NAME Q1,Q2 (source)"; --apply writes
                                       them with decisionSource "backfill" and prints "set ..."
"""
import datetime
import json
import os
import re
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)

import fleet_items  # noqa: E402

QID = re.compile(r'(?<![A-Za-z0-9_])Q(\d+)(?![A-Za-z0-9_])')
TASK_BY = re.compile(r'^\s*TASK\s.*\bby human:(Q\d+)\b', re.M)
FLAG_ID = re.compile(r'^Q?(\d+)$')


def _uniq(ids):
    out = []
    for i in ids:
        if i not in out:
            out.append(i)
    return out


def qids(text):
    """Distinct Qn ids in TEXT, first-seen order, normalized (Q007 -> Q7)."""
    return _uniq('Q%d' % int(m.group(1)) for m in QID.finditer(text or ''))


def task_ids(text):
    """The Qn of each `TASK ... by human:Qn` line in TEXT."""
    return _uniq('Q%d' % int(m.group(1)[1:]) for m in TASK_BY.finditer(text or ''))


def parse_flag(value):
    """--decision 'Q1,2, Q3' -> ['Q1','Q2','Q3']; ValueError on anything else."""
    out = []
    for part in re.split(r'[,\s]+', (value or '').strip()):
        if not part:
            continue
        m = FLAG_ID.match(part)
        if not m:
            raise ValueError('--decision takes call ids like Q123 (comma list), not %r' % part)
        out.append('Q%d' % int(m.group(1)))
    if not out:
        raise ValueError('--decision needs one or more call ids like Q123')
    return _uniq(out)


def goal_field(d):
    """The goal JSON's authorizedBy ids (strings like Q123), normalized."""
    v = d.get('authorizedBy') if isinstance(d, dict) else None
    if not isinstance(v, list):
        return []
    return _uniq('Q%d' % int(m.group(1)) for m in (FLAG_ID.match(x.strip()) for x in v if isinstance(x, str)) if m)


def goal_text_ids(d):
    """Qn refs in the goal statement and its parent."""
    parent = d.get('parent') if isinstance(d.get('parent'), str) else ''
    return qids(fleet_items.goal_statement(d) + '\n' + parent)


def assess(goal=None, text=None, flag=None):
    """{decisionIds, decisionSource} for a launch: goal JSON path and/or launch text, plus the --decision value."""
    if flag:
        return {'decisionIds': parse_flag(flag), 'decisionSource': 'flag'}
    d = fleet_items.load_goal(goal) if goal else None
    if d is not None:
        ids = goal_field(d)
        if ids:
            return {'decisionIds': ids, 'decisionSource': 'goal-field'}
    ids = task_ids(text)
    if ids:
        return {'decisionIds': ids, 'decisionSource': 'task-line'}
    if d is not None:
        ids = goal_text_ids(d)
        if ids:
            return {'decisionIds': ids, 'decisionSource': 'goal-text'}
    return {'decisionIds': [], 'decisionSource': None}


def now():
    return datetime.datetime.now(datetime.timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')


def state_dir():
    return os.environ.get('FLEET_STATE') or os.path.expanduser('~/.local/state/fleet')


def load_roster():
    try:
        with open(os.path.join(state_dir(), 'roster.json')) as fh:
            r = json.load(fh)
        return r if isinstance(r, dict) else {}
    except (IOError, OSError, ValueError):
        return {}


def row_ids(row):
    v = row.get('decisionIds') if isinstance(row, dict) else None
    return [x for x in v if isinstance(x, str)] if isinstance(v, list) else []


def _norm_qid(qid):
    m = FLAG_ID.match((qid or '').strip())
    if not m:
        raise ValueError('not a call id: %r' % qid)
    return 'Q%d' % int(m.group(1))


def lanes_for(qid, roster=None):
    """Every roster lane whose decisionIds name QID, sorted by name."""
    q = _norm_qid(qid)
    roster = load_roster() if roster is None else roster
    out = []
    for n in sorted(roster):
        row = roster[n]
        if isinstance(row, dict) and q in row_ids(row):
            out.append({'name': n, 'status': row.get('status') or 'live', 'role': row.get('role') or 'worker',
                        'decisionSource': row.get('decisionSource')})
    return out


def index(roster=None):
    """{qid: [lane names]} over the roster, qids in numeric order."""
    roster = load_roster() if roster is None else roster
    m = {}
    for n in sorted(roster):
        for q in row_ids(roster[n]):
            m.setdefault(q, []).append(n)
    return {q: m[q] for q in sorted(m, key=lambda s: int(s[1:]))}


lanes_by_decision = index


def decisions_of(lane, roster=None):
    """The decisionIds recorded on LANE's roster row ([] when none or no such lane)."""
    roster = load_roster() if roster is None else roster
    return row_ids(roster.get(lane))


def _merge(name, patch):
    import fleet_roster
    fleet_roster.merge(name, patch)


def _log(row):
    p = os.path.join(state_dir(), 'routing-log.jsonl')
    os.makedirs(os.path.dirname(p), exist_ok=True)
    with open(p, 'a') as fh:
        fh.write(json.dumps(row, sort_keys=True) + '\n')


def record(name, a):
    ids = a.get('decisionIds') or []
    if not ids:
        return False
    _merge(name, {'decisionIds': ids, 'decisionSource': a.get('decisionSource')})
    _log({'at': now(), 'name': name, 'kind': 'decisions', 'decisionIds': ids,
          'decisionSource': a.get('decisionSource')})
    return True


def backfill_plan(roster=None):
    """[(name, ids, source)] for rows with no decisionIds whose goal file names a Qn."""
    roster = load_roster() if roster is None else roster
    out = []
    for n in sorted(roster):
        row = roster[n]
        if not isinstance(row, dict) or row_ids(row):
            continue
        gf = row.get('goalFile')
        d = fleet_items.load_goal(gf) if isinstance(gf, str) and gf else None
        if d is None:
            continue
        ids, src = goal_field(d), 'goal-field'
        if not ids:
            ids, src = goal_text_ids(d), 'goal-text'
        if ids:
            out.append((n, ids, src))
    return out


def _read(path):
    with open(path) as fh:
        return fh.read()


def main(argv):
    if not argv:
        sys.stderr.write(__doc__)
        return 2
    cmd, rest = argv[0], argv[1:]
    js = '--json' in rest
    if cmd == 'assess':
        fl, i = {}, 0
        while i < len(rest):
            if rest[i] in ('--goal', '--text', '--condition', '--decision') and i + 1 < len(rest):
                fl[rest[i]] = rest[i + 1]
                i += 2
            else:
                sys.stderr.write('FAIL unknown arg %s\n' % rest[i])
                return 2
        goal, text = fl.get('--goal'), None
        if '--condition' in fl:
            text = _read(fl['--condition'])
            goal = goal or fleet_items.condition_goal(text)
        elif '--text' in fl:
            text = _read(fl['--text'])
        try:
            print(json.dumps(assess(goal=goal, text=text, flag=fl.get('--decision'))))
        except ValueError as e:
            sys.stderr.write('FAIL %s\n' % e)
            return 2
        return 0
    if cmd == 'record':
        if len(rest) != 2:
            sys.stderr.write('FAIL usage: record NAME JSON|-\n')
            return 2
        record(rest[0], json.loads(sys.stdin.read() if rest[1] == '-' else rest[1]))
        return 0
    if cmd == 'lanes':
        args = [a for a in rest if a != '--json']
        if len(args) != 1:
            sys.stderr.write('FAIL usage: lanes QID [--json]\n')
            return 2
        try:
            lanes = lanes_for(args[0])
        except ValueError as e:
            sys.stderr.write('FAIL %s\n' % e)
            return 2
        if js:
            print(json.dumps(lanes))
        else:
            for ln in lanes:
                print('%s\t%s\t%s' % (ln['name'], ln['status'], ln['role']))
        return 0
    if cmd == 'map':
        m = index()
        if js:
            print(json.dumps(m))
        else:
            for q, names in m.items():
                print('%s\t%s' % (q, ','.join(names)))
        return 0
    if cmd == 'ls':
        r = load_roster()
        for n in sorted(r):
            ids = row_ids(r[n])
            if ids:
                print('%s\tdecisions=%s' % (n, ','.join(ids)))
        return 0
    if cmd == 'backfill':
        apply = '--apply' in rest
        bad = [a for a in rest if a not in ('--apply', '--json')]
        if bad:
            sys.stderr.write('FAIL unknown arg %s\n' % bad[0])
            return 2
        plan = backfill_plan()
        if apply:
            for n, ids, _src in plan:
                _merge(n, {'decisionIds': ids, 'decisionSource': 'backfill'})
                _log({'at': now(), 'name': n, 'kind': 'decisions', 'decisionIds': ids, 'decisionSource': 'backfill'})
        if js:
            print(json.dumps({'applied': apply, 'rows': [{'name': n, 'decisionIds': ids, 'from': s}
                                                         for n, ids, s in plan]}))
        else:
            for n, ids, s in plan:
                print('%s %s %s (%s)' % ('set' if apply else 'would set', n, ','.join(ids), s))
            print('%d row(s) %s' % (len(plan), 'set' if apply else 'to set; rerun with --apply to write'))
        return 0
    sys.stderr.write('FAIL unknown command %s\n' % cmd)
    return 2


if __name__ == '__main__':
    sys.exit(main(sys.argv[1:]))

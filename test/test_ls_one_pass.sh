#!/usr/bin/env bash
# issue #517: fleet ls reads the roster in one pass. A copy of bin/ and lib/ runs with its python helpers (pane owner,
# items, mesh, side runs, acp host, cost and night footers) stubbed to fixed outputs, over a synthetic roster of 600
# lanes. Checks: the output matches a reference built from the same inputs byte for byte, the number of jq calls
# does not grow with the roster, and 600 lanes list well inside a time bound (a per-lane loop took over a minute).
set -u
. "$(dirname "$0")/scrub_secret_env.sh"
for v in $(env | sed -n 's/^\(FLEET_[A-Za-z0-9_]*\)=.*/\1/p'); do unset "$v"; done
HERE=$(cd "$(dirname "$0")" && pwd -P)
T=$(mktemp -d "${TMPDIR:-/tmp}/fleetlsone.XXXXXX")
trap 'rm -rf "${T:?}"' EXIT
export FLEET_STATE=$T/state FLEET_CONFIG_DIR=$T/config FLEET_TMUX_SOCKET=fleetlsone-$$ FLEET_TMUX_SESSION=fleetlsone
export LSONE_STUB=$T/stub
mkdir -p "$FLEET_STATE" "$FLEET_CONFIG_DIR" "$LSONE_STUB" "$T/kit" "$T/shim"
cp -R "$HERE/../bin" "$HERE/../lib" "$T/kit/"
FLEET=$T/kit/bin/fleet

FAILS=0
ok() { echo "PASS $1"; }
bad() { echo "FAIL $1"; FAILS=$((FAILS+1)); }

# Stubs: each prints $LSONE_STUB/<file> (when present); the acp host answers alive for names listed in acp_alive.
stub() { # helper-file stub-output-file
  printf '%s\n' 'import os, sys' "p = os.path.join(os.environ['LSONE_STUB'], '$2' + ('-gone' if '--gone' in sys.argv else ''))" \
    'sys.stdout.write(open(p).read() if os.path.exists(p) else "")' > "$T/kit/lib/$1"
}
stub fleet_pane_owner.py lanes
stub fleet_items.py itags
stub fleet_lane_decisions.py dtags  # issue #854: it imports fleet_items, so the stub above would print twice
stub fleet_tools_watch.py ttags  # issue #1163
stub fleet_mesh.py mesh
stub fleet_side.py sides
stub fleet_cost_mode.py cost
stub fleet_night.py night
cat > "$T/kit/lib/fleet_acp_host.py" <<'EOF'
import os, sys
if sys.argv[1:2] != ['alive']: sys.exit(2)
p = os.path.join(os.environ['LSONE_STUB'], 'acp_alive')
names = open(p).read().split('\n') if os.path.exists(p) else []
sys.exit(0 if sys.argv[2] in names else 1)
EOF

# jq shim: counts every jq call, then runs the real one
REALJQ=$(command -v jq)
printf '#!/bin/sh\necho x >> "%s"\nexec "%s" "$@"\n' "$T/jqcalls" "$REALJQ" > "$T/shim/jq"; chmod +x "$T/shim/jq"

# Synthetic roster and helper outputs: alive and dead panes, acp lanes up and down, no pane, a null or false or number
# field, no session id, mesh yes/no/missing, a duplicate mesh line (first wins), items, decisions and tools tags (alone and together), two side runs under one
# parent, a gone side run, both footers, and worker, desk and role-less rows with and without a recorded CLI source. Keys are written unsorted; fleet ls lists them sorted.
gen() { # count
  python3 - "$1" "$FLEET_STATE/roster.json" "$LSONE_STUB" <<'EOF'
import json, os, random, sys
n, roster, stub = int(sys.argv[1]), sys.argv[2], sys.argv[3]
random.seed(517)
r, lanes, acp, mesh, itags, dtags, ttags, sides = {}, [], [], [], [], [], [], []
names = ['lane-%04d' % i for i in range(n)]
random.shuffle(names)
for i, name in enumerate(names):
    k = i % 10
    row = {'cli': ['claude', 'codex', 'opencode'][i % 3], 'mode': ['goal', 'desk', 'prompt'][i % 3],
           'pane': '%%%d' % (100 + i), 'session_id': '00000000-0000-4000-8000-%012d' % i, 'pid': 4000 + i}
    if k == 0: row['transport'] = 'acp'; row.pop('pane'); (acp.append(name) if i % 20 == 0 else None)
    elif k == 1: row.pop('pane')
    elif k == 2: row['pane'] = None
    elif k == 3: row.pop('session_id')
    elif k == 4: row['mode'] = False
    elif k == 5: row['mode'] = 3
    if k in (6, 7, 8): lanes.append(name)
    if i % 4 == 0: mesh.append('%s yes' % name)
    elif i % 4 == 1: mesh.append('%s no' % name)
    if i % 37 == 0: mesh.append('%s no' % name)
    if i % 50 == 0: itags.append('%s\titems=2 bundle="share one file"' % name)
    if i % 45 == 0: dtags.append('%s\tdecisions=Q%d,Q%d' % (name, 1000 + i, 2000 + i))  # issue #854; i=0, 450 also carry items
    if i % 5 == 0: ttags.append('%s\ttools=base,agents ask=T%d:browser 12m' % (name, i))  # issue #1163
    if i % 7 == 0: row['role'] = 'worker'; row['cliSource'] = 'fallback'; row['fallbackReason'] = 'a reason'
    elif i % 7 == 1: row['role'] = 'decide'
    elif i % 7 == 2: row['cliSource'] = 'roles.toml'
    if i % 60 == 0: sides += ['%s\t  -> S%d relay host 1m/720m ? tok' % (name, i), '%s\t  -> S%d local 2m/720m ? tok' % (name, i + 1)]
    r[name] = row
json.dump(r, open(roster, 'w'), indent=2)
w = lambda f, lines: open(os.path.join(stub, f), 'w').write(''.join(l + '\n' for l in lines))
w('lanes', lanes); w('acp_alive', acp); w('mesh', mesh); w('itags', itags); w('dtags', dtags); w('ttags', ttags); w('sides', sides)
w('sides-gone', ['  -> S9999 gone parent-x']); w('cost', ['cost mode: on (test)']); w('night', ['night mode: off (test)'])
EOF
}

# Reference: what the per-lane loop printed, built straight from the inputs.
expect() {
  python3 - "$FLEET_STATE/roster.json" "$LSONE_STUB" <<'EOF'
import json, os, sys
roster, stub = sys.argv[1], sys.argv[2]
read = lambda f: open(os.path.join(stub, f)).read().split('\n') if os.path.exists(os.path.join(stub, f)) else []
r = json.load(open(roster))
lanes = set(read('lanes')); acp = set(x for x in read('acp_alive') if x)
mesh, itag, dtag, ttag, side = {}, {}, {}, {}, {}
for l in read('mesh'):
    w = l.split()
    if w and w[0] not in mesh: mesh[w[0]] = w[1] if len(w) > 1 else ''
for l in read('itags'):
    w = l.split('\t')
    if w[0] and w[0] not in itag: itag[w[0]] = w[1] if len(w) > 1 else ''
for l in read('dtags'):
    w = l.split('\t')
    if w[0] and w[0] not in dtag: dtag[w[0]] = w[1] if len(w) > 1 else ''
for l in read('ttags'):
    w = l.split('\t')
    if w[0] and w[0] not in ttag: ttag[w[0]] = w[1] if len(w) > 1 else ''
for l in read('sides'):
    w = l.split('\t')
    if w[0]: side.setdefault(w[0], []).append(w[1] if len(w) > 1 else '')
def f(v):
    if v is None or v is False: return ''
    return v if isinstance(v, str) else json.dumps(v)
out = []
for name in sorted(r):
    row = r[name]; pane = f(row.get('pane'))
    if f(row.get('transport')) == 'acp': pane = 'acp'; alive = 'alive' if name in acp else 'dead'
    else: alive = 'alive' if name in lanes else 'dead'
    t = itag.get(name, '')
    if dtag.get(name): t = (t + ' ' if t else '') + dtag[name]
    if ttag.get(name): t = (t + ' ' if t else '') + ttag[name]
    d = ''  # issue #754: a worker off the configured default (no roles.toml here: claude) is marked
    if f(row.get('role')) in ('worker', '') and f(row.get('mode')) != 'desk' and f(row.get('cli')) != 'claude':
        d = ' cli-default=claude source=' + (f(row.get('cliSource')) or 'unknown')
        if f(row.get('fallbackReason')): d += ' reason="%s"' % f(row.get('fallbackReason'))
    out.append('%s cli=%s mode=%s pane=%s %s mesh=%s session=%s%s%s' % (name, f(row.get('cli')), f(row.get('mode')),
               pane or '-', alive, mesh.get(name) or '?', f(row.get('session_id')), ' ' + t if t else '', d))
    out += side.get(name, [])
out += [l for l in read('sides-gone') + read('cost') + read('night') if l]
sys.stdout.write(''.join(l + '\n' for l in out))
EOF
}

run_ls() { # count -> times fleet ls on a fresh roster of that many lanes; sets ELAPSED (s) and JQ (calls)
  rm -f "$LSONE_STUB"/* "$T/jqcalls"
  gen "$1"
  expect > "$T/want.$1"
  local t0 t1
  t0=$(python3 -c 'import time;print(time.time())')
  PATH=$T/shim:$PATH bash "$FLEET" ls > "$T/got.$1" 2> "$T/err.$1"
  t1=$(python3 -c 'import time;print(time.time())')
  ELAPSED=$(python3 -c "print(round($t1 - $t0, 2))")
  JQ=$(wc -l < "$T/jqcalls" 2>/dev/null | tr -d ' ')
}

run_ls 600
if cmp -s "$T/want.600" "$T/got.600"; then ok "fleet ls on 600 lanes matches the reference byte for byte"
else bad "fleet ls on 600 lanes matches the reference byte for byte"; diff "$T/want.600" "$T/got.600" | head -20; fi
[ "$(wc -l < "$T/got.600" | tr -d ' ')" -gt 600 ] && ok "600 lanes listed plus side runs and footers" || bad "600 lanes listed plus side runs and footers"
grep -q '^lane-[0-9]* cli=[a-z]* mode=[a-z]* pane=acp alive ' "$T/got.600" && grep -q ' pane=acp dead ' "$T/got.600" \
  && ok "acp lanes read alive and dead from their host" || bad "acp lanes read alive and dead from their host"
grep -q ' pane=- dead mesh=' "$T/got.600" && grep -q ' mode= pane=' "$T/got.600" && grep -q ' mode=3 ' "$T/got.600" \
  && ok "no pane prints -, false prints empty, a number prints as is" || bad "no pane prints -, false prints empty, a number prints as is"
jq600=$JQ; echo "got.600 sha256: $(shasum -a 256 < "$T/got.600" | cut -c1-16)"
echo "fleet ls 600 lanes: ${ELAPSED}s, $jq600 jq calls"
python3 -c "import sys; sys.exit(0 if $ELAPSED < 30 else 1)" && ok "600 lanes list in under 30 s (${ELAPSED}s)" \
  || bad "600 lanes list in under 30 s (${ELAPSED}s)"

run_ls 6
cmp -s "$T/want.6" "$T/got.6" && ok "fleet ls on 6 lanes matches the reference" || bad "fleet ls on 6 lanes matches the reference"
[ -n "$jq600" ] && [ "$jq600" = "$JQ" ] && [ "$JQ" -le 2 ] && ok "jq calls stay at $JQ for 6 and 600 lanes" \
  || bad "jq calls stay flat (6 lanes: $JQ, 600 lanes: $jq600)"

# an empty roster object lists no lanes but keeps the gone side runs and the footers
rm -f "$LSONE_STUB"/*; echo '{}' > "$FLEET_STATE/roster.json"
printf '  -> S1 gone p\n' > "$LSONE_STUB/sides-gone"; printf 'cost mode: on (test)\n' > "$LSONE_STUB/cost"
[ "$(bash "$FLEET" ls 2>/dev/null)" = "$(printf '  -> S1 gone p\ncost mode: on (test)')" ] \
  && ok "an empty roster object prints only the gone side runs and footers" || bad "an empty roster object prints only the gone side runs and footers"

[ "$FAILS" -eq 0 ] || { echo "$FAILS FAIL"; exit 1; }
echo "ALL PASS"

#!/usr/bin/env bash
# test_cdp_runtime.sh: bin/fleet-cdp-toolkit picks a runtime cdp-toolkit's engines accept (bun >=1.1, else node >=22),
# looking past PATH into fnm, nvm and Homebrew installs, and fails with one line when none qualifies (issue #127).
# Every runtime is a stub under a scratch HOME; each run gets env -i with a PATH of stubs + /usr/bin:/bin, so this
# machine's own node, bun, fnm and Homebrew never leak in.
set -u
SRC=$(cd "$(dirname "$0")/.." && pwd -P)
tmp=$(mktemp -d "${TMPDIR:-/tmp}/fleet-test-cdp-rt.XXXXXX"); tmp=$(cd "$tmp" && pwd -P)
trap 'rm -rf "${tmp:?}"' EXIT
fails=0
pass() { printf 'PASS %s\n' "$1"; }
fail() { printf 'FAIL %s\n' "$1"; fails=$((fails + 1)); }
eq() { if [ "$2" = "$3" ]; then pass "$1"; else fail "$1 (want '$3' got '$2')"; fi; }
W=$SRC/bin/fleet-cdp-toolkit
V=$("$W" version)
# a stub runtime: --version prints its version; any other call records "<its own path> <args>" in $tmp/argv
stub() { # stub <path> <version>
  mkdir -p "$(dirname "$1")"
  printf '#!/bin/sh\nif [ "$1" = --version ]; then echo %s; exit 0; fi\nprintf "%%s\\n" "$0" "$@" > %s/argv\n' "$2" "$tmp" > "$1"
  chmod +x "$1"
}
# a fresh world per case: scratch HOME, an empty PATH dir, no brew, the pin "installed" under FLEET_CDP_HOME
case_n=0
world() {
  case_n=$((case_n + 1)); H=$tmp/c$case_n/home; PB=$tmp/c$case_n/pathbin; BREW=$tmp/c$case_n/brew; CH=$tmp/c$case_n/cdphome
  mkdir -p "$H" "$PB" "$BREW"
  D=$CH/$V/node_modules/cdp-toolkit; mkdir -p "$D/dist"
  printf '{"name":"cdp-toolkit","version":"%s","bin":{"cdp-toolkit":"dist/mcp.js","cdp":"dist/cli.js"}}\n' "$V" > "$D/package.json"
  : > "$D/dist/mcp.js"; : > "$D/dist/cli.js"
  rm -f "$tmp/argv"
}
run() { # run the wrapper in the current world with a clean env; extra NAME=VALUE pairs go before the command
  env -i HOME="$H" PATH="$PB:/usr/bin:/bin" TMPDIR="$tmp" FLEET_CDP_HOME="$CH" FLEET_CDP_BREW_PREFIXES="$BREW" "$@"
}
picked() { head -1 "$tmp/argv" 2>/dev/null; }
FNM=.local/share/fnm/node-versions

# 1. node 20 on PATH, fnm node 22: the fnm one runs the installed server
world; stub "$PB/node" v20.11.0; stub "$H/$FNM/v22.3.0/installation/bin/node" v22.3.0
run "$W" mcp --transport stdio 2>"$tmp/err"
eq "PATH node 20 + fnm node 22: fnm node is picked" "$(picked)" "$H/$FNM/v22.3.0/installation/bin/node"
eq "  and it runs the installed server bin with the args" "$(sed -n '2,$p' "$tmp/argv" | paste -sd' ' -)" "$D/dist/mcp.js --transport stdio"

# 2. no node on PATH, fnm node 22: picked
world; stub "$H/$FNM/v22.3.0/installation/bin/node" v22.3.0
run "$W" mcp 2>"$tmp/err"
eq "no node on PATH + fnm node 22: fnm node is picked" "$(picked)" "$H/$FNM/v22.3.0/installation/bin/node"

# 3. only node 20 anywhere: one-line error naming what was found and what is needed, nonzero, nothing run
world; stub "$PB/node" v20.11.0; stub "$H/$FNM/v20.19.0/installation/bin/node" v20.19.0
run "$W" mcp >"$tmp/out" 2>"$tmp/err"; r=$?
if [ "$r" != 0 ]; then pass "only node 20: exit nonzero"; else fail "only node 20: exit nonzero"; fi
eq "only node 20: exactly one line on stderr" "$(wc -l < "$tmp/err" | tr -d ' ')" 1
e=$(cat "$tmp/err")
for want in v20.11.0 v20.19.0 'node >=22' "cdp-toolkit@$V"; do
  case $e in *"$want"*) pass "only node 20: the line names $want" ;; *) fail "only node 20: the line names $want (got: $e)" ;; esac
done
if [ ! -e "$tmp/argv" ]; then pass "only node 20: nothing is run"; else fail "only node 20: nothing is run"; fi

# 3b. no runtime anywhere: the same one line, not a silent exit (issue #473)
world; run "$W" mcp >"$tmp/out" 2>"$tmp/err"; r=$?
eq "no runtime at all: exit 1" "$r" 1
eq "no runtime at all: exactly one line on stderr" "$(wc -l < "$tmp/err" | tr -d ' ')" 1
case $(cat "$tmp/err") in "FAIL fleet-cdp-toolkit: "*"found none "*) pass "no runtime at all: the line says so" ;; *) fail "no runtime at all: the line says so (got: $(cat "$tmp/err"))" ;; esac
# 3c. a node that can't run is passed over, and named when it is the only one
world; printf '#!/bin/sh\nexit 126\n' > "$PB/node"; chmod +x "$PB/node"
run "$W" mcp >"$tmp/out" 2>"$tmp/err"
case $(cat "$tmp/err") in *"found node ? ($PB/node)"*) pass "only a broken node: the line names it" ;; *) fail "only a broken node: the line names it (got: $(cat "$tmp/err"))" ;; esac
stub "$H/$FNM/v22.3.0/installation/bin/node" v22.3.0; run "$W" mcp 2>/dev/null
eq "a broken node on PATH + fnm node 22: fnm node is picked" "$(picked)" "$H/$FNM/v22.3.0/installation/bin/node"
# 3d. the pick runs by absolute path, so a colon in FNM_DIR or HOME is fine
world; stub "$H/co:lon/node-versions/v22.3.0/installation/bin/node" v22.3.0; run FNM_DIR="$H/co:lon" "$W" mcp 2>/dev/null
eq "the only node is under an FNM_DIR with a colon: picked" "$(picked)" "$H/co:lon/node-versions/v22.3.0/installation/bin/node"
world; H=$H:x; stub "$H/$FNM/v22.3.0/installation/bin/node" v22.3.0; run "$W" mcp 2>/dev/null
eq "the only node is under a HOME with a colon: picked" "$(picked)" "$H/$FNM/v22.3.0/installation/bin/node"

# 4. bun present: bun is used, even with a node 22 around
world; stub "$PB/bun" 1.2.4; stub "$PB/node" v22.3.0
run "$W" mcp 2>"$tmp/err"
eq "bun >=1.1 on PATH: bun is used" "$(picked)" "$PB/bun"

# 5. bun older than 1.1 is skipped for a good node
world; stub "$PB/bun" 1.0.9; stub "$H/$FNM/v22.3.0/installation/bin/node" v22.3.0
run "$W" mcp 2>"$tmp/err"
eq "bun 1.0 on PATH: skipped for fnm node 22" "$(picked)" "$H/$FNM/v22.3.0/installation/bin/node"

# 6. fnm: the default alias wins over the newest install; without an alias the newest qualifying one wins
world; stub "$H/$FNM/v22.3.0/installation/bin/node" v22.3.0; stub "$H/$FNM/v24.1.0/installation/bin/node" v24.1.0
stub "$H/$FNM/v18.20.0/installation/bin/node" v18.20.0
mkdir -p "$H/.local/share/fnm/aliases"; ln -s "$H/$FNM/v22.3.0/installation" "$H/.local/share/fnm/aliases/default"
run "$W" mcp 2>/dev/null
eq "fnm default alias wins over the newest install" "$(picked)" "$H/$FNM/v22.3.0/installation/bin/node"
rm "$H/.local/share/fnm/aliases/default"; rm -f "$tmp/argv"
run "$W" mcp 2>/dev/null
eq "fnm without a default alias: the newest install (24 over 22, not 18)" "$(picked)" "$H/$FNM/v24.1.0/installation/bin/node"
# a default alias pointing at an old node falls through to the newest that qualifies
ln -s "$H/$FNM/v18.20.0/installation" "$H/.local/share/fnm/aliases/default"; rm -f "$tmp/argv"
run "$W" mcp 2>/dev/null
eq "fnm default alias on node 18: falls through to the newest that qualifies" "$(picked)" "$H/$FNM/v24.1.0/installation/bin/node"

# 7. FNM_DIR is honored
world; stub "$tmp/c$case_n/fnmdir/node-versions/v23.0.0/installation/bin/node" v23.0.0
run FNM_DIR="$tmp/c$case_n/fnmdir" "$W" mcp 2>/dev/null
eq "FNM_DIR is honored" "$(picked)" "$tmp/c$case_n/fnmdir/node-versions/v23.0.0/installation/bin/node"

# 8. nvm: the newest install under ~/.nvm
world; stub "$H/.nvm/versions/node/v20.0.0/bin/node" v20.0.0; stub "$H/.nvm/versions/node/v22.1.0/bin/node" v22.1.0
run "$W" mcp 2>/dev/null
eq "nvm: the newest install qualifies" "$(picked)" "$H/.nvm/versions/node/v22.1.0/bin/node"

# 9. Homebrew: node@NN when the plain node is too old
world; stub "$BREW/bin/node" v20.1.0; stub "$BREW/opt/node@20/bin/node" v20.1.0; stub "$BREW/opt/node@22/bin/node" v22.9.0
run "$W" mcp 2>/dev/null
eq "Homebrew: node@22 when bin/node is 20" "$(picked)" "$BREW/opt/node@22/bin/node"

# 10. the picked node's dir leads PATH, so the npx fallback and npm install use its siblings
world; N=$H/$FNM/v22.3.0/installation/bin; stub "$N/node" v22.3.0; stub "$N/npx" 10.0.0; stub "$N/npm" 10.0.0
rm -rf "${CH:?}"
run "$W" mcp 2>/dev/null
eq "not installed, fnm node: falls back to the npx next to it" "$(paste -sd' ' "$tmp/argv")" "$N/npx -y -p cdp-toolkit@$V cdp-toolkit"
rm -f "$tmp/argv"; run "$W" install >/dev/null 2>&1
eq "install with fnm node: runs the npm next to it" "$(head -1 "$tmp/argv" 2>/dev/null)" "$N/npm"

# 11. FLEET_CDP_RUNTIME=node skips bun; FLEET_CDP_RUNTIME=bun with no usable bun is the one-line error
world; stub "$PB/bun" 1.2.4; stub "$PB/node" v22.3.0
run FLEET_CDP_RUNTIME=node "$W" mcp 2>/dev/null
eq "FLEET_CDP_RUNTIME=node: node even with bun present" "$(picked)" "$PB/node"
world; stub "$PB/node" v22.3.0
run FLEET_CDP_RUNTIME=bun "$W" mcp >/dev/null 2>"$tmp/err"; r=$?
if [ "$r" != 0 ] && [ "$(wc -l < "$tmp/err" | tr -d ' ')" = 1 ]; then pass "FLEET_CDP_RUNTIME=bun without bun: one-line error"
else fail "FLEET_CDP_RUNTIME=bun without bun: one-line error (exit $r, stderr: $(cat "$tmp/err"))"; fi

# 12. version/spec/check/path never need a runtime
world
eq "version works with no runtime at all" "$(run "$W" version)" "$V"

[ "$fails" = 0 ] && echo "ALL PASS" || echo "$fails FAIL"
[ "$fails" = 0 ]

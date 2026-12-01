#!/usr/bin/env bash
# test_ui_version.sh: the Fleet UI app's version is one value, kept in four files, and a ui-v* tag must equal it.
#
#   ui/VERSION                         the source of truth (the app's own line, separate from the kit's VERSION)
#   ui/src-tauri/tauri.conf.json       "version" (what the bundles are named and stamped with)
#   ui/package.json                    "version"
#   ui/src-tauri/Cargo.toml            [package] version
#
# Usage:
#   test/test_ui_version.sh                        run the whole test: the repo check, the checker's own self-tests
#                                                  on temp copies, and the release workflow's lint
#   test/test_ui_version.sh --check [--tag T] [--root DIR]
#                                                  only the version check (what .github/workflows/ui-release.yml
#                                                  runs); with --tag, T must be exactly ui-v<ui/VERSION>
# One PASS/FAIL line per assertion. Exit 1 on any FAIL.
set -u
ROOT=$(cd "$(dirname "$0")/.." && pwd -P)
SELF="$ROOT/test/test_ui_version.sh"
WORKFLOW=.github/workflows/ui-release.yml

# --- the checker -----------------------------------------------------------------------------------------------

json_version() { # file -> its top-level "version", or empty
  python3 -c 'import json,sys
try:
    v = json.load(open(sys.argv[1])).get("version")
except Exception:
    v = None
print(v if isinstance(v, str) else "")' "$1" 2>/dev/null
}

cargo_version() { # Cargo.toml -> [package] version, or empty
  awk '
    /^[[:space:]]*\[/ { in_pkg = ($0 ~ /^[[:space:]]*\[package\][[:space:]]*$/); next }
    in_pkg && /^[[:space:]]*version[[:space:]]*=/ {
      v = $0; sub(/^[^=]*=[[:space:]]*"/, "", v); sub(/".*$/, "", v); print v; exit
    }' "$1" 2>/dev/null
}

# check <root> <tag or empty>: prints one line per assertion, returns 1 on any mismatch.
check() {
  local root=$1 tag=$2 bad=0 want conf pkg cargo
  if [ ! -f "$root/ui/VERSION" ]; then
    printf 'FAIL ui-version: ui/VERSION is missing\n'; return 1
  fi
  want=$(tr -d '[:space:]' < "$root/ui/VERSION")
  # X.Y.Z only: the Windows MSI bundler refuses a pre-release suffix, so the app line has none.
  if printf '%s' "$want" | grep -Eq '^(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)$'; then
    printf 'PASS ui-version: ui/VERSION is %s (X.Y.Z)\n' "$want"
  else
    printf 'FAIL ui-version: ui/VERSION is %q, want X.Y.Z\n' "$want"; bad=1
  fi
  conf=$(json_version "$root/ui/src-tauri/tauri.conf.json")
  pkg=$(json_version "$root/ui/package.json")
  cargo=$(cargo_version "$root/ui/src-tauri/Cargo.toml")
  for pair in "ui/src-tauri/tauri.conf.json version|$conf" "ui/package.json version|$pkg" \
    "ui/src-tauri/Cargo.toml [package] version|$cargo"; do
    local label=${pair%%|*} got=${pair#*|}
    if [ "$got" = "$want" ]; then
      printf 'PASS ui-version: %s = %s\n' "$label" "$got"
    else
      printf 'FAIL ui-version: %s is %q, ui/VERSION is %q\n' "$label" "$got" "$want"; bad=1
    fi
  done
  if [ -n "$tag" ]; then
    if [ "$tag" = "ui-v$want" ]; then
      printf 'PASS ui-version: tag %s = ui-v<ui/VERSION>\n' "$tag"
    else
      printf 'FAIL ui-version: tag %s, want ui-v%s (bump all four files, or retag)\n' "$tag" "$want"; bad=1
    fi
  fi
  return $bad
}

if [ "${1:-}" = "--check" ]; then
  shift
  tag='' root=$ROOT
  while [ $# -gt 0 ]; do
    case $1 in
      --tag) tag=${2:-}; shift 2 ;;
      --root) root=${2:-}; shift 2 ;;
      *) printf 'usage: %s --check [--tag ui-vX.Y.Z] [--root DIR]\n' "$0" >&2; exit 2 ;;
    esac
  done
  if check "$root" "$tag"; then exit 0; fi
  printf 'FAIL ui-version: the app version files disagree (see docs/ui/release.md)\n'
  exit 1
fi

# --- the test --------------------------------------------------------------------------------------------------

fails=0
pass() { printf 'PASS %s\n' "$1"; }
fail() { printf 'FAIL %s\n' "$1"; fails=$((fails + 1)); }
tmp=$(mktemp -d "${TMPDIR:-/tmp}/fleet-test-ui-version.XXXXXX")
trap 'rm -rf "$tmp"' EXIT

# eq <label> <got> <want>
eq() { if [ "$2" = "$3" ]; then pass "$1"; else fail "$1 (got: $2, want: $3)"; fi; }

# 1. the repo itself agrees, and a tag built from ui/VERSION passes
v=$(tr -d '[:space:]' < "$ROOT/ui/VERSION")
if out=$(bash "$SELF" --check --tag "ui-v$v" 2>&1); then
  pass "repo: four version files agree and tag ui-v$v passes"
else
  fail "repo: version files or tag disagree:
$out"
fi

# 2. self-tests on temp copies: each mismatch must fail (a check that cannot fail proves nothing)
mkcopy() { # dir: a minimal copy of the four files
  mkdir -p "$1/ui/src-tauri"
  cp "$ROOT/ui/VERSION" "$ROOT/ui/package.json" "$1/ui/"
  cp "$ROOT/ui/src-tauri/tauri.conf.json" "$ROOT/ui/src-tauri/Cargo.toml" "$1/ui/src-tauri/"
}
set_json() { # file version
  python3 -c 'import json,sys
p = sys.argv[1]; d = json.load(open(p)); d["version"] = sys.argv[2]
open(p, "w").write(json.dumps(d, indent=2) + "\n")' "$1" "$2"
}
set_cargo() { # file version: only the [package] version line
  awk -v nv="$2" '
    /^[[:space:]]*\[/ { in_pkg = ($0 ~ /^[[:space:]]*\[package\][[:space:]]*$/) }
    in_pkg && !done && /^[[:space:]]*version[[:space:]]*=/ { print "version = \"" nv "\""; done = 1; next }
    { print }' "$1" > "$1.new" && mv "$1.new" "$1"
}
set_all() { # dir version: all four files
  printf '%s\n' "$2" > "$1/ui/VERSION"
  set_json "$1/ui/src-tauri/tauri.conf.json" "$2"; set_json "$1/ui/package.json" "$2"
  set_cargo "$1/ui/src-tauri/Cargo.toml" "$2"
}
expect_check() { # label want-exit root tag
  local rc
  bash "$SELF" --check --root "$3" ${4:+--tag "$4"} >/dev/null 2>&1; rc=$?
  eq "$1" "exit $rc" "exit $2"
}

c=$tmp/control; mkcopy "$c"
expect_check "control: an untouched copy passes with its tag" 0 "$c" "ui-v$v"
expect_check "control: an untouched copy passes with no tag (dry run)" 0 "$c" ""
expect_check "a tag ahead of ui/VERSION fails" 1 "$c" "ui-v9.9.9"
expect_check "the kit's tag form v$v (no ui- prefix) fails" 1 "$c" "v$v"

d=$tmp/conf; mkcopy "$d"; set_json "$d/ui/src-tauri/tauri.conf.json" 9.9.9
expect_check "tauri.conf.json version off by itself fails" 1 "$d" ""
d=$tmp/pkg; mkcopy "$d"; set_json "$d/ui/package.json" 9.9.9
expect_check "ui/package.json version off by itself fails" 1 "$d" ""
d=$tmp/cargo; mkcopy "$d"; set_cargo "$d/ui/src-tauri/Cargo.toml" 9.9.9
eq "self-test: set_cargo rewrote only the [package] version" \
  "$(grep -c '^version = "9.9.9"' "$d/ui/src-tauri/Cargo.toml")" 1
expect_check "Cargo.toml [package] version off by itself fails" 1 "$d" ""
d=$tmp/ver; mkcopy "$d"; printf '9.9.9\n' > "$d/ui/VERSION"
expect_check "ui/VERSION off by itself fails" 1 "$d" ""
d=$tmp/all; mkcopy "$d"; set_all "$d" 9.9.9
expect_check "all four bumped together pass with ui-v9.9.9" 0 "$d" "ui-v9.9.9"
expect_check "all four bumped, old tag ui-v$v fails" 1 "$d" "ui-v$v"
d=$tmp/pre; mkcopy "$d"; set_all "$d" 9.9.9-rc.1
expect_check "a pre-release version (MSI refuses it) fails even when all four agree" 1 "$d" "ui-v9.9.9-rc.1"
d=$tmp/missing; mkcopy "$d"; rm "$d/ui/VERSION"
expect_check "a missing ui/VERSION fails" 1 "$d" ""

# 3. the release workflow: right trigger, version gate first, no release on a dry run, the kit's releases untouched
wf=$ROOT/$WORKFLOW
if [ ! -f "$wf" ]; then
  fail "workflow: $WORKFLOW exists"
else
  pass "workflow: $WORKFLOW exists"
  wfj=$tmp/wf.json
  if ruby -ryaml -rjson -e 'puts JSON.generate(YAML.safe_load(File.read(ARGV[0]), aliases: true))' "$wf" > "$wfj" 2>/dev/null \
    || python3 -c 'import json,sys,yaml; print(json.dumps(yaml.safe_load(open(sys.argv[1]))))' "$wf" > "$wfj" 2>/dev/null; then
    # YAML 1.1 reads the bare key `on` as true, so the trigger block can come back under "true".
    py() { python3 -c "import json,sys; w=json.load(open(sys.argv[1])); on=w.get('on') or w.get('true') or {}; $1" "$wfj" 2>&1; }
    eq "workflow: push trigger is tags ['ui-v*'] only" "$(py 'print(on["push"])')" "{'tags': ['ui-v*']}"
    eq "workflow: triggers are push and workflow_dispatch only" "$(py 'print(sorted(on))')" "['push', 'workflow_dispatch']"
    eq "workflow: top-level permissions are contents: read" "$(py 'print(w.get("permissions"))')" "{'contents': 'read'}"
    eq "workflow: release job runs only on a ui-v* tag push" "$(py 'print(w["jobs"]["release"]["if"])')" \
      "github.event_name == 'push' && startsWith(github.ref, 'refs/tags/ui-v')"
    eq "workflow: the release job alone gets contents: write" \
      "$(py 'print(sorted(j for j,v in w["jobs"].items() if (v.get("permissions") or {}).get("contents")=="write"))')" "['release']"
    eq "workflow: release needs version and build" "$(py 'print(sorted(w["jobs"]["release"]["needs"]))')" "['build', 'version']"
    eq "workflow: build needs the version gate" "$(py 'print(w["jobs"]["build"]["needs"])')" version
    eq "workflow: matrix is macOS arm64 + x64, Windows, Linux" \
      "$(py 'print(sorted(m["label"] for m in w["jobs"]["build"]["strategy"]["matrix"]["include"]))')" \
      "['linux-x64', 'macos-arm64', 'macos-x64', 'windows-x64']"
    eq "workflow: version gate runs test_ui_version.sh --check" "$(grep -c 'bash test/test_ui_version.sh --check' "$wf")" 2
    eq "workflow: the ui release never takes Latest from the kit's v* line" "$(grep -cE 'gh release create .*--latest=false' "$wf")" 1
    eq "workflow: uses no secret but GITHUB_TOKEN" "$(grep -oE 'secrets\.[A-Za-z_]+' "$wf" | sort -u | tr '\n' ' ')" "secrets.GITHUB_TOKEN "
  else
    fail "workflow: parses as YAML (needs ruby or python3 yaml)"
  fi
  if command -v actionlint >/dev/null 2>&1; then
    if out=$(cd "$ROOT" && actionlint "$WORKFLOW" 2>&1); then pass "workflow: actionlint clean"; else fail "workflow: actionlint:
$out"; fi
  else
    printf 'SKIP workflow: actionlint not installed here (brew install actionlint)\n'
  fi
fi

echo "---"
if [ $fails -gt 0 ]; then echo "FAIL test_ui_version.sh: $fails failure(s)"; exit 1; fi
echo "PASS test_ui_version.sh"

#!/usr/bin/env bash
# Exercise the destination hook through shipped fleet entry points using local tags and release tarballs.
set -euo pipefail
ROOT=$(cd "$(dirname "$0")/.." && pwd -P)
tmp=$(mktemp -d "${TMPDIR:-/tmp}/fleet-test-update-migration.XXXXXX")
tmp=$(cd "$tmp" && pwd -P)
trap 'rm -rf "${tmp:?}"' EXIT

isolated() {
  env -i PATH="$PATH" HOME="$tmp/git-home" GIT_CONFIG_NOSYSTEM=1 \
    GIT_AUTHOR_NAME=fixture GIT_AUTHOR_EMAIL=fixture@example.invalid \
    GIT_COMMITTER_NAME=fixture GIT_COMMITTER_EMAIL=fixture@example.invalid "$@"
}
g() { isolated git -C "$tmp/src" "$@"; }
assert() {
  local label=$1
  shift
  if "$@"; then
    printf 'PASS %s\n' "$label"
  else
    printf 'FAIL %s\n%s\n' "$label" "${out:-}" >&2
    exit 1
  fi
}
has() { [[ $1 == *"$2"* ]]; }
lacks() { ! has "$@"; }

mkdir -p "$tmp/git-home" "$tmp/tarballs"
isolated git init -q --bare -b fixture "$tmp/origin.git"
# Use full, shipped 0.x trees as the starting points. The bridge and 1.0 tags exist only in this fixture.
isolated git clone -q --shared --no-tags --no-checkout "$ROOT" "$tmp/src"
g checkout -q -B fixture "$(git -C "$ROOT" rev-parse 'v0.73.1^{commit}')"
cp "$ROOT/bin/fleet-update" "$tmp/src/bin/fleet-update"
cp "$ROOT/install/rules.sh" "$tmp/src/install/rules.sh"
printf '0.99.0\n' > "$tmp/src/VERSION"
g add VERSION bin/fleet-update install/rules.sh
g commit -qm bridge
g tag -a v0.99.0 -m bridge

cat > "$tmp/src/lib/fleet_update_migration.py" <<'PY'
import argparse
import os
from pathlib import Path
from update_fixture import DESTINATION

parser = argparse.ArgumentParser()
parser.add_argument("--from", dest="source", required=True)
parser.add_argument("--to", required=True)
parser.add_argument("--install-root", type=Path, required=True)
mode = parser.add_mutually_exclusive_group()
mode.add_argument("--dry-run", action="store_true")
mode.add_argument("--check", action="store_true")
args = parser.parse_args()

loaded = Path(__file__).resolve().parents[1]
install = args.install_root
assert install == install.resolve()
assert (loaded / "VERSION").read_text().strip() == DESTINATION
assert args.to == f"v{DESTINATION}"
settings = Path(os.environ["FLEET_CONFIG_DIR"])
state = Path(os.environ["FLEET_STATE"])
stamp = state / "migrated"
if args.check:
    assert loaded == install and args.source == args.to
    if not stamp.exists():
        print("migration pending: run fleet update")
    raise SystemExit(0)
mode = "preview" if args.dry_run else "apply"
where = "installed" if loaded == install else "staged"
print(f"{mode} {args.source} -> {args.to} ({where})")
if (settings / "reject").exists():
    print("fixture rejected migration")
    raise SystemExit(19)
if not args.dry_run:
    assert loaded == install
    if not stamp.exists():
        # The updater must invoke migration before refreshing installed rules.
        assert (settings / "AGENTS.fleet.md").read_text() == "STALE\n"
        stamp.write_text(args.source + "\n")
PY
printf 'DESTINATION = "1.0.0"\n' > "$tmp/src/lib/update_fixture.py"
printf '1.0.0\n' > "$tmp/src/VERSION"
g add VERSION lib/fleet_update_migration.py lib/update_fixture.py
g commit -qm major
g tag -a v1.0.0 -m major
for tag in v0.99.0 v1.0.0; do
  g archive --format=tar.gz --prefix="kit with spaces/" -o "$tmp/tarballs/$tag.tar.gz" "$tag"
done
for tag in v0.10.0 v0.11.0 v0.72.0 v0.73.1; do
  sha=$(git -C "$ROOT" rev-parse "refs/tags/$tag")
  g push -q "$tmp/origin.git" "$sha:refs/tags/$tag"
done
g push -q "$tmp/origin.git" v0.99.0 "v0.99.0^{}:refs/heads/fixture"

fleet_case() {
  env -i PATH="$PATH" HOME="$case_dir/home" TMPDIR="$case_dir/tmp" GIT_CONFIG_NOSYSTEM=1 \
    FLEET_PREFIX="$case_dir/prefix" FLEET_STATE="$case_dir/state" FLEET_CONFIG_DIR="$case_dir/config" \
    FLEET_UPDATE_API="file://$case_dir/api" FLEET_UPDATE_TARBALLS="file://$tmp/tarballs" \
    "$case_dir/prefix/bin/fleet" "$@"
}
point_release() {
  printf '{"tag_name":"%s"}\n' "$1" > "$case_dir/api/releases/latest"
}
available_major() {
  g push -q "$tmp/origin.git" v1.0.0
  point_release v1.0.0
}
setup_case() {
  local tag=$1 kind=$2 name=$3
  case_dir="$tmp/$name"
  kit="$case_dir/kit with spaces"
  mkdir -p "$case_dir"/{api/releases,config,home,prefix/bin,state,tmp}
  if [ "$kind" = git ]; then
    isolated git clone -q "$tmp/origin.git" "$kit"
    isolated git -C "$kit" checkout -q --detach "refs/tags/$tag^{commit}"
    isolated git -C "$kit" remote set-url origin ../../origin.git
  else
    git -C "$ROOT" archive --prefix="kit with spaces/" "$tag" | tar -xf - -C "$case_dir"
  fi
  ln -s "$kit/bin/fleet" "$case_dir/prefix/bin/fleet"
  printf 'STALE\n' > "$case_dir/config/AGENTS.fleet.md"
  point_release v0.99.0
}
snapshot() {
  python3 - "$case_dir" <<'PY'
import hashlib
from pathlib import Path
import sys

root = Path(sys.argv[1])
for p in sorted(root.rglob("*")):
    print(p.relative_to(root), end=" ")
    if p.is_symlink():
        print(p.readlink())
    elif p.is_file():
        print(hashlib.sha256(p.read_bytes()).hexdigest(), p.stat().st_mtime_ns)
    else:
        print()
PY
}
update() {
  rc=0
  out=$(fleet_case update "$@" 2>&1) || rc=$?
}

for tag in v0.72.0 v0.73.1; do
  for kind in git tree; do
    label="$tag $kind bridge"
    # Keep the major off origin until the starting install has upgraded to the bridge.
    if isolated git --git-dir="$tmp/origin.git" show-ref --verify --quiet refs/tags/v1.0.0; then
      g push -q "$tmp/origin.git" :refs/tags/v1.0.0
    fi
    setup_case "$tag" "$kind" "$tag-$kind-bridge"
    update
    assert "$label reached bridge through shipped updater" has "$out" "updated: $tag -> v0.99.0"
    printf 'STALE\n' > "$case_dir/config/AGENTS.fleet.md"
    available_major
    before=$(snapshot)
    update --check
    assert "$label check reports release" has "$out" 'update available: v0.99.0 -> v1.0.0'
    assert "$label check skips migration" lacks "$out" 'preview v0.99.0'
    assert "$label check leaves install and scratch unchanged" test "$(snapshot)" = "$before"
    update --dry-run
    assert "$label previews destination code from scratch" has "$out" 'preview v0.99.0 -> v1.0.0 (staged)'
    assert "$label preview exits zero" test "$rc" = 0
    assert "$label preview leaves install, refs, metadata, links and scratch unchanged" test "$(snapshot)" = "$before"

    touch "$case_dir/config/reject"
    before=$(snapshot)
    update --dry-run
    assert "$label rejected preview exits nonzero and identifies failure" test "$rc" = 1
    assert "$label rejected preview names migration failure" has "$out" 'migration preview failed'
    assert "$label rejected preview leaves install and scratch unchanged" test "$(snapshot)" = "$before"

    update
    assert "$label rejected apply exits nonzero" test "$rc" = 1
    assert "$label rejected apply ran installed destination" has "$out" 'apply v0.99.0 -> v1.0.0 (installed)'
    assert "$label rejected apply names migration failure" has "$out" 'migration failed'
    assert "$label rejected apply omits update success" lacks "$out" 'updated:'
    assert "$label rejected apply stops before rules refresh" test "$(cat "$case_dir/config/AGENTS.fleet.md")" = STALE
    assert "$label rejected apply leaves kit at destination" test "$(cat "$kit/VERSION")" = 1.0.0
    before=$(snapshot)
    update --check
    assert "$label rejected apply is pending on installed release" has "$out" 'migration pending'
    assert "$label pending check is read-only" test "$rc" = 0 -a "$(snapshot)" = "$before"
    rm "$case_dir/config/reject"
    update
    assert "$label retry uses installed destination and same-version recovery" has "$out" 'apply v1.0.0 -> v1.0.0 (installed)'
    assert "$label retry finishes migration" test "$rc:$(cat "$case_dir/state/migrated")" = 0:v1.0.0
    before=$(snapshot)
    update
    assert "$label completed rerun leaves state unchanged" test "$rc" = 0 -a "$(snapshot)" = "$before"

    # A clean first attempt should still finish the updater's regular housekeeping.
    setup_case "$tag" "$kind" "$tag-$kind-success"
    if [ "$kind" = git ]; then g push -q "$tmp/origin.git" :refs/tags/v1.0.0; fi
    update
    assert "$label clean-control reached bridge" has "$out" "updated: $tag -> v0.99.0"
    printf 'STALE\n' > "$case_dir/config/AGENTS.fleet.md"
    available_major
    update
    assert "$label clean apply reports success" has "$out" 'updated: v0.99.0 -> v1.0.0'
    assert "$label clean apply migrates once" test "$rc:$(cat "$case_dir/state/migrated")" = 0:v0.99.0
    assert "$label clean apply skips legacy entry point" lacks "$out" 'apply legacy'
    assert "$label clean apply refreshes rules" grep -q '^These rules extend' "$case_dir/config/AGENTS.fleet.md"
  done
done

for tag in v0.11.0 v0.72.0 v0.73.1; do
  for kind in git tree; do
    label="$tag $kind direct"
    setup_case "$tag" "$kind" "$tag-$kind-direct"
    available_major
    update
    assert "$label reached destination through shipped updater" has "$out" "updated: $tag -> v1.0.0"
    assert "$label destination legacy fallback ran" has "$out" 'apply legacy -> v1.0.0 (installed)'
    assert "$label legacy fallback writes migration stamp" test "$rc:$(cat "$case_dir/state/migrated")" = 0:legacy
    out=$(fleet_case rules refresh 2>&1)
    assert "$label manual rules refresh skips migration" lacks "$out" 'apply legacy'
  done
done

for kind in git tree; do
  label="v0.10.0 $kind direct"
  setup_case v0.10.0 "$kind" "v0.10.0-$kind-direct"
  available_major
  update
  assert "$label installs destination through shipped updater" has "$out" 'updated: v0.10.0 -> v1.0.0'
  assert "$label old updater leaves migration pending" test ! -e "$case_dir/state/migrated"
  before=$(snapshot)
  update --check
  assert "$label detects pending migration" has "$out" 'migration pending'
  assert "$label pending check is read-only" test "$rc" = 0 -a "$(snapshot)" = "$before"
  update --dry-run
  assert "$label previews pending migration from installed release" has "$out" 'preview v1.0.0 -> v1.0.0 (installed)'
  assert "$label pending preview is read-only" test "$rc" = 0 -a "$(snapshot)" = "$before"
  update
  assert "$label rerun finishes pending migration" test "$rc:$(cat "$case_dir/state/migrated")" = 0:v1.0.0
  update --check
  assert "$label completed migration no longer appears pending" lacks "$out" 'migration pending'
done

for kind in git tree; do
  label="v0.73.1 $kind failed direct"
  setup_case v0.73.1 "$kind" "v0.73.1-$kind-failed-direct"
  available_major
  touch "$case_dir/config/reject"
  update
  assert "$label legacy fallback reports failure" has "$out" 'migration failed'
  assert "$label shipped updater still reports updated and exits zero" test "$rc" = 0
  assert "$label output contains old success line" has "$out" 'updated: v0.73.1 -> v1.0.0'
  assert "$label failed migration stops rules refresh" test "$(cat "$case_dir/config/AGENTS.fleet.md")" = STALE
  update --check
  assert "$label destination reports migration pending" has "$out" 'migration pending'
  rm "$case_dir/config/reject"
  update
  assert "$label recovered through installed updater" test "$rc:$(cat "$case_dir/state/migrated")" = 0:v1.0.0
done

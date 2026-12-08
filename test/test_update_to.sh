#!/usr/bin/env bash
# Exact update targets, with private file:// origins and an idempotent 1.0 hook.
set -euo pipefail
root=$(cd "$(dirname "$0")/.." && pwd -P)
bridge=${FLEET_TEST_BRIDGE:-$root}
release=${FLEET_TEST_V0740:-v0.74.0}
tmp=$(mktemp -d "${TMPDIR:-/tmp}/fleet-test-update-to.XXXXXX")
tmp=$(cd "$tmp" && pwd -P)
trap 'rm -rf "${tmp:?}"' EXIT

isolated() {
  env -i PATH="$PATH" HOME="$tmp/git-home" GIT_CONFIG_NOSYSTEM=1 \
    GIT_AUTHOR_NAME=fixture GIT_AUTHOR_EMAIL=fixture@example.invalid \
    GIT_COMMITTER_NAME=fixture GIT_COMMITTER_EMAIL=fixture@example.invalid "$@"
}
g() { isolated git -C "$src" "$@"; }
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
head_at() { [ "$(isolated git -C "$kit" rev-parse HEAD)" = "$1" ]; }
run() {
  isolated env HOME="$tmp/home-$label" FLEET_STATE="$tmp/state-$label" \
    FLEET_PREFIX="$tmp/prefix-$label" TMUX_TMPDIR="$tmp" FLEET_UPDATE_API="file://$tmp/no-api" "$@"
}
install_at() {
  label=$1
  kit=$tmp/install-$label
  mkdir -p "$tmp/home-$label/.config/fleet" "$tmp/prefix-$label/bin" "$tmp/state-$label"
  isolated git clone -q -c advice.detachedHead=false --branch "$2" "file://$origin" "$kit"
  ln -s "$kit/bin/fleet" "$tmp/prefix-$label/bin/fleet"
}
update() {
  local want=$1 rc=0
  shift
  out=$(run "$kit/bin/fleet" update "$@" 2>&1) || rc=$?
  assert "update $label $* exits $want" test "$rc" = "$want"
}
refresh_required() {
  printf 'STALE\n' > "$tmp/home-$label/.config/fleet/AGENTS.fleet.md"
  if [ -L "$tmp/prefix-$label/bin/tafk" ]; then
    unlink "$tmp/prefix-$label/bin/tafk"
  fi
}
assert_refreshed() {
  assert "$label refreshed the rules" grep -q 'extend your home instructions' "$tmp/home-$label/.config/fleet/AGENTS.fleet.md"
  assert "$label refreshed tafk link" test -L "$tmp/prefix-$label/bin/tafk"
}
assert_migrated_once() {
  assert "$label applied migration exactly once" test "$(cat "$tmp/state-$label/migrations")" = v1.0.0
}

snapshot() {
  python3 - "$tmp/home-$label" "$tmp/state-$label" "$tmp/prefix-$label" <<'PY'
import hashlib
import os
import sys
from pathlib import Path

for directory in map(Path, sys.argv[1:]):
    for path in sorted(directory.rglob("*")):
        if path.is_dir() and not path.is_symlink():
            continue
        stat = path.lstat()
        content = os.readlink(path) if path.is_symlink() else hashlib.sha256(path.read_bytes()).hexdigest()
        print(directory.name, path.relative_to(directory), stat.st_mode, stat.st_mtime_ns, content)
PY
}

mkdir "$tmp/git-home"
if [ -z "${FLEET_TEST_V0740:-}" ] && ! isolated git -C "$root" rev-parse --verify -q "$release^{commit}" >/dev/null; then
  release=ae4dd94edf4931ee4379717cc2329f2fbfc04c9d
  echo "using the v0.74.0 release source (no local v0.74.0 tag)"
fi
src=$tmp/source
isolated git clone -q --shared --no-tags --no-checkout "$root" "$src"
g checkout -q -B maintenance "$(isolated git -C "$root" rev-parse "$release^{commit}")"
g tag v0.74.0
for tag in v0.71.0 v0.73.1; do
  g tag "$tag" "$(isolated git -C "$root" rev-parse "$tag^{commit}")"
done
for scenario in same later; do
  isolated git init -q --bare -b fixture "$tmp/$scenario.git"
  g push -q "$tmp/$scenario.git" HEAD:refs/heads/fixture v0.71.0 v0.73.1 v0.74.0
done
origin=$tmp/same.git
for tag in v0.71.0 v0.73.1 v0.74.0; do install_at "$tag" "$tag"; done

cp "$bridge/bin/fleet-update" "$src/bin/fleet-update"
printf '0.74.1\n' > "$src/VERSION"
g add VERSION bin/fleet-update; g commit -qm patch; g tag v0.74.1
patch=$(g rev-parse HEAD)
for scenario in same later; do
  origin=$tmp/$scenario.git
  g push -q "$origin" v0.74.1
  install_at "$scenario" v0.74.1
done
origin=$tmp/same.git
install_at exact-stable v0.74.1
origin=$tmp/later.git
install_at direct v0.74.1

printf '1.0.0\n' > "$src/VERSION"
cat > "$src/lib/fleet_update_migration.py" <<'PY'
import argparse
import os
from pathlib import Path
import signal
import time

parser = argparse.ArgumentParser()
for flag in ("--from", "--to", "--install-root"):
    parser.add_argument(flag, required=True)
parser.add_argument("--check", action="store_true")
parser.add_argument("--dry-run", action="store_true")
args = parser.parse_args()
if args.to != "v1.0.0":
    parser.error(f"expected v1.0.0, got {args.to}")
if args.dry_run:
    print(f"migration fixture preview to {args.to}")
log = Path(os.environ["FLEET_STATE"]) / "migrations"
if not (args.check or args.dry_run):
    if log.with_name("fail").exists():
        raise SystemExit(3)
    if log.with_name("interrupt").exists():
        os.kill(os.getppid(), signal.SIGTERM)
        time.sleep(30)
if not (args.check or args.dry_run or log.exists()):
    with log.open("a") as handle:
        print(args.to, file=handle)
PY
g add VERSION lib/fleet_update_migration.py; g commit -qm rc1
g tag -a v1.0.0-rc.1 -m rc1
rc1=$(g rev-parse HEAD)
for scenario in same later; do g push -q "$tmp/$scenario.git" v1.0.0-rc.1; done

for tag in v0.71.0 v0.73.1 v0.74.0; do
  label=$tag; kit=$tmp/install-$label
  update 0
  assert "$tag updater ignores the RC and installs v0.74.1" head_at "$patch"
done

# Add an ordinary release on the other branch. Plain update from RC must wait.
g checkout -q --detach "$patch"
printf '0.74.2\n' > "$src/VERSION"; g commit -qam side-patch; g tag v0.74.2
side_patch=$(g rev-parse HEAD)
for scenario in same later; do g push -q "$tmp/$scenario.git" v0.74.2; done
label=direct; kit=$tmp/install-$label
update 0 --to v1.0.0-rc.1
assert "direct-promotion fixture is on rc.1" head_at "$rc1"

for scenario in same later; do
  origin=$tmp/$scenario.git
  label=$scenario; kit=$tmp/install-$label
  update 2 --to --check
  assert "missing --to argument has a usage error" has "$out" "--to requires a vX.Y.Z or vX.Y.Z-rc.N tag"
  update 1 --to v1.0.0-rc.9 --dry-run
  assert "an unpublished target gives its tag name" has "$out" "origin has no v1.0.0-rc.9 release tag"
  update 1 --to v0.74.0
  assert "an older target is refused" has "$out" "v0.74.0 is not newer than v0.74.1"
  assert "downgrade refusal leaves HEAD unchanged" head_at "$patch"

  update 0 --to v1.0.0-rc.1 --check
  assert "check reports the exact RC target" has "$out" "v0.74.1 -> v1.0.0-rc.1"
  update 0 --dry-run --to v1.0.0-rc.1
  assert "dry run previews the migration with the normalized version" has "$out" "migration fixture preview to v1.0.0"
  assert "dry run leaves HEAD unchanged" head_at "$patch"
  assert "dry run did not apply migration" test ! -e "$tmp/state-$label/migrations"
  assert "dry run did not fetch the RC tag into the install" test -z "$(isolated git -C "$kit" tag -l v1.0.0-rc.1)"
  refresh_required
  update 0 --to v1.0.0-rc.1
  assert "$scenario installed rc.1" head_at "$rc1"
  assert_migrated_once
  assert_refreshed

  update 0 --check
  assert "check recognizes the installed RC" has "$out" "installed: v1.0.0-rc.1"
  assert "check does not offer a 0.x release" lacks "$out" "update available:"
  before=$(snapshot)
  update 0
  assert "$scenario waits for stable rather than moving to v0.74.2" has "$out" "waiting for v1.0.0"
  assert "plain update stays on rc.1" head_at "$rc1"
  assert "plain update leaves the RC version in place" test "$(cat "$kit/VERSION")" = 1.0.0
  assert "plain update changes no links, rules or state when there is no pending work" test "$(snapshot)" = "$before"
  assert "plain update leaves tracked kit files unchanged" isolated git -C "$kit" diff --quiet HEAD

  g push -q "$origin" "$side_patch:refs/tags/v1.0.0-rc.8"
  update 1 --to v1.0.0-rc.8
  assert "explicit target still requires a fast-forward" has "$out" "fast-forward only"
  assert "the steps that keep local commits name the same target" has "$out" "fleet update --to v1.0.0-rc.8"
  assert "divergent target leaves HEAD on rc.1" head_at "$rc1"
  assert "divergent target leaves tracked kit files unchanged" isolated git -C "$kit" diff --quiet HEAD
  assert "divergent target changes no links, rules or state" test "$(snapshot)" = "$before"
  out=$(run "$kit/bin/fleet" doctor install --json 2>/dev/null) || [ "$?" = 1 ]
  assert "doctor reads the RC tree VERSION" python3 -c 'import json,sys; assert json.load(sys.stdin)["version"] == "1.0.0"' <<< "$out"

  g checkout -q --detach "$rc1"
  if [ "$scenario" = later ]; then g commit -q --allow-empty -m rc2; fi
  rc2=$(g rev-parse HEAD)
  g push -q "$origin" "$rc2:refs/tags/v1.0.0-rc.2"
  refresh_required
  update 0 --to v1.0.0-rc.2
  assert "$scenario installed rc.2" head_at "$rc2"
  assert_migrated_once
  assert_refreshed
  update 1 --to v1.0.0-rc.1
  assert "refusing the previous RC leaves HEAD at rc.2" head_at "$rc2"

  if [ "$scenario" = later ]; then g commit -q --allow-empty -m stable; fi
  stable=$(g rev-parse HEAD)
  g push -q "$origin" "$stable:refs/tags/v1.0.0"
  refresh_required
  update 0
  assert "$scenario plain update installs stable" head_at "$stable"
  assert "$scenario plain update fetched the stable tag" test -n "$(isolated git -C "$kit" tag -l v1.0.0)"
  assert_migrated_once
  assert_refreshed
done

label=direct; kit=$tmp/install-$label
refresh_required
update 0
assert "rc.1 can update directly to a later stable commit" head_at "$stable"
assert_migrated_once
assert_refreshed

label=exact-stable; kit=$tmp/install-$label
update 0 --to v0.74.2
assert "explicit v0.74.2 beats stable v1.0.0" head_at "$side_patch"

origin=$tmp/later.git
install_at duplicate-target v0.74.1
before=$(snapshot)
for second in v1.0.0-rc.1 v0.74.2; do
  update 2 --to v1.0.0-rc.1 --to "$second"
  assert "duplicate --to gives a usage error" has "$out" "--to may only be specified once"
  assert "duplicate --to leaves HEAD unchanged" head_at "$patch"
  assert "duplicate --to leaves tracked files unchanged" isolated git -C "$kit" diff --quiet HEAD
  assert "duplicate --to leaves links, rules and state unchanged" test "$(snapshot)" = "$before"
done

install_at retry-target v1.0.0-rc.1
assert "same-tag retry starts with migration pending" test ! -e "$tmp/state-$label/migrations"
touch "$tmp/state-$label/fail"
update 1 --to v1.0.0-rc.1
assert "failed migration names the same target" has "$out" "rerun fleet update --to v1.0.0-rc.1"
mv "$tmp/state-$label/fail" "$tmp/state-$label/interrupt"
update 143 --to v1.0.0-rc.1
assert "interrupted migration names the same target" has "$out" "rerun fleet update --to v1.0.0-rc.1"
rm "$tmp/state-$label/interrupt"
update 0 --to v1.0.0-rc.1 --check
assert "check with a target names no latest release" lacks "$out" "latest release"
refresh_required
update 0 --to v1.0.0-rc.1
assert "same-tag retry reports the installed RC" has "$out" "already at v1.0.0-rc.1"
assert "same-tag retry names no latest release" lacks "$out" "latest release"
assert "same-tag retry stays on rc.1 even with stable available" head_at "$rc1"
assert_migrated_once
assert_refreshed
update 0 --to v1.0.0-rc.1
assert "completed same-tag retry reports the installed RC" has "$out" "already at v1.0.0-rc.1"
assert "completed same-tag retry stays on rc.1" head_at "$rc1"
assert_migrated_once

label=copied; kit=$tmp/install-copied
mkdir -p "$kit" "$tmp/home-$label"
g archive "$patch" | tar -xf - -C "$kit"
update 1 --to v1.0.0-rc.1
assert "copied tree refuses exact tags before downloading" has "$out" "--to requires a Git checkout"
assert "copied tree version stays at 0.74.1" test "$(cat "$kit/VERSION")" = 0.74.1

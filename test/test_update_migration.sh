#!/usr/bin/env bash
# Exercise the destination hook through shipped fleet entry points using local tags and release tarballs.
set -euo pipefail
ROOT=$(cd "$(dirname "$0")/.." && pwd -P)
bridge=${FLEET_TEST_BRIDGE:-$ROOT}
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
  local label=$1 detail
  shift
  if detail=$("$@" 2>&1); then
    printf 'PASS %s\n' "$label"
  else
    printf 'FAIL %s\n%s\n%s\n' "$label" "${out:-}" "$detail" >&2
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
cp "$bridge/bin/fleet-update" "$tmp/src/bin/fleet-update"
cp "$bridge/install/rules.sh" "$tmp/src/install/rules.sh"
printf '0.99.0\n' > "$tmp/src/VERSION"
g add VERSION bin/fleet-update install/rules.sh
g commit -qm bridge
g tag -a v0.99.0 -m bridge

cat > "$tmp/src/lib/fleet_update_migration.py" <<'PY'
import argparse
import os
import signal
import sys
import time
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
if (settings / "test-stdin").exists():
    assert sys.stdin.read() == "", "migration received operator input"
if args.check:
    if (settings / "reject-check").exists():
        raise SystemExit(19)
    assert loaded == install and args.source == args.to
    if not stamp.exists():
        print("migration pending: run fleet update")
    raise SystemExit(0)
mode = "preview" if args.dry_run else "apply"
where = "installed" if loaded == install else "staged"
print(f"{mode} {args.source} -> {args.to} ({where})")
if (settings / ("reject-preview" if args.dry_run else "reject")).exists():
    print("fixture rejected migration")
    raise SystemExit(19)
if args.dry_run and (settings / "delay-preview").exists():
    time.sleep(30)
if args.dry_run and (settings / "ignore-timeout").exists():
    signal.signal(signal.SIGALRM, signal.SIG_IGN)
    signal.signal(signal.SIGTERM, signal.SIG_IGN)
    time.sleep(10)
if not args.dry_run:
    if (settings / "pause").exists():
        (state / "child-pid").write_text(str(os.getpid()) + "\n")
        time.sleep(30)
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

case_env() {
  env -i PATH="${case_path:-$PATH}" HOME="$case_dir/home" TMPDIR="$case_dir/tmp" GIT_CONFIG_NOSYSTEM=1 \
    FLEET_PREFIX="$case_dir/prefix" FLEET_STATE="$case_dir/state" FLEET_CONFIG_DIR="$case_dir/config" \
    FLEET_UPDATE_API="file://$case_dir/api" FLEET_UPDATE_TARBALLS="file://$tmp/tarballs" \
    FLEET_UPDATE_TIMEOUT="${case_timeout:-20}" LC_ALL=C \
    FLEET_TEST_ORIGIN="$tmp/origin.git" FLEET_TEST_MOVED="${moved_tag:-}" \
    FLEET_TEST_REAL_GIT="$(command -v git)" "$@"
}
fleet_case() { case_env "$case_dir/prefix/bin/fleet" "$@"; }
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
  kit="$case_dir/kit with spaces café"
  case_path=
  case_timeout=
  mkdir -p "$case_dir"/{api/releases,config,home,prefix/bin,state,tmp}
  if [ "$kind" = git ]; then
    # Keep origin's ref-race fixture from refreshing a hardlinked object's mtime in the checkout.
    isolated git clone -q --no-hardlinks "$tmp/origin.git" "$kit"
    isolated git -C "$kit" checkout -q --detach "refs/tags/$tag^{commit}"
    isolated git -C "$kit" remote set-url origin ../../origin.git
  else
    git -C "$ROOT" archive --prefix="${kit##*/}/" "$tag" | tar -xf - -C "$case_dir"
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

matrix() {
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

    touch "$case_dir/config/reject-preview"
    before=$(snapshot)
    update --dry-run
    assert "$label rejected preview exits nonzero and identifies failure" test "$rc" = 1
    assert "$label rejected preview names migration failure" has "$out" 'migration preview failed'
    assert "$label rejected preview leaves install and scratch unchanged" test "$(snapshot)" = "$before"

    update
    assert "$label real update refuses failed preflight" test "$rc" = 1
    assert "$label real update identifies preflight failure" has "$out" 'migration preview failed'
    assert "$label failed preflight preserves original install byte for byte" test "$(snapshot)" = "$before"
    rm "$case_dir/config/reject-preview"
    touch "$case_dir/config/reject"
    rm "$case_dir/prefix/bin/tafk"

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
    assert "$label retry restores the tafk link" test -L "$case_dir/prefix/bin/tafk"
    assert "$label retry refreshes rules" grep -q '^These rules extend' "$case_dir/config/AGENTS.fleet.md"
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
}

bridge_case() {
  local kind=$1
  if isolated git --git-dir="$tmp/origin.git" show-ref --verify --quiet refs/tags/v1.0.0; then
    g push -q "$tmp/origin.git" :refs/tags/v1.0.0
  fi
  setup_case v0.73.1 "$kind" "$2"
  update
  assert "$2 reached bridge" has "$out" 'updated: v0.73.1 -> v0.99.0'
  printf 'STALE\n' > "$case_dir/config/AGENTS.fleet.md"
  available_major
}

git_settings() { git_conditional local; }
global_gitdir() { git_conditional gitdir; }
global_onbranch() { git_conditional onbranch; }

git_conditional() {
  local condition=$1
  bridge_case git "git-settings-$condition"
  git -C "$kit" remote set-url origin "fixture.invalid:$tmp/origin.git"
  case $condition in
    local)
      git -C "$kit" config "includeIf.gitdir:$kit/.git.path" ../../ssh-config
      ;;
    gitdir|onbranch)
      printf '[core]\n  sshCommand = false\n' > "$case_dir/home/.gitconfig"
      local include="gitdir:$kit/.git"
      if [ "$condition" = onbranch ]; then
        isolated git -C "$kit" checkout -qb fixture-transport
        include=onbranch:fixture-transport
      fi
      git config --file "$case_dir/home/.gitconfig" "includeIf.$include.path" ../ssh-config
      ;;
  esac
  cat > "$case_dir/ssh-config" <<CONFIG
[core]
  sshCommand = "$case_dir/ssh"
[ssh]
  variant = simple
CONFIG
  cat > "$case_dir/ssh" <<'SSH'
#!/usr/bin/env bash
[ "$1" = fixture.invalid ] || exit 1
exec bash -c "$2"
SSH
  mkdir "$case_dir/path"
  printf '#!/usr/bin/env bash\nexit 91\n' > "$case_dir/path/ssh"
  chmod +x "$case_dir/ssh" "$case_dir/path/ssh"
  case_path="$case_dir/path:$PATH"
  before=$(snapshot)
  update --dry-run
  assert "$condition conditional SSH settings allow preview" test "$rc" = 0
  assert "$condition conditional SSH preview runs staged migration" has "$out" '(staged)'
  assert "$condition conditional SSH preview preserves the checkout byte for byte" test "$(snapshot)" = "$before"
  update
  assert "$condition conditional SSH settings allow apply" has "$out" 'updated: v0.99.0 -> v1.0.0'
}

tag_clash() {
  bridge_case git tag-clash
  git -C "$kit" tag v1.0.0 HEAD
  before=$(snapshot)
  for mode in --dry-run apply; do
    if [ "$mode" = apply ]; then update; else update "$mode"; fi
    assert "clashing local tag refuses $mode" test "$rc" = 1
    assert "clashing local tag names the tag and reason in $mode" has "$out" 'local tag v1.0.0 differs from origin'
    assert "clashing local tag skips migration in $mode" lacks "$out" '(staged)'
    assert "clashing local tag leaves $mode byte for byte unchanged" test "$(snapshot)" = "$before"
  done
}

tag_movement() {
  bridge_case git tag-movement
  g tag -a v1.0.0-moved -m moved 'v1.0.0^{}'
  g push -q "$tmp/origin.git" v1.0.0-moved
  moved_tag=$(g rev-parse refs/tags/v1.0.0-moved)
  mkdir "$case_dir/path"
  cat > "$case_dir/path/git" <<'GIT'
#!/usr/bin/env bash
set -e
"$FLEET_TEST_REAL_GIT" "$@"
if [ "${3:-}" = ls-remote ]; then
  "$FLEET_TEST_REAL_GIT" --git-dir="$FLEET_TEST_ORIGIN" update-ref refs/tags/v1.0.0 "$FLEET_TEST_MOVED"
fi
GIT
  chmod +x "$case_dir/path/git"
  case_path="$case_dir/path:$PATH"
  before=$(snapshot)
  update --dry-run
  g push -q --force "$tmp/origin.git" v1.0.0
  moved_tag=
  assert 'moving the advertised tag refuses the preview' test "$rc" = 1
  assert 'moving the advertised tag identifies the SHA mismatch' has "$out" 'tag v1.0.0 moved'
  assert 'moving the advertised tag skips migration' lacks "$out" '(staged)'
  assert 'moving the advertised tag leaves the checkout unchanged' diff -u <(printf '%s\n' "$before") <(snapshot)
}

legacy_parent() {
  setup_case v0.10.0 tree legacy-parent
  available_major
  update
  assert 'legacy-parent fixture starts with pending migration' test ! -e "$case_dir/state/migrated"
  out=$(fleet_case rules refresh 2>&1)
  assert 'manual rules refresh reports pending migration' has "$out" 'migration pending: run fleet update'
  assert 'manual rules refresh does not migrate' test ! -e "$case_dir/state/migrated"
  mkdir -p "$case_dir/lookalike/bin"
  printf 'bash install/rules.sh refresh\ntrue\n' > "$case_dir/lookalike/bin/fleet-update"
  out=$(cd "$kit" && case_env bash "$case_dir/lookalike/bin/fleet-update" 2>&1)
  assert 'lookalike updater only reports pending migration' has "$out" 'migration pending'
  assert 'lookalike updater does not migrate' test ! -e "$case_dir/state/migrated"
  printf 'STALE\n' > "$case_dir/config/AGENTS.fleet.md"
  printf 'bash install/rules.sh refresh\ntrue\n' > "$kit/bin/fleet-update"
  out=$(cd "$kit" && case_env bash bin/fleet-update 2>&1)
  assert 'relative updater invokes legacy migration' has "$out" 'apply legacy -> v1.0.0'
  assert 'relative updater completes migration' test -f "$case_dir/state/migrated"
}

missing_ps() {
  setup_case v0.73.1 tree missing-ps
  available_major
  mkdir "$case_dir/path"
  printf '#!/usr/bin/env bash\nexit 127\n' > "$case_dir/path/ps"
  chmod +x "$case_dir/path/ps"
  case_path="$case_dir/path:$PATH"
  update
  assert 'updater completes with ps unavailable' test "$rc" = 0
  if [ -r /proc/$$/cmdline ]; then
    assert 'procfs detects the legacy updater without ps' test -f "$case_dir/state/migrated"
  else
    assert 'unavailable parent detection reports pending migration' has "$out" 'migration pending'
    assert 'unknown parent does not run migration' test ! -e "$case_dir/state/migrated"
  fi
}

missing_python() {
  bridge_case git missing-python
  mkdir "$case_dir/path"
  local program
  for program in bash perl git dirname readlink awk grep sort tail head tr mktemp mkdir rm tar; do
    ln -s "$(command -v "$program")" "$case_dir/path/$program"
  done
  case_path="$case_dir/path"
  before=$(snapshot)
  rc=0
  out=$(case_env bash "$kit/bin/fleet-update" 2>&1) || rc=$?
  assert 'missing Python fails before Git update' test "$rc" = 1
  assert 'missing Python identifies the preflight failure' has "$out" 'migration preview failed'
  assert 'missing Python leaves the checkout byte for byte unchanged' test "$(snapshot)" = "$before"
}

preview_timeout() {
  bridge_case tree preview-timeout
  case_timeout=5
  touch "$case_dir/config/delay-preview"
  before=$(snapshot)
  update --dry-run
  assert 'slow preview times out' test "$rc" = 1
  assert 'slow preview reports the timeout' has "$out" 'migration preview timed out after 5 seconds'
  assert 'slow preview has no shell alarm diagnostic' lacks "$out" 'Alarm clock'
  assert 'slow preview leaves the install byte for byte unchanged' test "$(snapshot)" = "$before"
}

retry_housekeeping() {
  bridge_case git retry-housekeeping
  rm "$case_dir/prefix/bin/tafk"
  touch "$case_dir/config/reject"
  update
  assert 'rejected installed apply fails before housekeeping' test "$rc" = 1
  rm "$case_dir/config/reject"
  update
  assert 'same-version retry migrates and restores the tafk link' test -e "$case_dir/state/migrated" -a -L "$case_dir/prefix/bin/tafk"
  assert 'same-version retry refreshes rules' grep -q '^These rules extend' "$case_dir/config/AGENTS.fleet.md"
}

offline_retry() {
  local kind
  for kind in git tree; do
    setup_case v0.10.0 "$kind" "offline-$kind"
    available_major
    update
    assert "$kind offline-retry fixture reaches 1.0" has "$out" 'updated: v0.10.0 -> v1.0.0'
    if [ "$kind" = git ]; then
      git -C "$kit" remote set-url origin "$case_dir/unavailable"
    else
      rm "$case_dir/api/releases/latest"
    fi
    update --check
    assert "$kind offline check reports pending migration and failed release check" test "$rc" = 1
    assert "$kind offline check prints pending migration" has "$out" 'migration pending'
    update
    assert "$kind offline retry finishes local migration" test -e "$case_dir/state/migrated"
    assert "$kind offline retry still fails the release check" test "$rc" = 1
    assert "$kind offline retry explains the release check failed" has "$out" 'local migration recovery finished, release check failed'
  done
}

check_release() {
  local kind
  for kind in git tree; do
    setup_case v0.10.0 "$kind" "check-release-$kind"
    available_major
    update
    assert "$kind check-release fixture reaches 1.0" has "$out" 'updated: v0.10.0 -> v1.0.0'
    touch "$case_dir/config/reject-check"
    if [ "$kind" = git ]; then
      g push -q "$tmp/origin.git" 'v1.0.0^{}:refs/tags/v1.1.0'
    else
      point_release v1.1.0
    fi
    before=$(snapshot)
    update --check
    if [ "$kind" = git ]; then g push -q "$tmp/origin.git" :refs/tags/v1.1.0; fi
    assert "$kind failed migration check returns nonzero" test "$rc" = 1
    assert "$kind failed migration check still reports the newer version" has "$out" 'update available: v1.0.0 -> v1.1.0'
    assert "$kind failed migration check identifies the failure" has "$out" 'migration check failed'
    assert "$kind failed migration check leaves the install unchanged" test "$(snapshot)" = "$before"
  done
}

signal_retry() {
  bridge_case git signal-retry
  touch "$case_dir/config/pause"
  rc=0
  out=$(case_env python3 - "$kit" "$case_dir/state/child-pid" 2>&1 <<'PY_SIGNAL'
import os
from pathlib import Path
import signal
import subprocess
import sys
import time

kit, pidfile = map(Path, sys.argv[1:])
with subprocess.Popen(["bash", kit / "bin/fleet-update"], stdout=subprocess.DEVNULL,
                      stderr=subprocess.PIPE, text=True) as updater:
    pid = None
    try:
        deadline = time.monotonic() + 15
        while not pidfile.exists() or not pidfile.stat().st_size:
            if updater.poll() is not None or time.monotonic() >= deadline:
                raise RuntimeError("apply migration did not start")
            time.sleep(0.05)
        pid = int(pidfile.read_text())
        updater.terminate()
        status = updater.wait(timeout=5)
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            pid = None
        assert pid is None, "migration child survived updater TERM"
        assert status == 143, f"expected updater exit 143, got {status}"
        interruption = updater.stderr.read().splitlines()
        assert interruption == ["fleet update: migration interrupted (exit 143); rerun fleet update"], interruption
    finally:
        if pid is not None:
            try:
                os.kill(pid, signal.SIGTERM)
            except ProcessLookupError:
                pass
        if updater.poll() is None:
            updater.kill()
PY_SIGNAL
  ) || rc=$?
  assert 'TERM to updater stops and reaps the migration child' test "$rc" = 0
  rm "$case_dir/config/pause"
  update
  assert 'retry after TERM finishes migration' test "$rc" = 0 -a -e "$case_dir/state/migrated"
  assert 'retry after TERM refreshes rules' grep -q '^These rules extend' "$case_dir/config/AGENTS.fleet.md"
}

older_git_no_hook() {
  bridge_case git older-git
  g push -q "$tmp/origin.git" :refs/tags/v1.0.0
  g push -q "$tmp/origin.git" 'v0.99.0^{}:refs/tags/v0.99.1'
  mkdir "$case_dir/path"
  printf '[core]\n  quotePath = true\n' > "$case_dir/home/.gitconfig"
  cat > "$case_dir/path/git" <<'GIT'
#!/usr/bin/env bash
for arg do
  [ "$arg" != --show-scope ] || exit 129
done
unset GIT_CONFIG_GLOBAL
if [ "${3:-}" = fetch ] && [ "${5:-}" = origin ]; then
  printf 'origin\n' > "$FLEET_STATE/normal-fetch"
fi
exec "$FLEET_TEST_REAL_GIT" "$@"
GIT
  chmod +x "$case_dir/path/git"
  case_path="$case_dir/path:$PATH"
  before=$(snapshot)
  update --dry-run
  assert 'preview succeeds on Git without show-scope' test "$rc" = 0
  assert 'preview on older Git leaves the checkout unchanged' test "$(snapshot)" = "$before"
  update
  assert 'ordinary update succeeds on Git without show-scope' has "$out" 'updated: v0.99.0 -> v0.99.1'
  assert 'ordinary real update fetches from origin with checkout config' test -f "$case_dir/state/normal-fetch"
  g push -q "$tmp/origin.git" :refs/tags/v0.99.1
}

shared_store() {
  bridge_case git shared-store
  mv "$kit/.git/objects" "$case_dir/borrowed-objects"
  mkdir -p "$kit/.git/objects/info" "$case_dir/path"
  printf '%s\n' "$case_dir/borrowed-objects" > "$kit/.git/objects/info/alternates"
  cat > "$case_dir/path/git" <<'GIT'
#!/usr/bin/env bash
for arg do
  case $arg in
    --git-dir=*/repo)
      dir=${arg#--git-dir=}
      [ ! -e "$dir/objects/info/alternates" ] || {
        echo 'scratch fetch still borrows installed objects' >&2
        exit 81
      }
      ;;
  esac
done
exec "$FLEET_TEST_REAL_GIT" "$@"
GIT
  chmod +x "$case_dir/path/git"
  case_path="$case_dir/path:$PATH"
  before=$(snapshot)
  update --dry-run
  assert 'preview from an alternate store fetches with independent objects' test "$rc" = 0
  assert 'preview leaves the checkout and borrowed objects unchanged' test "$(snapshot)" = "$before"
}

timeout_ignores_signals() {
  bridge_case tree ignores-timeout
  touch "$case_dir/config/ignore-timeout"
  before=$(snapshot)
  case_timeout=2
  local start=$SECONDS
  update --dry-run
  assert 'preview that ignores ALRM and TERM exits nonzero' test "$rc" = 1
  assert 'preview that ignores signals times out after configured limit' has "$out" 'migration preview timed out after 2 seconds'
  assert 'preview that ignores signals is killed before its own exit' test "$((SECONDS - start))" -lt 8
  assert 'timed out preview leaves the checkout unchanged' test "$(snapshot)" = "$before"
}

migration_stdin() {
  bridge_case git migration-stdin
  touch "$case_dir/config/test-stdin"
  rc=0
  out=$(printf 'operator input\n' | fleet_case update --dry-run 2>&1) || rc=$?
  assert 'migration preview receives empty stdin' test "$rc" = 0
  rc=0
  out=$(printf 'operator input\n' | fleet_case update 2>&1) || rc=$?
  assert 'migration preflight and apply receive empty stdin' test "$rc" = 0 -a -f "$case_dir/state/migrated"
}

no_origin() {
  bridge_case git no-origin
  isolated git -C "$kit" remote remove origin
  update
  assert 'no origin refuses with base message' has "$out" 'has no origin remote to update from; nothing changed'
  assert 'no origin returns failure' test "$rc" = 1
}

if [ "$#" = 0 ]; then
  set -- matrix git_settings global_gitdir global_onbranch older_git_no_hook tag_clash tag_movement shared_store \
    legacy_parent missing_ps missing_python preview_timeout timeout_ignores_signals migration_stdin \
    retry_housekeeping offline_retry check_release signal_retry no_origin
fi
for scenario in "$@"; do "$scenario"; done

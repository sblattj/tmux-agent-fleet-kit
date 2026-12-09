#!/usr/bin/env bash
# Exercise the destination hook through shipped fleet entry points using local tags and release tarballs.
set -euo pipefail
ROOT=$(cd "$(dirname "$0")/.." && pwd -P)
bridge=${FLEET_TEST_BRIDGE:-$ROOT}
tmp=$(mktemp -d "${TMPDIR:-/tmp}/fleet-test-update-migration.XXXXXX")
tmp=$(cd "$tmp" && pwd -P)
tmux_dir=$(mktemp -d /tmp/fum.XXXXXX)  # every run's default tmux socket is the test's own, never the fleet's (#446)
trap 'rm -rf "${tmp:?}" "${tmux_dir:?}"' EXIT

isolated() {
  env -i PATH="$PATH" HOME="$tmp/git-home" GIT_CONFIG_NOSYSTEM=1 TMUX_TMPDIR="$tmux_dir" \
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
cp "$bridge/bootstrap.sh" "$tmp/src/bootstrap.sh"
cp "$bridge/install/common.sh" "$tmp/src/install/common.sh"
[ ! -f "$bridge/lib/fleet_rules_env.py" ] || cp "$bridge/lib/fleet_rules_env.py" "$tmp/src/lib/"
g add VERSION bin/fleet-update bootstrap.sh install/common.sh install/rules.sh lib
g commit -qm bridge
g tag -a v0.99.0 -m bridge

cat > "$tmp/src/lib/fleet_update_migration.py" <<'PY'
import argparse
import os
import signal
import subprocess
import sys
import time
from pathlib import Path
from update_fixture import DESTINATION

if sys.argv[1:] == ["--fixture-writer"]:
    state = Path(os.environ["FLEET_STATE"])
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(143))
    (state / "writer-ready").write_text(f"{os.getpid()}\n")
    if os.environ["FIXTURE_MODE"] == "pane-close":
        subprocess.run(["tmux", "-L", os.environ["FIXTURE_SOCKET"], "kill-pane",
                        "-t", os.environ["TMUX_PANE"]], check=True)
    end = time.monotonic() + 60
    while not (state / "writer-proceed").exists() and time.monotonic() < end:
        time.sleep(0.02)
    assert (state / "writer-proceed").exists(), "writer was not released"
    for fd in (1, 2):
        for _ in range(32):
            try:
                os.write(fd, b"ongoing migration\n" * 200)
            except OSError:  # a hook has to go on without its terminal; the updater doesn't read for it
                pass
    (state / "migrated").write_text("complete\n")
    sys.exit(0)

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
    if (settings / "record-preview-pid").exists():
        (state / "preview-pid").write_text(f"{os.getpid()}\n")
        time.sleep(120)
    time.sleep(120)
if not args.dry_run:
    if os.environ.get("FIXTURE_MODE"):
        child = subprocess.Popen([sys.executable, __file__, "--fixture-writer"],
                                 start_new_session=True, stdin=subprocess.DEVNULL)
        def stop(_signum, _frame):
            child.terminate()
        signal.signal(signal.SIGTERM, stop)
        status = child.wait()
        if status == 143:  # stopped: what it says last has to be there before the updater's own line
            time.sleep(0.5)
            print("more than a terminal holds at once\n" * 1000 + "last line of the hook", flush=True)
            print("last error of the hook", file=sys.stderr, flush=True)
        raise SystemExit(status)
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
  env -i PATH="${case_path:-$PATH}" HOME="$case_dir/home" TMPDIR="$case_dir/tmp" GIT_CONFIG_NOSYSTEM=1 TMUX_TMPDIR="$tmux_dir" \
    FLEET_PREFIX="$case_dir/prefix" FLEET_STATE="$case_dir/state" FLEET_CONFIG_DIR="$case_dir/config" \
    FLEET_UPDATE_API="file://$case_dir/api" FLEET_UPDATE_TARBALLS="file://$tmp/tarballs" \
    FLEET_UPDATE_TIMEOUT="${case_timeout:-20}" LC_ALL=C \
    ${case_allow_protocol:+GIT_ALLOW_PROTOCOL="$case_allow_protocol"} \
    ${case_git_trace:+GIT_TRACE="$case_git_trace"} \
    FLEET_TEST_REAL_TAR="$(command -v tar)" \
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
  case_allow_protocol=
  case_git_trace=
  mkdir -p "$case_dir"/{api/releases,config,home,prefix/bin,state,tmp}
  if [ "$kind" = git ]; then
    # Keep origin's ref-race fixture from refreshing a hardlinked object's mtime in the checkout.
    isolated git clone -q --no-hardlinks "$tmp/origin.git" "$kit"
    isolated git -C "$kit" checkout -q --detach "refs/tags/$tag^{commit}"
    isolated git -C "$kit" remote set-url origin ../../origin.git
  else
    git -C "$ROOT" archive --prefix="${kit##*/}/" "$tag" | { tar -xf - -C "$case_dir" && cat >/dev/null; }
  fi
  ln -s "$kit/bin/fleet" "$case_dir/prefix/bin/fleet"
  printf 'STALE\n' > "$case_dir/config/AGENTS.fleet.md"
  point_release v0.99.0
}
snapshot() {
  python3 - "$case_dir" "${1:-all}" <<'PY'
import hashlib
from pathlib import Path
import sys

root = Path(sys.argv[1])
for p in sorted(root.rglob("*")):
    relative = p.relative_to(root)
    if relative.as_posix() == "state/git-operations":
        continue
    if sys.argv[2] == "kit-state" and ".git" in relative.parts:
        continue
    print(relative, end=" ")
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

    before=$(snapshot kit-state)
    update
    assert "$label real update refuses failed preflight" test "$rc" = 1
    assert "$label real update identifies preflight failure" has "$out" 'migration preview failed'
    assert "$label failed preflight preserves the kit, links and state byte for byte" test "$(snapshot kit-state)" = "$before"
    if [ "$kind" = git ]; then
      assert "$label failed preflight leaves HEAD and worktree unchanged" test "$(g rev-parse 'v0.99.0^{}')" = "$(isolated git -C "$kit" rev-parse HEAD)" -a -z "$(isolated git -C "$kit" status --porcelain)"
      assert "$label real fetch left the correct tag" test "$(g rev-parse v1.0.0)" = "$(isolated git -C "$kit" rev-parse v1.0.0)"
      assert "$label real fetch recorded release in FETCH_HEAD" grep -Fq "$(g rev-parse v1.0.0)" "$kit/.git/FETCH_HEAD"
    fi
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
  for program in bash perl git dirname readlink awk grep sort tail head tr mktemp mkdir rm tar cat; do
    ln -s "$(command -v "$program")" "$case_dir/path/$program"
  done
  case_path="$case_dir/path"
  before=$(snapshot kit-state)
  rc=0
  out=$(case_env bash "$kit/bin/fleet-update" 2>&1) || rc=$?
  assert 'missing Python fails before Git update' test "$rc" = 1
  assert 'missing Python identifies the preflight failure' has "$out" 'python3 is missing from PATH'
  assert 'missing Python leaves the kit and state byte for byte unchanged' test "$(snapshot kit-state)" = "$before"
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
        deadline = time.monotonic() + 60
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

terminal_signals() {
  local mode
  for mode in pane-close terminal-loss interrupt; do
    bridge_case git "$mode"
    rc=0
    out=$(case_env python3 - "$ROOT/test" "$mode" "$kit" 2>&1 <<'PY_TERMINAL'
import errno
import os
from pathlib import Path
import pty
import select
import shlex
import signal
import subprocess
import sys
import time
import uuid

test_dir, mode, root = sys.argv[1:]
sys.path.insert(0, test_dir)
from own_tmux import kill_own_tmux

state = Path(os.environ["FLEET_STATE"])
sock = "update-test-" + uuid.uuid4().hex[:10]
os.environ.update(FIXTURE_MODE=mode, FIXTURE_SOCKET=sock)
argv = [str(Path(root) / "bin/fleet"), "update"]
tmux = ["tmux", "-L", sock]
ready = state / "writer-ready"
done = state / "migrated"
pty_pid, master, writer_pid = None, None, None

def until(condition, description):
    end = time.monotonic() + 60
    while not condition():
        if time.monotonic() >= end:
            raise AssertionError(description)
        time.sleep(0.02)

def running(pid):
    result = subprocess.run(["ps", "-o", "stat=", "-p", str(pid)], capture_output=True, text=True)
    info = result.stdout.strip()
    return bool(info and not info.startswith("Z"))

def wait_pty():
    global pty_pid
    waited, status = os.waitpid(pty_pid, os.WNOHANG)
    if waited == pty_pid:
        pty_pid = None
        return status
    return None

try:
    if mode == "pane-close":
        subprocess.run([*tmux, "-f", "/dev/null", "new-session", "-d", "-s", "update"], check=True)
        pane = subprocess.check_output([*tmux, "new-window", "-d", "-P", "-F", "#{pane_id}",
                                        "-t", "update:", f"exec {shlex.join(argv)}"], text=True).strip()
    else:
        pty_pid, master = pty.fork()
        if pty_pid == 0:
            os.execv(argv[0], argv)

    until(lambda: ready.is_file() and ready.stat().st_size, "migration writer did not start")
    writer_pid = int(ready.read_text())
    if mode == "interrupt":
        os.write(master, b"\x03")
        output = b""
        deadline = time.monotonic() + 60
        while time.monotonic() < deadline:
            if select.select([master], [], [], 0.05)[0]:
                try:
                    time.sleep(0.002)  # a slow terminal
                    chunk = os.read(master, 256)
                except OSError as error:
                    if error.errno != errno.EIO:
                        raise
                    break
                if not chunk:
                    break
                output += chunk
        status = None
        def reaped():
            global status
            status = wait_pty()
            return status is not None
        until(reaped, "interrupted updater did not exit")
        assert os.WIFEXITED(status) and os.WEXITSTATUS(status) == 130, (status, output)
        assert output.count(b"migration interrupted (exit 130)") == 1, output
        order = [output.find(text) for text in (b"last line of the hook", b"last error of the hook", b"migration interrupted")]
        assert -1 not in order and order == sorted(order), output[-2000:]
        assert output.count(b"more than a terminal holds at once") == 1000, "lines are missing"
        assert not done.exists(), "migration completed after Ctrl-C"
    else:
        if mode == "pane-close":
            def pane_gone():
                panes = subprocess.check_output([*tmux, "list-panes", "-a", "-F", "#{pane_id}"], text=True)
                return pane not in panes.splitlines()
            until(pane_gone, "migration did not close the invoking pane")
        else:
            os.close(master)
            master = None
            until(lambda: wait_pty() is not None, "updater did not exit when the terminal closed")
        (state / "writer-proceed").touch()
        until(lambda: done.exists() or not running(writer_pid), "migration writer did not finish")
        assert done.is_file() and done.read_text() == "complete\n", "migration did not finish after terminal loss"
    until(lambda: not running(writer_pid), "migration writer stayed alive")
finally:
    if master is not None:
        os.close(master)
    if pty_pid:
        os.kill(pty_pid, signal.SIGKILL)
        os.waitpid(pty_pid, 0)
    if writer_pid and running(writer_pid):
        os.kill(writer_pid, signal.SIGKILL)
    if mode == "pane-close":
        kill_own_tmux(sock)
PY_TERMINAL
    ) || rc=$?
    assert "$mode preserves migration signal and output semantics" test "$rc" = 0
  done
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
if [ "${3:-}" = fetch ] && [ "${6:-}" = origin ]; then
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
  assert 'preview that ignores signals is killed before its own exit' test "$((SECONDS - start))" -lt 60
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

# Configure the real installer only after cloning over file://. Local path
# clones can copy unpublished objects and mask missing blobs or tag downloads.
real_git_setting() {
  local setting=$1 release latest destination preview_rc preview_out
  local -a clone_flags
  isolated git --git-dir="$tmp/origin.git" config uploadpack.allowFilter true
  isolated git --git-dir="$tmp/origin.git" config uploadpack.allowAnySHA1InWant true
  g checkout -q -B ordinary 'v0.99.0^{}'
  printf '0.99.1\n' > "$tmp/src/VERSION"
  g commit -qam ordinary
  g tag -fa v0.99.1 -m ordinary >/dev/null
  g checkout -q fixture
  for release in ordinary migration; do
    latest=v0.99.1
    [ "$release" = ordinary ] || latest=v1.0.0
    if isolated git --git-dir="$tmp/origin.git" show-ref --verify --quiet refs/tags/v1.0.0; then
      g push -q "$tmp/origin.git" :refs/tags/v1.0.0
    fi
    setup_case v0.73.1 tree "$setting-$release"
    rm -rf "${case_dir:?}/${kit##*/}"
    clone_flags=(--no-tags --single-branch -b fixture)
    case $setting in
      partial_clone) clone_flags+=(--filter=blob:none --no-checkout) ;;
      shallow_clone) clone_flags+=(--depth=1) ;;
    esac
    isolated git clone -q "${clone_flags[@]}" "file://$tmp/origin.git" "$kit"
    if [ "$setting" = partial_clone ]; then
      assert "$release fixture starts with missing promisor blobs" sh -c '
        git -C "$1" rev-list --objects --missing=print HEAD | grep "^?" >/dev/null' sh "$kit"
      isolated git -C "$kit" checkout -q fixture
    fi
    destination=$(g rev-parse "$latest^{commit}")
    assert "$setting $release fixture lacks the unpublished release commit"       sh -c '! GIT_NO_LAZY_FETCH=1 git -C "$1" cat-file -e "$2" 2>/dev/null' sh "$kit" "$destination"
    mkdir "$case_dir/path"
    cat > "$case_dir/ssh" <<'SSH'
#!/usr/bin/env bash
[ "$1" = fixture.invalid ] || exit 1
unset GIT_CONFIG_COUNT GIT_CONFIG_PARAMETERS
exec bash -c "$2"
SSH
    chmod +x "$case_dir/ssh"
    isolated git -C "$kit" remote set-url origin "fixture.invalid:$tmp/origin.git"
    isolated git -C "$kit" config core.sshCommand "$case_dir/ssh"
    isolated git -C "$kit" config ssh.variant simple
    case $setting in
      partial_clone) isolated git -C "$kit" remote set-url origin "file://$tmp/origin.git" ;;
      warning_legacy_fsync) isolated git -C "$kit" config core.fsyncObjectFiles true ;;
      warning_fsync) isolated git -C "$kit" config core.fsync fixture-unknown-component ;;
      warning_trace) case_git_trace=1 ;;
      shallow_clone) printf '[clone]\n  rejectShallow = true\n' > "$case_dir/home/.gitconfig" ;;
      safe_bare) printf '[safe]\n  bareRepository = explicit\n' > "$case_dir/home/.gitconfig" ;;
      file_never) printf '[protocol "file"]\n  allow = never\n' > "$case_dir/home/.gitconfig" ;;
      ssh_only) printf '[protocol]\n  allow = never\n[protocol "ssh"]\n  allow = always\n' > "$case_dir/home/.gitconfig" ;;
      env_protocol) case_allow_protocol=https:ssh ;;
      include_gitdir)
        isolated git -C "$kit" config --unset core.sshCommand
        printf '[core]\n  sshCommand = false\n[includeIf "gitdir:%s/.git"]\n  path = ../ssh-config\n' "$kit" > "$case_dir/home/.gitconfig"
        printf '[core]\n  sshCommand = "%s"\n' "$case_dir/ssh" > "$case_dir/ssh-config"
        ;;
      filemode_false) isolated git -C "$kit" config core.filemode false ;;
      unusual_order)
        {
          printf '[fetch]\n  prune = false\n'
          cat "$kit/.git/config"
        } > "$case_dir/reordered"
        mv "$case_dir/reordered" "$kit/.git/config"
        ;;
    esac
    case $setting in
      include_gitdir|filemode_false|unusual_order) touch "$case_dir/config/old-git" ;;
    esac
    cat > "$case_dir/path/git" <<'GIT'
#!/usr/bin/env bash
if [ -e "$FLEET_CONFIG_DIR/old-git" ]; then
  unset GIT_CONFIG_GLOBAL GIT_CONFIG_COUNT
fi
if [ "${1:-}" = clone ] || { [ "${1:-}" = -c ] && [ "${3:-}" = clone ]; }; then
  printf 'clone\n' >> "$FLEET_STATE/git-operations"
elif [ "${3:-}" = fetch ] && [ "${6:-}" = origin ]; then
  printf 'fetch origin\n' >> "$FLEET_STATE/git-operations"
fi
exec "$FLEET_TEST_REAL_GIT" "$@"
GIT
    chmod +x "$case_dir/path/git"
    case_path="$case_dir/path:$PATH"
    g push -q "$tmp/origin.git" "$latest"
    before=$(snapshot)
    update --dry-run
    assert "$setting $release preview leaves kit, refs, FETCH_HEAD and state unchanged" test "$(snapshot)" = "$before"
    if [ "$release" = ordinary ]; then
      assert "$setting ordinary preview gives the base plan" test "$rc" = 0
      assert "$setting ordinary preview shows the proposed move" has "$out" 'would fast-forward'
    fi
    case "$setting:$release" in
      warning_*:migration)
        assert "$setting migration preview exits zero" test "$rc" = 0
        assert "$setting preview runs the staged migration" has "$out" '(staged)'
        ;;
    esac
    preview_rc=$rc
    preview_out=$out
    : > "$case_dir/state/git-operations"
    update
    assert "$setting $release release updates with the checkout's Git" has "$out" "updated: v0.99.0 -> $latest"
    assert "$setting $release checkout reached the advertised commit" test "$(isolated git -C "$kit" rev-parse HEAD)" = "$destination"
    if [ "$release" = migration ]; then
      assert "$setting migration ran staged preflight and installed apply"         test -f "$case_dir/state/migrated" -a "${out#*'(staged)'}" != "$out"
      if [ "$preview_rc" != 0 ]; then
        out=$preview_out
        assert "$setting unavailable preview reports the cause" has "$out" 'preview unavailable: '
        assert "$setting preview distinguishes preview from the real update" has "$out" 'the real update may still work'
      fi
    fi
    assert "$setting $release uses the checkout fetch without a scratch clone" test "$(cat "$case_dir/state/git-operations")" = 'fetch origin'
    g push -q "$tmp/origin.git" ":refs/tags/$latest"
  done
}

preview_git_paths() {
  bridge_case git explicit-git-paths
  before=$(snapshot)
  rc=0
  out=$(case_env env GIT_OBJECT_DIRECTORY="$kit/.git/objects" GIT_CONFIG="$kit/.git/config" \
    "$case_dir/prefix/bin/fleet" update --dry-run 2>&1) || rc=$?
  assert 'preview with explicit Git paths still uses scratch objects' test "$rc" = 0
  assert 'explicit Git paths preview leaves the installed config and objects unchanged' test "$(snapshot)" = "$before"
}

preview_config_after_kill() {
  bridge_case git preview-config-after-kill
  local test_token=synthetic-preview-credential
  isolated git -C "$kit" config --add http.extraHeader "Authorization: Basic $test_token"
  mkdir "$case_dir/path"
  cat > "$case_dir/path/git" <<'GIT'
#!/usr/bin/env bash
for arg do
  case $arg in
    --git-dir=*/repo)
      printf '%s\n' "$$" > "$FLEET_STATE/scratch-fetch"
      exec sleep 20
      ;;
  esac
done
exec "$FLEET_TEST_REAL_GIT" "$@"
GIT
  chmod +x "$case_dir/path/git"
  case_path="$case_dir/path:$PATH"
  rc=0
  out=$(case_env python3 - "$kit/bin/fleet-update" "$test_token" <<'PY_KILL'
import os
from pathlib import Path
import signal
import subprocess
import sys
import time

ready = Path(os.environ["FLEET_STATE"]) / "scratch-fetch"
updater = subprocess.Popen([sys.argv[1], "--dry-run"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
try:
    for _ in range(1200):
        if ready.exists() and ready.read_text().strip():
            break
        time.sleep(0.05)
    else:
        raise AssertionError("scratch fetch did not start")
    updater.kill()
    updater.wait(timeout=5)
    leftovers = list(Path(os.environ["TMPDIR"]).glob(".fleet-update.*/repo/config"))
    assert len(leftovers) == 1, leftovers
    for path in leftovers[0].parents[1].rglob("*"):
        if path.is_file():
            assert sys.argv[2].encode() not in path.read_bytes(), str(path)
finally:
    if updater.poll() is None:
        updater.kill()
        updater.wait(timeout=5)
    if ready.exists() and ready.read_text().strip():
        os.kill(int(ready.read_text()), signal.SIGTERM)
PY_KILL
  ) || rc=$?
  assert 'killed preview leaves no resolved credential in scratch files' test "$rc" = 0
}

preview_refusal_messages() {
  local failure reason
  for failure in dirty diverged clash no-origin hook; do
    bridge_case git "refusal-preview-$failure"
    case $failure in
      dirty) touch "$kit/dirty"; reason='uncommitted or untracked changes' ;;
      diverged)
        isolated git -C "$kit" commit -q --allow-empty -m 'local work'
        reason="reset --keep $(isolated git -C "$kit" rev-parse HEAD^)" ;;
      clash) git -C "$kit" tag v1.0.0 HEAD; reason='differs from origin' ;;
      no-origin) git -C "$kit" remote remove origin; reason='has no origin remote' ;;
      hook) touch "$case_dir/config/reject-preview"; reason='migration preview failed' ;;
    esac
    before=$(snapshot)
    update --dry-run
    assert "$failure preview refuses" test "$rc" = 1
    assert "$failure preview explains the refusal" has "$out" 'real update would refuse:'
    assert "$failure preview reports the reason" has "$out" "$reason"
    assert "$failure preview omits the tentative plan" lacks "$out" 'would fast-forward'
    assert "$failure preview preserves the checkout" test "$(snapshot)" = "$before"
  done
}

scratch_failure_plan() {
  local mode
  for mode in rev-parse archive; do
    bridge_case git "scratch-$mode-failure"
    mkdir "$case_dir/path"
    touch "$case_dir/config/$mode"
    cat > "$case_dir/path/git" <<'GIT'
#!/usr/bin/env bash
case "${1:-}:${2:-}" in
  --git-dir=*/repo:rev-parse)
    if [ "${3:-}" = --verify ] && [ -e "$FLEET_CONFIG_DIR/rev-parse" ]; then
      echo 'fatal: fixture exact tag could not be resolved' >&2
      exit 128
    fi ;;
  --git-dir=*/repo:archive)
    if [ -e "$FLEET_CONFIG_DIR/archive" ]; then
      echo 'fatal: fixture blob is unavailable' >&2
      exit 128
    fi ;;
esac
exec "$FLEET_TEST_REAL_GIT" "$@"
GIT
    chmod +x "$case_dir/path/git"
    case_path="$case_dir/path:$PATH"
    before=$(snapshot)
    update --dry-run
    assert "$mode scratch failure has its own status" test "$rc" = 2
    assert "$mode scratch failure shows Git's reason" has "$out" 'fatal: fixture'
    assert "$mode scratch failure still prints the plan" has "$out" 'would fast-forward'
    assert "$mode scratch failure explains what was unverified" has "$out" 'migration was not previewed; the real update may still work'
    assert "$mode scratch failure preserves the checkout" test "$(snapshot)" = "$before"
  done
}

preview_tree_warning() {
  bridge_case git preview-tree-warning
  g push -q "$tmp/origin.git" :refs/tags/v1.0.0 'v0.99.0^{}:refs/tags/v0.99.1'
  mkdir "$case_dir/path"
  cat > "$case_dir/path/git" <<'GIT'
#!/usr/bin/env bash
case "${1:-}:${2:-}:${3:-}" in
  --git-dir=*/repo:ls-tree:*) echo 'warning: fixture tree diagnostic' >&2 ;;
  --git-dir=*/repo:merge-base:--is-ancestor) exit 1 ;;
  --git-dir=*/repo:rev-parse:--is-shallow-repository) echo true; exit 0 ;;
esac
exec "$FLEET_TEST_REAL_GIT" "$@"
GIT
  chmod +x "$case_dir/path/git"
  case_path="$case_dir/path:$PATH"
  before=$(snapshot)
  update --dry-run
  # In shallow history, the ordinary release can show a plan even when
  # scratch can't verify ancestry. A migration would require that check.
  assert 'tree warning does not turn an ordinary release into a migration' test "$rc" = 0
  assert 'ordinary preview warns that ancestry was unverified' has "$out" 'fast-forward not verified'
  assert 'ordinary preview shows the update plan' has "$out" 'would fast-forward'
  assert 'tree warning preview preserves the checkout' test "$(snapshot)" = "$before"
  g push -q "$tmp/origin.git" :refs/tags/v0.99.1
}

preview_shallow_warning() {
  bridge_case git preview-shallow-warning
  isolated git -C "$kit" commit -q --allow-empty -m 'local work'
  mkdir "$case_dir/path"
  cat > "$case_dir/path/git" <<'GIT'
#!/usr/bin/env bash
case "${1:-}:${2:-}:${3:-}" in
  --git-dir=*/repo:rev-parse:--is-shallow-repository)
    echo 'warning: fixture history diagnostic' >&2 ;;
esac
exec "$FLEET_TEST_REAL_GIT" "$@"
GIT
  chmod +x "$case_dir/path/git"
  case_path="$case_dir/path:$PATH"
  before=$(snapshot)
  update --dry-run
  assert 'shallow check warning preserves the known refusal' test "$rc" = 1
  assert 'shallow check warning still identifies diverged history' has "$out" 'has diverged from v1.0.0'
  assert 'shallow check warning preview preserves the checkout' test "$(snapshot)" = "$before"
}

archive_padding() {
  bridge_case git archive-padding
  mkdir "$case_dir/path"
  cat > "$case_dir/path/git" <<'GIT'
#!/usr/bin/env bash
if [ "${2:-}" = archive ] || [ "${3:-}" = archive ]; then
  "$FLEET_TEST_REAL_GIT" "$@" || exit $?
  # Tar can stop at the archive end before Git finishes writing record padding.
  exec dd if=/dev/zero bs=65536 count=16 2>/dev/null
fi
exec "$FLEET_TEST_REAL_GIT" "$@"
GIT
  chmod +x "$case_dir/path/git"
  case_path="$case_dir/path:$PATH"
  update --dry-run
  assert 'scratch preview accepts a complete archive with trailing padding' test "$rc" = 0
  assert 'scratch preview still runs the migration module' has "$out" '(staged)'
  update
  assert 'real preflight accepts a complete archive with trailing padding' test "$rc" = 0
  assert 'real preflight still applies the migration module' has "$out" '(installed)'
}

archive_deadline() {
  local mode action expected before
  for mode in stall stream; do
    bridge_case git "archive-deadline-$mode"
    mkdir "$case_dir/path"
    touch "$case_dir/config/$mode"
    cat > "$case_dir/path/git" <<'GIT'
#!/usr/bin/env bash
if [ "${2:-}" = archive ] || [ "${3:-}" = archive ]; then
  if [ -e "$FLEET_CONFIG_DIR/stream" ]; then
    "$FLEET_TEST_REAL_GIT" "$@" || exit $?
    exec cat /dev/zero
  fi
  exec sleep 120
fi
exec "$FLEET_TEST_REAL_GIT" "$@"
GIT
    chmod +x "$case_dir/path/git"
    case_path="$case_dir/path:$PATH"
    case_timeout=3
    for action in dry real; do
      expected=2
      set -- --dry-run
      if [ "$action" = real ]; then expected=1; set --; fi
      before=$(snapshot kit-state)
      rc=0
      out=$(case_env python3 -B - "$case_dir/prefix/bin/fleet" "$@" 2>&1 <<'PY_ARCHIVE'
import os
import signal
import subprocess
import sys

p = subprocess.Popen([sys.argv[1], "update", *sys.argv[2:]], start_new_session=True)
try:
    sys.exit(p.wait(timeout=60))
except subprocess.TimeoutExpired:
    os.killpg(p.pid, signal.SIGKILL)
    p.wait()
    print("fixture deadline expired")
    sys.exit(99)
PY_ARCHIVE
      ) || rc=$?
      assert "$mode $action archive exits before the fixture deadline" test "$rc" = "$expected"
      assert "$mode $action archive reports its timeout" has "$out" 'migration preview timed out after 3s'
      assert "$mode $action archive leaves the kit and state unchanged" test "$(snapshot kit-state)" = "$before"
    done
  done
}

copied_scratch_unavailable() {
  local mode before
  for mode in missing full; do
    bridge_case tree "copied-scratch-$mode"
    if [ "$mode" = missing ]; then
      rmdir "$case_dir/tmp"
    else
      mkdir "$case_dir/path"
      cat > "$case_dir/path/tar" <<'TAR'
#!/usr/bin/env bash
case "$*" in
  *"$TMPDIR/"*) echo 'tar: No space left on device' >&2; exit 1 ;;
esac
exec "$FLEET_TEST_REAL_TAR" "$@"
TAR
      chmod +x "$case_dir/path/tar"
      case_path="$case_dir/path:$PATH"
    fi
    before=$(snapshot)
    update --dry-run
    assert "$mode copied scratch fails only the preview" test "$rc" = 2
    assert "$mode copied scratch explains the uncertainty" has "$out" 'the real update may still work'
    assert "$mode copied scratch does not claim refusal" lacks "$out" 'real update would refuse'
    assert "$mode copied scratch still prints the download" has "$out" 'would download:'
    assert "$mode copied scratch still prints the swap" has "$out" 'would swap:'
    assert "$mode copied scratch leaves the install unchanged" test "$(snapshot)" = "$before"
    mkdir -p "$case_dir/tmp"
    update
    assert "$mode copied scratch real update works" test "$rc" = 0 -a -f "$case_dir/state/migrated"
  done
}

empty_config_values() {
  local kind
  for kind in modern legacy; do
    bridge_case git "empty-config-$kind"
    printf "[http]\n\textraHeader = global\n" > "$case_dir/home/.gitconfig"
    isolated git -C "$kit" config --add http.extraHeader ''
    isolated git -C "$kit" config --add http.extraHeader "local's header"
    mkdir "$case_dir/path"
    [ "$kind" != legacy ] || touch "$case_dir/config/old-git"
    cat > "$case_dir/path/git" <<'GIT'
#!/usr/bin/env bash
if [ -f "$FLEET_CONFIG_DIR/old-git" ]; then unset GIT_CONFIG_COUNT; fi
case "${3:-}:${4:-}" in
  --git-dir=*/repo:fetch)
    actual=$("$FLEET_TEST_REAL_GIT" "${3}" config --get-all http.extraHeader) || exit 97
    expected=$(printf "%s\n\n%s" global "local's header")
    if [ "$actual" != "$expected" ]; then
      echo 'empty or quoted config value was lost' >&2
      exit 98
    fi ;;
esac
exec "$FLEET_TEST_REAL_GIT" "$@"
GIT
    chmod +x "$case_dir/path/git"
    case_path="$case_dir/path:$PATH"
    update --dry-run
    assert "$kind replay preserves empty, quoted and repeated config values" test "$rc" = 0
    assert "$kind replay actually previews migration" has "$out" '(staged)'
  done
}

preview_disables_lazy_fetch() {
  bridge_case git preview-disables-lazy-fetch
  mkdir "$case_dir/path"
  cat > "$case_dir/path/git" <<'GIT'
#!/usr/bin/env bash
if [ "${1:-}" = clone ] || { [ "${1:-}" = -c ] && [ "${3:-}" = clone ]; }; then
  printf '%s\n' "${GIT_NO_LAZY_FETCH:-missing}" > "${FLEET_STATE%/state}/lazy-fetch-observed"
fi
exec "$FLEET_TEST_REAL_GIT" "$@"
GIT
  chmod +x "$case_dir/path/git"
  case_path="$case_dir/path:$PATH"
  update --dry-run
  assert 'scratch clone runs with lazy fetching disabled in the source' test "$(cat "$case_dir/lazy-fetch-observed")" = 1
  assert 'scratch clone succeeds without a source lazy fetch' test "$rc" = 0
}

preview_skips_global_hooks() {
  bridge_case git preview-skips-global-hooks
  mkdir "$case_dir/home/hooks"
  printf '[core]\n\thooksPath = %s\n' "$case_dir/home/hooks" > "$case_dir/home/.gitconfig"
  cat > "$case_dir/home/hooks/reference-transaction" <<'HOOK'
#!/bin/sh
printf '%s\n' "$1" >> "$HOME/hook-ran"
HOOK
  chmod +x "$case_dir/home/hooks/reference-transaction"
  before=$(snapshot)
  update --dry-run
  assert 'preview actually runs the staged migration with global hooks configured' has "$out" '(staged)'
  assert 'preview clone and fetch skip global transaction hooks' test ! -e "$case_dir/home/hook-ran"
  assert 'preview with global hooks preserves the checkout' test "$(snapshot)" = "$before"
  update
  assert 'real update still triggers the global hook' grep -q '^committed$' "$case_dir/home/hook-ran"
}

preview_deadline_after_group_kill() {
  bridge_case tree group-kill
  touch "$case_dir/config/record-preview-pid" "$case_dir/config/ignore-timeout"
  case_timeout=2
  rc=0
  out=$(case_env python3 - "$kit" "$case_dir/state/preview-pid" 2>&1 <<'PY_GROUP'
import os
from pathlib import Path
import signal
import subprocess
import sys
import time

kit, ready = map(Path, sys.argv[1:])
with subprocess.Popen(["bash", kit / "bin/fleet-update", "--dry-run"],
                      start_new_session=True, stdout=subprocess.DEVNULL,
                      stderr=subprocess.DEVNULL) as updater:
    deadline = time.monotonic() + 60
    while not ready.exists() or not ready.stat().st_size:
        if updater.poll() is not None or time.monotonic() >= deadline:
            raise RuntimeError("preview did not start")
        time.sleep(0.02)
    pid = int(ready.read_text())
    try:
        os.killpg(updater.pid, signal.SIGKILL)
        assert updater.wait(timeout=15) == -signal.SIGKILL
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline:
            stat = subprocess.run(["ps", "-o", "stat=", "-p", str(pid)],
                                  capture_output=True, text=True).stdout.strip()
            if not stat or stat.startswith("Z"):
                break
            time.sleep(0.05)
        else:
            raise AssertionError("preview survived its configured deadline")
    finally:
        try:
            os.kill(pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
PY_GROUP
  ) || rc=$?
  assert 'preview deadline still kills the hook after updater group KILL' test "$rc" = 0
}

if [ "$#" = 0 ]; then
  set -- matrix git_settings global_gitdir global_onbranch older_git_no_hook tag_clash tag_movement shared_store \
    legacy_parent missing_ps missing_python preview_timeout timeout_ignores_signals migration_stdin \
    retry_housekeeping offline_retry check_release signal_retry terminal_signals no_origin preview_config_after_kill preview_git_paths \
    real_partial_clone real_shallow_clone real_safe_bare real_file_never real_ssh_only real_env_protocol \
    real_include_gitdir real_filemode_false real_unusual_order preview_refusal_messages scratch_failure_plan preview_tree_warning \
    preview_shallow_warning archive_padding \
    real_warning_legacy_fsync real_warning_fsync real_warning_trace archive_deadline copied_scratch_unavailable \
    empty_config_values preview_disables_lazy_fetch preview_skips_global_hooks preview_deadline_after_group_kill
fi
for scenario in "$@"; do
  case $scenario in
    real_*) real_git_setting "${scenario#real_}" ;;
    *) "$scenario" ;;
  esac
done

#!/usr/bin/env bash
# test_trailer_hooks.sh: githooks/ refuse AI attribution trailers at commit and at push, and pass
# through to the clone's own .git/hooks (#123). Scratch repos only; nothing touches this checkout.
set -u
ROOT=$(cd "$(dirname "$0")/.." && pwd -P)
HOOKS="$ROOT/githooks"
T=$(mktemp -d)
trap 'rm -rf "$T"' EXIT
pass=0 fail=0
ok()  { pass=$((pass + 1)); printf 'PASS %s\n' "$1"; }
bad() { fail=$((fail + 1)); printf 'FAIL %s\n' "$1"; }
g() { git -c user.name=t -c user.email=t@example.invalid -c init.templateDir= "$@"; }

g init -q --bare "$T/remote.git"
g init -q -b main "$T/w"
cd "$T/w" || exit 1
g remote add origin "$T/remote.git"
g config core.hooksPath "$HOOKS"
g commit -q --allow-empty -m base && g push -q origin main || bad "setup push"

trailer='Co-Authored-By: Some Model <noreply@example.invalid>'
session='Claude-Session-Id: 00000000-0000-4000-8000-000000000000'

if g commit -q --allow-empty -m "one" -m "$trailer" 2>"$T/err"; then bad "commit-msg refuses Co-Authored-By"
else grep -q 'REFUSED (commit-msg)' "$T/err" && ok "commit-msg refuses Co-Authored-By" || bad "commit-msg refusal text"; fi

if g commit -q --allow-empty -m "two" -m "$session" 2>/dev/null; then bad "commit-msg refuses Claude-Session-Id"
else ok "commit-msg refuses Claude-Session-Id"; fi

if g commit -q --allow-empty -m "three" -m "co-authored-by : lower case <x@example.invalid>" 2>/dev/null; then bad "commit-msg is case-insensitive"
else ok "commit-msg is case-insensitive"; fi

g commit -q --allow-empty -m "clean" -m "Mentions Co-Authored-By mid-line, which is not a trailer." \
  && ok "a clean commit lands" || bad "a clean commit lands"
g push -q origin main 2>/dev/null && ok "a clean push goes through" || bad "a clean push goes through"

g commit -q --no-verify --allow-empty -m "sneaky" -m "$trailer"
if g push -q origin main 2>"$T/err"; then bad "pre-push refuses a --no-verify trailer commit"
else grep -q 'REFUSED (pre-push)' "$T/err" && ok "pre-push refuses a --no-verify trailer commit" || bad "pre-push refusal text"; fi
[ "$(git --git-dir="$T/remote.git" log -1 --format=%s main)" = clean ] && ok "remote main did not move" || bad "remote main did not move"

g push -q origin HEAD:refs/heads/side 2>/dev/null && bad "pre-push checks a new branch too" || ok "pre-push checks a new branch too"

g reset -q --hard HEAD~1
g push -q origin main 2>/dev/null && ok "nothing new to push passes" || bad "nothing new to push passes"

# #312: a push by URL (no remote name) checks only the new range. An old trailer commit already published stays
# out of the check, for a new annotated tag and a new branch alike; a new trailer commit is still refused.
g init -q --bare "$T/url.git"
g init -q -b main "$T/u"
(
  cd "$T/u" || exit 1
  g remote add origin "$T/url.git"
  g config core.hooksPath "$HOOKS"
  g commit -q --no-verify --allow-empty -m "old published" -m "$trailer"
  g push -q --no-verify origin main
  g commit -q --allow-empty -m "new clean"
  g push -q origin main 2>/dev/null && ok "url: a clean push by name over an old trailer commit passes" || bad "url: a clean push by name over an old trailer commit passes"
  g tag -a v1 -m v1
  if g push -q "$T/url.git" v1 2>"$T/err"; then ok "url: a new annotated tag pushed by URL passes"
  else bad "url: a new annotated tag pushed by URL passes"; sed 's/^/    /' "$T/err"; fi
  g tag -a v1b -m v1b
  g push -q origin v1b 2>/dev/null && ok "url: control, the same tag push by name passes" || bad "url: control, the same tag push by name passes"
  g push -q "$T/url.git" HEAD:refs/heads/side 2>/dev/null && ok "url: a new clean branch pushed by URL passes" || bad "url: a new clean branch pushed by URL passes"
  # The release order: main by URL first (origin/main stays stale), then the tag by URL; the range is not empty.
  # Git 2.56 moves origin/main on a push by the exact remote.origin.url spelling, so push by a file:// spelling
  # that matches no remote; that leaves origin/main stale on every git version (#329).
  before=$(git rev-parse origin/main)
  g commit -q --allow-empty -m "release clean"
  g push -q "file://$T/url.git" main 2>/dev/null && ok "url: a clean main pushed by URL passes" || bad "url: a clean main pushed by URL passes"
  [ "$(git rev-parse origin/main)" = "$before" ] && ok "url: guard check, the URL push left origin/main stale" || bad "url: guard check, the URL push left origin/main stale"
  g tag -a v1c -m v1c
  g push -q "$T/url.git" v1c 2>/dev/null && ok "url: then a new tag by URL over a stale origin/main passes" || bad "url: then a new tag by URL over a stale origin/main passes"
  g commit -q --no-verify --allow-empty -m "new sneaky" -m "$trailer"
  g tag -a v2 -m v2
  if g push -q "$T/url.git" v2 2>"$T/err"; then bad "url: a new tag over a new trailer commit is refused"
  else grep -q 'REFUSED (pre-push): .* new sneaky' "$T/err" && ok "url: a new tag over a new trailer commit is refused" || bad "url: refusal names the new commit"; fi
  grep -q 'old published' "$T/err" && bad "url: the refusal leaves the old published commit out" || ok "url: the refusal leaves the old published commit out"
  g push -q "$T/url.git" main 2>/dev/null && bad "url: a branch push by URL with a new trailer commit is refused" || ok "url: a branch push by URL with a new trailer commit is refused"
  printf '%s %s\n' "$pass" "$fail" > "$T/u.counts"
)
read -r pass fail < "$T/u.counts"
cd "$T/w" || exit 1

# Pass-through: the clone's own hooks still run and can refuse.
mkdir -p .git/hooks
printf '#!/bin/sh\necho own-pre-commit >> "%s/ran"\n' "$T" > .git/hooks/pre-commit
printf '#!/bin/sh\necho own-commit-msg >> "%s/ran"\n' "$T" > .git/hooks/commit-msg
printf '#!/bin/sh\ncat > "%s/own-stdin"\necho own-pre-push >> "%s/ran"\nexit 1\n' "$T" "$T" > .git/hooks/pre-push
chmod +x .git/hooks/pre-commit .git/hooks/commit-msg .git/hooks/pre-push
g commit -q --allow-empty -m "after own hooks" || bad "commit with own hooks"
grep -q own-pre-commit "$T/ran" && ok "own pre-commit still runs" || bad "own pre-commit still runs"
grep -q own-commit-msg "$T/ran" && ok "own commit-msg still runs" || bad "own commit-msg still runs"
if g push -q origin main 2>/dev/null; then bad "own pre-push can still refuse"
else grep -q own-pre-push "$T/ran" && ok "own pre-push can still refuse" || bad "own pre-push ran"; fi
grep -q 'refs/heads/main' "$T/own-stdin" && ok "own pre-push gets the ref lines" || bad "own pre-push gets the ref lines"

# #263: the documented relative core.hooksPath, set from a worktree, survives that worktree's removal; an absolute
# one silently turns every hook off. A scratch clone with its own committed githooks/.
g init -q -b main "$T/m"
cd "$T/m" || exit 1
cp -R "$HOOKS" githooks
g add githooks && g commit -q -m hooks
g worktree add -q "$T/wt" -b wt
(cd "$T/wt" && g config core.hooksPath githooks)
[ "$(g config --get core.hooksPath)" = githooks ] && ok "relative hooksPath lands in the shared config" || bad "relative hooksPath lands in the shared config"
g worktree remove "$T/wt"
[ -x "$(git rev-parse --git-path hooks)/commit-msg" ] && ok "guard check: --git-path hooks resolves to a commit-msg" || bad "guard check: --git-path hooks resolves to a commit-msg"
if g commit -q --allow-empty -m "after wt removal" -m "$trailer" 2>/dev/null; then bad "relative: gate still runs after the worktree is removed"
else ok "relative: gate still runs after the worktree is removed"; fi
mkdir -p sub
if (cd sub && g commit -q --allow-empty -m "from a subdir" -m "$trailer" 2>/dev/null); then bad "relative: gate runs from a subdirectory"
else ok "relative: gate runs from a subdirectory"; fi
# Control: the old absolute form dangles once its worktree is gone, and the trailer commit lands unchecked.
g worktree add -q "$T/wt2" -b wt2
(cd "$T/wt2" && g config core.hooksPath "$(git rev-parse --show-toplevel)/githooks")
g worktree remove "$T/wt2"
if g commit -q --allow-empty -m "abs dangles" -m "$trailer" 2>/dev/null; then ok "control: absolute hooksPath from a removed worktree runs no gate"
else bad "control: absolute hooksPath from a removed worktree runs no gate"; fi
[ -x "$(git rev-parse --git-path hooks)/commit-msg" ] && bad "guard check flags the dangling path" || ok "guard check flags the dangling path"

printf '%s passed, %s failed\n' "$pass" "$fail"
[ "$fail" = 0 ]

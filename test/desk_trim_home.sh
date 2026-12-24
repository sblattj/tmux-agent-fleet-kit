#!/usr/bin/env bash
# Put a throwaway machine's home back as it was, so nothing a desk did in one round is there in the next. Refs #920.
# test/desk_trim_vm.py runs it as root in the machine; the copies sit in STORE, out of the desks' user's reach.
#
#   desk_trim_home.sh ACTION HOME STORE [USER]
#
#   empty    a new user's home; every copy is dropped
#   keep-new, keep-base    HOME becomes the copy "new" (Claude Code and the kit's tools) or "base" (this side's kit too)
#   back-new, back-base    HOME becomes that copy again. Going back to "new" drops "base": it held another kit
#   end      only end what USER runs
#
# With USER, everything that user runs is ended first, and their temp files and timers go the same way as the home.
# The Claude sign-in is never part of a copy and always stays: an old one put back would no longer work. While the home is
# wiped it waits in STORE/login, root's own. A run that was cut off leaves it there, and the next one puts it back when the
# home has none.
set -eu
act=$1 home=${2%/} store=${3%/} user=${4:-}
[ -d "$home" ] && [ ! -L "$home" ] && [ -n "$store" ] || { echo "no home $home" >&2; exit 1; }
mkdir -p "$store"
chmod 700 "$store"  # a desk that finds a second copy of its home knows it is being watched
fast=; cp --version >/dev/null 2>&1 && fast=--reflink=auto  # GNU: no second copy on disk

if [ -n "$user" ]; then
  busy() { ps -o comm= -u "$user" 2>/dev/null | grep -vE '^(systemd|\(sd-pam\))$' >/dev/null; }
  for _ in $(seq 50); do
    pkill -KILL -u "$user" || true
    busy || break
    sleep 0.1
  done
  if busy; then echo "$user still runs something" >&2; exit 1; fi
fi
[ "$act" != end ] || exit 0

case $act in back-*)
  [ -d "$store/${act#back-}/home" ] || { echo "no copy \"${act#back-}\" of the home: run kit (or provision) first" >&2; exit 1; } ;;
esac
trap '' INT TERM HUP  # whoever called may go away: what is begun gets finished
login=$store/login
(umask 077; mkdir -p "$login")
chmod 700 "$login"
mine=$home/.claude/.credentials.json
[ ! -L "$home/.claude" ] && [ ! -L "$mine" ] && [ -f "$mine" ] || mine=
# What a cut-off run left counts, unless the home has a sign-in of its own that is another one: then somebody signed in since.
if [ ! -f "$login/file" ] || { [ -n "$mine" ] && ! cmp -s "$mine" "$login/file"; }; then
  if [ ! -L "$home/.claude.json" ] && [ -f "$home/.claude.json" ]; then
    cp "$home/.claude.json" "$login/part"; mv "$login/part" "$login/live.json"
  fi
  if [ -n "$mine" ]; then cp -p "$mine" "$login/part"; mv "$login/part" "$login/file"; fi
fi

wipe() { find "$home" -mindepth 1 -maxdepth 1 -exec rm -rf {} +; }
timers() { [ -z "$user" ] || ! command -v crontab >/dev/null || "$@"; }
sign_in() {
  if [ -f "$login/file" ]; then
    if [ ! -d "$home/.claude" ]; then mkdir -m 700 "$home/.claude"; [ -z "$user" ] || chown "$user:" "$home/.claude"; fi
    cp -p "$login/file" "$home/.claude/.credentials.part"  # whole or not there: a half one would look like a newer one
    mv "$home/.claude/.credentials.part" "$home/.claude/.credentials.json"
  fi
  [ -f "$login/live.json" ] || return 0
  python3 -I - "$login/live.json" "$home/.claude.json" <<'P'
import json, os, sys
try:
    who = json.load(open(sys.argv[1])).get("oauthAccount")
except ValueError:  # a desk broke it: the sign-in check says so
    who = None
if who:
    new = not os.path.exists(sys.argv[2])
    have = {} if new else json.load(open(sys.argv[2]))
    have["oauthAccount"] = who
    with open(sys.argv[2], "w") as f:
        json.dump(have, f, indent=1)
P
  [ -z "$user" ] || [ ! -f "$home/.claude.json" ] || chown "$user:" "$home/.claude.json"
}

case $act in
  empty)
    rm -rf "${store:?}/new" "${store:?}/base"
    wipe
    [ ! -d /etc/skel ] || cp -a /etc/skel/. "$home/"
    [ -z "$user" ] || chown -R "$user:" "$home"
    timers crontab -r -u "$user" 2>/dev/null || true
    sign_in ;;
  keep-new | keep-base)
    name=${act#keep-} part=$store/part
    rm -rf "${part:?}" "${store:?}/$name"
    mkdir "$part"
    cp -a $fast "$home" "$part/home"
    rm -f "$part/home/.claude/.credentials.json"
    timers crontab -l -u "$user" > "$part/timers" 2>/dev/null || true
    mv "$part" "$store/$name" ;;
  back-new | back-base)
    name=${act#back-}
    [ "$name" = base ] || rm -rf "${store:?}/base"
    wipe
    cp -a $fast "$store/$name/home/." "$home/"
    if [ -s "$store/$name/timers" ]; then timers crontab -u "$user" "$store/$name/timers"
    else timers crontab -r -u "$user" 2>/dev/null || true; fi
    sign_in ;;
  *) echo "unknown action $act" >&2; exit 2 ;;
esac
if [ -n "$user" ]; then find /tmp /var/tmp /dev/shm -mindepth 1 -user "$user" -prune -exec rm -rf {} + 2>/dev/null || true; fi
rm -rf "${login:?}"
echo "home: $act"

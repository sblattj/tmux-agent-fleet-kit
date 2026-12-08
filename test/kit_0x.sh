# Sourced by tests of the desks that a 1.x fleet no longer has (WATCH, LEARN, LISTEN, BROWSE; part of issue #505). They
# stay in use on 0.x, and during the update, so their tests run the same code as a 0.x kit.
# kit_0x PATH DIR: PATH is a kit, or bin/fleet in one. Prints PATH when that kit's VERSION is 0.x, else the same path in
# a copy at DIR/kit-0x whose VERSION is 0.74.0. DIR is the test's own temp dir, which its cleanup removes.
kit_0x() {
  local kit=$1 rel='' copy
  copy=$(cd "$2" && pwd -P)/kit-0x
  case $1 in */bin/fleet) kit=${1%/bin/fleet} rel=/bin/fleet ;; esac
  case $(cat "$kit/VERSION") in 0.*) printf '%s\n' "$1"; return 0 ;; esac
  if [ ! -e "$copy/VERSION" ]; then
    mkdir -p "$copy" || return 1
    (cd "$kit" && tar cf - --exclude ./.git --exclude __pycache__ .) | tar xf - -C "$copy" || return 1
    echo 0.74.0 > "$copy/VERSION"
  fi
  printf '%s\n' "$copy$rel"
}

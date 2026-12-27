#!/bin/bash
# Builds "Fleet Hands.app" with Apple's Command Line Tools (swiftc, codesign; no Xcode).
#
#   hands/build.sh install <full commit sha> [build number]
#       What a person runs. Builds the files of that commit, signs them with the certificate "Fleet Hands Signing" and
#       puts the app into ~/Applications. Refuses when this checkout isn't at that commit, when hands/ holds anything
#       not committed, or when the certificate is missing. The build number (default 1) is one line in the app: a
#       second build with 2 is a changed app, to see that macOS still takes it for the same one.
#   hands/build.sh adhoc <folder under /tmp>
#       For tests. Builds the files as they are, with a throwaway signature, into that folder.
#
# Both sign with the hardened runtime and no entitlements, and check that on the finished app before placing it.
set -uo pipefail
NAME="Fleet Hands"
BUNDLE_ID="dev.fleetkit.hands"
CERT="Fleet Hands Signing"
CLT="/Library/Developer/CommandLineTools"
APP="$NAME.app"

say() { printf '%s\n' "$*"; }
die() { printf 'build.sh: %s\n' "$*" >&2; exit 1; }
usage() { die "use: build.sh install <full commit sha> [build number], or build.sh adhoc <folder under /tmp>"; }

here=$(cd "$(/usr/bin/dirname "$0")" && pwd -P) || die "can't find my own folder"
[ "$(/usr/bin/uname)" = Darwin ] || die "this is a Mac app; build it on a Mac"
[ -x "$CLT/usr/bin/swiftc" ] || die "Apple's Command Line Tools are missing. Run: xcode-select --install"
[ -n "${HOME:-}" ] || die "HOME is not set"

# every tool runs from the system's own paths with nothing else from the caller's environment
tool() { /usr/bin/env -i HOME="$HOME" PATH=/usr/bin:/bin:/usr/sbin:/sbin DEVELOPER_DIR="$CLT" TMPDIR="$work" LC_ALL=C "$@"; }

mode=${1:-}
number=1
commit="none, a test build"
work=""  # set below; `tool` is not used before
old="" new="" aside=""  # set when the app is placed
cleanup() {
    if [ -n "$aside" ] && [ -d "$aside" ]; then  # stopped half way: the old app goes back, unless the new one is in
        if [ -e "$old" ]; then /bin/rm -rf "${aside:?}"
        else /bin/mv "$aside" "$old" || printf 'build.sh: the old app is still at %s\n' "$aside" >&2; fi
    fi
    if [ -n "$new" ] && [ -d "$new" ]; then /bin/rm -rf "${new:?}"; fi
    if [ -n "$work" ]; then /bin/rm -rf "${work:?}"; fi
}
trap cleanup EXIT
trap 'exit 130' INT TERM HUP
work=$(/usr/bin/mktemp -d /tmp/fleet-hands-build.XXXXXX) || die "can't make a temp folder"

case "$mode" in
install)
    sha=${2:-}
    number=${3:-1}
    [ $# -le 3 ] || usage
    [[ "$sha" =~ ^[0-9a-f]{40}$ ]] || die "give the full 40-character commit sha"
    [[ "$number" =~ ^[1-9][0-9]{0,2}$ ]] || die "the build number is 1 to 999"
    head=$(tool git -C "$here" rev-parse HEAD 2>/dev/null) || die "$here is not in a git checkout"
    [ "$head" = "$sha" ] || die "this checkout is at $head, not at the commit you gave"
    dirty=$(tool git -C "$here" status --porcelain --ignored --untracked-files=all -- . 2>/dev/null) || die "git can't read this checkout"
    [ -z "$dirty" ] || die "hands/ holds changes that are not committed; nothing was built"
    # git status can be told to overlook a file, so this script's own text is compared too
    [ "$(tool git hash-object "$here/build.sh")" = "$(tool git -C "$here/.." rev-parse "$sha:hands/build.sh" 2>/dev/null)" ] \
        || die "build.sh holds changes that are not committed; nothing was built"
    # two lists come back (all, and the trusted ones), so the same certificate can show twice
    ids=$(tool security find-identity -p codesigning 2>/dev/null | /usr/bin/awk -v n="\"$CERT\"" 'index($0, n) {print $2}' | /usr/bin/sort -u)
    [ -n "$ids" ] || die "no certificate named \"$CERT\" in your keychain; make it first (step 1 of the page)"
    [[ "$ids" =~ ^[0-9A-F]{40}$ ]] || die "more than one certificate is named \"$CERT\"; delete the extra ones in Keychain Access"
    sign=$ids
    commit=$sha
    tool git -C "$here/.." archive --format=tar -o "$work/src.tar" "$sha" hands || die "git can't read commit $sha"
    tool tar -xf "$work/src.tar" -C "$work" || die "can't unpack commit $sha"
    src="$work/hands"
    dest="$HOME/Applications"
    ;;
adhoc)
    [ $# -eq 2 ] || usage
    dest=$(cd "$2" 2>/dev/null && pwd -P) || die "no folder $2"
    case "$dest" in /private/tmp/?*) ;; *) die "a test build only goes into a folder under /tmp" ;; esac
    [ -z "$(/bin/ls -A "$dest" | /usr/bin/grep -vxF "$APP")" ] || die "$dest is not empty"
    sign="-"
    src=$here
    ;;
*) usage ;;
esac

old="$dest/$APP"
program="Contents/MacOS/$NAME"
requirement() { tool codesign -d -r- "$1" 2>/dev/null | /usr/bin/sed -n 's/^.*designated => //p'; }
before=""
if [ -e "$old" ] || [ -L "$old" ]; then
    { [ -d "$old" ] && [ ! -L "$old" ]; } || die "$old is not an app; move it away first"
    was=$(tool plutil -extract CFBundleIdentifier raw -o - "$old/Contents/Info.plist" 2>/dev/null)
    [ "$was" = "$BUNDLE_ID" ] || die "$old is some other app; move it away first"
    if tool lsof -t -- "$old/$program" >/dev/null 2>&1; then die "$NAME is open; quit it first (its menu bar icon, Quit)"; fi
    before=$(requirement "$old")
fi

app="$work/$APP"
/bin/mkdir -p "$app/Contents/MacOS" || die "can't write to $work"
printf '// written by build.sh\nlet buildCommit = "%s"\nlet buildNumber = %s\n' "$commit" "$number" > "$work/BuildInfo.swift"
/bin/cat > "$app/Contents/Info.plist" <<PLIST
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0"><dict>
<key>CFBundleIdentifier</key><string>$BUNDLE_ID</string>
<key>CFBundleName</key><string>$NAME</string>
<key>CFBundleExecutable</key><string>$NAME</string>
<key>CFBundlePackageType</key><string>APPL</string>
<key>CFBundleInfoDictionaryVersion</key><string>6.0</string>
<key>CFBundleShortVersionString</key><string>0.1</string>
<key>CFBundleVersion</key><string>$number</string>
<key>LSMinimumSystemVersion</key><string>14.0</string>
<key>LSUIElement</key><true/>
<key>NSHighResolutionCapable</key><true/>
<key>NSPrincipalClass</key><string>NSApplication</string>
</dict></plist>
PLIST

say "building $NAME, build $number, commit: $commit"
arch=$(/usr/bin/uname -m)
tool swiftc -O -swift-version 5 -target "$arch-apple-macosx14.0" -module-name FleetHands -o "$app/$program" \
    "$src/main.swift" "$src/AppWindow.swift" "$src/RealMac.swift" "$src/TestButton.swift" "$work/BuildInfo.swift" \
    || die "swiftc failed; nothing was installed"
if [ "$sign" != "-" ]; then say "signing: macOS may ask about the key. Type your password and choose Allow, NOT Always Allow."; fi
tool codesign --force --sign "$sign" --options runtime --timestamp=none "$app" || die "codesign failed; nothing was installed"

tool codesign --verify --strict --deep "$app" || die "the signature doesn't check out; nothing was installed"
info=$(tool codesign -d --verbose=4 "$app" 2>&1)
[[ "$info" =~ flags=0x[0-9a-f]+\(([a-z,-]+,)?runtime ]] || die "the app has no hardened runtime; nothing was installed"
rights=$(tool codesign -d --entitlements - --xml "$app" 2>/dev/null) || die "can't read the app's entitlements; nothing was installed"
[ -z "$rights" ] || die "the app carries entitlements; nothing was installed"
after=$(requirement "$app")
[ -n "$after" ] || die "can't read the app's signature rule; nothing was installed"

# the old app steps aside inside the same folder and comes back if the new one can't be placed
[ -d "$dest" ] || /bin/mkdir "$dest" || die "can't make $dest"
aside="$dest/.fleet-hands-old.$$"
new="$dest/.fleet-hands-new.$$"
/bin/cp -R "$app" "$new" || die "can't write to $dest; nothing was installed"
if [ -d "$old" ]; then /bin/mv "$old" "$aside" || die "can't move the old app; it is unchanged"; fi
/bin/mv "$new" "$old" || die "can't place the new app; putting the old one back"
/bin/rm -rf "${aside:?}"

say "ready: $old (build $number)"
say "signature rule: $after"
if [ -n "$before" ]; then
    if [ "$before" = "$after" ]; then say "same signature rule as the app it replaced: yes"
    else say "same signature rule as the app it replaced: NO. It was: $before"; fi
fi

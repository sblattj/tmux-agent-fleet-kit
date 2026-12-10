#!/usr/bin/env bash
# Issue #172, part 1: the restart's ROLE-CURRENT check on codex and kiro desks (current, stale, no install), the
# unverified case (no roles/<role>.md in the kit) and the unknown-CLI answer of fleet_role_text. Exit 1 on any FAIL.
. "$(dirname "$0")/desks_restart_clis_common.sh"
ctl=$(FAILS=0; t "inner" false; echo "inner_fails=$FAILS")
t "control: a failing check prints FAIL and counts it" bash -c 'printf "%s" "$1" | grep -q "^FAIL inner" && printf "%s" "$1" | grep -q "inner_fails=1"' _ "$ctl"
t "control: the older roles really differ from the kit's" bash -c '! cmp -s "$1/inbox.md" "$2/roles/inbox.md" && ! cmp -s "$1/inbox.codex.toml" "$2/roles/inbox.codex.toml"' _ "$OLD" "$KIT"

for cli in codex kiro; do
  install_roles "$cli" "$KIT/roles"
  out=$("$FLEET" desks up --no-proof --dir "$W" --cli "$cli" --only inbox 2>&1); rc=$?
  t "$cli: setup: INBOX is up on $cli" test "$rc:$(pane INBOX | cut -c1)" = "0:%" || printf '    %s\n' "$out"
  tmp=$(mktemp); jq --arg s "$(sid_for "$cli")" '.INBOX.session_id = $s' "$R" > "$tmp" && mv "$tmp" "$R"

  # (1) a current role install: ROLE-CURRENT ok, done
  p0=$(pane INBOX)
  out=$("$FLEET" desks restart INBOX --no-proof --poll 0.2 --timeout 30 --wait 2>&1); rc=$?
  t "$cli: current install: the restart exits 0" test $rc -eq 0 || printf '    %s\n' "$out" | tail -5
  t "$cli: current install: INBOX came back on a new pane" bash -c 'test -n "$1" && test "$1" != "$2"' _ "$(pane INBOX)" "$p0"
  t "$cli: current install: ROLE-CURRENT ok, on $cli" has "$out" "ROLE-CURRENT ok INBOX role inbox on $cli"
  t "$cli: current install: no skip" bash -c '! printf "%s" "$1" | grep -q "ROLE-CURRENT skip"' _ "$out"
  t "$cli: current install: ROUTE's inbox says done" grep -q "desk restart of INBOX done.*ROLE-CURRENT ok" "$FLEET_STATE/inbox/ROUTE.jsonl"

  # (2) the role install is from an older kit: ROLE-CURRENT FAIL, named, with the reinstall hint
  install_roles "$cli" "$OLD"
  out=$("$FLEET" desks restart INBOX --no-proof --poll 0.2 --timeout 30 --wait 2>&1); rc=$?
  t "$cli: stale install: the restart exits 1" test $rc -eq 1 || printf '    %s\n' "$out" | tail -5
  t "$cli: stale install: ROLE-CURRENT FAIL, the installed text is not the kit's" bash -c 'printf "%s" "$1" | grep -qE "ROLE-CURRENT FAIL .*(does not start with the current|frontmatter)"' _ "$out"
  t "$cli: stale install: it says to run install/$cli.sh" has "$out" "run install/$cli.sh"
  t "$cli: stale install: ROUTE's inbox has the ROLE-CURRENT FAIL line" grep -q "desk restart of INBOX: back on pane.*ROLE-CURRENT FAIL" "$FLEET_STATE/inbox/ROUTE.jsonl"

  # (3) no role install: the relaunch went on without its role, FAIL
  install_roles "$cli" none
  out=$("$FLEET" desks restart INBOX --no-proof --poll 0.2 --timeout 30 --wait 2>&1); rc=$?
  t "$cli: no install: the restart exits 1" test $rc -eq 1 || printf '    %s\n' "$out" | tail -5
  t "$cli: no install: ROLE-CURRENT FAIL, the relaunch has no role" has "$out" "launches $cli without its role"

  "$FLEET" stop INBOX >/dev/null 2>&1; : > "$FLEET_STATE/inbox/ROUTE.jsonl"
done

# a CLI the check knows, but a kit with no roles/<role>.md: the restart is reported unverified, never plain done
FK=$T/kit; mkdir -p "$FK/bin" "$FK/roles"; cp "$KIT/bin/fleet-desks-restart" "$FK/bin/"
printf '#!/usr/bin/env bash\nexec %q "$@"\n' "$KIT/bin/fleet" > "$FK/bin/fleet"; chmod +x "$FK/bin/fleet"; ln -s "$KIT/lib" "$FK/lib"
install_roles codex "$KIT/roles"
"$FLEET" desks up --no-proof --dir "$W" --cli codex --only inbox >/dev/null 2>&1
tmp=$(mktemp); jq --arg s "$(sid_for codex)" '.INBOX.session_id = $s' "$R" > "$tmp" && mv "$tmp" "$R"
out=$(bash "$FK/bin/fleet-desks-restart" INBOX --no-proof --poll 0.2 --timeout 30 --wait 2>&1); rc=$?
t "unverified: the restart exits 0" test $rc -eq 0 || printf '    %s\n' "$out" | tail -5
t "unverified: the log says ROLE-CURRENT unverified" has "$out" "ROLE-CURRENT unverified"
t "unverified: ROUTE's inbox says NOT verified, not plain done" grep -q "desk restart of INBOX done, but its role is NOT verified" "$FLEET_STATE/inbox/ROUTE.jsonl"
"$FLEET" stop INBOX >/dev/null 2>&1

# lib/fleet_role_text.py: a CLI with no known role install says so (the restart reports it unverified, never done)
out=$(python3 "$KIT/lib/fleet_role_text.py" nosuchcli inbox 2>&1); rc=$?
t "an unknown CLI: fleet_role_text exits 1" test $rc -eq 1
t "an unknown CLI: it says there is no known role install" has "$out" "no known role install for cli nosuchcli"

echo "---"
if [ "$FAILS" = 0 ]; then echo "ALL PASS"; else echo "$FAILS FAIL"; exit 1; fi

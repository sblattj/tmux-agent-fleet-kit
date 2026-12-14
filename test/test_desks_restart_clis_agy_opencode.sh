#!/usr/bin/env bash
# Issue #172, part 2: the restart's ROLE-CURRENT check on agy and opencode desks (current, stale, no install) and the
# sweep of every role on every CLI and rules scope through the real installers. Exit 1 on any FAIL.
. "$(dirname "$0")/desks_restart_clis_common.sh"

for cli in agy opencode; do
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

# every role, every CLI, both rules scopes, through the real installers: the text fleet_role_text reads starts with the
# kit's roles/<role>.md (a false FAIL here would fail every restart of that desk on that CLI). codex once more with
# tomllib hidden, the fallback python < 3.11 takes.
for scope in global lanes; do
  for cli in codex kiro agy opencode; do
    FLEET_RULES_SCOPE=$scope install_roles "$cli" "$KIT/roles"
    bad=
    for rf in "$KIT"/roles/*.agy.md; do
      r=$(basename "$rf" .agy.md); [ -f "$KIT/roles/$r.md" ] || continue
      case " watch learn listen browse " in *" $r "*) continue ;; esac  # #653: gone 1.0 desks get no role file (#728)
      for py in plain notoml; do
        [ "$py" = plain ] || [ "$cli" = codex ] || continue
        if [ "$py" = plain ]; then got=$(python3 "$KIT/lib/fleet_role_text.py" "$cli" "$r" 2>&1)
        else got=$(python3 -c 'import sys, runpy; sys.modules["tomllib"] = None; sys.argv = sys.argv[1:]; runpy.run_path(sys.argv[0], run_name="__main__")' "$KIT/lib/fleet_role_text.py" "$cli" "$r" 2>&1); fi
        n=$(wc -c < "$KIT/roles/$r.md" | tr -d ' ')
        [ "$(printf '%s\n' "$got" | tail -n +2 | head -c "$n" | shasum)" = "$(shasum < "$KIT/roles/$r.md")" ] || bad="$bad $r/$py"
      done
    done
    t "sweep: $cli, $scope rules scope: every role's installed text starts with roles/<role>.md${bad:+ (not:$bad)}" test -z "$bad"
  done
done

echo "---"
if [ "$FAILS" = 0 ]; then echo "ALL PASS"; else echo "$FAILS FAIL"; exit 1; fi

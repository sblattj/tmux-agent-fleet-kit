"""Issue #432 through the Claude PreToolUse hook. Shell input is never executed."""
import json
import subprocess
import sys
import unittest
from pathlib import Path

GUARD = Path(__file__).resolve().parents[1] / "lib" / "fleet_role_guard.py"


class TestGuardHeredoc(unittest.TestCase):
    def test_hook(self):
        for role, forbidden in (("decide", "fleet launch example"), ("route", "git push origin main")):
            body = f"don't parse unmatched ) and \x27 here\n{forbidden}\n\x60{forbidden}\x60\n"
            cases = [
                ("direct", forbidden, True),
                ("quoted", f'fleet send ROUTE "please run {forbidden}"', False),
                ("quoted multiline", f'fleet send ROUTE "note:\n{forbidden}"', False),
                ("cat to file", f"cat > message.txt <<'END'\n{body}END", False),
                ("tee", f'tee "message text.txt" <<"END"\n{body}END\n', False),
                ("tab-indented body", f"cat <<-'END'\n\t{forbidden}\n\tEND", False),
                ("send stdin", f"fleet send ROUTE - <<'END'\n{body}END", False),
                ("cat inside send", f'fleet send ROUTE "$(cat <<\'END\'\n{body}END\n)"', False),
                ("quoted backticks", f'fleet send ROUTE "use `{forbidden}`"', True),
                ("literal backticks", f"fleet send ROUTE 'use `{forbidden}`'", False),
                ("pipe to sh", f"cat <<'END' | sh\n{forbidden}\nEND", True),
                ("bash stdin", f"bash -s <<'END'\n{forbidden}\nEND", True),
                ("env bash", f"env bash <<'END'\n{forbidden}\nEND", True),
                ("python stdin", f"python3 - <<'END'\n{forbidden}\nEND", True),
                ("ssh stdin", f"ssh example.invalid <<'END'\n{forbidden}\nEND", True),
                ("xargs stdin", f"xargs <<'END'\n{forbidden}\nEND", True),
                ("file then run", f"cat > script <<'END'\n{forbidden}\nEND\nbash script", True),
                ("expanded body", f"cat <<END\n$({forbidden})\nEND", True),
                ("shell command string", f"sh -c '{forbidden}'", True),
                ("shell here-string", f"bash <<< '{forbidden}'", True),
                ("remote command string", f"ssh example.invalid '{forbidden}'", True),
                ("eval string", f"eval '{forbidden}'", True),
                ("xargs with command string", f"xargs sh -c '{forbidden}'", True),
                ("inert operator mention", "fleet send ROUTE 'example: << END'", False),
                ("unknown consumer", "unknown <<'END'\nplain text\nEND", True),
                ("unterminated", "cat <<'END'\nplain text", True),
            ]
            for label, command, denied in cases:
                with self.subTest(role=role, case=label):
                    call = {"tool_name": "Bash", "tool_input": {"command": command}}
                    result = subprocess.run(
                        [sys.executable, str(GUARD), "hook", role],
                        input=json.dumps(call), capture_output=True, text=True, check=True, timeout=10,
                    )
                    observed = json.loads(result.stdout)["hookSpecificOutput"]["permissionDecision"] if result.stdout else "allow"
                    expected = "deny" if denied else "allow"
                    print(f"{'PASS' if expected == observed else 'FAIL'} guard {role}: {label} -> {observed}")
                    self.assertEqual(observed, expected)


if __name__ == "__main__":
    unittest.main()

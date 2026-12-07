"""Issue #432 through the Claude PreToolUse hook. Shell input is never executed."""
import json
import subprocess
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
GUARD = ROOT / "lib" / "fleet_role_guard.py"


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
                ("inert operator mention", "fleet send ROUTE 'example: << END'", False),
                ("unterminated with forbidden command", f"cat <<'END'\n{forbidden}", True),
            ]
            self.check_cases(role, cases)

    def test_existing_harmless_forms(self):
        cases = [
            ("python heredoc", "python3 - <<'END'\nprint(1)\nEND", False),
            ("commands around heredoc", "printf before\ncat <<'END'\nplain text\nEND\nprintf after", False),
            ("unquoted heredoc", "cat <<END\nplain text\nEND", False),
            ("here-string", "cat <<< 'plain text'", False),
            ("shell command argument", "bash -c 'printf ok'", False),
            ("python command argument", "python3 -c 'print(1)'", False),
            ("remote command argument", "ssh example.invalid 'printf ok'", False),
            ("eval argument", "eval 'printf ok'", False),
            ("xargs argument", "xargs printf '%s ok'", False),
            ("unterminated harmless text", "echo 'incomplete", False),
        ]
        for config in sorted((ROOT / "roles").glob("*.guard.json")):
            self.check_cases(config.name.split(".", 1)[0], cases)

    def check_cases(self, role, cases):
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

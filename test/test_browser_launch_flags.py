"""Every browser the kit launches with its own profile carries --use-mock-keychain (#319).

On macOS a Chromium-family browser with a fresh --user-data-dir asks the login keychain for its "Safe Storage" key
unless it runs with --use-mock-keychain, and the user gets a modal keychain password dialog on every launch.
--password-store=basic does not help there: Chromium reads that switch on Linux only (chrome/test/base/
test_launcher_utils.cc: "Win, Mac and ChromeOS don't look at the kPasswordStore switch").

The check is static: any code or script file (not docs) that writes a quoted --user-data-dir or
--remote-debugging-port argument must also write --use-mock-keychain within the same launch (the 8 lines around it).
"""
import os
import re
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SKIP_DIRS = {".git", "node_modules", "docs", "openspec", "__pycache__"}
SKIP_EXT = {".md", ".txt", ".json", ".jsonl", ".html", ".css", ".svg", ".png"}
LAUNCH_ARG = re.compile(r"[\"'`](?:--user-data-dir|--remote-debugging-port)")
MOCK = "--use-mock-keychain"
WINDOW = 8
# A launch of the person's own lasting browser profile, not a throwaway one: with the mock keychain the browser could
# not read the passwords and cookies it saved under its real keychain key. {file: text the launch line must hold}
OWN_PROFILE = {"bin/fleet-cdp-browser": "$HOME/.local/share/fleet-cdp-browser/chrome",
               # issue #928: the Windows starter's launcher opens cdp-toolkit's own lasting profile (its sign-ins);
               # the mock keychain is a macOS flag, and that profile must keep reading what it saved
               "install/windows/bootstrap.ps1": '$flags = "--remote-debugging-port=$Port'}
# A fake browser reads the flags its launcher passed it; it launches nothing. {file: text the reading line must hold}
ARGV_READERS = {"test/fake_cdp_browser.py": "arg(\"--",
                # issue #928: greps the flags the starter wrote into its .cmd launcher; it launches nothing
                "test/test_bootstrap_windows.sh": 'check grep -qF -- "--'}


def launch_sites_missing_mock(root=ROOT):
    me = os.path.abspath(__file__)
    out = []
    for d, dirs, files in os.walk(root):
        dirs[:] = [x for x in dirs if x not in SKIP_DIRS]
        for name in files:
            path = os.path.join(d, name)
            if os.path.abspath(path) == me or os.path.splitext(name)[1] in SKIP_EXT:
                continue
            try:
                with open(path, encoding="utf-8") as f:
                    lines = f.read().splitlines()
            except (UnicodeDecodeError, OSError):
                continue
            for i, line in enumerate(lines):
                if LAUNCH_ARG.search(line):
                    own = OWN_PROFILE.get(os.path.relpath(path, root))
                    if own and own in line:
                        continue
                    reads = ARGV_READERS.get(os.path.relpath(path, root))
                    if reads and reads in line:
                        continue
                    window = "\n".join(lines[max(0, i - WINDOW):i + WINDOW + 1])
                    if MOCK not in window:
                        out.append("%s:%d" % (os.path.relpath(path, root), i + 1))
    return out


class BrowserLaunchFlagsTest(unittest.TestCase):
    def test_every_profile_launch_uses_the_mock_keychain(self):
        missing = launch_sites_missing_mock()
        self.assertEqual(missing, [], "browser launches without %s (macOS keychain dialog, #319): %s"
                         % (MOCK, ", ".join(missing)))

    def test_the_check_flags_a_launch_without_the_flag(self):
        import tempfile
        d = tempfile.mkdtemp()
        with open(os.path.join(d, "launch.py"), "w") as f:
            f.write('args = [binary, "--headless=new", "--user-data-dir=" + p, "--password-store=basic"]\n')
        with open(os.path.join(d, "ok.py"), "w") as f:
            f.write('args = [binary, "--user-data-dir=" + p,\n        "--use-mock-keychain", "about:blank"]\n')
        with open(os.path.join(d, "notes.md"), "w") as f:
            f.write('run it with "--user-data-dir=/tmp/x"\n')
        self.assertEqual(launch_sites_missing_mock(d), ["launch.py:1"])

    def test_the_own_profile_exception_covers_only_that_launch(self):
        import tempfile
        d = tempfile.mkdtemp()
        os.makedirs(os.path.join(d, "bin"))
        with open(os.path.join(d, "bin", "fleet-cdp-browser"), "w") as f:
            f.write('extra=("--user-data-dir=$HOME/.local/share/fleet-cdp-browser/chrome")\n'
                    'extra=("--user-data-dir=$tmp/profile")\n')
        self.assertEqual(launch_sites_missing_mock(d), ["bin/fleet-cdp-browser:2"])


if __name__ == "__main__":
    unittest.main()

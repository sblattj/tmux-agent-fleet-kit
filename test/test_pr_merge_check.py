#!/usr/bin/env python3
"""roles.toml pr_merge_check: a PR lane needs the human's grant for a PR before it merges it or pushes to its base branch.

Every case goes through the shell-command hook a Claude and a Codex lane run. Nothing here merges or pushes: the hook
only reads a command. The repo is a scratch one, gh is a stand-in and the grants are made in scratch state."""
import json
from pathlib import Path
import subprocess
import sys
import tomllib
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_pr_grant as grants  # noqa: E402
from pr_lanes_box import AUTHORED, Box, ROOT  # noqa: E402

GUARD = ROOT / "lib" / "fleet_role_guard.py"
REPO, PR, TWO = "example-lab/fixture", "example-lab/fixture#12", "example-lab/fixture#13"
RELEASE = "release-1"
GH = r'''#!/bin/sh
printf '%s\n' "$*" >> "$FLEET_STATE/gh-calls"
test ! -f "$FLEET_STATE/gh-fails" || exit 1
case "$1 $2" in
  "pr list") cat "$FLEET_STATE/open-prs.json" ;;
  "api graphql") echo '{"data":{"node":{"number":12,"repository":{"nameWithOwner":"example-lab/fixture"}}}}' ;;
  *) exit 1 ;;
esac
'''
MUTATION = "gh api graphql -f query='mutation($p:ID!){%s(input:{pullRequestId:$p}){clientMutationId}}' -f p=PR_kwAB12"
# On, each needs the grant for #12. The scratch repo is on feature/a, the branch of #12, which merges into main.
MERGES = [
    "gh pr merge 12 -R example-lab/fixture --squash",
    "gh pr merge https://github.com/example-lab/fixture/pull/12 --rebase",
    "gh pr merge --merge",
    "gh pr merge feature/a",
    "gh -R example-lab/fixture pr merge 12",
    "GH_REPO=example-lab/fixture gh pr merge 12",
    "gh pr merge 12 --admin --squash",
    "gh pr merge 12 --auto --squash",
    "bash -lc 'gh pr merge 12'",
    "true && gh pr merge 12",
    "gh api -X PUT repos/example-lab/fixture/pulls/12/merge",
    "gh api repos/{owner}/{repo}/pulls/12/merge --method PUT -f merge_method=squash",
    MUTATION % "mergePullRequest",
    MUTATION % "enablePullRequestAutoMerge",
    "gh api -X PATCH repos/example-lab/fixture/git/refs/heads/main -f sha=feature/a",
    "gh api repos/example-lab/fixture/merges -f base=main -f head=feature/a",
]
PUSHES = [
    "git push origin feature/a:main",
    "git push origin HEAD:main",
    "git push origin +HEAD:refs/heads/main",
    "git push -o ci.skip origin HEAD:main",
    "git push https://github.com/example-lab/fixture.git HEAD:main",
    "git --no-pager push origin HEAD:main",
    "git push origin main",
    "git push origin :main",
    "git push origin --delete main",
    "git checkout main && git merge feature/a && git push",
    "git push --all origin",
    "git push --mirror",
    "git push origin :",
    "cd {other} && git push",
    "git -C {other} push",
    "git -C {other} push origin HEAD",
]
# On, each stays free without a grant.
FREE = [
    "git push",
    "git push origin feature/a",
    "git push -u origin HEAD",
    "git push --force-with-lease origin feature/a",
    "git push origin HEAD:feature/new",
    "git push --dry-run origin HEAD:main",
    "git push --tags origin",
    "git push origin tag v1",
    "git push /tmp/mirror HEAD:main",
    "git push https://github.com/example-lab/other.git HEAD:main",
    "git status",
    "git merge main",
    "gh pr view 12",
    "gh pr merge --help",
    "gh pr merge 12 --disable-auto",
    "gh pr comment 12 --body 'please merge'",
    "gh api repos/example-lab/fixture/pulls/12/merge",
    "gh api -X PATCH repos/example-lab/fixture/git/refs/heads/feature/a -f sha=abc",
    "gh api graphql -f query='query{viewer{login}}' -f note=mergePullRequest",
    "echo gh pr merge 12",
    "fleet pr-grant run example-lab/fixture#12 merge --method squash --request-id m1",
]
# On, the PR or branch can't be read from the text, grant or not.
UNCLEAR = [
    'gh pr merge "$N"',
    "gh api -X PUT repos/example-lab/fixture/pulls/$N/merge",
    'git push origin "HEAD:$BASE"',
    "gh pr checkout 13 && gh pr merge",
    "gh pr merge 12 --no-such-flag",
]


class MergeCheck(Box, unittest.TestCase):
    set_pr = grants.GrantCLI.set_pr
    bound_pick = grants.GrantCLI.bound_pick
    answer = grants.GrantCLI.answer
    configure = grants.GrantCLI.configure
    cli = grants.GrantCLI.cli

    def setUp(self):
        grants.GrantCLI.setUp(self)
        fake = self.env
        Box.setUp(self)
        (self.bin / "gh").write_text(grants.FAKE)
        self.env.update({k: fake[k] for k in ("GH_HOST", "FIXTURE", "REQUESTS", "READY", "RELEASE")})
        self.put("watch.json", {"prSweep": {"repos": [REPO]}})
        self.on()
        self.start(PR)
        self.edit_row(PR, branch="feature/a")
        self.roles = self.root / "roles.toml"
        self.env["FLEET_ROLES_FILE"] = str(self.roles)
        self.put("goals/release.goal.json", {"goal": "land the release", "phases": []})
        roster = self.get("roster.json")
        roster[RELEASE] = {"name": RELEASE, "cli": "claude", "role": "worker", "status": "live",
                           "goalFile": str(self.state / "goals/release.goal.json")}
        self.put("roster.json", roster)
        self.put("open-prs.json", [{"number": 12, "baseRefName": "main", "headRefName": "feature/a"},
                                   {"number": 13, "baseRefName": "main", "headRefName": "feature/b"}])
        self.other = self.root / "other"
        self.git("init", "-q", "-b", "main", cwd=self.work)
        self.git("remote", "add", "origin", "https://github.com/example-lab/fixture.git")
        self.commit("base")
        self.git("branch", "feature/b")
        self.git("worktree", "add", "-q", str(self.other), "-b", "spare")
        self.git("checkout", "-q", "-b", "feature/a")
        self.edit_row(PR, headSha=self.commit("a"))
        self.git("checkout", "-q", "main", cwd=self.other)
        self.stub()

    def stub(self):
        (self.bin / "gh").write_text(GH)

    def git(self, *args, cwd=None):
        return subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@example.com", *args], check=True, text=True,
                              cwd=str(cwd or self.work), env=self.env, capture_output=True, timeout=30).stdout.strip()

    def commit(self, text, cwd=None):
        self.git("commit", "-q", "--allow-empty", "-m", text, cwd=cwd)
        return self.git("rev-parse", "HEAD", cwd=cwd)

    def set(self, value):
        if value is None:
            self.roles.unlink(missing_ok=True)
        else:
            self.roles.write_text("pr_merge_check = %s\n" % value)

    def grant_pr(self, key=PR, call="Q1"):
        (self.bin / "gh").write_text(grants.FAKE)
        self.answer(call, key=key)
        self.assertEqual(self.cli("grant", key, "--call", call)["state"], "active")
        self.stub()

    def run_hook(self, command, lane=AUTHORED, role="worker", cwd=None):
        """(stdout, stderr, exit code) of the hook for one shell command."""
        env = dict(self.env, FLEET_ROLE=role, **({"FLEET_NAME": lane} if lane else {}))
        call = {"tool_name": "Bash", "tool_input": {"command": command.replace("{other}", str(self.other))},
                "cwd": str(cwd or self.work)}
        p = subprocess.run([sys.executable, str(GUARD), "hook", role], input=json.dumps(call), env=env, cwd=str(self.root),
                           text=True, capture_output=True, timeout=60)
        return p.stdout, p.stderr, p.returncode

    def silent(self, commands, **kw):
        for c in commands:
            with self.subTest(command=c):
                self.assertEqual(self.run_hook(c, **kw), ("", "", 0))

    def refused(self, commands, *parts, **kw):
        for c in commands:
            with self.subTest(command=c):
                out, err, rc = self.run_hook(c, **kw)
                self.assertEqual((err, rc), ("", 0))
                self.assertTrue(out, "not refused")
                got = json.loads(out)["hookSpecificOutput"]
                self.assertEqual(got["permissionDecision"], "deny")
                for part in ("pr_merge_check is on",) + parts:
                    self.assertIn(part, got["permissionDecisionReason"])

    def test_off_and_absent_change_nothing(self):
        for value in (None, '"off"'):
            self.set(value)
            self.silent(MERGES + PUSHES + FREE + UNCLEAR)
        self.assertEqual(self.lines("gh-calls"), [])

    def test_off_is_silent_about_other_bad_keys(self):
        self.roles.write_text('tmux_rgb = "maybe"\n')
        self.silent(MERGES[:1])

    def test_on_refuses_without_a_grant(self):
        self.set('"on"')
        self.refused(MERGES + PUSHES, PR, "fleet pr-grant grant " + PR, "Authorize standing PR actions for " + PR)

    def test_on_leaves_everything_else_alone(self):
        self.set('"on"')
        self.silent(FREE)

    def test_a_grant_lets_that_pr_through(self):
        self.set('"on"')
        self.grant_pr()
        self.silent(MERGES + PUSHES + FREE)
        self.refused(["gh pr merge 13 -R " + REPO, "gh pr merge 12 -R example-lab/other"], "Grant: none")

    def test_what_cannot_be_read_is_refused(self):
        self.set('"on"')
        self.refused(UNCLEAR, "can't tell")
        self.grant_pr()
        self.refused(UNCLEAR, "can't tell")

    def test_a_shared_lane_lands_only_the_granted_pr(self):
        self.start(TWO)
        self.edit_row(TWO, branch="feature/b", headSha=self.git("rev-parse", "feature/b"))
        self.git("checkout", "-q", "feature/b", cwd=self.other)
        self.edit_row(TWO, headSha=self.commit("b", cwd=self.other))
        self.set('"on"')
        self.grant_pr()
        self.silent(["git push origin feature/a:main", "gh pr merge 12"])
        self.refused(["git push origin feature/b:main", "gh pr merge 13", "git push --all origin"], TWO)

    def test_a_stopped_grant_no_longer_counts(self):
        self.set('"on"')
        self.grant_pr()
        self.cli("stop", PR)
        self.stub()
        self.refused(["gh pr merge 12", "git push origin HEAD:main"], "Grant: stopped")

    def test_a_lane_cannot_grant_itself(self):
        self.set('"on"')
        self.answer("Q1", by="worker")
        self.cli("grant", PR, "--call", "Q1", error="explicit current grant", env={"FLEET_NAME": AUTHORED,
                                                                               "FLEET_ROLE": "worker"})
        self.stub()
        self.refused(["gh pr merge 12"], "Grant: none")

    def test_a_dedicated_pr_lane_is_a_pr_lane(self):
        self.failing(PR)
        self.dedicate(PR)
        self.set('"on"')
        lane = self.owner(PR)
        self.assertNotEqual(lane, AUTHORED)
        self.refused(["gh pr merge 12"], PR, lane=lane)

    def test_a_release_lane_lands_by_pushing(self):
        self.set('"on"')
        self.silent(MERGES + PUSHES, lane=RELEASE)
        self.edit_row(PR, lane=RELEASE)
        self.silent(MERGES + PUSHES, lane=RELEASE)

    def test_a_lane_with_no_readable_goal_is_judged_by_the_prs_it_owns(self):
        self.set('"on"')
        (self.state / "goals/release.goal.json").unlink()
        self.silent(["gh pr merge 12", "git push origin HEAD:main"], lane=RELEASE)
        self.edit_row(PR, lane=RELEASE)
        self.refused(["gh pr merge 12", "git push origin HEAD:main"], PR, lane=RELEASE)

    def test_desks_and_a_plain_shell_are_not_checked(self):
        self.set('"on"')
        self.silent(["gh pr merge 12"], lane="ROUTE", role="route")
        self.silent(MERGES + PUSHES, lane=None)

    def test_a_base_that_cannot_be_read_is_refused(self):
        self.set('"on"')
        (self.state / "gh-fails").touch()
        self.refused(["git push origin HEAD:main"], "can't read which branch")
        self.silent(["git push", "git push origin feature/a"])

    def test_an_unreadable_registry_is_refused(self):
        self.set('"on"')
        (self.state / "pr-loops.json").write_text("{")
        self.refused(["git push origin HEAD:main"], "registry")
        self.silent(["git status"])

    def test_a_bad_value_leaves_it_off_and_says_so(self):
        for value in ('"On"', '"yes"', "true", '""'):
            self.set(value)
            with self.subTest(value=value):
                out, _err, rc = self.run_hook("gh pr merge 12")
                said = json.loads(out)
                self.assertEqual((rc, list(said)), (0, ["systemMessage"]))
                self.assertIn("pr_merge_check", said["systemMessage"])
                self.assertIn("off", said["systemMessage"])
                self.silent(["git status"])
                p = self.run_fleet("roles", "check", rc=1)
                self.assertIn("roles.toml:1: key pr_merge_check: on or off", p.stdout)

    def test_roles_show_and_check(self):
        for value, want in ((None, "off (kit)"), ('"off"', "off (file)"), ('"on"', "on (file)")):
            self.set(value)
            self.assertIn("pr_merge_check: %s\n" % want, self.run_fleet("roles", "show").stdout)
            self.run_fleet("roles", "check")

    def test_claude_and_codex_lanes_run_this_hook(self):
        want = "fleet_role_guard.py"
        claude = json.loads((ROOT / "roles/worker.claude.json").read_text())["hooks"]["PreToolUse"][0]
        codex = tomllib.loads((ROOT / "roles/worker.codex.toml").read_text())["hooks"]["PreToolUse"][0]
        for h in (claude, codex):
            self.assertIn("Bash", h["matcher"].split("|"))
            self.assertIn(want, h["hooks"][0]["command"])
            self.assertTrue(h["hooks"][0]["command"].endswith("hook worker"))


if __name__ == "__main__":
    unittest.main()

#!/usr/bin/env python3
"""roles.toml pr_merge_check: a PR lane needs the human's grant for a PR before it merges it or pushes to its base branch.

Every case goes through the shell-command hook a Claude and a Codex lane run. Nothing here merges or pushes: the hook
only reads a command. The repo is a scratch one, gh is a stand-in and the grants are made in scratch state."""
import json
import shutil
from pathlib import Path
import subprocess
import sys
import time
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
    "gh pr merge 12 --squash 2>&1 | tail -5",
    "gh pr merge 12 --squash > /tmp/o",
    "gh pr merge 12 --squash \\\n  --delete-branch",
    "gh \\\n pr merge 12 --squash",
    "if true; then gh pr merge 12 --squash; fi",
    "for i in 1; do gh pr merge 12; done",
    "! gh pr merge 12",
    "{ gh pr merge 12; }",
    'N=12; gh pr merge "$N" --squash',
    'echo "$(gh pr merge 12)"',
    "bash <<'EOF'\ngh pr merge 12\nEOF",
    "bash -euo pipefail <<'EOF'\ngh pr merge 12\nEOF",
    "bash - <<'EOF'\ngh pr merge 12\nEOF",
    "gtimeout 60 gh pr merge 12 --squash",
    "Q='mutation($p:ID!){mergePullRequest(input:{pullRequestId:$p}){clientMutationId}}'\ngh api graphql -f query=\"$Q\" -f p=PR_kwAB12",
    "gtimeout -k 5 60 bash -c 'gh pr merge 12'",
    "bash -c \"$(cat <<'EOF'\ngh pr merge 12\nEOF\n)\"",
    "gh api graphql -f query=\"$(cat <<'EOF'\nmutation { mergePullRequest(input:{pullRequestId:\"PR_kwAB12\"}) { clientMutationId } }\nEOF\n)\"",
    "bash -euo pipefail -c 'gh pr merge 12 --squash'",
    'gh pr merge "$(git branch --show-current)" --squash',
    "gh pr checkout 12 && gh pr merge --squash",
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
    "git push --all origin",
    "git push --mirror",
    "git push origin :",
    "cd {other} && git push",
    "git -C {other} push",
    "git -C {other} push origin HEAD",
    "cd {other} && git push 2>/dev/null",
    "cd {other} && git push >/dev/null 2>&1",
    "cd {other} && git push -q &> /tmp/x.log",
    "pushd {other} && git push",
    'WT={other}; cd "$WT" && git push',
    "if true; then git push origin HEAD:main; fi",
    'b=feature/a; git push origin "${b}:main"',
    'git push origin "$(git branch --show-current):main"',
    "git push gh-work:example-lab/fixture.git HEAD:main",
    "git push ssh://git@ssh.github.com:443/example-lab/fixture.git HEAD:main",
    "git push https://user:FAKE@github.com/example-lab/fixture.git HEAD:main",
    "git push https://user@github.com/example-lab/fixture HEAD:main",
    "cd {other} && git checkout HEAD && git push",
    "cd {other} && git checkout gone.txt && git push",
    "mkdir -p new/dir && cd new/dir && git push origin HEAD:main",
    'git push origin "$(git -C {other} branch --show-current)"',
    'cd "$(git -C {other} rev-parse --show-toplevel)" && git push origin HEAD',
    "cd /tmp && cd {other} && cd - && cd - && git push",
]
# The same, with main free to check out in the lane's own checkout.
LOCAL_MERGES = [
    "git checkout main && git merge feature/a && git push",
    "git checkout main && cd . && git merge feature/a && git push origin HEAD",
    "git checkout main && cd {work} && git merge feature/a && git push origin HEAD",
    "(git checkout main && git merge feature/a) && git push origin HEAD",
    "bash -c 'git checkout main && git merge feature/a' && git push",
    "git -C . checkout main && git -C . merge feature/a && git -C . push",
    "cd /tmp && git -C {work} checkout main && git -C {work} merge feature/a && git -C {work} push origin HEAD",
    "git switch -q main && git merge feature/a && git push",
    "git checkout -qB main && git push",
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
    "git commit --allow-empty -m \"$(cat <<'EOF'\nmerge main, then git push origin HEAD:main\nEOF\n)\" && git push",
    "git merge main",
    "gh pr view 12",
    "gh pr merge --help",
    "gh pr merge 12 --disable-auto",
    "gh pr comment 12 --body 'please merge'",
    "gh api repos/example-lab/fixture/pulls/12/merge",
    "gh api -X PATCH repos/example-lab/fixture/git/refs/heads/feature/a -f sha=abc",
    "gh api graphql -f query='mutation{addComment(input:{subjectId:\"x\",body:\"mergePullRequest\"}){clientMutationId}}'",
    "gh api graphql -f query='query{viewer{login}}' -f note=mergePullRequest",
    "echo gh pr merge 12",
    "git push origin feature/a 2>&1 | tail -5",
    'git push -u origin "$(git branch --show-current)"',
    'B=$(git rev-parse --abbrev-ref HEAD) && git push -u origin "$B"',
    'cd "$(git rev-parse --show-toplevel)" && git push -u origin HEAD',
    "git worktree add ../wt9 -b n9 && cd ../wt9 && git push -u origin HEAD",
    "(cd {other} && git status); git push",
    "git worktree add ../wt9 -b n9 && git -C ../wt9 push -u origin HEAD",
    "gh pr checkout 12 && git commit -m x && git push",
    "git checkout main && git pull && git checkout - && git push",
    "cd {other} && git fetch origin && git checkout fix/z && git commit -m x && git push",
    "cd {other} && git branch fix/y && git checkout fix/y && git push -u origin HEAD",
    "gh pr checkout 12 -R example-lab/fixture --force && git push",
    "gh pr checkout https://github.com/example-lab/fixture/pull/12 && git push",
    "mkdir -p build && cd build && cmake .. && cd .. && git push",
    'cd "$PWD" && git push',
    'TOP=$(git rev-parse --show-toplevel 2>/dev/null || pwd); cd "$TOP" && git push',
    "git push git@gitlab.example.com:team/sub/repo.git HEAD:main",
    "git push https://user:FAKE@gitlab.example.com/team/sub/repo.git HEAD:main",
    "mkdir -p up/low && cd up && git push",
    "cd {other} && git status; cd - && git push",
    "pushd {other} && git status; popd && git push",
    'cd "$(git rev-parse --show-toplevel)/web" && git push -u origin HEAD',
    'B=$(git branch --show-current); cd web && git push -u origin "$B"',
    "git checkout -b n10 && cd web && git push -u origin HEAD",
    "git checkout main f.txt && git commit -m x && git push",
    "git commit -F - <<'EOF'\ngit push origin main\nEOF",
    "gh pr comment 12 -R example-lab/fixture --body-file - <<'EOF'\ngh pr merge 12\nEOF",
    "gh pr create --title x --body \"$(cat <<'EOF'\ngh pr merge 12 isn't run\nEOF\n)\"",
    "gh api graphql -f query='mutation($b:String!){addComment(input:{body:$b}){clientMutationId}}' -f b='rename mergeBranch'",
    "fleet pr-grant run example-lab/fixture#12 merge --method squash --request-id m1",
]
# On, the PR or branch can't be read from the text, grant or not.
UNCLEAR = [
    'gh pr merge "$N"',
    "gh api -X PUT repos/example-lab/fixture/pulls/$N/merge",
    'git push origin "HEAD:$BASE"',
    "gh pr checkout 13 && gh pr merge",
    "gh pr merge 12 --no-such-flag",
    "gh pr merge `echo 13`",
    "gh pr merge $(gh pr list --json number -q '.[1].number') --squash",
    "echo 13 | xargs gh pr merge --squash",
    "for n in 12 13; do gh pr merge $n; done",
    'git push origin "${branch}:$BASE"',
    'cd "$WT" && git push',
    'git push origin "${BASE:-main}"',
    "export GH_REPO=$R; gh pr merge 12",
    'cd "$WT" && git push -u origin HEAD',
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
        (self.work / "web").mkdir()
        (self.other / "gone.txt").touch()
        self.git("add", "gone.txt", cwd=self.other)
        (self.other / "gone.txt").unlink()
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
        call = {"tool_name": "Bash", "tool_input": {"command": command.replace("{other}", str(self.other)).replace("{work}", str(self.work))},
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

    def test_a_merge_made_here_and_pushed_is_refused(self):
        self.set('"on"')
        self.git("checkout", "-q", "spare", cwd=self.other)
        self.refused(LOCAL_MERGES, PR)
        self.grant_pr()
        self.silent(LOCAL_MERGES)

    def test_on_leaves_everything_else_alone(self):
        self.set('"on"')
        self.silent(FREE)

    def test_a_grant_lets_that_pr_through(self):
        self.set('"on"')
        self.grant_pr()
        self.silent(MERGES + PUSHES + FREE)
        self.refused(["gh pr merge 13 -R " + REPO, "gh pr merge 12 -R example-lab/other",
                      "export GH_REPO=example-lab/other; gh pr merge 12",
                      "GH_REPO=example-lab/other bash -c 'gh pr merge 12'"], "Grant: none")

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

    def change(self, name, cwd=None):
        """A commit with content on the branch that CWD has checked out."""
        place = cwd or self.work
        (place / name).write_text(name)
        self.git("add", name, cwd=place)
        return self.commit(name, cwd=place)

    def two_prs(self):
        """#12 on feature/a has a grant, #13 on feature/b has none; both change the same line. self.other is on main."""
        def line(cwd):
            (cwd / "LOG").write_text(cwd.name + "\n")
            self.git("add", "LOG", cwd=cwd)
            return self.commit("log", cwd=cwd)
        self.git("update-ref", "refs/remotes/origin/main", "main")
        self.edit_row(PR, headSha=line(self.work))
        self.start(TWO)
        self.git("checkout", "-q", "feature/b", cwd=self.other)
        self.edit_row(TWO, branch="feature/b", headSha=line(self.other))
        self.git("checkout", "-q", "main", cwd=self.other)
        self.set('"on"')
        self.grant_pr()

    def test_with_several_prs_a_granted_one_lands_as_it_is_on_github(self):
        self.two_prs()
        plain = ["git push origin feature/a:main", "git fetch origin && git push origin feature/a:main", "gh pr merge 12"]
        self.silent(plain, cwd=self.other)
        self.silent(["git push origin HEAD:main", "git remote -v && git merge-base main feature/a && git push origin feature/a:main"])
        self.git("merge", "-q", "--ff-only", "feature/a", cwd=self.other)
        self.silent(["git push", "git push origin main"], cwd=self.other)
        self.change("more.txt")  # not on GitHub yet
        self.refused(["git push origin feature/a:main"], TWO, "git push origin BRANCH:main")
        self.git("update-ref", "refs/remotes/origin/feature/a", "feature/a")  # what a push of the branch does
        self.silent(plain)
        self.git("merge", "-q", "-s", "ours", "-m", "both", "feature/b")
        self.git("update-ref", "refs/remotes/origin/feature/a", "feature/a")
        self.refused(["git push origin feature/a:main"], TWO)

    def test_a_grant_does_not_carry_another_pr_along(self):
        self.two_prs()
        self.refused(["git merge feature/b && git push", "git merge feature/a && git merge feature/b && git push",
                      "git merge --squash feature/b && git commit -m b && git push origin main",
                      "git pull origin feature/b && git push", "git cherry-pick feature/b && git push",
                      "git fetch origin pull/13/head && git merge FETCH_HEAD && git push", "git merge \"$B\" && git push",
                      "git checkout feature/a && git merge feature/b && git push origin HEAD:main",
                      "git fetch origin +feature/b:feature/a && git push origin feature/a:main",
                      "git branch -f feature/a feature/b && git push origin feature/a:main",
                      "git push origin feature/b:main"], TWO, cwd=self.other)
        self.git("fetch", "-q", ".", "feature/a", cwd=self.other)  # FETCH_HEAD is the granted PR until the line fetches again
        self.refused(["git fetch origin pull/13/head && git push origin FETCH_HEAD:main",
                      "git fetch origin feature/b\ngit push origin FETCH_HEAD:main"], TWO, "ask DECIDE", cwd=self.other)
        self.git("merge", "-q", "--no-ff", "-m", "a", "feature/a", cwd=self.other)
        for how in (["merge", "--squash"], ["merge", "--no-ff"], ["cherry-pick"]):  # all stop on the conflict
            subprocess.run(["git", *how, "feature/b"], cwd=self.other, capture_output=True)
            (self.other / "LOG").write_text("work\nother\n")
            self.refused(["git add LOG && git commit -m b && git push", "git add LOG && git merge --continue && git push",
                          "git add LOG && git cherry-pick --continue && git push origin main"], TWO, cwd=self.other)
            self.git("add", "LOG", cwd=self.other)
            self.refused(["git commit -m b && git push"], TWO, cwd=self.other)
            self.commit("b", cwd=self.other)
            self.refused(["git push", "git push origin main", "git reset --hard HEAD && git push"], TWO, cwd=self.other)
            self.git("reset", "-q", "--hard", "HEAD~1", cwd=self.other)

    def test_a_detached_worktree_is_read_too(self):
        self.two_prs()
        land = Path(self.work).parent / "land"
        self.git("worktree", "add", "-q", "--detach", str(land), "feature/b")
        self.refused(["git merge feature/a && git push origin HEAD:main", "git push origin HEAD:main"], TWO, cwd=land)
        self.git("checkout", "-q", "--detach", "feature/a", cwd=land)
        self.refused(["git push origin HEAD:main"], "git push origin BRANCH:main", cwd=land)
        self.silent(["git push origin feature/a:main"], cwd=land)

    def test_a_pr_from_the_main_branch_of_a_fork(self):
        self.two_prs()
        self.edit_row(TWO, branch="main")
        self.silent(["git push origin feature/a:main"], cwd=self.other)
        self.edit_row(TWO, branch="feature/b")
        self.edit_row(PR, branch="main")
        self.git("merge", "-q", "--squash", "feature/b", cwd=self.other)
        self.commit("b", cwd=self.other)
        self.refused(["git push", "git push origin HEAD:main"], TWO, cwd=self.other)

    def test_a_fork_that_is_behind_does_not_refuse_a_granted_pr(self):
        self.two_prs()
        self.git("remote", "set-url", "origin", "https://github.com/someone/fixture.git")
        self.git("remote", "add", "upstream", "https://github.com/example-lab/fixture.git")
        self.silent(["git push upstream feature/a:main"], cwd=self.other)
        self.refused(["git push upstream feature/b:main"], TWO, cwd=self.other)

    def test_slow_git_calls_stay_inside_the_hook_limit(self):
        self.set('"on"')
        real = shutil.which("git")
        (self.bin / "git").write_text("#!/bin/sh\nsleep 3\nexec %s \"$@\"\n" % real)
        (self.bin / "git").chmod(0o755)
        began = time.monotonic()
        self.refused(["cd {other} && git checkout -b x1 && git push && cd {work} && git push && git push origin HEAD:main"],
                     "took too long")
        self.assertLess(time.monotonic() - began, 10)
        began = time.monotonic()
        self.refused(["cd web && gh pr merge"])
        self.assertLess(time.monotonic() - began, 10)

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

    def test_a_slow_lookup_stays_inside_the_hook_limit(self):
        self.set('"on"')
        far = "example-lab/second#7"
        self.put("watch.json", {"prSweep": {"repos": [REPO, "example-lab/second"]}})
        self.start(far)
        (self.bin / "gh").write_text("#!/bin/sh\nexec sleep 30\n")
        began = time.monotonic()
        self.refused(['cd "$WT" && git push origin feature/new'], "can't read which branch")
        self.assertLess(time.monotonic() - began, 9.5)  # Claude gives this hook 10 s

    def test_a_granted_push_over_two_lines_with_a_slow_gh(self):
        """A command with a CR is read more than once; its grant is read once."""
        self.set('"on"')
        self.start(TWO)  # its other PR has no grant and another base, so gh is asked
        self.put("open-prs.json", [{"number": 12, "baseRefName": "main", "headRefName": "feature/a"},
                                   {"number": 13, "baseRefName": "next", "headRefName": "feature/b"}])
        self.grant_pr()
        (self.bin / "gh").write_text(GH.replace("#!/bin/sh\n", "#!/bin/sh\nsleep 4\n"))
        (self.state / "gh-calls").unlink(missing_ok=True)
        self.silent(["git status\r\ngit push origin HEAD:main\r\n"])
        self.assertEqual(len(self.lines("gh-calls")), 1)

    def test_a_removed_directory_does_not_refuse_a_normal_push(self):
        self.set('"on"')
        gone = self.root / "gone"
        gone.mkdir()
        run = "cd %s && rmdir %s && exec %s %s hook worker" % (gone, gone, sys.executable, GUARD)
        call = {"tool_name": "Bash", "tool_input": {"command": "cd %s && git push origin feature/a" % self.work}, "cwd": str(gone)}
        p = subprocess.run(["sh", "-c", run], input=json.dumps(call), text=True, capture_output=True, timeout=60,
                           env=dict(self.env, FLEET_ROLE="worker", FLEET_NAME=AUTHORED))
        self.assertEqual((p.stdout, p.returncode), ("", 0))

    def test_an_unreadable_registry_is_refused(self):
        self.set('"on"')
        (self.state / "pr-loops.json").write_text("{")
        self.refused(["git push origin HEAD:main"], "registry")
        self.silent(["git status"])

    def test_the_kiro_and_agy_hooks_do_not_ask_it(self):
        self.set('"on"')
        merge = "gh pr merge 12"
        self.refused([merge])  # control: a Claude or Codex lane is asked
        env = dict(self.env, FLEET_ROLE="worker", FLEET_NAME=AUTHORED)
        for name, args, call in (
                ("kiro", [GUARD, "kiro-hook", "worker"], lambda c: {"tool_name": "execute_bash", "tool_input": {"command": c}}),
                ("agy", [GUARD.with_name("fleet_agy_guard.py"), "hook", "worker"],
                 lambda c: {"toolCall": {"name": "run_command", "args": {"CommandLine": c}}})):
            for command, denied in ((merge, False), ("fleet park x", True)):  # the second: the hook does judge
                with self.subTest(hook=name, command=command):
                    p = subprocess.run([sys.executable, *map(str, args)], input=json.dumps(call(command)), env=env,
                                       cwd=str(self.work), text=True, capture_output=True, timeout=60)
                    said = p.stdout + p.stderr
                    self.assertEqual("Bash(fleet park:*)" in said, denied, said)
                    if not denied:
                        self.assertEqual((said, p.returncode), ("", 0))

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

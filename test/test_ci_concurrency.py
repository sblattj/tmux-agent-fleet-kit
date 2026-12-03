"""Issue #341: CI never cancels or replaces a run of a push to main; only a pull request's newer run supersedes its older one.

GitHub keeps at most one running and one pending run per concurrency group, and a newly queued run cancels the
pending one even with cancel-in-progress false. So a push to main must get a group of its own (per commit), and
cancel-in-progress must be off for it. This lints every workflow in .github/workflows/ that has a top-level
concurrency block: it evaluates the group and cancel-in-progress expressions for made-up events (two pushes to main,
two tag pushes, two pushes to one pull request) with a small evaluator for the GitHub expression subset the
workflows use. No PyYAML (the runners may lack it). A self-test feeds the old tests.yml block, which must go red.
Run: python3 -m unittest test/test_ci_concurrency.py
"""
import glob
import os
import re
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
WORKFLOWS = os.path.join(ROOT, ".github", "workflows")

OLD_TESTS_YML = """on:
  pull_request:
  push:
    branches: ['**']

concurrency:
  group: tests-${{ github.ref }}
  cancel-in-progress: true
"""

_TOKEN = re.compile(r"\s*(?:(?P<str>'(?:[^']|'')*')|(?P<op>==|!=|&&|\|\||!|\(|\)|,)"
                    r"|(?P<num>\d+)|(?P<name>[A-Za-z_][A-Za-z0-9_.-]*))")
_FUNCS = {
    "format": lambda f, *a: re.sub(r"\{(\d+)\}", lambda m: str(a[int(m.group(1))]), f),
    "startsWith": lambda s, p: str(s).lower().startswith(str(p).lower()),
    "endsWith": lambda s, p: str(s).lower().endswith(str(p).lower()),
    "contains": lambda s, p: str(p).lower() in str(s).lower(),
}


def eval_expr(expr, ctx):
    """Evaluate one GitHub Actions expression (the part inside ${{ }}) against ctx, a dict of dotted names."""
    out, pos = [], 0
    expr = expr.strip()
    while pos < len(expr):
        m = _TOKEN.match(expr, pos)
        if not m or m.end() == pos:
            raise ValueError("cannot parse expression: %r at %d" % (expr, pos))
        pos = m.end()
        if m.group("str") is not None:
            out.append(repr(m.group("str")[1:-1].replace("''", "'")))
        elif m.group("num") is not None:
            out.append(m.group("num"))
        elif m.group("op"):
            out.append({"&&": " and ", "||": " or ", "!": " not "}.get(m.group("op"), m.group("op")))
        else:
            name = m.group("name")
            if name in ("true", "false"):
                out.append(name.capitalize())
            elif name in _FUNCS:
                out.append("_f[%r]" % name)
            else:
                out.append("_c.get(%r, '')" % name)
    return eval("".join(out), {"__builtins__": {}}, {"_f": _FUNCS, "_c": ctx})  # noqa: S307 (own repo text)


def render(value, ctx):
    """A workflow scalar: a plain string, or one with ${{ }} parts. A value that is only one expression keeps its type."""
    value = value.strip().strip("'\"") if not value.strip().startswith("${{") else value.strip()
    whole = re.fullmatch(r"\$\{\{(.*)\}\}", value)
    if whole:
        return eval_expr(whole.group(1), ctx)
    return re.sub(r"\$\{\{(.*?)\}\}", lambda m: str(eval_expr(m.group(1), ctx)), value)


def top_block(text, key):
    """Lines of a top-level YAML mapping block (key: at column 0), as (indent, stripped line) pairs."""
    lines, inside = [], False
    for raw in text.splitlines():
        if re.match(r"^%s:\s*(#.*)?$" % re.escape(key), raw):
            inside = True
            continue
        if inside:
            if raw and not raw[0].isspace() and not raw.startswith("#"):
                break
            if raw.strip() and not raw.strip().startswith("#"):
                lines.append((len(raw) - len(raw.lstrip()), raw.strip()))
    return lines


def concurrency(text):
    """The top-level concurrency block's group and cancel-in-progress, or None if there is none."""
    block = top_block(text, "concurrency")
    if not block:
        return None
    fields = {}
    for _, line in block:
        k, _, v = line.partition(":")
        fields[k.strip()] = v.split(" #")[0].strip()
    return fields.get("group", ""), fields.get("cancel-in-progress", "false")


def push_triggers(text):
    """(branches?, tags?, pull_request?) from the top-level on: block."""
    block = top_block(text, "on")
    branches = tags = pr = False
    in_push = False
    for indent, line in block:
        if indent == 2:
            in_push = line.startswith("push:")
            pr = pr or line.startswith("pull_request:")
        elif in_push and line.startswith("branches"):
            branches = True
        elif in_push and line.startswith("tags"):
            tags = True
    return branches, tags, pr


def is_true(v):
    return v is True or str(v).strip().lower() == "true"


def event(name, ref, sha):
    return {"github.event_name": name, "github.ref": ref, "github.sha": sha, "github.run_id": sha,
            "github.head_ref": "fix/x" if name == "pull_request" else "", "github.workflow": "w"}


def problems(text):
    """Every way this workflow's concurrency lets one push cancel or replace another push's run."""
    conc = concurrency(text)
    if conc is None:
        return []
    group, cancel = conc
    branches, tags, pr = push_triggers(text)
    out = []
    pairs = []
    if branches:
        pairs.append(("push to main", event("push", "refs/heads/main", "a" * 40),
                      event("push", "refs/heads/main", "b" * 40)))
    if tags:
        pairs.append(("tag push", event("push", "refs/tags/v1.0.0", "c" * 40),
                      event("push", "refs/tags/v1.0.1", "d" * 40)))
    for label, e1, e2 in pairs:
        g1, g2 = render(group, e1), render(group, e2)
        if g1 == g2:
            out.append("%s: two commits share group %r, so a newer run cancels the pending one" % (label, g1))
        for e in (e1, e2):
            if is_true(render(cancel, e)):
                out.append("%s: cancel-in-progress is true for %s" % (label, e["github.ref"]))
                break
    if pr:
        p1 = event("pull_request", "refs/pull/7/merge", "e" * 40)
        p2 = event("pull_request", "refs/pull/7/merge", "f" * 40)
        if render(group, p1) != render(group, p2):
            out.append("pull_request: two pushes to one PR get different groups, so a superseded run is not cancelled")
        if not is_true(render(cancel, p1)):
            out.append("pull_request: cancel-in-progress is not true, so a superseded PR run keeps a runner")
    return out


class Evaluator(unittest.TestCase):
    def test_subset(self):
        c = event("push", "refs/heads/main", "abc")
        self.assertEqual(render("tests-${{ github.ref }}", c), "tests-refs/heads/main")
        self.assertIs(render("${{ github.event_name == 'pull_request' }}", c), False)
        self.assertEqual(render("${{ github.event_name == 'pull_request' && github.ref || github.sha }}", c), "abc")
        self.assertTrue(is_true(render("true", c)))
        self.assertFalse(is_true(render("false", c)))
        self.assertIs(render("${{ !contains(github.ref, 'release/') }}", c), True)
        self.assertEqual(render("${{ format('x-{0}', github.sha) }}", c), "x-abc")


class OldBlockGoesRed(unittest.TestCase):
    def test_old_tests_yml_is_red(self):
        found = problems(OLD_TESTS_YML)
        self.assertTrue(any("share group" in p for p in found), found)
        self.assertTrue(any("cancel-in-progress is true" in p for p in found), found)


class Workflows(unittest.TestCase):
    def test_found_workflows(self):
        self.assertTrue(glob.glob(os.path.join(WORKFLOWS, "*.yml")), "no workflows found")

    def test_tests_yml_has_concurrency(self):
        with open(os.path.join(WORKFLOWS, "tests.yml")) as f:
            self.assertIsNotNone(concurrency(f.read()), "tests.yml lost its concurrency block")

    def test_no_push_cancels_or_replaces_another(self):
        for path in sorted(glob.glob(os.path.join(WORKFLOWS, "*.yml"))):
            with self.subTest(workflow=os.path.basename(path)):
                with open(path) as f:
                    self.assertEqual(problems(f.read()), [])


if __name__ == "__main__":
    unittest.main()

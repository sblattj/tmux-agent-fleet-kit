#!/usr/bin/env python3
"""No test class hides one of unittest's own methods.

A helper named `fail` on a TestCase replaces TestCase.fail, which assertIn, assertEqual on lists and dicts and
others call to report a failure: those assertions then never fail. The same goes for `id`, `run`, `subTest`,
`skipTest` and the rest. This reads every .py file under test/ without running it."""
import ast
import os
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
THEIRS = {n for c in (unittest.TestCase, unittest.IsolatedAsyncioTestCase) for n in dir(c) if not n.startswith("__")}
# meant to be replaced or set by a test
HOOKS = {"setUp", "tearDown", "setUpClass", "tearDownClass", "asyncSetUp", "asyncTearDown", "runTest",
         "maxDiff", "longMessage", "failureException"}
DELIBERATE = {("bounded_case.py", "BoundedCase", n) for n in ("run", "doCleanups")}  # they time each test's parts
ROOTS = {"TestCase", "IsolatedAsyncioTestCase"}


def defined(node):
    """(name, line) for every method, class attribute and `self.name =` of a class."""
    for item in node.body:
        if isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            yield item.name, item.lineno
        elif isinstance(item, (ast.Assign, ast.AnnAssign)):
            for t in item.targets if isinstance(item, ast.Assign) else [item.target]:
                if isinstance(t, ast.Name):
                    yield t.id, item.lineno
    for t in ast.walk(node):
        if (isinstance(t, ast.Attribute) and isinstance(t.ctx, ast.Store)
                and isinstance(t.value, ast.Name) and t.value.id == "self"):
            yield t.attr, t.lineno


def hidden(sources):
    """["file:line Class.name"] for {file name: source text}. A class counts when it is a TestCase by its bases, here
    or through an import, or is mixed into one. Two files may use one class name for unlike classes."""
    classes, bases = {}, {}
    for f, text in sources.items():
        tree, mod = ast.parse(text, f), os.path.basename(f)[:-3]
        names, modules, here = {}, {}, []
        for n in ast.walk(tree):
            if isinstance(n, ast.ImportFrom) and n.module:
                names.update({a.asname or a.name: (n.module, a.name) for a in n.names})
            elif isinstance(n, ast.Import):
                modules.update({a.asname or a.name: a.name for a in n.names})
            elif isinstance(n, ast.ClassDef):
                here.append(n)
        own = {n.name for n in here}
        for n in here:
            classes[mod, n.name] = f, n
            bases[mod, n.name] = [
                (mod, b.id) if isinstance(b, ast.Name) and b.id in own else
                names.get(b.id, ("", b.id)) if isinstance(b, ast.Name) else
                (modules.get(getattr(b.value, "id", ""), ""), b.attr) if isinstance(b, ast.Attribute) else ("", "")
                for b in n.bases]
    cases, named = set(), set(ROOTS)
    while True:  # a base loaded by path (importlib) is not in the imports: it counts by its name
        more = {k for k, bs in bases.items()
                if any(b[1] in ROOTS or b in cases or (b not in classes and b[1] in named) for b in bs)} - cases
        if not more:
            break
        cases |= more
        named |= {k[1] for k in more}
    used = set(cases)
    while True:
        more = {b for k in used for b in bases.get(k, ()) if b in classes} - used
        if not more:
            break
        used |= more
    return sorted({"%s:%d %s.%s" % (classes[k][0], line, k[1], name)
                   for k in used for name, line in defined(classes[k][1])
                   if name in THEIRS - HOOKS
                   and (os.path.basename(classes[k][0]), k[1], name) not in DELIBERATE})


class HiddenMethodTest(unittest.TestCase):
    def test_no_test_class_hides_a_unittest_method(self):
        sources = {}
        for root, _, files in os.walk(HERE):
            for fn in files:
                if fn.endswith(".py"):
                    p = os.path.join(root, fn)
                    with open(p, encoding="utf-8") as f:
                        sources[os.path.relpath(p, HERE)] = f.read()
        self.assertIn("bounded_case.py", sources)
        self.assertEqual(hidden(sources), [])

    def test_a_planted_case_is_caught(self):
        planted = {
            "base.py": "import unittest\nclass Base(unittest.TestCase):\n    def setUp(self):\n        self.id = 1\n",
            "kept.py": "from base import Base\nclass Mix:\n    def subTest(self):\n        pass\n"
                       "class Kept(Mix, Base):\n    maxDiff = None\n    def fail(self, on=True):\n        pass\n"
                       "    assertIn = print\n",
            "other.py": "class Kept:\n    def run(self):\n        pass\n",  # the same name, no TestCase
        }
        self.assertEqual(hidden(planted), ["base.py:4 Base.id", "kept.py:3 Mix.subTest", "kept.py:7 Kept.fail",
                                           "kept.py:9 Kept.assertIn"])


if __name__ == "__main__":
    unittest.main()

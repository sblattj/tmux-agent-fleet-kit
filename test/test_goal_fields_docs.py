"""test_goal_fields_docs.py: the goal file fields in README and INTERFACES are the ones `fleet-goal check`
refuses a file over, and the example goal file passes `check` and `condition`.

Held to the checker: which fields there are, which are needed, and their types (not on rows typed `any`). The
Rules column is prose and is not tested.

The documented side is the table between the goal-fields markers in each
document. The checker side is behavior: the checker's own Python runs with every key it reads recorded, and each
field (read or documented) is then left out and given the wrong type. SAMPLE only supplies valid values.

Limit: a new rule is seen when `validate` reads its key through get, [] or `in` while judging SAMPLE or one of
its broken copies. A rule that walks items(), refuses unknown keys, needs a value SAMPLE lacks (an entry in
`done`, say) or lives outside `validate` goes unseen.
"""
import contextlib
import copy
import io
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import types
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import own_state  # noqa: E402,F401  this test and what it starts get a state folder of their own (#1140)
FLEET_GOAL = os.path.join(ROOT, "bin", "fleet-goal")
EXAMPLE = os.path.join(ROOT, "docs", "goal.example.json")
DOCS = ("README.md", "INTERFACES.md")
AT = "2030-01-02T03:04:05Z"

SAMPLE = {
    "goal": {"title": "t", "objective": "o"},
    "phases": [{"id": "P1"}],
    "gates": {"G1": "g"},
    "nextAction": "n",
    "done": [],
    "openCalls": [{"id": "Q1", "question": "q", "status": "open", "blocks": ["P1"]}],
    "decisions": [{"id": "Q2", "decision": "d"}],
    "tools": ["base", "mcp:x"],
    "keepTools": ["Workflow"],
    "costTag": "tag",
    "complexity": 3,
    "parent": "p",
    "bundleReason": "b",
    "authorizedBy": ["Q2"],
    "desktop": {"apps": ["TextEdit"], "trust": 1},
    "at": AT,
    "answeredAt": AT,
    "lastReconciled": AT,
}
# The other valid shape of a field that has two, and a value for a field SAMPLE's shape leaves no room for.
OTHER_SHAPES = {"goal": ["a goal as text"], "gates": [[{"id": "G1"}]]}
BY_TYPE = {
    "string": ["", "x"],
    "number": [0, 99, 1.5],
    "boolean": [True, False],
    "null": [None],
    "list": [[], [0]],
    "object": [{}, {"x": 1}],
}


def load_checker():
    with open(FLEET_GOAL, encoding="utf-8") as fh:
        src = fh.read()
    body = src.split("<<'PY'\n", 1)[1].rsplit("\nPY", 1)[0]
    body = body.replace("\nmain(sys.argv[1:])", "")
    os.environ["FLEET_GOAL_LIB"] = os.path.join(os.path.dirname(FLEET_GOAL), "..", "lib")  # as its shell part sets it
    mod = types.ModuleType("fleet_goal_under_test")
    exec(compile(body, FLEET_GOAL, "exec"), mod.__dict__)
    return mod


class Checker:
    def __init__(self):
        self.mod = load_checker()
        self.read = set()
        self.mod.json = types.SimpleNamespace(
            load=lambda fh: self._wrap(json.load(fh), ""), loads=json.loads, dumps=json.dumps)
        self.tmp = tempfile.TemporaryDirectory(prefix="goal-fields-")
        self.path = os.path.join(self.tmp.name, "g.goal.json")

    def _wrap(self, node, where):
        read = self.read
        alias = self.mod.OPEN_KEYS

        def note(key):
            path = where + str(key)
            for old in alias[1:]:
                path = path.replace(old + "[].", alias[0] + "[].")
            read.add(path)

        class Recording(dict):
            def get(self, key, default=None):
                note(key)
                return dict.get(self, key, default)

            def __getitem__(self, key):
                note(key)
                return dict.__getitem__(self, key)

            def __contains__(self, key):
                note(key)
                return dict.__contains__(self, key)

        if isinstance(node, dict):
            # gates is keyed by the file's own gate ids, which are not fields
            return Recording((k, self._wrap(v, "%s%s." % (where, k))) for k, v in node.items())
        if isinstance(node, list):
            return [self._wrap(v, where[:-1] + "[].") for v in node]
        return node

    def why(self, goal):
        with open(self.path, "w") as fh:
            json.dump(goal, fh)
        return self.mod.validate(self.path)


def parent_of(goal, path):
    """The object holding the last part of `path`, made on the way if missing; None when it can't be."""
    node = goal
    for part in path.split(".")[:-1]:
        if part.endswith("[]"):
            items = node.setdefault(part[:-2], [{}])
            if not isinstance(items, list) or not items or not isinstance(items[0], dict):
                return None
            node = items[0]
        else:
            node = node.setdefault(part, {})
            if not isinstance(node, dict):
                return None
    return node


def leaf(path):
    return path.split(".")[-1]


def with_value(goal, path, value):
    goal = copy.deepcopy(goal)
    parent_of(goal, path)[leaf(path)] = value
    return goal


def without(goal, path):
    goal = copy.deepcopy(goal)
    parent_of(goal, path).pop(leaf(path), None)
    return goal


def sample_value(path):
    parent = parent_of(copy.deepcopy(SAMPLE), path)
    return None if parent is None else parent.get(leaf(path))


def documented(name):
    """{field: (needed, types)} from the table in one document; `needed` is "yes", "no" or a tuple of names."""
    with open(os.path.join(ROOT, name), encoding="utf-8") as fh:
        text = fh.read()
    found = re.findall(r"<!-- goal-fields:start -->\n(.*?)<!-- goal-fields:end -->", text, re.S)
    if len(found) != 1:
        raise AssertionError("%s: want one goal-fields table, found %d" % (name, len(found)))
    rows = {}
    for line in found[0].splitlines():
        m = re.match(r"\| `([^`]+)` \| ([^|]+?) \| ([^|]+?) \|", line)
        if not m:
            continue
        field, needed, kinds = m.groups()
        if field in rows:
            raise AssertionError("%s: `%s` has two rows" % (name, field))
        if needed.startswith("one of "):
            needed = tuple(re.findall(r"`([^`]+)`", needed))
        elif needed not in ("yes", "no"):
            raise AssertionError("%s: `%s`: Needed is %r" % (name, field, needed))
        kinds = tuple(k.strip() for k in kinds.split(" or "))
        if kinds != ("any",) and not set(kinds) <= {"string", "number", "list", "object"}:
            raise AssertionError("%s: `%s`: unknown type %r" % (name, field, kinds))
        rows[field] = (needed, kinds)
    return rows


class Fields(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.checker = Checker()
        cls.addClassCleanup(cls.checker.tmp.cleanup)

    def base_for(self, field, group):
        """A valid file in which `field` is the only member of its either-or group."""
        value = sample_value(field)
        if value is None:
            value = next((v for v in (sample_value(g) for g in group) if v is not None), None)
        goal = SAMPLE
        for member in group:
            goal = without(goal, member)
        return with_value(goal, field, value), value

    def refused_as_checked(self, goal, field):
        """True when the checker refuses the file with `field` left out, or with it holding any other value."""
        if self.checker.why(without(goal, field)):
            return True
        return any(self.checker.why(with_value(goal, field, v))
                   for values in BY_TYPE.values() for v in values)

    def checked_fields(self):
        """Every key the checker read, over SAMPLE and broken copies of it, that it can refuse a file over."""
        self.checker.read.clear()
        self.assertIsNone(self.checker.why(SAMPLE), "check refuses the sample: a new or changed rule. Document "
                          "the field in %s, then give SAMPLE a valid value" % " and ".join(DOCS))
        probed, found = set(), set(self.checker.mod.AT_KEYS)
        while True:
            todo = (self.checker.read | found) - probed
            if not todo:
                return found
            for field in sorted(todo):
                probed.add(field)
                if parent_of(copy.deepcopy(SAMPLE), field) is None:
                    continue
                if any(self.refused_as_checked(base, field) for base in self.bases(field)):
                    found.add(field)

    def bases(self, field):
        """SAMPLE, then SAMPLE less one neighbour of `field`, where `check` still accepts it: of an either-or
        pair, one is only checked once the other is gone."""
        yield SAMPLE
        parent = parent_of(copy.deepcopy(SAMPLE), field)
        head = field[:len(field) - len(leaf(field))]
        for key in parent:
            if key != leaf(field):
                base = without(SAMPLE, head + key)
                if not self.checker.why(base):
                    yield base

    def test_every_field_check_refuses_over_is_documented(self):
        checked = self.checked_fields()
        for name in DOCS:
            missing = sorted(checked - set(documented(name)))
            self.assertEqual(missing, [], "%s: the goal-fields table lacks a field `fleet-goal check` refuses "
                             "a file over: %s" % (name, ", ".join(missing)))

    def test_every_documented_field_is_what_check_does(self):
        for name in DOCS:
            rows = documented(name)
            self.assertTrue(rows, "%s: the goal-fields table is empty" % name)
            for field, (needed, kinds) in rows.items():
                with self.subTest(doc=name, field=field):
                    self.field_matches(name, field, needed, kinds)

    def field_matches(self, name, field, needed, kinds):
        why = self.checker.why
        say = "%s: `%s`: " % (name, field)
        if isinstance(needed, tuple):
            self.assertIn(field, needed, say + "its one-of list does not name it")
            base, value = self.base_for(field, needed)
        else:
            value = sample_value(field)
            base = SAMPLE
        self.assertIsNotNone(value, say + "documented, but SAMPLE has no value: does `check` know this field?")
        self.assertIsNone(why(base), say + "check refuses a file that holds it")
        dropped = why(without(base, field))
        if needed == "no":
            self.assertIsNone(dropped, say + "documented as not needed, but leaving it out is refused: %s" % dropped)
        else:
            self.assertIsNotNone(dropped, say + "documented as needed, but `check` accepts a file without it")
        if kinds == ("any",):
            self.assertNotEqual(needed, "no", say + "an optional field of any type is not checked at all")
            return
        for kind, values in BY_TYPE.items():
            if kind not in kinds:
                for bad in values:
                    self.assertIsNotNone(why(with_value(base, field, bad)),
                                         say + "documented as %s, but `check` accepts %s"
                                         % (" or ".join(kinds), json.dumps(bad)))
                continue
            good = [v for v in [value] + OTHER_SHAPES.get(field, [])
                    if isinstance(v, {"string": str, "number": (int, float), "list": list,
                                      "object": dict}[kind])]
            self.assertTrue(good and any(why(with_value(base, field, v)) is None for v in good),
                            say + "documented as %s, but `check` accepts no such value" % kind)

    def test_time_stamps_are_checked_at_any_depth(self):
        for key in self.checker.mod.AT_KEYS:
            self.assertIsNotNone(self.checker.why(with_value(SAMPLE, "decisions[].%s" % key, "yesterday")), key)

    def test_both_documents_have_the_same_table(self):
        self.assertEqual(documented(DOCS[0]), documented(DOCS[1]))


class Malformed(unittest.TestCase):
    """Wrong types anywhere get a FAIL line with the place, never a traceback."""
    BAD = [["a"], [["a"]], [{}], [], {"a": 1}, {}, 7, 0, None, True, "x", "\ud800", ["\ud800"]]
    LIST_GATES = dict(SAMPLE, gates=[{"id": "G1"}])

    def check(self, goal):
        with tempfile.TemporaryDirectory(prefix="goal-bad-") as tmp:
            path = os.path.join(tmp, "g.goal.json")
            with open(path, "w", encoding="utf-8") as fh:
                json.dump(goal, fh)
            return subprocess.run(["bash", FLEET_GOAL, "check", path], capture_output=True, text=True,
                                  encoding="utf-8", timeout=120)

    def refused(self, goal, place):
        r = self.check(goal)
        self.assertEqual((r.returncode, r.stderr), (1, ""), r.stderr[-300:])
        self.assertTrue(r.stdout.startswith("FAIL "), r.stdout)
        self.assertIn(": %s" % place, r.stdout)

    def test_a_gate_id_that_is_a_list_or_object(self):
        for bad in (["a"], [["a"]], {"a": 1}):
            with self.subTest(bad=bad):
                self.refused(dict(SAMPLE, gates=[{"id": "G1"}, {"id": bad}]), "gates[1].id: ")

    def test_text_that_cannot_be_printed(self):
        call = dict(SAMPLE["openCalls"][0], blocks=["\ud800"])
        self.refused(dict(SAMPLE, openCalls=[call]), "openCalls[0].blocks: \\ud800 is not")
        self.refused(dict(SAMPLE, desktop={"apps": ["a"], "\ud800": 1}), "desktop: unknown key \\ud800")

    def test_files_that_passed_still_pass(self):
        quiet = dict(SAMPLE["openCalls"][0])
        del quiet["blocks"]
        for goal in (self.LIST_GATES,
                     dict(SAMPLE, gates=[{"id": []}, {"id": {}}, {"id": 7}, {}, 1]),
                     dict(SAMPLE, gates=[{"id": ["a"]}], openCalls=[quiet])):
            with self.subTest(gates=goal["gates"]):
                r = self.check(goal)
                self.assertEqual((r.returncode, r.stdout.split("\n")[0], r.stderr), (0, "OK", ""))

    def test_no_wrong_type_raises(self):
        checker = Checker()
        self.addCleanup(checker.tmp.cleanup)

        def paths(node, at=()):
            items = node.items() if isinstance(node, dict) else enumerate(node) if isinstance(node, list) else ()
            for key, value in items:
                yield at + (key,)
                yield from paths(value, at + (key,))

        for base in (SAMPLE, self.LIST_GATES, dict(SAMPLE, goal="g")):
            for path in paths(base):
                for bad in self.BAD:
                    goal = copy.deepcopy(base)
                    node = goal
                    for key in path[:-1]:
                        node = node[key]
                    node[path[-1]] = bad
                    with self.subTest(path=path, bad=bad):
                        # cmd_check, not only validate: it goes on to read the calls after OK
                        with open(checker.path, "w", encoding="utf-8") as fh:
                            json.dump(goal, fh)
                        out = io.StringIO()
                        with contextlib.redirect_stdout(out):
                            try:
                                checker.mod.cmd_check([checker.path])
                            except SystemExit as e:
                                self.assertEqual(e.code, 1)
                        out.getvalue().encode("utf-8")


class Example(unittest.TestCase):
    def run_goal(self, *args):
        env = dict(os.environ)
        env.pop("FLEET_NAME", None)
        return subprocess.run(["bash", FLEET_GOAL] + list(args), capture_output=True, text=True, env=env,
                              timeout=120)

    def test_example_passes_check(self):
        r = self.run_goal("check", EXAMPLE)
        self.assertEqual((r.returncode, r.stdout), (0, "OK\n"), r.stderr)

    def test_example_gives_a_condition(self):
        # a short path of its own: the condition names the file several times and has a length limit
        with tempfile.TemporaryDirectory(prefix="goal-example-") as tmp:
            path = os.path.join(tmp, "g.goal.json")
            shutil.copy(EXAMPLE, path)
            r = self.run_goal("condition", path)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertTrue(r.stdout.startswith("/goal "), r.stdout[:80])
        with open(EXAMPLE, encoding="utf-8") as fh:
            gates = json.load(fh)["gates"]
        for gate in gates:
            self.assertIn("GATE %s PASS" % gate, r.stdout)

    def test_both_documents_link_the_example(self):
        for name in DOCS:
            with open(os.path.join(ROOT, name), encoding="utf-8") as fh:
                self.assertIn("](docs/goal.example.json)", fh.read(), name)


if __name__ == "__main__":
    sys.exit(unittest.main())

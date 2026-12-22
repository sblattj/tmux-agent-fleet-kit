"""assert_shape(actual, example): actual has every key the contract example has, with the same JSON type, all the way
down (docs/ui/api-v1.md, refs #124). Lists are checked item by item against the example item with the same "type" or "kind", else the first. null in the
example accepts anything; a value that may be null in actual is accepted when the example has it non-null only if it
is listed in nullable (dotted paths, "[]" for list items: "lanes[].lastAt")."""

_T = {bool: "boolean", int: "number", float: "number", str: "string", list: "array", dict: "object", type(None): "null"}


def _kind(v):
    return _T.get(type(v), type(v).__name__)


OPAQUE = ("input",)  # tool.input mirrors the tool's own arguments


def _pick(item, examples):
    """The example item to compare against: the one with the same "type" (chat cards) or "kind" (messages), else the
    first."""
    for key in ("type", "kind"):
        if isinstance(item, dict) and key in item:
            for e in examples:
                if isinstance(e, dict) and e.get(key) == item[key]:
                    return e
    return examples[0]


def shape_errors(actual, example, nullable=(), path=""):
    errs = []
    if example is None:
        return errs
    if actual is None:
        if path in nullable:
            return errs
        return ["%s: null, want %s" % (path or "<root>", _kind(example))]
    if _kind(actual) != _kind(example):
        return ["%s: %s, want %s" % (path or "<root>", _kind(actual), _kind(example))]
    if isinstance(example, dict):
        for k, v in example.items():
            p = "%s.%s" % (path, k) if path else k
            if k not in actual:
                errs.append("%s: missing" % p)
            elif k in OPAQUE:  # free-form objects: only their type is part of the contract
                if actual[k] is not None and _kind(actual[k]) != _kind(v):
                    errs.append("%s: %s, want %s" % (p, _kind(actual[k]), _kind(v)))
            else:
                errs.extend(shape_errors(actual[k], v, nullable, p))
    elif isinstance(example, list) and example:
        for item in actual:
            errs.extend(shape_errors(item, _pick(item, example), nullable, path + "[]"))
    return errs


def assert_shape(test, actual, example, nullable=()):
    errs = shape_errors(actual, example, nullable)
    test.assertEqual(errs, [], "shape differs from the contract example:\n  " + "\n  ".join(errs))


# Fields the contract allows to be null (docs/ui/api-v1.md), per example file. Pass as nullable=NULLABLE["lanes"].
NULLABLE = {
    "outbox": ("at", "ageSec", "error", "drafts", "drafts[].number", "drafts[].rec"),
    "outbox-text": ("cardWhy", "withheld"),
    "burn": ("at", "ageSec", "error", "h1", "h24", "d3", "d7"),
    "decisions-recent": ("at", "ageSec", "error", "decisions", "decisions[].pick", "decisions[].summary",
                         "decisions[].options[].downside"),
    "relay-messages": ("at", "ageSec", "error", "messages", "messages[].from_lane", "messages[].to_lane"),
    "desks": ("at", "ageSec", "error", "desks", "desks[].activity", "desks[].healthy", "desks[].reason", "desks[].nextAction",
              "desks[].live", "desks[].unreadAge", "desks[].cli", "desks[].model", "desks[].done", "desks[].openCalls"),
    "health": ("kit",),
    "decide-chat": ("sessionId", "source", "cursor", "older", "working", "cards[].align[]", "cards[].answer",
                    "cards[].answeredAt", "cards[].version"),
    "lanes": ("lanes[].pane", "lanes[].sessionId", "lanes[].laneId", "lanes[].lastAt", "lanes[].dir"),
    "transcript": ("sessionId", "source", "cursor", "messages[].tool.result", "messages[].text", "patches[].result"),
    "screen": (),
    "calls": ("calls[].options[].downside", "calls[].options[].impact", "calls[].from", "calls[].refreshedAt", "calls[].dueAt", "calls[].subject",
              "calls[].sourceTag", "calls[].policy", "calls[].summary",
              "calls[].callLabel", "calls[].callLabel.line"),
    "auth": ("banner", "signin"),
    "auto": ("desks[].since", "desks[].until", "desks[].by", "desks[].why"),
}

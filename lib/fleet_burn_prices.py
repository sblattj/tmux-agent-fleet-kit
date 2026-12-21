"""fleet burn's offline price table (issue #915): list prices in US dollars per million tokens, for the opt-in dollar
estimate (roles.toml [burn] dollars = true). Read from this file only: never fetched at run time, no dependency.

Each model: (in, cache write 5m, cache read, out). A 1-hour cache write is 2x the input price, per the provider's
pricing page. A model in LONG has a second, higher price step for a long prompt. A model not listed here has no price, and fleet burn prints unknown for it, never 0. Update the table
and AS_OF together when list prices change.
"""
import re

AS_OF = "2026-12-21"
SOURCE = ("Anthropic list prices (platform.claude.com/docs/en/about-claude/pricing: 5m cache write 1.25x input, "
          "1h cache write 2x input, cache read per model)")

ONE_HOUR_WRITE = 2.0  # x the input price

# model: (in, cacheWrite5m, cacheRead, out), dollars per million tokens
PRICES = {
    "claude-fable-5-2": (8.0, 10.0, 0.2, 40.0),
    "claude-fable-5-2-fast": (16.0, 20.0, 0.4, 80.0),
    "claude-fable-5-1": (10.0, 12.5, 0.25, 50.0),
    "claude-fable-5": (10.0, 12.5, 1.0, 50.0),
    "claude-opus-5-6": (4.0, 5.0, 0.2, 20.0),
    "claude-opus-5-6-fast": (8.0, 10.0, 0.4, 40.0),
    "claude-opus-5-5": (4.0, 5.0, 0.2, 20.0),
    "claude-opus-5-5-fast": (8.0, 10.0, 0.4, 40.0),
    "claude-opus-5": (5.0, 6.25, 0.5, 25.0),
    "claude-sonnet-5-6": (2.0, 2.5, 0.1, 10.0),
    "claude-sonnet-5-5": (2.0, 2.5, 0.1, 10.0),
    "claude-sonnet-5": (2.0, 2.5, 0.2, 10.0),
    "claude-haiku-5-5": (0.1, 0.125, 0.01, 0.5),
    "claude-opus-4-8": (5.0, 6.25, 0.5, 25.0),
    "claude-opus-4-7": (5.0, 6.25, 0.5, 25.0),
    "claude-opus-4-6": (5.0, 6.25, 0.5, 25.0),
    "claude-opus-4-5": (5.0, 6.25, 0.5, 25.0),
    "claude-sonnet-4-6": (3.0, 3.75, 0.3, 15.0),
    "claude-sonnet-4-5": (3.0, 3.75, 0.3, 15.0),
    "claude-haiku-4-5": (1.0, 1.25, 0.1, 5.0),
}

# model: (the longest prompt on the price above, the prices for a longer one), issue #1042. The prompt is every input
# token of one request: uncached, cache writes and cache reads. Over the line, the whole request pays these, output too.
LONG = {
    "claude-haiku-5-5": (100_000, (0.5, 0.625, 0.05, 2.5)),
}

_SUFFIX = re.compile(r"(@.*|-\d{8}|\[[^\]]*\])$")


def _base(model):
    """MODEL as PRICES names it, or None (unknown). A dated id (claude-opus-4-5-20251101), a provider tag (@default) or
    a context tag ([1m]) reads as its base model."""
    if not isinstance(model, str):
        return None
    m = model.strip().lower()
    for _ in range(3):
        if m in PRICES:
            break
        m2 = _SUFFIX.sub("", m)
        if m2 == m:
            break
        m = m2
    return m if m in PRICES else None


def price(model, prompt=0):
    """The (in, cacheWrite5m, cacheWrite1h, cacheRead, out) dollars per token for one request to MODEL with PROMPT
    input tokens, or None (unknown)."""
    m = _base(model)
    if m is None:
        return None
    p = PRICES[m]
    if m in LONG and prompt > LONG[m][0]:
        p = LONG[m][1]
    i, w5, r, o = (x / 1e6 for x in p)
    return (i, w5, i * ONE_HOUR_WRITE, r, o)


def cost(model, v, w1h=0, parts=None):
    """Dollars at list price for one call: v is [in, cacheWrite, cacheRead, out]; w1h the part of the cache write at a
    1-hour time to live (the rest, 5m writes and any write with no split, is priced at the 5m rate). parts, when v sums
    several requests, is each one's (v, w1h): a model with a long-prompt step is priced request by request. None when
    the model has no price."""
    if parts and _base(model) in LONG:
        return sum(cost(model, pv, pw) for pv, pw in parts)
    p = price(model, sum(v[:3]))
    if p is None:
        return None
    pi, p5, p1h, pr, po = p
    w1h = min(max(w1h, 0), v[1])
    rest = max(v[1] - w1h, 0)
    return v[0] * pi + rest * p5 + w1h * p1h + v[2] * pr + v[3] * po

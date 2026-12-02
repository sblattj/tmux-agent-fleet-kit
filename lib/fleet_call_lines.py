"""fleet_call_lines: is a line heard on a call a real decision? One predicate for WATCH's whosaid source and LEARN.

A meeting tool finds decision lines by a cue ("let's", "we'll", "we should"), so bare agreement ("So let's do
this.", "Yeah, let's do that.") reads as a decision too. A call line counts here only when, after the cue words,
filler, pronouns and generic verbs are stripped, it still names a subject and a choice: at least MIN_CONTENT
content words, an id-shaped token (PROJ-12, v1.4, #31, a file name) counting as one.

Personal, health or family talk is kept out entirely (a broad, generic word list: it errs on the side of
leaving a line out). verdict() returns a fixed label, never the line or the word that matched, so callers can
log the label and the ref without putting call text in a log line.
"""
import re

MIN_CONTENT = 2

# Cue phrases, filler, deictics, pronouns, function words and generic verbs: none of these names a subject.
_STOP = set("""
let lets let's us we we'll we're we've we'd i i'm i'll i'd i've you you're you'll they they're he she it it's its
me my our ours your yours their them him her his this that that's these those there there's here here's what
what's which who whom whose when where why how one ones thing things stuff something everything anything nothing
everyone everybody anyone someone guys folks all both each every some any none other others another such same
so yeah yes yep yup ok okay alright right sure well um uh oh ah hmm like just then now later today tonight
tomorrow yesterday soon really actually maybe probably definitely totally basically literally honestly anyway
also too again back ahead real quick quickly first next last week weeks month day days morning afternoon
evening time bit lot kind sort way much many more most less very pretty quite still even only already yet
cool great good fine sounds sound perfect awesome nice thanks thank sorry please agreed agree deal done
the a an and or but nor of to for on in at with without about from by as if than up down out off over under
into onto through after before around between not no don't doesn't didn't won't can't isn't aren't
is are was were be been being am do does did doing done have has had having will would could can should
shall may might must gonna wanna gotta going go goes went get gets got make makes made take takes took try
tries see look looks check talk talking think thinking know say said tell keep put give come comes figure
wrap start continue proceed move moving decide decided decision plan agree circle sync discuss chat meet
follow touch base loop offline call handle work working worry worried mind need needs want wants use until
mean means meant find found though although properly proper additional details detail hope hoping wanted wanting
piece part parts minute minutes hour hours one two three four five six seven eight nine ten
run running ran attack tackle trouble open share sharing screen hear audio mic mute muted camera visible
business enhancement probably sometime whatever whichever stuff basically okay
""".split())

_TOKEN = re.compile(r"[A-Za-z0-9][A-Za-z0-9'._/#-]*")
# "option B", "plan 2": a named choice counts as content on its own (two words: the subject and the pick).
_OPTION = re.compile(r"\b(?:option|plan|choice|approach|alternative|variant)\s+(?:[A-Za-z]|\d+)\b", re.I)
# An id-shaped token names its subject on its own: PROJ-12, #31, v1.4, retry.py, 8080, api/v2.
_IDLIKE = re.compile(r"^(#?\d[\w.-]*|[A-Za-z]+-\d+|v\d[\w.]*|[\w-]+\.[A-Za-z]{1,5}|[\w.-]+/[\w./-]+)$")

# Personal, health and family talk: kept out of the ledger and out of WATCH events. Deliberately generic and broad.
_PERSONAL = re.compile(
    r"\b(doctors?|hospitals?|clinic|surgery|surgeon|sick|illness|ill|fever|flu|covid|cancer|diagnos\w*|"
    r"medication|meds|prescriptions?|therap(?:y|ist)|pregnan\w*|bab(?:y|ies)|funeral|passed away|died|"
    r"injur(?:y|ies|ed)|dentist|pediatrician|daycare|migraines?|headaches?|divorce|"
    r"pain(?! points?)|health(?! ?checks?| endpoints?| probes?| status)|"
    r"my (?:wife|husband|partner|son|daughter|kids?|children|child|mom|dad|mother|father|parents?|sister|"
    r"brother|family|girlfriend|boyfriend|grandma|grandpa|grandmother|grandfather))\b", re.I)


def content_words(text):
    """The tokens of `text` that name something: not a cue, filler, pronoun, function word or generic verb."""
    out = [x for m in _OPTION.finditer(text or "") for x in m.group(0).split()]
    for w in _TOKEN.findall(_OPTION.sub(" ", text or "")):
        w = w.rstrip(".'")
        low = w.lower()
        if _IDLIKE.match(w) and any(c.isdigit() for c in w) or _IDLIKE.match(w) and ("." in w or "/" in w):
            out.append(w)
        elif len(low) >= 3 and low.isascii() and low not in _STOP and low.replace("'", "").isalpha():
            out.append(w)
    return out


def personal(text):
    return bool(_PERSONAL.search(text or ""))


def verdict(text):
    """None when a call line is a real decision; else a fixed label: "personal" or "filler". Never the text."""
    if personal(text):
        return "personal"
    if len(content_words(text)) < MIN_CONTENT:
        return "filler"
    return None


def is_decision(text):
    return verdict(text) is None

"""Which browser tab OUTBOX stages a Teams draft into and presses Send in (issue #711).

When the human and an agent both have a chat open, whosaid's stager used to fill the first Teams page it found, which
can be the human's, where they may be typing. So:

- a tab is "the agent's" when cdp-toolkit wrote an origin record for it (origin-chrome-<targetId>.json in
  CDP_ARTIFACT_DIR): only the toolkit's own new_page writes one, never a tab the human opened;
- `fleet outbox stage ID --tab TARGET` stages into that tab only, and refuses a tab with no origin record;
- when the browser shows only tabs no agent opened, a stage opens the kit's own agent tab on that Teams site (cdp-toolkit
  new_page through the kit, so the toolkit writes the origin record) and stages there: an OUTBOX with no browser tool of
  its own (the Codex sandbox) can't follow "open your own tab", and the human's tab stays untouched. Opening a tab
  sends nothing; the send still needs the human's own `send N` and the read-back. Refused as before when it can't open;
- with no --tab, the kit lists the browser's tabs (FLEET_CDP_URL): exactly one agent Teams tab is used, any other
  mix of Teams tabs is refused with their ids, and no Teams tab in that browser (the Teams desktop app, or no browser)
  leaves the stager to pick its own page, as before;
- the tab is recorded as stagedTab, and send N presses only there, after a read-back: whosaid's `drafts send
  --dry-run --tab TARGET` reads that compose box and compares it with the approved text (whosaid compares the rendered
  text, links, mentions and chips, not a sha; the kit checks the hash and the tab it echoes). A read-back that fails
  refuses before the approval is spent.

Issue #843: a stage-file stage now tries the Teams desktop app first (fleet_outbox_surface); this module's pick is
the fallback, and the whole rule under teams.stageTarget agent-tab or a whosaid older than 1.73.0.

Nothing here sends, types or opens anything: it reads origin records and the browser's tab list, and builds argv.
"""
import json
import os
import re
import sys

TAB_RE = re.compile(r"[A-Za-z0-9._-]{1,128}")
TEAMS_URL = re.compile(r"^https://(?:[a-z0-9-]+\.)*(?:teams\.microsoft\.com|teams\.cloud\.microsoft|teams\.live\.com)(?:[/:?#]|$)")


def _ob():
    return sys.modules.get("fleet_outbox") or __import__("fleet_outbox")


def _browse():
    import fleet_browse
    return fleet_browse


def valid(tab):
    if not (isinstance(tab, str) and TAB_RE.fullmatch(tab)):
        raise _ob().Fail("--tab takes a browser target id (letters, digits, '.', '_' and '-'); got %r" % (tab,))
    return tab


def is_agent(tab):
    """True when cdp-toolkit recorded that an agent opened this tab. A released tab keeps its record (kept true)."""
    try:
        rec = _browse().read_record("origin", "chrome", tab)
    except Exception:
        return False
    return isinstance(rec, dict) and rec.get("targetId") == tab


def teams_tabs():
    """[(targetId, agent)] for every Teams page the kit's browser lists, or None when its port does not answer."""
    try:
        by_id = _browse().targets()
    except Exception:
        return None
    if by_id is None:
        return None
    return [(i, is_agent(i)) for i, t in sorted(by_id.items())
            if t.get("type") == "page" and TEAMS_URL.match(t.get("url") or "")]


def teams_home(mid):
    """https://host/ of a Teams page the browser lists: where the kit's own tab opens (never the human's chat deep link)."""
    by_id = _browse().targets() or {}
    for _i, t in sorted(by_id.items()):
        if t.get("type") == "page" and TEAMS_URL.match(t.get("url") or ""):
            m = re.match(r"^(https://[^/?#]+)", t["url"])
            if m:
                return m.group(1) + "/"
    raise _ob().Fail("%s: no Teams page to open the kit's own tab next to" % mid)


def open_own(mid):
    """Open a tab for the kit through cdp-toolkit and return its target id, which must carry an origin record. Fail with
    the reason when it can't."""
    try:
        r = _browse().cdp_json(None, "new_page", url=teams_home(mid), label="outbox-" + str(mid)[:40], focus=False, timeout=60)
        tab = r.get("targetId") if isinstance(r, dict) else None
        if not (isinstance(tab, str) and TAB_RE.fullmatch(tab)):
            raise RuntimeError("new_page returned no target id")
    except RuntimeError as e:
        raise _ob().Fail("%s" % e)
    if not is_agent(tab):
        raise _ob().Fail("the new tab %s has no cdp-toolkit origin record" % tab)
    return tab


def need_agent(mid, tab, why="stage into"):
    valid(tab)
    if not is_agent(tab):
        raise _ob().Fail("%s: tab %s has no cdp-toolkit origin record, so it may be the human's; OUTBOX will only %s "
                         "a tab an agent opened. Open the chat in your own tab (cdp-toolkit new_page) and pass its id"
                         % (mid, tab, why))
    return tab


def choose(mid, explicit=None, recorded=None, why="stage into", auto=True, open_tab=False):
    """The tab to act in: --tab, else the recorded one, else the only agent Teams tab in the browser. None: the browser
    shows no Teams tab (or does not answer), so the stager keeps picking its own page, the Teams app's included."""
    tab = explicit or recorded
    if tab:
        return need_agent(mid, tab, why)
    pages = teams_tabs() if auto else None
    if not pages:
        return None
    agents = [i for i, agent in pages if agent]
    if len(agents) == 1:
        return agents[0]
    others = [i for i, agent in pages if not agent]
    opened = ""
    if open_tab and not agents:
        try:
            return open_own(mid)
        except _ob().Fail as e:
            opened = " (the kit could not open its own tab: %s)" % e
    raise _ob().Fail("%s: %s; nothing was run. Pass --tab with the agent's own tab%s" % (
        mid, "%d Teams tabs were opened by an agent (%s)" % (len(agents), ", ".join(agents)) if agents
        else "the only Teams tab open (%s) was not opened by an agent, so it may be the human's" % ", ".join(others),
        (" (open the chat with cdp-toolkit new_page first)" if not agents else "") + opened))


def whosaid_drafts(argv, verbs=("stage", "stage-file", "send")):
    """The command is whosaid's `drafts stage|stage-file|send`, whatever adapter.format says (the whosaid-ledger example
    is format fleet and stages with `drafts stage-file`)."""
    argv = argv or []
    return any(argv[i] == "drafts" and argv[i + 1] in verbs for i in range(len(argv) - 1))


def with_tab(argv, tab, fmt, what):
    """argv with the tab: {tab} filled in, else --tab TARGET appended for a whosaid command. Any other command with no
    {tab} can't be pointed at a tab, so a tab there is refused rather than dropped."""
    if any("{tab}" in w for w in argv):
        if not tab:
            raise _ob().Fail("%s takes {tab}, but no tab was given; pass --tab" % what)
        return [w.replace("{tab}", tab) for w in argv]
    if not tab:
        return list(argv)
    if not (fmt == "whosaid" or whosaid_drafts(argv)):
        raise _ob().Fail("%s has no {tab}, so it can't be pointed at tab %s; nothing was run" % (what, tab))
    return list(argv) + ["--tab", tab]


def with_replace(argv):
    return list(argv) if "--replace" in argv else list(argv) + ["--replace"]


def send_env():
    """What whosaid is told for a send: name the tab step in the receipt, and front its tab only under the one
    foreground lock of `fleet browse fg` (fleet_browse.Lock's directory protocol), so two jobs never fight for it."""
    told = {"WHOSAID_SEND_REPORT_TAB": "1"}
    try:
        lock = os.path.join(_browse().BDIR, "fg.lock")
        os.makedirs(os.path.dirname(lock), exist_ok=True)
    except (OSError, ValueError):  # ValueError: a bad FLEET_BROWSE_* number. The approval is spent by now: whosaid then takes its own lock
        return told
    return dict(told, WHOSAID_FRONT_LOCK=lock)


def is_whosaid_send(command):
    return whosaid_drafts(command, ("send",))


def readback_argv(command, tab):
    """whosaid's `drafts send ... --dry-run --tab TARGET`: every compose-box check, no input, nothing written. None for
    a sender that can't read the box back."""
    if not is_whosaid_send(command):
        return None
    argv = with_tab(command, tab, "whosaid", "send.command")
    return argv if "--dry-run" in argv else argv + ["--dry-run"]


def check_readback(mid, out, sha, tab):
    """The read-back's last JSON line must say the dry run passed, for this text, in this tab. A reason, or None."""
    try:
        r = json.loads((out.strip().splitlines() or [""])[-1])
    except ValueError:
        return "the read-back printed no JSON"
    if not isinstance(r, dict):
        return "the read-back printed no JSON object"
    if r.get("ok") is not True or r.get("result") != "dry-run":
        return "the read-back did not pass (%s)" % (r.get("error") or r.get("result") or "no result")
    if r.get("hash") != sha:
        return "the read-back names text %s, not %s" % (str(r.get("hash"))[:12], (sha or "-")[:12])
    if r.get("target") != tab:
        return "the read-back read tab %s, not %s" % (r.get("target"), tab)
    return None

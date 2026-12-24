"""Made-up calls for the decisions page (#1078): 60 open and 10 snoozed, in a scratch state folder only.

    import side_list_calls; side_list_calls.fill(state)      # adds them to a copy of test/fixtures/ui/state
    rows = side_list_calls.rows(now)                          # the rows alone

Every kind the page must show is in here by a fixed id (see KINDS), the rest are plain calls spread over the topics.
Times are relative to `now`, so nothing goes out of date by itself while a test runs."""
import datetime as dt
import json
import os

TOPICS = ("garden-shop", "recipe-book", "bike-routes", "weather-board", "photo-wall", "fleet-tools")
KINDS = {  # one id per case the page or the hub treats in its own way
    "urgent": "Q201", "auth": "Q202", "dueSoon": "Q203", "stale": "Q204", "posts": "Q205", "send": "Q206",
    "differ": "Q207", "unchecked": "Q208", "four": "Q260", "noRec": "Q209", "noOptions": "Q210", "long": "Q211", "joinedA": "Q212",
    "joinedB": "Q213", "waits": "Q214", "subject": "Q215", "nearlyDue": "Q216", "returned": "Q230"}
OPEN, SNOOZED = 60, 10
PLAIN = ("Show the price before the address?", "Which size for the plant photos?", "Round prices to whole numbers?",
         "Keep the old menu for a month?", "Sort the list by name or by date?", "Add a dark background?",
         "Run the slow test nightly only?", "Rename the second tab?", "Keep ten or thirty days of history?")


DOWN = ("a few old links stop working for a day", "the next change here takes longer", "someone has to look at it again in a month")


def iso(t):
    return t.strftime("%Y-%m-%dT%H:%M:%SZ")


def opts(*texts, rec=0, **more):
    """Options a, b, c...; `rec` is the index of the recommended one (None for none)."""
    return [dict({"letter": "abcdefgh"[i], "text": t, "impact": "Then: %s." % t.lower(),
                  "downside": DOWN[i % len(DOWN)]},
                 **({"rec": True} if i == rec else {}), **more) for i, t in enumerate(texts)]


def rows(now=None, near=60):
    """`near`: seconds until nearlyDue is within 30 minutes of its due time, so it turns urgent by the clock alone."""
    now = now or dt.datetime.now(dt.timezone.utc).replace(microsecond=0)
    ago = lambda **k: iso(now - dt.timedelta(**k))  # noqa: E731

    def call(n, question, options, **over):
        return dict({"id": "Q%d" % n, "from": "demo-docs", "origin": "lane", "at": ago(minutes=n - 180), "status": "open",
                     "question": question, "summary": question.split("\n")[0][:90], "options": options, "topic": TOPICS[n % len(TOPICS)],
                     "ttl": "7d", "answer": None, "answeredAt": None}, **over)

    special = [
        call(201, "The import stopped at recipe 812. Skip it or stop?", opts("Skip it and list it", "Stop the import"),
             urgent=True, topic="recipe-book"),
        call(202, "The sign-in for the photo store ran out. Use the saved code?", opts("Use the saved code", "Wait"),
             **{"from": "AUTH", "topic": "photo-wall"}),
        call(203, "Which test result do we keep?", opts("The second one", "Run it a third time"), at=ago(minutes=40), ttl="1h"),
        call(204, "Count returned plants as stock again?", opts("After a check", "Never"), at=ago(hours=5), ttl="2h"),
        call(205, "The note for the plant list is written. What now?", opts("Post it on the list", "Hold it")),
        call(206, "Send the draft to Robin?", opts("Send it", "Hold it"), sendApproval=True, outboxDraftId="draft-demo"),
        call(207, "Which colour for the detour line?", opts("Orange", "Blue", "Keep it grey"),
             topic="bike-routes", policy={"row": "demo-row", "action": "comment", "letter": "a", "askerRec": "b",
                                          "rule": "the map colours", "note": "Orange reads best on the dark map."}),
        call(208, "Drop the unused table?", opts("Drop it", "Keep it"),
             claims=[{"id": "c1", "text": "nothing reads the table"}], verified=[{"claim": "c1", "result": "unchecked"}]),
        call(209, "Name for the new stock page?", opts("Shelf", "Store room", rec=None)),
        call(210, "What should the empty page say?", []),
        call(211, "How do we split the map tiles?\n\n" + "\n\n".join(
            "Part %d. The tiles for area %d load slowly on a phone.\n- %s\n- the cache is cold at first" % (
                i, i, "a long line about this area " * 6) for i in range(1, 25)), opts("By area", "By zoom level")),
        call(212, "Use the new icon set in the shop?", opts("Yes", "No"), joinedWith=["Q213"], topic="garden-shop"),
        call(213, "Use the new icon set in the book?", opts("Yes", "No"), joinedWith=["Q212"], topic="garden-shop"),
        call(214, "Split the weather feed in two?", opts("Split it", "Leave it"), **{"from": "demo-api"}),
        call(215, "Is the widget change good?", opts("Looks fine", "Needs another look"),
             subject={"ref": "acme/widget#12", "headSha": "abc1234def", "state": "open"}),
        call(216, "Keep a basket for two hours?", opts("Keep it", "Empty it"), at=iso(now - dt.timedelta(minutes=30) +
             dt.timedelta(seconds=near)), ttl="1h"),
        call(260, "The garden shop counts a returned plant as stock the moment the parcel is scanned. About one in nine comes back "
             "damaged, so the shop sold 14 plants last month that nobody could send, and each took two mails and a refund. A check "
             "at the desk takes about a minute per plant, and on Mondays around 60 parcels arrive at once. When should a returned "
             "plant count as stock again?", [
                 {"letter": "a", "text": "Only after someone has looked at the plant and ticked it off", "rec": True,
                  "impact": "Nothing damaged is sold; the desk ticks each plant in the list it already uses.",
                  "downside": "On a busy Monday a good plant can stay unsold for up to a day."},
                 {"letter": "b", "text": "At once, but keep two of each plant back as a reserve",
                  "impact": "Sales go on as now, and a damaged one is replaced from the reserve.",
                  "downside": "About 80 plants stand around unsold, and rare ones come in ones and twos, so they get no reserve."},
                 {"letter": "c", "text": "At once for plants under 20, after a check for the dear ones",
                  "impact": "The desk checks about ten parcels a day instead of all of them.",
                  "downside": "Cheap damaged plants are still sold, which was 11 of last month's 14."},
                 {"letter": "d", "text": "Leave it as it is and refund faster",
                  "impact": "No new step for the desk; a refund goes out the same day.",
                  "downside": "The mails and refunds stay, and buyers keep getting a no after they paid."}],
             summary="When should a returned plant count as stock again?", topic="garden-shop")]
    taken = {c["id"] for c in special}
    plain = [call(n, "%s (%d)" % (PLAIN[n % len(PLAIN)], n), opts("Yes, do that", "No, leave it", rec=n % 2))
             for n in range(201, 201 + OPEN) if "Q%d" % n not in taken]
    away = []
    for i in range(SNOOZED):
        n = 301 + i
        trigger = {"kind": "goal-done", "ref": "demo-api"} if i == SNOOZED - 1 else {
            "kind": "time", "ref": (now + dt.timedelta(hours=2 + 9 * i)).isoformat()}
        away.append(call(n, "%s (snoozed %d)" % (PLAIN[i % len(PLAIN)], n), opts("Yes", "No"), at=ago(hours=6),
                         status="tabled", table={
                             "kind": "call", "owner": "DECIDE", "token": "tok-Q%d" % n, "at": ago(hours=1),
                             "trigger": trigger, "reason": "Snoozed in DECIDE", "note": "", "next": "", "files": []}))
    word = "reserve-" * 30
    for row, notes in ((away[1], 1), (next(c for c in plain if c["id"] == KINDS["returned"]), 2)):
        row["table"] = dict((row.get("table") or {
            "kind": "call", "owner": "DECIDE", "token": "tok-back", "at": ago(hours=5), "state": "returned",
            "trigger": {"kind": "time", "ref": ago(hours=1)}, "files": ["docs/plan.md"]}),
            reason="Wait for the new prices", note="The supplier answers on Mondays", next="Read the price list",
            notes=[{"at": ago(hours=3), "by": "DECIDE", "text": "The second option got cheaper"},
                   {"at": ago(hours=2), "by": "human", "text": "Long part name: " + word}][-notes:])
    return special + plain + away


def fill(state, now=None, only=None, near=60):
    """Replace the calls of a scratch state folder with these (all, or the ids in `only`). Refuses the default folder."""
    if os.path.realpath(state) == os.path.realpath(os.path.expanduser("~/.local/state/fleet")):
        raise ValueError("made-up calls go in a scratch state folder only")
    got = [r for r in rows(now, near) if only is None or r["id"] in only]
    with open(os.path.join(state, "decisions.jsonl"), "w", encoding="utf-8") as f:
        f.write("".join(json.dumps(r) + "\n" for r in got))
    goal = os.path.join(state, "demo-api.goal.json")
    with open(goal, "w", encoding="utf-8") as f:  # what makes "a lane waits on this" a fact: an open call that blocks
        json.dump({"goal": "made-up goal", "phases": [{"id": "P1", "title": "one"}], "done": [], "openCalls": [
            {"id": KINDS["waits"], "status": "open", "blocks": ["P1"]}]}, f)
    path = os.path.join(state, "roster.json")
    with open(path, encoding="utf-8") as f:
        roster = json.load(f)
    if "demo-api" in roster:
        roster["demo-api"]["goalFile"] = goal
        with open(path, "w", encoding="utf-8") as f:
            json.dump(roster, f, indent=1)
    return got

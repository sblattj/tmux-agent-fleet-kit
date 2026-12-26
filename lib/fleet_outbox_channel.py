"""A Teams channel as the place a draft goes to (#1047): a new post in the channel, or a reply in one thread of it.

The draft names it whole, in `channelTarget`, and its threadId stays null:
  {"kind": "channel-post" | "channel-reply", "team", "channel", "channelId", "rootId"}
rootId is the root post's message id, on a reply only. A post never carries one, so neither can be taken for the other.
The same object goes into the fingerprint, the approval, the stage file and the send receipt, and back out of the
sender's result: a change anywhere needs a new card.

Three questions live here, and nothing here approves, stages or sends:
  can_send  does the installed whosaid say it can send to this kind of place (`whosaid drafts targets`)
  id_kind   is an old @thread.skype id a chat or a channel (`whosaid teams target-kind`)
  rows      the newest messages of the channel, or of the one thread (`whosaid teams channel-newest`)
Any answer that is missing, odd or from another contract counts as no: the draft then goes by copy."""
import json
import re
import time

ob = None  # the outbox core, set by bind()
POST, REPLY = "channel-post", "channel-reply"
CONTRACT = 1
KEYS = {"kind", "team", "channel", "channelId"}
CHANNEL_ID = re.compile(r"19:[^\s@;]+@thread\.(?:tacv2|skype)")  # an old channel shares @thread.skype with old chats
EITHER_ID = re.compile(r"19:[^\s@;]+@thread\.skype")
MESSAGE_ID = re.compile(r"[1-9][0-9]{0,15}")
BARE = "it goes to a Teams channel, and the draft doesn't say whether it is a new post or a reply"
ASK_TIMEOUT = 10   # seconds for one question about the installed whosaid
KEEP_ANSWER = 30   # seconds an answer about it counts, within one run
ANY_AGE = 30 * 24 * 3600  # the oldest cache a card may show; the send never takes more than replies.teams.max_age
UNKNOWN = {
    "no_cache": "Teams' cache can't be read",
    "stale": "Teams' cache is too old",
    "no_channel": "Teams' cache doesn't hold this channel",
    "no_messages": "Teams' cache holds no message of this channel",
    "no_thread": "Teams' cache doesn't hold this thread",
    "unclear_thread": "Teams' cache can't tell which thread a message belongs to",
}
_answers = {}


def bind(names):
    global ob
    ob = names["living"].Core(names)


# ---- the target ---------------------------------------------------------------------------------------------

def label_ok(value):
    return (isinstance(value, str) and bool(value) and value == " ".join(value.split()) and value.isprintable()
            and len(value) <= 200)


def problem(target):
    """Why this is no channel target, or None."""
    if not isinstance(target, dict) or target.get("kind") not in (POST, REPLY):
        return "it names neither a new post nor a reply"
    if set(target) != KEYS | ({"rootId"} if target["kind"] == REPLY else set()):
        return "a reply names the root post's id" if target["kind"] == REPLY and "rootId" not in target else \
            "it has a field that doesn't belong there, or one is missing"
    if not label_ok(target["team"]) or not label_ok(target["channel"]):
        return "the team and the channel need their names as Teams shows them, on one line"
    if not isinstance(target["channelId"], str) or not CHANNEL_ID.fullmatch(target["channelId"]):
        return "the channel id must be a channel's own id (19:...@thread.tacv2), with no ;messageid="
    if target["kind"] == REPLY and not (isinstance(target["rootId"], str) and MESSAGE_ID.fullmatch(target["rootId"])):
        return "the root post's id must be its message id (digits)"
    return None


def destination(target):
    return "%s > %s" % (target["team"], target["channel"])


def key(target):
    """One place as one string, for everything that compares places. A space, so it equals no real thread id."""
    return "%s %s" % (target["channelId"], "reply " + target["rootId"] if target["kind"] == REPLY else "post")


def goes_to(target):
    if target["kind"] == REPLY:
        sent = int(target["rootId"]) / 1000  # Teams' message ids are the time they were posted, in milliseconds
        when = time.strftime(" of %Y-%m-%d %H:%M", time.localtime(sent)) if 1e9 < sent < 1e11 else ""
        return "a reply in the thread under the post%s (root %s), not a new post" % (when, target["rootId"])
    return "a new post in the channel, not a reply"


def word(target):
    return "thread" if target["kind"] == REPLY else "channel"


def row_ok(m):
    target = m.get("channelTarget")
    return target is None or (problem(target) is None and m.get("threadId") is None and not m.get("members")
                              and m.get("app") == "teams" and m.get("chat") == destination(target))


def from_add(a):
    """The channelTarget the options of `add` name, or None when they name none."""
    given = [x for x in (a.channel_id, a.team, a.channel) if x is not None]
    if not given and a.reply_to is None and not a.new_post:
        return None
    if len(given) != 3 or bool(a.new_post) == (a.reply_to is not None):
        raise ob.Fail("a Teams channel needs --channel-id, --team and --channel, and either --new-post or --reply-to "
                      "ROOT-ID (the root post's message id). A chat needs none of these: leave --reply-to out")
    if a.thread is not None or a.member is not None:
        raise ob.Fail("--channel-id goes without --thread and --member; a draft goes to one place")
    target = {"kind": POST if a.new_post else REPLY, "team": a.team, "channel": a.channel, "channelId": a.channel_id}
    if not a.new_post:
        target["rootId"] = a.reply_to
    why = problem(target)
    if why:
        raise ob.Fail("--channel-id: %s" % why)
    return target


def check_add(cur, metadata, a):
    """The place a draft names stays one kind of place, and its label is always the channel's own."""
    new, old = metadata.get("channelTarget"), (cur or {}).get("channelTarget")
    target = new or old
    if target is None:
        return
    if (metadata.get("app") or (cur or {}).get("app")) != "teams":
        raise ob.Fail("a Teams channel is only for --app teams; nothing was written")
    if old and ("threadId" in metadata or "members" in metadata):
        raise ob.Fail("%s goes to a Teams channel; use a new id for another chat; nothing was written" % a.id)
    if cur and new and not old:
        raise ob.Fail("%s wasn't added for a channel; use a new id; nothing was written" % a.id)
    if old and new and old["kind"] != new["kind"]:
        raise ob.Fail("%s is %s; a new post never becomes a reply or the other way round. Use a new id; nothing was "
                      "written" % (a.id, "a new post" if old["kind"] == POST else "a reply"))
    if a.chat != destination(target):
        raise ob.Fail("--chat must be %s, the team and channel this draft goes to; nothing was written"
                      % json.dumps(destination(target), ensure_ascii=False))


# ---- what the installed whosaid says ------------------------------------------------------------------------

def ask(program, args):
    """The JSON object it prints, or None for anything else: no such command, another exit, a timeout."""
    argv = (program, *args)
    got = _answers.get(argv)
    if got is None or not 0 <= time.monotonic() - got[0] < KEEP_ANSWER:
        try:
            _rc, out, _err = ob.run_adapter("targets", list(argv), with_rc=True, ok=(0, 4), timeout=ASK_TIMEOUT)
            said = json.loads(out, object_pairs_hook=ob.unique_receipt)
        except (ob.Fail, ValueError, RecursionError):
            said = None
        got = _answers[argv] = (time.monotonic(), said if isinstance(said, dict) else None)
    return got[1]


def can_send(program, kind):
    said = ask(program, ("drafts", "targets", "--json"))
    return (said is not None and type(said.get("contract")) is int and said["contract"] == CONTRACT
            and isinstance(said.get("targets"), list) and kind in said["targets"])


def id_kind(program, tid):
    """chat, channel or unknown for an old @thread.skype id; None when this whosaid has no such command."""
    said = ask(program, ("teams", "target-kind", "--id", tid, "--json"))
    if said is None or said.get("id") != tid:
        return None
    return said["kind"] if said.get("kind") in ("chat", "channel") else "unknown"


def refusal(cfg, m):
    """Why no send can go to the place this Teams draft names, or None. It asks whosaid only about a channel target or
    an old id that can be either."""
    living = ob.living
    stage = living.stage_file_argv(cfg["adapter"])
    target = m.get("channelTarget")
    if target is None:
        thread = m.get("threadId")
        if stage and isinstance(thread, str) and EITHER_ID.fullmatch(thread):
            kind = id_kind(stage[0], thread)
            if kind == "channel":
                return BARE
            if kind == "unknown":
                return "its thread id can be a chat or a channel, and Teams' cache can't tell which"
        return None
    if not living.stages_on_send(cfg, m):
        return "it goes to a Teams channel, and only whosaid's own drafts send can post there"
    if not can_send(stage[0], target["kind"]):
        return "it goes to a Teams channel, and the installed whosaid can't send %s there" % (
            "a new post" if target["kind"] == POST else "a reply")
    if EITHER_ID.fullmatch(target["channelId"]) and id_kind(stage[0], target["channelId"]) != "channel":
        return "it isn't certain that its channel id is a channel's"
    unread = (m.get("sendPreview") or {}).get("channelUnread")
    return cannot_read(target, unread) if unread else None


def cannot_read(target, why):
    return "the %s can't be read, so a new message can't be ruled out (%s)" % (word(target), why)


def unread(target, chat):
    """Why the read behind this card gives nothing to compare the place with before a send, or None."""
    if target is None or chat and "now" in chat:
        return None
    return (chat or {}).get("why") or "the draft changed while it was read"


def may_retry(out):
    """Whether a refused channel send may run again on the same approval: only when whosaid's last line says retry true.
    retry false can mean the text is already there, posted by hand."""
    lines = [x for x in (out or "").splitlines() if x.strip()]
    try:
        said = json.loads(lines[-1]) if lines else None
    except (ValueError, RecursionError):
        return False
    return isinstance(said, dict) and said.get("retry") is True


def unshown(m):
    """The draft as if its last card had not been shown: a new card reads the channel again."""
    if m.get("channelTarget") is None:
        return m
    return {**m, "sendPreview": None}


# ---- reading it ---------------------------------------------------------------------------------------------

def rows(spec, target, mid, max_age):
    """(complete up to, [(id, time, own, mark)], how many there are) of the channel, or of the reply's one thread.
    Every message of the channel counts for a new post, replies in its threads too. Raises replies.Unread."""
    replies = ob.replies
    if spec["format"] != "whosaid":
        raise replies.Unread("replies.teams in outbox.json doesn't run whosaid, which reads channels")
    argv = replies.whosaid_status(spec["command"])[:-3] + ["teams", "channel-newest", "--channel", target["channelId"]]
    root = target.get("rootId")
    argv += (["--root", root] if root else []) + ["--max-age", str(max_age), "--json"]
    try:
        _rc, out, _err = ob.run_adapter("read", argv, mid=mid, with_rc=True, ok=(0, 4),
                                        timeout=min(replies.READ_TIMEOUT, ob.adapter_timeout()))
        got = json.loads(out, object_pairs_hook=ob.unique_receipt)
    except ob.Fail as e:
        raise replies.Unread("the read failed%s" % (" with exit %d" % e.rc if getattr(e, "rc", None) else ""))
    except (ValueError, RecursionError):
        raise replies.Unread("the read printed no single JSON object")
    if not isinstance(got, dict) or _rc != 0 or got.get("ok") is not True or got.get("state") != "known":
        reason = got.get("reason") if isinstance(got, dict) else None
        raise replies.Unread(UNKNOWN.get(reason, "the read says it doesn't know") if isinstance(reason, str)
                             else "the read says it doesn't know")
    if got.get("channelId") != target["channelId"] or got.get("rootId") != root:
        raise replies.Unread("the read was of another place")
    found, total = got.get("messages"), got.get("total")
    if not isinstance(found, list) or not found or not all(isinstance(x, dict) for x in found):
        raise replies.Unread("the read named no messages")
    if type(total) is not int or total < len(found) or len(found) < min(total, replies.KEEP):
        raise replies.Unread("the read was cut short")
    if root and any(x.get("rootId") != root for x in found):
        raise replies.Unread("the read was of another thread")
    if any(not (isinstance(x.get("hash"), str) and x["hash"]) or type(x.get("own")) not in (bool, type(None))
           for x in found):
        raise replies.Unread("the read named a message without its hash or its owner")
    return got.get("as_of"), [(x.get("id"), x.get("at"), x["own"], replies.digest(x.get("id"), x["hash"]))
                              for x in found], total

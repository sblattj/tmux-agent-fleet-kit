"""The outbox's own sender for Outlook on the web (issue #944).

An email draft: `fleet outbox add ID --app outlook --thread ADDRESS[,ADDRESS...] --chat NAME --topic SUBJECT`. The card
names the recipients (the thread) and the subject (the topic), and both are part of what `send N` approves.

Off by default like every sender: it runs only with switches.outlook true, "outlook" in send.builtin and send.enabled.

  stage   `fleet outbox stage ID` (lib/fleet_outbox.py, cmd_stage) calls stage() in process. It opens the kit's own tab
          in the human's browser through cdp-toolkit (new_page, so the toolkit writes an origin record; a tab the human
          opened is never used), on a new compose box for the recipients and subject, puts the body in, reads the box
          back and refuses on any difference. --replace closes the earlier agent tab and stages in a new one, so a
          box someone may be typing in is never cleared.
  send    `fleet outbox send ID` (OUTBOX, after the human's own send N) runs this file with the private snapshot of an
          approval that is already spent, like the Messages sender. It checks the receipt, checks the staged tab is
          still the agent's on the configured host, reads the box back and compares it with the approved recipients,
          subject and body, presses Send once, and waits a bounded time for the compose box to close.

Every browser call goes through fleet_browse.private_cdp_json (MCP over stdio), so no address, subject or text is in
argv. The kit never reads the mailbox, so a closed compose box is the most it can see: it records the send as sent
and flagged sent-unverified (living.unverified).

  exit 0  pressed and the box closed: {"ok": true, "status": "sent", "messageId": "outlook-press-<approval>"}
  exit 3  nothing was sent, proven, because it stopped before the press: {"ok": false, "sent": false,
          "result": "not_sent", "reason": CODE}
  exit 4  unclear: the press started and the box didn't close

The compose URL and the page selectors are defaults that the live check settles; outbox.json `outlook` overrides them:
  {"outlook": {"host": "https://outlook.office.com", "compose_path": "/mail/deeplink/compose",
               "selectors": {"to": ..., "subject": ..., "body": ..., "send": ...}}}

usage: fleet_outlook_web.py APPROVAL_FILE
"""
import contextlib
import fcntl
import hashlib
import json
import os
import re
import sys
import time
import unicodedata
import urllib.parse

_LIB = os.path.dirname(os.path.abspath(__file__))
if _LIB not in sys.path:
    sys.path.insert(0, _LIB)
import fleet_state_guard  # noqa: E402,F401  only the installed kit uses the real records

BUILTIN = "builtin:outlook-web"
NOT_SENT, UNCLEAR = 3, 4
APP = "outlook"
MAX_RECIPIENTS = 20
MAX_SUBJECT = 255
MAX_BODY = 100000
WAIT = float(os.environ.get("FLEET_OUTLOOK_WAIT") or 45)  # seconds for the compose box to load; tests shorten it
CLOSE_WAIT = float(os.environ.get("FLEET_OUTLOOK_CLOSE_WAIT") or 20)  # seconds for the box to close after Send
CALL_TIMEOUT = 30

HOST = re.compile(r"^(?:https://(?:outlook\.office\.com|outlook\.office365\.com|outlook\.cloud\.microsoft|outlook\.live\.com)"
                  r"|http://(?:127\.0\.0\.1|localhost):[0-9]{1,5})$")
DEFAULT_HOST = "https://outlook.office.com"
DEFAULT_COMPOSE = "/mail/deeplink/compose"
# Outlook's own ARIA labels, unverified until the live check; every one can be overridden in outbox.json.
DEFAULT_SELECTORS = {
    "to": '[aria-label="To"]',
    "cc": '[aria-label="Cc"]',
    "bcc": '[aria-label="Bcc"]',
    "subject": 'input[aria-label="Subject"], input[aria-label="Add a subject"]',
    "body": '[contenteditable="true"][aria-label="Message body"]',
    "send": 'button[aria-label="Send"], button[title="Send"]',
}
ADDRESS = re.compile(r"[A-Za-z0-9.!#$%&'*+/=?^_`{|}~-]+@[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?"
                     r"(?:\.[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?)+")
PRESS_ID = re.compile(r"[A-Za-z0-9_.-]{1,80}")

REASONS = {
    "not-approved": "this isn't an approved send that is running",
    "text": "the text is empty, too long, isn't UTF-8 or has control characters",
    "target": "the thread isn't a list of email addresses",
    "subject": "the subject (--topic) is empty, too long or has control characters",
    "settings": "outbox.json's outlook block isn't valid",
    "host-changed": "outlook.host in outbox.json changed since the card was shown",
    "no-tab": "the draft wasn't staged in an agent's Outlook tab; stage it again",
    "not-agent-tab": "the staged tab has no cdp-toolkit origin record, so it may be the human's",
    "no-browser": "the browser couldn't be reached through cdp-toolkit",
    "box-differs": "the compose box doesn't hold exactly the approved recipients, subject and text (and no Cc or Bcc)",
    "no-button": "the compose box has no single Send button to press",
    "attachments": "the Outlook sender can't send attachments",
    "failed": "the Outlook sender failed before it pressed Send",
}


class NotSent(Exception):
    """Stopped before the press: nothing went out."""


class Refused(Exception):
    """A stage that didn't put exactly this draft in the box. The message names fields, never their values."""


# ---- the draft ----------------------------------------------------------------------------------------------------

def recipients(thread):
    """The sorted, lower-cased addresses of a thread id, or None when it isn't a list of plain addresses."""
    if not isinstance(thread, str) or not thread.strip():
        return None
    out = []
    for part in thread.split(","):
        part = part.strip()
        if not ADDRESS.fullmatch(part):
            return None
        out.append(part.lower())
    if not out or len(out) > MAX_RECIPIENTS or len(set(out)) != len(out):
        return None
    return sorted(out)


def clean_subject(topic):
    """The subject to send, or None when it can't be one."""
    if not isinstance(topic, str):
        return None
    s = unicodedata.normalize("NFC", topic).strip()
    if not s or len(s) > MAX_SUBJECT or any(unicodedata.category(c) in ("Cc", "Cf") for c in s):
        return None
    return s


def text_error(text):
    if not isinstance(text, str) or not text.strip() or len(text) > MAX_BODY:
        return "text"
    if any(unicodedata.category(c) == "Cc" and c not in "\n\r\t" for c in text):
        return "text"
    return None


def norm_body(text):
    """What two bodies are compared as: NFC, LF line ends, NBSP as a space, no trailing spaces or blank lines."""
    t = unicodedata.normalize("NFC", text or "").replace("\r\n", "\n").replace("\r", "\n").replace("\u00a0", " ")
    t = t.replace("\u200b", "")
    lines = [ln.rstrip() for ln in t.split("\n")]
    while lines and not lines[-1]:
        lines.pop()
    while lines and not lines[0]:
        lines.pop(0)
    return "\n".join(lines)


def differs(seen, want_to, want_subject, want_body):
    """The names of the fields the box shows differently: [] when it holds exactly this draft."""
    out = []
    if not isinstance(seen, dict):
        return ["box"]
    got = seen.get("to")
    if not (isinstance(got, list) and sorted(set(x.lower() for x in got if isinstance(x, str))) == want_to):
        out.append("recipients")
    for field in ("cc", "bcc"):  # the card names only To: anyone in Cc or Bcc was never approved
        if seen.get(field) != []:
            out.append(field)
    if clean_subject(seen.get("subject") or "") != want_subject:
        out.append("subject")
    if norm_body(seen.get("body") if isinstance(seen.get("body"), str) else "") != norm_body(want_body):
        out.append("text")
    return out


# ---- settings -----------------------------------------------------------------------------------------------------

def settings(block):
    """(host, compose path, selectors) from outbox.json's outlook block, or ValueError naming what's wrong."""
    if block is None:
        block = {}
    if not isinstance(block, dict):
        raise ValueError("outlook must be an object")
    host = block.get("host", DEFAULT_HOST)
    if not (isinstance(host, str) and HOST.fullmatch(host.rstrip("/"))):
        raise ValueError("outlook.host must be an Outlook on the web origin (https://outlook.office.com, "
                         "outlook.office365.com, outlook.cloud.microsoft, outlook.live.com) or a loopback test page")
    path = block.get("compose_path", DEFAULT_COMPOSE)
    if not (isinstance(path, str) and re.fullmatch(r"/[A-Za-z0-9/_.-]{0,200}", path)):
        raise ValueError("outlook.compose_path must be a plain path starting with /")
    sel = dict(DEFAULT_SELECTORS)
    extra = block.get("selectors") or {}
    if not isinstance(extra, dict) or set(extra) - set(DEFAULT_SELECTORS) or not all(
            isinstance(v, str) and v.strip() and len(v) < 500 for v in extra.values()):
        raise ValueError("outlook.selectors may only set %s, each a CSS selector" % ", ".join(sorted(DEFAULT_SELECTORS)))
    sel.update(extra)
    return host.rstrip("/"), path, sel


def settings_error(block):
    try:
        settings(block)
        return None
    except ValueError as e:
        return str(e)


def chat_id(block, thread):
    """What the approval binds the destination to: the host and the exact recipients. None when either is bad."""
    to = recipients(thread)
    try:
        host = settings(block)[0]
    except ValueError:
        return None
    return "outlook:%s:%s" % (host, ",".join(to)) if to else None


def kind(chat):
    """"an email to N people" for an outlook chat id, else None."""
    if isinstance(chat, str) and chat.startswith("outlook:"):
        n = len(chat.rsplit(":", 1)[-1].split(","))
        return "an email to %d %s" % (n, "person" if n == 1 else "people")
    return None


def refusal(block, m=None):
    """Why the sender can't send this draft (or at all, with no draft), or None. Opens nothing."""
    why = settings_error(block)
    if why:
        return why
    if m is None:
        return None
    if m.get("source") == "adapter":
        return "this draft lives in the chat adapter, and the Outlook sender can't send it"
    if m.get("attachments"):
        return REASONS["attachments"]
    if not recipients(m.get("threadId")):
        return "%s; add the draft with --thread ADDRESS[,ADDRESS...]" % REASONS["target"]
    if not clean_subject(m.get("topic")):
        return "%s; add the draft with --topic SUBJECT" % REASONS["subject"]
    return None


def reason_of(out):
    """The fixed sentence for the code in the sender's last line. No other text of it is ever shown."""
    try:
        return REASONS.get(json.loads(out.splitlines()[-1]).get("reason"))
    except (ValueError, IndexError, AttributeError, TypeError, RecursionError):
        return None


def compose_url(block, to, subject):
    host, path, _ = settings(block)
    # %20, never '+': Outlook on the web percent-decodes deeplink params only, so a '+' lands in the subject as '+'
    return "%s%s?%s" % (host, path, urllib.parse.urlencode({"to": ",".join(to), "subject": subject},
                                                            quote_via=urllib.parse.quote))


# ---- the browser --------------------------------------------------------------------------------------------------

def _browse():
    import fleet_browse
    return fleet_browse


def call(tool, **args):
    """One cdp-toolkit call over MCP stdio: no argument reaches argv. RuntimeError when it fails."""
    return _browse().private_cdp_json(None, tool, timeout=CALL_TIMEOUT, **args)


def is_agent(tab):
    try:
        rec = _browse().read_record("origin", "chrome", tab)
    except Exception:
        return False
    return isinstance(rec, dict) and rec.get("targetId") == tab


def _js(sel, body):
    return "(() => { const S = %s; %s })()" % (json.dumps(sel), body)


READ_JS = r"""
const at = location.origin;
const body = document.querySelector(S.body);
const subj = document.querySelector(S.subject);
const well = document.querySelector(S.to);
const re = /[A-Za-z0-9.!#$%&'*+\/=?^_`{|}~-]+@[A-Za-z0-9.-]+\.[A-Za-z0-9-]+/g;
function addresses(sel) {
  const out = new Set();
  for (const w of document.querySelectorAll(sel)) {
    for (const el of [w, ...w.querySelectorAll('*')]) {
      for (const v of [el.getAttribute('title'), el.getAttribute('aria-label'), el.getAttribute('data-email'),
                       el.children.length ? '' : el.textContent, el.value]) {
        for (const hit of (v || '').match(re) || []) out.add(hit.toLowerCase());
      }
    }
  }
  return [...out];
}
// Lines from the box's structure, not innerText: a bare text line followed by block lines reads with an extra
// newline there. Inline runs make one line, every block (div, p) its own lines, a <br> ends a line.
function lines(node) {
  const out = [];
  let cur = null;
  const flush = () => { if (cur !== null) { out.push(cur); cur = null; } };
  for (const c of node.childNodes) {
    if (c.nodeType === 3) { cur = (cur || '') + c.data; continue; }
    if (c.nodeType !== 1) continue;
    const tag = c.tagName;
    if (tag === 'BR') { out.push(cur || ''); cur = null; continue; }
    const block = /^(DIV|P|LI|UL|OL|BLOCKQUOTE|H[1-6]|PRE|TABLE|TR)$/.test(tag);
    if (!block) { cur = (cur || '') + c.textContent; continue; }
    flush();
    const inner = lines(c);
    out.push(...(inner.length ? inner : ['']));
  }
  flush();
  return out;
}
return JSON.stringify({origin: at, ready: !!(body && subj && well), open: !!body, to: addresses(S.to),
                       cc: addresses(S.cc), bcc: addresses(S.bcc),
                       subject: subj ? subj.value : null, body: body ? lines(body).join('\n') : null});
"""

INSERT_JS = r"""
const box = document.querySelector(S.body);
if (!box) return 'no-box';
if ((box.innerText || '').replace(/[\s\u200b]/g, '') !== '') return 'not-empty';
box.focus();
const range = document.createRange();
range.selectNodeContents(box);
range.collapse(false);
const pick = window.getSelection();
pick.removeAllRanges();
pick.addRange(range);
const lines = %s;
lines.forEach((line, i) => {
  if (i) document.execCommand('insertParagraph');
  if (line) document.execCommand('insertText', false, line);
});
return 'ok';
"""

PRESS_JS = r"""
const all = [...document.querySelectorAll(S.send)].filter((b) => b.offsetParent !== null && !b.disabled
  && b.getAttribute('aria-disabled') !== 'true');
if (all.length !== 1) return 'no-button';
all[0].click();
return 'pressed';
"""


def evaluate(tab, sel, body):
    return call("evaluate_script", target=tab, expression=_js(sel, body))


def read_box(tab, sel):
    got = evaluate(tab, sel, READ_JS)
    try:
        r = json.loads(got) if isinstance(got, str) else got
    except ValueError:
        r = None
    if not isinstance(r, dict):
        raise RuntimeError("the page gave no reading")
    return r


def wait_ready(tab, sel, host, until=None):
    end = time.monotonic() + (WAIT if until is None else until)
    last = None
    while True:
        try:
            last = read_box(tab, sel)
            if last.get("origin") == host and last.get("ready") and last.get("to"):
                return last
        except RuntimeError:
            pass
        if time.monotonic() >= end:
            raise Refused("the compose box didn't load in %d s (signed out, or the page changed?)" % (WAIT if until is None else until))
        time.sleep(0.25)


def close_tab(tab):
    with contextlib.suppress(Exception):
        call("close_page", target=tab)


def stage(block, m, text, earlier_tab=None):
    """Put this draft into a new compose box in the kit's own tab; return the tab's id. Refused (with the tab left open
    for the human to look at) when the box doesn't then read back as exactly this draft."""
    host, _path, sel = settings(block)
    to, subject = recipients(m.get("threadId")), clean_subject(m.get("topic"))
    if not to or not subject:
        raise Refused(refusal(block, m) or REASONS["target"])
    if text_error(text):
        raise Refused(REASONS["text"])
    if earlier_tab and is_agent(earlier_tab):
        close_tab(earlier_tab)  # only ever the kit's own tab: a box someone types in is never cleared
    try:
        r = call("new_page", url=compose_url(block, to, subject), label="outbox-" + str(m["id"])[:40], focus=False)
    except RuntimeError as e:
        raise Refused("%s: %s" % (REASONS["no-browser"], e))
    tab = r.get("targetId") if isinstance(r, dict) else None
    if not (isinstance(tab, str) and PRESS_ID.fullmatch(tab)):
        raise Refused("new_page returned no target id")
    if not is_agent(tab):
        raise Refused("the new tab %s has no cdp-toolkit origin record" % tab)
    try:
        wait_ready(tab, sel, host)
        put = evaluate(tab, sel, INSERT_JS % json.dumps(norm_body(text).split("\n")))
        if put == "not-empty":
            raise Refused("the new compose box isn't empty (a signature?); nothing was added to it")
        if put != "ok":
            raise Refused("the compose box has no body to type into")
        seen = read_box(tab, sel)
    except RuntimeError as e:
        raise Refused("%s: %s" % (REASONS["no-browser"], e))
    diff = differs(seen, to, subject, text)
    if diff:
        raise Refused("the compose box in tab %s doesn't read back as this draft (differs: %s)" % (tab, ", ".join(diff)))
    return tab


# ---- the send -----------------------------------------------------------------------------------------------------

def inherited(lease):
    want = os.fstat(lease.fileno())
    for name in os.listdir("/dev/fd"):
        with contextlib.suppress(OSError, ValueError):
            fd = int(name)
            if fd != lease.fileno() and os.path.samestat(os.fstat(fd), want):
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                return fd
    raise NotSent("not-approved")


def read_block():
    """outbox.json's outlook block as it is now."""
    import fleet_whosaid_version  # the outbox's one rule for where outbox.json lives
    path = fleet_whosaid_version.config_path()
    try:
        with open(path, encoding="utf-8") as f:
            cfg = json.load(f)
    except (OSError, ValueError):
        raise NotSent("settings")
    return cfg.get("outlook") if isinstance(cfg, dict) else None


def load(path):
    """The approved draft, only while the outbox holds the snapshot for a spent approval."""
    folder = os.path.dirname(os.path.abspath(path))
    try:
        with open(path, encoding="utf-8") as f:
            ap = json.load(f)
        with open(os.path.join(folder, ".lease"), "rb") as lease:
            try:
                fcntl.flock(lease, fcntl.LOCK_EX | fcntl.LOCK_NB)
                raise NotSent("not-approved")  # nobody holds it
            except BlockingIOError:
                inherited(lease)  # held open by this process for as long as a press may still run
        last = None
        with open(os.path.join(os.path.dirname(folder), "approvals.jsonl"), "rb") as f:
            for line in f:
                with contextlib.suppress(ValueError, RecursionError):
                    row = json.loads(line)
                    if isinstance(row, dict) and row.get("approval") == ap["approval"]:
                        last = row
        with open(os.path.join(folder, "body"), "rb") as f:
            body = f.read()
        if not (last and last.get("used") is True and not last.get("outcome") and last.get("id") == ap["id"]
                and last.get("fingerprint") == ap["fingerprint"] and ap["app"] == APP
                and PRESS_ID.fullmatch(ap["approval"])
                and all(last.get(k) == ap.get(k) for k in ("threadId", "chatId", "subject", "tab", "bodyHash"))
                and hashlib.sha256(body).hexdigest() == ap["bodyHash"]):
            raise NotSent("not-approved")
    except (OSError, ValueError, KeyError, TypeError, RecursionError):
        raise NotSent("not-approved")
    if ap.get("attachments"):
        raise NotSent("attachments")
    try:
        text = body.decode("utf-8")
    except UnicodeDecodeError:
        raise NotSent("text")
    if text_error(text):
        raise NotSent("text")
    to = recipients(ap.get("threadId"))
    if not to:
        raise NotSent("target")
    subject = clean_subject(ap.get("subject"))
    if not subject or subject != ap.get("subject"):
        raise NotSent("subject")
    return folder, ap, text, to, subject


def after_press(tab, sel, approval):
    """Exit 0 once the compose box closed, else UNCLEAR. Nothing in here can say "not sent"."""
    try:
        end = time.monotonic() + CLOSE_WAIT
        while time.monotonic() < end:
            time.sleep(0.25)
            try:
                if not read_box(tab, sel).get("open"):
                    print(json.dumps({"ok": True, "status": "sent", "messageId": "outlook-press-" + approval}))
                    return 0
            except RuntimeError:
                pass
    except Exception:
        pass
    return UNCLEAR


def main(argv):
    try:
        if len(argv) != 1:
            raise NotSent("not-approved")
        folder, ap, text, to, subject = load(argv[0])
        block = read_block()
        if settings_error(block):
            raise NotSent("settings")
        if chat_id(block, ap["threadId"]) != ap.get("chatId"):
            raise NotSent("host-changed")
        host, _path, sel = settings(block)
        tab = ap.get("tab")
        if not (isinstance(tab, str) and PRESS_ID.fullmatch(tab)):
            raise NotSent("no-tab")
        if not is_agent(tab):
            raise NotSent("not-agent-tab")
        try:
            seen = read_box(tab, sel)
        except RuntimeError:
            raise NotSent("no-browser")
        if seen.get("origin") != host or differs(seen, to, subject, text):
            raise NotSent("box-differs")
        try:
            with open(os.open(os.path.join(folder, "started"), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)):
                pass
        except FileExistsError:
            return UNCLEAR  # another run of this very snapshot may have pressed
        try:
            pressed = evaluate(tab, sel, PRESS_JS)
        except Exception:
            return UNCLEAR  # the call may have reached the page
        if pressed == "no-button":
            raise NotSent("no-button")  # the page found no button, so it clicked nothing
        return after_press(tab, sel, ap["approval"]) if pressed == "pressed" else UNCLEAR
    except NotSent as e:
        code = str(e)
    except Exception:  # nothing gets past here once a press may have started; before it, nothing was pressed
        code = "failed"
    print(json.dumps({"ok": False, "sent": False, "result": "not_sent", "reason": code}))
    return NOT_SENT


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))

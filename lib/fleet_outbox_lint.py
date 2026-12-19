"""Issue #949: text checks a chat draft gets before it can be shown on a card.

A bare URL inside parentheses, `(https://example.test/x)` or `(see www.example.test)`, pastes into a chat app as a
broken link: the app takes the closing paren into the URL. The markdown form `[label](https://...)` pastes as a link.
`add` warns about one, and `verify` refuses it, so no card is shown for a text that would break. Code spans and
markdown links are left alone, and so are apps that aren't chats (an issue tracker or mail renders the text itself)."""
import re

CHAT_APPS = (None, "teams", "messages", "slack")  # no --app is a Teams draft, as everywhere else in the outbox
CODE = re.compile(r"```.*?```|`[^`\n]*`", re.S)
MD_LINK = re.compile(r"\[[^\]\n]*\]\([^()\s]*(?:\([^()\s]*\)[^()\s]*)*\)")
PARENS = re.compile(r"\(([^()\n]*)\)")
URL = re.compile(r"(?i)\b(?:https?://|www\.)\S+")


def bare_paren_urls(text):
    """The bare URLs that sit inside parentheses, outside code and markdown links, in order."""
    plain = MD_LINK.sub(" link ", CODE.sub(" ", text or ""))
    out = []
    for group in PARENS.finditer(plain):
        for url in URL.findall(group.group(1)):
            if url not in out:
                out.append(url)
    return out


def problems(app, text):
    """One line per problem for a draft to app, else []."""
    if app not in CHAT_APPS:
        return []
    return ["%s is a bare link inside parentheses, which a chat app breaks (the closing paren joins the link); "
            "write it as a markdown link, [label](https://...)" % url for url in bare_paren_urls(text)]

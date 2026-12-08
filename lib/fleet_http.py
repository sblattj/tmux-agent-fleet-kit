"""Keep a request that carries a credential on the host it was made for.

urllib repeats a request's headers when it follows a redirect. Importing this module installs an opener for
urllib.request.urlopen that follows a redirect of a request with a credential header (CREDENTIAL_HEADERS) only within
the same origin (or from http to https on the same host, default ports), and raises RedirectRefused otherwise. A
request without one is followed as before. Callers keep using urllib.request.urlopen, which the watch engine's rate
gate wraps (fleet_watch_rate).

Import it in every module that sends a credential with urlopen; watch sources get it from fleet_watch_contract.
"""
import re
import time
import urllib.error
import urllib.parse
import urllib.request

PORTS = {"http": 80, "https": 443}
CREDENTIAL_HEADERS = ("Authorization", "Private-token", "Cookie")  # as urllib.request.Request spells them
_BRACKETS = re.compile(r"\[[^\[\]]*\](:[0-9]*)?")


class RedirectRefused(urllib.error.URLError):
    """A network failure to the caller (URLError is an OSError). The message holds no URL."""


def _origin(url):
    """(scheme, host, port). ValueError for an address whose host urlsplit and the connection could read differently:
    one with a user part, or with brackets that are not the whole host."""
    u = urllib.parse.urlsplit(url)
    if "@" in u.netloc or (("[" in u.netloc or "]" in u.netloc) and not _BRACKETS.fullmatch(u.netloc)):
        raise ValueError("not a plain host")
    return u.scheme.lower(), (u.hostname or "").lower(), u.port or PORTS.get(u.scheme.lower())


def same_origin(old, new):
    try:
        a, b = _origin(old), _origin(new)
    except ValueError:  # not a plain host, or a port that is not a number
        return False
    return a == b or (a[1] == b[1] and (a[0], a[2], b[0], b[2]) == ("http", 80, "https", 443))


class _DiscardRedirectBody:
    """Avoid spending a deadline-bound request's budget draining an unused redirect body."""

    def __init__(self, response):
        self.response = response

    def read(self, *args):
        return b""

    def __getattr__(self, name):
        return getattr(self.response, name)


class StayOnOrigin(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if any(req.has_header(h) for h in CREDENTIAL_HEADERS) and not same_origin(req.full_url, newurl):
            fp.close()
            raise RedirectRefused("refused a redirect to another origin (HTTP %d)" % code)
        redirected = super().redirect_request(req, fp, code, msg, headers, newurl)
        deadline = getattr(req, "redirect_deadline", None)
        if deadline is not None and redirected is not None:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                fp.close()
                raise TimeoutError("redirect deadline expired")
            req.timeout = min(req.timeout, remaining)
            redirected.redirect_deadline = deadline
        return redirected

    def http_error_302(self, req, fp, code, msg, headers):
        if getattr(req, "redirect_deadline", None) is not None:
            fp = _DiscardRedirectBody(fp)
        return super().http_error_302(req, fp, code, msg, headers)

    http_error_301 = http_error_303 = http_error_307 = http_error_302
    if hasattr(urllib.request.HTTPRedirectHandler, "http_error_308"):
        http_error_308 = http_error_302


class NoRedirect(urllib.request.HTTPRedirectHandler):
    """For urllib.request.build_opener: a redirect is not followed, it raises HTTPError with its 3xx code."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


urllib.request.install_opener(urllib.request.build_opener(StayOnOrigin))

"""Bounded, read-only Streamable HTTP MCP catalog lookup for launch preflight."""
import http.client
import json
import signal
from urllib.parse import urlsplit
import os
import sys
sys.path += {os.path.dirname(os.path.realpath(__file__))}.difference(sys.path)  # this file may be loaded on its own
import fleet_state_guard  # noqa: E402,F401  only the installed kit uses the real records

PROTOCOL = "2025-06-18"
BODY_LIMIT = 2 * 1024 * 1024
MAX_PAGES = 4


def _rpc_response(response, call_id):
    if response.headers.get_content_type() != "text/event-stream":
        body = response.read(BODY_LIMIT + 1)
        if len(body) > BODY_LIMIT:
            return None
        message = json.loads(body)
        if message.get("jsonrpc") == "2.0" and message.get("id") == call_id:
            return message.get("result")
        return None

    left = BODY_LIMIT
    data = []
    while left:
        line = response.readline(left)
        left -= len(line)
        if not line:
            break
        if line.startswith(b"data:"):
            data.append(line[5:].strip())
        elif not line.strip() and data:
            message = json.loads(b"\n".join(data))
            if message.get("jsonrpc") == "2.0" and message.get("id") == call_id:
                return message.get("result")
            data.clear()
    return None


def _has_tool(url, configured_headers, matches):
    endpoint = urlsplit(url)
    if endpoint.scheme not in ("http", "https") or not endpoint.hostname or endpoint.username is not None:
        return False
    path = endpoint.path or "/"
    if endpoint.query:
        path += "?" + endpoint.query
    connection = http.client.HTTPSConnection if endpoint.scheme == "https" else http.client.HTTPConnection
    # Pass configured HTTP headers to the same endpoint. No redirects, OAuth discovery or proxy credentials.
    headers = {
        k: v for k, v in configured_headers.items()
        if isinstance(v, str) and k.lower() not in {
            "host", "content-length", "transfer-encoding", "accept", "content-type",
            "mcp-session-id", "mcp-protocol-version",
        }
    }
    headers.update(Accept="application/json, text/event-stream", **{"Content-Type": "application/json"})
    session = None

    def request(method, params=None, call_id=None, verb="POST"):
        nonlocal session
        # Closing the HTTP connection also stops reading SSE once the matching RPC response arrives.
        client = connection(endpoint.hostname, endpoint.port, timeout=1.5)
        try:
            message = {"jsonrpc": "2.0", "method": method, "params": params or {}}
            if call_id is not None:
                message["id"] = call_id
            client.request(verb, path, json.dumps(message) if verb == "POST" else None, headers)
            with client.getresponse() as response:
                if not 200 <= response.status < 300:
                    raise OSError("MCP metadata request failed")
                if method == "initialize":
                    session = response.headers.get("Mcp-Session-Id")
                return _rpc_response(response, call_id) if call_id is not None else None
        finally:
            client.close()

    try:
        info = request("initialize", {
            "protocolVersion": PROTOCOL, "capabilities": {},
            "clientInfo": {"name": "fleet-browser-preflight", "version": "1"},
        }, call_id=1)
        if session:
            headers["Mcp-Session-Id"] = session
        if not isinstance(info, dict):
            return False
        headers["MCP-Protocol-Version"] = info["protocolVersion"]
        request("notifications/initialized")
        cursor = None
        for page in range(MAX_PAGES):
            result = request("tools/list", {"cursor": cursor} if cursor else {}, call_id=page + 2)
            if not isinstance(result, dict):
                break
            if any(matches(tool.get("name")) for tool in result.get("tools", []) if isinstance(tool, dict)):
                return True
            cursor = result.get("nextCursor")
            if not isinstance(cursor, str) or not cursor:
                break
        return False
    finally:
        if session:
            headers["Mcp-Session-Id"] = session
            try:
                request(None, verb="DELETE")
            except (OSError, ValueError, http.client.HTTPException):
                pass


def find_tool(endpoints, matches):
    """Check configured URLs within one wall-clock budget, without executing a tool."""
    def timed_out(_signum, _frame):
        raise TimeoutError

    previous = signal.signal(signal.SIGALRM, timed_out)
    signal.setitimer(signal.ITIMER_REAL, 5)
    try:
        for name, url, headers in endpoints:
            try:
                if _has_tool(url, headers, lambda tool: matches(name, tool)):
                    return True
            except TimeoutError:
                # Socket timeouts leave time for other servers; a fired timer ends the whole lookup.
                if signal.getitimer(signal.ITIMER_REAL)[0] == 0:
                    break
            except (AttributeError, KeyError, OSError, TypeError, ValueError, http.client.HTTPException):
                continue
        return False
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
        signal.signal(signal.SIGALRM, previous)

"""One form for a window layout on every tmux (issue #1032). Python 3.9+ stdlib only.

tmux up to 3.7 prints #{window_layout} as `csum,WxH,x,y...`. tmux 3.8 prints JSON, which also records the active pane
and the last-pane order, so replaying it moves the focus, and it never equals a string the kit built. It still takes the
old form, which sets geometry and nothing else. Compare and replay layouts only in that form."""
import json


def checksum(body):
    value = 0
    for char in body:
        value = ((value >> 1) + ((value & 1) << 15) + ord(char)) & 0xffff
    return f"{value:04x},{body}"


def _cell(node):
    """NODE of 3.8's tree in the old form; None for a floating pane, which the old form leaves out and leaves alone."""
    if "z" in node:
        return None
    head = f"{node['w']}x{node['h']},{node['x']},{node['y']}"
    if node["t"] == "p":
        return f"{head},{node['I'][1:]}"
    children = [c for c in map(_cell, node["c"]) if c]
    if not children:
        return None
    start, end = ("[", "]") if node["t"] == "v" else ("{", "}")
    return f"{head}{start}{','.join(children)}{end}"


def plain_layout(layout):
    """#{window_layout} as any tmux printed it, in the old form. One that can't be read comes back as it is."""
    if not layout.startswith("{"):
        return layout
    try:
        return checksum(_cell(json.loads(layout)["L"]))
    except (ValueError, KeyError, TypeError):
        return layout

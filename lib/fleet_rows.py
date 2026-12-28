#!/usr/bin/env python3
"""Read a program list (ps, lsof, tmux list-*): a row ends at "\\n" and nowhere else (Q1491).

The command, process name, path or window name in a row is another program's text. It can hold U+2028, U+0085, a
vertical tab, a form feed, a carriage return or bytes that aren't UTF-8. str.splitlines() ends a row at the first five,
text mode (text=True, universal_newlines=True, encoding=) turns a carriage return into a newline, and a strict decode
raises on the last. So run the program with run() and cut its output with split().
"""
import subprocess
import os
import sys
sys.path += {os.path.dirname(os.path.realpath(__file__))}.difference(sys.path)  # this file may be loaded on its own
import fleet_state_guard  # noqa: E402,F401  only the installed kit uses the real records


def decode(data):
    """bytes as text, with no newline translation; anything else as it is (None, or text a test handed in)."""
    return data.decode("utf-8", "replace") if isinstance(data, bytes) else data


def run(argv, **kw):
    """subprocess.run() for a program list: stdout and stderr come back as text, decoded by decode(), also on the
    CalledProcessError of check=True. Takes no text=, universal_newlines=, encoding= or errors=."""
    if isinstance(kw.get("input"), str):
        kw["input"] = kw["input"].encode("utf-8", "replace")
    try:
        p = subprocess.run(argv, **kw)
    except subprocess.CalledProcessError as e:
        e.output, e.stderr = decode(e.output), decode(e.stderr)
        raise
    p.stdout, p.stderr = decode(p.stdout), decode(p.stderr)
    return p


def split(text):
    """The rows of a list, cut at "\\n" only; no row for the newline that ends the last one."""
    rows = (text or "").split("\n")
    if rows[-1] == "":
        rows.pop()
    return rows

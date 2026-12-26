#!/usr/bin/env python3
"""Read one tmux key binding from the whole `list-keys` listing (issues #809, #810).

  tmux list-keys | python3 lib/fleet_tmux_keys.py TABLE KEY    prints the line that binds KEY in TABLE, or nothing

tmux 3.7c prints nothing for any filtered `list-keys -T <table> <key>` and exits 0, even while the key is bound, where
3.6 printed the one line. So no kit read asks tmux for one key: it reads the whole listing and picks the line itself.
The line comes back whitespace folded (some builds pad the key column), which on 3.6 is the same text the filtered
read gave, so markers recorded from it before still match.
"""
import sys

import os
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import fleet_rows  # noqa: E402


def table_key(listing, table, key):
    """The line of LISTING (tmux list-keys output) that binds KEY in TABLE, whitespace folded, or ""."""
    for raw in fleet_rows.split(listing):
        words = raw.split()
        if not words or words[0] != "bind-key" or "-T" not in words:
            continue
        i = words.index("-T")
        if words[i + 1:i + 3] == [table, key]:
            return " ".join(words)
    return ""


def main(argv):
    if len(argv) != 3:
        sys.stderr.write("usage: tmux list-keys | fleet_tmux_keys.py TABLE KEY\n")
        return 2
    line = table_key(fleet_rows.decode(sys.stdin.buffer.read()), argv[1], argv[2])
    if line:
        print(line)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))

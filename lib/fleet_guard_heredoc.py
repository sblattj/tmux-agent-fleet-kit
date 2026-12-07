"""Recognize complete shell forms whose quoted heredoc can only supply literal input to a data reader."""

import re

_SPACE = r"[ \t]"
# Restrict the header to literal words. Quoted paths may contain spaces. Keep expansion, globbing,
# assignment, command prefixes and extra redirections outside this exception.
_PATH = r"""(?:[\w./-]+|'[\w./ -]+'|"[\w./ -]+")"""
_TARGET = r"[a-zA-Z0-9_][a-zA-Z0-9_.@-]*"
_SEND = rf"(?:fleet|tafk){_SPACE}+send{_SPACE}+{_TARGET}"
_OUTPUT = rf"{_SPACE}*>>?{_SPACE}*{_PATH}"
_DELIMITER = r"""<<(?P<tabs>-?)[ \t]*(?:'(?P<single>\w+)'|"(?P<double>\w+)"|\\(?P<escaped>\w+))"""
_READER = rf"(?:cat(?:{_OUTPUT})?|tee(?:{_SPACE}+{_PATH})*|{_SEND}{_SPACE}+-)"
_DATA_HEADER = re.compile(
    rf"{_SPACE}*(?P<reader>{_READER}){_SPACE}*{_DELIMITER}(?P<output>{_OUTPUT})?{_SPACE}*",
    re.ASCII,
)
_SEND_HEADER = re.compile(
    rf'{_SPACE}*(?P<sender>{_SEND}){_SPACE}+"\$\(cat{_SPACE}*{_DELIMITER}{_SPACE}*',
    re.ASCII,
)
_TRAILING_SPACE = re.compile(r"[ \t\n]*")
_SUBSTITUTION_END = re.compile(r'[ \t]*\)"[ \t\n]*')


def literal_commands(source):
    """Return the reader and optional sender when the entire call is a recognized data form."""
    header, newline, rest = source.partition("\n")
    if not newline:
        return None

    match = _DATA_HEADER.fullmatch(header)
    if match:
        if match["output"] and match["reader"] != "cat":
            return None
        commands = (match["reader"],)
        ending = _TRAILING_SPACE
    else:
        match = _SEND_HEADER.fullmatch(header)
        if not match:
            return None
        commands = ("cat", match["sender"])
        ending = _SUBSTITUTION_END

    delimiter = match["single"] or match["double"] or match["escaped"]
    offset = 0
    for line in rest.split("\n"):
        offset += len(line) + 1
        candidate = line.lstrip("\t") if match["tabs"] else line
        if candidate == delimiter:
            return commands if ending.fullmatch(rest[offset:]) else None
    return None

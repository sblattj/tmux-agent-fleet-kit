"""Read fleet send input before handing it to the mesh."""

import os
import sys
from pathlib import Path

from fleet_mesh import deliver, outbox_numbers

USAGE = "usage: fleet send <to> <text> | fleet send <to> --file PATH | fleet send <to> -"


def main(args):
    if args in (["--help"], ["-h"]):
        print(USAGE)
        print("Use --file PATH to read a UTF-8 message from a file or - to read it from stdin.")
        return 0
    if len(args) < 2 or (args[1] == "--file" and len(args) != 3):
        print(USAGE, file=sys.stderr)
        return 2

    to, *message = args
    try:
        if message[0] == "--file":
            text = Path(message[1]).read_bytes().decode("utf-8")
        elif message == ["-"]:
            text = sys.stdin.buffer.read().decode("utf-8")
        else:
            text = " ".join(message)
    except (OSError, UnicodeError) as error:
        print(f"fleet send: cannot read UTF-8 message: {error}", file=sys.stderr)
        return 1

    sender = os.environ.get("FLEET_NAME") or os.environ.get("FLEET_ROUTE") or "ROUTE"
    try:
        outbox_numbers(sender, text)
    except ValueError as e:
        print("fleet send: %s" % e, file=sys.stderr)
        return 1
    print(deliver(sender, to, text))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))

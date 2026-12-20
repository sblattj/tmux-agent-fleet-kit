"""Read fleet send input before handing it to the mesh."""

import os
import sys
from pathlib import Path

import fleet_images
from fleet_mesh import deliver, outbox_numbers, state_dir

USAGE = "usage: fleet send <to> <text> | fleet send <to> --file PATH | fleet send <to> -\n"\
        "       fleet send <to> --image PATH [--image PATH ...] [<text> | --file PATH | -]"


def main(args):
    if args in (["--help"], ["-h"]):
        print(USAGE)
        print("Use --file PATH to read a UTF-8 message from a file or - to read it from stdin.")
        print("Use --image PATH, before the text, for a picture (%s; up to %d, %d MB each). The lane gets the path of a "
              "private copy to open, kept for %d days." % (fleet_images.TYPES, fleet_images.MAX_COUNT,
                                                          fleet_images.MAX_ONE >> 20, fleet_images.KEEP_SEC // 86400))
        return 0
    pictures = []
    while len(args) > 2 and args[1] == "--image":
        pictures.append(args[2])
        args = args[:1] + args[3:]
    if args[1:2] == ["--image"] or len(args) < (1 if pictures else 2) or (args[1:2] == ["--file"] and len(args) != 3):
        print(USAGE, file=sys.stderr)
        return 2

    to, *message = args
    try:
        if not message:
            text = ""
        elif message[0] == "--file":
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
    if not pictures:
        print(deliver(sender, to, text))
        return 0
    if "@" in to:
        print("fleet send: --image works on this computer only; %s would not have the file" % to, file=sys.stderr)
        return 1
    try:
        paths = fleet_images.store(state_dir(), [Path(p).read_bytes() for p in pictures])
    except (OSError, fleet_images.Refused) as error:
        print(f"fleet send: cannot send the picture: {error}", file=sys.stderr)
        return 1
    notes = ["[picture %d of %d: %s (open this file to see it)]" % (i, len(paths), p) for i, p in enumerate(paths, 1)]
    try:
        print(deliver(sender, to, "\n\n".join(([text] if text.strip() else []) + ["\n".join(notes)])))
    except BaseException:
        fleet_images.drop(paths)
        raise
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))

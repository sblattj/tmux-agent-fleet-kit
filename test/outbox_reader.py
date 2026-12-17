#!/usr/bin/env python3
"""A chat reader for replies.APP in a test's outbox.json: `outbox_reader.py THREAD` answers with a chat that holds no
message, or with the messages in $OUTBOX_CHAT (a JSON list) when that is set (#890)."""
import json
import os
import sys
import time

path = os.environ.get("OUTBOX_CHAT")
print(json.dumps({"chat": sys.argv[1], "as_of": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                  "messages": json.load(open(path)) if path and os.path.exists(path) else []}))

#!/usr/bin/env python3
"""The `teams` half of a stub whosaid (#890): `cache-status --json` says the cache was written now (`teams status`
exits 2, as on whosaid 1.75.5, #904), `live --chat T ... --json`
shows one old message of that chat, then the ones in $OUTBOX_CHAT (a JSON list) when that file is there."""
import json
import os
import sys
import time

args = sys.argv[1:]
if args[:2] == ["teams", "cache-status"]:
    print(json.dumps({"written_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())}))
elif args[:2] == ["teams", "live"]:
    chat, path = args[args.index("--chat") + 1], os.environ.get("OUTBOX_CHAT")
    old = {"message_id": "1", "epoch_ms": int(time.time() // 86400 * 86400 - 86400) * 1000, "self": False,
           "author_mri": "8:stub", "text": "an old one"}
    rows = [old] + (json.load(open(path)) if path and os.path.exists(path) else [])
    print(json.dumps({"total": len(rows), "messages": [dict(r, chat_id=chat) for r in rows]}))
else:
    sys.exit(2)

def _readcount():
    import os
    import sys
    sys.executable = os.environ["READCOUNT_SHIM"]
    fd, busy = os.open(os.environ["READCOUNT_LOG"], os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600), []

    deny = os.environ.get("READCOUNT_DENY")

    def hook(event, args):
        if deny and event == "open" and args[0] == deny:
            raise PermissionError(1, "Operation not permitted", deny)
        if event in ("open", "os.scandir", "os.listdir", "sqlite3.connect") and not busy:
            busy.append(1)
            try:
                os.write(fd, ("%s\t%s\n" % (event, args[0] if args else "")).encode("utf-8", "replace"))
            finally:
                busy.pop()
    sys.addaudithook(hook)


_readcount()
del _readcount

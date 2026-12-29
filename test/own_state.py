"""Import before any kit module in a test file that starts kit programs without an env of their own: this process and what
it starts get a state folder and a tmux server name of their own. On a Mac with the kit installed, a copy of the kit
without them is refused before it reaches the fleet's real records (#1140)."""
import atexit
import os
import shutil
import tempfile

if not os.environ.get("FLEET_STATE"):
    _dir, _pid = tempfile.mkdtemp(prefix="own-state-"), os.getpid()
    os.environ["FLEET_STATE"] = _dir
    os.environ.setdefault("FLEET_TMUX_SOCKET", "own-state-%d" % _pid)
    atexit.register(lambda: os.getpid() == _pid and shutil.rmtree(_dir, ignore_errors=True))

"""Issue #784: Claude Code's resume-size dialog never leaves a lane or desk stalled.

Claude Code (2.1.347) asks how to go on when a lane resumes an old, large session, or when a message is typed into one
that sat idle a long time: `Resume from summary (instant, recommended)`, `Resume full session as-is`, `Don't ask
again`. No setting or env var is known to turn it off, so the kit answers it, and only with "Resume full session
as-is": a summary drops the lane's context, and "Don't ask again" would change the human's own Claude settings.

Setting: roles.toml, top level, `resume_dialog = "full"` (kit default) or "off" (nothing is pressed; tick still warns).
Where it is answered:
  the launch proof  a resume (reopen, restore, desks up --resume, desks restart, a message to a parked lane) answers it
                    at once (bin/fleet proof_claude, code 7, `answer PANE`).
  a typed wake      the kit's own typed message into an idle Claude lane (fleet_mesh.type_wake) starts `after PANE`,
                    detached: it watches the pane a short while (FLEET_RESUME_DIALOG_AFTER, 3 s) and answers the
                    dialog if the message brought it up.
  the watcher       a rider row of the account-dialog watcher (fleet_account_dialog.RIDERS): while that watcher runs
                    for its own settings, a live lane whose pane shows it gets the same answer within one poll. It
                    never starts the watcher by itself.
  tick              'WARN NAME: ...' per live Claude lane whose pane sits on it (tick_lines).
How: under the pane lock, the cursor goes to the full row with Down/Up; Enter goes out only once two reads in a row show
the cursor on that row and nobody types. No cursor drawn, copy mode or a person typing: no key at all. Never digits.
Python 3.9+ stdlib only.
"""
import os
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)
import fleet_mesh as mesh  # noqa: E402
import fleet_roles  # noqa: E402

FROM = "resume-dialog"
WANT = "full"
TRIES = 40  # reads (about 0.1 s apart) to take a pick through, so a pane that never settles costs a few seconds
CLOSE_READS = 30  # reads after Enter until the dialog is gone


def on():
    return fleet_roles.resolve("resume_dialog")[0] != "off"


def _look(pane):
    """(dialog or None, why no key may go out or None, screen tuple or None)."""
    s = mesh._read_screen(pane)
    if s is None or s[0] is None:
        return None, "could not read the pane", None
    why = "the pane is in copy mode" if s[3] else "someone is typing in the pane" if mesh.human_active(pane) else None
    return mesh.resume_size_dialog_parse(s[0]), why, s


def _key(pane, key):
    return mesh._run(mesh._tmux_argv("send-keys", "-t", pane, key))[0]


def _wait_change(pane, was, reads=10):
    for _ in range(reads):
        d = _look(pane)[0]
        if d != was:
            return d
        time.sleep(0.1)
    return was


def pick(pane):
    """Answer the dialog in `pane` with "Resume full session as-is". One of: "picked", "none" (no dialog),
    "busy: ..." (try later) or "failed: ..."."""
    with mesh._PaneLock(pane) as got:
        if not got:
            return "busy: another sender is typing into the pane"
        return _pick(pane)


def _pick(pane):
    seen = False
    for _ in range(TRIES):
        d, why, _s = _look(pane)
        if not d:
            return "none" if not seen else "failed: the dialog changed"
        seen = True
        if why:
            return "busy: " + why
        if WANT not in d["options"]:
            return "failed: the dialog offers no Resume full session as-is"
        if d["cursor"] is None:  # not drawn yet, or a frame between two: never a key blind
            time.sleep(0.1)
            continue
        if d["cursor"] != WANT:
            down = d["options"].index(WANT) > d["options"].index(d["cursor"])
            _key(pane, "Down" if down else "Up")
            _wait_change(pane, d)
            continue
        time.sleep(0.15)
        again, why, _s = _look(pane)  # the last read before Enter: the same dialog, the cursor still on full
        if why:
            return "busy: " + why
        if again != d:
            continue
        _key(pane, "Enter")
        for _ in range(CLOSE_READS):
            time.sleep(0.1)
            now, _w, s = _look(pane)
            if s is not None and not now:
                return "picked"
        return "failed: the dialog did not close on Enter"
    return "failed: no cursor on the dialog's options" if seen else "none"


def after(pane):
    """A message the kit just typed into `pane` can bring the dialog up in an old idle session: look for it for
    FLEET_RESUME_DIALOG_AFTER seconds (3) and answer it. Silent when it never shows."""
    if not on():
        return 0
    end = time.monotonic() + mesh._env_float("FLEET_RESUME_DIALOG_AFTER", 3.0)
    while time.monotonic() < end:
        if _look(pane)[0]:
            res = pick(pane)
            for _ in range(3):
                if not res.startswith("busy"):
                    break
                time.sleep(1)
                res = pick(pane)
            mesh.log("resume-dialog %s: after a typed wake: %s" % (pane, res))
            return 0 if res in ("picked", "none") else 1
        time.sleep(0.2)
    return 0


def after_spawn(pane):
    """Start `after PANE` detached, so a wake never waits on it."""
    try:
        import subprocess
        subprocess.Popen([sys.executable, os.path.abspath(__file__), "after", pane], stdin=subprocess.DEVNULL,
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True,
                         close_fds=True)
    except Exception:
        pass


def shows(pane):
    """True when the pane shows the dialog now. Only the screen: whether a key may go out is pick()'s question."""
    s = mesh._read_screen(pane)
    return bool(s and s[0] is not None and mesh.resume_size_dialog_parse(s[0]))


def _live_claude():
    """[(name, pane)] for every live Claude tmux lane in its own pane."""
    out = []
    for n, e in sorted(mesh.load_roster().items()):
        if (not isinstance(e, dict) or (e.get("cli") or "claude") != "claude" or e.get("transport") == "acp"
                or e.get("status", "live") != "live" or not e.get("pane") or mesh.not_own_pane(n, e)):
            continue
        out.append((n, e["pane"]))
    return out


def tick_lines():
    """'WARN NAME: ...' per live Claude lane whose pane sits on the dialog now."""
    out = []
    for n, pane in _live_claude():
        try:
            if not shows(pane):
                continue
        except Exception:  # one pane that can't be read must not end the others
            continue
        what = ("the resume-dialog watcher picks Resume full session as-is within a poll; if it stays, "
                "fleet resume-dialog answer %s" % n) if on() else (
            "roles.toml resume_dialog is off, so the kit presses nothing: pick 2 (Resume full session as-is) in the pane "
            "(fleet attach %s), never Resume from summary" % n)
        out.append("WARN %s: pane %s sits on %s; %s" % (n, pane, mesh.RESUME_DIALOG_WHY, what))
    return out


def step(name):
    """The watcher's step for one lane: "none" when its pane shows no dialog, else what happened."""
    import fleet_account_dialog as ad  # lazy: it imports this module
    got = ad.first_look(name)
    if not got or not ad._seen(got[2]):
        return "none"
    pane = got[2]
    if not ad.shows_now(pane, mesh.resume_size_dialog_parse, shows) or not ad.still_so(name, got):
        return "none"
    res = pick(pane)
    if res == "none" or res.startswith("busy"):
        return "none"
    mesh.log("%s %s: %s (pane %s)" % (FROM, name, res, pane))
    return res


def _pane_of(arg):
    if arg.startswith("%"):
        return arg
    e = mesh.load_roster().get(arg)
    return e.get("pane") if isinstance(e, dict) else None


def main(argv):
    if len(argv) == 2 and argv[0] in ("answer", "shows"):
        pane = _pane_of(argv[1])
        if not pane:
            print("resume-dialog: no pane for %s" % argv[1])
            return 2
        if argv[0] == "shows":
            d, _why, s = _look(pane)
            if s is None:
                print("resume-dialog %s: could not read the pane" % pane)
                return 3
            print("resume-dialog %s: %s" % (pane, ("on the dialog, cursor on %s" % d["cursor"]) if d else "no dialog"))
            return 0 if d else 1
        if not on():
            print("resume-dialog %s: off (roles.toml resume_dialog = off); pressed nothing" % pane)
            return 1
        res = pick(pane)
        for _ in range(3):  # another sender held the pane, or a person typed: a short wait, then again
            if not res.startswith("busy"):
                break
            time.sleep(1)
            res = pick(pane)
        print("resume-dialog %s: %s" % (pane, res))
        return 0 if res in ("picked", "none") else 1
    if len(argv) == 2 and argv[0] == "after":  # a typed wake's follow-up: no output unless it pressed or failed
        return after(argv[1])
    if argv == ["tick"]:
        for ln in tick_lines():
            print(ln)
        return 0
    if argv == ["status"]:
        print("resume-dialog: %s (roles.toml resume_dialog; kit default full)" % ("full" if on() else "off"))
        for ln in tick_lines():
            print(ln)
        return 0
    print("usage: fleet_resume_dialog.py answer PANE|NAME | shows PANE|NAME | after PANE | tick | status", file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))

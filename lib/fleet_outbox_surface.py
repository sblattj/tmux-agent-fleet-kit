"""Where OUTBOX stages a Teams draft: the desktop app first, an agent's browser tab as the fallback (issue #843).

Before this, a stage with no --tab went to the only agent Teams tab whenever the browser showed one (#711, in
fleet_outbox_tab.choose), and whosaid's stager reads a --tab the app doesn't list as the browser's, so once an agent had
opened its own tab for one chat, every later stage of every chat went there and the app was never tried again.

Now, for a draft staged with whosaid's `drafts stage-file` (adapter.stage, or the stage on send):

- `teams.stageTarget` in outbox.json is `app` (the default) or `agent-tab` (the #711 rule, unchanged).
- With `app`, the kit first runs `drafts stage-file FILE --app-only` with no --tab: whosaid stages in the Teams app or
  refuses with a reason and touches nothing. On `box_not_empty` (that chat's app compose box holds text: the human's,
  or an earlier stage), `no_app` (the app is not up) or `box_not_ours` (below) the stage falls back to the agent's tab
  (fleet_outbox_tab.choose) and says why; `fleet outbox stage ID --in-app` refuses instead. An explicit --tab skips the
  app.
- The ledger records `stagedSurface` (app or tab), `stagedTab` (the page whosaid staged in: the app's own target id for
  an app stage, which whosaid resolves to the app's port) and, after a fallback, `stagedWhy`. send N reads that page
  back and presses only there, so a draft staged in the app is sent from the app.
- `--replace` of a draft staged in the app runs `--replace-if-box PREV`, PREV being the stage file of the kit's own
  earlier app stage of that draft, kept under the outbox's stages/ folder. whosaid reads the app box back and clears it,
  in the same stager run, only when it is exactly that earlier stage; any other text is never cleared
  (`box_not_ours`), and the stage falls back to the agent's tab. A whosaid stage-file with no tab never carries a bare
  --replace (fleet_outbox.cmd_stage): with nothing to compare, a box in the app is never cleared.
- whosaid's app-only stage and box compare first shipped in APP_ONLY. An older whosaid, or one whose version can't be
  read, keeps the #711 rule, and `fleet outbox switches` says so.
"""
import json
import os
import shutil
import sys

APP_ONLY = (1, 73, 0)
SIBLINGS_APART = (1, 74, 0)  # whosaid `drafts stage --siblings-apart` (sblattj/whosaid#303, kit #848)
TARGETS = ("app", "agent-tab")
WHY = {"box_not_empty": "that chat's compose box in the Teams app holds text",
       "no_app": "the Teams app is not up",
       "box_not_ours": "the compose box in the Teams app no longer holds this draft's earlier stage"}
FALLBACK = tuple(WHY)
_versions = {}


def _ob():
    return sys.modules.get("fleet_outbox") or __import__("fleet_outbox")


def read_target(cfg, path):
    """teams.stageTarget: app (default) or agent-tab. Anything else is refused, never read as one of them."""
    teams = cfg.get("teams")
    if teams is None:
        return "app"
    if not isinstance(teams, dict):
        raise _ob().Fail("outbox config %s: teams must be an object" % path)
    target = teams.get("stageTarget", "app")
    if target not in TARGETS:
        raise _ob().Fail("outbox config %s: teams.stageTarget must be app or agent-tab; got %r" % (path, target))
    return target


def is_stage_file(argv):
    import fleet_outbox_tab as tabs
    return bool(argv) and any("{stage_file}" in w for w in argv) and tabs.whosaid_drafts(argv, ("stage-file",))


def whosaid_version(argv):
    """(version tuple | None, why) of the whosaid the argv runs, read once per process."""
    import fleet_whosaid_version as wv
    prog, _rest = wv.program(argv)
    if not wv.is_whosaid(prog):
        return None, "the stage command is not whosaid"
    if prog not in _versions:
        path, have, why = wv.installed(prog)
        _versions[prog] = (have, why if path else "whosaid is not on PATH")
    return _versions[prog]


def plan(cfg, argv, explicit=None, in_app=False):
    """("app" | "tab", why) for a stage-file argv: where this stage goes first. Raises for --in-app when the app can't
    be asked."""
    Fail = _ob().Fail
    if in_app and explicit:
        raise Fail("--in-app and --tab name two places; pass one")
    if not is_stage_file(argv):
        if in_app:
            raise Fail("--in-app needs whosaid's drafts stage-file as the stage command; nothing was run")
        return "tab", "the stage command is not whosaid's drafts stage-file"
    if explicit:
        return "tab", "--tab names the agent's tab"
    if not in_app and cfg["teams"]["stageTarget"] == "agent-tab":
        return "tab", "teams.stageTarget is agent-tab: the only agent Teams tab (#711)"
    have, why = whosaid_version(argv)
    if have is None or have < APP_ONLY:
        why = ("whosaid %s is older than %s, which stages in the app only (drafts stage-file --app-only)"
               % (".".join(map(str, have)), ".".join(map(str, APP_ONLY)))) if have else why
        if in_app:
            raise Fail("--in-app: %s; nothing was run" % why)
        return "tab", why + "; the agent's tab is used (#711)"
    return "app", "the Teams app first; an agent's tab only when that chat's app compose box holds text or the app is down"


def with_siblings_apart(argv):
    """Issue #848: argv for whosaid's `drafts stage` (a draft in whosaid's store) with --siblings-apart, when the
    installed whosaid has it. The outbox keeps drafts for one exact thread apart (#628) and approves and sends each on
    its own; without the flag whosaid refuses while any other draft to that chat is open. A sibling staged in the
    compose box still refuses in whosaid. Any other command (stage-file has no sibling check), or an older whosaid,
    which would refuse the unknown flag: argv unchanged."""
    import fleet_outbox_tab as tabs
    if not argv or "--siblings-apart" in argv or not tabs.whosaid_drafts(argv, ("stage",)):
        return argv
    have, _why = whosaid_version(argv)
    return argv + ["--siblings-apart"] if have is not None and have >= SIBLINGS_APART else argv


def next_stage(cfg, m=None):
    """{"surface", "why"}: where the next stage goes (fleet outbox switches, show). It names the rule and the last
    recorded fallback, never a guess at what a compose box holds now."""
    ad = cfg["adapter"]
    argv = ad["stage"] if is_stage_file(ad["stage"]) else None
    if argv is None and ad["format"] == "whosaid":
        import fleet_outbox_living as living
        argv = living.stage_file_argv(ad)
    if m and m.get("state") == "staged" and m.get("stagedSurface") == "tab" and m.get("stagedTab"):
        return {"surface": "agent-tab", "why": "staged in the agent's tab %s%s; --replace restages there"
                % (m["stagedTab"], " (%s)" % m["stagedWhy"] if m.get("stagedWhy") else "")}
    if not is_stage_file(argv):
        return {"surface": "adapter", "why": "adapter.stage is not whosaid's drafts stage-file; the adapter picks"}
    try:
        where, why = plan(cfg, argv)
    except _ob().Fail as e:
        return {"surface": "agent-tab", "why": str(e)}
    out = {"surface": "app" if where == "app" else "agent-tab", "why": why}
    if m and m.get("stagedWhy") and m.get("stagedSurface") == "tab":
        out["lastFallback"] = m["stagedWhy"]
    return out


def _dir():
    return os.path.join(_ob().ODIR, "stages")


def prev_file(mid):
    """The stage file of the kit's own earlier app stage of mid, or None."""
    p = os.path.join(_dir(), _ob().body_path(mid).rsplit(os.sep, 1)[-1][:-3], "stage.json")
    return p if os.path.isfile(p) else None


def keep(mid, stage_path):
    """Keep a copy of the stage file just staged in the app, its body beside it, for a later --replace-if-box."""
    folder = os.path.abspath(os.path.join(_dir(), _ob().body_path(mid).rsplit(os.sep, 1)[-1][:-3]))
    tmp = folder + ".new"  # whosaid wants an absolute body_file
    shutil.rmtree(tmp, ignore_errors=True)
    os.makedirs(tmp)
    with open(stage_path) as f:
        s = json.load(f)
    body = os.path.join(tmp, "body.md")
    shutil.copyfile(s["body_file"], body)
    s["body_file"] = os.path.join(folder, "body.md")
    with open(os.path.join(tmp, "stage.json"), "w") as f:
        json.dump(s, f)
    shutil.rmtree(folder, ignore_errors=True)
    os.replace(tmp, folder)


def forget(mid):
    shutil.rmtree(os.path.join(_dir(), _ob().body_path(mid).rsplit(os.sep, 1)[-1][:-3]), ignore_errors=True)


def app_argv(argv, prev=None):
    """argv as an app-only stage: no --tab, no bare --replace, and --replace-if-box PREV when there is an earlier stage."""
    out = [w for w in argv if w != "--replace"]
    return out + ["--app-only"] + (["--replace-if-box", prev] if prev else [])


def stage_in_app(mid, m, argv, replace, in_app):
    """Run the app-only stage. (target, None) when staged in the app; (None, why) for a fallback to the agent's tab.
    Raises when whosaid refused for any other reason, or for a fallback reason under --in-app."""
    ob = _ob()
    prev = prev_file(mid) if replace and m.get("stagedSurface") == "app" else None
    with ob.stage_file(m) as path:
        rc, out, err = ob.run_adapter("stage", app_argv(argv, prev), mid=mid, stage_file=path, with_rc=True,
                                      ok=tuple(range(256)))
        try:
            r = json.loads((out.strip().splitlines() or [""])[-1])
        except ValueError:
            r = None
        if not isinstance(r, dict):
            raise ob.Fail("%s was not staged: whosaid printed no result (exit %d%s)" % (
                mid, rc, ": " + (err or "").strip()[:200] if (err or "").strip() else ""))
        if rc == 0 and r.get("staged") is True:
            if r.get("bodyHash") != m.get("sha"):
                raise ob.Fail("%s was not staged: whosaid did not confirm it staged this exact text" % mid)
            target = r.get("target")
            if r.get("surface") != "app":
                raise ob.Fail("%s: whosaid staged it in %s, not the app, under --app-only; send N won't press there"
                              % (mid, r.get("surface") or "an unnamed page"))
            import fleet_outbox_tab as tabs
            if not (isinstance(target, str) and tabs.TAB_RE.fullmatch(target)):
                raise ob.Fail("%s was staged in the app, but whosaid named no page id to read it back from; stage it "
                              "again" % mid)
            keep(mid, path)
            return target, None
    reason = r.get("reason")
    if reason == "chat_exists":  # issue #948: never a fallback, the other page would show the same chat
        raise ob.Fail(ob.CHAT_EXISTS.replace("send: ", "", 1) % (mid, mid))
    if reason in FALLBACK:
        why = "%s (%s)" % (WHY[reason], reason)
        if in_app:
            raise ob.Fail("%s: not staged in the app: %s; --in-app takes no fallback, nothing was staged" % (mid, why))
        return None, why
    raise ob.Fail("%s was not staged in the app: %s" % (mid, r.get("error") or r.get("reason") or "exit %d" % rc))

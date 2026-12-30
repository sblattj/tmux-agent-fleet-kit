#!/usr/bin/env python3
"""Issue #862: account_rollover. When the Claude account the fleet runs on reaches account_rollover_at (default 98) percent
of its limit, the fleet moves to the next vaulted account with headroom: drain, swap by name through macsub, then
every lane and desk in order (idle workers, busy workers at their next idle point, desks, ROUTE, DECIDE last).

No tmux, no network, no real macsub and no real home: macsub is a fake script (FLEET_MACSUB) that reads and writes a
usage file in its own temp dir and logs every call, lane facts are made up, and account-dialog's handle() is mocked."""
import io
import json
import os
import stat
import subprocess
import sys
import tempfile
import textwrap
import time
import unittest
from contextlib import redirect_stdout
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, os.path.join(ROOT, "lib"))

NOW = 1_800_000_000
DAY = 86400

FAKE = textwrap.dedent(r'''
    #!/usr/bin/env python3
    import json, os, sys
    d = os.environ["FAKE_MACSUB_DIR"]
    with open(os.path.join(d, "calls.log"), "a") as f:
        f.write(" ".join(sys.argv[1:]) + "\n")
    with open(os.path.join(d, "usage.json")) as f:
        u = json.load(f)
    a = sys.argv[1:]
    if a[:2] == ["usage", "--json"]:
        out = json.dumps(u)
        if os.path.exists(os.path.join(d, "usage-cut")):
            out = out[:len(out) // 2]
        rc = 2 if any(x.get("error") or x.get("cached") or not x.get("usage") for x in u["accounts"]) else 0
        f = os.path.join(d, "usage-rc")
        if os.path.exists(f):
            rc = int(open(f).read())
        print(out); sys.exit(rc)
    if a[:3] == ["watch", "status", "--json"]:
        j = os.path.join(d, "watch.json")
        if not os.path.exists(j):
            print("unknown option --json", file=sys.stderr); sys.exit(1)
        print(open(j).read()); sys.exit(0)
    if a[:2] == ["watch", "status"]:
        print("watch: " + ("on" if os.path.exists(os.path.join(d, "watch-on")) else "off")); sys.exit(0)
    if a[:1] == ["refresh"]:
        sys.exit(1 if os.path.exists(os.path.join(d, "refresh-fails")) else 0)
    if a[:1] == ["swap"]:
        if os.path.exists(os.path.join(d, "swap-fails")):
            sys.exit(1)
        for x in u["accounts"]:
            x["active"] = x["name"] == a[1]
        with open(os.path.join(d, "usage.json"), "w") as f:
            json.dump(u, f)
        sys.exit(0)
    sys.exit(2)
''').lstrip()


def account(name, weekly, active, fetched=NOW - 60, resets=NOW + 3 * DAY, session=None):
    u = {"fetchedAt": fetched * 1000, "weekly": {"pct": weekly, "resetsAt": resets * 1000}}
    if session is not None:
        u["session"] = {"pct": session, "resetsAt": (NOW + 3600) * 1000}
    return {"name": name, "email": "%s@example.com" % name, "usage": u, "active": active}


GONE = "token refresh failed: oauth error invalid_grant (HTTP 400): Refresh token revoked"


def unread(name, active=False, error=GONE, weekly=None):
    """One account macsub could not read live, shaped as `usage --json` gives it: `error`, and the last cached numbers
    (`cached`) when it has any."""
    a = {"name": name, "email": "%s@example.com" % name, "active": active, "error": error}
    if weekly is not None:
        a.update(usage=account(name, weekly, active)["usage"], cached=True)
    return a


def fact(name, role="worker", turn=False, cli="claude", status="live", alive=True):
    return {"name": name, "role": role, "cli": cli, "status": status, "paneAlive": alive, "turnOpen": turn,
            "session_id": "00000000-0000-4000-8000-%012d" % abs(hash(name) % 10**12)}


class Box(unittest.TestCase):
    """A temp FLEET_STATE, roles.toml and fake macsub per test."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="rollover-test.")
        self.state = os.path.join(self.tmp, "state")
        os.makedirs(self.state)
        self.mac = os.path.join(self.tmp, "macsub")
        os.makedirs(self.mac)
        exe = os.path.join(self.tmp, "fake-macsub")
        with open(exe, "w") as f:
            f.write(FAKE)
        os.chmod(exe, os.stat(exe).st_mode | stat.S_IXUSR)
        self.roles = os.path.join(self.tmp, "roles.toml")
        self.env = mock.patch.dict(os.environ, {
            "FLEET_STATE": self.state, "FLEET_ROLES_FILE": self.roles, "FLEET_MACSUB": exe,
            "FAKE_MACSUB_DIR": self.mac, "MACSUB_HOME": self.mac, "FLEET_NOW": str(NOW),
            "FLEET_TICK_HOOKS_SEND": os.path.join(self.tmp, "send"), "FLEET_ROLLOVER_FLEET": os.path.join(self.tmp, "fleet"),
            "HOME": self.tmp, "FLEET_CONFIG_DIR": os.path.join(self.tmp, "config")})
        self.env.start()
        for name in ("send", "fleet"):  # every message and fleet call is a line in a log, never a real send
            p = os.path.join(self.tmp, name)
            with open(p, "w") as f:
                f.write('#!/bin/sh\nprintf "%%s\\n" "$*" >> "%s"\n' % os.path.join(self.tmp, name + ".log"))
            os.chmod(p, 0o755)
        self.usage([account("alpha", 98, True), account("beta", 10, False)])
        self.setting('account_rollover = "on"\naccount_dialog = "copy"\n')

    def tearDown(self):
        self.env.stop()
        subprocess.run(["rm", "-rf", "--", self.tmp])

    def usage(self, accounts, best=None):
        with open(os.path.join(self.mac, "usage.json"), "w") as f:
            json.dump({"best": best or accounts[0]["name"], "accounts": accounts}, f)

    def setting(self, text):
        with open(self.roles, "w") as f:
            f.write(text)

    def calls(self):
        try:
            with open(os.path.join(self.mac, "calls.log")) as f:
                return f.read().splitlines()
        except OSError:
            return []

    def log(self, name):
        try:
            with open(os.path.join(self.tmp, name + ".log")) as f:
                return f.read()
        except OSError:
            return ""

    def hooks(self, facts):
        import fleet_tick_hooks
        out = []
        fleet_tick_hooks.run(lambda: facts, out.append, tell_route=True)
        return out


class TodayAt98(Box):
    """The red case: the active account at 98%, another at 10%, every lane idle. The tick hooks must start the
    rollover and swap to the account with headroom; before #862 nothing reads the share and nothing swaps."""

    def test_tick_hooks_swap_to_the_account_with_headroom(self):
        facts = [fact("ROUTE", "route"), fact("DECIDE", "decide"), fact("w1")]
        with mock.patch("fleet_account_dialog.handle", return_value="none"):
            self.hooks(facts)
        self.assertIn("swap beta", self.calls(), "the fleet should move to beta at 98%%; macsub calls: %s" % self.calls())


import fleet_account_rollover as ro  # noqa: E402
import fleet_roles  # noqa: E402


class Steps(Box):
    """step() driven directly: a list for emitted lines, a list for messages, a recording handle()."""

    def setUp(self):
        super().setUp()
        self.out, self.told, self.handled = [], [], []

    def run_step(self, facts, t=NOW, handle=None):
        def h(name, mode):
            self.handled.append((name, mode))
            return handle(name) if handle else "none"
        ro.step(facts, self.out.append, lambda to, text: self.told.append((to, text)), t=t, handle=h)
        return ro.load_state()

    def swaps(self):
        return [c for c in self.calls() if c.startswith("swap")]


class Trigger(Steps):
    def test_under_the_threshold_nothing_happens(self):
        self.usage([account("alpha", 97, True), account("beta", 10, False)])
        self.assertEqual(self.run_step([fact("w1")]).get("phase", "idle"), "idle")
        self.assertEqual((self.swaps(), self.told), ([], []))

    def test_the_threshold_comes_from_roles_toml(self):
        self.setting('account_rollover = "on"\naccount_rollover_at = 90\naccount_dialog = "copy"\n')
        self.usage([account("alpha", 91, True), account("beta", 10, False)])
        self.run_step([fact("w1")])
        self.assertEqual(self.swaps(), ["swap beta"])

    def test_the_session_share_counts_too(self):
        self.usage([account("alpha", 40, True, session=99), account("beta", 10, False)])
        self.run_step([fact("w1")])
        self.assertEqual(self.swaps(), ["swap beta"])

    def test_a_stale_reading_does_nothing(self):
        self.usage([account("alpha", 99, True, fetched=NOW - 3600), account("beta", 10, False)])
        self.run_step([fact("w1")])
        self.assertEqual(self.swaps(), [])

    def test_a_reading_from_before_the_last_swap_and_the_dwell_do_nothing(self):
        ro.save_state({"phase": "done", "lastSwapAt": NOW - 30})
        self.run_step([fact("w1")])  # fetched NOW-60: before the swap
        self.usage([account("alpha", 99, True, fetched=NOW - 5), account("beta", 10, False)])
        ro.save_state({"phase": "done", "lastSwapAt": NOW - 30})
        self.run_step([fact("w1")], t=NOW)  # newer reading, inside the dwell
        self.assertEqual(self.swaps(), [])
        self.run_step([fact("w1")], t=NOW + 4000)  # past the dwell; the cache is old, so read again
        self.assertEqual(self.swaps(), [])  # that reading is stale by now (fetched NOW-5, read at NOW+4000)

    def test_no_account_with_headroom_tells_route_once_and_swaps_nothing(self):
        self.usage([account("alpha", 99, True), account("beta", 98, False), account("gamma", 95, False)])
        self.run_step([fact("w1")])
        self.run_step([fact("w1")])
        self.assertEqual(self.swaps(), [])
        self.assertEqual(len(self.told), 1, self.told)
        self.assertIn("no other account has headroom", self.told[0][1])

    def test_macsubs_best_being_the_active_account_does_not_hold_the_kit(self):
        self.usage([account("alpha", 98, True), account("beta", 10, False)], best="alpha")
        self.run_step([fact("w1")])
        self.assertEqual(self.swaps(), ["swap beta"])
        self.assertNotIn("swap --best", " ".join(self.calls()))

    def test_off_reads_nothing(self):
        self.setting('account_rollover = "off"\naccount_dialog = "copy"\n')
        self.run_step([fact("w1")])
        self.assertEqual(self.calls(), [])


class Pick(unittest.TestCase):
    def test_soonest_reset_with_headroom_wins_then_most_left(self):
        r = ro.normalize({"accounts": [account("alpha", 98, True), account("beta", 10, False, resets=NOW + 6 * DAY),
                                       account("gamma", 60, False, resets=NOW + DAY),
                                       account("delta", 95, False, resets=NOW + 3600)]}, NOW)
        self.assertEqual(ro.pick(r, 98)[0], "gamma")  # delta has under 10% of its week left
        self.assertNotIn("email", json.dumps(r))
        self.assertNotIn("example.com", json.dumps(r))

    def test_a_week_past_its_reset_counts_as_new(self):
        r = ro.normalize({"accounts": [account("alpha", 98, True), account("beta", 99, False, resets=NOW - 10)]}, NOW)
        self.assertEqual(ro.pick(r, 98)[0], "beta")


class Preconditions(Steps):
    def test_account_dialog_off_stops_it_with_one_message(self):
        self.setting('account_rollover = "on"\n')
        self.run_step([fact("w1")])
        self.run_step([fact("w1")])
        self.assertEqual(self.swaps(), [])
        self.assertEqual(len(self.told), 1)
        self.assertIn("account_dialog", self.told[0][1])

    def test_dry_run_logs_the_plan_once_and_swaps_nothing(self):
        self.setting('account_rollover = "dry-run"\naccount_dialog = "copy"\n')
        self.run_step([fact("w1"), fact("ROUTE", "route")])
        self.run_step([fact("w1"), fact("ROUTE", "route")])
        self.assertEqual(self.swaps(), [])
        self.assertEqual(len(self.told), 1)
        self.assertIn("would swap to beta", self.told[0][1])
        with open(os.path.join(self.state, "account-rollover", "lanes.jsonl")) as f:
            rows = [json.loads(x) for x in f]
        self.assertEqual(len(rows), 1)
        self.assertTrue(rows[0]["dryRun"])


class Drain(Steps):
    def test_an_open_turn_holds_the_swap(self):
        st = self.run_step([fact("w1", turn=True), fact("w2")])
        self.assertEqual((st["phase"], self.swaps()), ("drain", []))
        self.assertTrue(any("waiting on 1 open turn" in x for x in self.out), self.out)
        self.run_step([fact("w1"), fact("w2")], t=NOW + 120)
        self.assertEqual(self.swaps(), ["swap beta"])

    def test_the_drain_bound_swaps_anyway_and_names_the_cut_turn(self):
        self.run_step([fact("w1", turn=True)])
        st = self.run_step([fact("w1", turn=True)], t=NOW + 601)
        self.assertEqual(self.swaps(), ["swap beta"])
        self.assertEqual(st["cutTurns"], ["w1"])

    def test_the_hard_cap_cuts_the_drain_short(self):
        self.usage([account("alpha", 99.6, True), account("beta", 10, False)])
        self.run_step([fact("w1", turn=True)])
        self.assertEqual(self.swaps(), ["swap beta"])

    def test_a_token_that_wont_refresh_goes_to_auth_and_swaps_nothing(self):
        open(os.path.join(self.mac, "refresh-fails"), "w").close()
        st = self.run_step([fact("w1")])
        self.assertEqual((self.swaps(), st["phase"]), ([], "idle"))
        self.assertIn("auth ask --what", self.log("fleet"))
        self.assertIn("refresh beta", self.calls())

    def test_the_swap_never_reaches_a_browser(self):
        seen = []
        real = ro._macsub

        def spy(args, timeout=ro.TIMEOUT, env=None):
            seen.append((args[0], (env or {}).get("CDP_BASE")))
            return real(args, timeout, env)
        with mock.patch.object(ro, "_macsub", spy):
            self.run_step([fact("w1")])
        self.assertIn(("swap", ro.CLOSED_PORT), seen)

    def test_a_swap_by_someone_else_to_the_target_skips_the_swap_and_moves(self):
        self.run_step([fact("w1", turn=True)])
        self.usage([account("alpha", 98, False), account("beta", 1, True)])
        st = self.run_step([fact("w1", turn=True)], t=NOW + 30)
        self.assertEqual((st["phase"], self.swaps()), ("moving", []))

    def test_a_swap_by_someone_else_to_a_third_account_stops_the_rollover(self):
        self.usage([account("alpha", 98, True), account("beta", 10, False), account("gamma", 50, False)])
        self.run_step([fact("w1", turn=True)])
        self.usage([account("alpha", 98, False), account("beta", 10, False), account("gamma", 50, True)])
        st = self.run_step([fact("w1")], t=NOW + 30)
        self.assertEqual((st["phase"], self.swaps()), ("idle", []))
        self.assertIn("the login moved to gamma", self.told[-1][1])

    def test_a_failed_swap_tells_route(self):
        open(os.path.join(self.mac, "swap-fails"), "w").close()
        st = self.run_step([fact("w1")])
        self.assertEqual(st["phase"], "idle")
        self.assertIn("macsub swap beta failed", self.told[0][1])


class Move(Steps):
    FACTS = [fact("DECIDE", "decide"), fact("ROUTE", "route"), fact("AUTH", "auth"), fact("w2", turn=True),
             fact("w1"), fact("x9", cli="codex")]

    def test_the_order_is_idle_workers_busy_workers_desks_route_decide(self):
        self.assertEqual(ro.order(self.FACTS), [("w1", "idle workers"), ("w2", "busy workers"), ("AUTH", "desks"),
                                                ("ROUTE", "ROUTE"), ("DECIDE", "DECIDE")])

    def test_moving_waits_for_the_busy_worker_before_the_desks(self):
        facts = [dict(f) for f in self.FACTS]
        ro.save_state({"phase": "drain", "target": "beta", "source": "alpha", "drainAt": NOW - 700, "episode": "e"})
        st = self.run_step(facts)  # past the drain bound: swap
        self.assertEqual(st["phase"], "moving")
        self.assertTrue(ro.holds("AUTH") and ro.holds("DECIDE"))
        st = self.run_step(facts, t=NOW + 10, handle=lambda n: "copied (a -> b)")
        self.assertEqual([n for n, _ in self.handled], ["w1"])  # w2 is still in its turn, so no desk yet
        self.assertFalse(ro.holds("w1"))
        self.assertTrue(ro.holds("AUTH"))
        for f in facts:
            f["turnOpen"] = False
        st = self.run_step(facts, t=NOW + 20, handle=lambda n: "copied (a -> b)")
        self.assertEqual([n for n, _ in self.handled], ["w1", "w2", "AUTH", "ROUTE", "DECIDE"])
        self.assertEqual({m for _, m in self.handled}, {"copy"})
        self.assertEqual(st["phase"], "done")
        self.assertFalse(ro.holds("DECIDE"))
        self.assertIn("rolled over alpha -> beta", self.told[-1][1])
        with open(os.path.join(self.state, "account-rollover", "lanes.jsonl")) as f:
            lanes = [json.loads(x).get("lane") for x in f]
        self.assertEqual([x for x in lanes if x], ["w1", "w2", "AUTH", "ROUTE", "DECIDE"])

    def test_a_lane_whose_command_runs_holds_back_only_itself(self):  # issue #1124
        import fleet_account_dialog as ad
        ro.save_state({"phase": "moving", "target": "beta", "source": "alpha", "swappedAt": NOW, "done": {},
                       "order": [["w1", "idle workers"], ["AUTH", "desks"], ["DECIDE", "DECIDE"]]})
        facts, runs = [fact("w1"), fact("AUTH", "auth"), fact("DECIDE", "decide")], [ad.COMMAND_RUNS + ", which Exit would end: x"]
        handle = lambda n: runs[0] if n == "w1" and runs else "fresh: new session"  # noqa: E731
        st = self.run_step(facts, t=NOW + 5, handle=handle)
        self.assertEqual(sorted(st["done"]), ["AUTH", "DECIDE"])
        self.assertEqual(st["phase"], "moving")
        self.assertTrue(ro.holds("w1", t=NOW + 6))
        runs.clear()
        st = self.run_step(facts, t=NOW + 10, handle=handle)
        self.assertEqual((sorted(st["done"]), st["phase"]), (["AUTH", "DECIDE", "w1"], "done"))

    def test_a_lane_with_no_dialog_is_released_to_move_on_its_next_turn(self):
        ro.save_state({"phase": "moving", "target": "beta", "source": "alpha", "swappedAt": NOW, "order": [["w1", "idle workers"]],
                       "done": {}})
        st = self.run_step([fact("w1")], t=NOW + 5)
        self.assertEqual(st["done"]["w1"], "released: moves on its next turn")

    def test_the_move_bound_lifts_every_hold(self):
        ro.save_state({"phase": "moving", "target": "beta", "source": "alpha", "swappedAt": NOW,
                       "order": [["w2", "busy workers"], ["DECIDE", "DECIDE"]], "done": {}})
        self.assertTrue(ro.holds("DECIDE", t=NOW + 10))
        self.assertFalse(ro.holds("DECIDE", t=NOW + 1801))
        st = self.run_step([fact("w2", turn=True), fact("DECIDE", "decide")], t=NOW + 1801)
        self.assertEqual(st["phase"], "done")
        self.assertEqual(self.handled, [])
        self.assertIn("move bound", self.told[-1][1])

    def test_turning_it_off_lifts_the_holds(self):
        ro.save_state({"phase": "moving", "swappedAt": NOW, "order": [["DECIDE", "DECIDE"]], "done": {}})
        self.setting('account_rollover = "off"\naccount_dialog = "copy"\n')
        self.hooks([fact("DECIDE", "decide")])
        self.assertFalse(ro.holds("DECIDE"))

    def test_dry_run_set_during_a_drain_ends_it(self):
        self.usage([account("alpha", 98, True), account("beta", 10, False)])
        self.assertEqual(self.run_step([fact("w1", turn=True)])["phase"], "drain", "control: a drain is running")
        self.setting('account_rollover = "dry-run"\naccount_dialog = "copy"\n')
        self.run_step([fact("w1")], t=NOW + 60)
        st = self.run_step([fact("w1")], t=NOW + 120)
        self.assertEqual((self.swaps(), st["phase"], ro.holds("w1", t=NOW + 121)), ([], "idle", False))

    def test_dry_run_set_after_the_swap_ends_the_move(self):
        facts = [fact("w1"), fact("DECIDE", "decide")]
        moving = {"phase": "moving", "target": "beta", "source": "alpha", "swappedAt": NOW, "done": {},
                  "order": [["w1", "idle workers"], ["DECIDE", "DECIDE"]]}
        for mode, handled, phase in (("on", ["w1", "DECIDE"], "done"), ("dry-run", [], "idle")):  # "on" is the control
            with self.subTest(mode):
                self.setting('account_rollover = "%s"\naccount_dialog = "copy"\n' % mode)
                self.handled.clear()
                ro.save_state(json.loads(json.dumps(moving)))
                self.assertTrue(ro.holds("w1", t=NOW + 4) and ro.holds("DECIDE", t=NOW + 4))
                st = self.run_step(facts, t=NOW + 5, handle=lambda n: "copied (a -> b)")
                self.assertEqual(([n for n, _ in self.handled], st["phase"]), (handled, phase))
                self.assertFalse(ro.holds("w1", t=NOW + 6) or ro.holds("DECIDE", t=NOW + 6))

    def test_the_account_dialog_watcher_skips_a_held_lane(self):
        import fleet_account_dialog as ad
        ro.save_state({"phase": "moving", "swappedAt": NOW, "order": [["DECIDE", "DECIDE"]], "done": {}})
        with mock.patch.object(ad, "entry_of", return_value=({}, "sid", "%1")), \
                mock.patch.object(ad, "handle", side_effect=AssertionError("pressed a held lane")):
            self.assertEqual(ad._watch_lane("DECIDE"), "none")


class Unread(Steps):
    """Issue: macsub exits 2, with the whole list, when one account could not be read live."""

    def asks(self):
        return [x for x in self.log("fleet").splitlines() if x.startswith("auth ask")]

    def test_an_expired_spare_does_not_stop_the_rollover(self):
        self.usage([account("alpha", 98, True), unread("beta", weekly=1), account("gamma", 50, False)])
        self.run_step([fact("w1")])
        self.run_step([fact("w1")])
        self.assertEqual(self.swaps(), ["swap gamma"])

    def test_only_an_expired_spare_no_swap_one_ask_and_the_reason(self):
        self.usage([account("alpha", 99, True), unread("beta", weekly=1)])
        for _ in range(4):
            self.run_step([fact("w1")])
        self.assertEqual(self.swaps(), [])
        self.assertEqual(len(self.asks()), 1, self.asks())
        self.assertIn("beta", self.asks()[0])
        self.assertEqual(len(self.told), 1, self.told)
        self.assertIn("beta: its sign-in expired", self.told[0][1])
        for verb in ("status", "plan"):
            self.assertIn("beta: its sign-in expired", self.cli(verb), verb)

    def test_under_the_threshold_the_tick_says_once_that_no_spare_is_usable(self):
        self.usage([account("alpha", 50, True), unread("beta")])
        self.run_step([fact("w1")])
        self.run_step([fact("w1")])
        said = [x for x in self.out if "no spare account is usable: beta: its sign-in expired" in x]
        self.assertEqual(len(said), 1, self.out)
        self.assertEqual(len(self.asks()), 1)

    def test_asked_again_only_after_the_account_worked_in_between(self):
        dead = [account("alpha", 50, True), unread("beta")]
        self.usage(dead)
        self.run_step([])
        self.usage([account("alpha", 50, True), unread("beta", error="usage request failed (HTTP 429)")])
        self.run_step([], fresh=True)
        self.usage(dead)
        self.run_step([], fresh=True)
        self.assertEqual(len(self.asks()), 1, "a passing read failure is not the account working")
        self.usage([account("alpha", 50, True), account("beta", 10, False)])
        self.run_step([], fresh=True)
        self.usage(dead)
        self.run_step([], fresh=True)
        self.assertEqual(len(self.asks()), 2)

    def test_a_passing_read_failure_asks_nothing_and_is_no_target(self):
        for err in ("usage request failed (HTTP 429): rate limited", "token refresh failed: fetch failed: ETIMEDOUT"):
            self.usage([account("alpha", 99, True), unread("beta", error=err, weekly=1)])
            self.run_step([], fresh=True)
        self.assertEqual((self.swaps(), self.asks()), ([], []))

    def test_a_401_from_the_usage_endpoint_is_an_expired_sign_in(self):
        self.usage([account("alpha", 50, True), unread("beta", error="usage request failed (HTTP 401)")])
        self.run_step([])
        self.assertEqual(len(self.asks()), 1)

    def test_active_account_expired_starts_no_swap(self):
        self.usage([unread("alpha", True, weekly=99), account("beta", 10, False)])
        self.run_step([fact("w1")])
        self.run_step([fact("w1")])
        self.assertEqual(self.swaps(), [])
        self.assertEqual(len(self.asks()), 1)
        self.assertIn("alpha", self.asks()[0])
        for verb in ("status", "plan"):
            self.assertIn("alpha (its sign-in expired)", self.cli(verb), verb)

    def test_an_unread_account_is_never_empty_or_full(self):
        r = ro.normalize({"accounts": [account("alpha", 98, True), unread("beta", weekly=1), unread("gamma", weekly=100),
                                       unread("delta")]}, NOW)
        for n in ("beta", "gamma", "delta"):
            a = r["accounts"][n]
            self.assertEqual((a["used"], a["left"], a["weekly"], a["session"]), (None, None, None, None), n)
        self.assertIsNone(ro.pick(r, 98)[0])
        self.assertNotIn("example.com", json.dumps(r))

    def test_old_numbers_are_no_target(self):
        self.usage([account("alpha", 99, True), account("beta", 1, False, fetched=NOW - 3600),
                    account("gamma", 50, False)])
        self.run_step([])
        self.assertEqual(self.swaps(), ["swap gamma"])

    def test_other_exit_codes_and_broken_json_are_failed_reads(self):
        two = [account("alpha", 98, True), account("beta", 10, False)]
        for name, text, accounts in (("usage-rc", "1", two), ("usage-rc", "3", two), ("usage-cut", "", two),
                                     ("usage-rc", "2", [])):
            self.usage(accounts, best="alpha")
            path = os.path.join(self.mac, name)
            with open(path, "w") as f:
                f.write(text)
            r, why = ro.reading(fresh=True)
            self.assertIsNone(r, (name, text))
            self.assertIn("macsub usage --json", why)
            self.assertIn("rc=%s" % (text or "0"), why)
            self.run_step([])
            self.assertEqual(self.swaps(), [])
            self.assertIn("no swap: macsub usage --json", self.cli("status"))
            os.remove(path)
        self.usage(two)
        self.assertTrue(ro.reading(fresh=True)[0])
        self.assertNotIn("no swap", self.cli("status"))

    def test_the_cache_of_a_warned_read_holds_no_address_and_keeps_the_reason(self):
        self.usage([account("alpha", 50, True), unread("beta", error=GONE + " for beta@example.com", weekly=1)])
        self.assertTrue(ro.reading()[0])
        with open(os.path.join(self.state, "account-rollover", "usage.json")) as f:
            text = f.read()
        self.assertNotIn("example.com", text)
        self.assertEqual(ro.reading()[0]["accounts"]["beta"]["bad"], "expired")

    def test_a_target_that_expires_during_the_drain_is_not_swapped_to(self):
        self.usage([account("alpha", 98, True), account("beta", 10, False)])
        self.run_step([fact("w1", turn=True)])
        self.usage([account("alpha", 98, True), unread("beta")])
        self.run_step([fact("w1")])
        self.assertEqual(self.swaps(), [])
        self.assertEqual(len(self.asks()), 1)

    def test_a_failed_refresh_asks_once_over_many_ticks(self):
        open(os.path.join(self.mac, "refresh-fails"), "w").close()
        for _ in range(8):
            self.run_step([], fresh=True)
        self.assertEqual((self.swaps(), len(self.asks())), ([], 1))

    def test_a_slow_ask_is_left_running_and_not_filed_again(self):
        import fleet_account_rollover as ro
        done = os.path.join(self.tmp, "done")
        with open(os.path.join(self.tmp, "fleet"), "w") as f:
            f.write('#!/bin/sh\nsleep 1\n: > "%s"\n' % done)
        self.assertEqual(ro._fleet(["auth", "ask"], timeout=0.1), 124)
        deadline = time.time() + 30
        while not os.path.exists(done) and time.time() < deadline:
            time.sleep(0.05)
        self.assertTrue(os.path.exists(done), "the slow call was killed")
        self.usage([account("alpha", 50, True), unread("beta")])
        with mock.patch.object(ro, "_fleet", return_value=124) as ask:
            self.run_step([])
            self.run_step([], fresh=True)
        self.assertEqual(ask.call_count, 1)

    def test_a_passing_failure_is_read_again_at_the_next_tick(self):
        busy = [fact("w1", turn=True)]
        limited = unread("alpha", True, error="usage request failed (HTTP 429)")
        self.usage([limited, account("beta", 10, False)])
        self.run_step([])
        self.usage([account("alpha", 99, True), account("beta", 10, False)])
        self.run_step([], t=NOW + 30)
        self.assertEqual(self.calls().count("usage --json"), 1, "not every caller reads again at once")
        self.run_step(busy, t=NOW + 60)
        self.usage([account("alpha", 99, True), unread("beta", error="usage request failed (HTTP 429)")])
        self.assertEqual(self.run_step([], t=NOW + 120)["phase"], "drain", "no other spare: the drain waits")
        self.assertEqual(self.swaps(), [])
        self.usage([account("alpha", 99, True), account("beta", 10, False)])
        self.run_step([], t=NOW + 180)
        self.assertEqual(self.swaps(), ["swap beta"])

    def test_a_drain_leaves_an_unreadable_target_for_another_spare(self):
        limited = unread("beta", error="usage request failed (HTTP 429)")
        gamma = account("gamma", 50, False)
        self.usage([account("alpha", 98, True), account("beta", 10, False, resets=NOW + DAY), gamma])
        self.run_step([fact("w1", turn=True)])
        self.usage([account("alpha", 98, True), limited, gamma])
        self.run_step([])
        self.run_step([], t=NOW + 60)
        self.assertEqual(self.swaps(), ["swap gamma"])

    def test_a_target_macsub_no_longer_lists_is_dropped(self):
        self.usage([account("alpha", 98, True), account("beta", 10, False)])
        self.run_step([fact("w1", turn=True)])
        self.usage([account("alpha", 98, True)])
        self.assertEqual(self.run_step([])["phase"], "idle")
        self.assertEqual(([c for c in self.calls() if c.startswith("refresh")], self.asks()), ([], []))

    def test_a_spare_that_keeps_failing_refresh_is_tried_after_the_others(self):
        fails = os.path.join(self.mac, "refresh-fails")
        open(fails, "w").close()
        beta = account("beta", 10, False, resets=NOW + DAY)
        broken = unread("delta", error="usage request failed (HTTP 403)")
        self.usage([account("alpha", 99, True), beta, broken])
        self.run_step([], fresh=True)
        os.remove(fails)
        self.usage([account("alpha", 99, True), beta, broken, account("gamma", 50, False)])
        self.run_step([], fresh=True, t=NOW + 60)
        self.assertEqual(self.swaps(), ["swap gamma"])

    def test_dry_run_asks_nothing_during_a_drain(self):
        self.usage([account("alpha", 98, True), account("beta", 10, False)])
        self.run_step([fact("w1", turn=True)])
        self.setting('account_rollover = "dry-run"\naccount_dialog = "copy"\n')
        self.usage([account("alpha", 98, True), account("beta", 10, False), unread("delta")])
        self.run_step([fact("w1", turn=True)])
        self.assertEqual(self.asks(), [])

    def test_two_failed_spares_take_turns_and_old_failures_stop_counting(self):
        fails = os.path.join(self.mac, "refresh-fails")
        beta = account("beta", 10, False, resets=NOW + DAY)
        gamma = account("gamma", 50, False, resets=NOW + 6 * DAY)
        open(fails, "w").close()
        for n, spare in enumerate((beta, gamma)):
            self.usage([account("alpha", 99, True), spare])
            self.run_step([], fresh=True, t=NOW + n * 60)
        os.remove(fails)
        self.usage([account("alpha", 99, True), beta, gamma])
        self.run_step([], fresh=True, t=NOW + 120)
        self.assertEqual(self.swaps(), ["swap beta"], "the one that failed longest ago is tried first")

    def test_a_day_old_failed_refresh_does_not_move_a_spare_back(self):
        fails = os.path.join(self.mac, "refresh-fails")
        open(fails, "w").close()
        beta = account("beta", 10, False, resets=NOW + 3 * DAY)
        self.usage([account("alpha", 99, True), beta])
        self.run_step([], fresh=True)
        os.remove(fails)
        later = NOW + DAY + 60
        self.usage([account("alpha", 99, True, fetched=later),
                    account("beta", 10, False, fetched=later, resets=NOW + 3 * DAY),
                    account("gamma", 50, False, fetched=later, resets=NOW + 6 * DAY)])
        self.run_step([], fresh=True, t=later)
        self.assertEqual(self.swaps(), ["swap beta"])

    def test_dry_run_sees_a_spare_that_reads_live_again(self):
        open(os.path.join(self.mac, "refresh-fails"), "w").close()
        self.usage([account("alpha", 99, True), account("beta", 10, False)])
        self.run_step([], fresh=True)
        self.setting('account_rollover = "dry-run"\naccount_dialog = "copy"\n')
        self.run_step([], fresh=True, t=NOW + 400)
        self.assertIn("would swap to beta", self.told[-1][1])

    def test_a_second_failed_refresh_does_not_say_auth_was_asked_again(self):
        open(os.path.join(self.mac, "refresh-fails"), "w").close()
        self.usage([account("alpha", 99, True), account("beta", 10, False)])
        self.run_step([], fresh=True)
        os.remove(os.path.join(self.state, "account-rollover", "state.json"))  # a later episode
        self.run_step([], fresh=True, t=NOW + 400)
        self.assertEqual(len(self.asks()), 1)
        self.assertIn("AUTH was asked before", self.told[-1][1])

    def test_no_swap_in_the_drain_without_the_active_accounts_numbers(self):
        self.usage([account("alpha", 98, True), account("beta", 10, False)])
        self.run_step([fact("w1", turn=True)])
        for accounts in ([unread("alpha", True), account("beta", 10, False)],
                         [unread("alpha", True, error="usage request failed (HTTP 429)"), account("beta", 10, False)]):
            self.usage(accounts)
            self.assertEqual(self.run_step([fact("w1")])["phase"], "drain")
        with open(os.path.join(self.mac, "usage-rc"), "w") as f:
            f.write("1")
        self.assertEqual(self.run_step([fact("w1")])["phase"], "drain")
        self.assertEqual(self.swaps(), [])
        self.assertEqual(self.run_step([fact("w1")], t=NOW + 700)["phase"], "idle", "not for ever")
        self.assertEqual(self.swaps(), [])

    def test_a_target_that_fills_up_during_the_drain_is_not_swapped_to(self):
        self.usage([account("alpha", 98, True), account("beta", 10, False)])
        self.run_step([fact("w1", turn=True)])
        self.usage([account("alpha", 98, True), account("beta", 100, False)])
        self.run_step([fact("w1")])
        self.assertEqual(self.swaps(), [])

    def test_a_failed_refresh_leaves_the_spare_out_until_it_reads_live_again(self):
        fails = os.path.join(self.mac, "refresh-fails")
        open(fails, "w").close()
        both = [account("alpha", 99, True), account("beta", 10, False, resets=NOW + DAY), account("gamma", 50, False)]
        self.usage(both[:2])
        self.run_step([], fresh=True)
        self.assertEqual(len(self.asks()), 1)
        os.remove(fails)
        self.usage(both)
        self.run_step([], fresh=True)
        self.assertEqual(self.swaps(), ["swap gamma"], "the good spare is used")

    def test_a_later_expiry_is_asked_about_after_a_failed_refresh(self):
        fails = os.path.join(self.mac, "refresh-fails")
        open(fails, "w").close()
        self.usage([account("alpha", 99, True), account("beta", 10, False)])
        self.run_step([], fresh=True)
        self.run_step([], fresh=True, t=NOW + 400)  # read live again: tried again, fails again, no second ask
        self.run_step([], fresh=True, t=NOW + 500)
        self.assertEqual(len(self.asks()), 1)
        self.usage([account("alpha", 99, True), unread("beta")])
        self.run_step([], fresh=True, t=NOW + 600)
        self.assertEqual(len(self.asks()), 2, "it read live in between, so this is a new expiry")

    def test_a_changed_reason_is_said_again(self):
        self.usage([account("alpha", 99, True), account("beta", 100, False)])
        self.run_step([])
        self.usage([account("alpha", 99, True), unread("beta")])
        self.run_step([], fresh=True)
        self.assertTrue([x for x in self.out if "beta: its sign-in expired" in x and "asked AUTH" not in x], self.out)

    def test_run_does_nothing_while_a_tick_holds_the_hooks_lock(self):
        import fleet_tick_hooks
        with fleet_tick_hooks._lock():
            self.assertIn("nothing done", self.cli("run"))
        self.assertEqual(self.calls(), [])

    def test_dry_run_asks_nothing(self):
        self.setting('account_rollover = "dry-run"\naccount_dialog = "copy"\n')
        self.usage([account("alpha", 99, True), unread("beta")])
        self.run_step([])
        self.assertEqual(self.asks(), [])

    def test_two_ticks_at_once_give_one_ask(self):
        with open(os.path.join(self.tmp, "fleet"), "w") as f:  # slow, so the two runs overlap
            f.write('#!/bin/sh\nprintf "%%s\\n" "$*" >> "%s"\nsleep 1\n' % os.path.join(self.tmp, "fleet.log"))
        self.usage([account("alpha", 50, True), unread("beta")])
        env = dict(os.environ, FLEET_ROLLOVER_FACTS=os.path.join(self.tmp, "facts.json"))
        with open(env["FLEET_ROLLOVER_FACTS"], "w") as f:
            f.write("[]")
        ps = [subprocess.Popen([sys.executable, os.path.join(ROOT, "lib", "fleet_account_rollover.py"), "run"], env=env,
                               stdout=subprocess.DEVNULL) for _ in range(2)]
        self.assertEqual([p.wait(timeout=60) for p in ps], [0, 0])
        self.assertEqual(len(self.asks()), 1, self.asks())

    def test_auth_not_running_the_ask_waits_in_its_inbox_once(self):
        os.environ["FLEET_ROLLOVER_FLEET"] = ""  # the real bin/fleet, on this test's own state: no AUTH lane in it
        self.usage([account("alpha", 50, True), unread("beta")])
        with mock.patch.dict(os.environ, {"FLEET_TMUX_SOCKET": "rollover-test-%d" % os.getpid()}):
            os.environ.pop("TMUX", None)
            for _ in range(3):
                self.run_step([], fresh=True)
        with open(os.path.join(self.state, "auth", "auth-log.jsonl")) as f:
            rows = [json.loads(x) for x in f]
        self.assertEqual([r["event"] for r in rows], ["requested"], rows)

    def run_step(self, facts, fresh=False, t=NOW):
        if fresh:
            try:
                os.remove(os.path.join(self.state, "account-rollover", "usage.json"))
            except OSError:
                pass
        return super().run_step(facts, t=t)

    def cli(self, verb):
        buf = io.StringIO()
        with redirect_stdout(buf), mock.patch.object(ro, "tick_facts", return_value=[]):
            self.assertEqual(ro.main([verb]), 0)
        return buf.getvalue()


class Cli(Box):
    def fleet(self, *args, role=None):
        env = dict(os.environ, FLEET_ROLLOVER_FACTS=os.path.join(self.tmp, "facts.json"))
        env.pop("FLEET_ROLE", None)
        if role:
            env["FLEET_ROLE"] = role
        with open(env["FLEET_ROLLOVER_FACTS"], "w") as f:
            json.dump([fact("DECIDE", "decide"), fact("w1"), fact("ROUTE", "route")], f)
        return subprocess.run([os.path.join(ROOT, "bin", "fleet"), "account-rollover"] + list(args), env=env,
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE, universal_newlines=True, timeout=60)

    def test_a_leading_double_dash_does_not_get_a_worker_past_the_run_check(self):
        p = self.fleet("--", "run", "--once", role="worker")
        self.assertNotEqual(p.returncode, 0)
        self.assertIn("takes no leading --", p.stderr)
        self.assertEqual(self.calls(), [])

    def test_plan_shows_the_target_and_the_order_and_swaps_nothing(self):
        p = self.fleet("plan", "--json")
        self.assertEqual(p.returncode, 0, p.stderr)
        d = json.loads(p.stdout)
        self.assertEqual((d["trigger"], d["target"], [x["name"] for x in d["lanes"]]),
                         (True, "beta", ["w1", "ROUTE", "DECIDE"]))
        self.assertEqual([c for c in self.calls() if not c.startswith(("usage", "watch"))], [])
        self.assertNotIn("example.com", p.stdout)

    def test_plan_at_a_lower_threshold_and_from_a_file(self):
        self.usage([account("alpha", 50, True), account("beta", 10, False)])
        self.assertFalse(json.loads(self.fleet("plan", "--json").stdout)["trigger"])
        self.assertTrue(json.loads(self.fleet("plan", "--json", "--at", "50").stdout)["trigger"])
        f = os.path.join(self.tmp, "u.json")
        with open(f, "w") as fh:
            json.dump({"accounts": [account("alpha", 99, True), account("beta", 1, False)]}, fh)
        self.assertTrue(json.loads(self.fleet("plan", "--json", "--usage-file", f).stdout)["trigger"])

    def test_plan_warns_when_macsubs_own_watcher_is_on(self):
        open(os.path.join(self.mac, "watch-on"), "w").close()
        p = self.fleet("plan")
        self.assertIn("WARN macsub's own watcher is on", p.stdout)


    def test_a_macsub_that_leaves_via_the_fleet_gets_no_warning(self):
        with open(os.path.join(self.mac, "watch.json"), "w") as f:
            json.dump({"enabled": True, "loaded": True, "leaveVia": "fleet", "leaveAt": 98}, f)
        self.assertNotIn("WARN macsub", self.fleet("plan").stdout)
        with open(os.path.join(self.mac, "watch.json"), "w") as f:
            json.dump({"enabled": True, "loaded": True, "leaveVia": "self", "leaveAt": 98}, f)
        self.assertIn("WARN macsub's own watcher is on", self.fleet("plan").stdout)

    def test_run_is_for_route_and_the_human(self):
        p = self.fleet("run", role="worker")
        self.assertNotEqual(p.returncode, 0)
        self.assertEqual(self.swaps(), [])

    def swaps(self):
        return [c for c in self.calls() if c.startswith("swap")]


class Roles(Box):
    def test_the_keys_and_their_checks(self):
        self.setting('account_rollover = "dry-run"\naccount_rollover_at = 95\n')
        s = fleet_roles.load(warn=False)[0]
        self.assertEqual((s["account_rollover"], s["account_rollover_at"]), ("dry-run", 95))
        for bad in ('account_rollover = "yes"\n', 'account_rollover_at = 40\n', 'account_rollover_at = "98"\n'):
            self.setting(bad)
            p = subprocess.run([os.path.join(ROOT, "bin", "fleet"), "roles", "check"], stdout=subprocess.PIPE,
                               stderr=subprocess.STDOUT, universal_newlines=True, timeout=60)
            self.assertNotEqual(p.returncode, 0, bad)
            self.assertIn("account_rollover", p.stdout)
        self.setting("")
        self.assertEqual(ro.settings(), ("off", 98))


if __name__ == "__main__":
    unittest.main()

"""Issue #686: the info pane's view 5 lists every subscription the box depends on, one Claude weekly reader for the
quota line, the WEEK row and header line 1, and a reading from before the reset shows as stale, never as left.

Made-up lanes, sessions and a stand-in `ach` in a mktemp home (test/test_burn_pane.py's fixtures); the pane is built in
process with the env pointed there. Nothing reads the host's home, tmux server or fleet state. No account name or
address from a real box: the vault's names are made up, one of them shaped like an address so the test can check it
is never printed.

Run: python3 -m unittest test/test_info_usage_subs.py
"""
import json
import os
import stat
import sys
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
LIB = os.path.join(os.path.dirname(HERE), "lib")
for p in (LIB, HERE):
    if p not in sys.path:
        sys.path.insert(0, p)

import test_burn_pane as tbp  # noqa: E402

NOW = tbp.NOW
DAY = 86400


class View5:
    """Build the info pane in process over the fixture and read view 5's rows, the header and the details."""

    def ach(self, rows):
        path = self.put(os.path.join(self.dir, "bin", "ach"), "#!/bin/sh\ncat <<'EOF'\n%s\nEOF\n" % json.dumps(rows))
        os.chmod(path, os.stat(path).st_mode | stat.S_IXUSR)
        return path

    def view5(self, width=100, **env):
        self.write_roster()
        old = dict(os.environ)
        self.addCleanup(lambda: (os.environ.clear(), os.environ.update(old)))
        os.environ.clear()
        os.environ.update(self.env(**env))
        sys.modules["fleet_burn_extra"] = None
        import fleet_burn_pane as bp
        import fleet_info_views as V
        ui = V.UI(bp.ASCII)
        m = ui.build(NOW)
        view = next(v for v in ui.views if v.name == "usage")
        lines = [str(x) for x in view.list_lines(m, width, None)]
        head = V.header_lines(V.header_of(m), width, m.get("on"))
        self.m, self.V, self.view = m, V, view
        return lines, head

    def sub(self, lines, name):
        got = [x for x in lines if x.startswith("  %-20s " % name)]
        self.assertEqual(len(got), 1, "\n".join(lines))
        return got[0]

    def detail(self, sel):
        return "\n".join(self.view.detail_lines(self.m, sel, 100))


class EveryCli(View5, tbp.Proxied):
    """A box with proxied Claude desks and lanes, a stale codex reading, a live and a parked Kiro lane, an opencode
    lane on a provider and an agy lane; roles.toml makes codex the worker CLI."""

    def build(self):
        super().build()
        self.lane("kiro-old-686", "k2", cli="kiro", status="parked")
        self.put(os.path.join(self.dir, "kiro", "sessions", "ws", "k2", "messages.jsonl"), json.dumps(
            {"id": "e2", "timestamp": tbp.iso(NOW - 3 * DAY), "payload": {"type": "usage_summary",
             "promptTurnSummaries": [{"unit": "credit", "unitPlural": "credits", "usage": 4.0}]}}) + "\n")
        self.lane("oc-686", "o1", cli="opencode", status="parked")
        self.put(os.path.join(self.dir, "roles.toml"),
                 'desks = ["ROUTE", "DECIDE", "AUTH"]\n[cli]\ndesks = "claude"\nworker = "codex"\n'
                 '[model.opencode]\nworker = "openrouter/test-model"\n')

    def test_one_row_per_cli_the_box_depends_on(self):
        lines, _ = self.view5()
        subs = [r["name"] for r in self.m["subs"]]
        self.assertEqual(subs, ["claude proxied", "codex", "kiro", "opencode openrouter", "agy"], lines)
        self.assertIn("SUBSCRIPTIONS  limit, used, left, reset, reading age", lines)
        self.assertEqual(self.sub(lines, "claude proxied"), "  %-20s no plan limit (proxied)" % "claude proxied")
        self.assertIn("[cli] worker", self.detail("sub:codex"))  # roles.toml alone puts codex on the list

    def test_one_failing_reader_blanks_only_its_own_row(self):  # issue #911: it was one sub:error row for all
        import fleet_usage_subs as subs
        real = subs.kiro_row

        def boom(*a, **k):
            raise KeyError("plan")
        subs.kiro_row = boom
        self.addCleanup(setattr, subs, "kiro_row", real)
        lines, _ = self.view5()
        self.assertEqual([r["name"] for r in self.m["subs"]],
                         ["claude proxied", "codex", "kiro", "opencode openrouter", "agy"], lines)
        kiro = next(r for r in self.m["subs"] if r["name"] == "kiro")
        self.assertEqual((kiro["id"], kiro["why"]), ("sub:kiro:error", "? (KeyError)"))
        self.assertEqual(self.sub(lines, "claude proxied"), "  %-20s no plan limit (proxied)" % "claude proxied")

    def test_no_reader_rows(self):
        lines, _ = self.view5()
        self.assertEqual(self.sub(lines, "opencode openrouter").rstrip(), "  %-20s no reader" % "opencode openrouter")
        self.assertEqual(self.sub(lines, "agy").rstrip(), "  %-20s no reader" % "agy")
        self.assertIn("limit  no reader", self.detail("sub:agy:agy"))

    def test_kiro_credits_also_from_a_parked_lane(self):
        lines, _ = self.view5()
        self.assertNotIn("kiro-old-686", [r["name"] for r in self.m["lanes"] + self.m["parked"]["lanes"]])
        row = self.sub(lines, "kiro")
        self.assertIn("no reading  used 1.5 credits 24h, 5.5 so far  left no reading  resets no reading  read 10m ago",
                      row)
        self.assertIn("kiro-old-686", self.detail("sub:kiro"))

    def test_a_reading_from_before_the_reset_is_stale_never_left(self):
        for width in (100, 44):
            lines, head = self.view5(width=width)
            week = [x for x in lines if x.startswith("WEEK codex")]
            self.assertEqual(len(week), 1, lines)
            self.assertTrue(week[0].startswith("WEEK codex  stale"), week[0])
            self.assertNotIn("left", week[0])
            self.assertNotIn("codex 60% left", head[0])
        lines, head = self.view5()
        self.assertIn("WEEK codex  stale: 40% used, read 50h ago, before the reset", lines)
        self.assertIn("codex stale", head[0])
        quota = [x for x in lines if x.startswith("  quota ")][0]
        self.assertIn("codex 7d stale (read 2d2h ago, before the reset)", quota)
        self.assertNotIn("codex 7d 40%", quota)
        row = self.sub(lines, "codex")
        self.assertIn("stale: 40% used, read 2d2h ago, before the reset", row)
        self.assertNotIn("left", row)

    def test_no_color_and_no_money(self):
        lines, head = self.view5(NO_COLOR="1")
        text = "\n".join(head + lines)
        self.assertNotIn("\x1b[", text)
        self.assertNotIn("$", text)
        self.assertNotIn("127.0.0.1", text)


class TwoReaders(View5, tbp.Base):
    """The quota line, the WEEK row, header line 1 and the Claude subscription row read one weekly reading."""

    def claude_rows(self, lines, head):
        week = [x for x in lines if x.startswith("WEEK claude")][0]
        quota = [x for x in lines if x.startswith("  quota ")][0]
        return week, quota, head[0], lambda: self.sub(lines, "claude main")  # after the WEEK and quota checks

    def vault(self, extra=None):
        v = os.path.join(self.dir, "vault")
        for n in ("main", "spare", "ops@example.invalid"):
            self.put(os.path.join(v, "accounts", n + ".json"), "{}")
        self.put(os.path.join(v, "config.json"), json.dumps({"activeAccount": "main"}))
        self.put(os.path.join(v, "usage.json"), json.dumps(extra or {
            "spare": {"weekly": {"pct": 31, "resetsAt": (NOW + 2 * DAY) * 1000}, "fetchedAt": (NOW - 120) * 1000},
            "ops@example.invalid": {"weekly": {"pct": 77, "resetsAt": (NOW - 3600) * 1000},
                                    "fetchedAt": (NOW - 2 * DAY) * 1000}}))
        return v

    def test_ach_only_reading_shows_on_the_week_row_too(self):
        ach = self.ach([{"agent": "claude", "available": True, "window": "7d", "usedPercent": 30,
                         "resetsAt": NOW + 2 * DAY, "observedAt": (NOW - 300) * 1000}])
        week, quota, head, row = self.claude_rows(*self.view5(FLEET_INFO_ACH=ach, FLEET_ACCOUNT_VAULT=self.vault()))
        self.assertRegex(week, r"^WEEK claude\s+\S+ 70% left$")
        self.assertIn("claude 7d 30% (2d0h)", quota)
        self.assertIn("claude 70% left", head)
        self.assertIn("7d plan  used 30%  left 70%  resets in 2d0h  read 5m ago", row())

    def test_a_newer_kit_reading_wins_over_ach_everywhere(self):
        p = self.put(os.path.join(self.state, "claude-limits.json"), json.dumps(
            {"rate_limits": {"seven_day": {"used_percentage": 50, "resets_at": NOW + 2 * DAY}}}))
        os.utime(p, (NOW - 60, NOW - 60))
        ach = self.ach([{"agent": "claude", "available": True, "window": "7d", "usedPercent": 30,
                         "resetsAt": NOW + 2 * DAY, "observedAt": (NOW - 3600) * 1000}])
        week, quota, head, row = self.claude_rows(*self.view5(FLEET_INFO_ACH=ach, FLEET_ACCOUNT_VAULT=self.vault()))
        self.assertRegex(week, r"^WEEK claude\s+\S+ 50% left$")
        self.assertIn("claude 7d 50% (2d0h)", quota)
        self.assertIn("claude 50% left", head)
        self.assertIn("used 50%  left 50%  resets in 2d0h  read 1m ago", row())  # a fresh kit reading has its age

    def test_a_fresh_codex_reading_has_limit_used_left_reset_and_age(self):
        p = {"type": "token_count", "rate_limits": {"primary": {"used_percent": 20.0, "window_minutes": 10080,
                                                                "resets_at": NOW + 3 * DAY}}}
        self.lane("cx-686", "c6", cli="codex", status="parked")
        self.put(os.path.join(self.codex, "sessions", "2026", "12", "01", "rollout-c6.jsonl"),
                 json.dumps({"type": "session_meta", "timestamp": tbp.iso(NOW - 900), "payload": {"id": "c6"}}) + "\n" +
                 json.dumps({"timestamp": tbp.iso(NOW - 600), "type": "event_msg", "payload": p}) + "\n")
        lines, head = self.view5()
        self.assertIn("7d plan  used 20%  left 80%  resets in 3d0h  read 10m ago", self.sub(lines, "codex"))
        self.assertIn("codex 80% left", head[0])

    def test_one_shot_text_and_json_read_the_same_weekly_reading(self):
        ach = self.ach([{"agent": "claude", "available": True, "window": "7d", "usedPercent": 30,
                         "resetsAt": NOW + 2 * DAY, "observedAt": (NOW - 300) * 1000}])
        d = json.loads(self.run_pane("--json", env={"FLEET_INFO_ACH": ach}))
        self.assertEqual(d["fleet"]["weekly"]["claude"]["leftPercent"], 70)
        self.assertEqual(d["pieces"]["fleet"]["quota"]["claude"]["7d"]["used"], 30)
        self.assertRegex(self.run_pane("--width", "100", env={"FLEET_INFO_ACH": ach}),
                         r"(?m)^WEEK claude\s+\S+ 70% left$")

    def test_vaulted_accounts_get_rows_and_an_address_is_never_printed(self):
        lines, head = self.view5(FLEET_ACCOUNT_VAULT=self.vault())
        self.assertIn("used 31%  left 69%  resets in 2d0h  read 2m ago", self.sub(lines, "claude spare"))
        stale = self.sub(lines, "claude account 2")  # sorted: main, the address, spare
        self.assertIn("stale: 77% used, read 2d0h ago, before the reset", stale)
        self.assertNotIn("left", stale)
        self.assertIn("used no reading", self.sub(lines, "claude main"))  # no reading anywhere for the active one
        self.assertNotIn("ops@example.invalid", "\n".join(lines + head + [self.detail("sub:claude:2")]))

    def test_an_active_account_named_by_its_address_is_never_printed(self):
        v = self.vault()
        self.put(os.path.join(v, "config.json"), json.dumps({"activeAccount": "ops@example.invalid"}))
        lines, head = self.view5(FLEET_ACCOUNT_VAULT=v)
        self.assertIn("  account   account 1", lines)
        self.assertNotIn("ops@example.invalid", "\n".join(lines + head + [self.detail("sub:claude")]))


# the fixture classes' own tests run in test_burn_pane.py, not again here
for _cls in (EveryCli, TwoReaders):
    for _n in dir(_cls):
        if _n.startswith("test_") and _n not in _cls.__dict__:
            setattr(_cls, _n, None)
del _cls, _n


if __name__ == "__main__":
    unittest.main()

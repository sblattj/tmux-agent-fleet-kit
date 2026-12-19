"""Issue #972 (part of #920): Claude weekly readings are tagged with the vault account whose weekly reset they match,
the readers take the active account's readings, and within one account and reset a later, lower reading is stale.

The status line payload names no account. An idle session repeats the rate limits of its last API response, so its
reading has the live reset but an older, lower percent; a session on another vaulted account has that account's reset.
"""
import json
import os
import subprocess
import sys
import time
import unittest
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
sys.path.insert(0, os.path.join(os.path.dirname(HERE), "lib"))
from test_burn import FLEET, NOW, Base, iso  # noqa: E402

A_RESET = NOW + 3 * 86400  # the active account's week
B_RESET = NOW + 6 * 86400 + 3600  # the standby account's week


class VaultBase(Base):
    def setUp(self):
        super().setUp()
        self.vault = os.path.join(self.dir, "vault")

    def env(self):
        e = super().env()
        e.pop("MACSUB_HOME", None)
        e["FLEET_ACCOUNT_VAULT"] = self.vault
        return e

    def make_vault(self, active="alpha", accounts=(("alpha", 90, A_RESET), ("beta", 10, B_RESET)), extra=None):
        os.makedirs(os.path.join(self.vault, "accounts"), exist_ok=True)
        usage = {}
        for name, pct, reset in accounts:
            with open(os.path.join(self.vault, "accounts", name + ".json"), "w") as f:
                json.dump({}, f)
            usage[name] = {"fetchedAt": int(NOW * 1000), "weekly": {"pct": pct, "resetsAt": int(reset * 1000)}}
        usage.update(extra or {})
        with open(os.path.join(self.vault, "usage.json"), "w") as f:
            json.dump(usage, f)
        with open(os.path.join(self.vault, "config.json"), "w") as f:
            json.dump({"activeAccount": active}, f)

    def history(self, rows):
        self.write(os.path.join(self.state, "burn-weekly.jsonl"), rows)

    @staticmethod
    def row(ago, used, reset, tag=None):
        r = {"account": "claude", "at": iso(NOW - ago), "usedPercent": used, "remainingPercent": 100 - used,
             "resetsAt": iso(reset)}
        if tag:
            r["vaultAccount"] = tag
        return r

    def cli(self, *args, data=None):
        with open(os.path.join(self.state, "roster.json"), "w") as f:
            json.dump(self.roster, f)
        p = subprocess.run([FLEET, "burn", *args], env=self.env(), input=data, capture_output=True, text=True,
                           timeout=30)
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        return p.stdout

    def saved(self):
        with open(os.path.join(self.state, "burn-weekly.jsonl")) as f:
            return [json.loads(x) for x in f if x.strip()]

    def statusline(self, used, reset):
        return json.dumps({"session_id": "s1", "rate_limits": {"seven_day": {"used_percentage": used,
                                                                              "resets_at": int(reset)}}})


class Record(VaultBase):
    def test_a_status_line_reading_is_tagged_with_the_account_whose_reset_it_matches(self):
        self.make_vault()
        self.cli("weekly", "record", "--account", "claude", data=self.statusline(12, B_RESET))
        self.cli("weekly", "record", "--account", "claude", data=self.statusline(91, A_RESET))
        self.assertEqual([r.get("vaultAccount") for r in self.saved()], ["beta", "alpha"])

    def test_no_vault_or_no_match_leaves_the_row_untagged(self):
        self.cli("weekly", "record", "--account", "claude", data=self.statusline(12, B_RESET))
        self.make_vault()
        self.cli("weekly", "record", "--account", "claude", data=self.statusline(13, NOW + 86400))
        self.assertEqual([r.get("vaultAccount") for r in self.saved()], [None, None])

    def test_an_address_is_never_kept_as_a_tag(self):
        self.make_vault(accounts=(("alpha", 90, A_RESET),),
                        extra={"someone@example.invalid": {"weekly": {"pct": 5, "resetsAt": int(B_RESET * 1000)}}})
        os.makedirs(os.path.join(self.vault, "accounts"), exist_ok=True)
        with open(os.path.join(self.vault, "accounts", "someone@example.invalid.json"), "w") as f:
            json.dump({}, f)
        self.cli("weekly", "record", "--account", "claude", data=self.statusline(6, B_RESET))
        with open(os.path.join(self.state, "burn-weekly.jsonl")) as f:
            body = f.read()
        self.assertNotIn("@", body)
        self.assertIsNone(self.saved()[0].get("vaultAccount"))

    def test_a_stale_lower_reading_of_the_same_account_and_reset_writes_no_row(self):
        self.make_vault()
        self.cli("weekly", "record", "--account", "claude", data=self.statusline(93, A_RESET))
        self.cli("weekly", "record", "--account", "claude", data=self.statusline(77, A_RESET))
        self.assertEqual([r["usedPercent"] for r in self.saved()], [93.0])
        with open(os.path.join(self.state, "claude-limits.json")) as f:
            self.assertEqual(json.load(f)["rate_limits"]["seven_day"]["used_percentage"], 93.0)


class Readers(VaultBase):
    def mixed(self):
        # the active account at 90 then 93, an idle session repeating its old 77, a standby session at 10
        self.history([self.row(7200, 90, A_RESET), self.row(3600, 93, A_RESET, "alpha"),
                      self.row(1800, 77, A_RESET), self.row(600, 10, B_RESET, "beta"),
                      self.row(300, 77, A_RESET, "alpha")])

    def test_fleet_burn_reads_the_active_account_and_never_goes_down(self):
        self.make_vault()
        self.mixed()
        a = self.burn()["account"]["claude"]
        self.assertEqual((a["usedPercent"], a["resetsAt"]), (93.0, time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(A_RESET))))
        self.assertEqual(a.get("vaultAccount"), "alpha")

    def test_weekly_history_is_the_active_account_without_stale_readings(self):
        self.make_vault()
        self.mixed()
        c = json.loads(self.cli("weekly", "--json"))["accounts"]["claude"]
        self.assertEqual(c["remainingPercent"], 7.0)
        self.assertEqual([r["usedPercent"] for r in c["history"]], [90.0, 93.0])
        self.assertEqual(c.get("vaultAccount"), "alpha")

    def test_the_fleet_estimate_reads_the_active_account(self):
        self.make_vault()
        self.mixed()
        env = self.env()
        with open(os.path.join(self.state, "roster.json"), "w") as f:
            json.dump(self.roster, f)
        with mock.patch.dict(os.environ, env, clear=True):
            import fleet_burn_extra
            fleet_burn_extra._TPP.clear()
            d = fleet_burn_extra.collect(NOW, self.state)
        self.assertEqual(d["_fleet"]["claude_weekly_share_left"], 7.0)

    def test_no_vault_still_never_goes_down_within_a_reset(self):
        self.history([self.row(7200, 90, A_RESET), self.row(3600, 93, A_RESET), self.row(300, 77, A_RESET)])
        self.assertEqual(self.burn()["account"]["claude"]["usedPercent"], 93.0)

    def test_a_new_week_starts_low_again(self):
        old = NOW - 3600
        self.history([self.row(7200, 95, old), self.row(600, 2, A_RESET)])
        self.assertEqual(self.burn()["account"]["claude"]["usedPercent"], 2.0)

    def test_a_new_week_the_vault_has_not_read_yet_is_read(self):
        self.make_vault(accounts=(("alpha", 95, NOW - 3600), ("beta", 10, B_RESET)))
        self.history([self.row(7200, 95, NOW - 3600), self.row(600, 2, NOW - 3600 + 7 * 86400)])
        a = self.burn()["account"]["claude"]
        self.assertEqual((a["usedPercent"], a.get("vaultAccount")), (2.0, "alpha"))

    def test_last_weeks_readings_stay_in_the_history(self):
        self.make_vault()
        last = A_RESET - 7 * 86400
        self.history([self.row(5 * 86400, 60, last), self.row(4 * 86400, 70, last), self.row(3600, 20, A_RESET)])
        c = json.loads(self.cli("weekly", "--json", "--all-history"))["accounts"]["claude"]
        self.assertEqual([r["usedPercent"] for r in c["history"]], [60.0, 70.0, 20.0])

    def test_a_swap_with_no_reading_of_the_new_account_shows_none_of_the_old(self):
        self.make_vault(active="beta")
        self.history([self.row(3600, 96, A_RESET, "alpha"), self.row(1800, 96, A_RESET)])
        self.assertIsNone(self.burn()["account"]["claude"]["usedPercent"])

    def test_an_account_with_no_known_reset_makes_no_match(self):
        self.make_vault()
        with open(os.path.join(self.vault, "accounts", "gamma.json"), "w") as f:
            json.dump({}, f)  # vaulted, but usage.json has no reading of it
        self.history([self.row(600, 10, B_RESET)])
        self.cli("weekly", "record", "--account", "claude", data=self.statusline(11, B_RESET))
        self.assertEqual([r.get("vaultAccount") for r in self.saved()], [None, None])
        a = self.burn()["account"]["claude"]
        self.assertEqual((a["usedPercent"], a.get("vaultAccount")), (11.0, None))

    def test_after_a_swap_the_new_active_account_is_read(self):
        self.make_vault(active="beta")
        self.mixed()
        a = self.burn()["account"]["claude"]
        self.assertEqual((a["usedPercent"], a.get("vaultAccount")), (10.0, "beta"))


if __name__ == "__main__":
    unittest.main()

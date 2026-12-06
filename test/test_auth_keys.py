"""Tests for non-git key expiry tracking (#158, lib/fleet_auth_keys.py via bin/fleet-auth): the key registry
(`fleet auth key set|rm|list`), `fleet auth renew` listing every key and asking AUTH once inside the lead time,
`--events` lines, the doctor, and that the registry only ever holds names and dates.

Every run uses a temp FLEET_STATE, a private tmux socket, an empty git-hosts.json and a fake gh with no accounts, so
the git-host pass does nothing and the live fleet and the real gh store are never touched."""
import datetime
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
FA = os.path.join(ROOT, "bin", "fleet-auth")
FIX = os.path.join(ROOT, "test", "fixtures", "githost")


def iso_in(days):
    return (datetime.datetime.now(datetime.timezone.utc) + datetime.timedelta(days=days)).strftime(
        "%Y-%m-%dT%H:%M:%SZ")


def read_jsonl(p):
    if not os.path.exists(p):
        return []
    with open(p) as f:
        return [json.loads(ln) for ln in f if ln.strip()]


class KeyExpiryCase(unittest.TestCase):
    def setUp(self):
        self.st = tempfile.mkdtemp(prefix="keytest.")
        self.gh = os.path.join(self.st, "gh")
        for d in ("tokens", "active"):
            os.makedirs(os.path.join(self.gh, d))
        os.makedirs(os.path.join(self.st, "state", "auth"))
        with open(os.path.join(self.st, "state", "auth", "git-hosts.json"), "w") as f:
            f.write("[]")
        self.env = {k: v for k, v in os.environ.items()
                    if not k.startswith(("FLEET_", "GH_", "GITHUB_")) and k not in ("TMUX", "TMUX_PANE")}
        self.env.update(FLEET_STATE=os.path.join(self.st, "state"), FLEET_TMUX_SOCKET="keytest-%d" % os.getpid(),
                        FLEET_AUTH_GH=os.path.join(FIX, "fake_gh"), FAKE_GH_DIR=self.gh,
                        FLEET_AUTH_GIT_API="http://127.0.0.1:9",
                        FLEET_AUTH_SSO_CACHE=os.path.join(self.st, "no-aws-sso"))  # never the host's (#385)

    def tearDown(self):
        shutil.rmtree(self.st, ignore_errors=True)

    def run_fa(self, *args, role="auth", name="AUTH", **extra):
        env = dict(self.env, FLEET_ROLE=role, FLEET_NAME=name)
        env.update(extra)
        p = subprocess.run([FA] + list(args), env=env, capture_output=True, text=True, timeout=60)
        out = p.stdout + p.stderr
        self.assertNotIn("Traceback", out)
        return p.returncode, out

    def keys_path(self):
        return os.path.join(self.st, "state", "auth", "keys.json")

    def registry(self):
        with open(self.keys_path()) as f:
            return json.load(f)

    def asks(self):
        return [r for r in read_jsonl(os.path.join(self.st, "state", "auth", "auth-log.jsonl"))
                if r.get("event") == "requested"]

    def add(self, name, days, *more, role="worker", lane="w1"):
        rc, out = self.run_fa("key", "set", name, "--expires", iso_in(days), *more, role=role, name=lane)
        self.assertEqual(rc, 0, out)
        return out

    # ------------------------------------------------------------ registry

    def test_set_stores_names_and_dates_only_and_list_shows_days(self):
        self.add("speech-api", 60, "--renew", "mint a new key in the vendor console", "--store",
                 "keychain speech-api-key", "--owner", "AUTH", "--lead-days", "10")
        reg = self.registry()
        self.assertEqual(len(reg), 1)
        e = reg[0]
        self.assertEqual(set(e), {"name", "expiresAt", "leadDays", "renew", "store", "owner", "updatedAt", "by"})
        self.assertEqual((e["name"], e["leadDays"], e["owner"], e["store"]),
                         ("speech-api", 10.0, "AUTH", "keychain speech-api-key"))
        rc, out = self.run_fa("key", "list", role="watch", name="WATCH")
        self.assertEqual(rc, 0, out)
        self.assertRegex(out, r"OK\s+speech-api\s+expires \S+ \(\d+(\.\d+)?d")
        rc, out = self.run_fa("key", "list", "--json")
        rows = json.loads(out)
        self.assertEqual((rows[0]["name"], rows[0]["flag"]), ("speech-api", "OK"))

    def test_set_updates_in_place_and_keeps_other_fields(self):
        self.add("speech-api", 5, "--renew", "vendor console")
        self.add("speech-api", 90)
        reg = self.registry()
        self.assertEqual(len(reg), 1)
        self.assertEqual(reg[0]["renew"], "vendor console")
        self.assertGreater(reg[0]["expiresAt"], iso_in(80))

    def test_secret_shaped_field_is_refused_and_nothing_written(self):
        tok = "ghp_" + "Q7r8S9t0U1v2W3x4Y5z6A7b8C9d0Ee1Ff2Gg3H"
        for field in ("--renew", "--store", "--note"):
            rc, out = self.run_fa("key", "set", "speech-api", "--expires", iso_in(30), field, tok)
            self.assertNotEqual(rc, 0, out)
            self.assertIn("secret", out)
            self.assertNotIn(tok, out)
        self.assertFalse(os.path.exists(self.keys_path()))

    def test_bad_name_and_bad_date_are_refused(self):
        rc, out = self.run_fa("key", "set", "bad name!", "--expires", iso_in(30))
        self.assertNotEqual(rc, 0, out)
        rc, out = self.run_fa("key", "set", "speech-api", "--expires", "next spring")
        self.assertNotEqual(rc, 0, out)
        self.assertIn("--expires", out)
        self.assertFalse(os.path.exists(self.keys_path()))

    def test_a_hand_written_value_field_is_refused(self):
        with open(self.keys_path(), "w") as f:
            json.dump([{"name": "speech-api", "expiresAt": iso_in(30), "value": "x"}], f)
        rc, out = self.run_fa("renew")
        self.assertNotEqual(rc, 0, out)
        self.assertIn("value", out)

    def test_date_only_expiry_is_accepted(self):
        d = (datetime.date.today() + datetime.timedelta(days=40)).isoformat()
        rc, out = self.run_fa("key", "set", "speech-api", "--expires", d)
        self.assertEqual(rc, 0, out)
        self.assertTrue(self.registry()[0]["expiresAt"].startswith(d))

    def test_rm(self):
        self.add("speech-api", 30)
        self.add("maps-api", 30)
        rc, out = self.run_fa("key", "rm", "speech-api")
        self.assertEqual(rc, 0, out)
        self.assertEqual([e["name"] for e in self.registry()], ["maps-api"])
        rc, out = self.run_fa("key", "rm", "speech-api")
        self.assertNotEqual(rc, 0, out)

    # ------------------------------------------------------------ renew watch

    def test_renew_lists_a_key_that_is_not_due(self):
        self.add("speech-api", 90)
        rc, out = self.run_fa("renew")
        self.assertEqual(rc, 0, out)
        self.assertRegex(out, r"key/speech-api: expires \S+ \(\d+(\.\d+)?d, lead 14(\.0)?d\): ok")
        self.assertEqual(self.asks(), [])

    def test_renew_as_watch_asks_auth_once_inside_the_lead_time(self):
        self.add("speech-api", 5, "--renew", "mint a new key in the vendor console", "--owner", "AUTH")
        self.add("speech", 5)  # a name that is a prefix of another: its own ask, not deduped against it
        self.add("maps-api", 90)
        for _ in range(2):
            rc, out = self.run_fa("renew", role="watch", name="WATCH")
            self.assertEqual(rc, 0, out)
        asks = self.asks()
        self.assertEqual(len(asks), 2, asks)
        what = [a["what"] for a in asks if "'speech-api'" in a["what"]][0]
        self.assertIn("mint a new key in the vendor console", what)
        self.assertIn("fleet auth key set speech-api --expires", what)
        self.assertIn("owner AUTH", what)
        self.assertIn("key/speech-api", out)
        self.assertIn("ask already open", out)
        self.assertRegex(out, r"key/maps-api: .*: ok")

    def test_a_long_hint_never_cuts_the_key_set_step_or_the_owner(self):
        hint = "open the vendor console in the browser that holds the session, " * 5  # well over 300 chars
        self.add("speech-api", 5, "--renew", hint.strip(), "--owner", "AUTH", "--store", "keychain speech-api-key")
        rc, out = self.run_fa("renew", role="watch", name="WATCH")
        self.assertEqual(rc, 0, out)
        what = self.asks()[0]["what"]
        self.assertIn("fleet auth key set speech-api --expires", what)
        self.assertIn("owner AUTH", what)
        self.assertIn("keychain speech-api-key", what)

    def test_a_broken_registry_keeps_the_token_pass_and_the_events_exit(self):
        with open(self.keys_path(), "w") as f:
            f.write("{not json")
        rc, out = self.run_fa("renew", "--events", role="watch", name="WATCH")
        self.assertEqual(rc, 0, out)  # the tick reads a non-zero exit as "say nothing", tokens included
        self.assertIn("keys.json", out)
        rc, out = self.run_fa("renew", role="watch", name="WATCH")
        self.assertEqual(rc, 1, out)
        self.assertIn("(no git-host tokens configured", out)  # the token pass still printed
        self.assertIn("FAIL keys:", out)
        rc, out = self.run_fa("doctor", "--no-keys")
        self.assertIn("git-host tokens", out)
        self.assertIn("FAIL keys:", out)
        rc, out = self.run_fa("doctor", "--no-keys", "--json")
        self.assertIn("keys.json", json.loads(out)["keysError"])

    def test_renew_as_auth_prints_due_with_the_hint_and_files_no_ask(self):
        self.add("speech-api", 5, "--renew", "mint a new key in the vendor console")
        rc, out = self.run_fa("renew", role="auth", name="AUTH")
        self.assertEqual(rc, 0, out)
        self.assertRegex(out, r"key/speech-api: .*: due, renew: mint a new key in the vendor console; then fleet auth "
                              r"key set speech-api --expires")
        self.assertEqual(self.asks(), [])

    def test_expired_key_is_due(self):
        self.add("speech-api", -2)
        rc, out = self.run_fa("renew", role="watch", name="WATCH")
        self.assertEqual(rc, 0, out)
        self.assertEqual(len(self.asks()), 1)
        self.assertIn("expired", self.asks()[0]["what"])

    def test_resolved_ask_and_new_expiry_stop_the_asks(self):
        self.add("speech-api", 5)
        self.run_fa("renew", role="watch", name="WATCH")
        rid = self.asks()[0]["id"]
        rc, out = self.run_fa("resolve", rid, "--note", "minted a new key")
        self.assertEqual(rc, 0, out)
        self.add("speech-api", 90, role="auth", lane="AUTH")
        rc, out = self.run_fa("renew", role="watch", name="WATCH")
        self.assertRegex(out, r"key/speech-api: .*: ok")
        self.assertEqual(len(self.asks()), 1)

    def test_lead_days_default_comes_from_env(self):
        self.add("speech-api", 5)
        rc, out = self.run_fa("renew", role="watch", name="WATCH", FLEET_AUTH_KEY_LEAD_DAYS="3")
        self.assertRegex(out, r"key/speech-api: .*lead 3(\.0)?d\): ok")
        self.assertEqual(self.asks(), [])

    def test_renew_events_are_watch_event_lines(self):
        self.add("speech-api", 5)
        self.add("maps-api", 90)
        rc, out = self.run_fa("renew", "--events", role="watch", name="WATCH")
        self.assertEqual(rc, 0, out)
        lines = [json.loads(x) for x in out.splitlines() if x.strip()]
        self.assertEqual(len(lines), 1, out)
        self.assertEqual((lines[0]["type"], lines[0]["ref"]), ("auth.key-expiring", "key:speech-api"))
        sys.path.insert(0, os.path.join(ROOT, "lib"))
        import fleet_watch_contract as C
        ev = dict(lines[0], eid="x", source="auth-tokens", sourceKind="command")
        self.assertEqual(C.validate_event(ev), [])
        self.assertEqual(self.asks(), [])

    def test_doctor_shows_keys(self):
        self.add("speech-api", 5)
        rc, out = self.run_fa("doctor", "--no-keys")
        self.assertIn("SOON  speech-api", out)
        rc, out = self.run_fa("doctor", "--no-keys", "--json")
        self.assertEqual(json.loads(out)["keys"][0]["name"], "speech-api")


if __name__ == "__main__":
    unittest.main()

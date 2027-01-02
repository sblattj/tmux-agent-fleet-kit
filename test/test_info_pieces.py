"""Issue #659: the info pane's status line pieces, each behind its own switch, and the pane's new names.

Mock data only (test/info_pieces_fixture.py): a Claude home in a mktemp dir, a git work tree with one staged, one
modified and one new file, an account vault and a stand-in `ach`. Nothing reads the host's home, tmux server or
fleet state. Every expected number is a hand count from the fixture.

Run: python3 -m unittest test/test_info_pieces.py
"""
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
LIB = os.path.join(ROOT, "lib")
FLEET = os.path.join(ROOT, "bin", "fleet")
for p in (LIB, os.path.dirname(os.path.abspath(__file__))):
    if p not in sys.path:
        sys.path.insert(0, p)

import info_pieces_fixture as fx  # noqa: E402

NOW = int(time.time())
KINDS = {"soFar": {"in": 120000, "cacheWrite": 900000, "cacheRead": 14000000, "out": 410000}}
SAVED = ("FLEET_CLAUDE_HOME", "FLEET_ACCOUNT_VAULT", "FLEET_INFO_ACH", "FLEET_INFO_PIECES_OFF", "FLEET_ROLES_FILE",
         "FLEET_CONFIG_DIR", "FLEET_STATE", "MACSUB_HOME", "HOME")


class Base(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix="fleet-info-pieces-")
        self.addCleanup(shutil.rmtree, self.dir, True)
        self.fx_env, self.entry, self.work = fx.build(self.dir, NOW)
        old = {k: os.environ.get(k) for k in SAVED}

        def restore():
            for k, v in old.items():
                if v is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = v
        self.addCleanup(restore)
        for k in SAVED:
            os.environ.pop(k, None)
        os.environ.update(self.fx_env)
        os.environ.update({"HOME": self.dir, "FLEET_STATE": os.path.join(self.dir, "state"),
                           "FLEET_CONFIG_DIR": os.path.join(self.dir, "cfg"),
                           "FLEET_ROLES_FILE": os.path.join(self.dir, "roles.toml")})
        os.makedirs(os.environ["FLEET_STATE"])
        import fleet_info_pieces
        import fleet_roles
        self.p, self.roles = fleet_info_pieces, fleet_roles

    def roles_file(self, text):
        with open(os.environ["FLEET_ROLES_FILE"], "w") as f:
            f.write(text)

    def collect(self, on=None):
        return self.p.collect(NOW, {"kit-mock": self.entry}, {"kit-mock": KINDS}, on=on)

    def texts(self, c):
        return dict(self.p.fleet_texts(c["fleet"], c["on"]) + self.p.lane_texts(c["lanes"].get("kit-mock"), c["on"]))


class Readers(Base):
    def test_every_piece_reads_its_source(self):
        c = self.collect(on=list(self.p.PIECES))
        lane = c["lanes"]["kit-mock"]
        self.assertEqual(lane["workspace"], {"cwd": self.work, "branch": "feature/659-mock", "dirty": "+1~1?1"})
        self.assertEqual(lane["model"], {"model": "claude-opus-5-5", "effort": "high", "mode": "bypassPermissions"})
        self.assertEqual(lane["subagents"], {"live": 1})
        self.assertEqual(lane["queue"], {"unread": 0})
        # 2 in + 80000 cache read + 3000 cache write of a 200k window
        self.assertEqual(lane["context"], {"used": 83002, "window": 200000, "percent": 42})
        # 14M cache read of 120k + 900k + 14M input
        self.assertEqual(lane["tokens"], {"in": 120000, "out": 410000, "cacheHit": 93})
        self.assertEqual(lane["sandbox"], {"sandboxed": False})
        q = c["fleet"]["quota"]
        self.assertEqual((q["claude"]["5h"]["used"], q["claude"]["7d"]["used"], q["codex"]["7d"]["used"]), (42, 56, 9))
        self.assertIsNone(q["codex"]["5h"])
        self.assertEqual(c["fleet"]["account"], {"active": "main"})
        others = {o["name"]: (o["used"], o["stale"]) for o in c["fleet"]["accounts"]["others"]}
        self.assertEqual(others, {"spare": (31, False), "third": (88, True)})

    def test_text_lines(self):
        t = self.texts(self.collect(on=list(self.p.PIECES)))
        self.assertEqual(t["where"], "~/work/kit on feature/659-mock +1~1?1")
        self.assertEqual(t["model"], "claude-opus-5-5 (high, bypassPermissions)")
        self.assertEqual(t["context"], "83k of 200k (42%)")
        self.assertEqual(t["tokens"], "120k in / 410k out so far, 93% cache hit")
        self.assertEqual(t["quota"], "claude 5h 42% (2h00m) 7d 56% (3d0h)  codex 7d 9% (5d0h)")
        self.assertEqual(t["accounts"], "spare 7d 31%  third 7d 88% stale")
        self.assertEqual(t["account"], "main")
        for p in ("tasks", "artifacts", "vim"):
            self.assertEqual(t[p], "? (only in the lane's own status line)")
        self.assertNotIn("$", json.dumps(t))

    def test_a_desk_with_its_own_limit_is_measured_against_it(self):
        # issue #1230: the number its last start recorded, what fleet roles show prints as in use
        def context(name, model="claude-opus-5-5", tokens=240000):
            facts = dict(self.p.transcript_facts(None), model=model, usage={"cache_read_input_tokens": tokens})
            with mock.patch.object(self.p, "transcript_facts", return_value=facts):
                lane = self.p.lane_pieces(name, self.entry, NOW)
            return lane["context"], dict(self.p.lane_texts(lane, list(self.p.PIECES)))["context"]

        def record(name, text, window="283000"):  # with the settings file the same start writes
            d = os.path.join(os.environ["FLEET_STATE"], "launch")
            os.makedirs(d, exist_ok=True)
            with open(os.path.join(d, name + ".compact.json"), "w") as f:
                f.write(text)
            with open(os.path.join(d, name + ".settings.json"), "w") as f:
                json.dump({"env": {"CLAUDE_CODE_AUTO_COMPACT_WINDOW": window}}, f)

        today = {"used": 240000, "window": 200000, "percent": 100}
        big = {"used": 240000, "window": 1000000, "percent": 24}
        for n in ("ROUTE", "DECIDE", "INBOX", "kit-mock"):  # no entry anywhere: as before, [1m] names too
            self.assertEqual(context(n), (today, "240k of 200k (100%)"))
            self.assertEqual(context(n, "claude-opus-5-5[1m]")[0], big)
        good = '{"asked":250000,"used":250000,"cli":"claude","window":"283000"}'
        record("ROUTE", good, window="233000")  # started since by an older kit, or under another role
        self.assertEqual(context("ROUTE")[0], today)
        record("ROUTE", good)
        self.entry.update(pid=41, adopted={"pid": 41})  # a session the kit did not start
        self.assertEqual(context("ROUTE")[0], today)
        self.entry["pid"] = 42  # the kit started it since
        self.assertEqual(context("ROUTE"), ({"used": 240000, "window": 250000, "percent": 96}, "240k of 250k (96%)"))
        self.assertEqual(context("ROUTE", "claude-opus-5-5[1m]")[0]["window"], 250000)
        for n in ("DECIDE", "INBOX", "kit-mock"):
            self.assertEqual(context(n)[0], today)
            self.assertEqual(context(n, "claude-opus-5-5[1m]")[0], big)
        record("ROUTE", '{"asked":250000,"used":167000,"why":"its model can not hold it","cli":"claude","window":"233000"}', "233000")
        self.assertEqual(context("ROUTE", tokens=83500)[0], {"used": 83500, "window": 167000, "percent": 50})
        for bad in ("", "[]", "null", '"x"', "0", "true"):
            record("ROUTE", bad if bad in ("", "[]") else '{"cli":"claude","window":"283000","used":%s}' % bad)
            self.assertEqual(context("ROUTE")[0], today, bad)

    def test_unknown_is_a_question_mark_never_zero(self):
        os.environ["FLEET_INFO_ACH"] = ""
        os.environ["FLEET_ACCOUNT_VAULT"] = os.path.join(self.dir, "no-vault")
        self.entry = {"session_id": "no-such-session", "cli": "claude"}
        t = self.texts(self.p.collect(NOW, {"kit-mock": self.entry}, {}, on=list(self.p.PIECES)))
        self.assertTrue(t["quota"].startswith("?"))
        self.assertTrue(t["accounts"].startswith("?"))
        self.assertEqual(t["context"], "?")
        self.assertEqual(t["tokens"], "? in / ? out so far, ? cache hit")
        self.assertEqual(t["model"], "?")

    def test_weekly_record_stands_in_for_7d_without_ach(self):
        os.environ["FLEET_INFO_ACH"] = ""
        q = self.p.quota(NOW, {"claude": {"leftPercent": 30.4}})
        self.assertEqual(q["claude"]["7d"]["used"], 70)
        self.assertIsNone(q["claude"]["5h"])


class Switches(Base):
    def test_every_piece_on_by_default(self):
        # Q974: the human kept every piece, the 23 structure A pieces and the status line ones, plus the motion switch
        # (Q989); issue #686 adds usagesubs (view 5's subscription rows), #717 focusbar, #856 oneglance,
        # #918 relayfiles, #995 deskdown, each its own switch
        self.assertEqual(self.p.enabled(), self.p.ALL)
        self.assertEqual(len(self.p.FRAME) + 2, 29)  # the mock's pieces 1 and 2 are workspace and model
        self.assertIn("focusbar", self.p.FRAME)
        self.assertIn("motion", self.p.FRAME)
        self.assertIn("usagesubs", self.p.FRAME)
        self.assertIn("relayfiles", self.p.FRAME)
        self.assertIn("deskdown", self.p.FRAME)
        self.assertIn("oneglance", self.p.FRAME)

    def test_one_setting_drops_a_piece(self):
        for piece in self.p.PIECES:
            self.roles_file('info_pieces_off = ["%s"]\n' % piece)
            on = self.p.enabled()
            self.assertNotIn(piece, on)
            self.assertEqual(len(on), len(self.p.ALL) - 1)
            t = self.texts(self.collect())
            self.assertNotIn(self.p.PIECES[piece][1], t, piece)

    def test_env_overrides_the_file(self):
        self.roles_file('info_pieces_off = ["quota"]\n')
        os.environ["FLEET_INFO_PIECES_OFF"] = "sandbox,tokens"
        self.assertEqual(set(self.p.PIECES) - set(self.p.enabled()), {"sandbox", "tokens"})

    def test_off_pieces_are_not_read(self):
        c = self.collect(on=["quota"])
        self.assertEqual(c["lanes"], {})
        self.assertIsNone(c["fleet"]["accounts"])

    def test_roles_check_names_an_unknown_piece(self):
        self.roles_file('info_pieces_off = ["bogus"]\n')
        p = subprocess.run([FLEET, "roles", "check"], env=dict(os.environ), capture_output=True, text=True, timeout=60)
        self.assertEqual(p.returncode, 1, p.stdout + p.stderr)
        self.assertIn("unknown piece bogus", p.stdout + p.stderr)


class Names(Base):
    def resolve(self):
        s = self.roles.load()[0]
        return self.roles.resolve("deska_info_pane", settings=s)[0], self.roles.resolve("deska_burn_pane", settings=s)[0]

    def test_old_key_still_places_the_pane(self):
        self.roles_file('deska_burn_pane = "on"\n')
        self.assertEqual(self.resolve(), ("on", "on"))

    def test_new_key(self):
        self.roles_file('deska_info_pane = "on"\n')
        self.assertEqual(self.resolve(), ("on", "on"))

    def test_new_key_wins(self):
        self.roles_file('deska_burn_pane = "on"\ndeska_info_pane = "off"\n')
        self.assertEqual(self.resolve(), ("off", "off"))

    def test_kit_default_off(self):
        self.assertEqual(self.resolve(), ("off", "off"))

    def test_info_pane_command_is_the_burn_pane(self):
        env = {k: v for k, v in os.environ.items() if not k.startswith(("TMUX", "CODEX_"))}
        env.update({"FLEET_INFO_ACH": "", "FLEET_BURN_NOW": "2026-12-01T12:00:00Z", "TZ": "UTC",
                    "FLEET_TMUX_SOCKET": "info-pieces-test-%d" % os.getpid()})
        new = subprocess.run([FLEET, "info-pane", "--json"], env=env, capture_output=True, text=True, timeout=120)
        old = subprocess.run([FLEET, "burn-pane", "--json"], env=env, capture_output=True, text=True, timeout=120)
        self.assertEqual(new.returncode, 0, new.stderr)
        self.assertEqual(json.loads(new.stdout), json.loads(old.stdout))
        self.assertIn("pieces", json.loads(new.stdout))


class Stub:
    def __init__(self, name, its=()):
        self.name, self.its = name, list(its)

    def items(self, m):
        return self.its

    def list_lines(self, m, width, sel):
        import fleet_info_views as V
        return [V.Row(("> " if i == sel else "  ") + i, i) for i in self.its]

    def detail_lines(self, m, sel, width):
        return ["  detail of %s" % sel] if sel else []

    def enter(self, m, sel):
        return ["fleet", "attach", sel]


class Frame(Base):
    """Structure A (Q975): 2-line header, keys 1-5 switch views, list above, the selected row's detail in the bottom
    third, enter runs the row's action."""

    def setUp(self):
        super().setUp()
        import fleet_info_views as V
        self.V = V
        self.views = [Stub("lanes", ["l%d" % i for i in range(30)]), Stub("calls", ["Q1", "Q2"]), V.OutboxView(),
                      Stub("desks", ["ROUTE"]), V.UsageView()]
        self.h = {"h1Out": 42000, "h24Out": 1300000, "week": {"claude": 44, "codex": None}, "calls": 2, "outbox": 0,
                  "waits": 1, "desksBusy": 1, "desks": 5}
        self.m = {"outbox": [], "usage": V.usage_model(NOW, on=list(self.p.PIECES))}

    def frame(self, st, width=80, rows=24):
        return self.V.screen(self.m, width, rows, st, self.views, self.h)

    def test_header_and_split(self):
        st = self.V.new_state(self.views)
        out = self.frame(st)
        self.assertEqual(len(out), 24)
        self.assertEqual(out[0], "")  # #717: the focusbar row, kept blank while the pane has no focus
        self.assertEqual(out[1], "INFO  fleet 1h 42k out  24h 1.3M out  WEEK claude 44% left  codex ? left")
        self.assertEqual(out[2], "calls 2  outbox 0  waits 1  desks 1/5 busy")
        self.assertTrue(out[3].startswith("[1 lanes] 2 calls 3 outbox 4 desks 5 usage"), out[3])
        list_rows, detail_rows = self.V.split(24, 4)
        pos = " 1-%d/30 " % list_rows  # nothing selected yet: a plain rule, with where the 30-row list is
        self.assertEqual(out[4 + list_rows], "-" * (80 - len(pos)) + pos)
        self.V.apply("down", st, self.m, self.views)
        self.assertTrue(self.frame(st)[4 + list_rows].startswith("-- l0 ---"))  # a selection names its row
        self.assertEqual(detail_rows, (24 - 4 - 2 - 1) // 3)  # the bottom third of what is left
        self.assertEqual(out[-1], "1-5 views  j/k select  enter attach  ? keys  q quit")
        self.assertEqual(max(len(x) for x in out), 80)
        self.assertNotIn("$", "".join(out))

    def test_frame_pieces_switch_off_one_line_each(self):
        st = self.V.new_state(self.views)
        full = self.frame(st)
        for piece, line in (("header1", full[1]), ("header2", full[2]), ("viewbar", full[3]), ("keyhint", full[-1])):
            os.environ["FLEET_INFO_PIECES_OFF"] = piece
            out = self.frame(st)
            self.assertEqual(len(out), 24, piece)
            self.assertNotIn(line, out, piece)
        os.environ["FLEET_INFO_PIECES_OFF"] = "focusbar,header1,header2,viewbar,status,keyhint"
        out = self.frame(st)
        self.assertTrue(out[0].startswith("  l0") or out[0].startswith("> l0") or out[0] == "  l0", out[0])

    def test_clock_and_stale_badge(self):
        self.h.update(clock="12:00", stale=1)
        out = self.V.header_lines(self.h, 100, list(self.p.ALL))
        self.assertTrue(out[0].endswith(" 12:00") and len(out[0]) == 100, out[0])
        self.assertTrue(out[1].startswith("calls 2 (1 STALE)"))

    def test_enter_says_what_it_ran_and_legend_toggles(self):
        st = self.V.new_state(self.views)
        self.V.apply("down", st, self.m, self.views)
        self.V.apply("enter", st, self.m, self.views)
        self.assertEqual(self.frame(st)[-2], "enter: fleet attach l0")
        self.V.apply("legend", st, self.m, self.views)
        self.assertTrue(any(x.startswith("  1-5, tab") for x in self.frame(st)))
        self.V.apply("tab", st, self.m, self.views)
        self.assertEqual(st["view"], "calls")

    def test_keys_switch_views_and_keep_each_selection(self):
        st = self.V.new_state(self.views)
        for t in ("down", "down"):
            self.V.apply(t, st, self.m, self.views)
        self.V.apply("2", st, self.m, self.views)
        self.V.apply("down", st, self.m, self.views)
        self.assertEqual((st["view"], st["sel"]["calls"]), ("calls", "Q1"))
        self.V.apply("1", st, self.m, self.views)
        self.assertEqual(st["sel"]["lanes"], "l1")
        self.assertIn("  detail of l1", self.frame(st))
        self.V.apply("enter", st, self.m, self.views)
        self.assertEqual(st["run"], ["fleet", "attach", "l1"])
        self.V.apply("9", st, self.m, self.views)
        self.assertEqual(st["view"], "lanes")

    def test_selection_scrolls_into_sight(self):
        st = self.V.new_state(self.views)
        self.V.apply("end", st, self.m, self.views)
        self.assertIn("> l29", self.frame(st))

    def test_usage_view_shows_fleet_pieces(self):
        st = self.V.new_state(self.views)
        self.V.apply("5", st, self.m, self.views)
        out = self.frame(st, width=100)
        self.assertIn("[5 usage]", out[3])
        self.assertTrue(any(x[2:].startswith("quota     claude 5h 42%") for x in out), out)  # first row: selected
        os.environ["FLEET_INFO_PIECES_OFF"] = "quota,account,accounts"
        self.assertEqual(self.V.usage_model(NOW), [])

    def test_outbox_view_rows_and_detail(self):
        import fleet_outbox as ob
        odir = os.path.join(os.environ["FLEET_STATE"], "outbox-test")
        os.makedirs(os.path.join(odir, "bodies"))
        for name, path in (("LEDGER", "ledger.json"), ("LOG", "log.jsonl"), ("BODIES", "bodies"),
                           ("APPROVALS", "approvals.jsonl")):
            old = getattr(ob, name)
            self.addCleanup(setattr, ob, name, old)
            setattr(ob, name, os.path.join(odir, path))
        with open(ob.LEDGER, "w") as f:
            json.dump({"d1": {"id": "d1", "state": "verified", "app": "teams", "chat": "release-room", "topic": "notes",
                              "at": "1970-01-01T00:00:00Z", "updatedAt": time.strftime("%Y-%m-%dT%H:%M:%SZ",
                                                                                        time.gmtime(NOW - 7200))},
                       "d2": {"id": "d2", "state": "sent", "app": "teams", "chat": "x"}}, f)
        with open(os.path.join(ob.BODIES, "d1.md"), "w") as f:
            f.write("the notes are up\nsecond line\n")
        with open(ob.LOG, "w") as f:
            f.write(json.dumps({"at": "2026-12-01T10:00:00Z", "event": "add", "id": "d1"}) + "\n")
            f.write(json.dumps({"at": "2026-12-01T10:05:00Z", "event": "verify", "id": "d1"}) + "\n")
        before = sorted((r, sorted(fs)) for r, _, fs in os.walk(odir))
        self.m["outbox"] = self.V.outbox_rows(NOW)
        self.assertEqual([r["id"] for r in self.m["outbox"]], ["d1"])
        st = self.V.new_state(self.views)
        self.V.apply("3", st, self.m, self.views)
        self.V.apply("down", st, self.m, self.views)
        out = self.frame(st, width=90)
        # sending is off in this test's outbox.json, so a verified draft is one to copy by hand
        self.assertTrue(any(x.startswith("> d1") and "teams" in x and "release-room" in x and "verified" in x
                            and re.search(r" 2h COPY ", x) for x in out), out)
        self.assertIn("  | the notes are up", out)
        self.assertIn("  trail  10:00 add, 10:05 verify", out)
        self.assertIn("  send: enter shows its card; the human's send N here or in DECIDE sends it, once", out)
        self.assertTrue(all(len(x) <= 90 for x in out), [x for x in out if len(x) > 90])
        self.assertEqual(sorted((r, sorted(fs)) for r, _, fs in os.walk(odir)), before)

    def outbox_model(self):
        """One row per state marker (issue #683), each on its own channel."""
        rows = []
        for i, (status, state) in enumerate((("waiting", "verified"), ("waiting", "staged"), ("approved", "verified"),
                                             ("sending", "verified"), ("sent", "sent"), ("copy", "verified"),
                                             ("unclear", "verified"), ("unreadable", "verified"),
                                             ("expired", "verified"), ("not verified", "draft"))):
            rows.append({"id": "d%d" % i, "channel": ("teams", "slack", "outlook", "imessage")[i % 4],
                         "target": "room", "state": state, "status": status, "number": i + 1, "age": 60,
                         "text": ["hi"], "trail": []})
        return rows

    def test_outbox_markers_read_without_color(self):
        """NO_COLOR: each state has its own text marker, and nothing on screen is an escape."""
        self.m["outbox"] = self.outbox_model()
        st = self.V.new_state(self.views)
        self.V.apply("3", st, self.m, self.views)
        out = self.frame(st, width=90)
        want = {"d0": "READY", "d1": "STAGED", "d2": "APPROVED", "d3": "SENDING", "d4": "SENT", "d5": "COPY",
                "d6": "UNCLEAR", "d7": "FAILED", "d8": "EXPIRED", "d9": "DRAFT"}
        for mid, mark in want.items():
            row = next((x for x in out if x[2:].startswith(mid + " ")), None)
            self.assertIsNotNone(row, (mid, out))
            self.assertEqual(row[66:66 + len(mark)], mark, (mid, row))
            self.assertIn("#%d" % (int(mid[1:]) + 1), row)
        self.assertFalse(any("\x1b" in x for x in out), out)
        print("PASS NO_COLOR: one text marker per outbox state, no escapes")

    def test_outbox_colors_by_state_and_channel(self):
        import fleet_burn_pane as bp
        self.m["outbox"] = self.outbox_model()
        st = self.V.new_state(self.views)
        self.V.apply("3", st, self.m, self.views)
        out = self.V.screen(self.m, 90, 24, st, self.views, self.h, color=True)
        style = {"READY": "work", "STAGED": "acc", "APPROVED": "used", "UNCLEAR": "hot", "FAILED": "hot",
                 "COPY": "wait", "EXPIRED": "rest"}
        for mark, cls in style.items():
            self.assertTrue(any(bp.SGR[cls] + mark + bp.RESET in x for x in out), (mark, cls))
        self.assertTrue(any(bp.SGR["used"] + "teams   " + bp.RESET in x for x in out), out)
        self.assertTrue(any(bp.SGR["new"] + "slack   " + bp.RESET in x for x in out), out)
        sent = next(x for x in out if "d4 " in x)
        self.assertTrue(sent.startswith(bp.SGR["dim"]), sent)  # a sent draft is dimmed whole
        plain = [re.sub(r"\x1b\[[0-9;]*m", "", x) for x in out]
        self.assertEqual(plain, self.V.screen(self.m, 90, 24, st, self.views, self.h, color=False))
        print("PASS color: outbox markers by state, channels by channel, sent dimmed; same text as NO_COLOR")

    def test_a_message_that_went_out_twice_is_not_a_plain_dimmed_sent(self):
        import fleet_burn_pane as bp
        self.m["outbox"] = self.outbox_model()
        self.m["outbox"][4].update(copies=2, where="chat")
        st = self.V.new_state(self.views)
        self.V.apply("3", st, self.m, self.views)
        out = self.V.screen(self.m, 90, 24, st, self.views, self.h, color=True)
        row = next(x for x in out if "d4 " in x)
        self.assertIn(bp.SGR["hot"] + "SENT x2" + bp.RESET, row)
        self.assertFalse(row.startswith(bp.SGR["dim"]), row)
        view = next(v for v in self.views if v.name == "outbox")
        detail = "\n".join(view.detail_lines(self.m, "d4", 90))
        self.assertIn("it went out 2 times: delete the extra copies in the chat", detail)
        self.assertNotIn("sends it, once", detail)

    def test_outbox_view_without_a_ledger_reads_nothing_and_writes_nothing(self):
        before = sorted(os.walk(os.environ["FLEET_STATE"]))
        rows = self.V.outbox_rows()
        self.assertIn(rows, ([], None))
        self.assertEqual(sorted(os.walk(os.environ["FLEET_STATE"])), before)


if __name__ == "__main__":
    unittest.main()

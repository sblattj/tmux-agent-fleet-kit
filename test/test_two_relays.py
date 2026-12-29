#!/usr/bin/env python3
"""One fleet on two relays at once (issue #888): each relay has its own endpoint, token, key and peers, and fleets on one
never see fleets on the other.

Two real lib/fleet_relay_server.py processes on loopback, A and B, each behind a proxy that records every request and
reply. The hub is `hub` on A (relay.json, the first relay) and `annex` on B (relays/workside/relay.json). A has the peers
alpha and twin, B has bravo and another fleet also called twin. Every fleet has its own FLEET_STATE, keys and agent, all
started with bin/fleet. apart() is the isolation check: no byte on relay A's wire, and no byte in the state of a fleet on
A, holds a name, token, endpoint or label of relay B, and the other way round.

Run: env -u FLEET_ROLE python3 -m unittest test/test_two_relays.py
"""
import base64
import contextlib
import hashlib
import http.client
import http.server
import io
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import test_calendar_forward as cal  # noqa: E402
import test_relay_agent as base  # noqa: E402
from bounded_case import BoundedCase  # noqa: E402
from loopback_httpd import ThreadingServer  # noqa: E402
from no_host_tick import no_host_tick  # noqa: E402

ROOT, LIB, wait_for = base.ROOT, base.LIB, base.wait_for
sys.path.insert(0, LIB)
import fleet_relay  # noqa: E402
import fleet_seal  # noqa: E402
LABEL = "workside"


class Proxy:
    """Passes everything on to one relay server and keeps what went each way."""

    def __init__(self, relay):
        seen = self.seen = []
        port = relay.port

        class Handler(http.server.BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def forward(self):
                body = self.rfile.read(int(self.headers.get("Content-Length") or 0))
                seen.append(("%s %s\n%s" % (self.command, self.path, self.headers)).encode() + body)
                up = http.client.HTTPConnection("127.0.0.1", port, timeout=60)
                try:
                    up.request(self.command, self.path, body, {k: v for k, v in self.headers.items()
                                                               if k.lower() not in ("host", "connection")})
                    r = up.getresponse()
                    data = r.read()
                    seen.append(("%d\n%s" % (r.status, r.headers)).encode() + data)
                    self.send_response(r.status)
                    for k, v in r.getheaders():
                        if k.lower() not in ("transfer-encoding", "content-length", "connection", "server", "date"):
                            self.send_header(k, v)
                    self.send_header("Content-Length", str(len(data)))
                    self.end_headers()
                    self.wfile.write(data)
                except OSError:
                    self.close_connection = True
                finally:
                    up.close()

            do_GET = do_POST = do_PUT = do_DELETE = forward

            def log_message(self, *a):
                pass

        self.srv = ThreadingServer(("127.0.0.1", 0), Handler)
        self.port = self.srv.server_port
        self.url = "http://127.0.0.1:%d" % self.port
        threading.Thread(target=self.srv.serve_forever, kwargs={"poll_interval": 0.1}, daemon=True).start()

    def stop(self):
        self.srv.shutdown()
        self.srv.server_close()


class Side:
    """One relay: the server, its proxy, and its admin token. Fleets talk to the proxy's URL."""

    def __init__(self, root, name):
        self.root = os.path.join(root, name)
        os.makedirs(self.root)
        self.server = base.Relay(self.root)
        self.proxy = Proxy(self.server)
        self.url, self.admin_file, self.port = self.proxy.url, self.server.admin_file, self.server.port
        self.admit, self.roster = self.server.admit, self.server.roster

    def stop(self):
        self.proxy.stop()
        self.server.stop()


def digest(path):
    st = os.stat(path)
    with open(path, "rb") as f:
        return hashlib.sha256(f.read()).hexdigest(), st.st_mtime_ns, st.st_ino


def tree(path):
    """Every file under `path` as (relative name, bytes). A running relay deletes what it has sent, a receipt for one:
    a file gone since the folder was listed still counts by its name, with no bytes."""
    for d, _, names in os.walk(path):
        for n in names:
            p, data = os.path.join(d, n), b""
            try:
                if not stat.S_ISREG(os.lstat(p).st_mode):
                    continue
                with open(p, "rb") as f:
                    data = f.read()
            except FileNotFoundError:
                pass
            yield os.path.relpath(p, path), data


def _json_values(data):
    """The JSON documents in a recorded request or reply, or in a state file (one document, or one per line)."""
    for text in [data, data.split(b"\n\n", 1)[-1], *data.split(b"\n")]:
        try:
            yield json.loads(text)
        except ValueError:
            pass


def _envelopes(value):
    if isinstance(value, dict):
        if {"eph", "nonce", "ct"} <= set(value):
            yield value
        value = list(value.values())
    if isinstance(value, list):
        for v in value:
            yield from _envelopes(v)


class Holder:
    """What one side may hold: its fleets' X25519 keys, to open what was sealed for them, and its own random strings."""

    def __init__(self, private, pubs, own):
        self.private, self.pubs, self.own = private, pubs, own  # name -> raw key, name -> raw pub, [str]
        self.opened = {}

    def opens(self, envelope):
        key = (envelope.get("to"), envelope.get("from"), envelope.get("id"), envelope.get("ts"), envelope["eph"],
               envelope["nonce"], envelope["ct"])
        if key not in self.opened:
            try:
                fleet_seal.open_item(self.private[envelope["to"]], envelope["to"], self.pubs, envelope,
                                     now=envelope["ts"])
                self.opened[key] = True
            except (KeyError, TypeError, ValueError):
                self.opened[key] = False
        return self.opened[key]


def leak(data, foreign, holder):
    """(the first thing in `data` that names the other side or None, how many sealed envelopes did not open).

    Random base64 spells a short name now and then (`+hub/`), so two kinds of random bytes are taken out before the
    search, each only when proven: the eph, nonce and ct of an envelope that opens with this side's keys, and this
    side's own pubs and tokens. Everything else is searched as it is, and any base64 in it that decodes to text is
    searched decoded too."""
    random, closed = set(holder.own), set()
    for value in _json_values(data):
        for envelope in _envelopes(value):
            if holder.opens(envelope):
                random.update(envelope[k] for k in ("eph", "nonce", "ct"))
            else:
                closed.add(json.dumps(envelope, sort_keys=True))
    unopened = len(closed)
    rest = data
    for text in sorted(random, key=len, reverse=True):
        rest = rest.replace(text.encode(), b" ")
    hit = foreign.search(rest)
    if hit:
        return shown(rest, hit, holder), unopened
    for run in re.finditer(rb"[A-Za-z0-9+/_-]{4,}={0,2}", rest):
        word = run.group().rstrip(b"=")
        try:
            word = word.translate(bytes.maketrans(b"-_", b"+/"))
            text = base64.b64decode(word + b"=" * (-len(word) % 4)).decode("utf-8").encode()
        except ValueError:
            continue
        hit = foreign.search(text)
        if hit:
            return "base64 at %d, decoded: %s" % (run.start(), shown(text, hit, holder)), unopened
    return None, unopened


def shown(data, hit, holder):
    """Where a hit is, for the failure message: the field it is in and the bytes around it, this side's tokens masked."""
    for text in holder.own:
        data = data.replace(text.encode(), b"*" * len(text))
    data = re.sub(rb"(Bearer |tok-|admin-)[A-Za-z0-9_-]+", lambda m: m.group(1) + b"*" * (len(m[0]) - len(m[1])), data)
    fields = re.findall(rb'"([\w-]+)"\s*:|\n([A-Za-z-]+): ', data[:hit.start()])
    return "%r at %d, field %s: %r" % (hit.group(), hit.start(), (b"".join(fields[-1]).decode() if fields else "none"),
                                       data[max(0, hit.start() - 60):hit.end() + 40])


class TwoRelays(BoundedCase):
    """hub on both relays, its first relay.json written by hand as before #888, the second one joined with the CLI."""
    START = True

    def setUp(self):
        self.root = tempfile.mkdtemp(prefix="tafk-two-relays-")
        self.addCleanup(shutil.rmtree, self.root, ignore_errors=True)
        self.A, self.B = Side(self.root, "srv-a"), Side(self.root, "srv-b")
        self.addCleanup(self.A.stop)
        self.addCleanup(self.B.stop)
        lanes = {"ROUTE": "live", "DECIDE": "live", "worker-1": "live"}

        def fleet(side, name):
            return base.Fleet(side.root, name, side, dict(lanes), wait=1)

        self.hub = fleet(self.A, "hub")
        self.alpha, self.twin_a = fleet(self.A, "alpha"), fleet(self.A, "twin")
        self.bravo, self.twin_b = fleet(self.B, "bravo"), fleet(self.B, "twin")
        self.hub.configure([(self.alpha, ["ROUTE"]), (self.twin_a, ["ROUTE"])])
        for f in (self.alpha, self.twin_a):
            f.configure([(self.hub, ["ROUTE"])])
        for side, f in ((self.A, self.hub), (self.A, self.alpha), (self.A, self.twin_a), (self.B, self.bravo),
                        (self.B, self.twin_b)):
            side.admit(f)
        self.first = os.path.join(self.hub.state, "relay.json")
        self.before = digest(self.first)
        self.home_b = os.path.join(self.hub.state, "relays", LABEL)
        r = self.hub.fleet("relay", "join", "--relay", LABEL, "--name", "annex", "--endpoint", self.B.url, "--no-tools",
                           "--admin-token-file", self.B.admin_file, "--peer", "bravo=%s:ROUTE" % self.bravo.pub,
                           "--peer", "twin=%s:DECIDE" % self.twin_b.pub)
        self.assertIn("OK joined annex", r.stdout, r.stdout + r.stderr)
        for name in ("bravo", "twin"):  # a new peer on a further relay starts with its files off
            self.hub.fleet("relay", "peer", "%s:%s" % (name, LABEL), "--files", "on")
        self.annex = type("Annex", (), {"name": "annex", "pub": re.search(r"^pub=(\S+)", r.stdout, re.M).group(1)})
        with open(os.path.join(self.home_b, "relay", "secrets", "token")) as f:
            self.token_b = f.read().strip()
        for f in (self.bravo, self.twin_b):
            f.configure([(self.annex, ["ROUTE"])])
        self.everyone = (self.alpha, self.twin_a, self.bravo, self.twin_b)
        if self.START:
            for f in (self.hub, *self.everyone):
                self.addCleanup(f.stop)
                p = f.start()
                self.assertEqual(p.returncode, 0, "%s: %s%s" % (f.name, p.stdout, p.stderr))

    # -- what must hold after every test

    def words(self, side):
        """What only `side` may see, as bytes to look for elsewhere."""
        if side is self.A:
            words, tokens = [r"\bhub\b", r"\balpha\b"], (self.hub, self.alpha, self.twin_a)
        else:
            words, tokens = [r"\bannex\b", r"\bbravo\b"], (self.bravo, self.twin_b)
        words += [re.escape(f.token) for f in tokens] + [re.escape(f.pub) for f in tokens]
        words += [r"127\.0\.0\.1:%d\b" % p for p in (side.proxy.port, side.port)]
        if side is self.B:
            words += [re.escape(self.token_b), re.escape(self.annex.pub)]
        return re.compile("|".join(words).encode())

    def holder(self, side):
        fleets = (self.hub, self.alpha, self.twin_a) if side is self.A else (self.bravo, self.twin_b)
        private, pubs, own = {}, {}, [side.server.admin]
        for f in fleets:
            with open(f.key_file) as k:
                private[f.name] = base64.b64decode(k.read())
            pubs[f.name] = base64.b64decode(f.pub)
            own += [f.pub, f.token]
        if side is self.B:
            cfg = fleet_relay.load_config(os.path.join(self.home_b, "relay.json"))
            private["annex"] = fleet_relay.relay_key(cfg)
            pubs["annex"] = base64.b64decode(self.annex.pub)
            own += [self.annex.pub, self.token_b]
        return Holder(private, pubs, own)

    def apart(self):
        for side, other, fleets in ((self.A, self.B, (self.alpha, self.twin_a)),
                                    (self.B, self.A, (self.bravo, self.twin_b))):
            own = self.words(side)  # the label is this box's own word: no relay and no peer sees one, `default` included
            foreign = re.compile(self.words(other).pattern + (r"|\b%s\b|:default\b" % re.escape(LABEL)).encode())
            holder, seen = self.holder(side), list(side.proxy.seen)
            self.assertRegex(b"\n".join(seen), own)  # the check can see names: this side's own are there
            for where, data in [("on the wire", m) for m in seen] + [
                    ("%s of %s" % (name, f.name), data) for f in fleets for name, data in tree(f.state)]:
                hit, unopened = leak(data, foreign, holder)
                self.assertIsNone(hit, "%s: %s" % (where, hit))
                self.assertEqual(unopened, 0, "%s: a sealed envelope no fleet on this side can open" % where)
        self.assertEqual(self.A.roster(), ["alpha", "hub", "twin"])
        self.assertEqual(self.B.roster(), ["annex", "bravo", "twin"])
        self.assertEqual(digest(self.first), self.before, "relay.json was rewritten")

    def got(self, fleet, lane, text):
        return [m for m in fleet.inbox(lane) if m.get("text") == text]

    def say(self, frm, lane, to, text=None):
        text = text or "note " + os.urandom(6).hex()
        r = frm.send(lane, to, text)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        return text


class TestLeakCheck(unittest.TestCase):
    """leak() itself, on crafted captures: chance bytes pass, a planted name does not."""

    FOREIGN = re.compile(rb"\bhub\b|\balpha\b|\bannex\b|\bbravo\b|\b%s\b|:default\b" % LABEL.encode())
    NONCE = base64.b64decode("AAAA+hub/AAAAAAA")  # 12 random bytes can be these

    def setUp(self):
        keys = {name: os.urandom(32) for name in ("carol", "twin")}
        self.pubs = {n: fleet_seal.x25519(k, fleet_seal.BASE_POINT) for n, k in keys.items()}
        self.holder = Holder(keys, self.pubs, ["tok-own-" + "a" * 32])

    def sealed(self, to="twin", pubs=None, header=()):
        draw = fleet_seal.secrets.token_bytes
        with mock.patch.object(fleet_seal.secrets, "token_bytes", lambda n: self.NONCE if n == 12 else draw(n)):
            envelope = fleet_seal.seal_item(self.holder.private["carol"], (pubs or self.pubs)[to],
                                            {"v": 1, "id": "0a" * 16, "from": "carol", "to": to, "ts": int(time.time())},
                                            {"text": "hello"})
        return dict(envelope, **dict(header))

    def check(self, value):
        data = value if isinstance(value, bytes) else b"POST /v1/send\nHost: x\n\n" + json.dumps(value).encode()
        return leak(data, self.FOREIGN, self.holder)

    def test_a_name_spelled_by_random_bytes_of_an_envelope_that_opens_is_not_a_leak(self):
        envelope = self.sealed()
        self.assertEqual(envelope["nonce"], "AAAA+hub/AAAAAAA")
        self.assertIsNotNone(self.FOREIGN.search(json.dumps(envelope).encode()), "the plain word search trips on it")
        for capture in (envelope, {"envelopes": [envelope]}, b"%s\n" % json.dumps(envelope).encode()):
            self.assertEqual(self.check(capture), (None, 0))

    def test_the_same_bytes_are_searched_when_the_envelope_does_not_open(self):
        envelope = self.sealed()
        stranger = {"twin": fleet_seal.x25519(os.urandom(32), fleet_seal.BASE_POINT)}
        for bad in (dict(envelope, ct=envelope["ct"][::-1].lstrip("=")), self.sealed(pubs=stranger)):
            hit, unopened = self.check(bad)
            self.assertIn("b'hub'", hit)
            self.assertIn("field nonce", hit)
            self.assertEqual(unopened, 1)

    def test_a_planted_name_is_found(self):
        coded = base64.b64encode(b'{"from": "hub"}').decode()
        url = base64.urlsafe_b64encode(b"ROUTE@alpha>>>?").decode().rstrip("=")
        for name in ("hub", "alpha", "annex", "bravo", LABEL, "twin:default"):
            self.assertIsNotNone(self.check({"lane": "ROUTE@" + name})[0], name)
        for planted in (self.sealed(header={"note": "ROUTE@hub"}), dict(self.sealed(), ct=coded),
                        {"eph": coded, "nonce": coded, "ct": coded}, {"detail": coded}, {"detail": url},
                        {"queue": "relays/hub/inbox"}, b"GET /v1/poll?as=hub\n\n", b"Authorization: Bearer x-hub-y"):
            self.assertIsNotNone(self.check(planted)[0], planted)
        self.assertEqual(self.check({"detail": "nothing to see"}), (None, 0))

    def test_the_message_masks_tokens(self):
        hit = self.check(b"Authorization: Bearer %s\nX: hub" % self.holder.own[0].encode())[0]
        self.assertNotIn("a" * 8, hit)
        self.assertIn("field X", hit)


class TestIsolation(TwoRelays):
    def test_messages_and_acks_stay_on_their_own_relay(self):
        texts = {f: self.say(self.hub, "ROUTE", to) for f, to in (
            (self.alpha, "ROUTE@alpha:default"), (self.bravo, "ROUTE@bravo"), (self.twin_a, "ROUTE@twin:default"),
            (self.twin_b, "ROUTE@twin:" + LABEL))}
        for f, text in texts.items():
            self.assertTrue(wait_for(lambda: self.got(f, "ROUTE", text)), "%s never got its message" % f.name)
            self.assertEqual(self.got(f, "ROUTE", text)[0]["from"],
                             "ROUTE@hub" if f in (self.alpha, self.twin_a) else "ROUTE@annex")
            for g in self.everyone:
                if g is not f:
                    self.assertEqual(self.got(g, "ROUTE", text), [], "another fleet got it")
        self.assertTrue(wait_for(lambda: len(self.hub.acks("ROUTE")) == 4), self.hub.acks("ROUTE"))
        acks = " ".join(m["text"] for m in self.hub.acks("ROUTE"))
        for name in ("alpha:default", "bravo:" + LABEL, "twin:default", "twin:" + LABEL):
            self.assertIn("ROUTE@%s: " % name, acks)
        # and back: the hub sees which twin it was, and can answer that address as it stands
        back = {f: self.say(f, "ROUTE", "ROUTE@hub") for f in (self.alpha, self.twin_a)}
        back[self.bravo] = self.say(self.bravo, "ROUTE", "ROUTE@annex")
        for f, frm in ((self.bravo, "ROUTE@bravo:" + LABEL), (self.alpha, "ROUTE@alpha:default"),
                       (self.twin_a, "ROUTE@twin:default")):
            self.assertTrue(wait_for(lambda: self.got(self.hub, "ROUTE", back[f])))
            self.assertEqual(self.got(self.hub, "ROUTE", back[f])[0]["from"], frm)
            answer = self.say(self.hub, "ROUTE", frm)
            self.assertTrue(wait_for(lambda: self.got(f, "ROUTE", answer)))
        for g in self.everyone:
            self.assertEqual([t for t in back.values() if self.got(g, "ROUTE", t)], [], "passed on to " + g.name)
        self.apart()

    def test_a_name_on_both_relays_is_refused_until_the_relay_is_named(self):
        r = self.hub.send("ROUTE", "ROUTE@twin", "which one")
        self.assertNotEqual(r.returncode, 0)
        said = r.stdout + r.stderr
        self.assertIn("ROUTE@twin:default", said)
        self.assertIn("ROUTE@twin:" + LABEL, said)
        r = self.hub.fleet("relay", "send-file", "ROUTE@twin", self.first, check=False)
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("twin:" + LABEL, r.stdout + r.stderr)
        for args in (("--files", "off"), ("--allow", "DECIDE")):
            r = self.hub.fleet("relay", "peer", "twin", *args, check=False)
            self.assertNotEqual(r.returncode, 0)
            self.assertIn("twin:" + LABEL, r.stdout + r.stderr)
        r = self.hub.send("ROUTE", "ROUTE@alpha:" + LABEL, "wrong relay")
        self.assertNotEqual(r.returncode, 0)
        for queue in (self.hub.state, self.home_b):
            self.assertNotIn(b"which one", dict(tree(queue)).get("relay/outbox.jsonl", b""))
        # nobody can reach across either: a fleet on one relay has no such peer and the relay has no such fleet
        self.assertNotEqual(self.alpha.send("ROUTE", "ROUTE@bravo", "across").returncode, 0)
        self.apart()

    def test_same_name_on_both_keeps_separate_allow_lists_kinds_and_switches(self):
        ok_a, ok_b = self.say(self.twin_a, "ROUTE", "ROUTE@hub"), self.say(self.twin_b, "ROUTE", "DECIDE@annex")
        no_a, no_b = self.say(self.twin_a, "ROUTE", "DECIDE@hub"), self.say(self.twin_b, "ROUTE", "ROUTE@annex")
        self.assertTrue(wait_for(lambda: self.got(self.hub, "ROUTE", ok_a) and self.got(self.hub, "DECIDE", ok_b)))
        self.assertEqual(self.got(self.hub, "DECIDE", ok_b)[0]["from"], "ROUTE@twin:" + LABEL)
        for f, text in ((self.twin_a, no_a), (self.twin_b, no_b)):
            self.assertTrue(wait_for(lambda: len(f.acks("ROUTE")) == 2), f.acks("ROUTE"))
            self.assertTrue(any("refused" in m["text"] for m in f.acks("ROUTE")), f.acks("ROUTE"))
            self.assertFalse(self.got(self.hub, "ROUTE", text) + self.got(self.hub, "DECIDE", text))
        second = os.path.join(self.home_b, "relay.json")
        self.hub.fleet("relay", "type", "personal", "--relay", LABEL)
        self.hub.fleet("relay", "peer", "twin:" + LABEL, "--type", "company", "--auto-forward", "on", "--files", "off")
        with open(second) as f:
            peer = json.load(f)["peers"]["twin"]
        self.assertEqual((peer.get("type"), peer.get("auto_forward"), peer.get("files")), ("company", True, False))
        self.assertEqual(digest(self.first), self.before)
        was = digest(second)
        self.hub.fleet("relay", "peer", "twin:default", "--type", "personal")
        with open(self.first) as f:
            first = json.load(f)
        self.assertEqual(first["peers"]["twin"].get("type"), "personal")
        self.assertNotIn("auto_forward", first["peers"]["twin"])
        self.assertNotIn("type", first["self"])
        self.assertEqual(digest(second), was)
        self.before = digest(self.first)  # the human changed it just now
        self.apart()

    def test_calendar_only_switch_holds_for_one_peer_on_the_second_relay(self):
        """#993, end to end: real agents and relay servers on loopback, the real sender with a made-up calendar."""
        src = os.path.join(self.root, "src")
        os.makedirs(src)
        with open(os.path.join(src, "whosaid"), "w") as f:
            f.write(cal.WHOSAID)
        os.chmod(os.path.join(src, "whosaid"), 0o755)
        with open(os.path.join(src, "calendar.json"), "w") as f:
            json.dump(cal.doc(*cal.ALL), f)
        for f in (self.twin_b, self.bravo):
            conf = os.path.join(self.root, "conf-" + f.name)
            os.makedirs(conf)
            with open(os.path.join(conf, "inbox.toml"), "w") as fh:
                fh.write('[sources.teams-calendar]\ncmd = ["%s", "inbox", "calendar", "whosaid"]\n'
                         '[calendar_forward]\nenabled = true\nprimary = "annex"\n' % base.FLEET)
            f.env.update(FLEET_CONFIG_DIR=conf, FLEET_INBOX_CONFIG=os.path.join(conf, "inbox.toml"), HOME=conf,
                         FLEET_NOW=str(cal.NOW), FLEET_WHOSAID_BIN=os.path.join(src, "whosaid"), FLEET_COST_MODE="off")
        self.hub.fleet("relay", "type", "personal", "--relay", LABEL)
        r = self.hub.fleet("relay", "peer", "twin:" + LABEL, "--type", "company", "--auto-forward", "calendar")
        self.assertIn("auto_forward=calendar", r.stdout)
        with open(os.path.join(self.home_b, "relay.json")) as f:
            peers = json.load(f)["peers"]
        self.assertEqual([p.get("auto_forward_only") for p in (peers["twin"], peers["bravo"])], ["calendar", None])
        for f in (self.twin_b, self.bravo):
            r = f.fleet("inbox", "calendar", "forward")
            self.assertIn("6 record(s) (5 upsert, 1 cancel)", r.stdout)

        def texts():
            return [(m.get("from"), m.get("text")) for m in self.hub.inbox("INBOX")]
        self.assertTrue(wait_for(lambda: len(texts()) >= 2), (texts(), self.hub.mesh_log()))
        self.assertTrue(wait_for(lambda: "REFUSED by primary annex: personal fleet annex takes no automatic forwarding"
                                 in self.bravo.fleet("inbox", "calendar", "forward", "status").stdout))
        plain = self.say(self.twin_b, "INBOX", "INBOX@annex")
        self.assertTrue(wait_for(lambda: any(a.get("text", "").startswith("RELAY-ACK") and "refused" in a["text"]
                                             for a in self.twin_b.acks("INBOX"))), self.twin_b.acks("INBOX"))
        got = texts()
        self.assertEqual({frm for frm, _ in got}, {"INBOX@twin:" + LABEL}, got)
        self.assertEqual(sorted(t.split()[2] for _, t in got), ["CAL-EVENT", "RELAY-FILE"], got)
        self.assertFalse([t for _, t in got if plain in t])
        drop = os.path.join(self.home_b, "relay", "files")
        self.assertEqual([n.split(os.sep)[0] for n, _ in tree(drop) if n.endswith("cal-events.jsonl")], ["twin"])
        self.assertNotIn("REFUSED", self.twin_b.fleet("inbox", "calendar", "forward", "status").stdout)
        self.apart()

    def test_files_land_only_with_the_named_twin_and_in_that_relays_folder(self):
        src = os.path.join(self.root, "page.txt")
        payload = "page " + os.urandom(8).hex()
        with open(src, "w") as f:
            f.write(payload)
        r = self.hub.fleet("relay", "send-file", "ROUTE@twin:" + LABEL, src)
        self.assertIn("twin:" + LABEL, r.stdout)

        def has(fleet):  # issue #927: a transfer still in .staging/ has not landed yet
            return [n for n, data in tree(os.path.join(fleet.state, "relay", "files"))
                    if data == payload.encode() and not n.startswith(".staging/")]
        self.assertTrue(wait_for(lambda: has(self.twin_b)), self.hub.mesh_log())
        self.assertRegex(has(self.twin_b)[0], r"^annex/")
        self.assertEqual([has(f) for f in (self.alpha, self.twin_a, self.bravo)], [[], [], []])
        for f, hub, where in ((self.twin_a, "hub", self.hub.state), (self.bravo, "annex", self.home_b)):
            f.fleet("relay", "send-file", "ROUTE@" + hub, src)
            drop = os.path.join(where, "relay", "files", f.name)
            self.assertTrue(wait_for(lambda: payload.encode() in dict(tree(drop)).values()), self.hub.mesh_log())
        self.assertFalse(os.path.exists(os.path.join(self.hub.state, "relay", "files", "bravo")))
        self.assertFalse(os.path.exists(os.path.join(self.home_b, "relay", "files", "twin")))
        self.assertTrue(wait_for(lambda: any("RELAY-FILE" in str(m.get("text")) and m.get("from") == "ROUTE@bravo:" + LABEL
                                             for m in self.hub.inbox("ROUTE"))), self.hub.inbox("ROUTE"))
        self.apart()

    def test_account_claims_reach_only_the_relay_they_are_on_for(self):
        for f, mine in ((self.hub, "me@example.com"), (self.alpha, "al@example.com"), (self.bravo, "br@example.com")):
            base._secret(os.path.join(f.state, "accounts.json"), json.dumps({"accounts": [mine]}))
        claims = os.path.join("relay", "account-claims")

        def have(where):
            return [n for n, _ in tree(os.path.join(where, claims)) if n.endswith("snapshot.json")]
        self.assertTrue(wait_for(lambda: have(self.alpha.state)), "claims never reached the first relay's peer")
        text = self.say(self.hub, "ROUTE", "ROUTE@bravo")  # a full round trip on B, so its agent has had its turns
        self.assertTrue(wait_for(lambda: self.got(self.bravo, "ROUTE", text) and len(self.hub.acks("ROUTE")) == 1))
        self.assertEqual(have(self.bravo.state), [], "accounts.json alone must not share claims on a further relay")
        self.assertEqual(have(self.home_b), [])
        self.apart()

    def test_a_live_call_goes_only_to_the_named_twin(self):
        call = os.path.join(self.root, "sample-call.jsonl")
        none = os.path.join(self.root, "no-call.jsonl")
        spoken = "spoken " + os.urandom(6).hex()
        with open(call, "w") as f:
            f.write(json.dumps({"meta": {"started": int(time.time()) - 30, "updated": time.time() + 600,
                                         "ended": False, "stale": False}}) + "\n")
            f.write(json.dumps({"n": 0, "t": 10, "who": "them", "name": "Speaker A", "text": spoken}) + "\n")

        def live(fleet, source, *args, **kw):
            env = dict(fleet.env, FLEET_LIVE_GLOB=source)
            p = subprocess.run([base.FLEET, "watch", "live-nudge", *args], env=env, text=True, timeout=60,
                               stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
            if kw.get("check", True):
                self.assertEqual(p.returncode, 0, p.stdout)
            return p

        for f in (self.twin_a, self.twin_b):  # both would take a live call from the hub
            f.stop()
            f.configure([(self.hub if f is self.twin_a else self.annex, ["ROUTE", "LIVE-INTAKE"])])
            live(f, none, "intake", "--relay-only", "--once")
            f.start()
        p = live(self.hub, call, "ingest", call, "--to", "twin", check=False)
        self.assertNotEqual(p.returncode, 0)
        self.assertIn("twin:default or twin:" + LABEL, p.stdout)
        ref = "twin:" + LABEL

        def arrived():
            live(self.hub, call, "ingest", call, "--to", ref)
            live(self.twin_b, none, "intake", "--relay-only", "--once")
            return any(spoken.encode() in data for _, data in tree(os.path.join(self.twin_b.state, "live-intake")))
        self.assertTrue(wait_for(arrived, 90, 0.5), self.hub.mesh_log())
        for f in (self.alpha, self.twin_a, self.bravo):
            self.assertFalse([n for n, data in tree(f.state) if spoken.encode() in data], f.name)
        self.apart()


class TestEachOnItsOwn(TwoRelays):
    def rows(self):
        return {r["id"]: r for r in base._lines(os.path.join(self.hub.state, "sides.jsonl"))}

    def side(self, home):
        with open(os.path.join(home, "relay", "agent", "side.json")) as f:
            return json.load(f)["id"]

    def test_one_relay_down_or_stopped_leaves_the_other_working(self):
        out = self.hub.fleet("relay", "status", check=False).stdout + self.hub.fleet("relay", "ls", check=False).stdout
        self.assertIn(LABEL, out)
        self.assertIn(self.side(self.hub.state), out)
        self.assertIn(self.side(self.home_b), out)
        self.B.stop()
        held = self.say(self.hub, "ROUTE", "ROUTE@bravo")
        text = self.say(self.hub, "ROUTE", "ROUTE@alpha")
        self.assertTrue(wait_for(lambda: self.got(self.alpha, "ROUTE", text) and self.hub.acks("ROUTE")))
        self.assertEqual(self.got(self.bravo, "ROUTE", held), [])
        a, b = self.side(self.hub.state), self.side(self.home_b)
        self.hub.fleet("relay", "stop", "--relay", LABEL)
        self.assertEqual(self.rows()[a]["status"], "running")
        self.assertNotEqual(self.rows()[b]["status"], "running")
        text = self.say(self.hub, "ROUTE", "ROUTE@twin:default")
        self.assertTrue(wait_for(lambda: self.got(self.twin_a, "ROUTE", text)))

    def test_stop_start_and_restart_cover_both_or_the_named_one(self):
        a, b = self.side(self.hub.state), self.side(self.home_b)
        self.hub.fleet("relay", "restart", "--relay", LABEL, "--wait", "1")
        self.assertEqual(self.side(self.hub.state), a)
        self.assertNotEqual(self.side(self.home_b), b)
        self.hub.fleet("relay", "stop")
        self.assertEqual({r["status"] for r in self.rows().values()} & {"running"}, set())
        # the tick's job: both died without a stop, both come back, each under its own relay
        self.hub.fleet("relay", "start", "--wait", "1")
        a, b = self.side(self.hub.state), self.side(self.home_b)
        for label in ((), ("--relay", LABEL)):
            r = self.hub.fleet("relay", "start", *label, check=False)
            self.assertEqual(r.returncode, 0, r.stdout + r.stderr)  # both run already: nothing to do (#1030)
            self.assertIn("already running", r.stdout)
        for text, to, f in ((self.say(self.hub, "ROUTE", "ROUTE@alpha"), "alpha", self.alpha),
                            (self.say(self.hub, "ROUTE", "ROUTE@bravo"), "bravo", self.bravo)):
            self.assertTrue(wait_for(lambda: self.got(f, "ROUTE", text)), to)
        self.apart()

    def test_tick_starts_a_dead_agent_on_either_relay(self):
        no_host_tick(self.hub.env, self.root)
        for home, tick in ((self.home_b, ("tick",)), (self.hub.state, ("relay", "tick"))):  # all of `fleet tick`, its part
            old, keep = self.side(home), {self.side(h) for h in (self.home_b, self.hub.state)} - {self.side(home)}
            os.killpg(os.getpgid(self.rows()[old]["pid"]), 9)
            self.assertTrue(wait_for(lambda: subprocess.run(["kill", "-0", str(self.rows()[old]["pid"])],
                                                            stderr=subprocess.DEVNULL).returncode))

            def ticked():
                self.hub.fleet(*tick, check=False)
                return self.side(home) != old
            self.assertTrue(wait_for(ticked, 60, 0.5), "tick never started it again")
            self.assertEqual(self.rows()[next(iter(keep))]["status"], "running")
        self.apart()


class TestOneRelayAsBefore(BoundedCase):
    """G3: a relay.json from before #888, with no further relay, works with no edit and is never rewritten."""

    def setUp(self):
        self.root = tempfile.mkdtemp(prefix="tafk-one-relay-")
        self.addCleanup(shutil.rmtree, self.root, ignore_errors=True)
        self.side = Side(self.root, "srv")
        self.addCleanup(self.side.stop)
        self.a, self.b = (base.Fleet(self.side.root, n, self.side, {"ROUTE": "live"}, wait=1) for n in ("one", "two"))
        self.a.configure([(self.b, ["ROUTE"])])
        self.b.configure([(self.a, ["ROUTE"])])
        for f in (self.a, self.b):
            self.side.admit(f)
            self.addCleanup(f.stop)

    def test_every_command_reads_it_and_none_writes_it(self):
        path = os.path.join(self.a.state, "relay.json")
        was = digest(path)
        said = ""
        for f in (self.a, self.b):
            p = f.start()
            self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
            said += p.stdout
        r = self.a.send("ROUTE", "ROUTE@two", "as before")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertTrue(wait_for(lambda: self.a.acks("ROUTE")))
        self.assertEqual([m["from"] for m in self.b.inbox("ROUTE")], ["ROUTE@one"])
        said += r.stdout + self.a.acks("ROUTE")[0]["text"]
        for args in (("status",), ("ls",), ("check",), ("pub",), ("type",), ("tick",), ("restart", "--wait", "1"),
                     ("stop",), ("start", "--wait", "1")):
            p = self.a.fleet("relay", *args)
            said += p.stdout + p.stderr
        said += self.a.fleet("relay", "send-file", "ROUTE@two", path).stdout
        self.assertNotRegex(said, r"--relay|relay default|:default")
        self.assertFalse(os.path.exists(os.path.join(self.a.state, "relays")))
        self.assertEqual(digest(path), was)


class TestLocalParts(unittest.TestCase):
    """The parts that pick a relay without a running agent: refused settings, routed items, the calendar forward, desk
    restarts. In this process, on a FLEET_STATE of its own."""

    def setUp(self):
        import fleet_relay
        self.relay = fleet_relay
        self.state = tempfile.mkdtemp(prefix="tafk-two-local-")
        self.addCleanup(shutil.rmtree, self.state, ignore_errors=True)
        env = {k: v for k, v in os.environ.items() if not k.startswith("FLEET_")}
        env["FLEET_STATE"] = self.state
        patch = mock.patch.dict(os.environ, env, clear=True)
        patch.start()
        self.addCleanup(patch.stop)
        self.twins = [fleet_relay.keygen()[1] for _ in range(2)]
        self.first = self.write("", "hub", {"twin": self.twins[0], "alpha": fleet_relay.keygen()[1]})
        self.second = self.write(LABEL, "annex", {"twin": self.twins[1]})

    def write(self, label, name, peers, **relay):
        home = os.path.join(self.state, "relays", label) if label else self.state
        os.makedirs(home, exist_ok=True)
        key, token = os.path.join(home, "key"), os.path.join(home, "token")
        if not os.path.exists(key):
            base._secret(key, self.relay.keygen()[0])
            base._secret(token, "tok-" + os.urandom(8).hex())
        doc = {"self": {"name": name, "key_file": key},
               "relay": dict({"kind": "http", "endpoint": "http://127.0.0.1:%d" % (9 + bool(label)),
                              "token_file": token}, **relay),
               "peers": {n: {"pub": pub, "allow": ["ROUTE", "INBOX", "INBOX-INTAKE", "LIVE-INTAKE"]}
                         for n, pub in peers.items()}}
        path = os.path.join(home, "relay.json")
        with open(path, "w") as f:
            json.dump(doc, f)
        return path

    def test_a_second_relay_may_not_share_a_token_key_or_endpoint(self):
        with self.relay.on_relay(LABEL):
            self.relay.load_config()
        copy = os.path.join(self.state, "token-copy")
        with open(os.path.join(self.state, "token")) as f:
            base._secret(copy, f.read().strip())
        for field in ({"token_file": os.path.join(self.state, "token")}, {"token_file": copy},
                      {"endpoint": "http://127.0.0.1:9"}):
            self.write(LABEL, "annex", {"twin": self.twins[1]}, **field)
            with self.relay.on_relay(LABEL), self.assertRaises(self.relay.RelayError):
                self.relay.load_config()
            self.relay.load_config()  # the first one is untouched by the second one's mistake

    def test_the_same_endpoint_or_folder_written_another_way_is_still_shared(self):
        same = self.relay.same_endpoint
        for a, b in (("https://r.example", "https://R.example:443/"), ("http://127.0.0.1", "HTTP://127.0.0.1:80"),
                     ("https://r.example/x", "https://r.example:443/x/")):
            self.assertTrue(same(a, b), (a, b))
        for a, b in (("https://r.example", "https://r.example:8443"), ("https://r.example/x", "https://r.example/y"),
                     ("https://r.example", None), (None, None), ("https://r.example:bad", "https://r.example:bad")):
            self.assertFalse(same(a, b), (a, b))
        for label, name, folder in (("", "hub", "Drop"), (LABEL, "annex", "drop")):
            path = self.write(label, name, {})
            with open(path) as f:
                doc = json.load(f)
            doc["self"]["files_dir"] = os.path.join(self.state, folder)
            with open(path, "w") as f:
                json.dump(doc, f)
        with self.relay.on_relay(LABEL), self.assertRaisesRegex(self.relay.RelayError, "files_dir .* is also where"):
            self.relay.load_config()

    def test_two_further_relays_that_share_a_token_both_stop_and_the_first_does_not(self):
        token = os.path.join(self.state, "relays", LABEL, "token")  # LABEL's, named by one before and one after it
        for other in ("alfa", "zeta"):
            self.write(other, "other", {}, endpoint="http://127.0.0.1:11", token_file=token)
            for label in (other, LABEL):
                with self.relay.on_relay(label), self.assertRaisesRegex(self.relay.RelayError, "token"):
                    self.relay.load_config()
            self.relay.load_config()
            shutil.rmtree(os.path.join(self.state, "relays", other))

    def test_the_first_relay_never_takes_a_further_ones_token_or_key(self):
        theirs = os.path.join(self.state, "relays", LABEL)
        link = os.path.join(self.state, "link")
        os.symlink(os.path.join(theirs, "token"), link)
        with open(self.first) as f:
            good = json.load(f)
        self.assertTrue(good["relay"]["token_file"])
        ways = [link, os.path.join(theirs, ".", "..", LABEL, "token")] + [p for p in (
            os.path.join(self.state, "RELAYS", LABEL, "token"), os.path.join(theirs, "TOKEN"),
            "/System/Volumes/Data" + os.path.realpath(os.path.join(theirs, "token"))) if os.path.exists(p)]
        for part, key, path in [("relay", "token_file", p) for p in ways] + [
                ("relay", "token_file", os.path.join(theirs, "token")), ("self", "key_file", os.path.join(theirs, "key"))]:
            with open(self.first, "w") as f:
                json.dump(dict(good, **{part: dict(good[part], **{key: path})}), f)
            with self.subTest(path), self.assertRaisesRegex(self.relay.RelayConfigError, key):
                self.relay.load_config()
        moved = os.path.join(self.state, "elsewhere")  # the further relay's folder is itself a link
        os.rename(theirs, moved)
        os.symlink(moved, theirs)
        with self.assertRaisesRegex(self.relay.RelayConfigError, "key_file"):
            self.relay.load_config()
        os.unlink(theirs)
        os.rename(moved, theirs)
        kept = os.path.join(self.state, "kept")  # the further relay's token is itself a link to a file elsewhere
        os.rename(os.path.join(theirs, "token"), kept)
        os.symlink(kept, os.path.join(theirs, "token"))
        for path in (os.path.join(theirs, "token"), link):
            with open(self.first, "w") as f:
                json.dump(dict(good, relay=dict(good["relay"], token_file=path)), f)
            with self.subTest(path), self.assertRaisesRegex(self.relay.RelayConfigError, "token_file"):
                self.relay.load_config()
        own = good["relay"]["token_file"]  # its own token, however it is written, is fine
        for path in (own, os.path.join(theirs, "..", "..", os.path.relpath(own, self.state))):
            with open(self.first, "w") as f:
                json.dump(dict(good, relay=dict(good["relay"], token_file=path)), f)
            with self.subTest(path):
                self.relay.load_config()
        with open(self.first, "w") as f:
            json.dump(dict(good, relay=dict(good["relay"], token_file=link)), f)
        os.unlink(self.second)  # one relay: read as it always was
        self.relay.load_config()

    def test_the_first_relays_check_works_from_a_deleted_folder(self):
        gone = os.path.join(self.state, "gone")
        os.mkdir(gone)
        self.addCleanup(os.chdir, os.getcwd())
        os.chdir(gone)
        os.rmdir(gone)
        self.relay.load_config()
        with open(self.first) as f:
            cfg = json.load(f)
        cfg["relay"]["token_file"] = os.path.join(self.state, "relays", LABEL, "token")
        with open(self.first, "w") as f:
            json.dump(cfg, f)
        with self.assertRaisesRegex(self.relay.RelayConfigError, "token_file"):
            self.relay.load_config()

    def test_a_broken_further_relay_does_not_stop_another_further_one(self):
        for other in ("alfa", "zeta"):
            path = self.write(other, "other", {}, endpoint="http://127.0.0.1:11")
            with open(path) as f:
                good = json.load(f)
            bad = ["[" * 200000, "{", "7"] + [json.dumps(dict(good, **{part: dict(good[part], **{key: "/x\0y"})}))
                                              for part, key in (("self", "files_dir"), ("self", "key_file"),
                                                                ("relay", "token_file"), ("relay", "endpoint"))]
            for text in bad:
                with open(path, "w") as f:
                    f.write(text)
                with self.subTest(other + " " + text[:200]), self.relay.on_relay(LABEL):
                    self.relay.load_config()
            shutil.rmtree(os.path.join(self.state, "relays", other))

    def test_a_broken_further_relay_holds_up_nothing_on_the_first(self):
        import fleet_relay_agent as agent
        with open(self.second) as f:
            good = json.load(f)
        for where, key, bad in (("peers", "twin", dict(good["peers"]["twin"], allow=["bad lane"])),
                                ("self", "previous_names", 5), ("relay", "endpoint", ["x"]), ("peers", "twin", 7),
                                ("self", "deep", 0)):
            doc = json.loads(json.dumps(good))
            doc[where][key] = bad
            with open(self.second, "w") as f:
                f.write(json.dumps(doc) if key != "deep" else "[" * 200000)
            with self.subTest("%s.%s" % (where, key)):
                self.assertEqual(self.relay.sender_ref("alpha"), "alpha:default")
                self.assertEqual(self.relay.typed_ref("alpha:default"), "alpha")
                self.relay.all_peers()
                out, err = io.StringIO(), io.StringIO()
                with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                    for verb in ("status", "check", "type"):
                        agent.main([verb])
                self.assertIn("fleet hub ", out.getvalue())  # the first relay's status, whatever the other one's says

    def test_a_refused_rename_tells_the_peer_nothing_about_this_box(self):
        with open(self.second) as f:
            doc = json.load(f)
        doc["relay"]["endpoint"] = "http://127.0.0.1:9"  # clashes with the first relay after this agent started
        with self.relay.on_relay(LABEL):
            cfg = self.relay.load_config()
            with open(self.second, "w") as f:
                json.dump(doc, f)
            with self.assertRaises(self.relay.RelayError) as why:
                self.relay.load_config()
            self.assertIn("default", str(why.exception))  # what must not be sent
            acks = []
            with mock.patch.object(self.relay, "_ack", lambda cfg, to, wid, status, detail: acks.append((status, detail))):
                got = self.relay._on_rename_notice(cfg, "twin", "twin", "w1", {"old": "twin", "new": "twain"}, None)
        self.assertEqual((got["status"], acks[0][0], len(acks)), ("refused", "refused", 1))
        self.assertIn("peer twin --renamed-to twain", acks[0][1])
        self.assertNotRegex(acks[0][1], r"default|hub|%s|127\.0\.0\.1|/" % re.escape(LABEL))

    def test_a_fleet_in_the_calendar_settings_is_never_guessed(self):
        import fleet_inbox
        self.write(LABEL, "annex", {"twin": self.twins[1], "bravo": self.relay.keygen()[1]})
        path = os.path.join(self.state, "inbox.toml")

        def read(primary, fleets, on=True):
            with open(path, "w") as f:
                f.write("[calendar_forward]\nenabled = %s\nprimary = %s\ningest_fleets = %s\n" % (
                    json.dumps(on), json.dumps(primary), json.dumps(fleets)))
            t = fleet_inbox.forward_config(path)
            return t["primary"], t["ingest_fleets"]
        self.assertEqual(read("hub", ["twin:default", "alpha", "twin:" + LABEL]), ("hub", ["twin", "alpha", "twin:" + LABEL]))
        self.assertEqual(read("twin:default", []), ("twin", []))
        self.assertEqual(read("elsewhere", []), ("elsewhere", []))  # no relay has it: as before
        for primary, fleets, want in (("hub", ["twin"], "write twin:default or twin:" + LABEL), ("twin", [], "twin:default"),
                                      ("annex", [], "write annex:default or annex:" + LABEL),
                                      ("hub", ["bravo"], "write bravo:default or bravo:" + LABEL)):
            with self.assertRaisesRegex(fleet_inbox.ConfigError, want):
                read(primary, fleets)
        self.assertEqual(read("twin", ["twin"], on=False), ("twin", ["twin"]))  # off is silent
        shutil.rmtree(os.path.join(self.state, "relays"))
        self.assertEqual(read("twin", ["alpha"]), ("twin", ["alpha"]))  # one relay: a bare name is all there is

    def test_routed_items_leave_only_through_their_own_relays_agent(self):
        import fleet_account_routing as routing
        import fleet_relay_file as files
        base._secret(os.path.join(self.state, "accounts.json"),
                     json.dumps({"accounts": ["me@example.com"], "route_by_account": True}))
        out = routing.root() / "out"
        out.mkdir(parents=True)
        item = {"id": "m1", "time": "2026-01-01T00:00:00Z", "subject": "s", "body": "b"}
        refs = ("twin", "twin:" + LABEL)
        for n, to in enumerate(refs):
            routing.write_private(out / ("%d.json" % n), json.dumps(
                {"to": to, "at": time.time(), "xfers": [], "kind": "mail", "account": "x@example.com", "item": item}))
        sent = []
        with mock.patch.object(files, "send_file", lambda frm, to, paths, **kw: sent.append(
                (self.relay.relay_label(), to)) or {}), mock.patch.object(routing, "enabled", lambda: True):
            with self.relay.on_relay(LABEL):
                routing.send_waiting()
            self.assertEqual(sent, [(LABEL, "INBOX-INTAKE@twin:" + LABEL)])
            routing.send_waiting()
        self.assertEqual(sent[1:], [("", "INBOX-INTAKE@twin:default")])

    def test_claims_from_two_relays_are_one_view_with_the_owners_relay_named(self):
        import fleet_accounts as accounts
        base._secret(os.path.join(self.state, "accounts.json"), json.dumps({"accounts": ["me@example.com"]}))
        self.assertEqual(accounts.lookup("me@example.com"), {"status": "local", "owner": "hub"})

        def here(found):
            return lambda candidate: found[self.relay.relay_label()]
        for found, want in (
                ({"": ([], []), LABEL: (["twin:" + LABEL], [])}, {"status": "owner", "owner": "twin:" + LABEL}),
                ({"": ([], ["alpha"]), LABEL: (["twin:" + LABEL], [])}, {"status": "owner", "owner": "twin:" + LABEL}),
                ({"": (["twin"], []), LABEL: (["twin:" + LABEL], [])}, {"status": "conflict", "owner": None}),
                ({"": ([], ["alpha"]), LABEL: ([], [])},
                 {"status": "incomplete", "owner": None, "missing": ["alpha"]})):
            with mock.patch.object(accounts, "_owners_here", here(found)):
                self.assertEqual(accounts.lookup("x@example.com"), want)
        cfg = self.relay.load_config()
        self.assertEqual(sorted(accounts._participants(cfg)), ["alpha", "twin"])
        with self.relay.on_relay(LABEL):
            self.assertEqual(accounts._participants(self.relay.load_config()), [])

    def drop(self, label, fleet, xfer, rec):
        with self.relay.on_relay(label):
            root = self.relay.relay_dir("files")
        d = os.path.join(root, fleet, xfer)
        os.makedirs(d)
        with open(os.path.join(d, "cal-events.jsonl"), "w") as f:
            f.write(json.dumps(rec) + "\n")
        with open(os.path.join(root, "index.jsonl"), "a") as f:
            f.write(json.dumps({"from": fleet, "to_lane": "INBOX", "xfer": xfer, "path": d,
                                "files": [{"name": "cal-events.jsonl"}]}) + "\n")
        return d

    def test_calendar_records_are_taken_only_from_the_twin_that_was_named(self):
        import fleet_calendar_ingest as ingest
        import fleet_calendar_trigger as trigger
        dirs = [self.drop(label, "twin", x * 32, {}) for label, x in (("", "a"), (LABEL, "b"))]
        self.assertEqual(ingest.locate("b" * 32)[0], "twin:" + LABEL)
        self.assertEqual(ingest.locate(dirs[0])[0], "twin")
        taken = []
        cfg = {"enabled": True, "primary": "hub", "ingest_fleets": ["twin:" + LABEL]}
        with mock.patch.object(ingest, "ingest", lambda f, x, p: taken.append((f, x)) or ([], 0)):
            trigger.ingest_all(cfg, True, False, sys.stdout, open(os.devnull, "w"))
            self.assertEqual(taken, [("twin:" + LABEL, "b" * 32)])
            trigger.ingest_all(dict(cfg, ingest_fleets=["twin"]), True, False, sys.stdout, open(os.devnull, "w"))
            self.assertEqual(taken[1:], [("twin", "a" * 32)])
            # `annex` is this fleet's name on the other relay: not the primary there unless the relay is named
            trigger.ingest_all(dict(cfg, primary="annex"), True, False, sys.stdout, open(os.devnull, "w"))
            self.assertEqual(len(taken), 2)

    def test_calendar_forward_goes_to_the_named_twin_under_that_relays_name(self):
        import fleet_calendar_forward as forward
        import fleet_inbox
        import fleet_relay_file as files
        sent = []
        with mock.patch.object(files, "send_file", lambda lane, to, paths, **kw: sent.append(
                (self.relay.relay_label(), to)) or {"xfer": "c" * 32}), \
                mock.patch.object(self.relay, "send", lambda lane, to, text, **kw: sent.append(
                    (self.relay.relay_label(), to, text))), \
                mock.patch.object(forward, "read_sources", lambda *a: {"cal": {"ok": True}}), \
                mock.patch.object(forward, "plan", lambda st, src, fleet, **kw: ([{"op": "upsert", "uid": fleet}], {})), \
                mock.patch.object(fleet_inbox, "load_config", lambda p: ({}, {})):
            for primary, label, me in (("twin", "", "hub"), ("twin:" + LABEL, LABEL, "annex")):
                cfg = dict(fleet_inbox.FORWARD_DEFAULTS, enabled=True, primary=primary)
                with mock.patch.object(fleet_inbox, "forward_config", lambda p, **kw: cfg):
                    self.assertEqual(forward.run(), 0)
                to = "INBOX@twin:" + (label or "default")
                self.assertEqual(sent[0], (label, to))
                self.assertEqual(sent[1][:2], (label, to))
                self.assertIn(" from %s: " % me, sent[1][2])
                del sent[:]
                shutil.rmtree(os.path.join(self.state, "calendar"), ignore_errors=True)

    def test_desk_restart_records_and_restarts_each_relays_agent(self):
        text = Path(ROOT, "bin", "fleet-desks-restart").read_text()
        functions = text[text.index("relay_one_of() {"):text.index("open_tabs() {")]
        for home, sid in ((self.state, "S1"), (os.path.join(self.state, "relays", LABEL), "S2")):
            os.makedirs(os.path.join(home, "relay", "agent"))
            with open(os.path.join(home, "relay", "agent", "side.json"), "w") as f:
                json.dump({"id": sid}, f)
        with open(os.path.join(self.state, "sides.jsonl"), "w") as f:
            for sid in ("S1", "S2", "S3"):
                f.write(json.dumps({"id": sid, "parent": "ROUTE", "status": "running", "pid": os.getpid(),
                                    "boundSec": 3600}) + "\n")
        calls = os.path.join(self.state, "calls")
        stub = os.path.join(self.state, "stub")
        with open(stub, "w") as f:
            f.write('#!/bin/sh\necho "$*" >> "%s"\necho "OK relay agent me S9 pid=1"\n' % calls)
        os.chmod(stub, 0o755)

        def sh(code):
            p = subprocess.run(["bash", "-euo", "pipefail", "-c", 'log() { :; }\n%s\n%s' % (functions, code)],
                               env=dict(os.environ, STATE=self.state, FLEET=stub, desk="ROUTE"), text=True,
                               stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=60)
            self.assertEqual(p.returncode, 0, p.stderr)
            return p.stdout

        import fleet_account_dialog as dialog
        import fleet_migration_desks as desks
        import fleet_side
        with mock.patch.object(fleet_side, "whose", lambda run: None):
            self.assertTrue(desks.side_run("ROUTE", Path(self.state)))  # S3 is a side run of its own
            sides = Path(self.state, "sides.jsonl")
            sides.write_text("".join(sides.read_text().splitlines(True)[:2]))
            self.assertFalse(desks.side_run("ROUTE", Path(self.state)))  # both relays' agents don't count
        self.assertEqual([pick for pick, home in dialog._relay_homes() if dialog._relay_parent("ROUTE", home)],
                         [["--relay", "default"], ["--relay", LABEL]])
        both = "S1 3600;S2 3600 " + LABEL
        self.assertEqual(sh("relay_side_of"), both)
        self.assertEqual(sh("relay_ids '%s'" % both), "S1, S2")
        self.assertEqual(sh("relay_missing '%s' 'S7 3600'" % both), "S2 3600 " + LABEL)
        note = sh("relay_again '%s'" % both)
        self.assertEqual(note.count("started again"), 2, note)
        with open(calls) as f:
            self.assertEqual(f.read().splitlines(), ["relay start --parent ROUTE --bound 3600 --relay default",
                                                     "relay start --parent ROUTE --bound 3600 --relay " + LABEL])
        # one relay: the entry, the record and the command of before #888
        shutil.rmtree(os.path.join(self.state, "relays"))
        os.unlink(calls)
        self.assertEqual(sh("relay_side_of"), "S1 3600")
        sh("relay_again 'S1 3600'")
        sh("relay_again 'S1 '")  # an old record of an agent with no bound
        with open(calls) as f:
            self.assertEqual(f.read().splitlines(), ["relay start --parent ROUTE --bound 3600", "relay start --parent ROUTE"])


if __name__ == "__main__":
    unittest.main()

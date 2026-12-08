#!/usr/bin/env python3
"""fleet relay: trust one named CA with the strict X.509 check relaxed for it only (issue #356).

Python 3.13+ sets VERIFY_X509_STRICT on ssl.create_default_context(), so OpenSSL rejects a slightly malformed root CA
(here: one with no keyUsage extension), as a TLS-intercepting proxy's root often is. `relay.trust_ca_file` in relay.json
(`--trust-ca-file` on `fleet relay init|join|admit|revoke`) names ONE CA file: a call that fails certificate
verification on the default strict context is retried on a context that trusts only that CA with the strict flag
cleared; hostname, expiry and chain checks stay on.

Stdlib plus the `openssl` CLI (certs are made per run in a mktemp dir). The relay stand-in is a small TLS HTTP server on
127.0.0.1 answering GET /v1/roster. The system trust store is replaced with SSL_CERT_FILE, so "the CA is trusted" is
real and the only reason left to fail is strictness. Cases go through the real entry point, `bin/fleet relay join`
(its registered probe), plus the agent's HttpRelayClient in a child process for the redirect case.

  control: a well-formed CA in the trust store passes with no option
  red:     the keyUsage-less CA in the trust store fails for strictness with no option (Python 3.13+)
  green:   a well-formed private CA outside the default store passes with --trust-ca-file
  green:   the same CA passes with --trust-ca-file, whether or not it is in the trust store
  still failing with the option: a cert from an unrelated CA, a hostname mismatch, a redirect (never followed)
  refused: a trust_ca_file holding two certificates, or none; relay.json keeps trust_ca_file across a join rerun

Run: env -u FLEET_ROLE python3 -m unittest test/test_relay_trust_ca.py
"""
import http.server
import json
import os
import shutil
import ssl
import subprocess
import sys
import tempfile
import threading
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import loopback_httpd  # noqa: E402

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
FLEET = os.path.join(ROOT, "bin", "fleet")
LIB = os.path.join(ROOT, "lib")
STRICT_DEFAULT = bool(ssl.create_default_context().verify_flags & getattr(ssl, "VERIFY_X509_STRICT", 0))
OPENSSL = shutil.which("openssl")

CA_CNF = """[req]
distinguished_name=dn
prompt=no
x509_extensions=v3
[dn]
CN=%s
[v3]
%s
"""
GOOD_CA_EXT = "basicConstraints=critical,CA:TRUE\nkeyUsage=critical,keyCertSign,cRLSign\nsubjectKeyIdentifier=hash\n"
BAD_CA_EXT = "basicConstraints=critical,CA:TRUE\nsubjectKeyIdentifier=hash\n"  # no keyUsage: strict mode refuses it
LEAF_EXT = ("subjectAltName=DNS:localhost\nauthorityKeyIdentifier=keyid\nbasicConstraints=CA:FALSE\n"
            "keyUsage=critical,digitalSignature,keyEncipherment\nextendedKeyUsage=serverAuth\n")


def _ossl(d, *args):
    p = subprocess.run([OPENSSL] + list(args), cwd=d, capture_output=True, text=True, timeout=60)
    if p.returncode != 0:
        raise AssertionError("openssl %s -> %d\n%s%s" % (" ".join(args), p.returncode, p.stdout, p.stderr))


def make_ca(d, name, ext):
    with open(os.path.join(d, name + ".cnf"), "w") as f:
        f.write(CA_CNF % ("Example " + name, ext))
    _ossl(d, "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-keyout", name + ".key", "-out", name + ".pem",
          "-days", "30", "-config", name + ".cnf")
    return os.path.join(d, name + ".pem")


def make_leaf(d, ca, name):
    with open(os.path.join(d, "leaf.ext"), "w") as f:
        f.write(LEAF_EXT)
    _ossl(d, "req", "-newkey", "rsa:2048", "-nodes", "-keyout", name + ".key", "-out", name + ".csr",
          "-subj", "/CN=localhost")
    _ossl(d, "x509", "-req", "-in", name + ".csr", "-CA", ca + ".pem", "-CAkey", ca + ".key", "-CAcreateserial",
          "-out", name + ".pem", "-days", "10", "-extfile", "leaf.ext")
    return os.path.join(d, name + ".pem"), os.path.join(d, name + ".key")


class _Handler(http.server.BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def do_GET(self):
        if self.path.startswith("/v1/roster"):
            body = json.dumps({"fleets": [{"name": "alpha"}]}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        self.send_response(302)  # every other path redirects: a client must never follow it with the bearer
        self.send_header("Location", "https://localhost:%d/v1/roster" % self.server.server_address[1])
        self.send_header("Content-Length", "0")
        self.end_headers()


class TLSRelay:
    def __init__(self, cert, key):
        self.srv = loopback_httpd.ThreadingServer(("127.0.0.1", 0), _Handler)
        sc = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        sc.load_cert_chain(cert, key)
        self.srv.socket = sc.wrap_socket(self.srv.socket, server_side=True)
        self.port = self.srv.server_address[1]
        self.t = threading.Thread(target=self.srv.serve_forever, daemon=True)
        self.t.start()

    def url(self, host="localhost"):
        return "https://%s:%d" % (host, self.port)

    def close(self):
        self.srv.shutdown()
        self.srv.server_close()


@unittest.skipUnless(OPENSSL, "needs the openssl CLI to make test certificates")
class TrustOneCA(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.root = tempfile.mkdtemp(prefix="tafk-trustca-")
        d = cls.certs = os.path.join(cls.root, "certs")
        os.makedirs(d)
        cls.good_ca = make_ca(d, "goodca", GOOD_CA_EXT)
        cls.bad_ca = make_ca(d, "badca", BAD_CA_EXT)
        cls.other_ca = make_ca(d, "otherca", BAD_CA_EXT)
        cls.relays = {}
        for ca in ("goodca", "badca", "otherca"):
            cert, key = make_leaf(d, ca, "leaf-" + ca)
            cls.relays[ca] = TLSRelay(cert, key)
        cls.store_good = cls._bundle("store-good.pem", [cls.good_ca])
        cls.store_bad = cls._bundle("store-bad.pem", [cls.good_ca, cls.bad_ca])
        cls.two_certs = cls._bundle("two.pem", [cls.bad_ca, cls.other_ca])
        cls.empty = cls._bundle("empty.pem", [])

    @classmethod
    def _bundle(cls, name, files):
        p = os.path.join(cls.certs, name)
        with open(p, "w") as out:
            for f in files:
                with open(f) as i:
                    out.write(i.read())
        return p

    @classmethod
    def tearDownClass(cls):
        for r in cls.relays.values():
            r.close()
        shutil.rmtree(cls.root, ignore_errors=True)

    def setUp(self):
        self.state = tempfile.mkdtemp(prefix="state-", dir=self.root)
        self.home = tempfile.mkdtemp(prefix="home-", dir=self.root)

    def env(self, store, capath=None):
        env = {k: v for k, v in os.environ.items()
               if not k.startswith(("FLEET_", "TAFK_")) and k not in ("SSL_CERT_DIR", "SSL_CERT_FILE", "TMUX")}
        env.update(FLEET_STATE=self.state, HOME=self.home)
        if store is not None:
            env["SSL_CERT_FILE"] = store
            env["SSL_CERT_DIR"] = capath or os.path.join(self.root, "no-such-dir")
        return env

    def join(self, relay, store, *extra, host="localhost", check=True, capath=None):
        args = [FLEET, "relay", "join", "--name", "alpha", "--endpoint", self.relays[relay].url(host), "--no-tools"]
        p = subprocess.run(args + list(extra), env=self.env(store, capath), capture_output=True, text=True, timeout=60)
        out = p.stdout + p.stderr
        if check and p.returncode != 0:
            raise AssertionError("join -> %d\n%s" % (p.returncode, out))
        return p.returncode, out

    def assertJoined(self, out):
        self.assertIn("registered", out)
        self.assertIn("OK joined alpha on", out, out)

    def assertNotJoined(self, out, why=None):
        self.assertNotIn("OK joined alpha on", out, out)
        self.assertIn("JOIN INCOMPLETE", out, out)
        if why:
            self.assertIn(why, out, out)

    def test_control_well_formed_ca_passes_without_option(self):
        _, out = self.join("goodca", self.store_good)
        self.assertJoined(out)

    def test_red_malformed_ca_fails_strict_without_option(self):
        _, out = self.join("badca", self.store_bad)
        if STRICT_DEFAULT:
            self.assertNotJoined(out, "key usage")
        else:  # before Python 3.13 the default context is not strict: nothing to fix there
            self.assertJoined(out)

    def test_private_ca_requires_the_option_when_missing_from_the_default_store(self):
        _, out = self.join("goodca", self.bad_ca)
        self.assertNotJoined(out, "certificate verify failed")
        _, out = self.join("goodca", self.bad_ca, "--trust-ca-file", self.good_ca)
        self.assertJoined(out)

    def test_default_store_still_checks_hostname(self):
        _, out = self.join("goodca", self.good_ca, host="127.0.0.1")
        self.assertNotJoined(out, "certificate verify failed")

    def test_unset_store_uses_default_trust(self):
        _, out = self.join("goodca", None)
        self.assertNotJoined(out, "certificate verify failed")

    def test_default_file_and_directory_are_independent(self):
        capath = os.path.join(self.state, "cert-dir")
        os.mkdir(capath)
        ca_hash = subprocess.check_output([OPENSSL, "x509", "-subject_hash", "-noout", "-in", self.good_ca],
                                          text=True, timeout=30).strip()
        shutil.copyfile(self.good_ca, os.path.join(capath, ca_hash + ".0"))
        missing = os.path.join(self.root, "no-such-file")
        for store in (missing, self.empty):
            with self.subTest(store=store):
                _, out = self.join("goodca", store, capath=capath)
                self.assertJoined(out)

    def test_default_directory_can_be_a_list(self):
        empty_dir = os.path.join(self.state, "empty-dir")
        ca_dir = os.path.join(self.state, "ca-dir")
        for directory in (empty_dir, ca_dir):
            os.mkdir(directory)
        ca_hash = subprocess.check_output([OPENSSL, "x509", "-subject_hash", "-noout", "-in", self.good_ca],
                                          text=True, timeout=30).strip()
        shutil.copyfile(self.good_ca, os.path.join(ca_dir, ca_hash + ".0"))
        _, out = self.join("goodca", self.empty, capath=empty_dir)
        self.assertNotJoined(out, "certificate verify failed")
        _, out = self.join("goodca", self.empty, capath=os.pathsep.join((empty_dir, ca_dir)))
        self.assertJoined(out)

    def test_private_file_replaces_default_roots(self):
        code = """import sys, ssl, urllib.request
sys.path.insert(0, sys.argv[1])
from fleet_relay_agent import _default_relay_opener
handler = next(h for h in _default_relay_opener().handlers if isinstance(h, urllib.request.HTTPSHandler))
context = handler._context if handler._context is not None else ssl.create_default_context()
expected = ssl.PEM_cert_to_DER_cert(open(sys.argv[2]).read())
assert context.get_ca_certs(binary_form=True) == [expected], context.cert_store_stats()
"""
        p = subprocess.run([sys.executable, "-c", code, LIB, self.good_ca],
                           env=self.env(self.good_ca), capture_output=True, text=True, timeout=60)
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)

    def test_green_malformed_ca_passes_with_option(self):
        _, out = self.join("badca", self.store_bad, "--trust-ca-file", self.bad_ca)
        self.assertJoined(out)
        with open(os.path.join(self.state, "relay.json")) as f:
            self.assertEqual(json.load(f)["relay"]["trust_ca_file"], os.path.abspath(self.bad_ca))

    def test_green_ca_not_in_system_store_passes_with_option(self):
        _, out = self.join("badca", self.store_good, "--trust-ca-file", self.bad_ca)
        self.assertJoined(out)

    def test_rerun_keeps_trust_ca_file_and_still_joins(self):
        self.join("badca", self.store_bad, "--trust-ca-file", self.bad_ca)
        _, out = self.join("badca", self.store_bad)  # no flag: relay.json's trust_ca_file is used
        self.assertJoined(out)
        with open(os.path.join(self.state, "relay.json")) as f:
            self.assertEqual(json.load(f)["relay"]["trust_ca_file"], os.path.abspath(self.bad_ca))

    def test_unrelated_ca_still_fails_with_option(self):
        _, out = self.join("otherca", self.store_bad, "--trust-ca-file", self.bad_ca)
        self.assertNotJoined(out, "certificate verify failed")

    def test_hostname_mismatch_still_fails_with_option(self):
        _, out = self.join("badca", self.store_bad, "--trust-ca-file", self.bad_ca, host="127.0.0.1")
        self.assertNotJoined(out, "certificate verify failed")
        self.assertIn("127.0.0.1", out.split("certificate verify failed", 1)[1].splitlines()[0])

    def test_bundle_of_two_certs_is_refused(self):
        rc, out = self.join("badca", self.store_bad, "--trust-ca-file", self.two_certs, check=False)
        self.assertNotEqual(rc, 0, out)
        self.assertIn("exactly one", out)
        self.assertFalse(os.path.exists(os.path.join(self.state, "relay.json")), "a refused flag writes nothing")

    def test_file_with_no_cert_is_refused(self):
        rc, out = self.join("badca", self.store_bad, "--trust-ca-file", self.empty, check=False)
        self.assertNotEqual(rc, 0, out)
        self.assertIn("exactly one", out)

    def test_redirect_is_not_followed_on_the_relaxed_path(self):
        code = ("import sys; sys.path.insert(0, %r); import fleet_relay_agent as a, fleet_relay as r\n"
                "c = a.HttpRelayClient(%r, 'tok', trust_ca_file=%r)\n"
                "print('roster', c.roster()['fleets'][0]['name'])\n"
                "try:\n    c._call('GET', '/v1/elsewhere')\n    print('FOLLOWED')\n"
                "except r.RelayHTTPError as e:\n    print('refused', e.status)\n"
                % (LIB, self.relays["badca"].url(), self.bad_ca))
        p = subprocess.run([sys.executable, "-c", code], env=self.env(self.store_bad), capture_output=True,
                           text=True, timeout=60)
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        self.assertIn("roster alpha", p.stdout)
        self.assertIn("refused 302", p.stdout)
        self.assertNotIn("FOLLOWED", p.stdout)


if __name__ == "__main__":
    unittest.main()

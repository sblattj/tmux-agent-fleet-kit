// Runs the Cloudflare relay Worker (deploy/relay/cloudflare/relay/src/index.js) in Bun against a fake Durable Object
// storage backed by bun:sqlite, so test/test_relay_cf_storage.py can check two things no `wrangler dev` run shows:
//
//   rows: how many rows each request's statements scan in full (EXPLAIN QUERY PLAN "SCAN <table>" without an index
//         counts that table's size), the cost Cloudflare bills as rows read.
//   quota: what a client gets when storage throws Cloudflare's free-tier quota error, from the object's first
//          statement or from a handler's.
//
// Usage: bun test/relay_cf_storage_harness.mjs <index.js> <case>; prints one JSON object on stdout.
import { Database } from "bun:sqlite";

const [indexPath, which] = process.argv.slice(2);
const mod = await import(indexPath);
const QUOTA = "Exceeded allowed rows read in Durable Objects free tier.";

class FakeSql {
  constructor() {
    this.db = new Database(":memory:");
    this.scanned = 0;
    this.failAt = null; // a predicate on the statement text; a match throws the quota error
    this.quotaText = QUOTA;
  }
  exec(query, ...params) {
    if (this.failAt && this.failAt(query)) throw new Error(this.quotaText);
    const q = query.trim();
    if (/;\s*\S/.test(q)) {
      // a multi-statement script (the schema): no parameters, no rows
      this.db.exec(q);
      return { toArray: () => [] };
    }
    for (const row of this.db.query("EXPLAIN QUERY PLAN " + q).all(...params)) {
      const m = /^SCAN (\w+)(.*)$/.exec(row.detail);
      if (m && !/USING (COVERING )?INDEX/.test(m[2])) {
        this.scanned += this.db.query(`SELECT COUNT(*) AS n FROM ${m[1]}`).get().n;
      }
    }
    const rows = this.db.query(q).all(...params);
    return { toArray: () => rows };
  }
}

async function sha256hex(text) {
  const buf = await crypto.subtle.digest("SHA-256", new TextEncoder().encode(text));
  return [...new Uint8Array(buf)].map((b) => b.toString(16).padStart(2, "0")).join("");
}

function b64(n) {
  return Buffer.from(new Uint8Array(n).map((_, i) => (i * 7 + n) & 255)).toString("base64");
}

function hex32(i) {
  return i.toString(16).padStart(32, "0");
}

// One Worker with its Durable Object built on the first request through it, the way Cloudflare builds it.
function world(sql) {
  let obj = null;
  const env = { RELAY_TTL_SECONDS: "604800", RELAY_ADMIN_TOKEN_SHA256: "" };
  env.RELAY = {
    idFromName: () => "relay",
    get: () => ({
      fetch: async (req) => {
        if (!obj) obj = new mod.Relay({ storage: { sql, transactionSync: (fn) => fn() } }, env);
        return obj.fetch(req);
      },
    }),
  };
  return {
    call: (method, path, token, body) =>
      mod.default.fetch(
        new Request("http://relay.test" + path, {
          method,
          headers: Object.assign(
            { "content-type": "application/json" },
            token ? { authorization: "Bearer " + token } : {},
          ),
          body: body === undefined ? undefined : JSON.stringify(body),
        }),
        env,
      ),
  };
}

async function outcome(res) {
  const text = await res.text();
  let body = null;
  try {
    body = JSON.parse(text);
  } catch {}
  return { status: res.status, body, text: body ? null : text.slice(0, 200) };
}

async function admitted(sql, w, names) {
  await w.call("GET", "/v1/health"); // builds the object, so its schema exists
  const tokens = {};
  for (const n of names) {
    tokens[n] = "tok-" + n;
    sql.exec(
      "INSERT INTO fleets (name, pub, token_sha256, admitted_at) VALUES (?, ?, ?, ?)",
      n,
      b64(32),
      await sha256hex(tokens[n]),
      1,
    );
  }
  return tokens;
}

function wire(id, from, to) {
  return { v: 1, id, from, to, ts: 1, eph: b64(32), nonce: b64(12), ct: b64(48) };
}

const cases = {
  // N live rows already in seen and messages (another recipient's mail); then what one send, one duplicate send,
  // one recv and one ack each scan in full.
  async rows() {
    const N = 3000;
    const sql = new FakeSql();
    const w = world(sql);
    const tok = await admitted(sql, w, ["alpha", "bravo", "charlie"]);
    const now = Date.now();
    for (let i = 0; i < N; i++) {
      sql.exec("INSERT INTO seen (id, accepted_at) VALUES (?, ?)", hex32(i + 1), now);
      sql.exec(
        "INSERT INTO messages (cursor, recipient, sender, id, body, accepted_at) VALUES (?, ?, ?, ?, ?, ?)",
        String(i + 1).padStart(20, "0"),
        "charlie",
        "alpha",
        hex32(i + 1),
        JSON.stringify(wire(hex32(i + 1), "alpha", "charlie")),
        now,
      );
    }
    sql.exec("INSERT OR REPLACE INTO meta (k, v) VALUES ('seq', ?)", N);
    const out = { tableRows: N };
    const step = async (key, fn) => {
      sql.scanned = 0;
      const r = await fn();
      out[key] = { status: r.status, scanned: sql.scanned };
    };
    await step("send", () => w.call("POST", "/v1/send", tok.alpha, wire(hex32(N + 1), "alpha", "bravo")));
    await step("send2", () => w.call("POST", "/v1/send", tok.alpha, wire(hex32(N + 2), "alpha", "bravo")));
    await step("dup", () => w.call("POST", "/v1/send", tok.alpha, wire(hex32(N + 1), "alpha", "bravo")));
    await step("recv", () => w.call("GET", "/v1/recv?after=&wait=0", tok.bravo));
    await step("ack", () => w.call("POST", "/v1/ack", tok.bravo, { cursor: String(N + 2).padStart(20, "0") }));
    // Control: a statement no index serves must count a whole table, or the counter checks nothing.
    sql.scanned = 0;
    sql.exec("SELECT COUNT(*) AS n FROM messages WHERE body LIKE ?", "%never%");
    out.control = sql.scanned;
    return out;
  },

  // Rows past the TTL still go: an expired seen id is accepted again (not a duplicate) and the expired rows are pruned.
  async expiry() {
    const sql = new FakeSql();
    const w = world(sql);
    const tok = await admitted(sql, w, ["alpha", "bravo"]);
    const old = Date.now() - 604800 * 1000 - 5000;
    sql.exec("INSERT INTO seen (id, accepted_at) VALUES (?, ?)", hex32(7), old);
    sql.exec(
      "INSERT INTO messages (cursor, recipient, sender, id, body, accepted_at) VALUES (?, ?, ?, ?, ?, ?)",
      String(1).padStart(20, "0"),
      "bravo",
      "alpha",
      hex32(9),
      JSON.stringify(wire(hex32(9), "alpha", "bravo")),
      old,
    );
    sql.exec("INSERT OR REPLACE INTO meta (k, v) VALUES ('seq', 1)");
    const r = await outcome(await w.call("POST", "/v1/send", tok.alpha, wire(hex32(7), "alpha", "bravo")));
    const recv = await outcome(await w.call("GET", "/v1/recv?after=&wait=0", tok.bravo));
    return {
      send: r,
      recvIds: (recv.body && recv.body.messages ? recv.body.messages : []).map((m) => m.id),
      expiredSeen: sql.db.query("SELECT COUNT(*) AS n FROM seen WHERE accepted_at = ?").get(old).n,
      expiredMessages: sql.db.query("SELECT COUNT(*) AS n FROM messages WHERE accepted_at = ?").get(old).n,
    };
  },

  // Storage over quota from the object's first statement (Cloudflare builds the object per request then).
  async quotaFirst() {
    const sql = new FakeSql();
    sql.failAt = () => true;
    const w = world(sql);
    const res = {};
    for (const [k, m, p] of [["health", "GET", "/v1/health"], ["recv", "GET", "/v1/recv?wait=0"],
                             ["send", "POST", "/v1/send"]]) {
      try {
        const r = await w.call(m, p, "tok-x", m === "POST" ? wire(hex32(1), "alpha", "bravo") : undefined);
        res[k] = Object.assign(await outcome(r), { retryAfter: r.headers.get("retry-after") });
      } catch (e) {
        res[k] = { threw: String(e && e.message) };
      }
    }
    return res;
  },

  // Storage full (no daily reset): still the clear 503, without the reset hint or Retry-After.
  async quotaFull() {
    const sql = new FakeSql();
    const w = world(sql);
    const tok = await admitted(sql, w, ["alpha", "bravo"]);
    sql.quotaText = "database or disk is full: SQLITE_FULL";
    sql.failAt = (q) => /INSERT/.test(q);
    const r = await w.call("POST", "/v1/send", tok.alpha, wire(hex32(1), "alpha", "bravo"));
    return { send: Object.assign(await outcome(r), { retryAfter: r.headers.get("retry-after") }) };
  },

  // Storage over quota inside a handler, after the object was built.
  async quotaHandler() {
    const sql = new FakeSql();
    const w = world(sql);
    const tok = await admitted(sql, w, ["alpha", "bravo"]);
    sql.failAt = (q) => /FROM messages/.test(q);
    try {
      const r = await w.call("GET", "/v1/recv?after=&wait=0", tok.bravo);
      return { recv: Object.assign(await outcome(r), { retryAfter: r.headers.get("retry-after") }) };
    } catch (e) {
      return { recv: { threw: String(e && e.message) } };
    }
  },

  // Any other storage error stays an opaque JSON 500, never the error text.
  async otherError() {
    const sql = new FakeSql();
    const w = world(sql);
    const tok = await admitted(sql, w, ["alpha", "bravo"]);
    sql.exec = () => {
      throw new TypeError("secret detail");
    };
    const r = await w.call("GET", "/v1/recv?after=&wait=0", tok.bravo);
    return { recv: await outcome(r) };
  },
};

if (!cases[which]) {
  console.error("unknown case " + which);
  process.exit(2);
}
console.log(JSON.stringify(await cases[which]()));

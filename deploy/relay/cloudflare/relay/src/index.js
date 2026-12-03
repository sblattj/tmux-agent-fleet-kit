// Fleet-to-fleet relay, Cloudflare arm.
//
// The Worker forwards every request to exactly one Durable Object instance
// (idFromName("relay")). The object keeps all state in its SQLite storage and
// wakes held /v1/recv requests from memory when a matching send arrives.
//
// The relay only ever sees sealed envelopes. It never logs `ct` or tokens and
// stores only the SHA-256 of each fleet token.

const MAX_BODY = 65536;
const MAX_WAIT = 25;
const MAX_BATCH = 100;
const DEFAULT_TTL = 604800;
const CURSOR_WIDTH = 20;

const NAME_RE = /^[a-z0-9][a-z0-9-]{0,31}$/;
const ID_RE = /^[0-9a-f]{32}$/;
const SHA_RE = /^[0-9a-f]{64}$/;
const B64_RE = /^(?:[A-Za-z0-9+/]{4})*(?:[A-Za-z0-9+/]{2}==|[A-Za-z0-9+/]{3}=)?$/;
const WAIT_RE = /^[0-9]+$/;

export default {
  async fetch(request, env) {
    const id = env.RELAY.idFromName("relay");
    return env.RELAY.get(id).fetch(request);
  },
};

// ---------- helpers ----------

class HttpError extends Error {
  constructor(status, message) {
    super(message);
    this.status = status;
  }
}

function json(status, obj) {
  return new Response(JSON.stringify(obj), {
    status,
    headers: { "content-type": "application/json" },
  });
}

function fail(status, message) {
  return json(status, { ok: false, error: message });
}

async function sha256hex(text) {
  const buf = await crypto.subtle.digest("SHA-256", new TextEncoder().encode(text));
  return [...new Uint8Array(buf)].map((b) => b.toString(16).padStart(2, "0")).join("");
}

function constantTimeEqual(a, b) {
  if (a.length !== b.length) return false;
  let diff = 0;
  for (let i = 0; i < a.length; i++) diff |= a.charCodeAt(i) ^ b.charCodeAt(i);
  return diff === 0;
}

// Strict standard-alphabet, padded base64; returns decoded length or -1.
function b64len(s) {
  if (typeof s !== "string" || s.length % 4 !== 0 || !B64_RE.test(s)) return -1;
  try {
    return atob(s).length;
  } catch {
    return -1;
  }
}

function bearer(request) {
  const h = request.headers.get("authorization") || "";
  const m = /^Bearer[ ]+(\S+)\s*$/i.exec(h);
  return m ? m[1] : null;
}

// Reads at most MAX_BODY + 1 bytes; flags anything larger as too big.
async function readBody(request) {
  if (!request.body) return { bytes: new Uint8Array(0), tooBig: false };
  const reader = request.body.getReader();
  const chunks = [];
  let total = 0;
  for (;;) {
    const { done, value } = await reader.read();
    if (done) break;
    total += value.byteLength;
    if (total > MAX_BODY) {
      try {
        await reader.cancel();
      } catch {}
      return { bytes: null, tooBig: true };
    }
    chunks.push(value);
  }
  const bytes = new Uint8Array(total);
  let off = 0;
  for (const c of chunks) {
    bytes.set(c, off);
    off += c.byteLength;
  }
  return { bytes, tooBig: false };
}

function parseObject(bytes) {
  let obj;
  try {
    obj = JSON.parse(new TextDecoder("utf-8", { fatal: true }).decode(bytes));
  } catch {
    return null;
  }
  if (obj === null || typeof obj !== "object" || Array.isArray(obj)) return null;
  return obj;
}

function pad(n) {
  return String(n).padStart(CURSOR_WIDTH, "0");
}

// ---------- Durable Object ----------

export class Relay {
  constructor(ctx, env) {
    this.ctx = ctx;
    this.env = env;
    this.sql = ctx.storage.sql;
    this.waiters = new Map(); // fleet name -> Set<() => void>
    const ttl = parseInt(env.RELAY_TTL_SECONDS || "", 10);
    this.ttlMs = (Number.isFinite(ttl) && ttl > 0 ? ttl : DEFAULT_TTL) * 1000;
    this.sql.exec(`
      CREATE TABLE IF NOT EXISTS fleets (
        name TEXT PRIMARY KEY,
        pub TEXT NOT NULL,
        token_sha256 TEXT NOT NULL UNIQUE,
        admitted_at INTEGER NOT NULL
      );
      CREATE TABLE IF NOT EXISTS messages (
        cursor TEXT PRIMARY KEY,
        recipient TEXT NOT NULL,
        sender TEXT NOT NULL,
        id TEXT NOT NULL,
        body TEXT NOT NULL,
        accepted_at INTEGER NOT NULL
      );
      CREATE INDEX IF NOT EXISTS messages_by_recipient ON messages (recipient, cursor);
      CREATE TABLE IF NOT EXISTS seen (
        id TEXT PRIMARY KEY,
        accepted_at INTEGER NOT NULL
      );
      CREATE TABLE IF NOT EXISTS meta (
        k TEXT PRIMARY KEY,
        v INTEGER NOT NULL
      );
    `);
  }

  async fetch(request) {
    let res;
    try {
      res = await this.route(request);
    } catch (e) {
      if (e instanceof HttpError) res = fail(e.status, e.message);
      else {
        console.log(`relay error: ${e && e.name}`);
        res = fail(500, "internal error");
      }
    }
    return res;
  }

  async route(request) {
    const url = new URL(request.url);
    const path = url.pathname;
    const method = request.method;

    if (path === "/v1/health" && method === "GET") return json(200, { ok: true });
    if (path === "/v1/send" && method === "POST") return this.send(request);
    if (path === "/v1/recv" && method === "GET") return this.recv(request, url);
    if (path === "/v1/ack" && method === "POST") return this.ack(request);
    if (path === "/v1/roster" && method === "GET") return this.roster(request);
    if (path === "/v1/admin/fleets" && method === "POST") return this.admit(request);
    const m = /^\/v1\/admin\/fleets\/([^/]+)$/.exec(path);
    if (m && method === "DELETE") return this.revoke(request, m[1]);
    return fail(404, "not found");
  }

  // ----- auth -----

  // The admin token comes either as a secret (RELAY_ADMIN_TOKEN, deployed) or
  // as its SHA-256 hex (RELAY_ADMIN_TOKEN_SHA256, used by run_local.sh).
  async adminDigest() {
    if (this._adminDigest !== undefined) return this._adminDigest;
    const t = this.env.RELAY_ADMIN_TOKEN;
    const h = (this.env.RELAY_ADMIN_TOKEN_SHA256 || "").trim().toLowerCase();
    if (typeof t === "string" && t !== "") this._adminDigest = await sha256hex(t);
    else if (SHA_RE.test(h)) this._adminDigest = h;
    else this._adminDigest = null;
    return this._adminDigest;
  }

  // Returns the fleet name for a valid fleet token, else throws 401.
  async fleetAuth(request) {
    const token = bearer(request);
    if (!token) throw new HttpError(401, "unauthorized");
    const digest = await sha256hex(token);
    const admin = await this.adminDigest();
    if (admin && constantTimeEqual(admin, digest)) throw new HttpError(401, "unauthorized");
    const name = this.fleetByDigest(digest);
    if (!name) throw new HttpError(401, "unauthorized");
    return { name, digest };
  }

  fleetByDigest(digest) {
    const rows = this.sql.exec("SELECT name FROM fleets WHERE token_sha256 = ?", digest).toArray();
    return rows.length ? rows[0].name : null;
  }

  async adminAuth(request) {
    const token = bearer(request);
    const admin = await this.adminDigest();
    if (!token || !admin) throw new HttpError(401, "unauthorized");
    if (!constantTimeEqual(admin, await sha256hex(token))) throw new HttpError(401, "unauthorized");
  }

  async jsonBody(request) {
    const { bytes, tooBig } = await readBody(request);
    if (tooBig) throw new HttpError(413, "body too large");
    const obj = parseObject(bytes);
    if (!obj) throw new HttpError(400, "body must be a JSON object");
    return obj;
  }

  // ----- storage helpers -----

  prune(now) {
    const cutoff = now - this.ttlMs;
    this.sql.exec("DELETE FROM messages WHERE accepted_at <= ?", cutoff);
    this.sql.exec("DELETE FROM seen WHERE accepted_at <= ?", cutoff);
  }

  nextCursor() {
    const rows = this.sql.exec("SELECT v FROM meta WHERE k = 'seq'").toArray();
    const next = (rows.length ? rows[0].v : 0) + 1;
    this.sql.exec("INSERT OR REPLACE INTO meta (k, v) VALUES ('seq', ?)", next);
    return pad(next);
  }

  fetchMessages(name, after) {
    const live = Date.now() - this.ttlMs;
    const rows = this.sql
      .exec(
        "SELECT cursor, body FROM messages WHERE recipient = ? AND cursor > ? AND accepted_at > ? ORDER BY cursor LIMIT ?",
        name,
        after,
        live,
        MAX_BATCH,
      )
      .toArray();
    return rows.map((r) => Object.assign(JSON.parse(r.body), { cursor: r.cursor }));
  }

  wake(name) {
    const set = this.waiters.get(name);
    if (!set) return;
    this.waiters.delete(name);
    for (const fn of set) fn();
  }

  // ----- endpoints -----

  async send(request) {
    const { name } = await this.fleetAuth(request);
    const b = await this.jsonBody(request);
    if (
      b.v !== 1 ||
      typeof b.id !== "string" ||
      !ID_RE.test(b.id) ||
      !Number.isInteger(b.ts) ||
      typeof b.from !== "string" ||
      typeof b.to !== "string" ||
      b64len(b.eph) !== 32 ||
      b64len(b.nonce) !== 12 ||
      b64len(b.ct) < 16
    ) {
      throw new HttpError(400, "malformed message");
    }
    if (b.from !== name) throw new HttpError(403, "from does not match token");
    const to = this.sql.exec("SELECT name FROM fleets WHERE name = ?", b.to).toArray();
    if (!to.length) throw new HttpError(404, "unknown recipient");

    const now = Date.now();
    this.prune(now);
    const seen = this.sql.exec("SELECT 1 FROM seen WHERE id = ?", b.id).toArray();
    if (seen.length) return json(200, { ok: true, id: b.id, dup: true });

    const stored = {
      v: 1,
      id: b.id,
      from: b.from,
      to: b.to,
      ts: b.ts,
      eph: b.eph,
      nonce: b.nonce,
      ct: b.ct,
    };
    const cursor = this.nextCursor();
    this.sql.exec("INSERT INTO seen (id, accepted_at) VALUES (?, ?)", b.id, now);
    this.sql.exec(
      "INSERT INTO messages (cursor, recipient, sender, id, body, accepted_at) VALUES (?, ?, ?, ?, ?, ?)",
      cursor,
      b.to,
      b.from,
      b.id,
      JSON.stringify(stored),
      now,
    );
    this.wake(b.to);
    return json(200, { ok: true, id: b.id });
  }

  async recv(request, url) {
    const { name, digest } = await this.fleetAuth(request);
    const afterRaw = url.searchParams.get("after");
    const after = afterRaw === null ? "" : afterRaw;
    const waitRaw = url.searchParams.get("wait");
    let wait = 0;
    if (waitRaw !== null) {
      if (!WAIT_RE.test(waitRaw)) throw new HttpError(400, "wait must be a non-negative integer");
      wait = Math.min(parseInt(waitRaw, 10), MAX_WAIT);
    }

    let messages = this.fetchMessages(name, after);
    const deadline = Date.now() + wait * 1000;
    while (!messages.length) {
      const left = deadline - Date.now();
      if (left <= 0) break;
      await new Promise((resolve) => {
        let set = this.waiters.get(name);
        if (!set) {
          set = new Set();
          this.waiters.set(name, set);
        }
        const done = () => {
          clearTimeout(timer);
          const s = this.waiters.get(name);
          if (s) {
            s.delete(done);
            if (!s.size) this.waiters.delete(name);
          }
          resolve();
        };
        const timer = setTimeout(done, left);
        set.add(done);
      });
      // A revoke or token change while we were held ends the request with 401.
      if (this.fleetByDigest(digest) !== name) throw new HttpError(401, "unauthorized");
      messages = this.fetchMessages(name, after);
    }
    const cursor = messages.length ? messages[messages.length - 1].cursor : after;
    return json(200, { messages, cursor });
  }

  async ack(request) {
    const { name } = await this.fleetAuth(request);
    const b = await this.jsonBody(request);
    if (typeof b.cursor !== "string") throw new HttpError(400, "cursor must be a string");
    this.sql.exec("DELETE FROM messages WHERE recipient = ? AND cursor <= ?", name, b.cursor);
    return json(200, { ok: true });
  }

  async roster(request) {
    await this.fleetAuth(request);
    const fleets = this.sql
      .exec("SELECT name, pub, admitted_at FROM fleets ORDER BY name")
      .toArray()
      .map((r) => ({ name: r.name, pub: r.pub, admitted_at: r.admitted_at }));
    return json(200, { fleets });
  }

  async admit(request) {
    await this.adminAuth(request);
    const b = await this.jsonBody(request);
    if (typeof b.name !== "string" || !NAME_RE.test(b.name)) throw new HttpError(400, "bad name");
    if (b64len(b.pub) !== 32) throw new HttpError(400, "bad pub");
    if (typeof b.token_sha256 !== "string" || !SHA_RE.test(b.token_sha256)) {
      throw new HttpError(400, "bad token_sha256");
    }
    const admin = await this.adminDigest();
    if (admin && constantTimeEqual(admin, b.token_sha256)) {
      throw new HttpError(400, "token_sha256 must not be the admin token");
    }
    const owner = this.fleetByDigest(b.token_sha256);
    if (owner && owner !== b.name) throw new HttpError(400, "token_sha256 already in use");

    const existing = this.sql.exec("SELECT admitted_at FROM fleets WHERE name = ?", b.name).toArray();
    if (existing.length) {
      this.sql.exec(
        "UPDATE fleets SET pub = ?, token_sha256 = ? WHERE name = ?",
        b.pub,
        b.token_sha256,
        b.name,
      );
      this.wake(b.name); // held requests on the old token re-check auth
    } else {
      this.sql.exec(
        "INSERT INTO fleets (name, pub, token_sha256, admitted_at) VALUES (?, ?, ?, ?)",
        b.name,
        b.pub,
        b.token_sha256,
        Math.floor(Date.now() / 1000),
      );
    }
    return json(200, { ok: true, name: b.name });
  }

  async revoke(request, rawName) {
    await this.adminAuth(request);
    let name;
    try {
      name = decodeURIComponent(rawName);
    } catch {
      throw new HttpError(404, "unknown fleet");
    }
    const rows = this.sql.exec("SELECT name FROM fleets WHERE name = ?", name).toArray();
    if (!rows.length) throw new HttpError(404, "unknown fleet");
    this.sql.exec("DELETE FROM fleets WHERE name = ?", name);
    this.sql.exec("DELETE FROM messages WHERE recipient = ?", name);
    this.wake(name);
    return json(200, { ok: true, name });
  }
}

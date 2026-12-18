// Fleet-to-fleet relay, Cloudflare arm.
//
// The Worker forwards every request to exactly one Durable Object instance
// (idFromName("relay")). The object keeps all state in its SQLite storage and
// wakes held /v1/recv requests from memory when a matching send arrives.
//
// The relay only ever sees sealed envelopes. It never logs `ct` or tokens and
// stores only the SHA-256 of each fleet token.
//
// Rename (issue #722, same contract as lib/fleet_relay_server.py): POST
// /v1/rename {new[,grace_s]} (fleet token) or POST /v1/admin/fleets/<OLD>/rename
// (admin token) moves OLD to NEW with the same token, pub and queued mail. For
// grace_s seconds OLD is an alias: sends to OLD are stored for NEW unchanged,
// recv adds from_now: NEW to a message whose `from` is a live alias, and the
// roster lists {name, alias_of, until}. Expired aliases are dropped lazily. A
// repeat of a finished rename answers the same while the alias lives.
//
// Storage cost (issue #919): Cloudflare bills, and on the free tier caps, the rows each statement reads. Expired rows
// are found through accepted_at indexes and pruned at most once a minute, so a send reads a bounded number of rows
// however many messages the TTL holds. When storage refuses a statement for a quota, every route (health too)
// answers 503 {"ok":false,"error":"relay storage quota exceeded: ...","quota":true} with Retry-After, never an opaque
// 500; the schema is created inside the request's error handling, not in the constructor, so this holds even when
// the object's first statement is the one refused.

const MAX_BODY = 65536;
const MAX_WAIT = 25;
const MAX_BATCH = 100;
const DEFAULT_TTL = 604800;
const DEFAULT_RENAME_GRACE = 604800;
const CURSOR_WIDTH = 20;
const PRUNE_EVERY_MS = 60000;

const NAME_RE = /^[a-z0-9][a-z0-9-]{0,31}$/;
const ID_RE = /^[0-9a-f]{32}$/;
const SHA_RE = /^[0-9a-f]{64}$/;
const B64_RE = /^(?:[A-Za-z0-9+/]{4})*(?:[A-Za-z0-9+/]{2}==|[A-Za-z0-9+/]{3}=)?$/;
const WAIT_RE = /^[0-9]+$/;

export default {
  async fetch(request, env) {
    try {
      const id = env.RELAY.idFromName("relay");
      return await env.RELAY.get(id).fetch(request);
    } catch (e) {
      // The object could not answer at all (built per request while storage refuses its first statement).
      if (isQuotaError(e)) return quotaFail(e);
      console.log(`relay error: ${e && e.name}`);
      return fail(500, "internal error");
    }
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

// Cloudflare's storage limit errors: the free tier's daily rows read and rows written ("Exceeded allowed rows read in
// Durable Objects free tier."), and full storage ("database or disk is full: SQLITE_FULL"). A fixed text with no
// secret in it, so the client may see it.
function isQuotaError(e) {
  const m = e && typeof e.message === "string" ? e.message : "";
  return /^Exceeded allowed [\w ]{1,40} in Durable Objects/.test(m) || /Durable Objects free tier/.test(m) ||
    /SQLITE_FULL/.test(m);
}

// Seconds until the next 00:00 UTC, when Cloudflare resets the free tier's daily limits.
function secondsToUtcMidnight(now = Date.now()) {
  const d = new Date(now);
  const next = Date.UTC(d.getUTCFullYear(), d.getUTCMonth(), d.getUTCDate() + 1);
  return Math.max(1, Math.ceil((next - now) / 1000));
}

// Only the daily rows limits reset at 00:00 UTC; full storage stays full until rows go, so it gets no Retry-After.
function quotaFail(e) {
  const why = String(e.message).replace(/[^\x20-\x7e]/g, "").slice(0, 160).replace(/[.\s]+$/, "");
  const daily = /rows (read|written)/i.test(why);
  const headers = { "content-type": "application/json" };
  if (daily) headers["retry-after"] = String(secondsToUtcMidnight());
  return new Response(
    JSON.stringify({
      ok: false,
      error: `relay storage quota exceeded: ${why}${daily ? "; free-tier limits reset at 00:00 UTC" : ""}`,
      quota: true,
    }),
    { status: 503, headers },
  );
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
    const grace = parseInt(env.RELAY_RENAME_GRACE_SECONDS || "", 10);
    this.renameGrace = Number.isFinite(grace) && grace >= 0 ? grace : DEFAULT_RENAME_GRACE;
    this.schemaReady = false;
    this.lastPrune = 0;
  }

  // Runs on the first request, inside fetch's error handling (a refused statement here is a 503, not a crash).
  ensureSchema() {
    if (this.schemaReady) return;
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
      CREATE INDEX IF NOT EXISTS messages_by_age ON messages (accepted_at);
      CREATE TABLE IF NOT EXISTS seen (
        id TEXT PRIMARY KEY,
        accepted_at INTEGER NOT NULL
      );
      CREATE INDEX IF NOT EXISTS seen_by_age ON seen (accepted_at);
      CREATE TABLE IF NOT EXISTS meta (
        k TEXT PRIMARY KEY,
        v INTEGER NOT NULL
      );
      CREATE TABLE IF NOT EXISTS aliases (
        name TEXT PRIMARY KEY,
        target TEXT NOT NULL,
        expires INTEGER NOT NULL,
        created INTEGER NOT NULL
      );
      CREATE INDEX IF NOT EXISTS aliases_by_target ON aliases (target);
    `);
    this.schemaReady = true;
  }

  async fetch(request) {
    let res;
    try {
      this.ensureSchema();
      res = await this.route(request);
    } catch (e) {
      if (e instanceof HttpError) res = fail(e.status, e.message);
      else if (isQuotaError(e)) res = quotaFail(e);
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
    if (path === "/v1/rename" && method === "POST") return this.renameSelf(request);
    if (path === "/v1/admin/fleets" && method === "POST") return this.admit(request);
    const m = /^\/v1\/admin\/fleets\/([^/]+)$/.exec(path);
    if (m && method === "DELETE") return this.revoke(request, m[1]);
    const r = /^\/v1\/admin\/fleets\/([^/]+)\/rename$/.exec(path);
    if (r && method === "POST") return this.renameByAdmin(request, r[1]);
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

  // Drops expired rows through the accepted_at indexes, at most once a minute. Between prunes, reads skip expired
  // rows themselves (fetchMessages and the duplicate check compare accepted_at).
  prune(now) {
    if (now - this.lastPrune < PRUNE_EVERY_MS) return;
    this.lastPrune = now;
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
    return rows.map((r) => {
      const msg = Object.assign(JSON.parse(r.body), { cursor: r.cursor });
      const renamed = this.sql
        .exec("SELECT target FROM aliases WHERE name = ? AND expires > ?", msg.from, Date.now())
        .toArray();
      if (renamed.length) msg.from_now = renamed[0].target;
      return msg;
    });
  }

  isFleet(name) {
    return this.sql.exec("SELECT 1 FROM fleets WHERE name = ?", name).toArray().length > 0;
  }

  // The live alias {target, expires} (expires in ms) for a former name, or null.
  alias(name, now = Date.now()) {
    this.sql.exec("DELETE FROM aliases WHERE expires <= ?", now);
    const rows = this.sql.exec("SELECT target, expires FROM aliases WHERE name = ?", name).toArray();
    return rows.length ? rows[0] : null;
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
    let recipient = b.to;
    if (!this.isFleet(recipient)) {
      // A former name in its grace period: store for the fleet it became, envelope unchanged.
      const a = NAME_RE.test(recipient) ? this.alias(recipient) : null;
      if (!a) throw new HttpError(404, "unknown recipient");
      recipient = a.target;
    }

    const now = Date.now();
    this.prune(now);
    const seen = this.sql
      .exec("SELECT 1 FROM seen WHERE id = ? AND accepted_at > ?", b.id, now - this.ttlMs)
      .toArray();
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
    // OR REPLACE: an expired row for this id may still be there until the next prune.
    this.sql.exec("INSERT OR REPLACE INTO seen (id, accepted_at) VALUES (?, ?)", b.id, now);
    this.sql.exec(
      "INSERT INTO messages (cursor, recipient, sender, id, body, accepted_at) VALUES (?, ?, ?, ?, ?, ?)",
      cursor,
      recipient,
      b.from,
      b.id,
      JSON.stringify(stored),
      now,
    );
    this.wake(recipient);
    return json(200, { ok: true, id: b.id });
  }

  async recv(request, url) {
    let { name, digest } = await this.fleetAuth(request);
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
      // A revoke or token change while we were held ends the request with 401;
      // a rename keeps the token, so the request follows it to the new name.
      const now = this.fleetByDigest(digest);
      if (!now) throw new HttpError(401, "unauthorized");
      name = now;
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
    const aliases = this.sql
      .exec("SELECT name, target, expires FROM aliases WHERE expires > ? ORDER BY name", Date.now())
      .toArray()
      .map((r) => ({ name: r.name, alias_of: r.target, until: Math.floor(r.expires / 1000) }));
    return json(200, { fleets, aliases });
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
    if (this.alias(b.name)) throw new HttpError(409, "name reserved by a renamed fleet");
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
    this.sql.exec("DELETE FROM aliases WHERE target = ?", name);
    this.wake(name);
    return json(200, { ok: true, name });
  }

  async renameSelf(request) {
    const { name } = await this.fleetAuth(request);
    const b = await this.jsonBody(request);
    // Recheck once the body has arrived, like the stdlib server.
    const { name: again } = await this.fleetAuth(request);
    if (again !== name) throw new HttpError(401, "unauthorized");
    return json(200, this.rename(name, b));
  }

  async renameByAdmin(request, rawOld) {
    await this.adminAuth(request);
    let old;
    try {
      old = decodeURIComponent(rawOld);
    } catch {
      throw new HttpError(404, "unknown fleet");
    }
    const b = await this.jsonBody(request);
    return json(200, this.rename(old, b));
  }

  rename(old, b) {
    const neu = b.new;
    const grace = b.grace_s === undefined ? this.renameGrace : b.grace_s;
    if (typeof neu !== "string" || !NAME_RE.test(neu)) throw new HttpError(400, "bad name");
    if (!Number.isInteger(grace) || grace < 0 || grace > this.renameGrace) {
      throw new HttpError(400, "bad grace_s");
    }
    const now = Date.now();
    if (!this.isFleet(old)) {
      // A repeat of an admin rename that already moved OLD answers like the first one did.
      const a = NAME_RE.test(old) ? this.alias(old, now) : null;
      if (a && a.target === neu) {
        return { ok: true, old, new: neu, grace_until: Math.floor(a.expires / 1000) };
      }
      throw new HttpError(404, "unknown fleet");
    }
    if (neu === old) {
      // A repeat after success: the token is already NEW; answer with the rename that got it there.
      const rows = this.sql
        .exec(
          "SELECT name, expires FROM aliases WHERE target = ? AND expires > ? ORDER BY created DESC LIMIT 1",
          neu,
          now,
        )
        .toArray();
      if (!rows.length) throw new HttpError(400, "same name");
      return { ok: true, old: rows[0].name, new: neu, grace_until: Math.floor(rows[0].expires / 1000) };
    }
    if (this.isFleet(neu)) throw new HttpError(409, "name taken");
    const a = this.alias(neu, now);
    if (a && a.target !== old) throw new HttpError(409, "name taken");
    const until = now + grace * 1000;
    this.ctx.storage.transactionSync(() => {
      this.sql.exec("DELETE FROM aliases WHERE name = ?", neu);
      this.sql.exec("UPDATE fleets SET name = ? WHERE name = ?", neu, old);
      this.sql.exec("UPDATE messages SET recipient = ? WHERE recipient = ?", neu, old);
      this.sql.exec("UPDATE aliases SET target = ? WHERE target = ?", neu, old);
      if (grace > 0) {
        this.sql.exec(
          "INSERT INTO aliases (name, target, expires, created) VALUES (?, ?, ?, ?)",
          old,
          neu,
          until,
          now,
        );
      }
    });
    this.wake(old); // held recvs re-resolve the token and wait on NEW
    return { ok: true, old, new: neu, grace_until: Math.floor(until / 1000) };
  }
}

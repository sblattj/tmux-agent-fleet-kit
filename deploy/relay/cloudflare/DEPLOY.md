# The fleet relay on Cloudflare (Worker + Durable Object)

One Worker (`fleet-relay`) in front of exactly one SQLite-backed Durable Object (`Relay`, addressed as
`idFromName("relay")`). It speaks the same wire protocol as `lib/fleet_relay_server.py` (INTERFACES.md, Fleet-to-fleet
relay), so `fleet relay` works with either. SQLite-backed Durable Objects are on the Workers Free plan. The relay only
stores sealed envelopes: it can't read or forge a message, it only sees which fleet sent to which.

The Free plan caps the rows Durable Object storage reads and writes each day (December 2026: 5 million read, 100,000
written; the counts reset at 00:00 UTC). The relay keeps each request to a bounded number of rows: expired rows are
found through `accepted_at` indexes and pruned at most once a minute (#919). Cloudflare enforces a cap with some lag (one
day in #919 read over 5 times the cap before requests failed), then fails storage calls until the reset. While it does,
every route, health included, answers `503 {"ok":false,"error":"relay storage quota exceeded: ...","quota":true}` with
`Retry-After` (seconds to 00:00 UTC), and each fleet's agent shows
`stalled (N: relay HTTP 503: relay storage quota exceeded: ...)`. Full storage (5 GB in total on Free, not daily) is the
same 503 without the reset hint or `Retry-After`. A relay deployed
before #919 answers Cloudflare's bare 500 (`error code: 1101`) instead; `npx wrangler tail` shows the quota text. To
see the day's counts: the dashboard's Durable Objects metrics for `fleet-relay`.

Run everything below from this directory (`deploy/relay/cloudflare`). Wrangler is pinned in `package.json`; use the
local copy (`npx wrangler` resolves `node_modules/.bin/wrangler`). Names like `fleet-relay.example.workers.dev`,
`alpha` and `bravo` are placeholders.

## 1. Try it locally first

```sh
npm ci
PORT=8787 RELAY_ADMIN_TOKEN=dev-admin RELAY_DATA_DIR=/tmp/relay-data ./run_local.sh
```

`run_local.sh` runs `wrangler dev --local` on 127.0.0.1, with its own config dir and no Cloudflare account (it unsets
any `CLOUDFLARE_*` credentials first). It prints `READY` once `GET /v1/health` answers; all state lives in
`RELAY_DATA_DIR`. The kit's agent tests run against it with
`FLEET_RELAY_TEST_CF_DIR=$PWD python3 -m unittest test/test_relay_agent.py` from the kit root.

## 2. Deploy

```sh
npx wrangler login      # opens a browser; sign in to the account you mean to use
npx wrangler whoami     # check it is that account before going on
npx wrangler deploy --config relay/wrangler.toml
```

Wrangler prints the URL, for example `https://fleet-relay.example.workers.dev`. The first deploy applies the `v1`
migration that creates the `Relay` class. To change how long an unread message is kept (seconds, default `604800`,
7 days), edit `[vars] RELAY_TTL_SECONDS` in `relay/wrangler.toml` before deploying. `[vars]
RELAY_RENAME_GRACE_SECONDS` (default `604800`) is how long a renamed fleet's old name keeps working as an alias, and
the most a rename may ask for (see "Rename a fleet"). A redeploy of a newer `src/index.js` needs no new migration:
the Durable Object creates any new table it needs on start.

## 3. Set the admin token

Wrangler reads a secret from stdin, so the token never lands in argv or shell history:

```sh
umask 077
python3 -c 'import secrets; print(secrets.token_urlsafe(32))' > ~/.config/fleet-relay-admin.tok
npx wrangler secret put RELAY_ADMIN_TOKEN --config relay/wrangler.toml < ~/.config/fleet-relay-admin.tok
curl -s https://fleet-relay.example.workers.dev/v1/health    # {"ok":true}
```

Until the secret exists every admin call answers 401.

## 4. Set up each fleet

On each fleet's host, one command (safe to rerun):

```sh
fleet relay join --name alpha --endpoint https://fleet-relay.example.workers.dev
```

It sets up `$FLEET_STATE/relay/secrets/{key,token}` (0600) and `$FLEET_STATE/relay.json`, and prints `pub=` (the
fleet's public key) and `token_sha256=`; neither the private key nor the token is printed. Until the fleet is admitted
it writes `$FLEET_STATE/relay/join-request.txt`, the admit line for whoever holds the admin token file (on the admin's
own fleet, `fleet relay join ... --admin-token-file ~/.config/fleet-relay-admin.tok` admits it on the spot). Add
`--cloudflare` on the admin's host to check the wrangler and cloudflared sign-ins; a missing one goes to AUTH.

The admin admits each fleet from those two values:

```sh
fleet relay admit --admin-token-file ~/.config/fleet-relay-admin.tok \
  --name alpha --pub '<pub>' --token-sha256 '<token_sha256>'
```

Admitting the same name again with a new `--token-sha256` rotates its token (the old one gets 401 at once).

## 5. Make the fleets peers

Swap public keys over a channel you trust (compare them out loud or on a second channel), then add each peer to
`relay.json` on both sides, with the local lanes it may reach:

```json
"peers": {"bravo": {"pub": "<bravo's pub>", "allow": ["ROUTE", "DECIDE"]}}
```

(or pass `--peer bravo=<bravo's pub>:ROUTE,DECIDE` to `fleet relay join`). `fleet relay check` validates it. Then start
the agent on each fleet (or rerun join with `--start`):

```sh
fleet relay start          # a side run (12h bound); fleet relay ls | status | stop
```

`peer_send to="ROUTE@bravo"` now reaches bravo's ROUTE, and a `RELAY-ACK` line comes back when bravo delivers it.

## 6. Rename a fleet

A fleet renames itself with its own token (`POST /v1/rename {"new":"alpha2"}`), or the admin renames it with
`POST /v1/admin/fleets/alpha/rename {"new":"alpha2"}`. Both answer `{"ok":true,"old":"alpha","new":"alpha2",
"grace_until":EPOCH}`. The fleet keeps its token, public key and queued messages. Until `grace_until`, mail and files
sent to `alpha` reach `alpha2`, and `/v1/roster` lists `{"name":"alpha","alias_of":"alpha2","until":EPOCH}`. After
that, `alpha` is unknown (404) and free to admit again. An optional `"grace_s":N` asks for a shorter grace (0 means
no alias). A name in use, or another fleet's live alias, gets 409. The contract is in INTERFACES.md, fleet relay,
and is the same on both relays (#722).

## 7. Revoke a fleet

```sh
fleet relay revoke alpha --admin-token-file ~/.config/fleet-relay-admin.tok
```

alpha's agent stops with status `auth refused`, and any alias left by a rename of alpha goes with it. Remove alpha from every other fleet's `peers` too.

## 8. Tear down

This deletes the Worker and its Durable Object, including every stored message:

```sh
npx wrangler delete --config relay/wrangler.toml
npx wrangler logout        # optional
```

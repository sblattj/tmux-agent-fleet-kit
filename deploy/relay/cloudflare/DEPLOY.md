# Deploying the relay to a personal Cloudflare account

The relay is one Worker (`fleet-relay`) in front of exactly one SQLite-backed
Durable Object (`Relay`, addressed as `idFromName("relay")`). SQLite-backed
Durable Objects are available on the Workers Free plan.

Everything below runs from the repo root. Wrangler is pinned in `package.json`;
always use the local copy (`npx wrangler`, which resolves `node_modules/.bin/wrangler`).

## 1. Prerequisites

```sh
npm ci                          # installs the pinned wrangler (4.166.0)
npx wrangler login              # opens a browser; sign in to your own account
npx wrangler whoami             # confirm the account you will deploy to
```

## 2. Deploy

```sh
npx wrangler deploy --config relay/wrangler.toml
```

Wrangler prints the URL, e.g. `https://fleet-relay.<your-subdomain>.workers.dev`.
The first deploy applies the `v1` migration that creates the `Relay` class.

Optional: change the message TTL / dedup window (seconds) in
`relay/wrangler.toml` under `[vars] RELAY_TTL_SECONDS` before deploying
(default `604800`, 7 days).

## 3. Set the admin token

Generate a long random token and store it as a Worker secret. Wrangler reads
the value from stdin, so it never lands in shell history or argv:

```sh
umask 077
python3 -c 'import secrets; print(secrets.token_urlsafe(32))' > ~/.fleet-relay-admin-token
npx wrangler secret put RELAY_ADMIN_TOKEN --config relay/wrangler.toml < ~/.fleet-relay-admin-token
```

Until this secret exists every admin call answers 401.

Check health:

```sh
curl -s https://fleet-relay.<your-subdomain>.workers.dev/v1/health   # {"ok":true}
```

## 4. Admit each fleet

On each fleet machine (stock Python 3.9+, nothing to install):

```sh
export FLEET_RELAY_HOME=~/.fleet-relay
export FLEET_RELAY_URL=https://fleet-relay.<your-subdomain>.workers.dev
python3 client/fleet_relay.py init --name laptop        # prints name, pub, fingerprint
umask 077
python3 -c 'import secrets; print(secrets.token_urlsafe(32))' > "$FLEET_RELAY_HOME/token"
python3 -c 'import hashlib,sys; print(hashlib.sha256(open(sys.argv[1]).read().strip().encode()).hexdigest())' "$FLEET_RELAY_HOME/token"
```

Send the admin the fleet's `name`, `pub` and the token's SHA-256 (never the
token itself). The admin admits it, keeping the admin token out of argv by
putting the header in a 0600 file:

```sh
umask 077
printf 'Authorization: Bearer %s\n' "$(cat ~/.fleet-relay-admin-token)" > ~/.fleet-relay-admin-header
curl -s -H @"$HOME/.fleet-relay-admin-header" -H 'Content-Type: application/json' \
  -X POST https://fleet-relay.<your-subdomain>.workers.dev/v1/admin/fleets \
  -d '{"name":"laptop","pub":"<pub>","token_sha256":"<sha256>"}'
```

Re-running the same call with a new `token_sha256` rotates that fleet's token
(the old one gets 401 at once).

## 5. Trust each other (client side)

Exchange `name`, `pub` and `fingerprint` out of band (compare fingerprints over
a second channel), then on every fleet, for every peer:

```sh
python3 client/fleet_relay.py admit --name workbox --pub '<pub>' --fp '<fingerprint>'
```

Then run the receiver (for example in a tmux pane):

```sh
python3 client/fleet_relay.py recv --loop
```

and send with:

```sh
python3 client/fleet_relay.py send --to workbox --lane ops --text 'hello'
python3 client/fleet_relay.py flush      # retries anything queued while offline
```

## 6. Revoke a fleet

```sh
curl -s -H @"$HOME/.fleet-relay-admin-header" -X DELETE \
  https://fleet-relay.<your-subdomain>.workers.dev/v1/admin/fleets/laptop
python3 client/fleet_relay.py revoke --name laptop     # on every other fleet
```

## 7. Tear down

This deletes the Worker and its Durable Object, including all stored state:

```sh
npx wrangler delete --config relay/wrangler.toml
rm -f ~/.fleet-relay-admin-token ~/.fleet-relay-admin-header
npx wrangler logout                 # optional: drop the local login
```

On each fleet machine, remove the client state if you no longer need it:
`rm -rf ~/.fleet-relay`.

## Running locally instead

```sh
PORT=8787 RELAY_ADMIN_TOKEN=dev-admin RELAY_DATA_DIR=/tmp/relay-data ./run_local.sh
```

It prints `READY` once `GET /v1/health` answers; all state lives in
`RELAY_DATA_DIR`. `tests/run_all.sh` runs the whole local test suite.

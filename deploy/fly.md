# Deploying IntentGuard on Fly.io

A hosted instance with TLS, a real bootstrap secret, passkey origins pinned, Postgres, and a
persistent volume for the fail-closed journal. Thirty minutes the first time.

What you get: `https://<app>.fly.dev` serving the API, `/dashboard`, `/inbox` (passkey approvals),
`/safr`, and `/stripe/<tenant>/issuing` for Stripe's real-time authorization webhook.

## 0. Prerequisites

- [flyctl](https://fly.io/docs/flyctl/install/) signed in (`fly auth login`)
- this repository checked out at the branch you want to run
- `openssl` and `python3` locally for the secret and the smoke test

## 1. Create the app (no deploy yet)

```bash
fly launch --copy-config --no-deploy
```

Choose an app name (it becomes your host name, `<app>.fly.dev`) and a region. Say **no** to the
Postgres and Redis prompts; Postgres is created in the next step so it gets the right size.
`--copy-config` keeps the `fly.toml` in this repo; if `fly launch` rewrote `app =`, that is the only
line that should have changed.

## 2. Postgres

```bash
fly postgres create --name <app>-db --region <region> --vm-size shared-cpu-1x --volume-size 10 --initial-cluster-size 1
fly postgres attach <app>-db --app <app>
```

`attach` sets a `DATABASE_URL` secret on the app. IntentGuard reads it (`IG_DATABASE_URL` wins if
you set that instead) and converts `postgres://` to the psycopg driver. Tables are created on first
start.

Row locks make the decision path safe for more than one app machine against one Postgres; one
machine is enough until you measure otherwise (local p95 is under 60 ms per decision).

## 3. The journal volume

```bash
fly volumes create igdata --region <region> --size 1 --app <app>
```

The fail-closed journal (`IG_JOURNAL_PATH=/data/ig-failclosed.journal`) lives here so a decision
denied while Postgres was unreachable survives a restart and gets backfilled into a `fail_closed`
receipt. One volume per machine; `fly.toml` already mounts it.

## 4. Secrets

```bash
APP=<app>
fly secrets set --app $APP \
  IG_BOOTSTRAP_TOKEN="$(openssl rand -hex 32)" \
  IG_RP_ID="$APP.fly.dev" \
  IG_ORIGINS="https://$APP.fly.dev" \
  IG_SLACK_SIGNING_SECRET="" \
  IG_SCORER_API_KEY=""
```

- `IG_BOOTSTRAP_TOKEN` may create tenants. Keep it in your password manager; you need it once per
  tenant. The server refuses to start in production with the development value.
- `IG_RP_ID` and `IG_ORIGINS` pin WebAuthn to your host. Passkeys registered against this origin
  will not work from any other host, which is the point. If you put a custom domain in front
  (`fly certs add approvals.example.com`), set both to that domain **before** anyone registers a
  passkey; changing them later invalidates registrations.
- `IG_SLACK_SIGNING_SECRET`: the Slack app's signing secret, once you set up the Slack inbox.
  Interactions are refused while it is empty.
- `IG_SCORER_API_KEY`: optional. Empty runs with the scorer disabled; the rule chain is unaffected.

`IG_ENV=production` (in `fly.toml`) turns on start-up checks: the bootstrap token must be real,
`IG_FAKE_NOW` must be unset, origins must be https and pinned, the journal must be on the volume
and the database must not be local. `fly ssh console -C "intentguard check"` prints them.

## 5. Deploy

```bash
fly deploy
fly status
curl -s https://$APP.fly.dev/healthz
```

`/healthz` returns 200 whenever the app is up, with `"store": false` if Postgres is unreachable.
That is deliberate: a fail-closed instance must stay reachable to answer Stripe with a decline.
Alert on `store: false`, do not restart on it.

## 6. First tenant and smoke test

```bash
IG_URL=https://$APP.fly.dev IG_BOOTSTRAP_TOKEN=<the token> ./deploy/smoke.sh
```

The script creates a tenant, publishes the example policy, makes an allow, a deny and a hold,
approves the hold, exports the chain and verifies it offline, and checks that `/inbox`, `/safr`
and the passkey options carry the pinned RP id. It prints the tenant's admin key once; store it.

## 7. Stripe Issuing (test mode)

In the Stripe Dashboard (test mode) → Issuing → Real-time authorizations: set the endpoint to
`https://$APP.fly.dev/stripe/<tenant_id>/issuing`, and set **webhook timeout behaviour to
decline**. Then Developers → Webhooks → add an ordinary endpoint with the same URL for
`issuing_transaction.created` and `issuing_authorization.updated`. Give IntentGuard both signing
secrets and the agent to use for cards without metadata:

```bash
curl -s -X PUT $IG_URL/v1/tenant/stripe -H "authorization: Bearer <admin key>" -H "content-type: application/json" \
  -d '{"webhook_secrets": ["whsec_...realtime", "whsec_...events"], "default_agent": "card-bot"}'
```

Cards the SDK adapter creates carry `intentguard_agent` (and `intentguard_decision`) metadata; cards
you create by hand should set `metadata.intentguard_agent` to a policy agent. A held authorization
is declined; when an approver clears it in `/inbox` or Slack, the retry within 30 minutes for the
same merchant and amount is approved against that decision.

## 8. Operations

- **Logs**: `fly logs`. Decisions log at info with the outcome and timing; fail-closed events at error.
- **Backups**: Fly Postgres takes daily snapshots; `fly postgres` docs cover restore. The tenant
  signing keys live in Postgres, so a restore restores the ability to sign; the receipts already
  issued verify against the public keys your customers exported.
- **Chain heads**: register a webhook (`POST /v1/webhooks`) that stores `chain.head` events
  somewhere you control; that copy is what makes a truncated chain detectable later.
- **Scaling**: `fly scale count 2` works for the API (row locks), but each machine needs its own
  volume (`fly volumes create` per region) and its own journal is backfilled by its own worker.
- **Rotate the bootstrap token**: `fly secrets set IG_BOOTSTRAP_TOKEN=...`; existing API keys are unaffected.
- **Never** set `IG_FAKE_NOW` here; production refuses to start with it.

## Railway instead

Railway works the same way with less to type: create a project from the repo, add the Postgres
plugin (it injects `DATABASE_URL`), add a volume mounted at `/data`, set the same variables as in
step 4 plus `IG_ENV=production` and `IG_JOURNAL_PATH=/data/ig-failclosed.journal`, and use the
generated `*.up.railway.app` host in `IG_RP_ID` / `IG_ORIGINS`. Make sure the service is not set to
sleep: Stripe's two-second window does not survive a cold start.

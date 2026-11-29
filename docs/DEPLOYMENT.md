# Deployment notes

Operational facts that are not visible from the code or the deploy output. Read
this before deploying to production.

## Required config var: `TRUSTED_PROXY_COUNT=2`

Set it **before** the web dyno boots:

```bash
heroku config:set TRUSTED_PROXY_COUNT=2
```

The production path is **two** appending proxies, not one: the Vercel edge that
rewrites the same-origin request onto Heroku, then Heroku's router. The app
refuses to start in production with the hop count undeclared (`main.py` raises
at import time, naming the variable). Without the var the web dyno crash-loops
with the app fully down.

The value matters as much as its presence. The rate limiter keys each bucket on
the entry the trusted chain observed as the client: with `TRUSTED_PROXY_COUNT=1`
the code reads the last X-Forwarded-For entry, which is the **Vercel edge IP**,
not the user's — every visitor shares a handful of edge addresses, so the
5/minute login and upload limits become effectively global and real users hit
429s. With `2` the key is the client IP Vercel forwarded, which is what the
limits were written for. Use `1` only if clients ever reach Heroku's router
directly, bypassing the Vercel rewrites.

### Hardening against direct-to-Heroku proxy bypass (`PROXY_ORIGIN_SECRET`)

When `TRUSTED_PROXY_COUNT=2`, a caller hitting the Heroku origin directly
(bypassing Vercel) only passes through 1 real proxy (Heroku's router), meaning
the 2nd entry from the right in `X-Forwarded-For` would be client-controlled.
To close this gap:

1. Configure your Vercel rewrite/middleware to attach a shared header
   `X-Proxy-Secret: <random-secret>`.
2. Set the matching env vars on Heroku:

```bash
heroku config:set PROXY_ORIGIN_SECRET=<random-secret> DIRECT_TRUSTED_PROXY_COUNT=1
```

When `PROXY_ORIGIN_SECRET` is set, only requests presenting a matching
`X-Proxy-Secret` trust `TRUSTED_PROXY_COUNT` hops; direct requests fall back to
`DIRECT_TRUSTED_PROXY_COUNT` (default `1` when `TRUSTED_PROXY_COUNT > 1`, else
`0`), pinning direct callers to Heroku's observed peer IP.

**The release phase will not check `TRUSTED_PROXY_COUNT`.** The `release:` phase
runs `python run_migrations.py`, which never imports `main`, so the startup
guard never runs there. After every deploy, check the web dyno:

```bash
heroku ps
heroku logs --dyno=web --tail
```

## Migrations & release phase gating

`run_migrations.py` runs `alembic upgrade head` and exits **1** on any failure
(there is no silent `create_tables()` fallback), so failed migrations abort both
Heroku's `release:` phase and Docker container boot (`python run_migrations.py
&& gunicorn ...`). In `ENV=production`, `main.py` also skips `create_tables()`
on Postgres so schema changes and RLS policies flow exclusively through Alembic.

Confirm the live revision after deploy:

```bash
heroku run python run_migrations.py current
```

## Web Push VAPID keys (`VAPID_PRIVATE_KEY`, `VAPID_PUBLIC_KEY`, `VAPID_EMAIL`)

Configure persistent P-256 VAPID keys via environment variables in production:

```bash
heroku config:set \
  VAPID_PRIVATE_KEY="-----BEGIN PRIVATE KEY-----\n...\n-----END PRIVATE KEY-----" \
  VAPID_PUBLIC_KEY="-----BEGIN PUBLIC KEY-----\n...\n-----END PUBLIC KEY-----" \
  VAPID_EMAIL="mailto:admin@goldroad.app"
```

Both PEM (including literal `\n` escapes) and raw base64url keys are supported.
If these variables are omitted in production, the app logs a warning and writes
an ephemeral `vapid_keys.json` on the dyno filesystem — any dyno restart or
multi-worker container will generate new keys and invalidate existing browser
push subscriptions.

## Cookie policy (`COOKIE_SAMESITE`) & API docs (`DISABLE_DOCS`)

- `COOKIE_SAMESITE` defaults to `strict` (valid values: `strict`, `lax`, `none`).
  Setting `none` forces `Secure=true` on the `session_token` cookie.
- `DISABLE_DOCS=true` disables `/docs`, `/redoc`, and `/openapi.json` (default
  `false`).

## Revision 002 logs every user out once

On the first deploy, revision `002_user_roles_and_auth` re-hashes session tokens
and deletes every pre-existing session row. This is deliberate and happens
exactly once: users log in again (passwords are untouched), and a lost admin is
recovered with:

```bash
python scripts/promote_admin.py <username>
```

## Verify migrations against Postgres before deploying

The migrations are exercised against SQLite by the test suite, so verify the
generated SQL (`alembic upgrade head --sql`) and run migrations against a
staging Postgres database before applying them to production.

## Vercel preview deployments, CORS, and `SameSite=Strict`

The frontend repo's `src/config/apiBaseUrl.js` treats any `*.vercel.app` host as
same-origin when Vercel rewrites proxy `/api/*` and API paths onto Heroku.
**Important:** Because the session cookie defaults to `COOKIE_SAMESITE=strict`,
preview deployments **must** proxy API requests same-origin through Vercel
rewrites so the browser sends `session_token`.

If a preview deployment calls the Heroku domain directly cross-origin instead of
proxying same-origin, both CORS and `SameSite=Strict` will block it:

```bash
heroku config:set CORS_ORIGINS=https://<ref>.vercel.app COOKIE_SAMESITE=none
```

`*.vercel.app` is deliberately **not** allowlisted in production: a wildcard
subdomain in a credentialed CORS policy would let any Vercel deployment make
cross-origin requests as a logged-in user.

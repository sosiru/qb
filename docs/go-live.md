# Go live — QuickBills backend

Configuration follows the shared Tanzira go-live contract. All environment-dependent values are resolved in
`qb/environment.py` from `ENV` + `DOMAIN`; templates with every variable are in
[`.env.production.example`](../.env.production.example) and [`.env.stage.example`](../.env.stage.example).

## Environments

| | development (ENV unset) | stage | production |
|---|---|---|---|
| App | http://localhost:4001 | https://stage-quickbills.tanzira.co.ke | https://quickbills.tanzira.co.ke |
| API | http://localhost:8100/api/v1 | https://stage-api-quickbills.tanzira.co.ke/api/v1 | https://api-quickbills.tanzira.co.ke/api/v1 |
| Payment webhook | — | https://stage-api-quickbills.tanzira.co.ke/api/v1/payments/webhook/ | https://api-quickbills.tanzira.co.ke/api/v1/payments/webhook/ |
| Payment service | unset (top-ups simulated) | https://stage-payment.tanzira.co.ke | https://payment.tanzira.co.ke |
| Notify service | unset | https://stage-notify.tanzira.co.ke | https://notify.tanzira.co.ke |
| Storage (Hifadhi API) | unset | https://stage-api-hifadhi.tanzira.co.ke | https://api-hifadhi.tanzira.co.ke |
| Tanzira site | http://localhost:4000 | https://www.tanzira.co.ke | https://www.tanzira.co.ke |
| DEBUG | `DJANGO_DEBUG` (default on) | always off | always off |
| Demo data | on | on (`DEMO_DATA_ENABLED`) | **always off** |
| Private network only | off | **on** | off |
| Proxy headers trusted | off | on | on |

`ENV` accepts `dev`/`local`, `staging`, `prod` too; anything else stops the app with an error rather than guessing.
Each derived URL can be overridden by its own variable (`QUICKBILLS_URL`, `PAYMENT_SERVICE_URL`, …), and the
old names keep working and win when set: `FRONTEND_BASE_URL`, `PAYMENT_MICROSERVICE_URL`/`PESAWAY_BASE_URL`,
`PAYMENT_CALLBACK_URL`, `NOTIFY`/`NOTIFY_URL`, `DJANGO_ALLOWED_HOSTS`, `CORS_ALLOWED_ORIGINS`, `CSRF_TRUSTED_ORIGINS`.

Derived in stage/production:

- `ALLOWED_HOSTS` = the QuickBills host, the API host (api-quickbills / stage-api-quickbills), `localhost`, `127.0.0.1` + `EXTRA_ALLOWED_HOSTS` (add in-cluster service names
  used by probes or by the Tanzira activity console).
- `CORS_ALLOWED_ORIGINS` = the QuickBills app origin (the browser calls the api-* host cross-origin); `CSRF_TRUSTED_ORIGINS`
  = the app and API origins (+ `FRONTEND_BASE_URL` if different,
  + `EXTRA_CORS_ALLOWED_ORIGINS` / `EXTRA_CSRF_TRUSTED_ORIGINS`). The Tanzira site only calls `/_activity/`
  server-side, so it needs no CORS entry. For additional trusted browser clients, set the GitHub Actions
  environment variable `EXTRA_CORS_ALLOWED_ORIGINS` to comma-separated origins (scheme and host with optional port,
  no trailing slash). Leave it empty to use only the configured app origins.
  `CORS_ALLOW_ALL_ORIGINS` is ignored outside development.
- Secure session/CSRF cookies, `SECURE_PROXY_SSL_HEADER` (X-Forwarded-Proto), HSTS (1 year in production),
  nosniff, `X_FRAME_OPTIONS=DENY`. `SECURE_SSL_REDIRECT` stays off by default: Cloudflare redirects at the edge.
- `PAYMENT_MICROSERVICE_SANDBOX`, client `simulate` flags and `dev_otp` are never honoured in production.
- `DJANGO_SECRET_KEY` is required (the app refuses to start without it).

## DNS (Cloudflare zone tanzira.co.ke, proxied)

| Host | Serves |
|---|---|
| quickbills.tanzira.co.ke | QuickBills website + app (qb-ui) |
| api-quickbills.tanzira.co.ke | this backend: `/api/v1/`, `/admin/`, `/static/`, `/_activity/`, `/healthz` |
| stage-quickbills / stage-api-quickbills | same, stage |
| payment / notify / api-hifadhi (+ `stage-`) | payment gateway, notification bus, storage |
| www.tanzira.co.ke | Tanzira site (no stage host). Add a Cloudflare redirect rule tanzira.co.ke → https://www.tanzira.co.ke (301). |

`go_live --check` prints an "Official host map" section: every service URL that differs from the official map
above is listed as an override, so a typo in a deploy variable is visible before traffic arrives.

## Behind Cloudflare

- `TRUST_PROXY_HEADERS` (default on in stage/production) → `SECURE_PROXY_SSL_HEADER` from X-Forwarded-Proto.
- Client IP everywhere (private-network filter, activity log, audit log, auth events) is `CF-Connecting-IP`, then
  the first `X-Forwarded-For` hop, then the socket address. Only safe while the origin accepts traffic from
  Cloudflare / the private network only.
- `USE_X_FORWARDED_HOST` is off: Cloudflare keeps the original Host. Set it to true only behind a proxy that rewrites Host.

## Performance

- PostgreSQL connections persist for `DB_CONN_MAX_AGE` seconds (default 60) with `CONN_HEALTH_CHECKS`.
- gunicorn runs one gthread process with `GUNICORN_THREADS` (default 8) threads. Keep `WEB_CONCURRENCY=1` while
  `base/scheduler.py` runs the background payment loop inside the web process (each process would run its own loop).
- Cache: Redis when `REDIS_URL` is set, else per-process memory.
- Compression: Cloudflare compresses responses at the edge (brotli/gzip); WhiteNoise serves pre-compressed,
  content-hashed static files with a 1-year immutable Cache-Control. No GZipMiddleware at the origin.
- Reference lists (`/banks/`, `/payee-presets/`, `/payee-categories/`) send `Cache-Control: private, max-age=300`.
  Everything else under `/api/` is per-user: add a Cloudflare cache rule "bypass cache" for api-quickbills `/api/*`.


## Deploy, in order

```sh
python manage.py migrate
python manage.py loaddata fixtures/basic_data.json   # new database only: mandatory data (see below)
python manage.py collectstatic --noinput             # the Dockerfile already does this at build time
python manage.py go_live --check                     # config report; non-zero exit if a required variable is missing
DEFAULT_SUPERUSER_PASSWORD=… python manage.py go_live  # tops up reference data, replaces the default admin's fixture password
```

## Fixtures: basic_data.json and demo_data.json

Two files in `fixtures/`, always loaded into a freshly migrated database in this order:

| File | Contents | Where |
|---|---|---|
| `basic_data.json` | Mandatory data only: ledger reference data (states, entry/transaction/balance-entry types, payment methods, execution and rule profiles), the 15 expense categories, notification templates, the bank directory (39 banks), 10 bill presets, the default super admin and the default organisation with their empty wallets | every environment |
| `demo_data.json` | The demo dataset (12 demo users incl. the demo super admin 254710956633, 2 organisations, payees, schedules, batches with real ledger postings, departments, policies, notifications, reports). Only records that are new or changed relative to `basic_data.json` | development/stage only |

```sh
python manage.py loaddata fixtures/basic_data.json
python manage.py loaddata fixtures/demo_data.json   # or: python manage.py load_demo_fixtures (loads basic first if needed)
```

Neither file contains content types, permissions, sessions, access tokens, OTPs, idempotency records,
circuit-breaker state, outbox events, payment-gateway requests or the activity log; integration API keys exist only
in the demo file and only as sha256 hashes. Expense categories and notification templates (which migrations already
create with random ids) carry no pk and are matched by slug/code; foreign keys use natural keys
(`--natural-foreign`), so the files load into any freshly migrated database.

**Default super admin.** `basic_data.json` creates `254700000000` "QuickBills Admin" (admin@tanzira.co.ke), a
SUPERADMIN with `is_staff`/`is_superuser`, admin of the default organisation "Tanzira". Its password was set when
the fixture was built (from `DEFAULT_SUPERUSER_PASSWORD`, else the local, never-committed
`../.dev/quickbills-superuser-password`); only the hash is in the file. **Production and stage must replace it:**
run `go_live` with `DEFAULT_SUPERUSER_PASSWORD` set. While the fixture password is still in place, `go_live` warns
and `go_live --check` fails outside development. Login needs the OTP as well (fixed at `00000` on development/stage).

**Rebuilding.** Both files are generated, never hand-edited:

```sh
python manage.py build_fixtures                # both files; scratch SQLite databases, the configured DB is untouched
python manage.py build_fixtures --basic-only
```

It migrates a scratch database, runs `go_live` + the default super admin/organisation, and dumps it with
`dumpdata --exclude=admin --exclude=contenttypes --exclude=auth.permission --exclude=sessions [runtime/secret
excludes] --natural-foreign --indent=2`; then loads that into a second scratch database, runs `seed_demo_data` and
`seed_corporate_demo`, dumps it the same way and keeps only the records not identical in `basic_data.json`; finally
it loads both files into a third database and checks they reproduce the demo database exactly. Rules and exclude
lists: `base/fixtures.py`. `export_demo_fixtures` is an alias. Demo dates are relative to the build day, so rebuild
when the demo starts to look stale.

`go_live` loads only reference data — ledger defaults, predefined expense categories, bill presets, any missing
notification templates, and the bank list (`load_banks`, when `base/data/kenya_banks.json` exists) — never demo
users, organisations or transactions. With `SUPERADMIN_PHONE` + `SUPERADMIN_PASSWORD` (optional `SUPERADMIN_EMAIL`,
`SUPERADMIN_NAME`) it also creates an extra SUPERADMIN account once; an existing user is never changed and
passwords are never printed. On stage, `go_live --with-demo` loads `basic_data.json` + `demo_data.json` into a
database without users (skipped otherwise); it is refused in production.

With docker compose: `docker compose exec qb python manage.py go_live` (pass `-e DEFAULT_SUPERUSER_PASSWORD=…`
for the first run, then drop it).

Demo commands (`load_demo_fixtures`, `build_fixtures`/`export_demo_fixtures`, `seed_demo_data`,
`seed_corporate_demo`) refuse to run unless `DEMO_DATA_ENABLED` is on, and never in production.

## Stage is private

With `PRIVATE_NETWORK_ONLY` (default on stage) every request whose client IP is outside `PRIVATE_NETWORK_CIDRS`
gets `403 This staging environment is only available on the private network.` Health checks (`/healthz`,
`/health`, `/api/health`, `/api/v1/health`) are exempt so the cluster can probe them. The client IP is read from
`CF-Connecting-IP`, then the first `X-Forwarded-For` hop, then the socket address — headers only when
`TRUST_PROXY_HEADERS` is on, which is safe only while the origin is reachable through Cloudflare/the ingress alone.
Behind Cloudflare, clients appear with their public IP: allow them through Cloudflare WARP / Zero Trust (CGNAT
`100.64.0.0/10`, already in the default list) or add office/VPN egress IPs as `/32` entries.

This filter is defence in depth. **The primary control should be Cloudflare Access (or an ingress IP
allow-list) on the `stage-*` hosts**, so unauthorised traffic never reaches the cluster.

Health: `/healthz` is an unauthenticated liveness probe; `/api/v1/health/` requires a token.

### Customer email schedule

Run one Celery Beat scheduler and the email worker from Compose. Both use the
QuickBills RabbitMQ namespace supplied by infra. Payment polling stays in the
web process. The email jobs run only in production.

Customers choose Holiday greetings and Monthly review separately under Settings →
Notifications. Both start off and also require Email to be on. Changing an email
address clears both choices. The 09:00 Africa/Nairobi job checks the Kenya calendar
in the pinned holidays package, without substitute days. Lunar dates can be estimates.
The 08:00 job on the first of the month summarizes the previous calendar month's
completed personal wallet activity by currency and direction. It skips shared
addresses and empty periods.

Scheduled email records in Django admin show one claim per normalized address
and edition. Accepted means submitted to Notify. Check the provider before
replaying an interrupted or failed send since it may already have been accepted.

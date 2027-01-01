# Go live — QuickBills backend

Configuration follows the shared Tanzira go-live contract. All environment-dependent values are resolved in
`qb/environment.py` from `ENV` + `DOMAIN`; templates with every variable are in
[`.env.production.example`](../.env.production.example) and [`.env.stage.example`](../.env.stage.example).

## Environments

| | development (ENV unset) | stage | production |
|---|---|---|---|
| App / API | http://localhost:4001 → :8100/api/v1 | https://stage-quickbills.tanzira.co.ke/api/v1 | https://quickbills.tanzira.co.ke/api/v1 |
| Payment service | unset (top-ups simulated) | https://stage-payment.tanzira.co.ke | https://payment.tanzira.co.ke |
| Notify service | unset | https://stage-notify.tanzira.co.ke | https://notify.tanzira.co.ke |
| Storage | unset | https://stage-hifadhi.tanzira.co.ke | https://hifadhi.tanzira.co.ke |
| DEBUG | `DJANGO_DEBUG` (default on) | always off | always off |
| Demo data | on | on (`DEMO_DATA_ENABLED`) | **always off** |
| Private network only | off | **on** | off |
| Proxy headers trusted | off | on | on |

`ENV` accepts `dev`/`local`, `staging`, `prod` too; anything else stops the app with an error rather than guessing.
Each derived URL can be overridden by its own variable (`QUICKBILLS_URL`, `PAYMENT_SERVICE_URL`, …), and the
old names keep working and win when set: `FRONTEND_BASE_URL`, `PAYMENT_MICROSERVICE_URL`/`PESAWAY_BASE_URL`,
`PAYMENT_CALLBACK_URL`, `NOTIFY`/`NOTIFY_URL`, `DJANGO_ALLOWED_HOSTS`, `CORS_ALLOWED_ORIGINS`, `CSRF_TRUSTED_ORIGINS`.

Derived in stage/production:

- `ALLOWED_HOSTS` = the QuickBills host, `localhost`, `127.0.0.1` + `EXTRA_ALLOWED_HOSTS` (add in-cluster service names
  used by probes or by the Tanzira activity console).
- `CORS_ALLOWED_ORIGINS` / `CSRF_TRUSTED_ORIGINS` = the QuickBills app origin (+ `FRONTEND_BASE_URL` if different,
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
| quickbills.tanzira.co.ke | QuickBills app; route `/api/`, `/admin/`, `/static/`, `/_activity/`, `/healthz` to this backend |
| stage-quickbills.tanzira.co.ke | same, stage |
| payment / notify / hifadhi (+ `stage-`) | payment, notifications and storage services |

## Deploy, in order

```sh
python manage.py migrate
python manage.py collectstatic --noinput      # the Dockerfile already does this at build time
python manage.py go_live --check              # config report; non-zero exit if a required variable is missing
python manage.py go_live                      # reference data + optional first super admin (idempotent)
python manage.py createsuperuser              # optional, if SUPERADMIN_* were not used
```

`go_live` loads only reference data — ledger defaults, predefined expense categories, any missing notification
templates, and the bank list (`load_banks`, when `base/data/kenya_banks.json` exists) — never demo users,
organisations or transactions. With `SUPERADMIN_PHONE` + `SUPERADMIN_PASSWORD` (optional `SUPERADMIN_EMAIL`,
`SUPERADMIN_NAME`) it creates the first SUPERADMIN account once; an existing user is never changed and the
password is never printed. On stage, `go_live --with-demo` also runs `seed_demo_data`; it is refused in production.

With docker compose: `docker compose exec qb python manage.py go_live` (pass `-e SUPERADMIN_PHONE=… -e SUPERADMIN_PASSWORD=…`
for the first run, then drop them).

Demo commands (`seed_demo_data`, `load_demo_fixtures`, `export_demo_fixtures`) refuse to run unless
`DEMO_DATA_ENABLED` is on, and never in production.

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

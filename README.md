# QuickBills backend

Django API for QuickBills (`/api/v1`). Locally it runs on http://localhost:8100 (`../dev.sh start`).

## Set up a database

```sh
.venv/bin/python manage.py migrate
.venv/bin/python manage.py loaddata fixtures/basic_data.json   # mandatory data, every environment
.venv/bin/python manage.py loaddata fixtures/demo_data.json    # demo data, development/stage only
```

`load_demo_fixtures` does both loads in one step. `basic_data.json` holds only what the app needs to run: ledger
reference data, expense categories, notification templates, banks, bill presets, the default super admin
(254700000000) and the default organisation (Tanzira). `demo_data.json` adds the demo users and organisations,
including the demo super admin 254710956633. On development and stage every login OTP is `00000`.

The default super admin's password is in `../.dev/quickbills-superuser-password` (local, never committed).
Production and stage must replace it: run `go_live` with `DEFAULT_SUPERUSER_PASSWORD` set.

Rebuild both files with `.venv/bin/python manage.py build_fixtures` (it uses scratch databases only). The rules
are in `base/fixtures.py`; the deploy steps are in [docs/go-live.md](docs/go-live.md).

## Tests

```sh
.venv/bin/python manage.py test
```

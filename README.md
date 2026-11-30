# Warehouse Management System — API

Django REST Framework API for the warehouse management app. The main project documentation (overview, design, AI usage) lives in the UI repository: https://github.com/ajay2701/Warehouse-Mangement-FE

Hosted: UI https://exam.appsmaster.info, API base URL https://exam.appsmaster.info (endpoints under `/api/`, readiness at `/health/`).

## Supported runtime

- Python **3.13** (developed on 3.13.3)
- Dependencies: see `requirements.txt`

## Local setup

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env                 # edit values; .env is git-ignored
python manage.py migrate --noinput
python manage.py seed_demo           # idempotent: safe to re-run
python manage.py runserver 127.0.0.1:8000 --noreload
```

Readiness check: `GET /health/` returns 200 without authentication.

## Environment variables

Settings read real environment variables. For local convenience, `backend/.env` is also loaded if it exists, but **real environment variables always take precedence** over `.env`. `DJANGO_ENV_FILE` can point to a different file.

| Variable | Purpose |
|---|---|
| `SQLITE_PATH` | SQLite database file path. Default: `backend/db.sqlite3` |
| `DATABASE_URL` | Hosted relational DB (e.g. `postgres://…`). If set, it takes precedence over `SQLITE_PATH` |
| `DJANGO_SECRET_KEY` | Required unless `DJANGO_DEBUG` is true. Startup fails without it |
| `DJANGO_DEBUG` | `true` / `1` / `yes` / `on` enable debug. **Default: off** |
| `DJANGO_ALLOWED_HOSTS` | Comma-separated hostnames. Default: `127.0.0.1,localhost` |
| `CORS_ALLOWED_ORIGINS` | Comma-separated UI origins. Default: `http://127.0.0.1:5173,http://localhost:5173` |
| `DJANGO_BEHIND_HTTPS_PROXY` | `true` only when hosted behind an HTTPS proxy. Then the proxy's `X-Forwarded-Proto` is trusted, plain HTTP is redirected to HTTPS (except `/health/`, for the host's own probe), cookies are Secure and HSTS is sent for this host only (not subdomains: on a shared hosting domain they aren't ours). Default off, so local runs over `http://127.0.0.1` work even with debug off. With it on, `python manage.py check --deploy` reports no warnings (tested) |
| `DJANGO_HSTS_SECONDS` | How long browsers remember to use HTTPS, when the above is on. Default `31536000` (one year) |
| `DJANGO_TIME_ZONE` | Decides where "end of day" falls for dashboard history. Default: `UTC` |
| `TOKEN_TTL_HOURS` | Auth token lifetime in hours. Default: `12` |
| `DJANGO_ADMIN_ENABLED` | Serve Django's built-in admin site at `/admin/`. Default: the same as `DJANGO_DEBUG`, so it's on for local development and off when hosted (then `/admin/` is a 404). The app never needs it. Its login has no attempt limit and its user pages skip the API's rules (deactivating doesn't revoke tokens; the "always one active admin" check doesn't run), so don't turn it on for a public deployment |
| `DJANGO_NUM_PROXIES` | How many proxies in front of the API add to `X-Forwarded-For`; the login rate limit uses it to find the real client IP. Default `0` locally (the header is ignored, since any client can send it) and `1` when `DJANGO_BEHIND_HTTPS_PROXY` is on (the last entry, added by the host's proxy, is used). Set it only if the host chains several proxies. Anything but a whole number ≥ 0 stops startup |
| `LOGIN_THROTTLE_RATE` | Login attempts allowed per client IP, e.g. `20/min` (default). `evaluation.json` raises it to `300/min` because the Playwright suite logs in often. The counters are kept in the database (Django's database cache, table `django_cache`, created by `migrate`), so every server process shares them and a restart doesn't reset them |
| `EVAL_ADMIN_USERNAME`, `EVAL_ADMIN_PASSWORD` | Demo admin, created or updated by `seed_demo` |
| `EVAL_AUDITOR_USERNAME`, `EVAL_AUDITOR_PASSWORD` | Demo auditor |
| `EVAL_TECHNICIAN_USERNAME`, `EVAL_TECHNICIAN_PASSWORD` | Demo technician |

## Tests

```bash
python manage.py test          # with DJANGO_DEBUG=true in .env, or prefix the command with it
```

The settings tests ignore your `.env` and set their own variables. The ones that send requests in a fresh process each get their own migrated temporary SQLite file, so they never touch `backend/db.sqlite3` and pass on a fresh clone.

The real concurrency tests need Postgres row locks and are skipped on SQLite. To run the whole suite against a local Postgres server (Django creates and drops a temporary `test_…` database):

```bash
DATABASE_URL=postgres://localhost/postgres python manage.py test --noinput
```

## Seeding

`python manage.py seed_demo` (run after `migrate`; `evaluation.json` runs it for the evaluator). Safe to run any number of times, and it never deletes anything:

| Item | First run | Later runs |
|---|---|---|
| Warehouse `Main` (5×5, A1 transfer point) | created, cells in use from 7 days ago | left unchanged, even if resized |
| Shuttle `SH-01` | created (Idle, 87 %) | left unchanged |
| Demo users from the six `EVAL_*` variables | created with their roles | role, active flag and exact username restored; a changed password is updated and that user's tokens revoked |
| Sample history (10 pallets, 14 movements) | added | skipped if the warehouse has any pallet |

All six `EVAL_*` variables are required; a missing or blank one stops the command before it writes anything, naming every missing variable. Values from the real environment win over `backend/.env`, which only fills in what's missing. Passwords are used exactly as given (not trimmed, not strength-checked) and never printed.

If the sample plan doesn't fit an existing `Main` (smaller grid, or cells added recently), only the history is skipped, with a warning; users and the rest are still set up. No destructive reset command is offered.

## Local vs hosted

The hosted demo runs on one AWS EC2 server (Ubuntu, arm64):

| | Local evaluation | Hosted |
|---|---|---|
| Web server | `runserver 127.0.0.1:<port>` | gunicorn (3 workers) on `127.0.0.1:8000`, run by systemd, behind nginx |
| HTTPS | none (plain `http://127.0.0.1`) | nginx ends TLS (Let's Encrypt certificate, renewed automatically) and forwards to gunicorn. `DJANGO_BEHIND_HTTPS_PROXY=true`, `DJANGO_NUM_PROXIES=1` |
| UI | Vite dev server (`npm start`), another origin, so CORS allows it | the built UI is served by the same nginx: one origin, so the API base URL is the site root. `CORS_ALLOWED_ORIGINS` is still set to that origin |
| Database | SQLite at `SQLITE_PATH` | also SQLite, at `/var/lib/wms/db.sqlite3` on the server's persistent disk (survives restarts and redeploys; not an ephemeral filesystem) |
| Debug, admin site | `DJANGO_DEBUG=true` (from `evaluation.json`), so `/admin/` is on | debug off, `/admin/` off (404). `manage.py check --deploy` reports no issues |
| Login rate limit | `300/min` (`evaluation.json`, for the Playwright suite) | default `20/min` per client IP |
| Demo passwords | the six `EVAL_*` values the evaluator supplies | different disposable values, kept only in a root-owned env file on the server (not in either repository) |
| Cold starts | none | none: the server doesn't sleep |

What this means in practice:

- SQLite allows one writer at a time. That's fine for a demo, but the Postgres-only race tests (skipped on SQLite) are the ones that show the locking design; see "Tests".
- There are no automated backups. If the server is lost, `migrate` and `seed_demo` rebuild the demo accounts and sample data, but not changes made since.
- A redeploy pulls both repositories, runs `migrate`, rebuilds the UI and restarts gunicorn. It doesn't re-run `seed_demo`, so data on the hosted site is kept.

## API overview

All `/api/` endpoints take and return JSON. Authenticate with the header `Authorization: Token <key>`. Everything requires a token unless marked public.

| Method | Path | Access | Purpose |
|---|---|---|---|
| GET | `/health/` | public | Readiness: 200 if the DB is reachable, otherwise 503 |
| POST | `/api/auth/login/` | public (rate-limited) | `{username, password}` → `{token, expires_at, user}`. Bad credentials → 401 |
| POST | `/api/auth/logout/` | any role | Deletes the caller's token → 204 |
| GET | `/api/auth/me/` | any role | Current user: `id`, `username`, `role`, `capabilities` |
| GET | `/api/locations/` | any role | Map data: `warehouse` (id, name, rows, columns), `summary` (storage_total, occupied, free), and `cells` in row-then-column order. Each cell has `code, row, column, column_label, is_transfer_point, state` (`free` / `occupied` / `transfer_point`) and `pallet` (or null). Optional `?warehouse=<id>` |
| GET | `/api/locations/<code>/` | any role | One cell, same shape as a map entry. Case-insensitive code; unknown or retired → 404 |
| GET | `/api/dashboard/` | auditor, admin | `current` (capacity, occupied, free, occupancy_percent), `history` (one entry per day, oldest first: date, measured_at, capacity, occupied, free), `activity` (loads/unloads in the window), `pallets` (current stock table), `time_zone`. `?days=` 1–90, default 7; optional `?warehouse=<id>` |
| GET | `/api/movements/` | auditor, admin | Audit log, newest first. Filters: `type` (LOAD/UNLOAD), `pallet` (id), `pallet_number`, `location`, `user`, `warehouse`, `since` (inclusive), `before` (exclusive; ISO date or datetime). Cursor pagination: `{next, previous, results}`, `page_size` default 50, max 200 |
| GET | `/api/shuttles/` | any role | `{warehouse, shuttles: [{id, identifier, status, status_label, battery_percent, updated_at}]}`. Stored values, read-only; optional `?warehouse=<id>` |
| POST | `/api/pallets/` | technician, admin | Load. Body: `{location, pallet_number, barcode, product_name, quantity, warehouse?}` → **201** pallet. `warehouse` is needed only when several exist |
| POST | `/api/pallets/<id>/unload/` | technician, admin | Unload by pallet id → **200** pallet (`status: "UNLOADED"`) |
| GET | `/api/users/` | admin | `{users: [{id, username, role, role_label, is_active, last_login, date_joined}]}`, by username, inactive users included. Never includes passwords |
| POST | `/api/users/` | admin | Create: `{username, password, role}` → **201** user. Usernames are unique ignoring case; passwords must pass `AUTH_PASSWORD_VALIDATORS`; any other field is ignored |
| GET | `/api/users/<id>/` | admin | One user, same shape as a list entry. Unknown → 404 |
| PATCH | `/api/users/<id>/` | admin | `{role?, is_active?}` (at least one) → 200 user. Deactivating deletes the user's tokens (logged out at once). Your own account: `self_deactivate` / `self_demote` → 400. No DELETE: users are deactivated, never deleted |
| POST | `/api/users/<id>/password/` | admin | `{password, current_password?}` → **204**. Checked by `AUTH_PASSWORD_VALIDATORS`; all the user's tokens are revoked. `current_password` is required only for your own account (`wrong_password` → 400) |

**Errors.** 400, 404 and 409 responses look like this:

```json
{"detail": "Location B3 is already occupied by pallet PAL-1.", "code": "occupied",
 "field": "location", "errors": {"location": ["Location B3 is already occupied by pallet PAL-1."]}}
```

401 and 403 contain only `detail`. Status codes: **400** bad input, the transfer point, or an unknown or retired cell; **404** unknown pallet id; **409** occupied cell, duplicate in-stock pallet number or barcode, or already unloaded. **413** request body over 64 KB (same shape, `code: "too_large"`), on every endpoint and before authentication.


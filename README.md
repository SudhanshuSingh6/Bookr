# Bookr

[![CI](https://github.com/SudhanshuSingh6/Bookr/actions/workflows/ci.yml/badge.svg)](https://github.com/SudhanshuSingh6/Bookr/actions/workflows/ci.yml)

A ticket-booking backend (movies, venues, shows, seats) built around one guarantee:
**a seat is never sold twice**, even under concurrent requests, retries and failures.
The rules that make this hold are enforced by PostgreSQL constraints and row locks, not
only by application code; see [BUILD_PLAN.md](BUILD_PLAN.md#critical-rules-must-always-hold).

**Stack:** Python 3.12 · FastAPI · async SQLAlchemy 2 + asyncpg · PostgreSQL 16 · Alembic ·
Redis · Celery · JWT (PyJWT) + bcrypt · pytest · ruff · uv

> Status: Phase 1 (auth, catalog, show scheduling, public browse) and Phase 2 (the
> booking engine: seat map, holds, bookings with idempotency keys, history, cancellation)
> are complete. Phase 3 is in progress: refresh tokens, logout and the hold expiry job are
> done; emails and reports are next.

## Quick start

Needs [uv](https://docs.astral.sh/uv/) and Docker.

```bash
uv sync                                    # Python 3.12 + dependencies
cp .env.example .env                       # then set JWT_SECRET, e.g. with:
python3 -c "import secrets; print(secrets.token_urlsafe(48))"

docker compose up -d                       # PostgreSQL (host port 5434) + Redis
uv run alembic upgrade head                # create the schema

uv run python -m scripts.create_admin --email admin@bookr.dev --name Admin   # asks for a password
uv run python -m scripts.seed              # 1 city, 2 venues, 4 screens, 5 movies, 20 shows

uv run uvicorn app.main:app --reload
```

Open **http://localhost:8000/docs**.

Background jobs (optional; bookings are correct without them, see "Design notes"):

```bash
uv run celery -A app.workers.celery_app worker -l info   # runs jobs
uv run celery -A app.workers.celery_app beat -l info     # schedules them: hold expiry every minute
```

The seed is safe to re-run: it only creates what is missing. It schedules shows for the
next 5 days, so running it again on a later day adds the new days.

## Try it in Swagger

1. **Browse without logging in:** `GET /movies`, then `GET /shows?city=1&date=<YYYY-MM-DD>`.
   `date` is the day on the *venue's* calendar, not UTC.
2. **Log in as admin:** click **Authorize** and enter the admin email and password.
3. **Schedule a show:** `POST /admin/shows` with a local wall-clock time, e.g.
   `"start_local": "2026-12-24T19:00:00"`. It is stored in UTC, and the end time is
   start + movie length + a 15-minute cleaning buffer.
4. **See an error:** post the same show again. Every error has one shape:
   ```json
   {"error": {"code": "SHOW_OVERLAP", "message": "Another show on this screen overlaps this time"}}
   ```
5. **Book seats** (log in as a normal user: `POST /auth/register`, then **Authorize**):
   - `GET /shows/{id}/seats`: the seat map (public)
   - `POST /shows/{id}/holds` with `{"seat_ids": [..]}`: holds them for 5 minutes, all or none
   - `POST /bookings` with `{"hold_id": ".."}` and an `Idempotency-Key` header (any unique
     string): pays (mock) and books. Send the same key again and you get the same booking
     back, not a second one. `"payment_token": "tok_fail"` simulates a declined card.
   - `GET /bookings`: your history; `POST /bookings/{id}/cancel`: up to 2 hours before
     the show, seats freed and refunded (mock)
6. **Sessions:** `POST /auth/login` also returns a `refresh_token`. `POST /auth/refresh`
   with `{"refresh_token": ".."}` returns a new pair; each refresh token works once.
   `POST /auth/logout` (logged in, same body) ends that session.

## Tests

```bash
uv run pytest                              # creates and migrates a separate bookr_test database
uv run ruff check . && uv run ruff format --check .
```

CI (GitHub Actions, `.github/workflows/ci.yml`) runs the lint, a migrations-match-models
check (`alembic check`) and the whole suite against PostgreSQL 16 on every push.

Highlights:
- **The defined-outcomes table:** `uv run pytest -v tests/test_outcomes.py` checks every
  situation in [BUILD_PLAN "Defined outcomes"](BUILD_PLAN.md#defined-outcomes-return-exactly-these)
  returns exactly its status and error code, including database down (503) and Redis down.
- **Concurrency:** 100 users holding one seat at once → exactly one succeeds; a confirm
  racing a takeover of the same seats at the hold's deadline; duplicate confirms with the
  same Idempotency-Key → one payment; mixed load with cancellations and resales. After each,
  a consistency check proves no seat is sold twice.

## Layout

```
app/
  core/       config, database engine, security (JWT, bcrypt), error handling, dependencies
  models/     SQLAlchemy tables
  schemas/    Pydantic request/response models
  services/   business logic (no HTTP here)
  routers/    HTTP endpoints, thin: validate → call a service → respond
  workers/    Celery app, Beat schedule and tasks (thin wrappers around services)
alembic/      migrations
scripts/      create_admin, seed
tests/        pytest suite (real PostgreSQL, no mocks for the database)
```

## Design notes

- **No overlapping shows:** a PostgreSQL `EXCLUDE USING gist` constraint on
  `(screen_id, tstzrange(start_time, end_time))`. The app checks first for a friendly
  error; the constraint is the guarantee under concurrency.
- **Time zones:** times are stored in UTC and entered in the venue's IANA zone. Local times
  that daylight saving skips or repeats are rejected (422) instead of guessed.
- **History is kept:** every foreign key is `ON DELETE RESTRICT`; nothing cascades. A
  cancellation changes statuses; no row is ever deleted.
- **A seat is never sold twice:** row locks (lock in seat order, then claim with the rule in
  the `UPDATE`), plus a partial unique index as the final guard. Every deadline is judged
  on the database clock. See the design decision records in [docs/decisions](docs/decisions).
- **Refresh tokens rotate:** each refresh replaces the token with a new one in the same
  family. Presenting an already-used token again (a stolen copy, or a replay) revokes the
  whole family, so the newest token stops working too. Two refreshes racing with the same
  token count as reuse as well: exactly one gets a token, then the family is revoked (the
  strict rule; a grace window would reopen the replay gap). Logout revokes the family.
  Access tokens stay stateless, so one already issued lasts until it expires (30 min).
- **Hold expiry is housekeeping:** every deadline is already judged on the database clock
  by the hold and confirm paths, so correctness never waits for the job. Every minute, Beat
  marks expired holds `EXPIRED` and frees only the seats they still own, one hold per
  transaction, skipping (`SKIP LOCKED`) any hold a confirm is working on. Celery workers are
  synchronous, so each task run starts its own event loop (`asyncio.run`) with a fresh
  NullPool engine, reusing the async service code instead of duplicating it with a sync
  driver (see `app/workers/tasks.py`).
- **Roles:** the API never accepts a role from a client. Admins are made only with
  `scripts/create_admin.py`.

The full plan, database design and acceptance criteria are in [BUILD_PLAN.md](BUILD_PLAN.md).

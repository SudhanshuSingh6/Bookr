# Bookr

A ticket-booking backend (movies, venues, shows, seats) built around one guarantee:
**a seat is never sold twice**, even under concurrent requests, retries and failures.
The rules that make this hold are enforced by PostgreSQL constraints and row locks, not
only by application code; see [BUILD_PLAN.md](BUILD_PLAN.md#critical-rules-must-always-hold).

**Stack:** Python 3.12 · FastAPI · async SQLAlchemy 2 + asyncpg · PostgreSQL 16 · Alembic ·
Redis · JWT (PyJWT) + bcrypt · pytest · ruff · uv

> Status: Phase 1 (core MVP: auth, catalog, show scheduling, public browse) is complete.
> The booking engine (holds, bookings, idempotency) is Phase 2.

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

## Tests

```bash
uv run pytest                              # creates and migrates a separate bookr_test database
uv run ruff check . && uv run ruff format --check .
```

The tests include concurrency cases: two simultaneous overlapping show creations must end
in exactly one 201 and one 409.

## Layout

```
app/
  core/       config, database engine, security (JWT, bcrypt), error handling, dependencies
  models/     SQLAlchemy tables
  schemas/    Pydantic request/response models
  services/   business logic (no HTTP here)
  routers/    HTTP endpoints, thin: validate → call a service → respond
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
- **History is kept:** every foreign key is `ON DELETE RESTRICT`; nothing cascades.
- **Roles:** the API never accepts a role from a client. Admins are made only with
  `scripts/create_admin.py`.

The full plan, database design and acceptance criteria are in [BUILD_PLAN.md](BUILD_PLAN.md).

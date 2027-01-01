
# Tartarus Backend

The backend is built with FastAPI and uses Python 3.12.
Dependencies are managed with uv.

## Getting started

Make sure you have uv installed. From the repository root, run:

```sh
cd backend
uv sync --locked
cp .env.example .env
```

The `.env` file contains the local backend configuration.
You can change `APP_VERSION` or `FRONTEND_ORIGIN` if needed.
The frontend origin defaults to `http://localhost:5173`.

The storage layer talks to MongoDB. `MONGODB_URL` defaults to
`mongodb://localhost:27017` and `MONGODB_DATABASE` defaults to
`tartarus`. Start MongoDB before the backend, for example:

```sh
docker run -d --name tartarus-mongo -p 127.0.0.1:27017:27017 mongo:7
```

The application connects on startup, creates its indexes if they are
missing, and closes the connection on shutdown. If MongoDB is not
reachable the backend stops with a connection error instead of serving
requests with a broken database.

Keep `.env` out of Git and use `.env.example` as the template.

## Running the backend

From the `backend/` directory, run:

```sh
uv run uvicorn app.main:app --reload
```

The server will be available at http://localhost:8000.

To check if the backend is running, visit:

- http://localhost:8000/api/health — returns the status, version and current UTC time.
- http://localhost:8000/docs — interactive API documentation.

## Running checks

CI runs these on every pull request. From the `backend/` directory, run:

```sh
uv run ruff check .
uv run pytest
```

## Adding dependencies

Use `uv add <package>` when adding a new dependency so that
`pyproject.toml` and `uv.lock` stay in sync.

## Request limits and queue capacity

Set the API environment in Compose or use `backend/.env` for local development.
Use the same Redis database, rules and capacity on all API instances.

| Variable | Default | Purpose |
| --- | --- | --- |
| REDIS_URL | redis://localhost:6379/0 | Redis for SlowAPI and RQ. Compose uses the redis service. |
| UPLOAD_RATE_LIMIT | 10/10minutes | Fixed window for POST /api/upload, including rejected attempts. |
| READ_RATE_LIMIT | 120/minute | One window for status polling and file downloads combined. |
| MAX_QUEUE_LENGTH | 50 | Maximum pending jobs in the default queue, excluding running jobs. |

Compose gives Vite the fixed address `172.30.229.2` on the proxy network.
Uvicorn trusts only that address via `FORWARDED_ALLOW_IPS`. Vite replaces
incoming forwarded headers with the socket peer and protocol. Direct API
requests cannot select an IP by sending a header. Clients behind the same
NAT share a quota if Vite sees the same source address for both.

Compose sets
`VITE_UPLOAD_API_URL=/api/upload`. Set the same variable when starting Vite
locally to exercise real uploads instead of the mock.

Each GET to `/api/submissions/{id}/events` (the SSE route from #223)
uses one read, including reconnects. Messages on an open stream cost
no additional reads. A new connection over quota receives 429 before
streaming begins. Polls and artifact downloads share the same counter.

Health checks and CORS preflights are exempt. A 429 includes Retry-After in
seconds, the rule and the affected scope. Each rule
accepts a single positive limits expression such as `2/5seconds`.

A full queue returns 503 before parsing uploads, including
duplicates. RQ enqueueing rechecks capacity in a watched Redis transaction.
If Redis is unavailable, uploads return 503 and
reads continue with a warning.

### Verify locally

Start a fresh test API with Redis, MongoDB, `UPLOAD_RATE_LIMIT=2/5seconds`
and `READ_RATE_LIMIT=3/5seconds`. From backend, run
`uv run --group dev python scripts/verify_rate_limits.py --uploads 2 --reads 3`.
The script exhausts uploads and reads separately, checks both 429 responses
and their Retry-After headers, then verifies recovery for both. The default
counts are ten uploads and 120 reads. A run can take ten minutes. Use a test instance because this creates a submission.

Run `uv run --group dev pytest tests/test_ratelimit.py` with
`TARTARUS_REQUIRE_REDIS_TESTS=1` to require the Redis tests.

### Verify Compose client isolation

From the repository root, use a fresh test stack with free service ports.
Wait until Vite is ready before running the probe.

```sh
UPLOAD_RATE_LIMIT=1/minute docker compose up -d --build web
sh backend/scripts/verify_compose_ips.sh
```

The probe sends empty uploads from the API container and a second
one-off container through Vite. Each IP must get 422 for the missing
file, then 429 even after changing the forwarded header. No job is queued.

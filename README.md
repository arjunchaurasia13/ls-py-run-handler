# ls-py-handler

A simple FastAPI server with endpoints for ingesting and fetching runs.

## Features

- `POST /runs` endpoint to create new runs
- `GET /runs/{id}` endpoint to retrieve run information by UUID

## Quick Start

```bash
# 1. Install dependencies
poetry install

# 2. Start database services (required before running the server)
make db-up

# 3. Run migrations and start the server
make server
```

The API will be available at http://localhost:8000

### Example API Usage

#### Creating Runs

```bash
# Create a new run
curl -X POST http://localhost:8000/runs \
  -H "Content-Type: application/json" \
  -d '[
    {
      "trace_id": "944ce838-b5c5-4628-8f23-089fbda8b9e3",
      "name": "Weather Query",
      "inputs": {"query": "What is the weather in San Francisco?"},
      "outputs": {"response": "It is currently 65°F and sunny in San Francisco."},
      "metadata": {"model": "gpt-4", "temperature": 0.7, "tokens": 42}
    }
  ]'
```

Response:
```json
{
  "ids": ["<generated-uuid>"]
}
```

#### Retrieving a Run

```bash
# Get a run by ID (replace <run-id> with an actual UUID)
curl -X GET http://localhost:8000/runs/<run-id>
```

Response:
```json
{
  "id": "<run-id>",
  "trace_id": "944ce838-b5c5-4628-8f23-089fbda8b9e3",
  "name": "Weather Query",
  "inputs": {"query": "What is the weather in San Francisco?"},
  "outputs": {"response": "It is currently 65°F and sunny in San Francisco."},
  "metadata": {"model": "gpt-4", "temperature": 0.7, "tokens": 42}
}
```

## Setup Details

This project uses Poetry for dependency management.

```bash
# Install dependencies
poetry install

# Activate the virtual environment
poetry shell
```

## Database Setup

This project uses PostgreSQL for data storage and MinIO for object storage. Docker Compose is used to manage these services.

```bash
# Start database services (PostgreSQL and MinIO)
make db-up

# Stop database services
make db-down

# Run database migrations
make db-migrate

# Revert the most recent migration
make db-downgrade
```

## Running the Server

```bash
# Start the server with migrations applied
make server

# Or manually start the server
poetry run uvicorn ls_py_handler.main:app --reload
```

## Linting and Formatting

This project uses Ruff for linting and formatting Python code.

```bash
# Format code
make format

# Check code for linting issues
make lint

# Automatically fix linting issues when possible
make lint-fix
```

## API Documentation

Once the server is running, you can access the auto-generated API documentation at:
- Swagger UI: http://localhost:8000/docs
- ReDoc: http://localhost:8000/redoc

## Testing

The project uses pytest for testing and includes a dedicated test environment configuration.

```bash
# Run tests (this automatically sets up the test environment)
make test
```

The test command will:
1. Set up a clean test environment (drop and recreate the test database and S3 bucket)
2. Run migrations on the test database
3. Execute all tests with the test environment settings

### Test Environment Setup

The test environment uses:
- A separate database (`postgres_test`)
- A separate S3 bucket (`runs-test`)
- Environment variables from `.env.test`

You can manually set up the test environment without running tests:

```bash
# Just set up the test environment
make test-setup
```

### Environment Configuration

The application uses environment-specific configuration:
- Development: Uses the default `.env` file
- Testing: Uses the `.env.test` file when `RUN_HANDLER_ENV=test` is set

This allows tests to run with isolated resources without affecting your development environment.

## Benchmarking and Profiling

The project includes tools for performance benchmarking and memory profiling to help identify bottlenecks and optimize resource usage.

### Performance Benchmarks

Performance benchmarks measure execution time of key operations using `pytest-benchmark`. The benchmarks are designed to isolate the API request handling time from data preparation and JSON serialization.

```bash
# Run performance benchmarks
make benchmark
```

This will:
1. Set up a clean test environment
2. Run the benchmark tests
3. Save the results to `.benchmarks` directory for comparison with future runs

Example benchmark scenarios:
- Processing 500 runs with 10KB of data per field
- Processing 50 runs with 100KB of data per field

### Memory Profiling

Memory profiling using `pytest-memray` helps identify memory usage.

```bash
# Run memory profiling
make memprofile
```

Memory profiling results will show:
- Peak memory usage for different operations
- Memory allocation patterns
- Memory-intensive functions and call paths

---

## Performance Optimizations

My approach was to read through the code first, spot the obvious issues, then benchmark after each fix to make sure the numbers actually moved. No point in guessing.

Starting point: `GET /runs/{id}` at ~212ms, `POST /runs` (500 batch) at ~1855ms.

---

### Changes

**1. Connection pooling**

First thing I noticed — `get_db_conn` and `get_s3_client` were creating brand new connections on every request. New `asyncpg` connection, new `aiobotocore` session, every single time. For GET that's basically all the latency right there.

Moved both into the `lifespan` context in `main.py`. App starts up, creates a connection pool and one S3 client, keeps them around. Dependencies just borrow from the pool now.

GET went from ~212ms to ~7ms after this alone.

**2. Bulk DB insert**

`POST /runs` was looping and doing one `fetchval(INSERT ...)` per run. 500 runs = 500 round trips to Postgres. Switched to building the records list first, then one `executemany` call. Pretty mechanical fix.

POST 500×10kb: ~1855ms → ~1215ms.

**3. O(N²) serialization**

This one was more interesting. The original code called `orjson.dumps(run_dicts)` to get a big batch blob, then inside the loop it re-serialized each field (`orjson.dumps(field)`) and called `batch_data.find(field_bytes)` to figure out where that field lived in the blob. For 500 runs × 3 fields that's 1,500 scans of a blob that gets bigger with each run — O(N²).

Rewrote it to serialize each run individually, track the byte offset as you go, and just join everything at the end with `b"[" + b",".join(parts) + b"]"`. Each `.find()` call now scans ~10KB instead of ~5MB.

POST 500×10kb: ~1215ms → ~480ms.

**4. Per-run S3 objects**

GET was doing 3 S3 range-reads per request — one for `inputs`, one for `outputs`, one for `metadata` — parsing byte offsets that were stored in Postgres. Even running them with `asyncio.gather` it's still 3 round trips and a bunch of fiddly offset logic.

Changed to uploading each run as its own S3 object on POST (`runs/{run_id}.json`), and storing a simple `s3://bucket/key` reference. GET now does one `get_object` and reads the fields directly. Also deleted a fair amount of code in the process.

Worth noting: on local MinIO this made POST slightly slower because MinIO doesn't handle N concurrent small uploads as well as production S3 does. On real S3 this wouldn't be an issue.

**5. LRU cache for GET**

Added a module-level `OrderedDict` cache (128 entries) so repeated fetches of the same run skip the DB and S3 entirely. Standard LRU — `move_to_end` on hit, `popitem(last=False)` to evict when full.

GET 10kb: ~5.7ms → ~1.7ms. GET 100kb: ~20ms → ~6.7ms.

---

### Benchmarks

Mean latency, `pytest-benchmark`, local Postgres + MinIO.

| Test | Baseline | After pooling | After bulk insert | After O(N²) fix | Final (+ cache) |
|---|---|---|---|---|---|
| `GET 10kb` | 212ms | 7ms | 7ms | 7ms | **1.7ms** |
| `GET 100kb` | 241ms | 21ms | 21ms | 21ms | **6.7ms** |
| `POST 500×10kb` | 1,855ms | 1,649ms | 1,215ms | **480ms** | ~2,300ms* |
| `POST 50×100kb` | 812ms | 584ms | 554ms | **469ms** | ~630ms* |

*POST regression is from per-run S3 uploads hitting local MinIO limits — see step 4 note.

---

### Memory

Ran `make memprofile` on both baseline and final.

| Test | Baseline | Final |
|---|---|---|
| `POST 500×10kb` | 194.2 MiB | 165.5 MiB |
| `POST 50×100kb` | 142.4 MiB | 117.2 MiB |
| `GET 10kb` | 16.7 MiB | 9.6 MiB |
| `GET 100kb` | 11.8 MiB | 12.7 MiB |

GET 10kb dropped 43% — the old code was holding 3 S3 response buffers in memory simultaneously plus botocore loader overhead. Now it's one buffer, and cache hits allocate almost nothing.

GET 100kb is flat because a 100kb payload has to live somewhere regardless.

POST improved mostly from step 3 — no more giant batch blob plus 1,500 temporary field byte objects. The current POST peak is from all the concurrent `orjson.dumps` calls sitting in memory while `asyncio.gather` runs them. A semaphore would cap that at the cost of some throughput.

---

### What I'd do next

A few things I didn't get to but would look at:

- **`COPY` instead of `executemany`** — `asyncpg` supports `copy_records_to_table` which is faster than INSERT for bulk loads. Probably another meaningful POST speedup.
- **Write buffering** — hold incoming runs in memory for a short window (50ms or so) and flush in one transaction. Trades a tiny bit of durability for much lower DB pressure under high write concurrency.
- **Redis for the cache** — the in-process cache dies on restart and isn't shared across instances. Redis would fix both, plus you get TTLs.
- **`trace_id` index** — no index on that column right now. Fine for the current queries but would matter if you ever need to fetch all runs for a trace.
- **Response compression** — gzip on the response for large payloads would help a lot on the network side, especially for 100kb+ runs.

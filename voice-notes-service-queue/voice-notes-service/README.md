# Voice Task Service — durable intake, queue and workers around the voice→note pipeline

(The original pipeline README is preserved at `docs/PIPELINE_README.md`; the pipeline code under `service/` is **unmodified**.)

## 1. What this is — and one important finding

The archive you provided is **not an HTTP speech-to-text service**. It is TesaNote's production *voice → note* pipeline
(ffmpeg clean-up → chunking → AvalAI Whisper STT → note writing → HTML/JSON/transcript), exposed as **one synchronous Python
function**, `voice_notes.process_audio(path, out_dir=…)`, with no API and no queue (its README and `docs/SCALING.md` say so
explicitly). So "forward requests to the STT service" is implemented as **"call `process_audio` inside worker processes"**, exactly
the shape `docs/SCALING.md` recommends: one job per process, N processes, Postgres, Redis for shared provider limits,
retry only transient stages. Facts taken from the code that drive the design:

| Fact (source) | Consequence here |
|---|---|
| `process_audio` is synchronous, minutes long, never raises for pipeline failures (`runner.py`) | Workers run it in dedicated **processes**; the API never calls it |
| Not thread-safe; use processes (`SCALING.md`) | `app/worker.py` spawns one process per slot (`spawn`, clean interpreter) |
| Real bottleneck = provider limits (45 RPM, 4 concurrent, shared only via Redis) | **Cluster-wide cap** `VQ_GLOBAL_MAX_PROCESSING` enforced inside the claim transaction; more workers cannot exceed it; compose ships Redis |
| Failure `error_stage` values (`VALIDATION`, `AUDIO_INPUT`, `NOTE_MODEL_PRECHECK`, `*_TIMEOUT`, `NOTE_GENERATION`, `SERVICE`) | `app/errors.py`: never retry `VALIDATION/AUDIO_INPUT`; `NOTE_MODEL_PRECHECK` = provider outage → circuit breaker |
| Raises `ValueError/FileNotFoundError` for bad input, `RuntimeError` for a missing API key | mapped to *permanent input failure* / *wait for operator fix (no loss)* |
| Formats: mp3 wav m4a aac ogg opus flac wma mp4 webm amr; max 150 min | identical allow-list and default duration limit |
| 30-min pipeline timeout starts inside the call | queue time never counts against it |
| Every call costs money | tests use a fake provider; **`process_audio` was never run with a real key** |

The output of a task is the pipeline's: `note.html`, `note.json`, `transcript.txt` (+ `note.pdf` if enabled).

## 2. Architecture

```mermaid
flowchart LR
  C[Client / other microservice] -- "POST /v1/tasks (multipart)" --> API
  subgraph API["API (FastAPI, stateless, N replicas)"]
    V[auth · size cap · magic bytes · ffprobe · sha256] --> A[admission: rate limit · per-user cap · queue depth · disk]
  end
  A -- "stream to disk (1 MiB chunks)" --> SP[(Spool volume<br/>audio per task)]
  A -- "INSERT RECEIVED→QUEUED (one tx)" --> Q[(Queue DB<br/>SQLite-WAL or Postgres<br/>jobs · events · workers · breaker · counters)]
  C -- "202 {task_id}" --- API
  C -- "GET status / SSE / result / files" --> API --> Q
  subgraph W["Worker hosts (scale out)"]
    W1[worker process 1] --- W2[worker process 2] --- WN[…]
  end
  W -- "claim_next(): fair, capped, leased" --> Q
  W -- reads --> SP
  W -- "process_audio()" --> P[[Existing pipeline<br/>ffmpeg → AvalAI STT → note]]
  P -- "limits shared via" --> R[(Redis)]
  W -- "results" --> RS[(Results volume)]
  API -- "/metrics /v1/stats" --> M[Prometheus]
```

Request path: **validate → spool → one transaction creates the task (`RECEIVED`→`QUEUED`) → `202` with the task id.** No HTTP request
ever waits for transcription. Workers *pull*; the cluster-wide cap, per-user cap, fairness and back-off are decided inside one
locked transaction, so adding workers is just starting more processes.

### Task lifecycle

`RECEIVED → QUEUED → PROCESSING → COMPLETED`; failures go `PROCESSING → RETRYING → PROCESSING …` (exponential back-off with jitter)
and end in `FAILED` (permanent, or retries exhausted = **dead-letter**, audio kept). Extra state `CANCELLED`. `RECEIVED` and `QUEUED` are
written in the same transaction, so clients normally observe `QUEUED`; both appear in `?history=true`.

### Technology choices (and what was deliberately left out)

* **A durable table is the queue** (SQLite-WAL by default, PostgreSQL for several hosts). The requirements that matter here —
  per-user fairness, per-user *and* cluster-wide concurrency caps, exact status/position, DLQ, lease-based crash recovery, idempotency —
  are queries and transactions. RabbitMQ/Kafka/Celery would still need a database for task state and could not express these rules
  natively; Redis would add a second source of truth. Result: **no broker to operate**; the only extra infra is what the pipeline already
  wanted (Postgres, Redis for provider limits).
* **FastAPI + uvicorn** (recommended by `docs/FRONTEND_GUIDE.md`); polling is the primary client mechanism, **SSE** is offered for live updates.
* **Spawned worker processes** (pipeline requirement), supervised with restart/back-off and graceful stop.
* Not included: object storage (spool/results use a shared volume; see limits), WebSockets, a UI (not requested in your brief), Grafana dashboards.

## 3. Reliability mechanics

* **Leases + fencing.** A claimed task has `lease_expires_at`, renewed by a heartbeat thread. If a worker dies (kill -9, OOM, host loss) the lease
  expires, `reap_expired()` (run by every worker every `VQ_MAINTENANCE_INTERVAL_SECONDS`) re-queues it. `complete()`/`fail_attempt()` only succeed for the
  current lease holder, so a "zombie" cannot overwrite a re-queued task → **no duplicate completion**. Partial outputs of dead attempts are deleted.
* **Provider outage.** Outage-class failures (`NOTE_MODEL_PRECHECK`, bad key, 429/5xx/connection hints) trip a **shared circuit breaker**
  (closed → open → one probe → closed). While open no worker claims anything; queued tasks stay queued; the attempt is *refunded*, so an outage does
  not burn the retry budget (capped by `VQ_OUTAGE_REQUEUE_LIMIT`). Workers resume automatically.
* **Retries:** `VQ_MAX_ATTEMPTS` (4), back-off `30s·2ⁿ` ±20% capped at 900 s; `AUDIO_INPUT/VALIDATION` are never retried.
* **Dead-letter queue:** `FAILED` + `dead_letter=1`, audio retained until the retention TTL. `POST /v1/tasks/{id}/retry` (owner) or `python -m app.admin dlq|requeue <id>`.
* **Idempotency / duplicates:** `Idempotency-Key` header (per user) and content-hash de-duplication (same user + same bytes + same parameters returns the existing task).
* **Graceful shutdown:** SIGTERM → finish the current task, deregister; after `VQ_SHUTDOWN_GRACE_SECONDS` the supervisor kills and the lease mechanism recovers the task.
* **Backpressure:** `503 queue_full` (+`Retry-After`) when queue depth, spool bytes or free disk limits are hit; `429` for per-user active/rate limits; refusals happen **before** bytes are stored.
* **Memory/disk:** uploads stream in 1 MiB chunks to `*.part`, fsynced and renamed only when complete; oversize/incomplete uploads leave nothing; orphaned spool dirs are purged; results expire after `VQ_RESULT_TTL_HOURS`.
* **Cancel:** queued → cancelled at once; running → flagged, result discarded when the (uninterruptible) pipeline call ends.

## 4. Directory structure

```
app/            api.py (HTTP) · service.py (use-cases) · store.py (queue/state machine) · db.py (SQLite/Postgres) · worker.py
                intake.py (validation) · pipeline.py (real + fake adapters) · errors.py · metrics.py · auth.py · maintenance.py · admin.py
tests/          unit + integration (real worker processes) + API tests         loadtest/  harness.py (stdlib) · locustfile.py
deploy/         prometheus.yml · initdb/                                       docs/      PIPELINE_README.md · SCALING.md · loadtest-results/
Dockerfile.app  docker-compose.yml  requirements-app.txt  requirements-dev.txt  .env.example
service/        the existing pipeline, untouched
```

## 5. Install & run

**Local, no Docker (SQLite queue; what the tests use):**
```bash
python3.12 -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt -r requirements-app.txt -c constraints.txt
cp .env.example .env     # set AVALAI_API_KEY, VQ_API_TOKENS, VQ_ADMIN_TOKEN (and see docs/PIPELINE_README.md: python manage.py migrate in service/)
uvicorn app.api:create_app --factory --port 8080          # API
python -m app.worker --concurrency 4                      # workers (separate terminal, any number of hosts)
```
Without a key, try the whole flow safely: `VQ_PIPELINE_BACKEND=fake VQ_AUTH_MODE=none` (blocked when `VQ_ENV=production`).

**Docker Compose (Postgres + Redis + migrate + API + workers):**
```bash
cp .env.example .env     # fill AVALAI_API_KEY, VQ_API_TOKENS, VQ_ADMIN_TOKEN, POSTGRES_PASSWORD
docker compose up --build -d
docker compose up -d --scale worker=3        # more worker containers; cluster cap still VQ_GLOBAL_MAX_PROCESSING
docker compose --profile monitoring up -d    # Prometheus (put the admin token in deploy/prometheus.yml)
```
Production notes: terminate TLS and set `client_max_body_size` ≥ `VQ_MAX_UPLOAD_MB` on the reverse proxy; the API requires `Content-Length` on uploads (411 otherwise);
mount `data` on a volume shared by API and workers; set `VQ_GLOBAL_MAX_PROCESSING` ≤ your AvalAI concurrency; Postgres for the queue (`VQ_DATABASE_URL`) as soon as workers span hosts.

## 6. API (all JSON: `{"data": …, "request_id": …}` or `{"error": {"code","message","details"}, "request_id": …}`)

Auth: `Authorization: Bearer <token>`; each token maps to a `user_id` that owns its tasks (other users' tasks return `404`). Admin endpoints need `VQ_ADMIN_TOKEN`.
Send `X-Request-ID` to correlate logs across services; it is echoed back.

| Method / path | Purpose |
|---|---|
| `POST /v1/tasks` | multipart `file` (+ optional `title`, `course_name`, `professor_name`, `make_pdf`), header `Idempotency-Key`. `202` new, `200` duplicate |
| `GET /v1/tasks/{id}[?history=true]` | state, attempt, queue position, timings, error |
| `GET /v1/tasks/{id}/result` | transcript + file links when `COMPLETED`; `409 task_not_completed` (details include state/error) otherwise |
| `GET /v1/tasks/{id}/files/{note.html\|note.json\|transcript.txt\|note.pdf}` | download |
| `GET /v1/tasks/{id}/events` | SSE stream (`event: status`), ends at a terminal state |
| `POST /v1/tasks/{id}/cancel` · `POST /v1/tasks/{id}/retry` · `GET /v1/tasks?state=&limit=` | cancel, re-queue dead-lettered, list own |
| `GET /healthz` · `GET /readyz` | liveness · readiness (DB, spool writable/disk, ffprobe; reports active workers & depth) |
| `GET /v1/stats` · `GET /metrics` | admin: queue/worker/breaker stats · Prometheus text |

```bash
curl -sS -X POST localhost:8080/v1/tasks -H "Authorization: Bearer $TOKEN" -H "Idempotency-Key: lecture-42" \
     -F file=@lecture.m4a -F title="Lecture 42" -F course_name=Genetics
# 202 {"data":{"task_id":"9f2c…","state":"QUEUED","queue_position":3,"attempt":0,"links":{…},"deduplicated":false},"request_id":"…"}
curl -sS localhost:8080/v1/tasks/9f2c… -H "Authorization: Bearer $TOKEN"        # poll every 3–5 s, or:
curl -N  localhost:8080/v1/tasks/9f2c…/events -H "Authorization: Bearer $TOKEN" # SSE
curl -sS localhost:8080/v1/tasks/9f2c…/result -H "Authorization: Bearer $TOKEN"
# {"data":{"task_id":"9f2c…","state":"COMPLETED","title":"…","transcript":"…","files":{"note.html":"/v1/tasks/9f2c…/files/note.html",…}}}
# failure: GET status → "state":"FAILED","error":{"stage":"AUDIO_INPUT","message":"…","dead_letter":false}
# overload: 503 {"error":{"code":"queue_full",…}} with Retry-After: 60      rate limit: 429 rate_limited
```
Error codes: `unauthorized 401`, `not_found 404`, `task_not_completed 409`, `result_expired 409`, `unsupported_media_type 415`, `invalid_audio 415/422`,
`file_too_large 413`, `audio_too_long 413`, `audio_too_short 422`, `empty_file 422`, `length_required 411`, `rate_limited 429`,
`too_many_active_tasks 429`, `queue_full 503`.

Microservice integration: call with a service token, pass your own `Idempotency-Key` per business object, use `X-Request-ID`, honour `Retry-After` on 429/503,
and poll or subscribe to SSE rather than holding connections. Webhooks are not implemented.

## 7. Scaling

Throughput = `min(VQ_GLOBAL_MAX_PROCESSING, running worker processes)` ÷ (task time), and task time is provider-bound (`docs/SCALING.md`). To scale: (1) get the real limits from AvalAI,
(2) raise `AVALAI_RPM_LIMIT/TPM_LIMIT/PROVIDER_MAX_CONCURRENCY` together, (3) raise `VQ_GLOBAL_MAX_PROCESSING`, (4) start more worker containers/hosts, (5) add API replicas (stateless).
Do not add workers beyond the cap expecting more throughput — they idle by design. Limits of this design: the SQLite queue is single-host; Postgres lifts that, but spool/results must then live on a shared
filesystem (NFS/EFS) — S3 spooling is **not** implemented.

## 8. Testing — exactly what was and was not executed

Environment of the build: Python 3.12, **1 CPU core, no network** (so no `pip install`), no Docker/Redis/Postgres, no AvalAI key.

**Executed and passing** (`python -m unittest discover -s tests -t .`, run twice: *66 tests, 61 passed, 5 skipped, ~34 s*):
* `tests/test_store.py` (25): state machine, atomic claim under 8 contending threads, global/per-user caps, fairness, queue-full/rate/user limits, idempotency & hash de-dup, back-off arithmetic, DLQ, lease expiry/reaper/fencing, cancel, breaker.
* `tests/test_intake_service.py` (22): filename/magic-byte/size/duration validation, truncated & corrupted audio (real ffprobe), constant-memory 60 MB streaming (peak < 8 MB), nothing left on disk after rejects, ownership, auth, log redaction, Prometheus output.
* `tests/test_integration_workers.py` (14, **real spawned worker processes**): single upload→result; 60 uploads from 12 threads × 6 users across two worker pools with cluster cap 3 (peak PROCESSING ≤ 3, per-user ≤ 2, every task completed once);
  queue saturation + recovery; concurrent identical uploads → 1 task; provider outage (breaker opens, nothing lost, attempts not consumed, resume); worker `os._exit` mid-task; **SIGKILL of a busy worker**; flaky→retry→success; permanent failure; DLQ + requeue; SIGTERM graceful finish; uploads accepted with zero workers then drained.

**Load runs executed** with `loadtest/harness.py` (fake provider: measures the queue layer, not STT; 1-core box; raw JSON in `docs/loadtest-results/`):

| Scenario | Result |
|---|---|
| steady: 100 uploads/20 users, 4 workers, cap 4, 0.5 s tasks | 100/100 completed, lost 0, peak processing 4, 7.36 tasks/s (ideal 8.0), worker RSS ≈ 94 MB total, spool empty at end |
| saturation: 200 uploads, queue limit 60, cap 2 | 70 accepted, 130 `queue_full`, **70/70 completed, lost 0**, peak queue 60 |
| provider outage 6 s: 30 uploads, 4 workers | during outage 25 QUEUED + 5 RETRYING, 0 failed, breaker open (6 trips, 7 retries total instead of a retry storm); after recovery 30/30 completed |

Caveat: accept latency in these runs (p50 ≈ 0.5 s at 16 concurrent uploaders) is dominated by `ffprobe` validation (~30 ms CPU each, capped by `VQ_PROBE_CONCURRENCY`) competing with workers on a single core; database operations measured < 1 ms. "Maximum sustainable concurrency" for real STT cannot be measured offline — it is set by your AvalAI limits.

**Implemented but NOT executed (could not be, in this environment):**
* **The FastAPI layer (`app/api.py`) and `tests/test_api.py`** — FastAPI/httpx/python-multipart were unavailable; the file only passed `py_compile`. Its logic lives in the tested `service.py`, but routes, exception mapping, SSE and the upload-size middleware have never been run. Run the API tests first: `pip install -r requirements-dev.txt -c constraints.txt && python -m unittest tests.test_api`.
* **`RealPipeline`** (the actual call into `voice_notes.process_audio`) — Django and the pipeline dependencies were not installed, and a real run spends money. Verify with `python -m voice_notes selftest`, then one short real recording through the API.
* **PostgreSQL backend** (`PostgresDatabase`, advisory-lock claim) — no Postgres available; the SQL is shared with the tested SQLite path but the Postgres code itself is unexecuted.
* **Docker/Compose files, Prometheus config, `requirements-app.txt` pins** (not validated; versions chosen from memory), **Locust scenarios**, and any multi-host behaviour.

## 9. Troubleshooting

| Symptom | Cause / fix |
|---|---|
| Tasks stay `QUEUED`, `workers_active: 0` in `/v1/stats` | no worker running, or `circuit_breaker.state != closed` (provider down/bad key — see `last_error`) |
| Breaker keeps re-opening | check `AVALAI_API_KEY`, provider status, `AVALAI_*` limits; tasks are safe and resume by themselves |
| `503 queue_full` | queue/spool/disk limits; raise capacity or workers; clients must honour `Retry-After` |
| `411 length_required` | client sent a chunked upload; send `Content-Length` |
| `PROCESSING_TIMEOUT` under load | lower parallelism or raise `LECTURE_PROCESSING_TIMEOUT_SECONDS` (see `docs/SCALING.md`) |
| Task `FAILED` with `WORKER_LOST` | worker died repeatedly; check OOM kills; `python -m app.admin dlq` then `requeue` |
| `database is locked` | SQLite on a network filesystem — use Postgres |
| Worker idle despite backlog | `VQ_GLOBAL_MAX_PROCESSING` or `VQ_PER_USER_MAX_RUNNING` reached (by design) |

Logs are JSON on stdout with `request_id`, `task_id`, `worker_id`; tokens/authorization values are redacted. Assumptions: single AvalAI account for all users; tokens map to users; results are stored on a local/shared volume; retention 72 h.

# FastAPI Health Check & Uptime Monitor

A lightweight, dual-mode HTTP/HTTPS health-check service and live uptime dashboard built with FastAPI, SQLAlchemy 2.0, `httpx`, and zero-build vanilla HTML/CSS/JS.

---

## Overview & Key Capabilities

- **Dual-Mode Execution**:
  - **Local / Single-Box Mode (`RUN_EMBEDDED_WORKER=true`)**: Runs an in-process `asyncio` worker inside FastAPI backed by SQLite (WAL mode + foreign keys enabled).
  - **Production Split Mode (`RUN_EMBEDDED_WORKER=false`)**: Serves the API & UI on **Google Cloud Run** backed by **Neon Serverless Postgres**, while an Always-Free **GCP `e2-micro` VM** polls and executes checks via `python -m app.worker`.
- **Zero-Build Live Dashboard**: Plain HTML, CSS, and vanilla ES6 JavaScript served at `/` and `/static/*` with auto-refresh every 5 seconds, summary metrics (Total, Operational, Down, Paused), `Ping Now` manual trigger, Pause/Resume toggle, and an expandable logs drawer (`GET /api/checks/{id}/results`).
- **30-Bar Visual Uptime History**: Displays the most recent 30 check outcomes left-to-right with HTTP status, latency, and error tooltips, plus overall `uptime_pct`.
- **SSRF & Redirect Protection**: `app/checker.py` validates `http`/`https` schemes and resolves hostnames via `socket.getaddrinfo` before every request and across up to **5 manual HTTP redirects** (`follow_redirects=False`). When `ALLOW_PRIVATE_URLS=false` (default), it blocks `localhost`, `metadata.google.internal`, loopback (`127.0.0.1`, `::1`), RFC1918 private ranges, link-local (`169.254.169.254` GCP metadata), multicast, reserved, unspecified, and IPv4-mapped IPv6 addresses.
- **4 KB Streaming Cap**: Streams target responses via `client.stream(...)` and stops reading after **4,096 bytes** (`_MAX_BODY_BYTES = 4096`) to bound memory and bandwidth per ping.
- **Atomic Check Claiming**: `GET /api/worker/due` claims active checks where `next_run_at <= now` using `SELECT ... FOR UPDATE SKIP LOCKED` on Postgres (and atomic session updates on SQLite) and advances `next_run_at` immediately to prevent duplicate pings across concurrent workers.
- **History Auto-Pruning**: Every result batch automatically prunes older rows per check beyond `MAX_HISTORY_PER_CHECK` (default `50`) so database storage stays bounded.

---

## High-Level Architecture & System Design

### Mode 1 vs. Mode 2 Topology

```mermaid
flowchart LR
    subgraph Mode1["Mode 1: Local or Single-Box"]
        B1["Browser Dashboard\n(auto-refresh 5s)"] -->|"GET & POST /api/checks"| API1["FastAPI + Uvicorn\n(RUN_EMBEDDED_WORKER=true)"]
        API1 -->|"asyncio worker loop\n(Semaphore 20)"| T1["Target Endpoints\n(SSRF-checked + 4 KB cap)"]
        API1 <-->|"SQLite WAL\n(./healthcheck.db)"| DB1[("Local SQLite DB")]
    end

    subgraph Mode2["Mode 2: Cloud Run + Neon + e2-micro"]
        B2["Browser Dashboard\n(auto-refresh 5s)"] -->|"HTTPS /api/checks"| CR["Cloud Run API & UI\n(RUN_EMBEDDED_WORKER=false)"]
        CR <-->|"psycopg3 SSL\n(pool_pre_ping, recycle=240s)"| NEON[("Neon Serverless Postgres\n(-pooler endpoint)")]
        VM["GCP e2-micro VM\n(python -m app.worker)"] -->|"HTTPS GET /api/worker/due\n+ POST /api/worker/results"| CR
        VM -->|"Concurrent httpx pings\n(SSRF-checked + 4 KB cap)"| T2["Target Endpoints"]
    end
```

### End-to-End Lifecycle in Production Split Mode

```mermaid
sequenceDiagram
    participant Browser as "Browser Dashboard"
    participant CR as "Cloud Run (FastAPI)"
    participant Neon as "Neon Serverless Postgres"
    participant VM as "GCP e2-micro Worker"
    participant Target as "Target URL"

    Browser->>CR: "POST /api/checks (create monitor)"
    CR->>CR: "validate_target_url() SSRF check"
    CR->>Neon: "INSERT checks (next_run_at=now)"
    CR-->>Browser: "201 CheckOut"

    loop Every WORKER_POLL_SECONDS
        VM->>CR: "GET /api/worker/due (X-Worker-Key)"
        CR->>Neon: "SELECT ... FOR UPDATE SKIP LOCKED + advance next_run_at"
        CR-->>VM: "200 DueCheckOut list"
        VM->>Target: "httpx stream GET/HEAD (redirect SSRF check, 4 KB cap)"
        Target-->>VM: "HTTP status + latency_ms"
        VM->>CR: "POST /api/worker/results (batch)"
        CR->>Neon: "UPDATE checks, INSERT check_results, prune > MAX_HISTORY_PER_CHECK"
        CR-->>VM: "200 processed count"
    end

    Browser->>CR: "GET /api/checks (5s poll)"
    CR->>Neon: "SELECT checks + uptime_pct + recent 30 results"
    CR-->>Browser: "200 CheckOut list"
```

### Why Each Component Sits Where It Does

- **Google Cloud Run (API & UI, `RUN_EMBEDDED_WORKER=false`)**: Provides managed HTTPS, zero server maintenance, and scale-to-zero when no dashboard user is connected. Disabling the embedded worker keeps Cloud Run purely request-driven instead of burning container CPU on background sleep loops.
- **Neon Serverless Postgres (`DATABASE_URL`)**: Holds durable state outside Cloud Run's ephemeral containers. `app/config.py` automatically normalizes `postgres://` and `postgresql://` URLs to `postgresql+psycopg://` while preserving query parameters (`sslmode=require&channel_binding=require`). `app/db.py` configures `pool_pre_ping=True`, `pool_recycle=240` (recycling connections every 4 minutes so Neon's fixed 5-minute / `300s` auto-suspend never leaves stale closed SSL sockets in the pool), and `connect_args={"prepare_threshold": None}` so `psycopg` v3 works cleanly with Neon's `-pooler` PgBouncer transaction-mode endpoint.
- **GCP Always-Free `e2-micro` VM (`python -m app.worker`)**: Gives 744 hours/month of continuous uptime in `us-central1` so sub-minute checks (`15s`/`30s`) and slow `10s` target timeouts run at zero Cloud Run vCPU cost. Because the worker communicates exclusively via outbound HTTPS to `/api/worker/*` using `X-Worker-Key`, the VM requires **zero open inbound ports** and **zero database credentials**.

---

## Project Structure

```text
health-check/
├── app/
│   ├── __init__.py
│   ├── checker.py          # SSRF validation, manual redirect loop, 4 KB streaming ping
│   ├── config.py           # Dynamic env Settings + postgres:// -> postgresql+psycopg://
│   ├── db.py               # SQLAlchemy 2.0 engine (SQLite WAL / Neon pool tuning) & init_db()
│   ├── main.py             # FastAPI app, lifespan embedded worker, REST & worker endpoints
│   ├── models.py           # Check and CheckResult ORM models (UTCDateTime)
│   ├── schemas.py          # Pydantic v2 request/response schemas
│   ├── worker.py           # Decoupled worker CLI (`python -m app.worker`)
│   └── static/
│       ├── index.html      # Zero-build status dashboard
│       ├── styles.css      # Responsive dark theme styles
│       └── app.js          # Vanilla ES6 polling, form validation, 30-bar strip, logs drawer
├── deploy/
│   ├── healthcheck-worker.service  # Systemd unit for GCP e2-micro worker
│   └── README.md                   # Concise deployment quickstart
├── tests/
│   └── test_healthcheck.py         # Isolated pytest suite (SQLite + ASGI/MockTransport)
├── Dockerfile                      # Python 3.12-slim Cloud Run image
├── requirements.txt
└── README.md
```

---

## Environment Variables

All settings are read dynamically by `app/config.py` (`get_settings()`):

| Variable | Default | Local Mode | Cloud Run (API/UI) | GCP `e2-micro` (Worker) | Purpose |
| --- | --- | --- | --- | --- | --- |
| `DATABASE_URL` | `sqlite:///./healthcheck.db` | `sqlite:///./healthcheck.db` | Neon `postgresql://...-pooler.../neondb?sslmode=require&channel_binding=require` | *(Unused on worker)* | Database connection string (`postgres://`/`postgresql://` normalized to `postgresql+psycopg://`) |
| `RUN_EMBEDDED_WORKER` | `true` | `true` | `false` | *(Unused on worker)* | Enables/disables the in-process FastAPI background worker loop |
| `WORKER_API_KEY` | `dev-worker-key` | *(Any dev string)* | Strong random secret | Matching strong random secret | Shared secret sent in `X-Worker-Key` for `/api/worker/*` |
| `WORKER_POLL_SECONDS` | `5.0` | `5` | *(Unused when embedded=false)* | `5`–`15` (fast) or `600` (Neon Free Tier) | Seconds between worker polling cycles |
| `MAX_HISTORY_PER_CHECK` | `50` | `50` | `50` | *(Unused on worker)* | Maximum `check_results` rows retained per check |
| `ALLOW_PRIVATE_URLS` | `false` | `false` (`true` for local targets) | `false` | `false` | Permits loopback/private/metadata targets when `true` |
| `API_BASE_URL` | `http://127.0.0.1:8000` | *(Unused locally)* | *(Unused on API)* | `https://YOUR-CLOUD-RUN-URL` | Base URL polled by `python -m app.worker` |
| `PORT` | `8080` *(Dockerfile)* | `8000` *(uvicorn default)* | Managed by Cloud Run (`8080`) | *(Unused on worker)* | HTTP listening port inside the container |

---

## REST API Endpoints

### Public & Dashboard Routes

| Method | Path | Description |
| --- | --- | --- |
| `GET` | `/` | Serves `app/static/index.html` dashboard |
| `GET` | `/healthz` | Liveness probe returning `{"status": "ok"}` |
| `GET` | `/api/checks` | List all checks (`id DESC`) with `uptime_pct` and up to 30 `recent_results` (newest first) |
| `POST` | `/api/checks` | Create a check (`201`, validates `interval_seconds` 15–86400, `timeout_seconds` 1–30, `expected_status` 100–599, SSRF check `400`) |
| `GET` | `/api/checks/{check_id}` | Fetch single `CheckOut` (`404` if missing) |
| `PATCH` | `/api/checks/{check_id}` | Update fields or pause/resume (`is_active`); re-validates URL and resets `next_run_at` on resume |
| `DELETE` | `/api/checks/{check_id}` | Delete check and cascade results (`204`) |
| `POST` | `/api/checks/{check_id}/run` | Immediately ping target (`Ping Now`), record `CheckResult`, prune history, and advance `next_run_at` |
| `GET` | `/api/checks/{check_id}/results?limit=50` | Fetch execution history (`1`–`500`, newest first) |

### Worker Routes (Require `X-Worker-Key` Header)

| Method | Path | Description |
| --- | --- | --- |
| `GET` | `/api/worker/due?limit=50` | Atomically claims active checks with `next_run_at <= now`, advances `next_run_at`, returns `DueCheckOut[]` |
| `POST` | `/api/worker/results` | Records worker batch `{"results": [...]}`, updates `checks` status fields, and prunes beyond `MAX_HISTORY_PER_CHECK` |

---

## Step-by-Step Deployment Guide (Neon DB + Cloud Run + GCP `e2-micro` VM)

### Local Development (1 Command)

```bash
python -m pip install -r requirements.txt
python -m uvicorn app.main:app --reload
```

Open http://127.0.0.1:8000.

To test locally directly against Neon Postgres:

```powershell
# PowerShell
$env:DATABASE_URL="postgresql://USER:PASSWORD@ep-demo-pooler.us-east-2.aws.neon.tech/neondb?sslmode=require&channel_binding=require"
python -m uvicorn app.main:app --reload
```

```bash
# Bash
DATABASE_URL="postgresql://USER:PASSWORD@ep-demo-pooler.us-east-2.aws.neon.tech/neondb?sslmode=require&channel_binding=require" \
  python -m uvicorn app.main:app --reload
```

---

### Step 1 — Create Neon Serverless Postgres DB

1. Create a free Neon project in a US region close to GCP `us-central1` (for example, **AWS `us-east-2` (Ohio)** or **AWS `us-east-1` (N. Virginia)**).
2. In the Neon dashboard, select the **Pooled** (`-pooler`) connection string, e.g.:
   ```text
   postgresql://USER:PASSWORD@ep-xxx-pooler.us-east-2.aws.neon.tech/neondb?sslmode=require&channel_binding=require
   ```
3. You do **not** need to run manual SQL migrations—`init_db()` calls `Base.metadata.create_all(bind=engine)` automatically on Cloud Run startup.

> **Neon Free-Tier Tuning (`100 CU-hours/month` & fixed 5-min / `300s` auto-suspend)**
> - In the Neon Console, cap your branch compute size at **`0.25 CU`** (lowest setting) so active time only consumes `0.25 CU` per hour.
> - Neon Free Tier uses a fixed **5-minute (`300s`)** inactivity auto-suspend. Polling faster than every 5 minutes keeps Neon awake 24/7 (`0.25 CU × 730 hrs ≈ 182.5 CU-hrs/month`, exceeding the 100 CU-hr/mo free limit).
> - Setting `WORKER_POLL_SECONDS=600` (10-minute cadence) lets Neon suspend after each 5-minute active window (`~50%` duty cycle → `~91 CU-hrs/month`), staying strictly under **100 CU-hrs/month** all month. If you need sub-minute polling (`WORKER_POLL_SECONDS=5` or `15`), use a paid Neon plan or a local/VM Postgres/SQLite database.

---

### Step 2 — Deploy FastAPI Web/API to Cloud Run (`us-central1`)

Use `gcloud`'s `^|^` custom delimiter inside quotes so `&channel_binding=require` in the Neon query string is never split or interpreted by the shell:

**Windows PowerShell:**

```powershell
$WORKER_KEY = "REPLACE_WITH_STRONG_RANDOM_SECRET"
$NEON_URL = "postgresql://USER:PASSWORD@ep-xxx-pooler.us-east-2.aws.neon.tech/neondb?sslmode=require&channel_binding=require"

gcloud run deploy health-check `
  --source . `
  --region us-central1 `
  --allow-unauthenticated `
  --set-env-vars "^|^RUN_EMBEDDED_WORKER=false|WORKER_API_KEY=$WORKER_KEY|DATABASE_URL=$NEON_URL"
```

**Bash / Cloud Shell:**

```bash
WORKER_KEY="REPLACE_WITH_STRONG_RANDOM_SECRET"
NEON_URL="postgresql://USER:PASSWORD@ep-xxx-pooler.us-east-2.aws.neon.tech/neondb?sslmode=require&channel_binding=require"

gcloud run deploy health-check \
  --source . \
  --region us-central1 \
  --allow-unauthenticated \
  --set-env-vars "^|^RUN_EMBEDDED_WORKER=false|WORKER_API_KEY=${WORKER_KEY}|DATABASE_URL=${NEON_URL}"
```

Save the deployed `https://YOUR-CLOUD-RUN-URL` service URL printed by `gcloud run deploy`.

---

### Step 3 — Provision & Configure the Always-Free GCP `e2-micro` VM (`us-central1`)

> **Always-Free Disk Requirement**: GCP's Always Free `e2-micro` tier requires **`--boot-disk-type=pd-standard`** (up to 30 GB). The `gcloud` default `pd-balanced` is billed.

1. Create the VM in `us-central1`:

   ```bash
   gcloud compute instances create healthcheck-worker \
     --zone=us-central1-a \
     --machine-type=e2-micro \
     --boot-disk-type=pd-standard \
     --boot-disk-size=30GB
   ```

2. SSH into the VM and install the worker environment:

   ```bash
   gcloud compute ssh healthcheck-worker --zone=us-central1-a
   ```

   On the VM:

   ```bash
   sudo apt-get update && sudo apt-get install -y python3-venv python3-pip git
   sudo mkdir -p /opt/health-check && sudo chown $USER:$USER /opt/health-check
   git clone <YOUR_REPO_URL> /opt/health-check
   cd /opt/health-check
   python3 -m venv .venv
   .venv/bin/pip install --no-cache-dir -r requirements.txt
   ```

3. Install and start the `systemd` service:

   ```bash
   sudo cp deploy/healthcheck-worker.service /etc/systemd/system/healthcheck-worker.service
   # Set API_BASE_URL, WORKER_API_KEY, WORKER_POLL_SECONDS (e.g. 600 for Neon Free Tier or 5-15 for low-latency), and User= (e.g. $USER)
   sudo nano /etc/systemd/system/healthcheck-worker.service

   sudo systemctl daemon-reload
   sudo systemctl enable --now healthcheck-worker
   sudo journalctl -u healthcheck-worker -f
   ```

---

## Running Tests

The test suite uses isolated per-test temporary SQLite databases, `RUN_EMBEDDED_WORKER=false`, and mocked/ASGI `httpx` transports (zero external network calls):

```bash
python -m pytest -v
```

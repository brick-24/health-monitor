# Health Check Deployment Quickstart

For full architecture diagrams, Neon Free-Tier tuning details, environment variables, and API docs, see the [root README](../README.md).

## Local Quickstart (1 Command)

Run locally with the embedded background ping worker enabled and SQLite storage (`./healthcheck.db`):

```bash
python -m pip install -r requirements.txt
python -m uvicorn app.main:app --reload
```

Open http://127.0.0.1:8000 in your browser.

---

## Option A: Single GCP Free-Tier `e2-micro` VM (`us-central1`)

Best for a zero-cost, single-box setup using local SQLite (WAL mode) and the embedded worker (`RUN_EMBEDDED_WORKER=true`).

1. Provision an Always-Free `e2-micro` VM in `us-central1` (must use `pd-standard` boot disk, up to 30 GB):
   ```bash
   gcloud compute instances create healthcheck-worker \
     --zone=us-central1-a \
     --machine-type=e2-micro \
     --boot-disk-type=pd-standard \
     --boot-disk-size=30GB
   ```
2. Install Python 3.12+ and dependencies:
   ```bash
   sudo apt-get update && sudo apt-get install -y python3-venv python3-pip git
   sudo mkdir -p /opt/health-check && sudo chown $USER:$USER /opt/health-check
   git clone <YOUR_REPO_URL> /opt/health-check
   cd /opt/health-check
   python3 -m venv .venv
   .venv/bin/pip install --no-cache-dir -r requirements.txt
   ```
3. Run the web + embedded worker process directly (or behind Caddy/Nginx with TLS):
   ```bash
   RUN_EMBEDDED_WORKER=true .venv/bin/uvicorn app.main:app --host 0.0.0.0 --port 8000
   ```

---

## Option B: Cloud Run (API/UI) + Neon DB + `e2-micro` Worker (`us-central1`)

Best when you want Cloud Run scale-to-zero / managed HTTPS for the dashboard and an always-on `e2-micro` VM polling checks 24/7.

> **Important Free-Tier Notes:**
> - Deploy Cloud Run and the `e2-micro` worker in **`us-central1`** and place your **Neon Serverless Postgres** DB in a nearby US region (e.g., AWS `us-east-2`), using Neon's **Pooled (`-pooler`)** connection string.
> - GCP `e2-micro` free tier includes **1 GB/month** of North America egress (excluding China/Australia); tiny worker JSON payloads stay well under 1 GB/month.
> - On Neon Free Tier (`100 CU-hr/mo`, fixed `300s` auto-suspend), cap compute at `0.25 CU` and set `WORKER_POLL_SECONDS=600` on the VM worker to stay under 100 CU-hrs/month (see [root README](../README.md#step-1--create-neon-serverless-postgres-db)).

### 1. Deploy API + UI to Cloud Run (`us-central1`)

Use `gcloud`'s `^|^` delimiter inside quotes so `&channel_binding=require` in the Neon URL is preserved:

**PowerShell:**
```powershell
gcloud run deploy health-check `
  --source . `
  --region us-central1 `
  --allow-unauthenticated `
  --set-env-vars "^|^RUN_EMBEDDED_WORKER=false|WORKER_API_KEY=REPLACE_WITH_STRONG_SECRET|DATABASE_URL=postgresql://USER:PASSWORD@ep-xxx-pooler.us-east-2.aws.neon.tech/neondb?sslmode=require&channel_binding=require"
```

**Bash / Cloud Shell:**
```bash
gcloud run deploy health-check \
  --source . \
  --region us-central1 \
  --allow-unauthenticated \
  --set-env-vars "^|^RUN_EMBEDDED_WORKER=false|WORKER_API_KEY=REPLACE_WITH_STRONG_SECRET|DATABASE_URL=postgresql://USER:PASSWORD@ep-xxx-pooler.us-east-2.aws.neon.tech/neondb?sslmode=require&channel_binding=require"
```

Note the resulting `https://YOUR-CLOUD-RUN-URL` service URL.

### 2. Provision `e2-micro` (`us-central1`) & Run `python -m app.worker` via `systemd`

```bash
gcloud compute instances create healthcheck-worker \
  --zone=us-central1-a \
  --machine-type=e2-micro \
  --boot-disk-type=pd-standard \
  --boot-disk-size=30GB
```

SSH into the VM and configure the service:

```bash
sudo apt-get update && sudo apt-get install -y python3-venv python3-pip git
sudo mkdir -p /opt/health-check && sudo chown $USER:$USER /opt/health-check
git clone <YOUR_REPO_URL> /opt/health-check
cd /opt/health-check
python3 -m venv .venv
.venv/bin/pip install --no-cache-dir -r requirements.txt

sudo cp deploy/healthcheck-worker.service /etc/systemd/system/healthcheck-worker.service
# Edit API_BASE_URL, WORKER_API_KEY, WORKER_POLL_SECONDS, and User= if not ubuntu:
sudo nano /etc/systemd/system/healthcheck-worker.service

sudo systemctl daemon-reload
sudo systemctl enable --now healthcheck-worker
sudo journalctl -u healthcheck-worker -f
```

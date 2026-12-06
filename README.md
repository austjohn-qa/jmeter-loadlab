# LoadLab

A small web app for running JMeter step-load tests on a VPS: configure steps (e.g. 1 → 200 → 500 → 1000 users), watch them live, stop them, browse the JMeter HTML reports and check (read-only) which records the system created.

## What's in it

| Part | What it does |
|---|---|
| `app/main.py` | FastAPI backend. Runs one JMeter non-GUI process per step, one run at a time. Builds a per-step HTML report and a combined report with one row per step. Live stats, stop, read-only record checks. |
| `app/static/` | Single-page frontend (plain HTML/JS, no build). |
| `Dockerfile` | Java 21 + JMeter 5.6.3 (checksum verified) + Python. Runs as a non-root user. |
| `docker-compose.yml` | The app (bound to 127.0.0.1:8080) and optional Caddy for HTTPS. |
| `data/` | Everything that persists, mounted into the container (see below). |

## Where things live

Everything persistent is in `./data` on the VPS (mounted as `/data` in the container):

```
data/
  plans/        .jmx plans + optional <plan>.properties defaults (paths, hosts)
  datafiles/    CSV test data (patients, facilities, practitioners)
  runs/<run-id>/
    run.json                 settings, status, per-step summary, record-check results
    console.log              JMeter console output for every step (what you see live)
    step_<users>.log         full JMeter log for that step (errors, stop commands)
    step_<users>.jtl         raw results, one line per request
    report_step_<users>/     JMeter HTML report for that step
    all_steps.jtl            all steps combined, labelled "<sampler> @ NNNN users"
    report_all_steps/        combined HTML report - the main report
    jmeter.log               log of the combined-report build
    headless_<plan>.jmx      the exact plan copy that ran (GUI listeners disabled)
```

App and proxy logs go to Docker (rotated: 5 × 20 MB per container):

```
docker compose logs -f loadlab     # backend: requests, errors
docker compose logs -f caddy       # HTTPS proxy
```

A big run (2000 users) produces ~100-200 MB of `.jtl`. Delete old runs from the UI, or archive `data/runs/<id>` elsewhere.

## Run locally (no Docker)

Needs Python 3.10+ and JMeter (already at `~/tools/apache-jmeter-5.6.3`).

```bash
cd ~/SHR-STRESS/loadlab
./run_local.sh            # first time: creates .env and stops - set APP_PASSWORD in it
nano .env                 # APP_PASSWORD=<12+ chars>; JMETER_HOME_LOCAL if JMeter is elsewhere
./run_local.sh            # creates .venv, installs deps, serves http://localhost:8080
```

Open http://localhost:8080 and log in with `APP_USER` / `APP_PASSWORD`. Stop with Ctrl+C. Data stays in `./data`. In `.properties` files and property overrides, `{DATA_DIR}` is replaced by the data folder (`./data` locally, `/data` in Docker), so the same paths work in both.

On WSL keep `JMETER_HEAP` modest (e.g. `-Xms512m -Xmx2g`) and runs small - large steps belong on the VPS.

## Deploy on a VPS

**Sizing:** JMeter needs about 1 vCPU and 1-1.5 GB heap per ~500 busy threads. For 2000 users use at least **8 vCPU / 16 GB RAM** with `JMETER_HEAP=-Xms1g -Xmx8g`. Pick a region close to the target (Frankfurt for eu-central-1). Ask DevOps to allowlist the VPS IP on Cloudflare, or Cloudflare may block or throttle the load.

```bash
# 1. Install Docker (Ubuntu)
curl -fsSL https://get.docker.com | sh

# 2. Copy this folder to the VPS, e.g.
rsync -av loadlab/ user@vps:/opt/loadlab/

# 3. Configure
cd /opt/loadlab
cp .env.example .env
chmod 600 .env
nano .env            # set APP_PASSWORD (long, random), DOMAIN, JMETER_HEAP, VERIFY_TOKEN (optional)

# 4. Start - with HTTPS (DNS for DOMAIN must point at the VPS, ports 80/443 open)
docker compose --profile https up -d --build
#    or without a domain: app only on 127.0.0.1:8080, reach it with an SSH tunnel
docker compose up -d --build
ssh -L 8080:127.0.0.1:8080 user@vps      # then open http://localhost:8080
```

Data files and plans: upload them in the UI (**Plans & data**), or copy them into `data/plans` and `data/datafiles`. Plans should read file paths from properties (`${__P(PATIENT_DATA_FILE,...)}`); put the container paths in `data/plans/<plan>.properties`, e.g. `PATIENT_DATA_FILE=/data/datafiles/patients_adults.csv`.

Update after code changes: `docker compose --profile https up -d --build`.

## Using it

1. **New run:** pick a plan, enter steps (`1,200,500,1000`), ramp/hold/cool-down per step and think time. Plan properties are listed with their defaults; fill in overrides only where needed.
2. The page estimates the number of requests. Above `CONFIRM_THRESHOLD_REQUESTS` you must type **SEND SMS** - every successful consent request can send a real OTP SMS.
3. **Runs:** live tiles (threads, req/s, errors, median/p95 for the last 30 s), console output, per-step table, links to each step's report and the combined report. **Stop run** stops JMeter gracefully (the step keeps its report).
4. **Check records (read-only):** counts records per step window on the target app (`VERIFY_DOCTYPES`) and lists Error Log entries by method. GET `/api/resource` only.

To view an old results folder (e.g. from `results/stepload_*`), copy it into `data/runs/`; it is imported automatically on the next page load.

## Security

- The UI starts JMeter with any plan you upload - **a plan can run arbitrary code** (Groovy). Treat UI access as admin access: long password, HTTPS or SSH tunnel only, never expose port 8080 publicly.
- Secrets live only in `.env` (chmod 600). `APP_PASSWORD` and `VERIFY_TOKEN` are removed from JMeter's environment.
- For `VERIFY_TOKEN` use a dedicated read-only API user on the target app, not Administrator.
- `data/datafiles` holds patient identifiers from UAT - keep the VPS disk and backups private.

## DNS note

The container runs JMeter with `-Dsun.net.inetaddr.ttl=300 -Dsun.net.inetaddr.negative.ttl=0`: DNS answers are cached for 5 minutes and failures are never cached. That avoids the `UnknownHostException` storm seen on WSL at 1000+ users, where one failed lookup was reused by every thread.

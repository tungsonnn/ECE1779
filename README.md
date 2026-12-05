# PromptVeil

A multi-tenant HTTPS proxy that removes personal data (PII) and secrets from prompts before they reach a hosted LLM, restores the real values in the reply, and keeps an audit log that never stores content. Deployed on DigitalOcean Kubernetes.

## Team Information

|Name|Student Number|Email|
|:--:|:---:|:--:|
|Daniel Nolfi|1006018131|daniel.nolfi@mail.utoronto.ca|
|Hira Irfan|1008603370|hira.irfan@mail.utoronto.ca|
|Muhammad Ammar Mustafa|1005499970|a.mustafa@mail.utoronto.ca|
|Tung Son Le|1011809893|sontung.le@mail.utoronto.ca|

## Video Demo

> **TODO:** link to the 2–5 minute video (YouTube, Dropbox or Google Drive, viewable without asking for access). It must show the app running on DOKS.

## Motivation
Large language models (LLMs) are now part of everyday work: staff paste customer emails into chatbots to draft replies,
send support tickets for summarization, and developers connect LLM APIs directly to internal tools. Each of these requests sends raw text to a third-party provider,
and that text often contains personal information (names, email addresses, phone numbers, credit card numbers) as well as secrets such as API keys pasted alongside code.
Once a prompt leaves the organization, the organization no longer controls where it is logged, how long it is kept, or who can see it.
This risk is real: in 2023, Samsung restricted employee use of generative AI after engineers pasted confidential source code into ChatGPT.

## Objectives

> **TODO, ~150 words:** what we set out to build and what success looks like: no detected PII leaves the cluster, replies stay useful, every LLM request leaves an audit row without content, and the system keeps working when a pod or the database restarts.

## Technical Stack

| Layer | Technology |
| :-- | :-- |
| Proxy | Python 3.12, FastAPI, httpx, psycopg |
| PII detection | Microsoft Presidio Analyzer (official image `2.2.362`, spaCy model), plus our API-key patterns |
| LLM | `openai-gpt-oss-120b` on DigitalOcean Serverless Inference (hosted), echo mode when unset |
| Database | PostgreSQL 16, StatefulSet with a PersistentVolumeClaim on a DigitalOcean Volume |
| UI | Streamlit (playground and admin pages) |
| Containers | Docker, Docker Compose (local), DigitalOcean Container Registry |
| Orchestration | Kubernetes: minikube locally, DigitalOcean Kubernetes (DOKS) in the cloud |
| Monitoring | DigitalOcean Monitoring (resource alerts, uptime check), `/health/deep`, SQL metrics views |
| CI/CD | GitHub Actions: tests on every pull request; build, push and roll out on every merge to `main` |

### Architecture

```text
 Client app (X-API-Key)            Browser
   │ https://api.promptveil.online     │ https://app.promptveil.online
   ▼                                   ▼
 DO Load Balancer (TLS)              DO Load Balancer (TLS)
   │                                   │
 ┌─┼─────────────────── DOKS cluster ──┼─────────────────────────────┐
 │ ▼                                   ▼                             │
 │ Proxy ×2 (Deployment) ◄─────────── Streamlit UI ×1 (Deployment)   │
 │   │  stateless ──────────────────► Presidio Analyzer (internal)   │
 │   ▼                                                               │
 │ PostgreSQL ×1 (StatefulSet) ──► PVC ──► DigitalOcean Volume       │
 └─┼─────────────────────────────────────────────────────────────────┘
   ▼  sanitized text only
 Hosted LLM (gpt-oss-120b)
```

Only the LLM is outside the cluster, and it only receives placeholders.

### One request, end to end

`POST /v1/chat` runs these steps in order (`app/pipeline.py`):

1. **Authenticate:** the `X-API-Key` header is SHA-256 hashed and looked up in `api_keys`. A missing or unknown key returns **401**.
2. **Rate limit:** count the tenant's audit rows in the last minute; over `RATE_LIMIT_PER_MINUTE` returns **429**.
3. **Scrub:** Presidio finds PII; the proxy swaps each value for a numbered placeholder (`Jane` → `<PERSON_1>`). The placeholder map stays in memory for this request only.
4. **Pending audit row:** insert a row with status `pending`. If this write fails, return **503** and send nothing.
5. **Call the LLM** with the sanitized text. A provider failure returns **502**.
6. **Restore** real values in the reply.
7. **Complete the audit row** with status, latency and per-type PII counts.

The proxy **fails closed**: if PII detection or the database is down, it returns 503 instead of forwarding text it could not scan or record.

> **TODO:** the key design choices and their tradeoffs: synchronous requests (a queue would store PII while waiting), anonymization in the proxy (Presidio's Anonymizer cannot make reversible numbered placeholders), one database instance (replication out of scope), two-phase audit (a crash still leaves a trace).

### State and Persistence

| Stored in PostgreSQL | In memory only, for one request |
| :-- | :-- |
| `tenants`: one row per team | the prompt |
| `api_keys`: SHA-256 hash only, never the raw key | the LLM reply |
| `audit_log`: request ID, tenant, status, PII counts per type, latency, error code | the placeholder map |

Schema: `docs/database/schema.sql`. Metrics views: `docs/database/metrics.sql`. Postgres stores its data on a PersistentVolumeClaim backed by a DigitalOcean Volume, so data survives pod restarts and rescheduling.

### Monitoring and Observability

- **DigitalOcean Monitoring:** alert policies on the cluster nodes (CPU ≥ 90%, memory ≥ 90%, disk ≥ 80%) and an uptime check on `/health/deep` every 60 seconds, all sending email.
- **Health endpoints:** `/health` is the liveness probe and only checks the process. `/health/deep` is the readiness probe and uptime target: it checks the database (`SELECT 1`) and the Presidio Analyzer, and returns **503 `degraded`** if either is down. They are separate so a database outage takes pods out of the load balancer instead of restarting them in a loop.
- **Metrics from the audit log:** four SQL views per tenant: `metrics_requests` (including `pending` rows that never finished), `metrics_error_rate`, `metrics_latency` (average and p95) and `metrics_pii_caught`.
- **Logs** go to stdout and carry request IDs and counts only, never prompts, replies or placeholder maps.

## Features

> **TODO** For each feature: what it does, and which course requirement or objective it meets.
> - Multi-tenant access with per-tenant API keys
> - PII detection and numbered placeholders; the custom API-key detector; restored replies
> - Measured accuracy on generated fake data (`scripts/measure_pii_accuracy.py`, with the numbers)
> - Streamlit playground and admin pages
> - **Advanced feature 1: Security.** Hashed API keys, key CLI (`app/services/keygen.py`), per-tenant rate limit, Kubernetes Secrets, HTTPS at the load balancer.
> - **Advanced feature 2: Integration with an external service.** Hosted LLM, system prompt, timeouts, 502 on provider failure, echo mode for tests.

### Audit Log and Metrics

Every request that reaches the LLM step leaves exactly one row in `audit_log`, written in two phases. A `pending` row is inserted after scrubbing and before the LLM call; if that insert fails, the proxy refuses the request with 503, so no text leaves the cluster without a record. After the call, the same row (matched by `request_id`) is completed with the status, latency, per-type PII counts and an error code (`llm_error` for a provider failure, `internal_error` otherwise). A crash between the two writes leaves the row `pending`, which the metrics report separately instead of hiding.

The table has no column for the prompt, the reply or the placeholder map, so the audit trail cannot become the store of sensitive data the project exists to avoid. An integration test checks the real table's columns to keep this true.

Four SQL views (`docs/database/metrics.sql`) turn the log into per-tenant numbers: requests and pending requests, error rate over finished requests, average and p95 latency, and PII caught by entity type. The same table also backs the per-tenant rate limit, so limits hold across both proxy replicas. This meets the monitoring requirement together with the DigitalOcean alerts and the uptime check on `/health/deep` described above.

### Advanced Feature 3: CI/CD

`.github/workflows/ci.yml` runs four required checks on every pull request:

| Job | What it checks |
| :-- | :-- |
| `lint` | `ruff`, limited to real bugs (undefined names, unused imports, syntax errors) |
| `unit-tests` | the pipeline, PII and LLM client with every dependency faked: fail-closed paths (503), provider failure (502), wrong key (401), audit rows never containing the prompt |
| `db-integration-tests` | a real PostgreSQL service container: the schema and views apply, the two-phase audit writes, the metrics numbers, API-key hashing, the rate limit and the health check |
| `k8s-manifests` | every file in `k8s/base/` against the Kubernetes schemas (kubeconform) |

A merge to `main` runs the same checks, then deploys. Images for the proxy and the UI are built and pushed to DigitalOcean Container Registry, tagged with the commit ID, so every running pod maps to an exact commit. The job applies the manifests with that tag, waits for both rollouts, and finally calls `/health/deep` on the load balancer; the deploy only turns green if the new pods answer with all dependencies `ok`. The smoke check bypasses Cloudflare, whose bot protection blocks GitHub's data-center IPs. A bad release is reverted with `kubectl rollout undo deployment/proxy`.

## User Guide

> **TODO:** get an API key, open the UI and paste the key in the sidebar, send a prompt with PII and read the before/after view, see a 401 with a wrong key, open the admin page. Show the same request with `curl`. Store screenshots under `docs/images/` and link them with relative paths so they show on GitHub.

## Development Guide

Requires Docker with Docker Compose, Python 3.12, and for Kubernetes: `kubectl`, `minikube` and `doctl`.

### Environment Configuration

```bash
cp .env.example .env
```

| Variable | Purpose |
| :-- | :-- |
| `POSTGRES_PASSWORD` | Password for the local Postgres container |
| `LLM_URL` | Chat completions endpoint; leave empty for echo mode (no LLM calls) |
| `LLM_API_KEY` | DigitalOcean model access key |
| `LLM_MODEL` | Model name (default `openai-gpt-oss-120b`) |

Other settings have working defaults in `docker-compose.yml` and `app/config.py`: `DATABASE_URL`, `PRESIDIO_URL`, `RATE_LIMIT_PER_MINUTE` (60), `LLM_TIMEOUT_SECONDS` (30), `LOG_LEVEL`.

> **TODO:** state "Credentials sent to TA" here once the two emails are sent.

### Database and Storage

Docker Compose creates the database on first start: Postgres runs `schema.sql`, `metrics.sql` and `seed-dev.sql` (tenants 1 and 2) from `docs/database/`. Data lives in the `pgdata` named volume, so it survives `docker compose down` and `up`.

The init scripts only run on an empty volume. After a schema change, reset with `docker compose down -v` (this deletes the data).

Inspect the data:

```bash
docker compose exec postgres psql -U proxy -d proxy -c "SELECT * FROM metrics_requests;"
```

### Local Development and Testing

```bash
docker compose up --build
docker compose exec app python -m app.services.keygen create --tenant 1   # prints a key once
```

| Service | Address |
| :-- | :-- |
| Proxy API | http://localhost:8000 |
| Streamlit UI | http://localhost:8501 |
| Presidio Analyzer | http://localhost:5002 |
| PostgreSQL | localhost:5433 |

Presidio needs about 2 GB of RAM. Check that everything is up:

```bash
curl http://localhost:8000/health/deep
curl -X POST http://localhost:8000/v1/chat \
  -H "X-API-Key: <your key>" -H "Content-Type: application/json" \
  -d '{"prompt":"Email Jane at jane@example.com"}'
```

Unit tests (no database, Presidio or LLM needed):

```bash
pip install -r requirements-dev.txt
pytest
```

PII accuracy on fake data (needs the stack running): see the command at the top of `scripts/measure_pii_accuracy.py`.

### Kubernetes (minikube or DOKS)

Point `kubectl` at a cluster: `minikube start`, or `doctl kubernetes cluster kubeconfig save promptveil` for DOKS.

**1. Create what is not in the YAML files** (secrets stay out of git):

```bash
PGPASS=$(openssl rand -hex 16)
kubectl create secret generic postgres-secret \
  --from-literal=POSTGRES_PASSWORD="$PGPASS" \
  --from-literal=DATABASE_URL="postgresql://proxy:$PGPASS@postgres:5432/proxy"
unset PGPASS

kubectl create secret generic llm-secret --from-literal=LLM_API_KEY="<DO model access key>"

kubectl create secret generic admin-secret --from-literal=ADMIN_KEY="$(openssl rand -hex 32)"

kubectl create configmap postgres-init \
  --from-file=01-schema.sql=docs/database/schema.sql \
  --from-file=02-metrics.sql=docs/database/metrics.sql \
  --from-file=03-seed-dev.sql=docs/database/seed-dev.sql
```

**2. Deploy:**

```bash
kubectl apply -f k8s/base/
```

The proxy image tag is `:latest`, which CD keeps pointing at the newest build of `main`, so a manual apply never rolls back to an old version.

**3. Issue API keys.** `api_keys` starts empty, so every request returns 401 until a key exists. Each key is printed once and only its hash is stored:

```bash
kubectl exec deploy/proxy -- python -m app.services.keygen create --tenant 1
kubectl exec deploy/proxy -- python -m app.services.keygen create --tenant 2

curl -X POST https://api.promptveil.online/v1/chat \
  -H "X-API-Key: <your key>" -H "Content-Type: application/json" \
  -d '{"prompt":"Email Jane at jane@example.com"}'
```

A valid key returns 200 with the reply; a missing or wrong key returns 401. The load balancers only listen on HTTPS (443) with a certificate for `*.promptveil.online`. To test one before DNS points at it, use `curl -k https://<EXTERNAL-IP>/health/deep` (`kubectl get svc` shows the IPs).

**4. The UI.** `k8s/base/ui.yaml` (applied in step 2) runs Streamlit with its own HTTPS load balancer at `https://app.promptveil.online`. It calls the proxy inside the cluster (`http://proxy:443`), so UI traffic does not leave and re-enter through Cloudflare. It runs one replica, because Streamlit keeps each browser session in memory on one pod.

Troubleshooting:
- Without `postgres-init`, `postgres-0` stays in `ContainerCreating`.
- The init SQL runs only on an empty volume. After a schema change: `kubectl delete pvc data-postgres-0` (this deletes the data).
- On minikube the HTTPS annotations are ignored; reach the services with `minikube service proxy --url` and `minikube service ui --url`.
- A load balancer's type cannot be changed after creation. If one comes up as `REGIONAL_NETWORK` (Cloudflare shows 525), `kubectl delete svc <name>` and apply again. This gives a new IP, so update the Cloudflare A record.

### Continuous Deployment

Every merge to `main` runs `.github/workflows/ci.yml`: tests, then build and push `registry.digitalocean.com/promptveil-registry/app:<commit ID>` (and `:latest`), then apply the app manifests and roll the `proxy` deployment to that commit's image. The UI follows the same path as `app:ui-<commit ID>` (and `:ui-latest`; the free registry tier allows one repository) and is rolled out to the `ui` deployment. It needs the repository secret `DIGITALOCEAN_ACCESS_TOKEN` (DigitalOcean API token, read and write).

```bash
kubectl rollout history deployment/proxy   # what is running
kubectl rollout undo deployment/proxy      # back to the previous commit
```

## Deployment Information
- **Proxy API:** `https://api.promptveil.online` (`/health/deep` to check)
- **Streamlit UI:** `https://app.promptveil.online`

## AI Assistance & Verification (Summary)

> **TODO, ~300 words:** where AI meaningfully helped, one representative mistake or limitation (details in `ai-session.md`), and how we verified correctness (pytest suite in CI, curl checks against the deployed URL, failure drills such as stopping Postgres or Presidio and checking the 503, the PII accuracy script). Do not paste prompts here.

## Individual Contributions

> **TODO (each person writes their own), ~100 words each:** main areas and pull requests. This must match the Git history.

- **Tung Son Le (Monitoring + Ops):** designed database schema and four metrics views (#4) and implemented two-phase audit writes (#8, #23) and the `/health` and `/health/deep` split (#9). Built CI from the first workflow (#3) to continuous deployment on DOKS with commit-tagged images and the wiring of secrets into the proxy (#14), then added the PostgreSQL integration tests, manifest validation, linting and the post-deploy smoke check (#19, #21). Added the API-key command line for Kubernetes (#15) and fixed the TLS load balancer type (#16). Set up DigitalOcean alerts and the uptime check, wrote the project plan, and coordinated merges and the report structure (#2, #18).

## Lessons Learned and Concluding Remarks

> **TODO** what worked (freezing interfaces and stubs first, small PRs, CD), what we would change, and final reflections.

### Current limitations

- **Single-turn only.** Placeholder map lives for one request, so a follow-up message cannot refer back to `<PERSON_1>`. Supporting conversations would mean storing the map, encrypted and with an expiry.
- **One database instance on one node.** Data survives pod restarts and rescheduling on the DigitalOcean Volume, but there is no replica or automated backup, and a node failure means downtime until DigitalOcean replaces the node.
- **Detection is only as good as Presidio and our patterns.** PII the analyzer misses is forwarded to the LLM.
- **No audit retention policy.** Audit rows are kept indefinitely; a scheduled cleanup job would be the next step.


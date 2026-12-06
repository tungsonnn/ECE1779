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

[Demo Link](https://drive.google.com/file/d/1UUO9eERobLy7WAGAV8yhWEf9xbytbSSd/view?usp=sharing)

## Motivation
Large language models (LLMs) are now part of everyday work: staff paste customer emails into chatbots to draft replies,
send support tickets for summarization, and developers connect LLM APIs directly to internal tools. Each of these requests sends raw text to a third-party provider,
and that text often contains personal information (names, email addresses, phone numbers, credit card numbers) as well as secrets such as API keys pasted alongside code.
Once a prompt leaves the organization, the organization no longer controls where it is logged, how long it is kept, or who can see it.
This risk is real: in 2023, Samsung restricted employee use of generative AI after engineers pasted confidential source code into ChatGPT.

## Objectives

We wanted a team to be able to use a hosted AI model without giving it anyone's personal data. We set four goals that we could actually check:

1. **Personal data stays inside.** Names, emails, phone numbers, card numbers, IP addresses, locations and API keys are swapped for placeholders before the model is called.
2. **The answer is still useful.** The real values are put back, so the user reads a normal reply.
3. **Every request leaves a record, with no content in it.** One row per request, with counts and timings only.
4. **It fails safely and recovers.** If we cannot check the text or cannot record the request, we refuse it. The data survives a restart.

We met all four. On our test prompts, 99.4% of personal data was hidden (see Features).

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

**Why we built it this way**

- **Requests are handled right away, with no queue.** A queue would have to hold the original prompts while they wait, and that is the very data we do not want to store. The downside is that a slow model keeps a worker busy, so every outside call has a time limit.
- **Presidio finds the data, and our own code replaces it.** Presidio's own replacing tool gives every name the same label and does not remember which value was where. We need numbered placeholders and a way to put the values back.
- **One database.** Running several copies was out of scope. The data sits on a persistent volume, and the proxy refuses requests while the database is down.
- **The audit row is written in two steps.** Writing it before the model is called means that even a crash leaves a `pending` row behind. It costs one extra write per request.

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

### Streamlit UI and DNS
The application featured a Streamlit UI that allowed users to send in prompts to be sanitized via the implemented five-stage pipeline and have the LLM response returned. It also featured an Admin & Audit tab to display relevant session metadata and a Health & Security tab to display frontend and Cloudflare security posture information. 
The entire application was hosted on Cloudflare for DNS record management and advanced security features. Two A records were added, app.promptveil.online for the Streamlit application and api.promptveil.online for the health checks and admin key management routes.

### Advanced Feature 1: Security
The application included a number of security enhancements to protect secrets, end users, and our live web application hosted on the *.promptveil.online domain. Tenant API keys were managed by admin endpoints that allowed for the creation, revocation, and rotation of keys using the following endpoints: 

| Method | Path | Status | Description |
| --- | --- | --- | --- |
| `POST` | `/admin/tenants/{tenant_id}/keys` | `201 Created` | Issue a new API key (plaintext returned once, `Cache-Control: no-store`) |
| `GET` | `/admin/tenants/{tenant_id}/keys` | `200 OK` | List active key metadata (`id`, `tenant_id`, `created_at` — never hashes or plaintext) |
| `DELETE` | `/admin/tenants/{tenant_id}/keys/{key_id}` | `204 No Content` | Revoke a tenant-scoped API key |
| `POST` | `/admin/tenants/{tenant_id}/keys/{key_id}/rotate` | `200 OK` | Atomically revoke and replace a key (plaintext returned once, `Cache-Control: no-store`) |

Furthermore, upon creation, API keys were stored as hashed values in our `api_keys` table and never as plaintext to keep user secrets safe. 
Per-tenant rate limiting was implemented to prevent an excessive number of requests by querying a tenant's requests in the `audit_log` table and returning **429** if they exceeded 60 requests in one minute. 
Our external `LLM_API_KEY` secret for `openai-gpt-oss-120b` and our `ADMIN_KEY` were stored securely using Kubernetes secrets (secretKeyRef) in `app-deployment.yaml` and set in the cluster. 
An HTTPS scheme was implemented to enforce HTTPS traffic between the browser, our domain hosted on Cloudflare, and the DO Load Balancer. Cloudflare origin certificates were generated for our domain, and they were attached to the Load Balancer as an annotation in `app-service.yaml`, along with port 443 to ensure only HTTPS traffic was served to our load balancer. Additionally, advanced features were configured on Cloudflare to enforce TLS 1.3, issue challenges to bots, and to block traffic outside of the United States and Canada.
The main application code security features are in `app/services/auth.py` and `app/services/keygen.py`.
This meets the requirement for security enhancements.

### PII Detection and Placeholders

This is the main feature. It meets goals 1 and 2. The code is in `app/services/pii.py`.

- **Finding the data.** For each prompt, the proxy asks the Presidio Analyzer container where the personal data is. We ask for seven types and tell it to ignore anything it is less than 35% sure about. Presidio answers with the type, the position and a confidence score for each item. It does not change the text. We keep the bar low on purpose: hiding a harmless word costs little, but leaking a phone number costs a lot.
- **API keys.** Presidio does not look for API keys, so we added our own detector. It has three patterns (OpenAI-style `sk-` keys, GitHub tokens and AWS access key IDs), and we send them along with every request. This way we did not have to build our own version of Presidio.
- **Replacing.** Each value gets a numbered placeholder, such as `<PERSON_1>`, `<PERSON_2>` or `<EMAIL_ADDRESS_1>`. The same value always gets the same placeholder, so the model knows it is the same person. If two findings overlap, we keep the one Presidio is more sure about.
- **Putting values back.** We only swap back placeholders that we created for this request. If the model invents one, we leave it as it is and log it. We never guess, because a wrong guess could show one person's details in place of another's.
- **Failing safely.** If Presidio is down, takes longer than 5 seconds, or sends back something we cannot use, the proxy returns 503 and nothing is sent to the model.

### How Well It Works

We wrote a script, `scripts/measure_pii_accuracy.py`, to measure this. It builds 340 test prompts from made-up values, so we know exactly where every piece of personal data is. Then it runs them through the same code and the same Presidio container that the proxy uses.

| Type | In the prompts | Hidden | Missed |
| :-- | --: | --: | --: |
| Email, phone, card, IP address, location, API key | 410 | 410 | 0 |
| Person name | 260 | 256 | 4 |
| **Total** | **670** | **666 (99.4%)** | **4** |

The four misses were all names. Two were typed in lowercase, and two had almost no sentence around them (one after "Regards," and one in a subject line). The script also counts false alarms, where an ordinary word was hidden by mistake. There were 27 at first, because words like "City" and "Email" were being treated as a place and a name. We gave Presidio a short list of such words to ignore, and the count went to 0.

Two honest notes. Our test prompts are tidier than real text, so the real number is probably lower. And we found the words to ignore by testing with similar prompts, so the 0 is not an independent result.

### Advanced Feature 2: Integration with an External Service

**Why it is here.** The AI model belongs to someone else, and we cannot control what happens to text once it gets there. The whole proxy exists to make that model safe to use. We use `openai-gpt-oss-120b`, hosted on DigitalOcean Serverless Inference.

**How it works.** The code is in `app/services/llm_client.py`. It sends the model two messages. The first is an instruction we wrote: treat the placeholders as real values, and copy them exactly. The second is the cleaned prompt. The API key is kept in a Kubernetes Secret (`llm-secret`), never in the code. The model's address and name are settings, so switching to another provider would not need a code change.

**How it fits in, and what happens when it fails.** Calling the model is step 5 of the pipeline, after the `pending` audit row is written. If the model takes longer than 30 seconds, returns an error or sends an empty answer, the proxy returns **502** and the audit row is closed with `llm_error`. We use 502 here and 503 for our own failures, so a client can tell "the model failed" from "we refused".

**How we tested it.** When no model address is set, the proxy runs in echo mode and simply returns the cleaned prompt. This makes tests and local runs free. We also made real calls, which took about 3 to 6 seconds each. They showed us something echo mode never could: the model sometimes wrote placeholders with backslashes (`\<PERSON_1\>`), mostly inside tables, so the real values were not put back. We fixed this in two ways. Restore now accepts that form, and the instruction asks the model not to do it.

### Audit Log and Metrics

Every request that reaches the LLM step leaves exactly one row in `audit_log`, written in two phases. A `pending` row is inserted after scrubbing and before the LLM call; if that insert fails, the proxy refuses the request with 503, so no text leaves the cluster without a record. After the call, the same row (matched by `request_id`) is completed with the status, latency, per-type PII counts and an error code (`llm_error` for a provider failure, `internal_error` otherwise). A crash between the two writes leaves the row `pending`, which the metrics report separately instead of hiding.

The table has no column for the prompt, the reply or the placeholder map, so the audit trail cannot become the store of sensitive data the project exists to avoid. An integration test checks the real table's columns to keep this true.

Four SQL views (`docs/database/metrics.sql`) turn the log into per-tenant numbers: requests and pending requests, error rate over finished requests, average and p95 latency, and PII caught by entity type. The same table also backs the per-tenant rate limit, so limits hold across both proxy replicas. This meets the monitoring requirement together with the DigitalOcean alerts and the uptime check on `/health/deep` described above.

### Deployment and Orchestration

This meets the containerization, orchestration, deployment and persistent storage requirements. Compose runs our images locally; DOKS runs them in the cloud. The stateless proxy runs 2 replicas behind an HTTPS load balancer, Postgres is a StatefulSet that reattaches its volume, and Presidio is reachable only inside the cluster. Liveness (`/health`) restarts hung pods; readiness (`/health/deep`) removes a pod from the load balancer while a dependency is down.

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

You need one thing: a **tenant API key**. The TA's key was sent by email (see Environment Configuration). Nothing has to be installed.

### Using the web app

1. Open **https://app.promptveil.online**.
2. In the left sidebar, paste the key into **Tenant API Key (X-API-Key)**.
3. On the **Playground** tab, click a sample under **Synthetic Test Samples** (for example **Customer Support Email**), or type your own prompt. The samples use fake data.
4. Click **Send Through Proxy**. After a few seconds you will see:
   - **Status: 200 OK**
   - **PII Entities Scrubbed**: how many items were hidden before the model was called
   - **End-to-End Latency** and a **Request ID** (the same ID is in the audit log)
   - **Original Prompt** next to **Restored LLM Reply**. The reply contains the real names and emails again, although the model only ever saw placeholders such as `<PERSON_1>`.
5. Open the **Admin & Audit** tab and click **Sync Backend Admin API** to see your tenant's usage from the database: requests, error rate, latency and PII caught by type. No prompt text is stored or shown.
6. Open the **Health & Security** tab and click **Refresh Health Probe** to check the proxy.

### What the errors mean

| You see | Why | What to do |
| :-- | :-- | :-- |
| **401 Unauthorized** | Key missing or wrong | Check the key in the sidebar |
| **429 Rate Limit Exceeded** | More than 60 requests in a minute | Wait a minute |
| **503 Fail-Closed Protection** | We could not check or record the prompt, so nothing was sent | Try again shortly |
| **502 Upstream LLM Provider Unavailable** | The model did not answer | Try again shortly |

To see a 401 yourself, change one character of the key and send again.

### Using the API directly

```bash
curl -X POST https://api.promptveil.online/v1/chat \
  -H "X-API-Key: YOUR_KEY" \
  -H "Content-Type: application/json" \
  -d '{"prompt": "Write a short reply to Jane Doe at jane.doe@example.com."}'
```

The answer is JSON with four fields: `request_id`, `reply`, `pii_entities_found` and `latency_ms`. Interactive API docs are at `https://api.promptveil.online/docs`.

For admin key management, use the following curl commands:

1. Create a key (201 Created): Returns the plaintext `api_key` once along with its `id`:

```bash
curl -X POST https://api.promptveil.online/admin/tenants/<TENANT_ID>/keys \
  -H "X-Admin-Key: <ADMIN_KEY>"
```

2. List active keys (200 OK) (handy to look up `<KEY_ID>`):

```bash
curl https://api.promptveil.online/admin/tenants/<TENANT_ID>/keys \
  -H "X-Admin-Key: <ADMIN_KEY>"
```

3. Rotate a key (200 OK): Atomically revokes `<KEY_ID>` and returns a new plaintext `api_key` once:

```bash
curl -X POST https://api.promptveil.online/admin/tenants/<TENANT_ID>/keys/<KEY_ID>/rotate \
  -H "X-Admin-Key: <ADMIN_KEY>"
```

4. Delete / revoke a key (204 No Content): (The `-i` flag on `DELETE` prints the response headers so you can see `204 No Content`, since the body is empty.)

```bash
curl -i -X DELETE https://api.promptveil.online/admin/tenants/<TENANT_ID>/keys/<KEY_ID> \
  -H "X-Admin-Key: <ADMIN_KEY>"
```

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

Credentials sent to TA.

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

We used AI to help configure HTTPS enforcement between Cloudflare and the DigitalOcean load balancer in `app-service.yaml`, including the certificate, protocol, and TLS-port annotations. However, the AI never mentioned that we needed to set `service.beta.kubernetes.io/do-loadbalancer-type: "REGIONAL"`. Our load balancer was created as REGIONAL_NETWORK, a layer-4 type that cannot terminate TLS and silently ignores the certificate annotations (newer DOKS versions default to this type). Cloudflare therefore returned a **525** for `api.promptveil.online`, and the domain could not receive requests. We caught this by testing the domain manually, not from the AI's output. Fixing it required deleting the Service, recreating it with the REGIONAL annotation, and updating the Cloudflare A record to the new IP. We verified the fix by confirming the TLS handshake completed and testing `/health`, `/health/deep`, and `/v1/chat` (including rate limiting) with curl over HTTPS. See ai-session.md for the full exchange.

## Individual Contributions

> **TODO (each person writes their own), ~100 words each:** main areas and pull requests. This must match the Git history.

- **Hira Irfan (LLM + PII):** wrote the Key Features section of the proposal. Built the PII feature (#10): the code that talks to Presidio, the API-key detector, the numbered placeholders, putting values back, the fail-safe behaviour, 30 unit test cases, and the accuracy script with its results. Tested the whole flow with the real model, found that it sometimes changed the placeholders, and fixed it. Found and fixed the false alarms on words like "City" and "Email". Added the instruction for the model and 18 unit test cases to the LLM client (#12), on top of Ammar's client. Presented the pipeline, state and external LLM slides, and wrote the matching sections of this report.
- **Tung Son Le (Monitoring + Ops):** designed database schema and four metrics views (#4) and implemented two-phase audit writes (#8, #23) and the `/health` and `/health/deep` split (#9). Built CI from the first workflow (#3) to continuous deployment on DOKS with commit-tagged images and the wiring of secrets into the proxy (#14), then added the PostgreSQL integration tests, manifest validation, linting and the post-deploy smoke check (#19, #21). Added the API-key command line for Kubernetes (#15) and fixed the TLS load balancer type (#16). Set up DigitalOcean alerts and the uptime check, wrote the project plan, and coordinated merges and the report structure (#2, #18).
- **Daniel Nolfi (Cloudflare DNS + Cloud, Application, and Network Security + Streamlit UI):** wrote the Objectives and Initial Team Reasoning sections of the proposal. Designed and implemented the application, cloud, and network security features. Implemented tenant authorization via API keys, application-level rate limiting, configured HTTPS scheme from our domain to the DO Load Balancer, configured LLM_API key secret in DOKS and created Streamlit UI (#11). Configured Cloudflare DNS for hosting domain and implemented Cloudflare security features (#11). Also developed key creation, deletion, and rotation admin endpoints (POST + GET /admin/tenants/{tenant_id}/keys, DELETE /admin/tenants/{tenant_id}/keys/{key_id}, POST /admin/tenants/{tenant_id}/keys/{key_id}/rotate) and configured admin API key secret in DOKS (#20).
- **Muhammad Ammar Mustafa (App + Deployment):** wrote the proposal's Motivation (#1). Built the app skeleton the team's work plugged into (#5): FastAPI routes, the ordered pipeline with its 503/502 failure rules, stub services, and the Docker and Compose setup. Wrote the first model client (#6). Deployed to Kubernetes: the proxy with two replicas, health probes and a load balancer (#7), Postgres as a StatefulSet on a DigitalOcean Volume, Presidio and the ConfigMap (#13), and Daniel's UI on its own load balancer, added to continuous deployment (#17). Cleared the container registry that was blocking deploys, presented the orchestration slide and recorded the demo video with the team's input.

## Lessons Learned and Concluding Remarks

**Test with the real thing early** Our PII code passed all its tests and still had two bugs. Both only showed up with real components: the real model changed the placeholders, and the real Presidio hid ordinary words. Tests with fakes tell you the code does what you meant. Only the real services tell you when what you meant was wrong. We also learned to measure instead of assume. The accuracy script turned "it seems to work" into a number, a list of what was missed, and a way to check a fix. One thing we would change: two of us started on the LLM client before we noticed. Agreeing on an owner for each file on the first day would have saved that.

**HTTPS enforcement with outbound LLM calls + User Accounts** Currently, outbound traffic to our external LLM uses HTTPS with TLS verification based on the DOKS configuration. However, there is no check for HTTPS in the code that verifies this, so to defend against a misconfiguration it would be good practice to have it implemented. Furthermore, instead of having keys issued using a script or calls to admin endpoints, we could have a way for users to sign up for an account which would then issue a key upon creation or through OAuth.

**Freeze interfaces early, and check the cloud's limits too** Building the pipeline as stubs first let four people work in parallel. A frequent bug was the container registry filling up, causing stopped deployments.

### Current limitations

- **Single-turn only.** Placeholder map lives for one request, so a follow-up message cannot refer back to `<PERSON_1>`. Supporting conversations would mean storing the map, encrypted and with an expiry.
- **One database instance on one node.** Data survives pod restarts and rescheduling on the DigitalOcean Volume, but there is no replica or automated backup, and a node failure means downtime until DigitalOcean replaces the node.
- **Detection is only as good as Presidio and our patterns.** Anything Presidio misses is sent to the model. We know of these gaps: names typed in lowercase or with little context, API keys in formats other than our three, text that is not in English, and indirect clues such as a job title. If the model rewrites a placeholder into a different form, the value is not put back.
- **No audit retention policy.** Audit rows are kept indefinitely; a scheduled cleanup job would be the next step.
- **A single Presidio Analyzer.** The proposal planned two; a second needs another node for little gain at our traffic. While it restarts, the proxy returns 503.


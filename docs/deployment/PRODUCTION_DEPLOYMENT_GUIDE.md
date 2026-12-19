# IncidentIQ Production Deployment Guide

Audience: the operator deploying IncidentIQ to a single Docker host (VPS or VM) and exposing it over HTTPS.
Nothing in this repository is publicly deployed by the repository itself; follow the manual actions in
`docs/deployment/DEPLOYMENT_READINESS_REPORT.md` before going live.

---

## 1. Architecture

```
Internet (443) ──► TLS reverse proxy (Caddy/Nginx on the host, 127.0.0.1:8000 upstream)
                         │
               ┌─────────▼──────────┐
               │ backend (FastAPI)  │  non-root uid 10001, read-only rootfs, single uvicorn worker
               │  + Obsidian UI     │  /, /css/*, /health, /ready, /metrics, /incidents, /events, ...
               └───┬───────────┬────┘
        internal appnet network │
   ┌───────────┼───────────┬───┴────────┬──────────────────┐
   ▼           ▼           ▼            ▼                  ▼
PostgreSQL 16  canary     gateway     Prometheus 15d    External HTTPS
volume pgdata  :8081      :8082       volume promdata    api.groq.com (LLM)
(no host port) (no host port, isolated controlled fault targets)  api.hindsight.ai (memory)
```

| Component | Production configuration | Notes |
|---|---|---|
| `backend` | Built from `backend/Dockerfile` (multi-stage, `python:3.12-slim`), runs as uid/gid `10001`, read-only rootfs with `/tmp` tmpfs, `cap_drop: ALL`, `no-new-privileges`, published only on `127.0.0.1:8000` | Serves the API and the static Obsidian Command frontend from the image (`FRONTEND_DIR=/app/frontend`, `/css` mounted). Single worker by design (in-process rate limiter and engine state); restart policy `always`. |
| `db` | `postgres:16` pinned by digest, named volume `pgdata`, **no published host port** in production, `no-new-privileges`, 1 CPU / 512 MB limit | Initializes from `db/migrations/*.sql` only when `pgdata` is empty. See migration notes below for existing volumes. |
| `prometheus` | pinned by digest, named volume `promdata`, **no published host port** in production, retention `PROMETHEUS_RETENTION` (default `15d`), healthcheck `/‑/healthy` | Scrapes `backend:8000/metrics`, `canary:8081/metrics`, `gateway:8082/metrics` and evaluates `prometheus-rules.yml`. |
| `canary` / `gateway` | pinned `python:3.12-slim` digest, source mounted read-only from `./canary` / `./gateway`, read-only rootfs, `cap_drop: ALL`, no host ports | Isolated controlled fault targets used by the remediation/verification workflow. They start degraded by design (`CANARY_START_DEGRADED` / `GATEWAY_START_DEGRADED`), are never published, and require the bearer tokens in `.env`. |
| Hindsight | External HTTPS API configured by `HINDSIGHT_BASE_URL` (default `https://api.hindsight.ai`) and `HINDSIGHT_API_KEY` | Not a container in this stack, so it exposes no local port or volume. If you replace it with a self-hosted Hindsight instance, keep it on a private network with its own persistent storage and do not publish its port. |
| Groq | External HTTPS API (`https://api.groq.com/openai/v1/chat/completions`) using `GROQ_API_KEY`, `GROQ_MODEL` | Real provider only; synthetic ingestion and demo adapters are rejected in production. |

Production overlay: `docker-compose.prod.yml` on top of `docker-compose.yml`.
Local development still uses `docker-compose.yml` alone (loopback-published DB `5435`, Prometheus `9090`, writable containers, `OPSMEMORY_ENV` unset).

### Runtime behaviour that matters in production

- **Fail-closed startup validation** (`backend/app/config.py`): when `OPSMEMORY_ENV=production`, the app refuses to start
  if any required secret is missing/placeholder, API keys are weak or malformed, `DATABASE_URL` is not a PostgreSQL URL
  with a password, `HINDSIGHT_BASE_URL`/`GROQ_API_URL` is not HTTPS, dev-only flags are enabled, or CORS contains a
  wildcard/non-HTTPS origin. Errors list variable names and reasons only, never values.
- **Readiness** `/ready` performs a bounded PostgreSQL `SELECT 1` ping (`POSTGRES_POOL_TIMEOUT_S`, 2 s for the check) and
  returns 503 with an error type name when the DB is unreachable. Provider configuration is reported separately and is
  not live-verified by `/ready`.
- **Providers are not faked**: Groq/Hindsight outages surface as `LLMError` (HTTP 502), `HindsightError` (HTTP 503), or
  `memory_error` fields in DNA/comparison payloads, never as fabricated memories.
- **Observability**: structured request logs (`app.http`, one line per request with request id, path, status, duration,
  client; never headers or secrets) and Prometheus metrics, including `opsmemory_ready`, `opsmemory_provider_up{provider=...}`,
  HTTP error/duration histograms, workflow counters and PostgreSQL pool gauges. `opsmemory_provider_up` is updated by
  `/ready`, `/diagnostics/providers` and provider failures in workflow endpoints (`-1` = not checked yet).
- **Middleware order** (outermost first): security headers/CORS/request id/production docs block → HTTP metrics & request
  logging → tenant context → request timeout → rate limit → routes.
- **Hardening headers**: CSP, `X-Content-Type-Options`, `X-Frame-Options: DENY`, `Referrer-Policy`,
  `Permissions-Policy`, `Cache-Control: no-store` (except `/metrics`), `Strict-Transport-Security` on HTTPS requests.
  `/docs`, `/redoc`, `/openapi.json` return 404 in production. CORS is disabled unless `OPSMEMORY_CORS_ORIGINS` lists exact
  HTTPS origins.

---

## 2. Prerequisites

- Linux host (VPS/VM) with Docker Engine and Docker Compose v2+ (validated here with Docker 29.10.2, Compose v5.8.1).
- Recommended minimum: 2 vCPU, 2 GB RAM, 20 GB SSD (the compose limits sum to ~1.5 GB; PostgreSQL/Prometheus data and
  backups need disk headroom). The backend intentionally runs one uvicorn worker.
- Outbound HTTPS (443) from the host/containers to `api.groq.com` and `api.hindsight.ai` (or your Hindsight endpoint).
- A domain name pointing at the host and a TLS reverse proxy (Caddy or Nginx + certbot) on the host.
- Host firewall: allow only 22/tcp (restricted), 80/tcp and 443/tcp inbound. Never allow 5432, 5435, 8000, 8081, 8082 or 9090.
- Repository checkout at e.g. `/opt/IncidentIQ` containing `docker-compose.yml`, `docker-compose.prod.yml`, `backend/`,
  `frontend/`, `db/`, `canary/`, `gateway/`, `prometheus.yml`, `prometheus-rules.yml`.
- A Groq API key and a Hindsight API key/bank. Provider connectivity was verified during readiness testing; re-verify on
  the target host with `/diagnostics/providers`.

---

## 3. Environment configuration

Copy the production template and fill every placeholder. The Compose stack reads `./.env` for interpolation and injects
it into the backend; `docker-compose.prod.yml` forces `OPSMEMORY_ENV=production` and the production overrides.

```bash
cp .env.production.example .env
chmod 600 .env
# generate secrets (example):
openssl rand -hex 32   # POSTGRES_PASSWORD, API keys, CANARY_REMEDIATION_TOKEN, GATEWAY_REMEDIATION_TOKEN
```

`POSTGRES_PASSWORD` must match the password embedded in `DATABASE_URL` (URL-encode special characters in the URL, e.g.
`!` → `%21`). The password only takes effect when the `pgdata` volume is first initialized; changing it later requires
`ALTER ROLE postgres PASSWORD ...` in PostgreSQL as well.

| Variable | Required | Production value / guidance |
|---|---|---|
| `OPSMEMORY_ENV` | set by prod overlay | `production` (enables fail-closed validation, docs block, HSTS on HTTPS). |
| `POSTGRES_PASSWORD` | yes | Long random secret (≥ 8 chars enforced; use 32+). |
| `DATABASE_URL` | yes | `postgresql://postgres:<encoded-password>@db:5432/opsmemory` (managed DB: use its host and `?sslmode=require`). |
| `OPSMEMORY_API_KEYS` | yes | Comma-separated `key:user:role[:tenant]`; roles `viewer` (read), `sre` (ingest/investigate/approve/execute), `admin` (verify/attest). Keys ≥ 16 chars (use 32+ random), never reuse dev keys. |
| `GROQ_API_KEY` | yes | Real Groq key. |
| `GROQ_MODEL` | yes | e.g. `openai/gpt-oss-120b`. |
| `GROQ_TIMEOUT_S`, `GROQ_MAX_RETRIES` | optional | Prod overlay defaults `20`, `2`; retry applies to 429/5xx/network errors with backoff. |
| `HINDSIGHT_BASE_URL` | yes | Must be `https://...` in production. |
| `HINDSIGHT_API_KEY` | yes | Hindsight API key. |
| `HINDSIGHT_BANK_ID` | optional | Default `opsmemory` (production memory bank). |
| `HINDSIGHT_EXPERIMENT_BANK_ID` | optional | Default `opsmemory-ab-experiment`; must differ from the production bank. |
| `HINDSIGHT_TIMEOUT`, `HINDSIGHT_MAX_RETRIES` | optional | Prod overlay defaults `20`, `2` (Hindsight max retries is total attempts, minimum 1). |
| `CANARY_REMEDIATION_TOKEN`, `GATEWAY_REMEDIATION_TOKEN` | yes in Compose | 32+ random shared tokens for the internal remediation endpoints; never exposed publicly. |
| `OPSMEMORY_USE_ADAPTER_REGISTRY` | forced `true` | Production validation requires `true`; declarative adapter specs enforce service/environment/role/preconditions. |
| `OPSMEMORY_INGEST_SYNTHETIC`, `OPSMEMORY_ENABLE_DEMO_ADAPTER` | forced `false` | Production validation rejects `true`. |
| `OPSMEMORY_CORS_ORIGINS` | optional | Empty (recommended) = same-origin UI only. Otherwise comma-separated exact `https://` origins, no wildcard. |
| `OPSMEMORY_REQUEST_TIMEOUT_S` | optional | Prod overlay default `180` (0 disables; local dev default 0). Returns 504 JSON on expiry. |
| `OPSMEMORY_RATE_LIMIT_PER_MIN`, `OPSMEMORY_AUTH_FAIL_LIMIT_PER_MIN` | optional | Defaults 240 and 10 per client IP per minute (in-process, single worker). |
| `OPSMEMORY_APPROVAL_TTL_S` | optional | Default 3600 seconds for approval requests. |
| `POSTGRES_POOL_MIN_SIZE`, `POSTGRES_POOL_MAX_SIZE`, `POSTGRES_POOL_TIMEOUT_S` | optional | Defaults 1, 10, 10. Pool max must be ≥ min; keep total connections below PostgreSQL `max_connections=50`. |
| `PROMETHEUS_BASE_URL` | optional | Overridden to `http://prometheus:9090` by the prod overlay (internal). |
| `PROMETHEUS_TOKEN`, `RECOVERY_*`, `RECOVERY_BINDINGS_JSON` | needed for `/incidents/{id}/verify` | Per-service PromQL bindings with `required_labels`; queries must not use `opsmemory_*` metrics. |
| `PROMETHEUS_RETENTION` | optional | Prod overlay default `15d`. |
| `OPS_CRITICAL_SERVICES`, `OPS_DEPENDENCIES_JSON` | optional | Correlation/severity dependency topology (`{}` is valid). |
| `CANARY_ENVIRONMENT_SCOPE` | optional | Must equal the canary incident `environment` label used by your data (`hackathon-test` for the isolated demo fixtures). |
| `FORWARDED_ALLOW_IPS` | behind proxy | Comma-separated proxy IPs trusted for `X-Forwarded-For/Proto`. Default `127.0.0.1`; see HTTPS section. |
| `LOG_LEVEL` | optional | `INFO` default; logs go to stdout (json-file driver, 10 MB × 3 per container). |

Secrets hygiene: `.env`, `.env.backup-*`, `*.pem`, `*.key`, `secrets/` and `credentials/` are Git-ignored; `.dockerignore`
keeps them out of the Docker build context; `.env.example` and `.env.production.example` contain placeholders only.
Never commit `.env`; never print secrets in tickets or logs.

---

## 4. Build and start

Run from the repository root on the production host:

```bash
# 1. Validate the resolved configuration (fails on missing compose variables)
docker compose -f docker-compose.yml -f docker-compose.prod.yml config --quiet

# 2. Build the backend image and start the stack
docker compose -f docker-compose.yml -f docker-compose.prod.yml build --pull
docker compose -f docker-compose.yml -f docker-compose.prod.yml up -d

# 3. Check status and logs
docker compose -f docker-compose.yml -f docker-compose.prod.yml ps
docker compose -f docker-compose.yml -f docker-compose.prod.yml logs --tail=100 backend
```

Expected: `db`, `canary`, `gateway`, `prometheus` and `backend` become healthy; only `backend` shows
`127.0.0.1:<BACKEND_HOST_PORT or 8000>->8000/tcp`; `db`/`prometheus` show no published ports; the network
`incidentiq_appnet` is internal to the project.
Check the container is non-root: `docker compose ... exec backend id` → `uid=10001(app) gid=10001(app)`.
If validation rejects the environment, the backend exits before serving with a message such as
`Invalid production configuration: GROQ_API_KEY must be configured; ...` in `logs backend`. Fix `.env`; never bypass by
changing `OPSMEMORY_ENV`.

> Deployment order note: `backend` depends on `db`, `canary` and `gateway` being healthy. `prometheus` is not a hard
> dependency; recovery verification returns a clean 503 until it is reachable and `RECOVERY_BINDINGS_JSON` is set.

---

## 5. PostgreSQL setup, migrations and persistence

- **Fresh volume**: Compose mounts `./db/migrations` at `/docker-entrypoint-initdb.d`; PostgreSQL applies
  `001_init.sql`, `002_runtime_integrity.sql`, `003_audit_chain.sql`, `004_investigation_experiments.sql`,
  `005_tenant_isolation.sql` in lexical order on first initialization. Initialization only happens when `pgdata` is empty.
- **Existing volume / upgrade**: The init directory does not re-run. Back up first (`ROLLBACK_AND_RECOVERY.md`), then apply
  migrations in order; every file is additive/idempotent (`IF NOT EXISTS`, `CREATE OR REPLACE`):

```bash
COMPOSE="docker compose -f docker-compose.yml -f docker-compose.prod.yml"
$COMPOSE stop backend
for f in db/migrations/*.sql; do
  echo "Applying $f"
  $COMPOSE exec -T db psql -U postgres -d opsmemory -v ON_ERROR_STOP=1 < "$f" || break
done
$COMPOSE start backend
```

- Never delete the `pgdata` volume to "fix" a migration or startup problem. Back up and inspect errors instead.
- `005_tenant_isolation.sql` adds `tenant_id` columns with default `'legacy'`. Rows that existed before 005 are deliberately
  isolated under tenant `legacy`; the backend's tenant comes from the API key (`key:user:role[:tenant]`, default
  `default`). Existing pre-005 rows require an explicit, approved `UPDATE ... SET tenant_id='<tenant>'` mapping if they
  should be visible to a tenant; do not assume they are visible automatically.
- **Verify schema and counts** (no secrets printed):

```bash
$COMPOSE exec -T db psql -U postgres -d opsmemory -c "\dt"
$COMPOSE exec -T db psql -U postgres -d opsmemory -Atc "select 'incidents', count(*) from incidents union all select 'events', count(*) from events union all select 'audit_log', count(*) from audit_log;"
```

- **Persistence**: `pgdata` is a named Docker volume stored under `/var/lib/docker/volumes/<project>_pgdata/_data`.
  Restarting the stack (`docker compose ... restart`, `down` without `-v`, or host reboot) keeps incidents, events,
  approvals, experiments and the audit log. Only `down -v`/`docker volume rm` destroys them — never run those on production.
  The readiness check reconnects after a database restart thanks to the psycopg pool.
- **Application role (manual hardening)**: by default the backend connects as `postgres` (superuser) because Compose uses
  that single role. `docs/AUDIT_DB_ROLES.sql` describes a least-privilege `opsmemory_app` role (no UPDATE/DELETE on
  `audit_log`); apply it only on a tested copy first and update `DATABASE_URL` and the role password together.

---

## 6. Provider setup and degraded behaviour

**Groq (LLM investigation)**
- Set `GROQ_API_KEY` and `GROQ_MODEL`; optional `GROQ_TIMEOUT_S`/`GROQ_MAX_RETRIES`. `GROQ_API_URL` must be HTTPS if overridden.
- Retries use exponential backoff on 429/5xx and network errors (`Retry-After` is honored up to 10 s).
- On persistent failure `/incidents/{id}/investigate` returns HTTP 502 (`LLM provider error`), sets
  `opsmemory_provider_up{provider="groq"}=0`, and does not write a fabricated investigation.

**Hindsight (persistent memory)**
- Set `HINDSIGHT_BASE_URL=https://...`, `HINDSIGHT_API_KEY`, `HINDSIGHT_BANK_ID`, `HINDSIGHT_EXPERIMENT_BANK_ID`;
  optional `HINDSIGHT_TIMEOUT`/`HINDSIGHT_MAX_RETRIES`.
- Investigation without reachable Hindsight still runs the LLM with `memory_error` recorded; memory comparison endpoints
  return 503/409 instead of inventing memories. DNA analysis includes `memory_error` and local matches where available.
- Retain/recovery only occurs for verified workflows; synthetic/experiment data is labelled and never retained to the
  production bank.

**Live diagnostics** (operator/admin key; requires the real services):

```bash
set -a; . ./.env; set +a
curl -sS -H "X-API-Key: <one of your sre/admin keys>" http://127.0.0.1:8000/diagnostics/providers | python3 -m json.tool
# expect database.status=connected, groq.connected=true, hindsight.connected=true on a healthy deployment
```

Diagnostics mask/redact errors and never return keys. `degraded` provider states are reported with `connected: false`.

**Prometheus and recovery verification**
- Internal scrape jobs are defined in `prometheus.yml`; alert rules in `prometheus-rules.yml` (DB readiness, provider
  unavailable, high 5xx ratio).
- `/incidents/{id}/verify` additionally needs `RECOVERY_BINDINGS_JSON` with one binding per affected service
  (`error_query`, `p99_query`, `required_labels`), and a real non-simulated executed remediation. Without it, verification
  fails closed (409/503) and does not claim recovery.

---

## 7. HTTPS and domain (host reverse proxy)

The backend listens only on `127.0.0.1:8000`. Terminate TLS with a host reverse proxy and allow only 80/443 inbound.

**Caddy** (`/etc/caddy/Caddyfile`), automatic Let's Encrypt certificate:

```caddy
incidentiq.example.com {
    encode zstd gzip
    request_body {
        max_size 5MB
    }
    reverse_proxy 127.0.0.1:8000 {
        transport http {
            read_timeout 200s
        }
    }
    header {
        Strict-Transport-Security "max-age=31536000; includeSubDomains"
        -Server
    }
}
```

**Nginx** snippet (with certbot certificates):

```nginx
server {
    listen 443 ssl http2;
    server_name incidentiq.example.com;
    ssl_certificate     /etc/letsencrypt/live/incidentiq.example.com/fullchain.pem;
    ssl_certificate_key /etc/letsencrypt/live/incidentiq.example.com/privkey.pem;
    client_max_body_size 5m;
    location / {
        proxy_pass http://127.0.0.1:8000;
        proxy_http_version 1.1;
        proxy_set_header Host $host;
        proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
        proxy_set_header X-Forwarded-Proto $scheme;
        proxy_set_header X-Request-ID $request_id;
        proxy_read_timeout 200s;
    }
}
server {
    listen 80;
    server_name incidentiq.example.com;
    return 301 https://$host$request_uri;
}
```

**Client IP and HTTPS trust**: uvicorn only trusts forwarded headers from `FORWARDED_ALLOW_IPS`. With a host-network
proxy, requests reach the container from the Docker bridge gateway (find it with
`docker network inspect incidentiq_appnet -f '{{(index .IPAM.Config 0).Gateway}}'`, typically `172.x.0.1`). Set
`FORWARDED_ALLOW_IPS=<that IP>` (or the proxy container IP if the proxy joins `appnet`), then restart the backend:
`docker compose -f docker-compose.yml -f docker-compose.prod.yml up -d --force-recreate backend`.
Without this, rate limiting sees one shared proxy IP and `request.url.scheme` stays `http` so HSTS is not emitted
(security headers/CSP still apply). Never set `FORWARDED_ALLOW_IPS=*` on a publicly reachable port.

The frontend is same-origin and needs **no** CORS configuration. Add `OPSMEMORY_CORS_ORIGINS` only for a separate
HTTPS origin that must call the API from a browser; never use `*`.

---

## 8. Verification commands

```bash
BASE=http://127.0.0.1:8000
curl -sS -i $BASE/health | head -20          # 200 {"status":"alive"} + security headers
curl -sS -i $BASE/ready | head -20           # 200 database_ready (503 if PostgreSQL is down)
curl -sS -o /dev/null -w "dashboard %{http_code} %{size_download}\n" $BASE/
curl -sS -o /dev/null -w "css %{http_code} %{size_download}\n" $BASE/css/workspace.css
curl -sS -o /dev/null -w "auth-required %{http_code}\n" $BASE/incidents    # 401
curl -sS -o /dev/null -w "docs %{http_code}\n" $BASE/docs                  # 404 in production
curl -sS -H "X-API-Key: <key>" $BASE/me                                    # {"name":...,"role":...}
curl -sS $BASE/metrics | grep -E 'opsmemory_(ready|provider_up)'
# Prometheus targets and rules (internal only; run inside the container)
docker compose -f docker-compose.yml -f docker-compose.prod.yml exec prometheus wget -qO- http://127.0.0.1:9090/api/v1/targets
```

Persistent-data check: note incident/event counts, ingest a test event via `POST /events` with an sre/admin key, restart
with `docker compose -f docker-compose.yml -f docker-compose.prod.yml restart db backend`, wait for healthy and confirm the
count and `GET /incidents` still include the data. The readiness test performed for this delivery is recorded in
`docs/deployment/DEPLOYMENT_READINESS_REPORT.md`.

---

## 9. Operations

- **Logs**: `docker compose -f docker-compose.yml -f docker-compose.prod.yml logs -f backend` (request logs are one line:
  `method`, `path`, `status`, `duration_ms`, `client`, `request_id`; no headers/keys). Log rotation is bounded by Compose
  (10 MB × 3 per service).
- **Restarts**: policy `always`; database shutdown grace 60 s, backend 30 s. Single backend worker by design — do not add
  `--workers` without replacing the in-process rate limiter/engine locks.
- **Limits**: backend 1 CPU / 512 MB, db 1 CPU / 512 MB, prometheus 0.5 CPU / 384 MB, canary/gateway 0.25 CPU / 96 MB.
- **Updates**: back up first, `git pull`/checkout the reviewed revision, rebuild the backend image, `up -d`. Migrations are
  additive; apply any new migration file explicitly on existing volumes.
- **No public exposure**: the DB and Prometheus ports are removed by the prod overlay (`!reset []`), canary/gateway never
  published one, and Hindsight is an external HTTPS API. Do not add host port mappings for them.

---

## 10. Troubleshooting

| Symptom | Likely cause / fix |
|---|---|
| Backend exits: `Invalid production configuration: ...` | Missing/placeholder secret, dev flag (`OPSMEMORY_INGEST_SYNTHETIC`/`ENABLE_DEMO_ADAPTER`) true, weak API key, non-HTTPS Hindsight URL, wildcard CORS, or invalid timeout/pool values. Fix `.env`; errors name variables only. |
| `config` fails: `Set POSTGRES_PASSWORD in .env` (or token/DATABASE_URL) | Required Compose interpolation variable missing; copy `.env.production.example` → `.env` and fill it. |
| Backend restart loop / `/ready` 503 | PostgreSQL not healthy yet, wrong `DATABASE_URL` password (URL-encode special chars), volume mismatch after password change, or migration missing. Check `logs db` and `logs backend`. |
| 404 for `/` or `/css/*.css` | `FRONTEND_DIR` wrong or image built without `frontend/` (the prod overlay removes the dev bind mount on purpose). Rebuild with the repo root as build context. |
| `/docs` returns 404 | Expected in production. Use the guide/tests; docs are available only outside production. |
| 502 from reverse proxy | Backend not running or proxy points to wrong port; check `docker compose ... ps` and `curl 127.0.0.1:8000/health`. |
| All clients share one rate-limit bucket / no HSTS | `FORWARDED_ALLOW_IPS` does not include the proxy IP; see HTTPS section. |
| 429 responses | Rate limits (`OPSMEMORY_RATE_LIMIT_PER_MIN`, auth failures 10/min). Handle `Retry-After: 60`; tune only deliberately. |
| 504 `request timed out` | Request exceeded `OPSMEMORY_REQUEST_TIMEOUT_S`; check provider latency (`/diagnostics/providers`) and `GROQ_TIMEOUT_S`/`HINDSIGHT_TIMEOUT`. |
| Diagnostics show `connected:false` | Outbound HTTPS blocked, invalid/rotated key, wrong model or Hindsight bank. The rest of the app stays up; AI/memory features report errors rather than faking results. |
| `OPSMEMORY_ENV=production` rejects `OPSMEMORY_USE_ADAPTER_REGISTRY` | Must be `true` in production; the overlay sets it, so an override elsewhere is wrong. |
| Prometheus target down | Service name/port changed or container unhealthy; metrics are internal only. Validate with `promtool check config` (see report) and restart prometheus after rules changes. |
| PostgreSQL volume permission errors / read-only backend write errors | Keep `pgdata` volume writable by PostgreSQL; backend is intentionally read-only with `/tmp` tmpfs. Do not make it privileged. |
| Canary/gateway still degraded | Expected after start (`*_START_DEGRADED=true`); they become healthy only through an approved remediation workflow or by restarting them (which restores the deliberate degraded test state). |

---

## 11. Manual go-live actions (not performed automatically)

1. Provision host, DNS record and firewall; install Docker + Compose and a TLS reverse proxy.
2. Create `.env` from `.env.production.example` with fresh secrets and production provider keys; `chmod 600 .env`.
3. Run `config --quiet`, build and `up -d`; confirm only `127.0.0.1:8000` is published and containers are healthy.
4. Configure and test HTTPS (Caddy/Nginx), set `FORWARDED_ALLOW_IPS`, verify HSTS and security headers through the proxy.
5. Run the verification commands (health, ready, auth, static assets, diagnostics, metrics) and a DB restart persistence check.
6. Schedule encrypted, off-host PostgreSQL backups and test a restore (`ROLLBACK_AND_RECOVERY.md`).
7. Review `docs/deployment/SECURITY_CHECKLIST.md`, rotate any credentials that were ever exposed in dev, and decide on the
   manual least-privilege DB role / alert notification channel.
8. Only after these checks and explicit approval: open DNS/firewall to the public.

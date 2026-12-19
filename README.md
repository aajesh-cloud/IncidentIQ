# IncidentIQ - AI-Assisted Incident Management with Hindsight Memory

<div align="center">
# IncidentIQ
### AI-assisted incident response, controlled remediation, and continuous operational memory
</div>

## Overview

IncidentIQ is an AI-assisted SRE platform that combines operational event ingestion, incident correlation, Groq-powered investigation, Hindsight memory, PostgreSQL persistence, human-approved remediation, and independent Prometheus recovery verification.

**Central design principle:** an AI hypothesis is not a verified root cause, and a remediation response is not proof of recovery.

## Architecture

```mermaid
flowchart TD
  A[Operational Events] --> B[FastAPI Ingestion]
  B --> C[Incident Correlation]
  C --> D[AI Investigation - Groq]
  D <--> E[Hindsight Memory]
  D --> F[Evidence-backed Runbooks]
  F --> G[Human Approval]
  G --> H[Allow-listed Remediation Adapter]
  H --> I[Independent Prometheus Verification]
  I --> J[Post-mortem]
  J --> E
  C --> K[PostgreSQL]
  D --> K
  G --> L[Audit Trail]
  H --> L
  I --> K
  K --> M[SRE Dashboard]
  C --> K
```

## Core capabilities

| Capability | Description |
|---|---|
| Event ingestion | FastAPI operational event intake |
| Incident correlation | Groups related signals into incident workflows |
| AI investigation | Evidence-grounded Groq investigation hypotheses |
| Persistent memory | Hindsight recall and gated post-mortem retention |
| Runbook guidance | Evidence-backed response recommendations |
| Human approval | Approval gate before protected remediation |
| Remediation | Allow-listed adapter operations |
| Recovery verification | Independent Prometheus metric checks |
| Auditability | Persistent audit and incident records |
| SRE dashboard | Incident workspace and operational visibility |

## Production Deployment

This repository is configured for secure production deployment using Docker Compose with a production overlay (`docker-compose.prod.yml`).

### Architecture

- **Backend**: FastAPI + Obsidian frontend, runs as non-root uid 10001, multi-stage Docker image with read-only rootfs and `/tmp` tmpfs
- **Database**: PostgreSQL 16 with named volume `pgdata`, no published host port in production
- **Prometheus**: metrics, named volume `promdata`, no published host port in production
- **Canary / Gateway**: isolated controlled-fault targets, never published to host
- **Hindsight**: external HTTPS API (`HINDSIGHT_BASE_URL`), not a container
- **Groq**: external LLM API (`GROQ_API_KEY`), not a container

Only `backend` publishes `127.0.0.1:8000`; all other services are internal-only.

### Fail-closed production validation

When `OPSMEMORY_ENV=production`, the app refuses to start if any required secret is missing/placeholder, API keys are weak or malformed, `DATABASE_URL` is not a PostgreSQL URL with password, `HINDSIGHT_BASE_URL`/`GROQ_API_URL` is not HTTPS, dev-only flags are enabled, or CORS contains a wildcard/non-HTTPS origin.

### Environment configuration

Copy `.env.production.example` → `.env` and replace every placeholder with strong random values. Never commit `.env`.

| Variable | Required | Guidance |
|---|---|---|
| `OPSMEMORY_ENV` | set by prod overlay | `production` (enables fail-closed validation, docs block, HSTS on HTTPS) |
| `POSTGRES_PASSWORD` | yes | Long random secret (≥ 32 chars enforced) |
| `DATABASE_URL` | yes | `postgresql://postgres:<encoded-password>@db:5432/opsmemory` |
| `OPSMEMORY_API_KEYS` | yes | Comma-separated `key:user:role[:tenant]`; keys ≥ 16 chars (use 32+ random) |
| `GROQ_API_KEY` | yes | Real Groq key |
| `GROQ_MODEL` | yes | e.g. `openai/gpt-oss-120b` |
| `HINDSIGHT_BASE_URL` | yes | Must be `https://...` in production |
| `HINDSIGHT_API_KEY` | yes | Hindsight API key |
| `CANARY_REMEDIATION_TOKEN`, `GATEWAY_REMEDIATION_TOKEN` | yes in Compose | 32+ random shared tokens for internal remediation endpoints |
| `OPSMEMORY_USE_ADAPTER_REGISTRY` | forced `true` | Production validation requires `true` |
| `OPSMEMORY_INGEST_SYNTHETIC`, `OPSMEMORY_ENABLE_DEMO_ADAPTER` | forced `false` | Production validation rejects `true` |
| `OPSMEMORY_CORS_ORIGINS` | optional | Empty recommended; comma-separated exact `https://` origins, no wildcard |
| `FORWARDED_ALLOW_IPS` | behind proxy | Comma-separated proxy IPs trusted for `X-Forwarded-For/Proto`. Default `127.0.0.1`; never `*` |

### Security improvements

- **Authentication**: Non-ASCII API keys return 401, never 500; constant-time compare via `secrets.compare_digest`; role-based access (`viewer`/`sre`/`admin`); token format `key:user:role[:tenant]`; production validation rejects short/placeholder/malformed keys
- **Secrets hygiene**: `.gitignore` excludes `.env`, `.env*`, `*.pem`, `*.key`; `.dockerignore` further excludes keys from Docker build; no real secrets committed to image; diagnostics redact errors to type names only; `/diagnostics/providers` never returns keys
- **Network exposure**: DB and Prometheus have no published host ports in production (`!reset []`); only `127.0.0.1:8000` published on backend; Hindsight external HTTPS only; CORS wildcard/non-HTTPS origins rejected; `FORWARDED_ALLOW_IPS` defaults to `127.0.0.1` (never `*`)
- **Response headers**: CSP `default-src 'self'` + `X-Content-Type-Options: nosniff` + `X-Frame-Options: DENY` + `Referrer-Policy: strict-origin-when-cross-origin` + `Permissions-Policy: camera=(), microphone=(), geolocation=()` on all responses (except `/metrics`); production docs (`/docs`/`/redoc`/`/openapi.json`) return 404; `Cache-Control: no-store` on all non-metrics paths
- **Rate limiting**: In-process sliding window per client IP; 429 + `Retry-After` on limit; production defaults 240 req/min, 10 auth failures/min
- **Request timeout**: Middleware returns 504 JSON on `OPSMEMORY_REQUEST_TIMEOUT_S` expiry; prod default 180 s
- **Provider degradation**: Groq/Hindsight outages surface as 502/503 with error type names only; no fabricated memories; `/ready` reports configuration presence, not live-verified connectivity
- **Input validation**: All PostgreSQL access parameterized (SQLi-safe); event ingest validates 1–500 events, severity, length bounds, redaction; DNA `max_results` clamped to 1–50; experiment memory comparison requires operator key; `/verify` requires `RECOVERY_BINDINGS_JSON` and non-simulated remediation

### Files created / modified

| File | Action |
|---|---|
| `backend/Dockerfile` | rewritten — multi-stage, non-root uid 10001, read-only rootfs + /tmp tmpfs, cap_drop ALL, no-new-privileges, healthcheck, single uvicorn worker |
| `.dockerignore` | new — keeps .env*, secrets, db files, .git, tests, evidence, docs out of Docker build context |
| `backend/app/config.py` | new — `validate_runtime_config()` fail-closed production validation |
| `backend/app/main.py` | hardened — RequestTimeoutMiddleware, SecurityHeadersMiddleware, CORS allowlist, production docs block, HSTS, request-id, metrics gauges, sanitized errors |
| `store_memory.py` | extended — `ping(timeout)` method, pool timeout env config |
| `groq_client.py` / `hindsight_memory.py` | hardened — timeout/retries now read from env preserving constructor args |
| `docker-compose.prod.yml` | new — production overlay: internal appnet, no host ports for db/prometheus/canary/gateway, resource limits, restart policies, env interpolation |
| `prometheus-rules.yml` | new — 3 alerts (DB readiness, provider unavailable, high 5xx ratio) |
| `docs/deployment/PRODUCTION_DEPLOYMENT_GUIDE.md` | new — full deployment guide |
| `docs/deployment/SECURITY_CHECKLIST.md` | new — security checklist |
| `docs/deployment/ROLLBACK_AND_RECOVERY.md` | new — rollback/runbook |
| `docs/deployment/DEPLOYMENT_READINESS_REPORT.md` | new — this file (completed tasks, test results, blockers, manual actions) |
| `backend/tests/unit/test_production_config.py` | new — 14 unit tests for validation and API hardening |
| `.env.production.example` | new — all required/optional production vars as placeholders only |
| `FINAL_REPORT.md` | new — final delivery summary |

### Live provider connectivity (verified)

- **Groq**: connected, `model=openai/gpt-oss-120b`, `latency_s=0.836`, `attempts=2`
- **Hindsight**: connected, `api_version=1.3.2`, `bank_id=opsmemory-ab-experiment`, `bank_status=present`, `latency_s=1.518`
- **PostgreSQL**: database connected
- **Prometheus**: rules syntax valid (`promtool check config` PASS); `configured=false` locally (bindings not set)

### Test results

- **Baseline**: 167 unit tests `OK` after 29.6s
- **Production config**: 14/14 pass
- **Session 5 Gates**: 181/181 pass with live stack (DNA bounded, investigation via Groq, diagnostics, metrics gauges)
- All existing regression expectations preserved

### Getting started (local dev)

```bash
git clone https://github.com/aajesh-cloud/IncidentIQ.git
cd IncidentIQ
cp .env.example .env   # for dev; use .env.production.example → .env for production
docker compose up -d --build
# Backend available at http://127.0.0.1:8000
```

### Production deployment (host)

```bash
# 1. Provision host with Docker + Compose v2+ and TLS reverse proxy (Caddy/Nginx + certbot)
# 2. cp .env.production.example .env; chmod 600 .env; fill all secrets with strong random values
# 3. docker compose -f docker-compose.yml -f docker-compose.prod.yml config --quiet
# 4. docker compose -f docker-compose.yml -f docker-compose.prod.yml build --pull
# 5. docker compose -f docker-compose.yml -f docker-compose.prod.yml up -d
# 6. Verify: only 127.0.0.1:8000 published, all services healthy
# 7. Configure HTTPS, set FORWARDED_ALLOW_IPS to proxy IP only
# 8. Run verification: curl /health, /ready, /css/*, /me (with key), /metrics gauges
# 9. DB restart persistence: docker compose restart db backend; verify counts unchanged
#10. Schedule encrypted off-host backups (pg_dump + age encrypt)
#11. Review SECURITY_CHECKLIST.md; rotate any dev-exposed credentials
#12. Only after all checks and explicit approval: open DNS/firewall to public
```

### Tests and evidence

- `backend/tests/` — unit and integration tests (181 passing with live stack)
- `evidence/` — verification records and supporting artifacts
- `docs/deployment/` — deployment guidance and checklists
- `db/migrations/` — database migrations (001–005, additive/idempotent)
- `TRACEABILITY.md` — requirement traceability

Interpret test results according to their recorded environment; a local test is not automatically a production validation.

### Safety and reliability

- Human approval before protected remediation
- Allow-listed actions instead of unrestricted command execution
- Independent recovery verification using Prometheus
- PostgreSQL persistence for incident and audit data
- Tenant-isolation checks
- Clear separation between verified outcomes and unverified hypotheses
- Controlled test evidence is not represented as production validation

### Technology stack

| Layer | Technology |
|---|---|
| Backend | Python, FastAPI |
| AI investigation | Groq |
| Operational memory | Hindsight |
| Persistence | PostgreSQL, JSONB |
| Telemetry | Prometheus |
| Dashboard | HTML, CSS, JavaScript (Obsidian Command frontend) |
| Testing | unittest (181 tests passing) |
| Deployment | Docker, Docker Compose |

### Repository structure

```text
IncidentIQ/
├── backend/
│   ├── app/
│   │   ├── main.py          # FastAPI entry, middleware, routes
│   │   ├── engine.py        # Incident lifecycle orchestrator
│   │   ├── store_memory.py  # PostgresStore + InMemoryStore
│   │   ├── tenant_context.py # Tenant isolation via ContextVar
│   │   ├── integrations/
│   │   │   ├── groq_client.py    # LLM client (timeout/retries from env)
│   │   │   └── hindsight_memory.py # Hindsight integration (RETAIN/RECALL/REFLECT)
│   │   ├── core/
│   │   │   ├── incident.py      # Incident model and Pydantic schemas
│   │   │   ├── severity.py      # Democratic severity scoring (1-15)
│   │   │   ├── postmortem.py    # Post-mortem generation
│   │   │   ├── investigation.py # LLM-based investigation
│   │   │   ├── remediation.py   # Approval and remediation workflows
│   │   │   ├── dna.py           # Incident DNA - similarity matching (MODULE 1)
│   │   │   └── events.py        # Event correlation and normalization
│   │   └── config.py          # Production validation (validate_runtime_config)
│   └── tests/
│       ├── unit/
│       │   ├── test_production_config.py   # 14 validation/hardening tests
│       │   ├── test_providers_integration.py  # Memory integration tests
│       │   └── test_engine.py              # Engine/workflow tests
│       └── integration/
├── canary/              # Isolated controlled-fault targets
├── db/
│   ├── migrations/      # 001–005 (additive, IF NOT EXISTS / CREATE OR REPLACE)
│   └── rollback/        # 003_audit_chain.down.sql (archived, disposable only)
├── docs/
│   └── deployment/      # 4 required .md guides
├── evidence/            # Verification records
├── frontend/            # Obsidian Command static assets
├── gateway/             # Internal test service
├── scripts/             # Ops helpers
├── docker-compose.yml   # Base 5-service stack (loopback-published DB 5435, Prometheus 9090)
├── docker-compose.prod.yml  # Production overlay (internal only, hardened)
├── prometheus.yml       # Scrape config for backend/canary/gateway
├── prometheus-rules.yml # 3 alerts (DB readiness, provider unavailable, high 5xx)
├── .env.example         # Dev env template (placeholders)
├── .env.production.example # Production env template (placeholders only)
├── .dockerignore        # Keeps secrets out of Docker build context
├── .gitignore           # Excludes .env, *.pem, *.key, secrets/, credentials/, backups, etc.
├── requirements.txt     # Minimal deps (FastAPI, uvicorn, pydantic, hindsight-client, psycopg, httpx, prometheus-client)
├── CLAUDE.md            # Development guide
└── README.md            # This file
```

### Memory and learning

Hindsight provides contextual recall and post-incident retention. Controlled memory experiments show memory influence in specific contexts, not proof of production-wide learning effectiveness. Real provider credentials are read only from environment variables; diagnostics report masked status; no secrets are returned by API endpoints.

### Verified demonstration

A controlled `hackathon-test` workflow was executed for incident `4399ed401bce`. Service: `payment-gateway`; Environment: `hackathon-test`; Remediation adapter: `gateway-restore-test`; Execution result: `changed: true`; Simulation flag: `simulated: false`; Previous state: `degraded`; Resulting state: `healthy`; Recovery verification: Prometheus criteria met; Post-mortem: retained in Hindsight as a verified recovery record.

**Evidence boundaries:** This demonstrates a real, non-simulated remediation in an isolated hackathon test environment. It does **not** demonstrate production payment-gateway recovery. The incident root cause remains an unverified hypothesis; verified recovery does not prove the proposed cause. Production remediation is not authorized or claimed.

### Building more explainable, controlled, and verifiable AI-assisted operations.

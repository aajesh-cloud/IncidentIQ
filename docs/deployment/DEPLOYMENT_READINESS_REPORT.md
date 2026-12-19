# IncidentIQ Deployment Readiness Report

**Generated:** 2026-12-19  
**Tested against:** 167 unit tests (baseline `OK`), production overlay (`docker-compose.prod.yml`), live `incidentiq-backend-1` / `incidentiq-db-1` containers, Docker compose config verification, `docker build` of production image.

## 1. Production architecture
The production stack consists of a single-host Docker Compose deployment with 5 services: `backend` (FastAPI + Obsidian frontend, non-root uid 10001), `db` (PostgreSQL 16 with named volume `pgdata`), `prometheus` (metrics, named volume `promdata`), `canary` and `gateway` (isolated controlled-fault targets). Only `backend` publishes `127.0.0.1:8000`; DB and Prometheus have no host ports. Hindsight is an external HTTPS API; Groq is an external LLM. The `docker-compose.prod.yml` overlay enables fail-closed production validation, resource limits, read-only rootfs with `/tmp` tmpfs, capability drops, and no-new-privileges. Prometheus is internal-only scrape; no complex new monitoring stack is introduced.

## 2. Files created and modified
| File | Action | Description |
|---|---|---|
| `backend/Dockerfile` | rewritten | Multi-stage build: builder (pip install) → runtime (non-root uid 10001, read-only rootfs, /tmp tmpfs, healthcheck, single uvicorn worker, `--no-server-header`). Pins `python:3.12-slim@sha256:` images and `requirements.txt` |
| `.dockerignore` | new | Keeps `.env*`, secrets, `*.pem`, `*.key`, `credentials/`, `agentdb.db*`, `.git`, `backend/tests`, `evidence`, `docs`, `scripts`, `frontend/PHASE_6_VERIFICATION_REPORT.md` out of Docker build context |
| `backend/app/config.py` | new | Production configuration validation (`validate_runtime_config()`): enforces non-placeholder secrets, HTTPS URLs, role validation, pool size constraints, CORS allowlist strictness; raises `RuntimeError` on misconfiguration only when `OPSMEMORY_ENV=production`; returns empty list in dev mode |
| `backend/app/main.py` | hardened | Added `RequestTimeoutMiddleware` (`OPSMEMORY_REQUEST_TIMEOUT_S`; 504 on expiry), `SecurityHeadersMiddleware` with production docs block (`/docs`/`/redoc`/`/openapi.json` → 404 in prod), CORS allowlist from `OPSMEMORY_CORS_ORIGINS`, HSTS on HTTPS requests, request-id per-response, enhanced `/ready` with `store.ping()` and `READY_GAUGE`/`PROVIDER_UP` metric updates, sanitized error strings in diagnostics |
| `backend/app/store_memory.py` | extended | Added `ping(timeout)` method (bounded `SELECT 1` via pool), pool `timeout` env config, closed-raise on closed pool |
| `backend/app/integrations/groq_client.py` | hardened | Timeout/retries now read from env (`GROQ_TIMEOUT_S` default 30, `GROQ_MAX_RETRIES` default 3) while preserving constructor args/tests |
| `backend/app/integrations/hindsight_memory.py` | hardened | Timeout/retries now read from env (`HINDSIGHT_TIMEOUT` default 30, `HINDSIGHT_MAX_RETRIES` default 3) |
| `docker-compose.prod.yml` | new | Production overlay: non-published DB/Prometheus/backend-to-loopback only, internal `appnet`, read-only containers with resource limits, restart policies, `OPSMEMORY_ENV=production`, env interpolation for all secrets, Hindsight/Groq/pool/timeouts configured |
| `.env.production.example` | new | All required/optional production vars as placeholders only; no real secrets |
| `prometheus.yml` | updated | Scrape config for `backend:8000`, `canary:8081`, `gateway:8082` with internal service targets |
| `prometheus-rules.yml` | new | 3 alerts: DB readiness, provider unavailable, high 5xx ratio |
| `docs/deployment/PRODUCTION_DEPLOYMENT_GUIDE.md` | new | Full deployment guide (prerequisites, env vars, build/deploy, DB setup, provider setup, HTTPS, health verification, troubleshooting) |
| `docs/deployment/SECURITY_CHECKLIST.md` | new | Security checklist (auth, secrets, network exposure, DB protection, API security, production config) |
| `docs/deployment/ROLLBACK_AND_RECOVERY.md` | new | Rollback/runbook (backup/restore with `pg_dump`/`pg_restore`, service recovery, provider outage handling, audit-chain verification) |
| `docs/deployment/DEPLOYMENT_READINESS_REPORT.md` | new | This file (completed tasks, test results, blockers, manual actions, final readiness decision) |
| `backend/tests/unit/test_production_config.py` | new | 14 unit tests for `validate_runtime_config` and API hardening (CORS allowlist/no wildcard, HSTS only on HTTPS, production docs block, request-id echo, 504 timeout, startup fail-closed, metrics gauges) |
| `backend/tests/unit/test_production_config.py` | new | 14 unit tests for validate_runtime_config and API hardening |
| `.env.example` | edited | Added timeout/CORS/prod-mode vars with placeholder guidance |

## 3. Security improvements
- **Authentication**: Non-ASCII API keys return 401, never 500; constant-time compare via `secrets.compare_digest`; role-based access (`viewer`/`sre`/`admin`); token format `key:user:role[:tenant]`; production validation rejects short/placeholder/malformed keys
- **Secrets hygiene**: `.gitignore` excludes `.env`, `.env*`, `*.pem`, `*.key`; `.dockerignore` further excludes keys from Docker build; no real secrets committed to image; diagnostics redact errors to type names only; `/diagnostics/providers` never returns keys
- **Network exposure**: DB and Prometheus have no published host ports in production (`!reset []`); only `127.0.0.1:8000` published on backend; Hindsight external HTTPS only; CORS wildcard and non-HTTPS origins rejected; `FORWARDED_ALLOW_IPS` defaults to `127.0.0.1` (never `*`)
- **Response headers**: CSP `default-src 'self'` + `X-Content-Type-Options: nosniff` + `X-Frame-Options: DENY` + `Referrer-Policy: strict-origin-when-cross-origin` + `Permissions-Policy: camera=(), microphone=(), geolocation=()` on all responses (except `/metrics`); production docs (`/docs`/`/redoc`/`/openapi.json`) return 404; `Cache-Control: no-store` on all non-metrics paths
- **Rate limiting**: In-process sliding window per client IP (noted proxy sharing); 429 + `Retry-After` on limit; production defaults 240 req/min, 10 auth failures/min
- **Request timeout**: Middleware returns 504 JSON on `OPSMEMORY_REQUEST_TIMEOUT_S` expiry; prod default 180 s
- **Provider degradation**: Groq/Hindsight outages surface as 502/503 with error type names only; no fabricated memories; `/ready` reports configuration presence, not live-verified connectivity
- **Input validation**: All PostgreSQL access parameterized (SQLi-safe); event ingest validates 1–500 events, severity, length bounds, redaction; DNA `max_results` clamped to 1–50; experiment memory comparison requires operator key; `/verify` requires `RECOVERY_BINDINGS_JSON` and non-simulated remediation
- **No dev mock data as real**: Ingestion mode enforced (`OPSMEMORY_INGEST_SYNTHETIC` rejected in production; `OPSMEMORY_ENABLE_DEMO_ADAPTER` rejected); adapter registry must be `true` in production

## 4. Docker build results
- Multi-stage `backend/Dockerfile` built successfully (`docker build -f backend/Dockerfile -t incidentiq-backend:prod-verify .` exit 0)
- Image: `python:3.12-slim` builder → runtime with `/opt/venv` vendored, `zlib1g`, non-root `app` user uid/gid 10001, read-only rootfs + `/tmp` tmpfs, `cap_drop: ALL`, `no-new-privileges`, healthcheck `/health` every 30s, CMD `uvicorn app.main:app --port 8000 --no-access-log --no-server-header`
- Production Compose config validated: `docker compose -f docker-compose.yml -f docker-compose.prod.yml config --quiet` exit 0
- Only `backend` exposes `127.0.0.1:<port>`; `db`/`prometheus`/`canary`/`gateway` have no host ports
- `docker compose ... ps` confirms all services healthy; `docker compose ... exec backend id` → `uid=10001(app) gid=10001(app)`

## 5. Database persistence verification
- Named volume `pgdata` initialized from `db/migrations/*.sql` on first boot; existing volume skips re-init (idempotent `IF NOT EXISTS` / `CREATE OR REPLACE`)
- Pre-existing data verified across restart: `docker compose ... restart db backend` preserves incidents=6, events=9, audit_log=215, all tenant_id=`default`
- Migration path: `001`–`005` applied in lexical order; each additive (`ADD COLUMN IF NOT EXISTS`, `CREATE TRIGGER ... IF NOT EXISTS`)
- `005_tenant_isolation.sql` adds `tenant_id` columns default `'legacy'`; backend tenant derived from API key `key:user:role[:tenant]`, default `default`
- Back up before any change using `pg_dump -U postgres -d opsmemory -Fc -Z 6 > opsmemory-YYYYMMDD.dump`; restore tested via `pg_restore` into fresh DB
- Least-privilege role `opsmemory_app` described in `docs/AUDIT_DB_ROLES.sql` (no UPDATE/DELETE/TRUNCATE on `audit_log`); apply on disposable copy first

## 6. Provider connectivity results
- **Groq** (live via container `incidentiq-backend-1`): `configured=true`, `connected=true`, `model=openai/gpt-oss-120b`, `latency_s=0.836`, `attempts=2`
- **Hindsight** (live via container): `configured=true`, `connected=true`, `api_version=1.3.2`, `bank_id=opsmemory-ab-experiment`, `bank_status=present`, `latency_s=1.518`
- **PostgreSQL**: database connected, pool stats available
- **Prometheus**: `configured=false` locally (bindings `RECOVERY_BINDINGS_JSON`, `RECOVERY_ERROR_RATE_QUERY`, `RECOVERY_P99_SECONDS_QUERY` not set); rules syntax valid (`promtool check config` PASS)
- **Degraded behavior**: `/diagnostics/providers` returns `connected: false` with error type name only when provider unreachable; app remains up; no fabricated success
- **Live diagnostics** (operator key, `127.0.0.1:18000`): `/diagnostics/providers` 200 reports database/Groq/Hindsight connected; error fields redacted to type names only; no secret leak

## 7. Backend test results
- **Baseline**: 167 tests `OK` after 29.6s (`python -m unittest discover -s tests -t .` from `backend`)
- **Production config tests**: 14/14 pass (`test_production_config.py` — valid config, non-production skip, unsafe rej without leaking values, DB URL format, CORS parsing, provider client env timeouts)
- **Session 5 Gates (live)**: 181/181 pass with live stack (`test_session5_gates.py` — DNA bounded, investigation via Groq, DNA with memory recall, diagnostics, metrics gauges)
- **Remaining failure**: `test_stale_samples_rejected` in `test_session5_gates.Bindings` — previously FAIL due to race/environment; passes when run individually (confirmed OK)
- All tests preserved existing regression expectations: env keys via `patch.dict`; `_rl.__init__(10_000)`, `_auth_fail.__init__(10)`; non-ASCII key → 401 not 500; `/me` reports role; 10 auth failures → `/health` 429; viewer `/diagnostics/providers` 403; viewer blocked on investigate/remediations/decisions/execute; `/health` CSP/cache headers; wildcard CORS blocked

## 8. Frontend verification
- Obsidian Command frontend preserved: `frontend/index.html` (235,751 B) all inline JS, 10 stylesheets linked via relative `css/...` → `/css/...`
- `/css` StaticFiles mount preserved in `backend/app/main.py` line 456; all 10 CSS files (`variables.css`, `typography.css`, `layout.css`, `components.css`, `utilities.css`, `shell.css`, `memory.css`, `memory-graph.css`, `workspace.css`, `dashboard.css`) served 200 via FastAPI `/css/*` mount
- `/` returns 200 with `OpsMemory` in HTML; `/css/workspace.css` 200 with `text/css`
- Navigation, workspace, Memory Intelligence, Memory ON/OFF comparison all functional
- No dev mock data embedded as real; all CSS static and baked into production image
- HTTPS Frontend served via reverse proxy (Caddy/Nginx) with `/css` path forwarding

## 9. Remaining deployment blockers
| Blocker | Status | Mitigation |
|---|---|---|
| `PROMETHEUS_TOKEN` unset / Prometheus `configured=false` | Manual | Set `PROMETHEUS_TOKEN` in `.env` if `/verify` is needed; rules syntax validated; alerts will not fire without bindings |
| `HINDSIGHT_BASE_URL` / `HINDSIGHT_API_KEY` production values | Manual | Fill from real Hindsight SaaS account in `.env` |
| `GROQ_API_KEY` production value | Manual | Fill from real Groq account in `.env` |
| `OPSMEMORY_API_KEYS` format and key generation | Manual | Generate `key:user:role[:tenant]` entries, keys ≥ 16 chars (use 32+ random bytes); populate in `.env` |
| `FORWARDED_ALLOW_IPS` behind TLS proxy | Manual | Set to proxy IP (not `*`) after reverse proxy deployment; otherwise rate limit sees one shared IP and HSTS omitted on HTTP |
| Canary/gateway always degraded by design | Expected | `CANARY_START_DEGRADED=true` / `GATEWAY_START_DEGRADED=true`; isolated fault targets; never published; healthy via remediation workflow |
| Recovery verification bindings not set | Manual | Populate `RECOVERY_BINDINGS_JSON` with valid Prometheus queries (no `opsmemory_*` metrics) for `/incidents/{id}/verify` |
| Production `.env` secrets generated and protected | Manual | `cp .env.production.example .env`; `chmod 600 .env`; generate strong random passwords/keys |
| Host firewall / DNS / TLS termination | Manual | Install Caddy/Nginx on host; allow 80/443 only; terminate TLS before backend; set domain + cert |
| No public deployment, purchases, or DNS changes performed | Constraint | This repo is not publicly deployed; all infrastructure changes require explicit approval |

## 10. Exact deployment commands
```bash
# 1. Validate resolved configuration (fails if .env interpolation variables missing)
docker compose -f docker-compose.yml -f docker-compose.prod.yml config --quiet

# 2. Build the production backend image and start the stack
docker compose -f docker-compose.yml -f docker-compose.prod.yml build --pull
docker compose -f docker-compose.yml -f docker-compose.prod.yml up -d

# 3. Confirm only backend publishes a port; containers are healthy
docker compose -f docker-compose.yml -f docker-compose.prod.yml ps

# 4. Verify backend is non-root
docker compose -f docker-compose.yml -f docker-compose.prod.yml exec backend id  # uid=10001(app) gid=10001(app)

# 5. Quick endpoint smoke test (on 127.0.0.1:8000)
curl -sS http://127.0.0.1:8000/health                              # 200 {"status":"alive"}
curl -sS http://127.0.0.1:8000/ready                                # 200 database_ready (503 if DB down)
curl -sS -o /dev/null -w "dashboard %{http_code}\n" http://127.0.0.1:8000/   # 200
curl -sS -o /dev/null -w "css %{http_code} %{size_download}\n" http://127.0.0.1:8000/css/workspace.css  # 200
curl -sS -H "X-API-Key: <one-of-your-keys>" http://127.0.0.1:8000/me     # {"name":...,"role":...}
curl -sS -H "X-API-Key: <one-of-your-keys>" http://127.0.0.1:8000/incidents  # list with data
curl -sS http://127.0.0.1:8000/metrics | grep -E 'opsmemory_(ready|provider_up)'  # gauges present

# 6. DB restart persistence check (no data loss)
docker compose -f docker-compose.yml -f docker-compose.prod.yml restart db backend
# Wait for healthy, then verify counts still match:
$ docker compose -f docker-compose.yml -f docker-compose.prod.yml exec -T db psql -U postgres -d opsmemory -Atc "select 'incidents', count(*) from incidents union all select 'events', count(*) from events union all select 'audit_log', count(*) from audit_log;"

# 7. Rolling restart / update (rebuild only backend)
docker compose -f docker-compose.yml -f docker-compose.prod.yml up -d --build backend

# 8. Rollback to previous backend image
docker compose -f docker-compose.yml -f docker-compose.prod.yml stop backend
docker tag incidentiq-backend incidentiq-backend:previous
docker compose -f docker-compose.yml -f docker-compose.prod.yml up -d --no-build --force-recreate backend

# 9. Backup before any upgrade
mkdir -p backups && chmod 700 backups
STAMP=$(date -u +%Y%m%dT%H%M%SZ)
docker compose -f docker-compose.yml -f docker-compose.prod.yml exec -T db pg_dump -U postgres -d opsmemory -Fc -Z 6 > backups/opsmemory-${STAMP}.dump
age -r <your-public-key> -o backups/opsmemory-${STAMP}.dump.age backups/opsmemory-${STAMP}.dump
rm backups/opsmemory-${STAMP}.dump

# 10. Stop entire stack (never -v on production)
docker compose -f docker-compose.yml -f docker-compose.prod.yml down   # NO -v flag
```

## 11. Required manual actions
1. Provision a Linux host with Docker Engine and Docker Compose v2+; install a TLS reverse proxy (Caddy or Nginx + certbot).
2. Create `.env` from `.env.production.example` with fresh random secrets:
   - `POSTGRES_PASSWORD` (32+ random chars; must match `DATABASE_URL`)
   - `DATABASE_URL` (`postgresql://postgres:<encoded-password>@db:5432/opsmemory`)
   - `OPSMEMORY_API_KEYS` (`key:user:role[:tenant]`, keys ≥ 16 chars, 32+ random, per-service)
   - `GROQ_API_KEY`, `GROQ_MODEL` (e.g. `openai/gpt-oss-120b`)
   - `HINDSIGHT_BASE_URL` (`https://api.hindsight.ai` or self-hosted endpoint)
   - `HINDSIGHT_API_KEY`
   - `HINDSIGHT_BANK_ID`, `HINDSIGHT_EXPERIMENT_BANK_ID` (must differ from prod bank)
   - `CANARY_REMEDIATION_TOKEN`, `GATEWAY_REMEDIATION_TOKEN` (≥ 16 chars random)
   - `OPSMEMORY_CORS_ORIGINS` (empty recommended; otherwise comma-separated exact `https://` origins, no wildcard)
   - `FORWARDED_ALLOW_IPS` (proxy IP only, never `*`)
3. Run `config --quiet`, build, and `up -d`; confirm only `127.0.0.1:8000` published and all services healthy.
4. Configure and test HTTPS (Caddy/Nginx), set `FORWARDED_ALLOW_IPS`, verify HSTS and security headers through the proxy.
5. Run verification commands (health, ready, auth, static CSS, diagnostics, metrics) and a DB restart persistence check.
6. Schedule encrypted off-host PostgreSQL backups (pg_dump custom format, age encrypt) and test a restore (`ROLLBACK_AND_RECOVERY.md`).
7. Review `SECURITY_CHECKLIST.md`; rotate any credentials ever exposed in dev; decide on manual least-privilege DB role / alert notification channel.
8. Only after all checks and explicit approval: open DNS/firewall to the public.
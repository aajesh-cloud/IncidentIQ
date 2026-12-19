# IncidentIQ Production Security Checklist

Use this checklist before exposing IncidentIQ publicly and after any configuration or dependency change.
Status column: **Verified** = exercised in this working tree/host during readiness testing; **Manual** = requires the
operator on the production host/account; **Residual** = accepted limitation to track.

## 1. Authentication and authorization

- [x] **Verified** — Every non-public route requires a valid `X-API-Key` (`auth`), compared with `secrets.compare_digest`
      over UTF-8 bytes (non-ASCII keys return 401, never 500). Invalid keys are rate-limited (default 10/min/IP).
      Public routes are only `/health`, `/ready`, `/metrics`, `/` and `/css/*`; `/docs`, `/redoc`, `/openapi.json` are 404 in production.
- [x] **Verified** — Role-based access control: `viewer` = read (`/me`, `/incidents*` GET, `/adapters`, `/audit` requires
      operator), `sre` = ingest/investigate/remediation request/approval/execute/diagnostics, `admin` = `/verify` and
      `/incidents/{id}/attest-canary-startup-cause`. Enforced by `require_operator` / `require_admin` dependencies and
      covered by unit tests (viewer gets 403 on operator/admin endpoints).
- [x] **Verified** — Production validation requires `OPSMEMORY_API_KEYS` entries in `key:user:role[:tenant]` format, keys
      at least 16 characters and not placeholders, valid roles, safe tenant identifiers.
- [x] **Verified** — Tenant context is set from the authenticated key (and request middleware) and every PostgreSQL query
      filters by `tenant_id`; `005_tenant_isolation.sql` isolates pre-existing rows under `legacy`.
- [ ] **Manual** — Issue unique keys per human/service, store them in a password manager, prefer `viewer` unless
      operator action is needed, and rotate keys on staff changes. Never reuse the example/dev keys in production.
- [ ] **Manual** — Set `OPSMEMORY_CORS_ORIGINS` only if a separate browser origin must call the API (explicit HTTPS
      origins, never `*`); same-origin UI requires no CORS entry.

## 2. Secrets and credentials

- [x] **Verified** — `.gitignore` excludes `.env`, `.env*` (except `*.example`), `*.pem`, `*.key`, `secrets/`,
      `credentials/`, backups and temp files. Only placeholder templates `.env.example` / `.env.production.example` are
      shareable. `.dockerignore` excludes `.env*`, keys, DB files, `.git` and local artifacts from the Docker build context.
- [x] **Verified** — No real secrets are committed or copied into the backend image; the frontend contains no API keys
      (users enter their key at runtime; it is not embedded in `index.html`/CSS). Error responses and logs never include
      API keys, DB URLs or provider keys; diagnostics redact provider errors to type names/status codes.
- [x] **Verified** — Production startup validation (`OPSMEMORY_ENV=production`) rejects missing/placeholder
      `POSTGRES_PASSWORD`, `DATABASE_URL`, `GROQ_API_KEY`, `HINDSIGHT_BASE_URL` (HTTPS only), `HINDSIGHT_API_KEY`, API keys,
      remediation tokens, and reports only variable names/reasons.
- [x] **Verified** — `.env` on the current dev host is Git-ignored (`git check-ignore` matches `.env`); its contents were
      not printed or committed during this task.
- [ ] **Manual** — On the production host: `chmod 600 .env`, owned by the deploy user; restrict SSH access; never paste
      `.env` into chat/tickets. Rotate any credentials that were shared during development or appear in local backups
      (`.env.backup-*` — delete old local backups after verification or store them encrypted).
- [ ] **Manual** — Set up secret-manager/env injection if your platform supports it (Docker secrets/SSM/Vault). Rotate
      `POSTGRES_PASSWORD` (and `DATABASE_URL`), Groq, Hindsight, remediation tokens and API keys on a schedule or incident.

## 3. Network exposure

- [x] **Verified** — `docker-compose.prod.yml` removes all published ports from `db` and `prometheus` (`ports: !reset []`);
      `canary` and `gateway` have no published ports in any compose file. Only `backend` publishes `127.0.0.1:8000` (loopback).
- [x] **Verified** — Hindsight is an external HTTPS API (`HINDSIGHT_BASE_URL` must be `https://` in production); no local
      memory-service port exists. PostgreSQL is reachable only on the project bridge network `appnet`.
- [x] **Verified** — Prometheus only scrapes internal service names; `/metrics` is reachable only on the internal network
      in production (it is unauthenticated by design and must never be published).
- [x] **Verified** — All services join the project-private bridge `appnet`. The network is not `internal: true` because the
      backend needs outbound HTTPS to Groq/Hindsight; no other service requires outbound access and none publish ports.
- [ ] **Manual** — Host firewall: deny all inbound except 80/443 (and restricted 22); never open 5432/5435/8000/8081/8082/9090
      to the internet. Run the backend behind a TLS reverse proxy (see deployment guide) and set `FORWARDED_ALLOW_IPS` to
      the proxy IP only (never `*`).
- [ ] **Manual** — If you replace the external Hindsight with self-hosted Hindsight, keep it on a private network with
      persistent storage and no published port; apply the same firewall/TLS rules.

## 4. Database protection and durability

- [x] **Verified** — Data lives in the named volume `pgdata`; backend is read-only/stateless; restarts and `down` (without
      `-v`) preserve incidents, events, approvals, experiments and audit rows. `down -v` / `docker volume rm` is forbidden on production.
- [x] **Verified** — Migrations are additive (`001`–`005`) and applied automatically only on a fresh volume. `003` adds
      hash-chained audit columns and append-only triggers; `004` adds append-only investigation experiments with triggers.
- [ ] **Manual** — Back up before every upgrade/migration using `pg_dump` custom format, encrypt, store off-host, and test
      restores (`ROLLBACK_AND_RECOVERY.md`). Schedule daily (or more frequent) backups with retention.
- [ ] **Manual / Residual** — The backend currently connects as the `postgres` superuser (single-role Compose default), so
      append-only triggers can be dropped by that role. Harden with `docs/AUDIT_DB_ROLES.sql` (`opsmemory_app`: no
      UPDATE/DELETE/TRUNCATE on `audit_log`) on a disposable copy first, then update the role password and `DATABASE_URL`
      together. Anchor the audit head hash outside the database if tamper evidence is a compliance requirement.
- [ ] **Manual** — Pre-005 rows keep `tenant_id='legacy'`; map them to a real tenant only through an approved migration.
      Never delete the PostgreSQL volume to resolve schema or tenancy issues.
- [ ] **Manual** — Restrict Docker socket access to administrators; set volume/storage alerts for disk usage and monitor
      `logs db` for authentication failures.

## 5. API and application security

- [x] **Verified** — Input validation: `POST /events` accepts 1–500 JSON event objects and normalizes/validates required
      fields, severity, lengths and redacts sensitive values in messages/metadata (`app/core/events.py`); decision reason
      is ≤ 1000 chars; remediation index/adaptor are bounded; DNA `max_results` is clamped to 1–50.
- [x] **Verified** — SQL injection: all PostgreSQL access in `backend/app/store_memory.py` uses parameterized queries and
      fixed SQL text; identifiers are never built from request input.
- [x] **Verified** — Rate limiting: sliding-window per-IP limits on requests and auth failures (returns 429 + `Retry-After`);
      applied after CORS/security middleware so error responses keep security headers. Single worker only — do not scale
      workers/replicas without externalizing the limiter.
- [x] **Verified** — Response headers on all responses (including 429/504/404): CSP `default-src 'self'`, `X-Frame-Options:
      DENY`, `X-Content-Type-Options: nosniff`, `Referrer-Policy: strict-origin-when-cross-origin`, `Permissions-Policy`,
      `Cache-Control: no-store` (except `/metrics`), `X-Request-ID`, and `Strict-Transport-Security` on HTTPS.
- [x] **Verified** — CORS: no `Access-Control-Allow-Origin` for unknown origins; only exact origins listed in
      `OPSMEMORY_CORS_ORIGINS` are echoed with `Vary: Origin`, without credentials. Wildcards and non-HTTPS origins are
      rejected in production validation.
- [x] **Verified** — Production API docs (`/docs`, `/redoc`, `/openapi.json`) return 404. Unexpected exceptions return generic
      JSON 500 (`internal server error`) with a logged error type/stack trace server-side; HTTP errors use fixed messages
      plus sanitized provider errors (no secrets).
- [x] **Verified** — Request timeout middleware (`OPSMEMORY_REQUEST_TIMEOUT_S`; prod overlay 180 s) returns 504 JSON;
      provider timeouts/retries are bounded (`GROQ_TIMEOUT_S`/`GROQ_MAX_RETRIES`, `HINDSIGHT_TIMEOUT`/`HINDSIGHT_MAX_RETRIES`).
- [x] **Verified** — Dev-only behaviour rejected in production: synthetic ingestion and demo adapter must be false;
      declarative adapter registry must be true; remediation adapters are hard-limited to the fixed internal
      `http://canary:8081` / `http://gateway:8082` endpoints with bearer tokens.
- [ ] **Manual** — Reverse proxy should enforce a request body size limit (e.g. 5 MB) and connection/TLS limits; keep
      `OPSMEMORY_RATE_LIMIT_PER_MIN` / `OPSMEMORY_AUTH_FAIL_LIMIT_PER_MIN` appropriate for expected traffic.
- [ ] **Manual** — Dependency review: this repo uses only `backend/requirements.txt` (FastAPI, uvicorn[standard], pydantic,
      hindsight-client, psycopg[binary,pool], httpx, prometheus-client). Rebuild with `--pull` and run your vulnerability
      scanner (`pip-audit`/Trivy) on a schedule; Python base, PostgreSQL and Prometheus images are pinned by digest in the
      prod overlay. No `pip-audit` was available in the local environment during readiness testing.

## 6. Container and host hardening

- [x] **Verified** — Backend image is multi-stage; runtime has no compilers/pip cache, runs as non-root uid/gid 10001 with
      a read-only root filesystem and `/tmp` tmpfs, `cap_drop: ALL`, `no-new-privileges`, healthcheck, and single-worker
      uvicorn with server header suppressed and access log replaced by structured app request logs.
- [x] **Verified** — Prod overlay sets `read_only`, `tmpfs: /tmp`, `cap_drop: [ALL]` / `no-new-privileges` for
      backend/canary/gateway; `no-new-privileges` and resource limits for db/prometheus; `restart: always`; bounded
      `json-file` logs (10 MB × 3); explicit CPU/memory limits; pinned digests for postgres, prometheus and python images.
- [x] **Verified** — `db` mounts migrations read-only and stores data only in the named volume; canary/gateway code is
      mounted read-only. No privileged containers, host network, or Docker socket mounts.
- [ ] **Manual** — Keep Docker Engine/Compose patched; restrict host access; enable host firewall and unattended security
      updates; monitor disk/log usage.

## 7. Provider and operational security

- [x] **Verified** — Real Groq/Hindsight credentials are read only from environment variables; diagnostics report masked
      status; no secrets are returned by API endpoints (`/diagnostics/providers` returns error type names/HTTP status only).
- [x] **Verified** — Outbound provider endpoints must be HTTPS in production; degraded provider states surface as errors and
      Prometheus gauges/alerts, without fabricated results or crash loops.
- [ ] **Manual** — Configure alert delivery (Alertmanager/email/webhook) for `IncidentIQDatabaseUnavailable`,
      `IncidentIQProviderUnavailable`, `IncidentIQHigh5xxRate`; `/metrics` and Prometheus remain internal-only.
- [ ] **Manual** — Review logs for sensitive request payloads: request logging intentionally omits headers/bodies/query
      strings, but application errors may include sanitized provider messages. Do not enable debug logging with secrets.

## 8. Pre-go-live sign-off

- [ ] `docker compose -f docker-compose.yml -f docker-compose.prod.yml config --quiet` succeeds with production `.env`.
- [ ] `docker compose ... ps` shows all services healthy; only backend exposes `127.0.0.1:8000`.
- [ ] `curl /health` 200, `/ready` 200, `/` 200 with CSS 200, `/docs` 404, `/incidents` 401 without key.
- [ ] `/diagnostics/providers` with an operator key reports database connected, Groq and Hindsight connected (or accepted degraded).
- [ ] DB persistence verified across `restart db backend` (counts unchanged).
- [ ] TLS certificate valid, HTTP redirects to HTTPS, HSTS present, proxy trust configured (`FORWARDED_ALLOW_IPS`).
- [ ] Backup job runs and a restore was tested; `.env` is `chmod 600` and excluded from Git and images.
- [ ] Production secrets differ from development values; incident response/rotation owner assigned.

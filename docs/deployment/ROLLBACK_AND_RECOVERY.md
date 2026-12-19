# IncidentIQ Rollback and Recovery Runbook

Scope: the production stack started with
`docker compose -f docker-compose.yml -f docker-compose.prod.yml ...` on a single Docker host, plus the external
providers (Groq, Hindsight, Prometheus bindings). For brevity below:

```bash
export COMPOSE="docker compose -f docker-compose.yml -f docker-compose.prod.yml"
```

Golden rules:

- **Never run `docker compose down -v`, `docker volume rm`, `docker system prune --volumes`, or delete the `pgdata`
  volume** to resolve an incident. That destroys incident history and the audit chain.
- Take a backup before any migration, upgrade or restore.
- The database is the source of truth; Prometheus `promdata` is monitoring history only and may be rebuilt.
- Rollback of application code and rollback of database schema are separate decisions. Prefer fixing forward with additive
  migrations; a binary rollback after a schema migration requires a matching pre-migration database backup.

---

## 1. What persists where

| Data | Location | Restart-safe | Backup needed |
|---|---|---|---|
| Incidents, events, approvals, experiments, audit log | Named volume `<project>_pgdata` mounted at `/var/lib/postgresql/data` | Yes (restart, `down` without `-v`, host reboot) | Yes — `pg_dump` custom format, encrypted, off-host |
| Prometheus TSDB (metrics history) | Named volume `<project>_promdata` at `/prometheus` | Yes | Optional (not business data; retention `PROMETHEUS_RETENTION`, default 15d) |
| Hindsight memories | External Hindsight service/bank (`HINDSIGHT_BANK_ID`) | Provider-managed | Provider export/backup or re-retention from source incidents; not stored on this host |
| Application config/secrets | Host `./.env` (chmod 600, Git-ignored) | Yes | Store securely in a secret manager; never commit |
| Backend image / frontend | Built image `incidentiq-backend` from repo | Rebuildable from tagged revision | Keep previous image or git tag |

Project name defaults to the directory name (e.g. `incidentiq`), so volumes are typically
`incidentiq_pgdata` / `incidentiq_promdata`. Confirm with `docker volume ls`.

---

## 2. Backup procedure (before every change, and on a schedule)

### One-off backup

```bash
mkdir -p backups && chmod 700 backups
STAMP=$(date -u +%Y%m%dT%H%M%SZ)
$COMPOSE exec -T db pg_dump -U postgres -d opsmemory -Fc -Z 6 > "backups/opsmemory-${STAMP}.dump"
# Verify the archive is readable and record its checksum
$COMPOSE exec -T db pg_restore --list < "backups/opsmemory-${STAMP}.dump" > /dev/null && echo "backup OK"
sha256sum "backups/opsmemory-${STAMP}.dump" > "backups/opsmemory-${STAMP}.dump.sha256"
```

`-Fc` (custom format) includes schema, data, sequences, indexes and triggers in one compressed archive. The dump contains
all tenant data: treat it as confidential and encrypt it at rest/off-host, for example:

```bash
age -r <your-public-key> -o "backups/opsmemory-${STAMP}.dump.age" "backups/opsmemory-${STAMP}.dump"
```

### Daily schedule (host cron example)

```cron
# mktemp-safe backup with 14-day local retention; copy/upload encrypted dump off-host in the same script
15 2 * * * cd /opt/IncidentIQ && COMPOSE="docker compose -f docker-compose.yml -f docker-compose.prod.yml" && STAMP=$(date -u +%Y%m%dT%H%M%SZ) && $COMPOSE exec -T db pg_dump -U postgres -d opsmemory -Fc -Z 6 > backups/opsmemory-$STAMP.dump && age -r "$AGE_RECIPIENT" -o backups/opsmemory-$STAMP.dump.age backups/opsmemory-$STAMP.dump && rm backups/opsmemory-$STAMP.dump && find backups -name 'opsmemory-*.dump.age' -mtime +14 -delete
```

Also save the current deployment metadata before upgrades:
`git rev-parse HEAD`, `docker image ls incidentiq-backend`, and the rendered config (`docker compose ... config > /root/incidentiq-config-${STAMP}.yml`, contains secrets — store securely, do not commit).

**RPO** = backup interval (daily default; reduce interval for lower RPO). **RTO** ≈ minutes to rebuild/start the stack and
restore the dump — exercise a restore periodically so it is measured, not assumed.

---

## 3. Restore procedure

Stop the backend first so it cannot write during restore:
`$COMPOSE stop backend`.

### 3.1 Recommended: restore into a new database, verify, then switch

Non-destructive to the current database:

```bash
BACKUP=backups/opsmemory-YYYYMMDDTHHMMSSZ.dump   # or decrypt .age first

# 1. Create a fresh database inside the running PostgreSQL container
$COMPOSE exec -T db psql -U postgres -d postgres -v ON_ERROR_STOP=1 -c "DROP DATABASE IF EXISTS opsmemory_restore;"
$COMPOSE exec -T db psql -U postgres -d postgres -v ON_ERROR_STOP=1 -c "CREATE DATABASE opsmemory_restore;"

# 2. Restore schema+data (pg_restore reads the archive from stdin; --exit-on-error stops on any failure)
$COMPOSE exec -T db pg_restore -U postgres -d opsmemory_restore --no-owner --exit-on-error < "$BACKUP"

# 3. Validate before switching
$COMPOSE exec -T db psql -U postgres -d opsmemory_restore -Atc \
  "select 'incidents', count(*) from incidents union all select 'events', count(*) from events union all select 'audit_log', count(*) from audit_log union all select 'investigation_experiments', count(*) from investigation_experiments;"
$COMPOSE exec -T db psql -U postgres -d opsmemory_restore -Atc "\dt"
```

Then point the backend at the restored database by updating `DATABASE_URL` in `.env` (database name
`/opsmemory_restore`; keep host `db:5432`, user, password and URL-encoding unchanged) and start it:
`$COMPOSE up -d backend`. Run `/ready`, `/health`, `/incidents` with an API key and `/diagnostics/providers`. After you
confirm the restored data is correct, keep the old database until a later maintenance window, or schedule a rename swap
(stop backend, `ALTER DATABASE opsmemory RENAME TO opsmemory_old; ALTER DATABASE opsmemory_restore RENAME TO opsmemory;`,
revert `DATABASE_URL`, start backend).

### 3.2 In-place restore (destructive — last resort, maintenance window)

Only when you accept overwriting the live database (take a current backup first!):

```bash
$COMPOSE stop backend
$COMPOSE exec -T db psql -U postgres -d postgres -v ON_ERROR_STOP=1 -c "DROP DATABASE opsmemory;"
$COMPOSE exec -T db psql -U postgres -d postgres -v ON_ERROR_STOP=1 -c "CREATE DATABASE opsmemory;"
$COMPOSE exec -T db pg_restore -U postgres -d opsmemory --no-owner --exit-on-error < "$BACKUP"
$COMPOSE start backend
```

The PostgreSQL init scripts (`/docker-entrypoint-initdb.d`) do **not** run for an existing data directory; if you
recover onto a brand-new empty volume, PostgreSQL applies `db/migrations/*.sql` automatically when the container first
starts. If a restored dump is older than the current schema, apply newer additive migrations afterwards with
`psql -v ON_ERROR_STOP=1 < db/migrations/<file>.sql`.

### 3.3 Audit-chain verification after restore

```bash
# Inside the backend container / repo tooling (read-only check)
python scripts/verify_audit_chain.py    # requires its usual env; never modifies rows
```

Legacy rows with `seq IS NULL` are intentionally outside the hash chain; confirm the expected `count_mismatch` count for
legacy rows before assuming tampering. Do not run `db/rollback/003_audit_chain.down.sql` on production: it drops audit
chain columns/triggers and is archived only for disposable/disposable-copy use.

### 3.4 Hindsight recovery

Incident records in PostgreSQL are the source of truth. If the external Hindsight bank is lost, restore it from the
provider's backup/export if available; otherwise memories can be re-retained from resolved incidents through the normal
verification flow (never fabricate memories or mark unverified hypotheses as verified).

---

## 4. Application rollback (no schema change)

Keep the previous backend image or Git revision before deploying:

```bash
# Before deploying an update
docker tag incidentiq-backend incidentiq-backend:previous
# or record the git commit (docker compose build tags incidentiq-backend from the compose project name)

# Rollback to the previous image
$COMPOSE stop backend
docker tag incidentiq-backend:previous incidentiq-backend
$COMPOSE up -d --no-build --force-recreate backend
$COMPOSE ps
curl -sS http://127.0.0.1:8000/health && curl -sS http://127.0.0.1:8000/ready
```

Alternatively check out the previous Git revision and run
`$COMPOSE up -d --build backend`. A code rollback is safe only if no incompatible schema migration was applied. All
migrations here (`001`–`005`) are additive, but an older application that predates `005` does not filter or populate
`tenant_id` the same way; if you must roll back across a schema boundary, restore the matching pre-migration database
backup from section 3 instead of running an old binary against a newer schema.

### Compose/config rollback

Revert `docker-compose.yml`, `docker-compose.prod.yml`, `prometheus.yml`, `prometheus-rules.yml` and `.env` to the
previous known-good versions, validate with `$COMPOSE config --quiet`, then `$COMPOSE up -d --remove-orphans`.
Migrations/database are untouched by Compose config changes.

---

## 5. Service recovery playbooks

### 5.1 Backend unhealthy / restart loop

1. `$COMPOSE ps` and `$COMPOSE logs --tail=200 backend`.
2. `Invalid production configuration: ...` → fix `.env` (missing/placeholder secret, dev flag true, non-HTTPS Hindsight URL,
   weak API key, wildcard CORS). This is fail-closed by design; do not disable validation.
3. `not ready`/503 on `/ready` → check `db` health (`$COMPOSE ps db`, `logs db`). Verify `DATABASE_URL` credentials and
   that the DB is not out of disk. The psycopg pool reconnects automatically once PostgreSQL is reachable.
4. Port conflict on 8000 → set `BACKEND_HOST_PORT` or stop the conflicting service; reverse proxy should point at the
   chosen loopback port.
5. If the image is bad, roll back the backend image (section 4). Do not delete volumes.

### 5.2 PostgreSQL unhealthy / corrupted

1. `$COMPOSE logs --tail=200 db`; common causes: disk full (free space / extend volume), OOM (respect the 512 MB limit or
   increase it deliberately), dirty shutdown (PostgreSQL usually self-recovers WAL replay).
2. If it will not start, **stop all writers** (`$COMPOSE stop backend`), copy the volume data directory for forensics, then
   restore the latest verified dump into a fresh volume/database (section 3).
3. Never delete `pgdata` without a verified backup. If the password in `.env` was changed after initialization, PostgreSQL
   still uses the old role password; align with `ALTER ROLE postgres PASSWORD '...'` rather than re-initializing.

### 5.3 Prometheus down / metrics gap

- Monitoring is not on the request path: the API keeps serving; `/incidents/{id}/verify` fails closed (503/409) until
  Prometheus and valid `RECOVERY_BINDINGS_JSON` are available.
- Restart with `$COMPOSE restart prometheus`; check `$COMPOSE logs --tail=100 prometheus`. `promdata` persists in a named
  volume. If lost, recreate the volume (metrics history is not business data) and restart; config/rules are validated with
  `promtool check config` (see readiness report).
- Validate config syntax on the host:
  `docker run --rm --entrypoint promtool -v "$PWD/prometheus.yml:/etc/prometheus/prometheus.yml:ro" -v "$PWD/prometheus-rules.yml:/etc/prometheus/rules.yml:ro" <prometheus-image> check config /etc/prometheus/prometheus.yml`.

### 5.4 Canary / gateway

- Both are isolated fault targets that start **degraded by design** (`CANARY_START_DEGRADED=true`,
  `GATEWAY_START_DEGRADED=true`). Healthy containment matters more than their "healthy" state; they are never published.
- Restarting the container restores the deliberate degraded test state, not production health:
  `$COMPOSE restart canary` / `$COMPOSE restart gateway`.
- Real remediation should go through the approval workflow (`/incidents/{id}/remediations` → approve → execute) using the
  internal bearer token. If a remediation call fails, the incident remains unresolved and can be retried; audit entries
  record every attempt. Do not edit tokens to bypass the workflow.

### 5.5 Provider outage (Groq / Hindsight)

| Provider | Symptom | Behaviour | Action |
|---|---|---|---|
| Groq | diagnostics `groq.connected=false`; investigate returns 502 `LLM provider error`; `opsmemory_provider_up{provider="groq"}=0`; rule `IncidentIQProviderUnavailable` | No fabricated investigation saved; retries on 429/5xx/network up to `GROQ_MAX_RETRIES` with backoff; timeout `GROQ_TIMEOUT_S` | Check outbound HTTPS/DNS, key validity/quota, model name; wait for provider recovery or switch `GROQ_MODEL`/rotate key in `.env` and recreate backend; re-run investigation when healthy. |
| Hindsight | diagnostics `hindsight.connected=false`; `memory_error`/503 on memory endpoints; `opsmemory_provider_up{provider="hindsight"}=0` | Investigation can still run with `use_memory=false` or records `memory_error`; no fake memories; local DNA matches still returned with `memory_error` | Check `HINDSIGHT_BASE_URL` (https), key, bank id, provider status. Restore provider/rotate key and recreate backend; re-run memory operations. |
| PostgreSQL | `/ready` 503; pool gauges fall; backend 5xx | Fail-closed: no in-memory fallback | Recover DB (5.2); backend reconnects automatically via pool. |

`/diagnostics/providers` (sre/admin key) updates the provider gauges on demand and reports only sanitized statuses.

### 5.6 Host reboot / disk pressure

- Compose services use `restart: always`; after reboot wait for `db` healthy, then backend starts automatically.
- `docker compose ... logs` are bounded (10 MB × 3 per container). Prune old backups per retention; expand disk or
  configure Docker data-root on a larger volume before it fills. A full disk can corrupt PostgreSQL; treat it as an incident.

---

## 6. Recovery verification checklist

After any restore/rollback:

- [ ] `$COMPOSE ps` shows db/prometheus/backend/canary/gateway healthy.
- [ ] `GET /health` → 200; `GET /ready` → 200 `database_ready`.
- [ ] `GET /` → 200 and `/css/workspace.css` → 200 (Obsidian Command styling loads).
- [ ] `GET /incidents` with a valid API key returns expected pre-incident data; counts match backup expectations.
- [ ] `POST /events` with a single test event works; `/diagnostics/providers` reports database/Groq/Hindsight states honestly.
- [ ] `GET /metrics` shows `opsmemory_ready 1`, provider gauges, increasing HTTP counters.
- [ ] Restart `db` + `backend` once more and confirm the data survives (`pgdata` volume intact).
- [ ] Audit chain verifier output reviewed; document any expected legacy `seq IS NULL` rows.
- [ ] Record RTO/RPO actually achieved and update this runbook if steps differed.

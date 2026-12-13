# Backup and restore

**PostgreSQL is the only state you must back up.** Everything else can be rebuilt:

| State | Where | Back up? |
|---|---|---|
| Usage, ratings, prices, configuration, savings register, audit log, keys (digests) | PostgreSQL | **Yes** |
| Budget spend counters | Valkey | No: `llm-finops rebuild-spend-counters` recomputes them |
| Undelivered usage events | Edge guard spool volume | No: transient; replayed within minutes |
| Gateway credential snapshot | Edge guard spool volume | No: refetched from the control plane |
| Secrets (`.env` or the Kubernetes Secret) | Your secret store | **Yes, separately** |

## Back up (Compose)

A logical dump, daily, kept off the host:

```bash
docker compose exec -T timescaledb \
  pg_dump -U "$POSTGRES_USER" -d "$POSTGRES_DB" -Fc --no-owner \
  > "llm-finops-$(date -u +%Y%m%dT%H%MZ).dump"
```

Copy the file to object storage with versioning and encryption. For a recovery point
better than a day, use continuous archiving (pgBackRest or WAL-G) or your managed
database's point-in-time recovery.

## Restore (Compose)

```bash
docker compose stop control-plane worker gateway-edge-guard web-ui
docker compose exec -T timescaledb dropdb -U "$POSTGRES_USER" "$POSTGRES_DB"
docker compose exec -T timescaledb createdb -U "$POSTGRES_USER" "$POSTGRES_DB"
```

With TimescaleDB, wrap the restore so hypertables and continuous aggregates come back
intact:

```bash
docker compose exec -T timescaledb psql -U "$POSTGRES_USER" -d "$POSTGRES_DB" \
  -c "CREATE EXTENSION IF NOT EXISTS timescaledb; SELECT timescaledb_pre_restore();"
docker compose exec -T timescaledb pg_restore -U "$POSTGRES_USER" -d "$POSTGRES_DB" --no-owner \
  < llm-finops-<timestamp>.dump
docker compose exec -T timescaledb psql -U "$POSTGRES_USER" -d "$POSTGRES_DB" \
  -c "SELECT timescaledb_post_restore();"
```

With plain PostgreSQL, only the `pg_restore` line is needed. Then:

```bash
docker compose run --rm migrate               # re-creates the app role and grants; applies newer migrations
docker compose up -d
docker compose exec control-plane llm-finops rebuild-spend-counters
```

The `migrate` step matters: roles are not in the dump (`--no-owner`), and the
application role must stay a non-superuser so row-level security applies.

## Test the restore

Restore into a scratch database every quarter and check that the CFO dashboard for the
last closed month matches the figure you reported. A backup you have not restored is
not a backup.

## Kubernetes

Use your database operator's or provider's backup (CloudNativePG `ScheduledBackup`,
RDS/Cloud SQL automated backups with point-in-time recovery). After a restore, upgrade
the release (`helm upgrade`) so the migration hook re-applies roles and grants, then
run `llm-finops rebuild-spend-counters` in a control-plane pod.

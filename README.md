# FactoryEdge prototype

Prototype of the part 1 design (*FactoryEdge: Distributed Production Monitoring Platform*).
It runs as a Docker Compose stack: a central database, one edge database per factory, a seed job,
and an API that also serves a small web front end.

## Overview

![How the factories, lines and data connect](docs/factory-diagram.png)

Blue arrows carry counts and stoppages up to head office; grey dashed arrows carry master data back down to each edge node.

## Run it

```bash
cd prototype
docker compose up -d --build        # builds the app, starts 3 databases, seeds ~460k mock events
open http://localhost:8000          # sign in with a demo account
```

Reset everything: `docker compose down -v`.

## What is in the box

| Part | Where | Notes |
|---|---|---|
| Central database (CockroachDB in the design) | `db/central/init.sql`, port 5440 | PostgreSQL 17 here. Master data, `daily_count` (one row per sensor per day), stoppage copies, sync state, users, audit log |
| Edge databases (one per factory) | `db/edge/init.sql`, ports 5441 (F-A), 5442 (F-B) | `daily_count` (one row per sensor per local day, updated in place, with a dirty flag), `sensor_status` (last sequence number, status), stoppages, outbox for stoppage changes |
| Sync worker | `backend/app/sync.py` | Sends dirty daily rows as absolute values; the centre keeps a row only if the incoming sequence is newer. Stoppages go through an ordered outbox; the edge deletes only acknowledged rows. Master data is pushed back down by version |
| API | `backend/app/main.py` | FastAPI. Routes by `factory_id` to the edge DB; role and scope checks |
| Mock data | `backend/app/seed.py` | 2 factories, 7 lines, 30 days of events; cable chain and bottling chain |
| Front end | `frontend/` | Vanilla JS, four role start screens |

The three database connection strings can be changed through environment variables (see `docker-compose.yml`).

## Scenarios (read and modify)

1. **Line operator** (one account per line, e.g. `op-al2`; pick the factory and line at sign-in): live count, average rate today, a 30-day history of daily units, line description and dependencies.
   Logs a stoppage (edge write, queued for sync) and closes it.
2. **Plant manager** (`mgr-a`): changes alert thresholds. Saves go to the centre with an optimistic
   version check; a stale save returns 409. The edge receives the change on the next sync.
3. **Company analyst** (`analyst`): cross-factory report over a date range, optional product filter.
   Shows each factory's last sync time and lag.
4. **Administrator** (`admin`): sync health per factory, simulate a link outage, force a sync, audit log.

## Feedback from the part 1 review

- **Line description and process dependencies.** `production_line.description` explains each line's role.
  `line_dependency` records which lines a line needs (e.g. cable assembly needs copper drawing and
  insulation). The operator view shows "Depends on" and "Feeds into".
- **One row, updated in place.** There are no per-item count rows. Each sensor has one `daily_count` row
  per local day: the units counted so far, the first and last count times, and the sequence number of the
  last count. Every count increases that row, and the timestamp is moved forward. A heartbeat only updates
  `sensor_status.last_seen_at`. Duplicates are rejected by a per-sensor sequence number, so a retry changes nothing.

## Quick checks

```bash
H='X-User-Id: admin'; B=http://localhost:8000
curl -s $B/api/admin/sync -H "$H"                                   # sync health
curl -s -X POST $B/api/admin/edges/F-B/link -H "$H" -H 'Content-Type: application/json' -d '{"up":false}'  # simulate outage
curl -s -X POST $B/api/admin/edges/F-B/link -H "$H" -H 'Content-Type: application/json' -d '{"up":true}'   # restore
```

## Known gaps (deliberate, for the prototype)

- **Authentication.** Sign-in is a demo account picker with no password or MFA. Access checks run in the API
  only; the row-level security policies in the design are not implemented.
- **Central replication.** The central cluster is one PostgreSQL instance, not a 3-replica CockroachDB
  cluster with quorum writes. Replication shown here is edge-to-centre lazy sync and centre-to-edge
  master-data push.
- **Partitioning.** Factory-level fragments are separate databases (one per edge). With one row per sensor
  per day, the centre no longer needs monthly partitions.
- **Lost detail.** Per-item timestamps are gone. The operator's 10-minute chart became a 30-day history of
  daily totals, and "rate" is an average since the first count today. Threshold alerts (rate below the
  limit for N minutes) cannot be evaluated from daily totals, so they are stored but not checked.
- **Alerts.** Thresholds are stored and editable, but no alert is raised and no SMS is sent.
- **Live data.** A simulator generates counts every second while the API runs (`SIMULATE_LIVE=0` turns it off).
- **Edge write ordering.** Edge writes take a per-factory lock so writes and stoppage outbox entries
  commit in order. This is a single-process lock, not a distributed one.

## Sources and reused components

- FastAPI (MIT), psycopg 3 (LGPL-3.0), PostgreSQL 17 (PostgreSQL licence), Docker `postgres:17` image.
- Patterns from the part 1 document: outbox sync with idempotent batches (Kleppmann 2017), G-counter
  idea (Shapiro et al. 2011). The code is written for this project; no third-party functions were copied.

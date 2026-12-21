"""Edge-to-centre sync worker (design section 3.4).

Upward, counts: each edge row in daily_count holds the current absolute value for one sensor and
one local day. A row marked dirty is sent with its units and last_seq. The centre keeps the row
only if the incoming last_seq is newer, so repeats and retries change nothing. The edge clears the
dirty flag only if the row has not changed since it was sent.

Upward, stoppages: changes are queued in the outbox in order. The centre acknowledges the highest
sequence number it has stored, and the edge deletes only the rows up to that number.

Downward: master data (factories, products, lines, dependencies, sensors) is copied from the centre
to each edge, and a row is overwritten only when the centre's version is newer.
"""
import logging
import threading
import time
from datetime import datetime, timezone

from . import db

log = logging.getLogger("sync")
BATCH_SIZE = 1000          # maximum rows per batch
SYNC_INTERVAL_S = 5        # sync cycle period

# Simulated network link per factory. False = the edge cannot reach the centre (outage demo).
LINK_UP = {fid: True for fid in db.EDGE_DSNS}


def push_counts(factory_id: str) -> int:
    """Send dirty daily_count rows to the centre. Returns the number of rows sent."""
    with db.edge(factory_id) as e:
        rows = e.execute(
            """SELECT sensor_id, line_id, day, units, first_count_at, last_count_at, last_seq
               FROM daily_count WHERE dirty ORDER BY day, sensor_id LIMIT %s""",
            (BATCH_SIZE,),
        ).fetchall()
    if not rows:
        return 0

    with db.central() as c:
        for r in rows:
            c.execute(
                """INSERT INTO daily_count (factory_id, sensor_id, line_id, day, units,
                                            first_count_at, last_count_at, last_seq, synced_at)
                   VALUES (%s, %s, %s, %s, %s, %s, %s, %s, now())
                   ON CONFLICT (factory_id, sensor_id, day) DO UPDATE SET
                     units = EXCLUDED.units, first_count_at = EXCLUDED.first_count_at,
                     last_count_at = EXCLUDED.last_count_at, last_seq = EXCLUDED.last_seq,
                     synced_at = now()
                   WHERE daily_count.last_seq < EXCLUDED.last_seq""",
                (factory_id, r["sensor_id"], r["line_id"], r["day"], r["units"],
                 r["first_count_at"], r["last_count_at"], r["last_seq"]),
            )

    with db.edge(factory_id) as e:
        for r in rows:
            # Clear dirty only if nothing changed since we read the row.
            e.execute(
                "UPDATE daily_count SET dirty = false WHERE sensor_id = %s AND day = %s AND last_seq = %s",
                (r["sensor_id"], r["day"], r["last_seq"]),
            )
    return len(rows)


def push_stoppages(factory_id: str) -> int:
    """Send one batch of queued stoppage changes. Returns the number of rows acknowledged."""
    edge_id = db.EDGE_IDS[factory_id]
    with db.central() as c:
        row = c.execute("SELECT last_seq FROM sync_state WHERE edge_id = %s", (edge_id,)).fetchone()
        acked = row["last_seq"] if row else 0

    with db.edge(factory_id) as e:
        batch = e.execute(
            "SELECT seq, payload FROM outbox WHERE seq > %s ORDER BY seq LIMIT %s",
            (acked, BATCH_SIZE),
        ).fetchall()
    if not batch:
        return 0

    with db.central() as c:
        for item in batch:
            p = item["payload"]
            # Stoppages are created at the edge, so the centre copies them and updates the end time.
            c.execute(
                """INSERT INTO stoppage (stoppage_id, factory_id, line_id, started_at, ended_at, reason_code)
                   VALUES (%s, %s, %s, %s, %s, %s)
                   ON CONFLICT (stoppage_id) DO UPDATE SET ended_at = EXCLUDED.ended_at,
                                                           reason_code = EXCLUDED.reason_code""",
                (p["stoppage_id"], factory_id, p["line_id"], p["started_at"], p["ended_at"], p["reason_code"]),
            )
        high = batch[-1]["seq"]  # the edge writes under a lock, so seq order matches commit order
        c.execute(
            """INSERT INTO sync_state (edge_id, factory_id, last_seq, last_synced_at)
               VALUES (%s, %s, %s, now())
               ON CONFLICT (edge_id) DO UPDATE SET last_seq = EXCLUDED.last_seq,
                                                   last_synced_at = EXCLUDED.last_synced_at""",
            (edge_id, factory_id, high),
        )

    with db.edge(factory_id) as e:
        e.execute("DELETE FROM outbox WHERE seq <= %s", (high,))
    return len(batch)


def pull_master_data(factory_id: str) -> None:
    """Copy master data from the centre to the edge. Newer versions overwrite older ones only."""
    with db.central() as c:
        factory = c.execute("SELECT * FROM factory WHERE factory_id = %s", (factory_id,)).fetchone()
        products = c.execute("SELECT * FROM product").fetchall()
        lines = c.execute("SELECT * FROM production_line WHERE factory_id = %s", (factory_id,)).fetchall()
        deps = c.execute(
            """SELECT d.* FROM line_dependency d
               JOIN production_line l ON l.line_id = d.line_id WHERE l.factory_id = %s""",
            (factory_id,),
        ).fetchall()
        sensors = c.execute("SELECT * FROM sensor WHERE factory_id = %s", (factory_id,)).fetchall()

    with db.edge(factory_id) as e:
        e.execute(
            """INSERT INTO factory VALUES (%(factory_id)s, %(name)s, %(country)s, %(time_zone)s, %(daily_target)s)
               ON CONFLICT (factory_id) DO UPDATE SET name = EXCLUDED.name, daily_target = EXCLUDED.daily_target""",
            factory,
        )
        for p in products:
            e.execute(
                """INSERT INTO product VALUES (%(product_code)s, %(description)s, %(unit)s)
                   ON CONFLICT (product_code) DO NOTHING""",
                p,
            )
        for l in lines:
            e.execute(
                """INSERT INTO production_line (line_id, factory_id, name, description, product_code,
                                                alert_threshold_per_min, alert_hold_minutes, version, updated_at)
                   VALUES (%(line_id)s, %(factory_id)s, %(name)s, %(description)s, %(product_code)s,
                           %(alert_threshold_per_min)s, %(alert_hold_minutes)s, %(version)s, %(updated_at)s)
                   ON CONFLICT (line_id) DO UPDATE SET
                     name = EXCLUDED.name, description = EXCLUDED.description, product_code = EXCLUDED.product_code,
                     alert_threshold_per_min = EXCLUDED.alert_threshold_per_min,
                     alert_hold_minutes = EXCLUDED.alert_hold_minutes,
                     version = EXCLUDED.version, updated_at = EXCLUDED.updated_at
                   WHERE production_line.version < EXCLUDED.version""",
                l,
            )
        for d in deps:
            e.execute(
                """INSERT INTO line_dependency VALUES (%(line_id)s, %(depends_on_line_id)s, %(note)s)
                   ON CONFLICT (line_id, depends_on_line_id) DO UPDATE SET note = EXCLUDED.note""",
                d,
            )
        for s in sensors:
            e.execute(
                """INSERT INTO sensor VALUES (%(sensor_id)s, %(factory_id)s, %(line_id)s, %(machine_type)s)
                   ON CONFLICT (sensor_id) DO UPDATE SET line_id = EXCLUDED.line_id,
                                                         machine_type = EXCLUDED.machine_type""",
                s,
            )


def sync_once(factory_id: str) -> None:
    """One sync cycle for a factory. Skipped while the simulated link is down."""
    if not LINK_UP.get(factory_id, False):
        return
    while push_counts(factory_id) == BATCH_SIZE:
        pass  # drain a backlog in full batches
    while push_stoppages(factory_id) == BATCH_SIZE:
        pass
    pull_master_data(factory_id)
    mark_synced(factory_id)


def mark_synced(factory_id: str) -> None:
    """Record a successful sync cycle, even when nothing needed sending, so the lag shows real contact."""
    with db.central() as c:
        c.execute(
            """INSERT INTO sync_state (edge_id, factory_id, last_seq, last_synced_at)
               VALUES (%s, %s, 0, now())
               ON CONFLICT (edge_id) DO UPDATE SET last_synced_at = now()""",
            (db.EDGE_IDS[factory_id], factory_id),
        )


def sync_status() -> list[dict]:
    """Per-edge health: rows waiting to sync, last successful sync, and lag in seconds."""
    rows = []
    now = datetime.now(timezone.utc)
    with db.central() as c:
        states = {r["edge_id"]: r for r in c.execute("SELECT * FROM sync_state").fetchall()}
    for factory_id, edge_id in db.EDGE_IDS.items():
        with db.edge(factory_id) as e:
            pending = e.execute(
                """SELECT (SELECT count(*) FROM daily_count WHERE dirty)
                        + (SELECT count(*) FROM outbox) AS n"""
            ).fetchone()["n"]
        state = states.get(edge_id)
        last = state["last_synced_at"] if state else None
        rows.append({
            "factory_id": factory_id,
            "edge_id": edge_id,
            "link_up": LINK_UP.get(factory_id, False),
            "pending_rows": pending,
            "last_synced_at": last.isoformat() if last else None,
            "lag_seconds": round((now - last).total_seconds()) if last else None,
        })
    return rows


def _loop() -> None:
    while True:
        for factory_id in db.EDGE_DSNS:
            try:
                sync_once(factory_id)
            except Exception:  # keep the worker alive; unsent rows stay on the edge until the next cycle
                log.exception("sync failed for %s", factory_id)
        time.sleep(SYNC_INTERVAL_S)


def start_background_worker() -> None:
    threading.Thread(target=_loop, name="sync-worker", daemon=True).start()

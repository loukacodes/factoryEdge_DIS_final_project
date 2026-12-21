"""Mock data generator for the FactoryEdge prototype.

Run once after the databases start: `python -m app.seed`. It is idempotent (it does nothing if
the central database already has factories).

What it creates:
  * 2 factories, each with its own edge database, and 7 production lines in total.
  * Factory A has a cable chain: copper drawing -> insulation -> cable assembly -> coil packing.
    Line descriptions explain the dependencies (feedback from the part 1 review).
  * 30 days of counts stored as one row per sensor per local day on each edge, then synced
    to the central database (the real replication path).
  * Stoppages, sensors, users with roles and factory/line scope.
"""
import random
import uuid
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from psycopg.types.json import Jsonb

from . import db, sync

SEED = 42
DAYS = 30
SHIFT_START_H, SHIFT_END_H = 6, 22   # production hours, local time

FACTORIES = [
    {"factory_id": "F-A", "name": "Factory A - Lahti", "country": "FI", "time_zone": "Europe/Helsinki", "daily_target": 9000},
    {"factory_id": "F-B", "name": "Factory B - Kouvola", "country": "FI", "time_zone": "Europe/Helsinki", "daily_target": 6000},
]

PRODUCTS = [
    {"product_code": "CU-WIRE-2.5", "description": "Drawn copper wire, 2.5 mm2", "unit": "pcs"},
    {"product_code": "INS-CORE-2.5", "description": "Insulated core, 2.5 mm2", "unit": "pcs"},
    {"product_code": "CABLE-NYY-3X2.5", "description": "3-core NYY power cable, 2.5 mm2 (finished)", "unit": "pcs"},
    {"product_code": "BOTTLE-500-PET", "description": "500 ml PET bottle, blown", "unit": "pcs"},
    {"product_code": "BOTTLE-500-LBL", "description": "500 ml PET bottle, filled and labelled", "unit": "pcs"},
]

# mean_s = average seconds between finished items on this line (drives the mock rate).
LINES = [
    {"line_id": "A-L1", "factory_id": "F-A", "name": "Line 1 - Copper drawing", "product_code": "CU-WIRE-2.5", "mean_s": 25,
     "description": "Draws copper rod into 2.5 mm2 conductor wire. Output feeds Line 2 (insulation) and Line 3 (cable assembly). "
                    "If this line stops, Lines 2 and 3 starve within minutes."},
    {"line_id": "A-L2", "factory_id": "F-A", "name": "Line 2 - Insulation extrusion", "product_code": "INS-CORE-2.5", "mean_s": 30,
     "description": "Extrudes PVC insulation onto the drawn wire from Line 1. Needs Line 1 running. Output feeds Line 3."},
    {"line_id": "A-L3", "factory_id": "F-A", "name": "Line 3 - Cable assembly", "product_code": "CABLE-NYY-3X2.5", "mean_s": 35,
     "description": "Combines three insulated cores from Line 2 into a finished NYY 3x2.5 cable. Requires Line 1 (wire) and "
                    "Line 2 (cores) to be running. If the count stops here, check Line 2 first, then Line 1."},
    {"line_id": "A-L4", "factory_id": "F-A", "name": "Line 4 - Coil packing", "product_code": "CABLE-NYY-3X2.5", "mean_s": 40,
     "description": "Winds finished cable from Line 3 onto coils and packs them. Needs Line 3."},
    {"line_id": "B-L1", "factory_id": "F-B", "name": "Line 1 - Blow moulding", "product_code": "BOTTLE-500-PET", "mean_s": 20,
     "description": "Blow-moulds PET preforms into 500 ml bottles. Output feeds Line 2."},
    {"line_id": "B-L2", "factory_id": "F-B", "name": "Line 2 - Filling and capping", "product_code": "BOTTLE-500-PET", "mean_s": 22,
     "description": "Fills and caps bottles from Line 1. Needs Line 1. Output feeds Line 3."},
    {"line_id": "B-L3", "factory_id": "F-B", "name": "Line 3 - Labelling and packing", "product_code": "BOTTLE-500-LBL", "mean_s": 28,
     "description": "Applies labels and packs filled bottles from Line 2 into cases. Needs Line 2."},
]

DEPENDENCIES = [
    ("A-L2", "A-L1", "Wire supply"),
    ("A-L3", "A-L1", "Wire supply for the cable conductors"),
    ("A-L3", "A-L2", "Insulated cores"),
    ("A-L4", "A-L3", "Finished cable"),
    ("B-L2", "B-L1", "Bottle supply"),
    ("B-L3", "B-L2", "Filled bottles"),
]

def _operator_users() -> list[dict]:
    """One line operator account per production line (e.g. op-al1 for line A-L1)."""
    return [
        {"user_id": "op-" + l["line_id"].lower().replace("-", ""),
         "name": f"Line operator · {l['factory_id']} · {l['name']}",
         "role": "line_operator", "factory_id": l["factory_id"], "line_id": l["line_id"]}
        for l in LINES
    ]


USERS = [
    {"user_id": "mgr-a", "name": "Plant manager · Factory A - Lahti", "role": "plant_manager", "factory_id": "F-A", "line_id": None},
    {"user_id": "mgr-b", "name": "Plant manager · Factory B - Kouvola", "role": "plant_manager", "factory_id": "F-B", "line_id": None},
    {"user_id": "analyst", "name": "Company analyst (head office)", "role": "company_analyst", "factory_id": None, "line_id": None},
    {"user_id": "admin", "name": "System administrator", "role": "administrator", "factory_id": None, "line_id": None},
] + _operator_users()

STOPPAGE_REASONS = ["JAM_CONVEYOR", "SENSOR_FAULT", "MATERIAL_SHORTAGE", "MANUAL_CHECK", "TOOL_CHANGE"]


def _insert_master_data() -> None:
    """Write the master data to the centre. Edge copies are filled by the sync worker."""
    with db.central() as c:
        for f in FACTORIES:
            c.execute("INSERT INTO factory VALUES (%(factory_id)s, %(name)s, %(country)s, %(time_zone)s, %(daily_target)s)", f)
        for p in PRODUCTS:
            c.execute("INSERT INTO product VALUES (%(product_code)s, %(description)s, %(unit)s)", p)
        for l in LINES:
            threshold = round(0.6 * 60 / l["mean_s"], 2)  # alert when the rate falls to 60% of nominal
            c.execute(
                """INSERT INTO production_line (line_id, factory_id, name, description, product_code,
                                                alert_threshold_per_min, alert_hold_minutes)
                   VALUES (%s, %s, %s, %s, %s, %s, 5)""",
                (l["line_id"], l["factory_id"], l["name"], l["description"], l["product_code"], threshold),
            )
            c.execute(
                "INSERT INTO sensor VALUES (%s, %s, %s, %s)",
                (f"S-{l['line_id']}", l["factory_id"], l["line_id"], "Photoelectric counter"),
            )
        for line_id, upstream, note in DEPENDENCIES:
            c.execute("INSERT INTO line_dependency VALUES (%s, %s, %s)", (line_id, upstream, note))
        for u in USERS:
            c.execute(
                "INSERT INTO user_account VALUES (%(user_id)s, %(name)s, %(role)s, %(factory_id)s, %(line_id)s)", u
            )


def _generate_events(line: dict, rng: random.Random, now_utc: datetime):
    """Yield (event_id, counted_at_utc) for one line over the last DAYS days, in time order."""
    tz = ZoneInfo(next(f["time_zone"] for f in FACTORIES if f["factory_id"] == line["factory_id"]))
    today_local = now_utc.astimezone(tz).date()
    for day_offset in range(DAYS, 0, -1):
        day = today_local - timedelta(days=day_offset)
        t = datetime(day.year, day.month, day.day, SHIFT_START_H, tzinfo=tz)
        end = datetime(day.year, day.month, day.day, SHIFT_END_H, tzinfo=tz)
        while True:
            t += timedelta(seconds=rng.expovariate(1 / line["mean_s"]))
            if t >= end:
                break
            yield str(uuid.UUID(int=rng.getrandbits(128), version=4)), t.astimezone(timezone.utc)
    # Today's events up to now, so the live counter has data.
    t = datetime(today_local.year, today_local.month, today_local.day, SHIFT_START_H, tzinfo=tz)
    while True:
        t += timedelta(seconds=rng.expovariate(1 / line["mean_s"]))
        if t >= now_utc:
            break
        yield str(uuid.UUID(int=rng.getrandbits(128), version=4)), t.astimezone(timezone.utc)


def _write_edge_history(factory_id: str, rng: random.Random, now_utc: datetime) -> int:
    """Write daily counts, sensor state and stoppages to one edge node. Returns the number of items counted."""
    total = 0
    tz = ZoneInfo(next(f["time_zone"] for f in FACTORIES if f["factory_id"] == factory_id))
    # Master data first: stoppages reference production_line on the edge.
    sync.pull_master_data(factory_id)
    with db.edge(factory_id) as e:
        for line in [l for l in LINES if l["factory_id"] == factory_id]:
            sensor_id = f"S-{line['line_id']}"
            # One row per local day, plus the running sequence and last count time.
            days = {}
            seq = 0
            last = None
            for _event_id, counted_at in _generate_events(line, rng, now_utc):
                seq += 1
                day = counted_at.astimezone(tz).date()
                row = days.setdefault(day, {"units": 0, "first": counted_at, "last": counted_at, "seq": 0})
                row["units"] += 1
                row["last"] = counted_at
                row["seq"] = seq
                last = counted_at
            with e.cursor() as cur:
                cur.executemany(
                    """INSERT INTO daily_count (sensor_id, day, line_id, units, first_count_at, last_count_at,
                                                last_seq, dirty)
                       VALUES (%s, %s, %s, %s, %s, %s, %s, true)""",
                    [(sensor_id, d, line["line_id"], r["units"], r["first"], r["last"], r["seq"])
                     for d, r in sorted(days.items())],
                )
                cur.execute(
                    """INSERT INTO sensor_status (sensor_id, line_id, last_seq, last_seen_at, last_count_at,
                                                  status, status_since)
                       VALUES (%s, %s, %s, %s, %s, 'IDLE', %s)""",
                    (sensor_id, line["line_id"], seq, now_utc, last, last),
                )
            total += seq

        # A handful of stoppages per line, written at the edge and queued for sync.
        with e.cursor() as cur:
            for line in [l for l in LINES if l["factory_id"] == factory_id]:
                for _ in range(rng.randint(3, 6)):
                    start = now_utc - timedelta(hours=rng.uniform(1, DAYS * 24))
                    end = start + timedelta(minutes=rng.randint(2, 45))
                    sid = str(uuid.UUID(int=rng.getrandbits(128), version=4))
                    reason = rng.choice(STOPPAGE_REASONS)
                    cur.execute("INSERT INTO stoppage VALUES (%s, %s, %s, %s, %s)",
                                (sid, line["line_id"], start, end, reason))
                    cur.execute(
                        "INSERT INTO outbox (kind, payload) VALUES ('stoppage', %s)",
                        (Jsonb({"stoppage_id": sid, "line_id": line["line_id"], "started_at": start.isoformat(),
                                "ended_at": end.isoformat(), "reason_code": reason}),),
                    )
    return total


def run() -> None:
    with db.central() as c:
        if c.execute("SELECT count(*) AS n FROM factory").fetchone()["n"] > 0:
            print("Seed skipped: central database already has data.")
            return

    rng = random.Random(SEED)
    now_utc = datetime.now(timezone.utc).replace(microsecond=0)
    print("Writing master data to the centre ...")
    _insert_master_data()

    for factory_id in db.EDGE_DSNS:
        print(f"Writing history to edge {factory_id} ...")
        n = _write_edge_history(factory_id, rng, now_utc)
        print(f"  {n} items counted (stored as daily rows, awaiting sync)")

    print("Syncing edge rows to the centre ...")
    for factory_id in db.EDGE_DSNS:
        sync.LINK_UP[factory_id] = True
        sync.sync_once(factory_id)
    print("Seed complete.")


if __name__ == "__main__":
    run()

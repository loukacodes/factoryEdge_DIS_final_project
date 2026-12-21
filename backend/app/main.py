"""FactoryEdge prototype API.

Routing: every factory-scoped request carries factory_id, which selects the edge database
(the fragment) for live operations. Cross-factory reports read the central cluster.

Auth (prototype only): the caller sends the user id in the X-User-Id header. There is no
password or MFA. Role and scope checks follow the access matrix in design Table 6.
"""
import os
import random
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta, timezone
from typing import Optional
from zoneinfo import ZoneInfo

from fastapi import Depends, FastAPI, Header, HTTPException
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from psycopg.types.json import Jsonb
from pydantic import BaseModel, Field

from . import db, seed, sync

app = FastAPI(title="FactoryEdge prototype", version="0.1.0")

STOPPAGE_REASONS = {"JAM_CONVEYOR", "SENSOR_FAULT", "MATERIAL_SHORTAGE", "MANUAL_CHECK", "TOOL_CHANGE"}
RUNNING_WINDOW_S = 180  # no count for this long -> line shown as IDLE


# ---------- helpers -----------------------------------------------------------

def current_user(x_user_id: str = Header(...)) -> dict:
    """Load the caller from the central user table. Unknown ids get 401."""
    with db.central() as c:
        user = c.execute("SELECT * FROM user_account WHERE user_id = %s", (x_user_id,)).fetchone()
    if user is None:
        raise HTTPException(401, "unknown user")
    return user


def require_roles(user: dict, *roles: str) -> None:
    if user["role"] not in roles:
        raise HTTPException(403, f"role '{user['role']}' cannot do this")


def require_factory(user: dict, factory_id: str) -> None:
    """Plant managers and operators only see their own factory; admins see all."""
    if user["role"] == "administrator":
        return
    if user["factory_id"] != factory_id:
        raise HTTPException(403, "outside your factory scope")


def require_line(user: dict, line_id: str, factory_id: str) -> None:
    """Operators are limited to their own line; managers to their own factory."""
    require_factory(user, factory_id)
    if user["role"] == "line_operator" and user["line_id"] != line_id:
        raise HTTPException(403, "outside your line scope")


def factory_of_line(line_id: str) -> str:
    with db.central() as c:
        row = c.execute("SELECT factory_id FROM production_line WHERE line_id = %s", (line_id,)).fetchone()
    if row is None:
        raise HTTPException(404, "unknown line")
    return row["factory_id"]


_TZ_CACHE: dict[str, ZoneInfo] = {}


def factory_tz(factory_id: str) -> ZoneInfo:
    """The factory's time zone, used to decide which local day a count belongs to."""
    if factory_id not in _TZ_CACHE:
        with db.central() as c:
            row = c.execute("SELECT time_zone FROM factory WHERE factory_id = %s", (factory_id,)).fetchone()
        if row is None:
            raise HTTPException(404, "unknown factory")
        _TZ_CACHE[factory_id] = ZoneInfo(row["time_zone"])
    return _TZ_CACHE[factory_id]


def ingest_count(factory_id: str, sensor_id: str, counted_at: datetime, quantity: int,
                 seq: Optional[int] = None) -> dict:
    """Add a count to the sensor's row for its local day. One row is updated in place; no per-item row.

    seq is the sensor's sequence number. A count whose seq is not newer than the last accepted one is a
    duplicate and changes nothing. If seq is omitted, the edge assigns the next number (used by the simulator).
    """
    day = counted_at.astimezone(factory_tz(factory_id)).date()
    with db.EDGE_WRITE_LOCKS[factory_id], db.edge(factory_id) as e:
        sensor = e.execute("SELECT line_id FROM sensor WHERE sensor_id = %s", (sensor_id,)).fetchone()
        if sensor is None:
            raise HTTPException(404, "unknown sensor")
        e.execute("INSERT INTO sensor_status (sensor_id, line_id) VALUES (%s, %s) ON CONFLICT DO NOTHING",
                  (sensor_id, sensor["line_id"]))
        st = e.execute("SELECT last_seq FROM sensor_status WHERE sensor_id = %s FOR UPDATE", (sensor_id,)).fetchone()
        next_seq = st["last_seq"] + 1 if seq is None else seq
        if next_seq <= st["last_seq"]:
            return {"accepted": False, "duplicate": True, "seq": st["last_seq"]}
        e.execute(
            """INSERT INTO daily_count (sensor_id, day, line_id, units, first_count_at, last_count_at, last_seq, dirty)
               VALUES (%s, %s, %s, %s, %s, %s, %s, true)
               ON CONFLICT (sensor_id, day) DO UPDATE SET
                 units = daily_count.units + EXCLUDED.units,
                 first_count_at = LEAST(daily_count.first_count_at, EXCLUDED.first_count_at),
                 last_count_at = GREATEST(daily_count.last_count_at, EXCLUDED.last_count_at),
                 last_seq = EXCLUDED.last_seq,
                 dirty = true""",
            (sensor_id, day, sensor["line_id"], quantity, counted_at, counted_at, next_seq),
        )
        e.execute(
            """UPDATE sensor_status SET
                 last_seq = %s, last_seen_at = now(),
                 last_count_at = GREATEST(last_count_at, %s),
                 status_since = CASE WHEN status = 'RUNNING' THEN status_since ELSE now() END,
                 status = 'RUNNING'
               WHERE sensor_id = %s""",
            (next_seq, counted_at, sensor_id),
        )
    return {"accepted": True, "duplicate": False, "seq": next_seq}


def _json(obj) -> Jsonb:
    """Wrap a dict for a jsonb column."""
    return Jsonb(obj)


def _line_snapshot(e, factory_id: str, line_ids: Optional[list[str]] = None) -> list[dict]:
    """Edge read: lines with live status, today's count and the average rate since the first count today."""
    today = datetime.now(factory_tz(factory_id)).date()
    rows = e.execute(
        """SELECT l.line_id, l.name, l.description, l.product_code, l.alert_threshold_per_min,
                  l.alert_hold_minutes, l.version,
                  COALESCE(ss.status, 'IDLE') AS status, ss.status_since, ss.last_count_at,
                  COALESCE(dc.units, 0) AS today, dc.first_count_at
           FROM production_line l
           LEFT JOIN sensor s ON s.line_id = l.line_id
           LEFT JOIN sensor_status ss ON ss.sensor_id = s.sensor_id
           LEFT JOIN daily_count dc ON dc.sensor_id = s.sensor_id AND dc.day = %(day)s
           WHERE l.factory_id = %(fid)s AND (%(ids)s::text[] IS NULL OR l.line_id = ANY(%(ids)s))
           ORDER BY l.line_id""",
        {"day": today, "fid": factory_id, "ids": line_ids},
    ).fetchall()
    now = datetime.now(timezone.utc)
    for r in rows:
        first = r.pop("first_count_at")
        minutes = max(1.0, (now - first).total_seconds() / 60) if first else None
        r["rate_per_min"] = round(r["today"] / minutes, 2) if minutes else 0.0
        if r["last_count_at"] and (now - r["last_count_at"]).total_seconds() > RUNNING_WINDOW_S:
            r["status"] = "IDLE"  # display value; the stored status changes on heartbeat
    return rows


# ---------- request bodies ----------------------------------------------------

class CountIn(BaseModel):
    sensor_id: str
    seq: Optional[int] = Field(None, ge=1)   # per-sensor sequence; omit to let the edge assign it
    quantity: int = Field(1, ge=1, le=1000)
    counted_at: datetime


class StoppageIn(BaseModel):
    reason_code: str
    started_at: Optional[datetime] = None


class ThresholdIn(BaseModel):
    alert_threshold_per_min: float = Field(..., gt=0)
    alert_hold_minutes: int = Field(..., ge=1, le=120)
    expected_version: int   # optimistic concurrency token from the last read


class LinkIn(BaseModel):
    up: bool


# ---------- session / reference -----------------------------------------------

@app.get("/api/users")
def list_users():
    """Demo login list. A real system would authenticate with password and MFA."""
    with db.central() as c:
        return c.execute(
            "SELECT user_id, name, role, factory_id, line_id FROM user_account ORDER BY role, factory_id, line_id, user_id"
        ).fetchall()


@app.get("/api/me")
def me(user: dict = Depends(current_user)):
    return user


@app.get("/api/factories")
def factories(user: dict = Depends(current_user)):
    with db.central() as c:
        rows = c.execute("SELECT * FROM factory ORDER BY factory_id").fetchall()
    if user["role"] in ("administrator", "company_analyst"):
        return rows
    return [r for r in rows if r["factory_id"] == user["factory_id"]]


# ---------- line operator and plant manager (edge) ----------------------------

@app.get("/api/factories/{factory_id}/lines")
def factory_lines(factory_id: str, user: dict = Depends(current_user)):
    require_roles(user, "administrator", "plant_manager", "line_operator")
    require_factory(user, factory_id)
    ids = [user["line_id"]] if user["role"] == "line_operator" else None
    with db.edge(factory_id) as e:
        return _line_snapshot(e, factory_id, ids)


@app.get("/api/lines/{line_id}")
def line_detail(line_id: str, user: dict = Depends(current_user)):
    """Live view for one line: counts, rate, 10-minute chart, dependencies, stoppages, sync state."""
    require_roles(user, "administrator", "plant_manager", "line_operator")
    factory_id = factory_of_line(line_id)
    require_line(user, line_id, factory_id)

    with db.edge(factory_id) as e:
        line = _line_snapshot(e, factory_id, [line_id])
        if not line:
            raise HTTPException(404, "line not on this edge node")
        line = line[0]
        # One row per day, so the history chart shows daily totals for the last 30 days.
        chart = e.execute(
            """SELECT day, units FROM (
                 SELECT dc.day, sum(dc.units) AS units FROM daily_count dc
                 JOIN sensor s ON s.sensor_id = dc.sensor_id WHERE s.line_id = %s
                 GROUP BY dc.day ORDER BY dc.day DESC LIMIT 30) recent
               ORDER BY day""",
            (line_id,),
        ).fetchall()
        stoppages = e.execute(
            "SELECT * FROM stoppage WHERE line_id = %s ORDER BY started_at DESC LIMIT 10", (line_id,)
        ).fetchall()
        pending = e.execute(
            "SELECT (SELECT count(*) FROM daily_count WHERE dirty) + (SELECT count(*) FROM outbox) AS n"
        ).fetchone()["n"]

    with db.central() as c:
        upstream = c.execute(
            """SELECT d.depends_on_line_id AS line_id, l.name, d.note FROM line_dependency d
               JOIN production_line l ON l.line_id = d.depends_on_line_id WHERE d.line_id = %s""",
            (line_id,),
        ).fetchall()
        downstream = c.execute(
            """SELECT d.line_id, l.name, d.note FROM line_dependency d
               JOIN production_line l ON l.line_id = d.line_id WHERE d.depends_on_line_id = %s""",
            (line_id,),
        ).fetchall()
        link = c.execute(
            "SELECT last_synced_at FROM sync_state WHERE factory_id = %s", (factory_id,)
        ).fetchone()

    return {
        "line": line,
        "upstream": upstream,
        "downstream": downstream,
        "chart": chart,
        "stoppages": stoppages,
        "sync": {
            "link_up": sync.LINK_UP.get(factory_id, False),
            "pending_rows": pending,
            "last_synced_at": link["last_synced_at"] if link else None,
        },
    }


@app.post("/api/factories/{factory_id}/events", status_code=201)
def post_count(factory_id: str, body: CountIn, user: dict = Depends(current_user)):
    """Sensor gateway ingestion. A repeated seq is rejected as a duplicate. Sensors use client certificates in production."""
    if user["role"] != "administrator":
        raise HTTPException(403, "sensor ingestion uses a gateway identity (admin in the prototype)")
    return ingest_count(factory_id, body.sensor_id, body.counted_at, body.quantity, body.seq)


@app.post("/api/factories/{factory_id}/sensors/{sensor_id}/heartbeat")
def heartbeat(factory_id: str, sensor_id: str):
    """Heartbeat with no count. Only the sensor's own status row is updated in place, no event row is added."""
    with db.edge(factory_id) as e:
        row = e.execute(
            """UPDATE sensor_status SET
                 last_seen_at = now(),
                 status_since = CASE WHEN status = 'RUNNING' AND last_count_at < now() - make_interval(secs => %(w)s)
                                     THEN now() ELSE status_since END,
                 status = CASE WHEN status = 'RUNNING' AND last_count_at < now() - make_interval(secs => %(w)s)
                               THEN 'IDLE' ELSE status END
               WHERE sensor_id = %(s)s RETURNING status, status_since, last_seen_at""",
            {"s": sensor_id, "w": RUNNING_WINDOW_S},
        ).fetchone()
    if row is None:
        raise HTTPException(404, "sensor has no status row on this edge")
    return row


@app.post("/api/factories/{factory_id}/lines/{line_id}/stoppages", status_code=201)
def start_stoppage(factory_id: str, line_id: str, body: StoppageIn, user: dict = Depends(current_user)):
    """Log a stoppage with a reason code. Written at the edge, then queued for sync."""
    require_roles(user, "administrator", "plant_manager", "line_operator")
    require_line(user, line_id, factory_id)
    if body.reason_code not in STOPPAGE_REASONS:
        raise HTTPException(422, f"reason_code must be one of {sorted(STOPPAGE_REASONS)}")
    started = body.started_at or datetime.now(timezone.utc)
    sid = uuid.uuid4()
    with db.EDGE_WRITE_LOCKS[factory_id], db.edge(factory_id) as e:
        e.execute(
            "INSERT INTO stoppage (stoppage_id, line_id, started_at, reason_code) VALUES (%s, %s, %s, %s)",
            (sid, line_id, started, body.reason_code),
        )
        e.execute(
            "INSERT INTO outbox (kind, payload) VALUES ('stoppage', %s)",
            (_json({"stoppage_id": str(sid), "line_id": line_id, "started_at": started.isoformat(),
                    "ended_at": None, "reason_code": body.reason_code}),),
        )
    return {"stoppage_id": sid, "started_at": started}


@app.post("/api/factories/{factory_id}/stoppages/{stoppage_id}/end")
def end_stoppage(factory_id: str, stoppage_id: uuid.UUID, user: dict = Depends(current_user)):
    """Close an open stoppage. The change is queued as a new outbox row, so the centre can update its copy."""
    require_roles(user, "administrator", "plant_manager", "line_operator")
    require_factory(user, factory_id)
    with db.EDGE_WRITE_LOCKS[factory_id], db.edge(factory_id) as e:
        row = e.execute(
            """UPDATE stoppage SET ended_at = now() WHERE stoppage_id = %s AND ended_at IS NULL
               RETURNING line_id, started_at, ended_at, reason_code""",
            (stoppage_id,),
        ).fetchone()
        if row is None:
            raise HTTPException(409, "stoppage not found or already ended")
        if user["role"] == "line_operator" and user["line_id"] != row["line_id"]:
            raise HTTPException(403, "outside your line scope")
        e.execute(
            "INSERT INTO outbox (kind, payload) VALUES ('stoppage', %s)",
            (_json({"stoppage_id": str(stoppage_id), "line_id": row["line_id"],
                    "started_at": row["started_at"].isoformat(), "ended_at": row["ended_at"].isoformat(),
                    "reason_code": row["reason_code"]}),),
        )
    return {"stoppage_id": stoppage_id, "ended_at": row["ended_at"]}


# ---------- plant manager settings (central, strong consistency) --------------

@app.get("/api/factories/{factory_id}/settings")
def line_settings(factory_id: str, user: dict = Depends(current_user)):
    """Read thresholds from the centre (the source of truth), including the version to send back on save."""
    require_roles(user, "administrator", "plant_manager")
    require_factory(user, factory_id)
    with db.central() as c:
        return c.execute(
            """SELECT line_id, name, product_code, alert_threshold_per_min, alert_hold_minutes, version, updated_at
               FROM production_line WHERE factory_id = %s ORDER BY line_id""",
            (factory_id,),
        ).fetchall()


@app.put("/api/lines/{line_id}/threshold")
def set_threshold(line_id: str, body: ThresholdIn, user: dict = Depends(current_user)):
    """Save an alert threshold at the centre. Rejected (409) if someone else saved first."""
    require_roles(user, "administrator", "plant_manager")
    factory_id = factory_of_line(line_id)
    require_factory(user, factory_id)
    with db.central() as c:
        row = c.execute(
            """UPDATE production_line SET alert_threshold_per_min = %s, alert_hold_minutes = %s,
                      version = version + 1, updated_at = now()
               WHERE line_id = %s AND version = %s RETURNING version""",
            (body.alert_threshold_per_min, body.alert_hold_minutes, line_id, body.expected_version),
        ).fetchone()
        if row is None:
            current = c.execute("SELECT version FROM production_line WHERE line_id = %s", (line_id,)).fetchone()
            raise HTTPException(409, {"message": "line was changed by someone else; reload and retry",
                                      "current_version": current["version"]})
        c.execute(
            "INSERT INTO audit_log (actor, action, target, detail) VALUES (%s, 'threshold.update', %s, %s)",
            (user["user_id"], line_id, _json({"threshold": body.alert_threshold_per_min,
                                              "hold_minutes": body.alert_hold_minutes,
                                              "version": row["version"]})),
        )
    return {"line_id": line_id, "version": row["version"],
            "note": "pushed to the edge on the next sync cycle"}


# ---------- company analyst (central) -----------------------------------------

@app.get("/api/products")
def products(user: dict = Depends(current_user)):
    with db.central() as c:
        return c.execute("SELECT product_code, description, unit FROM product ORDER BY product_code").fetchall()


@app.get("/api/reports/factories")
def factory_report(date_from: date, date_to: date, product_code: Optional[str] = None,
                   user: dict = Depends(current_user)):
    """Cross-factory report. Each factory is queried in parallel (fan-out by factory_id) and merged."""
    require_roles(user, "administrator", "company_analyst")
    if date_to < date_from:
        raise HTTPException(422, "date_to must be on or after date_from")
    with db.central() as c:
        factories_ = c.execute("SELECT * FROM factory ORDER BY factory_id").fetchall()
        states = {r["factory_id"]: r for r in c.execute("SELECT * FROM sync_state").fetchall()}  # keyed by factory
    days = (date_to - date_from).days + 1

    def units_for(f: dict) -> dict:
        # Daily rows are keyed by local date, so the range is a plain date comparison.
        with db.central() as c:
            units = c.execute(
                """SELECT COALESCE(sum(units), 0) AS units FROM daily_count
                   WHERE factory_id = %(f)s AND day BETWEEN %(s)s AND %(e)s
                     AND (%(p)s::text IS NULL OR line_id IN
                          (SELECT line_id FROM production_line WHERE product_code = %(p)s))""",
                {"f": f["factory_id"], "s": date_from, "e": date_to, "p": product_code},
            ).fetchone()["units"]
        state = states.get(f["factory_id"])
        last = state["last_synced_at"] if state else None
        target = f["daily_target"] * days if product_code is None else None
        return {
            "factory_id": f["factory_id"],
            "name": f["name"],
            "units": int(units),
            "target": target,
            "attainment_pct": round(100 * units / target, 1) if target else None,
            "last_synced_at": last,
            "lag_seconds": round((datetime.now(timezone.utc) - last).total_seconds()) if last else None,
        }

    with ThreadPoolExecutor(max_workers=max(1, len(factories_))) as pool:
        rows = list(pool.map(units_for, factories_))

    with db.central() as c:
        daily_rows = c.execute(
            """SELECT day, factory_id, sum(units) AS units FROM daily_count
               WHERE day BETWEEN %(s)s AND %(e)s
                 AND (%(p)s::text IS NULL OR line_id IN (SELECT line_id FROM production_line WHERE product_code = %(p)s))
               GROUP BY day, factory_id ORDER BY day""",
            {"s": date_from, "e": date_to, "p": product_code},
        ).fetchall()
        line_rows = c.execute(
            """SELECT l.line_id, l.name, l.factory_id, l.product_code, COALESCE(sum(d.units), 0) AS units
               FROM production_line l
               LEFT JOIN daily_count d ON d.line_id = l.line_id AND d.day BETWEEN %(s)s AND %(e)s
               WHERE (%(p)s::text IS NULL OR l.product_code = %(p)s)
               GROUP BY l.line_id, l.name, l.factory_id, l.product_code
               ORDER BY units DESC, l.line_id""",
            {"s": date_from, "e": date_to, "p": product_code},
        ).fetchall()

    # Pivot the daily rows into one entry per day with a value per factory (for the line chart).
    by_day: dict = {}
    for r in daily_rows:
        by_day.setdefault(str(r["day"]), {"day": str(r["day"])})[r["factory_id"]] = int(r["units"])
    daily = [by_day[k] for k in sorted(by_day)]

    total_units = sum(r["units"] for r in rows)
    total_target = sum(r["target"] for r in rows) if product_code is None else None
    lines = [{**l, "units": int(l["units"]),
              "share_pct": round(100 * int(l["units"]) / total_units, 1) if total_units else 0.0} for l in line_rows]
    return {
        "date_from": date_from, "date_to": date_to, "product_code": product_code,
        "rows": rows,
        "daily": daily,
        "lines": lines,
        "totals": {
            "units": total_units,
            "target": total_target,
            "attainment_pct": round(100 * total_units / total_target, 1) if total_target else None,
            "factories_lagging": sum(1 for r in rows if r["lag_seconds"] is not None and r["lag_seconds"] > 300),
            "top_line": lines[0] if lines and lines[0]["units"] > 0 else None,
        },
    }


# ---------- system administrator ----------------------------------------------

@app.get("/api/admin/sync")
def admin_sync(user: dict = Depends(current_user)):
    require_roles(user, "administrator")
    return sync.sync_status()


@app.post("/api/admin/edges/{factory_id}/link")
def set_link(factory_id: str, body: LinkIn, user: dict = Depends(current_user)):
    """Simulate a factory's internet link going down or coming back."""
    require_roles(user, "administrator")
    if factory_id not in db.EDGE_DSNS:
        raise HTTPException(404, "unknown factory")
    sync.LINK_UP[factory_id] = body.up
    return {"factory_id": factory_id, "link_up": body.up}


@app.post("/api/admin/sync-now")
def sync_now(user: dict = Depends(current_user)):
    require_roles(user, "administrator")
    for fid in db.EDGE_DSNS:
        sync.sync_once(fid)
    return sync.sync_status()


@app.get("/api/admin/audit")
def audit(user: dict = Depends(current_user)):
    require_roles(user, "administrator", "company_analyst")
    with db.central() as c:
        return c.execute("SELECT * FROM audit_log ORDER BY id DESC LIMIT 50").fetchall()


# ---------- live simulator (demo only) -----------------------------------------

def _simulate_live() -> None:
    """Generates live counts on each line so the operator view moves during a demo.

    Rates match the seed means. It calls the same ingestion path as a real sensor gateway.
    """
    rng = random.Random()
    lines = seed.LINES  # mean_s = average seconds between items on each line
    while True:
        for l in lines:
            # Per-second probability of one finished item is 1 / mean_s.
            if rng.random() < 1 / l["mean_s"]:
                try:
                    ingest_count(l["factory_id"], f"S-{l['line_id']}", datetime.now(timezone.utc), 1)
                except Exception:
                    pass  # a failed live tick must not stop the simulator
        time.sleep(1)


@app.on_event("startup")
def on_startup():
    sync.start_background_worker()
    if os.environ.get("SIMULATE_LIVE", "1") == "1":
        threading.Thread(target=_simulate_live, name="live-simulator", daemon=True).start()


# ---------- front end ---------------------------------------------------------

FRONTEND_DIR = os.path.join(os.path.dirname(__file__), "..", "..", "frontend")
app.mount("/static", StaticFiles(directory=os.path.abspath(FRONTEND_DIR)), name="static")


@app.get("/")
def index():
    return FileResponse(os.path.abspath(os.path.join(FRONTEND_DIR, "index.html")))

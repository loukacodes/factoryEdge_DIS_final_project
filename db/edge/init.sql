-- Edge database (one per factory). Same master-data tables as the centre (read copies),
-- plus local count history, the running counters and the outbox that feeds the sync worker.

CREATE TABLE factory (
    factory_id    text PRIMARY KEY,
    name          text NOT NULL,
    country       text NOT NULL,
    time_zone     text NOT NULL,
    daily_target  integer NOT NULL
);

CREATE TABLE product (
    product_code  text PRIMARY KEY,
    description   text NOT NULL,
    unit          text NOT NULL DEFAULT 'pcs'
);

-- Copy of the central master data. Edge never writes these rows.
CREATE TABLE production_line (
    line_id                 text PRIMARY KEY,
    factory_id              text NOT NULL REFERENCES factory(factory_id),
    name                    text NOT NULL,
    description             text NOT NULL DEFAULT '',
    product_code            text REFERENCES product(product_code),
    alert_threshold_per_min numeric NOT NULL DEFAULT 40,
    alert_hold_minutes      integer NOT NULL DEFAULT 5,
    version                 integer NOT NULL DEFAULT 1,
    updated_at              timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE line_dependency (
    line_id             text NOT NULL REFERENCES production_line(line_id),
    depends_on_line_id  text NOT NULL REFERENCES production_line(line_id),
    note                text NOT NULL DEFAULT '',
    PRIMARY KEY (line_id, depends_on_line_id)
);

CREATE TABLE sensor (
    sensor_id     text PRIMARY KEY,
    factory_id    text NOT NULL REFERENCES factory(factory_id),
    line_id       text NOT NULL REFERENCES production_line(line_id),
    machine_type  text NOT NULL
);

-- One row per sensor per local day. Each count updates this row in place; no per-item rows are stored.
-- dirty = changed since the last successful sync (the sync worker clears it).
CREATE TABLE daily_count (
    sensor_id       text NOT NULL REFERENCES sensor(sensor_id),
    day             date NOT NULL,              -- local factory date
    line_id         text NOT NULL,
    units           bigint NOT NULL DEFAULT 0,
    first_count_at  timestamptz,
    last_count_at   timestamptz,
    last_seq        bigint NOT NULL DEFAULT 0,  -- sensor sequence number of the last accepted count
    dirty           boolean NOT NULL DEFAULT true,
    PRIMARY KEY (sensor_id, day)
);
CREATE INDEX daily_count_dirty ON daily_count (sensor_id, day) WHERE dirty;

-- Running state per sensor, updated in place. last_seq drives duplicate detection.
CREATE TABLE sensor_status (
    sensor_id      text PRIMARY KEY REFERENCES sensor(sensor_id),
    line_id        text NOT NULL,
    last_seq       bigint NOT NULL DEFAULT 0,
    last_seen_at   timestamptz,
    last_count_at  timestamptz,
    status         text NOT NULL DEFAULT 'IDLE' CHECK (status IN ('RUNNING','IDLE')),
    status_since   timestamptz
);

CREATE TABLE stoppage (
    stoppage_id   uuid PRIMARY KEY,
    line_id       text NOT NULL REFERENCES production_line(line_id),
    started_at    timestamptz NOT NULL,
    ended_at      timestamptz,
    reason_code   text NOT NULL
);

-- Stoppage changes are queued here in order and deleted after the centre acknowledges them.
CREATE TABLE outbox (
    seq          bigserial PRIMARY KEY,
    kind         text NOT NULL CHECK (kind = 'stoppage'),
    payload      jsonb NOT NULL,
    created_at   timestamptz NOT NULL DEFAULT now()
);

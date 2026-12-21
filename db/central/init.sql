-- Central database (head office). Holds master data, the combined daily counts and
-- the sync bookkeeping for each edge node.


CREATE TABLE factory (
    factory_id    text PRIMARY KEY,
    name          text NOT NULL,
    country       text NOT NULL,
    time_zone     text NOT NULL,            -- used only for display and shift/day boundaries
    daily_target  integer NOT NULL          -- units per day, used for attainment in reports
);

CREATE TABLE product (
    product_code  text PRIMARY KEY,
    description   text NOT NULL,
    unit          text NOT NULL DEFAULT 'pcs'
);

-- Master data: written here (quorum at the centre) and pushed down to every edge.
-- description explains the line's role in the process (feedback from part 1 review).
CREATE TABLE production_line (
    line_id                 text PRIMARY KEY,
    factory_id              text NOT NULL REFERENCES factory(factory_id),
    name                    text NOT NULL,
    description             text NOT NULL DEFAULT '',
    product_code            text REFERENCES product(product_code),
    alert_threshold_per_min numeric NOT NULL DEFAULT 40,
    alert_hold_minutes      integer NOT NULL DEFAULT 5,
    version                 integer NOT NULL DEFAULT 1,   -- optimistic concurrency token
    updated_at              timestamptz NOT NULL DEFAULT now()
);

-- Process dependencies between lines, e.g. the cable assembly line needs two upstream lines.
CREATE TABLE line_dependency (
    line_id             text NOT NULL REFERENCES production_line(line_id),
    depends_on_line_id  text NOT NULL REFERENCES production_line(line_id),
    note                text NOT NULL DEFAULT '',
    PRIMARY KEY (line_id, depends_on_line_id),
    CHECK (line_id <> depends_on_line_id)
);

CREATE TABLE sensor (
    sensor_id     text PRIMARY KEY,
    factory_id    text NOT NULL REFERENCES factory(factory_id),
    line_id       text NOT NULL REFERENCES production_line(line_id),
    machine_type  text NOT NULL
);

-- Count history: one row per sensor per local day, updated by sync with the edge's absolute values.
CREATE TABLE daily_count (
    factory_id      text NOT NULL REFERENCES factory(factory_id),
    sensor_id       text NOT NULL,
    line_id         text NOT NULL REFERENCES production_line(line_id),
    day             date NOT NULL,
    units           bigint NOT NULL DEFAULT 0,
    first_count_at  timestamptz,
    last_count_at   timestamptz,
    last_seq        bigint NOT NULL DEFAULT 0,
    synced_at       timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (factory_id, sensor_id, day)
);
CREATE INDEX daily_count_line_day ON daily_count (line_id, day);

CREATE TABLE stoppage (
    stoppage_id  uuid PRIMARY KEY,          -- created at the edge, so it is globally unique
    factory_id   text NOT NULL REFERENCES factory(factory_id),
    line_id      text NOT NULL REFERENCES production_line(line_id),
    started_at   timestamptz NOT NULL,
    ended_at     timestamptz,
    reason_code  text NOT NULL,
    synced_at    timestamptz NOT NULL DEFAULT now()
);

-- One row per edge node: highest outbox sequence number the centre has stored.
CREATE TABLE sync_state (
    edge_id         text PRIMARY KEY,
    factory_id      text NOT NULL REFERENCES factory(factory_id),
    last_seq        bigint NOT NULL DEFAULT 0,
    last_synced_at  timestamptz
);

-- Demo accounts. Passwords/MFA are out of scope for the prototype (see README).
CREATE TABLE user_account (
    user_id     text PRIMARY KEY,
    name        text NOT NULL,
    role        text NOT NULL CHECK (role IN ('line_operator','plant_manager','company_analyst','administrator')),
    factory_id  text REFERENCES factory(factory_id),   -- factory scope (null for analyst/admin)
    line_id     text REFERENCES production_line(line_id) -- line scope for operators
);

CREATE TABLE audit_log (
    id      bigserial PRIMARY KEY,
    actor   text NOT NULL,
    action  text NOT NULL,
    target  text NOT NULL,
    detail  jsonb,
    at      timestamptz NOT NULL DEFAULT now()
);

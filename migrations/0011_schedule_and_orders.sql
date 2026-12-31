-- The schedule on the owner's computer (src/schedule.py) and Printify orders.

-- One row per run of a job. finished_at stays empty when a run was cut off.
CREATE TABLE job_runs (
    run_id       INTEGER PRIMARY KEY,
    job          TEXT NOT NULL,
    started_at   TEXT NOT NULL,
    finished_at  TEXT,
    ok           INTEGER,
    message      TEXT,
    output       TEXT
);
CREATE INDEX idx_job_runs_job ON job_runs(job, run_id);

-- One row: when the computer last started the schedule, even if nothing was due.
CREATE TABLE schedule_heartbeat (
    id       INTEGER PRIMARY KEY CHECK (id = 1),
    seen_at  TEXT NOT NULL
);

-- Latest result of the daily check, as a JSON list of {level, message}.
CREATE TABLE daily_checks (
    check_id       INTEGER PRIMARY KEY,
    checked_at     TEXT NOT NULL,
    findings_json  TEXT NOT NULL
);

-- Orders as Printify reports them. Buyer names, addresses and emails are never stored.
-- counts_as_sale is 0 for samples, orders made by hand and reprints.
CREATE TABLE orders (
    order_id        TEXT PRIMARY KEY,
    label           TEXT,
    status          TEXT NOT NULL,
    counts_as_sale  INTEGER NOT NULL,
    costs_covered   INTEGER NOT NULL DEFAULT 0,
    created_at      TEXT NOT NULL,
    status_since    TEXT NOT NULL,
    updated_at      TEXT NOT NULL
);

-- Money is in cents, per item.
CREATE TABLE order_items (
    order_id        TEXT NOT NULL REFERENCES orders(order_id) ON DELETE CASCADE,
    line            INTEGER NOT NULL,
    product_id      TEXT,
    lineage_id      TEXT REFERENCES lineage(lineage_id),
    title           TEXT,
    variant         TEXT,
    quantity        INTEGER NOT NULL,
    price_cents     INTEGER,
    cost_cents      INTEGER,
    shipping_cents  INTEGER,
    status          TEXT,
    PRIMARY KEY (order_id, line)
);
CREATE INDEX idx_order_items_lineage ON order_items(lineage_id);

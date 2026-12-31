-- The schedule (src/schedule.py): runs it skipped, and products that failed on their own.

-- A job skipped because an optional setting is missing, such as the Etsy API keys for
-- stats. It is recorded with ok = 1, so it never counts towards the job's back-off.
ALTER TABLE job_runs ADD COLUMN skipped INTEGER NOT NULL DEFAULT 0;

-- A product that 06_printify_upload.py could not create, for a reason that is about this
-- product: Printify refused it, or its design can't be used. It is tried again with its own
-- back-off, while the other products and the products job carry on. The row is deleted
-- once the product is created.
CREATE TABLE product_failures (
    lineage_id       TEXT PRIMARY KEY REFERENCES lineage(lineage_id),
    attempts         INTEGER NOT NULL,
    last_error       TEXT NOT NULL,
    first_failed_at  TEXT NOT NULL,
    last_failed_at   TEXT NOT NULL
);

-- One row per product handed to Printify for publishing to Etsy.
-- Approval stays in lineage.publish_status; this table only records what the
-- publisher did, and is what stops a product being published twice.
--
--   failed           definitely not published; retried on the next run
--   sent             publish request made, or possibly made; never re-sent
--   live             Printify reports the Etsy listing
--   needs_attention  stopped; a person must look before it is retried
CREATE TABLE etsy_publish_jobs (
    lineage_id  TEXT PRIMARY KEY REFERENCES lineage(lineage_id),
    product_id  TEXT NOT NULL UNIQUE,
    state       TEXT NOT NULL
        CHECK (state IN ('failed','sent','live','needs_attention')),
    attempts    INTEGER NOT NULL DEFAULT 0,
    last_error  TEXT,
    sent_at     TEXT,
    updated_at  TEXT NOT NULL
);

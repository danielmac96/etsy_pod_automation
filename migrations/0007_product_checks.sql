-- Results of the automatic policy and quality checks (src/quality).
--
-- One row per (product, check); re-running the checks replaces a product's rows.
-- content_hash fingerprints the title, description, tags, image and prompt that
-- were checked, so an edit made afterwards makes the result stale and blocks
-- publishing until the checks run again.
--   severity: pass  = fine
--             warn  = a person should look, does not block
--             fail  = breaks a rule, blocks publishing
--             error = the check could not run, blocks publishing
CREATE TABLE product_checks (
    lineage_id    TEXT NOT NULL REFERENCES lineage(lineage_id),
    code          TEXT NOT NULL,
    severity      TEXT NOT NULL CHECK (severity IN ('pass','warn','fail','error')),
    message       TEXT NOT NULL,
    content_hash  TEXT NOT NULL,
    checked_at    TEXT NOT NULL,
    PRIMARY KEY (lineage_id, code)
);

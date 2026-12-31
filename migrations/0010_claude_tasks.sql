-- What Claude's scheduled tasks add besides ideas, drawings and listing text.

-- What the web research behind an idea found, with links, shown at check 1.
ALTER TABLE concepts ADD COLUMN research_note TEXT;

-- Claude's second look at a finished design and its text, shown at check 2.
-- It is advice only: it never approves, rejects or blocks a product.
-- content_hash is the version that was reviewed, as in product_checks.
CREATE TABLE claude_reviews (
    lineage_id     TEXT PRIMARY KEY REFERENCES lineage(lineage_id),
    concerns_json  TEXT NOT NULL,
    content_hash   TEXT NOT NULL,
    reviewed_at    TEXT NOT NULL
);

CREATE TABLE shop_reports (
    report_id   INTEGER PRIMARY KEY,
    body        TEXT NOT NULL,
    created_at  TEXT NOT NULL
);

-- Designs drawn by Claude for ideas approved at check 1. Code turns the SVG into
-- the print file and then sets lineage.image_url.
CREATE TABLE designs (
    lineage_id    TEXT PRIMARY KEY REFERENCES lineage(lineage_id),
    svg           TEXT NOT NULL,
    submitted_at  TEXT NOT NULL
);

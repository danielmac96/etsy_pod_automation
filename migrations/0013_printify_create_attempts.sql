-- Product creations in Printify whose outcome is not known (src/printify.py, 06).
--
-- 06_printify_upload.py writes a row right before it asks Printify to create a product, and
-- deletes it once the answer is clear: created (the draft link is saved on lineage) or refused.
-- A row that stays means the request may have reached Printify and been carried out, as after
-- a timeout, a dropped connection or a 5xx. Before creating that product again, the next run
-- looks in the shop's Printify products for one made from image_id (the image uploaded for that
-- request) and adopts it, so a second draft of the same design is not made.
CREATE TABLE printify_create_attempts (
    lineage_id  TEXT PRIMARY KEY REFERENCES lineage(lineage_id),
    image_id    TEXT NOT NULL,
    title       TEXT NOT NULL,
    sent_at     TEXT NOT NULL
);

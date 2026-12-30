-- What the final-product check (check 2) shows next to the Etsy copy.
-- Approval state itself needs no new column:
--   check 1 = lineage.prompt_status, check 2 = lineage.publish_status.
--
-- price_cents       retail price the person approves
-- cost_cents        highest Printify production cost among the enabled variants
-- mockup_urls_json  JSON array of Printify mockup image URLs, default first
ALTER TABLE lineage ADD COLUMN price_cents INTEGER;
ALTER TABLE lineage ADD COLUMN cost_cents INTEGER;
ALTER TABLE lineage ADD COLUMN mockup_urls_json TEXT;

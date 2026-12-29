-- Make failures visible and paid work recoverable.
--
-- 1. etsy_probes.error: why a search failed. NULL means the search worked, so
--    "0 listings" and "the request was refused" are no longer the same row.
--    Rows older than this migration are NULL whatever happened to them.
ALTER TABLE etsy_probes ADD COLUMN error TEXT;

-- 2. lineage.generated_image_url: the image generator's own URL, saved the
--    moment an image has been paid for. If a later step fails, the next run
--    resumes from it instead of paying for the same image again.
ALTER TABLE lineage ADD COLUMN generated_image_url TEXT;

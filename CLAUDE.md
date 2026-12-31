# CLAUDE.md — Etsy POD Automation

Self-iterating weekly pipeline for an Etsy print-on-demand shop selling gym + corporate-culture graphic tees. Everything runs on the owner's computer (see `docs/local_shop.md`); the human-in-the-loop work happens in a **local Streamlit browser app** (`scripts/approve_app.py`). Two human checks, both per item in the dashboard: **ideas** before Claude draws them, and **final products** before anything is published to Etsy. No setting skips either check. Rejections and recent themes feed back into Monday's theme generation. Etsy listings, views and favorites do not, unless `RESEARCH_USE_ETSY=1` (Etsy's Terms of Use, section 6(E), bar using its data to prompt an AI without permission).

---

## Architecture at a glance

One store, one role:

- **`data/shop.db`** (SQLite, never committed; `pod.db` in this file means this database) — started once from the `pod.db` kept in git. It is the system of record for both the analytical brain *and* human approval state. Eight tables capture the unbroken chain `research_runs → themes → etsy_probes → etsy_listings → concepts → design_briefs → lineage → listing_stats`. The `lineage` table carries `prompt_status / image_status / draft_status / publish_status` columns that drive every pipeline stage, plus the Etsy copy fields (`etsy_title`, `etsy_description`, `etsy_tags_json`).

The Streamlit app at `scripts/approve_app.py` is the **only** human-facing UI. It reads and writes `pod.db` directly. There is no Notion integration anywhere in the codebase.

Open the database with `db.connect(db.shop_path())`. Claude's scheduled tasks work only through the MCP tools in `scripts/claude_shop.py` (rules in `src/claude_work.py`), which cannot approve, reject or publish. Don't add a tool there that can, and don't give the tasks views or favorites.

---

## Weekly Flow

```
Mondays   Claude's shop-ideas task
          [CHECK 1: approve or reject each idea in the dashboard]
Weekdays  Claude: shop-designs → shop-copy → shop-review
Hourly    03_print_files.py → 06_printify_upload.py → 09_quality_checks.py
          [CHECK 2: approve or reject each finished product in the dashboard]
Daily     08_publish_etsy.py (approved products only), 07_track_stats.py, 11_daily_check.py
3-hourly  10_track_orders.py
```

The local app: `streamlit run scripts/approve_app.py` opens `http://localhost:8501`.
Pages: **Check 1: Ideas**, **Check 2: Final products**, **Listings** (products on the way to Etsy, with retry, and products Printify refused), **Orders**, **Stats**, **Weekly report**, **Schedule**. Buttons on each page run the next pipeline stage as a subprocess.

---

## Scripts

### `01_research.py` — themes → probes → mining → concepts → briefs
By default: themes → concepts → briefs from the brand voice, recent themes and rejections, with no Etsy calls; briefs carry `unknown` for demand and competition. With `RESEARCH_USE_ETSY=1` it is a six-stage Gemini + Etsy orchestrator. Reads the feedback signal from `pod.db` (cold-start sentinel on first run), generates `N_THEMES` themes split 40/40/20 across exploit/explore/underrepresented, fires Etsy probes on dual `sort_on` modes, mines saturation/volume/freshness/HHI/POD-feasibility per theme, extracts differentiated concepts, then ranks across themes into the final brief list.
- **Reads:** `pod.db` (`load_feedback_signal`), `GEMINI_API_KEY`; `ETSY_API_KEY` and `ETSY_SHARED_SECRET` only with `RESEARCH_USE_ETSY=1`
- **Writes:** `design_briefs.json`, `runs/<run_id>/{design_briefs.json, research_summary.md, raw/}`, rows into `research_runs / themes / etsy_probes / etsy_listings / concepts / design_briefs`
- **CLI:** `--dry-run`, `--cold-start`, `--seed`, `--n-themes`, `--listings-per-probe`, `--final-count`, `--db-path`

### `02_generate_prompts.py`
Reads `design_briefs.json`, calls Gemini for 5 prompts × 5 categories, and inserts one `lineage` row per prompt via `db.lineage_create()` (`prompt_status='unreviewed'`). The "top performers" priming context (`pod.db` listing_stats deltas) is used only with `RESEARCH_USE_ETSY=1`.
- **Reads:** `design_briefs.json`, `pod.db`, `GEMINI_API_KEY`
- **Writes:** new `lineage` rows, `prompts.json` (audit log), `notify_context.json`
- **APIs:** Gemini AI

### `03_print_files.py`
Turns Claude's saved SVG drawings (`designs` table) into print files, locally and for free. The logic is in `src/drawing.py`: `review()` runs the layout checks, `print_file()` renders with resvg in a separate process with a time limit. SVGs are untrusted, so only an allowed list of elements is accepted. Only fonts in `fonts/` (all SIL OFL) are used, never installed ones.
- **Reads:** `db.drawings_waiting(conn)`: approved ideas with a drawing and no `image_url`
- **Writes:** `data/designs/*.png`, `lineage.image_url` (as `designs/<name>.png`, relative to the database folder; use `print_prep.load_design` or `design_location`), `notify_context.json`. A drawing that fails is deleted, so the idea needs a new one.

### `04_generate_copy.py`
Generates Etsy product copy (title ≤140 chars, 3-4 sentence description, 13 tags ≤20 chars each) for every design that was not rejected. Uses the shared `gemini_client.generate_json` (JSON mode + model fallback chain).
- **Reads:** `pod.db` rows with an image and no copy (via `lineage_pending_for_stage('copy_gen')`)
- **Writes:** UPDATEs `lineage.etsy_title / etsy_description / etsy_tags_json`, `notify_context.json`
- **APIs:** Gemini AI

### `05_notify.py`
Sends a **multipart HTML email** after each pipeline phase. The daily check uses stage `daily`; the schedule sends no other email. Emails for the two checks deep-link to the matching dashboard page (`?tab=ideas`, `?tab=products`) at `LOCAL_APP_URL` (default `http://localhost:8501`).
- **Reads:** `notify_context.json` (`stage`, `count`, `detail`, `items`)
- **Stage values:** `"prompts"` (check 1) / `"drafts"` (check 2); any other stage gets a short update

### `06_printify_upload.py`
Creates Printify product drafts for every design with generated copy, and saves what check 2 shows: mockups, price and production cost. It also fills in drafts that are missing them (`mockup_sync`). It never publishes.
- **Reads:** `pod.db` rows with copy and no draft (via `lineage_pending_for_stage('draft_create')`)
- **Writes:** Printify draft products, UPDATEs `lineage.printify_draft_url / mockup_urls_json / price_cents / cost_cents / etsy_tags_json` + `draft_status='drafted'`, `product_failures`, `printify_create_attempts`, `notify_context.json`
- **Failures:** a product Printify refuses (a 4xx other than 401, 403, 404, 408, 429) or whose design can't be used is a `ProductProblem`: it goes to `product_failures` with the error, waits for its own next try (`schedule.products_for_printify`) and does not fail the run. Anything else (key, shop, timeouts, 5xx, no matching variants) fails the run as before.
- **No second draft:** a create request whose answer is lost (timeout, dropped connection or cut-off answer after connecting, 5xx, no product id) may still have made the product, so it stays in `printify_create_attempts` with the id of the image uploaded for it. Before creating that product again, 06 lists the shop's products and adopts the one that prints that image (by exact title, among unsaved drafts of the same shirt that are not on Etsy, only if Printify shows no image ids). A product saved for another row is never adopted. Several matches, or a match already on a sales channel, make it a `ProductProblem` until a person sorts it out in Printify. 06 never deletes a Printify product.
- **APIs:** Printify

### `08_publish_etsy.py`
Publishes products approved at check 2 to Etsy through Printify, then waits up to 3 minutes for Printify to report each Etsy listing. The logic is in `src/publishing.py`.
- **Order per product:** stop if `quality.publish_blockers` returns anything; ask Printify for the product; if it is already linked or publishing, follow it and don't send it; save the approved title, description, tags and price to Printify and verify them; re-check approval and claim the product in one transaction; send the publish request.
- **Never twice:** the claim (`etsy_publish_jobs.state='sent'`) is written before the request. An unclear reply (timeout, 5xx) keeps the claim, so it is never re-sent automatically. Only definite refusals return to `failed`.
- **States:** `failed` (retried next run, up to 5 attempts), `sent`, `live`, `needs_attention` (a person decides on the Listings page, or with `--retry LINEAGE_ID`).
- **CLI:** `--check-only` confirms earlier sends without publishing.
- **Writes:** `etsy_publish_jobs`, `etsy_listing_url`, and `publish_status='published'` once the listing exists, `notify_context.json`
- **APIs:** Printify

### `07_track_stats.py`
Two passes against `pod.db`:
1. **Auto-detect Etsy URLs** — for every row in `draft_status='drafted'` with no `etsy_listing_url`, query the user's active Etsy shop listings (`/shops/{shop_id}/listings/active`), match by `etsy_title`, and UPDATE `etsy_listing_url` + `draft_status='published'`. **This eliminates the manual paste step.**
2. **Stats sync** — for every row with an `etsy_listing_url`, fetch live views/favorites and append a `listing_stats` snapshot. `db.record_stats()` computes `views_delta / favorites_delta` against the previous snapshot for the same `lineage_id`.
- **Reads:** `pod.db`, `ETSY_API_KEY`, `ETSY_ACCESS_TOKEN`, `ETSY_SHOP_ID`
- **Writes:** UPDATE on `lineage`, INSERT into `listing_stats`
- **APIs:** Etsy v3

### The schedule (`src/schedule.py`, `docs/schedule.md`)
`setup_schedule.py on` makes the computer (Task Scheduler or launchd) start `run_schedule.py` every hour; `schedule.tick` runs the jobs in `schedule.JOBS` that are due and records each in `job_runs`. Add scheduled work as a `Job` there, not as a second system task.
- A lock file next to the database allows one run at a time. Dashboard buttons for these scripts must use `_run_job` (`run_schedule.py --now JOB`), or products can be created twice.
- Scheduled publishing is off unless `POD_SCHEDULE_PUBLISHING=1`. It only starts 08, which enforces check 2.
- Scripts it runs must exit non-zero when the run failed; the last printed line becomes the message.
- A setting in `Job.optional` that is missing skips the job (`job_runs.skipped=1`, `ok=1`): it is shown as skipped and never counts towards the back-off. Only `stats` uses it, for the Etsy keys. `Job.needs` still fails the job.
- One product's problem must not fail a job. 06 records it in `product_failures`; such a product is retried like an hourly job (next runs, then once a day after `TRIES` failures in a row) and shown on the Listings page and in the daily check.

### `10_track_orders.py`
Reads all orders from Printify into `orders` and `order_items` (`src/orders.py`). Read-only. Never store buyer details, and don't give sales to Claude's tasks unless the owner decides so.

### `11_daily_check.py`
Judges the shop's state and the job runs (`src/daily_check.py`), saves `daily_checks`, and emails once through 05 when something needs the owner.

### Print files and shirt colors (`src/print_prep.py`)
Saves and loads print files. `06` offers each product only on the colors in `POD_VARIANT_COLORS` where the design can be seen and, for Claude's drawings, all text can be read. Black lettering is not sold on black shirts.

### `09_quality_checks.py` — policy and quality checks
Runs after 06 and before the final human check, on every unpublished product whose checks are missing, out of date, or could not run (`--recheck` for all). Logic is in `src/quality/`: `checks.py` (pure rules), `terms.py` (blocked and ambiguous brand names), `service.py` (runs and stores), `panel.py` (Streamlit view).
- **Checks:** AI and production partner disclosure, title and tag limits, brand names and slogans, image text against the slogan, layout, resolution, transparency, and shirt colors. They read `pod.db`, which is what gets published.
- **Severities:** `warn` never blocks. `fail` and `error` (a check could not run) block.
- **Gate:** call `src.quality.publish_blockers(conn, lineage_id)` right before publishing. A non-empty list means do not publish. A product that changed since its check is blocked.
- **Reads:** `pod.db`, `GEMINI_API_KEY`, `ETSY_PRODUCTION_PARTNER_CONFIRMED`, `POD_PRINT_WIDTH_IN`, `POD_PRINT_SCALE`, `POD_VARIANT_COLORS`
- **Writes:** `product_checks`

### `approve_app.py` — dashboard for the two human checks
Streamlit single-file UI. Run with `streamlit run scripts/approve_app.py`.
- Check 1 shows the idea, its market research and the image prompt. Check 2 shows the design, Printify mockups, title, description, tags, price and cost.
- Text and price can be edited. Edits must be saved before Approve is enabled. Edits are saved to `pod.db` only, so script 08 sends them to Printify before publishing.
- Approvals are one item at a time on purpose: Etsy requires individual human review. Don't add bulk approval.
- Reads and writes only through `src/db.py` helpers.

### Claude's scheduled tasks (`claude_tasks/`, `docs/claude_tasks.md`)
Five skills (`shop-ideas`, `shop-designs`, `shop-copy`, `shop-review`, `shop-report`) that run in the Claude desktop app. `scripts/setup_claude_tasks.py` installs them, the tool server and the limits in a folder outside this repository. `claude_tasks/guard.py` refuses every other tool, and Etsy as a research source. After changing a skill or the guard's skill list, run the setup again.
- **Writes:** `lineage`, `designs`, `concepts.research_note` (shown at check 1), `claude_reviews` (advice at check 2, never blocks), `shop_reports` (dashboard page Weekly report)

### Shared modules
- `gemini_client.py` — `generate_json(client, prompt, *, schema=..., model=..., temperature=...)` with model fallback chain. Use everywhere; do not import `google.generativeai` directly.
- `etsy_client.py` — token-bucket rate limiter (5 rps default), persistent daily quota in `<cache_dir>/quota.json`, sha256 cache keys, 24h TTL, 4-attempt backoff honoring `Retry-After`, MAX_OFFSET=12000, dual `sort_on` exposed to callers.
- `schemas.py` — Pydantic v2 models: `EtsyListing`, `Evidence`, `DesignBrief` (carries `brief_id / concept_id / theme_id / run_id` UUIDs), `DesignBriefContent`, `ResearchRun`.
- `src/db.py` — typed `connect`, `run_migrations`, dataclass insert helpers (`Theme`, `EtsyProbe`, `EtsyListingRow`, `Concept`, `DesignBriefRow`), **lineage helpers** (`lineage_create`, `lineage_upsert`, `lineage_set_prompt_status / set_image_status / set_draft_status / set_publish_status`, `lineage_pending_for_stage`, `lineage_assert_approved`, `product_review_problems`), `record_stats`, `load_feedback_signal`.
- `src/research/{feedback,themes,probes,mining,concepts,synthesis}.py` — pure stage modules, each takes a `gen_fn` callable so they're trivially mockable.

### `test_pipeline.py`
Inspection + validation + dry-run tool. Pure pod.db reads (with one exception: `dry-run` calls Gemini for previews). Does not modify any pipeline state.

---

## Approval state

The `lineage` table carries four status columns. The first and last are the human checks:

| Column | Values | Set by |
|---|---|---|
| `prompt_status` (**check 1**) | `unreviewed` / `approved` / `rejected` | dashboard |
| `image_status`  | `unreviewed` / `approved` / `rejected` | automatic. `rejected` stops the item; anything else continues to check 2 |
| `draft_status`  | `pending` / `drafted` / `published`    | 06 sets `drafted`; 07 sets `published` |
| `publish_status` (**check 2**) | `unreviewed` / `approved` / `rejected` / `published` | dashboard; 08 sets `published` |

Rules enforced in `src/db.py`:
- `lineage_pending_for_stage(stage)` is the single helper that returns "what's ready for stage X". `image_gen` needs check 1; `publish` needs both checks.
- `lineage_set_publish_status` refuses `approved` for an incomplete product and `published` without an approval.
- Changing an approved idea or product through `lineage_upsert` sends it back to its check, so what is published is what was approved.
- `lineage_upsert` refuses the two check columns.


---

## Testing & Debugging

All commands run from the repo root. Requires `.env` (see Environment Variables).

### Inspect pipeline state
```bash
# Full report: checkpoint files + pod.db pipeline state
python scripts/test_pipeline.py
python scripts/test_pipeline.py files
python scripts/test_pipeline.py state         # pod.db pipeline state (replaces the old `notion` subcommand)
python scripts/test_pipeline.py db            # honors POD_DB_PATH

# Walk a single brief: RUN → THEME → CONCEPT → BRIEF → LINEAGE → stats
python scripts/test_pipeline.py lineage <brief_id>
```

### Validate before running a step
```bash
python scripts/test_pipeline.py validate 01   # env vars only
python scripts/test_pipeline.py validate 02   # design_briefs.json + env vars
python scripts/test_pipeline.py validate 03   # drawings waiting
python scripts/test_pipeline.py validate 04   # pod.db rows ready + env vars
python scripts/test_pipeline.py validate 06   # pod.db rows ready + env vars
python scripts/test_pipeline.py validate 07   # pod.db rows ready + env vars
```

### Preview AI output without saving (tune prompts here)
```bash
python scripts/test_pipeline.py dry-run 01    # one cold-start theme + concept round-trip
python scripts/test_pipeline.py dry-run 02    # one prompt per category
python scripts/test_pipeline.py dry-run 04    # title/description/tags for first design waiting for copy
```

### Run the unit + integration suite
```bash
pytest tests/                                  # test_two_checks.py covers both human checks
```

### Run a step manually
```bash
python scripts/01_research.py                  # ideas from the shop's niches
python scripts/01_research.py --cold-start     # ignore stats, all-explore generation
python scripts/02_generate_prompts.py
python scripts/03_print_files.py
python scripts/04_generate_copy.py
python scripts/06_printify_upload.py
python scripts/07_track_stats.py
streamlit run scripts/approve_app.py           # the human approval UI
```

### Cold-start vs. warm-start
- **Cold start** — `listing_stats` is empty (or `--cold-start` is passed). All themes go to EXPLORE; no `seeded_from`.
- **Warm start** — populated stats and `RESEARCH_USE_ETSY=1`. Themes split 40/40/20: EXPLOIT (riffs on top winning briefs), EXPLORE (novel cultural tensions, deduped against last 8 weeks via TF-IDF cosine ≥0.85), UNDERREPRESENTED (categories with low publish count).

---

## Environment Variables

| Variable | Required By | Purpose |
|---|---|---|
| `GEMINI_API_KEY` | 01, 02, 04, and 09 for designs without a drawing | Google Gemini AI. The default model needs billing on the Google project |
| `MODEL_RESEARCH`, `MODEL_PROMPTS`, `MODEL_COPY`, `MODEL_VISION` | 01, 02, 04, 09 (optional) | Model for each step. Defaults are in `src/models.py` |
| `GMAIL_USER` | 05 | Gmail send address |
| `GMAIL_APP_PASSWORD` | 05 | Gmail app password |
| `LOCAL_APP_URL` | 05 (optional) | Override the deep-link in emails (default `http://localhost:8501`) |
| `PRINTIFY_API_KEY` | 06, 08, 10 | Printify API |
| `PRINTIFY_SHOP_ID` | 06, 08, 10 | Printify shop ID |
| `PRINTIFY_BLUEPRINT_ID`, `PRINTIFY_PRINT_PROVIDER_ID`, `POD_PRICE_CENTS`, `POD_VARIANT_SIZES` | 06 (optional) | The shirt, its print provider, price and sizes. Blank means the default |
| `POD_VARIANT_COLORS`, `POD_PRINT_SCALE` | 06, 09, Claude's tools (optional) | Shirt colors offered, and how much of the print area the design fills. Blank means the default |
| `POD_SCHEDULE_PUBLISHING` | schedule (optional) | `1` lets the schedule publish approved products daily. Off by default |
| `RESEARCH_USE_ETSY` | 01, 02 (optional) | `1` lets idea generation use Etsy listings, views and favorites. Off by default; needs Etsy's permission |
| `ETSY_API_KEY` | 07 (01 with `RESEARCH_USE_ETSY=1`) | Etsy keystring (`x-api-key`). Without it the schedule skips the stats job |
| `ETSY_SHARED_SECRET` | 07 (01 with `RESEARCH_USE_ETSY=1`) | Etsy shared secret; sent with the keystring as `keystring:secret`, required by Etsy since 2026-02-09 |
| `ETSY_REFRESH_TOKEN` | 07 | Etsy OAuth refresh token (90 days); exchanged for an access token on every run |
| `ETSY_ACCESS_TOKEN` | 07 | Etsy OAuth2 bearer token (scope `listings_r`) |
| `ETSY_SHOP_ID` | 07 (optional) | Numeric Etsy shop ID — required for the auto-detect step that eliminates the Thursday URL paste |
| `ETSY_PRODUCTION_PARTNER_CONFIRMED` | 09 + local app | Set to `1` once a production partner named "Printify" exists in the Etsy shop. Products are blocked until then |
| `POD_PRINT_WIDTH_IN` | 09 + local app (optional) | Print area width in inches, for DPI (default 12) |
| `POD_DB_PATH` | every script + local app | Use another database file instead of `data/shop.db` (optional) |

`tests/test_settings.py` checks that every setting the code reads is in `.env.example`, and that a blank line there means the default.

---

## GitHub Actions Workflows

`tests.yml` runs the test suite on every pull request and push to master. It uses no secrets. There are no scheduled workflows, because GitHub cannot reach the database on the owner's computer.

---

## `pod.db` schema (migrations/)

Nine tables, one analytical brain. `schema_migrations` is bootstrapped in code; `.sql` files in `migrations/` apply in lexical order on every `db.run_migrations(conn)`.

- `research_runs` — one row per `01_research.py` invocation (config_json, brand_voice, started_at/finished_at)
- `themes` — Gemini-generated themes per run (`seeded_from`, `parent_brief_id`, dedup notes)
- `etsy_probes` — one row per (theme, query, sort_on); raw response dumped under `runs/<run_id>/raw/`
- `etsy_listings` — all listings ever seen, keyed by `(listing_id, probe_id)`
- `concepts` — Gemini-extracted per-theme concepts; `selected=1` once promoted to a brief
- `design_briefs` — final ranked briefs; mirrors `design_briefs.json` row-for-row
- `lineage` — one row per design candidate; carries `lineage_id` (synthetic UUID, primary key), `brief_id`, `prompt_text / image_url / printify_draft_url / etsy_listing_url`, the four status columns, the Etsy copy fields, and the price, cost and mockups shown at check 2. **System of record for human approval state.**
- `listing_stats` — append-only stats snapshots; `views_delta` / `favorites_delta` computed against the previous snapshot for the same `lineage_id`
- `designs` — SVG drawings by Claude for approved ideas; the source of each print file
- `claude_reviews`, `shop_reports` — Claude's notes on finished products, and its weekly reports
- `job_runs`, `schedule_heartbeat`, `daily_checks` — what the schedule ran (or skipped), when it last started, and the daily results
- `product_failures` — products 06 could not create for a reason of their own, with the error and how many tries in a row failed
- `printify_create_attempts` — create requests 06 sent whose outcome is not known yet, with the uploaded image's id, so the next run looks for the product before creating it again
- `orders`, `order_items` — orders from Printify without buyer details
- `product_checks` — latest policy and quality results per product, with a hash of the content that was checked

Migration `0002_local_approval.sql` renamed the historical `notion_page_id` column to `lineage_id`, added the three status columns + Etsy copy fields, added indexes, and backfilled historical rows so the feedback signal keeps working. `0004_publish_automation.sql` added `publish_status`. `0006_two_checks.sql` added `price_cents`, `cost_cents` and `mockup_urls_json`.

---

## Code Conventions

- Python 3.11+, procedural scripts; classes only inside `src/` modules where state warrants it
- HTTP calls via `requests`; always call `.raise_for_status()`
- Secrets via `os.environ.get(...)` only — never hardcoded
- Gemini calls go through `gemini_client.generate_json` (JSON mode + fallback chain), with `model=model_for("<step>")` from `src/models.py`
- All pipeline scripts read pending work via `db.lineage_pending_for_stage(stage)` — never write a custom `WHERE prompt_status = ...` query in script code
- Status writes go through `db.lineage_set_*` helpers (CHECK constraints reject typos)

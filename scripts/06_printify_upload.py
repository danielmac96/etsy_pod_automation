"""Create Printify product drafts — complete Etsy-ready listings.

Each draft carries the full AI-generated Etsy copy (title, description,
13 SEO tags) plus the configured variant grid. Its mockups, price and cost
are saved to pod.db for the final-product check in the dashboard. Nothing is
published here.

Product economics are user-defined via env (see .env.example):
  PRINTIFY_BLUEPRINT_ID / PRINTIFY_PRINT_PROVIDER_ID — catalog choice
  POD_PRICE_CENTS                                    — retail price per variant
  POD_VARIANT_COLORS / POD_VARIANT_SIZES             — the enabled color × size grid;
                                                       a design skips colors it can't be seen on
  POD_PRINT_SCALE                                    — front print-area scale (0–1)

A product that Printify refuses, or whose design can't be used, waits on its own with
Printify's answer on the dashboard's Listings page; the others carry on and the run still
counts as having worked. The run fails (exit code 1) only for problems that are not about
one product, such as a bad API key or Printify not answering. See docs/schedule.md.
"""
import base64
import json
import os
import sys
from pathlib import Path

import requests
from dotenv import load_dotenv

SCRIPT_DIR = Path(__file__).resolve().parent
PROJECT_ROOT = SCRIPT_DIR.parent
sys.path.insert(0, str(PROJECT_ROOT))
from src import db
from src import printify
from src import schedule
from src.drawing import BadDrawing
from src.print_prep import is_web, load_design, sellable_colors

load_dotenv()

PRINTIFY_KEY = os.environ["PRINTIFY_API_KEY"]
SHOP_ID = os.environ["PRINTIFY_SHOP_ID"]
DB_PATH = db.shop_path()


def _setting(name: str, default: str) -> str:
    """A blank line in .env means the default, as in 09 and the Claude tools."""
    return (os.environ.get(name) or "").strip() or default


BLUEPRINT_ID = int(_setting("PRINTIFY_BLUEPRINT_ID", "6"))            # Gildan 5000
PRINT_PROVIDER_ID = int(_setting("PRINTIFY_PRINT_PROVIDER_ID", "99")) # Printify Choice
PRICE_CENTS = int(_setting("POD_PRICE_CENTS", "2499"))
VARIANT_COLORS = [c for c in _setting("POD_VARIANT_COLORS", "Black,White").split(",") if c.strip()]
VARIANT_SIZES = [s for s in _setting("POD_VARIANT_SIZES", "S,M,L,XL").split(",") if s.strip()]
PRINT_SCALE = float(_setting("POD_PRINT_SCALE", "0.8"))

pfy_headers = printify.headers(PRINTIFY_KEY)

conn = db.connect(DB_PATH)
db.run_migrations(conn)


def save_review_fields(lineage_id: str, product: dict, **extra) -> None:
    """Store what check 2 shows. Mockups can lag behind the product, so fetch it
    again once; the mockup_sync pass below retries on the next run."""
    fields = printify.product_review_fields(product)
    if "mockup_urls_json" not in fields:
        try:
            product = printify.get_product(PRINTIFY_KEY, SHOP_ID, product["id"])
            fields = printify.product_review_fields(product)
        except requests.RequestException as e:
            print(f"Could not load mockups for {lineage_id[:8]}: {e}")
    db.lineage_upsert(conn, lineage_id, **fields, **extra)


class ProductProblem(Exception):
    """About this one product: Printify refused it, or its design can't be used."""


# Answers about the key, the shop or Printify itself, not about the product that was sent.
NOT_ABOUT_THE_PRODUCT = {401, 403, 404, 408, 429}


def post(path: str, payload: dict) -> requests.Response | None:
    """None, after printing why, when Printify could not be reached or did not work.
    Raises ProductProblem when Printify refused what was sent."""
    try:
        r = requests.post(f"{printify.API_BASE}{path}", headers=pfy_headers, json=payload,
                          timeout=120)
    except requests.RequestException as e:
        print(f"Printify could not be reached ({type(e).__name__})")
        return None
    if not r.ok:
        why = f"Printify refused {path.split('/')[-1]}: {r.status_code} {r.text[:500]}"
        print(why)
        if 400 <= r.status_code < 500 and r.status_code not in NOT_ABOUT_THE_PRODUCT:
            raise ProductProblem(why)
        return None
    return r


# Drafts whose mockups or price were never saved, before any new drafts.
for row in db.lineage_pending_for_stage(conn, "mockup_sync"):
    product_id = printify.extract_product_id(row["printify_draft_url"])
    if not product_id:
        continue
    try:
        product = printify.get_product(PRINTIFY_KEY, SHOP_ID, product_id)
    except requests.RequestException as e:
        print(f"Could not load mockups for {row['lineage_id'][:8]}: {e}")
        continue
    fields = printify.product_review_fields(product)
    if row["price_cents"]:
        fields.pop("price_cents", None)  # keep a price edited in the dashboard
    db.lineage_upsert(conn, row["lineage_id"], **fields)

# Products that failed on their own wait for their next try (src/schedule.py).
candidates = schedule.products_for_printify(conn)
resting = len(db.lineage_pending_for_stage(conn, "draft_create")) - len(candidates)

drafts_created = 0
failed = 0          # not about one product: the run fails
refused = 0         # about one product: it waits, the run goes on
draft_items: list[dict] = []
enabled_variants: list[dict] = []

if candidates:
    # One catalog lookup covers every product this run (same blueprint/provider).
    variants_resp = requests.get(
        f"{printify.API_BASE}/catalog/blueprints/{BLUEPRINT_ID}"
        f"/print_providers/{PRINT_PROVIDER_ID}/variants.json",
        headers=pfy_headers,
        timeout=30,
    )
    variants_resp.raise_for_status()
    all_variants = variants_resp.json().get("variants", [])
    enabled_variants = printify.select_variants(
        all_variants,
        colors=VARIANT_COLORS,
        sizes=VARIANT_SIZES,
        price_cents=PRICE_CENTS,
    )
    if not enabled_variants:
        print(f"No variants matched colors={VARIANT_COLORS} sizes={VARIANT_SIZES}! "
              f"Available titles: {[v.get('title') for v in all_variants[:10]]}")
        # A failed run, so the schedule and the daily check show it.
        raise SystemExit("No Printify variants match POD_VARIANT_COLORS and POD_VARIANT_SIZES "
                         "in .env, so no product was created.")

def create_product(row) -> bool:
    """True when the draft was made, False when the run should count as failed.
    Raises ProductProblem for a problem with this product only."""
    lineage_id = row["lineage_id"]
    etsy_title = (row["etsy_title"] or "").strip() or "shirt-design"
    etsy_description = (row["etsy_description"] or "").strip()
    try:
        etsy_tags = json.loads(row["etsy_tags_json"] or "[]")
    except (json.JSONDecodeError, TypeError):
        etsy_tags = []
    img_url = row["image_url"] or ""

    try:
        image = load_design(img_url)
        colors = sellable_colors(image, VARIANT_COLORS, db.drawing_svg(conn, lineage_id))
    except (requests.RequestException, OSError, RuntimeError, BadDrawing) as e:
        raise ProductProblem(f"The design could not be read ({type(e).__name__}).") from None
    variants = printify.select_variants(
        all_variants, colors=colors, sizes=VARIANT_SIZES, price_cents=PRICE_CENTS)
    if not variants:
        raise ProductProblem(f"The design can't be seen on any of {', '.join(VARIANT_COLORS)}.")

    safe_name = "".join(c if c.isalnum() or c in " -_" else "_" for c in etsy_title)[:80]

    img_upload = post("/uploads/images.json", {
        "file_name": f"{safe_name}.png",
        **({"url": img_url} if is_web(img_url)
           else {"contents": base64.b64encode(image).decode("ascii")})})
    if img_upload is None:
        return False
    upload_body = img_upload.json()
    printify_image_id = upload_body.get("id")
    if not printify_image_id:
        print(f"Printify image upload missing id: {upload_body}")
        return False

    payload = printify.build_product_payload(
        title=etsy_title,
        description=etsy_description,
        tags=etsy_tags,
        blueprint_id=BLUEPRINT_ID,
        print_provider_id=PRINT_PROVIDER_ID,
        variants=variants,
        image_id=printify_image_id,
        print_scale=PRINT_SCALE,
    )
    product_resp = post(f"/shops/{SHOP_ID}/products.json", payload)
    if product_resp is None:
        return False
    product = product_resp.json()
    pid = product.get("id")
    if not pid:
        print(f"Printify product missing id: {product}")
        return False

    draft_url = f"https://printify.com/app/shop/{SHOP_ID}/products/{pid}/edit"

    # Save the draft link first, so a later failure can't create it twice.
    db.lineage_upsert(conn, lineage_id, printify_draft_url=draft_url)
    db.lineage_set_draft_status(conn, lineage_id, "drafted")
    save_review_fields(
        lineage_id, product,
        etsy_tags_json=json.dumps(printify.sanitize_etsy_tags(etsy_tags)),
    )
    draft_items.append({
        "lineage_id": lineage_id,
        "etsy_title": etsy_title,
        "printify_draft_url": draft_url,
    })
    print(f"Draft created: {draft_url}")
    return True


for row in candidates:
    if not enabled_variants:
        break
    lineage_id = row["lineage_id"]
    if not row["image_url"]:
        print(f"Skip {lineage_id[:8]}: missing image_url")
        continue
    try:
        created = create_product(row)
    except ProductProblem as e:
        refused += 1
        tries = db.product_failure_record(conn, lineage_id, str(e))
        print(f"::warning::{lineage_id[:8]} waits for another try ({tries} failed so far): {e}")
        continue
    if created:
        drafts_created += 1
        db.product_failure_clear(conn, lineage_id)
    else:
        failed += 1

conn.close()

with open("notify_context.json", "w") as f:
    json.dump({
        "count": drafts_created,
        "stage": "drafts",
        "detail": (
            f"{drafts_created} finished product(s) from {len(candidates)} design(s) "
            f"are waiting for your final check. Nothing is published to Etsy until "
            f"you approve it."
        ),
        "items": draft_items,
    }, f)

if failed:
    print(f"\n{drafts_created}/{len(candidates)} Printify drafts created.")
    raise SystemExit(f"{failed} of {len(candidates)} products could not be created in Printify.")
waiting = refused + resting
print(f"\nDone. {drafts_created}/{len(candidates)} Printify drafts created."
      + (f" {waiting} product(s) wait for another try; the Listings page says why."
         if waiting else ""))

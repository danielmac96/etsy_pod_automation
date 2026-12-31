"""Thin Printify v1 API helpers shared by 06 (draft), 08 (publish) and 10 (orders).

Publishing through the API is what removes the manual "open Printify and
click Publish" step: Printify pushes the product to the connected Etsy
sales channel using the shop's publish defaults (listing state, shipping
profile, etc. are configured once in Printify → Manage My Stores).
"""
from __future__ import annotations

import json
import re
import time
from typing import Optional

import requests

API_BASE = "https://api.printify.com/v1"

# 06 stores printify_draft_url as .../shop/{shop_id}/products/{product_id}/edit
_PRODUCT_ID_RE = re.compile(r"/products/([0-9a-fA-F]+)")


def headers(api_key: str) -> dict:
    return {"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"}


def extract_product_id(draft_url: str | None) -> Optional[str]:
    """Pull the Printify product id back out of a stored draft URL."""
    if not draft_url:
        return None
    m = _PRODUCT_ID_RE.search(draft_url)
    return m.group(1) if m else None


def external_of(product: dict) -> dict:
    """The sales-channel link Printify sets once a product is published.
    Printify's docs show it both as an object and as a one-item list."""
    ext = product.get("external")
    if isinstance(ext, list):
        ext = ext[0] if ext else None
    return ext if isinstance(ext, dict) and (ext.get("id") or ext.get("handle")) else {}


def etsy_url(external: dict) -> Optional[str]:
    """Etsy listing URL from the product's link, or None if it isn't clear."""
    m = re.search(r"etsy\.com/(?:[\w-]+/)*listing/(\d+)", str(external.get("handle") or ""))
    listing_id = m.group(1) if m else str(external.get("id") or "")
    return f"https://www.etsy.com/listing/{listing_id}" if listing_id.isdigit() else None


def never_sent(e: requests.RequestException) -> bool:
    """True when the connection was never made, so nothing can have happened."""
    return isinstance(e, requests.ConnectTimeout)


class Client:
    """Printify calls used for publishing.

    Reads and product updates are safe to repeat, so they are retried on
    timeouts, 429 and 5xx. The publish request is only repeated after a 429,
    where Printify has said it did nothing.
    """

    def __init__(self, api_key: str, shop_id: str, *, session=None, sleep=time.sleep,
                 tries: int = 3):
        self.shop_id = str(shop_id)
        self.session = session or requests.Session()
        self.sleep = sleep
        self.tries = tries
        self._headers = headers(api_key)

    def _call(self, method: str, path: str, *, json=None, repeatable: bool = True) -> dict:
        for attempt in range(1, self.tries + 1):
            last = attempt == self.tries
            try:
                r = self.session.request(method, f"{API_BASE}{path}", headers=self._headers,
                                         json=json, timeout=60)
            except (requests.ConnectionError, requests.Timeout):
                if last or not repeatable:
                    raise
                self.sleep(2 ** attempt)
                continue
            retry = r.status_code == 429 or (repeatable and r.status_code >= 500)
            if retry and not last:
                after = r.headers.get("Retry-After", "")
                self.sleep(min(int(after), 60) if after.isdigit() else 2 ** attempt)
                continue
            r.raise_for_status()
            return r.json() if r.text else {}
        raise AssertionError("unreachable")

    def sales_channel(self) -> Optional[str]:
        shops = self._call("GET", "/shops.json")
        return next((s.get("sales_channel") for s in shops
                     if str(s.get("id")) == self.shop_id), None)

    def get_product(self, product_id: str) -> dict:
        return self._call("GET", f"/shops/{self.shop_id}/products/{product_id}.json")

    def update_product(self, product_id: str, payload: dict) -> dict:
        return self._call("PUT", f"/shops/{self.shop_id}/products/{product_id}.json", json=payload)

    def orders(self):
        """Every order of the shop, page by page. Without a page count in the answer,
        it reads on until a page is empty or repeats."""
        page, seen = 1, set()
        while True:
            body = self._call("GET", f"/shops/{self.shop_id}/orders.json?page={page}")
            found = [o for o in body["data"] if o["id"] not in seen]
            seen.update(o["id"] for o in found)
            yield from found
            if not found or page == body.get("last_page"):
                return
            page += 1

    def publish(self, product_id: str) -> dict:
        return self._call(
            "POST", f"/shops/{self.shop_id}/products/{product_id}/publish.json",
            json={"title": True, "description": True, "images": True, "variants": True,
                  "tags": True, "keyFeatures": True, "shipping_template": True},
            repeatable=False)


def sanitize_etsy_tags(tags: list) -> list[str]:
    """Enforce Etsy tag constraints: max 13 tags, ≤20 chars each, no dupes/blanks."""
    out: list[str] = []
    seen: set[str] = set()
    for t in tags:
        tag = str(t).strip()[:20]
        key = tag.lower()
        if tag and key not in seen:
            seen.add(key)
            out.append(tag)
        if len(out) == 13:
            break
    return out


def select_variants(
    all_variants: list[dict],
    *,
    colors: list[str],
    sizes: list[str],
    price_cents: int,
) -> list[dict]:
    """Filter a blueprint's variant catalog down to the configured
    color × size grid (Printify titles them '{Color} / {Size}')."""
    wanted = {f"{c.strip()} / {s.strip()}".lower() for c in colors for s in sizes}
    return [
        {"id": v["id"], "price": price_cents, "is_enabled": True}
        for v in all_variants
        if v.get("title", "").lower() in wanted
    ]


def build_product_payload(
    *,
    title: str,
    description: str,
    tags: list[str],
    blueprint_id: int,
    print_provider_id: int,
    variants: list[dict],
    image_id: str,
    print_scale: float = 0.8,
) -> dict:
    """Full Printify product-create payload. description + tags are what
    make the eventual Etsy listing publish complete — Printify forwards
    both to Etsy on publish."""
    variant_ids = [v["id"] for v in variants]
    return {
        "title": title,
        "description": description,
        "tags": sanitize_etsy_tags(tags),
        "blueprint_id": blueprint_id,
        "print_provider_id": print_provider_id,
        "variants": variants,
        "print_areas": [
            {
                "variant_ids": variant_ids,
                "placeholders": [
                    {
                        "position": "front",
                        "images": [
                            {"id": image_id, "x": 0.5, "y": 0.5,
                             "scale": print_scale, "angle": 0}
                        ],
                    }
                ],
            }
        ],
    }


def get_product(api_key: str, shop_id: str, product_id: str, *, timeout: int = 60) -> dict:
    r = requests.get(
        f"{API_BASE}/shops/{shop_id}/products/{product_id}.json",
        headers=headers(api_key),
        timeout=timeout,
    )
    r.raise_for_status()
    return r.json()


def product_review_fields(product: dict) -> dict:
    """Lineage fields for check 2 from a Printify product response.

    Mockups selected for publishing win over the rest, default first. cost_cents
    is the highest production cost among the enabled variants. Values Printify
    has not returned yet (mockups can lag) are left out.
    """
    images = [i for i in product.get("images") or [] if i.get("src")]
    images = [i for i in images if i.get("is_selected_for_publishing")] or images
    images.sort(key=lambda i: not i.get("is_default"))
    mockups = list(dict.fromkeys(i["src"] for i in images))
    enabled = [v for v in product.get("variants") or [] if v.get("is_enabled")]
    prices = [v["price"] for v in enabled if v.get("price")]
    costs = [v["cost"] for v in enabled if v.get("cost")]

    fields: dict = {}
    if mockups:
        fields["mockup_urls_json"] = json.dumps(mockups)
    if prices:
        fields["price_cents"] = min(prices)
    if costs:
        fields["cost_cents"] = max(costs)
    return fields


# ── a create request whose outcome is unknown (06) ───────────────────────────
#
# Printify's create-product request has no idempotency key, and the repository has no
# confirmed field for an id of our own that Printify keeps without sending it to Etsy (tags,
# title and description all go to Etsy on publish). What does identify the product is the
# image: 06 uploads a new image for every create request and puts its id in the product's
# print_areas. So the image id is the key. Printify's product example shows those ids under
# print_areas[].placeholders[].images[].id; if the listed products carry no image ids at all,
# that shape was wrong and the exact title is used instead, more narrowly.

def unclear_outcome(e: requests.RequestException | None = None, status: int | None = None) -> bool:
    """True when a request may have reached Printify and been carried out: a timeout or
    dropped connection after connecting, an answer cut off while it was read, or a 5xx
    answer. A refusal (4xx) and a connection that was never made are clear: nothing was done."""
    if e is not None:
        # requests reads the whole answer inside post(), so a connection that drops while the
        # body arrives raises ChunkedEncodingError or ContentDecodingError, after Printify
        # has already done the work.
        return isinstance(e, (requests.ConnectionError, requests.Timeout,
                              requests.exceptions.ChunkedEncodingError,
                              requests.exceptions.ContentDecodingError)) and not never_sent(e)
    return status is not None and status >= 500


def shop_products(api_key: str, shop_id: str, *, timeout: int = 60) -> list[dict]:
    """Every product in the shop, page by page, until a page is empty, repeats or is the last."""
    products: list[dict] = []
    page, seen = 1, set()
    while True:
        r = requests.get(f"{API_BASE}/shops/{shop_id}/products.json?limit=50&page={page}",
                         headers=headers(api_key), timeout=timeout)
        r.raise_for_status()
        body = r.json()
        data = body.get("data") if isinstance(body, dict) else body
        found = [p for p in data or [] if isinstance(p, dict) and p.get("id") not in seen]
        seen.update(p.get("id") for p in found)
        products.extend(found)
        if not found or (isinstance(body, dict) and page == body.get("last_page")):
            return products
        page += 1


def image_ids(product: dict) -> set[str]:
    """Ids of the uploaded images a product prints."""
    return {str(image["id"])
            for area in product.get("print_areas") or [] if isinstance(area, dict)
            for holder in area.get("placeholders") or [] if isinstance(holder, dict)
            for image in holder.get("images") or [] if isinstance(image, dict) and image.get("id")}


def made_by_request(products: list[dict], *, image_id: str, title: str, blueprint_id: int,
                    known_ids: set[str]) -> list[dict]:
    """The shop's products that an earlier create request with this image and title may have
    made. One product means adopt it, none means it was not made, more than one is for a
    person to sort out in Printify.

    By the image id when the listed products show image ids. Otherwise by exact title, only
    among drafts not saved for another product, not on a sales channel, and of the same shirt.
    """
    if any(image_ids(p) for p in products):
        # A product already saved for another row is that row's, even if it prints this image.
        return [p for p in products
                if str(image_id) in image_ids(p) and str(p.get("id")) not in known_ids]
    return [p for p in products
            if p.get("title") == title
            and str(p.get("id")) not in known_ids
            and not external_of(p)
            and p.get("blueprint_id") in (None, blueprint_id, str(blueprint_id))]

"""06 never makes a second Printify draft of a design because an answer got lost.

A create request that times out, loses its connection or gets a 5xx may still have made the
product. The next run looks for it in the shop before creating again. No network: a
stand-in for Printify keeps the shop's products.
"""
from __future__ import annotations

import json
import os
import runpy
from pathlib import Path
from types import SimpleNamespace

import pytest
import requests

from src import db, print_prep, printify

ROOT = Path(__file__).resolve().parent.parent


@pytest.fixture
def conn(tmp_path, monkeypatch):
    monkeypatch.setenv("POD_DB_PATH", str(tmp_path / "test.db"))
    monkeypatch.setenv("PRINTIFY_API_KEY", "k")
    monkeypatch.setenv("PRINTIFY_SHOP_ID", "1")
    for name in ("PRINTIFY_BLUEPRINT_ID", "PRINTIFY_PRINT_PROVIDER_ID", "POD_VARIANT_COLORS",
                 "POD_VARIANT_SIZES", "POD_PRICE_CENTS", "POD_PRINT_SCALE"):
        monkeypatch.setenv(name, "")
    c = db.connect(tmp_path / "test.db")
    db.run_migrations(c)
    yield c
    c.close()


def answer(body, code=200):
    return SimpleNamespace(ok=code < 400, status_code=code, json=lambda: body,
                           text=json.dumps(body), raise_for_status=lambda: _raise(code))


def _raise(code):
    if code >= 400:
        raise requests.HTTPError(f"{code}")


class Shop:
    """Printify with one shop. `lost[title]` makes the product and then loses the answer
    (an exception, a status code, or "no id" for an answer without the product's id);
    `refused[title]` fails the same way without making anything."""

    def __init__(self):
        self.products: list[dict] = []
        self.uploads = self.creates = self.listed = 0
        self.lost: dict = {}
        self.refused: dict = {}
        self.show_image_ids = True
        self.list_fails = False

    def make(self, title, image_id, blueprint_id=6, **extra):
        product = {
            "id": f"{len(self.products) + 1:024x}", "title": title, "blueprint_id": blueprint_id,
            "print_areas": [{"variant_ids": [1], "placeholders": [
                {"position": "front", "images": [{"id": image_id, "x": 0.5, "y": 0.5}]}]}],
            "images": [{"src": "https://m/1.png"}],
            "variants": [{"id": 1, "is_enabled": True, "price": 2499, "cost": 900}],
            **extra}
        self.products.append(product)
        return product

    @staticmethod
    def _fail(how):
        if how == "no id":
            return answer({"status": "ok"})
        if isinstance(how, int):
            return answer({"error": "Printify is having a moment"}, how)
        raise how

    def post(self, url, json, **k):
        if "/uploads/" in url:
            self.uploads += 1
            return answer({"id": f"img{self.uploads}"})
        assert url.endswith("/shops/1/products.json"), url
        self.creates += 1
        title = json["title"]
        if title in self.refused:
            return self._fail(self.refused.pop(title))
        image_id = json["print_areas"][0]["placeholders"][0]["images"][0]["id"]
        product = self.make(title, image_id, json["blueprint_id"])
        if title in self.lost:
            return self._fail(self.lost.pop(title))
        return answer(product)

    def get(self, url, **k):
        if "variants.json" in url:
            return answer({"variants": [{"id": 1, "title": "White / M"}]})
        if "/products.json?" in url:
            self.listed += 1
            if self.list_fails:
                raise requests.ReadTimeout()
            shown = [p if self.show_image_ids else {k: v for k, v in p.items()
                                                    if k != "print_areas"}
                     for p in self.products]
            page = int(url.split("page=")[1])
            data = shown[(page - 1) * 2:page * 2]   # two per page, to read every page
            return answer({"current_page": page, "last_page": max(1, -(-len(shown) // 2)),
                           "data": data})
        pid = url.split("/products/")[1].split(".json")[0]
        return answer(next(p for p in self.products if p["id"] == pid))


@pytest.fixture
def shop(monkeypatch):
    shop = Shop()
    monkeypatch.setattr(requests, "post", shop.post)
    monkeypatch.setattr(requests, "get", shop.get)

    def never(*a, **k):
        raise AssertionError("06 must not change or delete anything else in Printify")
    for name in ("put", "delete", "patch", "request"):
        monkeypatch.setattr(requests, name, never)
    monkeypatch.setattr(requests.Session, "request", never)
    monkeypatch.setattr(print_prep, "load_design", lambda url: b"png")
    monkeypatch.setattr(print_prep, "sellable_colors", lambda *a: ["White"])
    return shop


def add(conn, title):
    lid = db.lineage_create(conn, prompt_text="p", category="c")
    db.lineage_set_prompt_status(conn, lid, "approved")
    db.lineage_upsert(conn, lid, image_url="https://x/i.png", etsy_title=title,
                      etsy_description="d", etsy_tags_json='["a"]')
    return lid


def run_06(monkeypatch):
    """The SystemExit when the run failed, None when it worked."""
    monkeypatch.chdir(Path(os.environ["POD_DB_PATH"]).parent)
    try:
        runpy.run_path(str(ROOT / "scripts" / "06_printify_upload.py"), run_name="__main__")
    except SystemExit as e:
        return e
    return None


def draft_id(conn, lid):
    return printify.extract_product_id(db.lineage_get(conn, lid)["printify_draft_url"])


@pytest.mark.parametrize("lost", [requests.ReadTimeout(), requests.ConnectionError("reset"),
                                  requests.exceptions.ChunkedEncodingError("cut off"),
                                  500, 502, 503, "no id"])
def test_a_product_whose_answer_was_lost_is_used_not_made_twice(conn, shop, monkeypatch, lost):
    lid = add(conn, "Lift Heavy Tee")
    shop.lost["Lift Heavy Tee"] = lost
    assert "1 of 1" in str(run_06(monkeypatch))     # the run failed, as before
    assert len(shop.products) == 1                   # but Printify made it
    assert draft_id(conn, lid) is None
    assert db.printify_create_unsettled(conn, lid)["image_id"] == "img1"

    assert run_06(monkeypatch) is None
    assert (shop.creates, shop.uploads, len(shop.products)) == (1, 1, 1)
    assert draft_id(conn, lid) == shop.products[0]["id"]
    row = db.lineage_get(conn, lid)
    assert row["draft_status"] == "drafted" and row["mockup_urls_json"]
    assert row["publish_status"] == "unreviewed"     # Check 2 still decides
    assert db.printify_create_unsettled(conn, lid) is None
    assert db.product_failures(conn) == []
    items = json.loads(Path("notify_context.json").read_text())["items"]
    assert [i["lineage_id"] for i in items] == [lid]

    assert run_06(monkeypatch) is None               # and nothing happens after that
    assert (shop.creates, len(shop.products)) == (1, 1)


def test_one_lost_answer_does_not_stop_the_other_products(conn, shop, monkeypatch):
    lost, fine = add(conn, "Lost Tee"), add(conn, "Fine Tee")
    shop.lost["Lost Tee"] = requests.ReadTimeout()
    assert "1 of 2" in str(run_06(monkeypatch))
    assert draft_id(conn, fine) and not draft_id(conn, lost)
    assert run_06(monkeypatch) is None
    assert {draft_id(conn, lost), draft_id(conn, fine)} == {p["id"] for p in shop.products}
    assert len(shop.products) == 2


def test_a_lost_request_that_made_nothing_is_made_at_the_next_run(conn, shop, monkeypatch):
    lid = add(conn, "Lift Heavy Tee")
    shop.refused["Lift Heavy Tee"] = requests.ReadTimeout()
    assert run_06(monkeypatch)
    assert shop.products == []
    assert run_06(monkeypatch) is None
    assert shop.listed == 1 and len(shop.products) == 1
    assert draft_id(conn, lid) == shop.products[0]["id"]
    assert db.printify_create_unsettled(conn, lid) is None


@pytest.mark.parametrize("refused", [requests.ConnectTimeout(), 400, 401, 404, 429])
def test_a_clear_answer_leaves_nothing_to_look_for(conn, shop, monkeypatch, refused):
    lid = add(conn, "Lift Heavy Tee")
    shop.refused["Lift Heavy Tee"] = refused
    run_06(monkeypatch)
    assert db.printify_create_unsettled(conn, lid) is None
    assert run_06(monkeypatch) is None
    assert shop.listed == 0 and len(shop.products) == 1


def test_a_normal_run_does_not_look_in_the_shop(conn, shop, monkeypatch):
    lid = add(conn, "Lift Heavy Tee")
    assert run_06(monkeypatch) is None
    assert (shop.listed, shop.creates) == (0, 1)
    assert draft_id(conn, lid) == shop.products[0]["id"]
    assert db.printify_create_unsettled(conn, lid) is None


def test_by_exact_title_when_printify_shows_no_image_ids(conn, shop, monkeypatch):
    shop.show_image_ids = False
    shop.make("Lift Heavy Tee", "old1",
              external={"id": "123", "handle": "https://www.etsy.com/listing/123"})  # on Etsy
    shop.make("Lift Heavy Tee", "old2", blueprint_id=12)                            # other shirt
    saved = shop.make("Lift Heavy Tee", "old3")                                     # another row's
    other = add(conn, "Lift Heavy Tee")
    db.lineage_upsert(conn, other,
                      printify_draft_url=f"https://printify.com/app/shop/1/products/{saved['id']}/edit")
    shop.make("Lift Heavy Teee", "old4")                                            # not exact
    lid = add(conn, "Lift Heavy Tee")
    shop.lost["Lift Heavy Tee"] = 502
    run_06(monkeypatch)
    made = shop.products[-1]
    assert run_06(monkeypatch) is None
    assert draft_id(conn, lid) == made["id"]
    assert shop.creates == 1 and len(shop.products) == 5


def test_several_matches_wait_for_a_person(conn, shop, monkeypatch):
    lid = add(conn, "Lift Heavy Tee")
    shop.lost["Lift Heavy Tee"] = requests.ReadTimeout()
    run_06(monkeypatch)
    shop.make("Lift Heavy Tee", "img1")    # Printify somehow holds two from that request
    assert run_06(monkeypatch) is None     # about this product only: the run works
    (failure,) = db.product_failures(conn)
    assert "2 products" in failure["last_error"]
    assert shop.creates == 1 and len(shop.products) == 2 and draft_id(conn, lid) is None
    assert db.printify_create_unsettled(conn, lid)

    # The owner removes one in Printify and asks for another try on the Listings page.
    shop.products.pop()
    db.product_failure_clear(conn, lid)
    assert run_06(monkeypatch) is None
    assert draft_id(conn, lid) == shop.products[0]["id"] and shop.creates == 1


def test_a_match_already_on_a_sales_channel_waits_for_a_person(conn, shop, monkeypatch):
    lid = add(conn, "Lift Heavy Tee")
    shop.lost["Lift Heavy Tee"] = requests.ReadTimeout()
    run_06(monkeypatch)
    # Someone published it from Printify before the next run.
    shop.products[0]["external"] = {"id": "123", "handle": "https://www.etsy.com/listing/123"}
    assert run_06(monkeypatch) is None     # about this product only: the run works
    (failure,) = db.product_failures(conn)
    assert "sales channel" in failure["last_error"]
    assert draft_id(conn, lid) is None and shop.creates == 1 and len(shop.products) == 1
    assert db.printify_create_unsettled(conn, lid)


def test_a_product_saved_for_another_row_is_not_taken(conn, shop, monkeypatch):
    lid = add(conn, "Lift Heavy Tee")
    shop.lost["Lift Heavy Tee"] = 502
    run_06(monkeypatch)
    # The product with that image is somehow saved for another row already.
    other = add(conn, "Other Tee")
    db.lineage_upsert(conn, other, printify_draft_url=(
        f"https://printify.com/app/shop/1/products/{shop.products[0]['id']}/edit"))
    assert run_06(monkeypatch) is None
    assert draft_id(conn, lid) not in (None, shop.products[0]["id"])
    assert draft_id(conn, other) == shop.products[0]["id"]


def test_nothing_is_made_while_printify_cannot_be_asked(conn, shop, monkeypatch):
    lid = add(conn, "Lift Heavy Tee")
    shop.lost["Lift Heavy Tee"] = 500
    run_06(monkeypatch)
    shop.list_fails = True
    assert "1 of 1" in str(run_06(monkeypatch))
    assert shop.creates == 1 and draft_id(conn, lid) is None
    assert db.printify_create_unsettled(conn, lid)
    shop.list_fails = False
    assert run_06(monkeypatch) is None
    assert draft_id(conn, lid) == shop.products[0]["id"] and shop.creates == 1


# ── the rules on their own ────────────────────────────────────────────────────

def test_unclear_outcome():
    assert printify.unclear_outcome(requests.ReadTimeout())
    assert printify.unclear_outcome(requests.ConnectionError())
    assert not printify.unclear_outcome(requests.ConnectTimeout())
    assert not printify.unclear_outcome(requests.HTTPError())
    # The answer was cut off while it was read, so Printify had already done the work.
    assert printify.unclear_outcome(requests.exceptions.ChunkedEncodingError())
    assert printify.unclear_outcome(requests.exceptions.ContentDecodingError())
    assert printify.unclear_outcome(status=500)
    assert not any(printify.unclear_outcome(status=s) for s in (400, 404, 408, 429))


def test_made_by_request():
    def product(pid, title="T", image=None, **extra):
        p = {"id": pid, "title": title, "blueprint_id": 6, **extra}
        if image:
            p["print_areas"] = [{"placeholders": [{"images": [{"id": image}]}]}]
        return p

    def match(products, known=()):
        return [p["id"] for p in printify.made_by_request(
            products, image_id="img1", title="T", blueprint_id=6, known_ids=set(known))]

    # With image ids, only the image counts: not the title, not anything else.
    assert match([product("a", image="img0"), product("b", "Other", image="img1")]) == ["b"]
    assert match([product("a", image="img0"), product("b")]) == []
    # A product saved for another row stays that row's, even with the same image.
    assert match([product("a", image="img1"), product("b", image="img1")], known={"a"}) == ["b"]
    # Without them, the exact title among unsaved drafts of the same shirt.
    assert match([product("a"), product("b", "T ")]) == ["a"]
    assert match([product("a")], known={"a"}) == []
    assert match([product("a", external={"id": "9"})]) == []
    assert match([product("a", blueprint_id=12), product("b", blueprint_id="6")]) == ["b"]
    assert match([]) == []


def test_shop_products_reads_every_page(monkeypatch):
    pages = {1: {"data": [{"id": "a"}], "last_page": 3}, 2: {"data": [{"id": "b"}]},
             3: {"data": [{"id": "c"}], "last_page": 3}}
    monkeypatch.setattr(requests, "get", lambda url, **k: answer(
        pages[int(url.split("page=")[1])]))
    assert [p["id"] for p in printify.shop_products("k", "1")] == ["a", "b", "c"]
    # A page that repeats ends the reading instead of looping forever.
    monkeypatch.setattr(requests, "get", lambda url, **k: answer({"data": [{"id": "a"}]}))
    assert [p["id"] for p in printify.shop_products("k", "1")] == ["a"]

"""Orders from Printify: what sold, and which orders need the owner.

Orders are read, never created or changed. Buyer names, addresses and emails are
dropped before anything is stored. Sales are for the dashboard only and are not
given to Claude's tasks.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

from src import db, printify

NEEDS_OWNER = {
    "on-hold": "is on hold",
    "has-issues": "has a problem",
    "payment-not-received": "was not paid to Printify, so it is not being made",
}
WAITING = "pending"
WAITING_TOO_LONG = timedelta(days=2)
CANCELED = ("canceled", "cancelled")
NOT_SALES = {"sample", "manual"}


def _status(value) -> str:
    return str(value or "unknown").strip().lower().replace(" ", "-").replace("_", "-")


def _utc(value) -> str:
    """Printify writes '2017-04-18 13:24:28+00:00'."""
    try:
        when = datetime.fromisoformat(str(value))
    except ValueError:
        when = datetime.now(timezone.utc)
    if when.tzinfo is None:
        when = when.replace(tzinfo=timezone.utc)
    return when.astimezone(timezone.utc).isoformat(timespec="seconds")


def _products(conn) -> dict[str, str]:
    """Printify product id to our lineage id."""
    rows = conn.execute("SELECT lineage_id, printify_draft_url FROM lineage "
                        "WHERE printify_draft_url IS NOT NULL")
    return {printify.extract_product_id(r["printify_draft_url"]): r["lineage_id"] for r in rows}


def save(conn, order: dict, products: dict[str, str]) -> bool:
    """Store the order's current state. True when it is new."""
    order_id = str(order["id"])
    meta = order.get("metadata") or {}
    status, now = _status(order.get("status")), db._now()
    known = conn.execute("SELECT status, status_since FROM orders WHERE order_id = ?",
                         (order_id,)).fetchone()
    since = known["status_since"] if known and known["status"] == status else now
    sale = _status(meta.get("order_type")) not in NOT_SALES and not meta.get("is_reprint")
    with conn:
        conn.execute(
            "INSERT INTO orders VALUES (?, ?, ?, ?, ?, ?, ?, ?) ON CONFLICT(order_id) DO UPDATE SET "
            "label = excluded.label, status = excluded.status, "
            "counts_as_sale = excluded.counts_as_sale, costs_covered = excluded.costs_covered, "
            "status_since = excluded.status_since, updated_at = excluded.updated_at",
            (order_id, str(meta.get("shop_order_label") or order_id), status, int(sale),
             int(bool(meta.get("costs_covered"))), _utc(order.get("created_at")), since, now))
        conn.execute("DELETE FROM order_items WHERE order_id = ?", (order_id,))
        for line, item in enumerate(order.get("line_items") or []):
            about = item.get("metadata") or {}
            product_id = str(item.get("product_id") or "")
            conn.execute(
                "INSERT INTO order_items VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (order_id, line, product_id, products.get(product_id), about.get("title"),
                 about.get("variant_label"), int(item.get("quantity") or 1), about.get("price"),
                 item.get("cost"), item.get("shipping_cost"), _status(item.get("status"))))
    return known is None


def sync(conn, client: "printify.Client") -> tuple[int, int]:
    """Read every order. Returns (orders seen, new orders)."""
    products, seen, new = _products(conn), set(), 0
    for order in client.orders():
        new += save(conn, order, products)
        seen.add(str(order["id"]))
    return len(seen), new


def need_attention(conn) -> list[dict]:
    """Orders that will not be made or shipped unless the owner does something."""
    out = []
    for r in conn.execute("SELECT * FROM orders ORDER BY created_at"):
        why = NEEDS_OWNER.get(r["status"])
        waited = datetime.now(timezone.utc) - datetime.fromisoformat(r["status_since"])
        if r["status"] == WAITING and waited > WAITING_TOO_LONG:
            why = f"has been pending for {waited.days} days"
        if why:
            out.append({"label": r["label"], "status": r["status"], "why": why})
    return out


def sales_by_design(conn, days: int | None = None) -> list[dict]:
    """Items sold per design, best first, without canceled items, samples and reprints."""
    since = "" if days is None else (
        datetime.now(timezone.utc) - timedelta(days=days)).isoformat(timespec="seconds")
    marks = ", ".join("?" * len(CANCELED))
    return [dict(r) for r in conn.execute(
        f"""
        SELECT COALESCE(l.etsy_title, i.title, 'Unknown product') AS design,
               l.category AS category,
               SUM(i.quantity) AS sold,
               SUM(i.quantity * COALESCE(i.price_cents, 0)) AS revenue_cents,
               SUM(i.quantity * COALESCE(i.cost_cents, 0) + COALESCE(i.shipping_cents, 0))
                   AS cost_cents
        FROM order_items i
        JOIN orders o ON o.order_id = i.order_id
        LEFT JOIN lineage l ON l.lineage_id = i.lineage_id
        WHERE o.counts_as_sale = 1 AND o.created_at >= ?
          AND o.status NOT IN ({marks}) AND COALESCE(i.status, '') NOT IN ({marks})
        GROUP BY COALESCE(i.lineage_id, i.product_id)
        ORDER BY sold DESC, revenue_cents DESC
        """, (since, *CANCELED, *CANCELED))]


def recent(conn, limit: int = 25) -> list[dict]:
    return [dict(r) for r in conn.execute(
        """
        SELECT o.label, o.status, o.created_at, o.counts_as_sale,
               GROUP_CONCAT(i.quantity || ' x ' || COALESCE(i.title, 'Unknown product')
                            || COALESCE(' (' || i.variant || ')', ''), '; ') AS items
        FROM orders o LEFT JOIN order_items i ON i.order_id = o.order_id
        GROUP BY o.order_id ORDER BY o.created_at DESC LIMIT ?
        """, (limit,))]

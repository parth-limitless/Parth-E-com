"""Spice Nest Hub - Flipkart Marketplace Seller Intelligence & P&L Module
Integrates Flipkart Seller API, tracks unit-level Profit & Loss,
handles RTO/Customer returns, and computes SKU-wise margins.
"""

import os
import sys
import json
import time
import base64
import sqlite3
from verified_data import install_reporting_views
import datetime as dt
import re
import csv
from typing import Dict, Any, List, Optional
import urllib.request
import urllib.parse
import urllib.error

# Ensure UTF-8 output on Windows consoles
if sys.stdout.encoding != 'utf-8':
    sys.stdout.reconfigure(encoding='utf-8', errors='replace')

from hub_config import DB_PATH as DEFAULT_DB_PATH

FLIPKART_AUTH_URL = "https://api.flipkart.net/oauth-service/oauth/token"
FLIPKART_SHIPMENT_FILTER_URL = "https://api.flipkart.net/sellers/v3/shipments/filter"

# ------------------------------------------------------------------------------
# 1. Database Schema
# ------------------------------------------------------------------------------
def init_flipkart_db(conn: Optional[sqlite3.Connection] = None, db_path: str = DEFAULT_DB_PATH):
    """Creates flipkart_orders and sku_costs tables in SQLite."""
    close_after = False
    if conn is None:
        conn = sqlite3.connect(db_path)
        close_after = True

    try:
        conn.executescript("""
        CREATE TABLE IF NOT EXISTS sku_costs (
            sku TEXT PRIMARY KEY,
            product_title TEXT,
            unit_cost REAL NOT NULL,
            packaging_cost REAL
        );

        CREATE TABLE IF NOT EXISTS flipkart_orders (
            order_item_id TEXT PRIMARY KEY,
            order_id TEXT NOT NULL,
            order_date TEXT NOT NULL,
            fsn TEXT,
            sku TEXT NOT NULL,
            title TEXT,
            quantity INT NOT NULL,
            selling_price REAL NOT NULL,
            total_revenue REAL NOT NULL,
            item_unit_cost REAL DEFAULT 0.0,
            total_cogs REAL DEFAULT 0.0,
            marketplace_fee REAL DEFAULT 0.0,
            shipping_penalty REAL DEFAULT 0.0,
            net_pnl REAL DEFAULT 0.0,
            pnl_status TEXT,
            shipment_status TEXT NOT NULL,
            return_type TEXT DEFAULT 'NONE',
            tracking_id TEXT,
            dispatch_date TEXT,
            delivery_date TEXT,
            last_synced_at TEXT NOT NULL
        );

        CREATE INDEX IF NOT EXISTS idx_fk_order_date ON flipkart_orders(order_date);
        CREATE INDEX IF NOT EXISTS idx_fk_sku ON flipkart_orders(sku);
        CREATE INDEX IF NOT EXISTS idx_fk_status ON flipkart_orders(shipment_status);
        """)

        conn.commit()
    finally:
        if close_after:
            conn.close()


def get_sku_cost_map(db_path: str = DEFAULT_DB_PATH) -> Dict[str, Dict[str, float]]:
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    try:
        install_reporting_views(conn)
        rows = conn.execute("SELECT * FROM verified_sku_costs").fetchall()
        return {
            r["sku"]: {
                "unit_cost": float(r["unit_cost"]),
                "packaging_cost": float(r["packaging_cost"])
            }
            for r in rows if r["packaging_cost"] is not None
        }
    finally:
        conn.close()


# ------------------------------------------------------------------------------
# 2. Flipkart Seller API Client
# ------------------------------------------------------------------------------
class FlipkartSellerClient:
    def __init__(self):
        self.client_id = os.environ.get("FLIPKART_APP_ID", "").strip()
        self.client_secret = os.environ.get("FLIPKART_APP_SECRET", "").strip()
        self.access_token: Optional[str] = None
        self.token_expiry: float = 0.0

    def is_configured(self) -> bool:
        return bool(self.client_id and self.client_secret and "YOUR_" not in self.client_id)

    def get_access_token(self) -> str:
        if self.access_token and time.time() < (self.token_expiry - 300):
            return self.access_token

        basic_auth = base64.b64encode(f"{self.client_id}:{self.client_secret}".encode()).decode("utf-8")
        headers = {
            "Authorization": f"Basic {basic_auth}",
            "Accept": "application/json"
        }
        params = urllib.parse.urlencode({
            "grant_type": "client_credentials",
            "scope": "Seller_Api"
        })
        url = f"{FLIPKART_AUTH_URL}?{params}"
        req = urllib.request.Request(url, headers=headers, method="GET")

        try:
            with urllib.request.urlopen(req, timeout=15) as resp:
                data = json.loads(resp.read().decode("utf-8"))
                self.access_token = data.get("access_token")
                expires_in = int(data.get("expires_in", 3600))
                self.token_expiry = time.time() + expires_in
                return self.access_token
        except Exception as e:
            raise RuntimeError(f"Flipkart OAuth failed: {e}")

    def fetch_shipments_live(self, from_date: dt.datetime, to_date: dt.datetime) -> List[Dict[str, Any]]:
        token = self.get_access_token()
        headers = {
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json",
            "Accept": "application/json"
        }
        payload = {
            "filter": {
                "orderDate": {
                    "fromDate": from_date.strftime("%Y-%m-%dT00:00:00Z"),
                    "toDate": to_date.strftime("%Y-%m-%dT23:59:59Z")
                },
                "states": [
                    "APPROVED", "PACKED", "READY_TO_DISPATCH", "SHIPPED", 
                    "DELIVERED", "CANCELLED", "RETURN_REQUESTED", "RETURNED"
                ]
            },
            "pagination": {"pageSize": 50}
        }

        all_shipments = []
        next_url = FLIPKART_SHIPMENT_FILTER_URL

        while next_url:
            body_bytes = json.dumps(payload).encode("utf-8") if next_url == FLIPKART_SHIPMENT_FILTER_URL else None
            req = urllib.request.Request(next_url, data=body_bytes, headers=headers, method="POST" if next_url == FLIPKART_SHIPMENT_FILTER_URL else "GET")
            try:
                with urllib.request.urlopen(req, timeout=30) as resp:
                    resp_data = json.loads(resp.read().decode("utf-8"))
                    shipments = resp_data.get("shipments", [])
                    all_shipments.extend(shipments)
                    has_more = resp_data.get("hasMore", False)
                    next_url = resp_data.get("nextPageUrl") if has_more else None
                    if next_url:
                        time.sleep(1.2)
            except Exception as e:
                raise RuntimeError("Shipment fetch failed") from e

        return all_shipments


# ------------------------------------------------------------------------------
# 3. P&L transformation
# ------------------------------------------------------------------------------
def process_shipments_to_pnl(shipments: List[Dict[str, Any]], sku_cost_map: Dict[str, Dict[str, float]]) -> List[Dict[str, Any]]:
    processed_records = []
    now_str = dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S")

    for s in shipments:
        tracking_id = s.get("trackingId", "")
        dispatch_date = s.get("dispatchDate", "")
        delivery_date = s.get("deliveryDate", "")
        order_items = s.get("orderItems", [])

        for item in order_items:
            order_item_id = item.get("orderItemId", "")
            order_id = item.get("orderId", "")
            order_date = item.get("orderDate")
            sku = item.get("sku")
            fsn = item.get("fsn")
            title = item.get("title") or item.get("productTitle")
            status = str(item.get("status") or item.get("shipmentStatus") or "").upper()
            components = item.get("priceComponents") or {}
            if not all((order_item_id, order_id, order_date, sku, status)):
                continue
            try:
                qty = int(item.get("quantity"))
                selling_price = float(components.get("sellingPrice", item.get("price")))
            except (ValueError, TypeError):
                continue
            if qty <= 0 or selling_price < 0:
                continue
            total_revenue = selling_price * qty
            cost = sku_cost_map.get(sku)
            unit_cogs = cost["unit_cost"] + cost["packaging_cost"] if cost else None
            total_cogs = unit_cogs * qty if cost else None
            sub_status = str(item.get("subStatus", "")).upper()
            if "RTO" in status or "RTO" in sub_status or "COURIER_RETURN" in status:
                return_type = "RTO (Courier Return)"
            elif "RETURN" in status or "REFUND" in status:
                return_type = "Customer Return"
            elif "CANCEL" in status:
                return_type = "Buyer Cancelled"
            else:
                return_type = "NONE"
            marketplace_fee = components.get("marketplaceFee")
            shipping_penalty = components.get("shippingPenalty")
            net_pnl = None
            pnl_status = "UNAVAILABLE"
            if status == "DELIVERED" and None not in (marketplace_fee, shipping_penalty, total_cogs):
                net_pnl = round(total_revenue - total_cogs - float(marketplace_fee) - float(shipping_penalty), 2)
                pnl_status = "PROFIT" if net_pnl > 0 else ("BREAKEVEN" if net_pnl == 0 else "LOSS")

            processed_records.append({
                "order_item_id": order_item_id,
                "order_id": order_id,
                "order_date": order_date,
                "fsn": fsn,
                "sku": sku,
                "title": title,
                "quantity": qty,
                "selling_price": selling_price,
                "total_revenue": total_revenue,
                "item_unit_cost": unit_cogs,
                "total_cogs": total_cogs,
                "marketplace_fee": marketplace_fee,
                "shipping_penalty": shipping_penalty,
                "net_pnl": net_pnl,
                "pnl_status": pnl_status,
                "shipment_status": status,
                "return_type": return_type,
                "tracking_id": tracking_id,
                "dispatch_date": dispatch_date,
                "delivery_date": delivery_date,
                "last_synced_at": now_str
            })

    return processed_records


def sync_flipkart_orders(db_path: str = DEFAULT_DB_PATH) -> Dict[str, Any]:
    init_flipkart_db(db_path=db_path)
    client = FlipkartSellerClient()
    if not client.is_configured():
        return {"success": False, "count": 0, "is_live": False, "mode": "UNAVAILABLE",
                "message": "Flipkart API credentials unavailable. Saved orders unchanged."}
    to_date = dt.datetime.now()
    try:
        shipments = client.fetch_shipments_live(to_date - dt.timedelta(days=30), to_date)
    except RuntimeError:
        return {"success": False, "count": 0, "is_live": False, "mode": "UNAVAILABLE",
                "message": "Flipkart API unavailable. Saved orders unchanged."}
    sku_cost_map = get_sku_cost_map(db_path)
    processed = process_shipments_to_pnl(shipments, sku_cost_map)

    conn = sqlite3.connect(db_path)
    try:
        conn.executemany("""
        INSERT OR REPLACE INTO flipkart_orders (
            order_item_id, order_id, order_date, fsn, sku, title,
            quantity, selling_price, total_revenue, item_unit_cost,
            total_cogs, marketplace_fee, shipping_penalty, net_pnl,
            pnl_status, shipment_status, return_type, tracking_id,
            dispatch_date, delivery_date, last_synced_at
        ) VALUES (
            :order_item_id, :order_id, :order_date, :fsn, :sku, :title,
            :quantity, :selling_price, :total_revenue, :item_unit_cost,
            :total_cogs, :marketplace_fee, :shipping_penalty, :net_pnl,
            :pnl_status, :shipment_status, :return_type, :tracking_id,
            :dispatch_date, :delivery_date, :last_synced_at
        )
        """, processed)
        conn.commit()
    finally:
        conn.close()

    return {
        "success": True,
        "count": len(processed),
        "mode": "LIVE FLIPKART SELLER API",
        "is_live": True
    }


# ------------------------------------------------------------------------------
# 4. Analytics & Dashboard Aggregation
# ------------------------------------------------------------------------------
def get_flipkart_dashboard_analytics(db_path: str = DEFAULT_DB_PATH) -> Dict[str, Any]:
    init_flipkart_db(db_path=db_path)
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row

    try:
        install_reporting_views(conn)
        rows = [dict(r) for r in conn.execute("SELECT * FROM verified_flipkart_orders ORDER BY order_date DESC").fetchall()]
    finally:
        conn.close()

    def total(group, *keys):
        values = [row[key] for row in group for key in keys]
        return round(sum(values), 2) if values and None not in values else None

    total_orders = len(rows)
    total_revenue = total(rows, "total_revenue")
    total_cogs = total(rows, "total_cogs")
    total_fee = total(rows, "marketplace_fee")
    total_penalties = total(rows, "shipping_penalty")
    net_pnl = total(rows, "net_pnl")
    net_margin_pct = round(net_pnl / total_revenue * 100, 1) if total_revenue and net_pnl is not None else None

    delivered_count = sum(1 for r in rows if r["shipment_status"] == "DELIVERED")
    rto_count = sum(1 for r in rows if "RTO" in r["return_type"])
    return_count = sum(1 for r in rows if "Customer" in r["return_type"])
    transit_count = sum(1 for r in rows if r["shipment_status"] == "SHIPPED")

    rto_loss = total([r for r in rows if "RTO" in r["return_type"]], "shipping_penalty")
    customer_return_loss = total([r for r in rows if "Customer" in r["return_type"]], "shipping_penalty", "marketplace_fee")

    from collections import defaultdict
    by_sku, monthly = defaultdict(list), defaultdict(list)
    for row in rows:
        by_sku[row["sku"]].append(row)
        monthly[row["order_date"][:7]].append(row)
    sku_list = []
    for sku, group in by_sku.items():
        revenue, pnl = total(group, "total_revenue"), total(group, "net_pnl")
        units = total(group, "quantity")
        returns = sum(r["quantity"] for r in group if r["return_type"] != "NONE")
        sku_list.append({
            "sku": sku, "title": group[0]["title"], "units": units, "revenue": revenue,
            "cogs": total(group, "total_cogs"), "fees": total(group, "marketplace_fee"),
            "penalties": total(group, "shipping_penalty"), "net_pnl": pnl,
            "margin_pct": round(pnl * 100 / revenue, 1) if revenue and pnl is not None else None,
            "return_rate_pct": round(returns * 100 / units, 1) if units else None,
        })
    sku_list.sort(key=lambda x: (x["net_pnl"] is not None, x["net_pnl"]), reverse=True)
    chart_months = sorted(monthly)
    chart_revenue = [total(monthly[m], "total_revenue") for m in chart_months]
    chart_pnl = [total(monthly[m], "net_pnl") for m in chart_months]
    chart_fees = [total(monthly[m], "marketplace_fee") for m in chart_months]

    # Convert month codes to nice labels (e.g. Sep 26)
    chart_labels = []
    for m in chart_months:
        try:
            chart_labels.append(dt.datetime.strptime(m, "%Y-%m").strftime("%b %y"))
        except Exception:
            chart_labels.append(m)

    client = FlipkartSellerClient()
    is_live = client.is_configured()

    return {
        "kpis": {
            "total_orders": total_orders,
            "total_revenue": total_revenue,
            "total_cogs": total_cogs,
            "total_fee": total_fee,
            "total_penalties": total_penalties,
            "net_pnl": net_pnl,
            "net_margin_pct": net_margin_pct,
            "delivered_count": delivered_count,
            "rto_count": rto_count,
            "return_count": return_count,
            "transit_count": transit_count,
            "rto_loss": rto_loss,
            "customer_return_loss": customer_return_loss
        },
        "sku_list": sku_list,
        "recent_orders": rows,
        "is_live": is_live,
        "mode_title": "🟢 LIVE FLIPKART SELLER API" if is_live else "Saved Flipkart orders",
        "chart_data": {
            "labels": chart_labels,
            "revenue": chart_revenue,
            "pnl": chart_pnl,
            "fees": chart_fees,
            "status_labels": ["Delivered", "In Transit", "RTO Returns", "Customer Returns"],
            "status_counts": [delivered_count, transit_count, rto_count, return_count]
        }
    }



# ------------------------------------------------------------------------------
# 7. Daily Flipkart Inventory, Out of Stock, Delisted & Price Delta Engine
# ------------------------------------------------------------------------------
def init_flipkart_snapshot_db(conn: sqlite3.Connection):
    """Ensures flipkart_snapshots and flipkart_changes tables exist with indices."""
    conn.executescript("""
    CREATE TABLE IF NOT EXISTS flipkart_snapshots (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        snapshot_id TEXT NOT NULL,
        snapshot_date TEXT NOT NULL,
        product_id TEXT NOT NULL,
        name TEXT NOT NULL,
        price REAL NOT NULL,
        mrp REAL,
        rating REAL,
        review_count INT,
        in_stock INT DEFAULT 1,
        product_url TEXT,
        image_url TEXT
    );
    CREATE INDEX IF NOT EXISTS idx_fk_snap_date ON flipkart_snapshots(snapshot_date);
    CREATE INDEX IF NOT EXISTS idx_fk_snap_pid ON flipkart_snapshots(product_id);
    CREATE INDEX IF NOT EXISTS idx_fk_snap_id ON flipkart_snapshots(snapshot_id);

    CREATE TABLE IF NOT EXISTS flipkart_changes (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        snapshot_id TEXT,
        detected_at TEXT NOT NULL,
        product_id TEXT NOT NULL,
        name TEXT NOT NULL,
        change_type TEXT NOT NULL,
        old_value TEXT,
        new_value TEXT,
        diff_amount REAL DEFAULT 0.0,
        pct_change REAL DEFAULT 0.0,
        product_url TEXT,
        image_url TEXT
    );
    CREATE INDEX IF NOT EXISTS idx_fk_chg_date ON flipkart_changes(detected_at);
    CREATE INDEX IF NOT EXISTS idx_fk_chg_type ON flipkart_changes(change_type);
    CREATE INDEX IF NOT EXISTS idx_fk_chg_pid ON flipkart_changes(product_id);
    """)


def record_flipkart_snapshot_and_diff(conn: sqlite3.Connection, parsed_items: List[Dict[str, Any]], now_iso: Optional[str] = None) -> Dict[str, Any]:
    """
    Automated Daily Snapshot & Delta Intelligence Engine for Flipkart.
    Compares uploaded catalog against the previous day's snapshot and detects:
    - Price Increases (PRICE_HIKE)
    - Price Decreases (PRICE_DROP)
    - Out of Stock items (OUT_OF_STOCK)
    - Delisted / Removed items (DELISTED)
    - Back In Stock items (BACK_IN_STOCK)
    - Newly added listings (NEW_LISTING)
    """
    if not now_iso:
        now_iso = dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S")

    init_flipkart_snapshot_db(conn)
    cur = conn.cursor()

    snapshot_id = f"FK-SNAP-{dt.datetime.now().strftime('%Y%m%d-%H%M%S')}-{int(time.time()*1000)%10000:04d}"

    # 1. Fetch previous snapshot metadata
    cur.execute("""
        SELECT snapshot_id, snapshot_date 
        FROM flipkart_snapshots 
        GROUP BY snapshot_id 
        ORDER BY snapshot_date DESC 
        LIMIT 1
    """)
    prev_meta = cur.fetchone()

    prev_items: Dict[str, Dict[str, Any]] = {}
    if prev_meta:
        prev_snap_id = prev_meta[0]
        cur.execute("SELECT * FROM flipkart_snapshots WHERE snapshot_id = ?", (prev_snap_id,))
        for r in cur.fetchall():
            r_dict = dict(r) if hasattr(r, 'keys') else {
                "product_id": r[3], "name": r[4], "price": r[5], "mrp": r[6],
                "rating": r[7], "review_count": r[8], "in_stock": r[9],
                "product_url": r[10], "image_url": r[11]
            }
            prev_items[str(r_dict["product_id"])] = r_dict

    curr_map = {str(p["product_id"]): p for p in parsed_items if p.get("product_id")}

    changes_recorded = []
    hikes_count = 0
    drops_count = 0
    oos_count = 0
    back_count = 0
    delisted_count = 0
    new_count = 0

    # A. Compare current items with previous snapshot
    for pid, p in curr_map.items():
        new_price = float(p.get("price") or 0.0)
        new_stock = 1 if p.get("in_stock", True) else 0
        p_name = p.get("name") or "Spice Nest Product"
        p_url = p.get("product_url") or ""
        p_img = p.get("image_url") or ""

        if pid in prev_items:
            prev = prev_items[pid]
            old_price = float(prev.get("price") or new_price)
            old_stock = int(prev.get("in_stock", 1))

            # 1. Price analysis
            if new_price > old_price:
                diff = round(new_price - old_price, 2)
                pct = round((diff / old_price) * 100, 1) if old_price > 0 else 0.0
                hikes_count += 1
                cur.execute("""
                    INSERT INTO flipkart_changes 
                    (snapshot_id, detected_at, product_id, name, change_type, old_value, new_value, diff_amount, pct_change, product_url, image_url)
                    VALUES (?, ?, ?, ?, 'PRICE_HIKE', ?, ?, ?, ?, ?, ?)
                """, (snapshot_id, now_iso, pid, p_name, f"₹{old_price:,.0f}", f"₹{new_price:,.0f}", diff, pct, p_url, p_img))
                changes_recorded.append({"type": "PRICE_HIKE", "pid": pid, "name": p_name, "old": old_price, "new": new_price, "diff": diff, "pct": pct})
            elif new_price < old_price:
                diff = round(old_price - new_price, 2)
                pct = round((diff / old_price) * 100, 1) if old_price > 0 else 0.0
                drops_count += 1
                cur.execute("""
                    INSERT INTO flipkart_changes 
                    (snapshot_id, detected_at, product_id, name, change_type, old_value, new_value, diff_amount, pct_change, product_url, image_url)
                    VALUES (?, ?, ?, ?, 'PRICE_DROP', ?, ?, ?, ?, ?, ?)
                """, (snapshot_id, now_iso, pid, p_name, f"₹{old_price:,.0f}", f"₹{new_price:,.0f}", -diff, pct, p_url, p_img))
                changes_recorded.append({"type": "PRICE_DROP", "pid": pid, "name": p_name, "old": old_price, "new": new_price, "diff": -diff, "pct": pct})

            # 2. Stock analysis
            if old_stock == 1 and new_stock == 0:
                oos_count += 1
                cur.execute("""
                    INSERT INTO flipkart_changes 
                    (snapshot_id, detected_at, product_id, name, change_type, old_value, new_value, diff_amount, pct_change, product_url, image_url)
                    VALUES (?, ?, ?, ?, 'OUT_OF_STOCK', 'In Stock', 'Out of Stock', 0, 0, ?, ?)
                """, (snapshot_id, now_iso, pid, p_name, p_url, p_img))
                changes_recorded.append({"type": "OUT_OF_STOCK", "pid": pid, "name": p_name})
            elif old_stock == 0 and new_stock == 1:
                back_count += 1
                cur.execute("""
                    INSERT INTO flipkart_changes 
                    (snapshot_id, detected_at, product_id, name, change_type, old_value, new_value, diff_amount, pct_change, product_url, image_url)
                    VALUES (?, ?, ?, ?, 'BACK_IN_STOCK', 'Out of Stock', 'Back In Stock', 0, 0, ?, ?)
                """, (snapshot_id, now_iso, pid, p_name, p_url, p_img))
                changes_recorded.append({"type": "BACK_IN_STOCK", "pid": pid, "name": p_name})

        else:
            # If not in previous snapshot and previous snapshot existed -> NEW_LISTING
            if prev_items:
                new_count += 1
                cur.execute("""
                    INSERT INTO flipkart_changes 
                    (snapshot_id, detected_at, product_id, name, change_type, old_value, new_value, diff_amount, pct_change, product_url, image_url)
                    VALUES (?, ?, ?, ?, 'NEW_LISTING', 'Not in Catalog', ?, 0, 0, ?, ?)
                """, (snapshot_id, now_iso, pid, p_name, f"Listed at ₹{new_price:,.0f}", p_url, p_img))
                changes_recorded.append({"type": "NEW_LISTING", "pid": pid, "name": p_name, "price": new_price})

        # Also detect if product explicitly marked out of stock in current json
        if not p.get("in_stock", True) and pid not in prev_items:
            oos_count += 1
            cur.execute("""
                INSERT INTO flipkart_changes 
                (snapshot_id, detected_at, product_id, name, change_type, old_value, new_value, diff_amount, pct_change, product_url, image_url)
                VALUES (?, ?, ?, ?, 'OUT_OF_STOCK', 'Unknown', 'Out of Stock', 0, 0, ?, ?)
            """, (snapshot_id, now_iso, pid, p_name, p_url, p_img))

    # B. Do not mark un-fetched products as DELISTED or Out of Stock;
    # partial/variant JSON uploads should preserve existing catalog stock status.

    # C. Save the new snapshot
    for p in parsed_items:
        cur.execute("""
            INSERT INTO flipkart_snapshots 
            (snapshot_id, snapshot_date, product_id, name, price, mrp, rating, review_count, in_stock, product_url, image_url)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """, (
            snapshot_id, now_iso, p["product_id"], p["name"], float(p["price"]),
            p.get("mrp"), p.get("rating"),
            p.get("review_count"), 1 if p.get("in_stock", True) else 0,
            p.get("product_url", ""), p.get("image_url", "")
        ))

    return {
        "snapshot_id": snapshot_id,
        "total_items": len(parsed_items),
        "price_hikes": hikes_count,
        "price_drops": drops_count,
        "out_of_stock": oos_count,
        "back_in_stock": back_count,
        "delisted": delisted_count,
        "new_listings": new_count,
        "changes": changes_recorded
    }


def get_flipkart_delta_analytics(conn: sqlite3.Connection) -> Dict[str, Any]:
    """Returns the latest Flipkart changes, price movements, delisted items and snapshot stats."""
    init_flipkart_snapshot_db(conn)
    cur = conn.cursor()

    cur.execute("""
        SELECT * FROM flipkart_changes 
        ORDER BY detected_at DESC, id DESC 
        LIMIT 150
    """)
    changes = [dict(r) for r in cur.fetchall()]

    hikes = [c for c in changes if c.get("change_type") == "PRICE_HIKE"]
    drops = [c for c in changes if c.get("change_type") == "PRICE_DROP"]
    oos = [c for c in changes if c.get("change_type") == "OUT_OF_STOCK"]
    delisted = [c for c in changes if c.get("change_type") == "DELISTED"]
    new_skus = [c for c in changes if c.get("change_type") == "NEW_LISTING"]
    back_in = [c for c in changes if c.get("change_type") == "BACK_IN_STOCK"]

    cur.execute("""
        SELECT count(DISTINCT snapshot_id), max(snapshot_date) 
        FROM flipkart_snapshots
    """)
    snap_stats = cur.fetchone()

    total_snapshots = snap_stats[0] if snap_stats and snap_stats[0] else 0
    latest_snapshot_date = snap_stats[1] if snap_stats and snap_stats[1] else None

    return {
        "changes_items": changes,
        "price_hikes": hikes,
        "price_drops": drops,
        "out_of_stock": oos,
        "delisted": delisted,
        "new_skus": new_skus,
        "back_in_stock": back_in,
        "summary": {
            "price_hikes_count": len(hikes),
            "price_drops_count": len(drops),
            "out_of_stock_count": len(oos),
            "delisted_count": len(delisted),
            "new_skus_count": len(new_skus),
            "back_in_stock_count": len(back_in),
            "total_snapshots": total_snapshots,
            "latest_snapshot_date": latest_snapshot_date
        }
    }


# ------------------------------------------------------------------------------
# 8. Flipkart Catalog Crawler & Delta Synchronization Runner
# ------------------------------------------------------------------------------
def fetch_flipkart_catalog_live(max_pages: int = 6) -> List[Dict[str, Any]]:
    """
    Crawls live Flipkart brand and search pages for Spice Nest products.
    Extracts exact selling price, MRP, ratings, reviews, stock availability,
    image URL, and product URL from embedded JSON state.
    """
    urls = [
        "https://www.flipkart.com/food-products/spice-nest~brand/pr?sid=eat&page=1",
        "https://www.flipkart.com/food-products/spice-nest~brand/pr?sid=eat&page=2",
    ]
    for p in range(1, max_pages + 1):
        urls.append(f"https://www.flipkart.com/search?q=Spice+Nest&page={p}")

    headers = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/webp,*/*;q=0.8",
        "Accept-Language": "en-US,en;q=0.9"
    }

    discovered: Dict[str, Dict[str, Any]] = {}

    for url in urls:
        try:
            req = urllib.request.Request(url, headers=headers)
            with urllib.request.urlopen(req, timeout=12) as resp:
                html = resp.read().decode("utf-8", errors="ignore")

            m = re.search(r'<script[^>]*>window\.__INITIAL_STATE__\s*=\s*(\{.*?\});?</script>', html, re.S)
            if not m:
                continue
            data = json.loads(m.group(1))
            slots = data.get("pageDataV4", {}).get("page", {}).get("data", {})
            for slot_id, slot_val in slots.items():
                if not isinstance(slot_val, list):
                    continue
                for widget_obj in slot_val:
                    data_sub = widget_obj.get("widget", {}).get("data", {})
                    if "products" in data_sub:
                        for p in data_sub["products"]:
                            pi = p.get("productInfo", {}).get("value", {})
                            if not pi:
                                continue
                            title = pi.get("titles", {}).get("title") or ""
                            # Filter for Spice Nest brand
                            if "spice nest" not in title.lower():
                                continue
                            pid = pi.get("id")
                            if not pid:
                                continue

                            pricing = pi.get("pricing", {})
                            prices = pricing.get("prices", [])
                            selling_price = None
                            mrp = None
                            for pr in prices:
                                if pr.get("value") is None:
                                    continue
                                if pr.get("strikeOff"):
                                    mrp = float(pr["value"])
                                else:
                                    selling_price = float(pr["value"])
                            if selling_price is None:
                                continue

                            rating_data = pi.get("rating", {})
                            rating = rating_data.get("average")
                            reviews = rating_data.get("reviewCount")
                            avail = pi.get("availability", {})
                            in_stock = 1 if (avail.get("displayState") == "IN_STOCK") else 0

                            base_url = pi.get("baseUrl", "")
                            prod_url = f"https://www.flipkart.com{base_url}" if base_url.startswith("/") else base_url
                            images = pi.get("media", {}).get("images", [])
                            img_url = ""
                            if images and images[0].get("url"):
                                img_url = images[0]["url"].replace("{@width}", "612").replace("{@height}", "612").replace("{@quality}", "70")
                                if img_url.startswith("http://"):
                                    img_url = "https://" + img_url[7:]

                            discovered[pid] = {
                                "product_id": pid,
                                "name": title,
                                "price": selling_price,
                                "mrp": mrp,
                                "rating": rating,
                                "review_count": reviews,
                                "in_stock": in_stock,
                                "image_url": img_url,
                                "product_url": prod_url
                            }
            time.sleep(0.3)
        except Exception:
            continue

    return list(discovered.values())


def sync_flipkart_catalog(db_path: str = DEFAULT_DB_PATH, use_live: bool = True) -> Dict[str, Any]:
    """
    Full Flipkart catalog synchronization & delta audit:
    1. Fetches latest live listings or loads existing catalog
    2. Updates flipkart_catalog SQLite table
    3. Records snapshot & performs delta diff (hikes, drops, OOS, delisted)
    4. Syncs seller orders & P&L
    5. Exports updated flipkart_catalog.json and flipkart_catalog.csv
    """
    now_iso = dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S")

    # Paths
    dir_name = os.path.dirname(os.path.abspath(__file__))
    root_dir = os.path.dirname(dir_name) if os.path.basename(dir_name) == "spice-nest-hub" else dir_name

    json_paths = [
        os.path.join(dir_name, "flipkart_catalog.json"),
        os.path.join(root_dir, "flipkart_catalog.json")
    ]
    csv_path = os.path.join(dir_name, "flipkart_catalog.csv")

    # 1. Fetch live products if requested
    live_items = []
    if use_live:
        try:
            live_items = fetch_flipkart_catalog_live()
        except Exception:
            live_items = []

    if not live_items:
        return {"status": "UNAVAILABLE", "synced_items_count": 0, "orders_synced": 0}
    items_to_process = live_items

    # 2. Database update
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    try:
        cur = conn.cursor()
        cur.execute("""
            CREATE TABLE IF NOT EXISTS flipkart_catalog (
                product_id TEXT PRIMARY KEY,
                name TEXT,
                price REAL,
                mrp REAL,
                rating REAL,
                review_count INT,
                in_stock INT,
                image_url TEXT,
                product_url TEXT,
                last_seen TEXT
            )
        """)

        # Upsert items into flipkart_catalog
        for p in items_to_process:
            cur.execute("""
                INSERT INTO flipkart_catalog (product_id, name, price, mrp, rating, review_count, in_stock, image_url, product_url, last_seen)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(product_id) DO UPDATE SET
                    name=excluded.name,
                    price=excluded.price,
                    mrp=excluded.mrp,
                    rating=excluded.rating,
                    review_count=excluded.review_count,
                    in_stock=excluded.in_stock,
                    image_url=excluded.image_url,
                    product_url=excluded.product_url,
                    last_seen=excluded.last_seen
            """, (
                p["product_id"], p["name"], float(p["price"]),
                p.get("mrp"), p.get("rating"),
                p.get("review_count"), 1 if p.get("in_stock", 1) else 0,
                p.get("image_url", ""), p.get("product_url", ""), now_iso
            ))

        # 3. Record snapshot & diff
        diff_res = record_flipkart_snapshot_and_diff(conn, items_to_process, now_iso)
        conn.commit()

        # Fetch all updated catalog rows
        all_catalog = [dict(r) for r in conn.execute("SELECT * FROM flipkart_catalog ORDER BY in_stock DESC, name ASC").fetchall()]
    finally:
        conn.close()

    # 4. Sync Orders & P&L
    orders_res = sync_flipkart_orders(db_path=db_path)

    # 5. Export updated flipkart_catalog.json and flipkart_catalog.csv
    for jp in set(json_paths):
        try:
            with open(jp, "w", encoding="utf-8") as f:
                json.dump(all_catalog, f, indent=2, ensure_ascii=False)
        except Exception as e:
            print(f"Notice: unable to write {jp}: {e}")

    try:
        with open(csv_path, "w", newline="", encoding="utf-8") as f:
            w = csv.writer(f)
            w.writerow(["product_id", "name", "price", "mrp", "rating", "review_count", "in_stock", "image_url", "product_url"])
            for p in all_catalog:
                w.writerow([p["product_id"], p["name"], p["price"], p["mrp"], p["rating"], p["review_count"], bool(p["in_stock"]), p.get("image_url", ""), p.get("product_url", "")])
    except Exception as e:
        print(f"Notice: unable to write {csv_path}: {e}")

    return {
        "status": "SUCCESS",
        "timestamp": now_iso,
        "total_catalog_items": len(all_catalog),
        "synced_items_count": len(items_to_process),
        "in_stock_count": sum(1 for p in all_catalog if p.get("in_stock")),
        "out_of_stock_count": sum(1 for p in all_catalog if not p.get("in_stock")),
        "diff": diff_res,
        "orders_synced": orders_res.get("count", 0),
        "json_paths": list(set(json_paths))
    }


def main():
    print("=" * 70)
    print("🌶️  SPICE NEST HUB - FLIPKART CATALOG & DELTA SYNCHRONIZATION")
    print(f"Timestamp: {dt.datetime.now():%Y-%m-%d %H:%M:%S}")
    print("=" * 70)

    print("\n▶ [1/4] Crawling live Flipkart catalog & verifying store listings...")
    res = sync_flipkart_catalog()

    diff = res.get("diff", {})
    changes = diff.get("changes", [])
    hikes = [c for c in changes if c.get("type") == "PRICE_HIKE"]
    drops = [c for c in changes if c.get("type") == "PRICE_DROP"]
    oos = [c for c in changes if c.get("type") == "OUT_OF_STOCK"]
    delisted = [c for c in changes if c.get("type") == "DELISTED"]
    new_skus = [c for c in changes if c.get("type") == "NEW_LISTING"]
    back_in = [c for c in changes if c.get("type") == "BACK_IN_STOCK"]

    print(f"\n✅ [2/4] Catalog Synchronization Complete:")
    print(f"   • Total Products in Catalog : {res['total_catalog_items']}")
    print(f"   • In Stock Items            : {res['in_stock_count']}")
    print(f"   • Out of Stock Items        : {res['out_of_stock_count']}")
    print(f"   • Snapshot ID               : {diff.get('snapshot_id', 'N/A')}")

    print(f"\n📊 [3/4] Delta Intelligence Audit:")
    print(f"   • 🔺 Price Hikes            : {len(hikes)}")
    for h in hikes[:5]:
        print(f"      - {h.get('name')[:40]}...: ₹{h.get('old')} -> ₹{h.get('new')} (+₹{h.get('diff')}, +{h.get('pct')}%)")
    print(f"   • 🔻 Price Drops            : {len(drops)}")
    for d in drops[:5]:
        print(f"      - {d.get('name')[:40]}...: ₹{d.get('old')} -> ₹{d.get('new')} (-₹{abs(d.get('diff'))}, -{d.get('pct')}%)")
    print(f"   • ⚠️ Out of Stock (New)     : {len(oos)}")
    print(f"   • 🔄 Back in Stock          : {len(back_in)}")
    print(f"   • 🚨 Delisted from Search   : {len(delisted)}")
    print(f"   • 🟢 New Listings Discovered: {len(new_skus)}")
    for ns in new_skus[:5]:
        print(f"      - {ns.get('name')[:45]}... (₹{ns.get('price')})")

    print(f"\n💾 [4/4] Output Files Updated:")
    for jp in res["json_paths"]:
        print(f"   • JSON: {jp}")
    print(f"   • CSV : flipkart_catalog.csv")
    print(f"   • DB  : spicenest.db (flipkart_catalog, flipkart_snapshots, flipkart_changes, flipkart_orders)")
    print(f"   • Orders Synced: {res.get('orders_synced', 0)}")
    print("\n" + "=" * 70)
    print("🏁 FLIPKART CATALOG & DELTA SYNCHRONIZATION SUCCESSFUL")
    print("=" * 70)


if __name__ == "__main__":
    main()


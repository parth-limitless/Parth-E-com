"""JioMart catalog imports and price observations."""
from datetime import datetime, timezone
import math
from urllib.parse import urlsplit


def _amount(value):
    if value is None or value == "":
        return None
    if isinstance(value, bool):
        raise ValueError("Expected a number")
    number = float(str(value).replace("₹", "").replace(",", "").strip())
    if not math.isfinite(number) or number < 0:
        raise ValueError("Expected a finite, nonnegative number")
    return number


def _url(value):
    value = str(value or "").strip()
    if not value:
        return ""
    parsed = urlsplit(value)
    if parsed.scheme not in {"http", "https"} or not parsed.hostname:
        raise ValueError("Expected an HTTP or HTTPS URL")
    return value


class CatalogValidationError(ValueError):
    def __init__(self, issues):
        self.issues = issues
        super().__init__(f"{len(issues)} catalog validation issue(s)")


def parse_catalog(data):
    if isinstance(data, dict):
        data = next((data[key] for key in ("products", "catalog", "data") if key in data), [data])
    if not isinstance(data, list) or not data:
        raise ValueError("Expected a nonempty list of products")
    rows, ids, issues = [], set(), []
    for index, item in enumerate(data, 1):
        try:
            if not isinstance(item, dict):
                raise ValueError("Expected a product object")
            product_id = item.get("product_id") or item.get("id")
            name = item.get("name") or item.get("title")
            missing = []
            if (isinstance(product_id, bool) or not isinstance(product_id, (str, int))
                    or not str(product_id).strip()):
                missing.append("product_id")
            elif str(product_id).strip().lower().startswith("local-jm-"):
                missing.append("product_id (JioMart source ID required)")
            if not isinstance(name, str) or not name.strip():
                missing.append("name")
            if item.get("price") is None or item.get("price") == "":
                missing.append("price")
            if missing:
                issues.append({"row": index, "name": name if isinstance(name, str) else "",
                               "fields": missing, "message": "Missing or invalid required fields"})
                continue
            product_id = str(product_id).strip()
            if product_id in ids:
                issues.append({"row": index, "name": name, "fields": ["product_id"],
                               "message": f"Duplicate product ID {product_id}"})
                continue
            price = _amount(item["price"])
            if price is None:
                raise ValueError("Selling price is required")
            stock = item.get("in_stock")
            if stock is not None and (type(stock) not in (bool, int) or stock not in (0, 1)):
                raise ValueError("in_stock must be true, false, 0 or 1")
            rating = _amount(item.get("rating"))
            reviews = _amount(item.get("review_count"))
            if rating is not None and rating > 5:
                raise ValueError("Rating must be between 0 and 5")
            if reviews is not None and (not reviews.is_integer() or reviews >= 2**63):
                raise ValueError("Review count must be a whole number")
            rows.append((product_id, name.strip(), price, _amount(item.get("mrp")), rating,
                         int(reviews) if reviews is not None else None, stock,
                         _url(item.get("image_url") or item.get("img")),
                         _url(item.get("product_url") or item.get("url"))))
            ids.add(product_id)
        except (TypeError, ValueError, OverflowError) as exc:
            issues.append({"row": index, "fields": [], "message": str(exc)})
    if issues:
        raise CatalogValidationError(issues)
    return rows


def init_catalog(conn):
    conn.execute("""CREATE TABLE IF NOT EXISTS jiomart_catalog (
        product_id TEXT PRIMARY KEY, name TEXT, price REAL, mrp REAL,
        rating REAL, review_count INTEGER, in_stock INTEGER, image_url TEXT,
        product_url TEXT, last_seen TEXT)""")
    conn.execute("""CREATE TABLE IF NOT EXISTS jiomart_sku_map (
        product_id TEXT PRIMARY KEY, clean_sku TEXT NOT NULL)""")
    conn.execute("""CREATE TABLE IF NOT EXISTS jiomart_price_history (
        product_id TEXT, observed_at TEXT, price REAL NOT NULL,
        PRIMARY KEY (product_id, observed_at))""")


def save_catalog(conn, rows):
    observed = datetime.now(timezone.utc).isoformat(timespec="microseconds")
    added = updated = pending = 0
    for row in rows:
        product_id = row[0]
        existing = conn.execute("SELECT 1 FROM jiomart_catalog WHERE product_id=?", (product_id,)).fetchone()
        added += existing is None
        updated += existing is not None
        conn.execute("""
            INSERT INTO jiomart_catalog
            (product_id,name,price,mrp,rating,review_count,in_stock,image_url,product_url,last_seen)
            VALUES (?,?,?,?,?,?,?,?,?,?)
            ON CONFLICT(product_id) DO UPDATE SET name=excluded.name, price=excluded.price,
                mrp=excluded.mrp, rating=excluded.rating, review_count=excluded.review_count,
                in_stock=excluded.in_stock, image_url=excluded.image_url,
                product_url=excluded.product_url, last_seen=excluded.last_seen
        """, (*row, observed))
        recent = conn.execute("""
            SELECT price FROM jiomart_price_history WHERE product_id=?
            ORDER BY observed_at DESC LIMIT 1
        """, (product_id,)).fetchone()
        if not recent or recent[0] != row[2]:
            conn.execute("INSERT INTO jiomart_price_history VALUES (?,?,?)", (product_id, observed, row[2]))
        if not conn.execute("SELECT 1 FROM jiomart_sku_map WHERE product_id=?", (product_id,)).fetchone():
            pending += 1
    return {"added": added, "updated": updated, "pending_mapping": pending}


def read_catalog(conn):
    tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    if "jiomart_catalog" not in tables:
        return []
    history = {}
    observations = conn.execute("""
        SELECT product_id, observed_at, price FROM jiomart_price_history
        ORDER BY observed_at DESC
    """) if "jiomart_price_history" in tables else ()
    for product_id, observed, price in observations:
        history.setdefault(product_id, []).append((observed[:19].replace("T", " "), price))
    query = """SELECT l.*, m.clean_sku FROM jiomart_catalog l
        LEFT JOIN jiomart_sku_map m USING(product_id) ORDER BY l.name, l.product_id"""
    if "jiomart_sku_map" not in tables:
        query = "SELECT *, NULL AS clean_sku FROM jiomart_catalog ORDER BY name, product_id"
    rows = [dict(row) for row in conn.execute(query)]
    for row in rows:
        for field in ("image_url", "product_url"):
            try:
                row[field] = _url(row[field])
            except ValueError:
                row[field] = ""
        row["history"] = history.get(row["product_id"], [])
    return rows

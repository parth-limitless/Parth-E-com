"""Seller snapshot membership and price history shared by imports and Compare Hub."""
import sqlite3
from contextlib import closing
from datetime import datetime
from pathlib import Path


def prepare_inventory(path):
    with closing(sqlite3.connect(path)) as conn, conn:
        tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if "hub_price_history" in tables:
            return
        if tables:
            folder = Path(path).parent / "output" / "backups"
            folder.mkdir(parents=True, exist_ok=True)
            backup = folder / f"before-inventory-{datetime.now():%Y%m%d-%H%M%S-%f}.db"
            with closing(sqlite3.connect(backup)) as destination:
                conn.backup(destination)
        conn.execute("BEGIN IMMEDIATE")
        for table in ("flipkart_seller_listings", "amazon_seller_listings", "meesho_public_catalog"):
            columns = {r[1] for r in conn.execute(f"PRAGMA table_info({table})")}
            if not columns:
                continue
            additions = ["prev_price REAL"] if table == "meesho_public_catalog" else ["is_current INTEGER NOT NULL DEFAULT 1"]
            if table == "flipkart_seller_listings":
                additions.extend(["listing_id TEXT", "new_final_price REAL", "new_settlement REAL"])
            for definition in additions:
                if definition.split()[0] not in columns:
                    conn.execute(f"ALTER TABLE {table} ADD COLUMN {definition}")
        conn.execute("""CREATE TABLE IF NOT EXISTS hub_price_history (
            platform TEXT, sku TEXT, day TEXT, price REAL,
            PRIMARY KEY(platform, sku, day))""")


def record_prices(conn, platform, day, prices):
    conn.executemany(
        """INSERT INTO hub_price_history VALUES (?, ?, ?, ?)
           ON CONFLICT(platform, sku, day) DO UPDATE SET price=excluded.price""",
        [(platform, sku, day, price) for sku, price in prices if price and price > 0],
    )

"""Read-only reporting views excluding records created by the old simulator."""
import sqlite3

_SEED_COSTS = [
    ("SN-CHILLI-500", "Kashmiri Lal Mirch (500g)", 195.0, 18.0),
    ("SN-TURMERIC-500", "Organic Salem Turmeric Powder (500g)", 130.0, 18.0),
    ("SN-GARAM-250", "Royal Shahi Garam Masala (250g)", 185.0, 15.0),
    ("SN-CARDAMOM-100", "Whole Green Cardamom 8mm (100g)", 290.0, 12.0),
    ("SN-JEERA-500", "Jeera Whole Cumin Seeds (500g)", 175.0, 18.0),
    ("SN-PEPPER-200", "Black Pepper Tellicherry (200g)", 220.0, 15.0)
]


def install_reporting_views(conn: sqlite3.Connection):
    for table, required, exclude in [
        ("flipkart_orders", {"order_item_id", "fsn", "tracking_id"},
         """order_item_id GLOB 'FK-ITEM-50[0-9][0-9][0-9]'
            AND fsn GLOB 'SPICE[0-9]*' AND tracking_id GLOB 'FMPC[0-9]*'"""),
        ("sku_costs", {"sku", "product_title", "unit_cost", "packaging_cost"},
         "(sku, product_title, unit_cost, packaging_cost) IN (" +
         ", ".join(str(row) for row in _SEED_COSTS) + ")"),
    ]:
        columns = {r[1] for r in conn.execute(f"PRAGMA table_info({table})")}
        if columns:
            where = f" WHERE NOT COALESCE(({exclude}), 0)" if required <= columns else ""
            conn.execute(f"CREATE TEMP VIEW IF NOT EXISTS verified_{table} AS SELECT * FROM main.{table}{where}")

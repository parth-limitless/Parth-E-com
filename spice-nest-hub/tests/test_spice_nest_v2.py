"""Deterministic Acceptance Test Suite (Fixtures 1-10) for Spice Nest Hub 2.0.

Runs entirely against isolated temporary SQLite databases (never touches live spicenest.db).
"""

from __future__ import annotations

import datetime as _dt
import os
import sqlite3
import tempfile
import unittest

import app as main_app
from analytics.imports import generate_csv_template, import_csv_feed
from analytics.insights import (
    get_cannibalization_signals,
    get_customer_churn_risk,
    get_india_demand_heatmap,
    get_marketplace_health_score,
    get_seasonal_forecast,
    get_suspicious_return_patterns,
)
from analytics.simulator import run_digital_twin, run_what_if_simulation
from auth import create_user
from db_migrations import get_db_connection, normalize_quantity, run_migrations, utc_now_iso
from decisions.rules import (
    evaluate_d1_loss_making_skus,
    evaluate_d2_stock_risk,
    evaluate_d3_competitor_price_drop,
    evaluate_d4_underperforming_ads,
    evaluate_d5_competitor_oos,
    evaluate_d6_demand_growth,
)
from decisions.service import list_decisions, review_decision, run_decision_analysis
from reports.backup import create_encrypted_backup, restore_encrypted_backup
from reports.ceo_report import build_ceo_report_data, deliver_ceo_report, export_ceo_report_excel, export_ceo_report_pdf
from workers.tasks import enqueue_or_run_decision_analysis, postgres_migration_dry_run, record_collector_run


def _init_isolated_db(db_path: str) -> None:
    run_migrations(db_path)
    with get_db_connection(db_path) as conn:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS flipkart_orders (
                order_item_id TEXT PRIMARY KEY,
                order_id TEXT,
                order_date TEXT,
                fsn TEXT,
                sku TEXT,
                title TEXT,
                quantity INTEGER,
                selling_price REAL,
                total_revenue REAL,
                item_unit_cost REAL,
                total_cogs REAL,
                marketplace_fee REAL,
                shipping_penalty REAL,
                net_pnl REAL,
                pnl_status TEXT,
                shipment_status TEXT,
                return_type TEXT,
                last_synced_at TEXT
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS sku_costs (
                sku TEXT PRIMARY KEY,
                product_title TEXT,
                unit_cost REAL,
                packaging_cost REAL
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS transactions (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                customer_id TEXT,
                order_date TEXT,
                amount REAL
            )
            """
        )
        conn.commit()


class TestSpiceNestV2Acceptance(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.TemporaryDirectory()
        self.db_path = os.path.join(self.tmpdir.name, "test_v2.db")
        _init_isolated_db(self.db_path)
        self._old_db = main_app.app.config.get("DB_PATH")
        main_app.app.config["DB_PATH"] = self.db_path
        main_app.app.config["TESTING"] = True
        self.client = main_app.app.test_client()

    def tearDown(self):
        main_app.app.config["DB_PATH"] = self._old_db
        self.tmpdir.cleanup()

    # Fixture 1: What-If Pricing Simulator (B1)
    def test_fixture_1_what_if_simulator(self):
        res = run_what_if_simulation(
            current_price=199, proposed_price=179, current_volume=100, variable_cost=129
        )
        self.assertEqual(res["current_total_contribution"], 7000.0)
        self.assertEqual(res["proposed_unit_contribution"], 50.0)
        self.assertEqual(res["required_units"], 140)
        self.assertEqual(res["additional_units"], 40)
        self.assertEqual(res["required_uplift_pct"], 40.0)
        self.assertTrue(res["reachable"])

        unreach = run_what_if_simulation(
            current_price=199, proposed_price=129, current_volume=100, variable_cost=129
        )
        self.assertFalse(unreach["reachable"])
        self.assertIsNone(unreach["required_units"])

    # Fixture 2: Stock Risk (D2)
    def test_fixture_2_stock_risk_and_zero_sales(self):
        with get_db_connection(self.db_path) as conn:
            conn.execute(
                """
                INSERT INTO inventory_batches
                (batch_id, sku, warehouse, total_units, reserved_units, blocked_units,
                 expiry_date, lead_time_days, safety_days, inbound_units, updated_at)
                VALUES ('B1', 'GARLIC-200', 'MAIN', 240, 0, 0, '2027-12-31', 10, 0, 0, ?)
                """,
                (utc_now_iso(),),
            )
            conn.execute(
                """
                INSERT INTO inventory_batches
                (batch_id, sku, warehouse, total_units, reserved_units, blocked_units,
                 expiry_date, lead_time_days, safety_days, inbound_units, updated_at)
                VALUES ('B2', 'ZERO-DEMAND', 'MAIN', 100, 0, 0, '2027-12-31', 10, 0, 0, ?)
                """,
                (utc_now_iso(),),
            )
            conn.commit()
            res = evaluate_d2_stock_risk(conn, "2026-12-16", daily_demand_override={"GARLIC-200": 30.0, "ZERO-DEMAND": 0.0})

        self.assertEqual(len(res), 1)
        calc = res[0]["calculation"]
        self.assertEqual(calc["days_of_cover"], 8.0)
        self.assertEqual(calc["shortage_units"], 60)

    # Fixture 3: Competitor Price Reduction (D3)
    def test_fixture_3_competitor_price_drop(self):
        now = _dt.datetime.now(_dt.timezone.utc)
        t_prev = (now - _dt.timedelta(hours=12)).strftime("%Y-%m-%dT%H:%M:%SZ")
        t_curr = (now - _dt.timedelta(hours=1)).strftime("%Y-%m-%dT%H:%M:%SZ")
        t_stale = (now - _dt.timedelta(hours=72)).strftime("%Y-%m-%dT%H:%M:%SZ")

        with get_db_connection(self.db_path) as conn:
            # Valid exact 15% drop: 200 -> 170
            conn.execute(
                """
                INSERT INTO competitor_observations
                (sku, competitor_name, platform, pin_code, pack_qty, net_qty_base, base_unit, price_paise, in_stock, scan_status, observed_at)
                VALUES
                  ('SKU-A', 'Comp1', 'Amazon', '380001', 1, 200, 'g', 20000, 1, 'VALID', ?),
                  ('SKU-A', 'Comp1', 'Amazon', '380001', 1, 200, 'g', 17000, 1, 'VALID', ?),
                  ('SKU-MISMATCH', 'Comp1', 'Amazon', '380001', 1, 200, 'g', 20000, 1, 'VALID', ?),
                  ('SKU-MISMATCH', 'Comp1', 'Amazon', '400001', 1, 200, 'g', 15000, 1, 'VALID', ?),
                  ('SKU-STALE', 'Comp1', 'Amazon', '380001', 1, 200, 'g', 20000, 1, 'VALID', ?),
                  ('SKU-STALE', 'Comp1', 'Amazon', '380001', 1, 200, 'g', 15000, 1, 'VALID', ?),
                  ('SKU-PARTIAL', 'Comp1', 'Amazon', '380001', 1, 200, 'g', 20000, 1, 'VALID', ?),
                  ('SKU-PARTIAL', 'Comp1', 'Amazon', '380001', 1, 200, 'g', 15000, 1, 'PARTIAL', ?)
                """,
                (t_prev, t_curr, t_prev, t_curr, t_stale, t_stale, t_prev, t_curr),
            )
            conn.commit()
            res = evaluate_d3_competitor_price_drop(conn, now_utc=now)

        self.assertEqual(len(res), 1)
        self.assertEqual(res[0]["sku"], "SKU-A")
        self.assertEqual(res[0]["calculation"]["drop_pct"], 15.0)

    # Fixture 4: Competitor Out of Stock (D5)
    def test_fixture_4_competitor_oos_and_restock(self):
        now = _dt.datetime.now(_dt.timezone.utc)
        t1 = (now - _dt.timedelta(hours=10)).strftime("%Y-%m-%dT%H:%M:%SZ")
        t2 = (now - _dt.timedelta(hours=2)).strftime("%Y-%m-%dT%H:%M:%SZ")
        t3 = (now - _dt.timedelta(minutes=10)).strftime("%Y-%m-%dT%H:%M:%SZ")

        with get_db_connection(self.db_path) as conn:
            conn.execute(
                """
                INSERT INTO inventory_batches (batch_id, sku, total_units, reserved_units, blocked_units, updated_at)
                VALUES ('B10', 'SKU-OOS', 50, 0, 0, ?)
                """,
                (t1,),
            )
            # Blocked crawl must NOT trigger
            conn.execute(
                """
                INSERT INTO competitor_observations
                (sku, competitor_name, platform, pin_code, pack_qty, net_qty_base, base_unit, price_paise, in_stock, scan_status, observed_at)
                VALUES
                  ('SKU-OOS', 'CompBlocked', 'Blinkit', '380001', 1, 200, 'g', 0, 0, 'BLOCKED', ?),
                  ('SKU-OOS', 'CompBlocked', 'Blinkit', '380001', 1, 200, 'g', 0, 0, 'BLOCKED', ?),
                  ('SKU-OOS', 'CompReal', 'Blinkit', '380001', 1, 200, 'g', 0, 0, 'VALID', ?),
                  ('SKU-OOS', 'CompReal', 'Blinkit', '380001', 1, 200, 'g', 0, 0, 'VALID', ?)
                """,
                (t1, t2, t1, t2),
            )
            conn.commit()
            out = evaluate_d5_competitor_oos(conn, now_utc=now)
            self.assertEqual(len(out["decisions"]), 1)
            self.assertIn("CompReal", out["decisions"][0]["title"])

            # Restocking closes/expires it
            conn.execute(
                """
                INSERT INTO competitor_observations
                (sku, competitor_name, platform, pin_code, pack_qty, net_qty_base, base_unit, price_paise, in_stock, scan_status, observed_at)
                VALUES ('SKU-OOS', 'CompReal', 'Blinkit', '380001', 1, 200, 'g', 20000, 1, 'VALID', ?)
                """,
                (t3,),
            )
            conn.commit()
            out2 = evaluate_d5_competitor_oos(conn, now_utc=now)
            self.assertEqual(len(out2["decisions"]), 0)
            self.assertIn("D5:Blinkit:SKU-OOS:CompReal:380001", out2["expire_entity_keys"])

    # Fixture 5: Demand Growth (D6)
    def test_fixture_5_demand_growth_and_new_activity(self):
        as_of = _dt.date(2026, 12, 16)
        with get_db_connection(self.db_path) as conn:
            # Populate all 7 previous days (100 units total) & all 7 current days (135 units total) for SKU-GROW
            # and 0 -> 35 units for SKU-NEW
            oid = 1
            for i in range(7):
                prev_d = (as_of - _dt.timedelta(days=14 - i)).isoformat()
                curr_d = (as_of - _dt.timedelta(days=7 - i)).isoformat()
                p_qty = 15 if i < 2 else 14  # 30 + 70 = 100
                c_qty = 20 if i < 2 else 19  # 40 + 95 = 135
                conn.execute(
                    "INSERT INTO flipkart_orders (order_item_id, order_date, sku, quantity, total_revenue, shipment_status) VALUES (?, ?, 'SKU-GROW', ?, 1000, 'DELIVERED')",
                    (f"O{oid}", prev_d, p_qty),
                )
                oid += 1
                conn.execute(
                    "INSERT INTO flipkart_orders (order_item_id, order_date, sku, quantity, total_revenue, shipment_status) VALUES (?, ?, 'SKU-GROW', ?, 1000, 'DELIVERED')",
                    (f"O{oid}", curr_d, c_qty),
                )
                oid += 1
                conn.execute(
                    "INSERT INTO flipkart_orders (order_item_id, order_date, sku, quantity, total_revenue, shipment_status) VALUES (?, ?, 'SKU-NEW', ?, 500, 'DELIVERED')",
                    (f"O{oid}", curr_d, 5),  # 7 * 5 = 35
                )
                oid += 1
            conn.commit()
            res = evaluate_d6_demand_growth(conn, as_of.isoformat())

        by_sku = {r["sku"]: r for r in res}
        self.assertEqual(by_sku["SKU-GROW"]["calculation"]["growth_pct"], 35.0)
        self.assertEqual(by_sku["SKU-NEW"]["calculation"]["classification"], "new_activity")
        self.assertIsNone(by_sku["SKU-NEW"]["calculation"]["growth_pct"])

    # Fixture 6: Underperforming Ads (D4)
    def test_fixture_6_underperforming_ads(self):
        with get_db_connection(self.db_path) as conn:
            conn.execute(
                """
                INSERT INTO ad_campaigns (campaign_id, platform, sku, date_ist, spend_paise, attributed_revenue_paise, conversions, is_mature, updated_at)
                VALUES ('CAMP-1', 'Flipkart', 'SKU-1', '2026-12-10', 850000, 1700000, 50, 1, ?)
                """,
                (utc_now_iso(),),
            )
            conn.commit()
            res = evaluate_d4_underperforming_ads(conn, "2026-12-01", "2026-12-16")

        self.assertEqual(len(res), 1)
        self.assertEqual(res[0]["calculation"]["roas"], 2.0)
        self.assertEqual(res[0]["impact_type"], "spend_under_review")
        self.assertIsNone(res[0]["calculation"]["recoverable_savings_paise"])

    # Fixture 7: Loss-Making SKU (D1) + Idempotent Reruns + Incomplete Cost Flag
    def test_fixture_7_d1_loss_and_idempotency(self):
        with get_db_connection(self.db_path) as conn:
            conn.execute(
                """
                INSERT INTO flipkart_orders
                (order_item_id, order_date, sku, title, quantity, selling_price, total_revenue,
                 total_cogs, marketplace_fee, shipping_penalty, net_pnl, shipment_status, last_synced_at)
                VALUES
                  ('ORD-1', '2026-12-10', 'LOSS-SKU', 'Loss Item', 1, 200, 200, 150, 50, 25, -25, 'DELIVERED', ?),
                  ('ORD-2', '2026-12-10', 'NOCOST-SKU', 'No Cost Item', 1, 200, 200, 0, 20, 0, 180, 'DELIVERED', ?)
                """,
                (utc_now_iso(), utc_now_iso()),
            )
            conn.commit()

        r1 = run_decision_analysis(db_path=self.db_path, as_of_date="2026-12-16", rules_to_run=["D1"])
        r2 = run_decision_analysis(db_path=self.db_path, as_of_date="2026-12-16", rules_to_run=["D1"])
        listed = list_decisions(db_path=self.db_path, status="pending")
        self.assertEqual(listed["total"], 2)  # No duplicates on rerun
        by_sku = {i["sku"]: i for i in listed["items"]}
        self.assertEqual(by_sku["LOSS-SKU"]["calculation"]["loss_paise"], 2500)
        self.assertEqual(by_sku["NOCOST-SKU"]["calculation"].get("data_quality_flag"), "incomplete_cost")

    # Fixture 8: RBAC (Viewer cannot approve), Idempotent Double Approval & Version Conflict
    def test_fixture_8_rbac_and_review_integrity(self):
        create_user("admin1", "secret123", role="Admin", db_path=self.db_path)
        create_user("viewer1", "secret123", role="Viewer", db_path=self.db_path)

        with get_db_connection(self.db_path) as conn:
            conn.execute(
                """
                INSERT INTO flipkart_orders
                (order_item_id, order_date, sku, title, quantity, selling_price, total_revenue,
                 total_cogs, marketplace_fee, shipping_penalty, net_pnl, shipment_status, last_synced_at)
                VALUES ('ORD-8', '2026-12-10', 'LOSS-8', 'Loss 8', 1, 200, 200, 150, 50, 25, -25, 'DELIVERED', ?)
                """,
                (utc_now_iso(),),
            )
            conn.commit()

        run_res = run_decision_analysis(db_path=self.db_path, as_of_date="2026-12-16", rules_to_run=["D1"])
        dec_id = run_res["decision_ids"][0]

        # Login as Viewer -> cannot approve via API
        self.client.post("/api/auth/login", json={"username": "viewer1", "password": "secret123"})
        resp = self.client.post(f"/api/decisions/{dec_id}/review", json={"action": "approve", "version": 1})
        self.assertEqual(resp.status_code, 403)

        # Login as Admin -> two approvals create only ONE task
        self.client.post("/api/auth/login", json={"username": "admin1", "password": "secret123"})
        a1 = self.client.post(f"/api/decisions/{dec_id}/review", json={"action": "approve", "version": 1}).get_json()
        a2 = self.client.post(f"/api/decisions/{dec_id}/review", json={"action": "approve", "version": 1}).get_json()
        self.assertEqual(a1["status"], "approved")
        self.assertEqual(a1["task_id"], a2["task_id"])
        self.assertTrue(a2["idempotent"])

        # Version conflict rejected
        bad_ver = self.client.post(f"/api/decisions/{dec_id}/review", json={"action": "complete", "version": 99})
        self.assertEqual(bad_ver.status_code, 409)

    # Fixture 9 & 10: Empty states, CEO Report Excel/PDF/Dry-Run Dedup, Backup/Restore, Postgres Dry-Run, Normalization
    def test_fixtures_9_and_10_resilience_reports_backup_and_utils(self):
        self.assertEqual(normalize_quantity(1.5, "kg"), (1500.0, "g"))
        self.assertEqual(normalize_quantity(1, "Ltr"), (1000.0, "ml"))

        # Digital twin supply cap
        twin = run_digital_twin(base_daily_demand=20, selling_price=200, unit_var_cost=120, starting_stock=50, horizon_days=7)
        self.assertEqual(twin["totals"]["fulfilled_units"], 50)
        self.assertEqual(twin["totals"]["lost_sales_units"], 90)

        # Empty analytics states do not crash
        self.assertEqual(get_india_demand_heatmap(self.db_path)["status"], "MISSING_DATA")
        self.assertEqual(get_customer_churn_risk(self.db_path)["status"], "MISSING_DATA")
        self.assertEqual(get_seasonal_forecast(self.db_path)["status"], "INSUFFICIENT_HISTORY")
        self.assertEqual(get_cannibalization_signals(self.db_path)["status"], "INSUFFICIENT_DATA")
        self.assertEqual(get_suspicious_return_patterns(self.db_path)["status"], "OK")
        self.assertEqual(get_marketplace_health_score(self.db_path)["status"], "OK")

        # CSV template & import round-trip
        tpl = generate_csv_template("inventory")
        csv_body = tpl + "B-99,SKU-99,MAIN,100,10,5,2027-01-01,7,2,0,\n"
        imp = import_csv_feed("inventory", csv_body, db_path=self.db_path)
        self.assertEqual(imp["valid_rows"], 1)

        # CEO Report + Excel + PDF + Dry-Run Dedup
        rep = build_ceo_report_data(db_path=self.db_path, business_date="2026-12-15", lang="hinglish")
        xlsx_bytes = export_ceo_report_excel(rep)
        pdf_bytes = export_ceo_report_pdf(rep)
        self.assertTrue(len(xlsx_bytes) > 1000)
        self.assertTrue(pdf_bytes.startswith(b"%PDF-1.4"))

        d1 = deliver_ceo_report("owner", business_date="2026-12-15", dry_run=True, db_path=self.db_path)
        d2 = deliver_ceo_report("owner", business_date="2026-12-15", dry_run=True, db_path=self.db_path)
        self.assertEqual(d1["status"], "DRY_RUN_SENT")
        self.assertEqual(d2["status"], "SKIPPED_DUPLICATE")

        # T3 & T4 worker fallback
        c_run = record_collector_run("test_source", lambda: {"row_count": 5}, db_path=self.db_path)
        self.assertEqual(c_run["status"], "SUCCESS")
        q_run = enqueue_or_run_decision_analysis(db_path=self.db_path, as_of_date="2026-12-16")
        self.assertEqual(q_run["execution_mode"], "local_sync")

        # T10 Encrypted Backup & Isolated Restore
        bk_file = os.path.join(self.tmpdir.name, "backup.snbk")
        restored_db = os.path.join(self.tmpdir.name, "restored.db")
        bk = create_encrypted_backup(self.db_path, bk_file, backup_key="super-secret-backup-key")
        self.assertEqual(bk["status"], "OK")
        rs = restore_encrypted_backup(bk_file, restored_db, backup_key="super-secret-backup-key")
        self.assertEqual(rs["status"], "RESTORED_OK")
        self.assertEqual(rs["row_counts"]["inventory_batches"], 1)

        # T1 Postgres dry-run rehearsal
        pg = postgres_migration_dry_run(self.db_path)
        self.assertEqual(pg["status"], "DRY_RUN_READY")

        # T5 Health & Readiness endpoints
        self.assertEqual(self.client.get("/health").status_code, 200)
        self.assertEqual(self.client.get("/ready").status_code, 200)


if __name__ == "__main__":
    unittest.main()

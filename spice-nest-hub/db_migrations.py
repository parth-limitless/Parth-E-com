"""Versioned additive SQLite (and PostgreSQL-ready) migrations for Spice Nest Hub 2.0.

All migrations are strictly additive and idempotent: existing tables and live business
records are never dropped or overwritten.
"""

from __future__ import annotations

import contextlib
import datetime as _dt
import json
import os
import sqlite3
from typing import Any, Dict, List, Optional, Tuple

IST = _dt.timezone(_dt.timedelta(hours=5, minutes=30))

from hub_config import DB_PATH as DEFAULT_DB_PATH


def utc_now_iso() -> str:
    return _dt.datetime.now(_dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def ist_today_str() -> str:
    return _dt.datetime.now(IST).strftime("%Y-%m-%d")


def normalize_quantity(qty: float, unit: str) -> Tuple[float, str]:
    """Normalize g/kg to grams and ml/l to millilitres for equivalent comparison."""
    u = (unit or "").strip().lower()
    if u in ("kg", "kgs", "kilogram", "kilograms"):
        return round(float(qty) * 1000.0, 3), "g"
    if u in ("g", "gm", "gms", "gram", "grams"):
        return round(float(qty), 3), "g"
    if u in ("l", "ltr", "ltrs", "litre", "litres", "liter", "liters"):
        return round(float(qty) * 1000.0, 3), "ml"
    if u in ("ml", "mls"):
        return round(float(qty), 3), "ml"
    return round(float(qty), 3), u or "unit"


@contextlib.contextmanager
def get_db_connection(db_path: Optional[str] = None):
    path = db_path or DEFAULT_DB_PATH
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    try:
        from verified_data import install_reporting_views
        install_reporting_views(conn)
        yield conn
    finally:
        conn.close()


MIGRATIONS: List[Tuple[int, str, List[str]]] = [
    (
        1,
        "core_decision_engine_and_rbac",
        [
            """
            CREATE TABLE IF NOT EXISTS users (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                username TEXT UNIQUE NOT NULL,
                password_hash TEXT NOT NULL,
                role TEXT NOT NULL CHECK(role IN ('Admin', 'Manager', 'Analyst', 'Viewer')),
                is_active INTEGER NOT NULL DEFAULT 1,
                failed_attempts INTEGER NOT NULL DEFAULT 0,
                locked_until TEXT,
                created_at TEXT NOT NULL
            )
            """,
            """
            CREATE TABLE IF NOT EXISTS canonical_sku_map (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                platform TEXT NOT NULL,
                listing_id TEXT DEFAULT '',
                seller_sku TEXT NOT NULL,
                clean_sku TEXT NOT NULL,
                pack_qty INTEGER NOT NULL DEFAULT 1,
                net_qty REAL NOT NULL DEFAULT 0,
                unit TEXT NOT NULL DEFAULT 'g',
                base_qty REAL NOT NULL DEFAULT 0,
                base_unit TEXT NOT NULL DEFAULT 'g',
                status TEXT NOT NULL DEFAULT 'VERIFIED',
                updated_at TEXT NOT NULL,
                UNIQUE(platform, seller_sku, listing_id)
            )
            """,
            """
            CREATE TABLE IF NOT EXISTS sku_cost_history (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                sku TEXT NOT NULL,
                platform TEXT NOT NULL DEFAULT 'ALL',
                unit_cost_paise INTEGER NOT NULL,
                packaging_cost_paise INTEGER NOT NULL DEFAULT 0,
                effective_from TEXT NOT NULL,
                effective_to TEXT,
                updated_by TEXT NOT NULL DEFAULT 'system',
                created_at TEXT NOT NULL
            )
            """,
            """
            CREATE TABLE IF NOT EXISTS decisions (
                decision_id TEXT PRIMARY KEY,
                rule_code TEXT NOT NULL,
                rule_version TEXT NOT NULL DEFAULT '1.0',
                entity_key TEXT NOT NULL,
                sku TEXT,
                platform TEXT,
                location TEXT DEFAULT '',
                campaign_id TEXT DEFAULT '',
                window_start TEXT NOT NULL,
                window_end TEXT NOT NULL,
                priority TEXT NOT NULL CHECK(priority IN ('Critical', 'High', 'Opportunity')),
                status TEXT NOT NULL DEFAULT 'pending'
                    CHECK(status IN ('pending', 'approved', 'rejected', 'snoozed', 'completed', 'expired', 'failed')),
                version INTEGER NOT NULL DEFAULT 1,
                title TEXT NOT NULL,
                reason TEXT NOT NULL,
                calculation_json TEXT NOT NULL,
                source_refs_json TEXT NOT NULL DEFAULT '[]',
                freshness_ts TEXT NOT NULL,
                confidence TEXT NOT NULL DEFAULT 'High',
                confidence_reason TEXT NOT NULL DEFAULT '',
                proposed_action TEXT NOT NULL,
                impact_paise INTEGER,
                impact_type TEXT NOT NULL DEFAULT 'unknown',
                impact_assumptions TEXT NOT NULL DEFAULT '',
                ranking_reason TEXT NOT NULL DEFAULT '',
                owner TEXT DEFAULT 'Unassigned',
                review_date TEXT,
                snooze_until TEXT,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                UNIQUE(rule_code, entity_key, status)
            )
            """,
            """
            CREATE INDEX IF NOT EXISTS idx_decisions_status_priority
            ON decisions(status, priority, updated_at)
            """,
            """
            CREATE TABLE IF NOT EXISTS decision_audit (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                decision_id TEXT NOT NULL,
                actor TEXT NOT NULL,
                actor_role TEXT NOT NULL,
                action TEXT NOT NULL,
                reason TEXT DEFAULT '',
                before_json TEXT DEFAULT '{}',
                after_json TEXT DEFAULT '{}',
                created_at TEXT NOT NULL
            )
            """,
            """
            CREATE TABLE IF NOT EXISTS decision_tasks (
                task_id TEXT PRIMARY KEY,
                decision_id TEXT NOT NULL,
                decision_version INTEGER NOT NULL,
                owner TEXT NOT NULL DEFAULT 'Unassigned',
                status TEXT NOT NULL DEFAULT 'open',
                notes TEXT DEFAULT '',
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                UNIQUE(decision_id, decision_version)
            )
            """,
            """
            CREATE TABLE IF NOT EXISTS decision_rules_config (
                rule_code TEXT PRIMARY KEY,
                config_json TEXT NOT NULL,
                updated_by TEXT NOT NULL DEFAULT 'system',
                updated_at TEXT NOT NULL
            )
            """,
        ],
    ),
    (
        2,
        "feeds_imports_and_analytics_tables",
        [
            """
            CREATE TABLE IF NOT EXISTS inventory_batches (
                batch_id TEXT PRIMARY KEY,
                sku TEXT NOT NULL,
                warehouse TEXT NOT NULL DEFAULT 'MAIN',
                total_units INTEGER NOT NULL DEFAULT 0,
                reserved_units INTEGER NOT NULL DEFAULT 0,
                blocked_units INTEGER NOT NULL DEFAULT 0,
                expiry_date TEXT,
                lead_time_days INTEGER NOT NULL DEFAULT 7,
                safety_days INTEGER NOT NULL DEFAULT 3,
                inbound_units INTEGER NOT NULL DEFAULT 0,
                inbound_eta TEXT,
                updated_at TEXT NOT NULL
            )
            """,
            """
            CREATE TABLE IF NOT EXISTS competitor_observations (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                sku TEXT NOT NULL,
                competitor_name TEXT NOT NULL,
                platform TEXT NOT NULL,
                pin_code TEXT NOT NULL DEFAULT '000000',
                pack_qty INTEGER NOT NULL DEFAULT 1,
                net_qty_base REAL NOT NULL DEFAULT 0,
                base_unit TEXT NOT NULL DEFAULT 'g',
                price_paise INTEGER,
                in_stock INTEGER NOT NULL DEFAULT 1,
                scan_status TEXT NOT NULL DEFAULT 'VALID',
                observed_at TEXT NOT NULL
            )
            """,
            """
            CREATE INDEX IF NOT EXISTS idx_comp_obs_lookup
            ON competitor_observations(sku, competitor_name, platform, pin_code, observed_at)
            """,
            """
            CREATE TABLE IF NOT EXISTS ad_campaigns (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                campaign_id TEXT NOT NULL,
                platform TEXT NOT NULL,
                sku TEXT DEFAULT '',
                date_ist TEXT NOT NULL,
                spend_paise INTEGER NOT NULL DEFAULT 0,
                attributed_revenue_paise INTEGER NOT NULL DEFAULT 0,
                conversions INTEGER NOT NULL DEFAULT 0,
                is_mature INTEGER NOT NULL DEFAULT 1,
                updated_at TEXT NOT NULL,
                UNIQUE(campaign_id, platform, date_ist)
            )
            """,
            """
            CREATE TABLE IF NOT EXISTS order_geography (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                order_ref TEXT NOT NULL,
                platform TEXT NOT NULL,
                sku TEXT NOT NULL,
                date_ist TEXT NOT NULL,
                pin_code TEXT NOT NULL DEFAULT '',
                city TEXT NOT NULL DEFAULT 'Unknown',
                state TEXT NOT NULL DEFAULT 'Unknown',
                units INTEGER NOT NULL DEFAULT 1,
                revenue_paise INTEGER NOT NULL DEFAULT 0,
                UNIQUE(order_ref, platform, sku)
            )
            """,
            """
            CREATE TABLE IF NOT EXISTS return_events (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                platform TEXT NOT NULL,
                sku TEXT NOT NULL,
                order_ref TEXT NOT NULL,
                date_ist TEXT NOT NULL,
                return_reason TEXT NOT NULL DEFAULT '',
                refund_paise INTEGER NOT NULL DEFAULT 0,
                expected_refund_paise INTEGER NOT NULL DEFAULT 0,
                review_status TEXT NOT NULL DEFAULT 'open',
                review_note TEXT DEFAULT '',
                UNIQUE(platform, order_ref, sku)
            )
            """,
            """
            CREATE TABLE IF NOT EXISTS import_runs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                source_type TEXT NOT NULL,
                filename TEXT NOT NULL,
                row_count INTEGER NOT NULL DEFAULT 0,
                error_count INTEGER NOT NULL DEFAULT 0,
                status TEXT NOT NULL,
                errors_json TEXT DEFAULT '[]',
                imported_by TEXT NOT NULL DEFAULT 'system',
                created_at TEXT NOT NULL
            )
            """,
            """
            CREATE TABLE IF NOT EXISTS collector_runs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                source_name TEXT NOT NULL,
                status TEXT NOT NULL,
                row_count INTEGER NOT NULL DEFAULT 0,
                rejected_count INTEGER NOT NULL DEFAULT 0,
                reason TEXT DEFAULT '',
                started_at TEXT NOT NULL,
                finished_at TEXT NOT NULL
            )
            """,
            """
            CREATE TABLE IF NOT EXISTS report_deliveries (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                report_type TEXT NOT NULL,
                business_date TEXT NOT NULL,
                recipient TEXT NOT NULL,
                channel TEXT NOT NULL,
                status TEXT NOT NULL,
                dry_run INTEGER NOT NULL DEFAULT 1,
                payload_summary TEXT DEFAULT '',
                created_at TEXT NOT NULL,
                UNIQUE(report_type, business_date, recipient, channel)
            )
            """,
            """
            CREATE TABLE IF NOT EXISTS festival_calendar (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT NOT NULL UNIQUE,
                start_date TEXT NOT NULL,
                end_date TEXT NOT NULL,
                expected_uplift_pct REAL NOT NULL DEFAULT 20.0,
                is_manual INTEGER NOT NULL DEFAULT 1
            )
            """,
            """
            CREATE TABLE IF NOT EXISTS health_score_weights (
                component TEXT PRIMARY KEY,
                weight REAL NOT NULL,
                updated_by TEXT NOT NULL DEFAULT 'system',
                updated_at TEXT NOT NULL
            )
            """,
            """
            CREATE TABLE IF NOT EXISTS decision_simulations (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                decision_id TEXT DEFAULT '',
                sku TEXT DEFAULT '',
                inputs_json TEXT NOT NULL,
                outputs_json TEXT NOT NULL,
                created_by TEXT NOT NULL DEFAULT 'system',
                created_at TEXT NOT NULL
            )
            """,
        ],
    ),
]


DEFAULT_RULE_CONFIGS: Dict[str, Dict[str, Any]] = {
    "D1": {"min_loss_paise": 100, "window_days": 30},
    "D2": {"planning_horizon_days": 30, "min_history_days": 3},
    "D3": {"drop_threshold_pct": 15.0, "max_staleness_hours": 48},
    "D4": {"target_roas": 3.0, "min_spend_paise": 100000},
    "D5": {"consecutive_oos_required": 2, "min_own_stock": 10, "max_staleness_hours": 48},
    "D6": {"growth_threshold_pct": 35.0, "min_base_units": 10, "window_days": 7},
}

DEFAULT_HEALTH_WEIGHTS: Dict[str, float] = {
    "margin": 0.30,
    "availability": 0.25,
    "listing_consistency": 0.15,
    "returns": 0.15,
    "fulfillment": 0.15,
}

DEFAULT_FESTIVALS: List[Tuple[str, str, str, float]] = [
    ("Holi", "2026-03-01", "2026-03-06", 25.0),
    ("Raksha Bandhan", "2026-08-24", "2026-08-30", 20.0),
    ("Navratri", "2026-10-10", "2026-10-20", 30.0),
    ("Diwali", "2026-11-01", "2026-11-12", 45.0),
]


def run_migrations(db_path: Optional[str] = None) -> List[int]:
    """Apply all pending additive migrations and seed default rule configs (idempotent)."""
    applied_now: List[int] = []
    now = utc_now_iso()
    with get_db_connection(db_path) as conn:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS schema_migrations (
                version INTEGER PRIMARY KEY,
                name TEXT NOT NULL,
                applied_at TEXT NOT NULL
            )
            """
        )
        done = {
            r["version"]
            for r in conn.execute("SELECT version FROM schema_migrations").fetchall()
        }
        for ver, name, stmts in MIGRATIONS:
            if ver in done:
                continue
            for sql in stmts:
                conn.execute(sql)
            conn.execute(
                "INSERT INTO schema_migrations (version, name, applied_at) VALUES (?, ?, ?)",
                (ver, name, now),
            )
            applied_now.append(ver)

        for rule_code, cfg in DEFAULT_RULE_CONFIGS.items():
            conn.execute(
                """
                INSERT OR IGNORE INTO decision_rules_config (rule_code, config_json, updated_by, updated_at)
                VALUES (?, ?, 'system', ?)
                """,
                (rule_code, json.dumps(cfg), now),
            )
        for comp, w in DEFAULT_HEALTH_WEIGHTS.items():
            conn.execute(
                """
                INSERT OR IGNORE INTO health_score_weights (component, weight, updated_by, updated_at)
                VALUES (?, ?, 'system', ?)
                """,
                (comp, w, now),
            )
        for name, start_d, end_d, uplift in DEFAULT_FESTIVALS:
            conn.execute(
                """
                INSERT OR IGNORE INTO festival_calendar (name, start_date, end_date, expected_uplift_pct, is_manual)
                VALUES (?, ?, ?, ?, 1)
                """,
                (name, start_d, end_d, uplift),
            )
        conn.commit()
    return applied_now

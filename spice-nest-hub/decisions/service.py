"""Decision Engine orchestration, idempotent persistence, review workflow & data health."""

from __future__ import annotations

import datetime as _dt
import hashlib
import json
import sqlite3
import uuid
from typing import Any, Dict, List, Optional

from db_migrations import get_db_connection, ist_today_str, run_migrations, utc_now_iso
from decisions.rules import (
    evaluate_d1_loss_making_skus,
    evaluate_d2_stock_risk,
    evaluate_d3_competitor_price_drop,
    evaluate_d4_underperforming_ads,
    evaluate_d5_competitor_oos,
    evaluate_d6_demand_growth,
)

PRIORITY_ORDER = {"Critical": 0, "High": 1, "Opportunity": 2}


def _stable_decision_id(rule_code: str, entity_key: str) -> str:
    digest = hashlib.sha256(f"{rule_code}:{entity_key}".encode("utf-8")).hexdigest()[:12]
    return f"DEC-{rule_code}-{digest.upper()}"


def _upsert_decision(conn: sqlite3.Connection, item: Dict[str, Any], actor: str) -> str:
    """Consolidate repeated observations into one open decision per (rule_code, entity_key)."""
    now = utc_now_iso()
    rule_code = item["rule_code"]
    entity_key = item["entity_key"]
    calc_str = json.dumps(item.get("calculation") or {}, sort_keys=True)
    refs_str = json.dumps(item.get("source_refs") or [])

    existing = conn.execute(
        """
        SELECT decision_id, version, calculation_json, status
        FROM decisions
        WHERE rule_code = ? AND entity_key = ? AND status IN ('pending', 'snoozed')
        ORDER BY updated_at DESC LIMIT 1
        """,
        (rule_code, entity_key),
    ).fetchone()

    if existing:
        dec_id = existing["decision_id"]
        changed = existing["calculation_json"] != calc_str
        new_version = int(existing["version"]) + (1 if changed else 0)
        conn.execute(
            """
            UPDATE decisions SET
                window_start=?, window_end=?, priority=?, version=?,
                title=?, reason=?, calculation_json=?, source_refs_json=?,
                freshness_ts=?, confidence=?, confidence_reason=?,
                proposed_action=?, impact_paise=?, impact_type=?,
                impact_assumptions=?, ranking_reason=?, updated_at=?
            WHERE decision_id=?
            """,
            (
                item["window_start"],
                item["window_end"],
                item["priority"],
                new_version,
                item["title"],
                item["reason"],
                calc_str,
                refs_str,
                item["freshness_ts"],
                item.get("confidence", "High"),
                item.get("confidence_reason", ""),
                item["proposed_action"],
                item.get("impact_paise"),
                item.get("impact_type", "unknown"),
                item.get("impact_assumptions", ""),
                item.get("ranking_reason", ""),
                now,
                dec_id,
            ),
        )
        return dec_id

    dec_id = _stable_decision_id(rule_code, entity_key)
    # If a previous decision with same ID was completed/rejected/expired, append suffix for recurrence
    conflict = conn.execute("SELECT 1 FROM decisions WHERE decision_id = ?", (dec_id,)).fetchone()
    if conflict:
        dec_id = f"{dec_id}-{uuid.uuid4().hex[:4].upper()}"

    conn.execute(
        """
        INSERT INTO decisions (
            decision_id, rule_code, rule_version, entity_key, sku, platform, location, campaign_id,
            window_start, window_end, priority, status, version, title, reason,
            calculation_json, source_refs_json, freshness_ts, confidence, confidence_reason,
            proposed_action, impact_paise, impact_type, impact_assumptions, ranking_reason,
            owner, created_at, updated_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'pending', 1, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'Unassigned', ?, ?)
        """,
        (
            dec_id,
            rule_code,
            item.get("rule_version", "1.0"),
            entity_key,
            item.get("sku", ""),
            item.get("platform", ""),
            item.get("location", ""),
            item.get("campaign_id", ""),
            item["window_start"],
            item["window_end"],
            item["priority"],
            item["title"],
            item["reason"],
            calc_str,
            refs_str,
            item["freshness_ts"],
            item.get("confidence", "High"),
            item.get("confidence_reason", ""),
            item["proposed_action"],
            item.get("impact_paise"),
            item.get("impact_type", "unknown"),
            item.get("impact_assumptions", ""),
            item.get("ranking_reason", ""),
            now,
            now,
        ),
    )
    conn.execute(
        """
        INSERT INTO decision_audit (decision_id, actor, actor_role, action, reason, after_json, created_at)
        VALUES (?, ?, 'system', 'created', 'Rule evaluation', ?, ?)
        """,
        (dec_id, actor, json.dumps({"status": "pending", "version": 1}), now),
    )
    return dec_id


def run_decision_analysis(
    db_path: Optional[str] = None,
    as_of_date: Optional[str] = None,
    window_days: int = 30,
    actor: str = "system",
    rules_to_run: Optional[List[str]] = None,
) -> Dict[str, Any]:
    """Run deterministic rules D1-D6, consolidate open decisions, expire restocked D5."""
    run_migrations(db_path)
    end_date = as_of_date or ist_today_str()
    start_date = (_dt.date.fromisoformat(end_date) - _dt.timedelta(days=window_days)).isoformat()
    active_rules = set(rules_to_run or ["D1", "D2", "D3", "D4", "D5", "D6"])

    generated: List[Dict[str, Any]] = []
    expire_keys: List[str] = []

    with get_db_connection(db_path) as conn:
        if "D1" in active_rules:
            generated.extend(evaluate_d1_loss_making_skus(conn, start_date, end_date))
        if "D2" in active_rules:
            generated.extend(evaluate_d2_stock_risk(conn, end_date))
        if "D3" in active_rules:
            generated.extend(evaluate_d3_competitor_price_drop(conn))
        if "D4" in active_rules:
            generated.extend(evaluate_d4_underperforming_ads(conn, start_date, end_date))
        if "D5" in active_rules:
            d5_out = evaluate_d5_competitor_oos(conn)
            generated.extend(d5_out["decisions"])
            expire_keys.extend(d5_out["expire_entity_keys"])
        if "D6" in active_rules:
            generated.extend(evaluate_d6_demand_growth(conn, end_date))

        decision_ids = [_upsert_decision(conn, item, actor) for item in generated]

        # Expire D5 opportunities when competitor restocks
        expired_count = 0
        now = utc_now_iso()
        for ek in expire_keys:
            cur = conn.execute(
                """
                UPDATE decisions SET status = 'expired', updated_at = ?
                WHERE rule_code = 'D5' AND entity_key = ? AND status = 'pending'
                """,
                (now, ek),
            )
            expired_count += cur.rowcount

        conn.commit()

    return {
        "as_of_date": end_date,
        "window_start": start_date,
        "evaluated_count": len(generated),
        "decision_ids": decision_ids,
        "expired_count": expired_count,
        "refreshed_at": utc_now_iso(),
    }


def list_decisions(
    db_path: Optional[str] = None,
    status: Optional[str] = None,
    priority: Optional[str] = None,
    platform: Optional[str] = None,
    sku: Optional[str] = None,
    search: Optional[str] = None,
    limit: int = 100,
    offset: int = 0,
) -> Dict[str, Any]:
    run_migrations(db_path)
    clauses = ["1=1"]
    params: List[Any] = []
    if status and status != "all":
        clauses.append("status = ?")
        params.append(status)
    if priority and priority != "all":
        clauses.append("priority = ?")
        params.append(priority)
    if platform and platform != "all":
        clauses.append("platform = ?")
        params.append(platform)
    if sku:
        clauses.append("sku LIKE ?")
        params.append(f"%{sku}%")
    if search:
        clauses.append("(title LIKE ? OR reason LIKE ? OR sku LIKE ? OR decision_id LIKE ?)")
        s = f"%{search}%"
        params.extend([s, s, s, s])

    where_sql = " AND ".join(clauses)
    with get_db_connection(db_path) as conn:
        total = conn.execute(f"SELECT COUNT(*) FROM decisions WHERE {where_sql}", params).fetchone()[0]
        rows = conn.execute(
            f"""
            SELECT * FROM decisions
            WHERE {where_sql}
            ORDER BY
                CASE priority WHEN 'Critical' THEN 0 WHEN 'High' THEN 1 ELSE 2 END ASC,
                updated_at DESC
            LIMIT ? OFFSET ?
            """,
            params + [limit, offset],
        ).fetchall()

    items = []
    for r in rows:
        d = dict(r)
        d["calculation"] = json.loads(d.pop("calculation_json", "{}") or "{}")
        d["source_refs"] = json.loads(d.pop("source_refs_json", "[]") or "[]")
        items.append(d)

    # Deduplicated summary totals (never double-count overlapping impact)
    actual_loss_paise = sum(
        int(i["impact_paise"] or 0)
        for i in items
        if i["status"] == "pending" and i["impact_type"] == "actual_loss"
    )
    return {
        "total": total,
        "items": items,
        "summary": {
            "critical": sum(1 for i in items if i["priority"] == "Critical" and i["status"] == "pending"),
            "high": sum(1 for i in items if i["priority"] == "High" and i["status"] == "pending"),
            "opportunity": sum(1 for i in items if i["priority"] == "Opportunity" and i["status"] == "pending"),
            "pending_total": sum(1 for i in items if i["status"] == "pending"),
            "actual_loss_inr": round(actual_loss_paise / 100.0, 2),
        },
    }


def review_decision(
    decision_id: str,
    action: str,
    actor: str,
    actor_role: str,
    expected_version: Optional[int] = None,
    reason: str = "",
    owner: Optional[str] = None,
    snooze_until: Optional[str] = None,
    db_path: Optional[str] = None,
) -> Dict[str, Any]:
    """Review a decision with optimistic version locking and idempotent task creation."""
    run_migrations(db_path)
    action = (action or "").strip().lower()
    valid_actions = ("approve", "reject", "snooze", "assign", "complete")
    if action not in valid_actions:
        raise ValueError(f"Invalid action: {action}")
    if action == "reject" and not (reason or "").strip():
        raise ValueError("Rejection requires a reason")

    now = utc_now_iso()
    with get_db_connection(db_path) as conn:
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute("SELECT * FROM decisions WHERE decision_id = ?", (decision_id,)).fetchone()
        if not row:
            conn.rollback()
            raise LookupError("Decision not found")

        curr_ver = int(row["version"])
        if expected_version is not None and int(expected_version) != curr_ver:
            conn.rollback()
            raise ValueError(f"Version conflict: expected {expected_version}, current is {curr_ver}. Refresh evidence first.")

        before = {"status": row["status"], "owner": row["owner"], "version": curr_ver}
        new_status = row["status"]
        new_owner = owner if owner else row["owner"]
        new_snooze = snooze_until if snooze_until else row["snooze_until"]
        task_id = None

        if action == "approve":
            if row["status"] == "approved":
                # Idempotent: return existing task without duplicating
                existing_task = conn.execute(
                    "SELECT task_id FROM decision_tasks WHERE decision_id = ? AND decision_version = ?",
                    (decision_id, curr_ver),
                ).fetchone()
                conn.commit()
                return {
                    "decision_id": decision_id,
                    "status": "approved",
                    "version": curr_ver,
                    "task_id": existing_task["task_id"] if existing_task else None,
                    "idempotent": True,
                }
            new_status = "approved"
            task_id = f"TASK-{uuid.uuid4().hex[:8].upper()}"
            conn.execute(
                """
                INSERT OR IGNORE INTO decision_tasks
                (task_id, decision_id, decision_version, owner, status, notes, created_at, updated_at)
                VALUES (?, ?, ?, ?, 'open', ?, ?, ?)
                """,
                (task_id, decision_id, curr_ver, new_owner or "Unassigned", reason, now, now),
            )
            t_row = conn.execute(
                "SELECT task_id FROM decision_tasks WHERE decision_id = ? AND decision_version = ?",
                (decision_id, curr_ver),
            ).fetchone()
            task_id = t_row["task_id"] if t_row else task_id
        elif action == "reject":
            new_status = "rejected"
        elif action == "snooze":
            new_status = "snoozed"
        elif action == "complete":
            new_status = "completed"
        elif action == "assign":
            if not owner:
                conn.rollback()
                raise ValueError("Owner is required for assign")

        conn.execute(
            """
            UPDATE decisions
            SET status = ?, owner = ?, snooze_until = ?, review_date = ?, updated_at = ?
            WHERE decision_id = ?
            """,
            (new_status, new_owner, new_snooze, now[:10], now, decision_id),
        )
        after = {"status": new_status, "owner": new_owner, "version": curr_ver, "task_id": task_id}
        conn.execute(
            """
            INSERT INTO decision_audit (decision_id, actor, actor_role, action, reason, before_json, after_json, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (decision_id, actor, actor_role, action, reason, json.dumps(before), json.dumps(after), now),
        )
        conn.commit()

    return {
        "decision_id": decision_id,
        "status": new_status,
        "owner": new_owner,
        "version": curr_ver,
        "task_id": task_id,
        "idempotent": False,
    }


def get_data_health(db_path: Optional[str] = None) -> Dict[str, Any]:
    """Return real source coverage, row counts, freshness and actionable missing-data reasons."""
    run_migrations(db_path)
    sources = [
        ("flipkart_orders", "last_synced_at", "Upload Flipkart Orders CSV/Excel"),
        ("sku_costs", None, "Add COGS & packaging cost for all active SKUs"),
        ("flipkart_seller_listings", "updated_at", "Upload Flipkart Seller Excel"),
        ("meesho_public_catalog", "updated_at", "Upload Meesho Console JSON"),
        ("inventory_batches", "updated_at", "Import Inventory Batches CSV (/api/imports/template/inventory)"),
        ("competitor_observations", "observed_at", "Import Competitor Observations CSV"),
        ("ad_campaigns", "updated_at", "Import Ad Campaigns CSV (/api/imports/template/ads)"),
        ("order_geography", None, "Import Order Geography CSV (/api/imports/template/geography)"),
        ("transactions", None, "Import Customer Transactions CSV for CLV & Churn"),
    ]
    report = []
    with get_db_connection(db_path) as conn:
        for tbl, ts_col, next_step in sources:
            try:
                cnt = conn.execute(f"SELECT COUNT(*) FROM {tbl}").fetchone()[0]
                fresh = conn.execute(f"SELECT MAX({ts_col}) FROM {tbl}").fetchone()[0] if (ts_col and cnt > 0) else None
                status = "OK" if cnt > 0 else "MISSING"
            except sqlite3.OperationalError:
                cnt, fresh, status = 0, None, "MISSING"
            report.append(
                {
                    "source": tbl,
                    "status": status,
                    "rows": cnt,
                    "freshness_ts": fresh,
                    "next_step": "" if status == "OK" else next_step,
                }
            )
    return {"checked_at": utc_now_iso(), "sources": report}

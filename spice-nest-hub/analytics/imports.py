"""CSV Templates & Idempotent Validated Imports for missing Spice Nest feeds."""

from __future__ import annotations

import csv
import io
import json
from typing import Any, Dict, List, Optional, Tuple

from db_migrations import get_db_connection, normalize_quantity, run_migrations, utc_now_iso

TEMPLATES: Dict[str, List[str]] = {
    "inventory": [
        "batch_id", "sku", "warehouse", "total_units", "reserved_units",
        "blocked_units", "expiry_date", "lead_time_days", "safety_days",
        "inbound_units", "inbound_eta",
    ],
    "ads": [
        "campaign_id", "platform", "sku", "date_ist",
        "spend_inr", "attributed_revenue_inr", "conversions", "is_mature",
    ],
    "competitors": [
        "sku", "competitor_name", "platform", "pin_code",
        "pack_qty", "net_qty", "unit", "price_inr", "in_stock",
        "scan_status", "observed_at",
    ],
    "geography": [
        "order_ref", "platform", "sku", "date_ist",
        "pin_code", "city", "state", "units", "revenue_inr",
    ],
    "returns": [
        "platform", "sku", "order_ref", "date_ist",
        "return_reason", "refund_inr", "expected_refund_inr",
    ],
}


def generate_csv_template(source_type: str) -> str:
    cols = TEMPLATES.get(source_type)
    if not cols:
        raise ValueError(f"Unknown template source: {source_type}")
    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow(cols)
    return buf.getvalue()


def import_csv_feed(
    source_type: str,
    csv_text: str,
    filename: str = "upload.csv",
    imported_by: str = "system",
    dry_run: bool = False,
    db_path: Optional[str] = None,
) -> Dict[str, Any]:
    """Validate and idempotently import a CSV feed into SQLite."""
    if source_type not in TEMPLATES:
        raise ValueError(f"Unsupported source_type: {source_type}")
    run_migrations(db_path)

    reader = csv.DictReader(io.StringIO(csv_text))
    headers = set(reader.fieldnames or [])
    required = set(TEMPLATES[source_type][:4])
    missing = sorted(required - headers)
    if missing:
        raise ValueError(f"Missing required columns: {', '.join(missing)}")

    rows = list(reader)
    errors: List[Dict[str, Any]] = []
    valid_count = 0
    now = utc_now_iso()

    with get_db_connection(db_path) as conn:
        for idx, r in enumerate(rows, start=2):
            try:
                if source_type == "inventory":
                    bid = (r.get("batch_id") or "").strip()
                    sku = (r.get("sku") or "").strip()
                    if not bid or not sku:
                        raise ValueError("batch_id and sku required")
                    if not dry_run:
                        conn.execute(
                            """
                            INSERT INTO inventory_batches
                            (batch_id, sku, warehouse, total_units, reserved_units, blocked_units,
                             expiry_date, lead_time_days, safety_days, inbound_units, inbound_eta, updated_at)
                            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                            ON CONFLICT(batch_id) DO UPDATE SET
                                total_units=excluded.total_units,
                                reserved_units=excluded.reserved_units,
                                blocked_units=excluded.blocked_units,
                                expiry_date=excluded.expiry_date,
                                lead_time_days=excluded.lead_time_days,
                                safety_days=excluded.safety_days,
                                inbound_units=excluded.inbound_units,
                                inbound_eta=excluded.inbound_eta,
                                updated_at=excluded.updated_at
                            """,
                            (
                                bid,
                                sku,
                                (r.get("warehouse") or "MAIN").strip(),
                                int(float(r.get("total_units") or 0)),
                                int(float(r.get("reserved_units") or 0)),
                                int(float(r.get("blocked_units") or 0)),
                                (r.get("expiry_date") or "").strip() or None,
                                int(float(r.get("lead_time_days") or 7)),
                                int(float(r.get("safety_days") or 3)),
                                int(float(r.get("inbound_units") or 0)),
                                (r.get("inbound_eta") or "").strip() or None,
                                now,
                            ),
                        )
                elif source_type == "ads":
                    cid = (r.get("campaign_id") or "").strip()
                    plat = (r.get("platform") or "").strip()
                    dt = (r.get("date_ist") or "").strip()
                    if not cid or not plat or not dt:
                        raise ValueError("campaign_id, platform, date_ist required")
                    if not dry_run:
                        conn.execute(
                            """
                            INSERT INTO ad_campaigns
                            (campaign_id, platform, sku, date_ist, spend_paise, attributed_revenue_paise, conversions, is_mature, updated_at)
                            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                            ON CONFLICT(campaign_id, platform, date_ist) DO UPDATE SET
                                sku=excluded.sku,
                                spend_paise=excluded.spend_paise,
                                attributed_revenue_paise=excluded.attributed_revenue_paise,
                                conversions=excluded.conversions,
                                is_mature=excluded.is_mature,
                                updated_at=excluded.updated_at
                            """,
                            (
                                cid,
                                plat,
                                (r.get("sku") or "").strip(),
                                dt,
                                int(round(float(r.get("spend_inr") or 0) * 100)),
                                int(round(float(r.get("attributed_revenue_inr") or 0) * 100)),
                                int(float(r.get("conversions") or 0)),
                                int(float(r.get("is_mature") or 1)),
                                now,
                            ),
                        )
                elif source_type == "competitors":
                    sku = (r.get("sku") or "").strip()
                    comp = (r.get("competitor_name") or "").strip()
                    plat = (r.get("platform") or "").strip()
                    if not sku or not comp or not plat:
                        raise ValueError("sku, competitor_name, platform required")
                    base_qty, base_unit = normalize_quantity(float(r.get("net_qty") or 0), r.get("unit") or "g")
                    if not dry_run:
                        conn.execute(
                            """
                            INSERT INTO competitor_observations
                            (sku, competitor_name, platform, pin_code, pack_qty, net_qty_base, base_unit, price_paise, in_stock, scan_status, observed_at)
                            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                            """,
                            (
                                sku,
                                comp,
                                plat,
                                (r.get("pin_code") or "000000").strip(),
                                int(float(r.get("pack_qty") or 1)),
                                base_qty,
                                base_unit,
                                int(round(float(r.get("price_inr") or 0) * 100)),
                                int(float(r.get("in_stock") or 1)),
                                (r.get("scan_status") or "VALID").strip().upper(),
                                (r.get("observed_at") or now).strip(),
                            ),
                        )
                elif source_type == "geography":
                    oref = (r.get("order_ref") or "").strip()
                    plat = (r.get("platform") or "").strip()
                    sku = (r.get("sku") or "").strip()
                    if not oref or not plat or not sku:
                        raise ValueError("order_ref, platform, sku required")
                    if not dry_run:
                        conn.execute(
                            """
                            INSERT INTO order_geography
                            (order_ref, platform, sku, date_ist, pin_code, city, state, units, revenue_paise)
                            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                            ON CONFLICT(order_ref, platform, sku) DO UPDATE SET
                                units=excluded.units, revenue_paise=excluded.revenue_paise
                            """,
                            (
                                oref,
                                plat,
                                sku,
                                (r.get("date_ist") or now[:10]).strip(),
                                (r.get("pin_code") or "").strip(),
                                (r.get("city") or "Unknown").strip(),
                                (r.get("state") or "Unknown").strip(),
                                int(float(r.get("units") or 1)),
                                int(round(float(r.get("revenue_inr") or 0) * 100)),
                            ),
                        )
                elif source_type == "returns":
                    plat = (r.get("platform") or "").strip()
                    sku = (r.get("sku") or "").strip()
                    oref = (r.get("order_ref") or "").strip()
                    if not plat or not sku or not oref:
                        raise ValueError("platform, sku, order_ref required")
                    if not dry_run:
                        conn.execute(
                            """
                            INSERT INTO return_events
                            (platform, sku, order_ref, date_ist, return_reason, refund_paise, expected_refund_paise)
                            VALUES (?, ?, ?, ?, ?, ?, ?)
                            ON CONFLICT(platform, order_ref, sku) DO UPDATE SET
                                return_reason=excluded.return_reason,
                                refund_paise=excluded.refund_paise,
                                expected_refund_paise=excluded.expected_refund_paise
                            """,
                            (
                                plat,
                                sku,
                                oref,
                                (r.get("date_ist") or now[:10]).strip(),
                                (r.get("return_reason") or "").strip(),
                                int(round(float(r.get("refund_inr") or 0) * 100)),
                                int(round(float(r.get("expected_refund_inr") or 0) * 100)),
                            ),
                        )
                valid_count += 1
            except Exception as exc:
                errors.append({"row": idx, "error": str(exc)})

        if not dry_run:
            conn.execute(
                """
                INSERT INTO import_runs (source_type, filename, row_count, error_count, status, errors_json, imported_by, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    source_type,
                    filename,
                    valid_count,
                    len(errors),
                    "SUCCESS" if not errors else "PARTIAL",
                    json.dumps(errors[:50]),
                    imported_by,
                    now,
                ),
            )
            conn.commit()

    return {
        "source_type": source_type,
        "dry_run": dry_run,
        "valid_rows": valid_count,
        "error_count": len(errors),
        "errors": errors[:20],
        "imported_at": now,
    }

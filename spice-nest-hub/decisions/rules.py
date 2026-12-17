"""Deterministic Decision Engine Rules D1-D6 for Spice Nest Hub 2.0.

All monetary calculations are performed in integer paise (1 INR = 100 paise) or
exact floats converted cleanly to paise. No LLM calls are used for math or eligibility.
"""

from __future__ import annotations

import datetime as _dt
import json
import math
import sqlite3
from typing import Any, Dict, List, Optional

from db_migrations import IST, utc_now_iso


def _load_rule_config(conn: sqlite3.Connection, rule_code: str, defaults: Dict[str, Any]) -> Dict[str, Any]:
    row = conn.execute(
        "SELECT config_json FROM decision_rules_config WHERE rule_code = ?", (rule_code,)
    ).fetchone()
    if not row:
        return dict(defaults)
    try:
        merged = dict(defaults)
        merged.update(json.loads(row["config_json"]))
        return merged
    except Exception:
        return dict(defaults)


def _parse_iso_utc(ts: str) -> Optional[_dt.datetime]:
    if not ts:
        return None
    try:
        s = ts.strip().replace("Z", "+00:00")
        dt = _dt.datetime.fromisoformat(s)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=_dt.timezone.utc)
        return dt.astimezone(_dt.timezone.utc)
    except Exception:
        return None


# ---------------------------------------------------------------------------
# D1: Loss-Making SKUs
# ---------------------------------------------------------------------------
def evaluate_d1_loss_making_skus(
    conn: sqlite3.Connection,
    window_start: str,
    window_end: str,
) -> List[Dict[str, Any]]:
    """Calculate SKU contribution from validated order rows (Flipkart orders + sku_costs)."""
    cfg = _load_rule_config(conn, "D1", {"min_loss_paise": 100, "window_days": 30})
    min_loss_paise = int(cfg.get("min_loss_paise", 100))

    # Load cost lookup from sku_costs (existing table) + sku_cost_history
    cost_map: Dict[str, Dict[str, int]] = {}
    try:
        for r in conn.execute("SELECT sku, unit_cost, packaging_cost FROM verified_sku_costs").fetchall():
            sku_k = (r["sku"] or "").strip()
            if sku_k:
                cost_map[sku_k] = {
                    "unit_cost_paise": int(round(float(r["unit_cost"] or 0) * 100)),
                    "packaging_cost_paise": int(round(float(r["packaging_cost"] or 0) * 100)),
                }
    except sqlite3.OperationalError:
        pass

    try:
        for r in conn.execute(
            """
            SELECT sku, unit_cost_paise, packaging_cost_paise
            FROM sku_cost_history
            WHERE effective_from <= ? AND (effective_to IS NULL OR effective_to >= ?)
            ORDER BY effective_from DESC
            """,
            (window_end, window_start),
        ).fetchall():
            sku_k = (r["sku"] or "").strip()
            if sku_k and sku_k not in cost_map:
                cost_map[sku_k] = {
                    "unit_cost_paise": int(r["unit_cost_paise"] or 0),
                    "packaging_cost_paise": int(r["packaging_cost_paise"] or 0),
                }
    except sqlite3.OperationalError:
        pass

    # Query flipkart_orders in window
    try:
        orders = conn.execute(
            """
            SELECT order_item_id, order_date, sku, title, quantity, selling_price,
                   total_revenue, item_unit_cost, total_cogs, marketplace_fee,
                   shipping_penalty, net_pnl, shipment_status, return_type, last_synced_at
            FROM verified_flipkart_orders
            WHERE SUBSTR(order_date, 1, 10) >= ? AND SUBSTR(order_date, 1, 10) <= ?
            """,
            (window_start, window_end),
        ).fetchall()
    except sqlite3.OperationalError:
        return []

    grouped: Dict[str, Dict[str, Any]] = {}
    for o in orders:
        sku = (o["sku"] or "").strip() or "UNKNOWN"
        status = (o["shipment_status"] or "").upper()
        if status == "CANCELLED":
            continue
        qty = max(1, int(o["quantity"] or 1))
        rev_paise = int(round(float(o["total_revenue"] or 0) * 100))
        fee_paise = int(round(float(o["marketplace_fee"] or 0) * 100))
        ship_pen_paise = int(round(float(o["shipping_penalty"] or 0) * 100))
        existing_net_pnl_paise = int(round(float(o["net_pnl"] or 0) * 100))

        # Determine COGS + packaging without double counting
        order_cogs_paise = int(round(float(o["total_cogs"] or 0) * 100))
        cost_incomplete = False
        if order_cogs_paise > 0:
            cogs_paise = order_cogs_paise
            pkg_paise = 0
        elif sku in cost_map:
            cogs_paise = cost_map[sku]["unit_cost_paise"] * qty
            pkg_paise = cost_map[sku]["packaging_cost_paise"] * qty
        else:
            cogs_paise = 0
            pkg_paise = 0
            cost_incomplete = True

        total_var_cost_paise = cogs_paise + pkg_paise + fee_paise + ship_pen_paise

        g = grouped.setdefault(
            sku,
            {
                "sku": sku,
                "title": o["title"] or sku,
                "platform": "Flipkart",
                "units": 0,
                "revenue_paise": 0,
                "cogs_paise": 0,
                "packaging_paise": 0,
                "fees_paise": 0,
                "shipping_penalty_paise": 0,
                "total_var_cost_paise": 0,
                "existing_net_pnl_paise": 0,
                "incomplete_cost": False,
                "order_refs": [],
                "freshness_ts": o["last_synced_at"] or utc_now_iso(),
            },
        )
        g["units"] += qty
        g["revenue_paise"] += rev_paise
        g["cogs_paise"] += cogs_paise
        g["packaging_paise"] += pkg_paise
        g["fees_paise"] += fee_paise
        g["shipping_penalty_paise"] += ship_pen_paise
        g["total_var_cost_paise"] += total_var_cost_paise
        g["existing_net_pnl_paise"] += existing_net_pnl_paise
        g["incomplete_cost"] = g["incomplete_cost"] or cost_incomplete
        if len(g["order_refs"]) < 20:
            g["order_refs"].append(str(o["order_item_id"]))

    results: List[Dict[str, Any]] = []
    for sku, g in grouped.items():
        contribution_paise = g["revenue_paise"] - g["total_var_cost_paise"]
        loss_paise = -contribution_paise if contribution_paise < 0 else 0
        if loss_paise < min_loss_paise and not g["incomplete_cost"]:
            continue

        margin_pct = (
            round((contribution_paise / g["revenue_paise"]) * 100.0, 2)
            if g["revenue_paise"] > 0
            else None
        )
        break_even_paise = (
            int(math.ceil(g["total_var_cost_paise"] / g["units"])) if g["units"] > 0 else None
        )
        discrepancy_paise = contribution_paise - g["existing_net_pnl_paise"]

        if g["incomplete_cost"] and loss_paise < min_loss_paise:
            # Flag incomplete cost as a data-quality warning inside calculation metadata, not a fake loss
            results.append(
                {
                    "rule_code": "D1",
                    "rule_version": "1.0",
                    "entity_key": f"Flipkart:{sku}:incomplete_cost",
                    "sku": sku,
                    "platform": "Flipkart",
                    "window_start": window_start,
                    "window_end": window_end,
                    "priority": "High",
                    "title": f"Incomplete Cost Data: {sku} (Flipkart)",
                    "reason": "Missing COGS/packaging cost; contribution cannot be verified accurately.",
                    "calculation": {
                        **g,
                        "contribution_paise": contribution_paise,
                        "loss_paise": loss_paise,
                        "contribution_margin_pct": margin_pct,
                        "break_even_price_paise": break_even_paise,
                        "existing_net_pnl_discrepancy_paise": discrepancy_paise,
                        "data_quality_flag": "incomplete_cost",
                    },
                    "source_refs": g["order_refs"],
                    "freshness_ts": g["freshness_ts"],
                    "confidence": "Low",
                    "confidence_reason": "Incomplete variable cost (missing sku_costs/total_cogs).",
                    "proposed_action": f"Add verified unit_cost and packaging_cost for {sku} in sku_costs.",
                    "impact_paise": None,
                    "impact_type": "unknown",
                    "impact_assumptions": "Impact unknown until verified unit cost is provided.",
                    "ranking_reason": "Data quality gap blocks accurate margin tracking.",
                }
            )
            continue

        priority = "Critical" if loss_paise >= 50000 or (margin_pct is not None and margin_pct <= -10) else "High"
        results.append(
            {
                "rule_code": "D1",
                "rule_version": "1.0",
                "entity_key": f"Flipkart:{sku}",
                "sku": sku,
                "platform": "Flipkart",
                "window_start": window_start,
                "window_end": window_end,
                "priority": priority,
                "title": f"Loss-Making SKU: {sku} (-₹{loss_paise / 100:.2f})",
                "reason": (
                    f"Realized revenue ₹{g['revenue_paise']/100:.2f} < verified variable costs "
                    f"₹{g['total_var_cost_paise']/100:.2f} across {g['units']} unit(s)."
                ),
                "calculation": {
                    "units": g["units"],
                    "revenue_paise": g["revenue_paise"],
                    "cogs_paise": g["cogs_paise"],
                    "packaging_paise": g["packaging_paise"],
                    "fees_paise": g["fees_paise"],
                    "shipping_penalty_paise": g["shipping_penalty_paise"],
                    "total_var_cost_paise": g["total_var_cost_paise"],
                    "contribution_paise": contribution_paise,
                    "loss_paise": loss_paise,
                    "contribution_margin_pct": margin_pct,
                    "break_even_price_paise": break_even_paise,
                    "existing_net_pnl_paise": g["existing_net_pnl_paise"],
                    "existing_net_pnl_discrepancy_paise": discrepancy_paise,
                    "incomplete_cost": g["incomplete_cost"],
                    "tax_basis": "Inclusive of marketplace fees & shipping penalties; excludes fixed overhead.",
                },
                "source_refs": g["order_refs"],
                "freshness_ts": g["freshness_ts"],
                "confidence": "Low" if g["incomplete_cost"] else "High",
                "confidence_reason": (
                    "Some orders missing verified COGS." if g["incomplete_cost"] else "Verified order & cost rows."
                ),
                "proposed_action": (
                    f"Review price toward break-even ₹{break_even_paise/100:.2f} or audit fees/returns for {sku}."
                    if break_even_paise
                    else f"Audit fees and returns for {sku}."
                ),
                "impact_paise": loss_paise,
                "impact_type": "actual_loss",
                "impact_assumptions": "Observed contribution loss over selected window (not audited net profit).",
                "ranking_reason": f"Active cash loss of ₹{loss_paise/100:.2f} on Flipkart.",
            }
        )
    return results


# ---------------------------------------------------------------------------
# D2: Stock Risk
# ---------------------------------------------------------------------------
def evaluate_d2_stock_risk(
    conn: sqlite3.Connection,
    as_of_date: str,
    daily_demand_override: Optional[Dict[str, float]] = None,
) -> List[Dict[str, Any]]:
    """Compute sellable units, days of cover, lead-time shortage and recommended production."""
    cfg = _load_rule_config(conn, "D2", {"planning_horizon_days": 30, "min_history_days": 3})
    horizon_days = int(cfg.get("planning_horizon_days", 30))

    try:
        batches = conn.execute("SELECT * FROM inventory_batches").fetchall()
    except sqlite3.OperationalError:
        return []
    if not batches:
        return []

    # Aggregate sellable inventory by SKU (excluding expired batches, FEFO ordered)
    by_sku: Dict[str, Dict[str, Any]] = {}
    for b in batches:
        sku = (b["sku"] or "").strip()
        if not sku:
            continue
        expiry = (b["expiry_date"] or "").strip()
        if expiry and expiry < as_of_date:
            continue
        sellable = max(0, int(b["total_units"] or 0) - int(b["reserved_units"] or 0) - int(b["blocked_units"] or 0))
        entry = by_sku.setdefault(
            sku,
            {
                "sellable_units": 0,
                "lead_time_days": int(b["lead_time_days"] or 7),
                "safety_days": int(b["safety_days"] or 0),
                "inbound_units": 0,
                "inbound_eta": b["inbound_eta"] or "",
                "batch_ids": [],
                "freshness_ts": b["updated_at"] or utc_now_iso(),
            },
        )
        entry["sellable_units"] += sellable
        entry["lead_time_days"] = max(entry["lead_time_days"], int(b["lead_time_days"] or 0))
        entry["safety_days"] = max(entry["safety_days"], int(b["safety_days"] or 0))
        entry["inbound_units"] += int(b["inbound_units"] or 0)
        entry["batch_ids"].append(b["batch_id"])

    # Compute average daily demand from flipkart_orders (last 14 complete days) if not overridden
    demand_map: Dict[str, float] = dict(daily_demand_override or {})
    if not daily_demand_override:
        end_dt = _dt.date.fromisoformat(as_of_date)
        start_str = (end_dt - _dt.timedelta(days=14)).isoformat()
        try:
            rows = conn.execute(
                """
                SELECT sku, SUM(quantity) AS total_qty, COUNT(DISTINCT SUBSTR(order_date,1,10)) AS active_days
                FROM verified_flipkart_orders
                WHERE SUBSTR(order_date,1,10) >= ? AND SUBSTR(order_date,1,10) < ?
                  AND UPPER(COALESCE(shipment_status,'')) != 'CANCELLED'
                GROUP BY sku
                """,
                (start_str, as_of_date),
            ).fetchall()
            for r in rows:
                demand_map[(r["sku"] or "").strip()] = float(r["total_qty"] or 0) / 14.0
        except sqlite3.OperationalError:
            pass

    results: List[Dict[str, Any]] = []
    as_of_dt = _dt.date.fromisoformat(as_of_date)

    for sku, info in by_sku.items():
        daily_demand = float(demand_map.get(sku, 0.0))
        sellable = info["sellable_units"]
        lead_days = info["lead_time_days"]
        safety_days = info["safety_days"]
        inbound = info["inbound_units"]

        if daily_demand <= 0:
            # Never divide by zero
            continue

        days_of_cover = round(sellable / daily_demand, 2)
        depletion_date = (as_of_dt + _dt.timedelta(days=int(math.floor(days_of_cover)))).isoformat()
        demand_during_lead = daily_demand * (lead_days + safety_days)
        shortage_units = max(0, int(math.ceil(demand_during_lead - (sellable + inbound))))

        if days_of_cover < (lead_days + safety_days) and shortage_units > 0:
            recommended_prod = max(0, int(math.ceil(daily_demand * (lead_days + safety_days + horizon_days) - (sellable + inbound))))
            priority = "Critical" if days_of_cover <= lead_days else "High"
            results.append(
                {
                    "rule_code": "D2",
                    "rule_version": "1.0",
                    "entity_key": f"INV:{sku}",
                    "sku": sku,
                    "platform": "ALL",
                    "window_start": as_of_date,
                    "window_end": depletion_date,
                    "priority": priority,
                    "title": f"Stock Risk: {sku} ({days_of_cover:.1f} days cover)",
                    "reason": (
                        f"{sellable} sellable units at {daily_demand:.1f}/day cover {days_of_cover:.1f} days "
                        f"vs {lead_days}d lead + {safety_days}d safety ({shortage_units} unit shortage)."
                    ),
                    "calculation": {
                        "sellable_units": sellable,
                        "daily_demand": round(daily_demand, 2),
                        "days_of_cover": days_of_cover,
                        "projected_depletion_date": depletion_date,
                        "lead_time_days": lead_days,
                        "safety_days": safety_days,
                        "inbound_units": inbound,
                        "shortage_units": shortage_units,
                        "recommended_production_qty": recommended_prod,
                        "planning_horizon_days": horizon_days,
                    },
                    "source_refs": info["batch_ids"],
                    "freshness_ts": info["freshness_ts"],
                    "confidence": "High",
                    "confidence_reason": "Sellable FEFO batch inventory vs recent daily demand.",
                    "proposed_action": f"Schedule production/replenishment of {recommended_prod} units for {sku}.",
                    "impact_paise": None,
                    "impact_type": "unknown",
                    "impact_assumptions": "Potential stockout shortage of units; revenue impact depends on channel mix.",
                    "ranking_reason": f"Depletes on {depletion_date}, before {lead_days}-day replenishment.",
                }
            )
    return results


# ---------------------------------------------------------------------------
# D3: Competitor Price Reduction (>= 15%)
# ---------------------------------------------------------------------------
def evaluate_d3_competitor_price_drop(
    conn: sqlite3.Connection,
    now_utc: Optional[_dt.datetime] = None,
) -> List[Dict[str, Any]]:
    """Compare two verified, comparable in-stock observations of same competitor/variant/PIN."""
    cfg = _load_rule_config(conn, "D3", {"drop_threshold_pct": 15.0, "max_staleness_hours": 48})
    threshold_pct = float(cfg.get("drop_threshold_pct", 15.0))
    max_stale_h = float(cfg.get("max_staleness_hours", 48))
    ref_now = now_utc or _dt.datetime.now(_dt.timezone.utc)

    try:
        rows = conn.execute(
            """
            SELECT * FROM competitor_observations
            WHERE scan_status = 'VALID' AND in_stock = 1 AND price_paise > 0
            ORDER BY observed_at DESC, id DESC
            """
        ).fetchall()
    except sqlite3.OperationalError:
        return []

    # Group strictly by (sku, competitor_name, platform, pin_code, pack_qty, net_qty_base, base_unit)
    groups: Dict[tuple, List[sqlite3.Row]] = {}
    for r in rows:
        key = (
            r["sku"],
            r["competitor_name"],
            r["platform"],
            r["pin_code"],
            int(r["pack_qty"] or 1),
            float(r["net_qty_base"] or 0),
            r["base_unit"] or "g",
        )
        lst = groups.setdefault(key, [])
        if len(lst) < 2:
            lst.append(r)

    results: List[Dict[str, Any]] = []
    for key, obs in groups.items():
        if len(obs) < 2:
            continue
        latest, prev = obs[0], obs[1]
        latest_dt = _parse_iso_utc(latest["observed_at"])
        if not latest_dt or (ref_now - latest_dt).total_seconds() > max_stale_h * 3600:
            continue
        prev_price = int(prev["price_paise"])
        curr_price = int(latest["price_paise"])
        if prev_price <= 0 or curr_price >= prev_price:
            continue
        drop_pct = round(((prev_price - curr_price) / prev_price) * 100.0, 2)
        if drop_pct < threshold_pct:
            continue

        sku, comp, plat, pin, pack_qty, net_base, base_unit = key
        results.append(
            {
                "rule_code": "D3",
                "rule_version": "1.0",
                "entity_key": f"D3:{plat}:{sku}:{comp}:{pin}",
                "sku": sku,
                "platform": plat,
                "location": pin,
                "window_start": prev["observed_at"][:10],
                "window_end": latest["observed_at"][:10],
                "priority": "High",
                "title": f"Competitor Price Drop: {comp} on {sku} (-{drop_pct:.1f}%)",
                "reason": f"{comp} dropped price from ₹{prev_price/100:.2f} to ₹{curr_price/100:.2f} ({drop_pct:.1f}%) on {plat} (PIN {pin}).",
                "calculation": {
                    "previous_price_paise": prev_price,
                    "current_price_paise": curr_price,
                    "drop_pct": drop_pct,
                    "threshold_pct": threshold_pct,
                    "pack_qty": pack_qty,
                    "net_qty_base": net_base,
                    "base_unit": base_unit,
                    "pin_code": pin,
                },
                "source_refs": [str(prev["id"]), str(latest["id"])],
                "freshness_ts": latest["observed_at"],
                "confidence": "High",
                "confidence_reason": "Two comparable verified in-stock observations matched on pack, net qty & PIN.",
                "proposed_action": f"Open /simulator for {sku} to compare Hold vs Partial Match vs Full Match (do not auto-cut).",
                "impact_paise": None,
                "impact_type": "unknown",
                "impact_assumptions": "Requires margin simulation before pricing decision.",
                "ranking_reason": f"Competitor dropped {drop_pct:.1f}% (>= {threshold_pct:.1f}% threshold).",
            }
        )
    return results


# ---------------------------------------------------------------------------
# D4: Underperforming Ads
# ---------------------------------------------------------------------------
def evaluate_d4_underperforming_ads(
    conn: sqlite3.Connection,
    window_start: str,
    window_end: str,
) -> List[Dict[str, Any]]:
    """Flag mature ad campaigns whose ROAS is below target without promising full spend as savings."""
    cfg = _load_rule_config(conn, "D4", {"target_roas": 3.0, "min_spend_paise": 100000})
    target_roas = float(cfg.get("target_roas", 3.0))
    min_spend = int(cfg.get("min_spend_paise", 100000))

    try:
        rows = conn.execute(
            """
            SELECT campaign_id, platform, sku,
                   SUM(spend_paise) AS spend_paise,
                   SUM(attributed_revenue_paise) AS rev_paise,
                   SUM(conversions) AS conversions,
                   MAX(updated_at) AS freshness_ts
            FROM ad_campaigns
            WHERE is_mature = 1 AND date_ist >= ? AND date_ist <= ?
            GROUP BY campaign_id, platform
            """,
            (window_start, window_end),
        ).fetchall()
    except sqlite3.OperationalError:
        return []

    results: List[Dict[str, Any]] = []
    for r in rows:
        spend = int(r["spend_paise"] or 0)
        rev = int(r["rev_paise"] or 0)
        if spend < min_spend or spend <= 0:
            continue
        roas = round(rev / spend, 2)
        if roas >= target_roas:
            continue
        results.append(
            {
                "rule_code": "D4",
                "rule_version": "1.0",
                "entity_key": f"D4:{r['platform']}:{r['campaign_id']}",
                "sku": r["sku"] or "",
                "platform": r["platform"],
                "campaign_id": r["campaign_id"],
                "window_start": window_start,
                "window_end": window_end,
                "priority": "High" if roas < target_roas * 0.75 else "Opportunity",
                "title": f"Underperforming Ad Campaign: {r['campaign_id']} ({roas:.2f}x ROAS)",
                "reason": f"Mature spend ₹{spend/100:.2f} yielded ₹{rev/100:.2f} ({roas:.2f}x ROAS vs {target_roas:.2f}x target).",
                "calculation": {
                    "spend_under_review_paise": spend,
                    "attributed_revenue_paise": rev,
                    "roas": roas,
                    "target_roas": target_roas,
                    "conversions": int(r["conversions"] or 0),
                    "recoverable_savings_paise": None,
                },
                "source_refs": [str(r["campaign_id"])],
                "freshness_ts": r["freshness_ts"] or utc_now_iso(),
                "confidence": "High",
                "confidence_reason": "Mature attributed spend & revenue above minimum sample threshold.",
                "proposed_action": f"Review targeting, bids and negatives for campaign {r['campaign_id']} (no auto-pause).",
                "impact_paise": None,
                "impact_type": "spend_under_review",
                "impact_assumptions": f"₹{spend/100:.2f} spend is under review; actual recoverable savings depend on bid optimization.",
                "ranking_reason": f"ROAS {roas:.2f}x is below {target_roas:.2f}x target.",
            }
        )
    return results


# ---------------------------------------------------------------------------
# D5: Competitor Out of Stock
# ---------------------------------------------------------------------------
def evaluate_d5_competitor_oos(
    conn: sqlite3.Connection,
    now_utc: Optional[_dt.datetime] = None,
) -> Dict[str, Any]:
    """Require >= 2 consecutive VALID OOS observations + own stock. Return alerts and restocked keys."""
    cfg = _load_rule_config(conn, "D5", {"consecutive_oos_required": 2, "min_own_stock": 10, "max_staleness_hours": 48})
    req_obs = int(cfg.get("consecutive_oos_required", 2))
    min_stock = int(cfg.get("min_own_stock", 10))
    max_stale_h = float(cfg.get("max_staleness_hours", 48))
    ref_now = now_utc or _dt.datetime.now(_dt.timezone.utc)

    # Own sellable stock per SKU
    own_stock: Dict[str, int] = {}
    try:
        for b in conn.execute("SELECT sku, total_units, reserved_units, blocked_units FROM inventory_batches").fetchall():
            sku = (b["sku"] or "").strip()
            sellable = max(0, int(b["total_units"] or 0) - int(b["reserved_units"] or 0) - int(b["blocked_units"] or 0))
            own_stock[sku] = own_stock.get(sku, 0) + sellable
    except sqlite3.OperationalError:
        pass

    try:
        rows = conn.execute(
            """
            SELECT * FROM competitor_observations
            ORDER BY observed_at DESC, id DESC
            """
        ).fetchall()
    except sqlite3.OperationalError:
        return {"decisions": [], "expire_entity_keys": []}

    groups: Dict[tuple, List[sqlite3.Row]] = {}
    for r in rows:
        if r["scan_status"] != "VALID":
            # Blocked/partial crawls are strictly ignored
            continue
        key = (r["sku"], r["competitor_name"], r["platform"], r["pin_code"])
        groups.setdefault(key, []).append(r)

    decisions: List[Dict[str, Any]] = []
    expire_keys: List[str] = []

    for key, obs in groups.items():
        sku, comp, plat, pin = key
        entity_key = f"D5:{plat}:{sku}:{comp}:{pin}"
        if not obs:
            continue
        latest = obs[0]
        if int(latest["in_stock"]) == 1:
            expire_keys.append(entity_key)
            continue

        latest_dt = _parse_iso_utc(latest["observed_at"])
        if not latest_dt or (ref_now - latest_dt).total_seconds() > max_stale_h * 3600:
            continue

        consecutive_oos = 0
        refs: List[str] = []
        for o in obs:
            if int(o["in_stock"]) == 0:
                consecutive_oos += 1
                refs.append(str(o["id"]))
            else:
                break

        if consecutive_oos >= req_obs and own_stock.get(sku, 0) >= min_stock:
            decisions.append(
                {
                    "rule_code": "D5",
                    "rule_version": "1.0",
                    "entity_key": entity_key,
                    "sku": sku,
                    "platform": plat,
                    "location": pin,
                    "window_start": obs[min(req_obs - 1, len(obs) - 1)]["observed_at"][:10],
                    "window_end": latest["observed_at"][:10],
                    "priority": "Opportunity",
                    "title": f"Competitor OOS Opportunity: {comp} on {sku}",
                    "reason": f"{comp} observed OOS {consecutive_oos} consecutive times on {plat} (PIN {pin}); own stock: {own_stock.get(sku,0)} units.",
                    "calculation": {
                        "consecutive_valid_oos": consecutive_oos,
                        "own_sellable_stock": own_stock.get(sku, 0),
                        "pin_code": pin,
                    },
                    "source_refs": refs[:5],
                    "freshness_ts": latest["observed_at"],
                    "confidence": "High",
                    "confidence_reason": f"{consecutive_oos} consecutive valid OOS checks with verified own stock.",
                    "proposed_action": f"Increase visibility/ad share for {sku} on {plat} while {comp} is OOS.",
                    "impact_paise": None,
                    "impact_type": "potential_opportunity",
                    "impact_assumptions": "Expires automatically when competitor restocks.",
                    "ranking_reason": f"Time-sensitive visibility window while {comp} is OOS.",
                }
            )
    return {"decisions": decisions, "expire_entity_keys": expire_keys}


# ---------------------------------------------------------------------------
# D6: Demand Growth (>= 35% over 7 complete IST days)
# ---------------------------------------------------------------------------
def evaluate_d6_demand_growth(
    conn: sqlite3.Connection,
    as_of_ist_date: str,
) -> List[Dict[str, Any]]:
    """Compare last 7 complete IST days vs previous 7 complete IST days.

    Missing days in the 14-day coverage window suppress growth claims.
    Zero baseline is labeled 'new_activity' instead of infinite %.
    """
    cfg = _load_rule_config(conn, "D6", {"growth_threshold_pct": 35.0, "min_base_units": 10, "window_days": 7})
    threshold_pct = float(cfg.get("growth_threshold_pct", 35.0))
    min_base = int(cfg.get("min_base_units", 10))
    win_days = int(cfg.get("window_days", 7))

    end_d = _dt.date.fromisoformat(as_of_ist_date)
    curr_start = end_d - _dt.timedelta(days=win_days)
    prev_start = curr_start - _dt.timedelta(days=win_days)

    try:
        rows = conn.execute(
            """
            SELECT sku, SUBSTR(order_date, 1, 10) AS d, SUM(quantity) AS units
            FROM verified_flipkart_orders
            WHERE SUBSTR(order_date, 1, 10) >= ? AND SUBSTR(order_date, 1, 10) < ?
              AND UPPER(COALESCE(shipment_status, '')) != 'CANCELLED'
            GROUP BY sku, d
            """,
            (prev_start.isoformat(), end_d.isoformat()),
        ).fetchall()
    except sqlite3.OperationalError:
        return []

    if not rows:
        return []

    # Check day coverage across the store so missing days suppress false growth claims
    observed_days = {r["d"] for r in rows}
    expected_curr_days = {(curr_start + _dt.timedelta(days=i)).isoformat() for i in range(win_days)}
    if not expected_curr_days.issubset(observed_days):
        return []

    sku_curr: Dict[str, int] = {}
    sku_prev: Dict[str, int] = {}
    for r in rows:
        sku = (r["sku"] or "").strip()
        d = r["d"]
        u = int(r["units"] or 0)
        if d >= curr_start.isoformat():
            sku_curr[sku] = sku_curr.get(sku, 0) + u
        else:
            sku_prev[sku] = sku_prev.get(sku, 0) + u

    results: List[Dict[str, Any]] = []
    for sku in sorted(set(sku_curr) | set(sku_prev)):
        c_units = sku_curr.get(sku, 0)
        p_units = sku_prev.get(sku, 0)
        delta = c_units - p_units
        if p_units == 0 and c_units >= min_base:
            results.append(
                {
                    "rule_code": "D6",
                    "rule_version": "1.0",
                    "entity_key": f"D6:Flipkart:{sku}",
                    "sku": sku,
                    "platform": "Flipkart",
                    "window_start": curr_start.isoformat(),
                    "window_end": (end_d - _dt.timedelta(days=1)).isoformat(),
                    "priority": "Opportunity",
                    "title": f"New Demand Activity: {sku} (0 -> {c_units} units)",
                    "reason": f"New demand of {c_units} units in last {win_days} complete IST days (0 baseline).",
                    "calculation": {
                        "previous_units": 0,
                        "current_units": c_units,
                        "delta_units": delta,
                        "growth_pct": None,
                        "classification": "new_activity",
                    },
                    "source_refs": [f"{curr_start.isoformat()}..{end_d.isoformat()}"],
                    "freshness_ts": utc_now_iso(),
                    "confidence": "Medium",
                    "confidence_reason": "Zero prior baseline; labeled as new activity instead of infinite %.",
                    "proposed_action": f"Verify stock cover and consider scaling visibility for {sku}.",
                    "impact_paise": None,
                    "impact_type": "potential_opportunity",
                    "impact_assumptions": "Observed unit acceleration over complete IST window.",
                    "ranking_reason": f"New demand spike (+{c_units} units).",
                }
            )
            continue

        if p_units < min_base:
            continue
        growth_pct = round(((c_units - p_units) / p_units) * 100.0, 2)
        if growth_pct < threshold_pct:
            continue

        results.append(
            {
                "rule_code": "D6",
                "rule_version": "1.0",
                "entity_key": f"D6:Flipkart:{sku}",
                "sku": sku,
                "platform": "Flipkart",
                "window_start": curr_start.isoformat(),
                "window_end": (end_d - _dt.timedelta(days=1)).isoformat(),
                "priority": "Opportunity",
                "title": f"Demand Surge: {sku} (+{growth_pct:.1f}%)",
                "reason": f"Units rose from {p_units} to {c_units} (+{delta} units, +{growth_pct:.1f}%) over {win_days} complete IST days.",
                "calculation": {
                    "previous_units": p_units,
                    "current_units": c_units,
                    "delta_units": delta,
                    "growth_pct": growth_pct,
                    "classification": "growth",
                },
                "source_refs": [f"{prev_start.isoformat()}..{end_d.isoformat()}"],
                "freshness_ts": utc_now_iso(),
                "confidence": "High",
                "confidence_reason": f"Complete {win_days}-day IST coverage with base >= {min_base} units.",
                "proposed_action": f"Check replenishment lead time and promote {sku} if inventory supports it.",
                "impact_paise": None,
                "impact_type": "potential_opportunity",
                "impact_assumptions": "Check for promo effects before extrapolating.",
                "ranking_reason": f"+{growth_pct:.1f}% unit growth (>= {threshold_pct:.1f}% threshold).",
            }
        )
    return results

"""B1 What-If Pricing Simulator & B2 Business Digital Twin (supply-capped 7/30/90-day model)."""

from __future__ import annotations

import math
from typing import Any, Dict, List, Optional


def run_what_if_simulation(
    current_price: float,
    proposed_price: float,
    current_volume: int,
    variable_cost: float,
    fee_pct: float = 0.0,
    expected_return_cost: float = 0.0,
    ad_cost_per_unit: float = 0.0,
    available_inventory: Optional[int] = None,
) -> Dict[str, Any]:
    """B1: Exact deterministic contribution & volume uplift calculator.

    No live writes. Price-dependent fees are recalculated per scenario.
    """
    current_price = float(current_price)
    proposed_price = float(proposed_price)
    current_volume = int(current_volume)
    variable_cost = float(variable_cost)
    fee_pct = float(fee_pct or 0.0)
    expected_return_cost = float(expected_return_cost or 0.0)
    ad_cost_per_unit = float(ad_cost_per_unit or 0.0)

    if current_volume <= 0:
        raise ValueError("current_volume must be > 0")
    if current_price <= 0 or proposed_price <= 0:
        raise ValueError("Prices must be > 0")

    curr_fee = current_price * (fee_pct / 100.0)
    prop_fee = proposed_price * (fee_pct / 100.0)

    curr_unit_contrib = round(current_price - variable_cost - curr_fee - expected_return_cost - ad_cost_per_unit, 4)
    prop_unit_contrib = round(proposed_price - variable_cost - prop_fee - expected_return_cost - ad_cost_per_unit, 4)

    curr_total_contrib = round(curr_unit_contrib * current_volume, 2)
    curr_margin_pct = round((curr_unit_contrib / current_price) * 100.0, 2)
    prop_margin_pct = round((prop_unit_contrib / proposed_price) * 100.0, 2)

    reachable = True
    explanation = ""
    required_units: Optional[int] = None
    additional_units: Optional[int] = None
    required_uplift_pct: Optional[float] = None
    stock_feasible: Optional[bool] = None

    if curr_total_contrib <= 0:
        reachable = prop_unit_contrib > 0
        explanation = (
            "Baseline is currently loss-making or break-even. "
            + ("Proposed price restores positive unit contribution." if prop_unit_contrib > 0 else "Proposed price also fails to generate positive unit contribution.")
        )
    elif prop_unit_contrib <= 0:
        reachable = False
        explanation = (
            f"At ₹{proposed_price:.2f}, proposed unit contribution is ₹{prop_unit_contrib:.2f} (<= 0). "
            f"No volume increase can preserve the positive baseline contribution of ₹{curr_total_contrib:.2f}."
        )
    else:
        required_units = int(math.ceil(curr_total_contrib / prop_unit_contrib))
        additional_units = required_units - current_volume
        required_uplift_pct = round((additional_units / current_volume) * 100.0, 2)
        explanation = (
            f"To preserve ₹{curr_total_contrib:.2f} contribution at ₹{proposed_price:.2f} "
            f"(₹{prop_unit_contrib:.2f}/unit), you need {required_units} units "
            f"({additional_units:+d} units / {required_uplift_pct:+.2f}%)."
        )
        if available_inventory is not None:
            stock_feasible = int(available_inventory) >= required_units

    return {
        "inputs": {
            "current_price": current_price,
            "proposed_price": proposed_price,
            "current_volume": current_volume,
            "variable_cost": variable_cost,
            "fee_pct": fee_pct,
            "expected_return_cost": expected_return_cost,
            "ad_cost_per_unit": ad_cost_per_unit,
            "available_inventory": available_inventory,
        },
        "current_unit_contribution": round(curr_unit_contrib, 2),
        "current_total_contribution": curr_total_contrib,
        "current_margin_pct": curr_margin_pct,
        "proposed_unit_contribution": round(prop_unit_contrib, 2),
        "proposed_margin_pct": prop_margin_pct,
        "reachable": reachable,
        "required_units": required_units,
        "additional_units": additional_units,
        "required_uplift_pct": required_uplift_pct,
        "stock_feasible": stock_feasible,
        "explanation": explanation,
    }


def run_digital_twin(
    base_daily_demand: float,
    selling_price: float,
    unit_var_cost: float,
    starting_stock: int,
    daily_production_capacity: int = 0,
    return_rate_pct: float = 5.0,
    ad_budget_daily: float = 0.0,
    horizon_days: int = 30,
    scenario: str = "expected",
) -> Dict[str, Any]:
    """B2: Transparent supply-capped daily business digital twin for 7, 30 or 90 days."""
    horizon = int(horizon_days)
    if horizon not in (7, 30, 90):
        horizon = 30

    multipliers = {
        "baseline": 1.0,
        "conservative": 0.85,
        "expected": 1.0,
        "optimistic": 1.20,
    }
    mult = multipliers.get(scenario, 1.0)
    daily_demand = max(0.0, float(base_daily_demand) * mult)

    stock = max(0, int(starting_stock))
    total_fulfilled = 0
    total_lost = 0
    total_revenue = 0.0
    total_contribution = 0.0
    daily_series: List[Dict[str, Any]] = []

    net_factor = max(0.0, 1.0 - (float(return_rate_pct) / 100.0))

    for day in range(1, horizon + 1):
        stock += max(0, int(daily_production_capacity))
        demand_int = int(round(daily_demand))
        fulfilled = min(stock, demand_int)
        lost = max(0, demand_int - fulfilled)
        stock -= fulfilled

        realized_units = fulfilled * net_factor
        rev = round(realized_units * selling_price, 2)
        contrib = round(realized_units * (selling_price - unit_var_cost) - ad_budget_daily, 2)

        total_fulfilled += fulfilled
        total_lost += lost
        total_revenue += rev
        total_contribution += contrib
        daily_series.append(
            {
                "day": day,
                "demand": demand_int,
                "fulfilled": fulfilled,
                "lost_sales": lost,
                "ending_stock": stock,
                "revenue": rev,
                "contribution": contrib,
            }
        )

    return {
        "scenario": scenario,
        "horizon_days": horizon,
        "is_hypothetical": True,
        "assumptions": {
            "base_daily_demand": base_daily_demand,
            "demand_multiplier": mult,
            "selling_price": selling_price,
            "unit_var_cost": unit_var_cost,
            "starting_stock": starting_stock,
            "daily_production_capacity": daily_production_capacity,
            "return_rate_pct": return_rate_pct,
            "ad_budget_daily": ad_budget_daily,
        },
        "totals": {
            "fulfilled_units": total_fulfilled,
            "lost_sales_units": total_lost,
            "ending_stock": stock,
            "revenue_inr": round(total_revenue, 2),
            "contribution_inr": round(total_contribution, 2),
        },
        "daily": daily_series,
    }

"""Flask Blueprint for /simulator (B1), /analytics (B2-B9), and CSV imports."""

from __future__ import annotations

import json
import os
from typing import Optional

from flask import Blueprint, Response, current_app, g, jsonify, render_template, request

from auth import require_roles
from db_migrations import get_db_connection, run_migrations, utc_now_iso
from analytics.imports import TEMPLATES, generate_csv_template, import_csv_feed
from analytics.insights import (
    get_cannibalization_signals,
    get_customer_churn_risk,
    get_india_demand_heatmap,
    get_marketplace_health_score,
    get_seasonal_forecast,
    get_suspicious_return_patterns,
)
from analytics.simulator import run_digital_twin, run_what_if_simulation

analytics_bp = Blueprint("analytics", __name__)


def _db_path() -> Optional[str]:
    return current_app.config.get("DB_PATH") or os.environ.get("SPICE_NEST_DB_PATH")


@analytics_bp.get("/simulator")
@require_roles("Admin", "Manager", "Analyst", "Viewer")
def simulator_page():
    return render_template(
        "simulator.html",
        actor=g.actor,
        decision_id=request.args.get("decision_id", ""),
        sku=request.args.get("sku", ""),
    )


@analytics_bp.post("/api/simulations")
@require_roles("Admin", "Manager", "Analyst")
def api_run_simulation():
    payload = request.get_json(silent=True) or {}
    try:
        res = run_what_if_simulation(
            current_price=payload["current_price"],
            proposed_price=payload["proposed_price"],
            current_volume=payload["current_volume"],
            variable_cost=payload["variable_cost"],
            fee_pct=payload.get("fee_pct", 0.0),
            expected_return_cost=payload.get("expected_return_cost", 0.0),
            ad_cost_per_unit=payload.get("ad_cost_per_unit", 0.0),
            available_inventory=payload.get("available_inventory"),
        )
    except (KeyError, ValueError, TypeError) as exc:
        return jsonify({"status": "ERROR", "message": str(exc)}), 400

    # Save simulation record only (never writes to live prices/orders)
    dbp = _db_path()
    run_migrations(dbp)
    with get_db_connection(dbp) as conn:
        conn.execute(
            """
            INSERT INTO decision_simulations (decision_id, sku, inputs_json, outputs_json, created_by, created_at)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (
                payload.get("decision_id", ""),
                payload.get("sku", ""),
                json.dumps(res["inputs"]),
                json.dumps(res),
                g.actor["username"],
                utc_now_iso(),
            ),
        )
        conn.commit()
    return jsonify({"status": "SUCCESS", "simulation": res})


@analytics_bp.get("/analytics")
@require_roles("Admin", "Manager", "Analyst", "Viewer")
def analytics_hub_page():
    dbp = _db_path()
    return render_template(
        "analytics_hub.html",
        actor=g.actor,
        health_score=get_marketplace_health_score(dbp),
        heatmap=get_india_demand_heatmap(dbp),
        forecast=get_seasonal_forecast(dbp),
        cannibalization=get_cannibalization_signals(dbp),
        churn=get_customer_churn_risk(dbp),
        suspicious_returns=get_suspicious_return_patterns(dbp),
        import_sources=sorted(TEMPLATES.keys()),
    )


@analytics_bp.post("/api/analytics/digital-twin")
@require_roles("Admin", "Manager", "Analyst")
def api_digital_twin():
    p = request.get_json(silent=True) or {}
    try:
        res = run_digital_twin(
            base_daily_demand=float(p.get("base_daily_demand", 10)),
            selling_price=float(p.get("selling_price", 200)),
            unit_var_cost=float(p.get("unit_var_cost", 120)),
            starting_stock=int(p.get("starting_stock", 200)),
            daily_production_capacity=int(p.get("daily_production_capacity", 0)),
            return_rate_pct=float(p.get("return_rate_pct", 5.0)),
            ad_budget_daily=float(p.get("ad_budget_daily", 0.0)),
            horizon_days=int(p.get("horizon_days", 30)),
            scenario=str(p.get("scenario", "expected")),
        )
        return jsonify({"status": "SUCCESS", "twin": res})
    except Exception as exc:
        return jsonify({"status": "ERROR", "message": str(exc)}), 400


@analytics_bp.get("/api/analytics/heatmap")
@require_roles("Admin", "Manager", "Analyst", "Viewer")
def api_heatmap():
    return jsonify(
        get_india_demand_heatmap(
            db_path=_db_path(),
            platform=request.args.get("platform"),
            sku=request.args.get("sku"),
            start_date=request.args.get("start_date"),
            end_date=request.args.get("end_date"),
        )
    )


@analytics_bp.get("/api/analytics/forecast")
@require_roles("Admin", "Manager", "Analyst", "Viewer")
def api_forecast():
    return jsonify(
        get_seasonal_forecast(
            db_path=_db_path(),
            sku=request.args.get("sku"),
            horizon_days=int(request.args.get("horizon_days", 30)),
        )
    )


@analytics_bp.get("/api/analytics/cannibalization")
@require_roles("Admin", "Manager", "Analyst", "Viewer")
def api_cannibalization():
    return jsonify(get_cannibalization_signals(db_path=_db_path(), window_days=int(request.args.get("window_days", 14))))


@analytics_bp.get("/api/analytics/churn")
@require_roles("Admin", "Manager", "Analyst", "Viewer")
def api_churn():
    return jsonify(get_customer_churn_risk(db_path=_db_path()))


@analytics_bp.get("/api/analytics/suspicious-returns")
@require_roles("Admin", "Manager", "Analyst", "Viewer")
def api_suspicious_returns():
    return jsonify(get_suspicious_return_patterns(db_path=_db_path()))


@analytics_bp.route("/api/analytics/health-score", methods=["GET", "POST"])
@require_roles("Admin", "Manager", "Analyst", "Viewer")
def api_health_score():
    dbp = _db_path()
    if request.method == "POST":
        if g.actor["role"] != "Admin":
            return jsonify({"status": "ERROR", "message": "Only Admin can edit weights"}), 403
        weights = (request.get_json(silent=True) or {}).get("weights") or {}
        now = utc_now_iso()
        run_migrations(dbp)
        with get_db_connection(dbp) as conn:
            for k, v in weights.items():
                conn.execute(
                    """
                    INSERT INTO health_score_weights (component, weight, updated_by, updated_at)
                    VALUES (?, ?, ?, ?)
                    ON CONFLICT(component) DO UPDATE SET weight=excluded.weight, updated_by=excluded.updated_by, updated_at=excluded.updated_at
                    """,
                    (k, float(v), g.actor["username"], now),
                )
            conn.commit()
    return jsonify(get_marketplace_health_score(dbp))


@analytics_bp.get("/api/imports/template/<source_type>")
@require_roles("Admin")
def api_download_template(source_type: str):
    try:
        csv_data = generate_csv_template(source_type)
        return Response(
            csv_data,
            mimetype="text/csv",
            headers={"Content-Disposition": f"attachment; filename={source_type}_template.csv"},
        )
    except ValueError as exc:
        return jsonify({"status": "ERROR", "message": str(exc)}), 404


@analytics_bp.post("/api/imports/<source_type>")
@require_roles("Admin")
def api_import_csv(source_type: str):
    f = request.files.get("file")
    if f:
        csv_text = f.read().decode("utf-8-sig", errors="replace")
        filename = f.filename or f"{source_type}.csv"
    else:
        payload = request.get_json(silent=True) or {}
        csv_text = payload.get("csv_text", "")
        filename = payload.get("filename", f"{source_type}.csv")
    dry_run = str(request.args.get("dry_run", "0")).lower() in ("1", "true", "yes")
    try:
        res = import_csv_feed(
            source_type=source_type,
            csv_text=csv_text,
            filename=filename,
            imported_by=g.actor["username"],
            dry_run=dry_run,
            db_path=_db_path(),
        )
        return jsonify({"status": "SUCCESS", **res})
    except ValueError as exc:
        return jsonify({"status": "ERROR", "message": str(exc)}), 400

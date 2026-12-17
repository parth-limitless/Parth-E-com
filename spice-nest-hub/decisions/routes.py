"""Flask Blueprint for /decisions dashboard and Decision Engine REST APIs."""

from __future__ import annotations

import json
import os
from typing import Optional

from flask import Blueprint, current_app, g, jsonify, render_template, request

from auth import current_actor, require_roles
from db_migrations import get_db_connection, ist_today_str, run_migrations, utc_now_iso
from decisions.service import get_data_health, list_decisions, review_decision, run_decision_analysis

decisions_bp = Blueprint("decisions", __name__)


def _db_path() -> Optional[str]:
    return current_app.config.get("DB_PATH") or os.environ.get("SPICE_NEST_DB_PATH")


@decisions_bp.get("/decisions")
@require_roles("Admin", "Manager", "Analyst", "Viewer")
def decisions_page():
    dbp = _db_path()
    status = request.args.get("status", "pending")
    priority = request.args.get("priority", "all")
    platform = request.args.get("platform", "all")
    search = request.args.get("q", "")
    data = list_decisions(db_path=dbp, status=status, priority=priority, platform=platform, search=search)
    health = get_data_health(db_path=dbp)
    return render_template(
        "decisions_dashboard.html",
        decisions=data["items"],
        summary=data["summary"],
        health=health,
        actor=g.actor,
        today_ist=ist_today_str(),
        filters={"status": status, "priority": priority, "platform": platform, "q": search},
    )


@decisions_bp.get("/api/decisions")
@require_roles("Admin", "Manager", "Analyst", "Viewer")
def api_list_decisions():
    dbp = _db_path()
    limit = min(200, max(1, int(request.args.get("limit", 100))))
    offset = max(0, int(request.args.get("offset", 0)))
    data = list_decisions(
        db_path=dbp,
        status=request.args.get("status"),
        priority=request.args.get("priority"),
        platform=request.args.get("platform"),
        sku=request.args.get("sku"),
        search=request.args.get("q"),
        limit=limit,
        offset=offset,
    )
    return jsonify({"status": "SUCCESS", **data, "refreshed_at": utc_now_iso()})


@decisions_bp.get("/api/decisions/<decision_id>")
@require_roles("Admin", "Manager", "Analyst", "Viewer")
def api_get_decision(decision_id: str):
    dbp = _db_path()
    run_migrations(dbp)
    with get_db_connection(dbp) as conn:
        row = conn.execute("SELECT * FROM decisions WHERE decision_id = ?", (decision_id,)).fetchone()
        if not row:
            return jsonify({"status": "ERROR", "message": "Decision not found"}), 404
        item = dict(row)
        item["calculation"] = json.loads(item.pop("calculation_json", "{}") or "{}")
        item["source_refs"] = json.loads(item.pop("source_refs_json", "[]") or "[]")
        tasks = [
            dict(t)
            for t in conn.execute(
                "SELECT * FROM decision_tasks WHERE decision_id = ? ORDER BY created_at DESC",
                (decision_id,),
            ).fetchall()
        ]
    return jsonify({"status": "SUCCESS", "decision": item, "tasks": tasks})


@decisions_bp.post("/api/decisions/run")
@require_roles("Admin")
def api_run_decisions():
    payload = request.get_json(silent=True) or {}
    as_of = payload.get("as_of_date") or ist_today_str()
    window_days = int(payload.get("window_days") or 30)
    rules = payload.get("rules")
    actor = g.actor["username"]
    res = run_decision_analysis(
        db_path=_db_path(),
        as_of_date=as_of,
        window_days=window_days,
        actor=actor,
        rules_to_run=rules,
    )
    return jsonify({"status": "SUCCESS", **res})


@decisions_bp.post("/api/decisions/<decision_id>/review")
@require_roles("Admin")
def api_review_decision(decision_id: str):
    payload = request.get_json(silent=True) or {}
    try:
        res = review_decision(
            decision_id=decision_id,
            action=payload.get("action", ""),
            actor=g.actor["username"],
            actor_role=g.actor["role"],
            expected_version=payload.get("version"),
            reason=payload.get("reason", ""),
            owner=payload.get("owner"),
            snooze_until=payload.get("snooze_until"),
            db_path=_db_path(),
        )
        return jsonify({"status": "SUCCESS", **res})
    except LookupError as exc:
        return jsonify({"status": "ERROR", "message": str(exc)}), 404
    except ValueError as exc:
        code = 409 if "Version conflict" in str(exc) else 400
        return jsonify({"status": "ERROR", "message": str(exc)}), code


@decisions_bp.get("/api/decisions/<decision_id>/history")
@require_roles("Admin", "Manager", "Analyst", "Viewer")
def api_decision_history(decision_id: str):
    dbp = _db_path()
    run_migrations(dbp)
    with get_db_connection(dbp) as conn:
        rows = [
            dict(r)
            for r in conn.execute(
                "SELECT * FROM decision_audit WHERE decision_id = ? ORDER BY id DESC",
                (decision_id,),
            ).fetchall()
        ]
    return jsonify({"status": "SUCCESS", "history": rows})


@decisions_bp.route("/api/decisions/rules", methods=["GET", "POST"])
@require_roles("Admin", "Manager", "Analyst", "Viewer")
def api_decision_rules():
    dbp = _db_path()
    run_migrations(dbp)
    if request.method == "POST":
        if g.actor["role"] != "Admin":
            return jsonify({"status": "ERROR", "message": "Only Admin can edit rule thresholds"}), 403
        payload = request.get_json(silent=True) or {}
        rule_code = (payload.get("rule_code") or "").strip().upper()
        cfg = payload.get("config")
        if not rule_code or not isinstance(cfg, dict):
            return jsonify({"status": "ERROR", "message": "rule_code and config dict required"}), 400
        now = utc_now_iso()
        with get_db_connection(dbp) as conn:
            conn.execute(
                """
                INSERT INTO decision_rules_config (rule_code, config_json, updated_by, updated_at)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(rule_code) DO UPDATE SET
                    config_json=excluded.config_json,
                    updated_by=excluded.updated_by,
                    updated_at=excluded.updated_at
                """,
                (rule_code, json.dumps(cfg), g.actor["username"], now),
            )
            conn.commit()
        return jsonify({"status": "SUCCESS", "rule_code": rule_code, "config": cfg})

    with get_db_connection(dbp) as conn:
        rows = conn.execute("SELECT * FROM decision_rules_config ORDER BY rule_code").fetchall()
    return jsonify(
        {
            "status": "SUCCESS",
            "rules": {r["rule_code"]: json.loads(r["config_json"]) for r in rows},
        }
    )


@decisions_bp.get("/api/data-health")
@require_roles("Admin", "Manager", "Analyst", "Viewer")
def api_data_health():
    return jsonify({"status": "SUCCESS", **get_data_health(db_path=_db_path())})

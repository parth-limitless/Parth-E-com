"""B10 Daily CEO Report & T9 Automated Excel/PDF Reports with Dry-Run Telegram Delivery."""

from __future__ import annotations

import datetime as _dt
import io
import json
import os
import sqlite3
from typing import Any, Dict, List, Optional

from flask import Blueprint, Response, current_app, g, jsonify, render_template, request

from auth import require_roles
from db_migrations import get_db_connection, ist_today_str, run_migrations, utc_now_iso
from decisions.service import get_data_health, list_decisions

reports_bp = Blueprint("reports", __name__)


def _db_path() -> Optional[str]:
    return current_app.config.get("DB_PATH") or os.environ.get("SPICE_NEST_DB_PATH")


def _safe_excel_cell(val: Any) -> Any:
    """Prevent spreadsheet formula injection (CSV/Excel = + - @ prefixes)."""
    if isinstance(val, str) and val and val[0] in ("=", "+", "-", "@"):
        return "'" + val
    return val


def build_ceo_report_data(
    db_path: Optional[str] = None,
    business_date: Optional[str] = None,
    lang: str = "en",
) -> Dict[str, Any]:
    """Assemble versioned Daily CEO Report from real DB tables (never fabricated)."""
    run_migrations(db_path)
    today = _dt.date.fromisoformat(ist_today_str())
    bdate = business_date or (today - _dt.timedelta(days=1)).isoformat()

    with get_db_connection(db_path) as conn:
        try:
            agg = conn.execute(
                """
                SELECT COUNT(*) AS orders,
                       COALESCE(SUM(quantity), 0) AS units,
                       COALESCE(SUM(total_revenue), 0) AS revenue,
                       COALESCE(SUM(net_pnl), 0) AS contribution
                FROM verified_flipkart_orders
                WHERE SUBSTR(order_date, 1, 10) = ?
                  AND UPPER(COALESCE(shipment_status,'')) != 'CANCELLED'
                """,
                (bdate,),
            ).fetchone()
            orders = int(agg["orders"] or 0)
            units = int(agg["units"] or 0)
            revenue = round(float(agg["revenue"] or 0), 2)
            contribution = round(float(agg["contribution"] or 0), 2)
        except sqlite3.OperationalError:
            orders, units, revenue, contribution = 0, 0, 0.0, 0.0

        try:
            ad_row = conn.execute(
                "SELECT COALESCE(SUM(spend_paise), 0) AS s FROM ad_campaigns WHERE date_ist = ?",
                (bdate,),
            ).fetchone()
            ad_spend = round(int(ad_row["s"] or 0) / 100.0, 2)
        except sqlite3.OperationalError:
            ad_spend = 0.0

    dec_data = list_decisions(db_path=db_path, status="pending", limit=20)
    health = get_data_health(db_path=db_path)
    missing_sources = [s["source"] for s in health["sources"] if s["status"] != "OK"]

    if lang.lower() == "hinglish":
        headline = (
            f"Spice Nest Morning Brief ({bdate} IST): {orders} orders, ₹{revenue:,.2f} sales, "
            f"₹{contribution:,.2f} contribution, {dec_data['summary']['pending_total']} pending approvals."
        )
    else:
        headline = (
            f"Spice Nest Daily CEO Report ({bdate} IST): {orders} orders, ₹{revenue:,.2f} revenue, "
            f"₹{contribution:,.2f} contribution, {dec_data['summary']['pending_total']} pending decisions."
        )

    return {
        "report_type": "daily_ceo",
        "business_date": bdate,
        "generated_at": utc_now_iso(),
        "language": lang,
        "headline": headline,
        "metrics": {
            "orders": orders,
            "units": units,
            "revenue_inr": revenue,
            "contribution_inr": contribution,
            "ad_spend_inr": ad_spend,
            "pending_approvals": dec_data["summary"]["pending_total"],
            "critical_alerts": dec_data["summary"]["critical"],
        },
        "top_actions": dec_data["items"][:10],
        "missing_sources": missing_sources,
        "assumptions": "Previous complete IST business day; excludes cancelled orders. Contribution is not audited net profit.",
    }


def export_ceo_report_excel(report: Dict[str, Any]) -> bytes:
    """T9: Generate Excel workbook from versioned CEO report data using openpyxl."""
    import openpyxl

    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "CEO Summary"
    ws.append(["Field", "Value"])
    ws.append(["Business Date (IST)", _safe_excel_cell(report["business_date"])])
    ws.append(["Generated At (UTC)", _safe_excel_cell(report["generated_at"])])
    ws.append(["Headline", _safe_excel_cell(report["headline"])])
    for k, v in report["metrics"].items():
        ws.append([k, _safe_excel_cell(v)])
    ws.append(["Assumptions", _safe_excel_cell(report["assumptions"])])

    ws2 = wb.create_sheet("Top Actions")
    ws2.append(["Decision ID", "Rule", "Priority", "SKU", "Platform", "Title", "Proposed Action"])
    for a in report["top_actions"]:
        ws2.append(
            [
                _safe_excel_cell(a.get("decision_id")),
                _safe_excel_cell(a.get("rule_code")),
                _safe_excel_cell(a.get("priority")),
                _safe_excel_cell(a.get("sku")),
                _safe_excel_cell(a.get("platform")),
                _safe_excel_cell(a.get("title")),
                _safe_excel_cell(a.get("proposed_action")),
            ]
        )
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


def export_ceo_report_pdf(report: Dict[str, Any]) -> bytes:
    """T9: Generate a clean, valid single-page PDF without external binary dependencies."""
    lines = [
        f"Spice Nest Hub - Daily CEO Report ({report['business_date']} IST)",
        f"Generated: {report['generated_at']}",
        f"Orders: {report['metrics']['orders']} | Units: {report['metrics']['units']}",
        f"Revenue: INR {report['metrics']['revenue_inr']} | Contribution: INR {report['metrics']['contribution_inr']}",
        f"Ad Spend: INR {report['metrics']['ad_spend_inr']} | Pending Approvals: {report['metrics']['pending_approvals']}",
        f"Missing Sources: {', '.join(report['missing_sources']) or 'None'}",
        "Top Actions:",
    ]
    for idx, a in enumerate(report["top_actions"][:8], start=1):
        lines.append(f"  {idx}. [{a.get('priority')}] {a.get('rule_code')} - {a.get('title', '')[:75]}")

    def _pdf_esc(s: str) -> str:
        return s.encode("ascii", "replace").decode("ascii").replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")

    content_cmds = ["BT", "/F1 11 Tf", "40 760 Td", "16 TL"]
    for ln in lines:
        content_cmds.append(f"({_pdf_esc(ln)}) Tj T*")
    content_cmds.append("ET")
    stream = "\n".join(content_cmds).encode("latin-1")

    objs = [
        b"1 0 obj << /Type /Catalog /Pages 2 0 R >> endobj\n",
        b"2 0 obj << /Type /Pages /Kids [3 0 R] /Count 1 >> endobj\n",
        b"3 0 obj << /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Resources << /Font << /F1 4 0 R >> >> /Contents 5 0 R >> endobj\n",
        b"4 0 obj << /Type /Font /Subtype /Type1 /BaseFont /Helvetica >> endobj\n",
        f"5 0 obj << /Length {len(stream)} >> stream\n".encode("ascii") + stream + b"\nendstream endobj\n",
    ]
    out = bytearray(b"%PDF-1.4\n")
    offsets = []
    for obj in objs:
        offsets.append(len(out))
        out.extend(obj)
    xref_pos = len(out)
    out.extend(f"xref\n0 {len(objs) + 1}\n0000000000 65535 f \n".encode("ascii"))
    for off in offsets:
        out.extend(f"{off:010d} 00000 n \n".encode("ascii"))
    out.extend(f"trailer << /Size {len(objs) + 1} /Root 1 0 R >>\nstartxref\n{xref_pos}\n%%EOF\n".encode("ascii"))
    return bytes(out)


def deliver_ceo_report(
    recipient: str,
    channel: str = "telegram",
    business_date: Optional[str] = None,
    lang: str = "hinglish",
    dry_run: bool = True,
    db_path: Optional[str] = None,
) -> Dict[str, Any]:
    """Deliver CEO report with strict deduplication (one delivery per date + recipient + channel)."""
    report = build_ceo_report_data(db_path=db_path, business_date=business_date, lang=lang)
    bdate = report["business_date"]
    now = utc_now_iso()

    with get_db_connection(db_path) as conn:
        existing = conn.execute(
            """
            SELECT id, status, dry_run, created_at FROM report_deliveries
            WHERE report_type = 'daily_ceo' AND business_date = ? AND recipient = ? AND channel = ?
            """,
            (bdate, recipient, channel),
        ).fetchone()
        if existing:
            return {
                "status": "SKIPPED_DUPLICATE",
                "delivery_id": existing["id"],
                "business_date": bdate,
                "recipient": recipient,
                "dry_run": bool(existing["dry_run"]),
                "headline": report["headline"],
            }

        status = "DRY_RUN_SENT" if dry_run else "QUEUED"
        cur = conn.execute(
            """
            INSERT INTO report_deliveries
            (report_type, business_date, recipient, channel, status, dry_run, payload_summary, created_at)
            VALUES ('daily_ceo', ?, ?, ?, ?, ?, ?, ?)
            """,
            (bdate, recipient, channel, status, 1 if dry_run else 0, report["headline"][:300], now),
        )
        conn.commit()
        delivery_id = cur.lastrowid

    return {
        "status": status,
        "delivery_id": delivery_id,
        "business_date": bdate,
        "recipient": recipient,
        "dry_run": dry_run,
        "headline": report["headline"],
    }


@reports_bp.get("/reports/ceo")
@require_roles("Admin", "Manager", "Analyst")
def ceo_report_page():
    bdate = request.args.get("date")
    lang = request.args.get("lang", "hinglish")
    report = build_ceo_report_data(db_path=_db_path(), business_date=bdate, lang=lang)
    return render_template("ceo_report.html", report=report, actor=g.actor)


@reports_bp.get("/api/reports/ceo")
@require_roles("Admin", "Manager", "Analyst")
def api_ceo_report():
    fmt = (request.args.get("format") or "json").lower()
    if fmt in {"xlsx", "pdf"} and g.actor["role"] != "Admin":
        return jsonify(status="ERROR", message="Admin login required"), 403
    report = build_ceo_report_data(
        db_path=_db_path(),
        business_date=request.args.get("date"),
        lang=request.args.get("lang", "en"),
    )
    if fmt == "xlsx":
        return Response(
            export_ceo_report_excel(report),
            mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            headers={"Content-Disposition": f"attachment; filename=ceo_report_{report['business_date']}.xlsx"},
        )
    if fmt == "pdf":
        return Response(
            export_ceo_report_pdf(report),
            mimetype="application/pdf",
            headers={"Content-Disposition": f"attachment; filename=ceo_report_{report['business_date']}.pdf"},
        )
    return jsonify({"status": "SUCCESS", "report": report})


@reports_bp.post("/api/reports/ceo/deliver")
@require_roles("Admin")
def api_deliver_ceo_report():
    p = request.get_json(silent=True) or {}
    recipient = (p.get("recipient") or "").strip()
    if not recipient:
        return jsonify({"status": "ERROR", "message": "recipient required"}), 400
    # Default dry_run=True to prevent accidental live messages
    dry_run = bool(p.get("dry_run", True))
    res = deliver_ceo_report(
        recipient=recipient,
        channel=str(p.get("channel") or "telegram"),
        business_date=p.get("business_date"),
        lang=str(p.get("lang") or "hinglish"),
        dry_run=dry_run,
        db_path=_db_path(),
    )
    return jsonify({"status": "SUCCESS", "delivery": res})

"""Role-Based Access Control (T6) for Spice Nest Hub 2.0.

Roles:
- Admin: full access (users, rules, approve/reject, simulations, reports, mutations)
- Manager: approve/reject/assign decisions, simulations, reports, operational mutations
- Analyst: read, simulate, run analysis, prepare recommendations (cannot approve/reject)
- Viewer: read-only access (cannot mutate or approve)
"""

from __future__ import annotations

import datetime as _dt
import functools
import os
from typing import Any, Callable, Dict, Iterable, Optional

from flask import Blueprint, g, jsonify, redirect, render_template, request, session, url_for
from werkzeug.security import check_password_hash, generate_password_hash

from db_migrations import get_db_connection, run_migrations, utc_now_iso

auth_bp = Blueprint("auth", __name__)

VALID_ROLES = ("Admin", "Manager", "Analyst", "Viewer")
MAX_FAILED_LOGINS = 5
LOCKOUT_MINUTES = 15


def _db_path() -> Optional[str]:
    from flask import current_app
    return current_app.config.get("DB_PATH") or os.environ.get("SPICE_NEST_DB_PATH")


def create_user(
    username: str,
    password: str,
    role: str = "Viewer",
    db_path: Optional[str] = None,
) -> Dict[str, Any]:
    username = (username or "").strip().lower()
    if not username or len(password or "") < 6:
        raise ValueError("Username required and password must be at least 6 characters")
    if role not in VALID_ROLES:
        raise ValueError(f"Invalid role: {role}")
    run_migrations(db_path)
    pw_hash = generate_password_hash(password)
    now = utc_now_iso()
    with get_db_connection(db_path) as conn:
        conn.execute(
            """
            INSERT INTO users (username, password_hash, role, is_active, created_at)
            VALUES (?, ?, ?, 1, ?)
            """,
            (username, pw_hash, role, now),
        )
        conn.commit()
        row = conn.execute(
            "SELECT id, username, role, is_active, created_at FROM users WHERE username = ?",
            (username,),
        ).fetchone()
    return dict(row)


def authenticate_user(
    username: str,
    password: str,
    db_path: Optional[str] = None,
) -> tuple[Optional[Dict[str, Any]], str]:
    username = (username or "").strip().lower()
    run_migrations(db_path)
    with get_db_connection(db_path) as conn:
        row = conn.execute("SELECT * FROM users WHERE username = ?", (username,)).fetchone()
        if not row or not row["is_active"]:
            return None, "Invalid credentials"

        locked_until = row["locked_until"]
        if locked_until:
            try:
                lock_dt = _dt.datetime.fromisoformat(locked_until.replace("Z", "+00:00"))
                if lock_dt > _dt.datetime.now(_dt.timezone.utc):
                    return None, "Account temporarily locked due to failed logins"
            except Exception:
                pass

        if not check_password_hash(row["password_hash"], password or ""):
            fails = int(row["failed_attempts"] or 0) + 1
            lock_str = None
            if fails >= MAX_FAILED_LOGINS:
                lock_str = (
                    _dt.datetime.now(_dt.timezone.utc) + _dt.timedelta(minutes=LOCKOUT_MINUTES)
                ).strftime("%Y-%m-%dT%H:%M:%SZ")
            conn.execute(
                "UPDATE users SET failed_attempts = ?, locked_until = ? WHERE id = ?",
                (fails, lock_str, row["id"]),
            )
            conn.commit()
            return None, "Invalid credentials"

        conn.execute(
            "UPDATE users SET failed_attempts = 0, locked_until = NULL WHERE id = ?",
            (row["id"],),
        )
        conn.commit()
        return {
            "id": row["id"],
            "username": row["username"],
            "role": row["role"],
        }, ""


def has_any_user(db_path: Optional[str] = None) -> bool:
    run_migrations(db_path)
    with get_db_connection(db_path) as conn:
        cnt = conn.execute("SELECT COUNT(*) FROM users").fetchone()[0]
    return cnt > 0


def current_actor() -> Dict[str, str]:
    """Return active authenticated user, or local dev Admin only when explicitly enabled."""
    if session.get("user_id") and session.get("role"):
        return {
            "id": str(session["user_id"]),
            "username": str(session.get("username") or "user"),
            "role": str(session["role"]),
        }
    # Allow explicit test/API header when RBAC is active in unit tests via session only;
    # for seamless local single-owner desktop use when no users exist yet and LOCAL_DEV_OPEN != '0':
    if os.environ.get("SPICE_NEST_LOCAL_DEV_OPEN", "0") == "1" and not has_any_user(_db_path()):
        return {"id": "local", "username": "local_owner", "role": "Admin"}
    return {"id": "", "username": "anonymous", "role": "Anonymous"}


def require_roles(*allowed_roles: str) -> Callable:
    """Decorator enforcing server-side role checks on API and web routes."""

    def decorator(fn: Callable) -> Callable:
        @functools.wraps(fn)
        def wrapper(*args, **kwargs):
            actor = current_actor()
            g.actor = actor
            if actor["role"] not in allowed_roles:
                if request.path.startswith("/api/"):
                    code = 401 if actor["role"] == "Anonymous" else 403
                    return (
                        jsonify(
                            {
                                "status": "ERROR",
                                "error": "Authentication required" if code == 401 else "Forbidden for role",
                                "role": actor["role"],
                                "required_roles": list(allowed_roles),
                            }
                        ),
                        code,
                    )
                return redirect(url_for("auth.login_page", next=request.path))
            return fn(*args, **kwargs)

        return wrapper

    return decorator


@auth_bp.route("/login", methods=["GET", "POST"])
def login_page():
    dbp = _db_path()
    needs_setup = not has_any_user(dbp)
    if needs_setup and not session.get("is_admin"):
        return redirect("/admin-uploads")
    error = ""
    if request.method == "POST":
        username = (request.form.get("username") or "").strip()
        password = request.form.get("password") or ""
        if needs_setup:
            try:
                user = create_user(username, password, role="Admin", db_path=dbp)
                session["user_id"] = user["id"]
                session["username"] = user["username"]
                session["role"] = user["role"]
                return redirect(request.args.get("next") or "/decisions")
            except Exception as exc:
                error = str(exc)
        else:
            user, err = authenticate_user(username, password, db_path=dbp)
            if user:
                session["user_id"] = user["id"]
                session["username"] = user["username"]
                session["role"] = user["role"]
                return redirect(request.args.get("next") or "/decisions")
            error = err
    return render_template("login.html", needs_setup=needs_setup, error=error)


@auth_bp.post("/api/auth/setup-admin")
def api_setup_admin():
    dbp = _db_path()
    if not session.get("is_admin"):
        return jsonify(status="ERROR", message="Admin login required"), 403
    if has_any_user(dbp):
        return jsonify({"status": "ERROR", "message": "Admin already configured"}), 409
    data = request.get_json(silent=True) or {}
    try:
        user = create_user(data.get("username", ""), data.get("password", ""), role="Admin", db_path=dbp)
        session["user_id"] = user["id"]
        session["username"] = user["username"]
        session["role"] = user["role"]
        return jsonify({"status": "SUCCESS", "user": user}), 201
    except ValueError as exc:
        return jsonify({"status": "ERROR", "message": str(exc)}), 400


@auth_bp.post("/api/auth/login")
def api_login():
    data = request.get_json(silent=True) or {}
    user, err = authenticate_user(data.get("username", ""), data.get("password", ""), db_path=_db_path())
    if not user:
        return jsonify({"status": "ERROR", "message": err}), 401
    session["user_id"] = user["id"]
    session["username"] = user["username"]
    session["role"] = user["role"]
    return jsonify({"status": "SUCCESS", "user": user})


@auth_bp.post("/api/auth/logout")
@auth_bp.get("/logout")
def logout():
    session.clear()
    if request.path.startswith("/api/"):
        return jsonify({"status": "SUCCESS"})
    return redirect("/login")


@auth_bp.post("/api/auth/users")
@require_roles("Admin")
def api_create_user():
    data = request.get_json(silent=True) or {}
    try:
        user = create_user(
            data.get("username", ""),
            data.get("password", ""),
            role=data.get("role", "Viewer"),
            db_path=_db_path(),
        )
        return jsonify({"status": "SUCCESS", "user": user}), 201
    except Exception as exc:
        return jsonify({"status": "ERROR", "message": str(exc)}), 400

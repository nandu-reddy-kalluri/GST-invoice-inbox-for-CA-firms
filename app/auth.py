import hashlib
import hmac
import re
import secrets
import time
from dataclasses import dataclass

from fastapi import APIRouter, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from starlette.concurrency import run_in_threadpool

from .db import connect, write_admin_audit

COOKIE = "gst_staff"
LOGIN_CSRF_COOKIE = "gst_login_csrf"
SESSION_SECONDS = 8 * 60 * 60
IDLE_SECONDS = 2 * 60 * 60
LOGIN_CSRF_SECONDS = 15 * 60
LOGIN_WINDOW = 5 * 60
MAX_LOGIN_ATTEMPTS = 12
PBKDF2_ROUNDS = 600_000
USERNAME = re.compile(r"[a-z0-9][a-z0-9_.-]{2,63}\Z")
COOKIE_TOKEN = re.compile(r"[A-Za-z0-9_-]{43}\Z")
DUMMY_SALT = bytes.fromhex("91cf33e719c2ad52d2194d79b62133ea")

ROLES = ("admin", "manager", "employee", "viewer")
ROLE_LABELS = {
    "admin": "Administrator",
    "manager": "Manager / Reviewer",
    "employee": "Employee / Accountant",
    "viewer": "Viewer / Auditor",
}
_VIEWER_PERMS = frozenset({"invoices.view", "reports.view", "audit.view"})
_EMPLOYEE_PERMS = _VIEWER_PERMS | {
    "invoices.upload", "invoices.extract", "invoices.edit", "invoices.validate", "invoices.submit",
}
_MANAGER_PERMS = _EMPLOYEE_PERMS | {
    "invoices.approve", "invoices.return", "invoices.reopen", "exports.generate", "reconcile.manage",
}
_ADMIN_PERMS = _MANAGER_PERMS | {
    "clients.manage", "staff.manage", "roles.assign", "client_access.manage", "settings.manage",
}
ROLE_PERMISSIONS = {
    "viewer": _VIEWER_PERMS,
    "employee": _EMPLOYEE_PERMS,
    "manager": _MANAGER_PERMS,
    "admin": _ADMIN_PERMS,
}

SCHEMA = """
CREATE TABLE IF NOT EXISTS staff_accounts (
    id INTEGER PRIMARY KEY,
    username TEXT NOT NULL UNIQUE,
    salt BLOB NOT NULL,
    password_hash BLOB NOT NULL,
    is_admin INTEGER NOT NULL DEFAULT 0,
    role TEXT NOT NULL DEFAULT 'manager',
    full_name TEXT NOT NULL DEFAULT '',
    email TEXT NOT NULL DEFAULT '',
    is_active INTEGER NOT NULL DEFAULT 1,
    must_change_password INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    last_login_at TEXT NOT NULL DEFAULT ''
);
CREATE TABLE IF NOT EXISTS staff_client_access (
    staff_id INTEGER NOT NULL REFERENCES staff_accounts(id) ON DELETE CASCADE,
    client_id INTEGER NOT NULL REFERENCES clients(id) ON DELETE CASCADE,
    PRIMARY KEY(staff_id, client_id)
);
CREATE TABLE IF NOT EXISTS staff_sessions (
    token_hash BLOB PRIMARY KEY,
    staff_id INTEGER NOT NULL REFERENCES staff_accounts(id) ON DELETE CASCADE,
    expires_at INTEGER NOT NULL,
    last_seen_at INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS staff_session_expiry ON staff_sessions(expires_at);
CREATE TABLE IF NOT EXISTS login_limits (
    peer TEXT PRIMARY KEY,
    attempts INTEGER NOT NULL,
    expires_at INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS login_limit_expiry ON login_limits(expires_at);
"""

router = APIRouter()


@dataclass(frozen=True)
class Staff:
    id: int
    username: str
    client_ids: frozenset[int]
    is_admin: bool = False
    role: str = "manager"
    full_name: str = ""
    email: str = ""
    is_active: bool = True
    must_change_password: bool = False

    def has_permission(self, permission: str) -> bool:
        if not self.is_active:
            return False
        effective_role = "admin" if self.is_admin else self.role
        return permission in ROLE_PERMISSIONS.get(effective_role, frozenset())


def init_auth():
    with connect() as db:
        db.executescript(SCHEMA)
        db.execute("BEGIN IMMEDIATE")
        cols = {row["name"] for row in db.execute("PRAGMA table_info(staff_accounts)")}
        for col, ddl in (
            ("is_admin", "is_admin INTEGER NOT NULL DEFAULT 0"),
            ("role", "role TEXT NOT NULL DEFAULT 'manager'"),
            ("full_name", "full_name TEXT NOT NULL DEFAULT ''"),
            ("email", "email TEXT NOT NULL DEFAULT ''"),
            ("is_active", "is_active INTEGER NOT NULL DEFAULT 1"),
            ("must_change_password", "must_change_password INTEGER NOT NULL DEFAULT 0"),
            ("created_at", "created_at TEXT NOT NULL DEFAULT ''"),
            ("last_login_at", "last_login_at TEXT NOT NULL DEFAULT ''"),
        ):
            if col not in cols:
                db.execute(f"ALTER TABLE staff_accounts ADD COLUMN {ddl}")
        db.execute("UPDATE staff_accounts SET role='admin' WHERE is_admin=1 AND role<>'admin'")
        sess_cols = {row["name"] for row in db.execute("PRAGMA table_info(staff_sessions)")}
        if "last_seen_at" not in sess_cols:
            db.execute("ALTER TABLE staff_sessions ADD COLUMN last_seen_at INTEGER NOT NULL DEFAULT 0")


def _password_hash(password, salt):
    return hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, PBKDF2_ROUNDS)


def check_admin_change(db, staff_id, is_admin, is_active=True):
    if (not is_admin or not is_active) and db.execute(
        """SELECT 1 FROM staff_accounts WHERE id=? AND is_admin=1 AND is_active=1
           AND NOT EXISTS (SELECT 1 FROM staff_accounts WHERE id<>? AND is_admin=1 AND is_active=1)""",
        (staff_id, staff_id),
    ).fetchone():
        raise ValueError("Assign another active administrator before removing or deactivating the last administrator.")


def upsert_staff(username, password, client_ids, *, replace=False, is_admin=None,
                 role=None, full_name=None, email=None, is_active=None,
                 must_change_password=None, actor=None, require_existing=False):
    username = username.strip().lower()
    if not USERNAME.fullmatch(username):
        raise ValueError("Use a username with 3-64 letters, digits, periods, hyphens or underscores.")
    if password is not None and not 12 <= len(password) <= 256:
        raise ValueError("Use a password of 12-256 characters.")
    if role is not None and role not in ROLES:
        raise ValueError(f"Role must be one of: {', '.join(ROLES)}.")
    if role is not None and is_admin is not None and (role == "admin") != bool(is_admin):
        raise ValueError("The administrator flag must agree with the selected role.")
    client_ids = sorted(set(client_ids))
    if not client_ids:
        raise ValueError("Assign at least one client.")
    if password is not None:
        salt = secrets.token_bytes(16)
        password_hash = _password_hash(password, salt)

    with connect() as db:
        db.execute("BEGIN IMMEDIATE")
        known_clients = {row["id"] for row in db.execute("SELECT id FROM clients")}
        if not set(client_ids) <= known_clients:
            raise ValueError("Assign only existing client IDs.")
        existing = db.execute(
            "SELECT id,is_admin,role,full_name,email,is_active,must_change_password FROM staff_accounts WHERE username=?",
            (username,),
        ).fetchone()
        if existing is None:
            if require_existing:
                raise ValueError("This staff account no longer exists. Refresh the Admin page.")
            if password is None:
                raise ValueError("A password is required for a new staff account.")
            resolved_role = role or ("admin" if is_admin else "manager")
            admin_flag = resolved_role == "admin" if is_admin is None else bool(is_admin)
            if admin_flag:
                resolved_role = "admin"
            active_flag = True if is_active is None else bool(is_active)
            force_pw = bool(must_change_password) if must_change_password is not None else False
            clean_name = (full_name or "").strip()[:120]
            clean_email = (email or "").strip()[:160]
            staff_id = db.execute(
                """INSERT INTO staff_accounts(
                       username,salt,password_hash,is_admin,role,full_name,email,is_active,must_change_password
                   ) VALUES (?,?,?,?,?,?,?,?,?)""",
                (username, salt, password_hash, admin_flag, resolved_role, clean_name, clean_email,
                 int(active_flag), int(force_pw)),
            ).lastrowid
        else:
            if not replace:
                raise ValueError("This staff username already exists. Use its existing account form to make changes.")
            staff_id = existing["id"]
            if role is not None:
                resolved_role = role
                admin_flag = resolved_role == "admin" if is_admin is None else bool(is_admin)
            elif is_admin is not None:
                admin_flag = bool(is_admin)
                resolved_role = "admin" if admin_flag else (
                    "manager" if existing["role"] == "admin" else existing["role"]
                )
            else:
                resolved_role = existing["role"] or ("admin" if existing["is_admin"] else "manager")
                admin_flag = bool(existing["is_admin"])
            active_flag = bool(existing["is_active"]) if is_active is None else bool(is_active)
            force_pw = bool(existing["must_change_password"]) if must_change_password is None else bool(must_change_password)
            clean_name = existing["full_name"] if full_name is None else full_name.strip()[:120]
            clean_email = existing["email"] if email is None else email.strip()[:160]
            check_admin_change(db, staff_id, admin_flag, active_flag)
            if password is None:
                db.execute(
                    """UPDATE staff_accounts
                       SET is_admin=?, role=?, full_name=?, email=?, is_active=?, must_change_password=?
                       WHERE id=?""",
                    (admin_flag, resolved_role, clean_name, clean_email, int(active_flag), int(force_pw), staff_id),
                )
            else:
                db.execute(
                    """UPDATE staff_accounts
                       SET salt=?, password_hash=?, is_admin=?, role=?, full_name=?, email=?, is_active=?, must_change_password=?
                       WHERE id=?""",
                    (salt, password_hash, admin_flag, resolved_role, clean_name, clean_email,
                     int(active_flag), int(force_pw), staff_id),
                )
                db.execute("DELETE FROM staff_sessions WHERE staff_id=?", (staff_id,))
            if not active_flag:
                db.execute("DELETE FROM staff_sessions WHERE staff_id=?", (staff_id,))
            db.execute("DELETE FROM staff_client_access WHERE staff_id=?", (staff_id,))
        db.executemany(
            "INSERT INTO staff_client_access(staff_id,client_id) VALUES (?,?)",
            [(staff_id, client_id) for client_id in client_ids],
        )
        if actor is not None:
            write_admin_audit(db, actor, "staff_saved", {
                "username": username,
                "role": resolved_role,
                "is_admin": admin_flag,
                "is_active": active_flag,
                "client_ids": client_ids,
                "password_changed": password is not None,
                "must_change_password": force_pw,
            })
    return staff_id


def revoke_staff_sessions(staff_id: int, *, actor: str | None = None) -> int:
    with connect() as db:
        db.execute("BEGIN IMMEDIATE")
        row = db.execute("SELECT username FROM staff_accounts WHERE id=?", (staff_id,)).fetchone()
        if row is None:
            raise ValueError("Staff account not found.")
        deleted = db.execute("DELETE FROM staff_sessions WHERE staff_id=?", (staff_id,)).rowcount
        if actor is not None:
            write_admin_audit(db, actor, "sessions_revoked", {"username": row["username"], "count": deleted})
    return deleted


def _token_hash(token):
    return hashlib.sha256(token.encode("ascii")).digest()


def _active_staff(token):
    if not token or not COOKIE_TOKEN.fullmatch(token):
        return None
    now = int(time.time())
    token_hash = _token_hash(token)
    with connect() as db:
        rows = db.execute(
            """SELECT a.id,a.username,a.is_admin,a.role,a.full_name,a.email,a.is_active,a.must_change_password,
                      s.last_seen_at,c.client_id
               FROM staff_sessions AS s
               JOIN staff_accounts AS a ON a.id=s.staff_id
               JOIN staff_client_access AS c ON c.staff_id=a.id
               WHERE s.token_hash=? AND s.expires_at>? AND a.is_active=1""",
            (token_hash, now),
        ).fetchall()
        if not rows:
            return None
        last_seen = rows[0]["last_seen_at"] or 0
        if last_seen and last_seen <= now - IDLE_SECONDS:
            db.execute("DELETE FROM staff_sessions WHERE token_hash=?", (token_hash,))
            return None
        db.execute("UPDATE staff_sessions SET last_seen_at=? WHERE token_hash=?", (now, token_hash))
    return Staff(
        rows[0]["id"], rows[0]["username"],
        frozenset(row["client_id"] for row in rows),
        bool(rows[0]["is_admin"]),
        rows[0]["role"] or ("admin" if rows[0]["is_admin"] else "manager"),
        rows[0]["full_name"] or "",
        rows[0]["email"] or "",
        bool(rows[0]["is_active"]),
        bool(rows[0]["must_change_password"]),
    )


def require_staff(request):
    staff = getattr(request.state, "staff", None)
    if staff is None or not staff.is_active:
        raise HTTPException(401, "Sign in to continue.")
    return staff


def require_permission(request, permission: str):
    staff = require_staff(request)
    if not staff.has_permission(permission):
        raise HTTPException(403, "You do not have permission to perform this action.")
    return staff


def require_admin(request):
    return require_permission(request, "staff.manage")


def require_client(request, client_id):
    staff = require_staff(request)
    if client_id not in staff.client_ids:
        raise HTTPException(404, "Client not found.")
    return staff


def audit_actor(request):
    return require_staff(request).username


def _matches_token(submitted, expected):
    return (isinstance(submitted, str) and isinstance(expected, str)
            and submitted.isascii() and expected.isascii() and hmac.compare_digest(submitted, expected))


def require_csrf(request, submitted=None):
    submitted = request.headers.get("X-CSRF-Token", submitted)
    if not _matches_token(submitted, getattr(request.state, "csrf_token", None)):
        raise HTTPException(403, "This form has expired. Reload it and try again.")


def _cookie_name(request: Request, base_name: str) -> str:
    # Cookies are shared by all ports on a hostname. Isolate local app instances.
    port = request.url.port
    return f"{base_name}_p{port}" if port is not None else base_name


def install_auth(app):
    @app.middleware("http")
    async def staff_session(request, call_next):
        token = request.cookies.get(_cookie_name(request, COOKIE))
        staff = await run_in_threadpool(_active_staff, token)
        request.state.staff = staff
        request.state.csrf_token = (
            hashlib.sha256(("csrf:" + token).encode("ascii")).hexdigest() if staff else None
        )
        if staff is None and request.url.path not in {"/login", "/health"}:
            response = RedirectResponse(request.url_for("login_page"), status_code=303)
        elif staff is not None and staff.must_change_password and request.url.path not in {"/profile", "/logout", "/health", "/login"}:
            response = RedirectResponse(request.url_for("profile_page").include_query_params(force="1"), status_code=303)
        else:
            response = await call_next(request)
        response.headers["Cache-Control"] = "no-store"
        return response

    app.include_router(router)


def _set_cookie(response, request, key, value, max_age, *, same_site="lax"):
    response.set_cookie(_cookie_name(request, key), value, max_age=max_age, httponly=True, samesite=same_site,
                        secure=request.url.scheme == "https", path="/")


def _render_login(request, message=None, status=200):
    existing_token = request.cookies.get(_cookie_name(request, LOGIN_CSRF_COOKIE), "")
    reuse_token = bool(COOKIE_TOKEN.fullmatch(existing_token))
    token = existing_token if reuse_token else secrets.token_urlsafe(32)
    response = request.app.state.templates.TemplateResponse(
        request=request, name="login.html", status_code=status,
        context={"login_csrf": token, "message": message},
    )
    if not reuse_token:
        _set_cookie(response, request, LOGIN_CSRF_COOKIE, token, LOGIN_CSRF_SECONDS, same_site="strict")
    return response


def _take_login_attempt(peer, now):
    with connect() as db:
        db.execute("BEGIN IMMEDIATE")
        db.execute("DELETE FROM login_limits WHERE expires_at<=?", (now,))
        row = db.execute("SELECT attempts FROM login_limits WHERE peer=?", (peer,)).fetchone()
        if row is not None and row["attempts"] >= MAX_LOGIN_ATTEMPTS:
            return False
        db.execute(
            """INSERT INTO login_limits(peer, attempts, expires_at) VALUES (?,1,?)
               ON CONFLICT(peer) DO UPDATE SET attempts=login_limits.attempts+1""",
            (peer, now + LOGIN_WINDOW),
        )
    return True


@router.get("/login", response_class=HTMLResponse)
def login_page(request: Request):
    if request.state.staff:
        return RedirectResponse(request.url_for("dashboard"), status_code=303)
    return _render_login(request)


@router.post("/login", response_class=HTMLResponse)
def login(request: Request, username: str = Form(), password: str = Form(), csrf_token: str = Form("")):
    if not _matches_token(csrf_token, request.cookies.get(_cookie_name(request, LOGIN_CSRF_COOKIE))):
        return _render_login(request, "This sign-in form has expired. Try again.", 403)
    now = int(time.time())
    peer = request.client.host if request.client else "unknown"
    if not _take_login_attempt(peer, now):
        response = _render_login(request, "Too many sign-in attempts. Try again in a few minutes.", 429)
        response.headers["Retry-After"] = str(LOGIN_WINDOW)
        return response
    username = username.strip().lower()
    with connect() as db:
        account = db.execute(
            "SELECT id,salt,password_hash,is_active,must_change_password FROM staff_accounts WHERE username=?",
            (username,),
        ).fetchone() if USERNAME.fullmatch(username) else None

    if len(password) > 256:
        with connect() as db:
            write_admin_audit(db, username or "unknown", "login_failed", {"peer": peer, "reason": "invalid_credentials"})
        return _render_login(request, "The username or password was incorrect.", 401)
    candidate = _password_hash(password, account["salt"] if account else DUMMY_SALT)
    if account is None or not hmac.compare_digest(candidate, account["password_hash"]) or not account["is_active"]:
        with connect() as db:
            write_admin_audit(db, username or "unknown", "login_failed", {"peer": peer, "reason": "invalid_credentials"})
        return _render_login(request, "The username or password was incorrect.", 401)

    token = secrets.token_urlsafe(32)
    with connect() as db:
        db.execute("BEGIN IMMEDIATE")
        current = db.execute(
            "SELECT salt,is_active,must_change_password FROM staff_accounts WHERE id=?", (account["id"],),
        ).fetchone()
        if current is None or current["salt"] != account["salt"] or not current["is_active"]:
            return _render_login(request, "The username or password was incorrect.", 401)
        db.execute("DELETE FROM staff_sessions WHERE expires_at<=?", (now,))
        existing_token = request.cookies.get(_cookie_name(request, COOKIE))
        if existing_token and COOKIE_TOKEN.fullmatch(existing_token):
            db.execute("DELETE FROM staff_sessions WHERE token_hash=?", (_token_hash(existing_token),))
        db.execute(
            "INSERT INTO staff_sessions(token_hash,staff_id,expires_at,last_seen_at) VALUES (?,?,?,?)",
            (_token_hash(token), account["id"], now + SESSION_SECONDS, now),
        )
        db.execute("UPDATE staff_accounts SET last_login_at=CURRENT_TIMESTAMP WHERE id=?", (account["id"],))
        db.execute("DELETE FROM login_limits WHERE peer=?", (peer,))
        write_admin_audit(db, username, "login_succeeded", {"username": username})

    target = (
        request.url_for("profile_page").include_query_params(force="1")
        if current["must_change_password"]
        else request.url_for("dashboard")
    )
    response = RedirectResponse(target, status_code=303)
    _set_cookie(response, request, COOKIE, token, SESSION_SECONDS)
    response.delete_cookie(_cookie_name(request, LOGIN_CSRF_COOKIE))
    return response


@router.get("/profile", response_class=HTMLResponse)
def profile_page(request: Request, message: str | None = None, error: str | None = None, status_code: int = 200):
    staff = require_staff(request)
    with connect() as db:
        clients = [
            row["name"] for row in db.execute("SELECT id, name FROM clients ORDER BY id")
            if row["id"] in staff.client_ids
        ]
    force = request.query_params.get("force") == "1" or staff.must_change_password
    return request.app.state.templates.TemplateResponse(
        request=request, name="profile.html", status_code=status_code,
        context={
            "staff": staff,
            "role_label": ROLE_LABELS.get("admin" if staff.is_admin else staff.role, staff.role),
            "clients": clients,
            "force": force,
            "message": message or ("Password updated." if request.query_params.get("saved") == "1" else None),
            "error": error,
        },
    )


@router.post("/profile", response_class=HTMLResponse)
def change_own_password(
    request: Request,
    current_password: str = Form(""),
    new_password: str = Form(""),
    confirm_password: str = Form(""),
    csrf_token: str = Form(""),
):
    staff = require_staff(request)
    require_csrf(request, csrf_token)
    if not 12 <= len(new_password) <= 256:
        return profile_page(request, error="New password must be 12–256 characters.", status_code=422)
    if new_password != confirm_password:
        return profile_page(request, error="New password and confirmation do not match.", status_code=422)
    if len(current_password) > 256:
        return profile_page(request, error="Current password is incorrect.", status_code=422)
    with connect() as db:
        account = db.execute("SELECT salt,password_hash FROM staff_accounts WHERE id=?", (staff.id,)).fetchone()
        if account is None or not hmac.compare_digest(_password_hash(current_password, account["salt"]), account["password_hash"]):
            return profile_page(request, error="Current password is incorrect.", status_code=422)
        if hmac.compare_digest(_password_hash(new_password, account["salt"]), account["password_hash"]):
            return profile_page(request, error="Choose a new password different from your current password.", status_code=422)
        salt = secrets.token_bytes(16)
        pw_hash = _password_hash(new_password, salt)
        db.execute("BEGIN IMMEDIATE")
        changed = db.execute(
            """UPDATE staff_accounts SET salt=?, password_hash=?, must_change_password=0
               WHERE id=? AND salt=? AND is_active=1""",
            (salt, pw_hash, staff.id, account["salt"]),
        ).rowcount
        if not changed:
            return profile_page(request, error="The account changed. Sign in again and retry.", status_code=409)
        token = request.cookies.get(_cookie_name(request, COOKIE))
        if token and COOKIE_TOKEN.fullmatch(token):
            db.execute("DELETE FROM staff_sessions WHERE staff_id=? AND token_hash<>?", (staff.id, _token_hash(token)))
        else:
            db.execute("DELETE FROM staff_sessions WHERE staff_id=?", (staff.id,))
        write_admin_audit(db, staff.username, "password_changed", {"username": staff.username})
    return RedirectResponse(request.url_for("profile_page").include_query_params(saved="1"), status_code=303)


@router.post("/logout")
def logout(request: Request, csrf_token: str = Form("")):
    require_csrf(request, csrf_token)
    token = request.cookies[_cookie_name(request, COOKIE)]
    with connect() as db:
        db.execute("DELETE FROM staff_sessions WHERE token_hash=?", (_token_hash(token),))
    response = RedirectResponse(request.url_for("login_page"), status_code=303)
    response.delete_cookie(_cookie_name(request, COOKIE))
    return response

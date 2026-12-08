"""FastAPI application: REST API, WebSockets and the static web UI."""
from __future__ import annotations

import asyncio
import configparser
import datetime as dt
import hashlib
import io
import json
import logging
import os
import hmac
import re
import secrets
import smtplib
import sqlite3
import ssl
import time
import zipfile
from collections import defaultdict
from contextlib import asynccontextmanager
from email.message import EmailMessage
from typing import Any

from fastapi import (Depends, FastAPI, File, Form, HTTPException, Request, Response,
                     UploadFile, WebSocket, WebSocketDisconnect)
from fastapi.responses import FileResponse, JSONResponse, PlainTextResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from . import __version__
from .auth import SESSION_COOKIE, Authenticator, hash_password, new_token, token_hash, verify_password
from .config import BOARDS, Settings, load_settings
from .db import DB
from .experiments import ACTIVE, ExperimentManager, SpecError, parse_time
from .firmware import inspect_image
from .hub import EventBus, GatewayHub, LogStore, Subscriber
from .ops import ACTIONS, AccessError, Ops

log = logging.getLogger("tischlab")
SHA_RE = re.compile(r"^[0-9a-f]{64}$")
ID_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,31}$")


DAY_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


def log_retention_days() -> int:
    cp = configparser.ConfigParser()
    cp.read(os.environ.get("TISCHLAB_CONFIG", "/etc/tischlab/central.ini"))
    try:
        return max(0, int(cp.get("logs", "retention_days", fallback="0")))
    except ValueError:
        return 0


class ArchivingLogStore(LogStore):
    """LogStore that also keeps EVERY serial line of EVERY node on disk, always, whether or not the node is reserved,
    a page is open, or the node is later powered off:  <data_dir>/log-archive/node-NNN/YYYY-MM-DD.log
    Line format (same as the per-experiment logs):  <unix time>\t<text>"""

    def __init__(self, ring_size: int, bus: EventBus, root: str):
        super().__init__(ring_size, bus)
        self.root = root
        self.afiles: dict[int, tuple[str, Any]] = {}      # node -> (day, open file)
        self.warned = False

    @staticmethod
    def day_of(ts: float) -> str:
        return time.strftime("%Y-%m-%d", time.localtime(ts))

    def path(self, node: int, day: str) -> str:
        return os.path.join(self.root, f"node-{node:03d}", f"{day}.log")

    def ingest(self, lines: list) -> None:
        super().ingest(lines)
        by: dict[tuple[int, str], list] = defaultdict(list)
        for item in lines:
            try:
                node, ts, text = int(item[0]), float(item[1]), str(item[2])
            except (ValueError, TypeError, IndexError):
                continue
            by[(node, self.day_of(ts))].append((ts, text.replace("\r", " ").replace("\n", " ")))
        for (node, day), items in sorted(by.items()):
            try:
                cur = self.afiles.get(node)
                if not cur or cur[0] != day:
                    if cur:
                        cur[1].close()
                    os.makedirs(os.path.dirname(self.path(node, day)), exist_ok=True)
                    cur = self.afiles[node] = (day, open(self.path(node, day), "a", encoding="utf-8"))
                cur[1].write("".join(f"{ts:.6f}\t{text}\n" for ts, text in items))
                cur[1].flush()
            except OSError as e:                       # a full disk must never stop live logging
                if not self.warned:
                    self.warned = True
                    logging.getLogger("tischlab").error("log archive write failed: %s", e)

    def close_all(self) -> None:
        super().close_all()
        for _, f in self.afiles.values():
            try:
                f.close()
            except OSError:
                pass
        self.afiles.clear()

    def prune(self, keep_days: int) -> int:
        if keep_days <= 0 or not os.path.isdir(self.root):
            return 0
        limit = self.day_of(time.time() - keep_days * 86400)
        n = 0
        for d in os.listdir(self.root):
            full = os.path.join(self.root, d)
            for fn in os.listdir(full) if os.path.isdir(full) else []:
                if fn.endswith(".log") and fn[:-4] < limit:
                    os.remove(os.path.join(full, fn)); n += 1
        return n


class Services:
    def __init__(self, settings: Settings):
        self.settings = settings
        self.db = DB(settings.db_path)
        self.auth = Authenticator(self.db, settings)
        self.bus = EventBus()
        self.logs = ArchivingLogStore(settings.log_ring, self.bus, settings.dir("log-archive"))
        self.hub = GatewayHub(self.db, self.bus, self.logs)
        self.ops = Ops(self.db, self.hub, self.bus, settings)
        self.exps = ExperimentManager(self.db, self.ops, self.logs, self.bus, self.hub, settings)

    def seed_admin(self) -> None:
        if self.db.one("SELECT id FROM users LIMIT 1"):
            return
        pw = self.settings.admin_password or secrets.token_urlsafe(12)
        self.db.x("INSERT INTO users(username, pw_hash, role, full_name, created_at) "
                  "VALUES ('admin', ?, 'admin', 'Testbed administrator', ?)", hash_password(pw),
                  time.time())
        if not self.settings.admin_password:
            p = os.path.join(self.settings.data_dir, "initial-admin-password.txt")
            with open(os.open(p, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w") as f:
                f.write(pw + "\n")
            log.warning("created user 'admin'; initial password stored in %s", p)


# ----------------------------------------------------------------------------- models
class LoginIn(BaseModel):
    username: str
    password: str


EMAIL_RE = r"^[^@\s]+@[^@\s]+\.[^@\s]{2,}$"


class RegisterIn(BaseModel):
    username: str = Field(pattern=r"^[A-Za-z0-9_.-]{2,32}$")
    password: str = Field(min_length=8, max_length=200)
    code: str = Field("", max_length=200)
    full_name: str = Field("", max_length=100)
    email: str = Field(pattern=EMAIL_RE, max_length=200)


class ForgotIn(BaseModel):
    identifier: str = Field(min_length=2, max_length=200)


class ResetIn(BaseModel):
    token: str = Field(min_length=20, max_length=200)
    password: str = Field(min_length=8, max_length=200)


class EmailIn(BaseModel):
    email: str = Field(pattern=EMAIL_RE, max_length=200)
    password: str


class PasswordIn(BaseModel):
    old_password: str
    new_password: str = Field(min_length=8)


class UserIn(BaseModel):
    username: str = Field(pattern=r"^[A-Za-z0-9_.-]{2,32}$")
    password: str = Field(min_length=8)
    role: str = Field("researcher", pattern="^(admin|researcher)$")
    full_name: str = ""
    email: str = ""


class UserPatch(BaseModel):
    role: str | None = Field(None, pattern="^(admin|researcher)$")
    active: bool | None = None
    password: str | None = Field(None, min_length=8)
    full_name: str | None = None
    email: str | None = None


class TokenIn(BaseModel):
    name: str = Field("api", max_length=64)
    days: float | None = Field(None, gt=0, le=3650)


class GatewayIn(BaseModel):
    id: str
    name: str = ""
    location: str = ""


class NodeIn(BaseModel):
    id: int = Field(ge=1, le=65535)
    gateway_id: str
    probe_serial: str = Field(min_length=1, max_length=32)
    board: str
    label: str = ""
    x: float | None = None
    y: float | None = None
    z: float | None = None
    notes: str = ""


class NodePatch(BaseModel):
    board: str | None = None
    label: str | None = None
    x: float | None = None
    y: float | None = None
    z: float | None = None
    notes: str | None = None
    enabled: bool | None = None
    eui64: str | None = Field(None, pattern=r"^([0-9a-f]{16})?$")


class ActionIn(BaseModel):
    action: str
    nodes: list[int] = Field(min_length=1, max_length=256)
    args: dict[str, Any] = {}


class DeployIn(BaseModel):
    assignments: dict[int, int] = Field(min_length=1)
    verify: bool = True
    reset: bool = True
    erase_all: bool = False


class ReservationIn(BaseModel):
    nodes: list[int] = Field(min_length=1)
    start: float | str | None = None
    end: float | str | None = None
    duration_minutes: float | None = Field(None, gt=0)
    purpose: str = ""
    user_id: int | None = None


class FirmwarePatch(BaseModel):
    name: str | None = None
    description: str | None = None
    public: bool | None = None


def mail_settings() -> dict:
    """Optional [mail] section of central.ini; password-reset e-mails are sent only when it is filled in."""
    cp = configparser.ConfigParser()
    cp.read(os.environ.get("TISCHLAB_CONFIG", "/etc/tischlab/central.ini"))
    m = cp["mail"] if cp.has_section("mail") else {}
    return {"host": m.get("smtp_host", ""), "port": int(m.get("smtp_port", 587) or 587),
            "user": m.get("smtp_user", ""), "password": m.get("smtp_password", ""),
            "from": m.get("from_addr", "") or m.get("smtp_user", ""),
            "security": m.get("security", "starttls").lower(),
            "public_url": m.get("public_url", "").rstrip("/")}


def send_mail(to: str, subject: str, body: str) -> None:
    c = mail_settings()
    msg = EmailMessage()
    msg["From"], msg["To"], msg["Subject"] = c["from"], to, subject
    msg.set_content(body)
    if c["security"] == "ssl":
        srv = smtplib.SMTP_SSL(c["host"], c["port"], timeout=20, context=ssl.create_default_context())
    else:
        srv = smtplib.SMTP(c["host"], c["port"], timeout=20)
    with srv:
        if c["security"] == "starttls":
            srv.starttls(context=ssl.create_default_context())
        if c["user"]:
            srv.login(c["user"], c["password"])
        srv.send_message(msg)


def public_user(u: dict) -> dict:
    return {k: u.get(k) for k in ("id", "username", "role", "full_name", "email", "active",
                                  "created_at")}


def fw_public(f: dict, full: bool = False) -> dict:
    meta = json.loads(f.get("meta_json") or "{}")
    out = {k: f[k] for k in ("id", "name", "filename", "sha256", "size", "format", "family",
                             "description", "owner_id", "public", "created_at")}
    insp = meta.get("inspection", {})
    out["warnings"] = insp.get("warnings", [])
    out["errors"] = insp.get("errors", [])
    out["boards"] = [b for b, v in BOARDS.items() if v["family"] == f["family"]]
    if full:
        out["meta"] = meta
    return out


# ------------------------------------------------------------------------------- app
def create_app(settings: Settings | None = None) -> FastAPI:
    settings = settings or load_settings()
    S = Services(settings)

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        S.db.x("CREATE TABLE IF NOT EXISTS password_resets (id INTEGER PRIMARY KEY, "
               "user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE, "
               "token_hash TEXT NOT NULL UNIQUE, expires_at REAL NOT NULL, used INTEGER NOT NULL DEFAULT 0, "
               "created_at REAL NOT NULL)")
        S.seed_admin()
        S.exps.recover_after_restart()
        async def janitor():
            while True:
                try:
                    S.logs.prune(log_retention_days())
                except Exception as e:  # noqa: BLE001
                    logging.getLogger("tischlab").warning("log prune failed: %s", e)
                await asyncio.sleep(6 * 3600)

        tasks = [asyncio.ensure_future(janitor()), asyncio.ensure_future(S.exps.scheduler()),
                 asyncio.ensure_future(S.hub.keepalive(settings.gateway_idle_timeout))]
        yield
        for t in tasks:
            t.cancel()
        S.logs.close_all()

    app = FastAPI(title="TiSCHLab 6TiSCH testbed API", version=__version__, lifespan=lifespan,
                  docs_url="/api/docs", redoc_url=None, openapi_url="/api/openapi.json")
    app.state.S = S

    @app.middleware("http")
    async def security_headers(request: Request, call_next):
        resp = await call_next(request)
        resp.headers.setdefault("X-Content-Type-Options", "nosniff")
        resp.headers.setdefault("X-Frame-Options", "DENY")
        resp.headers.setdefault("Referrer-Policy", "same-origin")
        if not request.url.path.startswith("/api/docs"):
            resp.headers.setdefault(
                "Content-Security-Policy",
                "default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; "
                "img-src 'self' data:; connect-src 'self' ws: wss:; frame-ancestors 'none'")
        return resp

    for exc_type, code in ((SpecError, 400), (AccessError, 403), (PermissionError, 403)):
        def make_handler(c):
            async def handler(request: Request, exc: Exception):
                return JSONResponse({"detail": str(exc)}, status_code=c)
            return handler
        app.add_exception_handler(exc_type, make_handler(code))

    async def user_dep(request: Request) -> dict:
        return S.auth.request_user(request)

    async def admin_dep(user: dict = Depends(user_dep)) -> dict:
        if user["role"] != "admin":
            raise HTTPException(403, "administrator role required")
        return user

    def bad(e: Exception):
        raise HTTPException(400, str(e))

    # --------------------------------------------------------------------- auth
    @app.post("/api/auth/login", tags=["auth"])
    async def login(body: LoginIn, request: Request, response: Response):
        key = request.client.host if request.client else "?"
        if S.auth.limiter.blocked(key):
            raise HTTPException(429, "too many failed logins; wait 5 minutes")
        u = S.db.one("SELECT * FROM users WHERE username=?", body.username)
        if not u or not u["active"] or not verify_password(body.password, u["pw_hash"]):
            S.auth.limiter.failed(key)
            raise HTTPException(401, "invalid username or password")
        S.auth.limiter.reset(key)
        token = S.auth.issue(u["id"], "session", ttl_hours=settings.session_hours)
        response.set_cookie(SESSION_COOKIE, token, httponly=True, samesite="strict",
                            secure=settings.cookie_secure, max_age=int(settings.session_hours * 3600),
                            path="/")
        S.db.event("auth", f"{u['username']} logged in", user_id=u["id"])
        return {"token": token, "user": public_user(u)}

    @app.get("/api/auth/options", tags=["auth"])
    async def auth_options():
        return {"registration": bool(settings.registration_open or settings.registration_code),
                "needs_code": bool(settings.registration_code) and not settings.registration_open}

    @app.post("/api/auth/register", tags=["auth"])
    async def register(body: RegisterIn, request: Request, response: Response):
        """Self-service sign-up. Needs the lab code; always creates a researcher, never an admin."""
        if not (settings.registration_open or settings.registration_code):
            raise HTTPException(403, "creating accounts yourself is switched off; ask an administrator")
        key = "register:" + (request.client.host if request.client else "?")
        if S.auth.limiter.blocked(key):
            raise HTTPException(429, "too many attempts; wait 5 minutes")
        S.auth.limiter.failed(key)   # every attempt counts, so one address cannot mass-create accounts
        if not settings.registration_open and not hmac.compare_digest(body.code.encode(), settings.registration_code.encode()):
            raise HTTPException(403, "wrong lab code")
        if S.db.one("SELECT id FROM users WHERE lower(username)=lower(?)", body.username):
            raise HTTPException(409, "that user name is taken")
        if S.db.one("SELECT id FROM users WHERE lower(email)=lower(?)", body.email.strip()):
            raise HTTPException(409, "that e-mail address already has an account")
        uid = S.db.x("INSERT INTO users(username, pw_hash, role, full_name, email, created_at) "
                     "VALUES (?,?,?,?,?,?)", body.username, hash_password(body.password), "researcher",
                     body.full_name.strip(), body.email.strip(), time.time())
        u = S.db.one("SELECT * FROM users WHERE id=?", uid)
        S.db.event("auth", f"{u['username']} created an account", user_id=uid)
        token = S.auth.issue(uid, "session", ttl_hours=settings.session_hours)
        response.set_cookie(SESSION_COOKIE, token, httponly=True, samesite="strict",
                            secure=settings.cookie_secure, max_age=int(settings.session_hours * 3600),
                            path="/")
        return {"token": token, "user": public_user(u)}

    @app.post("/api/auth/logout", tags=["auth"])
    async def logout(request: Request, response: Response, user: dict = Depends(user_dep)):
        token = S.auth._bearer(request.headers) or request.cookies.get(SESSION_COOKIE, "")
        S.auth.revoke(token)
        response.delete_cookie(SESSION_COOKIE, path="/")
        return {"ok": True}

    @app.get("/api/auth/me", tags=["auth"])
    async def me(user: dict = Depends(user_dep)):
        return public_user(user)

    @app.post("/api/auth/password", tags=["auth"])
    async def change_password(body: PasswordIn, user: dict = Depends(user_dep)):
        row = S.db.one("SELECT pw_hash FROM users WHERE id=?", user["id"])
        if not verify_password(body.old_password, row["pw_hash"]):
            raise HTTPException(400, "current password is wrong")
        S.db.x("UPDATE users SET pw_hash=? WHERE id=?", hash_password(body.new_password), user["id"])
        return {"ok": True}

    # ----------------------------------------------------------------- API tokens
    @app.get("/api/tokens", tags=["auth"])
    async def tokens(user: dict = Depends(user_dep)):
        return S.db.q("SELECT id, name, created_at, expires_at, last_used FROM tokens "
                      "WHERE user_id=? AND kind='api' ORDER BY id", user["id"])

    @app.post("/api/tokens", tags=["auth"])
    async def create_token(body: TokenIn, user: dict = Depends(user_dep)):
        tok = S.auth.issue(user["id"], "api", body.name, ttl_hours=body.days * 24 if body.days else None)
        return {"token": tok, "note": "store this token now; it is not shown again"}

    @app.delete("/api/tokens/{tid}", tags=["auth"])
    async def delete_token(tid: int, user: dict = Depends(user_dep)):
        S.db.x("DELETE FROM tokens WHERE id=? AND user_id=? AND kind='api'", tid, user["id"])
        return {"ok": True}

    # ----------------------------------------------------------------------- users
    @app.get("/api/users", tags=["admin"])
    async def users(user: dict = Depends(user_dep)):
        rows = S.db.q("SELECT * FROM users ORDER BY username")
        if user["role"] != "admin":
            return [{"id": r["id"], "username": r["username"], "full_name": r["full_name"]} for r in rows]
        return [public_user(r) for r in rows]

    @app.post("/api/users", tags=["admin"])
    async def create_user(body: UserIn, admin: dict = Depends(admin_dep)):
        if S.db.one("SELECT id FROM users WHERE username=?", body.username):
            raise HTTPException(409, "username already exists")
        uid = S.db.x("INSERT INTO users(username, pw_hash, role, full_name, email, created_at) "
                     "VALUES (?,?,?,?,?,?)", body.username, hash_password(body.password), body.role,
                     body.full_name, body.email, time.time())
        S.db.event("admin", f"user {body.username} created", user_id=admin["id"])
        return public_user(S.db.one("SELECT * FROM users WHERE id=?", uid))

    @app.patch("/api/users/{uid}", tags=["admin"])
    async def patch_user(uid: int, body: UserPatch, admin: dict = Depends(admin_dep)):
        u = S.db.one("SELECT * FROM users WHERE id=?", uid)
        if not u:
            raise HTTPException(404, "no such user")
        if uid == admin["id"] and (body.active is False or body.role == "researcher"):
            raise HTTPException(400, "you cannot demote or disable your own account")
        for field in ("role", "full_name", "email"):
            v = getattr(body, field)
            if v is not None:
                S.db.x(f"UPDATE users SET {field}=? WHERE id=?", v, uid)
        if body.active is not None:
            S.db.x("UPDATE users SET active=? WHERE id=?", int(body.active), uid)
            if not body.active:
                S.db.x("DELETE FROM tokens WHERE user_id=?", uid)
        if body.password:
            S.db.x("UPDATE users SET pw_hash=? WHERE id=?", hash_password(body.password), uid)
            S.db.x("DELETE FROM tokens WHERE user_id=? AND kind='session'", uid)
        S.db.event("admin", f"user {u['username']} updated", user_id=admin["id"])
        return public_user(S.db.one("SELECT * FROM users WHERE id=?", uid))

    # ------------------------------------------------- forgotten password / e-mail / remove user
    def make_reset(uid: int, minutes: int) -> str:
        tok = secrets.token_urlsafe(32)
        S.db.x("DELETE FROM password_resets WHERE user_id=? OR expires_at<?", uid, time.time())
        S.db.x("INSERT INTO password_resets(user_id, token_hash, expires_at, created_at) VALUES (?,?,?,?)",
               uid, hashlib.sha256(tok.encode()).hexdigest(), time.time() + minutes * 60, time.time())
        return tok

    async def mail_reset(u: dict, tok: str, minutes: int) -> bool:
        base = mail_settings()["public_url"]
        if not (mail_settings()["host"] and base and u.get("email")):
            return False
        link = f"{base}/reset?token={tok}"
        text = (f"Hello {u.get('full_name') or u['username']},\n\nSomeone asked to reset the WiNDS Lab password for "
                f"user '{u['username']}'. Open this link within {minutes} minutes to choose a new password:\n\n{link}\n\n"
                "If you did not ask for this, ignore this e-mail; your password stays as it is.\n")
        try:
            await asyncio.to_thread(send_mail, u["email"], "WiNDS Lab password reset", text)
            return True
        except Exception as e:  # noqa: BLE001
            logging.getLogger("tischlab").warning("reset e-mail to user %s failed: %s", u["username"], e)
            return False

    @app.post("/api/auth/forgot", tags=["auth"])
    async def forgot(body: ForgotIn, request: Request):
        key = "forgot:" + (request.client.host if request.client else "?")
        if S.auth.limiter.blocked(key):
            raise HTTPException(429, "too many attempts; wait 5 minutes")
        S.auth.limiter.failed(key)
        ident = body.identifier.strip()
        u = S.db.one("SELECT * FROM users WHERE active=1 AND email<>'' AND "
                     "(lower(username)=lower(?) OR lower(email)=lower(?))", ident, ident)
        if u:
            tok = make_reset(u["id"], 30)
            sent = await mail_reset(u, tok, 30)
            S.db.event("auth", f"password reset requested for {u['username']} ({'e-mail sent' if sent else 'e-mail NOT sent: mail not configured'})", user_id=u["id"])
        # same answer whether or not the account exists
        return {"ok": True, "message": "If an account with that user name or e-mail exists, a reset link has been sent. "
                                       "If nothing arrives, ask a lab administrator for a reset link."}

    @app.post("/api/auth/reset", tags=["auth"])
    async def reset_password(body: ResetIn, request: Request):
        key = "reset:" + (request.client.host if request.client else "?")
        if S.auth.limiter.blocked(key):
            raise HTTPException(429, "too many attempts; wait 5 minutes")
        S.auth.limiter.failed(key)
        row = S.db.one("SELECT * FROM password_resets WHERE token_hash=? AND used=0 AND expires_at>?",
                       hashlib.sha256(body.token.encode()).hexdigest(), time.time())
        if not row:
            raise HTTPException(400, "this reset link is invalid or has expired; request a new one")
        S.db.x("UPDATE users SET pw_hash=? WHERE id=?", hash_password(body.password), row["user_id"])
        S.db.x("DELETE FROM password_resets WHERE user_id=?", row["user_id"])
        S.db.x("DELETE FROM tokens WHERE user_id=? AND kind='session'", row["user_id"])
        S.db.event("auth", "password reset through e-mail link", user_id=row["user_id"])
        return {"ok": True}

    @app.post("/api/auth/email", tags=["auth"])
    async def set_email(body: EmailIn, user: dict = Depends(user_dep)):
        row = S.db.one("SELECT pw_hash FROM users WHERE id=?", user["id"])
        if not verify_password(body.password, row["pw_hash"]):
            raise HTTPException(400, "password is wrong")
        if S.db.one("SELECT id FROM users WHERE lower(email)=lower(?) AND id<>?", body.email.strip(), user["id"]):
            raise HTTPException(409, "that e-mail address already has an account")
        S.db.x("UPDATE users SET email=? WHERE id=?", body.email.strip(), user["id"])
        return {"ok": True, "email": body.email.strip()}

    @app.post("/api/users/{uid}/reset-link", tags=["admin"])
    async def admin_reset_link(uid: int, request: Request, admin: dict = Depends(admin_dep)):
        u = S.db.one("SELECT * FROM users WHERE id=?", uid)
        if not u:
            raise HTTPException(404, "no such user")
        tok = make_reset(uid, 60)
        sent = await mail_reset(u, tok, 60)
        base = mail_settings()["public_url"] or str(request.base_url).rstrip("/")
        S.db.event("admin", f"reset link created for {u['username']}", user_id=admin["id"])
        return {"link": f"{base}/reset?token={tok}", "emailed": sent, "valid_minutes": 60}

    @app.delete("/api/users/{uid}", tags=["admin"])
    async def remove_user(uid: int, admin: dict = Depends(admin_dep)):
        u = S.db.one("SELECT * FROM users WHERE id=?", uid)
        if not u:
            raise HTTPException(404, "no such user")
        if uid == admin["id"]:
            raise HTTPException(400, "you cannot remove your own account")
        if u["role"] == "admin" and S.db.one("SELECT COUNT(*) AS c FROM users WHERE role='admin' AND active=1 AND id<>?", uid)["c"] == 0:
            raise HTTPException(400, "this is the last active administrator")
        busy = S.db.one("SELECT COUNT(*) AS c FROM experiments WHERE user_id=? AND status IN (%s)" % ",".join("?" * (len(ACTIVE) + 1)),
                        uid, *ACTIVE, "scheduled")["c"]
        if busy:
            raise HTTPException(400, "this user has running or scheduled experiments; cancel them first")
        for r in S.db.q("SELECT id FROM reservations WHERE user_id=? AND status='active'", uid):
            await cancel_reservation(r["id"], admin)      # frees the nodes
        S.db.x("DELETE FROM tokens WHERE user_id=?", uid)
        S.db.x("DELETE FROM password_resets WHERE user_id=?", uid)
        try:
            S.db.x("DELETE FROM users WHERE id=?", uid)
            how = "deleted"
        except sqlite3.IntegrityError:
            # the user owns history (past reservations, experiments, firmware): keep the rows, remove the person
            S.db.x("UPDATE users SET active=0, username=?, full_name='', email='', pw_hash=? WHERE id=?",
                   f"removed-{uid}", hash_password(secrets.token_urlsafe(24)), uid)
            how = "removed (name and e-mail erased; their past records are kept)"
        S.db.event("admin", f"user {u['username']} {how}", user_id=admin["id"])
        return {"ok": True, "result": how}

    # ------------------------------------------------------------ automatic log archive
    def archive_windows(user: dict, nid: int) -> list | None:
        """None = unrestricted (admin). Otherwise the time windows in which this user held the node."""
        if user["role"] == "admin":
            return None
        out = []
        for r in S.db.q("SELECT start_ts, end_ts, node_ids FROM reservations WHERE user_id=? AND status IN ('active','released')",
                        user["id"]):
            if nid in json.loads(r["node_ids"]):
                out.append((r["start_ts"], r["end_ts"]))
        return out

    def archive_read(user: dict, nid: int, day: str) -> list:
        path = S.logs.path(nid, day)
        if not os.path.isfile(path):
            raise HTTPException(404, "no saved log for that node and day")
        win = archive_windows(user, nid)
        if win is not None and not win:
            raise HTTPException(403, "you have no reservation for that node")
        rows = []
        with open(path, encoding="utf-8", errors="replace") as f:
            for line in f:
                ts_s, _, text = line.rstrip("\n").partition("\t")
                try:
                    ts = float(ts_s)
                except ValueError:
                    continue
                if win is None or any(a <= ts <= b for a, b in win):
                    rows.append((ts, text))
        return rows

    def archive_text(nid: int, rows: list) -> str:
        return "".join(f"{dt.datetime.fromtimestamp(ts).strftime('%Y-%m-%d %H:%M:%S.%f')[:-3]}\t[node {nid}]\t{text}\n"
                       for ts, text in rows)

    @app.get("/api/archive", tags=["logs"])
    async def archive_list(user: dict = Depends(user_dep)):
        nodes = []
        root = S.logs.root
        for d in sorted(os.listdir(root)) if os.path.isdir(root) else []:
            m = re.match(r"^node-(\d+)$", d)
            if not m:
                continue
            nid = int(m.group(1)); win = archive_windows(user, nid)
            if win is not None and not win:
                continue
            days = []
            for fn in sorted(os.listdir(os.path.join(root, d)), reverse=True):
                day = fn[:-4]
                if fn.endswith(".log") and DAY_RE.match(day):
                    if win is not None:
                        lo = time.mktime(time.strptime(day, "%Y-%m-%d")); hi = lo + 86400
                        if not any(a < hi and b >= lo for a, b in win):
                            continue
                    days.append({"day": day, "size": os.path.getsize(os.path.join(root, d, fn))})
            if days:
                nodes.append({"node": nid, "days": days})
        return {"retention_days": log_retention_days(), "nodes": nodes}

    @app.get("/api/archive/{nid}/{day}", tags=["logs"])
    async def archive_download(nid: int, day: str, fmt: str = "text", user: dict = Depends(user_dep)):
        if not DAY_RE.match(day):
            raise HTTPException(400, "day must be YYYY-MM-DD")
        rows = archive_read(user, nid, day)
        body = archive_text(nid, rows) if fmt != "raw" else "".join(f"{ts:.6f}\t{t}\n" for ts, t in rows)
        return Response(body, media_type="text/plain; charset=utf-8", headers={
            "Content-Disposition": f'attachment; filename="node-{nid:03d}-{day}.log"'})

    @app.get("/api/archive.zip", tags=["logs"])
    async def archive_zip(day: str = "", node: int = 0, user: dict = Depends(user_dep)):
        if day and not DAY_RE.match(day):
            raise HTTPException(400, "day must be YYYY-MM-DD")
        listing = (await archive_list(user))["nodes"]
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
            for n in listing:
                if node and n["node"] != node:
                    continue
                for d in n["days"]:
                    if day and d["day"] != day:
                        continue
                    z.writestr(f"node-{n['node']:03d}/{d['day']}.log", archive_text(n["node"], archive_read(user, n["node"], d["day"])))
        return Response(buf.getvalue(), media_type="application/zip", headers={
            "Content-Disposition": f'attachment; filename="winds-lab-logs{"-" + day if day else ""}{"-node" + str(node) if node else ""}.zip"'})

    # -------------------------------------------------------------------- gateways
    @app.get("/api/gateways", tags=["gateways"])
    async def gateways(user: dict = Depends(user_dep)):
        out = []
        for g in S.db.q("SELECT id, name, location, created_at, last_seen, info_json FROM gateways "
                        "ORDER BY id"):
            g["online"] = S.hub.online(g["id"])
            g["info"] = json.loads(g.pop("info_json") or "{}")
            g["probes"] = len(S.hub.probes.get(g["id"], []))
            g["nodes"] = S.db.one("SELECT COUNT(*) AS c FROM nodes WHERE gateway_id=?", g["id"])["c"]
            out.append(g)
        return out

    @app.post("/api/gateways", tags=["gateways"])
    async def create_gateway(body: GatewayIn, admin: dict = Depends(admin_dep)):
        if not ID_RE.match(body.id):
            raise HTTPException(400, "gateway id: lowercase letters, digits, '-' and '_' only")
        if S.db.one("SELECT id FROM gateways WHERE id=?", body.id):
            raise HTTPException(409, "gateway exists; rotate its token instead")
        tok = new_token("tlg")
        S.db.x("INSERT INTO gateways(id, name, location, token_hash, created_at) VALUES (?,?,?,?,?)",
               body.id, body.name, body.location, token_hash(tok), time.time())
        S.db.event("admin", f"gateway {body.id} registered", user_id=admin["id"])
        return {"id": body.id, "token": tok, "note": "put this token in /etc/tischlab/gateway.ini"}

    @app.post("/api/gateways/{gid}/token", tags=["gateways"])
    async def rotate_gateway_token(gid: str, admin: dict = Depends(admin_dep)):
        if not S.db.one("SELECT id FROM gateways WHERE id=?", gid):
            raise HTTPException(404, "no such gateway")
        tok = new_token("tlg")
        S.db.x("UPDATE gateways SET token_hash=? WHERE id=?", token_hash(tok), gid)
        return {"id": gid, "token": tok}

    @app.delete("/api/gateways/{gid}", tags=["gateways"])
    async def delete_gateway(gid: str, admin: dict = Depends(admin_dep)):
        if S.db.one("SELECT id FROM nodes WHERE gateway_id=? LIMIT 1", gid):
            raise HTTPException(400, "gateway still has nodes")
        S.db.x("DELETE FROM gateways WHERE id=?", gid)
        return {"ok": True}

    def gateway_auth(headers) -> str:
        gid = headers.get("x-gateway-id", "")
        tok = S.auth._bearer(headers)
        if not S.auth.gateway_for_token(gid, tok):
            raise HTTPException(401, "invalid gateway credentials")
        return gid

    @app.websocket("/api/gateway/ws")
    async def gateway_ws(ws: WebSocket):
        gid = ws.headers.get("x-gateway-id", "")
        if not S.auth.gateway_for_token(gid, S.auth._bearer(ws.headers)):
            await ws.close(code=4401)
            return
        await ws.accept()
        await S.hub.serve(ws, gid)

    @app.get("/api/gateway/firmware/{sha}", include_in_schema=False)
    async def gateway_firmware(sha: str, request: Request):
        gateway_auth(request.headers)
        if not SHA_RE.match(sha):
            raise HTTPException(400, "bad hash")
        p = os.path.join(settings.dir("firmware"), sha)
        if not os.path.exists(p):
            raise HTTPException(404, "unknown image")
        return FileResponse(p, media_type="application/octet-stream")

    # ------------------------------------------------------------------------ nodes
    def node_view(r: dict, owners: dict, names: dict, user: dict) -> dict:
        o = owners.get(r["id"])
        r["live"] = S.hub.node_live(r["id"], r["gateway_id"])
        r["reserved_by"] = names.get(o["user_id"]) if o else None
        r["reservation_id"] = o["id"] if o else None
        r["mine"] = bool(o and o["user_id"] == user["id"])
        r["board_name"] = BOARDS.get(r["board"], {}).get("name", r["board"])
        r["experiment"] = S.exps.exp_nodes.get(r["id"], (None,))[0]
        return r

    @app.get("/api/nodes", tags=["nodes"])
    async def nodes(user: dict = Depends(user_dep)):
        owners = S.ops.owners()
        names = {u["id"]: u["username"] for u in S.db.q("SELECT id, username FROM users")}
        rows = S.db.q("SELECT n.*, f.name AS fw_name FROM nodes n LEFT JOIN firmware f "
                      "ON f.id = n.current_fw_id ORDER BY n.id")
        return [node_view(r, owners, names, user) for r in rows]

    @app.get("/api/nodes/deployment.c", tags=["nodes"], response_class=PlainTextResponse)
    async def deployment_c(user: dict = Depends(user_dep)):
        rows = S.db.q("SELECT id, eui64, board, gateway_id FROM nodes WHERE eui64 != '' ORDER BY id")
        lines = ["/* Generated by TiSCHLab: testbed node ID <-> EUI-64 mapping for the Contiki-NG",
                 " * deployment module. Build with TB_DEPLOYMENT=1 (see firmware/README.md). */",
                 '#include "services/deployment/deployment.h"', "",
                 "const struct id_mac tb_deployment[] = {"]
        for r in rows:
            b = ",".join(f"0x{r['eui64'][i:i + 2]}" for i in range(0, 16, 2))
            lines.append(f"  {{ {r['id']:3d}, {{{{{b}}}}}}}, /* {r['board']} on {r['gateway_id']} */")
        lines += ["  {   0, {{0}}}", "};", ""]
        return "\n".join(lines)

    @app.post("/api/nodes", tags=["nodes"])
    async def create_node(body: NodeIn, admin: dict = Depends(admin_dep)):
        if body.board not in BOARDS:
            raise HTTPException(400, f"board must be one of {sorted(BOARDS)}")
        if not S.db.one("SELECT id FROM gateways WHERE id=?", body.gateway_id):
            raise HTTPException(400, "unknown gateway")
        if S.db.one("SELECT id FROM nodes WHERE id=? OR probe_serial=?", body.id, body.probe_serial):
            raise HTTPException(409, "node id or probe serial already assigned")
        hub_loc, hub_port = "", None
        for p in S.hub.probes.get(body.gateway_id, []):
            if p.get("serial") == body.probe_serial:
                hub_loc, hub_port = p.get("hub_location") or "", p.get("hub_port")
        S.db.x("INSERT INTO nodes(id, gateway_id, probe_serial, board, label, x, y, z, notes, "
               "hub_location, hub_port) VALUES (?,?,?,?,?,?,?,?,?,?,?)", body.id, body.gateway_id,
               body.probe_serial, body.board, body.label, body.x, body.y, body.z, body.notes,
               hub_loc, hub_port)
        S.db.event("inventory", f"node {body.id} assigned to probe {body.probe_serial}",
                   user_id=admin["id"], node_id=body.id)
        await S.hub.push_config(body.gateway_id)
        return S.db.one("SELECT * FROM nodes WHERE id=?", body.id)

    @app.patch("/api/nodes/{nid}", tags=["nodes"])
    async def patch_node(nid: int, body: NodePatch, admin: dict = Depends(admin_dep)):
        n = S.db.one("SELECT * FROM nodes WHERE id=?", nid)
        if not n:
            raise HTTPException(404, "no such node")
        if body.board is not None and body.board not in BOARDS:
            raise HTTPException(400, "unknown board")
        for field in ("board", "label", "x", "y", "z", "notes", "eui64"):
            v = getattr(body, field)
            if v is not None:
                S.db.x(f"UPDATE nodes SET {field}=? WHERE id=?", v, nid)
        if body.enabled is not None:
            S.db.x("UPDATE nodes SET enabled=? WHERE id=?", int(body.enabled), nid)
        await S.hub.push_config(n["gateway_id"])
        return S.db.one("SELECT * FROM nodes WHERE id=?", nid)

    @app.delete("/api/nodes/{nid}", tags=["nodes"])
    async def delete_node(nid: int, admin: dict = Depends(admin_dep)):
        n = S.db.one("SELECT * FROM nodes WHERE id=?", nid)
        if not n:
            raise HTTPException(404, "no such node")
        S.db.x("DELETE FROM nodes WHERE id=?", nid)
        await S.hub.push_config(n["gateway_id"])
        return {"ok": True}

    @app.get("/api/probes", tags=["nodes"])
    async def probes(admin: dict = Depends(admin_dep)):
        return {"unassigned": S.hub.unassigned_probes(), "by_gateway": S.hub.probes}

    @app.get("/api/actions", tags=["nodes"])
    async def actions(user: dict = Depends(user_dep)):
        return ACTIONS

    @app.post("/api/nodes/actions", tags=["nodes"])
    async def node_actions(body: ActionIn, user: dict = Depends(user_dep)):
        if body.action not in ACTIONS:
            raise HTTPException(400, f"unknown action; choose from {sorted(ACTIONS)}")
        S.ops.check_access(user, body.nodes)
        if body.action in ("flash", "verify"):
            fw = S.ops.firmware(int(body.args.get("firmware_id", 0)))
            if not S.ops.firmware_visible(fw, user):
                raise HTTPException(403, "firmware not visible to you")
        res = await S.ops.run_many(body.nodes, body.action, body.args, user_id=user["id"])
        return {"results": list(res.values())}

    @app.get("/api/nodes/{nid}/logs", tags=["nodes"])
    async def node_logs(nid: int, n: int = 200, user: dict = Depends(user_dep)):
        S.ops.check_access(user, [nid])
        return [[ts, text] for ts, text in S.logs.recent(nid, max(1, min(n, 5000)))]

    # --------------------------------------------------------------------- firmware
    @app.get("/api/firmware", tags=["firmware"])
    async def firmware_list(user: dict = Depends(user_dep)):
        rows = S.db.q("SELECT f.*, u.username AS owner FROM firmware f LEFT JOIN users u "
                      "ON u.id=f.owner_id WHERE deleted=0 ORDER BY f.id DESC")
        out = []
        for r in rows:
            if S.ops.firmware_visible(r, user):
                v = fw_public(r)
                v["owner"] = r["owner"]
                out.append(v)
        return out

    @app.post("/api/firmware/inspect", tags=["firmware"])
    async def firmware_inspect(file: UploadFile = File(...), user: dict = Depends(user_dep)):
        data = await file.read(int(settings.max_firmware_mb * 2 ** 20) + 1)
        return await asyncio.to_thread(inspect_image, data, file.filename or "")

    @app.post("/api/firmware", tags=["firmware"])
    async def firmware_upload(file: UploadFile = File(...), name: str = Form(""),
                              description: str = Form(""), public: bool = Form(False),
                              meta: str = Form("{}"), allow_unsafe: bool = Form(False),
                              user: dict = Depends(user_dep)):
        limit = int(settings.max_firmware_mb * 2 ** 20)
        data = await file.read(limit + 1)
        if len(data) > limit:
            raise HTTPException(413, f"firmware larger than {settings.max_firmware_mb:g} MB")
        try:
            extra = json.loads(meta or "{}")
            assert isinstance(extra, dict) and len(meta) < 65536
        except (ValueError, AssertionError):
            raise HTTPException(400, "meta must be a JSON object (< 64 KB)") from None
        rep = await asyncio.to_thread(inspect_image, data, file.filename or "")
        if rep["errors"] and not (allow_unsafe and user["role"] == "admin"):
            raise HTTPException(422, {"message": "firmware rejected by the safety checks",
                                      "report": rep})
        if not rep["family"]:
            raise HTTPException(422, {"message": "could not identify the chip family", "report": rep})
        sha = rep["sha256"]
        path = os.path.join(settings.dir("firmware"), sha)
        if not os.path.exists(path):
            tmp = path + ".tmp"
            with open(tmp, "wb") as f:
                f.write(data)
            os.replace(tmp, path)
        extra["inspection"] = rep
        fname = os.path.basename(file.filename or "firmware.bin")[:128]
        fid = S.db.x("INSERT INTO firmware(name, filename, sha256, size, format, family, description,"
                     " meta_json, owner_id, public, created_at) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                     (name or fname)[:128], fname, sha, len(data), rep["format"], rep["family"],
                     description[:2000], json.dumps(extra), user["id"], int(public), time.time())
        S.db.event("firmware", f"firmware {fid} uploaded ({fname}, {rep['family']})",
                   user_id=user["id"])
        return fw_public(S.db.one("SELECT * FROM firmware WHERE id=?", fid), full=True)

    @app.get("/api/firmware/{fid}", tags=["firmware"])
    async def firmware_get(fid: int, user: dict = Depends(user_dep)):
        f = S.db.one("SELECT * FROM firmware WHERE id=?", fid)
        if not f or not S.ops.firmware_visible(f, user):
            raise HTTPException(404, "no such firmware")
        return fw_public(f, full=True)

    @app.get("/api/firmware/{fid}/download", tags=["firmware"])
    async def firmware_download(fid: int, user: dict = Depends(user_dep)):
        f = S.db.one("SELECT * FROM firmware WHERE id=?", fid)
        if not f or not S.ops.firmware_visible(f, user):
            raise HTTPException(404, "no such firmware")
        return FileResponse(os.path.join(settings.dir("firmware"), f["sha256"]),
                            filename=f["filename"], media_type="application/octet-stream")

    @app.patch("/api/firmware/{fid}", tags=["firmware"])
    async def firmware_patch(fid: int, body: FirmwarePatch, user: dict = Depends(user_dep)):
        f = S.db.one("SELECT * FROM firmware WHERE id=? AND deleted=0", fid)
        if not f or (user["role"] != "admin" and f["owner_id"] != user["id"]):
            raise HTTPException(404, "no such firmware")
        if body.name is not None:
            S.db.x("UPDATE firmware SET name=? WHERE id=?", body.name[:128], fid)
        if body.description is not None:
            S.db.x("UPDATE firmware SET description=? WHERE id=?", body.description[:2000], fid)
        if body.public is not None:
            S.db.x("UPDATE firmware SET public=? WHERE id=?", int(body.public), fid)
        return fw_public(S.db.one("SELECT * FROM firmware WHERE id=?", fid))

    @app.delete("/api/firmware/{fid}", tags=["firmware"])
    async def firmware_delete(fid: int, user: dict = Depends(user_dep)):
        f = S.db.one("SELECT * FROM firmware WHERE id=? AND deleted=0", fid)
        if not f or (user["role"] != "admin" and f["owner_id"] != user["id"]):
            raise HTTPException(404, "no such firmware")
        # Soft delete: archived experiments keep referencing the image.
        S.db.x("UPDATE firmware SET deleted=1 WHERE id=?", fid)
        return {"ok": True}

    # ------------------------------------------------------------------ deployments
    @app.post("/api/deployments", tags=["deployments"])
    async def deploy(body: DeployIn, user: dict = Depends(user_dep)):
        nodes = list(body.assignments)
        S.ops.check_access(user, nodes)
        for n, fid in body.assignments.items():
            try:
                fw = S.ops.firmware(fid)
                node = S.ops.node(n)
            except ValueError as e:
                bad(e)
            if not S.ops.firmware_visible(fw, user):
                raise HTTPException(403, f"firmware {fid} not visible to you")
            if BOARDS.get(node["board"], {}).get("family") != fw["family"]:
                raise HTTPException(400, f"firmware {fid} ({fw['family']}) does not fit node {n} "
                                         f"({node['board']})")
        opts = {"verify": body.verify, "reset": body.reset, "erase_all": body.erase_all}
        dep = S.ops.new_deployment(user["id"], body.assignments, opts)
        asyncio.ensure_future(S.ops.deploy(dep, body.assignments, opts, user["id"]))
        return {"id": dep, "nodes": len(nodes)}

    @app.get("/api/deployments", tags=["deployments"])
    async def deployments(user: dict = Depends(user_dep)):
        sql = "SELECT * FROM deployments {} ORDER BY id DESC LIMIT 50"
        rows = S.db.q(sql.format("")) if user["role"] == "admin" else \
            S.db.q(sql.format("WHERE user_id=?"), user["id"])
        for r in rows:
            r["spec"] = json.loads(r.pop("spec_json"))
            r["results"] = json.loads(r.pop("results_json") or "{}")
        return rows

    @app.get("/api/deployments/{did}", tags=["deployments"])
    async def deployment(did: int, user: dict = Depends(user_dep)):
        r = S.db.one("SELECT * FROM deployments WHERE id=?", did)
        if not r or (user["role"] != "admin" and r["user_id"] != user["id"]):
            raise HTTPException(404, "no such deployment")
        r["spec"] = json.loads(r.pop("spec_json"))
        r["results"] = json.loads(r.pop("results_json") or "{}")
        return r

    # ----------------------------------------------------------------- reservations
    def reservation_view(r: dict, names: dict) -> dict:
        r["nodes"] = json.loads(r.pop("node_ids"))
        r["username"] = names.get(r["user_id"])
        return r

    @app.get("/api/reservations", tags=["reservations"])
    async def reservations(since: float | None = None, include_past: bool = False,
                     user: dict = Depends(user_dep)):
        since = since if since is not None else (time.time() - (7 * 86400 if include_past else 0))
        names = {u["id"]: u["username"] for u in S.db.q("SELECT id, username FROM users")}
        rows = S.db.q("SELECT * FROM reservations WHERE end_ts>=? ORDER BY start_ts", since)
        return [reservation_view(r, names) for r in rows]

    @app.post("/api/reservations", tags=["reservations"])
    async def create_reservation(body: ReservationIn, user: dict = Depends(user_dep)):
        try:
            start = parse_time(body.start) or time.time()
            end = parse_time(body.end)
            if end is None:
                if not body.duration_minutes:
                    raise ValueError("give an end time or duration_minutes")
                end = start + body.duration_minutes * 60
            owner = body.user_id if (body.user_id and user["role"] == "admin") else None
            rid = S.ops.create_reservation(user, body.nodes, start, end, body.purpose[:200],
                                           owner_id=owner)
        except ValueError as e:
            bad(e)
        S.exps.refresh_contexts()
        names = {u["id"]: u["username"] for u in S.db.q("SELECT id, username FROM users")}
        return reservation_view(S.db.one("SELECT * FROM reservations WHERE id=?", rid), names)

    @app.delete("/api/reservations/{rid}", tags=["reservations"])
    async def cancel_reservation(rid: int, user: dict = Depends(user_dep)):
        r = S.db.one("SELECT * FROM reservations WHERE id=?", rid)
        if not r or (user["role"] != "admin" and r["user_id"] != user["id"]):
            raise HTTPException(404, "no such reservation")
        if r["status"] != "active":
            raise HTTPException(400, f"reservation is {r['status']}")
        if r["experiment_id"]:
            exp = S.db.one("SELECT status FROM experiments WHERE id=?", r["experiment_id"])
            if exp and (exp["status"] in ACTIVE or exp["status"] == "scheduled"):
                raise HTTPException(400, "reservation belongs to an experiment; cancel the experiment")
        status = "released" if r["start_ts"] <= time.time() else "cancelled"
        S.db.x("UPDATE reservations SET status=?, end_ts=MIN(end_ts, ?) WHERE id=?", status,
               time.time(), rid)
        S.exps.refresh_contexts()
        if status == "released":
            asyncio.ensure_future(S.exps._release_nodes(json.loads(r["node_ids"])))
        S.bus.publish({"type": "reservation", "id": rid})
        return {"ok": True, "status": status}

    @app.get("/api/reservations/{rid}/logs.zip", tags=["reservations"])
    async def reservation_logs(rid: int, user: dict = Depends(user_dep)):
        r = S.db.one("SELECT * FROM reservations WHERE id=?", rid)
        if not r or (user["role"] != "admin" and r["user_id"] != user["id"]):
            raise HTTPException(404, "no such reservation")
        d = settings.dir("reservations", f"{rid:05d}", "logs")
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
            for fn in sorted(os.listdir(d)):
                z.write(os.path.join(d, fn), f"reservation-{rid:05d}/{fn}")
        return Response(buf.getvalue(), media_type="application/zip", headers={
            "Content-Disposition": f'attachment; filename="reservation-{rid:05d}-logs.zip"'})

    @app.get("/api/availability", tags=["reservations"])
    async def availability(start: str, end: str, user: dict = Depends(user_dep)):
        try:
            s, e = parse_time(start), parse_time(end)
        except SpecError as ex:
            bad(ex)
        ids = [r["id"] for r in S.db.q("SELECT id FROM nodes WHERE enabled=1 ORDER BY id")]
        busy = set()
        for c in S.ops.conflicts(ids, s, e):
            busy.update(c["nodes"])
        return {"free": [n for n in ids if n not in busy], "busy": sorted(busy)}

    # ------------------------------------------------------------------ experiments
    def exp_access(eid: int, user: dict) -> dict:
        e = S.db.one("SELECT * FROM experiments WHERE id=?", eid)
        if not e or (user["role"] != "admin" and e["user_id"] != user["id"]):
            raise HTTPException(404, "no such experiment")
        return e

    def exp_view(e: dict, names: dict) -> dict:
        e["spec"] = json.loads(e.pop("spec_json"))
        e["result"] = json.loads(e.pop("result_json") or "{}")
        e["username"] = names.get(e["user_id"])
        return e

    @app.get("/api/experiments", tags=["experiments"])
    async def experiments(user: dict = Depends(user_dep)):
        names = {u["id"]: u["username"] for u in S.db.q("SELECT id, username FROM users")}
        sql = "SELECT * FROM experiments {} ORDER BY id DESC LIMIT 200"
        rows = S.db.q(sql.format("")) if user["role"] == "admin" else \
            S.db.q(sql.format("WHERE user_id=?"), user["id"])
        return [exp_view(r, names) for r in rows]

    @app.post("/api/experiments", tags=["experiments"])
    async def submit_experiment(request: Request, user: dict = Depends(user_dep)):
        try:
            spec = await request.json()
        except ValueError:
            raise HTTPException(400, "body must be a JSON experiment specification") from None
        eid = S.exps.submit(spec, user)
        names = {user["id"]: user["username"]}
        return exp_view(S.db.one("SELECT * FROM experiments WHERE id=?", eid), names)

    @app.get("/api/experiments/{eid}", tags=["experiments"])
    async def experiment(eid: int, user: dict = Depends(user_dep)):
        e = exp_access(eid, user)
        names = {u["id"]: u["username"] for u in S.db.q("SELECT id, username FROM users")}
        v = exp_view(e, names)
        v["log_lines"] = {str(n): S.logs.counts.get(("experiment", eid, n), 0)
                          for n in v["spec"]["nodes"]}
        return v

    @app.get("/api/experiments/{eid}/events", tags=["experiments"])
    async def experiment_events(eid: int, user: dict = Depends(user_dep)):
        exp_access(eid, user)
        p = os.path.join(S.exps.exp_dir(eid), "events.jsonl")
        if not os.path.exists(p):
            return []
        with open(p, encoding="utf-8") as f:
            return [json.loads(line) for line in f if line.strip()]

    @app.get("/api/experiments/{eid}/logs/{nid}", tags=["experiments"],
             response_class=PlainTextResponse)
    def experiment_log(eid: int, nid: int, user: dict = Depends(user_dep)):
        exp_access(eid, user)
        p = os.path.join(S.exps.exp_dir(eid), "logs", f"node-{nid:03d}.log")
        if not os.path.exists(p):
            raise HTTPException(404, "no log for this node")
        return FileResponse(p, media_type="text/plain")

    @app.post("/api/experiments/{eid}/cancel", tags=["experiments"])
    async def cancel_experiment(eid: int, user: dict = Depends(user_dep)):
        exp_access(eid, user)
        return {"status": S.exps.cancel(eid, user)}

    @app.post("/api/experiments/{eid}/clone", tags=["experiments"])
    async def clone_experiment(eid: int, request: Request, user: dict = Depends(user_dep)):
        e = exp_access(eid, user)
        spec = json.loads(e["spec_json"])
        try:
            body = await request.json()
        except ValueError:
            body = {}
        spec["start"] = body.get("start")
        spec["name"] = body.get("name") or f"{spec['name']} (repeat of #{eid})"
        # The stored timeline is already expanded; submit it verbatim.
        new_id = S.exps.submit(spec, user, parent_id=eid)
        return {"id": new_id}

    @app.get("/api/experiments/{eid}/bundle.zip", tags=["experiments"])
    async def experiment_bundle(eid: int, user: dict = Depends(user_dep)):
        exp_access(eid, user)
        path = await asyncio.to_thread(S.exps.bundle, eid)
        return FileResponse(path, media_type="application/zip",
                            filename=f"tischlab-experiment-{eid:05d}.zip")

    # ----------------------------------------------------------------------- system
    @app.get("/api/system", tags=["system"])
    async def system(user: dict = Depends(user_dep)):
        nodes = S.db.q("SELECT id, gateway_id FROM nodes")
        present = sum(1 for n in nodes if S.hub.node_live(n["id"], n["gateway_id"]).get("present"))
        return {"version": __version__, "time": time.time(), "boards": BOARDS,
                "nodes": len(nodes), "nodes_present": present,
                "gateways_online": len(S.hub.conns),
                "gateways": S.db.one("SELECT COUNT(*) AS c FROM gateways")["c"],
                "running_experiments": sorted(S.exps.tasks),
                "policy": {"max_reservation_hours": settings.max_reservation_hours,
                           "release_action": settings.release_action}}

    @app.get("/api/events", tags=["system"])
    async def audit(limit: int = 200, user: dict = Depends(user_dep)):
        limit = max(1, min(limit, 2000))
        if user["role"] == "admin":
            rows = S.db.q("SELECT * FROM events ORDER BY id DESC LIMIT ?", limit)
        else:
            rows = S.db.q("SELECT * FROM events WHERE user_id=? ORDER BY id DESC LIMIT ?",
                          user["id"], limit)
        for r in rows:
            r["data"] = json.loads(r.pop("data_json") or "{}")
        return rows

    # ----------------------------------------------------------------- UI websocket
    @app.websocket("/api/ws")
    async def ui_ws(ws: WebSocket):
        user = S.auth.websocket_user(ws)
        if not user:
            await ws.close(code=4401)
            return
        await ws.accept()
        sub = Subscriber(user)
        S.bus.subs.add(sub)

        def allowed(nodes: list[int]) -> list[int]:
            if user["role"] == "admin":
                return nodes
            owners = S.ops.owners()
            return [n for n in nodes if owners.get(n, {}).get("user_id") == user["id"]]

        async def reader():
            while True:
                msg = json.loads(await ws.receive_text())
                if msg.get("op") == "subscribe_logs":
                    req = [int(n) for n in msg.get("nodes", [])][:256]
                    sub.log_nodes = set(allowed(req))
                    sub.offer({"type": "subscribed", "nodes": sorted(sub.log_nodes),
                               "denied": sorted(set(req) - sub.log_nodes)})

        async def writer():
            while True:
                try:
                    ev = await asyncio.wait_for(sub.queue.get(), timeout=30)
                except asyncio.TimeoutError:
                    sub.log_nodes = set(allowed(sorted(sub.log_nodes)))
                    ev = {"type": "ping", "time": time.time(), "dropped": sub.dropped}
                await ws.send_text(json.dumps(ev))

        tasks = [asyncio.ensure_future(reader()), asyncio.ensure_future(writer())]
        try:
            await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
        finally:
            for t in tasks:
                t.cancel()
            S.bus.subs.discard(sub)

    # ------------------------------------------------------------------------ static
    if os.path.isdir(settings.static_dir):
        app.mount("/static", StaticFiles(directory=settings.static_dir), name="static")

        @app.get("/", include_in_schema=False)
        async def index():
            return FileResponse(os.path.join(settings.static_dir, "index.html"),
                                headers={"Cache-Control": "no-cache"})

        @app.get("/{page:path}", include_in_schema=False)
        async def spa_page(page: str):
            # clean URLs such as /deploy, /topology, /experiment/3 all serve the single-page app
            if page.startswith(("api/", "static/")):
                raise HTTPException(404, "not found")
            return FileResponse(os.path.join(settings.static_dir, "index.html"),
                                headers={"Cache-Control": "no-cache"})

    return app

    @app.post("/api/nodes/clear-firmware", tags=["nodes"])
    async def clear_all_firmware(user: dict = Depends(user_dep)):
        """Clear firmware from all nodes and reset status to connected."""
        # Check if user is admin
        if user["role"] != "admin":
            raise HTTPException(403, "Only admins can clear all firmware")
        
        # Clear firmware_id from all nodes
        S.db.x("UPDATE nodes SET firmware_id = NULL")
        
        # Reset node status info in the hub
        for node_id in range(1, 1000):  # Clear any node data
            if hasattr(S.hub, 'nodes') and node_id in S.hub.nodes:
                S.hub.nodes[node_id]['status'] = 'connected'
        
        return {"message": "Firmware cleared from all nodes"}

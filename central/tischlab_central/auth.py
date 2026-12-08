"""Authentication: scrypt password hashes, opaque bearer tokens, CSRF guard."""
from __future__ import annotations

import base64
import hashlib
import hmac
import secrets
import time
from collections import defaultdict, deque

from fastapi import HTTPException, Request, WebSocket

SESSION_COOKIE = "tl_session"
CSRF_HEADER = "x-requested-with"
SCRYPT_N, SCRYPT_R, SCRYPT_P = 2 ** 14, 8, 1


def hash_password(password: str) -> str:
    if len(password) < 8:
        raise ValueError("password must be at least 8 characters")
    salt = secrets.token_bytes(16)
    dk = hashlib.scrypt(password.encode(), salt=salt, n=SCRYPT_N, r=SCRYPT_R, p=SCRYPT_P, dklen=32)
    return "scrypt${}${}${}${}${}".format(
        SCRYPT_N, SCRYPT_R, SCRYPT_P,
        base64.b64encode(salt).decode(), base64.b64encode(dk).decode())


def verify_password(password: str, stored: str) -> bool:
    try:
        algo, n, r, p, salt_b64, dk_b64 = stored.split("$")
        if algo != "scrypt":
            return False
        dk = hashlib.scrypt(password.encode(), salt=base64.b64decode(salt_b64),
                            n=int(n), r=int(r), p=int(p), dklen=32)
        return hmac.compare_digest(dk, base64.b64decode(dk_b64))
    except (ValueError, TypeError):
        return False


def token_hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def new_token(prefix: str = "tl") -> str:
    return f"{prefix}_{secrets.token_urlsafe(32)}"


class LoginLimiter:
    """At most `limit` failed logins per client address within `window` seconds."""

    def __init__(self, limit: int = 10, window: float = 300.0):
        self.limit, self.window = limit, window
        self.fail: dict[str, deque] = defaultdict(deque)

    def blocked(self, key: str) -> bool:
        q = self.fail[key]
        now = time.time()
        while q and q[0] < now - self.window:
            q.popleft()
        return len(q) >= self.limit

    def failed(self, key: str) -> None:
        self.fail[key].append(time.time())

    def reset(self, key: str) -> None:
        self.fail.pop(key, None)


class Authenticator:
    def __init__(self, db, settings):
        self.db = db
        self.settings = settings
        self.limiter = LoginLimiter()

    # -- tokens ------------------------------------------------------------
    def issue(self, user_id: int, kind: str = "session", name: str = "",
              ttl_hours: float | None = None) -> str:
        token = new_token("tls" if kind == "session" else "tla")
        now = time.time()
        expires = now + ttl_hours * 3600 if ttl_hours else None
        self.db.x("INSERT INTO tokens(user_id, token_hash, kind, name, created_at, expires_at)"
                  " VALUES (?,?,?,?,?,?)", user_id, token_hash(token), kind, name, now, expires)
        return token

    def revoke(self, token: str) -> None:
        self.db.x("DELETE FROM tokens WHERE token_hash=?", token_hash(token))

    def user_for_token(self, token: str) -> dict | None:
        if not token:
            return None
        row = self.db.one(
            "SELECT t.id AS token_id, t.kind, t.expires_at, u.* FROM tokens t "
            "JOIN users u ON u.id = t.user_id WHERE t.token_hash=?", token_hash(token))
        if not row or not row["active"]:
            return None
        now = time.time()
        if row["expires_at"] and row["expires_at"] < now:
            self.db.x("DELETE FROM tokens WHERE id=?", row["token_id"])
            return None
        self.db.x("UPDATE tokens SET last_used=? WHERE id=?", now, row["token_id"])
        row.pop("pw_hash", None)
        return row

    # -- request helpers -----------------------------------------------------
    @staticmethod
    def _bearer(headers) -> str:
        h = headers.get("authorization", "")
        return h[7:].strip() if h.lower().startswith("bearer ") else ""

    def request_user(self, request: Request) -> dict:
        token = self._bearer(request.headers)
        via_cookie = False
        if not token:
            token = request.cookies.get(SESSION_COOKIE, "")
            via_cookie = bool(token)
        user = self.user_for_token(token)
        if not user:
            raise HTTPException(401, "authentication required")
        # Cookie-authenticated state changes must come from our own JavaScript
        # (custom header cannot be set by a cross-site form): CSRF protection.
        if via_cookie and request.method not in ("GET", "HEAD", "OPTIONS"):
            if request.headers.get(CSRF_HEADER, "") != "tischlab":
                raise HTTPException(403, "missing X-Requested-With header")
        return user

    def websocket_user(self, ws: WebSocket) -> dict | None:
        token = self._bearer(ws.headers) or ws.cookies.get(SESSION_COOKIE, "") \
            or ws.query_params.get("token", "")
        return self.user_for_token(token)

    def gateway_for_token(self, gateway_id: str, token: str) -> dict | None:
        row = self.db.one("SELECT * FROM gateways WHERE id=?", gateway_id)
        if row and token and hmac.compare_digest(row["token_hash"], token_hash(token)):
            return row
        return None

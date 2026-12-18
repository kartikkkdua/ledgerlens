"""Users, firms, sessions and every access decision.

Tenancy model
  firm (tenant) 1-* client workspace 1-* document
  user *-* firm through memberships (role owner | admin | accountant | client)
  accountant -> sees only clients they are assigned to
  client user -> bound to exactly one client workspace in that firm
A session is bound to one firm (the "active firm"). Every request resolves
the caller's firm from the session, never from the URL or body, so a client
or document id from another firm simply does not exist for the caller (404).
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import secrets
from dataclasses import dataclass

from fastapi import HTTPException, Request

from . import config, db


# ------------------------------------------------------------ passwords ---
def hash_password(pw: str) -> str:
    salt = secrets.token_bytes(16)
    dk = hashlib.scrypt(pw.encode(), salt=salt, n=2**14, r=8, p=1, dklen=32)
    return "scrypt$" + base64.b64encode(salt).decode() + "$" + base64.b64encode(dk).decode()


def verify_password(pw: str, stored: str) -> bool:
    try:
        _, s, h = stored.split("$")
        dk = hashlib.scrypt(pw.encode(), salt=base64.b64decode(s), n=2**14, r=8, p=1, dklen=32)
        return hmac.compare_digest(dk, base64.b64decode(h))
    except Exception:
        return False


# -------------------------------------------------------------- sessions ---
def _th(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def create_session(user_id: str, firm_id: str) -> str:
    token = secrets.token_urlsafe(32)
    t = db.now()
    with db.tx() as conn:
        conn.execute("INSERT INTO sessions(token_hash, user_id, firm_id, created_at, expires_at) VALUES (?,?,?,?,?)",
                     (_th(token), user_id, firm_id, t, t + config.SESSION_TTL_S))
    return token


def drop_session(token: str) -> None:
    with db.tx() as conn:
        conn.execute("DELETE FROM sessions WHERE token_hash=?", (_th(token),))


@dataclass
class Caller:
    user_id: str
    email: str
    name: str
    firm_id: str
    firm_name: str
    role: str
    bound_client_id: str | None  # for role=client
    token: str

    @property
    def is_admin(self) -> bool:
        return self.role in ("owner", "admin")


def _token(request: Request) -> str | None:
    h = request.headers.get("authorization", "")
    if h.lower().startswith("bearer "):
        return h[7:].strip()
    return request.cookies.get("ll_session")


def caller(request: Request) -> Caller:
    token = _token(request)
    if not token:
        raise HTTPException(401, "Sign in required")
    row = db.q1(
        """SELECT s.user_id, s.firm_id, s.expires_at, u.email, u.name, f.name AS firm_name, m.role, m.client_id
           FROM sessions s JOIN users u ON u.id=s.user_id JOIN firms f ON f.id=s.firm_id
           JOIN memberships m ON m.firm_id=s.firm_id AND m.user_id=s.user_id
           WHERE s.token_hash=?""",
        _th(token),
    )
    if row is None or row["expires_at"] < db.now():
        raise HTTPException(401, "Session expired; sign in again")
    return Caller(row["user_id"], row["email"], row["name"], row["firm_id"], row["firm_name"], row["role"],
                  row["client_id"], token)


# --------------------------------------------------------------- access ---
def accessible_clients(c: Caller) -> list:
    if c.is_admin:
        return db.q("SELECT * FROM clients WHERE firm_id=? ORDER BY name", c.firm_id)
    if c.role == "client":
        return db.q("SELECT * FROM clients WHERE firm_id=? AND id=?", c.firm_id, c.bound_client_id)
    return db.q(
        """SELECT cl.* FROM clients cl JOIN assignments a ON a.client_id=cl.id
           WHERE cl.firm_id=? AND a.user_id=? ORDER BY cl.name""",
        c.firm_id, c.user_id,
    )


def require_client(c: Caller, client_id: str):
    """404 if the client is not in the caller's active firm; 403 if it is but
    the caller is not allowed into it."""
    cl = db.q1("SELECT * FROM clients WHERE id=? AND firm_id=?", client_id, c.firm_id)
    if cl is None:
        raise HTTPException(404, "Client workspace not found")
    if c.is_admin:
        return cl
    if c.role == "client":
        if c.bound_client_id == client_id:
            return cl
        raise HTTPException(403, "You can only access your own client workspace")
    if db.q1("SELECT 1 FROM assignments WHERE client_id=? AND user_id=?", client_id, c.user_id):
        return cl
    raise HTTPException(403, "You are not assigned to this client workspace")


def require_document(c: Caller, document_id: str):
    doc = db.q1("SELECT * FROM documents WHERE id=? AND firm_id=?", document_id, c.firm_id)
    if doc is None:
        raise HTTPException(404, "Document not found")
    require_client(c, doc["client_id"])
    return doc


def require_admin(c: Caller) -> None:
    if not c.is_admin:
        raise HTTPException(403, "Only a firm owner or admin can do this")


# ------------------------------------------------------- firm bootstrap ---
def create_user(conn, email: str, name: str, password: str) -> str:
    uid = db.new_id("usr")
    conn.execute("INSERT INTO users(id, email, name, password_hash, created_at) VALUES (?,?,?,?,?)",
                 (uid, email.strip().lower(), name.strip(), hash_password(password), db.now()))
    return uid


def create_firm_with_owner(conn, firm_name: str, owner_id: str) -> str:
    fid = db.new_id("firm")
    conn.execute("INSERT INTO firms(id, name, created_at) VALUES (?,?,?)", (fid, firm_name.strip(), db.now()))
    conn.execute("INSERT INTO memberships(firm_id, user_id, role, created_at) VALUES (?,?, 'owner', ?)",
                 (fid, owner_id, db.now()))
    return fid

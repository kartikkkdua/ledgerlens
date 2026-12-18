"""HTTP API (FastAPI). Contract documented in LLD/api.md.

Every route that touches tenant data resolves the caller from the session and
goes through auth.require_client / auth.require_document before reading a
row, so files, status, extraction, chat, search, exports and page images
share one access check.
"""
from __future__ import annotations

import io
import json
import logging
import os
import statistics
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import Depends, FastAPI, File, Form, HTTPException, Request, Response, UploadFile
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from PIL import Image
from pydantic import BaseModel, Field

from . import auth, config, db, ingest, worker
from .auth import Caller
from .extract.sources import render_pdf_page
from .search.answer import ask

log = logging.getLogger("practice_desk")
STATIC = Path(__file__).parent / "static"


@asynccontextmanager
async def lifespan(app: FastAPI):
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    from .seed import reset_demo_passwords, restore_prebuilt, seed_demo
    restored = config.SEED_DEMO and restore_prebuilt()
    db.init()
    if restored:
        reset_demo_passwords()
    if os.environ.get("PD_NO_WORKER") != "1":
        worker.start()
    if config.SEED_DEMO:
        seed_demo()  # no-op when data exists
    yield
    worker.stop()


app = FastAPI(title="Practice Desk", version="1.0", lifespan=lifespan)


def me(request: Request) -> Caller:
    return auth.caller(request)


# ------------------------------------------------------------------ auth ---
class SignupIn(BaseModel):
    email: str = Field(min_length=3, max_length=200)
    password: str = Field(min_length=8, max_length=200)
    name: str = Field(min_length=1, max_length=100)
    firm_name: str = Field(min_length=1, max_length=120)


class LoginIn(BaseModel):
    email: str
    password: str
    firm_id: str | None = None


def _set_cookie(resp: Response, token: str) -> None:
    resp.set_cookie("pd_session", token, httponly=True, samesite="lax", max_age=config.SESSION_TTL_S,
                    secure=os.environ.get("PD_SECURE_COOKIES") == "1")


@app.post("/api/auth/signup")
def signup(body: SignupIn, response: Response):
    """Creates a NEW firm owned by the new user. Never joins an existing firm:
    joining happens only when a firm owner/admin adds the user."""
    if db.q1("SELECT 1 FROM users WHERE email=?", body.email.strip().lower()):
        raise HTTPException(409, "An account with this email already exists; sign in instead")
    with db.tx() as conn:
        uid = auth.create_user(conn, body.email, body.name, body.password)
        fid = auth.create_firm_with_owner(conn, body.firm_name, uid)
    token = auth.create_session(uid, fid)
    _set_cookie(response, token)
    return {"user_id": uid, "firm_id": fid, "token": token}


@app.post("/api/auth/login")
def login(body: LoginIn, response: Response):
    u = db.q1("SELECT * FROM users WHERE email=?", body.email.strip().lower())
    if u is None or not auth.verify_password(body.password, u["password_hash"]):
        raise HTTPException(401, "Wrong email or password")
    firms = db.q("SELECT firm_id FROM memberships WHERE user_id=? ORDER BY created_at", u["id"])
    if not firms:
        raise HTTPException(403, "This account is not a member of any firm")
    fid = body.firm_id if body.firm_id and any(f["firm_id"] == body.firm_id for f in firms) else firms[0]["firm_id"]
    token = auth.create_session(u["id"], fid)
    _set_cookie(response, token)
    return {"user_id": u["id"], "firm_id": fid, "token": token}


class DemoLoginIn(BaseModel):
    email: str


@app.get("/api/demo/accounts")
def demo_accounts():
    """Seeded demo accounts for one-click sign-in. 404 unless PD_DEMO_LOGIN=1."""
    if not config.DEMO_LOGIN:
        raise HTTPException(404, "Not found")
    from .seed import demo_accounts as accounts
    return [a for a in accounts() if db.q1("SELECT 1 FROM users WHERE email=?", a["email"])]


@app.post("/api/auth/demo-login")
def demo_login(body: DemoLoginIn, response: Response):
    """Signs in as a seeded demo account without its password (reviewer demo).
    Only the fixed demo e-mails are accepted, never a real sign-up."""
    if not config.DEMO_LOGIN:
        raise HTTPException(404, "Not found")
    from .seed import demo_accounts as accounts
    if body.email.strip().lower() not in {a["email"] for a in accounts()}:
        raise HTTPException(403, "Only the demo accounts can use one-click sign-in")
    u = db.q1("SELECT id FROM users WHERE email=?", body.email.strip().lower())
    m = u and db.q1("SELECT firm_id FROM memberships WHERE user_id=? ORDER BY created_at LIMIT 1", u["id"])
    if not m:
        raise HTTPException(404, "Demo account not found")
    token = auth.create_session(u["id"], m["firm_id"])
    _set_cookie(response, token)
    return {"user_id": u["id"], "firm_id": m["firm_id"], "token": token}


@app.post("/api/auth/logout")
def logout(response: Response, c: Caller = Depends(me)):
    auth.drop_session(c.token)
    response.delete_cookie("pd_session")
    return {"ok": True}


class SwitchFirmIn(BaseModel):
    firm_id: str


@app.post("/api/auth/switch-firm")
def switch_firm(body: SwitchFirmIn, response: Response, c: Caller = Depends(me)):
    if not db.q1("SELECT 1 FROM memberships WHERE user_id=? AND firm_id=?", c.user_id, body.firm_id):
        raise HTTPException(403, "You are not a member of that firm")
    auth.drop_session(c.token)
    token = auth.create_session(c.user_id, body.firm_id)
    _set_cookie(response, token)
    return {"firm_id": body.firm_id, "token": token}


@app.get("/api/me")
def get_me(c: Caller = Depends(me)):
    firms = db.q("""SELECT f.id, f.name, m.role FROM memberships m JOIN firms f ON f.id=m.firm_id
                    WHERE m.user_id=? ORDER BY f.name""", c.user_id)
    return {"user": {"id": c.user_id, "email": c.email, "name": c.name},
            "firm": {"id": c.firm_id, "name": c.firm_name, "role": c.role},
            "firms": [dict(f) for f in firms],
            "clients": [{"id": x["id"], "name": x["name"]} for x in auth.accessible_clients(c)]}


# ------------------------------------------------------- firm & clients ---
@app.get("/api/firm/members")
def members(c: Caller = Depends(me)):
    auth.require_admin(c)
    rows = db.q("""SELECT u.id, u.email, u.name, m.role, m.client_id FROM memberships m JOIN users u ON u.id=m.user_id
                   WHERE m.firm_id=? ORDER BY m.role, u.name""", c.firm_id)
    out = []
    for r in rows:
        assigned = db.q("""SELECT cl.id, cl.name FROM assignments a JOIN clients cl ON cl.id=a.client_id
                           WHERE a.user_id=? AND cl.firm_id=?""", r["id"], c.firm_id)
        out.append({**dict(r), "assigned_clients": [dict(a) for a in assigned]})
    return out


class MemberIn(BaseModel):
    email: str
    name: str
    role: str = Field(pattern="^(admin|accountant|client)$")
    client_id: str | None = None
    temporary_password: str | None = Field(default=None, min_length=8)


@app.post("/api/firm/members")
def add_member(body: MemberIn, c: Caller = Depends(me)):
    """Invite = the owner/admin creates the account (or adds an existing user)
    with a temporary password shared out of band. Email delivery is out of scope."""
    auth.require_admin(c)
    if body.role == "client":
        if not body.client_id:
            raise HTTPException(400, "A client user must be bound to a client workspace")
        auth.require_client(c, body.client_id)
    import secrets
    temp = None
    with db.tx() as conn:
        u = conn.execute("SELECT id FROM users WHERE email=?", (body.email.strip().lower(),)).fetchone()
        if u is None:
            temp = body.temporary_password or secrets.token_urlsafe(9)
            uid = auth.create_user(conn, body.email, body.name, temp)
        else:
            uid = u["id"]
        if conn.execute("SELECT 1 FROM memberships WHERE firm_id=? AND user_id=?", (c.firm_id, uid)).fetchone():
            raise HTTPException(409, "Already a member of this firm")
        conn.execute("INSERT INTO memberships(firm_id, user_id, role, client_id, created_at) VALUES (?,?,?,?,?)",
                     (c.firm_id, uid, body.role, body.client_id if body.role == "client" else None, db.now()))
    return {"user_id": uid, "temporary_password": temp}


@app.get("/api/clients")
def list_clients(c: Caller = Depends(me)):
    out = []
    for cl in auth.accessible_clients(c):
        counts = {r["status"]: r["n"] for r in db.q(
            "SELECT status, COUNT(*) n FROM documents WHERE client_id=? GROUP BY status", cl["id"])}
        out.append({"id": cl["id"], "name": cl["name"], "documents": counts})
    return out


class ClientIn(BaseModel):
    name: str = Field(min_length=1, max_length=120)


@app.post("/api/clients")
def create_client(body: ClientIn, c: Caller = Depends(me)):
    auth.require_admin(c)
    cid = db.new_id("cl")
    with db.tx() as conn:
        conn.execute("INSERT INTO clients(id, firm_id, name, created_at) VALUES (?,?,?,?)",
                     (cid, c.firm_id, body.name.strip(), db.now()))
    return {"id": cid, "name": body.name.strip()}


class AssignIn(BaseModel):
    user_id: str


@app.post("/api/clients/{client_id}/assignments")
def assign(client_id: str, body: AssignIn, c: Caller = Depends(me)):
    auth.require_admin(c)
    auth.require_client(c, client_id)
    m = db.q1("SELECT role FROM memberships WHERE firm_id=? AND user_id=?", c.firm_id, body.user_id)
    if m is None:
        raise HTTPException(404, "No such member in this firm")
    if m["role"] != "accountant":
        raise HTTPException(400, "Only accountants are assigned; owners/admins see every client")
    with db.tx() as conn:
        conn.execute("INSERT OR IGNORE INTO assignments(client_id, user_id, created_at) VALUES (?,?,?)",
                     (client_id, body.user_id, db.now()))
    return {"ok": True}


@app.delete("/api/clients/{client_id}/assignments/{user_id}")
def unassign(client_id: str, user_id: str, c: Caller = Depends(me)):
    auth.require_admin(c)
    auth.require_client(c, client_id)
    with db.tx() as conn:
        conn.execute("DELETE FROM assignments WHERE client_id=? AND user_id=?", (client_id, user_id))
    return {"ok": True}


# -------------------------------------------------------------- uploads ---
def _doc_out(d) -> dict:
    return {k: d[k] for k in ("id", "client_id", "filename", "mime", "size", "sha256", "status", "stage", "progress",
                              "error_stage", "error_code", "error_message", "retryable", "page_count", "doc_type",
                              "title", "batch_id", "created_at", "updated_at", "ready_at")}


@app.post("/api/clients/{client_id}/documents", status_code=202)
async def upload(client_id: str, files: list[UploadFile] = File(...), simulate: str | None = Form(None),
                 c: Caller = Depends(me)):
    """Accepts a batch. Returns at once with a document id per file; processing
    happens in the background. `simulate` (demo only): transient_once:extract,
    transient_once:index or partial_once:index."""
    auth.require_client(c, client_id)
    if len(files) > config.MAX_FILES_PER_BATCH:
        raise HTTPException(413, f"At most {config.MAX_FILES_PER_BATCH} files per batch")
    if simulate and simulate not in ("transient_once:extract", "transient_once:index", "partial_once:index"):
        raise HTTPException(400, "Unknown simulate value")
    batch = db.new_id("batch")
    results = []
    for f in files:
        data = await f.read(config.MAX_FILE_BYTES + 1)
        results.append(ingest.accept(firm_id=c.firm_id, client_id=client_id, user_id=c.user_id,
                                     filename=f.filename or "upload", data=data, batch_id=batch, fault=simulate))
    return {"batch_id": batch, "results": results}


@app.get("/api/clients/{client_id}/documents")
def list_documents(client_id: str, c: Caller = Depends(me)):
    auth.require_client(c, client_id)
    rows = db.q("SELECT * FROM documents WHERE firm_id=? AND client_id=? ORDER BY created_at DESC", c.firm_id, client_id)
    return [_doc_out(r) for r in rows]


@app.get("/api/documents/{document_id}")
def get_document(document_id: str, c: Caller = Depends(me)):
    d = auth.require_document(c, document_id)
    jobs = db.q("""SELECT stage, status, attempts, max_attempts, last_error, next_run_at, started_at, finished_at
                   FROM jobs WHERE document_id=? ORDER BY created_at""", document_id)
    events = db.q("SELECT stage, event, detail, at FROM job_events WHERE document_id=? ORDER BY id", document_id)
    return {**_doc_out(d), "jobs": [dict(j) for j in jobs], "events": [dict(e) for e in events]}


@app.get("/api/documents/{document_id}/extraction")
def get_extraction(document_id: str, c: Caller = Depends(me)):
    """The JSON export: page transcription, structured fields, tables, warnings."""
    d = auth.require_document(c, document_id)
    e = db.q1("SELECT result_json, extractor_version, created_at FROM extractions WHERE document_id=?", document_id)
    if e is None:
        raise HTTPException(409, f"No extraction yet (status: {d['status']})")
    body = json.loads(e["result_json"])
    body["extractor_version"] = e["extractor_version"]
    body["status"] = d["status"]
    return JSONResponse(body, headers={"Content-Disposition": f'inline; filename="{document_id}.json"'})


@app.get("/api/documents/{document_id}/pages/{page}/image")
def page_image(document_id: str, page: int, c: Caller = Depends(me)):
    d = auth.require_document(c, document_id)
    folder = ingest.file_dir(d["firm_id"], d["client_id"], d["id"])
    if d["mime"] in ("image/png", "image/jpeg"):
        p = folder / "page-1.png"
        if page != 1:
            raise HTTPException(404, "Images have one page")
        if not p.exists():
            raise HTTPException(409, "Page image is produced during extraction")
        return FileResponse(p, media_type="image/png", headers={"Cache-Control": "private, max-age=300"})
    data = ingest.original_path(d).read_bytes()
    if d["page_count"] and not (1 <= page <= d["page_count"]):
        raise HTTPException(404, "No such page")
    try:
        png = render_pdf_page(data, page)
    except Exception:
        raise HTTPException(422, "This page cannot be rendered (damaged file)")
    rot = 0
    e = db.q1("SELECT result_json FROM extractions WHERE document_id=?", document_id)
    if e:
        pages = json.loads(e["result_json"])["pages"]
        rot = next((p["rotation"] for p in pages if p["page"] == page), 0)
    if rot:
        img = Image.open(io.BytesIO(png)).rotate(-rot, expand=True)
        buf = io.BytesIO()
        img.save(buf, "PNG")
        png = buf.getvalue()
    return Response(png, media_type="image/png", headers={"Cache-Control": "private, max-age=300"})


@app.get("/api/documents/{document_id}/file")
def original_file(document_id: str, c: Caller = Depends(me)):
    d = auth.require_document(c, document_id)
    return FileResponse(ingest.original_path(d), media_type=d["mime"], filename=d["filename"])


@app.post("/api/documents/{document_id}/retry")
def retry(document_id: str, c: Caller = Depends(me)):
    auth.require_document(c, document_id)
    r = worker.retry_document(document_id)
    if r == "not_failed":
        raise HTTPException(409, "Only a failed document can be retried")
    if r == "not_retryable":
        raise HTTPException(409, "This file is unreadable; retrying cannot help. Upload a corrected file.")
    return {"status": "queued"}


@app.delete("/api/documents/{document_id}")
def delete(document_id: str, c: Caller = Depends(me)):
    d = auth.require_document(c, document_id)
    if d["status"] in ("processing",):
        raise HTTPException(409, "Wait until processing finishes")
    ingest.delete_document(d)
    return {"deleted": document_id}


@app.get("/api/clients/{client_id}/export")
def export_client(client_id: str, c: Caller = Depends(me)):
    """Structured data for every ready document in the workspace (no page text)."""
    cl = auth.require_client(c, client_id)
    docs = []
    for d in db.q("SELECT * FROM documents WHERE firm_id=? AND client_id=? AND status='ready'", c.firm_id, client_id):
        e = db.q1("SELECT result_json FROM extractions WHERE document_id=?", d["id"])
        r = json.loads(e["result_json"]) if e else {}
        docs.append({"document": _doc_out(d), "doc_type": r.get("doc_type"), "fields": r.get("fields"),
                     "parties": r.get("parties"), "invoice": r.get("invoice"), "warnings": r.get("warnings")})
    return {"client": {"id": cl["id"], "name": cl["name"]}, "documents": docs}


# ----------------------------------------------------------------- chat ---
class ChatIn(BaseModel):
    question: str = Field(min_length=2, max_length=1000)
    document_id: str | None = None
    session_id: str | None = None
    use_cache: bool = True


@app.post("/api/clients/{client_id}/chat")
def chat(client_id: str, body: ChatIn, c: Caller = Depends(me)):
    auth.require_client(c, client_id)
    if body.document_id:
        d = auth.require_document(c, body.document_id)
        if d["client_id"] != client_id:
            raise HTTPException(404, "Document not found in this client workspace")
    # a chat session belongs to one user AND one client; never reused elsewhere
    sess = None
    if body.session_id:
        sess = db.q1("SELECT * FROM chat_sessions WHERE id=? AND user_id=? AND client_id=? AND firm_id=?",
                     body.session_id, c.user_id, client_id, c.firm_id)
    if sess is None:
        sid = db.new_id("chat")
        with db.tx() as conn:
            conn.execute("INSERT INTO chat_sessions(id, user_id, firm_id, client_id, created_at) VALUES (?,?,?,?,?)",
                         (sid, c.user_id, c.firm_id, client_id, db.now()))
    else:
        sid = sess["id"]
    prev = db.q1("""SELECT content_json FROM chat_messages WHERE session_id=? AND role='user'
                    ORDER BY id DESC LIMIT 1""", sid)
    prev_q = json.loads(prev["content_json"])["question"] if prev else None
    resp = ask(c.firm_id, client_id, body.question, body.document_id, prev_q, use_cache=body.use_cache)
    with db.tx() as conn:
        conn.execute("INSERT INTO chat_messages(session_id, role, content_json, created_at) VALUES (?,?,?,?)",
                     (sid, "user", json.dumps({"question": body.question, "document_id": body.document_id}), db.now()))
        conn.execute("INSERT INTO chat_messages(session_id, role, content_json, created_at) VALUES (?,?,?,?)",
                     (sid, "assistant", json.dumps(resp), db.now()))
    resp["session_id"] = sid
    return resp


@app.get("/api/clients/{client_id}/chat/{session_id}")
def chat_history(client_id: str, session_id: str, c: Caller = Depends(me)):
    auth.require_client(c, client_id)
    s = db.q1("SELECT * FROM chat_sessions WHERE id=? AND user_id=? AND client_id=? AND firm_id=?",
              session_id, c.user_id, client_id, c.firm_id)
    if s is None:
        raise HTTPException(404, "Chat not found")
    msgs = db.q("SELECT role, content_json, created_at FROM chat_messages WHERE session_id=? ORDER BY id", session_id)
    return [{"role": m["role"], "content": json.loads(m["content_json"]), "at": m["created_at"]} for m in msgs]


@app.get("/api/clients/{client_id}/search")
def search(client_id: str, q: str, document_id: str | None = None, c: Caller = Depends(me)):
    """Ranked evidence only (no answer composition, no cache)."""
    auth.require_client(c, client_id)
    from .search.retrieve import concept_groups, retrieve
    groups, types = concept_groups(q)
    hits = retrieve(c.firm_id, client_id, groups, [document_id] if document_id else None, doc_types=types)
    return [{"document_id": h.document_id, "filename": h.filename, "page": h.page, "section": h.section,
             "text": h.text, "score": round(h.score, 3), "coverage": round(h.coverage, 3), "matched": h.matched,
             "boxes": h.boxes} for h in hits[:20]]


# ------------------------------------------------------------ operations ---
@app.get("/api/ops/metrics")
def metrics(c: Caller = Depends(me)):
    """Backlog and latency signals for the caller's firm (global numbers are
    aggregated in the same way by an operator endpoint in production)."""
    auth.require_admin(c)
    now = db.now()
    q = db.q("""SELECT stage, status, COUNT(*) n, MIN(created_at) oldest FROM jobs WHERE firm_id=?
                GROUP BY stage, status""", c.firm_id)
    backlog = [{"stage": r["stage"], "status": r["status"], "count": r["n"],
                "oldest_age_s": round(now - r["oldest"], 1) if r["status"] == "queued" else None} for r in q]
    done = db.q("""SELECT stage, finished_at - started_at AS d FROM jobs WHERE firm_id=? AND status='done'
                   AND finished_at > ?""", c.firm_id, now - 3600)
    lat = {}
    for st in ("extract", "index"):
        ds = sorted(r["d"] for r in done if r["stage"] == st and r["d"] is not None)
        if ds:
            lat[st] = {"n": len(ds), "p50_s": round(statistics.median(ds), 2), "max_s": round(ds[-1], 2)}
    ql = [r for r in db.q("SELECT cache, ms FROM query_log WHERE firm_id=? AND at > ?", c.firm_id, now - 3600)]
    ms = sorted(r["ms"] for r in ql)
    queries = {"n": len(ql), "cache_hits": sum(1 for r in ql if r["cache"] == "hit")}
    if ms:
        queries.update(p50_ms=round(ms[len(ms) // 2], 1), p95_ms=round(ms[int(len(ms) * 0.95) - 1 if len(ms) > 1 else 0], 1))
    failed = db.q("SELECT error_stage, error_code, COUNT(*) n FROM documents WHERE firm_id=? AND status='failed' "
                  "GROUP BY error_stage, error_code", c.firm_id)
    return {"backlog": backlog, "job_latency_last_hour": lat, "queries_last_hour": queries,
            "failed_documents": [dict(f) for f in failed]}


@app.get("/healthz")
def healthz():
    db.q1("SELECT 1")
    return {"ok": True}


# --------------------------------------------------------------- static ---
app.mount("/static", StaticFiles(directory=STATIC), name="static")


@app.api_route("/", methods=["GET", "HEAD"], response_class=HTMLResponse)
def index():
    return HTMLResponse((STATIC / "index.html").read_text(), headers={"Cache-Control": "no-cache"})

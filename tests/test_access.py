"""Tenant isolation and client-level access on every data route."""
import pytest
from fastapi.testclient import TestClient

from practice_desk.api import app

from .conftest import PASSWORD, login


def routes(client_id, doc_id):
    return [
        ("GET", f"/api/clients/{client_id}/documents", None),
        ("GET", f"/api/documents/{doc_id}", None),
        ("GET", f"/api/documents/{doc_id}/extraction", None),
        ("GET", f"/api/documents/{doc_id}/pages/1/image", None),
        ("GET", f"/api/documents/{doc_id}/file", None),
        ("GET", f"/api/clients/{client_id}/search?q=steel", None),
        ("GET", f"/api/clients/{client_id}/export", None),
        ("POST", f"/api/clients/{client_id}/chat", {"question": "Who supplied our steel?"}),
        ("POST", f"/api/documents/{doc_id}/retry", None),
        ("DELETE", f"/api/documents/{doc_id}", None),
    ]


def call(c, method, url, body):
    return c.request(method, url, json=body) if body else c.request(method, url)


def test_unassigned_member_of_same_firm_is_denied(world):
    dev = login(TestClient(app), "dev@a.example")  # assigned to Meridian only
    jun, doc = world["ids"]["Juniper"], world["docs"]["01_steel_tax_invoice.pdf"]
    for method, url, body in routes(jun, doc):
        r = call(dev, method, url, body)
        assert r.status_code == 403, (method, url, r.status_code)
    assert jun not in [c["id"] for c in dev.get("/api/clients").json()]


def test_member_of_another_firm_cannot_see_the_client_exists(world):
    solo = login(TestClient(app), "solo@b.example")
    jun, doc = world["ids"]["Juniper"], world["docs"]["01_steel_tax_invoice.pdf"]
    for method, url, body in routes(jun, doc):
        r = call(solo, method, url, body)
        assert r.status_code == 404, (method, url, r.status_code)


def test_assigned_accountant_and_client_user(world):
    maya = login(TestClient(app), "maya@a.example")
    jun, mer = world["ids"]["Juniper"], world["ids"]["Meridian"]
    assert maya.get(f"/api/clients/{jun}/documents").status_code == 200
    assert maya.get(f"/api/clients/{mer}/documents").status_code == 403
    cu = login(TestClient(app), "cu@a.example")
    assert [c["id"] for c in cu.get("/api/clients").json()] == [jun]
    assert cu.get(f"/api/clients/{jun}/documents").status_code == 200
    assert cu.post(f"/api/clients/{jun}/chat", json={"question": "Who supplied our timber?"}).status_code == 200
    assert cu.get(f"/api/clients/{mer}/documents").status_code == 403
    assert cu.post("/api/clients", json={"name": "x"}).status_code == 403


def test_signup_never_joins_an_existing_firm(world):
    c = TestClient(app)
    r = c.post("/api/auth/signup", json={"email": "new@x.example", "password": PASSWORD, "name": "New",
                                         "firm_name": "Firm A"})  # same NAME as an existing firm
    assert r.status_code == 200
    assert r.json()["firm_id"] != world["ids"]["firm_a"]
    me = c.get("/api/me").json()
    assert me["firm"]["role"] == "owner" and me["clients"] == []
    assert c.get(f"/api/clients/{world['ids']['Juniper']}/documents").status_code == 404
    # existing email cannot be re-registered into a new firm to gain access
    assert c.post("/api/auth/signup", json={"email": "maya@a.example", "password": PASSWORD, "name": "x",
                                            "firm_name": "y"}).status_code == 409


def test_chat_session_is_not_reused_across_clients(world):
    maya = login(TestClient(app), "maya@a.example")
    a = maya.post(f"/api/clients/{world['ids']['Cedar']}/chat",
                  json={"question": "What is the claim deadline for a delayed temperature-controlled shipment?"}).json()
    b = maya.post(f"/api/clients/{world['ids']['Juniper']}/chat",
                  json={"question": "Does it state a different deadline?", "session_id": a["session_id"]}).json()
    assert b["session_id"] != a["session_id"]
    assert b["query"]["carried_from_previous_question"] == []  # nothing from Cedar leaks in
    assert maya.get(f"/api/clients/{world['ids']['Juniper']}/chat/{a['session_id']}").status_code == 404


def test_document_filter_must_belong_to_the_client(world):
    owner = world["owner"]
    r = owner.post(f"/api/clients/{world['ids']['Juniper']}/chat",
                   json={"question": "steel", "document_id": world["docs"]["01_steel_distributor_invoice.pdf"]})
    assert r.status_code == 404


@pytest.mark.parametrize("role_email", ["maya@a.example", "dev@a.example"])
def test_non_admins_cannot_manage_firm(world, role_email):
    c = login(TestClient(app), role_email)
    assert c.get("/api/firm/members").status_code == 403
    assert c.post("/api/firm/members", json={"email": "z@z.example", "name": "z", "role": "admin"}).status_code == 403


def test_demo_login_is_off_by_default_and_never_works_for_real_accounts(world, monkeypatch):
    from practice_desk import config
    c = TestClient(app)
    assert c.get("/api/demo/accounts").status_code == 404
    assert c.post("/api/auth/demo-login", json={"email": "owner@abacuslane.example"}).status_code == 404
    monkeypatch.setattr(config, "DEMO_LOGIN", True)
    # a real (non-demo) account can never be entered without its password
    assert c.post("/api/auth/demo-login", json={"email": "maya@a.example"}).status_code == 403
    assert c.post("/api/auth/demo-login", json={"email": "owner@a.example"}).status_code == 403
    assert c.get("/api/me").status_code == 401

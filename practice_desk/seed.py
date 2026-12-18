"""Demo data: two independent firms, four client workspaces in the first firm,
one in the second, users in every role, and the fixture files uploaded
through the normal upload path (so they go through the real queue).

All names are fictional and all e-mail addresses use the reserved .example
domain. The shared demo password comes from PD_DEMO_PASSWORD; if it is not
set a random one is generated and printed once to the server log.
"""
from __future__ import annotations

import logging
import secrets

from . import auth, config, db, ingest

log = logging.getLogger("practice_desk.seed")

FIRMS = [
    {
        "name": "Abacus Lane Accountants (demo)",
        "users": [
            ("owner@abacuslane.example", "Avery (owner)", "owner", None),
            ("maya@abacuslane.example", "Maya (accountant)", "accountant", None),
            ("dev@abacuslane.example", "Dev (accountant)", "accountant", None),
            ("juniper.user@client.example", "Juniper Transit (client user)", "client", "Juniper Transit"),
        ],
        "clients": {
            "Juniper Transit": ["01_Juniper_Transit/01_steel_tax_invoice.pdf",
                                "01_Juniper_Transit/02_timber_handwritten_scan.pdf",
                                "01_Juniper_Transit/03_safety_footwear_invoice.pdf",
                                "04_OCR_And_Recovery/01_text_invoice.pdf"],
            "Meridian Venue Works": ["02_Meridian_Venue_Works/01_steel_distributor_invoice.pdf",
                                     "02_Meridian_Venue_Works/02_credit_note_with_original_reference.pdf",
                                     "02_Meridian_Venue_Works/03_manufacturer_registration_scan.pdf",
                                     "02_Meridian_Venue_Works/04_GST_sectionwise_invoice_register.pdf"],
            "Cedar Fulfilment": ["03_Cedar_Fulfilment/01_cold_chain_service_notice.pdf",
                                 "03_Cedar_Fulfilment/02_vendor_agreement_24_pages.pdf",
                                 "03_Cedar_Fulfilment/03_mixed_packet_handwritten_receiving_log.pdf"],
            "OCR & Recovery Lab": ["04_OCR_And_Recovery/timber_invoice_handwritten_page.png",
                                   "04_OCR_And_Recovery/timber_invoice_handwritten_rotated.jpg",
                                   "04_OCR_And_Recovery/corrupted_invoice_expected_failure.pdf"],
        },
        # accountant -> assigned clients
        "assign": {"maya@abacuslane.example": ["Juniper Transit", "Cedar Fulfilment", "OCR & Recovery Lab"],
                   "dev@abacuslane.example": ["Meridian Venue Works"]},
    },
    {
        "name": "Brightwater Tax Studio (demo)",
        "users": [("solo@brightwater.example", "Sam (solo practitioner)", "owner", None)],
        "clients": {"Pine Studio": ["04_OCR_And_Recovery/03_scanned_invoice.png"]},
        "assign": {},
    },
]


def demo_password() -> str:
    if config.DEMO_PASSWORD:
        return config.DEMO_PASSWORD
    pw = secrets.token_urlsafe(10)
    log.warning("PD_DEMO_PASSWORD not set; generated demo password for this run: %s", pw)
    return pw


def seed_demo(upload_files: bool = True) -> dict | None:
    db.init()
    if db.q1("SELECT 1 FROM firms LIMIT 1"):
        return None  # already seeded (or real data present)
    pw = demo_password()
    made: dict = {"firms": {}, "clients": {}, "users": {}}
    uploads = []
    with db.tx() as conn:
        for f in FIRMS:
            firm_id = None
            clients: dict[str, str] = {}
            for email, name, role, client_name in f["users"]:
                uid = auth.create_user(conn, email, name, pw)
                made["users"][email] = uid
                if role == "owner":
                    firm_id = auth.create_firm_with_owner(conn, f["name"], uid)
                    made["firms"][f["name"]] = firm_id
                    for cname in f["clients"]:
                        cid = db.new_id("cl")
                        conn.execute("INSERT INTO clients(id, firm_id, name, created_at) VALUES (?,?,?,?)",
                                     (cid, firm_id, cname, db.now()))
                        clients[cname] = cid
                        made["clients"][(f["name"], cname)] = cid
                else:
                    conn.execute(
                        "INSERT INTO memberships(firm_id, user_id, role, client_id, created_at) VALUES (?,?,?,?,?)",
                        (firm_id, uid, role, clients.get(client_name), db.now()))
            for email, cnames in f["assign"].items():
                for cname in cnames:
                    conn.execute("INSERT INTO assignments(client_id, user_id, created_at) VALUES (?,?,?)",
                                 (clients[cname], made["users"][email], db.now()))
            owner = made["users"][f["users"][0][0]]
            for cname, files in f["clients"].items():
                uploads += [(firm_id, clients[cname], owner, p) for p in files]
    if upload_files:
        for firm_id, client_id, uid, rel in uploads:
            path = config.FIXTURES_DIR / rel
            try:
                data = path.read_bytes()
            except OSError as e:
                log.warning("demo fixture %s not uploaded: %s", rel, e)
                continue
            ingest.accept(firm_id=firm_id, client_id=client_id, user_id=uid, filename=path.name,
                          data=data, batch_id="seed")
    log.info("demo data seeded: %d firms, %d uploads queued", len(FIRMS), len(uploads))
    return made


def restore_prebuilt() -> bool:
    """Copy the build-time demo database and files into an empty data directory.
    Free hosts wipe the disk on restart; this makes every cold start ready
    immediately instead of re-running OCR on all fixtures."""
    import shutil
    src = config.PREBUILT_DIR
    if not src or not (src / config.DB_PATH.name).exists() or config.DB_PATH.exists():
        return False
    config.DATA_DIR.mkdir(parents=True, exist_ok=True)
    shutil.copytree(src, config.DATA_DIR, dirs_exist_ok=True)
    log.info("restored pre-processed demo data from %s", src)
    return True


def reset_demo_passwords() -> None:
    """The prebuilt database was made without the real demo password (it is a
    runtime secret); set it now on the seeded demo accounts."""
    pw = demo_password()
    emails = [u[0] for f in FIRMS for u in f["users"]]
    with db.tx() as conn:
        for e in emails:
            conn.execute("UPDATE users SET password_hash=? WHERE email=?", (auth.hash_password(pw), e))


# What each demo account is for, shown on the sign-in page when PD_DEMO_LOGIN=1
DEMO_ROLES = {
    "owner@abacuslane.example": "Firm owner: all 4 clients, members, queue metrics",
    "maya@abacuslane.example": "Accountant: Juniper Transit, Cedar Fulfilment, OCR & Recovery Lab",
    "dev@abacuslane.example": "Accountant: Meridian Venue Works only (try a Juniper link: 403)",
    "juniper.user@client.example": "Client user: Juniper Transit only",
    "solo@brightwater.example": "Second firm, solo practice: Pine Studio (Abacus Lane links: 404)",
}


def demo_accounts() -> list[dict]:
    out = []
    for f in FIRMS:
        for email, name, role, _ in f["users"]:
            out.append({"email": email, "name": name, "role": role, "firm": f["name"],
                        "can": DEMO_ROLES.get(email, "")})
    return out

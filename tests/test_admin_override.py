"""Admin override tests: tables visibility, waiting list admit/reject, manual seat.

Run from the project root:  python -m pytest -q
"""
import uuid

from fastapi.testclient import TestClient

from app import auth, db, schema
from app.main import app

client = TestClient(app)


def _admin(email="admin@example.com", name="Admin User"):
    uid = db.execute_returning_id(
        "INSERT INTO users (hotel_id, role, email, name, password_hash, active, created_at) "
        "VALUES (1, 'admin', ?, ?, ?, 1, ?)",
        (email.lower(), name, auth.hash_password("pw"), auth.now_iso()),
    )
    return uid, email.lower()


def _customer(email="c@example.com", name="Customer", phone="0712345678"):
    email = email.lower()
    uid = db.execute_returning_id(
        "INSERT INTO users (hotel_id, role, email, name, active, created_at) "
        "VALUES (1, 'customer', ?, ?, 1, ?)",
        (email, name, auth.now_iso()),
    )
    db.execute(
        "INSERT INTO customers (email, full_name, phone, created_at) VALUES (?, ?, ?, ?)",
        (email, name, phone, auth.now_iso()),
    )
    return uid, email


def _table(name="T1", token=None):
    token = token or ("tok_" + uuid.uuid4().hex)
    tid = db.execute_returning_id(
        "INSERT INTO tables (hotel_id, name, token, status, active, created_at) "
        "VALUES (1, ?, ?, 'free', 1, ?)",
        (name, token, auth.now_iso()),
    )
    return tid, token


def _login_admin(admin_uid):
    client.cookies.clear()
    client.cookies.set(auth.ADMIN_COOKIE_NAME, auth.create_session(admin_uid))


def _login_customer(uid):
    client.cookies.clear()
    client.cookies.set(auth.COOKIE_NAME, auth.create_session(uid))


def _open_and_join(admin_uid, host_id, guest_id, token):
    _login_customer(host_id)
    host_res = client.post("/table-session/join", json={"table_token": token}).json()
    assert host_res["status"] == "joined"
    sid = host_res["session_id"]

    _login_customer(guest_id)
    client.post("/table-session/join", json={"table_token": token})  # occupied
    client.post("/table-session/join-anyway", json={"table_token": token})
    _login_admin(admin_uid)
    return sid


# ---------------------------------------------------------------------------
# 1. Admin visibility: host + seated guests on /admin/tables
# ---------------------------------------------------------------------------
def test_admin_tables_shows_host_and_guests():
    schema.create_all()
    admin_uid, _ = _admin()
    host_id, host_email = _customer("host@example.com", "Frank Host")
    guest_id, guest_email = _customer("guest@example.com", "Grace Guest")
    tid, token = _table("Table 7")

    sid = _open_and_join(admin_uid, host_id, guest_id, token)

    _login_admin(admin_uid)
    r = client.get("/admin/tables")
    assert r.status_code == 200
    tables = r.json()
    t = next(x for x in tables if x["id"] == tid)
    assert t["session_status"] == "open"
    assert t["session_id"] is not None
    assert len(t["guests"]) == 2
    names = [g["name"] for g in t["guests"]]
    assert "Frank Host" in names
    assert "Grace Guest" in names
    emails = [g["email"] for g in t["guests"]]
    assert host_email in emails
    assert guest_email in emails


def test_admin_tables_no_host_when_empty():
    schema.create_all()
    admin_uid, _ = _admin()
    tid, _ = _table("Empty Table")

    _login_admin(admin_uid)
    tables = client.get("/admin/tables").json()
    t = next(x for x in tables if x["id"] == tid)
    assert t["host_name"] is None
    assert t["host_email"] is None
    assert t["guests"] == []


# ---------------------------------------------------------------------------
# 2. Waiting list admit/reject override by admin
# ---------------------------------------------------------------------------
def test_admin_admit_waiting_guest():
    schema.create_all()
    admin_uid, _ = _admin()
    host_id, _ = _customer("h@example.com", "Host")
    guest_id, guest_email = _customer("g@example.com", "Guest")
    tid, token = _table("Table 7")

    # Host creates an open session.
    _login_customer(host_id)
    sid = client.post("/table-session/join", json={"table_token": token}).json()["session_id"]

    # Manually insert a pending guest (simulating a pre-gatekeeper join request).
    member_id = db.execute_returning_id(
        "INSERT INTO table_session_members (session_id, customer_id, role, status, joined_at) "
        "VALUES (?, ?, 'guest', 'pending', ?)",
        (sid, guest_id, auth.now_iso()),
    )

    _login_admin(admin_uid)
    wl = client.get("/admin/waiting-list").json()
    assert len(wl) == 1
    assert wl[0]["guest_email"] == guest_email
    assert wl[0]["table_name"] == "Table 7"
    assert wl[0]["member_id"] == member_id

    r = client.post(f"/admin/waiting-list/{member_id}/admit")
    assert r.status_code == 200, r.text

    # Guest now approved; no longer pending.
    wl2 = client.get("/admin/waiting-list").json()
    assert wl2 == []
    m = db.query_one("SELECT status FROM table_session_members WHERE id = ?", (member_id,))
    assert m["status"] == "approved"


def test_admin_reject_waiting_guest():
    schema.create_all()
    admin_uid, _ = _admin()
    host_id, _ = _customer("h@example.com", "Host")
    guest_id, _ = _customer("g@example.com", "Guest")
    tid, token = _table("Table 7")

    _login_customer(host_id)
    sid = client.post("/table-session/join", json={"table_token": token}).json()["session_id"]

    # Manually insert a pending guest.
    member_id = db.execute_returning_id(
        "INSERT INTO table_session_members (session_id, customer_id, role, status, joined_at) "
        "VALUES (?, ?, 'guest', 'pending', ?)",
        (sid, guest_id, auth.now_iso()),
    )

    _login_admin(admin_uid)
    assert client.get("/admin/waiting-list").json()[0]["member_id"] == member_id

    assert client.post(f"/admin/waiting-list/{member_id}/reject").status_code == 200
    assert client.get("/admin/waiting-list").json() == []
    m = db.query_one("SELECT status FROM table_session_members WHERE id = ?", (member_id,))
    assert m["status"] == "declined"


def test_admin_admit_records_audit_log():
    schema.create_all()
    admin_uid, _ = _admin()
    host_id, _ = _customer("h@example.com", "Host")
    guest_id, _ = _customer("g@example.com", "Guest")
    tid, token = _table("Table 7")

    _login_customer(host_id)
    sid = client.post("/table-session/join", json={"table_token": token}).json()["session_id"]

    # Manually insert a pending guest.
    member_id = db.execute_returning_id(
        "INSERT INTO table_session_members (session_id, customer_id, role, status, joined_at) "
        "VALUES (?, ?, 'guest', 'pending', ?)",
        (sid, guest_id, auth.now_iso()),
    )

    _login_admin(admin_uid)
    client.post(f"/admin/waiting-list/{member_id}/admit")

    logs = db.query_all(
        "SELECT action FROM audit_log WHERE action = 'admin_admit_guest'")
    assert len(logs) == 1


# ---------------------------------------------------------------------------
# 3. Manual guest seating via admin
# ---------------------------------------------------------------------------
def test_admin_manual_seat_guest_creates_customer():
    schema.create_all()
    admin_uid, _ = _admin()
    tid, token = _table()

    _login_admin(admin_uid)
    r = client.post(
        f"/admin/tables/{tid}/seat-guest",
        json={"email": "newguest@example.com", "full_name": "New Guest"},
    )
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["ok"] is True
    assert body["customer_id"] is not None

    # Guest is an approved member of the open session.
    sess = db.query_one(
        "SELECT id FROM table_sessions WHERE table_id = ? AND status = 'open'",
        (tid,))
    m = db.query_one(
        "SELECT status, role FROM table_session_members "
        "WHERE session_id = ? AND customer_id = ?",
        (sess["id"], body["customer_id"]))
    assert m["status"] == "approved"
    assert m["role"] == "guest"

    # customers + users rows created.
    assert db.query_one("SELECT id FROM customers WHERE email = 'newguest@example.com'")
    assert db.query_one("SELECT id FROM users WHERE email = 'newguest@example.com'")


def test_admin_manual_seat_reuses_existing_customer():
    schema.create_all()
    admin_uid, _ = _admin()
    cust_id, email = _customer("existing@example.com", "Existing User")
    tid, token = _table()

    _login_admin(admin_uid)
    r = client.post(
        f"/admin/tables/{tid}/seat-guest",
        json={"email": email, "full_name": "Existing User"},
    )
    assert r.status_code == 200
    assert r.json()["customer_id"] == cust_id


def test_admin_manual_seat_nonexistent_table_404():
    schema.create_all()
    admin_uid, _ = _admin()
    _login_admin(admin_uid)
    r = client.post("/admin/tables/99999/seat-guest",
                    json={"email": "x@example.com"})
    assert r.status_code == 404


def test_admin_can_approve_member_override_host():
    """Admin can call /approve on any member even though not the host."""
    schema.create_all()
    admin_uid, _ = _admin()
    host_id, _ = _customer("h@example.com", "Host")
    guest_id, _ = _customer("g@example.com", "Guest")
    tid, token = _table()

    _login_customer(host_id)
    sid = client.post("/table-session/join", json={"table_token": token}).json()["session_id"]
    _login_customer(guest_id)
    client.post("/table-session/join", json={"table_token": token})  # occupied
    client.post("/table-session/join-anyway", json={"table_token": token})

    member_id = db.query_one(
        "SELECT id FROM table_session_members WHERE session_id = ? AND customer_id = ?",
        (sid, guest_id))["id"]

    # Admin approves (not the host).
    _login_admin(admin_uid)
    assert client.post("/table-session/approve", json={"member_id": member_id, "approve": True}).status_code == 200
    m = db.query_one("SELECT status FROM table_session_members WHERE id = ?", (member_id,))
    assert m["status"] == "approved"


def test_guest_still_cannot_approve():
    """Guest (not host, not admin) cannot approve — existing flow preserved."""
    schema.create_all()
    host_id, _ = _customer("h@example.com", "Host")
    guest_id, _ = _customer("g@example.com", "Guest")
    tid, token = _table()

    _login_customer(host_id)
    sid = client.post("/table-session/join", json={"table_token": token}).json()["session_id"]
    _login_customer(guest_id)
    client.post("/table-session/join", json={"table_token": token})  # occupied
    client.post("/table-session/join-anyway", json={"table_token": token})
    member_id = db.query_one(
        "SELECT id FROM table_session_members WHERE session_id = ? AND customer_id = ?",
        (sid, guest_id))["id"]

    _login_customer(guest_id)
    assert client.post("/table-session/approve", json={"member_id": member_id}).status_code == 403

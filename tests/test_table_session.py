"""Table Session tests: open joining, occupied prompt, join-anyway, pay-for,
checkout, chat, and admin close table.

Run from the project root:  python -m pytest -q
"""
import uuid

from fastapi.testclient import TestClient

from app import auth, db, schema
from app.main import app

client = TestClient(app)


def _customer(email=None, name=None):
    if email is None and name is None:
        email = f"{uuid.uuid4().hex[:8]}@e.com"
    elif name is None and "@" not in str(email):
        # Called as _customer("Name") - treat first arg as name
        name = email
        email = f"{uuid.uuid4().hex[:8]}@e.com"
    if name is None:
        name = email.split("@")[0]
    email = email.lower()
    uid = db.execute_returning_id(
        "INSERT INTO users (hotel_id, role, email, name, active, created_at) "
        "VALUES (1, 'customer', ?, ?, 1, ?)",
        (email, name, auth.now_iso()),
    )
    db.execute(
        "INSERT INTO customers (email, full_name, phone, created_at) VALUES (?, ?, ?, ?)",
        (email, name, "0712345678", auth.now_iso()),
    )
    return uid, email


def _admin(email="admin@example.com", name="Admin User"):
    uid = db.execute_returning_id(
        "INSERT INTO users (hotel_id, role, email, name, password_hash, active, created_at) "
        "VALUES (1, 'admin', ?, ?, ?, 1, ?)",
        (email.lower(), name, auth.hash_password("pw"), auth.now_iso()),
    )
    return uid, email.lower()


def _login(uid):
    client.cookies.clear()
    client.cookies.set(auth.COOKIE_NAME, auth.create_session(uid))


def _login_admin(admin_uid):
    client.cookies.clear()
    client.cookies.set(auth.ADMIN_COOKIE_NAME, auth.create_session(admin_uid))


def _table(name="T1"):
    token = "tok_" + uuid.uuid4().hex
    tid = db.execute_returning_id(
        "INSERT INTO tables (hotel_id, name, token, status, active, created_at) "
        "VALUES (1, ?, ?, 'free', 1, ?)",
        (name, token, auth.now_iso()),
    )
    return tid, token


def _order_with_item(session_id, table_id, customer_id, price):
    oid = db.execute_returning_id(
        "INSERT INTO orders (hotel_id, table_id, session_id, user_id, status, created_at) "
        "VALUES (1, ?, ?, ?, 'placed', ?)",
        (table_id, session_id, customer_id, auth.now_iso()),
    )
    db.execute(
        "INSERT INTO order_items (order_id, menu_item_id, name_snapshot, price_kes, qty, status) "
        "VALUES (?, NULL, 'X', ?, 1, 'placed')",
        (oid, price),
    )
    return oid


# ---------------------------------------------------------------------------
# 1. Open joining: first customer joins immediately
# ---------------------------------------------------------------------------
def test_first_customer_joins_immediately():
    schema.create_all()
    host_id, _ = _customer("Frank")
    tid, token = _table()

    _login(host_id)
    j = client.post("/table-session/join", json={"table_token": token}).json()
    assert j["status"] == "joined"
    assert j["session_id"] is not None
    # First member is the only member.
    assert len(j["members"]) == 1
    assert j["members"][0]["full_name"] == "Frank"


# ---------------------------------------------------------------------------
# 2. Second customer sees occupied prompt, can join anyway
# ---------------------------------------------------------------------------
def test_second_customer_sees_occupied():
    schema.create_all()
    first_id, _ = _customer("Frank")
    second_id, _ = _customer("Grace")
    tid, token = _table()

    _login(first_id)
    client.post("/table-session/join", json={"table_token": token})

    _login(second_id)
    j = client.post("/table-session/join", json={"table_token": token}).json()
    assert j["status"] == "occupied"
    assert j["session_id"] is not None
    names = [m["full_name"] for m in j["members"]]
    assert "Frank" in names


def test_join_anyway_adds_second_customer():
    schema.create_all()
    first_id, _ = _customer("Frank")
    second_id, _ = _customer("Grace")
    tid, token = _table()

    _login(first_id)
    client.post("/table-session/join", json={"table_token": token})

    _login(second_id)
    client.post("/table-session/join", json={"table_token": token})  # occupied
    r = client.post("/table-session/join-anyway", json={"table_token": token}).json()
    assert r["status"] == "joined"

    # Both are now members in state.
    _login(second_id)
    st = client.get("/table-session/state", params={"token": token}).json()
    names = [m["full_name"] for m in st["members"]]
    assert "Frank" in names and "Grace" in names
    assert st["pending"] == []
    assert st["is_host"] is False


def test_join_anyway_when_already_member_is_idempotent():
    schema.create_all()
    first_id, _ = _customer("Frank")
    tid, token = _table()

    _login(first_id)
    client.post("/table-session/join", json={"table_token": token})
    r = client.post("/table-session/join-anyway", json={"table_token": token}).json()
    assert r["status"] == "joined"


# ---------------------------------------------------------------------------
# 3. Pay-for, checkout, chat still work for all members
# ---------------------------------------------------------------------------
def test_pay_for_totals_and_checkout():
    schema.create_all()
    first_id, _ = _customer("First")
    second_id, _ = _customer("Second")
    tid, token = _table()

    _login(first_id)
    sid = client.post("/table-session/join", json={"table_token": token}).json()["session_id"]
    _login(second_id)
    client.post("/table-session/join-anyway", json={"table_token": token})

    # Orders: first 500, second 300.
    _order_with_item(sid, tid, first_id, 500)
    _order_with_item(sid, tid, second_id, 300)

    # Second pays for first.
    _login(second_id)
    r = client.post("/table-session/pay-for", json={"target_customer_id": first_id}).json()
    assert r["covering"] is True

    st = client.get("/table-session/state", params={"token": token}).json()
    first = next(m for m in st["members"] if m["customer_id"] == first_id)
    second = next(m for m in st["members"] if m["customer_id"] == second_id)
    assert first["subtotal"] == 500 and second["subtotal"] == 300
    assert first["paid_by_customer_id"] == second_id

    # Second checks out "mine": covers own 300 + first's 500 (paid_by second).
    res = client.post("/table-session/checkout", json={"scope": "mine"}).json()
    assert res["session_closed"] is True
    paid = db.query_all("SELECT status FROM orders WHERE session_id = ?", (sid,))
    assert all(o["status"] == "paid" for o in paid)


def test_table_chat():
    schema.create_all()
    first_id, _ = _customer("First")
    tid, token = _table()
    _login(first_id)
    client.post("/table-session/join", json={"table_token": token})

    assert client.post("/table-session/chat", json={"message": "Anyone want water?"}).status_code == 200
    st = client.get("/table-session/state", params={"token": token}).json()
    assert any(m["message"] == "Anyone want water?" for m in st["messages"])


# ---------------------------------------------------------------------------
# 4. Admin: view active tables and close table
# ---------------------------------------------------------------------------
def test_admin_tables_shows_session_status_and_guests():
    schema.create_all()
    admin_uid, _ = _admin()
    first_id, _ = _customer("f@example.com", "Frank")
    tid, token = _table("Table 7")

    _login(first_id)
    client.post("/table-session/join", json={"table_token": token})

    _login_admin(admin_uid)
    r = client.get("/admin/tables")
    assert r.status_code == 200
    tables = r.json()
    t = next(x for x in tables if x["id"] == tid)
    assert t["session_status"] == "open"
    assert t["session_id"] is not None
    assert len(t["guests"]) == 1
    assert t["guests"][0]["name"] == "Frank"


def test_admin_close_table():
    schema.create_all()
    admin_uid, _ = _admin()
    first_id, _ = _customer("f@example.com", "Frank")
    tid, token = _table()

    _login(first_id)
    client.post("/table-session/join", json={"table_token": token})

    # Confirm session is open.
    _login_admin(admin_uid)
    tables = client.get("/admin/tables").json()
    t = next(x for x in tables if x["id"] == tid)
    assert t["session_status"] == "open"

    # Close the table.
    r = client.post(f"/admin/tables/{tid}/close")
    assert r.status_code == 200, r.text
    assert r.json()["ok"] is True

    # Session is now closed; table back to free.
    tables = client.get("/admin/tables").json()
    t = next(x for x in tables if x["id"] == tid)
    assert t["session_status"] is None
    assert t["status"] == "free"

    # State endpoint no longer returns an open session.
    _login(first_id)
    st = client.get("/table-session/state", params={"token": token}).json()
    assert st["session"] is None


def test_admin_close_table_no_open_session_400():
    schema.create_all()
    admin_uid, _ = _admin()
    tid, _ = _table()
    _login_admin(admin_uid)
    assert client.post(f"/admin/tables/{tid}/close").status_code == 400


def test_admin_close_table_nonexistent_404():
    schema.create_all()
    admin_uid, _ = _admin()
    _login_admin(admin_uid)
    assert client.post("/admin/tables/99999/close").status_code == 404

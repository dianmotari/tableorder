"""Payment flow tests: service vs payment separation, M-Pesa/cash verification,
balanced waiter assignment.
"""
import uuid

from fastapi.testclient import TestClient

from app import auth, db, queue, schema
from app.main import app

client = TestClient(app)


def _admin_login():
    email = f"a_{uuid.uuid4().hex[:8]}@e.com"
    db.execute(
        "INSERT INTO users (hotel_id, role, email, name, password_hash, active, created_at) "
        "VALUES (?, 'admin', ?, 'A', ?, 1, ?)",
        (1, email, auth.hash_password("pw"), auth.now_iso()),
    )
    client.cookies.clear()
    assert client.post("/admin/login", json={"email": email, "password": "pw"}).status_code == 200
    return db.query_one("SELECT id FROM users WHERE email = ?", (email,))["id"]


def _waiter(name="Mary", tasks=0):
    email = f"w_{uuid.uuid4().hex[:8]}@e.com"
    uid = db.execute_returning_id(
        "INSERT INTO users (hotel_id, role, email, name, password_hash, active, created_at) "
        "VALUES (?, 'waiter', ?, ?, ?, 1, ?)",
        (1, email, name, auth.hash_password("x"), auth.now_iso()))
    wid = db.execute_returning_id(
        "INSERT INTO waiters (hotel_id, user_id, status, tasks_completed_today) VALUES (?, ?, 'free', ?)",
        (1, uid, tasks))
    return wid, uid, email


def _setup_table_with_session():
    token = "tok_" + uuid.uuid4().hex
    tid = db.execute_returning_id(
        "INSERT INTO tables (hotel_id, name, token, status, active, created_at) "
        "VALUES (?, 'T', ?, 'being_served', 1, ?)", (1, token, auth.now_iso()))
    sid = db.execute_returning_id(
        "INSERT INTO table_sessions (hotel_id, table_id, status, opened_at, total_amount) "
        "VALUES (?, ?, 'open', ?, 500)", (1, tid, auth.now_iso()))
    oid = db.execute_returning_id(
        "INSERT INTO orders (hotel_id, table_id, session_id, user_id, guest_label, status, created_at) "
        "VALUES (?, ?, ?, NULL, 'Guest 1', 'placed', ?)", (1, tid, sid, auth.now_iso()))
    db.execute(
        "INSERT INTO order_items (order_id, menu_item_id, name_snapshot, price_kes, qty, status) "
        "VALUES (?, NULL, 'Cake', 500, 1, 'placed')", (oid,))
    return tid, sid, token


def test_waiter_finish_unpaid():
    schema.create_all()
    wid, uid, email = _waiter()
    tid, sid, token = _setup_table_with_session()
    queue.assign_table(tid, wid, admin_id=1)
    queue.finish_table(tid, wid, how="unpaid")
    t = db.query_one("SELECT status FROM tables WHERE id = ?", (tid,))
    assert t["status"] == "served"
    s = db.query_one("SELECT payment_state FROM table_sessions WHERE id = ?", (sid,))
    assert s["payment_state"] == "unpaid"
    w = db.query_one("SELECT status, tasks_completed_today FROM waiters WHERE id = ?", (wid,))
    assert w["status"] == "free"
    assert w["tasks_completed_today"] == 1


def test_waiter_finish_cash_change_due():
    schema.create_all()
    wid, uid, email = _waiter()
    tid, sid, token = _setup_table_with_session()
    queue.assign_table(tid, wid, admin_id=1)
    res = queue.finish_table(tid, wid, how="cash", amount_received=600)
    assert res["change_due"] == 100
    s = db.query_one("SELECT payment_state, cash_received, change_due FROM table_sessions WHERE id = ?", (sid,))
    assert s["payment_state"] == "awaiting_change"
    assert s["cash_received"] == 600
    assert s["change_due"] == 100


def test_balanced_auto_assign_picks_lowest():
    schema.create_all()
    w1, _, _ = _waiter("W1", tasks=5)
    w2, _, _ = _waiter("W2", tasks=0)
    w3, _, _ = _waiter("W3", tasks=2)
    tid = db.execute_returning_id(
        "INSERT INTO tables (hotel_id, name, token, status, active, created_at) "
        "VALUES (?, 'T', ?, 'free', 1, ?)", (1, "tok_" + uuid.uuid4().hex, auth.now_iso()))
    sid = db.execute_returning_id(
        "INSERT INTO table_sessions (hotel_id, table_id, status, opened_at) "
        "VALUES (?, ?, 'open', ?)", (1, tid, auth.now_iso()))
    db.execute(
        "INSERT INTO orders (hotel_id, table_id, session_id, status, created_at) "
        "VALUES (?, ?, ?, 'placed', ?)", (1, tid, sid, auth.now_iso()))
    aid = queue.auto_assign_table(tid)
    assert aid is not None
    active = queue.get_active_assignment(tid)
    assert active["waiter_id"] == w2


def test_customer_ready_to_pay_mpesa_and_admin_clear():
    schema.create_all()
    client.cookies.clear()
    admin_id = _admin_login()
    # customer user
    email = f"c_{uuid.uuid4().hex[:8]}@e.com"
    db.execute(
        "INSERT INTO users (hotel_id, role, email, name, active, created_at) "
        "VALUES (?, 'customer', ?, 'C', 1, ?)", (1, email, auth.now_iso()))
    uid = db.query_one("SELECT id FROM users WHERE email = ?", (email,))["id"]
    client.cookies.set(auth.COOKIE_NAME, auth.create_session(uid))
    tid, sid, token = _setup_table_with_session()
    r = client.post("/customer/ready-to-pay?token=" + token, json={"method": "mpesa", "mpesa_sender_name": "John Doe"})
    assert r.status_code == 200
    st = client.get("/customer/payment-status?token=" + token).json()
    assert st["payment_state"] == "awaiting_mpesa_check"
    assert st["mpesa_sender_name"] == "John Doe"
    # admin pending payments includes it
    client.cookies.clear()
    _admin_login()
    r = client.get("/admin/board")
    board = r.json()
    assert any(p["session_id"] == sid for p in board["pending_payments"])
    # clear
    r = client.post(f"/admin/payments/{sid}/clear")
    assert r.status_code == 200
    # customer sees cleared
    client.cookies.set(auth.COOKIE_NAME, auth.create_session(uid))
    st = client.get("/customer/payment-status?token=" + token).json()
    assert st["cleared"] is True


def test_customer_ready_to_pay_cash_auto_assigns_waiter():
    schema.create_all()
    client.cookies.clear()
    w1, _, _ = _waiter("W1", tasks=0)
    email = f"c_{uuid.uuid4().hex[:8]}@e.com"
    db.execute(
        "INSERT INTO users (hotel_id, role, email, name, active, created_at) "
        "VALUES (?, 'customer', ?, 'C', 1, ?)", (1, email, auth.now_iso()))
    uid = db.query_one("SELECT id FROM users WHERE email = ?", (email,))["id"]
    client.cookies.set(auth.COOKIE_NAME, auth.create_session(uid))
    tid, sid, token = _setup_table_with_session()
    r = client.post("/customer/ready-to-pay?token=" + token, json={"method": "cash"})
    assert r.status_code == 200
    active = queue.get_active_assignment(tid)
    assert active is not None and active["waiter_id"] == w1
    st = client.get("/customer/payment-status?token=" + token).json()
    assert st["payment_state"] == "awaiting_cash_collection"


def test_waiter_collect_cash_endpoint():
    schema.create_all()
    wid, uid, email = _waiter()
    tid, sid, token = _setup_table_with_session()
    queue.assign_table(tid, wid, admin_id=1)
    db.execute("UPDATE table_sessions SET payment_state='awaiting_cash_collection', total_amount=500 WHERE id=?", (sid,))
    # log in waiter
    client.cookies.clear()
    client.post("/waiter/login", json={"email": email, "password": "x"})
    # password change required first (temp password flow skipped since direct insert has must_change_password=1)
    # Actually user must_change_password defaults 1; set to 0
    db.execute("UPDATE users SET must_change_password=0 WHERE id=?", (uid,))
    client.cookies.set(auth.WAITER_COOKIE_NAME, auth.create_session(uid))
    r = client.post("/waiter/collect-cash", json={"amount_received": 500})
    assert r.status_code == 200
    s = db.query_one("SELECT payment_state, change_due FROM table_sessions WHERE id = ?", (sid,))
    assert s["payment_state"] == "paid_cleared"
    assert s["change_due"] == 0

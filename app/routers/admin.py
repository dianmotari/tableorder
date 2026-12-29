"""Admin routes: login, logout, current-user, and a protected demo endpoint.

Only users with role 'admin' may use these (enforced by require_roles).
"""
from fastapi import APIRouter, Depends, HTTPException, Response, status
from pydantic import BaseModel
import secrets

from .. import auth, db, queue
from ..config import settings

router = APIRouter(prefix="/admin", tags=["admin"])


class LoginIn(BaseModel):
    email: str
    password: str


@router.post("/login")
def login(body: LoginIn, response: Response):
    # Server is the source of truth: check the password here, never trust the phone.
    user = db.query_one(
        "SELECT id, email, password_hash, role, active FROM users "
        "WHERE email = ? AND role = 'admin'",
        (str(body.email).lower(),),
    )
    if not user or not user.get("active") or not auth.verify_password(
        body.password, user["password_hash"]
    ):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED, detail="Wrong email or password"
        )
    token = auth.create_session(user["id"])
    response.set_cookie(
        auth.ADMIN_COOKIE_NAME,
        token,
        httponly=True,
        samesite="lax",
        secure=settings.COOKIE_SECURE,
        max_age=24 * 3600,
    )
    return {"ok": True, "email": user["email"]}


@router.post("/logout")
def logout(response: Response):
    # (Token is cleared client-side; server rows expire on their own.)
    response.delete_cookie(auth.ADMIN_COOKIE_NAME)
    return {"ok": True}


@router.get("/me")
def me(user=Depends(auth.require_roles("admin"))):
    return {"id": user["id"], "email": user["email"], "role": user["role"]}


@router.get("/ping")
def ping(user=Depends(auth.require_roles("admin"))):
    """A protected endpoint used to prove the role check works."""
    return {"message": "admin only", "role": user["role"]}


# --- waiters (admin creates staff accounts; no public staff sign-up) -------
class WaiterIn(BaseModel):
    name: str
    email: str
    password: str | None = None  # ignored: admin never types a password


def _temp_password(n: int = 4) -> str:
    # URL-safe random, no confusing characters, exactly n chars.
    alphabet = "ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnpqrstuvwxyz23456789"
    return "".join(secrets.choice(alphabet) for _ in range(n))


@router.get("/waiters")
def list_waiters(user=Depends(auth.require_roles("admin"))):
    rows = db.query_all(
        "SELECT w.id, w.user_id, u.name, u.email, w.status FROM waiters w "
        "JOIN users u ON u.id = w.user_id WHERE w.hotel_id = ? ORDER BY w.id",
        (settings.DEFAULT_HOTEL_ID,),
    )
    return rows


@router.post("/waiters", status_code=201)
def add_waiter(body: WaiterIn, user=Depends(auth.require_roles("admin"))):
    email = body.email.strip().lower()
    if db.query_one("SELECT id FROM users WHERE LOWER(email) = ?", (email,)):
        raise HTTPException(status_code=409, detail="A user with this email already exists")
    # Auto-generate a temporary password; the admin shows it to the waiter once.
    temp = _temp_password()
    uid = db.execute_returning_id(
        "INSERT INTO users "
        "(hotel_id, role, email, name, password_hash, active, must_change_password, created_at) "
        "VALUES (?, 'waiter', ?, ?, ?, TRUE, TRUE, ?)",
        (settings.DEFAULT_HOTEL_ID, email, body.name, auth.hash_password(temp), auth.now_iso()),
    )
    wid = db.execute_returning_id(
        "INSERT INTO waiters (hotel_id, user_id, status) VALUES (?, ?, 'free')",
        (settings.DEFAULT_HOTEL_ID, uid),
    )
    # temp_password is shown ONLY here, once.
    return {"id": wid, "user_id": uid, "email": email, "temp_password": temp}


class WaiterEdit(BaseModel):
    name: str | None = None
    email: str | None = None
    password: str | None = None
    status: str | None = None  # free|busy|on_break|off_duty


@router.patch("/waiters/{waiter_id}")
def edit_waiter(waiter_id: int, body: WaiterEdit, user=Depends(auth.require_roles("admin"))):
    row = db.query_one("SELECT user_id FROM waiters WHERE id = ?", (waiter_id,))
    if not row:
        raise HTTPException(status_code=404, detail="Waiter not found")
    uid = row["user_id"]
    if body.name is not None:
        db.execute("UPDATE users SET name = ? WHERE id = ?", (body.name, uid))
    if body.email is not None:
        email = body.email.lower().strip()
        if db.query_one("SELECT id FROM users WHERE email = ? AND id != ?", (email, uid)):
            raise HTTPException(status_code=400, detail="Email already used")
        db.execute("UPDATE users SET email = ? WHERE id = ?", (email, uid))
    if body.password:
        # Admin-set password must be changed by the waiter on next login.
        db.execute("UPDATE users SET password_hash = ?, must_change_password = TRUE WHERE id = ?",
                   (auth.hash_password(body.password), uid))
    if body.status is not None:
        db.execute("UPDATE waiters SET status = ? WHERE id = ?", (body.status, waiter_id))
    return {"ok": True}


@router.delete("/waiters/{waiter_id}")
def delete_waiter(waiter_id: int, user=Depends(auth.require_roles("admin"))):
    # Soft-disable: keep history, block login, take them off the floor.
    db.execute("UPDATE users SET active = FALSE WHERE id = (SELECT user_id FROM waiters WHERE id = ?)",
               (waiter_id,))
    db.execute("UPDATE waiters SET status = 'off_duty' WHERE id = ?", (waiter_id,))
    db.execute(
        "INSERT INTO audit_log (hotel_id, actor_id, action, detail, created_at) "
        "VALUES (?, ?, 'delete_waiter', ?, ?)",
        (settings.DEFAULT_HOTEL_ID, user["id"], str(waiter_id), auth.now_iso()),
    )
    return {"ok": True}


# --- live board (polled every 3-5s by the admin page) ---------------------
@router.get("/board")
def board(user=Depends(auth.require_roles("admin"))):
    """Everything the admin screen needs in one call: waiting queue (FIFO),
    free waiters, busy waiters, and table statuses."""
    waiting = queue.get_waiting_tables()
    for w in waiting:
        w["items"] = db.query_all(
            "SELECT oi.name_snapshot AS name, oi.qty, oi.price_kes "
            "FROM order_items oi JOIN orders o ON o.id = oi.order_id "
            "WHERE o.session_id = ?",
            (w["session_id"],),
        )
    return {
        "waiting": waiting,                     # oldest first
        "pending_payments": pending_payments(), # tables awaiting payment clearing
        "free_waiters": queue.free_waiters(),
        "waiters": db.query_all(
            "SELECT w.id, u.name, w.status FROM waiters w JOIN users u ON u.id = w.user_id "
            "WHERE w.hotel_id = ? ORDER BY w.id",
            (settings.DEFAULT_HOTEL_ID,),
        ),
        "tables": db.query_all(
            "SELECT id, name, status FROM tables WHERE hotel_id = ? AND active = TRUE ORDER BY id",
            (settings.DEFAULT_HOTEL_ID,),
        ),
    }


def pending_payments():
    """Table sessions whose payment still needs an admin to clear it."""
    rows = db.query_all(
        "SELECT s.id AS session_id, s.table_id, t.name AS table_name, s.payment_state, "
        "s.payment_method, s.total_amount, s.cash_received, s.change_due, s.mpesa_sender_name "
        "FROM table_sessions s JOIN tables t ON t.id = s.table_id "
        "WHERE s.payment_state IN ('awaiting_mpesa_check', 'awaiting_cash_collection', 'awaiting_change') "
        "AND t.active = TRUE AND t.hotel_id = ? "
        "ORDER BY s.id",
        (settings.DEFAULT_HOTEL_ID,),
    )
    return rows


class ClearPaymentIn(BaseModel):
    pass


@router.post("/payments/{session_id}/clear")
def clear_payment(session_id: int, user=Depends(auth.require_roles("admin"))):
    """Admin clears a pending payment: marks it paid_cleared, resets the table
    to free, and notifies the customer and waiter (they see it on their next
    poll)."""
    session = db.query_one(
        "SELECT s.id, s.table_id, s.payment_state, t.name AS table_name "
        "FROM table_sessions s JOIN tables t ON t.id = s.table_id "
        "WHERE s.id = ? AND t.hotel_id = ? AND t.active = TRUE",
        (session_id, settings.DEFAULT_HOTEL_ID),
    )
    if not session:
        raise HTTPException(status_code=404, detail="Payment not found")
    if session["payment_state"] not in ("awaiting_mpesa_check", "awaiting_cash_collection", "awaiting_change"):
        raise HTTPException(status_code=400, detail="This payment is not pending")
    db.execute("UPDATE table_sessions SET payment_state = 'paid_cleared' WHERE id = ?", (session_id,))
    db.execute("UPDATE tables SET status = 'free' WHERE id = ?", (session["table_id"],))
    db.execute(
        "INSERT INTO audit_log (hotel_id, actor_id, action, detail, created_at) "
        "VALUES (?, ?, 'clear_payment', ?, ?)",
        (settings.DEFAULT_HOTEL_ID, user["id"],
         f"session {session_id} table {session['table_id']}", auth.now_iso()),
    )
    return {"ok": True, "session_id": session_id}


class AssignIn(BaseModel):
    table_id: int
    waiter_id: int
    reason: str | None = None


@router.post("/assign")
def assign(body: AssignIn, user=Depends(auth.require_roles("admin"))):
    try:
        aid = queue.assign_table(body.table_id, body.waiter_id, user["id"], body.reason)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    return {"ok": True, "assignment_id": aid}


@router.post("/reassign")
def reassign(body: AssignIn, user=Depends(auth.require_roles("admin"))):
    try:
        aid = queue.reassign_table(body.table_id, body.waiter_id, user["id"], body.reason or "")
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    return {"ok": True, "assignment_id": aid}


@router.get("/audit")
def audit(user=Depends(auth.require_roles("admin"))):
    return db.query_all(
        "SELECT id, actor_id, action, detail, created_at FROM audit_log "
        "WHERE hotel_id = ? ORDER BY id DESC LIMIT 100",
        (settings.DEFAULT_HOTEL_ID,),
    )


# --- waiting list: all pending guests awaiting host approval -----------------
@router.get("/waiting-list")
def waiting_list(user=Depends(auth.require_roles("admin"))):
    """Every guest with status 'pending' at an open table session, with the
    table they are waiting for and the session's host."""
    rows = db.query_all(
        "SELECT m.id AS member_id, m.customer_id, m.session_id, m.joined_at, "
        "       s.table_id, t.name AS table_name, s.host_customer_id, "
        "       u.name AS guest_name, u.email AS guest_email, "
        "       hu.name AS host_name, hu.email AS host_email "
        "FROM table_session_members m "
        "JOIN table_sessions s ON s.id = m.session_id "
        "JOIN tables t ON t.id = s.table_id "
        "JOIN users u ON u.id = m.customer_id "
        "LEFT JOIN users hu ON CAST(hu.id AS TEXT) = CAST(s.host_customer_id AS TEXT) "
        "WHERE m.status = 'pending' AND s.status = 'open' AND t.active = TRUE "
        "  AND t.hotel_id = ? "
        "ORDER BY m.joined_at",
        (settings.DEFAULT_HOTEL_ID,),
    )
    return rows


class WaitingActionIn(BaseModel):
    pass  # body not used; kept for future extensions


@router.post("/waiting-list/{member_id}/admit")
def admit_waiting(member_id: int, user=Depends(auth.require_roles("admin"))):
    """Admin override: approve a pending guest, bypassing the host."""
    target = db.query_one(
        "SELECT m.id, m.session_id, s.table_id, t.name AS table_name "
        "FROM table_session_members m "
        "JOIN table_sessions s ON s.id = m.session_id "
        "JOIN tables t ON t.id = s.table_id "
        "WHERE m.id = ? AND m.status = 'pending' AND s.status = 'open' "
        "  AND t.hotel_id = ?",
        (member_id, settings.DEFAULT_HOTEL_ID),
    )
    if not target:
        raise HTTPException(status_code=404, detail="Pending join request not found")
    db.execute(
        "UPDATE table_session_members SET status = 'approved', "
        "paid_by_customer_id = COALESCE(paid_by_customer_id, customer_id) WHERE id = ?",
        (member_id,),
    )
    db.execute(
        "INSERT INTO audit_log (hotel_id, actor_id, action, detail, created_at) "
        "VALUES (?, ?, 'admin_admit_guest', ?, ?)",
        (settings.DEFAULT_HOTEL_ID, user["id"],
         f"member {member_id} table {target['table_id']}", auth.now_iso()),
    )
    return {"ok": True}


@router.post("/waiting-list/{member_id}/reject")
def reject_waiting(member_id: int, user=Depends(auth.require_roles("admin"))):
    """Admin override: decline a pending guest, bypassing the host."""
    target = db.query_one(
        "SELECT m.id, m.session_id, s.table_id, t.name AS table_name "
        "FROM table_session_members m "
        "JOIN table_sessions s ON s.id = m.session_id "
        "JOIN tables t ON t.id = s.table_id "
        "WHERE m.id = ? AND m.status = 'pending' AND s.status = 'open' "
        "  AND t.hotel_id = ?",
        (member_id, settings.DEFAULT_HOTEL_ID),
    )
    if not target:
        raise HTTPException(status_code=404, detail="Pending join request not found")
    db.execute("UPDATE table_session_members SET status = 'declined' WHERE id = ?",
               (member_id,))
    db.execute(
        "INSERT INTO audit_log (hotel_id, actor_id, action, detail, created_at) "
        "VALUES (?, ?, 'admin_reject_guest', ?, ?)",
        (settings.DEFAULT_HOTEL_ID, user["id"],
         f"member {member_id} table {target['table_id']}", auth.now_iso()),
    )
    return {"ok": True}


# --- manual add: seat a guest directly at a table ----------------------------
class SeatGuestIn(BaseModel):
    email: str
    full_name: str | None = None


@router.post("/tables/{table_id}/seat-guest")
def seat_guest(table_id: int, body: SeatGuestIn, user=Depends(auth.require_roles("admin"))):
    """Manually add/seat a guest at a table as an approved member (no host
    approval needed). Creates the customer user/profile if missing."""
    table = db.query_one(
        "SELECT id FROM tables WHERE id = ? AND active = TRUE AND hotel_id = ?",
        (table_id, settings.DEFAULT_HOTEL_ID),
    )
    if not table:
        raise HTTPException(status_code=404, detail="Table not found")

    email = body.email.strip().lower()
    full_name = (body.full_name or "").strip() or email

    # Find or create the customer user.
    u = db.query_one("SELECT id FROM users WHERE LOWER(email) = ?", (email,))
    if u:
        uid = u["id"]
        db.execute("UPDATE users SET role = 'customer' WHERE id = ? AND role != 'admin'", (uid,))
    else:
        uid = db.execute_returning_id(
            "INSERT INTO users (hotel_id, role, email, name, active, created_at) "
            "VALUES (?, 'customer', ?, ?, TRUE, ?)",
            (settings.DEFAULT_HOTEL_ID, email, full_name, auth.now_iso()),
        )

    # Ensure a customers profile row exists.
    if not db.query_one("SELECT id FROM customers WHERE email = ?", (email,)):
        db.execute(
            "INSERT INTO customers (email, full_name, phone, created_at) "
            "VALUES (?, ?, '', ?)",
            (email, full_name, auth.now_iso()),
        )

    # Open (or reuse) the open session for this table.
    session = db.query_one(
        "SELECT id, host_customer_id FROM table_sessions WHERE table_id = ? AND status = 'open' "
        "ORDER BY id DESC LIMIT 1",
        (table_id,),
    )
    if not session:
        now = auth.now_iso()
        sid = db.execute_returning_id(
            "INSERT INTO table_sessions (hotel_id, table_id, host_customer_id, status, created_at, opened_at) "
            "VALUES (?, ?, NULL, 'open', ?, ?)",
            (settings.DEFAULT_HOTEL_ID, table_id, now, now),
        )
        session = db.query_one("SELECT id, host_customer_id FROM table_sessions WHERE id = ?", (sid,))

    # Seat as an approved guest.
    existing = db.query_one(
        "SELECT id FROM table_session_members WHERE session_id = ? AND customer_id = ?",
        (session["id"], uid),
    )
    if existing:
        db.execute("UPDATE table_session_members SET status = 'approved', role = 'guest' WHERE id = ?",
                   (existing["id"],))
    else:
        db.execute(
            "INSERT INTO table_session_members (session_id, customer_id, role, status, paid_by_customer_id, joined_at) "
            "VALUES (?, ?, 'guest', 'approved', ?, ?)",
            (session["id"], uid, uid, auth.now_iso()),
        )

    db.execute(
        "INSERT INTO audit_log (hotel_id, actor_id, action, detail, created_at) "
        "VALUES (?, ?, 'admin_seat_guest', ?, ?)",
        (settings.DEFAULT_HOTEL_ID, user["id"],
         f"guest {email} table {table_id}", auth.now_iso()),
    )
    return {"ok": True, "session_id": session["id"], "customer_id": uid}


# --- admin close table: close any open session at a table -------------------
class CloseTableIn(BaseModel):
    pass


@router.post("/tables/{table_id}/close")
def close_table(table_id: int, user=Depends(auth.require_roles("admin"))):
    """Close any open session at a table, returning it to free status."""
    table = db.query_one(
        "SELECT id FROM tables WHERE id = ? AND active = TRUE AND hotel_id = ?",
        (table_id, settings.DEFAULT_HOTEL_ID),
    )
    if not table:
        raise HTTPException(status_code=404, detail="Table not found")
    session = db.query_one(
        "SELECT id, status FROM table_sessions WHERE table_id = ? AND status = 'open' "
        "ORDER BY id DESC LIMIT 1",
        (table_id,),
    )
    if not session:
        raise HTTPException(status_code=400, detail="No open session at this table")
    db.execute("UPDATE table_sessions SET status = 'closed', closed_at = ? WHERE id = ?",
               (auth.now_iso(), session["id"]))
    db.execute("UPDATE tables SET status = 'free' WHERE id = ?", (table_id,))
    db.execute(
        "INSERT INTO audit_log (hotel_id, actor_id, action, detail, created_at) "
        "VALUES (?, ?, 'admin_close_table', ?, ?)",
        (settings.DEFAULT_HOTEL_ID, user["id"],
         f"table {table_id} session {session['id']}", auth.now_iso()),
    )
    return {"ok": True, "session_id": session["id"]}
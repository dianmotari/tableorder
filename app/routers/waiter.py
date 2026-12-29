"""Waiter phone dashboard: login, see assigned table, mark items served,
and press "I'm available" to finish the table.

A waiter sees ONLY their own assigned table (role + ownership checks on every
route). Orders are grouped per guest because families/groups order together.
"""
from fastapi import APIRouter, Depends, HTTPException, Response, status
from pydantic import BaseModel

from .. import auth, db, queue
from ..config import settings

router = APIRouter(prefix="/waiter", tags=["waiter"])


class LoginIn(BaseModel):
    email: str
    password: str


def _my_waiter(user):
    row = db.query_one("SELECT * FROM waiters WHERE user_id = ?", (user["id"],))
    if not row:
        raise HTTPException(status_code=403, detail="Not a waiter account")
    return row


def _require_pw_changed(user):
    """Block waiter actions until they have changed the temp password."""
    row = db.query_one("SELECT must_change_password FROM users WHERE id = ?", (user["id"],))
    if row and row["must_change_password"]:
        raise HTTPException(status_code=403, detail="You must change your password first")


@router.post("/login")
def login(body: LoginIn, response: Response):
    user = db.query_one(
        "SELECT id, email, password_hash, active, must_change_password FROM users "
        "WHERE email = ? AND role = 'waiter'",
        (body.email.lower().strip(),),
    )
    if not user or not user.get("active") or not auth.verify_password(
        body.password, user["password_hash"]
    ):
        raise HTTPException(status_code=401, detail="Wrong email or password")
    token = auth.create_session(user["id"])
    response.set_cookie(
        auth.WAITER_COOKIE_NAME, token, httponly=True, samesite="lax",
        secure=settings.COOKIE_SECURE, max_age=24 * 3600,
    )
    return {"ok": True, "must_change_password": bool(user["must_change_password"])}


@router.post("/logout")
def logout(response: Response):
    response.delete_cookie(auth.WAITER_COOKIE_NAME)
    return {"ok": True}


@router.get("/me")
def me(user=Depends(auth.require_roles("waiter"))):
    w = _my_waiter(user)
    return {
        "id": user["id"], "name": user["name"], "waiter_id": w["id"], "status": w["status"],
        "must_change_password": bool(user.get("must_change_password")),
    }


class ChangePwIn(BaseModel):
    current_password: str
    new_password: str


class FinishIn(BaseModel):
    method: str = "unpaid"      # 'unpaid' | 'cash'
    amount_received: int | None = None


class CollectCashIn(BaseModel):
    amount_received: int


@router.post("/change-password")
def change_password(body: ChangePwIn, user=Depends(auth.require_roles("waiter"))):
    row = db.query_one("SELECT password_hash FROM users WHERE id = ?", (user["id"],))
    if not row or not auth.verify_password(body.current_password, row["password_hash"]):
        raise HTTPException(status_code=400, detail="Current password is wrong")
    if len(body.new_password) < 6:
        raise HTTPException(status_code=400, detail="New password must be at least 6 characters")
    db.execute(
        "UPDATE users SET password_hash = ?, must_change_password = FALSE WHERE id = ?",
        (auth.hash_password(body.new_password), user["id"]),
    )
    return {"ok": True}


@router.get("/dashboard")
def dashboard(user=Depends(auth.require_roles("waiter"))):
    """The waiter's current table with orders grouped per guest."""
    _require_pw_changed(user)
    w = _my_waiter(user)
    active = db.query_one(
        "SELECT * FROM assignments WHERE waiter_id = ? AND ended_at IS NULL "
        "ORDER BY id DESC LIMIT 1",
        (w["id"],),
    )
    if not active:
        return {"status": w["status"], "table": None, "guests": []}

    table = db.query_one("SELECT id, name FROM tables WHERE id = ?", (active["table_id"],))
    orders = db.query_all(
        "SELECT id, guest_label, status, note, created_at FROM orders "
        "WHERE session_id = ? ORDER BY id",
        (active["session_id"],),
    )
    # Group orders per guest label (fallback 'Guest').
    guests = {}
    for o in orders:
        label = o.get("guest_label") or "Guest"
        o["items"] = db.query_all(
            "SELECT id, name_snapshot AS name, price_kes, qty, status "
            "FROM order_items WHERE order_id = ?",
            (o["id"],),
        )
        guests.setdefault(label, []).append(o)
    grouped = [{"guest": g, "orders": items} for g, items in guests.items()]
    session = db.query_one(
        "SELECT payment_state, payment_method, total_amount, cash_received, change_due "
        "FROM table_sessions WHERE id = ?",
        (active["session_id"],),
    ) if active.get("session_id") else None
    return {
        "status": w["status"], "table": table, "guests": grouped,
        "payment_state": session["payment_state"] if session else None,
        "payment_method": session["payment_method"] if session else None,
        "total_amount": session["total_amount"] if session else None,
        "cash_received": session["cash_received"] if session else None,
        "change_due": session["change_due"] if session else None,
    }


@router.post("/items/{item_id}/served")
def mark_served(item_id: int, user=Depends(auth.require_roles("waiter"))):
    """Mark one order_item served, but only if it belongs to my active table."""
    _require_pw_changed(user)
    w = _my_waiter(user)
    active = db.query_one(
        "SELECT session_id FROM assignments WHERE waiter_id = ? AND ended_at IS NULL "
        "ORDER BY id DESC LIMIT 1",
        (w["id"],),
    )
    if not active:
        raise HTTPException(status_code=403, detail="No active table")
    row = db.query_one(
        "SELECT oi.id FROM order_items oi JOIN orders o ON o.id = oi.order_id "
        "WHERE oi.id = ? AND o.session_id = ?",
        (item_id, active["session_id"]),
    )
    if not row:
        raise HTTPException(status_code=404, detail="Item not on your table")
    db.execute("UPDATE order_items SET status = 'served' WHERE id = ?", (item_id,))
    return {"ok": True}


@router.post("/finish")
def finish(user=Depends(auth.require_roles("waiter")), body: FinishIn | None = None):
    """Finish my table: mark served, either leave it unpaid or record cash paid.
    Frees the waiter either way."""
    _require_pw_changed(user)
    w = _my_waiter(user)
    active = db.query_one(
        "SELECT table_id FROM assignments WHERE waiter_id = ? AND ended_at IS NULL "
        "ORDER BY id DESC LIMIT 1",
        (w["id"],),
    )
    if not active:
        raise HTTPException(status_code=400, detail="No active table to finish")
    method = (body.method if body else "unpaid") or "unpaid"
    if method not in ("unpaid", "cash"):
        raise HTTPException(status_code=400, detail="method must be 'unpaid' or 'cash'")
    if method == "cash" and (body is None or body.amount_received is None):
        raise HTTPException(status_code=400, detail="amount_received is required for cash payment")
    res = queue.finish_table(active["table_id"], w["id"], how=method,
                             amount_received=body.amount_received if body else None)
    return {"ok": True, "status": "free", **res}


@router.post("/collect-cash")
def collect_cash(user=Depends(auth.require_roles("waiter")), body: CollectCashIn | None = None):
    """Waiter collects cash from a table: records amount received, works out the
    change due, and becomes free once handed off."""
    _require_pw_changed(user)
    if body is None or body.amount_received is None:
        raise HTTPException(status_code=400, detail="amount_received is required")
    w = _my_waiter(user)
    active = db.query_one(
        "SELECT table_id FROM assignments WHERE waiter_id = ? AND ended_at IS NULL "
        "ORDER BY id DESC LIMIT 1",
        (w["id"],),
    )
    if not active:
        raise HTTPException(status_code=403, detail="No active table")
    res = queue.finish_table(active["table_id"], w["id"], how="cash",
                             amount_received=body.amount_received)
    return {"ok": True, "status": "free", **res}
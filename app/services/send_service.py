from __future__ import annotations
from datetime import datetime, timedelta
import json
from sqlalchemy.orm import Session
from sqlalchemy.exc import IntegrityError
from app.models import DayOrder, OrderHistory, SendLog, ORDER_STATUS
from app.services.order_service import local_now, make_send_scheduled_at

def _add_history(db: Session, order: DayOrder, action: str, details: str, actor: str = "system"):
    db.add(OrderHistory(order_id=order.id, action=action, actor=actor, details=details, version=order.version, created_at=datetime.utcnow()))

def build_send_payload(order: DayOrder) -> dict:
    return {
        "order_id": order.id,
        "delivery_date": order.delivery_date.isoformat(),
        "version": order.version,
        "confirmed_version": order.confirmed_version,
        "point": "Тухачевского, 31",
        "factory": "Часовитина, 10в",
        "items": [
            {
                "sku_code": line.product.sku_code,
                "name": line.product.name,
                "qty": float(line.confirmed_qty if line.confirmed_qty is not None else line.recommended_qty),
                "unit": line.product.unit,
            }
            for line in order.lines
            if float(line.confirmed_qty if line.confirmed_qty is not None else line.recommended_qty) > 0
        ],
        "generated_at": datetime.utcnow().isoformat(),
    }

def try_send_order(db: Session, order_id: int, actor: str = "scheduler") -> dict:
    order = db.query(DayOrder).filter(DayOrder.id == order_id).first()
    if not order:
        return {"ok": False, "reason": "not_found"}

    # refresh/lock-like checks
    if not order.is_enabled:
        return {"ok": False, "reason": "disabled"}
    if order.delivery_date < local_now().date():
        return {"ok": False, "reason": "past_date"}
    if order.status == "sent":
        return {"ok": False, "reason": "already_sent"}
    if order.status == "needs_review":
        return {"ok": False, "reason": "needs_review"}
    if order.status == "cancelled":
        return {"ok": False, "reason": "cancelled"}
    if order.status not in ("confirmed", "awaiting_send"):
        return {"ok": False, "reason": f"status_{order.status}"}
    if order.confirmed_version != order.version:
        return {"ok": False, "reason": "version_mismatch"}

    total_qty = sum(float(l.confirmed_qty or 0) for l in order.lines)
    if total_qty <= 0:
        # nothing to send
        order.status = "cancelled"
        order.needs_review_reason = "Пустая заявка (нулевое количество) не отправляется."
        _add_history(db, order, "auto_cancelled_empty", "Заявка не отправлена: все количества равны нулю.", actor=actor)
        db.commit()
        return {"ok": False, "reason": "empty"}

    send_key = f"order:{order.id}:v{order.version}"
    # idempotency check
    existing = db.query(SendLog).filter(SendLog.send_key == send_key).first()
    if existing:
        if order.status != "sent":
            order.status = "sent"
            order.sent_at = existing.created_at
            order.sent_version = order.version
            db.commit()
        return {"ok": False, "reason": "duplicate"}

    payload = build_send_payload(order)

    try:
        # "Send" to internal production journal (MVP stub for factory channel)
        # This is an internal record, not a real external factory integration.
        log = SendLog(
            order_id=order.id,
            version=order.version,
            send_key=send_key,
            status="sent",
            payload=json.dumps(payload, ensure_ascii=False, indent=2),
            error="",
            created_at=datetime.utcnow(),
        )
        db.add(log)
        order.status = "sent"
        order.sent_at = datetime.utcnow()
        order.sent_version = order.version
        order.send_key = send_key
        order.last_error = ""
        for line in order.lines:
            line.sent_qty = float(line.confirmed_qty if line.confirmed_qty is not None else 0)
        _add_history(db, order, "sent", f"Заявка отправлена в производственный журнал фабрики (версия {order.version}, ключ {send_key}).", actor=actor)
        db.commit()
        return {"ok": True, "send_key": send_key}
    except IntegrityError:
        db.rollback()
        # duplicate send_key - another process sent it
        order = db.query(DayOrder).filter(DayOrder.id == order_id).first()
        if order and order.status != "sent":
            existing = db.query(SendLog).filter(SendLog.send_key == send_key).first()
            if existing:
                order.status = "sent"
                order.sent_at = existing.created_at
                order.sent_version = order.version
                order.send_key = send_key
                db.commit()
        return {"ok": False, "reason": "duplicate_race"}
    except Exception as e:
        db.rollback()
        order = db.query(DayOrder).filter(DayOrder.id == order_id).first()
        if order:
            order.status = "send_error"
            order.last_error = str(e)[:400]
            _add_history(db, order, "send_error", f"Ошибка отправки: {str(e)[:400]}", actor=actor)
            db.add(SendLog(order_id=order.id, version=order.version, send_key=send_key, status="error",
                           payload=json.dumps(payload, ensure_ascii=False), error=str(e)[:1000], created_at=datetime.utcnow()))
            try:
                db.commit()
            except Exception:
                db.rollback()
        return {"ok": False, "reason": "error", "error": str(e)}

def check_and_send_due_orders(db: Session) -> list[dict]:
    """Find orders due for send (2 days before delivery) and attempt sending."""
    now = local_now().replace(tzinfo=None)
    today = now.date()
    results = []
    # due: delivery_date - 2 days <= today => delivery_date <= today+2
    due_orders = (
        db.query(DayOrder)
        .filter(DayOrder.is_enabled == True)  # noqa: E712
        .filter(DayOrder.status.in_(["confirmed", "awaiting_send"]))
        .filter(DayOrder.delivery_date <= today + timedelta(days=2))
        .filter(DayOrder.delivery_date >= today)  # don't auto-send past
        .all()
    )
    for order in due_orders:
        # only send when scheduled time has come (or is due)
        scheduled = order.send_scheduled_at or make_send_scheduled_at(order.delivery_date)
        if scheduled <= now:
            results.append({"order_id": order.id, **try_send_order(db, order.id)})
    return results

def get_send_notifications(db: Session) -> list[dict]:
    """Orders that are due but cannot be sent - for UI warnings."""
    now = local_now().replace(tzinfo=None)
    today = now.date()
    orders = (
        db.query(DayOrder)
        .filter(DayOrder.is_enabled == True)  # noqa: E712
        .filter(DayOrder.status.in_(["pending_confirmation", "needs_review", "send_error", "draft"]))
        .filter(DayOrder.delivery_date <= today + timedelta(days=2))
        .filter(DayOrder.delivery_date >= today)
        .all()
    )
    notes = []
    for o in orders:
        scheduled = o.send_scheduled_at or make_send_scheduled_at(o.delivery_date)
        if scheduled <= now or o.delivery_date <= today + timedelta(days=2):
            notes.append({
                "order_id": o.id,
                "delivery_date": o.delivery_date.isoformat(),
                "status": o.status,
                "status_label": ORDER_STATUS.get(o.status, o.status),
                "message": f"Заявка на {o.delivery_date.isoformat()} должна быть отправлена, но требует решения менеджера (статус: {ORDER_STATUS.get(o.status, o.status)}).",
            })
    return notes

from __future__ import annotations
from datetime import date, datetime, timedelta, time
from zoneinfo import ZoneInfo
from sqlalchemy.orm import Session
from app.config import settings
from app.models import (
    WeeklyPlan, DayOrder, OrderLine, OrderHistory, Product, ORDER_STATUS
)
from app.services.recalculation_service import recalculate_plan, _add_history

WEEKDAY_NAMES_RU = ["Понедельник", "Вторник", "Среда", "Четверг", "Пятница", "Суббота", "Воскресенье"]

def get_week_start(d: date) -> date:
    return d - timedelta(days=d.weekday())

def local_now() -> datetime:
    return datetime.now(ZoneInfo(settings.app_timezone))

def local_today() -> date:
    return local_now().date()

def make_send_scheduled_at(delivery_date: date) -> datetime:
    # 2 calendar days before delivery, at 09:00 local time
    send_date = delivery_date - timedelta(days=2)
    local_dt = datetime.combine(send_date, time(hour=9, minute=0), tzinfo=ZoneInfo(settings.app_timezone))
    # store as naive local time for simplicity in SQLite
    return local_dt.replace(tzinfo=None)

def ensure_week_plan(db: Session, week_start: date) -> WeeklyPlan:
    plan = db.query(WeeklyPlan).filter(WeeklyPlan.week_start == week_start).first()
    if plan:
        return plan

    plan = WeeklyPlan(week_start=week_start, created_at=datetime.utcnow())
    db.add(plan)
    db.flush()

    # create 7 day orders - all enabled by default
    for i in range(7):
        d = week_start + timedelta(days=i)
        order = DayOrder(
            weekly_plan_id=plan.id,
            delivery_date=d,
            is_enabled=True,
            status="draft",
            version=1,
            confirmed_version=0,
            send_scheduled_at=make_send_scheduled_at(d),
        )
        db.add(order)
        db.flush()
        db.add(OrderHistory(
            order_id=order.id,
            action="created",
            actor="system",
            details=f"Дневная заявка создана. Поставка: {d.isoformat()} ({WEEKDAY_NAMES_RU[d.weekday()]}).",
            version=1,
            created_at=datetime.utcnow(),
        ))
    db.commit()
    db.refresh(plan)

    # initial calculation
    recalculate_plan(db, plan.id, from_date=week_start, reason="Первоначальный расчёт плана", actor="system")
    db.commit()
    db.refresh(plan)
    return plan

def get_or_create_current_week_plan(db: Session) -> WeeklyPlan:
    return ensure_week_plan(db, get_week_start(local_today()))

def get_plan_bundle(db: Session, plan_id: int):
    plan = db.query(WeeklyPlan).filter(WeeklyPlan.id == plan_id).first()
    if not plan:
        return None
    orders = db.query(DayOrder).filter(DayOrder.weekly_plan_id == plan_id).order_by(DayOrder.delivery_date).all()
    products = db.query(Product).filter(Product.is_active == True).order_by(Product.id).all()  # noqa: E712
    return plan, orders, products

def set_day_enabled(db: Session, order_id: int, enabled: bool, actor: str = "manager") -> DayOrder:
    order = db.query(DayOrder).filter(DayOrder.id == order_id).first()
    if not order:
        raise ValueError("Заявка не найдена")
    if order.delivery_date < local_today():
        raise ValueError("Нельзя изменить прошедший день. Он сохранён в истории.")
    if order.status == "sent":
        raise ValueError("Нельзя отключить уже отправленную заявку")
    if order.is_enabled == enabled:
        return order

    order.is_enabled = enabled
    order.updated_at = datetime.utcnow()
    if not enabled:
        order.status = "cancelled"
        order.needs_review_reason = ""
        order.send_scheduled_at = None
        order.send_key = None
        _add_history(db, order, "day_disabled", "День отключён менеджером. Заявка не будет отправлена.", actor=actor)
    else:
        # re-enable: back to pending confirmation and recalc
        order.status = "pending_confirmation"
        order.version += 1
        order.send_scheduled_at = make_send_scheduled_at(order.delivery_date)
        order.send_key = None
        order.last_error = ""
        order.needs_review_reason = ""
        _add_history(db, order, "day_enabled", "День снова включён. Требуется проверка и подтверждение.", actor=actor)

    db.flush()
    # Recalculate subsequent days because incoming changed
    recalculate_plan(db, order.weekly_plan_id, from_date=order.delivery_date + timedelta(days=1),
                     reason=f"Изменён статус дня {order.delivery_date.isoformat()} ({'включён' if enabled else 'отключён'})",
                     actor=actor, force_review=True)
    db.commit()
    db.refresh(order)
    return order

def update_order_quantities(db: Session, order_id: int, quantities: dict[int, float], actor: str = "manager", comment: str = "") -> DayOrder:
    order = db.query(DayOrder).filter(DayOrder.id == order_id).first()
    if not order:
        raise ValueError("Заявка не найдена")
    if order.delivery_date < local_today():
        raise ValueError("Нельзя изменить заявку за прошедший день. Она сохранена в истории.")
    if not order.is_enabled:
        raise ValueError("День отключён. Сначала включите день.")
    if order.status == "sent":
        raise ValueError("Отправленную заявку нельзя изменить")
    if order.status in ("cancelled",):
        raise ValueError("Отменённую заявку нельзя изменить")

    changes = []
    for line in order.lines:
        if line.product_id in quantities:
            new_qty = quantities[line.product_id]
            if new_qty < 0:
                raise ValueError("Количество не может быть отрицательным")
            old = line.confirmed_qty
            # store as manager's chosen confirmed qty? No - editing means setting desired qty but still needs confirmation.
            # We'll set confirmed_qty as draft value and mark pending confirmation.
            line.confirmed_qty = float(int(new_qty))
            if old != line.confirmed_qty:
                pname = line.product.name if line.product else str(line.product_id)
                changes.append(f"{pname}: {'' if old is None else f'{old:g} → '}{line.confirmed_qty:g}")

    if not changes:
        return order

    order.status = "pending_confirmation"
    order.needs_review_reason = ""
    order.send_key = None
    order.send_scheduled_at = make_send_scheduled_at(order.delivery_date)
    order.updated_at = datetime.utcnow()
    details = "Изменены количества: " + "; ".join(changes)
    if comment and comment.strip():
        details += f" | Комментарий менеджера: {comment.strip()}"
    _add_history(db, order, "quantities_updated", details, actor=actor)

    db.flush()
    # Recalculate subsequent orders
    recalculate_plan(db, order.weekly_plan_id, from_date=order.delivery_date + timedelta(days=1),
                     reason=f"Изменены количества в заявке на {order.delivery_date.isoformat()}",
                     actor=actor, force_review=True)
    db.commit()
    db.refresh(order)
    return order

def confirm_order(db: Session, order_id: int, actor: str = "manager") -> DayOrder:
    order = db.query(DayOrder).filter(DayOrder.id == order_id).first()
    if not order:
        raise ValueError("Заявка не найдена")
    if order.delivery_date < local_today():
        raise ValueError("Нельзя подтвердить заявку за прошедший день. Она сохранена в истории.")
    if not order.is_enabled:
        raise ValueError("Нельзя подтвердить отключённый день")
    if order.status == "sent":
        raise ValueError("Заявка уже отправлена")
    if order.status == "cancelled":
        raise ValueError("Заявка отменена")
    if order.status not in ("pending_confirmation", "needs_review", "send_error"):
        # allow confirming draft too
        if order.status != "draft":
            raise ValueError(f"Нельзя подтвердить заявку в статусе: {ORDER_STATUS.get(order.status, order.status)}")

    # Ensure all lines have confirmed qty; default to recommended
    for line in order.lines:
        if line.confirmed_qty is None:
            line.confirmed_qty = float(line.recommended_qty)

    # If total is zero, we can confirm but it shouldn't be sent as empty order
    order.status = "awaiting_send"  # confirmed and waiting for auto-send
    order.confirmed_version = order.version
    order.needs_review_reason = ""
    order.last_error = ""
    order.send_scheduled_at = make_send_scheduled_at(order.delivery_date)
    # send_key is determined at send time by version to avoid reuse issues
    order.send_key = None
    order.updated_at = datetime.utcnow()
    _add_history(db, order, "confirmed", f"Заявка подтверждена менеджером (версия {order.version}).", actor=actor, version=order.version)

    # After confirmation, subsequent days may depend on this (confirmed incoming now counts) -> recalc subsequent
    db.flush()
    recalculate_plan(db, order.weekly_plan_id, from_date=order.delivery_date + timedelta(days=1),
                     reason=f"Подтверждена заявка на {order.delivery_date.isoformat()}",
                     actor=actor, force_review=True)
    db.commit()
    db.refresh(order)
    return order

def confirm_order_with_action(db: Session, order_id: int, action: str, quantities: dict[int, float] | None = None, actor: str = "manager", comment: str = "") -> DayOrder:
    """
    action: accept_recommended | keep_previous | custom
    """
    order = db.query(DayOrder).filter(DayOrder.id == order_id).first()
    if not order:
        raise ValueError("Заявка не найдена")
    if not order.is_enabled:
        raise ValueError("Нельзя подтвердить отключённый день")
    if order.status == "sent":
        raise ValueError("Заявка уже отправлена")

    if action == "accept_recommended":
        for line in order.lines:
            line.confirmed_qty = float(line.recommended_qty)
        details = "Менеджер принял новую рекомендацию."
        if comment and comment.strip():
            details += f" Комментарий: {comment.strip()}"
        _add_history(db, order, "decision_accept_recommended", details, actor=actor)
    elif action == "keep_previous":
        # keep existing confirmed_qty as is; if none, fall back to recommended
        for line in order.lines:
            if line.confirmed_qty is None:
                line.confirmed_qty = float(line.recommended_qty)
        details = "Менеджер оставил прежнее количество."
        if comment and comment.strip():
            details += f" Комментарий: {comment.strip()}"
        _add_history(db, order, "decision_keep_previous", details, actor=actor)
    elif action == "custom":
        if not quantities:
            raise ValueError("Не указаны количества")
        for line in order.lines:
            if line.product_id in quantities:
                v = float(int(quantities[line.product_id]))
                if v < 0:
                    raise ValueError("Количество не может быть отрицательным")
                line.confirmed_qty = v
        details = "Менеджер задал собственные количества."
        if comment and comment.strip():
            details += f" Комментарий: {comment.strip()}"
        _add_history(db, order, "decision_custom", details, actor=actor)
    else:
        raise ValueError("Неизвестное действие")

    order.needs_review_reason = ""
    order.last_error = ""
    order.updated_at = datetime.utcnow()
    db.flush()
    return confirm_order(db, order_id, actor=actor)

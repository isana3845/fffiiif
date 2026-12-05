from __future__ import annotations
from datetime import date, datetime, timedelta
from math import ceil
from sqlalchemy.orm import Session
from app.models import (
    Product, WeeklyPlan, DayOrder, OrderLine, OrderHistory,
    InventoryBatch, SalesHistory, ORDER_STATUS, PlanningCondition
)
from app.services.forecast_service import forecast_for_date
from app.services.inventory_service import get_usable_stock

def _add_history(db: Session, order: DayOrder, action: str, details: str, actor: str = "system", version: int | None = None):
    db.add(OrderHistory(
        order_id=order.id,
        action=action,
        actor=actor,
        details=details,
        version=version if version is not None else order.version,
        created_at=datetime.utcnow(),
    ))

def _get_plan_orders(db: Session, plan: WeeklyPlan) -> list[DayOrder]:
    return (
        db.query(DayOrder)
        .filter(DayOrder.weekly_plan_id == plan.id)
        .order_by(DayOrder.delivery_date.asc())
        .all()
    )

def _incoming_qty_for_order(order: DayOrder, product_id: int) -> float:
    """Quantity expected to arrive for planning.
    - sent: sent qty
    - confirmed/awaiting_send: confirmed qty
    - pending/needs_review/draft/send_error: recommended qty as planning assumption (not guaranteed)
    """
    if not order.is_enabled or order.status == "cancelled":
        return 0.0
    for line in order.lines:
        if line.product_id == product_id:
            if order.status == "sent" and line.sent_qty is not None:
                return float(line.sent_qty)
            if order.status in ("confirmed", "awaiting_send"):
                return float(line.confirmed_qty) if line.confirmed_qty is not None else float(line.recommended_qty)
            # planning assumption for not-yet-confirmed orders
            return float(line.recommended_qty)
    return 0.0

def _coverage_end_date(plan_orders: list[DayOrder], order: DayOrder) -> date:
    """Cover demand until next enabled order day (exclusive). If none, cover just that day."""
    enabled_dates = sorted([o.delivery_date for o in plan_orders if o.is_enabled and o.status != "cancelled"])
    for d in enabled_dates:
        if d > order.delivery_date:
            return d  # exclusive
    return order.delivery_date + timedelta(days=1)

def _condition_multiplier(db: Session, plan_id: int, target_date: date) -> tuple[float, list[dict], float]:
    conds = db.query(PlanningCondition).filter(
        PlanningCondition.weekly_plan_id == plan_id,
        PlanningCondition.is_active == True,  # noqa: E712
    ).all()
    total_pct = 0.0
    applied = []
    for c in conds:
        if c.delivery_date is None or c.delivery_date == target_date:
            total_pct += float(c.impact_percent or 0)
            applied.append({
                "name": c.name,
                "kind": c.kind,
                "impact_percent": float(c.impact_percent or 0),
                "date": c.delivery_date.isoformat() if c.delivery_date else None,
                "note": c.note,
            })
    total_pct = max(-90.0, min(300.0, total_pct))
    mult = 1.0 + (total_pct / 100.0)
    return mult, applied, total_pct

def _forecast_demand_range(db: Session, product: Product, start: date, end_exclusive: date, plan_id: int | None = None) -> tuple[float, list[dict], list[dict]]:
    total = 0.0
    details = []
    all_conditions = []
    d = start
    while d < end_exclusive:
        f = forecast_for_date(db, product, d)
        mult = 1.0
        conds = []
        pct = 0.0
        if plan_id is not None:
            mult, conds, pct = _condition_multiplier(db, plan_id, d)
        adjusted = round(f["demand"] * mult, 2)
        total += adjusted
        details.append({"date": d.isoformat(), **f, "condition_multiplier": mult, "condition_percent": pct, "adjusted_demand": adjusted, "conditions": conds})
        for c in conds:
            if c not in all_conditions:
                all_conditions.append(c)
        d += timedelta(days=1)
    return round(total, 2), details, all_conditions

def _expired_before(db: Session, product_id: int, on_date: date) -> float:
    batches = db.query(InventoryBatch).filter(InventoryBatch.product_id == product_id).all()
    return round(sum(b.remaining_quantity for b in batches if b.expiry_date < on_date), 2)

def _usable_on_date(db: Session, product_id: int, on_date: date) -> float:
    return get_usable_stock(db, product_id, on_date)["usable"]

def calculate_order_recommendations(db: Session, plan: WeeklyPlan, target_order: DayOrder, products: list[Product], plan_orders: list[DayOrder]) -> None:
    """
    Recalculate recommendations for target_order based on current state of previous orders.
    Does NOT overwrite confirmed_qty. Does NOT change status except caller decides.
    """
    prev_orders = [o for o in plan_orders if o.delivery_date < target_order.delivery_date]
    for product in products:
        # Starting stock: usable batches not expired on target date
        usable = _usable_on_date(db, product.id, target_order.delivery_date)
        expired = _expired_before(db, product.id, target_order.delivery_date)

        # Subtract demand consumed by previous plan days (from plan start up to day before target)
        consumed_before = 0.0
        plan_start = plan.week_start
        d = plan_start
        while d < target_order.delivery_date:
            f = forecast_for_date(db, product, d)
            mult, _, _ = _condition_multiplier(db, plan.id, d)
            consumed_before += f["demand"] * mult
            d += timedelta(days=1)

        # Add incoming from previous orders that are actually confirmed/awaiting/sent
        incoming_before = 0.0
        for o in prev_orders:
            if o.delivery_date >= plan_start:  # within plan
                incoming_before += _incoming_qty_for_order(o, product.id)

        projected_before = usable - consumed_before + incoming_before

        # Coverage period: target day until next enabled delivery
        coverage_end = _coverage_end_date(plan_orders, target_order)
        coverage_demand, _details, applied_conditions = _forecast_demand_range(db, product, target_order.delivery_date, coverage_end, plan_id=plan.id)

        safety = 0.0
        # small safety buffer: 10% of coverage, at least 1 if there is demand, rounded
        if coverage_demand > 0:
            safety = max(1.0, round(coverage_demand * 0.1, 0))

        raw = coverage_demand + safety - projected_before
        recommended = max(0, int(ceil(raw)))

        # If no demand and no stock pressure, keep 0
        if coverage_demand == 0 and projected_before >= 0:
            recommended = 0

        # upsert line
        line = next((l for l in target_order.lines if l.product_id == product.id), None)
        note_parts = [
            f"Покрытие: {coverage_demand:g} шт ({target_order.delivery_date.isoformat()} до {(coverage_end - timedelta(days=1)).isoformat()})",
            f"Запас безопасности: {safety:g}",
            f"Пригодный остаток на дату: {usable:g}",
            f"Просрочено: {expired:g}",
            f"Ожидаемый расход до даты: {round(consumed_before,2):g}",
            f"Ожидаемые поступления до даты: {round(incoming_before,2):g}",
        ]
        if applied_conditions:
            cond_text = "; ".join([f"{c['name']} ({'+' if c['impact_percent']>=0 else ''}{c['impact_percent']:g}%)" for c in applied_conditions])
            note_parts.append(f"Условия: {cond_text}")
        if not line:
            line = OrderLine(
                order_id=target_order.id,
                product_id=product.id,
            )
            db.add(line)
            target_order.lines.append(line)

        line.recommended_qty = float(recommended)
        line.forecast_demand = float(coverage_demand)
        line.usable_stock = float(max(0, round(projected_before, 2)))  # projected available before arrival
        line.expired_stock = float(expired)
        line.expected_incoming = float(round(incoming_before, 2))
        line.safety_stock = float(safety)
        line.calc_note = " | ".join(note_parts)

def recalculate_plan(db: Session, plan_id: int, from_date: date | None = None, reason: str = "Плановый пересчёт", actor: str = "system", force_review: bool = False) -> dict:
    """
    Recalculate recommendations for all orders on/after from_date.
    If a previously confirmed/awaiting_send order gets a different recommendation,
    mark it as needs_review but DO NOT overwrite confirmed_qty.
    If force_review is True, all affected subsequent active orders are marked as needs_review
    (used when a previous order was changed).
    Sent orders are not changed; we only record warning in subsequent orders' notes/history.
    """
    plan = db.query(WeeklyPlan).filter(WeeklyPlan.id == plan_id).first()
    if not plan:
        raise ValueError("План не найден")

    products = db.query(Product).filter(Product.is_active == True).order_by(Product.id).all()  # noqa: E712
    plan_orders = _get_plan_orders(db, plan)

    changed = []
    warnings = []

    for order in plan_orders:
        if from_date and order.delivery_date < from_date:
            continue
        if not order.is_enabled:
            # still keep lines? skip recalculation for disabled days but don't break chain
            continue
        if order.status == "cancelled":
            continue

        # capture old recommendations
        old_recs = {l.product_id: float(l.recommended_qty) for l in order.lines}

        # For sent orders: do not mutate. But we need to consider them as incoming (already handled).
        if order.status == "sent":
            # check if something before changed - we can't alter sent order; add warning if downstream was affected
            continue

        calculate_order_recommendations(db, plan, order, products, plan_orders)

        # detect changes
        diffs = []
        for line in order.lines:
            old = old_recs.get(line.product_id)
            new = float(line.recommended_qty)
            if old is None:
                continue
            if abs(old - new) > 0.001:
                pname = next((p.name for p in products if p.id == line.product_id), f"SKU {line.product_id}")
                diffs.append({"product": pname, "old": old, "new": new})

        diff_text = "; ".join([f"{d['product']}: {d['old']:g} -> {d['new']:g}" for d in diffs]) if diffs else ""
        must_review = bool(diffs) or force_review

        if must_review:
            if order.status in ("confirmed", "awaiting_send", "send_error"):
                old_status = order.status
                order.status = "needs_review"
                reason_tail = f" Изменения: {diff_text}." if diff_text else " Рекомендации проверены после изменения предыдущей заявки."
                order.needs_review_reason = f"Пересчитано: {reason}.{reason_tail}"
                order.version += 1  # new version requires reconfirmation
                order.send_key = None
                order.send_scheduled_at = None
                _add_history(db, order, "recalculated_needs_review",
                             f"Причина: {reason}.{reason_tail} Требуется повторное подтверждение.",
                             actor=actor, version=order.version)
                changed.append({"order_id": order.id, "date": order.delivery_date.isoformat(), "status": order.status, "diffs": diffs})
            else:
                # draft / pending_confirmation / needs_review - mark as needs_review when forced by previous change
                if force_review and order.status in ("pending_confirmation", "draft"):
                    order.status = "needs_review"
                    reason_tail = f" Изменения: {diff_text}." if diff_text else " Изменилась предыдущая заявка, проверьте эту заявку."
                    order.needs_review_reason = f"Требуется проверка: {reason}.{reason_tail}"
                    order.send_key = None
                    order.send_scheduled_at = None
                    _add_history(db, order, "marked_needs_review",
                                 f"Причина: {reason}.{reason_tail}",
                                 actor=actor, version=order.version)
                    changed.append({"order_id": order.id, "date": order.delivery_date.isoformat(), "status": order.status, "diffs": diffs})
                else:
                    # already needs_review or no force - just update recommendations/history
                    if order.status == "draft":
                        order.status = "pending_confirmation"
                    if diffs:
                        _add_history(db, order, "recalculated",
                                     f"Причина: {reason}. Обновлены рекомендации: {diff_text}",
                                     actor=actor, version=order.version)
                        changed.append({"order_id": order.id, "date": order.delivery_date.isoformat(), "status": order.status, "diffs": diffs})
                    elif force_review and order.status == "needs_review":
                        # ensure reason reflects latest upstream change
                        reason_tail = " Изменилась предыдущая заявка, проверьте эту заявку."
                        order.needs_review_reason = f"Требуется проверка: {reason}.{reason_tail}"
                        _add_history(db, order, "marked_needs_review",
                                     f"Причина: {reason}.{reason_tail}",
                                     actor=actor, version=order.version)
                        changed.append({"order_id": order.id, "date": order.delivery_date.isoformat(), "status": order.status, "diffs": diffs})
        else:
            # No diff and not forced
            if order.status == "draft":
                order.status = "pending_confirmation"

        # if sent orders existed before this and we recalculated after them, add warning note
        # (handled by caller context; we also mark warnings when earlier sent order influenced)
    
    # Detect sent orders that are before from_date but may be impacted - we should warn on affected future orders
    if from_date:
        sent_before_or_at = [o for o in plan_orders if o.status == "sent" and o.delivery_date >= from_date]
        # not expected; sent orders are skipped
        pass

    # Add warnings for future orders if any sent order exists after from_date? No. 
    # If a previous order changed (from_date context), and there are sent orders after it - they can't be changed.
    if from_date:
        for o in plan_orders:
            if o.delivery_date > from_date and o.status == "sent":
                # There is a sent order after the change - we must warn
                warnings.append({
                    "order_id": o.id,
                    "date": o.delivery_date.isoformat(),
                    "message": f"Отправленная заявка на {o.delivery_date.isoformat()} не изменялась автоматически. Проверьте, не требуется ли корректирующая заявка."
                })
                _add_history(db, o, "warning_sent_affected",
                             f"Предыдущий заказ изменён ({reason}), но отправленная заявка не менялась. Проверьте необходимость корректировки.",
                             actor=actor, version=o.version)

    db.flush()
    return {"changed": changed, "warnings": warnings}

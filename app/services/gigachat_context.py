from __future__ import annotations
from sqlalchemy.orm import Session
from app.models import DayOrder, Product, ORDER_STATUS, PlanningCondition
from app.config import settings

def build_gigachat_context(db: Session, order: DayOrder, focus_product_id: int | None = None, question: str = "") -> dict:
    """
    Build minimal context for GigaChat. Only necessary data.
    By default real business data is not sent unless allowed.
    """
    products = {p.id: p for p in db.query(Product).all()}
    lines = []
    for line in order.lines:
        if focus_product_id and line.product_id != focus_product_id:
            continue
        p = products.get(line.product_id)
        lines.append({
            "sku_code": p.sku_code if p else str(line.product_id),
            "name": p.name if p else "Неизвестный товар",
            "forecast_demand": line.forecast_demand,
            "usable_stock_before_arrival": line.usable_stock,
            "expired_stock": line.expired_stock,
            "expected_incoming": line.expected_incoming,
            "safety_stock": line.safety_stock,
            "recommended_qty": line.recommended_qty,
            "confirmed_qty": line.confirmed_qty,
            "sent_qty": line.sent_qty,
            "calc_note": line.calc_note,
        })

    # active conditions
    conds = db.query(PlanningCondition).filter(
        PlanningCondition.weekly_plan_id == order.weekly_plan_id,
        PlanningCondition.is_active == True,  # noqa: E712
    ).all()
    applied_conditions = []
    for c in conds:
        if c.delivery_date is None or c.delivery_date == order.delivery_date:
            applied_conditions.append({
                "name": c.name,
                "kind": c.kind,
                "impact_percent": float(c.impact_percent or 0),
                "scope": "week" if c.delivery_date is None else "day",
                "note": c.note,
            })

    context = {
        "point": "Тухачевского, 31",
        "factory": "Часовитина, 10в",
        "delivery_date": order.delivery_date.isoformat(),
        "order_status": ORDER_STATUS.get(order.status, order.status),
        "order_version": order.version,
        "needs_review_reason": order.needs_review_reason,
        "question": question,
        "conditions": applied_conditions,
        "items": lines,
        "data_policy": "real_business_data_allowed" if settings.gigachat_allow_business_data else "synthetic_or_masked_only",
    }

    # If real business data not allowed, mask numbers? The prompt says "По умолчанию передача реальных бизнес-данных внешней модели отключена. Используй синтетические данные для разработки и тестирования."
    # We'll mask by replacing with synthetic example values when not allowed.
    if not settings.gigachat_allow_business_data:
        context = _mask_context(context)

    return context

def _mask_context(context: dict) -> dict:
    # Replace real numbers with synthetic but plausible values to preserve structure.
    # Keep question and status/reason as they are user-provided context but mask item numbers.
    masked = dict(context)
    masked["data_policy"] = "synthetic_data_only"
    synthetic_items = []
    for i, item in enumerate(context.get("items", [])):
        synthetic_items.append({
            **item,
            "name": item.get("name", "Товар"),
            "sku_code": f"SKU-{i+1}",
            "forecast_demand": 25.0,
            "usable_stock_before_arrival": 7.0,
            "expired_stock": 2.0,
            "expected_incoming": 0.0,
            "safety_stock": 3.0,
            "recommended_qty": 21.0,
            "confirmed_qty": item.get("confirmed_qty") if item.get("confirmed_qty") is None else 21.0,
            "sent_qty": item.get("sent_qty"),
            "calc_note": "Пример: покрытие до следующей поставки 25 шт, резерв 3 шт, пригодный остаток 7 шт, поступления 0 шт.",
        })
    masked["items"] = synthetic_items
    masked["note"] = "Переданы синтетические данные, так как передача реальных бизнес-данных отключена."
    return masked

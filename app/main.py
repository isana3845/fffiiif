from __future__ import annotations
from datetime import date, datetime, timedelta
from pathlib import Path
from fastapi import FastAPI, Request, Depends, Form, HTTPException, UploadFile, File
from fastapi.responses import HTMLResponse, RedirectResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from fastapi.exceptions import RequestValidationError
from starlette.exceptions import HTTPException as StarletteHTTPException
from sqlalchemy.orm import Session

from app.database import Base, engine, get_db, SessionLocal
from app.config import settings
from app.models import Product, InventoryBatch, SalesHistory, DayOrder, OrderLine, WeeklyPlan, ORDER_STATUS, PlanningCondition
from app.services.order_service import (
    ensure_week_plan, get_week_start, local_today, WEEKDAY_NAMES_RU,
    set_day_enabled, update_order_quantities, confirm_order_with_action
)
from app.services.recalculation_service import recalculate_plan
from app.services.scheduler_service import start_scheduler, shutdown_scheduler
from app.services.send_service import get_send_notifications, check_and_send_due_orders
from app.services.gigachat_service import explain as gigachat_explain, is_enabled as gigachat_is_enabled
from app.services.gigachat_context import build_gigachat_context
from app.services.import_service import import_sales_history, import_inventory

app = FastAPI(title=settings.app_name)
BASE_DIR = Path(__file__).resolve().parent
app.mount("/static", StaticFiles(directory=str(BASE_DIR / "static")), name="static")
templates = Jinja2Templates(directory=str(BASE_DIR / "templates"))

@app.exception_handler(StarletteHTTPException)
async def http_exception_handler(request: Request, exc: StarletteHTTPException):
    # Keep JSON for explicit internal API calls, but show friendly page for browser navigation.
    accept = (request.headers.get("accept") or "")
    if request.url.path.startswith("/internal/") and "text/html" not in accept:
        return JSONResponse({"ok": False, "detail": exc.detail}, status_code=exc.status_code)
    back_url = request.headers.get("referer") or "/"
    title = "Страница не найдена" if exc.status_code == 404 else "Не удалось выполнить действие"
    message = str(exc.detail) if exc.detail else "Произошла ошибка."
    return templates.TemplateResponse("error.html", {"request": request, "title": title, "message": message, "back_url": back_url}, status_code=exc.status_code)

@app.exception_handler(RequestValidationError)
async def validation_exception_handler(request: Request, exc: RequestValidationError):
    back_url = request.headers.get("referer") or "/"
    return templates.TemplateResponse("error.html", {"request": request, "title": "Проверьте данные", "message": "Не удалось обработать запрос. Проверьте введённые данные и попробуйте снова.", "back_url": back_url}, status_code=400)

@app.exception_handler(Exception)
async def unhandled_exception_handler(request: Request, exc: Exception):
    back_url = request.headers.get("referer") or "/"
    return templates.TemplateResponse("error.html", {"request": request, "title": "Что-то пошло не так", "message": "Произошла непредвиденная ошибка. Попробуйте вернуться назад и повторить действие.", "back_url": back_url}, status_code=500)


def _status_label(status: str) -> str:
    return ORDER_STATUS.get(status, status)

templates.env.globals["status_label"] = _status_label
templates.env.globals["weekday_names"] = WEEKDAY_NAMES_RU
templates.env.globals["gigachat_enabled"] = gigachat_is_enabled
templates.env.globals["today"] = local_today
templates.env.globals["timedelta"] = timedelta

def _seed_demo_data(db: Session):
    if db.query(Product).count() > 0:
        return
    products = [
        Product(name="Ролл Филадельфия", sku_code="SKU-001", unit="шт", shelf_life_days=2, min_stock=5, default_daily_demand=18),
        Product(name="Ролл Калифорния", sku_code="SKU-002", unit="шт", shelf_life_days=2, min_stock=4, default_daily_demand=14),
        Product(name="Ролл с лососем", sku_code="SKU-003", unit="шт", shelf_life_days=2, min_stock=4, default_daily_demand=12),
        Product(name="Ролл с угрём", sku_code="SKU-004", unit="шт", shelf_life_days=2, min_stock=3, default_daily_demand=10),
        Product(name="Сет Классический", sku_code="SKU-005", unit="шт", shelf_life_days=2, min_stock=2, default_daily_demand=8),
        Product(name="Сет Большой", sku_code="SKU-006", unit="шт", shelf_life_days=2, min_stock=2, default_daily_demand=6),
        Product(name="Онигири с лососем", sku_code="SKU-007", unit="шт", shelf_life_days=1, min_stock=5, default_daily_demand=16),
        Product(name="Поке с курицей", sku_code="SKU-008", unit="шт", shelf_life_days=2, min_stock=3, default_daily_demand=9),
        Product(name="Салат Чука", sku_code="SKU-009", unit="шт", shelf_life_days=3, min_stock=4, default_daily_demand=11),
        Product(name="Моти Манго-Маракуйя", sku_code="SKU-010", unit="шт", shelf_life_days=5, min_stock=3, default_daily_demand=7),
    ]
    db.add_all(products)
    db.flush()

    today = local_today()
    # Inventory batches (some usable, some near expiry)
    inv = [
        InventoryBatch(product_id=products[0].id, quantity=10, remaining_quantity=10, received_date=today - timedelta(days=1), expiry_date=today + timedelta(days=1), note="Партия"),
        InventoryBatch(product_id=products[1].id, quantity=8, remaining_quantity=8, received_date=today - timedelta(days=1), expiry_date=today + timedelta(days=1), note="Партия"),
        InventoryBatch(product_id=products[2].id, quantity=6, remaining_quantity=6, received_date=today - timedelta(days=1), expiry_date=today, note="Истекает сегодня"),
        InventoryBatch(product_id=products[3].id, quantity=5, remaining_quantity=5, received_date=today - timedelta(days=2), expiry_date=today - timedelta(days=1), note="Просрочено"),
        InventoryBatch(product_id=products[4].id, quantity=4, remaining_quantity=4, received_date=today - timedelta(days=1), expiry_date=today + timedelta(days=1), note="Партия"),
        InventoryBatch(product_id=products[5].id, quantity=3, remaining_quantity=3, received_date=today - timedelta(days=1), expiry_date=today + timedelta(days=1), note="Партия"),
        InventoryBatch(product_id=products[6].id, quantity=12, remaining_quantity=12, received_date=today, expiry_date=today + timedelta(days=1), note="Свежая партия"),
        InventoryBatch(product_id=products[7].id, quantity=5, remaining_quantity=5, received_date=today - timedelta(days=1), expiry_date=today + timedelta(days=1), note="Партия"),
        InventoryBatch(product_id=products[8].id, quantity=9, remaining_quantity=9, received_date=today - timedelta(days=1), expiry_date=today + timedelta(days=2), note="Партия"),
        InventoryBatch(product_id=products[9].id, quantity=6, remaining_quantity=6, received_date=today - timedelta(days=2), expiry_date=today + timedelta(days=3), note="Партия"),
    ]
    db.add_all(inv)

    # Sales history for last 28 days (simple pattern)
    import random
    random.seed(42)
    for p in products:
        for i in range(1, 29):
            d = today - timedelta(days=i)
            base = p.default_daily_demand
            # weekend bump
            factor = 1.25 if d.weekday() >= 4 else 1.0
            noise = random.uniform(-0.15, 0.15)
            qty = max(0, round(base * factor * (1 + noise), 0))
            db.add(SalesHistory(product_id=p.id, sale_date=d, quantity=qty))

    db.commit()

@app.on_event("startup")
def on_startup():
    Base.metadata.create_all(bind=engine)
    db = SessionLocal()
    try:
        _seed_demo_data(db)
    finally:
        db.close()
    start_scheduler()

@app.on_event("shutdown")
def on_shutdown():
    shutdown_scheduler()

def _get_plan_or_404(db: Session, week_start: date) -> WeeklyPlan:
    plan = db.query(WeeklyPlan).filter(WeeklyPlan.week_start == week_start).first()
    if not plan:
        raise HTTPException(status_code=404, detail="План недели не найден")
    return plan

def _week_context(db: Session, plan: WeeklyPlan):
    orders = db.query(DayOrder).filter(DayOrder.weekly_plan_id == plan.id).order_by(DayOrder.delivery_date).all()
    products = db.query(Product).filter(Product.is_active == True).order_by(Product.id).all()  # noqa: E712
    # build summary grid
    grid = []
    totals_by_day = {o.id: 0 for o in orders}
    grand_total = 0
    for p in products:
        row = {"product": p, "cells": [], "total": 0}
        for o in orders:
            line = next((l for l in o.lines if l.product_id == p.id), None)
            qty = None
            recommended = None
            confirmed = None
            needs_review = False
            if line:
                recommended = int(line.recommended_qty)
                confirmed = int(line.confirmed_qty) if line.confirmed_qty is not None else None
                qty = confirmed if confirmed is not None else recommended
                needs_review = (o.status == "needs_review")
            cell = {
                "order": o,
                "line": line,
                "qty": qty,
                "recommended": recommended,
                "confirmed": confirmed,
                "is_enabled": o.is_enabled,
            }
            row["cells"].append(cell)
            if o.is_enabled and qty:
                row["total"] += qty
                totals_by_day[o.id] += qty
                grand_total += qty
        grid.append(row)

    stats = {
        "total_orders": len(orders),
        "active_days": sum(1 for o in orders if o.is_enabled),
        "confirmed": sum(1 for o in orders if o.status in ("awaiting_send", "confirmed")),
        "needs_review": sum(1 for o in orders if o.status == "needs_review"),
        "awaiting_send": sum(1 for o in orders if o.status == "awaiting_send"),
        "sent": sum(1 for o in orders if o.status == "sent"),
        "total_qty": grand_total,
        "pending": sum(1 for o in orders if o.status in ("pending_confirmation", "draft")),
        "errors": sum(1 for o in orders if o.status == "send_error"),
    }
    notifications = get_send_notifications(db)
    # also warnings for sent orders impacted
    sent_warnings = []
    for o in orders:
        for h in o.history:
            if h.action == "warning_sent_affected":
                sent_warnings.append({"order_id": o.id, "date": o.delivery_date.isoformat(), "message": h.details})
                break
    return {
        "plan": plan,
        "orders": orders,
        "products": products,
        "grid": grid,
        "totals_by_day": totals_by_day,
        "grand_total": grand_total,
        "stats": stats,
        "notifications": notifications,
        "sent_warnings": sent_warnings,
    }

@app.get("/", response_class=HTMLResponse)
def index():
    ws = get_week_start(local_today())
    return RedirectResponse(url=f"/week/{ws.isoformat()}", status_code=303)

@app.get("/week/{week_start}", response_class=HTMLResponse)
def week_view(week_start: str, request: Request, db: Session = Depends(get_db)):
    try:
        ws = date.fromisoformat(week_start)
    except ValueError:
        raise HTTPException(400, "Некорректная дата")
    plan = ensure_week_plan(db, ws)
    # refresh after ensure
    db.expire_all()
    plan = db.query(WeeklyPlan).filter(WeeklyPlan.id == plan.id).first()
    ctx = _week_context(db, plan)
    ctx.update({
        "request": request,
        "week_start": ws,
        "prev_week": (ws - timedelta(days=7)).isoformat(),
        "next_week": (ws + timedelta(days=7)).isoformat(),
    })
    return templates.TemplateResponse("week.html", ctx)

@app.post("/week/{week_start}/recalculate")
def week_recalculate(week_start: str, db: Session = Depends(get_db)):
    ws = date.fromisoformat(week_start)
    plan = ensure_week_plan(db, ws)
    recalculate_plan(db, plan.id, from_date=ws, reason="Ручной пересчёт менеджером", actor="manager")
    db.commit()
    return RedirectResponse(url=f"/week/{ws.isoformat()}", status_code=303)

@app.get("/orders/{order_id}", response_class=HTMLResponse)
def order_detail(order_id: int, request: Request, db: Session = Depends(get_db)):
    order = db.query(DayOrder).filter(DayOrder.id == order_id).first()
    if not order:
        raise HTTPException(404, "Заявка не найдена")
    products = db.query(Product).filter(Product.is_active == True).order_by(Product.id).all()  # noqa: E712
    plan = db.query(WeeklyPlan).filter(WeeklyPlan.id == order.weekly_plan_id).first()
    # map lines by product
    lines = []
    for p in products:
        line = next((l for l in order.lines if l.product_id == p.id), None)
        lines.append({"product": p, "line": line})
    history = list(reversed(order.history))  # chronological
    notifications = get_send_notifications(db)
    order_notifications = [n for n in notifications if n["order_id"] == order.id]
    conditions = db.query(PlanningCondition).filter(
        PlanningCondition.weekly_plan_id == order.weekly_plan_id,
        PlanningCondition.is_active == True,  # noqa: E712
    ).order_by(PlanningCondition.delivery_date.is_(None).desc(), PlanningCondition.delivery_date, PlanningCondition.id).all()
    # split for display
    day_conditions = [c for c in conditions if c.delivery_date == order.delivery_date]
    week_conditions = [c for c in conditions if c.delivery_date is None]
    return templates.TemplateResponse("order_detail.html", {
        "request": request,
        "order": order,
        "plan": plan,
        "lines": lines,
        "history": history,
        "weekday_name": WEEKDAY_NAMES_RU[order.delivery_date.weekday()],
        "notifications": order_notifications,
        "day_conditions": day_conditions,
        "week_conditions": week_conditions,
    })

@app.post("/orders/{order_id}/toggle")
async def toggle_day(order_id: int, request: Request, db: Session = Depends(get_db)):
    form = await request.form()
    enabled = form.get("enabled") == "1"
    try:
        order = set_day_enabled(db, order_id, enabled=enabled, actor="manager")
    except ValueError as e:
        raise HTTPException(400, str(e))
    return RedirectResponse(url=f"/orders/{order.id}", status_code=303)

@app.post("/orders/{order_id}/update")
async def update_qty(order_id: int, request: Request, db: Session = Depends(get_db)):
    form = await request.form()
    order = db.query(DayOrder).filter(DayOrder.id == order_id).first()
    if not order:
        raise HTTPException(404, "Заявка не найдена")
    quantities = {}
    for line in order.lines:
        key = f"qty_{line.product_id}"
        if key in form:
            val = form.get(key)
            try:
                quantities[line.product_id] = float(val) if val != "" else 0.0
            except ValueError:
                quantities[line.product_id] = 0.0
    comment = (form.get("comment") or "").strip()
    try:
        update_order_quantities(db, order_id, quantities, actor="manager", comment=comment)
    except ValueError as e:
        raise HTTPException(400, str(e))
    plan = db.query(WeeklyPlan).filter(WeeklyPlan.id == order.weekly_plan_id).first()
    return RedirectResponse(url=f"/week/{plan.week_start.isoformat()}", status_code=303)

@app.post("/orders/{order_id}/confirm")
async def confirm(order_id: int, request: Request, db: Session = Depends(get_db)):
    form = await request.form()
    action = form.get("action", "accept_recommended")
    order = db.query(DayOrder).filter(DayOrder.id == order_id).first()
    if not order:
        raise HTTPException(404, "Заявка не найдена")
    quantities = {}
    if action == "custom":
        for line in order.lines:
            key = f"qty_{line.product_id}"
            if key in form:
                try:
                    quantities[line.product_id] = float(form.get(key) or 0)
                except ValueError:
                    quantities[line.product_id] = 0.0
    comment = (form.get("comment") or "").strip()
    try:
        confirm_order_with_action(db, order_id, action=action, quantities=quantities if action == "custom" else None, actor="manager", comment=comment)
    except ValueError as e:
        raise HTTPException(400, str(e))
    plan = db.query(WeeklyPlan).filter(WeeklyPlan.id == order.weekly_plan_id).first()
    return RedirectResponse(url=f"/week/{plan.week_start.isoformat()}", status_code=303)

@app.post("/orders/{order_id}/conditions/add")
async def add_condition(order_id: int, request: Request, db: Session = Depends(get_db)):
    order = db.query(DayOrder).filter(DayOrder.id == order_id).first()
    if not order:
        raise HTTPException(404, "Заявка не найдена")
    if order.delivery_date < local_today():
        raise HTTPException(400, "Нельзя менять условия для прошедшего дня. Он сохранён в истории.")
    form = await request.form()
    name = (form.get("name") or "").strip()
    kind = (form.get("kind") or "other").strip()
    scope = (form.get("scope") or "day").strip()
    note = (form.get("note") or "").strip()
    impact_raw = (form.get("impact_percent") or "0").strip().replace(",", ".")
    try:
        impact_percent = float(impact_raw)
    except ValueError:
        impact_percent = 0.0
    if not name:
        raise HTTPException(400, "Укажите название условия")

    cond = PlanningCondition(
        weekly_plan_id=order.weekly_plan_id,
        delivery_date=order.delivery_date if scope == "day" else None,
        name=name,
        kind=kind,
        impact_percent=impact_percent,
        note=note,
        is_active=True,
    )
    db.add(cond)
    db.flush()

    # Recalculate affected orders
    from app.services.recalculation_service import recalculate_plan as _recalc
    from_date = order.delivery_date if scope == "day" else order.weekly_plan.week_start if order.weekly_plan else order.delivery_date
    # need plan start
    plan = db.query(WeeklyPlan).filter(WeeklyPlan.id == order.weekly_plan_id).first()
    start = plan.week_start if plan else order.delivery_date
    if scope == "week":
        from_date = start
    _recalc(db, order.weekly_plan_id, from_date=from_date, reason=f"Добавлено условие: {name}", actor="manager", force_review=True)
    db.commit()
    return RedirectResponse(url=f"/orders/{order_id}", status_code=303)

@app.post("/conditions/{condition_id}/delete")
async def delete_condition(condition_id: int, request: Request, db: Session = Depends(get_db)):
    cond = db.query(PlanningCondition).filter(PlanningCondition.id == condition_id).first()
    if not cond:
        raise HTTPException(404, "Условие не найдено")
    order_id = None
    # find an order to redirect back to
    form = await request.form()
    order_id = form.get("order_id")
    if order_id:
        try:
            ref_order = db.query(DayOrder).filter(DayOrder.id == int(order_id)).first()
            if ref_order and ref_order.delivery_date < local_today():
                # allow deleting only if not trying to change past context; but keep simple
                pass
        except Exception:
            pass
    plan_id = cond.weekly_plan_id
    from_date = cond.delivery_date
    name = cond.name
    cond.is_active = False
    db.flush()
    plan = db.query(WeeklyPlan).filter(WeeklyPlan.id == plan_id).first()
    start = from_date or (plan.week_start if plan else None)
    from app.services.recalculation_service import recalculate_plan as _recalc
    _recalc(db, plan_id, from_date=start, reason=f"Удалено условие: {name}", actor="manager", force_review=True)
    db.commit()
    if order_id:
        return RedirectResponse(url=f"/orders/{int(order_id)}", status_code=303)
    if plan:
        return RedirectResponse(url=f"/week/{plan.week_start.isoformat()}", status_code=303)
    return RedirectResponse(url="/", status_code=303)

@app.get("/import", response_class=HTMLResponse)
def import_page(request: Request, db: Session = Depends(get_db)):
    products = db.query(Product).filter(Product.is_active == True).order_by(Product.id).all()  # noqa: E712
    return templates.TemplateResponse("import.html", {"request": request, "products": products, "result": None})

@app.post("/import/sales", response_class=HTMLResponse)
async def import_sales(request: Request, db: Session = Depends(get_db), file: UploadFile = File(...), mode: str = Form("replace")):
    content = await file.read()
    try:
        result = import_sales_history(db, file.filename or "sales.csv", content, mode=mode)
    except ValueError as e:
        result = {"ok": False, "error": str(e), "imported": 0}
    except Exception:
        result = {"ok": False, "error": "Не удалось обработать файл. Проверьте формат и колонки.", "imported": 0}
    if result.get("ok"):
        plans = db.query(WeeklyPlan).all()
        for plan in plans:
            recalculate_plan(db, plan.id, from_date=plan.week_start, reason="Обновлены данные продаж (импорт)", actor="manager", force_review=False)
        db.commit()
    products = db.query(Product).filter(Product.is_active == True).order_by(Product.id).all()  # noqa: E712
    result["kind"] = "sales"
    return templates.TemplateResponse("import.html", {"request": request, "products": products, "result": result})

@app.post("/import/inventory", response_class=HTMLResponse)
async def import_inventory_route(request: Request, db: Session = Depends(get_db), file: UploadFile = File(...), mode: str = Form("replace")):
    content = await file.read()
    try:
        result = import_inventory(db, file.filename or "inventory.csv", content, mode=mode)
    except ValueError as e:
        result = {"ok": False, "error": str(e), "imported": 0}
    except Exception:
        result = {"ok": False, "error": "Не удалось обработать файл. Проверьте формат и колонки.", "imported": 0}
    if result.get("ok"):
        plans = db.query(WeeklyPlan).all()
        for plan in plans:
            recalculate_plan(db, plan.id, from_date=plan.week_start, reason="Обновлены остатки (импорт)", actor="manager", force_review=False)
        db.commit()
    products = db.query(Product).filter(Product.is_active == True).order_by(Product.id).all()  # noqa: E712
    result["kind"] = "inventory"
    return templates.TemplateResponse("import.html", {"request": request, "products": products, "result": result})

@app.post("/assistant/explain")
async def assistant_explain(request: Request, db: Session = Depends(get_db)):
    form = await request.form()
    order_id = int(form.get("order_id"))
    product_id = form.get("product_id")
    product_id = int(product_id) if product_id else None
    question = (form.get("question") or "").strip()
    mode = form.get("mode", "recommendation")  # recommendation | change | risk | forecast

    order = db.query(DayOrder).filter(DayOrder.id == order_id).first()
    if not order:
        return HTMLResponse("<div class='ai-answer error'>Заявка не найдена.</div>")

    if mode == "change":
        question = question or "Объясни, почему изменилась рекомендация и что нужно проверить менеджеру."
    elif mode == "risk":
        question = question or "Объясни основные риски по этой заявке: нехватка, излишек, списание, сроки годности."
    elif mode == "forecast":
        question = question or "Объясни, как прогноз и остатки повлияли на рекомендацию."
    else:
        question = question or "Объясни, почему рекомендовано именно такое количество."

    context = build_gigachat_context(db, order, focus_product_id=product_id, question=question)

    try:
        text = gigachat_explain(context)
    except Exception:
        text = "Не удалось получить объяснение. Основные функции автозаказа работают в штатном режиме."

    # simple HTML escape
    import html
    safe = html.escape(text).replace("\n", "<br>")
    return HTMLResponse(f"<div class='ai-answer'>{safe}</div>")

@app.post("/orders/{order_id}/send-now")
def send_now(order_id: int, db: Session = Depends(get_db)):
    """Manual trigger for demo/testing; still respects status rules."""
    from app.services.send_service import try_send_order
    res = try_send_order(db, order_id, actor="manager")
    order = db.query(DayOrder).filter(DayOrder.id == order_id).first()
    plan = db.query(WeeklyPlan).filter(WeeklyPlan.id == order.weekly_plan_id).first()
    return RedirectResponse(url=f"/week/{plan.week_start.isoformat()}", status_code=303)

@app.post("/internal/run-send-check")
def run_send_check(request: Request, db: Session = Depends(get_db)):
    # for demo/testing
    results = check_and_send_due_orders(db)
    accept = (request.headers.get("accept") or "")
    if "text/html" in accept:
        msg = f"Проверка выполнена. Обработано заявок: {len(results)}."
        return templates.TemplateResponse("error.html", {"request": request, "title": "Проверка отправок", "message": msg, "back_url": request.headers.get("referer") or "/"})
    return {"results": results}

@app.get("/internal/run-send-check", response_class=HTMLResponse)
def run_send_check_page(request: Request, db: Session = Depends(get_db)):
    results = check_and_send_due_orders(db)
    msg = f"Проверка выполнена. Обработано заявок: {len(results)}."
    return templates.TemplateResponse("error.html", {"request": request, "title": "Проверка отправок", "message": msg, "back_url": request.headers.get("referer") or "/"})

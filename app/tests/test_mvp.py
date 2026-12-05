import os
from datetime import date, timedelta

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

# Configure test DB before importing app modules that use engine/session
os.environ["DATABASE_URL"] = "sqlite:///./test_app.db"
os.environ["SCHEDULER_ENABLED"] = "false"
os.environ["GIGACHAT_ENABLED"] = "false"

from app.database import Base, get_db
import app.database as dbmod
import app.main as mainmod
from app.main import app, _seed_demo_data
from app.models import DayOrder, WeeklyPlan, OrderLine, SendLog, OrderHistory
from app.services.order_service import ensure_week_plan, get_week_start, set_day_enabled, update_order_quantities, confirm_order_with_action, local_today
from app.services.recalculation_service import recalculate_plan
from app.services.send_service import check_and_send_due_orders, try_send_order


@pytest.fixture()
def db_session(tmp_path, monkeypatch):
    db_path = tmp_path / "test.db"
    engine = create_engine(f"sqlite:///{db_path.as_posix()}", connect_args={"check_same_thread": False})
    TestingSession = sessionmaker(bind=engine, autoflush=False, autocommit=False, future=True)
    Base.metadata.create_all(bind=engine)

    # patch global session/engine used by services
    dbmod.engine = engine
    dbmod.SessionLocal.configure(bind=engine)
    mainmod.SessionLocal.configure(bind=engine)

    db = TestingSession()
    try:
        _seed_demo_data(db)
        yield db
    finally:
        db.close()


@pytest.fixture()
def client(db_session):
    def override_get_db():
        try:
            yield db_session
        finally:
            pass
    app.dependency_overrides[get_db] = override_get_db
    with TestClient(app) as c:
        yield c
    app.dependency_overrides.clear()


def _plan_orders(db, plan):
    return db.query(DayOrder).filter(DayOrder.weekly_plan_id == plan.id).order_by(DayOrder.delivery_date).all()


def test_week_creates_7_days_enabled_by_default(db_session):
    ws = get_week_start(date(2026, 12, 7))
    plan = ensure_week_plan(db_session, ws)
    db_session.expire_all()
    orders = _plan_orders(db_session, plan)
    assert len(orders) == 7
    assert all(o.is_enabled for o in orders)
    assert [o.delivery_date.weekday() for o in orders] == list(range(7))
    # each has recommendations
    assert all(len(o.lines) == 10 for o in orders)
    assert all(any(l.recommended_qty >= 0 for l in o.lines) for o in orders)


def test_disable_day_does_not_affect_others(db_session):
    ws = get_week_start(date(2026, 12, 7))
    plan = ensure_week_plan(db_session, ws)
    orders = _plan_orders(db_session, plan)
    wed = orders[2]
    set_day_enabled(db_session, wed.id, enabled=False)
    db_session.expire_all()
    orders = _plan_orders(db_session, plan)
    assert orders[2].is_enabled is False
    assert orders[2].status == "cancelled"
    assert orders[1].is_enabled is True
    assert orders[3].is_enabled is True
    # re-enable
    set_day_enabled(db_session, wed.id, enabled=True)
    db_session.expire_all()
    wed = db_session.query(DayOrder).get(wed.id)
    assert wed.is_enabled is True
    assert wed.status in ("pending_confirmation", "needs_review", "draft")


def test_new_week_defaults_to_all_enabled(db_session):
    ws1 = get_week_start(date(2026, 12, 7))
    plan1 = ensure_week_plan(db_session, ws1)
    orders1 = _plan_orders(db_session, plan1)
    set_day_enabled(db_session, orders1[0].id, enabled=False)
    db_session.expire_all()

    ws2 = ws1 + timedelta(days=7)
    plan2 = ensure_week_plan(db_session, ws2)
    orders2 = _plan_orders(db_session, plan2)
    assert len(orders2) == 7
    assert all(o.is_enabled for o in orders2)


def test_changing_previous_order_recalculates_subsequent_confirmed(db_session):
    ws = get_week_start(date(2026, 12, 7))
    plan = ensure_week_plan(db_session, ws)
    orders = _plan_orders(db_session, plan)
    mon, tue = orders[0], orders[1]

    confirm_order_with_action(db_session, mon.id, action="accept_recommended")
    confirm_order_with_action(db_session, tue.id, action="accept_recommended")
    db_session.expire_all()
    tue = db_session.query(DayOrder).get(tue.id)
    old_confirmed_sum = sum((l.confirmed_qty or 0) for l in tue.lines)
    old_recommended_sum = sum(l.recommended_qty for l in tue.lines)

    # increase monday
    mon = db_session.query(DayOrder).get(mon.id)
    qtys = {l.product_id: float((l.confirmed_qty or l.recommended_qty) + 20) for l in mon.lines}
    update_order_quantities(db_session, mon.id, qtys)
    confirm_order_with_action(db_session, mon.id, action="custom", quantities=qtys)
    db_session.expire_all()

    tue = db_session.query(DayOrder).get(tue.id)
    assert tue.status == "needs_review"
    assert sum((l.confirmed_qty or 0) for l in tue.lines) == old_confirmed_sum  # preserved
    assert sum(l.recommended_qty for l in tue.lines) != old_recommended_sum
    # history recorded
    actions = [h.action for h in tue.history]
    assert "recalculated_needs_review" in actions


def test_subsequent_change_does_not_affect_previous(db_session):
    ws = get_week_start(date(2026, 12, 7))
    plan = ensure_week_plan(db_session, ws)
    orders = _plan_orders(db_session, plan)
    mon, tue = orders[0], orders[1]
    mon_rec_before = [(l.product_id, l.recommended_qty) for l in mon.lines]

    tue = db_session.query(DayOrder).get(tue.id)
    qtys = {l.product_id: float(l.recommended_qty + 5) for l in tue.lines}
    update_order_quantities(db_session, tue.id, qtys)
    db_session.expire_all()
    mon = db_session.query(DayOrder).get(mon.id)
    mon_rec_after = [(l.product_id, l.recommended_qty) for l in mon.lines]
    assert mon_rec_before == mon_rec_after


def test_manager_can_accept_keep_or_custom(db_session):
    ws = get_week_start(date(2026, 12, 7))
    plan = ensure_week_plan(db_session, ws)
    orders = _plan_orders(db_session, plan)
    mon = orders[0]

    # accept recommended
    confirm_order_with_action(db_session, mon.id, action="accept_recommended")
    db_session.expire_all()
    mon = db_session.query(DayOrder).get(mon.id)
    assert mon.status == "awaiting_send"
    assert all(l.confirmed_qty == l.recommended_qty for l in mon.lines)

    # force needs_review then keep previous
    tue = orders[1]
    confirm_order_with_action(db_session, tue.id, action="accept_recommended")
    db_session.expire_all()
    # bump monday to trigger needs_review on tue
    mon = db_session.query(DayOrder).get(mon.id)
    qtys = {l.product_id: float((l.confirmed_qty or 0) + 10) for l in mon.lines}
    update_order_quantities(db_session, mon.id, qtys)
    confirm_order_with_action(db_session, mon.id, action="custom", quantities=qtys)
    db_session.expire_all()
    tue = db_session.query(DayOrder).get(tue.id)
    assert tue.status == "needs_review"
    prev_confirmed = {l.product_id: l.confirmed_qty for l in tue.lines}
    confirm_order_with_action(db_session, tue.id, action="keep_previous")
    db_session.expire_all()
    tue = db_session.query(DayOrder).get(tue.id)
    assert tue.status == "awaiting_send"
    for l in tue.lines:
        assert l.confirmed_qty == prev_confirmed[l.product_id]

    # custom
    wed = orders[2]
    custom = {l.product_id: 3.0 for l in wed.lines}
    confirm_order_with_action(db_session, wed.id, action="custom", quantities=custom)
    db_session.expire_all()
    wed = db_session.query(DayOrder).get(wed.id)
    assert wed.status == "awaiting_send"
    assert all(l.confirmed_qty == 3.0 for l in wed.lines)


def test_send_only_confirmed_and_due(db_session, monkeypatch):
    ws = get_week_start(local_today())
    plan = ensure_week_plan(db_session, ws)
    db_session.expire_all()
    orders = _plan_orders(db_session, plan)

    # make first order due (delivery today+2 => send day is today)
    order = orders[0]
    order.delivery_date = local_today() + timedelta(days=2)
    order.send_scheduled_at = None
    order.is_enabled = True
    order.status = "pending_confirmation"
    db_session.commit()

    res = try_send_order(db_session, order.id)
    assert res["ok"] is False

    # confirm it
    order = db_session.query(DayOrder).get(order.id)
    for l in order.lines:
        l.confirmed_qty = l.recommended_qty
    order.status = "awaiting_send"
    order.confirmed_version = order.version
    db_session.commit()

    res = try_send_order(db_session, order.id)
    assert res["ok"] is True
    db_session.expire_all()
    order = db_session.query(DayOrder).get(order.id)
    assert order.status == "sent"
    assert order.sent_version == order.version
    assert all(l.sent_qty is not None for l in order.lines)

    # duplicate send blocked
    res2 = try_send_order(db_session, order.id)
    assert res2["ok"] is False


def test_needs_review_not_sent(db_session):
    ws = get_week_start(local_today())
    plan = ensure_week_plan(db_session, ws)
    orders = _plan_orders(db_session, plan)
    order = orders[0]
    order.delivery_date = local_today() + timedelta(days=2)
    order.status = "needs_review"
    order.is_enabled = True
    order.confirmed_version = order.version
    for l in order.lines:
        l.confirmed_qty = l.recommended_qty
    db_session.commit()

    res = try_send_order(db_session, order.id)
    assert res["ok"] is False
    db_session.expire_all()
    order = db_session.query(DayOrder).get(order.id)
    assert order.status == "needs_review"


def test_sent_order_not_changed_by_recalc(db_session):
    ws = get_week_start(date(2026, 12, 7))
    plan = ensure_week_plan(db_session, ws)
    orders = _plan_orders(db_session, plan)
    mon, tue = orders[0], orders[1]

    # mark tue as sent
    confirm_order_with_action(db_session, tue.id, action="accept_recommended")
    db_session.expire_all()
    tue = db_session.query(DayOrder).get(tue.id)
    tue.status = "sent"
    tue.sent_version = tue.version
    tue.sent_at = __import__("datetime").datetime.utcnow()
    for l in tue.lines:
        l.sent_qty = l.confirmed_qty
    db_session.commit()

    tue_before = [(l.product_id, l.recommended_qty, l.confirmed_qty, l.sent_qty) for l in db_session.query(DayOrder).get(tue.id).lines]

    # change monday
    mon = db_session.query(DayOrder).get(mon.id)
    qtys = {l.product_id: float(l.recommended_qty + 15) for l in mon.lines}
    update_order_quantities(db_session, mon.id, qtys)
    confirm_order_with_action(db_session, mon.id, action="custom", quantities=qtys)
    db_session.expire_all()

    tue = db_session.query(DayOrder).get(tue.id)
    tue_after = [(l.product_id, l.recommended_qty, l.confirmed_qty, l.sent_qty) for l in tue.lines]
    assert tue.status == "sent"
    assert tue_before == tue_after


def test_disabled_day_not_sent(db_session):
    ws = get_week_start(local_today())
    plan = ensure_week_plan(db_session, ws)
    orders = _plan_orders(db_session, plan)
    order = orders[0]
    order.delivery_date = local_today() + timedelta(days=2)
    confirm_order_with_action(db_session, order.id, action="accept_recommended")
    set_day_enabled(db_session, order.id, enabled=False)
    db_session.expire_all()
    order = db_session.query(DayOrder).get(order.id)
    assert order.is_enabled is False
    res = try_send_order(db_session, order.id)
    assert res["ok"] is False


def test_week_summary_endpoint(client, db_session):
    ws = get_week_start(date(2026, 12, 7))
    ensure_week_plan(db_session, ws)
    resp = client.get(f"/week/{ws.isoformat()}")
    assert resp.status_code == 200
    assert "Умный автозаказ" in resp.text
    assert "Недельная сводка" in resp.text
    assert "Понедельник" in resp.text or "Пн" in resp.text


def test_explain_endpoint_returns_fallback_when_disabled(client, db_session):
    ws = get_week_start(date(2026, 12, 7))
    plan = ensure_week_plan(db_session, ws)
    order = _plan_orders(db_session, plan)[0]
    resp = client.post("/assistant/explain", data={"order_id": str(order.id), "mode": "recommendation"})
    assert resp.status_code == 200
    # should return some explanation/fallback text, not crash
    assert "Не удалось" in resp.text or "Отключ" in resp.text or "объяс" in resp.text.lower() or "рекоменд" in resp.text.lower()

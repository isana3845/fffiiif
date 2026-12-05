from __future__ import annotations
from apscheduler.schedulers.background import BackgroundScheduler
from apscheduler.triggers.interval import IntervalTrigger
from app.config import settings
from app.database import SessionLocal
from app.services.send_service import check_and_send_due_orders

_scheduler: BackgroundScheduler | None = None

def _send_job():
    db = SessionLocal()
    try:
        check_and_send_due_orders(db)
    finally:
        db.close()

def start_scheduler():
    global _scheduler
    if not settings.scheduler_enabled:
        return None
    if _scheduler and _scheduler.running:
        return _scheduler
    scheduler = BackgroundScheduler(timezone=settings.app_timezone)
    scheduler.add_job(
        _send_job,
        trigger=IntervalTrigger(minutes=settings.send_check_interval_minutes),
        id="auto_send_due_orders",
        replace_existing=True,
        max_instances=1,
        coalesce=True,
    )
    scheduler.start()
    _scheduler = scheduler
    return _scheduler

def shutdown_scheduler():
    global _scheduler
    if _scheduler:
        try:
            _scheduler.shutdown(wait=False)
        except Exception:
            pass
        _scheduler = None

from datetime import date, timedelta
from sqlalchemy.orm import Session
from sqlalchemy import func
from app.models import SalesHistory, Product

def forecast_for_date(db: Session, product: Product, target_date: date) -> dict:
    """
    Deterministic forecast.
    Uses average sales for the same weekday over last 28 days when available,
    falls back to overall average, then to product.default_daily_demand.
    """
    weekday = target_date.weekday()  # Mon=0
    since = target_date - timedelta(days=28)

    # same weekday history
    same_weekday_rows = (
        db.query(SalesHistory.quantity)
        .filter(SalesHistory.product_id == product.id)
        .filter(SalesHistory.sale_date >= since)
        .filter(SalesHistory.sale_date < target_date)
        .all()
    )
    # Filter by weekday in python (sqlite weekday quirks) - small dataset
    same_weekday = [r[0] for r in same_weekday_rows if True]  # we'll filter below properly
    # better: fetch rows with dates
    rows = (
        db.query(SalesHistory.sale_date, SalesHistory.quantity)
        .filter(SalesHistory.product_id == product.id)
        .filter(SalesHistory.sale_date >= since)
        .filter(SalesHistory.sale_date < target_date)
        .all()
    )
    same_wd = [qty for d, qty in rows if d.weekday() == weekday]
    all_vals = [qty for _, qty in rows]

    basis = "норма по умолчанию"
    confidence = "низкая"
    if len(same_wd) >= 2:
        demand = sum(same_wd) / len(same_wd)
        basis = f"среднее за {len(same_wd)} аналогичных дня(ей) недели за последние 4 недели"
        confidence = "средняя" if len(same_wd) < 4 else "хорошая"
    elif all_vals:
        demand = sum(all_vals) / len(all_vals)
        basis = f"среднее за {len(all_vals)} дней продаж за последние 4 недели"
        confidence = "средняя" if len(all_vals) >= 7 else "низкая"
    else:
        demand = float(product.default_daily_demand)
        basis = "базовая норма (истории продаж недостаточно)"
        confidence = "низкая"

    # Round to sensible number but keep float
    demand = round(max(demand, 0.0), 2)
    return {
        "demand": demand,
        "basis": basis,
        "confidence": confidence,
        "history_points": len(all_vals),
        "same_weekday_points": len(same_wd),
    }

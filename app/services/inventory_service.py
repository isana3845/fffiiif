from datetime import date
from sqlalchemy.orm import Session
from app.models import InventoryBatch

def get_usable_stock(db: Session, product_id: int, on_date: date) -> dict:
    """
    Returns stock that is physically available and not expired on on_date.
    Expired = expiry_date < on_date (expires before day starts / not usable that day).
    """
    batches = (
        db.query(InventoryBatch)
        .filter(InventoryBatch.product_id == product_id)
        .filter(InventoryBatch.remaining_quantity > 0)
        .all()
    )
    usable = 0.0
    expired = 0.0
    expiring_soon = 0.0
    for b in batches:
        if b.expiry_date < on_date:
            expired += b.remaining_quantity
        else:
            usable += b.remaining_quantity
            if (b.expiry_date - on_date).days <= 1:
                expiring_soon += b.remaining_quantity
    return {
        "usable": round(usable, 2),
        "expired": round(expired, 2),
        "expiring_soon": round(expiring_soon, 2),
    }

from sqlalchemy import String, Integer, Boolean, Float
from sqlalchemy.orm import Mapped, mapped_column, relationship
from app.database import Base

class Product(Base):
    __tablename__ = "products"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    name: Mapped[str] = mapped_column(String(200), nullable=False)
    sku_code: Mapped[str] = mapped_column(String(50), unique=True, nullable=False)
    unit: Mapped[str] = mapped_column(String(20), default="шт")
    shelf_life_days: Mapped[int] = mapped_column(Integer, default=5)
    min_stock: Mapped[int] = mapped_column(Integer, default=0)
    default_daily_demand: Mapped[float] = mapped_column(Float, default=5.0)  # fallback when no history
    is_active: Mapped[bool] = mapped_column(Boolean, default=True)

    order_lines = relationship("OrderLine", back_populates="product")
    inventory_batches = relationship("InventoryBatch", back_populates="product")

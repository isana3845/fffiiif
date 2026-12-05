from datetime import date, datetime
from sqlalchemy import String, Integer, Boolean, Date, DateTime, ForeignKey, Float, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column, relationship
from app.database import Base

ORDER_STATUS = {
    "draft": "Черновик",
    "pending_confirmation": "Ожидает подтверждения",
    "confirmed": "Подтверждён",
    "needs_review": "Требует пересмотра",
    "awaiting_send": "Ожидает отправки",
    "sent": "Отправлен",
    "cancelled": "Отменён",
    "send_error": "Ошибка отправки",
}

class WeeklyPlan(Base):
    __tablename__ = "weekly_plans"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    week_start: Mapped[date] = mapped_column(Date, nullable=False, unique=True)  # Monday
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)

    day_orders = relationship("DayOrder", back_populates="weekly_plan", order_by="DayOrder.delivery_date", cascade="all, delete-orphan")

class DayOrder(Base):
    __tablename__ = "day_orders"
    __table_args__ = (UniqueConstraint("weekly_plan_id", "delivery_date", name="uq_dayorder_week_date"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    weekly_plan_id: Mapped[int] = mapped_column(ForeignKey("weekly_plans.id"), nullable=False, index=True)
    delivery_date: Mapped[date] = mapped_column(Date, nullable=False, index=True)
    is_enabled: Mapped[bool] = mapped_column(Boolean, default=True)
    status: Mapped[str] = mapped_column(String(40), default="pending_confirmation")
    version: Mapped[int] = mapped_column(Integer, default=1)
    confirmed_version: Mapped[int] = mapped_column(Integer, default=0)  # last confirmed version
    sent_version: Mapped[int] = mapped_column(Integer, default=0)
    send_scheduled_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    sent_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    send_key: Mapped[str | None] = mapped_column(String(120), nullable=True, unique=True)
    last_error: Mapped[str] = mapped_column(String(500), default="")
    needs_review_reason: Mapped[str] = mapped_column(String(500), default="")
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)

    weekly_plan = relationship("WeeklyPlan", back_populates="day_orders")
    lines = relationship("OrderLine", back_populates="order", cascade="all, delete-orphan", order_by="OrderLine.id")
    history = relationship("OrderHistory", back_populates="order", cascade="all, delete-orphan", order_by="OrderHistory.created_at.desc()")

class OrderLine(Base):
    __tablename__ = "order_lines"
    __table_args__ = (UniqueConstraint("order_id", "product_id", name="uq_orderline_order_product"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    order_id: Mapped[int] = mapped_column(ForeignKey("day_orders.id"), nullable=False, index=True)
    product_id: Mapped[int] = mapped_column(ForeignKey("products.id"), nullable=False, index=True)

    recommended_qty: Mapped[float] = mapped_column(Float, default=0)
    confirmed_qty: Mapped[float | None] = mapped_column(Float, nullable=True)  # manager decision
    sent_qty: Mapped[float | None] = mapped_column(Float, nullable=True)

    # explanation context snapshot (for GigaChat / transparency)
    forecast_demand: Mapped[float] = mapped_column(Float, default=0)
    usable_stock: Mapped[float] = mapped_column(Float, default=0)
    expired_stock: Mapped[float] = mapped_column(Float, default=0)
    expected_incoming: Mapped[float] = mapped_column(Float, default=0)
    safety_stock: Mapped[float] = mapped_column(Float, default=0)
    calc_note: Mapped[str] = mapped_column(String(500), default="")

    product = relationship("Product", back_populates="order_lines")
    order = relationship("DayOrder", back_populates="lines")

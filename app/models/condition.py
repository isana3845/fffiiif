from datetime import date, datetime
from sqlalchemy import String, Integer, Float, Date, DateTime, ForeignKey, Boolean
from sqlalchemy.orm import Mapped, mapped_column, relationship
from app.database import Base

class PlanningCondition(Base):
    __tablename__ = "planning_conditions"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    weekly_plan_id: Mapped[int] = mapped_column(ForeignKey("weekly_plans.id"), nullable=False, index=True)
    delivery_date: Mapped[date | None] = mapped_column(Date, nullable=True, index=True)  # None = whole week
    name: Mapped[str] = mapped_column(String(120), nullable=False)
    kind: Mapped[str] = mapped_column(String(40), default="other")  # weather/holiday/event/promo/other
    impact_percent: Mapped[float] = mapped_column(Float, default=0.0)  # +20 means +20%
    note: Mapped[str] = mapped_column(String(500), default="")
    is_active: Mapped[bool] = mapped_column(Boolean, default=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)

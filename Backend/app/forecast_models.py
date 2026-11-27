"""Append-only evaluation batches and independently gated horizon forecasts."""
from datetime import date, datetime
from decimal import Decimal

from sqlalchemy import CheckConstraint, Date, DateTime, ForeignKey, Index, JSON, Numeric, String, func, select
from sqlalchemy.orm import Mapped, mapped_column

from .clock import utcnow
from .db import Base
from .market_models import MarketImportRun


def source_watermark(db):
    count, maximum, completed = db.execute(select(func.count(), func.max(MarketImportRun.id),
        func.max(MarketImportRun.finished_at)).where(MarketImportRun.status == 'completed')).one()
    # Run IDs are allocated before import locking. A lower-ID attempt can finish
    # later, so MAX(id) alone cannot detect every new correction.
    return dict(completed_runs=count, max_id=maximum,
                last_completed_at=completed.isoformat() if completed else None) if count else None


class ForecastRun(Base):
    __tablename__ = 'forecast_runs'
    __table_args__ = (CheckConstraint("status IN ('running','completed','failed')", name='ck_forecast_status'),)
    id: Mapped[int] = mapped_column(primary_key=True)
    generated_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime)
    status: Mapped[str] = mapped_column(String(12), default='running')
    engine_version: Mapped[str] = mapped_column(String(40))
    model_versions: Mapped[dict] = mapped_column(JSON)
    policy: Mapped[dict] = mapped_column(JSON)
    input_snapshot: Mapped[dict] = mapped_column(JSON)
    summary: Mapped[dict] = mapped_column(JSON, default=dict)
    error_type: Mapped[str | None] = mapped_column(String(100))


class ForecastEvaluation(Base):
    __tablename__ = 'forecast_evaluations'
    __table_args__ = (Index('ix_forecast_evaluation_run_series', 'run_id', 'series_key', unique=True),)
    id: Mapped[int] = mapped_column(primary_key=True)
    run_id: Mapped[int] = mapped_column(ForeignKey('forecast_runs.id'))
    series_key: Mapped[str] = mapped_column(String(64), index=True)
    series: Mapped[dict] = mapped_column(JSON)
    eligibility: Mapped[dict] = mapped_column(JSON)
    monthly_data: Mapped[list] = mapped_column(JSON)
    horizons: Mapped[list] = mapped_column(JSON)


class ForecastPoint(Base):
    __tablename__ = 'forecast_points'
    __table_args__ = (
        CheckConstraint('horizon_months BETWEEN 1 AND 6', name='ck_forecast_horizon'),
        CheckConstraint('lower > 0 AND lower <= point_price AND point_price <= upper', name='ck_forecast_prices'),
        Index('ix_forecast_point_evaluation_horizon', 'evaluation_id', 'horizon_months', unique=True),)
    id: Mapped[int] = mapped_column(primary_key=True)
    evaluation_id: Mapped[int] = mapped_column(ForeignKey('forecast_evaluations.id'))
    horizon_months: Mapped[int] = mapped_column()
    target_month: Mapped[date] = mapped_column(Date)
    model: Mapped[str] = mapped_column(String(40))
    model_version: Mapped[str] = mapped_column(String(80))
    point_price: Mapped[Decimal] = mapped_column(Numeric(24, 8))
    lower: Mapped[Decimal] = mapped_column(Numeric(24, 8))
    upper: Mapped[Decimal] = mapped_column(Numeric(24, 8))

"""Source-scoped references and immutable imported observation versions."""
from datetime import date, datetime
from decimal import Decimal

from sqlalchemy import Boolean, CheckConstraint, Date, DateTime, ForeignKey, Index, Integer, JSON, Numeric, String, Text, UniqueConstraint, text
from sqlalchemy.orm import Mapped, mapped_column

from .clock import utcnow
from .db import Base


class MarketImportRun(Base):
    __tablename__ = 'market_import_runs'
    __table_args__ = (
        CheckConstraint("status IN ('running','completed','skipped','failed')", name='ck_market_import_status'),
        CheckConstraint('rows_seen >= 0 AND inserted_versions >= 0 AND reused_versions >= 0', name='ck_market_import_nonnegative'),
        CheckConstraint("status != 'completed' OR rows_seen = inserted_versions + reused_versions", name='ck_market_import_reconciliation'),
        Index('ix_market_import_bundle_status', 'bundle_hash', 'status'),
        Index('uq_market_import_completed_bundle', 'bundle_hash', unique=True,
              postgresql_where=text("status = 'completed'"), sqlite_where=text("status = 'completed'")),
    )
    id: Mapped[int] = mapped_column(primary_key=True)
    bundle_hash: Mapped[str] = mapped_column(String(64))
    status: Mapped[str] = mapped_column(String(12), default='running')
    started_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime)
    previous_run_id: Mapped[int | None] = mapped_column(ForeignKey('market_import_runs.id'))
    manifest: Mapped[dict] = mapped_column(JSON, default=dict)
    directory_snapshot: Mapped[dict] = mapped_column(JSON, default=dict)
    statistics: Mapped[dict] = mapped_column(JSON, default=dict)
    rows_seen: Mapped[int] = mapped_column(default=0)
    inserted_versions: Mapped[int] = mapped_column(default=0)
    reused_versions: Mapped[int] = mapped_column(default=0)
    error_type: Mapped[str | None] = mapped_column(String(100))
    error_message: Mapped[str | None] = mapped_column(Text)


class Market(Base):
    __tablename__ = 'markets'
    id: Mapped[str] = mapped_column(String(80), primary_key=True)
    source_id: Mapped[str] = mapped_column(String(32), index=True)
    names: Mapped[list] = mapped_column(JSON)
    details: Mapped[dict] = mapped_column(JSON)
    last_import_run_id: Mapped[int] = mapped_column(ForeignKey('market_import_runs.id'))


class Commodity(Base):
    __tablename__ = 'commodities'
    id: Mapped[str] = mapped_column(String(80), primary_key=True)
    source_id: Mapped[str] = mapped_column(String(32), index=True)
    names: Mapped[list] = mapped_column(JSON)
    details: Mapped[dict] = mapped_column(JSON)
    last_import_run_id: Mapped[int] = mapped_column(ForeignKey('market_import_runs.id'))


class Variety(Base):
    __tablename__ = 'varieties'
    __table_args__ = (UniqueConstraint('commodity_id', 'name_key', name='uq_variety_commodity_name'),)
    id: Mapped[str] = mapped_column(String(80), primary_key=True)
    commodity_id: Mapped[str] = mapped_column(ForeignKey('commodities.id'), index=True)
    name_key: Mapped[str] = mapped_column(Text)
    names: Mapped[list] = mapped_column(JSON)


class PriceObservation(Base):
    __tablename__ = 'price_observations'
    __table_args__ = (
        UniqueConstraint('record_key', 'version_hash', name='uq_price_record_version'),
        CheckConstraint("price_unit IS NULL OR price_unit IN ('INR/quintal','INR/number','INR/unit','INR/bundle')", name='ck_price_unit'),
        CheckConstraint("arrival_unit IS NULL OR arrival_unit IN ('tonne','number','bundle')", name='ck_arrival_unit'),
        CheckConstraint("NOT price_checks_passed OR (price_date IS NOT NULL AND price_unit IS NOT NULL "
                        "AND min_price IS NOT NULL AND max_price IS NOT NULL AND modal_price IS NOT NULL "
                        "AND min_price > 0 AND min_price <= modal_price AND modal_price <= max_price)", name='ck_usable_price'),
        Index('ix_price_record_key', 'record_key'),
        Index('ix_price_market_commodity_date', 'market_id', 'commodity_id', 'price_date'),
    )
    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    record_key: Mapped[str] = mapped_column(String(64))
    version_hash: Mapped[str] = mapped_column(String(64))
    source_id: Mapped[str] = mapped_column(String(32))
    market_id: Mapped[str] = mapped_column(ForeignKey('markets.id'))
    commodity_id: Mapped[str] = mapped_column(ForeignKey('commodities.id'))
    variety_id: Mapped[str] = mapped_column(ForeignKey('varieties.id'))
    price_date: Mapped[date | None] = mapped_column(Date)
    grade_key: Mapped[str] = mapped_column(Text)
    origin_key: Mapped[str] = mapped_column(Text)
    price_unit: Mapped[str | None] = mapped_column(String(24))
    arrival_unit: Mapped[str | None] = mapped_column(String(16))
    min_price: Mapped[Decimal | None] = mapped_column(Numeric(24, 8))
    max_price: Mapped[Decimal | None] = mapped_column(Numeric(24, 8))
    modal_price: Mapped[Decimal | None] = mapped_column(Numeric(24, 8))
    arrival_quantity: Mapped[Decimal | None] = mapped_column(Numeric(24, 8))
    price_checks_passed: Mapped[bool] = mapped_column(Boolean)
    quality_flags: Mapped[list] = mapped_column(JSON)
    standardized_record: Mapped[dict] = mapped_column(JSON)
    first_import_run_id: Mapped[int] = mapped_column(ForeignKey('market_import_runs.id'))


class ImportRunObservation(Base):
    __tablename__ = 'market_import_rows'
    __table_args__ = (
        UniqueConstraint('run_id', 'source_observation_id', name='uq_import_source_observation'),
        CheckConstraint('source_record_number >= 2', name='ck_import_record_number'),
        Index('ix_import_observation_run', 'observation_id', 'run_id'),
    )
    run_id: Mapped[int] = mapped_column(ForeignKey('market_import_runs.id'), primary_key=True)
    source_id: Mapped[str] = mapped_column(String(32), primary_key=True)
    source_record_number: Mapped[int] = mapped_column(Integer, primary_key=True)
    observation_id: Mapped[str] = mapped_column(ForeignKey('price_observations.id'))
    source_observation_id: Mapped[str] = mapped_column(String(80))
    source_record_id: Mapped[str] = mapped_column(Text)
    source_file_sha256: Mapped[str] = mapped_column(String(64))
    source_payload_sha256: Mapped[str] = mapped_column(String(64))
    raw_record: Mapped[dict] = mapped_column(JSON)
    duplicate_in_run: Mapped[bool] = mapped_column(Boolean, default=False)
    conflicting_in_run: Mapped[bool] = mapped_column(Boolean, default=False)


class MarketCurrentObservation(Base):
    """One row per winning version; a record key may have conflicting winners."""
    __tablename__ = 'market_current_observations'
    __table_args__ = (
        Index('ix_current_record_key', 'record_key'),
        Index('ix_current_market_crop_variety', 'market_id', 'commodity_id', 'variety_id'),
    )
    observation_id: Mapped[str] = mapped_column(ForeignKey('price_observations.id'), primary_key=True)
    record_key: Mapped[str] = mapped_column(String(64))
    run_id: Mapped[int] = mapped_column(ForeignKey('market_import_runs.id'))
    source_id: Mapped[str] = mapped_column(String(32))
    market_id: Mapped[str] = mapped_column(ForeignKey('markets.id'))
    commodity_id: Mapped[str] = mapped_column(ForeignKey('commodities.id'))
    variety_id: Mapped[str] = mapped_column(ForeignKey('varieties.id'))
    price_date: Mapped[date | None] = mapped_column(Date)
    state_key: Mapped[str | None] = mapped_column(Text)
    district_key: Mapped[str | None] = mapped_column(Text)


class MarketAvailability(Base):
    """Coverage by all directory filter dimensions, including NULL labels/dates."""
    __tablename__ = 'market_availability'
    __table_args__ = (
        Index('ix_availability_state_source_crop', 'state_key', 'source_id', 'commodity_id', 'market_id'),
        Index('ix_availability_market_crop_variety', 'market_id', 'commodity_id', 'variety_id'),
        Index('ix_availability_crop_market', 'commodity_id', 'market_id'),
        Index('ix_availability_state_district', 'state_key', 'district_key', 'source_id', 'market_id'),
    )
    id: Mapped[int] = mapped_column(primary_key=True)
    source_id: Mapped[str] = mapped_column(String(32))
    market_id: Mapped[str] = mapped_column(ForeignKey('markets.id'))
    commodity_id: Mapped[str] = mapped_column(ForeignKey('commodities.id'))
    variety_id: Mapped[str] = mapped_column(ForeignKey('varieties.id'))
    state_key: Mapped[str | None] = mapped_column(Text)
    district_key: Mapped[str | None] = mapped_column(Text)
    first_date: Mapped[date | None] = mapped_column(Date)
    last_date: Mapped[date | None] = mapped_column(Date)
    observation_count: Mapped[int] = mapped_column(Integer)


class MarketReadModelState(Base):
    __tablename__ = 'market_read_model_state'
    __table_args__ = (CheckConstraint('id = 1', name='ck_market_read_model_singleton'),)
    id: Mapped[int] = mapped_column(primary_key=True)
    generation: Mapped[int] = mapped_column(Integer)
    updated_at: Mapped[datetime] = mapped_column(DateTime)
    rebuilt_at: Mapped[datetime] = mapped_column(DateTime)
    last_refresh_run_id: Mapped[int | None] = mapped_column(ForeignKey('market_import_runs.id'))


class MarketCollectionRun(Base):
    __tablename__ = 'market_collection_runs'
    __table_args__ = (
        CheckConstraint("status IN ('running','completed','skipped','failed')", name='ck_collection_status'),
        CheckConstraint('requests >= 0 AND retries >= 0 AND pages >= 0 AND rows_fetched >= 0', name='ck_collection_counts'),
        Index('ix_collection_provider_started', 'provider', 'started_at'),
    )
    id: Mapped[int] = mapped_column(primary_key=True)
    provider: Mapped[str] = mapped_column(String(32))
    status: Mapped[str] = mapped_column(String(12), default='running')
    started_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    collected_at: Mapped[datetime | None] = mapped_column(DateTime)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime)
    reporting_date_min: Mapped[date | None] = mapped_column(Date)
    reporting_date_max: Mapped[date | None] = mapped_column(Date)
    import_run_id: Mapped[int | None] = mapped_column(ForeignKey('market_import_runs.id'))
    requests: Mapped[int] = mapped_column(default=0)
    retries: Mapped[int] = mapped_column(default=0)
    pages: Mapped[int] = mapped_column(default=0)
    rows_fetched: Mapped[int] = mapped_column(default=0)
    expected_total: Mapped[int | None] = mapped_column(Integer)
    page_log: Mapped[list] = mapped_column(JSON, default=list)
    error_code: Mapped[str | None] = mapped_column(String(80))


class MarketCollectionState(Base):
    __tablename__ = 'market_collection_state'
    provider: Mapped[str] = mapped_column(String(32), primary_key=True)
    lease_token: Mapped[str | None] = mapped_column(String(32))
    lease_expires_at: Mapped[datetime | None] = mapped_column(DateTime)
    retry_not_before: Mapped[datetime | None] = mapped_column(DateTime)
    next_due_at: Mapped[datetime | None] = mapped_column(DateTime)
    last_successful_run_id: Mapped[int | None] = mapped_column(ForeignKey('market_collection_runs.id'))

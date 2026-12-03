"""Atomic directory read model. CLI: python -m app.market_read_model status|rebuild."""
import argparse
import json

from sqlalchemy import DateTime, and_, bindparam, delete, func, insert, or_, select, text, update

from .clock import utcnow
from .db import SessionLocal
from .market_models import (ImportRunObservation, MarketAvailability, MarketCurrentObservation,
                            MarketImportRun, MarketReadModelState, PriceObservation)
from .market_read_model_v1 import (AVAILABILITY_DIMENSIONS, CURRENT_COLUMNS,
                                   BACKFILL_AVAILABILITY_SQL, backfill_current_sql)


def acquire_writer_lock(connection):
    """Same lock/order as historical imports and live collection; no commit here."""
    if connection.dialect.name == 'postgresql':
        connection.execute(text('SELECT pg_advisory_xact_lock(739118422)'))
    elif connection.dialect.name == 'sqlite':
        if not connection.connection.driver_connection.in_transaction:
            connection.exec_driver_sql('BEGIN IMMEDIATE')
    else:
        raise ValueError('Unsupported market read-model database')


def analyze_tables(connection):
    """Initialize/refresh PostgreSQL estimates after publishing derived data.

    Request handlers never run maintenance. These targeted ANALYZE statements
    change table statistics only, not global settings or statistics targets.
    """
    if connection.dialect.name == 'postgresql':
        for table in ('market_import_runs', 'market_current_observations', 'market_availability'):
            connection.execute(text('ANALYZE ' + table))


def refresh_completed_run(connection, run_id):
    """Caller holds the import lock. Publish derived changes in its transaction.

    Compare the incoming run with each persisted winner, rather than ranking all
    history again. Every winning tied version is inserted once. Missing keys in
    a newer import are retained; an older completion cannot undo a later winner.
    """
    p, link = PriceObservation.__table__, ImportRunObservation.__table__
    current, availability = MarketCurrentObservation.__table__, MarketAvailability.__table__
    runs, state = MarketImportRun.__table__, MarketReadModelState.__table__
    run = connection.execute(select(runs.c.finished_at, runs.c.status).where(runs.c.id == run_id)).one()
    if run.status != 'completed':
        raise ValueError('Only completed imports can refresh the market read model')
    finished = bindparam('incoming_finished_at', run.finished_at, type_=DateTime())
    old = runs.alias('old_winner_run')
    null_is_newer = (and_(old.c.finished_at.is_(None), finished.is_not(None))
                     if connection.dialect.name == 'postgresql'
                     else and_(old.c.finished_at.is_not(None), finished.is_(None)))
    newer = or_(null_is_newer, old.c.finished_at > finished,
                and_(or_(old.c.finished_at == finished,
                         and_(old.c.finished_at.is_(None), finished.is_(None))), old.c.id > run_id))
    blocked = (select(current.c.observation_id).join(old, old.c.id == current.c.run_id)
               .where(current.c.record_key == p.c.record_key, newer).correlate(p).exists())
    incoming = select(p.c.id).join(link, link.c.observation_id == p.c.id).where(link.c.run_id == run_id)
    replace_keys = (select(p.c.record_key).where(p.c.id.in_(incoming), ~blocked).distinct())
    # Market identity is part of record_key. Rebuilding all dimension groups for
    # affected markets removes old district groups and repairs min/max on reverts.
    affected_markets = select(p.c.market_id).where(p.c.id.in_(incoming)).distinct()
    connection.execute(delete(availability).where(availability.c.market_id.in_(affected_markets)))
    connection.execute(delete(current).where(current.c.record_key.in_(replace_keys)))
    values = select(p.c.id, p.c.record_key, link.c.run_id, p.c.source_id, p.c.market_id,
                    p.c.commodity_id, p.c.variety_id, p.c.price_date,
                    func.lower(func.trim(p.c.standardized_record['state_original'].as_string())),
                    func.lower(func.trim(p.c.standardized_record['district_original'].as_string()))
                    ).join(link, link.c.observation_id == p.c.id).where(link.c.run_id == run_id, ~blocked).distinct()
    connection.execute(insert(current).from_select(CURRENT_COLUMNS, values))
    dimensions = [current.c[name] for name in AVAILABILITY_DIMENSIONS]
    grouped = select(*dimensions, func.min(current.c.price_date), func.max(current.c.price_date), func.count()
                     ).where(current.c.market_id.in_(affected_markets)).group_by(*dimensions)
    connection.execute(insert(availability).from_select(
        (*AVAILABILITY_DIMENSIONS, 'first_date', 'last_date', 'observation_count'), grouped))
    changed = connection.execute(update(state).where(state.c.id == 1).values(
        generation=state.c.generation + 1, updated_at=utcnow(), last_refresh_run_id=run_id))
    if changed.rowcount != 1:
        raise ValueError('Market read model is not initialized; run migration/rebuild')
    analyze_tables(connection)


def rebuild_on_connection(connection, *, refresh_statistics=True):
    """Caller holds the writer lock; errors roll back deletes AND replacements.

    DELETE, rather than TRUNCATE, lets PostgreSQL readers keep the previous
    committed snapshot while a rebuild is in progress. No history table is edited.
    """
    connection.execute(delete(MarketAvailability))
    connection.execute(delete(MarketCurrentObservation))
    connection.execute(text(backfill_current_sql(connection.dialect.name)))
    connection.execute(text(BACKFILL_AVAILABILITY_SQL))
    state = MarketReadModelState.__table__
    now = utcnow()
    changed = connection.execute(update(state).where(state.c.id == 1).values(
        generation=state.c.generation + 1, updated_at=now, rebuilt_at=now, last_refresh_run_id=None))
    if changed.rowcount == 0:
        connection.execute(insert(state).values(id=1, generation=1, updated_at=now,
                                               rebuilt_at=now, last_refresh_run_id=None))
    if refresh_statistics:
        analyze_tables(connection)


def rebuild(factory=SessionLocal, timeout_seconds=600):
    with factory.begin() as db:
        connection = db.connection()
        if connection.dialect.name == 'postgresql':
            connection.execute(text("SELECT set_config('statement_timeout', :value, true)"),
                               {'value': f'{timeout_seconds}s'})
            connection.execute(text("SET LOCAL lock_timeout='10s'"))
        acquire_writer_lock(connection)
        rebuild_on_connection(connection)
        return status(connection)


def status(connection):
    result = dict(connection.execute(select(MarketReadModelState.__table__)).mappings().one())
    result['current_observations'] = connection.scalar(select(func.count()).select_from(MarketCurrentObservation))
    result['availability_groups'] = connection.scalar(select(func.count()).select_from(MarketAvailability))
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('action', choices=['status', 'rebuild'])
    parser.add_argument('--timeout-seconds', type=int, default=600)
    args = parser.parse_args()
    if not 1 <= args.timeout_seconds <= 3600:
        parser.error('timeout-seconds must be between 1 and 3600')
    if args.action == 'rebuild':
        result = rebuild(timeout_seconds=args.timeout_seconds)
    else:
        with SessionLocal() as db:
            result = status(db.connection())
    print(json.dumps(result, indent=2, default=str))


if __name__ == '__main__':
    main()

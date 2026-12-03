"""Import publication, backfill, recovery and reader behavior of derived data."""
from datetime import datetime

from alembic import command
from alembic.config import Config
import httpx
import pytest
from sqlalchemy import create_engine, event, func, insert, select, text
from sqlalchemy.orm import sessionmaker

from app import market_read_model as read_model
from app.import_market_data import import_bundle, latest_observations
from app.market_models import (ImportRunObservation, MarketAvailability, MarketCurrentObservation,
                              MarketImportRun, MarketReadModelState, PriceObservation)
from test_market_import import bundle, source_row
from test_market_queries import assert_directory_coverage_matches_original
from test_market_collection import run, record, page


def derived(factory):
    with factory() as db:
        current = [tuple(r) for r in db.execute(select(MarketCurrentObservation.__table__).order_by(
            MarketCurrentObservation.observation_id))]
        coverage = MarketAvailability.__table__
        summaries = sorted([tuple(r) for r in db.execute(select(
            *(c for c in coverage.c if c.name != 'id')))], key=repr)
        return current, summaries


def history(factory):
    with factory() as db:
        return [[dict(r) for r in db.execute(select(model.__table__).order_by(*model.__table__.primary_key)).mappings()]
                for model in (PriceObservation, ImportRunObservation)]


def assert_current(factory):
    with factory() as db:
        expected = set(db.scalars(latest_observations().with_only_columns(PriceObservation.id)))
        actual = set(db.scalars(select(MarketCurrentObservation.observation_id)))
        assert actual == expected
        assert db.scalar(select(func.sum(MarketAvailability.observation_count))) == len(actual)
    assert_directory_coverage_matches_original(factory)


def test_incremental_winners_ties_reverts_and_older_completions(api, tmp_path, monkeypatch):
    _, factory = api
    first = bundle(tmp_path / 'first')
    import_bundle(factory, first)
    # Newer run ID finishing earlier must not replace a later completed winner.
    monkeypatch.setattr('app.import_market_data.utcnow', lambda: datetime(2026, 11, 1))
    import_bundle(factory, bundle(tmp_path / 'older', [source_row('old', district_name='Too old', modal_price='21')]))
    assert_current(factory)
    with factory() as db:
        old = db.scalar(select(MarketCurrentObservation).where(MarketCurrentObservation.source_id == 'old'))
        assert old.district_key == 'd' and old.run_id == 1
    monkeypatch.setattr('app.import_market_data.utcnow', lambda: datetime(2027, 1, 1))
    import_bundle(factory, bundle(tmp_path / 'tie', [source_row('old', district_name='Left', modal_price='22'),
        source_row('old', district_name='Left', modal_price='22', id='2'),
        source_row('old', district_name='Right', modal_price='23', id='3')]))
    assert_current(factory)
    with factory() as db:
        assert db.scalar(select(func.count()).select_from(MarketCurrentObservation).where(
            MarketCurrentObservation.source_id == 'old')) == 2
    before = derived(factory)
    with factory() as db:
        generation = db.get(MarketReadModelState, 1).generation
    assert import_bundle(factory, first)['status'] == 'skipped'
    assert derived(factory) == before
    with factory() as db:
        assert db.get(MarketReadModelState, 1).generation == generation
    import_bundle(factory, bundle(tmp_path / 'revert', [source_row('old', id='99')]))
    assert_current(factory)
    with factory() as db:
        assert db.scalar(select(func.count()).select_from(PriceObservation).where(PriceObservation.source_id == 'old')) == 4
        assert db.scalar(select(MarketCurrentObservation.district_key).where(MarketCurrentObservation.source_id == 'old')) == 'd'


def test_migration_backfills_and_rebuild_is_idempotent_without_editing_history(api, tmp_path):
    _, factory = api
    import_bundle(factory, bundle(tmp_path / 'first', [source_row('old', report_date=''),
        source_row('old', id='2', report_date='2026-11-20')]))
    import_bundle(factory, bundle(tmp_path / 'corrected', [source_row('old', district_name='Changed', modal_price='22')]))
    expected, originals = derived(factory), history(factory)
    with factory().bind.begin() as connection:
        cfg = Config('alembic.ini')
        cfg.attributes['connection'] = connection
        command.downgrade(cfg, '0004')
        command.upgrade(cfg, 'head')
    assert derived(factory) == expected
    assert history(factory) == originals
    assert_current(factory)
    read_model.rebuild(factory)
    read_model.rebuild(factory)
    assert derived(factory) == expected
    assert history(factory) == originals
    with factory() as db:
        assert db.get(MarketReadModelState, 1).generation == 3


def test_failed_rebuild_rolls_back_previous_generation(api, tmp_path, monkeypatch):
    _, factory = api
    import_bundle(factory, bundle(tmp_path / 'first'))
    before, originals = derived(factory), history(factory)
    monkeypatch.setattr(read_model, 'BACKFILL_AVAILABILITY_SQL', 'INSERT INTO nonexistent_derived_table VALUES (1)')
    with pytest.raises(Exception):
        read_model.rebuild(factory)
    assert derived(factory) == before
    assert history(factory) == originals
    with factory() as db:
        assert db.get(MarketReadModelState, 1).generation == 2


def test_label_and_null_date_groups_preserve_exact_filter_semantics(api, tmp_path):
    _, factory = api
    import_bundle(factory, bundle(tmp_path / 'first', [source_row('old', report_date='', price_unit='')]))
    with factory.begin() as db:
        row = db.scalar(select(PriceObservation).where(PriceObservation.source_id == 'old'))
        row.standardized_record = dict(row.standardized_record, district_original=None)
        db.flush()
        read_model.rebuild_on_connection(db.connection())
    assert_current(factory)
    with factory() as db:
        group = db.scalar(select(MarketAvailability).where(MarketAvailability.source_id == 'old'))
        assert group.district_key is None and group.first_date is None and group.last_date is None
        assert group.observation_count == 1


def test_earlier_allocated_run_can_finish_last_and_become_winner(api, tmp_path):
    _, factory = api
    with factory.begin() as db:
        pending = MarketImportRun(bundle_hash='earlier-allocated-pending')
        db.add(pending)
        db.flush()
        pending_id = pending.id
    completed = import_bundle(factory, bundle(tmp_path / 'completed'))
    assert pending_id < completed['run_id']
    with factory.begin() as db:
        read_model.acquire_writer_lock(db.connection())
        run = db.get(MarketImportRun, pending_id)
        run.status, run.finished_at = 'completed', datetime(2027, 1, 1)
        rows = [dict(r, run_id=pending_id) for r in db.execute(select(ImportRunObservation.__table__)
                .where(ImportRunObservation.run_id == completed['run_id'])).mappings()]
        run.rows_seen = run.reused_versions = len(rows)
        run.inserted_versions = 0
        db.execute(insert(ImportRunObservation), rows)
        db.flush()
        read_model.refresh_completed_run(db.connection(), pending_id)
    assert_current(factory)
    with factory() as db:
        assert set(db.scalars(select(MarketCurrentObservation.run_id))) == {pending_id}


def test_rebuild_repairs_missing_state_and_null_completion_order(api, tmp_path, monkeypatch):
    _, factory = api
    import_bundle(factory, bundle(tmp_path / 'first'))
    with factory.begin() as db:
        db.get(MarketImportRun, 1).finished_at = None
        db.execute(text('DELETE FROM market_read_model_state'))
    read_model.rebuild(factory)
    assert_current(factory)
    # SQLite DESC puts NULL last. A new non-NULL completion must replace it.
    import_bundle(factory, bundle(tmp_path / 'second', [source_row('old', district_name='Changed', modal_price='22')]))
    assert_current(factory)
    # A new NULL completion cannot undo a non-NULL winner in SQLite.
    monkeypatch.setattr('app.import_market_data.utcnow', lambda: None)
    import_bundle(factory, bundle(tmp_path / 'null-completion', [source_row('old', modal_price='23')]))
    assert_current(factory)


@pytest.fixture
def file_factory(tmp_path):
    engine = create_engine('sqlite:///' + (tmp_path / 'atomic.db').as_posix(), connect_args={'timeout': 10})
    @event.listens_for(engine, 'connect')
    def foreign_keys(connection, _):
        connection.execute('PRAGMA foreign_keys=ON')
    with engine.begin() as connection:
        cfg = Config('alembic.ini')
        cfg.attributes['connection'] = connection
        command.upgrade(cfg, 'head')
    yield sessionmaker(engine, expire_on_commit=False)
    engine.dispose()


@pytest.mark.parametrize('fail', [False, True])
def test_import_visibility_and_refresh_failure_are_atomic(file_factory, tmp_path, monkeypatch, fail):
    factory = file_factory
    import_bundle(factory, bundle(tmp_path / 'first'))
    before, originals = derived(factory), history(factory)
    refresh = read_model.refresh_completed_run
    def observing_refresh(connection, run_id):
        refresh(connection, run_id)
        # A different connection cannot see the new winners before completion.
        assert derived(factory) == before
        assert history(factory) == originals
        if fail:
            raise RuntimeError('Injected failure after derived publication, before commit')
    monkeypatch.setattr(read_model, 'refresh_completed_run', observing_refresh)
    changed = bundle(tmp_path / 'changed', [source_row('old', district_name='Changed', modal_price='22')])
    if fail:
        with pytest.raises(RuntimeError, match='Injected failure'):
            import_bundle(factory, changed)
        assert derived(factory) == before and history(factory) == originals
    else:
        import_bundle(factory, changed)
        assert derived(factory) != before
        assert_current(factory)


def test_live_collection_publishes_and_failed_refresh_rolls_back(api, monkeypatch):
    _, factory = api
    result, _ = run(factory, lambda request: httpx.Response(200, json=page([record(price_unit='Rs./Quintal')])))
    assert result['status'] == 'completed'
    assert_current(factory)
    before, originals = derived(factory), history(factory)
    def broken(connection, run_id):
        connection.execute(text('DELETE FROM market_availability'))
        raise RuntimeError('Injected live refresh failure')
    monkeypatch.setattr(read_model, 'refresh_completed_run', broken)
    result, _ = run(factory, lambda request: httpx.Response(200, json=page([record(modal_price='22',price_unit='Rs./Quintal')])))
    assert result['status'] == 'failed'
    assert derived(factory) == before and history(factory) == originals

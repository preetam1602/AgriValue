"""Real Alembic migrations plus small production-pipeline bundles; no live DB writes."""
import csv
from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal
import gzip
from io import StringIO
import json
from pathlib import Path
import sys

import pytest
from alembic import command
from alembic.config import Config
from alembic.autogenerate import compare_metadata
from alembic.migration import MigrationContext
from alembic.operations import Operations
from alembic.script import ScriptDirectory
from sqlalchemy import create_engine, event, func, select, text
from sqlalchemy.orm import sessionmaker
from sqlalchemy.exc import IntegrityError

from app.db import Base
from app.import_market_data import duplicate_checks, import_bundle, latest_observations
from app.market_models import Commodity, ImportRunObservation, Market, MarketImportRun, PriceObservation, Variety

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / 'scripts'))
import standardize_karnataka as pipeline
from audit_apmc import SPECS, digest


def test_postgresql_duplicate_counts_are_json_serializable():
    from unittest.mock import Mock

    db = Mock()
    db.execute.return_value.one.return_value = (1, Decimal('2'))
    db.scalar.return_value = 0

    result = duplicate_checks(db, 1)

    assert result == dict(duplicate_groups=1, duplicate_excess_rows=2,
                          conflicting_record_keys=0)
    assert all(type(value) is int for value in result.values())
    assert json.loads(json.dumps(result)) == result


def source_row(source, **changes):
    spec = SPECS[source]
    row = {c: '' for c in spec.values() if isinstance(c, str)}
    for field, value in dict(state='Karnataka', district='D', market='M', commodity='Ragi', variety='Local',
                             detail='NR' if source == 'old' else 'FAQ',
                             date='21/11/2026' if source == 'snapshot' else '2026-11-21').items():
        row[spec[field]] = value
    row.update(zip(spec['prices'], ['10', '30', '20']))
    if source != 'snapshot':
        row.update(id='1', latitude='12', longitude='77', state_code='29', district_code='001')
        row[spec['market_code']] = '001'
        row[spec['arrival']] = '2.5'
        row[spec['arrival_unit']] = 'Metric Tonnes' if source == 'new' else 'Tonnes'
        row[spec['price_unit']] = 'Rs./Quintal' if source == 'new' else 'Rs/Quintal'
    if source == 'new':
        row.update(commodity_id='007', year_of_establishment='1950')
    row.update(changes)
    return row


def bundle(root, old=None, new=None, snapshot=None):
    root.mkdir()
    data, audit, out = root / 'data', root / 'audit', root / 'out'
    data.mkdir()
    audit.mkdir()
    manifest, sources = [], []
    for source, records in [('old', old or [source_row('old')]), ('new', new or [source_row('new')]),
                            ('snapshot', snapshot or [source_row('snapshot')])]:
        filename = {'old': 'apmc-arrivals-and-prices-old-data.csv', 'new': 'apmc-arrivals-and-prices-new-source.csv', 'snapshot': 'snapshot.csv'}[source]
        path = data / filename
        with path.open('w', encoding='utf-8', newline='') as f:
            writer = csv.DictWriter(f, fieldnames=list(records[0]))
            writer.writeheader()
            writer.writerows(records)
        manifest.append(dict(path=filename, sha256_after=digest(path)))
        sources.append(dict(source=source, counts=dict(total_rows=len(records), karnataka_rows=len(records))))
    (audit / 'manifest.json').write_text(json.dumps(manifest), encoding='utf-8')
    (audit / 'summary.json').write_text(json.dumps(dict(sources=sources)), encoding='utf-8')
    pipeline.run(data, out, audit)
    return out


def rewrite(out, filename, change):
    with gzip.open(out / filename, 'rt', encoding='utf-8', newline='') as f:
        reader = csv.DictReader(f)
        fields, values = reader.fieldnames, list(reader)
    change(values)
    with pipeline.compressed_csv(out / filename, fields) as writer:
        writer.writerows(values)
    path = out / 'manifest.json'
    manifest = json.loads(path.read_text(encoding='utf-8'))
    for item in manifest['outputs']:
        if item['path'] == filename:
            item.update(sha256=digest(out / filename), bytes=(out / filename).stat().st_size)
    path.write_text(json.dumps(manifest), encoding='utf-8')


def count(db, model):
    return db.scalar(select(func.count()).select_from(model))


def test_repeat_and_price_correction_preserve_history(api, tmp_path):
    _, factory = api
    first = bundle(tmp_path / 'first')
    initial = import_bundle(factory, first, batch_size=1)
    assert initial['inserted_versions'] == 3
    repeated = import_bundle(factory, first)
    assert repeated['status'] == 'skipped'
    changed = bundle(tmp_path / 'changed', [source_row('old', modal_price='22', id='9')])
    correction = import_bundle(factory, changed, batch_size=2)
    assert (correction['inserted_versions'], correction['reused_versions']) == (1, 2)
    with factory() as db:
        assert count(db, PriceObservation) == 4
        assert count(db, ImportRunObservation) == 6
        assert count(db, MarketImportRun) == 3
        assert count(db, Market) == count(db, Commodity) == count(db, Variety) == 3
        versions = list(db.scalars(select(PriceObservation).where(PriceObservation.source_id == 'old')))
        assert {v.modal_price for v in versions} == {Decimal('20'), Decimal('22')}
        assert len({v.record_key for v in versions}) == 1
        latest = list(db.scalars(latest_observations()))
        assert next(v for v in latest if v.source_id == 'old').modal_price == Decimal('22')
        rows = list(db.scalars(select(ImportRunObservation).where(ImportRunObservation.source_id == 'old').order_by(ImportRunObservation.run_id)))
        assert [r.raw_record['id'] for r in rows] == ['1', '9']
        assert rows[0].source_file_sha256 != rows[1].source_file_sha256
    # Replaying an already completed old bundle records history but cannot roll back a correction.
    assert import_bundle(factory, first)['status'] == 'skipped'
    # A genuinely new source file can explicitly revert a value, reusing its original version.
    reverted = bundle(tmp_path / 'reverted', [source_row('old', id='10')])
    result = import_bundle(factory, reverted)
    assert result['inserted_versions'] == 0 and result['reused_versions'] == 3
    with factory() as db:
        assert count(db, PriceObservation) == 4
        assert next(v for v in db.scalars(latest_observations()) if v.source_id == 'old').modal_price == Decimal('20')
        snapshot = db.scalar(select(PriceObservation).where(PriceObservation.source_id == 'snapshot'))
        assert snapshot.price_unit is None and not snapshot.price_checks_passed
        assert 'import_unknown_price_unit' in snapshot.quality_flags


def test_duplicates_and_ambiguous_versions_retained(api, tmp_path):
    _, factory = api
    out = bundle(tmp_path / 'duplicates', [source_row('old'), source_row('old', id='2'), source_row('old', id='3', modal_price='21')])
    result = import_bundle(factory, out, batch_size=1)
    assert result['rows'] == 5 and result['inserted_versions'] == 4
    assert result['duplicate_groups'] == result['duplicate_excess_rows'] == result['conflicting_record_keys'] == 1
    with factory() as db:
        original = list(db.scalars(select(ImportRunObservation).where(ImportRunObservation.source_id == 'old')))
        assert sum(r.duplicate_in_run for r in original) == 2
        assert all(r.conflicting_in_run for r in original)
        assert len([r for r in db.scalars(latest_observations()) if r.source_id == 'old']) == 2


@pytest.mark.parametrize('problem', ['unit', 'precision', 'lineage', 'reconciliation', 'checksum', 'duplicate_row'])
def test_invalid_bundle_rolls_back_and_keeps_failed_attempt(api, tmp_path, problem):
    _, factory = api
    out = bundle(tmp_path / problem)
    if problem == 'unit':
        rewrite(out, 'price_observations.csv.gz', lambda rs: rs[0].update(price_unit='INR/bundle'))
    elif problem == 'precision':
        rewrite(out, 'price_observations.csv.gz', lambda rs: rs[0].update(min_price='10.000000001'))
    elif problem == 'lineage':
        rewrite(out, 'source_rows.csv.gz', lambda rs: rs.pop())
    elif problem == 'duplicate_row':
        rewrite(out, 'price_observations.csv.gz', lambda rs: rs.append(rs[0]))
        rewrite(out, 'source_rows.csv.gz', lambda rs: rs.append(rs[0]))
    elif problem == 'checksum':
        with (out / 'market_directory.csv').open('a', encoding='utf-8') as f:
            f.write('tampered')
    else:
        path = out / 'manifest.json'
        manifest = json.loads(path.read_text(encoding='utf-8'))
        manifest['validation']['output_rows_by_source']['old'] += 1
        path.write_text(json.dumps(manifest), encoding='utf-8')
    with pytest.raises((ValueError, IntegrityError)):
        import_bundle(factory, out, batch_size=1)
    with factory() as db:
        assert count(db, PriceObservation) == count(db, ImportRunObservation) == count(db, Market) == 0
        attempt = db.scalar(select(MarketImportRun))
        assert attempt.status == 'failed' and attempt.error_type and attempt.finished_at


def test_migration_roundtrip_and_database_constraints(api):
    _, factory = api
    with factory() as db:
        assert compare_metadata(MigrationContext.configure(db.connection()), Base.metadata) == []
        with pytest.raises(IntegrityError):
            db.execute(text("INSERT INTO market_import_runs (bundle_hash,status,manifest,directory_snapshot,statistics,rows_seen,inserted_versions,reused_versions,started_at) VALUES ('x','completed','{}','{}','{}',2,1,0,CURRENT_TIMESTAMP)"))
        db.rollback()
    with factory().bind.begin() as connection:
        cfg = Config('alembic.ini')
        cfg.attributes['connection'] = connection
        command.downgrade(cfg, '0001')
        assert connection.execute(text('SELECT count(*) FROM roles')).scalar() == 6
        command.upgrade(cfg, 'head')


def test_unit_constraints_and_invalid_prices_are_preserved(api, tmp_path):
    _, factory = api
    out = bundle(tmp_path / 'units', [source_row('old', price_unit='Rs/Number', arrivals_unit='Nos',
                                               min_price='0', max_price='')])
    result = import_bundle(factory, out)
    assert result['price_units']['INR/number'] == 1
    with factory() as db:
        old = db.scalar(select(PriceObservation).where(PriceObservation.source_id == 'old'))
        assert old.min_price == 0 and old.max_price is None and not old.price_checks_passed
        assert old.arrival_unit == 'number' and old.arrival_quantity == Decimal('2.5')
        assert old.standardized_record['price_unit_original'] == 'Rs/Number'
        old.price_unit = 'INR/bag'
        with pytest.raises(IntegrityError):
            db.flush()
        db.rollback()
        old = db.scalar(select(PriceObservation).where(PriceObservation.source_id == 'old'))
        old.price_checks_passed = True
        with pytest.raises(IntegrityError):
            db.flush()
        db.rollback()


def test_concurrent_identical_imports(tmp_path):
    out = bundle(tmp_path / 'concurrent')
    engine = create_engine('sqlite:///' + (tmp_path / 'concurrent.db').as_posix(), connect_args={'timeout': 30})
    @event.listens_for(engine, 'connect')
    def foreign_keys(connection, _):
        connection.execute('PRAGMA foreign_keys=ON')
    with engine.begin() as connection:
        cfg = Config('alembic.ini')
        cfg.attributes['connection'] = connection
        command.upgrade(cfg, 'head')
    factory = sessionmaker(engine, expire_on_commit=False)
    try:
        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(lambda _: import_bundle(factory, out, batch_size=1), range(2)))
        assert {r['status'] for r in results} == {'completed', 'skipped'}
        with factory() as db:
            assert count(db, PriceObservation) == count(db, ImportRunObservation) == 3
            assert count(db, MarketImportRun) == 2
    finally:
        engine.dispose()


def test_failed_correction_keeps_existing_directory_and_prices(api, tmp_path):
    _, factory = api
    initial = import_bundle(factory, bundle(tmp_path / 'original'))
    changed = bundle(tmp_path / 'bad-correction', [source_row('old', market_center='Renamed yard', modal_price='22')])
    rewrite(changed, 'price_observations.csv.gz', lambda rs: rs[0].update(price_unit='INR/bag'))
    with pytest.raises(ValueError, match='price unit'):
        import_bundle(factory, changed, batch_size=1)
    with factory() as db:
        assert count(db, PriceObservation) == 3
        market = db.scalar(select(Market).where(Market.source_id == 'old'))
        assert market.names == ['M'] and market.last_import_run_id == initial['run_id']
        attempts = list(db.scalars(select(MarketImportRun).order_by(MarketImportRun.id)))
        assert [r.status for r in attempts] == ['completed', 'failed']
        assert attempts[-1].manifest and attempts[-1].error_message


def test_postgresql_migration_and_latest_query_compile():
    from sqlalchemy.dialects import postgresql
    output = StringIO()
    context = MigrationContext.configure(dialect_name='postgresql', opts={'as_sql': True, 'output_buffer': output})
    migration = ScriptDirectory.from_config(Config('alembic.ini')).get_revision('0002')
    with Operations.context(context):
        migration.module.upgrade()
        migration.module.downgrade()
    sql = output.getvalue()
    assert sql.count('CREATE TABLE ') == 6 and sql.count('DROP TABLE ') == 6
    assert 'CREATE UNIQUE INDEX uq_market_import_completed_bundle' in sql
    assert "WHERE status = 'completed'" in sql
    assert 'dense_rank() OVER' in str(latest_observations().compile(dialect=postgresql.dialect()))

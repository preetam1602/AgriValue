"""Reproducible operational validation against explicitly named SQLite artifacts."""
import argparse
from datetime import timezone
import json
from pathlib import Path
from time import perf_counter

from alembic import command
from alembic.config import Config
from sqlalchemy import create_engine, event, func, or_, select
from sqlalchemy.orm import sessionmaker

from .clock import utcnow
from .collect_market_prices import collect_once
from .import_market_data import file_hash, import_bundle, require
from .market_models import Commodity, ImportRunObservation, Market, MarketImportRun, PriceObservation, Variety


def artifact_database(path, create=False):
    path = path.resolve()
    if create:
        require(not path.exists(), 'Choose a new validation database path')
        path.parent.mkdir(parents=True, exist_ok=True)
    else:
        require(path.is_file(), 'Validation database does not exist')
    engine = create_engine('sqlite:///' + path.as_posix(), connect_args={'timeout': 60})
    @event.listens_for(engine, 'connect')
    def configure(connection, _):
        connection.execute('PRAGMA foreign_keys=ON')
    if create:
        with engine.begin() as connection:
            config = Config(str(Path(__file__).resolve().parents[1] / 'alembic.ini'))
            config.set_main_option('script_location', str(Path(__file__).resolve().parents[1] / 'migrations'))
            config.attributes['connection'] = connection
            command.upgrade(config, 'head')
    return engine, sessionmaker(engine, expire_on_commit=False)


def counts(factory):
    with factory() as db:
        return {model.__tablename__: db.scalar(select(func.count()).select_from(model))
                for model in (Market, Commodity, Variety, PriceObservation, ImportRunObservation)}


def write_report(path, report):
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open('x', encoding='utf-8') as stream:
        json.dump(report, stream, indent=2, allow_nan=False, default=str)
        stream.write('\n')


def historical(database, bundle, output):
    engine, factory = artifact_database(database, create=True)
    try:
        def progress(total):
            if total % 50000 == 0:
                print(json.dumps(dict(stage='historical_import', rows_validated_and_staged=total)), flush=True)
        print(json.dumps(dict(stage='historical_import_started', bundle_sha256=file_hash(bundle / 'manifest.json'))), flush=True)
        first = import_bundle(factory, bundle, progress=progress)
        print(json.dumps(dict(stage='historical_import_committed', rows=first.get('rows'))), flush=True)
        before = counts(factory)
        repeated = import_bundle(factory, bundle)
        after = counts(factory)
        require(before == after and repeated['status'] == 'skipped', 'Repeat import changed stored records')
        print(json.dumps(dict(stage='repeat_import_verified', duplicate_rows_added=0)), flush=True)
        with factory() as db:
            print(json.dumps(dict(stage='foreign_key_check_started')), flush=True)
            foreign_key_errors = db.connection().exec_driver_sql('PRAGMA foreign_key_check').fetchall()
            require(not foreign_key_errors, 'Foreign key validation failed')
            sources = db.execute(select(PriceObservation.source_id, func.count()).group_by(PriceObservation.source_id)).all()
            lineage = db.scalar(select(func.count()).select_from(ImportRunObservation).where(
                or_(ImportRunObservation.source_file_sha256 == '', ImportRunObservation.source_payload_sha256 == '')))
            require(lineage == 0, 'Missing traceability hashes')
        result = dict(generated_at=utcnow().replace(tzinfo=timezone.utc).isoformat(), database=str(database.resolve()),
            database_engine='SQLite; isolated validation artifact, not the configured application database',
            bundle_sha256=file_hash(bundle / 'manifest.json'), initial_import=first, repeated_import=repeated,
            counts_before_repeat=before, counts_after_repeat=after, rows_by_source=dict(sources),
            duplicate_prevention_verified=True, foreign_key_errors=0,
            traceability='All input/output hashes and every original-to-canonical source row validated by importer')
        write_report(output, result)
        print(json.dumps(dict(stage='historical_completed', counts=after, repeat_status=repeated['status'])), flush=True)
    finally:
        engine.dispose()


def live_update(database, output):
    engine, factory = artifact_database(database)
    try:
        before = counts(factory)
        result = collect_once(factory)
        after = counts(factory)
        if result['status'] == 'failed':
            require(before == after, 'Failed live update changed historical data')
        report = dict(generated_at=utcnow().replace(tzinfo=timezone.utc).isoformat(),
            mode='real_provider_attempt', result=result, before=before, after=after,
            historical_data_preserved=before == after if result['status'] == 'failed' else None)
        write_report(output, report)
        print(json.dumps(report), flush=True)
    finally:
        engine.dispose()


def api_smoke(database, output):
    from fastapi.testclient import TestClient
    from .db import session
    from .main import app
    engine, factory = artifact_database(database)
    original = app.dependency_overrides.get(session)
    def override():
        with factory() as db:
            yield db
    try:
        with factory() as db:
            sample = None
            for market_id in db.scalars(select(Market.id).order_by(Market.source_id, Market.id)):
                sample = db.scalar(select(PriceObservation).where(PriceObservation.market_id == market_id,
                    PriceObservation.price_checks_passed, PriceObservation.grade_key != '')
                    .order_by(PriceObservation.price_date.desc()).limit(1))
                if sample is not None:
                    break
            require(sample is not None, 'No comparable source sample available for API smoke check')
            selection = dict(market_id=sample.market_id, crop_id=sample.commodity_id,
                variety_id=sample.variety_id, grade=sample.grade_key, unit=sample.price_unit)
            compare_selection = {k: v for k, v in selection.items() if k != 'market_id'}
            compare_selection['origin'] = sample.origin_key
        app.dependency_overrides[session] = override
        checks = []
        with TestClient(app, base_url='https://acceptance.invalid') as client:
            for route, params in [('/markets', dict(source_id=sample.source_id, limit=1)),
                ('/crops', dict(market_id=sample.market_id, limit=1)),
                ('/varieties', dict(crop_id=sample.commodity_id, market_id=sample.market_id, limit=1)),
                ('/prices/latest', dict(selection, limit=1)), ('/prices/history', dict(selection, limit=1)),
                ('/prices/compare', dict(compare_selection, limit=1)),
                ('/forecasts/evaluations', dict(limit=1)), ('/forecasts', dict(limit=1))]:
                started = perf_counter()
                response = client.get('/api/v1/market-data' + route, params=params)
                elapsed = perf_counter() - started
                require(response.status_code == 200, 'Market API smoke request failed')
                payload = response.json()
                require(route.startswith('/forecasts') or payload['items'] or payload.get('excluded'),
                        'Expected imported API data missing')
                if route.startswith('/prices'):
                    require(all(r['source_verified'] for r in payload['items'] + payload.get('excluded', [])),
                            'API source verification failed')
                checks.append(dict(route=route, status_code=response.status_code, items=len(payload['items']),
                    elapsed_seconds=round(elapsed, 3),
                    status=payload.get('status'), sample=payload['items'][0] if route == '/prices/latest' and payload['items'] else None))
                print(json.dumps(dict(stage='api_route_checked', route=route, elapsed_seconds=round(elapsed, 3))), flush=True)
        write_report(output, dict(generated_at=utcnow().replace(tzinfo=timezone.utc).isoformat(),
            transport='in-process HTTPS ASGI requests against the isolated imported database', checks=checks,
            source_verification_passed=True, external_provider_fetch=False))
        print(json.dumps(dict(stage='api_smoke_completed', routes=len(checks))), flush=True)
    finally:
        if original is None:
            app.dependency_overrides.pop(session, None)
        else:
            app.dependency_overrides[session] = original
        engine.dispose()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest='action', required=True)
    for name in ('historical', 'live-update', 'recovery-drill', 'api-smoke'):
        item = sub.add_parser(name)
        item.add_argument('--database', type=Path, required=True)
        item.add_argument('--output', type=Path, required=True)
        if name == 'historical':
            item.add_argument('--bundle', type=Path, required=True)
    for name in ('coverage', 'coverage-finalize'):
        coverage = sub.add_parser(name)
        coverage.add_argument('--database', type=Path, required=True)
        coverage.add_argument('--output-dir', type=Path, required=True)
        coverage.add_argument('--summary', type=Path, required=True)
        coverage.add_argument('--original-data', type=Path)
    args = parser.parse_args()
    if args.action in ('coverage', 'coverage-finalize'):
        from .market_coverage import generate_coverage, finalize_coverage
        function = generate_coverage if args.action == 'coverage' else finalize_coverage
        function(args.database, args.output_dir, args.summary, args.original_data)
        return
    require(not args.output.exists(), 'Choose a new output report path')
    if args.action == 'historical':
        historical(args.database, args.bundle.resolve(), args.output)
    elif args.action == 'recovery-drill':
        from .market_drills import run_drills
        run_drills(args.database, args.output)
    elif args.action == 'api-smoke':
        api_smoke(args.database, args.output)
    else:
        live_update(args.database, args.output)


if __name__ == '__main__':
    main()

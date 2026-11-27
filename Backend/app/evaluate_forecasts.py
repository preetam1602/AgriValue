"""Offline evaluation command; publication is gated independently for every horizon."""
import argparse
from collections import Counter
from datetime import date, timedelta, timezone
from itertools import zip_longest
import json
from pathlib import Path

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from .clock import utcnow
from .db import SessionLocal
from .forecast_engine import ENGINE_SHA256, MODELS, POLICY, VERSION, MonthlySeries, digest, evaluate_months, identity, month_date
from .forecast_models import ForecastEvaluation, ForecastPoint, ForecastRun, source_watermark
from .import_market_data import file_hash, prepared, require, rows, verify_files
from .market_models import PriceObservation
from .market_queries import current_records, serialize


def database_records(db):
    observations = db.scalars(current_records().order_by(PriceObservation.id)).yield_per(500)
    batch = []
    for observation in observations:
        batch.append(observation)
        if len(batch) == 500:
            yield from serialize(db, batch, 7)
            batch.clear()
    yield from serialize(db, batch, 7)


def bundle_records(root, expected_hash=None):
    """Validate hashes and reconstruct each value from retained original columns."""
    fingerprint = file_hash(root / 'manifest.json')
    require(expected_hash is None or fingerprint == expected_hash, 'Manifest changed before evaluation')
    manifest = json.loads((root / 'manifest.json').read_text(encoding='utf-8'))
    verify_files(root, manifest, fingerprint)
    sources = {s['source_id']: s for s in manifest['sources']}
    import csv
    lookup = {}
    for kind in ('market', 'commodity'):
        with (root / (kind + '_directory.csv')).open(encoding='utf-8', newline='') as stream:
            lookup[kind] = {r['id']: r['source_id'] for r in csv.DictReader(stream)}
    counts = Counter()
    for record, lineage in zip_longest(rows(root / 'price_observations.csv.gz'), rows(root / 'source_rows.csv.gz')):
        require(record is not None and lineage is not None, 'Missing original-row lineage')
        observation, _, _ = prepared(record, lineage, sources, lookup, 0)
        counts[record['source_id']] += 1
        yield dict(observation_id=observation['id'], source_id=observation['source_id'],
            market_id=observation['market_id'], crop_id=observation['commodity_id'],
            variety_id=observation['variety_id'] if record['variety_key'] else '', grade=observation['grade_key'],
            origin=observation['origin_key'], unit=observation['price_unit'], reporting_date=record['date'] or None,
            modal_price=str(observation['modal_price']) if observation['modal_price'] is not None else None,
            quality_flags=observation['quality_flags'],
            comparison_eligible=bool(observation['price_checks_passed'] and observation['grade_key']
                                     and record['variety_key'] and observation['price_unit']))
    require(dict(counts) == manifest['validation']['output_rows_by_source'], 'Source counts do not reconcile')
    require(file_hash(root / 'manifest.json') == fingerprint, 'Manifest changed during evaluation')


def digest_manifest(root):
    # Small named helper used by callers for the durable input snapshot.
    return file_hash(root / 'manifest.json')


def persist_evaluation(factory, records, snapshot, generated_at=None):
    generated_at = generated_at or utcnow()
    snapshot = dict(snapshot, engine_sha256=ENGINE_SHA256)
    today = (generated_at + timedelta(hours=5, minutes=30)).date()
    with factory.begin() as db:
        run = ForecastRun(generated_at=generated_at, engine_version=VERSION, model_versions=MODELS,
                          policy=POLICY, input_snapshot=snapshot, status='running')
        db.add(run)
        db.flush()
        run_id = run.id
    try:
        series = {}
        for record in records:
            key = digest(identity(record))
            if key not in series:
                series[key] = MonthlySeries(identity(record), today)
            series[key].add(record)
        flags, horizon_flags = Counter(), Counter()
        report = dict(run_id=run_id, generated_at=generated_at.replace(tzinfo=timezone.utc).isoformat(),
            engine_version=VERSION, model_versions=MODELS, policy=POLICY, input_snapshot=snapshot,
            backtest_basis='reporting-date retrospective; latest supplied revisions, not publication-time vintages',
            series=[])
        eligible_count, forecast_count, horizon_count = 0, 0, 0
        with factory.begin() as db:
            for key, accumulator in sorted(series.items()):
                months, eligibility = accumulator.finish()
                horizons, forecasts = evaluate_months(months, eligibility)
                eligible_count += eligibility['eligible']
                forecast_count += len(forecasts)
                horizon_count += len(horizons)
                flags.update(eligibility['flags'])
                for horizon in horizons:
                    horizon_flags.update(horizon['flags'])
                monthly = [dict(month=month_date(m).isoformat(), modal_price=str(v)) for m, v in sorted(months.items())]
                evaluation = ForecastEvaluation(run_id=run_id, series_key=key, series=accumulator.series,
                    eligibility=eligibility, monthly_data=monthly, horizons=horizons)
                db.add(evaluation)
                db.flush()
                for forecast in forecasts:
                    db.add(ForecastPoint(evaluation_id=evaluation.id,
                        **{k: v for k, v in forecast.items() if k != 'nominal_coverage' and k != 'target_month'},
                        target_month=date.fromisoformat(forecast['target_month'])))
                report['series'].append(dict(series_key=key, identity=accumulator.series,
                    eligibility=eligibility, monthly_data=monthly, horizons=horizons, forecasts=forecasts))
            summary = dict(series=len(series), data_eligible_series=eligible_count,
                evaluated_horizons=horizon_count, published_forecasts=forecast_count,
                eligibility_flags=dict(flags), horizon_flags=dict(horizon_flags),
                source_records=sum(s.rows for s in series.values()))
            run = db.get(ForecastRun, run_id)
            run.status, run.finished_at, run.summary = 'completed', utcnow(), summary
            report['summary'] = summary
        return report
    except Exception as exc:
        with factory.begin() as db:
            run = db.get(ForecastRun, run_id)
            run.status, run.finished_at, run.error_type = 'failed', utcnow(), type(exc).__name__
        raise


def evaluate_database(factory=SessionLocal, generated_at=None):
    import tempfile
    # Spool compact verified records before writing the report: avoids SQLite
    # reader/writer lock conflicts and retaining raw source JSON for a full dataset.
    with tempfile.TemporaryFile(mode='w+t', encoding='utf-8') as spool:
        with factory() as db:
            if db.bind.dialect.name == 'postgresql':
                db.connection(execution_options={'isolation_level': 'REPEATABLE READ'})
            elif db.bind.dialect.name == 'sqlite':
                db.connection().exec_driver_sql('BEGIN')
            watermark = source_watermark(db)
            for row in database_records(db):
                compact = dict(identity(row), observation_id=row['observation_id'],
                    reporting_date=row['reporting_date'].isoformat() if row['reporting_date'] else None,
                    modal_price=row['modal_price'], comparison_eligible=row['comparison_eligible'])
                compact['quality_flags'] = row['quality_flags']
                if 'unknown_variety' in row['quality_flags']:
                    compact['variety_id'] = ''
                spool.write(json.dumps(compact) + '\n')
        spool.seek(0)
        return persist_evaluation(factory, (json.loads(line) for line in spool),
            dict(mode='database', import_watermark=watermark), generated_at)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--bundle', type=Path, help='Evaluate a verified standardized bundle in an isolated SQLite artifact')
    parser.add_argument('--evaluation-db', type=Path, help='Required for --bundle; must be a new file')
    parser.add_argument('--output', type=Path, required=True, help='New JSON report file')
    args = parser.parse_args()
    if args.output.exists():
        parser.error('Choose a new output report path')
    if args.bundle:
        if not args.evaluation_db or args.evaluation_db.exists():
            parser.error('--bundle requires a new --evaluation-db path')
        args.evaluation_db.parent.mkdir(parents=True, exist_ok=True)
        engine = create_engine('sqlite:///' + args.evaluation_db.resolve().as_posix())
        # Explicit standalone artifact: never create or migrate configured app tables.
        for model in (ForecastRun, ForecastEvaluation, ForecastPoint):
            model.__table__.create(engine)
        root = args.bundle.resolve()
        fingerprint = digest_manifest(root)
        report = persist_evaluation(sessionmaker(engine), bundle_records(root, fingerprint),
            dict(mode='bundle', bundle_sha256=fingerprint))
        engine.dispose()
    else:
        if args.evaluation_db:
            parser.error('--evaluation-db is only used with --bundle')
        report = evaluate_database()
    args.output.parent.mkdir(parents=True, exist_ok=True)
    with args.output.open('x', encoding='utf-8') as stream:
        json.dump(report, stream, indent=2, allow_nan=False)
        stream.write('\n')
    print(json.dumps(dict(report=str(args.output), **report['summary'])))


if __name__ == '__main__':
    main()

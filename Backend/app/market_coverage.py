"""Coverage exports from an imported database; never merges source identities."""
from collections import Counter
import csv
from datetime import timedelta, timezone
import json
from pathlib import Path

from sqlalchemy import func, literal, select

from .clock import utcnow
from .config import settings
from .evaluate_forecasts import persist_evaluation
from .forecast_engine import digest, identity
from .forecast_models import ForecastRun, source_watermark
from .import_market_data import file_hash, normalized, require
from .market_models import Commodity, ImportRunObservation, Market, MarketImportRun, PriceObservation, Variety
from .market_operations import artifact_database, write_report
from .market_queries import current_records, verify_source_observation


def csv_report(path, fields, records):
    with path.open('x', encoding='utf-8', newline='') as stream:
        writer = csv.DictWriter(stream, fieldnames=fields)
        writer.writeheader()
        for record in records:
            writer.writerow({key: json.dumps(record.get(key), ensure_ascii=False, sort_keys=True)
                             if isinstance(record.get(key), (dict, list, set)) else record.get(key)
                             for key in fields})


def new_stats():
    return dict(rows=0, passed_price_checks=0, comparable_rows=0, first_reporting_date=None,
                latest_reporting_date=None, quality_flags=Counter(), latest_supported_series=0,
                fresh_supported_series=0, supported_forecast_horizons=0)


def add_stats(stats, observation, flags, eligible):
    stats['rows'] += 1
    stats['passed_price_checks'] += observation.price_checks_passed
    stats['comparable_rows'] += eligible
    stats['quality_flags'].update(flags)
    if observation.price_date:
        day = observation.price_date.isoformat()
        stats['first_reporting_date'] = min(stats['first_reporting_date'] or day, day)
        stats['latest_reporting_date'] = max(stats['latest_reporting_date'] or day, day)


def trace_samples(factory, original_data=None):
    samples = []
    with factory() as db:
        sources = list(db.scalars(select(Market.source_id).distinct()))
        completed_ids = list(db.scalars(select(MarketImportRun.id).where(MarketImportRun.status == 'completed')
                                       .order_by(MarketImportRun.id)))
        for source_id in sources:
            rows = []
            for run_id in completed_ids:
                # Seek the lineage primary key directly. Joining/sorting full
                # observation JSON before LIMIT made nine trace samples scan GBs.
                memberships = db.scalars(select(ImportRunObservation).where(
                    ImportRunObservation.run_id == run_id, ImportRunObservation.source_id == source_id)
                    .order_by(ImportRunObservation.source_record_number).limit(3 - len(rows)))
                for membership in memberships:
                    observation = db.get(PriceObservation, membership.observation_id)
                    require(observation is not None and observation.source_id == source_id,
                            'Lineage source does not match observation')
                    rows.append((observation, membership, db.get(MarketImportRun, run_id)))
                if len(rows) == 3:
                    break
            for observation, membership, imported in rows:
                verified = verify_source_observation(observation, membership, imported)
                require(verified, 'Stored observation failed original-row verification')
                source = next((s for s in imported.manifest.get('sources', []) if s['source_id'] == source_id), {})
                samples.append(dict(source_id=source_id, observation_id=observation.id, import_run_id=imported.id,
                    source_file=source.get('path') or imported.manifest.get('endpoint'),
                    source_file_sha256=membership.source_file_sha256,
                    source_payload_sha256=membership.source_payload_sha256,
                    source_record_number=membership.source_record_number, raw_record=membership.raw_record,
                    reporting_date=observation.price_date.isoformat() if observation.price_date else None,
                    modal_price=str(observation.modal_price) if observation.modal_price is not None else None,
                    unit=observation.price_unit,
                    retained_source_row_verified=verified, original_csv_verified=None))
    if original_data:
        for filename in sorted({s['source_file'] for s in samples if s['source_file'] and not s['source_file'].startswith('https:')}):
            chosen = [s for s in samples if s['source_file'] == filename]
            path = (original_data / filename).resolve()
            require(original_data.resolve() in path.parents, 'Original source path escapes supplied dataset directory')
            require(path.is_file(), 'Original source CSV not available')
            wanted = {s['source_record_number']: s for s in chosen}
            with path.open(encoding='utf-8-sig', newline='') as stream:
                for number, row in enumerate(csv.DictReader(stream), 2):
                    if number in wanted:
                        sample = wanted.pop(number)
                        sample['original_csv_verified'] = row == sample['raw_record']
                        require(sample['original_csv_verified'], 'Retained raw row differs from original CSV')
                    if not wanted:
                        break
            require(not wanted, 'Original source row number not found')
    return samples


def finalize_coverage(database, output, summary_path, original_data=None):
    """Recover completed exports without repeating an already committed assessment."""
    require(not summary_path.exists(), 'Choose a new summary report path')
    report = json.loads((output / 'forecast-evaluation.json').read_text(encoding='utf-8'))
    def read(name):
        with (output / name).open(encoding='utf-8', newline='') as stream:
            return list(csv.DictReader(stream))
    markets, crops = read('markets.csv'), read('crops.csv')
    with (output / 'series.csv').open(encoding='utf-8', newline='') as stream:
        series_count = sum(1 for _ in csv.DictReader(stream))
    require(series_count == report['summary']['series'], 'Incomplete series export')
    require(sum(int(m['rows']) for m in markets) == report['summary']['source_records']
            == sum(int(c['rows']) for c in crops), 'Incomplete crop/market exports')
    require((output / 'configured-crops.csv').is_file(), 'Missing configured-crop export')
    engine, factory = artifact_database(database)
    try:
        with factory() as db:
            run = db.get(ForecastRun, report['run_id'])
            require(run is not None and run.status == 'completed'
                    and run.input_snapshot == report['input_snapshot'], 'Assessment not committed in this database')
            require(source_watermark(db) == report['input_snapshot']['import_watermark'],
                    'Source data changed after assessment; generate new coverage')
        sources = {}
        for market in markets:
            stats = sources.setdefault(market['source_id'], new_stats())
            for field in new_stats():
                if field == 'quality_flags':
                    stats[field].update(json.loads(market[field]))
                elif field == 'first_reporting_date':
                    if market[field]:
                        stats[field] = min(stats[field] or market[field], market[field])
                elif field == 'latest_reporting_date':
                    if market[field]:
                        stats[field] = max(stats[field] or market[field], market[field])
                else:
                    stats[field] += int(market[field])
        traces = trace_samples(factory, original_data)
        trace_path = output / 'traceability.json'
        trace_report = dict(samples=traces, full_original_vendor_files_rehashed=False,
                            canonical_rows_verified_at_import=True)
        if trace_path.exists():
            require(json.loads(trace_path.read_text(encoding='utf-8')) == trace_report,
                    'Existing trace export differs from current verification')
        else:
            write_report(trace_path, trace_report)
        with factory() as db:
            require(source_watermark(db) == report['input_snapshot']['import_watermark'],
                    'Source data changed during finalization; generate new coverage')
        summary = dict(generated_at=report['generated_at'], finalized_at=utcnow().replace(tzinfo=timezone.utc).isoformat(),
            database=str(database.resolve()), current_observations=report['summary']['source_records'],
            market_identities=len(markets), crop_identities=len(crops), series=series_count,
            freshness_days=7, sources=sources, forecast_summary=report['summary'],
            markets_with_comparable_latest_prices=sum(int(m['latest_supported_series']) > 0 for m in markets),
            markets_with_supported_fresh_prices=sum(int(m['fresh_supported_series']) > 0 for m in markets),
            crops_with_comparable_latest_prices=sum(int(c['latest_supported_series']) > 0 for c in crops),
            crops_with_supported_fresh_prices=sum(int(c['fresh_supported_series']) > 0 for c in crops),
            trace_samples=len(traces), original_csv_samples_verified=sum(s['original_csv_verified'] is True for s in traces),
            input_snapshot=report['input_snapshot'], files={name: str((output / name).resolve()) for name in
                ('markets.csv', 'crops.csv', 'series.csv', 'configured-crops.csv', 'forecast-evaluation.json', 'traceability.json')},
            scope='Source-scoped imported identities only; no complete official Karnataka crop/market universe supplied',
            harvest_mapping='Exact label candidates are informational; no approved crop/variety/grade crosswalk exists',
            evidence='Historical importer verified every retained original row; coverage uses stored checks plus independent trace samples')
        summary['output_sha256'] = {name: file_hash(Path(path)) for name, path in summary['files'].items()}
        write_report(summary_path, summary)
        print(json.dumps(dict(stage='coverage_completed', observations=summary['current_observations'],
                              series=series_count, forecasts=report['summary']['published_forecasts'])), flush=True)
        return summary
    finally:
        engine.dispose()


def generate_coverage(database, output, summary_path, original_data=None):
    require(not output.exists() and not summary_path.exists(), 'Choose new coverage output paths')
    output.mkdir(parents=True)
    engine, factory = artifact_database(database)
    generated = utcnow()
    today = (generated + timedelta(hours=5, minutes=30)).date()
    try:
        with factory() as db:
            markets = {m.id: dict(id=m.id, source_id=m.source_id, names=m.names, stats=new_stats()) for m in db.scalars(select(Market))}
            crops = {m.id: dict(id=m.id, source_id=m.source_id, names=m.names, stats=new_stats()) for m in db.scalars(select(Commodity))}
            varieties = {v.id: v.names for v in db.scalars(select(Variety))}
            snapshot = source_watermark(db)
            only_import = db.get(MarketImportRun, snapshot['max_id']) if snapshot and snapshot['completed_runs'] == 1 else None
            single_clean_snapshot = bool(only_import and only_import.statistics.get('conflicting_record_keys') == 0)
        series = {}
        sources = {}
        total = 0
        def records():
            nonlocal total
            with factory() as db:
                p = PriceObservation
                if single_clean_snapshot:
                    # With exactly one successful import and no conflicting keys,
                    # every version it inserted is current. A sequential scan
                    # avoids repeated random lookups of multi-GB JSON payloads.
                    query = select(p, literal(1)).where(p.first_import_run_id == snapshot['max_id'],
                        func.lower(func.trim(p.standardized_record['state_original'].as_string())) == 'karnataka')
                else:
                    ids = current_records().with_only_columns(p.id).cte('coverage_current_ids')
                    conflicts = (select(p.record_key, func.count().label('n'))
                        .where(p.id.in_(select(ids.c.id))).group_by(p.record_key).having(func.count() > 1).subquery())
                    query = (select(p, func.coalesce(conflicts.c.n, 1)).join(ids, ids.c.id == p.id)
                             .outerjoin(conflicts, conflicts.c.record_key == p.record_key))
                for observation, competing in db.execute(query).yield_per(500):
                    raw = observation.standardized_record
                    flags = set(observation.quality_flags)
                    if competing > 1:
                        flags.add('conflicting_in_run')
                    if not observation.grade_key:
                        flags.add('unknown_grade')
                    if not observation.price_unit:
                        flags.add('unknown_price_unit')
                    if not raw.get('variety_key'):
                        flags.add('unknown_variety')
                    if observation.price_date is None:
                        flags.add('missing_reporting_date')
                    elif observation.price_date > today:
                        flags.add('future_reporting_date')
                    eligible = bool(observation.price_checks_passed and observation.grade_key and observation.price_unit
                        and raw.get('variety_key') and observation.price_date and observation.price_date <= today and competing == 1)
                    record = dict(source_id=observation.source_id, market_id=observation.market_id,
                        crop_id=observation.commodity_id, variety_id=observation.variety_id if raw.get('variety_key') else '',
                        grade=observation.grade_key, origin=observation.origin_key, unit=observation.price_unit,
                        observation_id=observation.id, reporting_date=observation.price_date.isoformat() if observation.price_date else None,
                        modal_price=str(observation.modal_price) if observation.modal_price is not None else None,
                        comparison_eligible=eligible, quality_flags=sorted(flags))
                    key = digest(identity(record))
                    if key not in series:
                        series[key] = dict(identity=identity(record), stats=new_stats(),
                            latest_count=0, latest_eligible=False,
                            market_names=markets[observation.market_id]['names'], crop_names=crops[observation.commodity_id]['names'],
                            variety_names=varieties[observation.variety_id])
                    item = series[key]
                    prior_date = item['stats']['latest_reporting_date']
                    for stats in (item['stats'], markets[observation.market_id]['stats'], crops[observation.commodity_id]['stats'],
                                  sources.setdefault(observation.source_id, new_stats())):
                        add_stats(stats, observation, flags, eligible)
                    day = record['reporting_date']
                    if day and (prior_date is None or day > prior_date):
                        item['latest_count'], item['latest_eligible'] = 1, eligible
                    elif day and day == prior_date:
                        item['latest_count'] += 1
                        item['latest_eligible'] = item['latest_eligible'] and eligible
                    total += 1
                    if total % 50000 == 0:
                        print(json.dumps(dict(stage='coverage', records=total)), flush=True)
                    yield record
        report = persist_evaluation(factory, records(), dict(mode='database', import_watermark=snapshot), generated)
        with factory() as db:
            require(source_watermark(db) == snapshot, 'Source imports changed during coverage assessment; rerun')
        write_report(output / 'forecast-evaluation.json', report)
        series_rows = []
        from datetime import date
        for assessment in report['series']:
            key = assessment['series_key']
            item = series[key]
            latest = item['stats']['latest_reporting_date']
            latest_supported = bool(item['latest_eligible'] and item['latest_count'] == 1)
            fresh = bool(latest_supported and latest and 0 <= (today - date.fromisoformat(latest)).days <= 7)
            forecast_count = len(assessment['forecasts'])
            for stats in (item['stats'], markets[item['identity']['market_id']]['stats'],
                          crops[item['identity']['crop_id']]['stats'], sources[item['identity']['source_id']]):
                stats['latest_supported_series'] += latest_supported
                stats['fresh_supported_series'] += fresh
                stats['supported_forecast_horizons'] += forecast_count
            reasons = []
            if not latest_supported:
                reasons.append('latest_report_not_comparable')
            if not fresh:
                reasons.append('no_supported_report_within_7_days')
            if not forecast_count:
                reasons.extend(assessment['eligibility']['flags'])
                reasons.extend(f for h in assessment['horizons'] for f in h['flags'])
            series_rows.append(dict(series_key=key, **item['identity'], market_names=item['market_names'],
                crop_names=item['crop_names'], variety_names=item['variety_names'], **item['stats'],
                latest_price_supported=latest_supported, fresh_price_supported=fresh, forecast_supported=forecast_count > 0,
                forecast_eligibility=assessment['eligibility'], unsupported_reasons=sorted(set(reasons))))
        fields = ['series_key', *next(iter(series.values()))['identity'], 'market_names', 'crop_names', 'variety_names',
            *new_stats(), 'latest_price_supported', 'fresh_price_supported', 'forecast_supported', 'forecast_eligibility', 'unsupported_reasons'] if series else ['series_key']
        csv_report(output / 'series.csv', fields, series_rows)
        for name, entities in (('markets', markets), ('crops', crops)):
            rows = []
            for item in sorted(entities.values(), key=lambda i: i['id']):
                reasons = []
                if not item['stats']['latest_supported_series']:
                    reasons.append('no_comparable_latest_series')
                if not item['stats']['fresh_supported_series']:
                    reasons.append('no_supported_fresh_series')
                if not item['stats']['supported_forecast_horizons']:
                    reasons.append('no_evaluation_supported_forecasts')
                rows.append(dict(id=item['id'], source_id=item['source_id'], names=item['names'],
                                 **item['stats'], unsupported_reasons=reasons))
            csv_report(output / (name + '.csv'), ['id', 'source_id', 'names', *new_stats(), 'unsupported_reasons'], rows)
        configured = []
        for code, details in settings().crops.items():
            matches = [dict(id=c['id'], source_id=c['source_id'], names=c['names']) for c in crops.values()
                       if any(normalized(n) == normalized(code) for n in c['names'])]
            configured.append(dict(harvest_crop_code=code, active=details.get('active', False),
                exact_label_candidates=matches, approved_source_mapping=False,
                status='unsupported_for_automatic_harvest_matching', reason='no_approved_crop_variety_grade_mapping'))
        csv_report(output / 'configured-crops.csv', ['harvest_crop_code', 'active', 'exact_label_candidates',
            'approved_source_mapping', 'status', 'reason'], configured)
        return finalize_coverage(database, output, summary_path, original_data)
    finally:
        engine.dispose()

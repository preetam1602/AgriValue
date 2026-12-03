"""Import a standardized Karnataka bundle: python -m app.import_market_data PATH."""
import argparse
from collections import Counter
import csv
from datetime import date, datetime
from decimal import Decimal, InvalidOperation, localcontext
import gzip
import hashlib
from itertools import zip_longest
import json
from pathlib import Path
import re

from sqlalchemy import func, insert, select, text, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert

from .clock import utcnow
from .db import SessionLocal
from .market_models import Commodity, ImportRunObservation, Market, MarketImportRun, PriceObservation, Variety


PRICE_UNITS = {'rs/quintal': 'INR/quintal', 'rs./quintal': 'INR/quintal',
               'rs/number': 'INR/number', 'rs./unit': 'INR/unit', 'rs./bundle': 'INR/bundle'}
ARRIVAL_UNITS = {'tonnes': 'tonne', 'metric tonnes': 'tonne', 'nos': 'number', 'bundle': 'bundle'}
LINEAGE_FIELDS = {'observation_id', 'source_file_sha256', 'source_record_number', 'source_record_id', 'source_payload_sha256'}


def encoded(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(',', ':'))


def hashed(value):
    return hashlib.sha256(encoded(value).encode('utf-8')).hexdigest()


def file_hash(path):
    h = hashlib.sha256()
    with path.open('rb') as f:
        for block in iter(lambda: f.read(4 * 1024 * 1024), b''):
            h.update(block)
    return h.hexdigest()


def normalized(value):
    return ' '.join(value.casefold().split())


def require(condition, message):
    if not condition:
        raise ValueError(message)


def rows(path):
    with gzip.open(path, 'rt', encoding='utf-8', newline='') as f:
        yield from csv.DictReader(f)


def verify_files(root, manifest, manifest_hash):
    require(file_hash(root / 'manifest.json') == manifest_hash, 'Manifest changed during import')
    outputs = manifest['outputs']
    names = [x['path'] for x in outputs]
    require(len(names) == len(set(names)), 'Duplicate output names in manifest')
    require({'market_directory.csv', 'commodity_directory.csv', 'price_observations.csv.gz', 'source_rows.csv.gz'} <= set(names), 'Missing required bundle outputs')
    for item in outputs:
        path = (root / item['path']).resolve()
        require(root in path.parents, 'Output path escapes bundle directory')
        require(path.is_file() and file_hash(path) == item['sha256'], 'Output checksum mismatch: ' + item['path'])


def fixed_decimal(value):
    if value == '':
        return None
    try:
        n = Decimal(value)
        require(n.is_finite() and abs(n) < Decimal('1e16'), 'Numeric value outside NUMERIC(24,8)')
        with localcontext() as ctx:
            ctx.prec = max(40, len(n.as_tuple().digits) + 8)
            require(n == n.quantize(Decimal('0.00000001')), 'Numeric precision exceeds 8 decimals; refusing to round')
        return n
    except InvalidOperation as exc:
        raise ValueError('Invalid canonical numeric value') from exc


def original_number(value):
    if normalized(value) in {'', 'na', 'n/a', 'nan', 'null', 'none'}:
        return None
    try:
        n = Decimal(value)
        return n if n.is_finite() else None
    except InvalidOperation:
        return None


def insert_dialect(db, table):
    name = db.bind.dialect.name
    require(name in {'postgresql', 'sqlite'}, 'Market importer supports PostgreSQL and SQLite')
    return (pg_insert if name == 'postgresql' else sqlite_insert)(table)


def references(db, root, run_id, sources):
    snapshots, lookup = {}, {}
    for kind, model in [('market', Market), ('commodity', Commodity)]:
        with (root / (kind + '_directory.csv')).open(encoding='utf-8', newline='') as f:
            records = list(csv.DictReader(f))
        lookup[kind] = {}
        snapshots[kind] = records
        for row in records:
            require(row['id'] not in lookup[kind], 'Duplicate directory identifier')
            require(row['source_id'] in sources, 'Unknown directory source')
            require(row['source_file_sha256'] == sources[row['source_id']]['sha256'], 'Directory provenance mismatch')
            lookup[kind][row['id']] = row['source_id']
            existing = db.get(model, row['id'])
            require(existing is None or existing.source_id == row['source_id'], 'Directory source identity changed')
            names = json.loads(row['names_json'])
            require(isinstance(names, list) and all(isinstance(x, str) for x in names), 'Invalid directory names')
            # Live directory is the latest supplied snapshot; each complete run retains
            # its entire original directory snapshot, so historical metadata survives.
            statement = insert_dialect(db, model).values(id=row['id'], source_id=row['source_id'], names=names,
                                                         details=row, last_import_run_id=run_id)
            db.execute(statement.on_conflict_do_update(index_elements=['id'], set_=dict(
                names=names, details=row, last_import_run_id=run_id)))
    return snapshots, lookup


def prepared(row, lineage, sources, lookup, run_id):
    source = row['source_id']
    require(source in sources, 'Unknown observation source')
    require(all(row[k] == lineage[k] for k in ('observation_id', 'source_id', 'source_record_number')), 'Observation/lineage mismatch')
    require(row['source_file_sha256'] == sources[source]['sha256'], 'Source checksum lineage mismatch')
    raw = json.loads(lineage['raw_record_json'])
    require(isinstance(raw, dict) and all(isinstance(v, str) for v in raw.values()), 'Malformed original source row')
    require(row['source_record_id'] == raw.get('id', ''), 'Original source identifier changed')
    number = int(row['source_record_number'])
    require(number >= 2, 'Invalid source record number')
    # Original pipeline identity is content + record position, not a vendor ID.
    identity = json.dumps([source, row['source_file_sha256'], number], ensure_ascii=False, separators=(',', ':'))
    require(row['observation_id'] == 'obs_' + hashlib.sha256(identity.encode()).hexdigest(), 'Invalid source observation identifier')
    for kind in ('market', 'commodity'):
        require(lookup[kind].get(row[kind + '_id']) == source, 'Missing or cross-source directory reference')
    category_columns = {
        'state': 'State' if source == 'snapshot' else 'state_name',
        'district': 'District' if source == 'snapshot' else 'district_name',
        'variety': 'Variety' if source == 'snapshot' else 'variety',
        'market_name': {'old': 'market_center', 'new': 'market_center_name', 'snapshot': 'Market'}[source],
        'commodity_name': {'old': 'commodity', 'new': 'commodity_name', 'snapshot': 'Commodity'}[source],
        'date': {'old': 'report_date', 'new': 'date', 'snapshot': 'Arrival_Date'}[source],
        'grade': 'Grade' if source == 'snapshot' else 'grade', 'origin': 'origin',
        'market_code': {'old': 'market_code', 'new': 'market_center_code', 'snapshot': ''}[source],
        'commodity_code': 'commodity_id' if source == 'new' else '',
    }
    for canonical, column in category_columns.items():
        require(row[canonical + '_original'] == raw.get(column, ''), 'Original category changed')
    for field in ('variety', 'grade', 'origin'):
        original = normalized(row[field + '_original'])
        expected_key = '' if original in {'', 'na', 'n/a', 'nan', 'null', 'none'} else original
        require(row[field + '_key'] == expected_key, 'Canonical category key changed')
    require(normalized(row['state_original']) == 'karnataka', 'Non-Karnataka observation')
    def key(value):
        result = normalized(value)
        return '' if result in {'', 'na', 'n/a', 'nan', 'null', 'none'} else result
    market_identity = (['code', key(row['state_original']), key(row['market_code_original'])]
                       if key(row['market_code_original']) else ['label', key(row['state_original']),
                       key(row['district_original']), key(row['market_name_original'])])
    commodity_identity = (['code', key(row['commodity_code_original'])] if key(row['commodity_code_original'])
                          else ['label', key(row['commodity_name_original'])])
    for kind, identity_parts, prefix in [('market', market_identity, 'mkt_'), ('commodity', commodity_identity, 'cmd_')]:
        value = json.dumps([source, identity_parts], ensure_ascii=False, separators=(',', ':'))
        require(row[kind + '_id'] == prefix + hashlib.sha256(value.encode()).hexdigest(), 'Directory identifier disagrees with original source identity')
    pcolumn = 'price_unit' if source != 'snapshot' else ''
    acolumn = 'arrivals_unit' if source == 'old' else 'arrival_units' if source == 'new' else ''
    require(row['price_unit_original'] == raw.get(pcolumn, '') and row['arrival_unit_original'] == raw.get(acolumn, ''), 'Original units changed')
    require((row['price_unit'] or None) == PRICE_UNITS.get(normalized(row['price_unit_original'])), 'Canonical price unit disagrees with original')
    require((row['arrival_unit'] or None) == ARRIVAL_UNITS.get(normalized(row['arrival_unit_original'])), 'Canonical arrival unit disagrees with original')
    require(row['currency'] == ('INR' if row['price_unit'] else ''), 'Currency disagrees with unit')
    original_payload = json.dumps({k: v for k, v in raw.items() if k != 'id'}, ensure_ascii=False, separators=(',', ':'))
    require(row['source_payload_sha256'] == hashlib.sha256(original_payload.encode()).hexdigest(), 'Original payload checksum mismatch')
    values = {}
    for field in ('min_price', 'max_price', 'modal_price', 'arrival_quantity'):
        column = ({'min_price': 'Min_x0020_Price', 'max_price': 'Max_x0020_Price', 'modal_price': 'Modal_x0020_Price'}.get(field, '')
                  if source == 'snapshot' else ('arrivals_tonnes' if source == 'old' else 'arrival_quantity')
                  if field == 'arrival_quantity' else field)
        require(row[field + '_original'] == raw.get(column, ''), 'Original numeric field changed')
        values[field] = fixed_decimal(row[field])
        require(values[field] == original_number(row[field + '_original']), 'Numeric value changed or fabricated')
    day = date.fromisoformat(row['date']) if row['date'] else None
    try:
        pattern = r'\d{2}/\d{2}/\d{4}' if source == 'snapshot' else r'\d{4}-\d{2}-\d{2}'
        if not re.fullmatch(pattern, row['date_original'].strip()):
            raise ValueError('Unsupported original date format')
        original_day = (datetime.strptime(row['date_original'].strip(), '%d/%m/%Y').date()
                        if source == 'snapshot' else date.fromisoformat(row['date_original'].strip()))
    except ValueError:
        original_day = None
    require(day == original_day, 'Canonical date disagrees with original')
    require(row['price_checks_passed'] in {'true', 'false'}, 'Invalid price check boolean')
    passed = row['price_checks_passed'] == 'true'
    lo, hi, modal = (values[x] for x in ('min_price', 'max_price', 'modal_price'))
    valid = (day is not None and bool(row['price_unit']) and all(n is not None for n in (lo, hi, modal))
             and lo > 0 and lo <= modal <= hi)
    require(not passed or valid, 'Observation claims valid prices but fails independent checks')
    flags = sorted(set(filter(None, row['quality_flags'].split(';'))))
    if not row['price_unit']:
        flags = sorted(set(flags + ['import_unknown_price_unit']))
    variety_id = 'var_' + hashed([row['commodity_id'], row['variety_key']])
    record_key = hashed([source, row['market_id'], row['commodity_id'], row['variety_key'],
                         row['date'] or row['date_original'], row['grade_key'], row['origin_key'],
                         row['price_unit'] or normalized(row['price_unit_original'])])
    stable_record = {k: v for k, v in row.items() if k not in LINEAGE_FIELDS}
    version_hash = hashed(dict(standardized=stable_record, raw={k: v for k, v in raw.items() if k != 'id'}))
    oid = hashed([record_key, version_hash])
    observation = dict(id=oid, record_key=record_key, version_hash=version_hash, source_id=source,
                       market_id=row['market_id'], commodity_id=row['commodity_id'], variety_id=variety_id,
                       price_date=day, grade_key=row['grade_key'], origin_key=row['origin_key'],
                       price_unit=row['price_unit'] or None, arrival_unit=row['arrival_unit'] or None,
                       **values, price_checks_passed=passed, quality_flags=flags,
                       standardized_record=stable_record, first_import_run_id=run_id)
    membership = dict(run_id=run_id, source_id=source, source_record_number=number, observation_id=oid,
                      source_observation_id=row['observation_id'], source_record_id=row['source_record_id'],
                      source_file_sha256=row['source_file_sha256'], source_payload_sha256=row['source_payload_sha256'],
                      raw_record=raw, duplicate_in_run=False, conflicting_in_run=False)
    return observation, membership, (variety_id, row['commodity_id'], row['variety_key'], row['variety_original'])


def flush_batch(db, observations, memberships):
    by_id = {r['id']: r for r in observations}
    ids, existing = list(by_id), set()
    for start in range(0, len(ids), 400):
        existing.update(db.scalars(select(PriceObservation.id).where(PriceObservation.id.in_(ids[start:start + 400]))))
    new = [v for k, v in by_id.items() if k not in existing]
    if new:
        db.execute(insert(PriceObservation), new)
    db.execute(insert(ImportRunObservation), memberships)
    return len(new), len(memberships) - len(new)


def duplicate_checks(db, run_id):
    grouped = (select(ImportRunObservation.observation_id.label('oid'), func.count().label('n'))
               .where(ImportRunObservation.run_id == run_id).group_by(ImportRunObservation.observation_id)
               .having(func.count() > 1).subquery())
    groups, excess = db.execute(select(func.count(), func.coalesce(func.sum(grouped.c.n - 1), 0))).one()
    if groups:
        db.execute(update(ImportRunObservation).where(ImportRunObservation.run_id == run_id,
                   ImportRunObservation.observation_id.in_(select(grouped.c.oid))).values(duplicate_in_run=True))
    conflicts = (select(PriceObservation.record_key).join(ImportRunObservation, ImportRunObservation.observation_id == PriceObservation.id)
                 .where(ImportRunObservation.run_id == run_id).group_by(PriceObservation.record_key)
                 .having(func.count(func.distinct(PriceObservation.id)) > 1))
    keys = conflicts.subquery()
    count = db.scalar(select(func.count()).select_from(keys))
    conflict_ids = select(PriceObservation.id).where(PriceObservation.record_key.in_(select(keys.c.record_key)))
    if count:
        db.execute(update(ImportRunObservation).where(ImportRunObservation.run_id == run_id,
                   ImportRunObservation.observation_id.in_(conflict_ids)).values(conflicting_in_run=True))
    # PostgreSQL SUM(bigint) returns NUMERIC (Decimal in psycopg). These
    # counts must be JSON serializable for both run statistics and CLI output.
    return dict(duplicate_groups=int(groups), duplicate_excess_rows=int(excess),
                conflicting_record_keys=int(count))


def import_bundle(factory, directory, batch_size=1000, progress=None):
    require(1 <= batch_size <= 5000, 'Batch size must be 1..5000')
    root = Path(directory).resolve()
    manifest_path = root / 'manifest.json'
    fingerprint = file_hash(manifest_path) if manifest_path.is_file() else hashed(str(root))
    with factory.begin() as db:
        run = MarketImportRun(bundle_hash=fingerprint)
        db.add(run)
        db.flush()
        run_id = run.id
    try:
        manifest = json.loads(manifest_path.read_text(encoding='utf-8'))
        with factory.begin() as db:
            db.get(MarketImportRun, run_id).manifest = manifest
        require(manifest['pipeline_version'] == '1', 'Unsupported standardization version')
        verify_files(root, manifest, fingerprint)
        sources = {s['source_id']: s for s in manifest['sources']}
        require(len(sources) == len(manifest['sources']) and set(sources) == {'old', 'new', 'snapshot'}, 'Unexpected source set')
        counts, units, states = Counter(), Counter(), Counter()
        with factory.begin() as db:
            # Serialize imports to avoid check/insert races, including concurrent copies
            # of the same bundle. Existing API traffic uses unrelated tables.
            if db.bind.dialect.name == 'postgresql':
                db.execute(text('SELECT pg_advisory_xact_lock(739118422)'))
            elif db.bind.dialect.name == 'sqlite':
                db.execute(text('BEGIN IMMEDIATE'))
            else:
                raise ValueError('Unsupported importer database')
            run = db.get(MarketImportRun, run_id)
            run.manifest = manifest
            previous = db.scalar(select(MarketImportRun.id).where(MarketImportRun.bundle_hash == fingerprint,
                                 MarketImportRun.status == 'completed').order_by(MarketImportRun.id).limit(1))
            if previous is not None:
                run.status, run.previous_run_id, run.finished_at = 'skipped', previous, utcnow()
                return dict(run_id=run_id, status='skipped', previous_run_id=previous)
            snapshots, lookup = references(db, root, run_id, sources)
            run.directory_snapshot = snapshots
            varieties = {v.id: v for v in db.scalars(select(Variety))}
            observations, memberships, inserted, reused = [], [], 0, 0
            for row, lineage in zip_longest(rows(root / 'price_observations.csv.gz'), rows(root / 'source_rows.csv.gz')):
                require(row is not None and lineage is not None, 'Observation/lineage record counts differ')
                observation, membership, variety = prepared(row, lineage, sources, lookup, run_id)
                vid, commodity, name_key, name = variety
                if vid not in varieties:
                    v = Variety(id=vid, commodity_id=commodity, name_key=name_key, names=[name])
                    db.add(v)
                    varieties[vid] = v
                elif name not in varieties[vid].names:
                    varieties[vid].names = sorted(varieties[vid].names + [name])
                observations.append(observation)
                memberships.append(membership)
                counts[row['source_id']] += 1
                units[row['price_unit'] or '(unknown)'] += 1
                states[str(observation['price_checks_passed']).lower()] += 1
                if len(observations) == batch_size:
                    db.flush()
                    added, kept = flush_batch(db, observations, memberships)
                    inserted, reused = inserted + added, reused + kept
                    observations.clear()
                    memberships.clear()
                    if progress is not None:
                        progress(inserted + reused)
            if observations:
                db.flush()
                added, kept = flush_batch(db, observations, memberships)
                inserted, reused = inserted + added, reused + kept
            require(dict(counts) == manifest['validation']['output_rows_by_source'], 'Manifest source reconciliation failed')
            require(dict(states) == manifest['validation']['price_checks_passed'], 'Price-check reconciliation failed')
            require(all(counts[s] == sources[s]['karnataka_records'] for s in sources), 'Source extraction reconciliation failed')
            if db.bind.dialect.name == 'postgresql':
                # A first bulk import can leave empty-table statistics in place.
                # Refresh them before joins/grouping, otherwise PostgreSQL may
                # repeatedly scan the entire run in a nested loop.
                db.execute(text('ANALYZE price_observations'))
                db.execute(text('ANALYZE market_import_rows'))
            total = db.scalar(select(func.count()).select_from(ImportRunObservation).where(ImportRunObservation.run_id == run_id))
            require(total == sum(counts.values()) == inserted + reused, 'Database row reconciliation failed')
            stats = dict(sources=dict(counts), price_units=dict(units), price_checks=dict(states), **duplicate_checks(db, run_id))
            verify_files(root, manifest, fingerprint)
            run.status, run.finished_at = 'completed', utcnow()
            run.rows_seen, run.inserted_versions, run.reused_versions = total, inserted, reused
            run.statistics = stats
            # Publish winners and coverage in the same commit as the successful
            # import. A refresh failure rolls back history and derived changes.
            from .market_read_model import refresh_completed_run
            db.flush()
            refresh_completed_run(db.connection(), run_id)
        return dict(run_id=run_id, status='completed', rows=total, inserted_versions=inserted, reused_versions=reused, **stats)
    except Exception as exc:
        # A commit can succeed before its acknowledgement raises an error. Resolve
        # that outcome from a fresh transaction instead of unpublishing a committed
        # run while its maintained winners/history are already visible.
        with factory.begin() as db:
            run = db.get(MarketImportRun, run_id)
            if run.status == 'completed':
                return dict(run_id=run.id, status='completed', rows=run.rows_seen,
                            inserted_versions=run.inserted_versions, reused_versions=run.reused_versions,
                            **run.statistics)
            if run.status == 'skipped':
                return dict(run_id=run.id, status='skipped', previous_run_id=run.previous_run_id)
            # An uncommitted data transaction rolled back; retain its failed attempt.
            run.status, run.finished_at, run.error_type = 'failed', utcnow(), type(exc).__name__
            if isinstance(exc, (ValueError, KeyError, OSError)):
                run.error_message = str(exc)[:300]
        raise


def latest_observations(*identity_conditions):
    """Latest successful appearance per source-scoped key; preserve ambiguous ties."""
    latest = (select(ImportRunObservation.observation_id,
                     func.dense_rank().over(partition_by=PriceObservation.record_key,
                         order_by=(MarketImportRun.finished_at.desc(), MarketImportRun.id.desc())).label('position'))
              .join(ImportRunObservation, ImportRunObservation.observation_id == PriceObservation.id)
              .join(MarketImportRun, MarketImportRun.id == ImportRunObservation.run_id)
              .where(MarketImportRun.status == 'completed', *identity_conditions)
              .select_from(PriceObservation).subquery())
    return select(PriceObservation).where(PriceObservation.id.in_(
        select(latest.c.observation_id).where(latest.c.position == 1)))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('bundle', type=Path)
    parser.add_argument('--batch-size', type=int, default=1000)
    args = parser.parse_args()
    try:
        print(json.dumps(import_bundle(SessionLocal, args.bundle, args.batch_size), indent=2))
    except Exception as exc:
        reason = str(exc) if isinstance(exc, (ValueError, KeyError, OSError)) else type(exc).__name__
        parser.exit(1, f'Import failed: {reason}. No partial data was committed; inspect market_import_runs for the attempt.\n')


if __name__ == '__main__':
    main()

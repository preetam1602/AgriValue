"""Collect official Karnataka prices once or run the durable daily IST worker."""
import argparse
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import tempfile
import threading
import uuid

import httpx
from sqlalchemy import func, select, text

from .clock import utcnow
from .db import SessionLocal
from .import_market_data import (PRICE_UNITS, duplicate_checks, fixed_decimal,
                                 flush_batch, hashed, insert_dialect, normalized, original_number)
from .market_models import (Commodity, ImportRunObservation, Market, MarketCollectionRun, MarketCollectionState,
                            MarketImportRun, PriceObservation, Variety)
from .market_source import CATALOG, ENDPOINT, PROVIDER, RESOURCE_ID, CollectionError, CollectorSettings, OGDClient

IST = timezone(timedelta(hours=5, minutes=30))


def next_daily(now, config):
    local = now.replace(tzinfo=timezone.utc).astimezone(IST)
    target = local.replace(hour=config.collect_hour_ist, minute=config.collect_minute_ist, second=0, microsecond=0)
    if target <= local:
        target += timedelta(days=1)
    return target.astimezone(timezone.utc).replace(tzinfo=None)


def lock(db, key):
    if db.bind.dialect.name == 'postgresql':
        db.execute(text('SELECT pg_advisory_xact_lock(:key)'), {'key': key})
    elif db.bind.dialect.name == 'sqlite':
        db.execute(text('BEGIN IMMEDIATE'))
    else:
        raise CollectionError('unsupported_database')


def state_row(db):
    state = db.get(MarketCollectionState, PROVIDER)
    if state is None:
        state = MarketCollectionState(provider=PROVIDER)
        db.add(state)
    return state


def convert(record, snapshot_hash, number, run_id):
    """Source namespace stays distinct from unverified offline snapshot identities."""
    string = lambda field: '' if record.get(field) is None else str(record[field])
    def key(field):
        value = normalized(string(field))
        return '' if value in {'', 'na', 'n/a', 'nan', 'null', 'none'} else value
    mid = 'mkt_' + hashed([PROVIDER, key('state'), key('district'), key('market')])
    cid = 'cmd_' + hashed([PROVIDER, key('commodity')])
    vid = 'var_' + hashed([cid, key('variety')])
    flags = {'arrival_not_supplied', 'coordinates_not_supplied'}
    raw_date = string('arrival_date')
    try:
        day = datetime.strptime(raw_date, '%d/%m/%Y').date()
    except ValueError:
        day = None
        flags.add('invalid_date')
    unit = PRICE_UNITS.get(key('price_unit'))
    if unit is None:
        flags.add('unknown_price_unit')
    if not key('grade'):
        flags.add('missing_grade')
    if any(not key(field) for field in ('district', 'market', 'commodity', 'variety')):
        flags.add('missing_identity')
    values = {}
    for field in ('min_price', 'max_price', 'modal_price'):
        n = original_number(string(field))
        values[field] = fixed_decimal(format(n, 'f')) if n is not None else None
        if n is None:
            flags.add('missing_or_invalid_price:' + field)
        elif n <= 0:
            flags.add('nonpositive_price:' + field)
    lo, hi, modal = (values[k] for k in ('min_price', 'max_price', 'modal_price'))
    if ((lo is not None and hi is not None and lo > hi) or
        (lo is not None and modal is not None and lo > modal) or
        (hi is not None and modal is not None and modal > hi)):
        flags.add('price_order_violation')
    blocked = any(f not in {'arrival_not_supplied', 'coordinates_not_supplied', 'missing_grade'} for f in flags)
    standardized = dict(source_id=PROVIDER, market_id=mid, commodity_id=cid, variety_key=key('variety'),
                        date=day.isoformat() if day else '', date_original=raw_date,
                        price_unit=unit or '', price_unit_original=string('price_unit'),
                        arrival_unit='', arrival_quantity='', currency='INR' if unit else '',
                        state_original=string('state'), district_original=string('district'),
                        market_name_original=string('market'), commodity_name_original=string('commodity'),
                        variety_original=string('variety'), grade_original=string('grade'),
                        grade_key=key('grade'), origin_key='', quality_flags=';'.join(sorted(flags)),
                        price_checks_passed='false' if blocked else 'true')
    for field, value in values.items():
        standardized[field] = format(value, 'f') if value is not None else ''
        standardized[field + '_original'] = string(field)
    record_key = hashed([PROVIDER, mid, cid, key('variety'), standardized['date'] or raw_date,
                         key('grade'), '', unit or key('price_unit')])
    payload = {k: v for k, v in record.items() if k != 'id'}
    version = hashed(dict(standardized=standardized, raw=payload))
    oid = hashed([record_key, version])
    observation = dict(id=oid, record_key=record_key, version_hash=version, source_id=PROVIDER,
                       market_id=mid, commodity_id=cid, variety_id=vid, price_date=day,
                       grade_key=key('grade'), origin_key='', price_unit=unit, arrival_unit=None,
                       arrival_quantity=None, **values, price_checks_passed=not blocked,
                       quality_flags=sorted(flags), standardized_record=standardized, first_import_run_id=run_id)
    member = dict(run_id=run_id, source_id=PROVIDER, source_record_number=number,
                  observation_id=oid, source_observation_id='obs_' + hashed([PROVIDER, snapshot_hash, number]),
                  source_record_id=string('id'), source_file_sha256=snapshot_hash, source_payload_sha256=hashed(payload),
                  raw_record=record, duplicate_in_run=False, conflicting_in_run=False)
    return observation, member, (mid, cid, vid)


def ingest(factory, path, digest, collection_id, run_id, token, stats, collected_at):
    with factory.begin() as db:
        # Same order for both collectors; bundle imports take only the first lock.
        lock(db, 739118422)
        if db.bind.dialect.name == 'postgresql':
            db.execute(text('SELECT pg_advisory_xact_lock(739118423)'))
        state = state_row(db)
        if state.lease_token != token or state.lease_expires_at <= utcnow():
            raise CollectionError('collection_lease_expired')
        run, log = db.get(MarketImportRun, run_id), db.get(MarketCollectionRun, collection_id)
        fingerprint = hashed([PROVIDER, RESOURCE_ID, digest])
        run.bundle_hash = fingerprint
        run.manifest = dict(provider=PROVIDER, publisher='Ministry of Agriculture and Farmers Welfare / DMI',
                            resource_id=RESOURCE_ID, endpoint=ENDPOINT, catalog=CATALOG, snapshot_sha256=digest,
                            collected_at=collected_at.isoformat(), expected_records=stats.expected_total,
                            pages=stats.page_log, unit_policy='row unit only; omitted units remain unknown')
        previous = db.scalar(select(MarketImportRun.id).where(MarketImportRun.bundle_hash == fingerprint,
                             MarketImportRun.status == 'completed').limit(1))
        if previous is not None:
            run.status, run.previous_run_id = 'skipped', previous
            log.status = 'skipped'
            old_log = db.scalar(select(MarketCollectionRun).where(MarketCollectionRun.import_run_id == previous))
            log.reporting_date_min, log.reporting_date_max = old_log.reporting_date_min, old_log.reporting_date_max
        else:
            markets, commodities, varieties = {}, {}, {}
            observations, members = [], []
            inserted, reused, count, first, last = 0, 0, 0, None, None
            with path.open(encoding='utf-8') as f:
                for number, line in enumerate(f, 2):
                    raw = json.loads(line)
                    obs, member, (mid, cid, vid) = convert(raw, digest, number, run_id)
                    for model, ident, name_field, cache in [(Market, mid, 'market', markets), (Commodity, cid, 'commodity', commodities)]:
                        if ident not in cache:
                            names = [str(raw[name_field])]
                            details = dict(source_id=PROVIDER, name_original=raw[name_field],
                                           district_original=raw.get('district'), endpoint=ENDPOINT)
                            stmt = insert_dialect(db, model).values(id=ident, source_id=PROVIDER, names=names,
                                                                    details=details, last_import_run_id=run_id)
                            db.execute(stmt.on_conflict_do_update(index_elements=['id'], set_=dict(
                                names=names, details=details, last_import_run_id=run_id)))
                            cache[ident] = details
                    if vid not in varieties:
                        existing = db.get(Variety, vid)
                        name = str(raw['variety'])
                        if existing is None:
                            db.add(Variety(id=vid, commodity_id=cid, name_key=obs['standardized_record']['variety_key'], names=[name]))
                        elif name not in existing.names:
                            existing.names = sorted(existing.names + [name])
                        varieties[vid] = True
                    day = obs['price_date']
                    if day:
                        first, last = min(first, day) if first else day, max(last, day) if last else day
                    observations.append(obs)
                    members.append(member)
                    count += 1
                    if len(observations) >= 500:
                        db.flush()
                        added, kept = flush_batch(db, observations, members)
                        inserted, reused = inserted + added, reused + kept
                        observations.clear()
                        members.clear()
            if observations:
                db.flush()
                added, kept = flush_batch(db, observations, members)
                inserted, reused = inserted + added, reused + kept
            stored = db.scalar(select(func.count()).select_from(ImportRunObservation).where(ImportRunObservation.run_id == run_id))
            if count != stored or count != stats.rows_fetched or count != stats.expected_total or count != inserted + reused or first is None:
                raise CollectionError('record_reconciliation_failed')
            run.rows_seen, run.inserted_versions, run.reused_versions = count, inserted, reused
            run.statistics = dict(**duplicate_checks(db, run_id), records=count)
            run.directory_snapshot = dict(markets=markets, commodities=commodities)
            run.status, log.status = 'completed', 'completed'
            log.reporting_date_min, log.reporting_date_max = first, last
        run.finished_at = log.finished_at = utcnow()
        log.collected_at = collected_at
        state.last_successful_run_id, state.lease_token, state.lease_expires_at = collection_id, None, None
        state.retry_not_before = None
        if run.status == 'completed':
            from .market_read_model import refresh_completed_run
            db.flush()
            refresh_completed_run(db.connection(), run_id)
        return dict(collection_run_id=collection_id, import_run_id=run_id, status=log.status)


def collect_once(factory=SessionLocal, config=None, client=None, sleep=None, monotonic=None):
    cfg = config or CollectorSettings()
    token, now = uuid.uuid4().hex, utcnow()
    with factory.begin() as db:
        lock(db, 739118423)
        state = state_row(db)
        log = MarketCollectionRun(provider=PROVIDER)
        db.add(log)
        busy = state.lease_expires_at and state.lease_expires_at > now
        cooldown = state.retry_not_before and state.retry_not_before > now
        if busy or cooldown:
            log.status, log.finished_at = 'skipped', now
            log.error_code = 'collection_already_running' if busy else 'retry_cooldown_active'
            db.flush()
            return dict(collection_run_id=log.id, status='skipped', error_code=log.error_code)
        state.lease_token = token
        state.lease_expires_at = now + timedelta(seconds=cfg.max_run_seconds + 2 * cfg.timeout_seconds)
        state.next_due_at = next_daily(now, cfg)
        run = MarketImportRun(bundle_hash=hashed(['pending', token]))
        db.add(run)
        db.flush()
        log.import_run_id = run.id
        db.flush()
        collection_id, run_id = log.id, run.id

    def progress(stats):
        with factory.begin() as db:
            log = db.get(MarketCollectionRun, collection_id)
            log.requests, log.retries, log.pages = stats.requests, stats.retries, stats.pages
            log.rows_fetched, log.expected_total, log.page_log = stats.rows_fetched, stats.expected_total, list(stats.page_log)

    source, own_client = None, client is None
    try:
        if not cfg.api_key or not cfg.api_key.get_secret_value().strip():
            raise CollectionError('missing_api_key')
        client = client or httpx.Client(follow_redirects=False)
        kwargs = dict(progress=progress)
        if sleep is not None:
            kwargs['sleep'] = sleep
        if monotonic is not None:
            kwargs['monotonic'] = monotonic
        source = OGDClient(client, cfg, **kwargs)
        with tempfile.TemporaryDirectory(prefix='agrivalue-ogd-') as temp:
            path = Path(temp) / 'snapshot.jsonl'
            with path.open('w', encoding='utf-8', newline='\n') as out:
                digest = source.fetch(out)
            return ingest(factory, path, digest, collection_id, run_id, token, source.stats, utcnow())
    except Exception as exc:
        code = exc.code if isinstance(exc, CollectionError) else 'collection_validation_or_storage_failed'
        with factory.begin() as db:
            log, run = db.get(MarketCollectionRun, collection_id), db.get(MarketImportRun, run_id)
            # Preserve an outcome committed before an acknowledgement error.
            # Downgrading it would invalidate already-published current winners.
            if run.status in {'completed', 'skipped'} and log.status == run.status:
                return dict(collection_run_id=collection_id, import_run_id=run_id, status=log.status)
            log.status, log.finished_at, log.error_code = 'failed', utcnow(), code
            run.status, run.finished_at, run.error_type, run.error_message = 'failed', utcnow(), type(exc).__name__, code
            state = db.get(MarketCollectionState, PROVIDER)
            if state.lease_token == token:
                state.lease_token, state.lease_expires_at = None, None
                if source and source.stats.retry_not_before:
                    state.retry_not_before = source.stats.retry_not_before
        return dict(collection_run_id=collection_id, import_run_id=run_id, status='failed', error_code=code)
    finally:
        if own_client and client is not None:
            client.close()


def scheduled_worker(factory, config, stop=None):
    stop = stop or threading.Event()
    with factory.begin() as db:
        lock(db, 739118423)
        state = state_row(db)
        if state.next_due_at is None:
            state.next_due_at = next_daily(utcnow(), config)
    while not stop.is_set():
        with factory() as db:
            state = db.get(MarketCollectionState, PROVIDER)
            due = max(x for x in (state.next_due_at, state.retry_not_before) if x is not None)
        delay = (due - utcnow()).total_seconds()
        if delay > 0:
            stop.wait(min(delay, 30))
            continue
        result = collect_once(factory, config)
        print(json.dumps(result), flush=True)
        # An active lease can outlive the due time after a crash. Avoid a busy loop.
        if result.get('error_code') == 'collection_already_running':
            stop.wait(30)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    group = parser.add_mutually_exclusive_group()
    group.add_argument('--once', action='store_true', help='Collect now (default)')
    group.add_argument('--schedule', action='store_true', help='Run the persistent daily IST worker')
    args = parser.parse_args()
    config = CollectorSettings()
    if args.schedule:
        try:
            scheduled_worker(SessionLocal, config)
        except KeyboardInterrupt:
            return
    else:
        result = collect_once(config=config)
        print(json.dumps(result, indent=2))
        if result['status'] == 'failed':
            raise SystemExit(1)


if __name__ == '__main__':
    main()

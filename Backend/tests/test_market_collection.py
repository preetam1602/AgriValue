from datetime import datetime, timedelta
from io import StringIO
import json
import logging

from alembic.config import Config
from alembic.migration import MigrationContext
from alembic.operations import Operations
from alembic.script import ScriptDirectory
import httpx
import pytest
from sqlalchemy import func, select

from app import collect_market_prices as collector
from app.clock import utcnow
from app.import_market_data import latest_observations
from app.market_models import (MarketCollectionRun, MarketCollectionState, MarketImportRun,
                               ImportRunObservation, PriceObservation)
from app.market_source import CollectionError, CollectorSettings, ENDPOINT, OGDClient, PROVIDER, retry_delay


KEY = 'test-only-key-not-a-real-credential'


def config(**kwargs):
    return CollectorSettings(_env_file=None, api_key=KEY, page_size=2, **kwargs)


def record(market='M', **kwargs):
    return dict(state='Karnataka', district='D', market=market, commodity='Ragi', variety='Local',
                grade='FAQ', arrival_date='21/11/2026', min_price='10', max_price='30', modal_price='20', **kwargs)


def page(records, total=None, offset=0, updated=1):
    return dict(total=total if total is not None else len(records), count=len(records), offset=offset,
                updated=updated, records=records)


class Clock:
    def __init__(self):
        self.value, self.waits = 0, []
    def sleep(self, delay):
        self.waits.append(delay)
        self.value += delay
    def monotonic(self):
        return self.value


def run(factory, handler, cfg=None):
    clock = Clock()
    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        result = collector.collect_once(factory, cfg or config(), client=client,
                                        sleep=clock.sleep, monotonic=clock.monotonic)
    return result, clock


def count(db, model):
    return db.scalar(select(func.count()).select_from(model))


def test_paginated_idempotent_collection_and_separate_dates(api, caplog):
    _, factory = api
    offsets = []
    def handler(request):
        assert str(request.url).startswith(ENDPOINT)
        assert request.url.params['api-key'] == KEY
        assert request.url.params['filters[state]'] == 'Karnataka'
        offset = int(request.url.params['offset'])
        offsets.append(offset)
        # Provider caps pages to one row despite a requested limit of two.
        return httpx.Response(200, json=page([record(str(offset))], total=3, offset=offset))
    caplog.set_level(logging.INFO)
    result, _ = run(factory, handler)
    assert result['status'] == 'completed' and offsets == [0, 1, 2]
    with factory() as db:
        log = db.get(MarketCollectionRun, result['collection_run_id'])
        assert log.requests == log.pages == log.rows_fetched == log.expected_total == 3
        assert log.reporting_date_min.isoformat() == '2026-11-21'
        assert log.collected_at is not None and log.started_at <= log.collected_at <= log.finished_at
        obs = db.scalar(select(PriceObservation))
        assert obs.price_date.isoformat() == '2026-11-21'
        assert obs.price_unit is None and not obs.price_checks_passed
        assert count(db, PriceObservation) == count(db, ImportRunObservation) == 3
        assert len(log.page_log) == 3
    repeated, _ = run(factory, handler)
    assert repeated['status'] == 'skipped'
    with factory() as db:
        assert count(db, PriceObservation) == count(db, ImportRunObservation) == 3
        state = db.get(MarketCollectionState, PROVIDER)
        assert state.last_successful_run_id == repeated['collection_run_id']
        assert state.next_due_at > utcnow()
        assert KEY not in json.dumps(db.get(MarketImportRun, result['import_run_id']).manifest)
    assert KEY not in caplog.text and KEY not in repr(config())


def test_retries_rate_limit_timeout_and_retry_after(api):
    _, factory = api
    statuses = [429, 503, 'timeout', 200]
    def handler(request):
        status = statuses.pop(0)
        if status == 'timeout':
            raise httpx.ReadTimeout('transport failure could include secret=' + KEY, request=request)
        return (httpx.Response(status, headers={'Retry-After': '7'}) if status == 429 else
                httpx.Response(status, json=page([record()])))
    result, clock = run(factory, handler)
    assert result['status'] == 'completed'
    assert clock.waits[0] >= 7
    with factory() as db:
        log = db.get(MarketCollectionRun, result['collection_run_id'])
        assert log.requests == 4 and log.retries == 3
        assert KEY not in str(log.page_log)


@pytest.mark.parametrize('failure', ['auth', 'empty', 'changed_total', 'changed_marker', 'repeated', 'wrong_state', 'missing_page', 'bad_json', 'schema', 'budget', 'precision'])
def test_failed_collection_retains_last_successful_data(api, failure):
    _, factory = api
    initial, _ = run(factory, lambda r: httpx.Response(200, json=page([record()])))
    def handler(request):
        offset = int(request.url.params['offset'])
        if failure == 'auth':
            return httpx.Response(403, text='secret echo=' + KEY)
        if failure == 'bad_json':
            return httpx.Response(200, text='not JSON ' + KEY)
        if failure == 'empty':
            return httpx.Response(200, json=page([]))
        if failure == 'wrong_state':
            row = record()
            row['state'] = 'Kerala'
            return httpx.Response(200, json=page([row]))
        if failure == 'schema':
            return httpx.Response(200, json=page([{'state': 'Karnataka'}]))
        if failure == 'precision':
            row = record()
            row['min_price'] = '10.000000001'
            return httpx.Response(200, json=page([row]))
        if failure == 'missing_page' and offset:
            return httpx.Response(200, json=page([], total=2, offset=offset))
        total = 3 if failure == 'changed_total' and offset else 2
        marker = 2 if failure == 'changed_marker' and offset else 1
        return httpx.Response(200, json=page([record('same' if failure == 'repeated' else str(offset))], total=total, offset=offset, updated=marker))
    cfg = config(max_requests=1) if failure == 'budget' else config()
    result, _ = run(factory, handler, cfg)
    assert result['status'] == 'failed'
    with factory() as db:
        assert count(db, PriceObservation) == count(db, ImportRunObservation) == 1
        assert len(list(db.scalars(latest_observations()))) == 1
        assert db.get(MarketCollectionState, PROVIDER).last_successful_run_id == initial['collection_run_id']
        log = db.get(MarketCollectionRun, result['collection_run_id'])
        attempt = db.get(MarketImportRun, result['import_run_id'])
        assert log.status == attempt.status == 'failed'
        assert KEY not in json.dumps(attempt.manifest) + str(log.error_code) + str(attempt.error_message)


def test_correction_preserves_versions_and_row_units(api):
    _, factory = api
    first = record(price_unit='Rs./Quintal')
    run(factory, lambda r: httpx.Response(200, json=page([first])))
    changed = first | {'modal_price': '22'}
    result, _ = run(factory, lambda r: httpx.Response(200, json=page([changed])))
    assert result['status'] == 'completed'
    with factory() as db:
        values = list(db.scalars(select(PriceObservation)))
        assert len(values) == 2 and all(v.price_unit == 'INR/quintal' for v in values)
        assert all(v.price_checks_passed for v in values)
        assert next(db.scalars(latest_observations())).modal_price == 22


def test_long_retry_after_persists_cooldown_without_early_retry(api):
    _, factory = api
    calls = []
    def handler(request):
        calls.append(request)
        return httpx.Response(429, headers={'Retry-After': '3600'})
    result, clock = run(factory, handler)
    assert result['status'] == 'failed' and result['error_code'] == 'retry_deferred'
    assert not clock.waits and len(calls) == 1
    result, _ = run(factory, handler)
    assert result['error_code'] == 'retry_cooldown_active' and len(calls) == 1
    with factory() as db:
        assert db.get(MarketCollectionState, PROVIDER).retry_not_before > utcnow()


def test_missing_credentials_and_active_lease_do_not_request(api):
    _, factory = api
    def forbidden(request):
        raise AssertionError('No HTTP request should happen')
    result, _ = run(factory, forbidden, CollectorSettings(_env_file=None, api_key=None))
    assert result['error_code'] == 'missing_api_key'
    with factory.begin() as db:
        state = db.get(MarketCollectionState, PROVIDER)
        state.lease_token, state.lease_expires_at = 'other-worker', utcnow() + timedelta(minutes=5)
    result, _ = run(factory, forbidden)
    assert result['error_code'] == 'collection_already_running'


def test_schedule_timezone_and_retry_dates():
    cfg = config()
    now = datetime(2026, 11, 24, 14, 0)  # 19:30 IST
    assert collector.next_daily(now, cfg) == datetime(2026, 11, 24, 15, 0)
    assert collector.next_daily(datetime(2026, 11, 24, 15, 0), cfg) == datetime(2026, 11, 25, 15, 0)
    assert retry_delay('Tue, 24 Nov 2026 14:01:00 GMT', now) == 60
    assert retry_delay('invalid', now) is None


def test_collection_migration_postgresql_compile():
    output = StringIO()
    context = MigrationContext.configure(dialect_name='postgresql', opts={'as_sql': True, 'output_buffer': output})
    migration = ScriptDirectory.from_config(Config('alembic.ini')).get_revision('0003')
    with Operations.context(context):
        migration.module.upgrade()
        migration.module.downgrade()
    assert output.getvalue().count('CREATE TABLE ') == 2


@pytest.mark.parametrize('budget', ['records', 'runtime', 'rate_without_header'])
def test_additional_request_budgets(api, budget):
    _, factory = api
    if budget == 'records':
        cfg = config(max_records=1)
        handler = lambda r: httpx.Response(200, json=page([record('one'), record('two')]))
        code = 'record_budget_exceeded'
    elif budget == 'runtime':
        cfg = config(max_run_seconds=30)
        handler = lambda r: httpx.Response(429, headers={'Retry-After': '60'})
        code = 'run_time_budget_exceeded'
    else:
        cfg = config(max_attempts=2)
        handler = lambda r: httpx.Response(429)
        code = 'rate_limited'
    result, _ = run(factory, handler, cfg)
    assert result['status'] == 'failed' and result['error_code'] == code
    with factory() as db:
        assert count(db, PriceObservation) == 0
        if budget == 'rate_without_header':
            assert db.get(MarketCollectionState, PROVIDER).retry_not_before > utcnow()


def test_schedule_persists_due_time_and_recovers_expired_lease(api, monkeypatch):
    _, factory = api
    cfg = config()
    now = datetime(2026, 11, 24, 14, 0)
    monkeypatch.setattr(collector, 'utcnow', lambda: now)
    class Stop:
        flag = False
        def is_set(self):
            return self.flag
        def wait(self, delay):
            assert 0 < delay <= 30
            self.flag = True
    collector.scheduled_worker(factory, cfg, Stop())
    with factory() as db:
        due = db.get(MarketCollectionState, PROVIDER).next_due_at
        assert due == datetime(2026, 11, 24, 15, 0)
    stop, calls = Stop(), []
    monkeypatch.setattr(collector, 'utcnow', lambda: due + timedelta(seconds=1))
    def collect(factory_arg, config_arg):
        calls.append((factory_arg, config_arg))
        stop.flag = True
        return dict(status='completed')
    real_collect = collector.collect_once
    monkeypatch.setattr(collector, 'collect_once', collect)
    collector.scheduled_worker(factory, cfg, stop)
    assert len(calls) == 1
    monkeypatch.setattr(collector, 'collect_once', real_collect)
    monkeypatch.setattr(collector, 'utcnow', utcnow)
    with factory.begin() as db:
        state = db.get(MarketCollectionState, PROVIDER)
        state.lease_token, state.lease_expires_at = 'crashed-worker', utcnow() - timedelta(seconds=1)
    result, _ = run(factory, lambda r: httpx.Response(200, json=page([record()])))
    assert result['status'] == 'completed'


def test_json_decimal_token_precision_is_not_lost():
    clock = Clock()
    payload = json.dumps(page([record()])).replace('"min_price": "10"', '"min_price": 12345678901234.12345678')
    with httpx.Client(transport=httpx.MockTransport(lambda r: httpx.Response(200, text=payload))) as client:
        source = OGDClient(client, config(), sleep=clock.sleep, monotonic=clock.monotonic)
        output = StringIO()
        source.fetch(output)
    assert json.loads(output.getvalue())['min_price'] == '12345678901234.12345678'

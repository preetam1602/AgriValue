"""Query acceptance checks use actual importer/pipeline and original source rows."""
from decimal import Decimal
from datetime import datetime

import pytest

from sqlalchemy import func, select

from app.import_market_data import import_bundle
from app.market_models import ImportRunObservation, MarketImportRun, PriceObservation
from app.market_queries import current_records, directory_availability, market_coordinates, market_distance
from app.market_read_model import rebuild_on_connection
from test_market_import import bundle, source_row

PREFIX = '/api/v1/market-data'


def test_nearby_markets_use_imported_coordinates_and_filter_before_pagination(api, tmp_path):
    client, factory = api
    records = [source_row('old', market_code=code, market_center=name, id=code,
                          latitude=lat, longitude=lon) for code, name, lat, lon in [
        ('001', 'At location', '12', '77'), ('002', 'Nearby', '12.02', '77'),
        ('003', 'Outside five km', '12.06', '77'), ('004', 'Unknown location', '', '')]]
    import_bundle(factory, bundle(tmp_path / 'nearby', records))
    params = dict(latitude=12, longitude=77, radius_km=5, source_id='old', limit=1)
    first = get(client, '/markets', **params)
    assert first['total_markets'] == 4
    assert first['markets_with_coordinates'] == 3 and first['markets_without_coordinates'] == 1
    assert first['items'][0]['names'] == ['At location']
    assert first['items'][0]['distance_km'] == 0 and first['has_more']
    second = get(client, '/markets', **params, offset=1)
    assert second['items'][0]['names'] == ['Nearby']
    assert 2 < second['items'][0]['distance_km'] < 3 and not second['has_more']
    wider = get(client, '/markets', **dict(params, radius_km=10, limit=100))
    assert len(wider['items']) == 3
    # Exact boundary is inclusive; no rounding before filtering.
    boundary = get(client, '/markets', **dict(params, radius_km=second['items'][0]['distance_km'], limit=100))
    assert len(boundary['items']) == 2
    assert len(get(client, '/markets', source_id='old')['items']) == 4
    assert get(client, '/markets', latitude=0, longitude=0)['items'] == []
    assert get(client, '/markets', **dict(params, district='Not present'))['total_markets'] == 0


@pytest.mark.parametrize('params', [
    {'latitude': 12}, {'longitude': 77}, {'radius_km': 5},
    {'latitude': 91, 'longitude': 77}, {'latitude': 12, 'longitude': 181},
    {'latitude': 'nan', 'longitude': 77}, {'latitude': 12, 'longitude': 'inf'},
] + [{'latitude': 12, 'longitude': 77, 'radius_km': radius} for radius in [0, -1, 51, 'nan', 'inf']])
def test_nearby_markets_reject_invalid_coordinates(api, params):
    client, _ = api
    assert client.get(PREFIX + '/markets', params=params).status_code == 400


@pytest.mark.parametrize('details, expected', [
    ({'coordinates_json': '[["12", "77"], ["", ""], ["12.0", "77.0"]]'}, (12, 77)),
    ({'latitude': '12', 'longitude': '77'}, (12, 77)),
    ({'coordinates_json': '[["12", "77"], ["13", "77"]]'}, None),
    ({'coordinates_json': '[["nan", "77"], ["91", "77"]]'}, None),
    ({'coordinates_json': '{}'}, None), ({'coordinates_json': 'broken'}, None),
    ({'coordinates_json': '[[true, 77], [null, 77]]'}, None), ({}, None),
])
def test_market_coordinate_formats_and_ambiguity(details, expected):
    assert market_coordinates(details) == expected
    if expected:
        assert market_distance(details, *expected) == 0


@pytest.fixture(autouse=True)
def query_clock(monkeypatch):
    monkeypatch.setattr('app.market_queries.utcnow', lambda: datetime(2026, 11, 25, 12))


def get(client, path, **params):
    response = client.get(PREFIX + path, params=params)
    assert response.status_code == 200, response.text
    return response.json()


def selection(item):
    return {key: item[key] for key in ('market_id', 'crop_id', 'variety_id', 'grade', 'unit')}


def test_directory_and_source_verified_latest_history(api, tmp_path):
    client, factory = api
    out = bundle(tmp_path / 'data', [source_row('old', grade='FAQ', origin='', report_date='2026-11-20'),
                                   source_row('old', grade='FAQ', origin='', id='2')],
                 new=[source_row('new', market_center_name='Separate')],
                 snapshot=[source_row('snapshot', Market='Separate snapshot')])
    import_bundle(factory, out)
    markets = get(client, '/markets', district=' d ', source_id='old')['items']
    assert len(markets) == 1
    assert markets[0]['latest_reporting_date'] == '2026-11-21'
    crops = get(client, '/crops', market_id=markets[0]['id'])['items']
    varieties = get(client, '/varieties', crop_id=crops[0]['id'], market_id=markets[0]['id'])['items']
    assert varieties[0]['crop_id'] == crops[0]['id']
    latest = get(client, '/prices/latest', market_id=markets[0]['id'])['items']
    assert len(latest) == 1
    item = latest[0]
    assert item['reporting_date'] == '2026-11-21'
    assert item['source_verified'] and item['comparison_eligible']
    assert Decimal(item['modal_price']) == Decimal(item['provenance'][0]['raw_record']['modal_price'])
    history = get(client, '/prices/history', **selection(item))['items']
    assert [r['reporting_date'] for r in history] == ['2026-11-21', '2026-11-20']
    assert len(get(client, '/prices/history', **selection(item), start_date='2026-11-21')['items']) == 1
    assert client.get(PREFIX + '/prices/history', params=dict(selection(item), start_date='2026-11-22',
                                                            end_date='2026-11-21')).status_code == 400
    assert get(client, '/crops', market_id='missing')['items'] == []
    assert get(client, '/prices/latest', district='Elsewhere')['items'] == []


def test_comparison_isolates_crop_variety_grade_unit_origin_and_source(api, tmp_path):
    client, factory = api
    records = [source_row('old', grade='FAQ', origin='', market_code='001'),
               source_row('old', grade='FAQ', origin='', market_code='002', market_center='Other', id='2'),
               source_row('old', grade='B', origin='', market_code='003', id='3'),
               source_row('old', grade='FAQ', origin='', price_unit='Rs/Number', id='4'),
               source_row('old', grade='FAQ', origin='', variety='Hybrid', id='5'),
               source_row('old', grade='FAQ', origin='', commodity='Rice', id='6'),
               source_row('old', grade='FAQ', origin='Other', id='7')]
    import_bundle(factory, bundle(tmp_path / 'data', records,
        new=[source_row('new', market_center_name='Separate')],
        snapshot=[source_row('snapshot', Market='Separate snapshot')]))
    items = get(client, '/prices/latest', source_id='old')['items']
    target = next(r for r in items if r['unit'] == 'INR/quintal' and r['grade'] == 'faq'
                  and r['origin'] == '' and r['provenance'][0]['source_record_id'] == '1')
    params = selection(target)
    params.pop('market_id')
    compared = get(client, '/prices/compare', **params)
    assert len(compared['items']) == 2 and compared['excluded'] == []
    assert all(r['source_id'] == 'old' and r['unit'] == 'INR/quintal' and r['grade'] == 'faq'
               and r['variety_id'] == target['variety_id'] and r['crop_id'] == target['crop_id']
               and r['origin'] == '' for r in compared['items'])
    assert client.get(PREFIX + '/prices/compare', params=dict(params, unit='kg')).status_code == 400
    assert client.get(PREFIX + '/prices/compare', params=dict(params, grade='  ')).status_code == 400
    assert client.get(PREFIX + '/prices/compare', params={'crop_id': target['crop_id']}).status_code == 400


def test_corrections_conflicts_and_tampered_source_rows(api, tmp_path):
    client, factory = api
    import_bundle(factory, bundle(tmp_path / 'first', [source_row('old', grade='FAQ', origin='')]))
    import_bundle(factory, bundle(tmp_path / 'second', [source_row('old', grade='FAQ', origin='', modal_price='22')]))
    items = get(client, '/prices/latest', source_id='old')['items']
    assert len(items) == 1 and Decimal(items[0]['modal_price']) == Decimal('22')
    assert items[0]['source_verified']
    import_bundle(factory, bundle(tmp_path / 'third', [source_row('old', grade='FAQ', origin='', modal_price='23'),
        source_row('old', grade='FAQ', origin='', modal_price='24', id='2')]))
    items = get(client, '/prices/latest', source_id='old')['items']
    assert len(items) == 2
    assert all(r['source_verified'] and 'conflicting_in_run' in r['quality_flags']
               and not r['comparison_eligible'] for r in items)
    params = selection(items[0])
    params.pop('market_id')
    compared = get(client, '/prices/compare', **params)
    assert compared['items'] == [] and len(compared['excluded']) == 2
    with factory.begin() as db:
        link = db.scalar(select(ImportRunObservation).where(
            ImportRunObservation.observation_id == items[0]['observation_id']))
        link.raw_record = dict(link.raw_record, modal_price='999')
    tampered = next(r for r in get(client, '/prices/latest', source_id='old')['items']
                    if r['observation_id'] == items[0]['observation_id'])
    assert not tampered['source_verified']
    assert 'source_verification_failed' in tampered['quality_flags']


def test_invalid_latest_unknown_unit_staleness_and_pagination(api, tmp_path):
    client, factory = api
    import_bundle(factory, bundle(tmp_path / 'data', [
        source_row('old', grade='FAQ', origin='', report_date='2026-11-20'),
        source_row('old', grade='FAQ', origin='', modal_price='0', id='2'),
        source_row('old', grade='', origin='', report_date='2001-01-01', id='3')]))
    latest = get(client, '/prices/latest', source_id='old', stale_after_days=3650)['items']
    faq = next(r for r in latest if r['grade'] == 'faq')
    assert faq['reporting_date'] == '2026-11-21' and Decimal(faq['modal_price']) == 0
    assert not faq['comparison_eligible'] and 'price_checks_failed' in faq['quality_flags']
    stale = next(r for r in latest if r['grade'] == '')
    assert {'stale_reporting_date', 'unknown_grade'} <= set(stale['quality_flags'])
    snapshot = get(client, '/prices/latest', source_id='snapshot')['items'][0]
    assert snapshot['unit'] is None and snapshot['source_verified']
    assert 'unknown_price_unit' in snapshot['quality_flags'] and not snapshot['comparison_eligible']
    first = get(client, '/prices/latest', limit=1)
    second = get(client, '/prices/latest', limit=1, offset=1)
    assert first['has_more'] and len(first['items']) == 1
    assert first['items'][0]['observation_id'] != second['items'][0]['observation_id']
    assert client.get(PREFIX + '/markets', params={'limit': 501}).status_code == 400


def test_database_value_tampering_is_detected(api, tmp_path):
    client, factory = api
    import_bundle(factory, bundle(tmp_path / 'data'))
    with factory.begin() as db:
        row = db.scalar(select(PriceObservation).where(PriceObservation.source_id == 'old'))
        row.modal_price = Decimal('21')
    item = get(client, '/prices/latest', source_id='old')['items'][0]
    assert not item['source_verified'] and not item['comparison_eligible']


def test_queries_against_local_original_csv_records(api, tmp_path):
    """Optional integration test: read untouched vendor files, not generated outputs.

    Samples the first three Karnataka records in each locally available source.
    The tiny imported bundle is isolated from the configured application database.
    """
    import csv
    import json
    from pathlib import Path
    from datetime import date

    root = Path(__file__).resolve().parents[2]
    manifest_path = root / 'processed/karnataka/manifest.json'
    if not manifest_path.is_file():
        pytest.skip('Local dataset manifest unavailable')
    sources = json.loads(manifest_path.read_text(encoding='utf-8'))['sources']
    samples = {}
    locations = {}
    for source in sources:
        path = root / 'Datasets' / source['path']
        if not path.is_file():
            pytest.skip('Original CSV unavailable: ' + source['source_id'])
        sample = []
        with path.open(encoding='utf-8-sig', newline='') as stream:
            for number, raw in enumerate(csv.DictReader(stream), 2):
                state = raw.get('state_name', raw.get('State', ''))
                if state.strip().casefold() == 'karnataka':
                    sample.append(raw)
                    locations[json.dumps(raw, sort_keys=True)] = (source['path'], number)
                    if len(sample) == 3:
                        break
        assert len(sample) == 3
        samples[source['source_id']] = sample
    client, factory = api
    import_bundle(factory, bundle(tmp_path / 'originals', **samples))
    checked = 0
    with factory() as db:
        for source_id, originals in samples.items():
            for original in originals:
                link = next(row for row in db.scalars(select(ImportRunObservation).where(
                    ImportRunObservation.source_id == source_id)) if row.raw_record == original)
                stored = db.get(PriceObservation, link.observation_id)
                params = dict(market_id=stored.market_id, crop_id=stored.commodity_id,
                              variety_id=stored.variety_id, grade=stored.grade_key)
                # Latest can omit earlier sample dates; history must retain each one.
                if stored.price_unit:
                    params['unit'] = stored.price_unit
                    response = get(client, '/prices/history', **params)
                else:
                    response = get(client, '/prices/latest', **params)
                candidates = [r for r in response['items'] if r['observation_id'] == stored.id]
                if not candidates:  # Unknown-unit latest series may omit older samples.
                    continue
                item = candidates[0]
                assert item['source_verified']
                assert any(p['raw_record'] == original for p in item['provenance'])
                for field, snapshot_column in [('min_price', 'Min_x0020_Price'),
                    ('max_price', 'Max_x0020_Price'), ('modal_price', 'Modal_x0020_Price')]:
                    text = original[snapshot_column if source_id == 'snapshot' else field]
                    expected = None if text.strip().casefold() in {'', 'na', 'n/a', 'nan', 'null', 'none'} else Decimal(text)
                    actual = Decimal(item[field]) if item[field] is not None else None
                    assert actual == expected, locations[json.dumps(original, sort_keys=True)]
                original_date = original['Arrival_Date' if source_id == 'snapshot'
                                         else 'report_date' if source_id == 'old' else 'date']
                expected_date = (datetime.strptime(original_date, '%d/%m/%Y').date()
                                 if source_id == 'snapshot' else date.fromisoformat(original_date))
                assert item['reporting_date'] == expected_date.isoformat()
                checked += 1
    assert checked >= 7


def test_duplicate_lineage_and_date_mismatch_across_pages(api, tmp_path):
    client, factory = api
    import_bundle(factory, bundle(tmp_path / 'data', [
        source_row('old', grade='FAQ', origin='', market_code='11', market_center='One'),
        source_row('old', grade='FAQ', origin='', market_code='11', market_center='One', id='2'),
        source_row('old', grade='FAQ', origin='', market_code='12', market_center='Two',
                   report_date='2026-11-20', id='3')]))
    records = get(client, '/prices/latest', source_id='old')['items']
    duplicate = next(r for r in records if len(r['provenance']) == 2)
    assert duplicate['source_verified'] and 'duplicate_in_run' in duplicate['quality_flags']
    params = selection(duplicate)
    params.pop('market_id')
    response = get(client, '/prices/compare', **params, limit=1)
    assert response['has_more'] and response['reporting_dates_differ']
    same_day = get(client, '/prices/compare', **params, reporting_date='2026-11-20')
    assert len(same_day['items']) == 1 and not same_day['reporting_dates_differ']


def test_live_feed_rows_remain_queryable_and_source_verifiable(api):
    import httpx
    from test_market_collection import run, record, page
    from app.market_source import PROVIDER
    client, factory = api
    result, _ = run(factory, lambda request: httpx.Response(200, json=page([
        record(price_unit='Rs./Quintal'), record(market='Unknown-unit')])) )
    assert result['status'] == 'completed'
    markets = get(client, '/markets', source_id=PROVIDER)['items']
    assert len(markets) == 2 and all(m['districts'] == ['D'] for m in markets)
    items = get(client, '/prices/latest', source_id=PROVIDER)['items']
    assert len(items) == 2 and all(i['source_verified'] for i in items)
    known = next(i for i in items if i['unit'])
    unknown = next(i for i in items if i['unit'] is None)
    assert known['comparison_eligible'] and not unknown['comparison_eligible']
    assert known['provenance'][0]['source_file'].startswith('https://api.data.gov.in/')
    assert get(client, '/prices/history', **selection(known))['items'][0]['source_verified']
    with factory.begin() as db:
        link = db.scalar(select(ImportRunObservation).where(ImportRunObservation.observation_id == known['observation_id']))
        link.source_payload_sha256 = '0' * 64
    item = next(i for i in get(client, '/prices/latest', source_id=PROVIDER)['items'] if i['unit'])
    assert not item['source_verified'] and not item['comparison_eligible']


def test_scoped_queries_do_not_resurrect_an_obsolete_district_version(api, tmp_path):
    client, factory = api
    import_bundle(factory, bundle(tmp_path / 'original'))
    import_bundle(factory, bundle(tmp_path / 'district-correction', [source_row('old', district_name='Changed district')]))
    assert get(client, '/prices/latest', source_id='old', district='D')['items'] == []
    corrected = get(client, '/prices/latest', source_id='old', district='Changed district')['items']
    assert len(corrected) == 1 and corrected[0]['source_verified']
    assert get(client, '/markets', source_id='old', district='D')['items'] == []
    assert get(client, '/crops', source_id='old', district='D')['items'] == []
    assert len(get(client, '/markets', source_id='old', district='Changed district')['items']) == 1


def assert_directory_coverage_matches_original(factory):
    """Compare optimized aggregates with the original current-version query."""
    with factory() as db:
        samples = list(db.execute(select(PriceObservation.market_id, PriceObservation.commodity_id).distinct()))
        scopes = [{}, {'source_id': 'old'}, {'source_id': 'new'}, {'source_id': 'snapshot'},
                  {'source_id': 'missing'}, {'district': ' d '}, {'district': 'Changed'},
                  {'district': 'Left'}, {'district': 'Right'}, {'district': 'missing'}]
        for column, extras in [
            (PriceObservation.market_id, [{'crop_id': c} for _, c in samples]),
            (PriceObservation.commodity_id, [{'market_id': m} for m, _ in samples]),
            (PriceObservation.variety_id, [{'market_id': m, 'crop_id': c} for m, c in samples]),
        ]:
            for scope in scopes + extras:
                records = current_records(**scope).subquery()
                key = records.c[column.key]
                original = select(key, func.min(records.c.price_date), func.max(records.c.price_date)).group_by(key)
                optimized = directory_availability(column, **scope)
                assert list(db.execute(select(optimized).order_by(optimized.c.id))) == list(db.execute(original.order_by(key)))


def test_directory_coverage_preserves_corrections_conflicts_reverts_and_null_dates(api, tmp_path):
    client, factory = api
    first = bundle(tmp_path / 'first', [source_row('old'),
        source_row('old', id='2', market_code='002', market_center='No date', report_date='', price_unit='')])
    import_bundle(factory, first)
    assert_directory_coverage_matches_original(factory)
    no_date = next(m for m in get(client, '/markets', source_id='old')['items'] if m['names'] == ['No date'])
    assert no_date['first_reporting_date'] is None and no_date['latest_reporting_date'] is None
    import_bundle(factory, bundle(tmp_path / 'correction', [source_row('old', district_name='Changed', modal_price='22')]))
    assert_directory_coverage_matches_original(factory)
    import_bundle(factory, bundle(tmp_path / 'conflict', [
        source_row('old', district_name='Left', modal_price='23'),
        source_row('old', district_name='Left', modal_price='23', id='2'),
        source_row('old', district_name='Right', modal_price='24', id='3')]))
    # Same completion time selects the larger run ID, retaining BOTH tied versions
    # (and harmless repeated memberships of one version) in that winning run.
    with factory.begin() as db:
        for run in db.scalars(select(MarketImportRun)):
            run.finished_at = datetime(2026, 11, 25)
        db.flush()
        rebuild_on_connection(db.connection())
    assert_directory_coverage_matches_original(factory)
    left = get(client, '/markets', source_id='old', district='Left')['items']
    right = get(client, '/markets', source_id='old', district='Right')['items']
    assert len(left) == len(right) == 1 and left[0]['id'] == right[0]['id']
    assert get(client, '/markets', source_id='old', district='Changed')['items'] == []
    # Completion order, rather than MAX(run ID), remains authoritative.
    with factory.begin() as db:
        db.get(MarketImportRun, 2).finished_at = datetime(2026, 11, 26)
        db.flush()
        rebuild_on_connection(db.connection())
    assert_directory_coverage_matches_original(factory)
    assert len(get(client, '/markets', source_id='old', district='Changed')['items']) == 1
    for status in ['running', 'failed']:
        with factory.begin() as db:
            db.get(MarketImportRun, 2).status = status
            db.flush()
            rebuild_on_connection(db.connection())
        assert_directory_coverage_matches_original(factory)
        assert len(get(client, '/markets', source_id='old', district='Left')['items']) == 1
    assert import_bundle(factory, first)['status'] == 'skipped'
    assert_directory_coverage_matches_original(factory)
    # A new bundle can revert to a retained old version, without deleting history.
    import_bundle(factory, bundle(tmp_path / 'revert', [source_row('old', id='99')]))
    assert_directory_coverage_matches_original(factory)
    assert get(client, '/markets', source_id='old', district='Left')['items'] == []
    with factory() as db:
        assert db.scalar(select(func.count()).select_from(PriceObservation).where(PriceObservation.source_id == 'old')) == 5
        assert db.scalar(select(func.count()).select_from(ImportRunObservation).where(ImportRunObservation.source_id == 'old')) == 7


def test_directory_state_filter_follows_version_selection(api, tmp_path):
    _, factory = api
    import_bundle(factory, bundle(tmp_path / 'first'))
    import_bundle(factory, bundle(tmp_path / 'correction', [source_row('old', modal_price='22')]))
    # Controlled stored-state fixture: ensure a nonmatching latest state cannot
    # resurrect an older matching version. Real bundles otherwise scope markets
    # by state as part of their identity, making this boundary hard to exercise.
    with factory.begin() as db:
        corrected = db.scalar(select(PriceObservation).where(PriceObservation.source_id == 'old',
                                                            PriceObservation.modal_price == 22))
        corrected.standardized_record = dict(corrected.standardized_record, state_original='Other state')
        db.flush()
        rebuild_on_connection(db.connection())
    assert_directory_coverage_matches_original(factory)
    with factory() as db:
        availability = directory_availability(PriceObservation.market_id, source_id='old')
        assert list(db.execute(select(availability))) == []

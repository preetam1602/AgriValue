"""Correctness contract for history, maintained availability and nearby pages."""
from datetime import datetime
import math

import httpx
import pytest
from sqlalchemy import event, func, select

from app.import_market_data import import_bundle
from app.market_models import (ImportRunObservation, Market, MarketCurrentObservation,
                              MarketImportRun, MarketReadModelState, PriceObservation)
from app.market_queries import market_distance
from app.market_read_model import rebuild, refresh_completed_run
from test_market_import import bundle, source_row
from test_market_queries import get, selection
from test_market_read_model import assert_current, derived, history
from test_market_collection import run as collect, record, page


@pytest.mark.parametrize('status', ['running', 'failed', 'skipped'])
def test_noncompleted_runs_cannot_publish(api, tmp_path, status):
    _, factory = api
    import_bundle(factory, bundle(tmp_path / 'initial'))
    before, originals = derived(factory), history(factory)
    with factory.begin() as db:
        run = MarketImportRun(bundle_hash='noncompleted-' + status, status=status)
        db.add(run)
        db.flush()
        run_id = run.id
    with factory.begin() as db:
        with pytest.raises(ValueError, match='Only completed imports'):
            refresh_completed_run(db.connection(), run_id)
    assert derived(factory) == before and history(factory) == originals


def test_missing_keys_and_same_named_sources_keep_coverage_and_provenance(api, tmp_path):
    client, factory = api
    initial = bundle(tmp_path / 'initial', [
        source_row('old', report_date='2026-11-19', id='1'),
        source_row('old', report_date='2026-11-21', id='2'),
        source_row('old', report_date='', market_code='002', market_center='Undated', price_unit='', id='3')])
    import_bundle(factory, initial)
    original = get(client, '/prices/latest', source_id='old')['items']
    undated = next(i for i in original if i['reporting_date'] is None)
    target = next(i for i in original if i['reporting_date'] is not None)
    assert undated['source_verified'] and undated['unit'] is None
    # This bundle omits both the earlier reporting date and the undated market.
    import_bundle(factory, bundle(tmp_path / 'corrected', [source_row('old', modal_price='22')]))
    assert_current(factory)
    markets = get(client, '/markets', source_id='old')['items']
    market = next(m for m in markets if m['id'] == target['market_id'])
    assert (market['first_reporting_date'], market['latest_reporting_date']) == ('2026-11-19','2026-11-21')
    assert any(m['id'] == undated['market_id'] and m['latest_reporting_date'] is None for m in markets)
    reports = get(client, '/prices/history', **selection(target))['items']
    assert {i['reporting_date'] for i in reports} == {'2026-11-19','2026-11-21'}
    assert all(i['source_verified'] for i in reports)
    # Similar source labels must never become a shared market/crop identity.
    per_source = {source: get(client, '/markets', source_id=source)['items'] for source in ('old','new','snapshot')}
    ids = [{m['id'] for m in values} for values in per_source.values()]
    assert not ids[0] & ids[1] and not ids[0] & ids[2] and not ids[1] & ids[2]
    for source, values in per_source.items():
        assert values and all(m['source_id'] == source for m in values)
    before_rebuild = derived(factory)
    rebuild(factory)
    assert derived(factory) == before_rebuild
    assert all(i['source_verified'] for i in get(client, '/prices/latest', source_id='old')['items'])


def test_conflicting_winners_and_revert_keep_all_original_memberships(api, tmp_path, monkeypatch):
    client, factory = api
    monkeypatch.setattr('app.import_market_data.utcnow', lambda: datetime(2026, 11, 25))
    original = bundle(tmp_path / 'original', [source_row('old', grade='FAQ')])
    import_bundle(factory, original)
    first_id = get(client, '/prices/latest', source_id='old')['items'][0]['observation_id']
    # Equal completion timestamps use run ID as tie-breaker; all same-run ties win.
    conflicting = import_bundle(factory, bundle(tmp_path / 'conflicting', [
        source_row('old', grade='FAQ', modal_price='22'),
        source_row('old', grade='FAQ', modal_price='22', id='2'),
        source_row('old', grade='FAQ', modal_price='23', id='3')]))
    prices = get(client, '/prices/latest', source_id='old')['items']
    assert len(prices) == 2 and {len(i['provenance']) for i in prices} == {1,2}
    assert all(i['source_verified'] and 'conflicting_in_run' in i['quality_flags'] for i in prices)
    assert all({p['import_run_id'] for p in i['provenance']} == {conflicting['run_id']} for i in prices)
    with factory() as db:
        assert set(db.scalars(select(MarketCurrentObservation.run_id).where(
            MarketCurrentObservation.source_id=='old'))) == {conflicting['run_id']}
    assert_current(factory)
    before = derived(factory)
    assert import_bundle(factory, original)['status'] == 'skipped'
    assert derived(factory) == before
    reverted = import_bundle(factory, bundle(tmp_path / 'reverted', [source_row('old', grade='FAQ', id='99')]))
    price = get(client, '/prices/latest', source_id='old')['items'][0]
    assert price['observation_id'] == first_id and price['source_verified']
    assert {p['import_run_id'] for p in price['provenance']} == {reverted['run_id']}
    assert 'conflicting_in_run' not in price['quality_flags']
    with factory() as db:
        assert set(db.scalars(select(MarketCurrentObservation.run_id).where(
            MarketCurrentObservation.source_id=='old'))) == {reverted['run_id']}
        assert db.scalar(select(func.count()).select_from(PriceObservation).where(PriceObservation.source_id=='old')) == 3
        assert db.scalar(select(func.count()).select_from(ImportRunObservation).where(ImportRunObservation.source_id=='old')) == 5
    assert_current(factory)


def test_nearby_ties_boundaries_and_filtered_coverage_survive_rebuild(api, tmp_path):
    client, factory = api
    rows = [source_row('old', market_code=code, market_center=name, latitude=lat, longitude=lon, id=code,
                       district_name=district, commodity=crop)
            for code,name,lat,lon,district,crop in [
                ('001','Tie A','12.02','77','D','Ragi'), ('002','Tie B','12.02','77','D','Ragi'),
                ('003','Outside','12.2','77','D','Ragi'), ('004','Unknown','','','D','Ragi'),
                ('005','Ambiguous','12','77','D','Ragi'), ('006','Other district','12','77','Elsewhere','Ragi'),
                ('007','Other crop','12','77','D','Rice')]]
    rows.append(source_row('old',market_code='005',market_center='Ambiguous',latitude='12.03',longitude='77',id='8'))
    import_bundle(factory,bundle(tmp_path/'locations',rows))
    crop = next(c for c in get(client,'/crops',source_id='old')['items'] if c['names']==['Ragi'])
    params=dict(source_id='old',crop_id=crop['id'],district='D',latitude=12,longitude=77,radius_km=5,limit=1)
    with factory() as db:
        ties = sorted(m.id for m in db.scalars(select(Market).where(Market.source_id=='old')) if m.names[0] in {'Tie A','Tie B'})
    expected_distance=market_distance({'latitude':'12.02','longitude':'77'},12,77)
    def check():
        first=get(client,'/markets',**params)
        second=get(client,'/markets',**dict(params,offset=1))
        exhausted=get(client,'/markets',**dict(params,offset=2))
        for response in [first,second,exhausted]:
            assert (response['total_markets'],response['markets_with_coordinates'],response['markets_without_coordinates']) == (5,3,2)
        assert first['has_more'] and not second['has_more'] and exhausted['items']==[]
        assert [first['items'][0]['id'],second['items'][0]['id']] == ties
        assert first['items'][0]['distance_km'] == second['items'][0]['distance_km'] == expected_distance
        boundary=get(client,'/markets',**dict(params,radius_km=expected_distance,limit=100))
        just_inside=get(client,'/markets',**dict(params,radius_km=math.nextafter(expected_distance,0),limit=100))
        assert [i['id'] for i in boundary['items']] == ties and just_inside['items']==[]
        return first,second,boundary
    before=check()
    rebuild(factory)
    assert check()==before


def lose_commit_acknowledgement(factory, status):
    fired=[]
    def after_commit(db):
        if not fired and any(isinstance(obj,MarketImportRun) and obj.status==status for obj in db.identity_map.values()):
            fired.append(True)
            raise RuntimeError('Commit succeeded but acknowledgement was lost')
    return after_commit,fired


@pytest.mark.parametrize('status',['completed','skipped'])
def test_bundle_commit_ack_failure_does_not_unpublish_terminal_import(api,tmp_path,status):
    _,factory=api
    data=bundle(tmp_path/'committed')
    if status=='skipped':
        import_bundle(factory,data)
    callback,fired=lose_commit_acknowledgement(factory,status)
    event.listen(factory,'after_commit',callback)
    try:
        result=import_bundle(factory,data)
    finally:
        event.remove(factory,'after_commit',callback)
    assert fired and result['status']==status
    assert_current(factory)
    with factory() as db:
        assert db.get(MarketImportRun,result['run_id']).status==status


@pytest.mark.parametrize('status',['completed','skipped'])
def test_live_commit_ack_failure_does_not_unpublish_terminal_import(api,status):
    _,factory=api
    handler=lambda request:httpx.Response(200,json=page([record(price_unit='Rs./Quintal')]))
    if status=='skipped':
        collect(factory,handler)
    callback,fired=lose_commit_acknowledgement(factory,status)
    event.listen(factory,'after_commit',callback)
    try:
        result,_=collect(factory,handler)
    finally:
        event.remove(factory,'after_commit',callback)
    assert fired and result['status']==status
    assert_current(factory)

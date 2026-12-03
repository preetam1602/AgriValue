"""Keyset ordering, import boundaries, bounded legacy lists and live access."""
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import select

from app import market_queries
from app.import_market_data import import_bundle
from app.market_models import MarketReadModelState
from app.market_read_model import rebuild
from app.models import Consent, Farm, Harvest, Residue, User
from conftest import login
from test_market_import import bundle, rewrite, source_row
from test_market_queries import get, selection
from test_step1 import farm_body, harvest_body


def walk_prices(client, route, params, limit=1):
    pages=[]
    for _ in range(50):
        page=get(client,route,**params,pagination='cursor',limit=limit)
        pages.append(page)
        assert bool(page['next_cursor']) == page['has_more']
        if not page['has_more']:
            return pages
        params=dict(params,cursor=page['next_cursor'])
    raise AssertionError('Cursor did not terminate')


def test_latest_cursor_matches_legacy_order_including_nulls_ties_and_replay(api,tmp_path):
    client,factory=api
    import_bundle(factory,bundle(tmp_path/'data',[
        source_row('old',market_code='001',grade='FAQ'),
        source_row('old',market_code='002',grade='FAQ',id='2'),
        source_row('old',market_code='002',grade='FAQ',modal_price='22',id='3'),
        source_row('old',market_code='003',grade='FAQ',report_date='2026-11-20',id='4'),
        source_row('old',market_code='004',grade='FAQ',report_date='',price_unit='',id='5'),
        source_row('old',market_code='004',grade='FAQ',report_date='',price_unit='',modal_price='22',id='6'),
        source_row('old',market_code='005',grade='FAQ',report_date='',price_unit='',id='7')]))
    expected=get(client,'/prices/latest',source_id='old',limit=500)
    pages=walk_prices(client,'/prices/latest',dict(source_id='old'))
    rows=[row for page in pages for row in page['items']]
    assert [r['observation_id'] for r in rows]==[r['observation_id'] for r in expected['items']]
    assert len(rows)==7 and len({r['observation_id'] for r in rows})==7
    assert all(r['reporting_date'] is None for r in rows[-3:])
    assert rows[-1]['reporting_date'] is None and rows[-1]['unit'] is None
    assert all(r['source_verified'] for r in rows)
    assert len({p['as_of'] for p in pages})==1
    first=get(client,'/prices/latest',source_id='old',limit=1,cursor=pages[0]['page_cursor'])
    assert first['items']==pages[0]['items'] and first['as_of']==pages[0]['as_of']


def test_history_cursor_and_freshness_time_are_stable(api,tmp_path,monkeypatch):
    client,factory=api
    import_bundle(factory,bundle(tmp_path/'history',[
        source_row('old',grade='FAQ',report_date=f'2026-11-{day}',id=str(day)) for day in range(18,22)]
        +[source_row('old',grade='FAQ',report_date='',id='99')]))
    target=get(client,'/prices/latest',source_id='old')['items'][0]
    params=selection(target)
    expected=get(client,'/prices/history',**params,limit=500)['items']
    pages=walk_prices(client,'/prices/history',params,limit=2)
    assert [r['observation_id'] for p in pages for r in p['items']]==[r['observation_id'] for r in expected]
    first=get(client,'/prices/history',**params,pagination='cursor',limit=1)
    original_clock=market_queries.utcnow()
    monkeypatch.setattr(market_queries,'utcnow',lambda:original_clock+timedelta(days=2))
    again=get(client,'/prices/history',**params,limit=1,cursor=first['page_cursor'])
    assert again['as_of']==first['as_of'] and again['items']==first['items']


def test_comparison_cursor_advances_even_when_entire_page_is_excluded(api,tmp_path):
    client,factory=api
    import_bundle(factory,bundle(tmp_path/'bad',[
        source_row('old',grade='FAQ',market_code='001',modal_price='0'),
        source_row('old',grade='FAQ',market_code='002',modal_price='0',id='2')]))
    raw=get(client,'/prices/latest',source_id='old')['items']
    params=selection(raw[0]);params.pop('market_id')
    params['origin']=raw[0]['origin']
    pages=walk_prices(client,'/prices/compare',params)
    assert len(pages)==2 and all(p['items']==[] and len(p['excluded'])==1 for p in pages)
    assert {r['observation_id'] for p in pages for r in p['excluded']}=={r['observation_id'] for r in raw}


def test_cursor_scope_tampering_expiry_and_offset_mix_are_rejected(api,tmp_path,monkeypatch):
    client,factory=api
    import_bundle(factory,bundle(tmp_path/'data'))
    first=get(client,'/prices/latest',pagination='cursor',limit=1)
    token=first['next_cursor']
    for params in [dict(cursor=token+'x',limit=1),dict(cursor=token,limit=2),
                   dict(cursor=token,limit=1,source_id='old'),dict(cursor=token,limit=1,offset=1)]:
        assert client.get('/api/v1/market-data/prices/latest',params=params).status_code==400
    from app import pagination
    now=pagination.utcnow()
    monkeypatch.setattr(pagination,'utcnow',lambda:now+timedelta(hours=2))
    response=client.get('/api/v1/market-data/prices/latest',params=dict(cursor=token,limit=1))
    assert response.status_code==400 and response.json()['code']=='CURSOR_INVALID'


def test_completed_import_and_rebuild_invalidate_continuation_and_first_page_replay(api,tmp_path):
    client,factory=api
    initial=bundle(tmp_path/'first')
    import_bundle(factory,initial)
    first=get(client,'/prices/latest',pagination='cursor',limit=1)
    assert import_bundle(factory,initial)['status']=='skipped'
    assert client.get('/api/v1/market-data/prices/latest',params=dict(cursor=first['next_cursor'],limit=1)).status_code==200
    invalid=bundle(tmp_path/'invalid',[source_row('old',modal_price='22')])
    rewrite(invalid,'price_observations.csv.gz',lambda rows:rows[0].update(price_unit='INR/bag'))
    with pytest.raises(ValueError):import_bundle(factory,invalid)
    assert client.get('/api/v1/market-data/prices/latest',params=dict(cursor=first['next_cursor'],limit=1)).status_code==200
    import_bundle(factory,bundle(tmp_path/'changed',[source_row('old',modal_price='22')]))
    for cursor in [first['next_cursor'],first['page_cursor']]:
        response=client.get('/api/v1/market-data/prices/latest',params=dict(cursor=cursor,limit=1))
        assert response.status_code==409 and response.json()['code']=='CURSOR_STALE'
    fresh=get(client,'/prices/latest',pagination='cursor',limit=1)
    rebuild(factory)
    assert client.get('/api/v1/market-data/prices/latest',params=dict(cursor=fresh['next_cursor'],limit=1)).status_code==409


def test_import_during_page_assembly_is_rejected(api,tmp_path,monkeypatch):
    client,factory=api
    import_bundle(factory,bundle(tmp_path/'data'))
    original=market_queries.price_generation
    calls=[]
    def changing(db):
        value=original(db);calls.append(True)
        return value if len(calls)==1 else [value[0]+1,value[1]]
    monkeypatch.setattr(market_queries,'price_generation',changing)
    assert client.get('/api/v1/market-data/prices/latest',params={'pagination':'cursor'}).status_code==409


def test_comparison_metadata_import_race_is_rejected(api,tmp_path,monkeypatch):
    client,factory=api
    import_bundle(factory,bundle(tmp_path/'data',[source_row('old',grade='FAQ',origin='')]))
    params=selection(get(client,'/prices/latest',source_id='old')['items'][0]);params.pop('market_id')
    original=market_queries.price_generation
    calls=[]
    def changing(db):
        value=original(db);calls.append(True)
        return value if len(calls)<3 else [value[0]+1,value[1]]
    monkeypatch.setattr(market_queries,'price_generation',changing)
    assert client.get('/api/v1/market-data/prices/compare',params=dict(params,pagination='cursor')).status_code==409


def seed_farms(client,factory,headers,total):
    first=client.post('/api/v1/farms',headers=headers,json=farm_body()).json()
    with factory.begin() as db:
        row=db.get(Farm,first['id'])
        values={c.name:getattr(row,c.name) for c in Farm.__table__.columns if c.name!='id'}
        db.add_all(Farm(**dict(values,village=f'Farm {i}')) for i in range(total-1))
    return first


def test_legacy_arrays_are_bounded_and_farm_cursor_excludes_new_ids(api):
    client,factory=api
    headers,_=login(client)
    seed_farms(client,factory,headers,104)
    legacy=client.get('/api/v1/farms',headers=headers)
    assert isinstance(legacy.json(),list) and len(legacy.json())==100
    assert legacy.headers['x-has-more']=='true' and legacy.headers['x-next-offset']=='100'
    assert len(client.get('/api/v1/farms',headers=headers,params={'offset':100}).json())==4
    first=client.get('/api/v1/farms',headers=headers,params={'pagination':'cursor','limit':50}).json()
    created=client.post('/api/v1/farms',headers=headers,json=farm_body()).json()['id']
    rows=first['items'];page=first
    while page['has_more']:
        page=client.get('/api/v1/farms',headers=headers,params={'cursor':page['next_cursor'],'limit':50}).json()
        rows+=page['items']
    assert len(rows)==104 and created not in {r['id'] for r in rows}
    assert [r['id'] for r in rows]==sorted(r['id'] for r in rows)
    assert client.get('/api/v1/farms',headers=headers,params={'limit':501}).status_code==400


def test_harvest_cursor_keeps_live_warnings_and_handles_deletion(api):
    client,factory=api
    headers,_=login(client)
    farm=seed_farms(client,factory,headers,1)
    first=client.post('/api/v1/harvests',headers=headers,json=harvest_body(farm['id'])).json()
    with factory.begin() as db:
        row=db.get(Harvest,first['id'])
        values={c.name:getattr(row,c.name) for c in Harvest.__table__.columns if c.name!='id'}
        db.add_all(Harvest(**values) for _ in range(4))
    page=client.get('/api/v1/harvests',headers=headers,params={'pagination':'cursor','limit':2}).json()
    ids=[r['id'] for r in page['items']]
    assert ids==[5,4]
    client.delete('/api/v1/harvests/3',headers=headers)
    client.post('/api/v1/harvests',headers=headers,json=harvest_body(farm['id']))
    with factory.begin() as db:db.get(Farm,farm['id']).storage_capacity_qtl=0
    second=client.get('/api/v1/harvests',headers=headers,params={'cursor':page['next_cursor'],'limit':2}).json()
    assert [r['id'] for r in second['items']]==[2,1] and not second['has_more']
    assert all('QUANTITY_EXCEEDS_STORAGE' in r['warnings'] for r in second['items'])


def test_advisor_revocation_and_cross_user_tokens_do_not_grant_access(api):
    client,factory=api
    owner,_=login(client)
    advisor,_=login(client,'9876543211')
    advisor_id=client.get('/api/v1/me',headers=advisor).json()['id']
    with factory.begin() as db:db.get(User,advisor_id).role='advisor'
    seed_farms(client,factory,owner,3)
    farm_id=client.get('/api/v1/farms',headers=owner).json()[0]['id']
    harvest_id=client.post('/api/v1/harvests',headers=owner,json=harvest_body(farm_id)).json()['id']
    owner_id=client.get('/api/v1/me',headers=owner).json()['id']
    with factory.begin() as db:
        db.add_all(Residue(harvest_id=harvest_id,entered_by=owner_id,updated_by=owner_id,
            residue_type='straw',recoverable_quantity_qtl=1,quantity_kept_qtl=0) for _ in range(3))
    consent=client.post('/api/v1/me/consents',headers=owner,json={
        'advisor_id':advisor_id,'expires_at':(datetime.now(timezone.utc)+timedelta(days=1)).isoformat()}).json()
    first=client.get('/api/v1/farms',headers=advisor,params={'pagination':'cursor','limit':1}).json()
    residues=client.get(f'/api/v1/harvests/{harvest_id}/residues',headers=advisor,params={'pagination':'cursor','limit':1}).json()
    assert first['has_more']
    assert client.get('/api/v1/farms',headers=owner,params={'cursor':first['next_cursor'],'limit':1}).status_code==400
    client.delete(f'/api/v1/me/consents/{consent["id"]}',headers=owner)
    after=client.get('/api/v1/farms',headers=advisor,params={'cursor':first['next_cursor'],'limit':1}).json()
    assert after['items']==[] and not after['has_more']
    assert client.get(f'/api/v1/harvests/{harvest_id}/residues',headers=advisor,
                      params={'cursor':residues['next_cursor'],'limit':1}).status_code==403


def test_residues_and_consents_are_scoped_and_pageable(api):
    client,factory=api
    owner,_=login(client)
    stranger,_=login(client,'9876543211')
    farm=seed_farms(client,factory,owner,1)
    harvest=client.post('/api/v1/harvests',headers=owner,json=harvest_body(farm['id'])).json()
    owner_id=client.get('/api/v1/me',headers=owner).json()['id']
    with factory.begin() as db:
        db.add_all(Residue(harvest_id=harvest['id'],entered_by=owner_id,updated_by=owner_id,
            residue_type='straw',recoverable_quantity_qtl=1,quantity_kept_qtl=0) for _ in range(4))
        db.add_all(Consent(owner_id=owner_id,advisor_id=owner_id,expires_at=datetime(2027,1,1),revoked=False) for _ in range(4))
    for route in [f'/api/v1/harvests/{harvest["id"]}/residues','/api/v1/me/consents']:
        first=client.get(route,headers=owner,params={'pagination':'cursor','limit':2}).json()
        second=client.get(route,headers=owner,params={'cursor':first['next_cursor'],'limit':2}).json()
        assert len(first['items'])==len(second['items'])==2 and first['has_more'] and not second['has_more']
        assert not {r['id'] for r in first['items']} & {r['id'] for r in second['items']}
    assert client.get(f'/api/v1/harvests/{harvest["id"]}/residues',headers=stranger).status_code==403
    assert client.get('/api/v1/me/consents',headers=stranger).json()==[]

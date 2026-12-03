"""Farmer workflow through real query gates; data and rates are synthetic only."""
from copy import deepcopy
from datetime import timedelta

from sqlalchemy import func,select
from alembic import command
from alembic.config import Config

from app.clock import utcnow
from app.config import settings
from app.crop_calculator import CropCalculationRun
from app.models import Farm,User
from conftest import login
from test_crop_calculator import prepare_api
from test_recommendation_inputs import setup


def test_context_handles_unsupported_crops_incompatible_grades_and_permissions(api,tmp_path,monkeypatch):
    client,factory,headers,record,_,mapping,_=prepare_api(api,tmp_path,monkeypatch)
    def no_training(*args,**kwargs):
        raise AssertionError('Model training is forbidden during farmer requests')
    monkeypatch.setattr('app.forecast_engine.predict',no_training)
    monkeypatch.setattr('app.evaluate_forecasts.persist_evaluation',no_training)
    route=f"/api/v1/harvests/{record['harvest']['id']}/crop-comparison-context"
    context=client.get(route,headers=headers).json()
    assert context['status']=='available' and len(context['items'])==1
    selected=client.get(route,headers=headers,params=dict(market_id=mapping['market_id'],source_id='new')).json()
    assert selected['selected']['actions'][0]['supported']
    assert not selected['selected']['actions'][1]['supported']
    assert selected['selected']['actions'][0]['provenance']['current_price']['source_verified']
    assert selected['selected']['actions'][0]['values']['labour'] is None
    assert client.get(route,headers=headers,params={'offset':1}).json()['items']==[]
    outsider,_=login(client,'9876543211')
    assert client.get(route,headers=outsider).status_code==403
    settings().crops['test-crop']['recommendation_mappings'][0]['harvest_grade']='incompatible-grade'
    assert client.get(route,headers=headers).json()['status']=='incompatible_variety_or_grade'
    settings().crops['test-crop']['recommendation_mappings']=[]
    assert client.get(route,headers=headers).json()['status']=='unsupported_crop'


def test_saved_results_are_immutable_reauthorized_paginated_and_keep_harvest(api,tmp_path,monkeypatch):
    client,factory,headers,record,_,mapping,request=prepare_api(api,tmp_path,monkeypatch)
    def no_training(*args,**kwargs):
        raise AssertionError('Model training is forbidden during farmer requests')
    monkeypatch.setattr('app.forecast_engine.predict',no_training)
    monkeypatch.setattr('app.evaluate_forecasts.persist_evaluation',no_training)
    root=f"/api/v1/harvests/{record['harvest']['id']}"
    route=root+'/crop-calculations'
    first_response=client.post(route,headers=headers,json=request)
    assert first_response.status_code==200,first_response.text
    first=first_response.json()
    assert first['run_id'] and not first['requires_recalculation']
    assert client.get(route+'/'+str(first['run_id']),headers=headers).json()['calculation_digest']==first['calculation_digest']
    second=client.post(route,headers=headers,json=request).json()
    page=client.get(route,headers=headers,params={'limit':1}).json()
    assert page['has_more'] and page['items'][0]['run_id']==second['run_id']
    # New rows between pages cannot repeat older records under the ID boundary.
    client.post(route,headers=headers,json=request)
    older=client.get(route,headers=headers,params={'before_id':page['next_before_id'],'limit':1}).json()
    assert [r['run_id'] for r in older['items']]==[first['run_id']]
    with factory.begin() as db:db.get(Farm,record['farm']['id']).vehicle_capacity_qtl=1
    saved=client.get(route+'/'+str(first['run_id']),headers=headers).json()
    assert saved['requires_recalculation'] and saved['options']==first['options']
    assert saved['context']==first['context'] and saved['request']==first['request']
    assert client.delete(root,headers=headers).json()['code']=='HARVEST_HAS_COMPARISON_HISTORY'
    outsider,_=login(client,'9876543211')
    assert client.get(route,headers=outsider).status_code==403
    assert client.get(route+'/'+str(first['run_id']),headers=outsider).status_code==403
    advisor,_=login(client,'9876543212',role='advisor')
    advisor_id=client.get('/api/v1/me',headers=advisor).json()['id']
    with factory.begin() as db:db.get(User,advisor_id).status='active'
    consent=client.post('/api/v1/me/consents',headers=headers,json=dict(advisor_id=advisor_id,
        expires_at=(utcnow()+timedelta(days=1)).isoformat()+'+00:00'))
    assert consent.status_code==201,consent.text
    assert client.get(route+'/'+str(first['run_id']),headers=advisor).status_code==200
    client.delete('/api/v1/me/consents/'+str(consent.json()['id']),headers=headers)
    assert client.get(route+'/'+str(first['run_id']),headers=advisor).status_code==403


def test_calculation_failure_saves_no_run_and_migration_round_trip(api,tmp_path,monkeypatch):
    client,factory,headers,record,_,_,request=prepare_api(api,tmp_path,monkeypatch)
    calls=iter([{'count':1},{'count':2}])
    monkeypatch.setattr('app.crop_calculator.source_watermark',lambda db:next(calls))
    response=client.post(f"/api/v1/harvests/{record['harvest']['id']}/crop-calculations",headers=headers,json=request)
    assert response.status_code==409
    with factory() as db:assert db.scalar(select(func.count()).select_from(CropCalculationRun))==0
    with factory().bind.begin() as connection:
        config=Config('alembic.ini');config.attributes['connection']=connection
        command.downgrade(config,'0007');command.upgrade(config,'head')
    with factory() as db:assert db.scalar(select(func.count()).select_from(CropCalculationRun))==0

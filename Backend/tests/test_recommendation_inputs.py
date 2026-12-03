"""Artificial input fixtures, never operational crop/cost defaults."""
from copy import deepcopy
from datetime import date, timedelta

import pytest
from sqlalchemy import func, select
from alembic import command
from alembic.config import Config

from app.config import settings
from app.models import AuditLog
from app.recommendation_inputs import RecommendationInputSnapshot
from conftest import login
from test_harvest_record import record_body
from test_market_import import bundle


def evidence():
    return dict(kind='farmer_input', source='Synthetic farmer quote, not a tariff',
                effective_from=str(date.today()-timedelta(days=1)), effective_to=str(date.today()+timedelta(days=200)))


def amount(value, unit):
    return dict(value=value,unit=unit,evidence=evidence())


def inputs(months=0):
    values=dict(distance=amount('12','km'),transport_rate=amount('2','INR/vehicle-km'),
        commission=amount('0','percent/revenue'),market_fee=amount('0','percent/revenue'),
        labour=amount('1','INR/qtl'),payment_delay=amount(0,'day'))
    if months:
        values.update(storage_suitable=amount(True,'boolean'),storage_conditions=amount('Synthetic dry-store conditions','description'),
            storage_limit=amount(3,'month'),available_storage=amount('25','qtl'),
            loss_rate=amount('1','percent/month'),storage_rate=amount('2','INR/qtl/month'),
            storage_handling=amount('0','INR/lot'),waiting_applicable=amount(True,'boolean'),
            waiting_rate=amount('1','percent/month'))
    return dict(storage_months=months,distance_basis='road_quote',values=values)


def setup(client):
    headers,_=login(client)
    response=client.post('/api/v1/harvest-records',headers=headers,
        json=record_body()|{'latest_sale_date':str(date.today()+timedelta(days=90))})
    assert response.status_code==201,response.text
    record=response.json()
    path=f"/api/v1/harvests/{record['harvest']['id']}/recommendation-inputs"
    return headers,record,path


def test_missing_values_save_explicit_gaps_without_defaults(api):
    client,factory=api
    headers,record,path=setup(client)
    result=client.post(path,headers=headers,json={})
    assert result.status_code==201,result.text
    result=result.json()
    assert not result['validation']['input_complete']
    assert result['inputs']['resolved_values']['commission'] is None
    assert result['validation']['input_gaps']['commission']=='missing_essential_value'
    assert not result['validation']['option_evaluable']
    assert result['context']['harvest']['crop']==record['harvest']['crop']
    assert not result['requires_revalidation']
    assert client.get(path+'/'+str(result['id']),headers=headers).json()['inputs']==result['inputs']
    with factory() as db:
        assert db.scalar(select(func.count()).select_from(RecommendationInputSnapshot))==1
        assert db.scalar(select(func.count()).select_from(AuditLog).where(AuditLog.action=='RECOMMENDATION_INPUTS_SAVED'))==1


def test_market_source_scope_and_no_readiness_promotion(api,tmp_path):
    from app.import_market_data import import_bundle
    from app.market_models import Market
    client,factory=api
    headers,_,path=setup(client)
    import_bundle(factory,bundle(tmp_path/'bundle'))
    with factory() as db:
        market=db.scalar(select(Market))
        identity=dict(market_id=market.id,source_id=market.source_id)
    result=client.post(path,headers=headers,json=inputs()|identity)
    assert result.status_code==201,result.text
    result=result.json()
    assert result['validation']['input_complete']
    assert result['validation']['option_status']=='unevaluated_dependencies_pending'
    assert not result['validation']['option_evaluable']
    assert 'verified_crop_variety_grade_source_mapping' in result['validation']['pending_dependencies']
    stored=client.post(path,headers=headers,json=inputs(1)|identity).json()
    assert stored['validation']['input_complete']
    assert 'best_sell_now_net_return_waiting_cost_base' in stored['validation']['pending_dependencies']
    assert not stored['validation']['option_evaluable']
    assert client.post(path,headers=headers,json=inputs()|identity|{'source_id':'wrong-source'}).status_code==400


@pytest.mark.parametrize('field,value,unit',[
    ('loss_rate','-1','percent/month'),('loss_rate','101','percent/month'),
    ('storage_rate','1','INR/kg/month'),('commission','101','percent/revenue'),
    ('transport_rate','NaN','INR/vehicle-km'),('distance',True,'km'),
    ('payment_delay',-1,'day'),('payment_delay',1.5,'day'),
    ('storage_suitable','yes','boolean'),('storage_limit',1,'day'),
])
def test_invalid_units_amounts_and_types_are_rejected_atomically(api,field,value,unit):
    client,factory=api
    headers,_,path=setup(client)
    body=inputs(1)
    body['values'][field]=amount(value,unit)
    assert client.post(path,headers=headers,json=body).status_code==400
    with factory() as db:
        assert db.scalar(select(func.count()).select_from(RecommendationInputSnapshot))==0


@pytest.mark.parametrize('field,replacement,reason',[
    ('storage_suitable',amount(False,'boolean'),'crop_not_suitable_for_declared_storage'),
    ('available_storage',amount('19','qtl'),'insufficient_available_own_storage'),
    ('available_storage',amount('40','qtl'),'exceeds_recorded_own_storage_capacity'),
    ('storage_limit',amount(0,'month'),'exceeds_evidenced_crop_storage_duration'),
    ('loss_rate',amount('100','percent/month'),'no_positive_sale_quantity_under_declared_linear_loss'),
])
def test_storage_constraints_make_inputs_unevaluable(api,field,replacement,reason):
    client,_=api
    headers,_,path=setup(client)
    body=inputs(1);body['values'][field]=replacement
    response=client.post(path,headers=headers,json=body)
    assert response.status_code==201,response.text
    assert response.json()['validation']['input_gaps'][field]==reason
    assert not response.json()['validation']['option_evaluable']


def test_effective_dates_payment_timing_and_waiting_applicability(api):
    client,_=api
    headers,_,path=setup(client)
    body=inputs(1)
    body['values']['waiting_rate']=None
    body['values']['payment_delay']=amount(5,'day')
    body['values']['storage_rate']['evidence']['effective_to']=str(date.today())
    response=client.post(path,headers=headers,json=body)
    assert response.status_code==201,response.text
    data=response.json()['validation']
    assert data['input_gaps']['storage_rate']=='outside_effective_dates_for_option'
    assert data['input_gaps']['waiting_rate']=='missing_essential_value'
    assert date.fromisoformat(data['payment_date'])==date.fromisoformat(data['sale_date'])+timedelta(days=5)
    body['values']['waiting_applicable']=amount(False,'boolean')
    data=client.post(path,headers=headers,json=body).json()['validation']
    assert 'waiting_rate' not in data['input_gaps']
    assert 'best_sell_now_net_return_waiting_cost_base' not in data['pending_dependencies']


def test_references_cannot_self_verify_and_config_never_leaks_between_crops(api,monkeypatch):
    client,_=api
    headers,record,path=setup(client)
    body=inputs()
    reference=deepcopy(body['values']['labour'])
    reference['evidence'].update(kind='verified_reference',verified_by='Synthetic reviewer',verified_on=str(date.today()))
    body['values']['labour']=reference
    assert client.post(path,headers=headers,json=body).status_code==400
    profile=dict(crop='test-crop',variety='test-variety',grade='test-grade',farm_id=record['farm']['id'],source_id=None,market_id=None,
                 values={'labour':reference})
    cfg=settings()
    crop=deepcopy(cfg.crops['test-crop']);crop['recommendation_input_profiles']=[profile]
    monkeypatch.setattr(cfg,'crops',{'test-crop':crop})
    data=client.post(path,headers=headers,json={}).json()
    assert data['inputs']['resolved_values']['labour']==reference
    assert not data['validation']['input_complete']
    # A farmer override is labelled as their own value and keeps the reference.
    body={'values':{'labour':amount('7','INR/qtl')}}
    data=client.post(path,headers=headers,json=body).json()
    assert data['inputs']['resolved_values']['labour']['value']=='7'
    assert data['inputs']['configured_reference_values']['labour']==reference
    profile['crop']='another-crop'
    assert client.post(path,headers=headers,json={}).json()['inputs']['resolved_values']['labour'] is None


def test_old_snapshots_unchanged_after_harvest_edit_and_consent_revocation(api):
    client,factory=api
    headers,record,path=setup(client)
    first=client.post(path,headers=headers,json=inputs()).json()
    second=client.post(path,headers=headers,json={}).json()
    assert first['id']!=second['id']
    from app.models import Harvest
    with factory.begin() as db:
        db.get(Harvest,record['harvest']['id']).quantity_qtl=10
    old=client.get(path+'/'+str(first['id']),headers=headers).json()
    assert old['requires_revalidation']
    assert old['context']==first['context'] and old['validation']==first['validation']
    outsider,_=login(client,'9876543211')
    assert client.get(path+'/'+str(first['id']),headers=outsider).status_code==403
    advisor,_=login(client,'9876543212',role='advisor')
    assert client.post(path,headers=advisor,json={}).status_code==403
    advisor_id=client.get('/api/v1/me',headers=advisor).json()['id']
    from app.models import User
    with factory.begin() as db:
        db.get(User,advisor_id).status='active'
    consent_response=client.post('/api/v1/me/consents',headers=headers,json=dict(advisor_id=advisor_id,
        expires_at=str(date.today()+timedelta(days=2))+'T12:00:00+00:00'))
    assert consent_response.status_code==201,consent_response.text
    consent=consent_response.json()
    assert client.post(path,headers=advisor,json={}).status_code==201
    client.delete('/api/v1/me/consents/'+str(consent['id']),headers=headers)
    assert client.get(path+'/'+str(first['id']),headers=advisor).status_code==403


@pytest.mark.parametrize('change', ['blank_source','reversed_dates','boolean_months'])
def test_bad_provenance_and_duration_not_silently_accepted(api,change):
    client,_=api
    headers,_,path=setup(client)
    body=inputs()
    if change=='blank_source':
        body['values']['labour']['evidence']['source']=' '
    elif change=='reversed_dates':
        body['values']['labour']['evidence']['effective_to']='2000-01-01'
    else:
        body['storage_months']=True
    assert client.post(path,headers=headers,json=body).status_code==400


def test_ambiguous_config_blocks_and_crop_duration_sale_quantity_boundaries(api,monkeypatch):
    client,_=api
    headers,record,path=setup(client)
    cfg=settings()
    crop=deepcopy(cfg.crops['test-crop'])
    profile=dict(crop='test-crop',variety='test-variety',grade='test-grade',farm_id=record['farm']['id'],source_id=None,market_id=None,values={})
    crop['recommendation_input_profiles']=[profile,deepcopy(profile)]
    monkeypatch.setattr(cfg,'crops',{'test-crop':crop})
    data=client.post(path,headers=headers,json=inputs(1)|{'quantity_qtl':'21'}).json()['validation']
    assert data['input_gaps']['configuration']=='ambiguous_matching_profiles'
    assert data['input_gaps']['quantity_qtl']=='exceeds_harvest_quantity'
    data=client.post(path,headers=headers,json=inputs(6)).json()['validation']
    assert data['input_gaps']['sale_date']=='outside_harvest_or_configured_storage_limit'


def test_changed_conditions_cannot_reuse_incompatible_reference_loss_or_other_farm(api,monkeypatch):
    client,_=api
    headers,record,path=setup(client)
    reference_values=inputs(1)['values']
    for value in reference_values.values():
        value['evidence'].update(kind='verified_reference',verified_by='Synthetic reviewer',verified_on=str(date.today()))
    profile=dict(crop='test-crop',variety='test-variety',grade='test-grade',farm_id=record['farm']['id'],
                 source_id=None,market_id=None,values=reference_values)
    crop=deepcopy(settings().crops['test-crop']);crop['recommendation_input_profiles']=[profile]
    monkeypatch.setattr(settings(),'crops',{'test-crop':crop})
    response=client.post(path,headers=headers,json=dict(storage_months=1,values={
        'storage_conditions':amount('Changed artificial storage condition','description')}))
    assert response.status_code==201,response.text
    result=response.json()
    assert result['inputs']['resolved_values']['loss_rate'] is None
    assert not result['validation']['input_complete']
    profile['farm_id']=record['farm']['id']+1
    result=client.post(path,headers=headers,json={}).json()
    assert result['inputs']['resolved_values']['labour'] is None


def test_migration_downgrade_and_upgrade_empty_only(api):
    _,factory=api
    with factory().bind.begin() as connection:
        config=Config('alembic.ini');config.attributes['connection']=connection
        command.downgrade(config,'0006')
        command.upgrade(config,'head')
    with factory() as db:
        assert db.scalar(select(func.count()).select_from(RecommendationInputSnapshot))==0

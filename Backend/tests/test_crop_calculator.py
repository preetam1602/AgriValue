"""Synthetic full-lot arithmetic and real query-gate fixtures; never crop defaults."""
from copy import deepcopy
from datetime import date, timedelta
from decimal import Decimal as D
from types import SimpleNamespace

import pytest
from sqlalchemy import select

from app.clock import utcnow
from app.config import settings
from app.crop_calculator import Candidate, CalculationRequest, OptionTerms, compare_options
from app.forecast_engine import month_number
from app.recommendation_inputs import Amount, InputSet
from conftest import login
from test_recommendation_inputs import amount, inputs, setup


TODAY = date.today()


def resources():
    return (SimpleNamespace(storage_capacity_qtl=D(30),vehicle_capacity_qtl=D(10)),
            SimpleNamespace(quantity_qtl=D(20),latest_sale_date=TODAY+timedelta(days=90),
                            cash_needed=None,cash_needed_by=None))


def candidate(months=0,price='100',sid=1):
    body=inputs(months)|dict(source_id='synthetic-source',market_id='synthetic-market')
    body['values'].update(distance=amount('5','km'),transport_rate=amount('2','INR/vehicle-km'),
        commission=amount('2','percent/revenue'),market_fee=amount('1','percent/revenue'),labour=amount('3','INR/qtl'))
    if months:
        body['values'].update(loss_rate=amount('10','percent/month'),storage_rate=amount('4','INR/qtl/month'),
                              storage_handling=amount('7','INR/lot'))
    parsed=InputSet.model_validate(body)
    dates={name:amount(TODAY.isoformat(),'date') for name in
           ('transport','commission','market_fee','labour','storage','storage_handling','payment_finance')}
    terms=OptionTerms.model_validate(dict(snapshot_id=sid,expense_dates=dates))
    return Candidate(parsed,parsed.values,terms,dict(crop_active=True,max_storage_months=6),
                     price=D(price),provenance={'fixture':'synthetic validated-adapter input'})


def run(candidates,cash='1000',budget=None,harvest=None,farm=None):
    f,h=resources()
    return compare_options(farm or f,harvest or h,candidates,TODAY,
        Amount.model_validate(amount(cash,'INR')) if cash is not None else None,
        Amount.model_validate(amount(budget,'INR')) if budget is not None else None)


def test_exact_itemized_net_return_loss_waiting_and_ranking_without_probability():
    result=run([candidate(),candidate(1,'120',2)])
    now,stored=result['options']
    assert now['revenue']=='2000.00' and now['trips']==2 and now['net_return']=='1840.00'
    assert D(stored['saleable_quantity_qtl'])==D('18')
    assert stored['revenue']=='2160.00'
    assert stored['costs']==dict(transport='40.00',commission='43.20',market_fee='21.60',labour='54.00',
                                 storage='80.00',storage_handling='7.00',payment_finance='0.00')
    assert stored['waiting_opportunity_cost']=='18.40'
    assert stored['net_return']=='1895.80'
    assert result['ranked_snapshot_ids']==[2,1]
    assert result['profit_probability'] is None and not result['recommendation_issued']


def test_unknown_cost_does_not_become_zero_but_explicit_zero_is_allowed():
    item=candidate();item.values.labour=None
    assert run([item])['options'][0]['reasons']['labour']=='missing_essential_value'
    item=candidate()
    for name in ('transport_rate','commission','market_fee','labour'):
        getattr(item.values,name).value=D(0)
    item.terms.expense_dates={}
    result=run([item],cash=None)['options'][0]
    assert result['status']=='feasible' and result['net_return']=='2000.00'


def test_round_up_trips_and_transport_budget():
    farm,harvest=resources();farm.vehicle_capacity_qtl=D(6)
    result=run([candidate()],farm=farm,budget='79')['options'][0]
    assert result['trips']==4 and result['costs']['transport']=='80.00'
    assert result['status']=='infeasible' and 'transport_budget' in result['reasons']
    farm.vehicle_capacity_qtl=D(0)
    assert 'vehicle_capacity' in run([candidate()],farm=farm)['options'][0]['reasons']


def test_missing_payment_dates_and_initial_funding_are_not_assumed():
    stored=candidate(1,'120',2)
    stored.terms.expense_dates.pop('storage')
    assert 'expense_date:storage' in run([candidate(),stored])['options'][1]['reasons']
    stored=candidate(1,'120',2)
    assert run([candidate(),stored],cash=None)['options'][1]['reasons']['available_cash']=='upfront_funding_not_declared'
    assert run([candidate(),stored],cash='1')['options'][1]['status']=='infeasible'


def test_cash_deadline_cannot_use_late_payment_or_ignore_later_bills():
    _,harvest=resources();harvest.cash_needed=D(100);harvest.cash_needed_by=TODAY+timedelta(days=5)
    stored=run([candidate(),candidate(1,'120',2)],harvest=harvest)['options'][1]
    assert stored['status']=='infeasible' and 'cash_need' in stored['reasons']
    item=candidate()
    item.values.payment_delay.value=7
    item.terms.payment_finance_applicable=type(candidate(1).values.waiting_applicable).model_validate(amount(False,'boolean'))
    result=run([item],harvest=harvest)['options'][0]
    assert result['status']=='infeasible' and 'cash_need' in result['reasons']
    item=candidate()
    for term in item.terms.expense_dates.values():
        term.value=TODAY+timedelta(days=10)
    harvest.cash_needed=D(1900)
    assert 'cash_need' in run([item],harvest=harvest)['options'][0]['reasons']


def test_delayed_payment_financing_requires_explicit_applicability_and_cost():
    item=candidate();item.values.payment_delay.value=3
    assert 'payment_finance' in run([item])['options'][0]['reasons']
    item.terms.payment_finance_applicable=type(candidate(1).values.waiting_applicable).model_validate(amount(True,'boolean'))
    assert 'payment_finance' in run([item])['options'][0]['reasons']
    item.terms.payment_finance_cost=Amount.model_validate(amount('11','INR/lot'))
    result=run([item])['options'][0]
    assert result['status']=='feasible' and result['costs']['payment_finance']=='11.00'
    assert result['net_return']=='1829.00'


@pytest.mark.parametrize('change,reason',[
    ('partial','quantity'),('too_long','storage_months'),('unsuitable','storage_suitable'),
    ('no_space','available_storage'),('loss_all','loss_rate'),('deadline','sale_date'),
])
def test_constraints_exclude_without_ranking(change,reason):
    item=candidate(1,'120',2)
    _,harvest=resources()
    if change=='partial':item.body.quantity_qtl=D(10)
    if change=='too_long':item.body.storage_months=2
    if change=='unsuitable':item.values.storage_suitable.value=False
    if change=='no_space':item.values.available_storage.value=D(1)
    if change=='loss_all':item.values.loss_rate.value=D(100)
    if change=='deadline':harvest.latest_sale_date=TODAY
    result=run([candidate(),item],harvest=harvest)
    assert reason in result['options'][1]['reasons']
    assert 2 not in result['ranked_snapshot_ids']


def test_waiting_base_not_invented_and_ties_are_deterministic():
    assert 'waiting_base' in run([candidate(1,'120',2)])['options'][0]['reasons']
    a,b=candidate(sid=2),candidate(sid=1)
    assert run([a,b])['ranked_snapshot_ids']==[1,2]
    a.price=None;a.support_gaps['price']='conflicting_winning_versions'
    assert run([a])['options'][0]['reasons']['price']=='conflicting_winning_versions'


def test_request_cannot_self_verify_payment_terms_or_mix_cash_units():
    body=dict(options=[dict(snapshot_id=1)],radius_km='100',available_cash=amount('1','USD'))
    with pytest.raises(ValueError):CalculationRequest.model_validate(body)
    body['available_cash']=amount('1','INR')
    body['available_cash']['evidence'].update(kind='verified_reference',verified_by='self',verified_on=TODAY.isoformat())
    with pytest.raises(ValueError):CalculationRequest.model_validate(body)


def prepare_api(api,tmp_path,monkeypatch,price_age_days=0):
    from app.import_market_data import import_bundle
    from app.market_models import PriceObservation
    from test_market_import import bundle,source_row
    client,factory=api
    headers,record,path=setup(client)
    import_bundle(factory,bundle(tmp_path/'bundle',new=[source_row('new',date=(TODAY-timedelta(days=price_age_days)).isoformat())]))
    with factory() as db:
        price=db.scalar(select(PriceObservation).where(PriceObservation.source_id=='new'))
        mapping=dict(harvest_variety='test-variety',harvest_grade='test-grade',source_id='new',
            market_id=price.market_id,commodity_id=price.commodity_id,variety_id=price.variety_id,
            source_grade=price.grade_key,origin=price.origin_key,unit='INR/quintal',
            evidence=amount('0','INR')['evidence']|dict(kind='verified_reference',verified_by='Synthetic reviewer',verified_on=TODAY.isoformat()))
    crop=deepcopy(settings().crops['test-crop']);crop['recommendation_mappings']=[mapping]
    monkeypatch.setattr(settings(),'crops',{'test-crop':crop})
    snapshots=[]
    for months in (0,1):
        body=inputs(months)|dict(source_id='new',market_id=mapping['market_id'])
        body['values']['distance']=amount('100','km')
        body['values']['transport_rate']=amount('0','INR/vehicle-km')
        response=client.post(path,headers=headers,json=body)
        assert response.status_code==201,response.text
        snapshots.append(response.json()['id'])
    request=dict(radius_km='100',available_cash=amount('1000','INR'),options=[dict(snapshot_id=sid,
        expense_dates={name:amount(TODAY.isoformat(),'date') for name in
                       ('transport','commission','market_fee','labour','storage','storage_handling')}) for sid in snapshots])
    return client,factory,headers,record,path,mapping,request


def test_api_enforces_actual_source_mapping_and_forecast_sale_month_gates(api,tmp_path,monkeypatch):
    from app.evaluate_forecasts import persist_evaluation
    from app.forecast_models import source_watermark
    from test_forecasts import daily_records
    client,factory,headers,record,path,mapping,request=prepare_api(api,tmp_path,monkeypatch)
    route=f"/api/v1/harvests/{record['harvest']['id']}/crop-calculations"
    result=client.post(route,headers=headers,json=request)
    assert result.status_code==200,result.text
    result=result.json()
    assert len(result['ranked_snapshot_ids'])==1
    assert result['options'][0]['net_return']=='380.00'
    assert 'forecast' in result['options'][1]['reasons']
    with factory() as db:watermark=source_watermark(db)
    end=month_number(TODAY.replace(day=1))-1
    months={end-i:D(60) for i in range(84)}
    series=dict(source_id='new',market_id=mapping['market_id'],crop_id=mapping['commodity_id'],
        variety_id=mapping['variety_id'],grade=mapping['source_grade'],origin=mapping['origin'],unit='INR/quintal')
    persist_evaluation(factory,({**r,**series} for r in daily_records(months)),
                       dict(mode='database',import_watermark=watermark),utcnow())
    result=client.post(route,headers=headers,json=request).json()
    assert result['ranked_snapshot_ids']==[request['options'][1]['snapshot_id'],request['options'][0]['snapshot_id']]
    stored=result['options'][1]
    assert stored['net_return']=='1124.40'
    assert stored['provenance']['forecast']['horizon_months']==2
    assert stored['provenance']['forecast']['target_month']==stored['sale_date'][:7]+'-01'
    assert not result['recommendation_issued'] and result['profit_probability'] is None
    # A newly completed import invalidates forecasts without deleting prior keys.
    from app.market_models import MarketImportRun
    with factory.begin() as db:
        db.add(MarketImportRun(bundle_hash='synthetic-failed',status='failed',finished_at=utcnow()))
    assert len(client.post(route,headers=headers,json=request).json()['ranked_snapshot_ids'])==2
    with factory.begin() as db:
        db.add(MarketImportRun(bundle_hash='synthetic-completed',status='completed',finished_at=utcnow()))
    assert len(client.post(route,headers=headers,json=request).json()['ranked_snapshot_ids'])==1
    outsider,_=login(client,'9876543211')
    assert client.post(route,headers=outsider,json=request).status_code==403
    settings().crops['test-crop']['recommendation_mappings']=[]
    result=client.post(route,headers=headers,json=request).json()
    assert result['ranked_snapshot_ids']==[] and all('mapping' in r['reasons'] for r in result['options'])


def test_api_radius_stale_snapshots_and_conflicting_winners_fail_closed(api,tmp_path,monkeypatch):
    from app.import_market_data import import_bundle
    from test_market_import import bundle,source_row
    client,factory,headers,record,path,mapping,request=prepare_api(api,tmp_path,monkeypatch)
    route=f"/api/v1/harvests/{record['harvest']['id']}/crop-calculations"
    request['radius_km']='1'
    assert client.post(route,headers=headers,json=request).json()['ranked_snapshot_ids']==[]
    request['radius_km']='100'
    import_bundle(factory,bundle(tmp_path/'conflicts',new=[source_row('new',date=TODAY.isoformat()),
        source_row('new',date=TODAY.isoformat(),id='2',modal_price='21')]))
    result=client.post(route,headers=headers,json=request).json()
    assert result['ranked_snapshot_ids']==[]
    assert all('price' in r['reasons'] for r in result['options'])
    from app.models import Farm
    with factory.begin() as db:db.get(Farm,record['farm']['id']).vehicle_capacity_qtl=D(1)
    result=client.post(route,headers=headers,json=request).json()
    assert all('snapshot' in r['reasons'] for r in result['options'])


@pytest.mark.parametrize('age,supported,old',[(7,True,False),(8,True,True),(30,True,True),(31,False,False)])
def test_api_price_freshness_boundaries_preserve_warnings(api,tmp_path,monkeypatch,age,supported,old):
    client,_,headers,record,_,_,request=prepare_api(api,tmp_path,monkeypatch,age)
    route=f"/api/v1/harvests/{record['harvest']['id']}/crop-calculations"
    result=client.post(route,headers=headers,json=request).json()
    assert bool(result['ranked_snapshot_ids'])==supported
    if supported:
        assert ('old_price_8_to_30_days' in result['options'][0]['provenance']['warnings'])==old
    else:
        assert result['options'][0]['reasons']['price']=='price_over_30_days_or_missing_date'


def test_import_change_during_calculation_cancels_without_saving_success_audit(api,tmp_path,monkeypatch):
    from app.models import AuditLog
    client,factory,headers,record,_,_,request=prepare_api(api,tmp_path,monkeypatch)
    calls=iter([{'completed_runs':1},{'completed_runs':2}])
    monkeypatch.setattr('app.crop_calculator.source_watermark',lambda db:next(calls))
    response=client.post(f"/api/v1/harvests/{record['harvest']['id']}/crop-calculations",headers=headers,json=request)
    assert response.status_code==409 and response.json()['code']=='CALCULATION_STALE'
    with factory() as db:
        assert db.scalar(select(AuditLog.id).where(AuditLog.action=='CROP_CALCULATED')) is None

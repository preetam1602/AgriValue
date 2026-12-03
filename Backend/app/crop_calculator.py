"""Full-lot sell-now/one-month calculator. No probabilities or price inference."""
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal, ROUND_CEILING, ROUND_HALF_UP, localcontext
import json
import hashlib
from pathlib import Path
from typing import Literal

from fastapi import APIRouter, Depends, Query
from pydantic import Field, model_validator
from sqlalchemy import DateTime, ForeignKey, JSON, String, select
from sqlalchemy.orm import Mapped, mapped_column

from .clock import utcnow
from .config import settings
from .db import Base, session
from .forecast_models import source_watermark
from .forecasts import forecasts, last_run
from .market_models import Commodity, Market, PriceObservation, Variety
from .market_queries import current_records, latest_series, market_distance, serialize
from .models import Farm, Harvest
from .recommendation_inputs import (Amount, Evidence, Fact, InputSet, RecommendationInputSnapshot,
    Values, context_for, fingerprint, resolve_values, validate_inputs)
from .records import add_months, get
from .schemas import Input
from .security import audit, authorize, current_user, fail

router = APIRouter()
D = Decimal
VERSION = 'full-lot-v1'
SOURCE_SHA256 = hashlib.sha256(Path(__file__).read_bytes()).hexdigest()


class CropCalculationRun(Base):
    __tablename__ = 'crop_calculation_runs'
    id: Mapped[int] = mapped_column(primary_key=True)
    harvest_id: Mapped[int] = mapped_column(ForeignKey('harvests.id'))
    entered_by: Mapped[int] = mapped_column(ForeignKey('users.id'))
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    basis_hash: Mapped[str] = mapped_column(String(64))
    result: Mapped[dict] = mapped_column(JSON)


class PaymentDate(Input):
    value: date
    unit: Literal['date']
    evidence: Evidence


class OptionTerms(Input):
    snapshot_id: int = Field(gt=0)
    expense_dates: dict[Literal['transport','commission','market_fee','labour','storage',
                                'storage_handling','payment_finance'], PaymentDate] = Field(default_factory=dict)
    payment_finance_applicable: Fact | None = None
    payment_finance_cost: Amount | None = None


class CalculationRequest(Input):
    options: list[OptionTerms] = Field(min_length=1, max_length=500)
    radius_km: Decimal = Field(gt=0, le=500, max_digits=12, decimal_places=6)
    available_cash: Amount | None = None
    transport_budget: Amount | None = None

    @model_validator(mode='after')
    def distinct_and_provenance(self):
        if len({o.snapshot_id for o in self.options}) != len(self.options):
            raise ValueError('Duplicate input snapshots')
        items = [self.available_cash, self.transport_budget]
        for option in self.options:
            items.extend(option.expense_dates.values())
            items += [option.payment_finance_applicable, option.payment_finance_cost]
            if option.payment_finance_cost is not None and option.payment_finance_cost.unit != 'INR/lot':
                raise ValueError('Financing cost needs INR/lot')
        if any(item is not None and item.evidence.kind != 'farmer_input' for item in items):
            raise ValueError('Request cannot self-verify references')
        if any(item is not None and item.unit != 'INR' for item in (self.available_cash,self.transport_budget)):
            raise ValueError('Cash/budget need INR')
        return self


@dataclass
class Candidate:
    """Internal adapter output, never a public request accepting validated=True."""
    body: InputSet
    values: Values
    terms: OptionTerms | None
    context: dict
    price: Decimal | None = None
    support_gaps: dict = field(default_factory=dict)
    provenance: dict = field(default_factory=dict)


def money(value):
    return value.quantize(D('.01'), rounding=ROUND_HALF_UP)


def valid_term(item, start, end):
    return (item.evidence.effective_from <= start and
            (item.evidence.effective_to is None or item.evidence.effective_to >= end) and
            (item.evidence.verified_on is None or item.evidence.verified_on <= start))


def calculate_option(farm, harvest, candidate, as_of, waiting_base=None,
                     available_cash=None, transport_budget=None):
    body, values, terms = candidate.body, candidate.values, candidate.terms
    check = validate_inputs(body,values,farm,harvest,candidate.context,as_of,{})
    gaps = dict(check['input_gaps']) | candidate.support_gaps
    if body.storage_months not in (0,1):
        gaps['storage_months'] = 'only_sell_now_or_one_month_supported'
    quantity = body.quantity_qtl if body.quantity_qtl is not None else harvest.quantity_qtl
    if quantity != harvest.quantity_qtl:
        gaps['quantity'] = 'partial_sales_deferred'
    if candidate.price is None or not candidate.price.is_finite() or candidate.price <= 0:
        gaps.setdefault('price','missing_supported_positive_price')
    if harvest.cash_needed is not None and harvest.cash_needed_by is None:
        gaps['cash_need'] = 'missing_cash_deadline'
    result = dict(snapshot_id=terms.snapshot_id,source_id=body.source_id,market_id=body.market_id,
        storage_months=body.storage_months,sale_date=check['sale_date'],payment_date=check['payment_date'],
        status='unevaluable',reasons=gaps,provenance=candidate.provenance,
        assumptions=['Full harvest lot; alternatives are mutually exclusive.',
            'INR/quintal prices; loss is the declared FSD linear monthly loss.',
            'Date-level cash netting; intraday credit availability is not assessed.',
            'Waiting cost is FSD opportunity cost, not an assumed cash interest bill.'])
    if body.storage_months and values.waiting_applicable is not None and values.waiting_applicable.value:
        if waiting_base is None or waiting_base < 0:
            gaps['waiting_base'] = 'no_nonnegative_feasible_submitted_sell_now_base'
    if gaps:
        return result
    sale_date = date.fromisoformat(check['sale_date'])
    payment_date = date.fromisoformat(check['payment_date'])
    loss = values.loss_rate.value / 100 if body.storage_months else D(0)
    saleable = quantity * (1-loss)
    capacity = D(check['vehicle_capacity_qtl'])
    trips = int((saleable/capacity).to_integral_value(rounding=ROUND_CEILING))
    revenue = money(saleable*candidate.price)
    costs = dict(transport=money(D(trips)*values.distance.value*values.transport_rate.value*2),
        commission=money(revenue*values.commission.value/100),
        market_fee=money(revenue*values.market_fee.value/100),
        labour=money(saleable*values.labour.value),
        storage=money(quantity*values.storage_rate.value) if body.storage_months else D('0.00'),
        storage_handling=money(values.storage_handling.value) if body.storage_months else D('0.00'))
    waiting = (money(waiting_base*values.waiting_rate.value/100)
               if body.storage_months and values.waiting_applicable.value else D('0.00'))
    if values.payment_delay.value > 0:
        if terms.payment_finance_applicable is None:
            gaps['payment_finance'] = 'missing_delayed_payment_financing_applicability'
        elif not valid_term(terms.payment_finance_applicable,as_of,payment_date):
            gaps['payment_finance'] = 'financing_applicability_outside_effective_dates'
        elif terms.payment_finance_applicable.value:
            if terms.payment_finance_cost is None:
                gaps['payment_finance'] = 'missing_financing_cost'
            elif not valid_term(terms.payment_finance_cost,as_of,payment_date):
                gaps['payment_finance'] = 'financing_cost_outside_effective_dates'
    financing = (money(terms.payment_finance_cost.value) if values.payment_delay.value > 0 and
        terms.payment_finance_applicable is not None and terms.payment_finance_applicable.value and
        terms.payment_finance_cost is not None else None)
    # No delayed settlement, or explicit non-applicability, is structurally zero.
    if values.payment_delay.value == 0 or (terms.payment_finance_applicable is not None and
                                         not terms.payment_finance_applicable.value):
        financing = D('0.00')
    costs['payment_finance'] = financing
    for name,item in (('available_cash',available_cash),('transport_budget',transport_budget)):
        if item is not None and not valid_term(item,as_of,as_of):
            gaps[name] = 'outside_effective_dates'
    events = [(payment_date,revenue,'sale_receipt')]
    for name,cost in costs.items():
        if cost is None or cost == 0:
            continue
        term = terms.expense_dates.get(name)
        if term is None:
            gaps['expense_date:'+name] = 'missing_explicit_cost_payment_date'
        elif term.value < as_of or not valid_term(term,as_of,term.value):
            gaps['expense_date:'+name] = 'invalid_or_out_of_period_payment_date'
        else:
            events.append((term.value,-cost,name))
    result.update(quantity_qtl=str(quantity),saleable_quantity_qtl=str(saleable),price_per_qtl=str(candidate.price),
        trips=trips,revenue=str(revenue),costs={k:str(v) if v is not None else None for k,v in costs.items()},
        waiting_opportunity_cost=str(waiting),waiting_base=str(waiting_base) if waiting_base is not None else None)
    if gaps:
        return result
    cash_cost = sum(costs.values(),D(0))
    net_cash = revenue-cash_cost
    net_return = net_cash-waiting
    violations = {}
    if transport_budget is not None and costs['transport'] > transport_budget.value:
        violations['transport_budget'] = 'transport_cost_exceeds_declared_budget'
    if harvest.cash_needed is not None:
        deadline = harvest.cash_needed_by
        # Never spend later receipts, and reserve known option bills due later.
        cash_by_deadline = sum((value for day,value,_ in events if day <= deadline),D(0))
        later_bills = sum((-value for day,value,_ in events if day > deadline and value < 0),D(0))
        releasable = max(D(0),cash_by_deadline-later_bills)
        result['cash_available_for_need_by_deadline'] = str(releasable)
        if payment_date > deadline or releasable < harvest.cash_needed:
            violations['cash_need'] = 'option_cannot_release_required_net_cash_by_deadline'
        else:
            events.append((deadline,-harvest.cash_needed,'farmer_cash_need'))
    daily = {}
    for day,value,_ in events:
        daily[day] = daily.get(day,D(0))+value
    balance,minimum = D(0),D(0)
    for day,value in sorted(daily.items()):
        balance += value
        minimum = min(minimum,balance)
    funding = -minimum
    if funding > 0:
        if available_cash is None:
            gaps['available_cash'] = 'upfront_funding_not_declared'
        elif available_cash.value < funding:
            violations['available_cash'] = 'insufficient_declared_cash_for_dated_payments'
    result.update(net_cash_return=str(net_cash),net_return=str(net_return),
        minimum_initial_cash_required=str(funding),
        cash_events=[dict(date=day.isoformat(),amount=str(value),kind=kind) for day,value,kind in sorted(events)],
        formulas=dict(saleable='Q * (1 - loss_percent / 100)',revenue='saleable_quantity * supported_price',
            transport='ceil(saleable_quantity / vehicle_capacity) * one_way_km * rate * 2',
            storage='original_quantity * monthly_storage_rate + handling (one month only)',
            waiting='best feasible submitted sell-now net return * monthly waiting_percent / 100',
            net_return='revenue - itemized cash costs - waiting opportunity cost'))
    result['status'] = 'unevaluable' if gaps else ('infeasible' if violations else 'feasible')
    result['reasons'].update(violations)
    return result


def compare_options(farm,harvest,candidates,as_of,available_cash=None,transport_budget=None):
    with localcontext() as context:
        context.prec = 50
        now = [calculate_option(farm,harvest,c,as_of,available_cash=available_cash,transport_budget=transport_budget)
               for c in candidates if c.body.storage_months == 0]
        feasible_now = [r for r in now if r['status']=='feasible']
        base = max((D(r['net_return']) for r in feasible_now),default=None)
        stored = [calculate_option(farm,harvest,c,as_of,base,available_cash,transport_budget)
                  for c in candidates if c.body.storage_months != 0]
        results = now+stored
        ranked = sorted((r for r in results if r['status']=='feasible'),
            key=lambda r:(-D(r['net_return']),r['storage_months'],r['source_id'],r['market_id'],r['snapshot_id']))
        for rank,row in enumerate(ranked,1):
            row['rank'] = rank
        return dict(options=results,ranked_snapshot_ids=[r['snapshot_id'] for r in ranked],
            best_submitted_sell_now_net_return=str(base) if base is not None else None,
            ranking_basis='estimated_net_return_within_submitted_supported_candidates',
            recommendation_issued=False,profit_probability=None,
            explanation='Ranking is not a storage safety recommendation. Profit probability and the FSD risk rule are not evaluated.',
            deferred=['partial_sales','residue_integration','learned_model_selector'])


def mapped_series(db,harvest,body,as_of,sale_date):
    entries = settings().crops.get(harvest.crop,{}).get('recommendation_mappings',[])
    if not isinstance(entries,list) or any(not isinstance(e,dict) for e in entries):
        return None,'invalid_mapping_configuration'
    matches = [e for e in entries if all(e.get(k)==v for k,v in (
        ('harvest_variety',harvest.variety),('harvest_grade',harvest.grade),
        ('source_id',body.source_id),('market_id',body.market_id)))]
    if len(matches)!=1:
        return None,'missing_or_ambiguous_verified_mapping'
    entry = matches[0]
    try:
        evidence = Evidence.model_validate(entry['evidence'])
        if (evidence.kind!='verified_reference' or evidence.verified_on>as_of or
            evidence.effective_from>as_of or (evidence.effective_to is not None and evidence.effective_to<sale_date)):
            return None,'mapping_not_verified_for_option_dates'
        commodity = db.get(Commodity,entry['commodity_id'])
        variety = db.get(Variety,entry['variety_id'])
        if (not commodity or commodity.source_id!=body.source_id or not variety or
            variety.commodity_id!=commodity.id or not entry['source_grade'] or
            entry['unit']!='INR/quintal' or 'origin' not in entry):
            return None,'incompatible_or_incomplete_source_mapping'
    except (ValueError,KeyError,TypeError):
        return None,'invalid_mapping_configuration'
    return entry,None


def candidate_from_snapshot(db,harvest,farm,row,terms,as_of,instant,radius):
    body = InputSet.model_validate(row.inputs['request'])
    values = Values.model_validate(row.inputs['resolved_values'])
    context = context_for(farm,harvest)
    candidate = Candidate(body,values,terms,context)
    if row.context_hash!=fingerprint(context) or row.validation['as_of']!=as_of.isoformat():
        candidate.support_gaps['snapshot'] = 'stale_harvest_farm_cost_configuration_or_date'
    candidate.support_gaps.update({k:v for k,v in row.validation['input_gaps'].items() if k=='configuration' or
                                  v=='changed_storage_conditions_require_new_evidence'})
    candidate.provenance.update(input_snapshot_id=row.id,values=row.inputs['resolved_values'])
    return populate_support(db,harvest,farm,candidate,as_of,instant,radius)


def populate_support(db,harvest,farm,candidate,as_of,instant,radius):
    body,values = candidate.body,candidate.values
    market = db.get(Market,body.market_id) if body.market_id is not None else None
    if not market or market.source_id!=body.source_id:
        candidate.support_gaps['market'] = 'missing_or_cross_source_market'
        return candidate
    candidate.provenance['market_names']=market.names
    distance = market_distance(market.details,float(farm.latitude),float(farm.longitude))
    if distance is None or D(str(distance))>radius:
        candidate.support_gaps['radius'] = 'missing_conflicting_coordinates_or_outside_radius'
    elif values.distance is not None and values.distance.value+D('.001') < D(str(distance)):
        candidate.support_gaps['distance'] = 'quoted_distance_shorter_than_straight_line'
    sale_date = add_months(as_of,body.storage_months)
    mapping,error = mapped_series(db,harvest,body,as_of,sale_date)
    if error:
        candidate.support_gaps['mapping'] = error
        return candidate
    candidate.provenance.update(mapping=mapping,straight_line_distance_km=distance,distance_basis=body.distance_basis)
    query = current_records(market_id=body.market_id,crop_id=mapping['commodity_id'],
        variety_id=mapping['variety_id'],grade=mapping['source_grade'],unit='INR/quintal',source_id=body.source_id)
    query = query.where(PriceObservation.origin_key==mapping['origin'])
    observations = list(db.scalars(latest_series(query)))
    prices = serialize(db,observations,7,as_of=instant)
    candidate.provenance['reporting_dates'] = sorted({str(p['reporting_date']) for p in prices if p['reporting_date']})
    if len(prices)==1:
        candidate.provenance['current_price'] = prices[0]
    # Multiple surviving rows are ambiguous even when prices happen to agree.
    if len(prices)!=1 or not prices[0]['source_verified'] or not prices[0]['comparison_eligible']:
        candidate.support_gaps['price'] = 'missing_unverified_or_conflicting_latest_price'
        return candidate
    price = prices[0]
    if price['reporting_age_days'] is None or not 0<=price['reporting_age_days']<=30:
        candidate.support_gaps['price'] = 'price_over_30_days_or_missing_date'
        return candidate
    candidate.provenance['warnings'] = ['old_price_8_to_30_days'] if price['reporting_age_days']>7 else []
    if body.storage_months==0:
        candidate.price = D(price['modal_price'])
        return candidate
    response = forecasts(market_id=body.market_id,crop_id=mapping['commodity_id'],
        variety_id=mapping['variety_id'],grade=mapping['source_grade'],unit='INR/quintal',
        horizon_months=None,limit=500,offset=0,db=db)
    eligible = [p for p in response['items'] if p['series'].get('origin')==mapping['origin'] and
                p['series'].get('source_id')==body.source_id and
                p['target_month']==sale_date.replace(day=1)]
    if response['status']!='available' or len(eligible)!=1 or response['has_more']:
        candidate.support_gaps['forecast'] = 'no_unique_current_approved_forecast_for_sale_month'
    else:
        point = eligible[0]
        candidate.price = D(point['point_price'])
        candidate.provenance['forecast'] = {k:v for k,v in point.items() if k not in {'lower','upper','nominal_coverage'}}
        candidate.provenance['forecast_price_label'] = 'approved_monthly_point_estimate_not_P50_or_sale_day_guarantee'
    return candidate


def basis(db,farm,harvest):
    run = last_run(db)
    return dict(context=context_for(farm,harvest),import_watermark=source_watermark(db),
        forecast_run_id=run.id if run else None,calculator_sha256=SOURCE_SHA256,
        mappings_hash=fingerprint(settings().crops.get(harvest.crop,{}).get('recommendation_mappings',[])),
        as_of=(utcnow()+timedelta(hours=5,minutes=30)).date().isoformat())


def saved_output(row,current_basis):
    return dict(row.result,run_id=row.id,saved_at=row.created_at.replace(tzinfo=timezone.utc),entered_by=row.entered_by,
                requires_recalculation=row.basis_hash!=fingerprint(current_basis))


@router.get('/harvests/{harvest_id}/crop-comparison-context')
def comparison_context(harvest_id:int,radius_km:D=Query(D(100),gt=0,le=500),
        limit:int=Query(100,ge=1,le=500),offset:int=Query(0,ge=0),
        market_id:str|None=None,source_id:str|None=None,user=Depends(current_user),db=Depends(session)):
    harvest=get(db,Harvest,harvest_id)
    farm=get(db,Farm,harvest.farm_id)
    authorize(db,user,farm.owner_id)
    instant=utcnow();as_of=(instant+timedelta(hours=5,minutes=30)).date()
    context=context_for(farm,harvest)
    entries=settings().crops.get(harvest.crop,{}).get('recommendation_mappings',[])
    if not isinstance(entries,list) or any(not isinstance(e,dict) for e in entries):
        entries=[]
    matching=[e for e in entries if e.get('harvest_variety')==harvest.variety and e.get('harvest_grade')==harvest.grade]
    choices={}
    excluded=[]
    for entry in matching:
        try:
            body=InputSet(source_id=entry.get('source_id'),market_id=entry.get('market_id'))
        except ValueError:
            excluded.append('invalid_mapping_configuration');continue
        mapping,error=mapped_series(db,harvest,body,as_of,as_of)
        market=db.get(Market,body.market_id) if body.market_id else None
        if error or not market or market.source_id!=body.source_id:
            excluded.append(error or 'missing_or_cross_source_market');continue
        choices[market.id]=dict(id=market.id,source_id=market.source_id,names=market.names,
            distance_km=market_distance(market.details,float(farm.latitude),float(farm.longitude)))
    ordered=sorted(choices.values(),key=lambda m:(m['names'],m['source_id'],m['id']))
    status=('unsupported_crop' if not context['crop_active'] or not entries else
            'incompatible_variety_or_grade' if not matching else
            'no_verified_market_mapping' if not ordered else 'available')
    selected=None
    if market_id is not None or source_id is not None:
        if market_id not in choices or choices[market_id]['source_id']!=source_id:
            fail('VALIDATION_ERROR')
        actions=[]
        for months in (0,1):
            body=InputSet(source_id=source_id,market_id=market_id,storage_months=months)
            values,config_gaps,_=resolve_values(body,harvest)
            candidate=populate_support(db,harvest,farm,Candidate(body,values,None,context),as_of,instant,radius_km)
            check=validate_inputs(body,values,farm,harvest,context,as_of,config_gaps)
            actions.append(dict(storage_months=months,supported=not candidate.support_gaps,
                support_gaps=candidate.support_gaps,input_gaps=check['input_gaps'],
                values=values.model_dump(mode='json'),provenance=candidate.provenance,
                sale_date=check['sale_date']))
        selected=dict(market=choices[market_id],actions=actions)
    return dict(status=status,as_of=as_of.isoformat(),context=context,items=ordered[offset:offset+limit],
        has_more=len(ordered)>offset+limit,limit=limit,offset=offset,mapping_exclusions=excluded,selected=selected)


@router.get('/harvests/{harvest_id}/crop-calculations')
def calculation_history(harvest_id:int,before_id:int|None=Query(None,gt=0),limit:int=Query(100,ge=1,le=500),
                        user=Depends(current_user),db=Depends(session)):
    harvest=get(db,Harvest,harvest_id);farm=get(db,Farm,harvest.farm_id)
    authorize(db,user,farm.owner_id)
    query=select(CropCalculationRun).where(CropCalculationRun.harvest_id==harvest.id)
    if before_id is not None:query=query.where(CropCalculationRun.id<before_id)
    rows=list(db.scalars(query.order_by(CropCalculationRun.id.desc()).limit(limit+1)))
    return dict(items=[dict(run_id=r.id,saved_at=r.created_at.replace(tzinfo=timezone.utc),as_of=r.result['as_of'],
        feasible_options=len(r.result['ranked_snapshot_ids'])) for r in rows[:limit]],has_more=len(rows)>limit,
        next_before_id=rows[limit-1].id if len(rows)>limit else None)


@router.get('/harvests/{harvest_id}/crop-calculations/{run_id}')
def saved_calculation(harvest_id:int,run_id:int,user=Depends(current_user),db=Depends(session)):
    harvest=get(db,Harvest,harvest_id);farm=get(db,Farm,harvest.farm_id)
    authorize(db,user,farm.owner_id)
    row=get(db,CropCalculationRun,run_id)
    if row.harvest_id!=harvest.id:fail('NOT_FOUND',404)
    return saved_output(row,basis(db,farm,harvest))


@router.post('/harvests/{harvest_id}/crop-calculations')
def calculate_harvest(harvest_id:int,body:CalculationRequest,user=Depends(current_user),db=Depends(session)):
    harvest = get(db,Harvest,harvest_id)
    farm = get(db,Farm,harvest.farm_id)
    authorize(db,user,farm.owner_id,write=True)
    instant = utcnow()
    as_of = (instant+timedelta(hours=5,minutes=30)).date()
    before = source_watermark(db)
    initial_forecast = last_run(db)
    forecast_id = initial_forecast.id if initial_forecast is not None else None
    initial_context = fingerprint(context_for(farm,harvest))
    mappings_hash = fingerprint(settings().crops.get(harvest.crop,{}).get('recommendation_mappings',[]))
    candidates=[]
    for term in body.options:
        row = get(db,RecommendationInputSnapshot,term.snapshot_id)
        if row.harvest_id!=harvest.id:
            fail('NOT_FOUND',404)
        candidates.append(candidate_from_snapshot(db,harvest,farm,row,term,as_of,instant,body.radius_km))
    result = compare_options(farm,harvest,candidates,as_of,body.available_cash,body.transport_budget)
    db.refresh(farm)
    db.refresh(harvest)
    final_forecast = last_run(db)
    if (source_watermark(db)!=before or initial_context!=fingerprint(context_for(farm,harvest)) or
            (final_forecast.id if final_forecast is not None else None)!=forecast_id or
            (utcnow()+timedelta(hours=5,minutes=30)).date()!=as_of or
            mappings_hash!=fingerprint(settings().crops.get(harvest.crop,{}).get('recommendation_mappings',[]))):
        fail('CALCULATION_STALE',409)
    result.update(as_of=as_of.isoformat(),harvest_id=harvest.id,import_watermark=before,
        forecast_run_id=forecast_id,
        calculator_version=VERSION,calculator_sha256=SOURCE_SHA256,
        request=body.model_dump(mode='json'),context=context_for(farm,harvest),
        limitations=['Only submitted full-lot alternatives are compared; this is not an all-market optimum.',
                    'No recommended storage decision or profit probability is issued.'])
    result = json.loads(json.dumps(result,default=str))
    result['calculation_digest'] = fingerprint(result)
    captured_basis=dict(context=result['context'],import_watermark=before,forecast_run_id=forecast_id,
        calculator_sha256=SOURCE_SHA256,mappings_hash=mappings_hash,as_of=as_of.isoformat())
    row=CropCalculationRun(harvest_id=harvest.id,entered_by=user.id,result=result,
                           basis_hash=fingerprint(captured_basis))
    db.add(row);db.flush()
    audit(db,user.id,'CROP_CALCULATED','crop_calculation',row.id)
    db.commit()
    return saved_output(row,basis(db,farm,harvest))

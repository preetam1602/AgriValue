"""Append-only recommendation input preparation; no prices, ranking or net returns."""
from datetime import date, datetime, timedelta
from decimal import Decimal
import hashlib
import json
from typing import Literal

from fastapi import APIRouter, Depends
from pydantic import Field, StrictBool, StrictInt, field_validator, model_validator
from sqlalchemy import DateTime, ForeignKey, JSON, String
from sqlalchemy.orm import Mapped, mapped_column

from .clock import utcnow
from .config import settings
from .db import Base, session
from .models import Farm, Harvest
from .records import add_months, get, output
from .schemas import Input
from .security import audit, authorize, current_user, fail

router = APIRouter()


class Evidence(Input):
    kind: Literal['farmer_input', 'verified_reference']
    source: str = Field(min_length=1, max_length=1000)
    effective_from: date
    effective_to: date | None = None
    verified_by: str | None = Field(default=None, min_length=1, max_length=200)
    verified_on: date | None = None

    @field_validator('source', 'verified_by')
    @classmethod
    def nonblank(cls, value):
        if value is not None and not value.strip():
            raise ValueError('Blank provenance')
        return value

    @model_validator(mode='after')
    def dates_and_reference(self):
        if self.effective_to is not None and self.effective_to < self.effective_from:
            raise ValueError('Reversed effective dates')
        if self.kind == 'verified_reference' and (not self.verified_by or not self.verified_on):
            raise ValueError('Reference requires verification attribution/date')
        if self.kind == 'farmer_input' and (self.verified_by is not None or self.verified_on is not None):
            raise ValueError('Farmer assertions are not verified references')
        return self


class Amount(Input):
    value: Decimal = Field(ge=0, max_digits=18, decimal_places=6)
    unit: str = Field(min_length=1, max_length=40)
    evidence: Evidence

    @field_validator('value', mode='before')
    @classmethod
    def not_boolean(cls, value):
        if isinstance(value, bool):
            raise ValueError('Boolean is not an amount')
        return value


class Fact(Input):
    value: StrictBool
    unit: Literal['boolean']
    evidence: Evidence


class Period(Input):
    value: StrictInt = Field(ge=0, le=2147483647)
    unit: Literal['day', 'month']
    evidence: Evidence


class Conditions(Input):
    value: str = Field(min_length=1, max_length=1000)
    unit: Literal['description']
    evidence: Evidence

    @field_validator('value')
    @classmethod
    def nonblank(cls, value):
        if not value.strip():
            raise ValueError('Storage conditions must be described')
        return value


UNITS = {
    'storage_suitable': 'boolean', 'storage_conditions': 'description', 'storage_limit': 'month',
    'available_storage': 'qtl', 'loss_rate': 'percent/month', 'storage_rate': 'INR/qtl/month',
    'storage_handling': 'INR/lot', 'distance': 'km', 'transport_rate': 'INR/vehicle-km',
    'vehicle_capacity': 'qtl', 'commission': 'percent/revenue', 'market_fee': 'percent/revenue',
    'labour': 'INR/qtl', 'payment_delay': 'day', 'waiting_applicable': 'boolean',
    'waiting_rate': 'percent/month',
}


class Values(Input):
    storage_suitable: Fact | None = None
    storage_conditions: Conditions | None = None
    storage_limit: Period | None = None
    available_storage: Amount | None = None
    loss_rate: Amount | None = None
    storage_rate: Amount | None = None
    storage_handling: Amount | None = None
    distance: Amount | None = None
    transport_rate: Amount | None = None
    vehicle_capacity: Amount | None = None
    commission: Amount | None = None
    market_fee: Amount | None = None
    labour: Amount | None = None
    payment_delay: Period | None = None
    waiting_applicable: Fact | None = None
    waiting_rate: Amount | None = None

    @model_validator(mode='after')
    def units_and_percentages(self):
        for name, unit in UNITS.items():
            item = getattr(self, name)
            if item is not None and item.unit != unit:
                raise ValueError('Incorrect unit: ' + name)
            if item is not None and name in {'loss_rate', 'commission', 'market_fee'} and item.value > 100:
                raise ValueError('Percentage exceeds 100: ' + name)
        return self


class InputSet(Input):
    source_id: str | None = Field(default=None, min_length=1, max_length=80)
    market_id: str | None = Field(default=None, min_length=1, max_length=80)
    storage_months: StrictInt = Field(default=0, ge=0, le=6)
    quantity_qtl: Decimal | None = Field(default=None, gt=0, max_digits=16, decimal_places=6)
    distance_basis: Literal['road_quote', 'straight_line_estimate'] | None = None
    values: Values = Field(default_factory=Values)

    @model_validator(mode='after')
    def paired_identity(self):
        if (self.source_id is None) != (self.market_id is None):
            raise ValueError('Market and source must be supplied together')
        return self


class RecommendationInputSnapshot(Base):
    __tablename__ = 'recommendation_input_snapshots'
    id: Mapped[int] = mapped_column(primary_key=True)
    harvest_id: Mapped[int] = mapped_column(ForeignKey('harvests.id'))
    entered_by: Mapped[int] = mapped_column(ForeignKey('users.id'))
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    context_hash: Mapped[str] = mapped_column(String(64))
    context: Mapped[dict] = mapped_column(JSON)
    inputs: Mapped[dict] = mapped_column(JSON)
    validation: Mapped[dict] = mapped_column(JSON)


def fingerprint(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, default=str, separators=(',', ':')).encode()).hexdigest()


def context_for(farm, harvest):
    cfg = settings()
    crop = cfg.crops.get(harvest.crop, {})
    return dict(farm=json.loads(json.dumps(output(farm), default=str)),
                harvest=json.loads(json.dumps(output(harvest), default=str)),
                crop_active=bool(crop.get('active')), max_storage_months=cfg.max_storage_months,
                configured_profiles_hash=fingerprint(crop.get('recommendation_input_profiles', [])))


def resolve_values(body, harvest):
    # Configuration is a trusted, operator-managed reference catalogue. It is not
    # populated from document examples. Client references can never self-verify.
    if any(item is not None and item.evidence.kind != 'farmer_input'
           for item in (getattr(body.values, name) for name in UNITS)):
        fail('VALIDATION_ERROR')
    profiles = settings().crops.get(harvest.crop, {}).get('recommendation_input_profiles', [])
    scope = dict(crop=harvest.crop, variety=harvest.variety, grade=harvest.grade,
                 farm_id=harvest.farm_id, source_id=body.source_id, market_id=body.market_id)
    if not isinstance(profiles, list) or any(not isinstance(p, dict) or not set(scope).issubset(p) for p in profiles):
        return body.values, {'configuration': 'invalid_reference_profile'}, {}
    matching = [p for p in profiles if all(p[key] == value for key, value in scope.items())]
    supplied = body.values.model_dump(exclude_none=True, mode='json')
    if len(matching) > 1:
        return body.values, {'configuration': 'ambiguous_matching_profiles'}, {'conflicting_profiles': matching}
    configured = matching[0].get('values', {}) if matching else {}
    try:
        defaults = Values.model_validate(configured)
        if any(item is not None and item.evidence.kind != 'verified_reference'
               for item in (getattr(defaults, name) for name in UNITS)):
            raise ValueError('Configuration requires verified references')
        combined = defaults.model_dump(exclude_none=True, mode='json') | supplied
        gaps = {}
        if (defaults.storage_conditions is not None and body.values.storage_conditions is not None and
                defaults.storage_conditions.value != body.values.storage_conditions.value):
            for name in ('storage_suitable','storage_limit','available_storage','loss_rate','storage_rate','storage_handling'):
                if name in combined and name not in supplied:
                    combined.pop(name)
                    gaps[name] = 'changed_storage_conditions_require_new_evidence'
        return Values.model_validate(combined), gaps, defaults.model_dump(exclude_none=True, mode='json')
    except ValueError:
        # Invalid operator configuration must not enable an option.
        return body.values, {'configuration': 'invalid_reference_profile'}, configured


def validate_inputs(body, values, farm, harvest, context, as_of, configuration_gaps):
    sale_date = add_months(as_of, body.storage_months)
    quantity = body.quantity_qtl if body.quantity_qtl is not None else harvest.quantity_qtl
    gaps = dict(configuration_gaps)
    if not context['crop_active']:
        gaps['crop'] = 'inactive_or_unconfigured_crop'
    if body.source_id is None:
        gaps['market'] = 'missing_source_and_market'
    if quantity > harvest.quantity_qtl:
        gaps['quantity_qtl'] = 'exceeds_harvest_quantity'
    if sale_date > harvest.latest_sale_date or body.storage_months > context['max_storage_months']:
        gaps['sale_date'] = 'outside_harvest_or_configured_storage_limit'
    required = ['distance', 'transport_rate', 'commission', 'market_fee', 'labour', 'payment_delay']
    if body.distance_basis is None:
        gaps['distance_basis'] = 'missing_distance_basis'
    if body.storage_months:
        required += ['storage_suitable', 'storage_conditions', 'storage_limit', 'available_storage',
                     'loss_rate', 'storage_rate', 'storage_handling', 'waiting_applicable']
        if values.waiting_applicable is not None and values.waiting_applicable.value:
            required.append('waiting_rate')
    for name in required:
        if getattr(values, name) is None:
            gaps[name] = 'missing_essential_value'
    for name in required + (['vehicle_capacity'] if values.vehicle_capacity is not None else []):
        item = getattr(values, name)
        if item is None:
            continue
        start = as_of if name in {'storage_suitable','storage_conditions','storage_limit','available_storage',
                                  'loss_rate','storage_rate','storage_handling','waiting_applicable','waiting_rate'} else sale_date
        evidence = item.evidence
        if evidence.effective_from > start or (evidence.effective_to is not None and evidence.effective_to < sale_date):
            gaps[name] = 'outside_effective_dates_for_option'
        if evidence.verified_on is not None and evidence.verified_on > as_of:
            gaps[name] = 'reference_verification_is_in_future'
    vehicle = values.vehicle_capacity.value if values.vehicle_capacity is not None else farm.vehicle_capacity_qtl
    if vehicle <= 0:
        gaps['vehicle_capacity'] = 'missing_positive_transport_capacity'
    if body.storage_months:
        if values.storage_suitable is not None and not values.storage_suitable.value:
            gaps['storage_suitable'] = 'crop_not_suitable_for_declared_storage'
        if values.storage_limit is not None and body.storage_months > values.storage_limit.value:
            gaps['storage_limit'] = 'exceeds_evidenced_crop_storage_duration'
        if values.available_storage is not None:
            if values.available_storage.value > farm.storage_capacity_qtl:
                gaps['available_storage'] = 'exceeds_recorded_own_storage_capacity'
            elif quantity > values.available_storage.value:
                gaps['available_storage'] = 'insufficient_available_own_storage'
        if values.loss_rate is not None and values.loss_rate.value * body.storage_months >= 100:
            gaps['loss_rate'] = 'no_positive_sale_quantity_under_declared_linear_loss'
    payment_date = None
    if values.payment_delay is not None:
        try:
            payment_date = (sale_date + timedelta(days=values.payment_delay.value)).isoformat()
        except OverflowError:
            gaps['payment_delay'] = 'payment_date_out_of_calendar_range'
    pending = ['verified_crop_variety_grade_source_mapping', 'compatible_price_and_freshness',
               'market_radius_and_distance_eligibility', 'net_returns_and_cash_amount_coverage']
    if body.storage_months:
        pending += ['approved_horizon_forecast_and_storage_probability']
        if values.waiting_applicable is not None and values.waiting_applicable.value:
            pending.append('best_sell_now_net_return_waiting_cost_base')
    if values.payment_delay is not None and values.payment_delay.value > 0:
        pending.append('delayed_payment_financing_not_assumed')
    return dict(as_of=as_of.isoformat(), sale_date=sale_date.isoformat(), payment_date=payment_date,
        cash_needed_by=harvest.cash_needed_by.isoformat() if harvest.cash_needed_by else None,
        quantity_qtl=str(quantity), vehicle_capacity_qtl=str(vehicle),
        input_complete=not gaps, input_gaps=gaps, option_evaluable=False,
        option_status='unevaluable_missing_inputs' if gaps else 'unevaluated_dependencies_pending',
        pending_dependencies=pending, ranking_performed=False)


def snapshot_output(row, farm, harvest):
    today = (utcnow() + timedelta(hours=5, minutes=30)).date()
    return dict(id=row.id, harvest_id=row.harvest_id, entered_by=row.entered_by, created_at=row.created_at,
        context=row.context, inputs=row.inputs, validation=row.validation,
        requires_revalidation=row.context_hash != fingerprint(context_for(farm, harvest)) or
            row.validation['as_of'] != today.isoformat())


@router.post('/harvests/{harvest_id}/recommendation-inputs', status_code=201)
def save_inputs(harvest_id: int, body: InputSet, user=Depends(current_user), db=Depends(session)):
    harvest = get(db, Harvest, harvest_id)
    farm = get(db, Farm, harvest.farm_id)
    authorize(db, user, farm.owner_id, write=True)
    if body.market_id is not None:
        from .market_models import Market
        market = get(db, Market, body.market_id)
        if market.source_id != body.source_id:
            fail('VALIDATION_ERROR')
    context = context_for(farm, harvest)
    values, gaps, configured = resolve_values(body, harvest)
    today = (utcnow() + timedelta(hours=5, minutes=30)).date()
    validation = validate_inputs(body, values, farm, harvest, context, today, gaps)
    row = RecommendationInputSnapshot(harvest_id=harvest.id, entered_by=user.id,
        context_hash=fingerprint(context), context=context,
        inputs=dict(request=body.model_dump(mode='json'), resolved_values=values.model_dump(mode='json'),
                    configured_reference_values=configured), validation=validation)
    db.add(row)
    db.flush()
    audit(db, user.id, 'RECOMMENDATION_INPUTS_SAVED', 'recommendation_input', row.id)
    db.commit()
    return snapshot_output(row, farm, harvest)


@router.get('/harvests/{harvest_id}/recommendation-inputs/{snapshot_id}')
def read_inputs(harvest_id: int, snapshot_id: int, user=Depends(current_user), db=Depends(session)):
    harvest = get(db, Harvest, harvest_id)
    farm = get(db, Farm, harvest.farm_id)
    authorize(db, user, farm.owner_id)
    row = get(db, RecommendationInputSnapshot, snapshot_id)
    if row.harvest_id != harvest.id:
        fail('NOT_FOUND', 404)
    return snapshot_output(row, farm, harvest)

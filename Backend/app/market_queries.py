"""Read-only Karnataka market browsing with source-scoped, unmerged series."""
import json
import math
from datetime import date, datetime, timedelta, timezone
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy import and_, func, or_, select

from .clock import utcnow
from .db import session
from .import_market_data import latest_observations, normalized, prepared
from .market_models import Commodity, ImportRunObservation, Market, MarketAvailability, MarketCurrentObservation, MarketImportRun, MarketReadModelState, PriceObservation, Variety
from .market_source import PROVIDER, RESOURCE_ID, ENDPOINT
from .pagination import decode_cursor, encode_cursor, fail as cursor_error

router = APIRouter(prefix='/market-data')
PriceUnit = Literal['INR/quintal', 'INR/number', 'INR/unit', 'INR/bundle']


def current_records(market_id=None, crop_id=None, variety_id=None, grade=None,
                    unit=None, district=None, source_id=None, maintained=False):
    p = PriceObservation
    conditions = []
    for column, value in ((p.market_id, market_id), (p.commodity_id, crop_id),
                          (p.variety_id, variety_id), (p.grade_key, normalized(grade) if grade is not None else None),
                          (p.price_unit, unit), (p.source_id, source_id)):
        if value is not None:
            conditions.append(column == value)
    if crop_id is not None and market_id is None and not maintained:
        # The existing index starts with market_id, then commodity_id. Find
        # matching markets through that narrow index before reading price JSON.
        observed_markets = (select(p.market_id).where(p.commodity_id == crop_id)
                            .distinct().correlate(None))
        conditions.append(p.market_id.in_(observed_markets))
    if source_id is not None:
        # Use the existing market/source and market/commodity/date indexes.
        # A source-only predicate otherwise scanned every observation payload.
        conditions.append(p.market_id.in_(select(Market.id).where(Market.source_id == source_id)))
    # Scope the ranking by immutable key fields to avoid re-ranking the full
    # archive for every market/crop lookup. Mutable district labels stay outside
    # the ranking so corrections cannot resurrect an obsolete district version.
    query = (select(p).join(MarketCurrentObservation, MarketCurrentObservation.observation_id == p.id).where(*conditions)
             if maintained else latest_observations(*conditions))
    query = query.where(
        func.lower(func.trim(p.standardized_record['state_original'].as_string())) == 'karnataka')
    if district is not None:
        query = query.where(func.lower(func.trim(p.standardized_record['district_original'].as_string()))
                            == normalized(district))
    return query


def page(items, limit, offset):
    return dict(items=items[:limit], limit=limit, offset=offset, has_more=len(items) > limit)


def directory_availability(column, *, market_id=None, crop_id=None, district=None, source_id=None):
    """Read precomputed coverage; version selection happens at import commit."""
    a = MarketAvailability
    key = getattr(a, column.key)
    coverage = select(key.label('id'), func.min(a.first_date).label('first_date'),
                      func.max(a.last_date).label('last_date')).where(a.state_key == 'karnataka')
    for field, value in ((a.market_id, market_id), (a.commodity_id, crop_id), (a.source_id, source_id)):
        if value is not None:
            coverage = coverage.where(field == value)
    if source_id is not None:
        coverage = coverage.where(a.market_id.in_(select(Market.id).where(Market.source_id == source_id)))
    if district is not None:
        coverage = coverage.where(a.district_key == normalized(district))
    return coverage.group_by(key).subquery()


def market_coordinates(details):
    """Use a single unambiguous source coordinate; never infer from a name."""
    try:
        pairs = (json.loads(details['coordinates_json']) if 'coordinates_json' in details
                 else [[details.get('latitude'), details.get('longitude')]])
        if not isinstance(pairs, list):
            return None
        coordinates = set()
        for pair in pairs:
            if not isinstance(pair, (list, tuple)) or len(pair) != 2:
                continue
            try:
                if any(isinstance(value, bool) for value in pair):
                    continue
                lat, lon = map(float, pair)
                if math.isfinite(lat) and math.isfinite(lon) and -90 <= lat <= 90 and -180 <= lon <= 180:
                    coordinates.add((lat, lon))
            except (TypeError, ValueError, OverflowError):
                continue
        return next(iter(coordinates)) if len(coordinates) == 1 else None
    except (TypeError, ValueError):
        return None


def market_distance(details, latitude, longitude):
    coordinates = market_coordinates(details)
    if coordinates is None:
        return None
    try:
        lat, lon = coordinates
        a, b = math.radians(latitude), math.radians(lat)
        h = math.sin((b-a)/2)**2 + math.cos(a)*math.cos(b)*math.sin(math.radians(lon-longitude)/2)**2
        return 6371 * 2 * math.asin(math.sqrt(min(1, max(0, h))))
    except (KeyError, TypeError, ValueError):
        return None


@router.get('/markets')
def markets(district: str | None = None, source_id: str | None = None,
            crop_id: str | None = None, latitude: float | None = Query(None, ge=-90, le=90, allow_inf_nan=False),
            longitude: float | None = Query(None, ge=-180, le=180, allow_inf_nan=False),
            radius_km: float | None = Query(None, gt=0, le=50, allow_inf_nan=False), limit: int = Query(100, ge=1, le=500),
            offset: int = Query(0, ge=0), db=Depends(session)):
    availability = directory_availability(PriceObservation.market_id, district=district,
                                          source_id=source_id, crop_id=crop_id)
    if (latitude is None) != (longitude is None) or (radius_km is not None and latitude is None):
        raise HTTPException(400, detail={'code': 'VALIDATION_ERROR'})
    statement = (select(Market, availability.c.first_date, availability.c.last_date)
                      .join(availability, availability.c.id == Market.id)
                      .order_by(Market.id))
    coverage = {}
    if latitude is None:
        rows = db.execute(statement.offset(offset).limit(limit + 1))
    else:
        located = [(m, first, last, market_distance(m.details, latitude, longitude))
                   for m, first, last in db.execute(statement)]
        effective_radius = radius_km if radius_km is not None else 5
        coverage = dict(radius_km=effective_radius, total_markets=len(located),
                        markets_with_coordinates=sum(row[3] is not None for row in located),
                        markets_without_coordinates=sum(row[3] is None for row in located))
        located = sorted((row for row in located if row[3] is not None and row[3] <= effective_radius), key=lambda row: (row[3], row[0].id))
        rows = [(m, first, last) for m, first, last, distance in located[offset:offset + limit + 1]]
    result = page([dict(id=m.id, distance_km=market_distance(m.details, latitude, longitude) if latitude is not None else None, source_id=m.source_id, names=m.names,
                      districts=(json.loads(m.details['districts_json']) if 'districts_json' in m.details
                                 else [m.details['district_original']] if m.details.get('district_original') else []),
                      quality_flags=list(filter(None, m.details.get('identity_flags', '').split(';'))),
                      first_reporting_date=first, latest_reporting_date=last)
                 for m, first, last in rows], limit, offset)
    return dict(result, **coverage)


def available(db, model, availability, limit, offset):
    rows = db.execute(select(model, availability.c.first_date, availability.c.last_date)
                      .join(availability, availability.c.id == model.id)
                      .order_by(model.id).offset(offset).limit(limit + 1))
    return page([dict(id=item.id, names=item.names, first_reporting_date=first, latest_reporting_date=last,
                      **({'source_id': item.source_id,
                          'quality_flags': list(filter(None, item.details.get('identity_flags', '').split(';')))}
                         if model is Commodity else {'crop_id': item.commodity_id, 'name_key': item.name_key,
                             'quality_flags': [] if item.name_key else ['unknown_variety']}))
                 for item, first, last in rows], limit, offset)


@router.get('/crops')
def crops(market_id: str | None = None, district: str | None = None, source_id: str | None = None,
          limit: int = Query(100, ge=1, le=500), offset: int = Query(0, ge=0), db=Depends(session)):
    return available(db, Commodity, directory_availability(PriceObservation.commodity_id,
                     market_id=market_id, district=district, source_id=source_id), limit, offset)


@router.get('/varieties')
def varieties(crop_id: str, market_id: str | None = None, limit: int = Query(100, ge=1, le=500),
              offset: int = Query(0, ge=0), db=Depends(session)):
    return available(db, Variety, directory_availability(PriceObservation.variety_id,
                     market_id=market_id, crop_id=crop_id), limit, offset)


def latest_series(query):
    """Keep all ties on the latest reporting day, including invalid/conflicting rows."""
    p = PriceObservation
    ids = query.with_only_columns(p.id).subquery()
    ranked = select(p.id, func.dense_rank().over(
        partition_by=(p.source_id, p.market_id, p.commodity_id, p.variety_id, p.grade_key,
                      p.origin_key, func.coalesce(p.price_unit,
                          p.standardized_record['price_unit_original'].as_string())),
        order_by=p.price_date.desc().nullslast()).label('position')).where(p.id.in_(select(ids.c.id))).subquery()
    return select(p).where(p.id.in_(select(ranked.c.id).where(ranked.c.position == 1)))


def verify_source_observation(observation, membership, imported):
    """Reconstruct the appropriate source adapter; compare values and row lineage."""
    try:
        if observation.source_id == PROVIDER:
            from .collect_market_prices import convert
            manifest = imported.manifest
            if (manifest.get('provider') != PROVIDER or manifest.get('resource_id') != RESOURCE_ID
                    or manifest.get('endpoint') != ENDPOINT
                    or manifest.get('snapshot_sha256') != membership.source_file_sha256):
                return False
            expected, row, _ = convert(membership.raw_record, manifest['snapshot_sha256'],
                                       membership.source_record_number, imported.id)
            if not all(getattr(membership, key) == value for key, value in row.items()
                       if key not in {'duplicate_in_run', 'conflicting_in_run'}):
                return False
        else:
            record = dict(observation.standardized_record, observation_id=membership.source_observation_id,
                          source_file_sha256=membership.source_file_sha256,
                          source_record_number=str(membership.source_record_number),
                          source_record_id=membership.source_record_id,
                          source_payload_sha256=membership.source_payload_sha256)
            expected, _, _ = prepared(record, dict(record, raw_record_json=json.dumps(
                membership.raw_record, ensure_ascii=False, separators=(',', ':'))),
                {s['source_id']: s for s in imported.manifest['sources']},
                {'market': {observation.market_id: observation.source_id},
                 'commodity': {observation.commodity_id: observation.source_id}}, imported.id)
        return all(getattr(observation, key) == value for key, value in expected.items()
                   if key != 'first_import_run_id')
    except (ValueError, KeyError, TypeError):
        return False


def serialize(db, observations, stale_after_days, as_of=None):
    """Recheck each returned value against its retained original source records."""
    if not observations:
        return []
    p, link, run = PriceObservation, ImportRunObservation, MarketImportRun
    ranked = (select(link.observation_id, link.run_id, func.dense_rank().over(
        partition_by=p.record_key, order_by=(run.finished_at.desc(), run.id.desc())).label('position'))
        .select_from(p).join(link, link.observation_id == p.id).join(run, run.id == link.run_id)
        .where(p.record_key.in_([o.record_key for o in observations]), run.status == 'completed').subquery())
    memberships = db.execute(select(link, run).join(run, run.id == link.run_id).where(
        link.observation_id.in_([o.id for o in observations]),
        select(ranked.c.observation_id).where(ranked.c.position == 1,
            ranked.c.observation_id == link.observation_id, ranked.c.run_id == link.run_id).exists()))
    provenance = {}
    for membership, imported in memberships:
        provenance.setdefault(membership.observation_id, []).append((membership, imported))
    today = ((as_of or utcnow()).replace(tzinfo=timezone.utc) + timedelta(hours=5, minutes=30)).date()
    result = []
    for observation in observations:
        links = provenance.get(observation.id, [])
        verified = bool(links)
        flags = set(observation.quality_flags)
        originals = []
        for membership, imported in links:
            verified = verify_source_observation(observation, membership, imported) and verified
            if membership.duplicate_in_run:
                flags.add('duplicate_in_run')
            if membership.conflicting_in_run:
                flags.add('conflicting_in_run')
            source = next((s for s in imported.manifest.get('sources', [])
                           if s.get('source_id') == membership.source_id), {})
            originals.append(dict(import_run_id=imported.id,
                imported_at=imported.finished_at.replace(tzinfo=timezone.utc) if imported.finished_at else None,
                source_file=source.get('path') or imported.manifest.get('endpoint'),
                source_observation_id=membership.source_observation_id,
                source_record_number=membership.source_record_number, source_record_id=membership.source_record_id,
                source_file_sha256=membership.source_file_sha256, source_payload_sha256=membership.source_payload_sha256,
                raw_record=membership.raw_record))
        if not verified:
            flags.add('source_verification_failed')
        age = (today - observation.price_date).days if observation.price_date else None
        if age is None:
            flags.add('missing_reporting_date')
        elif age < 0:
            flags.add('future_reporting_date')
        elif age > stale_after_days:
            flags.add('stale_reporting_date')
        if not observation.grade_key:
            flags.add('unknown_grade')
        if not observation.standardized_record.get('variety_key'):
            flags.add('unknown_variety')
        if not observation.price_unit:
            flags.add('unknown_price_unit')
        if not observation.price_checks_passed:
            flags.add('price_checks_failed')
        blocked = {'source_verification_failed', 'conflicting_in_run', 'future_reporting_date',
                   'missing_reporting_date', 'unknown_grade', 'unknown_variety', 'unknown_price_unit',
                   'price_checks_failed'}
        result.append(dict(observation_id=observation.id, source_id=observation.source_id,
            market_id=observation.market_id, crop_id=observation.commodity_id, variety_id=observation.variety_id,
            market_name=observation.standardized_record.get('market_name_original'),
            district=observation.standardized_record.get('district_original'),
            crop_name=observation.standardized_record.get('commodity_name_original'),
            variety_name=observation.standardized_record.get('variety_original'),
            grade=observation.grade_key, origin=observation.origin_key, unit=observation.price_unit,
            reporting_date=observation.price_date, reporting_age_days=age,
            min_price=str(observation.min_price) if observation.min_price is not None else None,
            max_price=str(observation.max_price) if observation.max_price is not None else None,
            modal_price=str(observation.modal_price) if observation.modal_price is not None else None,
            price_checks_passed=observation.price_checks_passed, quality_flags=sorted(flags),
            source_verified=verified, comparison_eligible=not bool(flags & blocked), provenance=originals))
    return result


def price_generation(db):
    row = db.execute(select(MarketReadModelState.generation, MarketReadModelState.updated_at)
                     .where(MarketReadModelState.id == 1)).first()
    if row is None:
        cursor_error('PAGINATION_UNAVAILABLE', 503)
    return [row.generation, row.updated_at.isoformat()]


def prices(db, query, limit, offset, stale_after_days, *, pagination='offset', cursor=None, scope=None):
    use_cursor = pagination == 'cursor' or cursor is not None
    as_of = utcnow()
    generation = None
    boundary_values = None
    if use_cursor:
        if offset:
            cursor_error()
        scope = dict(scope or {}, limit=limit, stale_after_days=stale_after_days)
        generation = price_generation(db)
        if cursor:
            payload = decode_cursor(cursor, scope)
            if payload.get('generation') != generation:
                cursor_error('CURSOR_STALE', 409)
            try:
                as_of = datetime.fromisoformat(payload['as_of'])
                boundary_values = payload['last']
                if boundary_values is not None:
                    day, market, observation = boundary_values
                    if not isinstance(market, str) or not isinstance(observation, str):
                        raise ValueError()
                    p = PriceObservation
                    after_id = or_(p.market_id > market, and_(p.market_id == market, p.id > observation))
                    if day is None:
                        boundary = and_(p.price_date.is_(None), after_id)
                    else:
                        day = date.fromisoformat(day)
                        boundary = or_(p.price_date < day, p.price_date.is_(None), and_(p.price_date == day, after_id))
                    query = query.where(boundary)
            except (KeyError, TypeError, ValueError):
                cursor_error()
    if not use_cursor:
        query = query.offset(offset)
    observations = list(db.scalars(query.order_by(PriceObservation.price_date.desc().nullslast(),
        PriceObservation.market_id, PriceObservation.id).limit(limit + 1)))
    response = page(serialize(db, observations[:limit], stale_after_days, as_of=as_of), limit, offset)
    response['has_more'] = len(observations) > limit
    response['stale_after_days'] = stale_after_days
    response['as_of'] = as_of.replace(tzinfo=timezone.utc)
    if use_cursor:
        if price_generation(db) != generation:
            cursor_error('CURSOR_STALE', 409)
        selected = observations[:limit]
        last = selected[-1] if selected else None
        response['next_cursor'] = encode_cursor(scope, generation=generation, as_of=as_of.isoformat(),
            last=[last.price_date.isoformat() if last.price_date else None, last.market_id, last.id]) if response['has_more'] else None
        response['page_cursor'] = encode_cursor(scope, generation=generation, as_of=as_of.isoformat(), last=boundary_values)
        response['snapshot'] = generation
        response['pagination'] = 'cursor'
    return response


@router.get('/prices/latest')
def latest(market_id: str | None = None, crop_id: str | None = None, variety_id: str | None = None,
           grade: str | None = None, unit: PriceUnit | None = None,
           district: str | None = None, source_id: str | None = None,
           stale_after_days: int = Query(7, ge=0, le=3650),
           limit: int = Query(100, ge=1, le=500), offset: int = Query(0, ge=0), pagination: Literal['offset', 'cursor'] = 'offset',
           cursor: str | None = Query(None, max_length=4096), db=Depends(session)):
    return prices(db, latest_series(current_records(market_id, crop_id, variety_id, grade, unit,
                                                    district, source_id, maintained=pagination == 'cursor' or cursor is not None)), limit, offset, stale_after_days, pagination=pagination, cursor=cursor,
                  scope=dict(route='latest', market_id=market_id, crop_id=crop_id, variety_id=variety_id,
                             grade=normalized(grade) if grade is not None else None, unit=unit,
                             district=normalized(district) if district is not None else None, source_id=source_id))


@router.get('/prices/history')
def history(market_id: str, crop_id: str, variety_id: str, grade: str, unit: PriceUnit,
            start_date: date | None = None, end_date: date | None = None,
            stale_after_days: int = Query(7, ge=0, le=3650),
            limit: int = Query(100, ge=1, le=500), offset: int = Query(0, ge=0), pagination: Literal['offset', 'cursor'] = 'offset',
           cursor: str | None = Query(None, max_length=4096), db=Depends(session)):
    if start_date and end_date and start_date > end_date:
        raise HTTPException(400, detail={'code': 'VALIDATION_ERROR'})
    query = current_records(market_id, crop_id, variety_id, grade, unit, maintained=pagination == 'cursor' or cursor is not None)
    if start_date:
        query = query.where(PriceObservation.price_date >= start_date)
    if end_date:
        query = query.where(PriceObservation.price_date <= end_date)
    return prices(db, query, limit, offset, stale_after_days, pagination=pagination, cursor=cursor,
                  scope=dict(route='history', market_id=market_id, crop_id=crop_id, variety_id=variety_id,
                             grade=normalized(grade), unit=unit, start_date=str(start_date), end_date=str(end_date)))


@router.get('/prices/compare')
def compare(crop_id: str, variety_id: str, grade: str = Query(min_length=1), unit: PriceUnit = Query(),
            origin: str = '', reporting_date: date | None = None,
            stale_after_days: int = Query(7, ge=0, le=3650),
            limit: int = Query(100, ge=1, le=500), offset: int = Query(0, ge=0), pagination: Literal['offset', 'cursor'] = 'offset',
           cursor: str | None = Query(None, max_length=4096), db=Depends(session)):
    # Required exact source-scoped IDs and categories prevent accidental cross-crop,
    # cross-variety, grade or unit aggregation. Origin is also held constant.
    if not normalized(grade) or normalized(grade) in {'na', 'n/a', 'nan', 'null', 'none'}:
        raise HTTPException(400, detail={'code': 'VALIDATION_ERROR'})
    query = current_records(crop_id=crop_id, variety_id=variety_id, grade=grade, unit=unit,
                            maintained=pagination == 'cursor' or cursor is not None).where(
        PriceObservation.origin_key == normalized(origin))
    if reporting_date:
        query = query.where(PriceObservation.price_date == reporting_date)
    selected = latest_series(query)
    response = prices(db, selected, limit, offset, stale_after_days, pagination=pagination, cursor=cursor,
                      scope=dict(route='compare', crop_id=crop_id, variety_id=variety_id, grade=normalized(grade),
                                 unit=unit, origin=normalized(origin), reporting_date=str(reporting_date)))
    candidates = selected.subquery()
    response['reporting_dates_differ'] = db.scalar(select(
        func.count(func.distinct(candidates.c.price_date)))) > 1
    response['compatibility'] = dict(crop_id=crop_id, variety_id=variety_id,
                                     grade=normalized(grade), unit=unit, origin=normalized(origin))
    # Keep excluded records reviewable, but never rank or aggregate them as comparable prices.
    response['excluded'] = [r for r in response['items'] if not r['comparison_eligible']]
    response['items'] = [r for r in response['items'] if r['comparison_eligible']]
    if 'snapshot' in response and price_generation(db) != response['snapshot']:
        cursor_error('CURSOR_STALE', 409)
    return response

"""Only completed, current, evaluated and approved horizons are public forecasts."""
from datetime import date, timedelta, timezone

from fastapi import APIRouter, Depends, Query
from sqlalchemy import select

from .clock import utcnow
from .db import session
from .forecast_engine import ENGINE_SHA256, VERSION, month_date, month_number
from .import_market_data import normalized
from .forecast_models import ForecastEvaluation, ForecastPoint, ForecastRun, source_watermark
from .market_queries import PriceUnit

router = APIRouter(prefix='/market-data/forecasts')


def last_run(db):
    return db.scalar(select(ForecastRun).where(ForecastRun.status == 'completed')
                     .order_by(ForecastRun.generated_at.desc(), ForecastRun.id.desc()).limit(1))


def filters(query, market_id, crop_id, variety_id, grade, unit):
    for key, value in (('market_id', market_id), ('crop_id', crop_id), ('variety_id', variety_id),
                       ('grade', normalized(grade) if grade is not None else None), ('unit', unit)):
        if value is not None:
            query = query.where(ForecastEvaluation.series[key].as_string() == value)
    return query


@router.get('/evaluations')
def evaluations(market_id: str | None = None, crop_id: str | None = None,
                variety_id: str | None = None, grade: str | None = None, unit: PriceUnit | None = None,
                limit: int = Query(100, ge=1, le=500), offset: int = Query(0, ge=0), db=Depends(session)):
    run = last_run(db)
    if run is None:
        return dict(items=[], has_more=False, limit=limit, offset=offset, status='not_evaluated')
    query = filters(select(ForecastEvaluation).where(ForecastEvaluation.run_id == run.id),
                    market_id, crop_id, variety_id, grade, unit)
    rows = list(db.scalars(query.order_by(ForecastEvaluation.series_key).offset(offset).limit(limit + 1)))
    return dict(run_id=run.id, generated_at=run.generated_at.replace(tzinfo=timezone.utc),
        engine_version=run.engine_version, model_versions=run.model_versions, policy=run.policy,
        input_snapshot=run.input_snapshot, summary=run.summary, limit=limit, offset=offset,
        has_more=len(rows) > limit, items=[dict(series=r.series, eligibility=r.eligibility, horizons=r.horizons)
                                          for r in rows[:limit]])


@router.get('')
def forecasts(market_id: str | None = None, crop_id: str | None = None,
              variety_id: str | None = None, grade: str | None = None, unit: PriceUnit | None = None,
              horizon_months: int | None = Query(None, ge=1, le=6),
              limit: int = Query(100, ge=1, le=500), offset: int = Query(0, ge=0), db=Depends(session)):
    result = dict(items=[], limit=limit, offset=offset, has_more=False)
    run = last_run(db)
    if run is None:
        return dict(result, status='not_evaluated')
    watermark = source_watermark(db)
    if (run.engine_version != VERSION or run.input_snapshot.get('engine_sha256') != ENGINE_SHA256 or
            run.input_snapshot.get('mode') != 'database' or
            run.input_snapshot.get('import_watermark') != watermark):
        return dict(result, status='reevaluation_required', run_id=run.id)
    today = (utcnow() + timedelta(hours=5, minutes=30)).date()
    last_complete = month_date(month_number(today) - 1).isoformat()
    query = filters(select(ForecastPoint, ForecastEvaluation).join(ForecastEvaluation,
        ForecastEvaluation.id == ForecastPoint.evaluation_id).where(ForecastEvaluation.run_id == run.id,
        ForecastEvaluation.eligibility['last_month'].as_string() == last_complete,
        ForecastPoint.target_month >= month_date(month_number(today))), market_id, crop_id, variety_id, grade, unit)
    if horizon_months is not None:
        query = query.where(ForecastPoint.horizon_months == horizon_months)
    rows = list(db.execute(query.order_by(ForecastEvaluation.series_key, ForecastPoint.horizon_months)
                           .offset(offset).limit(limit + 1)))
    for point, evaluation in rows[:limit]:
        # Recheck the persisted gate instead of trusting a price row alone.
        supported = any(h['horizon_months'] == point.horizon_months and h['supported']
                        and h['model_version'] == point.model_version for h in evaluation.horizons)
        if not evaluation.eligibility['eligible'] or not supported:
            continue
        result['items'].append(dict(series=evaluation.series, run_id=run.id,
            generated_at=run.generated_at.replace(tzinfo=timezone.utc), model=point.model,
            model_version=point.model_version, data_through=evaluation.eligibility['last_month'],
            target_month=point.target_month, horizon_months=point.horizon_months,
            point_price=str(point.point_price), lower=str(point.lower), upper=str(point.upper),
            nominal_coverage=run.policy['nominal_coverage']))
    result['has_more'] = len(rows) > limit
    result['status'] = 'available' if result['items'] else 'withheld'
    return result

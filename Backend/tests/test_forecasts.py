from datetime import date, datetime
from decimal import Decimal

import pytest
from sqlalchemy import func, select

from app.evaluate_forecasts import bundle_records, evaluate_database, persist_evaluation
from app.forecast_engine import (MODELS, MonthlySeries, evaluate_months, interval, month_date,
                                 month_number, predict)
from app.forecast_models import ForecastEvaluation, ForecastPoint, ForecastRun, source_watermark
from app.import_market_data import import_bundle
from app.market_models import MarketImportRun
from test_market_import import bundle

NOW = datetime(2026, 11, 25, 12)
SERIES = dict(source_id='test', market_id='market', crop_id='crop', variety_id='variety',
              grade='faq', unit='INR/quintal', origin='')


def months(count=84, value=lambda i: 100):
    end = month_number(date(2026, 10, 1))
    return {end - count + 1 + i: Decimal(str(value(i))) for i in range(count)}


def daily_records(values=None):
    values = values or months()
    for month, value in values.items():
        for day in range(1, 6):
            reporting_date = month_date(month).replace(day=day)
            yield dict(SERIES, observation_id=f'{month}-{day}', reporting_date=reporting_date.isoformat(),
                       comparison_eligible=True, modal_price=str(value))


def eligible(values=None):
    return dict(eligible=True, stale=False)


def test_compatible_daily_aggregation_and_eligibility():
    series = MonthlySeries(SERIES, NOW.date())
    for row in daily_records():
        series.add(row)
    values, eligibility = series.finish()
    assert eligibility['eligible'] and len(values) == 84
    assert all(v == Decimal('100') for v in values.values())
    assert eligibility['missing_fraction'] == 0 and not eligibility['stale']
    # One conflicting day leaves only four observed days, so the month is absent.
    row = next(daily_records())
    series.add(row)
    values, eligibility = series.finish()
    assert len(values) == 83 and eligibility['excluded_records']['ambiguous_day'] == 2
    unknown = MonthlySeries(dict(SERIES, grade='', unit=None), NOW.date())
    for row in daily_records(months(12)):
        unknown.add(dict(row, comparison_eligible=False))
    _, eligibility = unknown.finish()
    assert not eligibility['eligible']
    assert {'unknown_grade', 'unknown_unit', 'insufficient_monthly_history'} <= set(eligibility['flags'])


def test_baselines_and_challengers_have_known_predictions():
    values = [Decimal('100')] * 36
    for model in MODELS:
        assert predict(values, 6, model) == pytest.approx(100)
    seasonal = [Decimal(100 + i % 12 * 10) for i in range(48)]
    assert predict(seasonal, 1, 'last_price') == 210
    assert predict(seasonal, 1, 'seasonal') == 100
    assert predict(seasonal, 6, 'seasonal') == 150
    assert predict(seasonal, 1, 'holt_winters') == pytest.approx(100)
    assert interval(100, list(range(19))) is None


def test_trend_challenger_must_beat_baselines_on_held_out_targets():
    reports, forecasts = evaluate_months(months(96, lambda i: 100 + i * 2), eligible())
    assert len(forecasts) == 6
    for report in reports:
        assert report['selected_model'] == 'holt_winters' and report['supported']
        assert report['models']['holt_winters']['test']['mae'] < report['models']['last_price']['test']['mae']


def test_chronological_backtests_and_intervals_have_no_future_errors():
    values = months(96, lambda i: 100 + i * .5 + (i % 12) * 2)
    reports, _ = evaluate_months(values, eligible())
    changed = dict(values)
    changed[max(changed)] *= 2
    revised, _ = evaluate_months(changed, eligible())
    for before, after in zip(reports, revised):
        assert before['selected_model'] == after['selected_model']  # holdout cannot select a model
        for model in MODELS:
            traces = before['models'][model]['backtest']
            assert len(traces) == 12
            assert traces[:-1] == after['models'][model]['backtest'][:-1]
            for fold in traces:
                assert fold['origin_month'] < fold['target_month']
                assert fold['calibration_last_target'] <= fold['origin_month']
                assert fold['calibration_n'] >= 20
                assert fold['interval'] is not None
        assert before['selection_start'] < before['test_start'] <= before['test_end']


def test_missing_months_are_unfilled_and_scored_on_common_targets():
    values = months(96, lambda i: 100 + i % 12)
    del values[sorted(values)[-3]]
    reports, _ = evaluate_months(values, eligible())
    for report in reports:
        assert len({m['test']['n'] for m in report['models'].values()}) == 1
        assert report['models']['seasonal']['test']['n'] <= 11
    sparse = MonthlySeries(SERIES, NOW.date())
    source = months()
    for m in list(source)[::2]:
        del source[m]
    for row in daily_records(source):
        sparse.add(row)
    _, eligibility = sparse.finish()
    assert 'too_many_missing_months' in eligibility['flags']


def test_per_horizon_gates_withhold_short_stale_and_inaccurate_series():
    reports, forecasts = evaluate_months(months(), eligible())
    assert len(forecasts) == 6
    assert all(r['supported'] for r in reports)
    assert all(r['models'][r['selected_model']]['test']['mae'] == 0 for r in reports)
    assert all(r['models'][r['selected_model']]['test']['coverage'] == 1 for r in reports)
    short, forecasts = evaluate_months(months(36), eligible())
    assert forecasts == [] and all('insufficient_backtest_targets' in r['flags'] for r in short)
    stale, forecasts = evaluate_months(months(), dict(eligible=True, stale=True))
    assert forecasts == [] and all('stale_latest_month' in r['flags'] for r in stale)
    noisy = months(96, lambda i: 100 if i < 84 else (10 if i % 2 else 400))
    reports, forecasts = evaluate_months(noisy, eligible())
    # A period-two signal may support a two-month horizon while failing one month.
    assert not reports[0]['supported'] and 'point_error_too_high' in reports[0]['flags']
    assert all(f['horizon_months'] != 1 for f in forecasts)


def test_persistence_publication_and_revision_invalidation(api, monkeypatch):
    client, factory = api
    monkeypatch.setattr('app.forecasts.utcnow', lambda: NOW)
    assert client.get('/api/v1/market-data/forecasts').json()['status'] == 'not_evaluated'
    report = persist_evaluation(factory, daily_records(), dict(mode='database', import_watermark=None), NOW)
    assert report['summary']['published_forecasts'] == 6
    with factory() as db:
        run = db.get(ForecastRun, report['run_id'])
        assert run.generated_at == NOW and run.model_versions == MODELS
        assert db.scalar(select(func.count()).select_from(ForecastPoint)) == 6
    response = client.get('/api/v1/market-data/forecasts', params={'horizon_months': 2}).json()
    assert response['status'] == 'available' and len(response['items']) == 1
    assert response['items'][0]['model_version'] in MODELS.values()
    evaluation = client.get('/api/v1/market-data/forecasts/evaluations').json()
    assert evaluation['items'][0]['horizons'][0]['models']['last_price']['test']['n'] == 12
    assert client.get('/api/v1/market-data/forecasts', params={'crop_id': 'other'}).json()['items'] == []
    with factory.begin() as db:
        db.add(MarketImportRun(bundle_hash='new', status='completed', finished_at=NOW,
                               rows_seen=0, inserted_versions=0, reused_versions=0))
    assert client.get('/api/v1/market-data/forecasts').json()['status'] == 'reevaluation_required'


def test_new_unsupported_evaluation_never_falls_back_and_month_rollover_hides_forecasts(api, monkeypatch):
    client, factory = api
    monkeypatch.setattr('app.forecasts.utcnow', lambda: NOW)
    persist_evaluation(factory, daily_records(), dict(mode='database', import_watermark=None), NOW)
    monkeypatch.setattr('app.forecasts.utcnow', lambda: datetime(2026, 12, 1))
    assert client.get('/api/v1/market-data/forecasts').json()['items'] == []
    monkeypatch.setattr('app.forecasts.utcnow', lambda: NOW)
    persist_evaluation(factory, daily_records(months(12)), dict(mode='database', import_watermark=None), NOW)
    assert client.get('/api/v1/market-data/forecasts').json()['status'] == 'withheld'


def test_failed_evaluations_are_atomic_and_source_imports_use_real_verification(api, tmp_path):
    _, factory = api
    def broken():
        yield next(daily_records())
        raise ValueError('fixture failure')
    with pytest.raises(ValueError):
        persist_evaluation(factory, broken(), dict(mode='database'), NOW)
    with factory() as db:
        assert db.scalar(select(ForecastRun)).status == 'failed'
        assert db.scalar(select(func.count()).select_from(ForecastEvaluation)) == 0
    import_bundle(factory, bundle(tmp_path / 'import'))
    report = evaluate_database(factory, NOW)
    assert report['summary']['series'] == 3 and report['summary']['published_forecasts'] == 0
    assert report['summary']['data_eligible_series'] == 0


def test_bundle_checks_original_rows_and_refuses_changed_files(tmp_path):
    out = bundle(tmp_path / 'bundle')
    records = list(bundle_records(out))
    assert len(records) == 3
    assert all(Decimal(r['modal_price']) == 20 for r in records)
    assert not next(r for r in records if r['source_id'] == 'snapshot')['comparison_eligible']
    with (out / 'market_directory.csv').open('a', encoding='utf-8') as stream:
        stream.write('changed')
    with pytest.raises(ValueError, match='checksum mismatch'):
        list(bundle_records(out))


def test_imports_completing_out_of_id_order_invalidate_forecasts(api, monkeypatch):
    client, factory = api
    monkeypatch.setattr('app.forecasts.utcnow', lambda: NOW)
    with factory.begin() as db:
        db.add_all([MarketImportRun(id=1, bundle_hash='one', status='running'),
                    MarketImportRun(id=2, bundle_hash='two', status='completed', finished_at=NOW)])
    with factory() as db:
        before = source_watermark(db)
    persist_evaluation(factory, daily_records(), dict(mode='database', import_watermark=before), NOW)
    assert client.get('/api/v1/market-data/forecasts').json()['status'] == 'available'
    with factory.begin() as db:
        run = db.get(MarketImportRun, 1)
        run.status, run.finished_at = 'completed', NOW
    assert client.get('/api/v1/market-data/forecasts').json()['status'] == 'reevaluation_required'
